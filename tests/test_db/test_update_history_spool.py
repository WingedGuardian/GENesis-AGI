"""#6234: an update_history row survives a busy database.

The recorder spools the row first, retries the insert while another connection
holds the write lock, and leaves the row in the spool when the lock outlasts its
deadline; the drains write a spooled row exactly once and set aside one the
table refuses."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import threading
import uuid
from pathlib import Path

import aiosqlite
import pytest

from genesis.db import update_history_spool as spool


def _db(tmp_path: Path) -> Path:
    db_path = tmp_path / "data" / "genesis.db"
    db_path.parent.mkdir(parents=True)
    con = sqlite3.connect(db_path)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute(
        "CREATE TABLE update_history (id TEXT PRIMARY KEY, old_tag TEXT NOT NULL, "
        "new_tag TEXT NOT NULL, old_commit TEXT NOT NULL, new_commit TEXT NOT NULL, "
        "status TEXT NOT NULL CHECK (status IN ('success', 'failed', 'rolled_back', "
        "'conflicts_pending')), rollback_tag TEXT, failure_reason TEXT, "
        "degraded_subsystems TEXT, started_at TEXT NOT NULL, completed_at TEXT NOT NULL)"
    )
    con.commit()
    con.close()
    return db_path


def _row(**over) -> dict:
    row = {
        "id": str(uuid.uuid4()),
        "old_tag": "v1",
        "new_tag": "v2",
        "old_commit": "aaa",
        "new_commit": "bbb",
        "status": "success",
        "rollback_tag": None,
        "failure_reason": None,
        "degraded_subsystems": None,
        "started_at": "2026-12-29T01:00:00-05:00",
        "completed_at": "2026-12-29T06:07:30+00:00",
    }
    row.update(over)
    return row


def _rows(db_path: Path) -> list[tuple]:
    con = sqlite3.connect(db_path)
    try:
        return con.execute("SELECT id, status, completed_at FROM update_history").fetchall()
    finally:
        con.close()


def _hold_write_lock(db_path: Path):
    """Another writer holds the write lock (as the restarted server's open
    transaction did) until the test releases it, never for a stretch of time.
    Returns ``(release, stop)``: set ``release`` from inside the code under test
    (a progress callback) to free the lock there; ``stop()`` frees it and joins
    the holder. The holder's own 60 s bound only keeps a broken test from
    hanging the suite."""
    held, release = threading.Event(), threading.Event()

    def run() -> None:
        con = sqlite3.connect(db_path, isolation_level=None)
        con.execute("BEGIN IMMEDIATE")
        held.set()
        release.wait(60)
        con.execute("ROLLBACK")
        con.close()

    holder = threading.Thread(target=run, daemon=True)
    holder.start()
    assert held.wait(5)

    def stop() -> None:
        release.set()
        holder.join(10)

    return release, stop


def test_record_writes_the_row_and_leaves_no_spool_file(tmp_path):
    db_path = _db(tmp_path)
    row = _row()
    assert spool.record(db_path, row) == ("written", None)
    assert _rows(db_path) == [(row["id"], "success", row["completed_at"])]
    assert spool.pending(spool.spool_dir(db_path)) == []


def test_record_outlasts_a_lock_held_longer_than_one_attempt(tmp_path):
    """The #6234 case: a lock held past one short attempt (5 s before the fix)
    no longer loses the row."""
    db_path = _db(tmp_path)
    row = _row()
    release, stop = _hold_write_lock(db_path)
    try:
        # The lock goes only once record() has hit it and said it is retrying.
        outcome, path = spool.record(
            db_path, row, attempt_s=1.0, wait_s=15.0, progress=lambda msg: release.set()
        )
    finally:
        stop()
    assert (outcome, path) == ("written", None)
    assert [r[0] for r in _rows(db_path)] == [row["id"]]


def test_a_lock_past_the_deadline_leaves_the_row_spooled_and_a_drain_writes_it_once(tmp_path):
    db_path = _db(tmp_path)
    row = _row(status="rolled_back", failure_reason="health check failed")
    _, stop = _hold_write_lock(db_path)
    try:
        outcome, path = spool.record(db_path, row, attempt_s=1.0, wait_s=1.0)
    finally:
        stop()  # held through the whole record() call, released only now
    assert outcome == "spooled"
    assert path == spool.spool_dir(db_path) / f"{row['id']}.json"
    assert json.loads(path.read_text()) == row
    assert path.stat().st_mode & 0o777 == 0o600
    assert _rows(db_path) == []

    con = sqlite3.connect(db_path)
    try:
        assert spool.drain_sync(con, spool.spool_dir(db_path)) == (1, 0)
        assert spool.drain_sync(con, spool.spool_dir(db_path)) == (0, 0)
    finally:
        con.close()
    assert _rows(db_path) == [(row["id"], "rolled_back", row["completed_at"])]
    assert spool.counts(spool.spool_dir(db_path)) == {"waiting": 0, "bad": 0, "stuck": 0}


def test_a_spooled_row_already_in_the_table_only_loses_its_file(tmp_path):
    """A kill between the commit and the unlink leaves both: no duplicate."""
    db_path = _db(tmp_path)
    row = _row()
    assert spool.record(db_path, row)[0] == "written"
    spool.write(spool.spool_dir(db_path), row)
    con = sqlite3.connect(db_path)
    try:
        assert spool.drain_sync(con, spool.spool_dir(db_path)) == (0, 0)
    finally:
        con.close()
    assert len(_rows(db_path)) == 1
    assert spool.pending(spool.spool_dir(db_path)) == []


def test_a_row_the_table_refuses_is_set_aside_not_dropped(tmp_path):
    """A plain INSERT, not OR IGNORE: OR IGNORE would report a CHECK failure as
    nothing and the file would be deleted as written."""
    db_path = _db(tmp_path)
    sdir = spool.spool_dir(db_path)
    refused = spool.write(sdir, _row(status="not-a-status"))
    junk = sdir / f"{uuid.uuid4()}.json"
    junk.write_text("{not json")
    con = sqlite3.connect(db_path)
    try:
        assert spool.drain_sync(con, sdir) == (0, 2)
    finally:
        con.close()
    assert _rows(db_path) == []
    assert refused.with_name(refused.name + ".bad").exists()
    assert junk.with_name(junk.name + ".bad").exists()
    assert spool.counts(sdir) == {"waiting": 0, "bad": 2, "stuck": 0}


def test_no_table_removes_the_spool_file_as_before(tmp_path):
    db_path = tmp_path / "data" / "genesis.db"
    db_path.parent.mkdir(parents=True)
    sqlite3.connect(db_path).close()
    assert spool.record(db_path, _row()) == ("no_table", None)
    assert spool.pending(spool.spool_dir(db_path)) == []


def test_the_spool_sits_beside_its_own_database(tmp_path):
    assert spool.spool_dir(tmp_path / "x" / "genesis.db") == tmp_path / "x" / "update_history_spool"


async def test_the_async_drain_writes_through_the_callers_connection(tmp_path):
    db_path = _db(tmp_path)
    sdir = spool.spool_dir(db_path)
    good = _row()
    spool.write(sdir, good)
    spool.write(sdir, _row(status="not-a-status"))
    async with aiosqlite.connect(db_path) as db:
        assert await spool.drain(db, sdir) == (1, 1)
        assert await spool.drain(db, sdir) == (0, 0)
    assert [r[0] for r in _rows(db_path)] == [good["id"]]
    assert spool.counts(sdir) == {"waiting": 0, "bad": 1, "stuck": 0}


async def test_the_servers_drain_keeps_a_file_it_cannot_read_this_time(tmp_path, monkeypatch):
    """Round 2 (c5105958839), the server's own drain: a read error keeps the .json."""
    db_path = _db(tmp_path)
    sdir = spool.spool_dir(db_path)
    path = spool.write(sdir, _row(status="failed"))
    real = Path.read_bytes

    def emfile(self):
        if self == path:
            raise OSError(24, "Too many open files")
        return real(self)

    async with aiosqlite.connect(db_path) as db:
        with monkeypatch.context() as m:
            m.setattr(Path, "read_bytes", emfile)
            assert await spool.drain(db, sdir) == (0, 0)
        assert path.exists()
        assert await spool.drain(db, sdir) == (1, 0)


