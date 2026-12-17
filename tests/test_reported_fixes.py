"""تست‌های رگرسیون: ویرایش در اتاقِ بسته، شمارشِ چت‌های فعال، عکسِ پروفایل،
بررسیِ دوباره‌ی گزارش‌ها و حداقلِ سن."""

from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import delete, select
from telegram.error import BadRequest, NetworkError, RetryAfter, TimedOut
from telegram.ext import ApplicationHandlerStop

import ban_enforcement
import db
import main
import metrics
import redis_client as rc
import worker
from handlers import profile, search
from handlers.chatroom import relay as room_relay


# --- ویرایش در اتاق ---


async def _room_with_sent_message(make_user, status, sender_is_owner=False, member=True):
    owner, other = await make_user(), await make_user()
    sender = owner if sender_is_owner else other
    async with db.async_session() as session:
        room = db.ChatRoom(owner_id=owner.id, gender_pref=db.RoomGenderPref.any, status=status)
        session.add(room)
        await session.flush()
        for u in (owner, other):
            if u.id != sender.id or member:
                session.add(db.ChatRoomMember(room_id=room.id, user_id=u.id))
        await session.commit()
    recipient = other if sender_is_owner else owner
    await rc.set_active_room(sender.id, room.id)
    await rc.set_room_msg_origin(room.id, sender.id, 10, sender.id, 10)
    await rc.set_room_msg_recipient_ids(room.id, sender.id, 10, recipient.id, [20])
    update = MagicMock()
    update.edited_message.text = "new text"
    update.edited_message.message_id = 10
    update.edited_message.from_user.id = sender.id
    context = MagicMock()
    context.bot.edit_message_text = AsyncMock()
    await room_relay.relay_room_edit(update, context)
    return context.bot.edit_message_text


@pytest.mark.parametrize("sender_is_owner", [False, True])
async def test_edit_is_not_relayed_in_closed_room(make_user, sender_is_owner):
    edit = await _room_with_sent_message(make_user, db.RoomStatus.closed, sender_is_owner)
    edit.assert_not_awaited()


async def test_edit_is_not_relayed_for_non_member(make_user):
    edit = await _room_with_sent_message(make_user, db.RoomStatus.open, member=False)
    edit.assert_not_awaited()


async def test_edit_is_relayed_in_open_room(make_user):
    edit = await _room_with_sent_message(make_user, db.RoomStatus.open)
    edit.assert_awaited_once()


# --- compose ---


def test_compose_passes_env_to_containers():
    text = (Path(__file__).parent.parent / "docker-compose.yml").read_text()
    bot, worker_block = text.split("\n  worker:")
    worker_block = worker_block.split("\n  prometheus:")[0]
    assert "GEMINI_MODEL:" in bot and "GEMINI_MODEL:" in worker_block
    for name in ("MSG_LIMIT", "MSG_WINDOW", "FLOOD_LIMIT", "FLOOD_WINDOW", "CMD_LIMIT", "CMD_WINDOW", "BLOCK_DURATION"):
        assert f"SPAM_{name}: ${{SPAM_{name}:-" in bot


# --- active_chats ---


async def test_active_chats_follows_redis():
    metrics.active_chats.set(-7)
    assert await rc.set_partner(101, 102)
    assert await rc.set_partner(103, 104)
    await main._update_metrics_job(MagicMock())
    assert metrics.active_chats._value.get() == 2
    await rc.end_chat(101)
    await rc.end_chat(103)
    await rc.end_chat(103)
    await main._update_metrics_job(MagicMock())
    assert metrics.active_chats._value.get() == 0


# --- عکسِ پروفایل ---


async def _with_photo(make_user):
    user = await make_user()
    async with db.async_session() as session:
        (await session.get(db.User, user.id)).photo_file_id = "abc"
        await session.commit()
    return user


async def _photo(user_id):
    async with db.async_session() as session:
        return (await session.get(db.User, user_id)).photo_file_id


