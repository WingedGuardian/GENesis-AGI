"""The weekly full integrity check runs off the shared connection (#6191).

Spec 2026-12-28-status-reads-off-shared-connection D-5, A-7, AM-2: the scan reads the
database on its own read-only connection in a worker thread; a checked verdict alarms,
an undecided scan is a job failure, the 30-minute stop also warns, and a shutdown ends
the scan within 5 s.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from tests.test_db.test_integrity import _index_swapped_db
from tests.test_surplus.test_scheduler import _make_scheduler


def _weekly_file(path, rows: int = 10) -> None:
    import sqlite3

    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, a TEXT)")
        conn.executemany("INSERT INTO t(a) VALUES (?)", [(f"v{i:06d}",) for i in range(rows)])
        conn.execute("CREATE INDEX ia ON t(a)")


@pytest.fixture()
def weekly(tmp_path, monkeypatch):
    """Isolated quarantine markers, and the job's record_success/record_failure."""
    from genesis.db import integrity
    from genesis.surplus.jobs import runners

    monkeypatch.setattr(integrity, "genesis_home", lambda: tmp_path / "home")
    monkeypatch.setattr(integrity, "last_ok_path", lambda: tmp_path / "last_ok.json")
    outcome: dict[str, list] = {"success": [], "failure": []}
    monkeypatch.setattr(runners, "record_success", lambda job: outcome["success"].append(job))
    monkeypatch.setattr(
        runners, "record_failure", lambda job, detail: outcome["failure"].append((job, detail))
    )
    return outcome


async def _alarms(db) -> int:
    cur = await db.execute("SELECT COUNT(*) FROM observations WHERE type = 'db_integrity_failure'")
    return (await cur.fetchone())[0]


async def _warnings(db) -> list[tuple[str, bool]]:
    cur = await db.execute(
        "SELECT priority, content FROM observations WHERE type = 'db_integrity_unfinished'"
    )
    return [(row[0], "not checked" in row[1]) for row in await cur.fetchall()]


async def test_a_weekly_scan_holds_no_lock_on_the_shared_connection(file_db, weekly, monkeypatch):
    """A-7: with the scan held open, a query on the shared connection returns."""
    import threading

    from genesis.db import integrity

    entered, release = threading.Event(), threading.Event()
    real = integrity._stopping_handler

    def held(*args):
        handler = real(*args)

        def wrapped() -> int:
            if not entered.is_set():
                entered.set()
                release.wait(30)
            return handler()

        return wrapped

    monkeypatch.setattr(integrity, "_stopping_handler", held)
    sched, _ = _make_scheduler(file_db)
    sched._event_bus = AsyncMock()
    job = asyncio.create_task(sched.run_db_integrity_check())
    try:
        assert await asyncio.to_thread(entered.wait, 10), (
            "the scan never started on its own connection"
        )
        rows = await asyncio.wait_for(
            file_db.execute_fetchall("SELECT COUNT(*) FROM observations"), timeout=5
        )
        assert rows and not job.done()
    finally:
        release.set()
    await asyncio.wait_for(job, timeout=30)
    assert weekly["success"] == ["db_integrity_check"] and weekly["failure"] == []


async def test_a_failing_weekly_scan_alarms_and_never_quarantines(db, tmp_path, weekly):
    from genesis.db import integrity

    damaged = tmp_path / "damaged.db"
    _index_swapped_db(damaged)
    object.__setattr__(db, "_db_path", damaged)
    sched, _ = _make_scheduler(db)
    sched._event_bus = AsyncMock()
    await sched.run_db_integrity_check()
    assert await _alarms(db) == 1
    assert sched._event_bus.emit.await_count == 1
    assert not integrity.quarantine_path().exists()
    assert not integrity.last_ok_path().exists()