def test_the_drain_command_never_fails_its_caller(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(spool, "_DRAIN_TIMEOUT_S", 0.5)
    db_path = _db(tmp_path)
    spool.write(spool.spool_dir(db_path), _row())
    assert spool._main(["drain", str(db_path)]) == 0
    assert "Wrote 1 update_history row" in capsys.readouterr().out
    assert len(_rows(db_path)) == 1
    # Busy database: the file stays for the server's tick, exit still 0.
    spool.write(spool.spool_dir(db_path), _row())
    _, stop = _hold_write_lock(db_path)
    try:
        assert spool._main(["drain", str(db_path)]) == 0
    finally:
        stop()
    assert "not drained" in capsys.readouterr().err
    assert spool.counts(spool.spool_dir(db_path))["waiting"] == 1


@pytest.mark.parametrize(
    "row",
    [
        {"id": "x"},
        _row(id="not-a-uuid"),
        _row(old_tag=None),
    ],
)
def test_write_refuses_what_is_not_a_row(tmp_path, row):
    with pytest.raises(ValueError):
        spool.write(tmp_path / "s", row)


def _exists_late(monkeypatch, name: str, db_path: Path, row: dict) -> None:
    """The row is absent at the drain's check, then another writer commits it
    before the drain's INSERT: the race between the recorder and a drainer."""
    from genesis.db.crud import update_history

    real = getattr(update_history, name)
    calls = {"n": 0}

    def first_absent_then_written(con, row_id):
        calls["n"] += 1
        if calls["n"] == 1:
            other = sqlite3.connect(db_path)
            update_history.insert_row_sync(other, row)
            other.commit()
            other.close()
            return False
        return real(con, row_id)

    monkeypatch.setattr(update_history, name, first_absent_then_written)


def test_a_drain_that_loses_the_race_drops_the_file_never_sets_it_aside(tmp_path, monkeypatch):
    db_path = _db(tmp_path)
    sdir = spool.spool_dir(db_path)
    row = _row()
    spool.write(sdir, row)
    _exists_late(monkeypatch, "row_exists_sync", db_path, row)
    con = sqlite3.connect(db_path)
    try:
        assert spool.drain_sync(con, sdir) == (0, 0)
    finally:
        con.close()
    assert spool.counts(sdir) == {"waiting": 0, "bad": 0, "stuck": 0}
    assert len(_rows(db_path)) == 1


async def test_the_async_drain_that_loses_the_race_drops_the_file(tmp_path, monkeypatch):
    from genesis.db.crud import update_history

    db_path = _db(tmp_path)
    sdir = spool.spool_dir(db_path)
    row = _row()
    spool.write(sdir, row)
    calls = {"n": 0}
    real = update_history.row_exists

    async def first_absent_then_written(db, row_id):
        calls["n"] += 1
        if calls["n"] == 1:
            other = sqlite3.connect(db_path)
            update_history.insert_row_sync(other, row)
            other.commit()
            other.close()
            return False
        return await real(db, row_id)

    monkeypatch.setattr(update_history, "row_exists", first_absent_then_written)
    async with aiosqlite.connect(db_path) as db:
        assert await spool.drain(db, sdir) == (0, 0)
    assert spool.counts(sdir) == {"waiting": 0, "bad": 0, "stuck": 0}


def test_record_that_loses_the_race_to_a_drainer_reports_written(tmp_path, monkeypatch):
    db_path = _db(tmp_path)
    row = _row()
    _exists_late(monkeypatch, "row_exists_sync", db_path, row)
    assert spool.record(db_path, row) == ("written", None)
    assert spool.pending(spool.spool_dir(db_path)) == []


async def test_a_refused_row_never_leaves_the_shared_connection_holding_the_write_lock(tmp_path):
    """A CHECK-refused INSERT leaves the implicit transaction open; on the
    server's shared connection that would hold the lock every other process
    waits on (the #6234 failure class), so the drain commits it."""
    db_path = _db(tmp_path)
    sdir = spool.spool_dir(db_path)
    spool.write(sdir, _row(status="not-a-status"))
    async with aiosqlite.connect(db_path) as db:
        assert await spool.drain(db, sdir) == (0, 1)
        other = sqlite3.connect(db_path, timeout=0.5, isolation_level=None)
        try:
            other.execute("BEGIN IMMEDIATE")  # raises "database is locked" if still held
            other.execute("ROLLBACK")
        finally:
            other.close()


def test_a_file_that_cannot_be_parsed_at_all_is_set_aside_not_stuck(tmp_path):
    db_path = _db(tmp_path)
    sdir = spool.spool_dir(db_path)
    sdir.mkdir()
    deep = sdir / f"{uuid.uuid4()}.json"
    # Under the 64 KiB size limit, so it reaches the parser: RecursionError in json.
    deep.write_text("[" * 20_000 + "]" * 20_000)
    good = _row()
    spool.write(sdir, good)
    con = sqlite3.connect(db_path)
    try:
        assert spool.drain_sync(con, sdir) == (1, 1)
    finally:
        con.close()
    assert spool.counts(sdir) == {"waiting": 0, "bad": 1, "stuck": 0}


def test_a_crashed_write_leaves_no_temp_file_behind(tmp_path):
    import os
    import time

    db_path = _db(tmp_path)
    sdir = spool.spool_dir(db_path)
    sdir.mkdir()
    old = sdir / ".old.tmp"
    old.write_text("x")
    os.utime(old, (time.time() - 7200, time.time() - 7200))
    fresh = sdir / ".fresh.tmp"
    fresh.write_text("x")
    con = sqlite3.connect(db_path)
    try:
        spool.drain_sync(con, sdir)
    finally:
        con.close()
    assert not old.exists() and fresh.exists()


def test_text_sqlite_cannot_store_is_refused_or_set_aside_never_stuck(tmp_path):
    """A lone surrogate (an undecodable byte from the environment) survives
    JSON but makes every insert raise; it must never wedge the queue."""
    with pytest.raises(ValueError):
        spool.write(tmp_path / "s", _row(failure_reason="bad \udcff byte"))
    db_path = _db(tmp_path)
    sdir = spool.spool_dir(db_path)
    sdir.mkdir()
    poisoned = _row(failure_reason="bad byte")
    text = json.dumps(poisoned).replace("bad byte", "bad \\udcff byte")
    (sdir / f"{poisoned['id']}.json").write_text(text)
    good = _row()
    spool.write(sdir, good)
    con = sqlite3.connect(db_path)
    try:
        assert spool.drain_sync(con, sdir) == (1, 1)
    finally:
        con.close()
    assert [r[0] for r in _rows(db_path)] == [good["id"]]


def test_the_spool_is_never_picked_up_by_git(tmp_path):
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        ["git", "-C", str(root), "check-ignore", "-q", "data/update_history_spool/x.json"],
        capture_output=True,
    )
    assert result.returncode == 0


