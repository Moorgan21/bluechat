"""state «منتظرِ متنِ پیام» (دایرکت، ناشناسِ لینک، پاسخ) نباید از جایی که
ساخته شده بیرون بره؛ وگرنه پیامی که کاربر برای یکی دیگه می‌نویسه به
گیرنده‌ی قبلی می‌رسه."""

import redis_client as rc

_TARGET_KEYS = ("awaiting_direct_msg_target", "awaiting_note_target")
_OTHER_KEYS = ("awaiting_new_reaction_tag",)
_SNAPSHOT_KEY = "pending_compose_context"

CANCELLED_TEXT = "⚠️ وضعیتِ گفتگوت عوض شده، پس پیامِ قبلی لغو شد و این پیام جایی فرستاده نشد."


async def _current_place(user_id: int) -> tuple:
    room_id = await rc.get_active_room(user_id)
    if room_id is not None and await rc.is_room_ui_suppressed(user_id):
        room_id = None
    return (await rc.get_partner(user_id), room_id)


async def remember(context, user_id: int) -> None:
    """موقعِ ساختنِ state صدا زده می‌شه."""
    context.user_data[_SNAPSHOT_KEY] = await _current_place(user_id)


async def clear(context, user_id: int) -> None:
    for key in (*_TARGET_KEYS, *_OTHER_KEYS, _SNAPSHOT_KEY):
        context.user_data.pop(key, None)
    await rc.clear_awaiting_reply(user_id)


async def drop_if_stale(context, user_id: int) -> bool:
    """True یعنی یه state قدیمی لغو شد و پیامِ فعلی نباید جایی بره."""
    waiting = any(context.user_data.get(k) is not None for k in _TARGET_KEYS)
    if not waiting and not await rc.has_awaiting_reply(user_id):
        return False
    if context.user_data.get(_SNAPSHOT_KEY) == await _current_place(user_id):
        return False
    await clear(context, user_id)
    return True
