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