@pytest.mark.parametrize("error", [
    TimedOut(), NetworkError("Bad Gateway"), RetryAfter(3),
    BadRequest("Chat not found"), BadRequest("Message caption is too long"),
])
async def test_photo_survives_unrelated_errors(make_user, error):
    user = await _with_photo(make_user)
    update = MagicMock()
    update.effective_user.id = user.id
    update.effective_message.reply_photo = AsyncMock(side_effect=error)
    update.effective_message.reply_text = AsyncMock()
    await profile._send_profile_updated(update, MagicMock(), "text", "abc")
    assert await _photo(user.id) == "abc"
    assert "نامعتبر" not in update.effective_message.reply_text.await_args.args[0]


@pytest.mark.parametrize("message", [
    "Wrong file identifier/HTTP URL specified",
    "Wrong remote file identifier specified: wrong padding",
    "Invalid file_id",
])
async def test_photo_is_cleared_when_file_id_is_invalid(make_user, message):
    user = await _with_photo(make_user)
    assert await db.clear_photo_if_invalid(user.id, BadRequest(message))
    assert await _photo(user.id) is None


# --- گزارش‌ها ---

JOB = {"type": "chat_report", "report_id": 1, "session_id": 1, "reporter_id": 1, "reported_id": 2, "reason": "abuse"}


@pytest.mark.parametrize("later,notified", [(0, True), (1, False), (5, False)])
async def test_pending_notice_is_sent_only_once(later, notified):
    await rc.push_ai_job({**JOB, "attempts": worker.MAX_ATTEMPTS - 1, "later": later})
    raw = await rc.reserve_ai_job(timeout=1)
    with patch("worker.judge_report", new=AsyncMock(return_value={"verdict": "pending"})), \
         patch("worker.notify_chat_verdict", new=AsyncMock()) as notify, \
         patch("worker.notify_gave_up", new=AsyncMock()):
        await worker._run_job(MagicMock(), raw)
    assert notify.await_count == int(notified)


async def test_deferred_report_is_judged_when_ai_recovers():
    await rc.push_ai_job({**JOB, "attempts": worker.MAX_ATTEMPTS - 1, "later": 1})
    raw = await rc.reserve_ai_job(timeout=1)
    with patch("worker.judge_report", new=AsyncMock(return_value={"verdict": "no_history"})), \
         patch("worker.notify_chat_verdict", new=AsyncMock()) as notify:
        await worker._run_job(MagicMock(), raw)
    notify.assert_awaited_once()
    for key in (rc.KEY_AI_JOBS, rc.KEY_AI_PROCESSING, rc.KEY_AI_DEAD):
        assert await rc.r.llen(key) == 0
    assert await rc.r.zcard(rc.KEY_AI_DELAYED) == 0


@pytest.mark.parametrize("verdict,report_age_hours,kept", [
    (None, 0, False), ("pending", 30, True), ("pending", 50, False), ("guilty", 30, False),
])
async def test_purge_keeps_history_of_recent_pending_reports(verdict, report_age_hours, kept):
    async with db.async_session() as session:
        chat = db.ChatSession(user_a_id=1, user_b_id=2)
        session.add(chat)
        await session.flush()
        sid = chat.id
        session.add(db.ChatMessage(session_id=sid, sender_id=1, content="x",
                                   created_at=datetime.utcnow() - timedelta(hours=60)))
        if verdict:
            session.add(db.Report(session_id=sid, reporter_id=1, reported_id=2, reason=db.ReportReason.abuse,
                                  verdict=db.ReportVerdict(verdict),
                                  created_at=datetime.utcnow() - timedelta(hours=report_age_hours)))
        await session.commit()
    try:
        await db.purge_old_chat_messages(24)
        async with db.async_session() as session:
            found = (await session.execute(select(db.ChatMessage.id).where(db.ChatMessage.session_id == sid))).first()
        assert (found is not None) is kept
    finally:
        async with db.async_session() as session:
            for model in (db.ChatMessage, db.Report):
                await session.execute(delete(model).where(model.session_id == sid))
            await session.execute(delete(db.ChatSession).where(db.ChatSession.id == sid))
            await session.commit()


# --- حداقلِ سن ---


async def _aged(make_user, age):
    user = await make_user()
    async with db.async_session() as session:
        (await session.get(db.User, user.id)).age = age
        await session.commit()
    return user