@pytest.mark.parametrize(
    "detail",
    [
        "integrity_check returned no rows",
        "integrity_check could not complete (SQLITE_CORRUPT): database disk image is malformed",
    ],
)
async def test_a_checked_failure_alarms(db, tmp_path, weekly, monkeypatch, detail):
    """AM-2: an empty result and an error that proves corruption both alarm."""
    from genesis.db import integrity

    checked = tmp_path / "checked.db"
    _weekly_file(checked)
    object.__setattr__(db, "_db_path", checked)
    monkeypatch.setattr(
        integrity,
        "integrity_check",
        lambda *_a, **_k: integrity.IntegrityResult(
            False, detail, checked_fingerprint={"st_ino": 1}
        ),
    )
    sched, _ = _make_scheduler(db)
    sched._event_bus = AsyncMock()
    await sched.run_db_integrity_check()
    assert await _alarms(db) == 1
    assert weekly["failure"] == []


@pytest.mark.parametrize(
    "detail",
    [
        "integrity_check could not complete (SQLITE_BUSY): database is locked",
        "integrity_check could not complete (SQLITE_IOERR): disk I/O error",
        "database identity changed repeatedly during integrity_check; integrity is indeterminate",
    ],
)
async def test_an_indeterminate_scan_is_a_job_failure_without_an_alarm(
    db, tmp_path, weekly, monkeypatch, detail
):
    from genesis.db import integrity

    checked = tmp_path / "checked.db"
    _weekly_file(checked)
    object.__setattr__(db, "_db_path", checked)
    monkeypatch.setattr(
        integrity, "integrity_check", lambda *_a, **_k: integrity.IntegrityResult(False, detail)
    )
    sched, _ = _make_scheduler(db)
    sched._event_bus = AsyncMock()
    await sched.run_db_integrity_check()
    assert await _alarms(db) == 0
    assert await _warnings(db) == []
    assert weekly["failure"] == [("db_integrity_check", detail)]


async def test_a_scan_past_its_time_limit_is_a_job_failure_and_a_warning(
    db, tmp_path, weekly, monkeypatch
):
    """AM-2: the 30-minute stop is a job failure with its reason, no alarm; it also
    leaves a warning observation each time (owner ruling d2e6a483)."""
    from genesis.db import integrity

    checked = tmp_path / "checked.db"
    _weekly_file(checked, rows=20_000)
    object.__setattr__(db, "_db_path", checked)
    monkeypatch.setattr(integrity, "WEEKLY_MAX_SECONDS", 0)
    sched, _ = _make_scheduler(db)
    sched._event_bus = AsyncMock()
    await sched.run_db_integrity_check()
    assert await _alarms(db) == 0
    sched._event_bus.emit.assert_not_called()
    assert weekly["failure"] == [("db_integrity_check", "stopped after 0 min")]
    assert await _warnings(db) == [("high", True)]


async def test_a_stop_that_is_not_the_time_limit_leaves_no_warning(
    db, tmp_path, weekly, monkeypatch
):
    from genesis.db import integrity

    checked = tmp_path / "checked.db"
    _weekly_file(checked)
    object.__setattr__(db, "_db_path", checked)
    monkeypatch.setattr(
        integrity,
        "integrity_check",
        lambda *_a, **_k: integrity.IntegrityResult(
            False, "integrity_check interrupted (shutdown)", stopped_by="shutdown"
        ),
    )
    sched, _ = _make_scheduler(db)
    sched._event_bus = AsyncMock()
    await sched.run_db_integrity_check()
    assert await _warnings(db) == []
    assert [job for job, _ in weekly["failure"]] == ["db_integrity_check"]