def test_a_busy_retry_reports_progress(tmp_path):
    db_path = _db(tmp_path)
    release, stop = _hold_write_lock(db_path)
    lines: list[str] = []

    def progress(msg: str) -> None:
        lines.append(msg)
        release.set()

    try:
        outcome, _ = spool.record(db_path, _row(), attempt_s=1.0, wait_s=15.0, progress=progress)
    finally:
        stop()
    assert outcome == "written"
    assert lines and "database busy" in lines[0]


async def test_the_drain_keeps_the_file_when_an_update_began_during_its_write(tmp_path):
    """c5100697048: the tick checked "no update" and then an update wrote its
    state and took its snapshot before this insert committed. A rollback restore
    would then erase the row, so the file stays until a later drain finds the
    row in a database no restore can replace."""
    db_path = _db(tmp_path)
    sdir = spool.spool_dir(db_path)
    row = _row()
    path = spool.write(sdir, row)
    async with aiosqlite.connect(db_path) as db:
        assert await spool.drain(db, sdir, keep=lambda: True) == (1, 0)
        assert spool.pending(sdir) == [path]
        # The rollback restored the pre-update snapshot: the row is gone again.
        await db.execute("DELETE FROM update_history")
        await db.commit()
        assert await spool.drain(db, sdir) == (1, 0)
        assert spool.pending(sdir) == []
    assert [r[0] for r in _rows(db_path)] == [row["id"]]