@pytest.mark.parametrize("flow", ["onboarding", "edit"])
@pytest.mark.parametrize("text,accepted", [("10", False), ("12", False), ("13", True), ("۱۲", False)])
async def test_age_input(make_user, flow, text, accepted):
    user = await make_user()
    update = MagicMock()
    update.effective_user.id = user.id
    update.message.text = text
    update.message.reply_text = AsyncMock()
    update.effective_message.reply_text = AsyncMock()
    context = MagicMock()
    if flow == "onboarding":
        context.user_data = {profile.AWAITING_ONBOARDING_KEY: "age"}
        await profile.handle_onboarding_text_input(update, context)
    else:
        context.user_data = {profile.AWAITING_FIELD_KEY: "age"}
        await profile.handle_profile_text_input(update, context)
    async with db.async_session() as session:
        assert (await session.get(db.User, user.id)).age == (13 if accepted else None)


@pytest.mark.parametrize("text,accepted", [("10-20", False), ("12-20", False), ("13-20", True)])
async def test_search_age_filter(text, accepted):
    update = MagicMock()
    update.message.text = text
    update.message.reply_text = AsyncMock()
    context = MagicMock()
    context.user_data = {"awaiting_search_age": True}
    with patch("handlers.search.show_search_menu", new=AsyncMock()):
        await search.handle_search_age_input(update, context)
    assert ("min_age" in context.user_data.get(search.FILTERS_KEY, {})) is accepted


@pytest.mark.parametrize("age,blocked", [(None, False), (10, True), (12, True), (13, False)])
async def test_gate_for_existing_users(make_user, age, blocked):
    user = await _aged(make_user, age)
    update = MagicMock()
    update.effective_user.id = user.id
    update.callback_query = None
    update.effective_message.reply_text = AsyncMock()
    context = MagicMock()
    context.bot.send_message = AsyncMock()
    if blocked:
        with pytest.raises(ApplicationHandlerStop):
            await main.reject_banned_users(update, context)
        update.effective_message.reply_text.assert_awaited_once()
    else:
        await main.reject_banned_users(update, context)


async def test_sweep_ends_existing_underage_chat(make_user):
    child, adult = await _aged(make_user, 11), await _aged(make_user, 25)
    assert await rc.set_partner(child.id, adult.id)
    context = MagicMock()
    context.bot.send_message = AsyncMock()
    await main._min_age_sweep_job(context)
    assert await rc.get_partner(child.id) is None
    assert await rc.get_partner(adult.id) is None
    context.bot.send_message.assert_awaited_once()
    assert context.bot.send_message.await_args.args[0] == adult.id


@pytest.mark.parametrize("child_is_owner", [False, True])
async def test_sweep_handles_rooms_once(make_user, child_is_owner):
    child, adult = await _aged(make_user, 11), await _aged(make_user, 25)
    owner = child if child_is_owner else adult
    async with db.async_session() as session:
        room = db.ChatRoom(owner_id=owner.id, gender_pref=db.RoomGenderPref.any)
        session.add(room)
        await session.flush()
        for u in (child, adult):
            session.add(db.ChatRoomMember(room_id=room.id, user_id=u.id))
            (await session.get(db.User, u.id)).active_room_id = room.id
        await session.commit()
        room_id = room.id
    bot = MagicMock()
    bot.send_message = AsyncMock()
    await ban_enforcement.enforce_min_age(bot, child.id)
    await ban_enforcement.enforce_min_age(bot, child.id)
    assert bot.send_message.await_count == 1
    assert (await db.get_chat_room(room_id)).status == db.RoomStatus.closed


@pytest.mark.parametrize("banned,underage", [(False, True)])
async def test_matching_skips_underage_partner(make_user, banned, underage):
    from handlers.chat import matching

    child, adult = await _aged(make_user, 11), await _aged(make_user, 25)
    async with db.async_session() as session:
        (await session.get(db.User, child.id)).gender = db.Gender.female
        (await session.get(db.User, adult.id)).gender = db.Gender.male
        await session.commit()
    await rc.atomic_match_or_enqueue(child.id, None, set())
    context = MagicMock()
    context.bot.send_message = AsyncMock(return_value=MagicMock(message_id=1))
    context.bot.pin_chat_message = AsyncMock()
    with patch.object(rc, "atomic_match_or_enqueue",
                      new=AsyncMock(side_effect=[(True, child.id), (True, None)])) as match:
        assert await matching.try_match(adult.id, context, None) is False
    assert match.await_count == 2