async def test_a_shutdown_during_the_scan_stops_its_thread(db, tmp_path, weekly, monkeypatch):
    """A-7: the job runs under the scheduler; SurplusScheduler.stop() mid-scan
    cancels it (APScheduler's shutdown), and the scan's thread ends within 5 s.
    APScheduler then reports the cancel as a job error, as for every cron job (PC-2)."""
    import threading
    import time

    from apscheduler.triggers.date import DateTrigger

    from genesis.db import integrity

    checked = tmp_path / "checked.db"
    _weekly_file(checked, rows=20_000)
    object.__setattr__(db, "_db_path", checked)
    entered, finished = threading.Event(), threading.Event()
    real_handler, real_check = integrity._stopping_handler, integrity.integrity_check

    def slow(*args):
        handler = real_handler(*args)

        def wrapped() -> int:
            entered.set()
            time.sleep(0.2)  # unstopped, the scan would run far past 5 s
            return handler()

        return wrapped

    def tracked(*args, **kwargs):
        try:
            return real_check(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(integrity, "_stopping_handler", slow)
    monkeypatch.setattr(integrity, "integrity_check", tracked)
    sched, _ = _make_scheduler(db)
    sched._event_bus = AsyncMock()
    sched._scheduler.start()
    sched._scheduler.add_job(
        sched.run_db_integrity_check, DateTrigger(datetime.now(UTC)), id="weekly_under_test"
    )
    try:
        assert await asyncio.to_thread(entered.wait, 10), "the job never started its scan"
    finally:
        await sched.stop()
    assert await asyncio.to_thread(finished.wait, 5), "the scan kept running after shutdown"
    assert weekly == {"success": [], "failure": []}  # the job itself records nothing


async def test_a_quarantined_database_is_not_scanned_weekly(db, tmp_path, weekly, monkeypatch):
    from genesis.db import integrity

    checked = tmp_path / "checked.db"
    _weekly_file(checked)
    integrity.quarantine_database(checked, source="test", detail="corrupt")
    object.__setattr__(db, "_db_path", checked)
    scanned = []
    monkeypatch.setattr(integrity, "integrity_check", lambda *a, **k: scanned.append(a))
    sched, _ = _make_scheduler(db)
    sched._event_bus = AsyncMock()
    await sched.run_db_integrity_check()
    assert scanned == []
    # The shared connection refuses a quarantined file too, so the alarm is
    # checked on the event bus rather than by a query.
    sched._event_bus.emit.assert_not_called()
    assert [job for job, _ in weekly["failure"]] == ["db_integrity_check"]


async def test_an_in_memory_connection_is_not_scanned(db, weekly, monkeypatch):
    from genesis.db import integrity

    scanned = []
    monkeypatch.setattr(integrity, "integrity_check", lambda *a, **k: scanned.append(a))
    sched, _ = _make_scheduler(db)
    sched._event_bus = AsyncMock()
    await sched.run_db_integrity_check()
    assert scanned == []
    assert weekly["success"] == ["db_integrity_check"]


async def test_the_weekly_pass_of_an_in_memory_connection_records_nothing(
    db, tmp_path, monkeypatch
):
    """The last-pass record names the file the job's connection checked; the
    test scheduler's in-memory connection has none, so nothing is recorded."""
    record = tmp_path / "last_ok.json"
    monkeypatch.setattr("genesis.db.integrity.last_ok_path", lambda: record)
    sched, _ = _make_scheduler(db)
    sched._event_bus = AsyncMock()
    await sched.run_db_integrity_check()
    assert not record.exists()


async def test_the_weekly_pass_records_the_connections_own_file(db, tmp_path, monkeypatch):
    import json

    record = tmp_path / "last_ok.json"
    monkeypatch.setattr("genesis.db.integrity.last_ok_path", lambda: record)
    checked = tmp_path / "checked.db"
    _weekly_file(checked)
    object.__setattr__(db, "_db_path", checked)
    sched, _ = _make_scheduler(db)
    sched._event_bus = AsyncMock()
    await sched.run_db_integrity_check()
    rec = json.loads(record.read_text())
    assert rec["source"] == "weekly"
    # A healthy file raises no alarm.
    sched._event_bus.emit.assert_not_called()
    assert await _alarms(db) == 0
    assert rec["db_path"] == str(checked.resolve())
