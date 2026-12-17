"""تست‌های صفِ مطمئنِ جاب‌های AI و ثبتِ یک‌باره‌ی رأی."""

import time
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy import delete, select

import db
import redis_client as rc
import worker

JOB = {"type": "chat_report", "report_id": 1, "session_id": 1, "reporter_id": 1, "reported_id": 2, "reason": "abuse"}


async def _reserve(job: dict) -> str:
    await rc.push_ai_job(job)
    return await rc.reserve_ai_job(timeout=1)


async def _lengths() -> tuple[int, int, int]:
    return tuple([await rc.r.llen(k) for k in (rc.KEY_AI_JOBS, rc.KEY_AI_PROCESSING, rc.KEY_AI_DEAD)])


async def test_unfinished_jobs_are_recovered_oldest_first():
    await _reserve({**JOB, "report_id": 1})
    await _reserve({**JOB, "report_id": 2})
    assert await _lengths() == (0, 2, 0)

    assert await rc.recover_ai_jobs() == 2
    assert (await rc.pop_ai_job(timeout=1))["report_id"] == 1
    assert (await rc.pop_ai_job(timeout=1))["report_id"] == 2


async def test_successful_job_is_acked():
    raw = await _reserve(JOB)
    with patch("worker._process_job", new=AsyncMock(return_value=True)):
        await worker._run_job(MagicMock(), raw)
    assert await _lengths() == (0, 0, 0)


async def test_failed_job_is_retried_then_buried():
    raw = await _reserve(JOB)
    with patch("worker._process_job", new=AsyncMock(return_value=False)), \
         patch("worker.asyncio.sleep", new=AsyncMock()):
        for attempt in range(1, worker.MAX_ATTEMPTS):
            await worker._run_job(MagicMock(), raw)
            assert await _lengths() == (1, 0, 0)
            raw = await rc.reserve_ai_job(timeout=1)
            assert f'"attempts": {attempt}' in raw
        for later, delay in enumerate(worker.LATER_DELAYS, start=1):
            await worker._run_job(MagicMock(), raw)
            assert await _lengths() == (0, 0, 0)
            ((deferred, due),) = await rc.r.zrange(rc.KEY_AI_DELAYED, 0, -1, withscores=True)
            assert f'"later": {later}' in deferred
            assert abs(due - time.time() - delay) < 5
            assert await rc.promote_due_ai_jobs() == 0
            await rc.r.zadd(rc.KEY_AI_DELAYED, {deferred: 0})
            assert await rc.promote_due_ai_jobs() == 1
            raw = await rc.reserve_ai_job(timeout=1)
        with patch("worker.notify_gave_up", new=AsyncMock()) as gave_up:
            await worker._run_job(MagicMock(), raw)
        gave_up.assert_awaited_once()
    assert await _lengths() == (0, 0, 1)


async def test_no_error_message_before_final_attempt():
    with patch("worker.judge_report", new=AsyncMock(return_value={"verdict": "pending"})), \
         patch("worker.notify_chat_verdict", new=AsyncMock()) as notify:
        assert await worker._process_job(MagicMock(), JOB, final_attempt=False) is False
        notify.assert_not_awaited()
        assert await worker._process_job(MagicMock(), JOB, final_attempt=True) is False
        notify.assert_awaited_once()


async def test_chat_verdict_is_applied_only_once(make_user):
    reporter = await make_user(coins=10)
    reported = await make_user(coins=10)
    async with db.async_session() as session:
        report = db.Report(reporter_id=reporter.id, reported_id=reported.id, reason=db.ReportReason("abuse"))
        session.add(report)
        await session.commit()
        report_id = report.id

    try:
        args = (report_id, db.ReportVerdict.guilty, "دلیل", None, 5)
        first = await db.apply_chat_verdict(*args)
        assert first["reported_warning_number"] == 1
        assert await db.apply_chat_verdict(*args) is None

        async with db.async_session() as session:
            assert (await session.get(db.User, reporter.id)).coins == 15
            assert (await session.get(db.User, reported.id)).warning_count == 1
            warnings = await session.execute(select(db.Warning).where(db.Warning.report_id == report_id))
            assert len(warnings.scalars().all()) == 1
    finally:
        async with db.async_session() as session:
            await session.execute(delete(db.Warning).where(db.Warning.report_id == report_id))
            await session.execute(delete(db.Report).where(db.Report.id == report_id))
            await session.commit()
