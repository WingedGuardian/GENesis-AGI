"""Tests for the rate-limit resume engine (rate_limit_resume.run_resume_tick).

Covers mode gating (off/propose_only/live), due-park claim + re-dispatch with the
RESULT+origin+caller_context contract, dispatch-failure re-park, needs_user
escalation alert, stale-resuming recovery, and empty-state no-op. Real in-memory
db; fake runtime with a mocked outreach pipeline.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from genesis.cc.rate_limit_resume import run_resume_tick
from genesis.db.crud import cc_rate_limit_parks as parks
from genesis.db.crud import direct_session_queue as dsq

NOW = datetime(2026, 7, 22, 12, 0, 0, tzinfo=UTC)
PAST = "2026-07-22T10:00:00+00:00"


def _rt(db):
    rt = MagicMock()
    rt._db = db
    rt._outreach_pipeline = MagicMock()
    rt._outreach_pipeline.submit = AsyncMock()
    rt.record_job_success = MagicMock()
    rt.record_job_failure = MagicMock()
    return rt


async def _seed_due(db, *, prompt="do the thing", origin="orig1", dedup="k"):
    return await parks.upsert_open_park(
        db,
        kind="direct_session",
        dedup_key=dedup,
        payload={
            "prompt": prompt,
            "profile": "research",
            "model": "sonnet",
            "effort": "high",
            "timeout_s": 3600,
            "roster_model": None,
        },
        origin_session_id=origin,
        limit_kind="session",
        raw_signal=None,
        reset_at=None,
        next_attempt_at=PAST,
    )


def _force(monkeypatch, mode):
    monkeypatch.setattr("genesis.cc.rate_limit_resume_config.effective_mode", lambda: mode)


async def test_live_redispatches_due_park_with_result_contract(db, monkeypatch):
    _force(monkeypatch, "live")
    rt = _rt(db)
    pid = await _seed_due(db)
    await run_resume_tick(rt, now=NOW)
    # park is claimed (resuming) — engine does NOT mark resumed; the retry does.
    assert (await parks.get_by_id(db, pid))["status"] == "resuming"
    # exactly one queue row, carrying the delivery contract.
    q = await dsq.claim_next(db)
    assert q is not None
    payload = json.loads(q["payload_json"])
    assert payload["delivery_mode"] == "result"
    assert payload["origin_session_id"] == "orig1"
    assert payload["caller_context"] == f"rate_limit_resume:{pid}"
    assert payload["prompt"] == "do the thing"
    assert payload["profile"] == "research"
    rt.record_job_success.assert_called_with("rate_limit_resume")


async def test_off_mode_does_not_dispatch(db, monkeypatch):
    _force(monkeypatch, "off")
    rt = _rt(db)
    pid = await _seed_due(db)
    await run_resume_tick(rt, now=NOW)
    assert (await parks.get_by_id(db, pid))["status"] == "parked"
    assert await dsq.count_pending(db) == 0
    rt.record_job_success.assert_called_with("rate_limit_resume")


async def test_propose_only_alerts_without_dispatch(db, monkeypatch):
    _force(monkeypatch, "propose_only")
    rt = _rt(db)
    pid = await _seed_due(db)
    await run_resume_tick(rt, now=NOW)
    assert (await parks.get_by_id(db, pid))["status"] == "parked"
    assert await dsq.count_pending(db) == 0
    rt._outreach_pipeline.submit.assert_awaited()  # "ready to resume" ping


async def test_empty_state_no_op(db, monkeypatch):
    _force(monkeypatch, "live")
    rt = _rt(db)
    await run_resume_tick(rt, now=NOW)
    assert await dsq.count_pending(db) == 0
    rt.record_job_success.assert_called_with("rate_limit_resume")


async def test_dispatch_failure_reparks_not_stranded(db, monkeypatch):
    _force(monkeypatch, "live")
    monkeypatch.setattr(
        "genesis.cc.rate_limit_resume.direct_session_queue.enqueue",
        AsyncMock(side_effect=RuntimeError("queue down")),
    )
    rt = _rt(db)
    pid = await _seed_due(db)
    await run_resume_tick(rt, now=NOW)
    row = await parks.get_by_id(db, pid)
    # Re-opened for retry (not stranded in 'resuming'), attempts incremented.
    assert row["status"] == "parked"
    assert row["attempts"] == 1
    rt.record_job_success.assert_called_with("rate_limit_resume")


async def test_needs_user_parks_escalate_alert(db, monkeypatch):
    _force(monkeypatch, "live")
    rt = _rt(db)
    pid = await _seed_due(db)
    await db.execute(
        "UPDATE cc_rate_limit_parks SET status='needs_user' WHERE id=?",
        (pid,),
    )
    await db.commit()
    await run_resume_tick(rt, now=NOW)
    # An alert fired referencing the stuck park.
    rt._outreach_pipeline.submit.assert_awaited()
    call = rt._outreach_pipeline.submit.call_args[0][0]
    assert call.signal_type == "rate_limit_park"


async def test_stale_resuming_reclaimed_each_tick(db, monkeypatch):
    _force(monkeypatch, "off")  # off so we isolate the recovery step
    rt = _rt(db)
    pid = await _seed_due(db)
    await parks.claim(db, pid)
    # Backdate the claim so it's stale.
    await db.execute(
        "UPDATE cc_rate_limit_parks SET claimed_at='2000-01-01T00:00:00+00:00' WHERE id=?",
        (pid,),
    )
    await db.commit()
    await run_resume_tick(rt, now=NOW)
    assert (await parks.get_by_id(db, pid))["status"] == "parked"


async def test_tick_failure_records_job_failure(db, monkeypatch):
    _force(monkeypatch, "live")
    monkeypatch.setattr(
        "genesis.cc.rate_limit_resume.parks.list_due",
        AsyncMock(side_effect=RuntimeError("db exploded")),
    )
    rt = _rt(db)
    await _seed_due(db)
    await run_resume_tick(rt, now=NOW)  # must not raise
    rt.record_job_failure.assert_called()


async def test_corrupt_needs_user_park_does_not_block_tick(db, monkeypatch):
    """A needs_user park with malformed payload_json must not abort the tick
    before the due-park loop runs (else it recurs every 10 min forever)."""
    _force(monkeypatch, "live")
    rt = _rt(db)
    # A corrupt needs_user park (bad JSON payload).
    bad = await _seed_due(db, dedup="bad", origin="o-bad")
    await db.execute(
        "UPDATE cc_rate_limit_parks SET status='needs_user', payload_json='{not json' WHERE id=?",
        (bad,),
    )
    await db.commit()
    # A healthy due park that must still be resumed this tick.
    good = await _seed_due(db, dedup="good", origin="o-good", prompt="run me")
    await run_resume_tick(rt, now=NOW)  # must not raise
    # The healthy park was claimed + dispatched despite the corrupt one.
    assert (await parks.get_by_id(db, good))["status"] == "resuming"
    assert await dsq.count_pending(db) == 1
    rt.record_job_success.assert_called_with("rate_limit_resume")
    rt.record_job_failure.assert_not_called()


async def test_wire_rate_limit_resume_registers_job():
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from apscheduler.triggers.cron import CronTrigger

    from genesis.runtime.init.rate_limit_resume import _wire_rate_limit_resume

    sched = AsyncIOScheduler()
    _wire_rate_limit_resume(sched, MagicMock())
    sched.start(paused=True)
    try:
        job = sched.get_job("rate_limit_resume")
        assert job is not None
        assert isinstance(job.trigger, CronTrigger)
        assert job.max_instances == 1
    finally:
        sched.shutdown(wait=False)


async def test_the_tick_reclaims_with_the_runners_live_sessions(db, monkeypatch):
    """The resume tick asks the direct-session runner which sessions it holds,
    so a park's retry is judged live exactly, not by its claim's age."""
    from unittest.mock import AsyncMock as _AM

    _force(monkeypatch, "off")
    rt = _rt(db)
    rt._direct_session_runner = MagicMock()
    rt._direct_session_runner.active_session_ids = MagicMock(return_value=frozenset({"s-1"}))
    recover = _AM(return_value=0)
    monkeypatch.setattr(parks, "recover_stale_resuming", recover)

    await run_resume_tick(rt, now=NOW)

    assert recover.await_args.kwargs["live_session_ids"]() == frozenset({"s-1"})


async def test_the_tick_falls_back_when_there_is_no_runner(db, monkeypatch):
    from unittest.mock import AsyncMock as _AM

    _force(monkeypatch, "off")
    rt = _rt(db)
    rt._direct_session_runner = None
    recover = _AM(return_value=0)
    monkeypatch.setattr(parks, "recover_stale_resuming", recover)

    await run_resume_tick(rt, now=NOW)

    assert recover.await_args.kwargs["live_session_ids"]() is None


async def test_the_tick_closes_delivered_parks_before_it_reclaims(db, monkeypatch):
    """A park whose retry completed is closed first, so the reclaim that follows
    cannot send its work again."""
    from unittest.mock import AsyncMock as _AM

    _force(monkeypatch, "off")
    order: list[str] = []
    monkeypatch.setattr(
        parks,
        "close_delivered_resuming",
        _AM(side_effect=lambda *a, **k: order.append("close") or 0),
    )
    monkeypatch.setattr(
        parks,
        "recover_stale_resuming",
        _AM(side_effect=lambda *a, **k: order.append("reclaim") or 0),
    )

    await run_resume_tick(_rt(db), now=NOW)

    assert order == ["close", "reclaim"]


async def test_a_retry_a_restart_cut_off_stops_and_asks_the_owner(db, monkeypatch):
    """The retry started and died part-way, so it may have acted: the tick does
    not queue it again, and the alert says why and how to run it again."""
    from genesis.cc.rate_limit_park import _RESUME_PREFIX
    from genesis.db.crud import cc_sessions

    _force(monkeypatch, "live")
    rt = _rt(db)
    pid = await _seed_due(db)
    await parks.claim(db, pid)
    await db.execute(
        "UPDATE cc_rate_limit_parks SET claimed_at='2000-01-01T00:00:00+00:00' WHERE id=?",
        (pid,),
    )
    qid = await dsq.enqueue(db, prompt="p", caller_context=f"{_RESUME_PREFIX}{pid}")
    await cc_sessions.create(
        db,
        id="sess-cut",
        session_type="background_task",
        model="sonnet",
        started_at="2026-12-07T10:00:00+00:00",
        last_activity_at="2026-12-07T10:00:00+00:00",
        status="expired",
        source_tag="direct_session",
    )
    await dsq.mark_dispatched(db, qid, "sess-cut")
    await db.commit()

    await run_resume_tick(rt, now=NOW)

    assert (await parks.get_by_id(db, pid))["status"] == "needs_user"
    assert await dsq.count_pending(db) == 0
    call = rt._outreach_pipeline.submit.call_args[0][0]
    assert "cut off" in call.context
    # The park id leads: alert dedup compares only the first 200 characters.
    assert call.context.startswith(f"Park {pid}: ")


async def _cut_off_needs_user(db, *, dedup: str) -> str:
    from genesis.cc.rate_limit_park import _RESUME_PREFIX
    from genesis.db.crud import cc_sessions

    pid = await _seed_due(db, dedup=dedup)
    await parks.claim(db, pid)
    await db.execute(
        "UPDATE cc_rate_limit_parks SET claimed_at='2000-01-01T00:00:00+00:00' WHERE id=?",
        (pid,),
    )
    qid = await dsq.enqueue(db, prompt="p", caller_context=f"{_RESUME_PREFIX}{pid}")
    sid = f"sess-{pid}"
    await cc_sessions.create(
        db,
        id=sid,
        session_type="background_task",
        model="sonnet",
        started_at="2026-12-07T10:00:00+00:00",
        last_activity_at="2026-12-07T10:00:00+00:00",
        status="expired",
        source_tag="direct_session",
    )
    await dsq.mark_dispatched(db, qid, sid)
    await db.commit()
    await parks.recover_stale_resuming(db, max_age_s=0)
    return pid


async def test_a_cut_off_park_alerts_once_then_closes(db, monkeypatch):
    """Owner ruling: one alert. A delivered alert closes the park; an
    undelivered one leaves it to try again next tick."""
    from types import SimpleNamespace

    from genesis.outreach.types import OutreachStatus

    _force(monkeypatch, "live")
    rt = _rt(db)
    pid = await _cut_off_needs_user(db, dedup="k-once")

    for result in (
        SimpleNamespace(status=OutreachStatus.IGNORED, error="no adapter"),
        SimpleNamespace(status=OutreachStatus.FAILED, error="Content scan quarantine: x"),
    ):
        rt._outreach_pipeline.submit = AsyncMock(return_value=result)
        await run_resume_tick(rt, now=NOW)
        assert (await parks.get_by_id(db, pid))["status"] == "needs_user"

    rt._outreach_pipeline.submit = AsyncMock(
        return_value=SimpleNamespace(status=OutreachStatus.DELIVERED)
    )
    await run_resume_tick(rt, now=NOW)
    assert (await parks.get_by_id(db, pid))["status"] == "cancelled"

    rt._outreach_pipeline.submit = AsyncMock()
    await run_resume_tick(rt, now=NOW)
    rt._outreach_pipeline.submit.assert_not_awaited()


async def test_a_new_cut_off_park_is_alerted_past_fifty_older_ones(db, monkeypatch):
    _force(monkeypatch, "live")
    rt = _rt(db)
    for i in range(50):
        old = await _seed_due(db, dedup=f"k-old-{i}")
        await db.execute(
            "UPDATE cc_rate_limit_parks SET status='needs_user' WHERE id=?", (old,)
        )
    await db.commit()
    pid = await _cut_off_needs_user(db, dedup="k-new")
    await run_resume_tick(rt, now=NOW)
    contexts = [c.args[0].context for c in rt._outreach_pipeline.submit.await_args_list]
    assert any(c.startswith(f"Park {pid}: ") for c in contexts)


@pytest.mark.parametrize("queued", [True, False])
async def test_a_failed_alert_closes_the_park_only_when_its_retry_is_queued(
    db, monkeypatch, queued
):
    """A failed send whose retry is open in the deferred queue will reach the
    owner, and alerting again would send it twice: the park closes. A failure
    whose retry was never queued (the pipeline swallows that) leaves it open."""
    import json as _json
    from types import SimpleNamespace

    from genesis.db.crud import deferred_work
    from genesis.outreach.types import OutreachStatus

    _force(monkeypatch, "live")
    rt = _rt(db)
    pid = await _cut_off_needs_user(db, dedup=f"k-queued-{queued}")

    async def _submit(request):
        if queued:
            await deferred_work.create(
                db,
                id=f"dw-{pid}",
                work_type="outreach_delivery",
                priority=50,
                payload_json=_json.dumps(
                    {
                        "topic": request.topic,
                        "category": request.category.value,
                        "signal_type": request.signal_type,
                    }
                ),
                deferred_at="2026-12-09T00:00:00+00:00",
                deferred_reason="telegram timeout",
                created_at="2026-12-09T00:00:00+00:00",
            )
        return SimpleNamespace(status=OutreachStatus.FAILED, error="telegram timeout")

    rt._outreach_pipeline.submit = _submit
    await run_resume_tick(rt, now=NOW)
    assert (await parks.get_by_id(db, pid))["status"] == ("cancelled" if queued else "needs_user")

