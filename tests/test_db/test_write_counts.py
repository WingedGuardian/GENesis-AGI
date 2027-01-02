"""Discards of other tasks' pending writes are counted and saved (#4511).

The shared connection's write-tracking instrument (``_txn_hold``) already names
every ROLLBACK, close or reconnect that discards another task's uncommitted
writes, in a log line kept about six days. These pin the durable count beside
it: one in-memory counter per process (``genesis.db.write_counts``), keyed by
(event, closer kind, writer origin), and its flush to
``shared_db_write_counts`` on a connection the flush owns, never the shared one.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import logging
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import aiosqlite
import pytest

from genesis.db import write_counts
from genesis.db.schema._tables import TABLES

MIGRATION = "20261231233353_shared_db_write_counts"
# One clock for a test and the code under test, so no assertion breaks at a UTC
# midnight between them (the house pattern, tests/test_routing/test_model_profiles.py).
_NOW = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)


class _FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):  # type: ignore[override]
        return _NOW if tz is not None else _NOW.replace(tzinfo=None)
TODAY = lambda: _NOW.strftime("%Y-%m-%d")  # noqa: E731


@pytest.fixture(autouse=True)
def _frozen_clock(monkeypatch):
    monkeypatch.setattr(write_counts, "datetime", _FrozenDatetime)


def _migration():
    return importlib.import_module(f"genesis.db.migrations.{MIGRATION}")


@pytest.fixture(autouse=True)
def _fresh_counts(monkeypatch):
    monkeypatch.delenv("GENESIS_DB_WRITE_COUNTS_DISABLED", raising=False)
    monkeypatch.setattr(write_counts, "enabled", lambda: True)
    write_counts._reset()
    yield
    write_counts._reset()


@pytest.fixture
async def dbfile(tmp_path):
    path = tmp_path / "genesis.db"
    async with aiosqlite.connect(str(path)) as db:
        await _migration().up(db)
        await db.commit()
    return path


async def _rows(path):
    async with aiosqlite.connect(str(path)) as db:
        cur = await db.execute(
            "SELECT day, process, event, closer, origin, events, rows, rows_upper_bound "
            "FROM shared_db_write_counts ORDER BY process, event, closer, origin"
        )
        return [tuple(r) for r in await cur.fetchall()]


# ── The counter ──────────────────────────────────────────────────────────


def test_records_add_up_per_key_and_take_empties_the_counter():
    write_counts.record("discarded", "rollback", "a:f", rows=2)
    write_counts.record("discarded", "rollback", "a:f", rows=3, upper=True)
    write_counts.record("discarded", "close", "a:f", rows=1)
    delta = write_counts.take()
    assert delta == {
        ("discarded", "rollback", "a:f"): [2, 5, 1],
        ("discarded", "close", "a:f"): [1, 1, 0],
    }
    assert write_counts.take() == {}


def test_a_delta_merged_back_adds_to_what_was_counted_since():
    write_counts.record("discarded", "rollback", "a:f", rows=2, upper=True)
    delta = write_counts.take()
    write_counts.record("discarded", "rollback", "a:f", rows=1)
    write_counts.merge_back(delta)
    assert write_counts.take() == {("discarded", "rollback", "a:f"): [2, 3, 1]}


def test_with_the_lever_off_nothing_is_counted(monkeypatch):
    monkeypatch.setattr(write_counts, "enabled", lambda: False)
    write_counts.prime_lever()
    write_counts.record("discarded", "rollback", "a:f", rows=2)
    assert write_counts.take() == {}


@pytest.mark.parametrize(
    ("env", "mode", "expected"),
    [
        (None, "on", True),
        (None, "off", False),
        ("1", "on", False),  # the environment switch wins
        (None, "sideways", False),  # an invalid value reads as off
        (None, True, True),  # unquoted `mode: on` parses as YAML-1.1 true
        (None, False, False),  # and `mode: off` as false
    ],
)
def test_the_lever_reads_the_setting_and_the_environment_switch(
    monkeypatch, tmp_path, env, mode, expected
):
    from genesis.db import write_counts_config as cfg

    monkeypatch.undo()  # the autouse fixture forced enabled(); read the real one
    if env is None:
        monkeypatch.delenv("GENESIS_DB_WRITE_COUNTS_DISABLED", raising=False)
    else:
        monkeypatch.setenv("GENESIS_DB_WRITE_COUNTS_DISABLED", env)
    path = tmp_path / "db_write_counts.yaml"
    import yaml

    path.write_text(yaml.safe_dump({"mode": mode}))
    monkeypatch.setattr(cfg, "_base_path", lambda: path)
    assert write_counts.enabled() is expected


def test_a_broken_setting_is_logged_once_until_it_changes(monkeypatch, tmp_path, caplog):
    """An MCP process reads the lever every 30 s: a broken file is logged once
    per change of state, not on every read."""
    from genesis.db import write_counts_config as cfg

    monkeypatch.undo()
    monkeypatch.delenv("GENESIS_DB_WRITE_COUNTS_DISABLED", raising=False)
    path = tmp_path / "db_write_counts.yaml"
    monkeypatch.setattr(cfg, "_base_path", lambda: path)
    cfg._last_problem = None
    path.write_text("mode: sideways\n")
    with caplog.at_level(logging.WARNING, logger=cfg.logger.name):
        for _ in range(3):
            assert write_counts.enabled() is False
        path.write_text("mode: 'on'\n")
        assert write_counts.enabled() is True
        path.write_text("mode: sideways\n")
        assert write_counts.enabled() is False
    assert [r.getMessage() for r in caplog.records].count(
        "db_write_counts has invalid mode 'sideways'; reading it as off"
    ) == 2


def test_a_missing_setting_file_reads_as_on(monkeypatch, tmp_path):
    from genesis.db import write_counts_config as cfg

    monkeypatch.undo()
    monkeypatch.delenv("GENESIS_DB_WRITE_COUNTS_DISABLED", raising=False)
    monkeypatch.setattr(cfg, "_base_path", lambda: tmp_path / "absent.yaml")
    assert write_counts.enabled() is True


def test_the_settings_validator_accepts_on_and_off_only():
    from genesis.mcp.health.settings import (
        _DOMAIN_REGISTRY,
        _DOMAIN_VALIDATORS,
        _validate_db_write_counts,
    )

    assert _DOMAIN_REGISTRY["db_write_counts"].config_filename == "db_write_counts.yaml"
    assert _DOMAIN_VALIDATORS["db_write_counts"] is _validate_db_write_counts
    assert _validate_db_write_counts({"mode": "on"}) == []
    assert _validate_db_write_counts({"mode": "off"}) == []
    assert _validate_db_write_counts({"mode": True})
    assert _validate_db_write_counts({"enabled": False})


def test_the_shipped_setting_is_on():
    import yaml

    from genesis.db import write_counts_config as cfg

    assert yaml.safe_load(cfg._base_path().read_text())["mode"] == "on"


# ── The table and its migration ──────────────────────────────────────────


def test_the_migration_builds_the_canonical_table():
    import inspect

    assert 'TABLES["shared_db_write_counts"]' in inspect.getsource(_migration())
    assert "PRIMARY KEY (day, process, event, closer, origin)" in " ".join(
        TABLES["shared_db_write_counts"].split()
    )


async def test_the_migration_runs_twice(tmp_path):
    async with aiosqlite.connect(str(tmp_path / "m.db")) as db:
        for _ in range(2):
            await _migration().up(db)
        await db.commit()
        cur = await db.execute("PRAGMA table_info(shared_db_write_counts)")
        cols = [r[1] for r in await cur.fetchall()]
    assert cols == [
        "day",
        "process",
        "event",
        "closer",
        "origin",
        "events",
        "rows",
        "rows_upper_bound",
    ]


# ── The flush ────────────────────────────────────────────────────────────


async def test_a_flush_writes_the_deltas_and_a_second_adds_to_them(dbfile):
    write_counts.record("discarded", "rollback", "a:f", rows=2)
    write_counts.record("unknown", "engine", "b:g", rows=1, upper=True)
    assert await write_counts.flush(dbfile, process="server") == 2
    write_counts.record("discarded", "rollback", "a:f", rows=4, upper=True)
    assert await write_counts.flush(dbfile, process="server") == 1
    day = TODAY()
    assert await _rows(dbfile) == [
        (day, "server", "discarded", "rollback", "a:f", 2, 6, 1),
        (day, "server", "unknown", "engine", "b:g", 1, 1, 1),
    ]


async def test_processes_are_kept_apart(dbfile):
    write_counts.record("discarded", "rollback", "a:f", rows=1)
    await write_counts.flush(dbfile, process="server")
    write_counts.record("discarded", "rollback", "a:f", rows=1)
    await write_counts.flush(dbfile, process="memory")
    assert [r[1] for r in await _rows(dbfile)] == ["memory", "server"]


async def test_an_empty_flush_opens_no_connection(dbfile, monkeypatch):
    from genesis.db import owned_write

    def _no_open(path):
        raise AssertionError("an empty flush opened a connection")

    monkeypatch.setattr(owned_write, "owned_connection_at", _no_open)
    assert await write_counts.flush(dbfile, process="server") == 0
    assert await _rows(dbfile) == []


async def test_with_the_lever_off_nothing_is_flushed(dbfile, monkeypatch):
    write_counts.record("discarded", "rollback", "a:f", rows=1)
    monkeypatch.setattr(write_counts, "enabled", lambda: False)
    assert await write_counts.flush(dbfile, process="server") == 0
    assert await _rows(dbfile) == []


async def test_a_failed_write_keeps_the_delta_and_the_next_flush_writes_it_once(
    dbfile, monkeypatch, caplog
):
    from genesis.db import owned_write

    real = owned_write._commit
    calls = []

    async def _fails_once(db):
        calls.append(1)
        if len(calls) == 1:
            raise OSError("disk full")
        await real(db)

    monkeypatch.setattr(owned_write, "_commit", _fails_once)
    write_counts.record("discarded", "rollback", "a:f", rows=2)
    with caplog.at_level(logging.WARNING, logger="genesis.db.write_counts"):
        assert await write_counts.flush(dbfile, process="server") is None
    assert await _rows(dbfile) == []
    assert "kept for the next flush" in caplog.text
    assert await write_counts.flush(dbfile, process="server") == 1
    assert await _rows(dbfile) == [(TODAY(), "server", "discarded", "rollback", "a:f", 1, 2, 0)]


async def test_a_failed_write_raises_when_asked_and_still_keeps_the_delta(dbfile, monkeypatch):
    from genesis.db import owned_write

    async def _fails(db):
        raise OSError("disk full")

    monkeypatch.setattr(owned_write, "_commit", _fails)
    write_counts.record("discarded", "rollback", "a:f", rows=2)
    with pytest.raises(OSError):
        await write_counts.flush(dbfile, process="server", reraise=True)
    assert write_counts.take() == {("discarded", "rollback", "a:f"): [1, 2, 0]}


async def test_a_flush_cancelled_before_its_commit_keeps_the_counts(dbfile, monkeypatch):
    from genesis.db import owned_write

    entered = asyncio.Event()

    async def _stalls(db):
        entered.set()
        await asyncio.sleep(3600)

    monkeypatch.setattr(owned_write, "_begin_immediate", _stalls)
    write_counts.record("discarded", "rollback", "a:f", rows=2)
    task = asyncio.create_task(write_counts.flush(dbfile, process="server"))
    await asyncio.wait_for(entered.wait(), 30)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert write_counts.take() == {("discarded", "rollback", "a:f"): [1, 2, 0]}


async def test_turning_the_lever_off_drops_the_counts_held(dbfile, monkeypatch):
    write_counts.record("discarded", "rollback", "a:f", rows=2)
    monkeypatch.setattr(write_counts, "enabled", lambda: False)
    assert await write_counts.flush(dbfile, process="server") == 0
    monkeypatch.setattr(write_counts, "enabled", lambda: True)
    assert await write_counts.flush(dbfile, process="server") == 0
    assert await _rows(dbfile) == []


def test_priming_reads_the_lever_so_a_count_does_not(monkeypatch):
    write_counts.prime_lever()  # the autouse fixture's lever: on
    calls = []

    def _lever():
        calls.append(1)
        return True

    monkeypatch.setattr(write_counts, "enabled", _lever)
    write_counts.record("discarded", "rollback", "a:f", rows=1)
    assert calls == []  # the count used the primed value
    assert write_counts.pending_events() == 1


async def test_a_busy_database_is_logged_as_a_deferral_not_a_warning(
    dbfile, monkeypatch, caplog
):
    from genesis.db import owned_write

    async def _busy(db):
        raise owned_write.WriteBusy("held through every retry")

    monkeypatch.setattr(owned_write, "_begin_immediate", _busy)
    write_counts.record("discarded", "rollback", "a:f", rows=2)
    with caplog.at_level(logging.INFO, logger="genesis.db.write_counts"):
        assert await write_counts.flush(dbfile, process="server") is None
    assert write_counts.pending_events() == 1
    assert [r.levelname for r in caplog.records] == ["INFO"]
    assert "deferred" in caplog.records[0].getMessage()


async def test_a_cancelled_flush_does_not_merge_back(dbfile, monkeypatch):
    """A cancel can land after COMMIT ran on the driver's thread, so the rows
    may be saved; merging back could count them twice."""
    from genesis.db import owned_write

    entered = asyncio.Event()

    async def _stalls(db):
        entered.set()
        await asyncio.sleep(3600)

    monkeypatch.setattr(owned_write, "_commit", _stalls)
    write_counts.record("discarded", "rollback", "a:f", rows=2)
    task = asyncio.create_task(write_counts.flush(dbfile, process="server"))
    await asyncio.wait_for(entered.wait(), 30)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert write_counts.take() == {}


async def test_two_overlapping_flushes_write_each_event_once(dbfile, monkeypatch):
    from genesis.db import owned_write

    real = owned_write._commit
    first_in = asyncio.Event()
    release = asyncio.Event()

    async def _first_waits(db):
        if not first_in.is_set():
            first_in.set()
            await release.wait()
        await real(db)

    monkeypatch.setattr(owned_write, "_commit", _first_waits)
    write_counts.record("discarded", "rollback", "a:f", rows=2)
    first = asyncio.create_task(write_counts.flush(dbfile, process="server"))
    await asyncio.wait_for(first_in.wait(), 30)
    write_counts.record("discarded", "rollback", "a:f", rows=3)
    second = asyncio.create_task(write_counts.flush(dbfile, process="server"))
    await asyncio.sleep(0.05)
    release.set()
    assert sorted(await asyncio.gather(first, second)) == [1, 1]
    assert await _rows(dbfile) == [(TODAY(), "server", "discarded", "rollback", "a:f", 2, 5, 0)]


async def test_a_flush_after_the_shared_connection_closed_writes(dbfile):
    from genesis.db.connection import get_db

    shared = await get_db(dbfile)
    await shared.execute("SELECT 1")
    await shared.close()
    write_counts.record("discarded", "close", "a:f", rows=1)
    assert await write_counts.flush(dbfile, process="server") == 1
    assert len(await _rows(dbfile)) == 1


async def test_a_missing_table_logs_once_at_info_and_keeps_the_delta(tmp_path, caplog):
    path = tmp_path / "old.db"
    async with aiosqlite.connect(str(path)) as db:
        await db.execute("CREATE TABLE other (x INTEGER)")
        await db.commit()
    write_counts.record("discarded", "rollback", "a:f", rows=2)
    with caplog.at_level(logging.INFO, logger="genesis.db.write_counts"):
        assert await write_counts.flush(path, process="server") is None
        assert await write_counts.flush(path, process="server") is None
    notes = [r for r in caplog.records if r.name == "genesis.db.write_counts"]
    assert len(notes) == 1 and notes[0].levelno == logging.INFO, notes
    assert "shared_db_write_counts" in notes[0].getMessage()
    assert write_counts.take() == {("discarded", "rollback", "a:f"): [1, 2, 0]}


async def test_a_flush_to_a_missing_database_creates_nothing(tmp_path):
    path = tmp_path / "nowhere" / "genesis.db"
    write_counts.record("discarded", "rollback", "a:f", rows=2)
    assert await write_counts.flush(path, process="server") is None
    assert not path.parent.exists()
    assert write_counts.take() == {("discarded", "rollback", "a:f"): [1, 2, 0]}


async def test_the_flush_never_touches_the_shared_connection(dbfile, monkeypatch):
    from genesis.db.connection import SerializedConnection

    async def _refuse(self, *a, **kw):
        raise AssertionError("the flush used a shared connection")

    monkeypatch.setattr(SerializedConnection, "execute", _refuse)
    monkeypatch.setattr(SerializedConnection, "commit", _refuse)
    write_counts.record("discarded", "rollback", "a:f", rows=1)
    assert await write_counts.flush(dbfile, process="server") == 1


# ── A flush with a time limit (shutdown, process exit) ───────────────────


async def test_a_bounded_flush_gives_up_at_its_limit_and_says_what_was_dropped(
    dbfile, monkeypatch, caplog
):
    from genesis.db import owned_write

    async def _stalls(db):
        await asyncio.sleep(3600)

    monkeypatch.setattr(owned_write, "_commit", _stalls)
    write_counts.record("discarded", "rollback", "a:f", rows=2)
    write_counts.record("discarded", "close", "b:g", rows=1)
    with caplog.at_level(logging.WARNING, logger="genesis.db.write_counts"):
        await asyncio.wait_for(write_counts.flush_within(dbfile, process="server", limit=0.2), 10)
    # The write was in flight when the limit hit: not back in memory, not confirmed saved.
    assert "0 event(s) left in memory and lost at exit; 2 were pending when it began" in caplog.text


@pytest.mark.parametrize("busy_ms", ["5000", "15000"])  # the server's, the MCP processes'
async def test_a_bounded_flush_holds_its_limit_against_a_real_lock(dbfile, monkeypatch, busy_ms):
    # Cancelling a flush cancels only the await: a BEGIN IMMEDIATE blocked on
    # the driver's thread waits out its busy_timeout. A real writer holds the
    # lock on a second connection for the whole run.
    import time

    monkeypatch.setenv("GENESIS_DB_BUSY_TIMEOUT_MS", busy_ms)
    write_counts.record("discarded", "rollback", "a:f", rows=2)
    async with aiosqlite.connect(str(dbfile)) as holder:
        # WAL, as every Genesis database is: in rollback-journal mode the
        # flush's own open fails fast and never reaches the lock wait.
        assert (await (await holder.execute("PRAGMA journal_mode=WAL")).fetchone())[0] == "wal"
        await holder.execute("BEGIN IMMEDIATE")
        started = time.monotonic()
        await write_counts.flush_within(dbfile, process="server", limit=1.0)
        elapsed = time.monotonic() - started
        await holder.rollback()
    # Loose on purpose (a paused runner adds wall time); without the short lock
    # wait this took 5 s or 15 s. The exact wait is pinned below.
    assert elapsed < 4.0, f"a 1 s limit took {elapsed:.2f} s"
    # Cancelled while waiting for the lock, before COMMIT was queued: kept.
    assert write_counts.pending_events() == 1


async def test_a_bounded_flush_uses_the_short_lock_wait(monkeypatch):
    seen = []

    async def _spy(db_path, *, process, reraise=False, lock_wait_ms=None):
        seen.append(lock_wait_ms)

    monkeypatch.setattr(write_counts, "flush", _spy)
    await write_counts.flush_within("/x", process="server")
    assert seen == [write_counts.FLUSH_LOCK_WAIT_MS] and write_counts.FLUSH_LOCK_WAIT_MS == 500


async def test_the_final_flush_waits_for_a_cancelled_flush_to_put_its_counts_back(
    dbfile, monkeypatch
):
    """The server's scheduled flush, cancelled at stop while its BEGIN waits on
    another writer, puts its counts back only after its cleanup; the final flush
    must not read the counter before that (it would find it empty and save
    nothing). One lock per loop orders them.

    The outside writer takes its lock only once the job has connected and
    reached BEGIN, so the job is cancelled while blocked at BEGIN (a lock held
    before the job connects would fail its connect instead)."""
    from genesis.db import owned_write

    at_begin = asyncio.Event()
    writer_locked = asyncio.Event()
    real_begin = owned_write._begin_immediate

    async def _begin(db):
        at_begin.set()
        await writer_locked.wait()
        await real_begin(db)

    monkeypatch.setattr(owned_write, "_begin_immediate", _begin)
    write_counts.record("discarded", "rollback", "a:f", rows=7)
    async with aiosqlite.connect(str(dbfile)) as holder:
        await holder.execute("PRAGMA journal_mode=WAL")
        await holder.commit()
        job = asyncio.create_task(
            write_counts.flush(dbfile, process="server", lock_wait_ms=write_counts.FLUSH_LOCK_WAIT_MS)
        )
        await asyncio.wait_for(at_begin.wait(), 10)  # the job holds the counts
        await holder.execute("BEGIN IMMEDIATE")
        writer_locked.set()
        await asyncio.sleep(0.1)  # the job's BEGIN now waits on the writer
        job.cancel()
        final = asyncio.create_task(write_counts.flush_within(dbfile, process="server"))
        await asyncio.sleep(0.3)
        await holder.rollback()  # the outside writer lets go
        await final
    with contextlib.suppress(asyncio.CancelledError):
        await job
    assert [(r[4], r[5], r[6]) for r in await _rows(dbfile)] == [("a:f", 1, 7)]
    assert write_counts.pending_events() == 0


def test_the_kill_switch_reaches_every_mcp_process():
    """An MCP process reads secrets.env only through its allowlists: _MCP_VARS for
    the session and shared-service processes, _external_file_keys for the
    external health and memory readers. A switch on neither list is inert there."""
    import ast
    from pathlib import Path

    import scripts.genesis_mcp_server as entry

    src = Path(entry.__file__).read_text()
    allowed: set[str] = set()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "_MCP_VARS" for t in node.targets
        ):
            allowed |= {e.value for e in node.value.elts if isinstance(e, ast.Constant)}
    assert allowed, "no _MCP_VARS set literal found"
    assert "GENESIS_DB_WRITE_COUNTS_DISABLED" in allowed
    for server in ("health", "memory"):
        assert "GENESIS_DB_WRITE_COUNTS_DISABLED" in entry._external_file_keys(server)


def test_a_count_never_reads_the_lever_and_a_flush_does(monkeypatch):
    calls = []

    def _lever():
        calls.append(1)
        return True

    monkeypatch.setattr(write_counts, "enabled", _lever)
    for _ in range(5):
        write_counts.record("discarded", "rollback", "a:f", rows=1)
    assert calls == []  # counting runs under the connection lock: no file read
    assert write_counts.pending_events() == 5  # unprimed, it counts
    asyncio.run(write_counts.flush("/nonexistent/genesis.db", process="server"))
    assert len(calls) == 1  # each flush reads it


async def test_a_bounded_flush_never_raises(tmp_path):
    write_counts.record("discarded", "rollback", "a:f", rows=2)
    await write_counts.flush_within(tmp_path / "nowhere" / "x.db", process="server", limit=1)


# ── The periodic flusher a session's MCP process runs ────────────────────


async def test_the_flusher_saves_on_its_interval_and_once_at_exit(dbfile):
    write_counts.record("discarded", "rollback", "a:f", rows=1)
    async with write_counts.flushing(dbfile, process="memory", interval=0.05):
        for _ in range(200):
            if await _rows(dbfile):
                break
            await asyncio.sleep(0.02)
        assert len(await _rows(dbfile)) == 1
        write_counts.record("discarded", "close", "a:f", rows=1)
    assert [r[3] for r in await _rows(dbfile)] == ["close", "rollback"]


async def test_the_flusher_opens_nothing_while_nothing_is_counted(dbfile, monkeypatch):
    from genesis.db import owned_write

    opened = []
    real = owned_write.owned_connection_at

    def _spy(path):
        opened.append(path)
        return real(path)

    monkeypatch.setattr(owned_write, "owned_connection_at", _spy)
    async with write_counts.flushing(dbfile, process="memory", interval=0.01):
        await asyncio.sleep(0.1)
    assert opened == []


async def test_the_flusher_exits_cleanly_and_leaves_no_task(dbfile):
    before = {t for t in asyncio.all_tasks() if t is not asyncio.current_task()}
    async with write_counts.flushing(dbfile, process="memory", interval=3600):
        pass
    after = {t for t in asyncio.all_tasks() if t is not asyncio.current_task()}
    assert not [t for t in after - before if not t.done()]


async def test_a_cancelled_lifespan_still_saves_its_counts(dbfile):
    """A lifespan task cancelled while open (asyncio's edge-triggered cancel)
    still runs its final flush, and the cancellation still reaches the caller."""
    entered = asyncio.Event()

    async def _run():
        async with write_counts.flushing(dbfile, process="memory", interval=3600):
            write_counts.record("discarded", "close", "a:f", rows=1)
            entered.set()
            await asyncio.sleep(30)

    task = asyncio.create_task(_run())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [r[3] for r in await _rows(dbfile)] == ["close"]


async def test_an_anyio_cancelled_lifespan_still_saves_its_counts(dbfile):
    """anyio's cancel scopes cancel every await inside them (level-triggered):
    the final flush is shielded from that, and the scope still reports the cancel."""
    import anyio

    with anyio.move_on_after(0.1) as scope:
        async with write_counts.flushing(dbfile, process="memory", interval=3600):
            write_counts.record("discarded", "close", "a:f", rows=1)
            await anyio.sleep(30)
    assert scope.cancelled_caught
    assert [r[3] for r in await _rows(dbfile)] == ["close"]


def test_mcp_processes_flush_every_30_seconds():
    """Claude Code ends a stdio MCP process with signals before any exit flush
    can run (spec AM-19), so the period bounds what a session end loses; every
    MCP process (the session servers and the shared HTTP service) takes the default."""
    import inspect

    assert write_counts.MCP_FLUSH_INTERVAL_S == 30.0
    default = inspect.signature(write_counts.flushing).parameters["interval"].default
    assert default == write_counts.MCP_FLUSH_INTERVAL_S


async def test_a_session_mcp_lifespan_flushes_at_exit(dbfile, monkeypatch):
    """Every session MCP server's lifespan is wrapped by the flusher, named
    after the server."""
    import scripts.genesis_mcp_server as entry

    monkeypatch.setattr(entry, "_DEFAULT_DB", dbfile)

    @contextlib.asynccontextmanager
    async def _inner(server):
        write_counts.record("discarded", "close", "a:f", rows=1)
        yield

    lifespan = entry._counting(_inner, "recon")
    async with lifespan(object()):
        pass
    assert [r[1] for r in await _rows(dbfile)] == ["recon"]


async def test_a_session_mcp_lifespan_takes_the_30_second_default(monkeypatch):
    """The stdio servers pass no interval, so they save every 30 s (spec AM-19)."""
    import scripts.genesis_mcp_server as entry

    seen = {}

    @contextlib.asynccontextmanager
    async def _spy(db_path, **kwargs):
        seen.update(kwargs)
        yield

    @contextlib.asynccontextmanager
    async def _inner(server):
        yield

    monkeypatch.setattr(write_counts, "flushing", _spy)
    async with entry._counting(_inner, "recon")(object()):
        pass
    assert seen == {"process": "recon"}


# ── Retention ────────────────────────────────────────────────────────────


async def test_rows_past_400_days_are_pruned_and_newer_ones_kept(dbfile):
    old = (_NOW - timedelta(days=401)).strftime("%Y-%m-%d")
    edge = (_NOW - timedelta(days=399)).strftime("%Y-%m-%d")
    async with aiosqlite.connect(str(dbfile)) as db:
        for day in (old, edge, TODAY()):
            await db.execute(
                "INSERT INTO shared_db_write_counts VALUES (?, 'server', 'discarded', "
                "'rollback', 'a:f', 1, 1, 0)",
                (day,),
            )
        await db.commit()
        assert await write_counts.prune_older_than(db) == 1
    assert sorted(r[0] for r in await _rows(dbfile)) == sorted([edge, TODAY()])


# ── Import order ─────────────────────────────────────────────────────────


def test_the_modules_import_in_a_fresh_interpreter_without_a_cycle():
    src = Path(__file__).resolve().parents[2] / "src"
    for first in ("genesis.db._txn_hold", "genesis.db.write_counts", "genesis.db.owned_write"):
        code = (
            f"import sys; sys.path.insert(0, {str(src)!r}); import {first}; "
            "import genesis.db.crud.board, genesis.db.connection, genesis.db.write_counts; "
            "assert genesis.db.connection.__file__.startswith(sys.path[0])"
        )
        done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        assert done.returncode == 0, (first, done.stderr)