async def test_a_row_already_present_still_keeps_its_file_while_an_update_runs(tmp_path):
    db_path = _db(tmp_path)
    sdir = spool.spool_dir(db_path)
    row = _row()
    path = spool.write(sdir, row)
    async with aiosqlite.connect(db_path) as db:
        assert await spool.drain(db, sdir) == (1, 0)
        path = spool.write(sdir, row)
        assert await spool.drain(db, sdir, keep=lambda: True) == (0, 0)
        assert spool.pending(sdir) == [path]


def test_a_short_write_still_publishes_the_whole_row(tmp_path, monkeypatch):
    """c5100697055: os.write may write fewer bytes than asked."""
    import os

    real = os.write
    sdir = spool.spool_dir(_db(tmp_path))
    row = _row(status="failed", failure_reason="x" * 500)
    with monkeypatch.context() as m:
        m.setattr(os, "write", lambda fd, data: real(fd, bytes(data)[:7]))
        path = spool.write(sdir, row)
    assert spool.load(path) == row


def test_a_write_that_fails_partway_leaves_no_temp_file(tmp_path, monkeypatch):
    """A full disk or an I/O error after the temp file exists removes it: the
    drain's own sweep reaps only temps older than an hour."""
    import os

    sdir = spool.spool_dir(_db(tmp_path))

    def broken(fd):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as m:
        m.setattr(os, "fsync", broken)
        with pytest.raises(OSError):
            spool.write(sdir, _row(status="failed"))
    assert list(sdir.iterdir()) == []


