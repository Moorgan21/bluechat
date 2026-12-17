"""گزارشِ تکراری، لینکِ پیامِ چتِ قبلی، و state قدیمیِ «منتظرِ پیام»."""

from unittest.mock import AsyncMock, MagicMock

from sqlalchemy import delete

import db
import redis_client as rc
from handlers import pending
from handlers.chat import relay as chat_relay


async def test_one_report_per_session(make_user):
    a, b = await make_user(), await make_user()
    async with db.async_session() as session:
        chat = db.ChatSession(user_a_id=a.id, user_b_id=b.id)
        session.add(chat)
        await session.commit()
    try:
        assert await db.create_chat_report(a.id, b.id, chat.id, db.ReportReason.spam) is not None
        assert await db.create_chat_report(a.id, b.id, chat.id, db.ReportReason.abuse) is None
    finally:
        async with db.async_session() as session:
            await session.execute(delete(db.Report).where(db.Report.session_id == chat.id))
            await session.execute(delete(db.ChatSession).where(db.ChatSession.id == chat.id))
            await session.commit()


async def test_profile_report_not_repeated(make_user):
    a, b = await make_user(), await make_user()
    try:
        assert await db.create_profile_report(a.id, b.id) is not None
        assert await db.create_profile_report(a.id, b.id) is None
    finally:
        async with db.async_session() as session:
            await session.execute(delete(db.ProfileReport).where(db.ProfileReport.reporter_id == a.id))
            await session.commit()


async def test_edit_of_old_chat_message_does_not_reach_new_partner(make_user):
    a, old, new = await make_user(), await make_user(), await make_user()
    await rc.link_messages(a.id, 10, old.id, 20)
    await rc.set_partner(a.id, new.id)
    update = MagicMock()
    update.edited_message.text = "secret"
    update.edited_message.message_id = 10
    update.edited_message.from_user.id = a.id
    context = MagicMock()
    context.bot.edit_message_text = AsyncMock()

    await chat_relay.relay_edit(update, context)

    context.bot.edit_message_text.assert_not_awaited()


async def test_pending_message_dropped_after_new_match(make_user):
    a, target, partner = await make_user(), await make_user(), await make_user()
    context = MagicMock()
    context.user_data = {"awaiting_direct_msg_target": target.id}
    await pending.remember(context, a.id)
    assert not await pending.drop_if_stale(context, a.id)

    await rc.set_partner(a.id, partner.id)

    assert await pending.drop_if_stale(context, a.id)
    assert "awaiting_direct_msg_target" not in context.user_data
