"""The orphan count is served from a daily cache, refreshed off the shared connection.

``orphan_stats`` probes ``memory_links`` twice per memory. The health snapshot
used to run it on the shared connection about once a minute (the host Guardian
probes the health endpoint every check), where on a busy disk it ran for minutes
and blocked every statement queued behind it.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta

import aiosqlite
import pytest

from genesis.memory import health as health_mod


def _ts(days_ago: int) -> str:
    return (datetime.now(UTC) - timedelta(days=days_ago)).isoformat()


@pytest.fixture(autouse=True)
def _reset_orphan_state():
    health_mod._reset_orphan_state()
    yield
    health_mod._reset_orphan_state()


async def _file_db(path):
    from genesis.db.connection import SerializedConnection
    from genesis.db.schema import create_all_tables

    conn = await aiosqlite.connect(str(path))
    conn.row_factory = aiosqlite.Row
    await create_all_tables(conn)
    for mid, days in (("m1", 30), ("m2", 14), ("m3", 1), ("m4", 20)):
        await conn.execute(
            "INSERT INTO memory_metadata (memory_id, created_at) VALUES (?, ?)", (mid, _ts(days))
        )
    await conn.execute(
        "INSERT INTO memory_links (source_id, target_id, link_type, strength, created_at) "
        "VALUES ('m4', 'm3', 'related_to', 0.5, ?)",
        (_ts(0),),
    )
    await conn.commit()
    return SerializedConnection(conn)


class _Recording:
    """Wraps a connection and records each statement run on it."""

    def __init__(self, real):
        self._real = real
        self.executed: list[str] = []

    async def execute(self, sql, *args, **kw):
        self.executed.append(sql)
        return await self._real.execute(sql, *args, **kw)

    def __getattr__(self, name):
        return getattr(self._real, name)


def _capture(monkeypatch) -> list:
    scheduled: list = []

    def _capture_and_close(coro, **kw):
        scheduled.append(coro)
        coro.close()

    monkeypatch.setattr(health_mod, "tracked_task", _capture_and_close)
    return scheduled


def test_scan_counts_like_the_live_query_and_opens_read_only(tmp_path):
    path = tmp_path / "s.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE memory_metadata (memory_id TEXT, created_at TEXT)")
    conn.execute("CREATE TABLE memory_links (source_id TEXT, target_id TEXT)")
    conn.executemany(
        "INSERT INTO memory_metadata VALUES (?, ?)",
        [("m1", _ts(30)), ("m2", _ts(14)), ("m3", _ts(1)), ("m4", _ts(20))],
    )
    conn.execute("INSERT INTO memory_links VALUES ('m4', 'm3')")
    conn.commit()
    conn.close()
    before = path.stat().st_mtime_ns

    result = health_mod._scan_orphan_stats(str(path))

    assert result == {"total_memories": 4, "orphans": 2, "orphan_pct": 50.0}
    assert path.stat().st_mtime_ns == before


def test_scan_reports_an_error_instead_of_raising(tmp_path):
    result = health_mod._scan_orphan_stats(str(tmp_path / "missing.db"))
    assert "error" in result


@pytest.mark.asyncio()
async def test_before_the_first_refresh_it_is_pending_and_runs_nothing_on_the_shared_connection(
    tmp_path, monkeypatch
):
    """Inside the boot delay: no refresh is scheduled and no orphan SQL runs."""
    db = await _file_db(tmp_path / "p.db")
    try:
        scheduled = _capture(monkeypatch)
        rec = _Recording(db)
        result = await health_mod.orphan_stats_cached(rec)
        assert result == {"pending": True}
        assert scheduled == []
        assert not any("memory_links" in sql for sql in rec.executed)
    finally:
        await db.close()


@pytest.mark.asyncio()
async def test_a_due_refresh_is_scheduled_once_and_never_runs_on_the_shared_connection(
    tmp_path, monkeypatch
):
    db = await _file_db(tmp_path / "d.db")
    try:
        scheduled = _capture(monkeypatch)
        health_mod._orphan_next_due = 0.0
        rec = _Recording(db)
        await asyncio.gather(
            health_mod.orphan_stats_cached(rec), health_mod.orphan_stats_cached(rec)
        )
        assert len(scheduled) == 1
        assert not any("memory_links" in sql for sql in rec.executed)
        # In flight: a later call schedules nothing more.
        await health_mod.orphan_stats_cached(rec)
        assert len(scheduled) == 1
    finally:
        await db.close()


@pytest.mark.asyncio()
async def test_a_successful_refresh_is_served_for_a_day(tmp_path):
    db = await _file_db(tmp_path / "ok.db")
    try:
        path = str(tmp_path / "ok.db")
        health_mod._orphan_refresh_in_flight = True
        before = health_mod.time.monotonic()
        await health_mod._refresh_orphan_stats(path)

        assert health_mod._orphan_refresh_in_flight is False
        assert health_mod._orphan_next_due >= before + health_mod._ORPHAN_TTL_S
        result = await health_mod.orphan_stats_cached(db)
        assert result["orphans"] == 2
        assert result["total_memories"] == 4
        assert result["orphan_pct"] == 50.0
        assert result["computed_at"]
    finally:
        await db.close()


@pytest.mark.asyncio()
async def test_a_failed_refresh_keeps_the_last_result_and_retries_in_an_hour(tmp_path):
    health_mod._orphan_cache = {"total_memories": 9, "orphans": 1, "orphan_pct": 11.11}
    health_mod._orphan_refresh_in_flight = True
    before = health_mod.time.monotonic()
    await health_mod._refresh_orphan_stats(str(tmp_path / "missing.db"))

    assert health_mod._orphan_refresh_in_flight is False
    assert health_mod._orphan_cache == {"total_memories": 9, "orphans": 1, "orphan_pct": 11.11}
    due_in = health_mod._orphan_next_due - before
    assert health_mod._ORPHAN_RETRY_S <= due_in < health_mod._ORPHAN_TTL_S


@pytest.mark.asyncio()
async def test_a_failed_first_refresh_serves_the_error_so_the_snapshot_reads_degraded(
    tmp_path,
):
    health_mod._orphan_refresh_in_flight = True
    await health_mod._refresh_orphan_stats(str(tmp_path / "missing.db"))
    assert "error" in health_mod._orphan_cache


@pytest.mark.asyncio()
async def test_the_kill_switch_stops_the_refresh(tmp_path, monkeypatch):
    db = await _file_db(tmp_path / "k.db")
    try:
        monkeypatch.setenv("GENESIS_ORPHAN_STATS_DISABLED", "1")
        scheduled = _capture(monkeypatch)
        health_mod._orphan_next_due = 0.0
        result = await health_mod.orphan_stats_cached(db)
        assert scheduled == []
        assert result == {"pending": True, "disabled": True}
    finally:
        await db.close()


_ENDLESS = (
    "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 10000000000) "
    "SELECT count(*) FROM c WHERE ? IS NOT NULL"
)


def _endless_db(tmp_path, monkeypatch) -> str:
    path = tmp_path / "c.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE memory_metadata (memory_id TEXT, created_at TEXT)")
    conn.commit()
    conn.close()
    monkeypatch.setattr(health_mod, "_ORPHAN_COUNT_SQL", _ENDLESS)
    return str(path)


def test_a_cancel_set_before_the_count_starts_still_stops_it(tmp_path, monkeypatch):
    """The event is sticky: set before any statement, the count never runs on."""
    path = _endless_db(tmp_path, monkeypatch)
    cancel = threading.Event()
    cancel.set()
    started = time.monotonic()
    result = health_mod._scan_orphan_stats(path, 7, cancel)
    assert result == {"error": "cancelled"}
    assert time.monotonic() - started < 5


@pytest.mark.asyncio()
async def test_cancelling_the_refresh_stops_the_running_count(tmp_path, monkeypatch):
    """At shutdown asyncio.run cancels tasks and then waits for worker threads;
    the cancelled refresh stops its count so the thread ends at once."""
    path = _endless_db(tmp_path, monkeypatch)
    entered, finished = threading.Event(), threading.Event()
    real_scan = health_mod._scan_orphan_stats

    def _tracked(*args):
        entered.set()
        try:
            return real_scan(*args)
        finally:
            finished.set()

    monkeypatch.setattr(health_mod, "_scan_orphan_stats", _tracked)
    health_mod._orphan_refresh_in_flight = True
    task = asyncio.create_task(health_mod._refresh_orphan_stats(path))
    assert await asyncio.to_thread(entered.wait, 5), "the count never started"
    await asyncio.sleep(0.2)  # land the cancel inside the endless statement

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await asyncio.to_thread(finished.wait, 5), "the count kept running after cancel"
    assert health_mod._orphan_refresh_in_flight is False


@pytest.mark.asyncio()
async def test_cancellation_while_resolving_the_path_releases_the_flag(empty_db, monkeypatch):
    async def _cancel(_db):
        raise asyncio.CancelledError()

    monkeypatch.setattr(health_mod, "_main_db_path", _cancel)
    health_mod._orphan_next_due = 0.0
    with pytest.raises(asyncio.CancelledError):
        await health_mod.orphan_stats_cached(empty_db)
    assert health_mod._orphan_refresh_in_flight is False


@pytest.mark.asyncio()
async def test_the_memory_health_snapshot_uses_the_cache(tmp_path, monkeypatch):
    """The health snapshot no longer runs the orphan query on its connection."""
    from genesis.observability.snapshots.memory_health import memory_health

    db = await _file_db(tmp_path / "mh.db")
    try:
        _capture(monkeypatch)
        rec = _Recording(db)
        result = await memory_health(rec)
        assert result["orphans"] == {"pending": True}
        assert not any("NOT EXISTS" in sql for sql in rec.executed)
    finally:
        await db.close()