def test_a_file_the_drain_cannot_read_this_time_is_kept_not_set_aside(tmp_path, monkeypatch):
    """Round 2 (c5105958839): a read error (EMFILE) is not malformed content;
    the next drain writes the row."""
    db_path = _db(tmp_path)
    sdir = spool.spool_dir(db_path)
    path = spool.write(sdir, _row(status="failed"))
    real = Path.read_bytes

    def emfile(self):
        if self == path:
            raise OSError(24, "Too many open files")
        return real(self)

    con = sqlite3.connect(db_path)
    try:
        with monkeypatch.context() as m:
            m.setattr(Path, "read_bytes", emfile)
            assert spool.drain_sync(con, sdir) == (0, 0)
        assert path.exists()
        assert spool.drain_sync(con, sdir) == (1, 0)
    finally:
        con.close()
    assert not path.exists()


def test_a_row_waiting_far_longer_than_any_drain_counts_as_stuck(tmp_path):
    import os
    import time

    sdir = spool.spool_dir(_db(tmp_path))
    old = spool.write(sdir, _row(status="failed"))
    spool.write(sdir, _row(status="failed"))
    when = time.time() - spool._STUCK_S - 60
    os.utime(old, (when, when))
    assert spool.counts(sdir) == {"waiting": 2, "bad": 0, "stuck": 1}


def test_a_long_reason_the_recorder_writes_is_one_the_drain_loads(tmp_path):
    """c5100697064: a conflict list can make failure_reason longer than 64 KiB;
    the writer and the loader share one bound."""
    sdir = spool.spool_dir(_db(tmp_path))
    row = _row(status="conflicts_pending", failure_reason="conflicts: " + "a/b.py " * 20_000)
    path = spool.write(sdir, row)
    assert path.stat().st_size > 64 * 1024
    assert spool.load(path) == row


def test_write_refuses_a_row_past_the_bound_and_leaves_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(spool, "_MAX_FILE_BYTES", 1024)
    sdir = spool.spool_dir(_db(tmp_path))
    with pytest.raises(ValueError):
        spool.write(sdir, _row(failure_reason="x" * 2000))
    assert not sdir.exists() or list(sdir.iterdir()) == []


def test_a_row_too_large_to_spool_is_still_inserted(tmp_path, monkeypatch):
    monkeypatch.setattr(spool, "_MAX_FILE_BYTES", 1024)
    db_path = _db(tmp_path)
    row = _row(status="failed", failure_reason="x" * 2000)
    assert spool.record(db_path, row) == ("written", None)
    assert [r[0] for r in _rows(db_path)] == [row["id"]]
