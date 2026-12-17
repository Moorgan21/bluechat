"""تست‌های PerUserUpdateProcessor (بدونِ نیاز به Redis/Postgres؛ partner_lookup تزریق می‌شه)."""

import asyncio
from types import SimpleNamespace

from update_processor import PerUserUpdateProcessor


def _upd(uid):
    return SimpleNamespace(effective_user=SimpleNamespace(id=uid))


async def test_same_user_updates_run_in_order():
    proc = PerUserUpdateProcessor(16)
    log = []

    async def handler(tag, delay):
        await asyncio.sleep(delay)
        log.append(tag)

    await asyncio.gather(
        proc.process_update(_upd(1), handler("first", 0.05)),
        proc.process_update(_upd(1), handler("second", 0.0)),
    )
    assert log == ["first", "second"]
    assert proc._locks == {} and proc._pending == {}


async def test_different_users_run_concurrently():
    proc = PerUserUpdateProcessor(16)
    log = []

    async def handler(tag, delay):
        await asyncio.sleep(delay)
        log.append(tag)

    await asyncio.gather(
        proc.process_update(_upd(1), handler("slow", 0.1)),
        proc.process_update(_upd(2), handler("fast", 0.0)),
    )
    assert log == ["fast", "slow"]


async def test_partners_are_serialized():
    partners = {1: 2, 2: 1}

    async def lookup(uid):
        return partners.get(uid)

    proc = PerUserUpdateProcessor(16, partner_lookup=lookup)
    running = 0
    max_running = 0

    async def handler():
        nonlocal running, max_running
        running += 1
        max_running = max(max_running, running)
        await asyncio.sleep(0.02)
        running -= 1

    await asyncio.gather(
        proc.process_update(_upd(1), handler()),
        proc.process_update(_upd(2), handler()),
    )
    assert max_running == 1


async def test_excess_updates_for_one_user_are_dropped():
    proc = PerUserUpdateProcessor(64, max_pending_per_user=2)
    ran = []

    async def handler(tag):
        await asyncio.sleep(0.02)
        ran.append(tag)

    await asyncio.gather(*[proc.process_update(_upd(1), handler(i)) for i in range(5)])
    assert ran == [0, 1]


async def _max_parallel(proc, *uids):
    running = 0
    peak = 0

    async def handler():
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.02)
        running -= 1

    await asyncio.gather(*[proc.process_update(_upd(u), handler()) for u in uids])
    return peak


async def test_room_members_are_serialized_and_other_rooms_are_not():
    rooms = {1: 10, 2: 10, 3: 10, 4: 20}

    async def room(uid):
        return rooms.get(uid)

    proc = PerUserUpdateProcessor(16, room_lookup=room)
    assert await _max_parallel(proc, 1, 2, 3) == 1
    assert await _max_parallel(proc, 1, 4) == 2
    assert proc._locks == {}


async def test_partner_change_while_waiting_relocks_and_keeps_user_order():
    partners = {}

    async def lookup(uid):
        return partners.get(uid)

    proc = PerUserUpdateProcessor(16, partner_lookup=lookup)
    log = []
    release = asyncio.Event()

    async def blocker():
        await release.wait()
        log.append("blocker")

    async def handler(tag):
        log.append(tag)

    tasks = [asyncio.create_task(proc.process_update(_upd(u), c)) for u, c in
             ((2, blocker()), (1, handler("first")), (1, handler("second")))]
    await asyncio.sleep(0.01)
    assert log == ["first", "second"]  # هنوز جفت نیستن، منتظرِ 2 نمی‌مونن

    log.clear()
    partners[1] = 2
    more = [asyncio.create_task(proc.process_update(_upd(1), handler(t))) for t in ("third", "fourth")]
    await asyncio.sleep(0.01)
    assert log == []  # پشتِ قفلِ طرفِ مقابل
    release.set()
    await asyncio.gather(*tasks, *more)
    assert log == ["blocker", "third", "fourth"]
    assert proc._locks == {}
