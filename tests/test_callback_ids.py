"""callback_data به دستگاهِ کاربر می‌ره، پس نباید آیدیِ تلگرامِ کسی توش باشه."""

from unittest.mock import AsyncMock, MagicMock

import db
import redis_client as rc
from handlers import anon_note, report
from keyboards import end_chat_actions_keyboard, note_reply_keyboard, public_profile_keyboard


def _data(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row]


def _callback_update(user_id: int, data: str):
    update = MagicMock()
    update.callback_query.from_user.id = user_id
    update.callback_query.data = data
    update.callback_query.answer = AsyncMock()
    update.callback_query.message.reply_text = AsyncMock()
    update.callback_query.edit_message_text = AsyncMock()
    return update


async def test_keyboards_carry_only_opaque_references():
    assert _data(end_chat_actions_keyboard("ref")) == ["delhist:ref", "reportsession:ref"]
    assert "noteblock:ref" in _data(note_reply_keyboard("note", "ref"))
    assert all(d.endswith(":code") for d in _data(public_profile_keyboard("code", True)))


async def test_block_ref_only_works_for_its_owner(make_user):
    owner, sender, stranger = await make_user(), await make_user(), await make_user()
    ref = await rc.create_callback_ref({"owner": owner.id, "sender": sender.id}, rc.TTL_BLOCK_REF)

    await anon_note.handle_block_button(_callback_update(stranger.id, f"noteblock:{ref}"), MagicMock())
    assert not await db.is_sender_blocked(stranger.id, sender.id)

    await anon_note.handle_block_button(_callback_update(owner.id, f"noteblock:{ref}"), MagicMock())
    assert await db.is_sender_blocked(owner.id, sender.id)


async def test_chat_ref_resolves_only_for_participants():
    ref = await rc.create_callback_ref({"users": [1, 2], "session_id": 7}, rc.TTL_CHAT_REF)
    assert await report._resolve_chat_ref(ref, 1) == (2, 7)
    assert await report._resolve_chat_ref(ref, 2) == (1, 7)
    assert await report._resolve_chat_ref(ref, 3) is None
