"""جفت‌شدن، پایانِ چت و claimها باید حتی بدونِ هیچ قفلی دقیقاً یک بار انجام بشن."""

import asyncio

import redis_client as rc


async def test_set_partner_refuses_a_busy_user():
    assert await rc.set_partner(1, 2) is True
    assert await rc.set_partner(3, 2) is False
    assert await rc.set_partner(1, 3) is False
    assert await rc.get_partner(3) is None
    assert await rc.get_partner(2) == 1


async def test_concurrent_set_partner_has_one_winner():
    results = await asyncio.gather(*[rc.set_partner(u, 100) for u in range(1, 9)])
    assert results.count(True) == 1


async def test_concurrent_end_chat_from_both_sides_settles_once():
    await rc.set_partner(1, 2)
    await rc.set_chat_payer(2)
    await rc.increment_chat_msg_count(1, 2)
    assert await rc.set_session_id(1, 2, 77) is True

    results = await asyncio.gather(rc.end_chat(1), rc.end_chat(2), rc.end_chat(1))
    winners = [x for x in results if x is not None]
    assert len(winners) == 1
    ended = winners[0]
    assert ended.msg_count == 1
    assert ended.session_id == 77
    assert ended.user_is_payer != ended.partner_is_payer
    assert await rc.get_session_id(1) is None and await rc.get_session_id(2) is None
    assert not await rc.is_chat_payer(2)


async def test_set_session_id_ignored_after_chat_ended():
    await rc.set_partner(1, 2)
    await rc.end_chat(1)
    assert await rc.set_session_id(1, 2, 5) is False
    assert await rc.get_session_id(1) is None


async def test_claim_waiting_partner():
    queue = rc.KEY_WAITING_QUEUE_BY_GENDER.format(gender="male")
    await rc.r.zadd(queue, {"2": 1})
    results = await asyncio.gather(rc.claim_waiting_partner(1, 2), rc.claim_waiting_partner(3, 2))
    assert sorted(results) == [0, 1]
    assert await rc.claim_waiting_partner(2, 9) == rc.ALREADY_PAIRED
    assert await rc.claim_waiting_partner(4, 5) == 0  # توی صف نیست


async def test_payer_and_chat_request_claimed_once():
    await rc.set_chat_payer(1)
    assert sorted(await asyncio.gather(rc.pop_chat_payer(1), rc.pop_chat_payer(1))) == [False, True]

    rid = await rc.create_chat_request(1, 2)
    assert sorted(await asyncio.gather(rc.clear_chat_request(rid), rc.clear_chat_request(rid))) == [False, True]


async def test_room_join_claim_and_restore_keeps_position():
    await rc.enqueue_room_join(1, "any")
    first, second = await asyncio.gather(rc.claim_room_join(1, "any"), rc.claim_room_join(1, "any"))
    assert (first is None) != (second is None)
    score = first or second
    await rc.restore_room_join(1, "any", score)
    assert await rc.claim_room_join(1, "any") == score
