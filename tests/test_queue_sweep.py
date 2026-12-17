"""بعد از ری‌استارت تایمرها گم می‌شن؛ sweeper باید سکه رو دقیقاً یک بار برگردونه."""

import time
from unittest.mock import AsyncMock, MagicMock

import db
import redis_client as rc
from handlers.chat import matching as chat_matching
from handlers.chatroom import matching as room_matching

LONG_AGO = 60 * 60


def _make_context():
    context = MagicMock()
    context.bot.send_message = AsyncMock()
    context.bot.unpin_all_chat_messages = AsyncMock()
    context.job_queue.get_jobs_by_name = MagicMock(return_value=[])
    return context


async def _coins(user_id):
    async with db.async_session() as session:
        return (await session.get(db.User, user_id)).coins


async def test_expired_queue_entry_is_refunded_once(make_user):
    user = await make_user(coins=10)
    await rc.set_chat_payer(user.id)
    await rc.restore_queue_entry(user.id, "male", time.time() - LONG_AGO)
    context = _make_context()

    await chat_matching.sweep_expired_queue(context)
    await chat_matching.sweep_expired_queue(context)

    assert await _coins(user.id) == 10 + rc.CHAT_COIN_COST
    assert not await rc.is_waiting(user.id)
    context.bot.send_message.assert_awaited_once()


async def test_fresh_queue_entry_is_left_alone(make_user):
    user = await make_user(coins=10)
    await rc.set_chat_payer(user.id)
    await rc.restore_queue_entry(user.id, "male", time.time())

    await chat_matching.sweep_expired_queue(_make_context())

    assert await rc.is_waiting(user.id)
    assert await _coins(user.id) == 10


async def test_expired_free_search_gets_no_coins(make_user):
    user = await make_user(coins=10)
    await rc.restore_queue_entry(user.id, "female", time.time() - LONG_AGO)

    await chat_matching.sweep_expired_queue(_make_context())

    assert not await rc.is_waiting(user.id)
    assert await _coins(user.id) == 10


async def test_failed_refund_is_retried(make_user, monkeypatch):
    user = await make_user(coins=10)
    await rc.set_chat_payer(user.id)
    await rc.restore_queue_entry(user.id, "male", time.time() - LONG_AGO)
    monkeypatch.setattr(chat_matching, "refund_coins", AsyncMock(side_effect=RuntimeError("db down")))

    await chat_matching.sweep_expired_queue(_make_context())

    assert await rc.is_waiting(user.id)
    assert await rc.is_chat_payer(user.id)


async def test_expired_room_join_is_refunded_once(make_user):
    user = await make_user(coins=10)
    await rc.restore_room_join(user.id, "any", time.time() - LONG_AGO)
    context = _make_context()

    await room_matching.sweep_room_join_queue(context)
    await room_matching.sweep_room_join_queue(context)

    assert await rc.is_waiting_room_join(user.id) is None
    assert await _coins(user.id) == 10 + room_matching.ROOM_JOIN_COST
    context.bot.send_message.assert_awaited_once()
