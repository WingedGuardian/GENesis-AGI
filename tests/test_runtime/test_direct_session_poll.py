"""Tests for the direct-session poll loop's periodic stale-claim recovery.

idx 42: ``recover_stale_claims`` ran only once at startup; the poll loop never
re-ran it, so a claim younger than the 120s floor at a fast restart stayed
``claimed`` forever. The loop must re-run recovery periodically (~60s).
"""

from __future__ import annotations

import asyncio
import contextlib

import pytest

from genesis.db.crud import direct_session_queue as dsq
from genesis.runtime.init import direct_session as ds_init


class _FakeRunner:
    """Saturated runner: forces the poll loop to skip claiming, isolating the
    recovery path (recovery runs BEFORE the capacity check)."""

    _MAX_CONCURRENT = 1

    def active_count(self) -> int:
        return 99


@pytest.mark.asyncio
async def test_poll_loop_reruns_recovery_periodically(db, monkeypatch):
    call_count = {"n": 0}
    real = dsq.recover_stale_claims

    async def _counting(conn, max_age_s: int = 120, **kw):
        call_count["n"] += 1
        return await real(conn, max_age_s=max_age_s, **kw)

    monkeypatch.setattr("genesis.db.crud.direct_session_queue.recover_stale_claims", _counting)
    # Make the loop spin fast and recover every iteration.
    monkeypatch.setattr(ds_init, "_POLL_INTERVAL_S", 0.001)
    monkeypatch.setattr(ds_init, "_RECOVERY_EVERY_N_POLLS", 1)

    task = asyncio.create_task(ds_init._direct_session_poll(_FakeRunner(), db))
    await asyncio.sleep(0.05)  # allow the startup call + several loop iterations
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task

    # 1 startup call + >=1 in-loop call. The bug (recovery only at startup)
    # would leave this at exactly 1.
    assert call_count["n"] >= 2


@pytest.mark.asyncio
async def test_poll_loop_recovery_resets_stale_claim(db, monkeypatch):
    """A stale claim left after the startup pass is recovered by the loop."""
    monkeypatch.setattr(ds_init, "_POLL_INTERVAL_S", 0.001)
    monkeypatch.setattr(ds_init, "_RECOVERY_EVERY_N_POLLS", 1)

    qid = await dsq.enqueue(db, prompt="stuck")
    await dsq.claim_next(db)
    # Backdate the claim well past the 120s floor.
    await db.execute(
        "UPDATE direct_session_queue SET claimed_at = ? WHERE id = ?",
        ("2000-01-01T00:00:00+00:00", qid),
    )
    await db.commit()

    task = asyncio.create_task(ds_init._direct_session_poll(_FakeRunner(), db))
    await asyncio.sleep(0.05)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task

    row = await dsq.get_by_id(db, qid)
    assert row["status"] == "pending"
    assert row["claimed_at"] is None


class _SpawningRunner:
    """A runner with free slots that records every spawn."""

    _MAX_CONCURRENT = 4

    def __init__(self, *, fail: bool = False) -> None:
        self.spawned: list[str] = []
        self._fail = fail

    def active_count(self) -> int:
        return 0

    async def spawn(self, request) -> str:
        if self._fail:
            raise RuntimeError("could not start")
        sid = f"sess-{len(self.spawned) + 1}"
        self.spawned.append(sid)
        return sid


async def _spin(runner, db, qid: str, settled: tuple[str, ...]) -> None:
    """Run the loop until the row reaches a settled status (or 5 s), then a few
    more polls so recovery gets its chances."""
    task = asyncio.create_task(ds_init._direct_session_poll(runner, db))
    for _ in range(500):
        await asyncio.sleep(0.01)
        if (await dsq.get_by_id(db, qid))["status"] in settled:
            break
    await asyncio.sleep(0.05)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_a_started_session_whose_dispatch_write_fails_never_runs_twice(db, monkeypatch):
    """The session is already running: the row is neither marked failed nor
    re-pended by recovery (even with its claim long stale), and the write is
    retried until it lands."""
    monkeypatch.setattr(ds_init, "_POLL_INTERVAL_S", 0.001)
    monkeypatch.setattr(ds_init, "_RECOVERY_EVERY_N_POLLS", 1)
    real = dsq.mark_dispatched
    failures = {"left": 5}

    async def flaky(conn, queue_id, session_id):
        if failures["left"] > 0:
            failures["left"] -= 1
            # Time passes: the claim is now old enough for recovery to take.
            await conn.execute(
                "UPDATE direct_session_queue SET claimed_at = ? WHERE id = ?",
                ("2000-01-01T00:00:00+00:00", queue_id),
            )
            await conn.commit()
            raise RuntimeError("database is locked")
        await real(conn, queue_id, session_id)

    monkeypatch.setattr(dsq, "mark_dispatched", flaky)
    qid = await dsq.enqueue(db, prompt="once")
    runner = _SpawningRunner()
    await _spin(runner, db, qid, ("dispatched", "failed"))

    assert runner.spawned == ["sess-1"]
    row = await dsq.get_by_id(db, qid)
    assert row["status"] == "dispatched"
    assert row["session_id"] == "sess-1"


@pytest.mark.asyncio
async def test_a_session_that_never_started_is_still_marked_failed(db, monkeypatch):
    monkeypatch.setattr(ds_init, "_POLL_INTERVAL_S", 0.001)
    qid = await dsq.enqueue(db, prompt="broken")
    await _spin(_SpawningRunner(fail=True), db, qid, ("failed",))
    row = await dsq.get_by_id(db, qid)
    assert row["status"] == "failed"
