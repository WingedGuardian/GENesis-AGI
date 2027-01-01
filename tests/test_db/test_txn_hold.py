"""A write transaction held open on a shared connection is named in the log.

In WAL mode the connection inside a write transaction holds the database's
writer slot until it commits; every other process that writes meanwhile waits
and gives up after its busy_timeout. These pin that a long gap between the
opening write and the commit is logged with WHO opened it, that a short one is
not, and that the instrument can never break the write path.

Time is a fake clock (``_txn_hold._clock``), advanced between statements, the
way a stalled event loop or slow work would hold the transaction open.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
import types

import aiosqlite
import pytest

from genesis.db import _txn_hold
from genesis.db.connection import SerializedConnection
from genesis.env import sqlite_txn_hold_ms

LOGGER = "genesis.db._txn_hold"


class _Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t

    def advance(self, ms: float) -> None:
        self.t += ms / 1000


@pytest.fixture
def clock(monkeypatch):
    c = _Clock()
    monkeypatch.setattr(_txn_hold, "_clock", c)
    monkeypatch.delenv("GENESIS_SQLITE_TXN_HOLD_MS", raising=False)
    _txn_hold._reset()
    yield c
    _txn_hold._reset()


@pytest.fixture
async def sconn(tmp_path, clock):
    conn = await aiosqlite.connect(str(tmp_path / "hold.db"))
    sc = SerializedConnection(conn)
    await sc.execute("CREATE TABLE t (x INTEGER)")
    await sc.commit()
    yield sc
    with contextlib.suppress(Exception):
        await sc.close()


def _held_lines(caplog):
    return [r.getMessage() for r in caplog.records if r.name == LOGGER]


async def _write_then_hold(sc, clock, ms, *, close="commit"):
    await sc.execute("INSERT INTO t VALUES (1)")  # opens the implicit transaction
    clock.advance(ms)
    await (sc.commit() if close == "commit" else sc.rollback())


async def test_a_long_held_transaction_names_its_opener(sconn, clock, caplog, monkeypatch):
    from genesis.util import loop_health

    monkeypatch.setattr(loop_health, "_last_lagging_monotonic", None)  # no lag seen
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        await _write_then_hold(sconn, clock, 6500)
    lines = _held_lines(caplog)
    assert len(lines) == 1, lines
    line = lines[0]
    assert line.startswith("sqlite txn held: 6500ms opened_by=INSERT INTO t VALUES (1)")
    # The origin is the first caller outside genesis.db: this test.
    assert f"via {__name__}:_write_then_hold" in line
    assert "closed_by=COMMIT" in line
    assert line.endswith("loop_lag=no")


async def test_a_hold_overlapping_loop_lag_is_marked(sconn, clock, caplog, monkeypatch):
    """Under a stalled loop the opener is a bystander; the line must say so."""
    from genesis.util import loop_health

    monkeypatch.setattr(loop_health, "_last_lagging_monotonic", __import__("time").monotonic())
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        await _write_then_hold(sconn, clock, 4000)
    (line,) = _held_lines(caplog)
    assert line.endswith("loop_lag=yes")


async def test_an_async_with_write_is_credited_to_its_caller_not_the_driver(sconn, clock, caplog):
    async def job():
        async with sconn.execute("INSERT INTO t VALUES (3) RETURNING x") as cur:
            await cur.fetchall()
        clock.advance(2000)
        await sconn.commit()

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        await job()
    (line,) = _held_lines(caplog)
    assert "aiosqlite" not in line.split(" task=")[0], line
    assert f"via {__name__}:job" in line


async def test_closing_with_a_transaction_open_reports_the_hold(sconn, clock, caplog):
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        await sconn.execute("INSERT INTO t VALUES (4)")
        clock.advance(3000)
        await sconn.close()
    (line,) = _held_lines(caplog)
    assert "closed_by=<close>" in line


async def test_site_is_the_crud_function_and_origin_is_its_caller(sconn, clock, caplog):
    """Through a crud layer, `site` names the crud function and `origin` the
    business code above it, which is the one worth fixing."""
    crud_globals = {"__name__": "genesis.db.crud.fake_store"}
    exec(  # noqa: S102 - builds a function whose module is a crud module
        "async def insert_row(db):\n    await db.execute('INSERT INTO t VALUES (2)')\n",
        crud_globals,
    )
    insert_row = crud_globals["insert_row"]

    async def business_job():
        await insert_row(sconn)
        clock.advance(3000)
        await sconn.commit()

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        await business_job()
    (line,) = _held_lines(caplog)
    assert "at genesis.db.crud.fake_store:insert_row via " in line
    assert f"via {__name__}:business_job" in line


async def test_a_short_transaction_is_not_logged(sconn, clock, caplog):
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        await _write_then_hold(sconn, clock, 999)
    assert _held_lines(caplog) == []


async def test_a_rollback_closes_it_too(sconn, clock, caplog):
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        await _write_then_hold(sconn, clock, 2000, close="rollback")
    (line,) = _held_lines(caplog)
    assert "closed_by=ROLLBACK" in line


async def test_reads_outside_a_transaction_are_not_tracked(sconn, clock, caplog):
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        await sconn.execute_fetchall("SELECT * FROM t")
        clock.advance(10_000)
        await sconn.execute_fetchall("SELECT * FROM t")
    assert _held_lines(caplog) == []
    assert sconn._txn_hold.opened_at is None


async def test_zero_turns_it_off(sconn, clock, caplog, monkeypatch):
    monkeypatch.setenv("GENESIS_SQLITE_TXN_HOLD_MS", "0")
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        await _write_then_hold(sconn, clock, 60_000)
    assert _held_lines(caplog) == []


def test_threshold_parsing(monkeypatch):
    monkeypatch.delenv("GENESIS_SQLITE_TXN_HOLD_MS", raising=False)
    assert sqlite_txn_hold_ms() == 1000
    monkeypatch.setenv("GENESIS_SQLITE_TXN_HOLD_MS", "250")
    assert sqlite_txn_hold_ms() == 250
    monkeypatch.setenv("GENESIS_SQLITE_TXN_HOLD_MS", "junk")
    assert sqlite_txn_hold_ms() == 1000


async def test_repeats_are_rate_limited_but_a_much_longer_hold_is_not(sconn, clock, caplog):
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        await _write_then_hold(sconn, clock, 2000)
        await _write_then_hold(sconn, clock, 2500)  # within 60 s, < 2x: suppressed
        await _write_then_hold(sconn, clock, 5000)  # >= 2x the last logged: logged
    lines = _held_lines(caplog)
    assert [line.split("ms ", 1)[0] for line in lines] == [
        "sqlite txn held: 2000",
        "sqlite txn held: 5000",
    ]
    assert lines[1].endswith("(+1 suppressed)")


async def test_a_broken_instrument_never_breaks_the_write(sconn, clock, monkeypatch):
    def _boom(_sql):
        raise RuntimeError("label failure")

    monkeypatch.setattr(_txn_hold, "sql_label", _boom)
    await _write_then_hold(sconn, clock, 5000)
    rows = await sconn.execute_fetchall("SELECT COUNT(*) FROM t")
    assert rows[0][0] == 1, "the write must commit even when the tracker raises"


# ── Whose pending writes a rollback took (#4511) ─────────────────────────
#
# The connection is locked per statement, so one task's ROLLBACK between
# another task's write and its COMMIT discards that write. These pin that the
# log names both sides, with no duration threshold, and stays quiet when a task
# only undoes its own writes or when the pending writes are committed.

WRITES = "sqlite pending writes of other tasks: "


def _write_records(caplog, level=logging.WARNING):
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == LOGGER and r.levelno == level and r.getMessage().startswith(WRITES)
    ]


async def _as_task(name, fn, *args):
    return await asyncio.create_task(fn(*args), name=name)


async def victim_writes(sc, rows=1):
    for _ in range(rows):
        await sc.execute("INSERT INTO t VALUES (1)")


async def culprit_rolls_back(sc):
    await sc.rollback()


async def _count(sc):
    return (await sc.execute_fetchall("SELECT COUNT(*) FROM t"))[0][0]


async def test_a_rollback_over_another_tasks_write_names_both(sconn, caplog):
    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _as_task("victim", victim_writes, sconn)
        await _as_task("culprit", culprit_rolls_back, sconn)
    (line,) = _write_records(caplog)
    assert line == (
        f"{WRITES}outcome=discarded by=ROLLBACK at {__name__}:culprit_rolls_back "
        f"via {__name__}:culprit_rolls_back task=culprit; theirs: 1 row(s) task=victim "
        f"first=INSERT INTO t VALUES (1) at {__name__}:victim_writes via {__name__}:victim_writes"
    )
    assert await _count(sconn) == 0, "the fixture did not lose the write"


async def test_a_live_writers_pending_row_is_named_and_its_commit_still_returns(sconn, caplog):
    """The #4511 shape: the writer is between its write and its COMMIT when
    another task rolls back; its COMMIT then returns normally."""
    go = asyncio.Event()
    wrote = asyncio.Event()

    async def writes_waits_commits(sc):
        await sc.execute("INSERT INTO t VALUES (1)")
        wrote.set()
        await go.wait()
        await sc.commit()

    with caplog.at_level(logging.INFO, logger=LOGGER):
        victim = asyncio.create_task(writes_waits_commits(sconn), name="victim")
        await asyncio.wait_for(wrote.wait(), 30)
        await _as_task("culprit", culprit_rolls_back, sconn)
        go.set()
        await victim
    (line,) = _write_records(caplog)
    assert "outcome=discarded by=ROLLBACK " in line
    assert "task=culprit; theirs: 1 row(s) task=victim " in line
    assert await _count(sconn) == 0


def test_a_finished_task_is_never_the_same_task_as_a_later_one(monkeypatch):
    """A finished task's address is reused by later tasks (measured: 20 tasks
    run one after another used 3 addresses), so a writer is remembered by weak
    reference: once its task is gone it matches no later task, whatever
    address that one sits at."""

    class Task:
        def get_name(self):
            return "stand-in"

    running = [Task()]
    monkeypatch.setattr(_txn_hold.asyncio, "current_task", lambda: running[-1])
    writer, name = _txn_hold._task()
    assert writer() is running[-1] and name == "stand-in"
    assert _txn_hold._same_task(writer, _txn_hold._task()[0])

    running[0] = Task()  # the writer's task is gone; a later one runs
    later = _txn_hold._task()[0]
    assert writer() is None
    assert not _txn_hold._same_task(writer, later)
    assert not _txn_hold._same_task(later, writer)
    assert _txn_hold._same_task(None, None) and not _txn_hold._same_task(None, later)


async def test_a_task_rolling_back_its_own_writes_is_not_logged(sconn, caplog):
    async def writes_then_rolls_back(sc):
        await victim_writes(sc)
        await sc.rollback()

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _as_task("alone", writes_then_rolls_back, sconn)
    assert _write_records(caplog) == []


async def test_a_commit_by_another_task_is_not_logged(sconn, caplog):
    async def commits(sc):
        await sc.commit()

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _as_task("victim", victim_writes, sconn)
        await _as_task("other", commits, sconn)
        await _as_task("culprit", culprit_rolls_back, sconn)  # nothing is pending now
    assert _write_records(caplog) == []
    assert await _count(sconn) == 1


async def test_a_statement_that_changed_no_row_is_not_reported(sconn, caplog):
    async def updates_nothing(sc):
        await sc.execute("UPDATE t SET x = 2 WHERE x = -1")
        assert sc._conn.in_transaction, "the fixture opened no transaction"

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _as_task("victim", updates_nothing, sconn)
        await _as_task("culprit", culprit_rolls_back, sconn)
    assert _write_records(caplog) == []


async def test_several_writers_are_each_named_with_their_rows(sconn, caplog):
    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _as_task("first", victim_writes, sconn, 2)
        await _as_task("second", victim_writes, sconn, 3)
        await _as_task("culprit", culprit_rolls_back, sconn)
    (line,) = _write_records(caplog)
    theirs = line.split("; theirs: ", 1)[1]
    assert theirs.startswith("2 row(s) task=first first=INSERT INTO t VALUES (1) at ")
    assert "; 3 row(s) task=second first=INSERT INTO t VALUES (1) at " in theirs


async def test_returning_rows_read_by_a_later_fetch_are_credited_to_their_writer(sconn, caplog):
    """A ``... RETURNING`` statement's rows are counted only when its cursor is
    exhausted, in the fetch, after the statement's own observation."""

    async def writes_and_reads_back(sc):
        cur = await sc.execute("INSERT INTO t VALUES (7) RETURNING x")
        assert await cur.fetchall() == [(7,)]

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _as_task("victim", writes_and_reads_back, sconn)
        await _as_task("culprit", culprit_rolls_back, sconn)
    (line,) = _write_records(caplog)
    assert (
        f"theirs: 1 row(s) task=victim first=INSERT INTO t VALUES (7) RETURNING x "
        f"at {__name__}:writes_and_reads_back"
    ) in line


async def test_only_a_fetch_that_counted_written_rows_reads_the_change_counter(sconn, monkeypatch):
    """A fetch runs outside the connection's lock. Reading the counter there
    would take the rows of a statement another task ran meanwhile, so only a
    fetch that made its own cursor's row count grow does: a read never, a
    plain write never (its rows were counted when it ran), whatever its text."""
    credited = []
    monkeypatch.setattr(
        _txn_hold.TxnHoldTracker,
        "credit_fetch",
        lambda _self, *args: credited.append((args[1], args[3])),
    )
    await sconn.execute("INSERT INTO t VALUES (1)")
    cur = await sconn.execute("SELECT x FROM t")
    assert await cur.fetchall() == [(1,)]
    cur = await sconn.execute("SELECT 'RETURNING' AS returning_count")
    assert await cur.fetchall() == [("RETURNING",)]
    cur = await sconn.execute("INSERT INTO t VALUES (-1) /* RETURNING x */")
    assert await cur.fetchall() == []
    cur = await sconn.execute("UPDATE t SET x = x WHERE x = -2 RETURNING x")
    assert await cur.fetchall() == []
    assert credited == []
    cur = await sconn.execute("INSERT INTO t VALUES (2), (3) RETURNING x")
    assert await cur.fetchone() == (2,)
    assert credited == []  # not exhausted yet: nothing is counted
    assert await cur.fetchall() == [(3,)]
    assert await cur.fetchall() == []
    assert credited == [("INSERT INTO t VALUES (2), (3) RETURNING x", 2)]
    await sconn.rollback()


async def test_rows_standing_before_a_failed_row_are_credited(sconn, caplog):
    async def writes_until_one_fails(sc):
        await sc.execute("CREATE TABLE u (y INTEGER PRIMARY KEY)")
        with pytest.raises(sqlite3.IntegrityError):
            await sc.executemany("INSERT INTO u VALUES (?)", [(1,), (2,), (1,)])

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _as_task("victim", writes_until_one_fails, sconn)
        await _as_task("culprit", culprit_rolls_back, sconn)
    (line,) = _write_records(caplog)
    assert "theirs: up to 2 row(s) task=victim first=INSERT INTO u VALUES (?) " in line


async def test_closing_over_another_tasks_write_is_a_discard(sconn, caplog):
    async def closes(sc):
        await sc.close()

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _as_task("victim", victim_writes, sconn)
        await _as_task("culprit", closes, sconn)
    (line,) = _write_records(caplog)
    assert line.startswith(f"{WRITES}outcome=discarded by=<close> at ")
    assert "task=culprit; theirs: 1 row(s) task=victim " in line


@pytest.mark.parametrize("reconnect_works", [True, False])
async def test_a_reconnect_over_another_tasks_write_is_a_discard(
    tmp_path, clock, caplog, reconnect_works
):
    path = str(tmp_path / "reconnect.db")
    opened = []

    async def reconnect():
        if not reconnect_works:
            raise OSError("no new connection")
        opened.append(await aiosqlite.connect(path))
        return opened[-1]

    async def hits_the_lock_limit(shared):
        with pytest.raises(sqlite3.OperationalError):
            await shared._handle_lock_error(sqlite3.OperationalError("database is locked"))

    try:
        opened.append(await aiosqlite.connect(path))
        sc = SerializedConnection(opened[0], reconnect_fn=reconnect)
        object.__setattr__(sc, "_max_errors", 1)
        await sc.execute("CREATE TABLE t (x INTEGER)")
        await sc.commit()
        with caplog.at_level(logging.INFO, logger=LOGGER):
            await _as_task("victim", victim_writes, sc)
            await _as_task("culprit", hits_the_lock_limit, sc)
        (line,) = _write_records(caplog)
        assert line.startswith(f"{WRITES}outcome=discarded by=<reconnect> at ")
        assert "task=culprit; theirs: 1 row(s) task=victim " in line
        if reconnect_works:
            assert await _count(sc) == 0
    finally:
        for c in opened:
            with contextlib.suppress(Exception):
                await c.close()


async def test_an_ending_that_is_neither_commit_nor_rollback_says_unknown(sconn, caplog):
    """A statement SQLite answers by rolling the whole transaction back ends
    it without a ROLLBACK: the line says so and names the statement."""
    await sconn.execute("CREATE TABLE u (y INTEGER PRIMARY KEY)")
    await sconn.execute("INSERT INTO u VALUES (1)")
    await sconn.commit()

    async def conflict_rolls_everything_back(sc):
        with pytest.raises(sqlite3.IntegrityError):
            await sc.execute("INSERT OR ROLLBACK INTO u VALUES (1)")
        assert not sc._conn.in_transaction, "the fixture's conflict left the transaction open"

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _as_task("victim", victim_writes, sconn)
        await _as_task("other", conflict_rolls_everything_back, sconn)
    (line,) = _write_records(caplog)
    assert line.startswith(f"{WRITES}outcome=unknown by=INSERT OR ROLLBACK INTO u VALUES (1) at ")
    assert "task=other; theirs: 1 row(s) task=victim " in line
    assert await _count(sconn) == 0


async def test_a_script_commits_what_was_pending_before_it_runs(sconn, caplog):
    """``executescript`` commits a pending transaction first. A transaction the
    script then leaves open is a new one: the committed rows are not carried
    into it, so rolling it back reports nothing."""

    async def runs_a_script_then_rolls_back(sc):
        await sc.executescript("BEGIN;")
        assert sc._conn.in_transaction, "the fixture's script left no transaction open"
        await sc.rollback()

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _as_task("victim", victim_writes, sconn)
        await _as_task("other", runs_a_script_then_rolls_back, sconn)
    assert _write_records(caplog) == []
    assert await _count(sconn) == 1, "the fixture's script did not commit the pending write"


async def test_releasing_the_outermost_savepoint_is_a_commit(sconn, caplog):
    async def opens_a_savepoint(sc):
        await sc.execute("SAVEPOINT outer_mark")

    async def releases_it(sc):
        await sc.execute("RELEASE outer_mark")
        assert not sc._conn.in_transaction, "the fixture's release did not end the transaction"

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _as_task("other", opens_a_savepoint, sconn)
        await _as_task("victim", victim_writes, sconn)
        await _as_task("other", releases_it, sconn)
    assert _write_records(caplog) == []
    assert await _count(sconn) == 1


async def test_a_commit_that_failed_and_left_no_transaction_is_reported(sconn, caplog, monkeypatch):
    """SQLite rolls the transaction back on some COMMIT errors (a full disk, an
    I/O error): the COMMIT raises and nothing is open after it."""

    async def commit_fails(sc):
        driver = sc._conn

        async def rolled_back_by_the_error():
            await driver.rollback()
            raise sqlite3.OperationalError("disk I/O error")

        with monkeypatch.context() as patched:
            patched.setattr(driver, "commit", rolled_back_by_the_error)
            with pytest.raises(sqlite3.OperationalError):
                await sc.commit()

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _as_task("victim", victim_writes, sconn)
        await _as_task("committer", commit_fails, sconn)
    (line,) = _write_records(caplog)
    assert line.startswith(f"{WRITES}outcome=unknown by=COMMIT at ")
    assert "task=committer; theirs: 1 row(s) task=victim " in line
    assert await _count(sconn) == 0, "the fixture's failed commit kept the row"


@pytest.mark.parametrize(
    ("closer", "found_by", "lines"),
    [
        ("COMMIT", "read", 0),
        ("ROLLBACK", "read", 1),
        ("COMMIT", "write", 0),
        ("ROLLBACK", "write", 1),
    ],
)
async def test_a_cancelled_closer_is_settled_by_the_next_operation_and_named(
    clock, caplog, closer, found_by, lines
):
    """A COMMIT or ROLLBACK cancelled mid-run still runs on the worker thread,
    ahead of the next operation. That operation, a read that finds no
    transaction or a write that opens a new one, settles what was pending and
    is not blamed for it. Fed to the tracker directly: the cancellation has to
    land between the worker starting the closer and its coroutine resuming."""
    tracker = _txn_hold.TxnHoldTracker()

    async def writes():
        tracker.observe(False, "SELECT 1", changes=0)
        tracker.observe(True, "INSERT INTO t VALUES (1)", changes=1)

    async def is_cancelled():
        tracker.observe(True, closer, cancelled=True, changes=1)

    async def comes_next():
        if found_by == "read":
            tracker.observe(False, "SELECT 1", changes=1)
        else:  # its own row, in a new transaction, which it then rolls back
            tracker.observe(True, "INSERT INTO t VALUES (2)", changes=2)
            tracker.observe(False, "ROLLBACK", changes=2)

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _as_task("victim", writes)
        await _as_task("closer", is_cancelled)
        await _as_task("bystander", comes_next)
    found = _write_records(caplog)
    assert len(found) == lines, found
    if lines:
        assert found[0].startswith(
            f"{WRITES}outcome=discarded by=ROLLBACK (cancelled) at (cancelled) "
            "via (cancelled) task=closer; theirs: 1 row(s) task=victim "
        )


async def test_writers_past_the_limit_are_counted_in_the_line(sconn, caplog, monkeypatch):
    monkeypatch.setattr(_txn_hold, "_MAX_WRITERS", 1)
    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _as_task("first", victim_writes, sconn)
        await _as_task("second", victim_writes, sconn, 2)
        await _as_task("culprit", culprit_rolls_back, sconn)
    (line,) = _write_records(caplog)
    assert "theirs: 1 row(s) task=first " in line
    assert "task=second" not in line
    assert line.endswith(" (+2 row(s) past the first 1 writers, by task second)")


async def test_repeated_discards_drop_to_info_and_are_counted(sconn, clock, caplog):
    async def one_loss():
        await _as_task("victim", victim_writes, sconn)
        await _as_task("culprit", culprit_rolls_back, sconn)

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await one_loss()
        await one_loss()  # the same pair within 60 s: logged at INFO
        clock.advance(61_000)
        await one_loss()
    warnings = _write_records(caplog)
    assert len(warnings) == 2, warnings
    assert "more at INFO" not in warnings[0]
    assert warnings[1].endswith(" (+1 more at INFO since the last warning)")
    assert len(_write_records(caplog, logging.INFO)) == 1


async def test_a_different_writer_is_not_folded_into_an_earlier_warning(sconn, clock, caplog):
    """The rate limit is per (who ended it, whose writes): a loss with another
    origin is a WARNING of its own."""

    async def another_writer(sc):
        await sc.execute("INSERT INTO t VALUES (2)")

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _as_task("victim", victim_writes, sconn)
        await _as_task("culprit", culprit_rolls_back, sconn)
        await _as_task("victim", another_writer, sconn)
        await _as_task("culprit", culprit_rolls_back, sconn)
    assert len(_write_records(caplog)) == 2


async def test_the_hold_threshold_does_not_switch_the_writes_line_off(sconn, caplog, monkeypatch):
    monkeypatch.setenv("GENESIS_SQLITE_TXN_HOLD_MS", "0")
    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _as_task("victim", victim_writes, sconn)
        await _as_task("culprit", culprit_rolls_back, sconn)
    assert len(_write_records(caplog)) == 1


async def test_a_broken_write_attribution_never_breaks_the_rollback(sconn, monkeypatch):
    def _boom(_sql):
        raise RuntimeError("verb failure")

    # A context, so a failure here leaves the fixture able to close its connection.
    with monkeypatch.context() as patched:
        patched.setattr(_txn_hold, "_verb", _boom)
        patched.setattr(_txn_hold, "_callers", _boom)
        await _as_task("victim", victim_writes, sconn)
        await _as_task("culprit", culprit_rolls_back, sconn)
    assert await _count(sconn) == 0
    assert not sconn._conn.in_transaction


async def test_a_rollback_sent_as_a_statement_is_reported_too(sconn, caplog):
    async def rolls_back_by_statement(sc):
        await sc.execute("ROLLBACK")

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _as_task("victim", victim_writes, sconn)
        await _as_task("culprit", rolls_back_by_statement, sconn)
    (line,) = _write_records(caplog)
    assert line.startswith(f"{WRITES}outcome=discarded by=ROLLBACK at ")
    assert "task=culprit; theirs: 1 row(s) task=victim " in line


async def test_the_first_operation_on_a_connection_is_credited(tmp_path, clock, caplog):
    """The counter is read when the connection is wrapped, so rows it changed
    before that are nobody's and the first write through it is its writer's."""
    raw = await aiosqlite.connect(str(tmp_path / "first.db"))
    try:
        await raw.execute("CREATE TABLE t (x INTEGER)")
        await raw.execute("INSERT INTO t VALUES (0)")
        await raw.commit()
        sc = SerializedConnection(raw)
        with caplog.at_level(logging.INFO, logger=LOGGER):
            await _as_task("victim", victim_writes, sc)
            await _as_task("culprit", culprit_rolls_back, sc)
        (line,) = _write_records(caplog)
        assert "theirs: 1 row(s) task=victim " in line
    finally:
        with contextlib.suppress(Exception):
            await raw.close()


async def test_a_failed_statement_sqlite_undid_is_not_credited(sconn, caplog):
    """A single statement that fails is undone whole, but its trigger has
    already moved the change counter: nothing of it is pending."""

    async def fails_after_its_trigger_ran(sc):
        await sc.execute("CREATE TABLE u (y INTEGER UNIQUE)")
        await sc.execute("CREATE TABLE audit (y INTEGER)")
        await sc.execute(
            "CREATE TRIGGER u_ai AFTER INSERT ON u BEGIN INSERT INTO audit VALUES (new.y); END"
        )
        before = sc._conn.total_changes
        with pytest.raises(sqlite3.IntegrityError):
            await sc.execute("INSERT INTO u VALUES (1), (1)")
        assert sc._conn.total_changes > before, "the fixture's trigger did not move the counter"
        assert sc._conn.in_transaction

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _as_task("victim", fails_after_its_trigger_ran, sconn)
        await _as_task("culprit", culprit_rolls_back, sconn)
    assert _write_records(caplog) == []


async def test_rows_past_the_limit_are_reported_when_every_named_writer_is_the_closer(
    sconn, caplog, monkeypatch
):
    """The named writers are all the closer's own, but rows past the limit may
    be another task's: the line says so and does not stay silent."""
    monkeypatch.setattr(_txn_hold, "_MAX_WRITERS", 1)
    go = asyncio.Event()
    wrote = asyncio.Event()

    async def writes_waits_rolls_back(sc):
        await sc.execute("INSERT INTO t VALUES (1)")
        wrote.set()
        await go.wait()
        await sc.rollback()

    with caplog.at_level(logging.INFO, logger=LOGGER):
        culprit = asyncio.create_task(writes_waits_rolls_back(sconn), name="culprit")
        try:
            await asyncio.wait_for(wrote.wait(), 30)
            await _as_task("victim", victim_writes, sconn, 2)
        finally:
            go.set()
            await culprit
    (line,) = _write_records(caplog)
    assert line.endswith(
        "task=culprit; theirs: none of the first 1 writers "
        "(+2 row(s) past the first 1 writers, by task victim)"
    )


async def test_a_cancelled_commit_that_did_not_end_the_transaction_keeps_the_writers(clock, caplog):
    """A cancelled COMMIT ran, but running is not succeeding. A transaction
    still open after a statement that cannot open one is the old one, so the
    pending rows stay tracked and a later rollback over them is reported. Fed
    to the tracker directly, like the other cancellation cases."""
    tracker = _txn_hold.TxnHoldTracker()

    async def writes():
        tracker.observe(False, "SELECT 1", changes=0)
        tracker.observe(True, "INSERT INTO t VALUES (1)", changes=1)

    async def commit_is_cancelled():
        tracker.observe(True, "COMMIT", cancelled=True, changes=1)

    async def reads_inside_the_same_transaction():
        tracker.observe(True, "SELECT x FROM t", changes=1)

    async def rolls_back():
        tracker.observe(False, "ROLLBACK", changes=1)

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _as_task("victim", writes)
        await _as_task("closer", commit_is_cancelled)
        await _as_task("reader", reads_inside_the_same_transaction)
        assert _write_records(caplog) == []
        await _as_task("culprit", rolls_back)
    (line,) = _write_records(caplog)
    assert line.startswith(f"{WRITES}outcome=discarded by=ROLLBACK at ")
    assert "task=culprit; theirs: 1 row(s) task=victim " in line


@pytest.mark.parametrize(
    ("sql", "verb"),
    [
        ("  rollback;", "ROLLBACK"),
        (";\n ; COMMIT", "COMMIT"),
        ("/* a */ ; -- b\n ;rollback", "ROLLBACK"),
        ("\f-- c\nINSERT INTO t VALUES (1)", "INSERT"),
        ("/*c*/ INSERT INTO t VALUES (1)", "INSERT"),
        ("-- why\n  /* and */update t set x = 1", "UPDATE"),
        ("WITH c AS (SELECT 1) INSERT INTO t SELECT * FROM c", "WITH"),
        ("-- only a comment", ""),
        ("", ""),
    ],
)
def test_the_first_word_is_read_past_leading_comments(sql, verb):
    """The driver skips leading comments before it decides a statement opens a
    transaction, so the tracker must too."""
    assert _txn_hold._verb(sql) == verb


async def test_a_comment_led_write_after_a_cancelled_commit_settles_it(clock, caplog):
    """The cancelled COMMIT ran and ended the transaction; the comment-led
    INSERT that follows opened a new one. The committed row is not carried
    into it. Fed to the tracker directly, like the other cancellation cases."""
    tracker = _txn_hold.TxnHoldTracker()

    async def writes():
        tracker.observe(False, "SELECT 1", changes=0)
        tracker.observe(True, "INSERT INTO t VALUES (1)", changes=1)

    async def commit_is_cancelled():
        tracker.observe(True, "COMMIT", cancelled=True, changes=1)

    async def writes_its_own_and_rolls_back():
        tracker.observe(True, "/* batch */ INSERT INTO t VALUES (2)", changes=2)
        tracker.observe(False, "ROLLBACK", changes=2)

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _as_task("victim", writes)
        await _as_task("closer", commit_is_cancelled)
        await _as_task("bystander", writes_its_own_and_rolls_back)
    assert _write_records(caplog) == []


async def test_a_tasks_own_rows_past_the_limit_are_not_reported(sconn, caplog, monkeypatch):
    """A writer past the limit keeps its task, so a task rolling back only its
    own rows stays silent however many call sites it wrote from."""
    monkeypatch.setattr(_txn_hold, "_MAX_WRITERS", 1)

    async def from_another_site(sc):
        await sc.execute("INSERT INTO t VALUES (2)")

    async def writes_from_two_sites_then_rolls_back(sc):
        await victim_writes(sc)
        await from_another_site(sc)
        assert sc._txn_hold.untracked, "the fixture wrote nothing past the limit"
        await sc.rollback()

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _as_task("alone", writes_from_two_sites_then_rolls_back, sconn)
    assert _write_records(caplog) == []


async def test_a_script_that_fails_has_still_committed_what_was_pending(sconn, caplog):
    """The driver commits before it runs the script, so a script that then
    fails has still settled the pending rows: no line, then or later."""

    async def runs_a_script_that_fails(sc):
        with pytest.raises(sqlite3.OperationalError):
            await sc.executescript(
                "BEGIN; INSERT INTO t VALUES (9); INSERT INTO nowhere VALUES (1);"
            )
        assert sc._conn.in_transaction, "the fixture's script left no transaction open"

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _as_task("victim", victim_writes, sconn)
        await _as_task("scripter", runs_a_script_that_fails, sconn)
        await _as_task("culprit", culprit_rolls_back, sconn)
    lines = _write_records(caplog)
    assert len(lines) == 1, lines  # only the script's own row, left pending, then rolled back
    assert (
        "theirs: up to 1 row(s) task=scripter first=BEGIN; INSERT INTO t VALUES (9); " in lines[0]
    )
    assert "task=victim" not in lines[0]
    assert await _count(sconn) == 1, "the fixture's script did not commit the victim's row"


async def test_a_cancelled_rollback_before_a_script_is_still_reported(clock, caplog):
    """A script commits first, so a transaction open after it is never the old
    one: a ROLLBACK cancelled before it ran is settled, and named, even though
    the script's first word opens no transaction. Fed to the tracker directly."""
    tracker = _txn_hold.TxnHoldTracker()

    async def writes():
        tracker.observe(False, "SELECT 1", changes=0)
        tracker.observe(True, "INSERT INTO t VALUES (1)", changes=1)

    async def rollback_is_cancelled():
        tracker.observe(True, "ROLLBACK", cancelled=True, changes=1)

    async def runs_a_script():
        tracker.observe(True, "CREATE TABLE z (a); BEGIN;", changes=1, script=True)

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _as_task("victim", writes)
        await _as_task("closer", rollback_is_cancelled)
        await _as_task("scripter", runs_a_script)
    (line,) = _write_records(caplog)
    assert line.startswith(f"{WRITES}outcome=discarded by=ROLLBACK (cancelled) ")
    assert "task=closer; theirs: 1 row(s) task=victim " in line


def test_rows_past_both_limits_are_nobodys_even_for_a_closer_outside_any_task(
    clock, caplog, monkeypatch
):
    """Past the task limit too, rows go into one bucket that is never taken for
    the closer's own, also when the closer runs outside any task. Stand-in
    tasks, fed to the tracker directly."""

    class Task:
        def __init__(self, name):
            self.name = name

        def get_name(self):
            return self.name

    monkeypatch.setattr(_txn_hold, "_MAX_WRITERS", 1)
    tasks = [Task("a"), Task("b"), Task("c")]
    running = [None]
    monkeypatch.setattr(_txn_hold.asyncio, "current_task", lambda: running[0])
    tracker = _txn_hold.TxnHoldTracker()
    tracker.observe(False, "SELECT 1", changes=0)
    for rows, task in enumerate(tasks, start=1):
        running[0] = task
        tracker.observe(True, "INSERT INTO t VALUES (1)", changes=rows)
    running[0] = None
    with caplog.at_level(logging.INFO, logger=LOGGER):
        tracker.observe(False, "ROLLBACK", changes=3)
    (line,) = _write_records(caplog)
    assert "theirs: 1 row(s) task=a " in line
    assert line.endswith(" (+2 row(s) past the first 1 writers, by task b, others)")


async def test_a_script_refused_before_the_driver_keeps_the_pending_writers(
    sconn, caplog, monkeypatch, tmp_path
):
    """A script the admission check refuses never reaches the driver, so
    nothing was committed: the pending writers stay, and a later rollback
    names them."""
    from genesis.db import integrity

    def refuse(_path):
        raise integrity.DatabaseIntegrityError("database quarantined")

    async def script_is_refused(sc):
        with pytest.raises(integrity.DatabaseIntegrityError):
            await sc.executescript("BEGIN;")

    object.__setattr__(sconn, "_db_path", tmp_path / "hold.db")
    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _as_task("victim", victim_writes, sconn)
        with monkeypatch.context() as patched:
            patched.setattr(integrity, "assert_not_quarantined", refuse)
            await _as_task("scripter", script_is_refused, sconn)
        await _as_task("culprit", culprit_rolls_back, sconn)
    (line,) = _write_records(caplog)
    assert "task=culprit; theirs: 1 row(s) task=victim " in line


async def test_rows_credited_from_a_failed_executemany_are_an_upper_bound(sconn, caplog):
    """The failing row's trigger moved the counter before SQLite undid it, so
    the count of a failed executemany says "up to"."""
    await sconn.execute("CREATE TABLE u (y INTEGER PRIMARY KEY)")
    await sconn.execute("CREATE TABLE seen (y INTEGER)")
    await sconn.execute(
        "CREATE TRIGGER u_ai AFTER INSERT ON u BEGIN INSERT INTO seen VALUES (new.y); END"
    )
    await sconn.commit()

    async def first_execution_fails(sc):
        with pytest.raises(sqlite3.IntegrityError):
            await sc.executemany("INSERT INTO u VALUES (?), (?)", [(1, 1)])
        assert sc._conn.in_transaction, "the fixture's failure left no transaction open"

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _as_task("victim", first_execution_fails, sconn)
        await _as_task("culprit", culprit_rolls_back, sconn)
    (line,) = _write_records(caplog)
    assert "theirs: up to 1 row(s) task=victim first=INSERT INTO u VALUES (?), (?) " in line


async def test_a_commit_cancelled_while_it_waits_to_retry_keeps_the_writers(
    sconn, caplog, monkeypatch
):
    """The COMMIT came back locked and was cancelled in its backoff sleep:
    nothing is in flight, the transaction is still the old one, and a write
    that follows must not be taken for the start of a new one."""
    from genesis.db import connection

    async def commit_is_locked_then_cancelled(sc):
        async def locked():
            raise sqlite3.OperationalError("database is locked")

        async def cancelled_in_the_sleep(_delay):
            raise asyncio.CancelledError

        with monkeypatch.context() as patched:
            patched.setattr(sc._conn, "commit", locked)
            patched.setattr(connection, "_async_sleep", cancelled_in_the_sleep)
            with pytest.raises(asyncio.CancelledError):
                await sc.commit()
        assert sc._conn.in_transaction, "the fixture's commit ended the transaction"

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _as_task("victim", victim_writes, sconn)
        await _as_task("committer", commit_is_locked_then_cancelled, sconn)
        await _as_task("bystander", victim_writes, sconn)
        await _as_task("culprit", culprit_rolls_back, sconn)
    (line,) = _write_records(caplog)
    assert "theirs: 1 row(s) task=victim " in line
    assert "1 row(s) task=bystander " in line


async def _lands_inside_the_fetch(sc, cur, sql):
    """Make ``cur``'s next fetch return only after ``sql`` ran on the worker
    thread: the write a waiting task queued right behind the fetch."""
    real = cur._cursor.fetchone

    async def fetch_then_the_next_write():
        row = await real()
        await sc._conn.execute(sql)
        return row

    cur._cursor.fetchone = fetch_then_the_next_write


async def _observed_as(name, sc, sql, in_transaction=True):
    """The observation the operation of ``_lands_inside_the_fetch`` gets, from
    its own task, once the loop reaches it."""

    async def observed():
        sc._txn_hold.observe(in_transaction, sql, changes=_txn_hold.total_changes(sc._conn))

    await _as_task(name, observed)


async def test_a_write_landing_inside_a_returning_fetch_is_credited_to_its_writer(sconn, caplog):
    """A zero-row ``UPDATE ... RETURNING`` is fetched; another task's INSERT
    runs on the worker before the fetch resumes. The fetch counted no row of
    its own, so it takes none: the row is the writer's, and the fetcher's
    rollback over it is reported."""
    write = "INSERT INTO t VALUES (7)"

    async def claims_nothing_and_rolls_back(sc):
        cur = await sc.execute("UPDATE t SET x = x WHERE x = -1 RETURNING x")
        await _lands_inside_the_fetch(sc, cur, write)
        assert await cur.fetchone() is None
        await _observed_as("writer", sc, write)
        await sc.rollback()

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _as_task("claimer", claims_nothing_and_rolls_back, sconn)
    (line,) = _write_records(caplog)
    assert f"task=claimer; theirs: 1 row(s) task=writer first={write} " in line
    assert await _count(sconn) == 0


async def test_a_returning_fetch_is_credited_its_own_rows_and_no_more(sconn, caplog):
    """The fetch counted one row of its own while another task's row landed
    with it: each task is credited its own, and the one credited after the
    fetch says "up to", since the fetch left part of the move unexplained."""
    write = "INSERT INTO t VALUES (7)"

    async def claims_one_row(sc):
        await sc.execute("INSERT INTO t VALUES (1)")
        await sc.commit()
        cur = await sc.execute("UPDATE t SET x = 2 WHERE x = 1 RETURNING x")
        await _lands_inside_the_fetch(sc, cur, write)
        assert await cur.fetchone() == (2,)
        await _observed_as("writer", sc, write)

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _as_task("claimer", claims_one_row, sconn)
        await _as_task("later", victim_writes, sconn)
        await _as_task("culprit", culprit_rolls_back, sconn)
    (line,) = _write_records(caplog)
    assert "theirs: 1 row(s) task=claimer first=UPDATE t SET x = 2 WHERE x = 1 RETURNING x " in line
    assert f"; up to 1 row(s) task=writer first={write} " in line
    assert "; 1 row(s) task=later " in line  # the mark does not outlive the credit it was for


async def test_a_returning_statements_trigger_rows_are_credited_when_it_runs(sconn, caplog):
    """A trigger's rows reach the connection's counter while the statement
    runs, under the lock; the statement's own rows reach it at the fetch.
    Both are the writer's, and neither spills onto the next task."""
    await sconn.execute("CREATE TABLE seen (x INTEGER)")
    await sconn.execute(
        "CREATE TRIGGER t_ai AFTER INSERT ON t BEGIN INSERT INTO seen VALUES (new.x); END"
    )
    await sconn.commit()

    async def writes_and_reads_back(sc):
        cur = await sc.execute("INSERT INTO t VALUES (7) RETURNING x")
        assert await cur.fetchall() == [(7,)]

    async def writes_one_row(sc):
        await sc.execute("UPDATE seen SET x = 8 WHERE x = 7")

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _as_task("victim", writes_and_reads_back, sconn)
        await _as_task("bystander", writes_one_row, sconn)
        await _as_task("culprit", culprit_rolls_back, sconn)
    (line,) = _write_records(caplog)
    assert "theirs: 2 row(s) task=victim first=INSERT INTO t VALUES (7) RETURNING x " in line
    assert "; 1 row(s) task=bystander first=UPDATE seen SET x = 8 WHERE x = 7 " in line


async def test_an_upper_bound_past_the_limit_is_still_an_upper_bound(sconn, caplog, monkeypatch):
    """A failed executemany past the writer limit: its count is an upper
    bound there too, and the sum past the limit says so."""
    monkeypatch.setattr(_txn_hold, "_MAX_WRITERS", 1)
    await sconn.execute("CREATE TABLE u (y INTEGER PRIMARY KEY)")
    await sconn.execute("CREATE TABLE seen (y INTEGER)")
    await sconn.execute(
        "CREATE TRIGGER u_ai AFTER INSERT ON u BEGIN INSERT INTO seen VALUES (new.y); END"
    )
    await sconn.commit()

    async def first_execution_fails(sc):
        with pytest.raises(sqlite3.IntegrityError):
            await sc.executemany("INSERT INTO u VALUES (?), (?)", [(1, 1)])

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _as_task("first", victim_writes, sconn)
        await _as_task("second", first_execution_fails, sconn)
        await _as_task("culprit", culprit_rolls_back, sconn)
    (line,) = _write_records(caplog)
    assert "theirs: 1 row(s) task=first " in line
    assert line.endswith(" (+up to 1 row(s) past the first 1 writers, by task second)")


def test_a_cursor_without_a_positive_row_count_counts_as_none():
    class Raises:
        @property
        def rowcount(self):
            raise sqlite3.ProgrammingError("closed")

    for cursor in (
        types.SimpleNamespace(rowcount=-1),
        types.SimpleNamespace(rowcount=0),
        types.SimpleNamespace(rowcount=True),
        types.SimpleNamespace(rowcount="3"),
        types.SimpleNamespace(),
        Raises(),
    ):
        assert _txn_hold.rowcount(cursor) == 0, cursor
    assert _txn_hold.rowcount(types.SimpleNamespace(rowcount=3)) == 3


async def test_a_rollback_landing_inside_a_returning_fetch_still_names_the_fetchers_rows(
    sconn, caplog
):
    """Another task's ROLLBACK ran on the worker right behind the fetch that
    counted the row, so no transaction is open when the fetch resumes. The row
    was pending when it was counted: it is credited, and the rollback's own
    observation, which follows, reports it."""

    async def writes_and_reads_back(sc):
        cur = await sc.execute("INSERT INTO t VALUES (7) RETURNING x")
        await _lands_inside_the_fetch(sc, cur, "ROLLBACK")
        assert await cur.fetchone() == (7,)
        assert not sc._conn.in_transaction, "the fixture's rollback did not run"
        await _observed_as("culprit", sc, "ROLLBACK", in_transaction=False)

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _as_task("victim", writes_and_reads_back, sconn)
    (line,) = _write_records(caplog)
    assert line.startswith(f"{WRITES}outcome=discarded by=ROLLBACK ")
    assert (
        "task=culprit; theirs: 1 row(s) task=victim first=INSERT INTO t VALUES (7) RETURNING x "
        in line
    )
    assert await _count(sconn) == 0


async def test_a_commit_landing_inside_a_returning_fetch_logs_nothing(sconn, caplog):
    """The same order with a COMMIT: the row is credited and then settled as
    committed, and nothing is carried into the next transaction."""

    async def writes_and_reads_back(sc):
        cur = await sc.execute("INSERT INTO t VALUES (7) RETURNING x")
        await _lands_inside_the_fetch(sc, cur, "COMMIT")
        assert await cur.fetchone() == (7,)
        await _observed_as("committer", sc, "COMMIT", in_transaction=False)

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _as_task("victim", writes_and_reads_back, sconn)
        await _as_task("bystander", victim_writes, sconn)
        await _as_task("culprit", culprit_rolls_back, sconn)
    (line,) = _write_records(caplog)
    assert "task=victim" not in line
    assert "theirs: 1 row(s) task=bystander " in line
    assert await _count(sconn) == 1


async def test_a_fetch_whose_rows_an_earlier_observation_took_credits_nothing(clock, caplog):
    """Another task's operation was observed after the fetch's rows landed and
    before the fetch resumed: it was credited them. What moved since is not
    the fetch's own, so the fetch takes none of it and the next credit says
    "up to". Fed to the tracker directly."""
    tracker = _txn_hold.TxnHoldTracker()
    tracker.observe(False, "SELECT 1", changes=0)
    ended = tracker.ended  # the fetch's statement ran after this, in the same transaction

    async def observed_first():
        tracker.observe(True, "INSERT INTO t VALUES (1)", changes=4)  # its 1 row and the fetch's 3

    async def fetch_resumes():
        tracker.credit_fetch(True, "INSERT INTO t VALUES (2), (3), (4) RETURNING x", 6, 3, ended)

    async def writes_two_rows():
        tracker.observe(True, "INSERT INTO t VALUES (5), (6)", changes=6)

    async def rolls_back():
        tracker.observe(False, "ROLLBACK", changes=6)

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _as_task("other", observed_first)
        await _as_task("fetcher", fetch_resumes)
        await _as_task("late", writes_two_rows)
        await _as_task("culprit", rolls_back)
    (line,) = _write_records(caplog)
    assert "task=fetcher" not in line
    assert "theirs: 4 row(s) task=other " in line
    assert "; up to 2 row(s) task=late " in line


# A RETURNING statement's rows are counted only when its cursor is exhausted,
# which can be long after the statement ran. A credit from that fetch belongs
# to the transaction the statement ran in, and SQLite refuses every commit
# while the statement is in progress (MEASURED: COMMIT, END, commit(), a
# script's implicit commit and RELEASE), so that transaction can end before
# the fetch only by a rollback (#6089).


def _all_write_lines(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith(WRITES)]


async def _fetch_after(sc, meanwhile):
    """``original`` runs an ``INSERT ... RETURNING`` and waits before fetching
    it, as a caller awaiting something else would; ``meanwhile`` runs as task
    ``other`` in that pause. Returns the row the fetch got."""
    ran, go = asyncio.Event(), asyncio.Event()

    async def original():
        cur = await sc.execute("INSERT INTO t VALUES (7) RETURNING x")
        ran.set()
        await go.wait()
        return await cur.fetchone()

    fetch = asyncio.create_task(original(), name="original")
    await ran.wait()
    await _as_task("other", meanwhile, sc)
    go.set()
    return await fetch


async def _rolls_back_then_writes(sc):
    await sc.rollback()
    await sc.execute("INSERT INTO t VALUES (8)")


async def test_a_fetch_after_its_transaction_was_rolled_back_is_not_credited_to_the_next(
    sconn, caplog
):
    """Another task rolled the statement's transaction back and opened a new
    one while the caller waited. The row the late fetch counts was discarded
    by that rollback; the new transaction's rollback must not name it."""
    with caplog.at_level(logging.INFO, logger=LOGGER):
        assert await _fetch_after(sconn, _rolls_back_then_writes) == (7,)
        await _as_task("culprit", culprit_rolls_back, sconn)
    (line,) = _all_write_lines(caplog)
    assert "task=original" not in line
    assert "theirs: 1 row(s) task=other " in line
    assert await _count(sconn) == 0


async def test_a_fetch_after_its_transaction_was_rolled_back_reports_nothing_later(sconn, caplog):
    """The same with no new transaction: the next operation finds nothing
    pending, and reports nothing."""
    with caplog.at_level(logging.INFO, logger=LOGGER):
        assert await _fetch_after(sconn, culprit_rolls_back) == (7,)
        assert not sconn._conn.in_transaction, "the fixture's rollback did not end it"
        await _as_task("bystander", _count, sconn)
    assert _all_write_lines(caplog) == []


async def test_a_write_after_a_stale_fetch_is_credited_its_own_rows_only(sconn, caplog):
    """The stale fetch moved the change counter by its row. That move is
    used up by the fetch, so the next write is credited its own two rows,
    not three and not "up to"."""
    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _fetch_after(sconn, culprit_rolls_back)
        await _as_task("late", victim_writes, sconn, 2)
        await _as_task("culprit", culprit_rolls_back, sconn)
    (line,) = _all_write_lines(caplog)
    assert "task=original" not in line
    assert "theirs: 2 row(s) task=late " in line
    assert "up to" not in line


@pytest.mark.parametrize(
    ("closer", "fetcher_named"),
    [("ROLLBACK", False), ("COMMIT", True)],
)
async def test_a_cancelled_closer_ends_a_fetchs_transaction_only_if_it_rolled_back(
    clock, caplog, closer, fetcher_named
):
    """A closer cancelled mid-run is settled by the next operation, here a
    write that leaves a transaction open. A cancelled ROLLBACK ended the
    fetch's transaction, so the open one is new and the late fetch is not
    credited to it. A cancelled COMMIT could not have ended it: SQLite refuses
    a commit while the RETURNING statement is in progress, so the fetch's
    transaction is still the open one and its row is credited. Fed to the
    tracker directly: the cancellation has to land mid-run."""
    tracker = _txn_hold.TxnHoldTracker()
    returning = "INSERT INTO t VALUES (7) RETURNING x"
    seen = {}

    async def runs_the_statement():
        tracker.observe(False, "SELECT 1", changes=0)
        tracker.observe(True, returning, changes=0)  # its row is not counted yet
        seen["ended"] = tracker.ended  # what the cursor remembers

    async def is_cancelled():
        tracker.observe(True, closer, cancelled=True, changes=0)

    async def writes_next():
        tracker.observe(True, "INSERT INTO t VALUES (8)", changes=1)

    async def fetch_resumes():
        tracker.credit_fetch(True, returning, 2, 1, seen["ended"])

    async def rolls_back():
        tracker.observe(False, "ROLLBACK", changes=2)

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _as_task("fetcher", runs_the_statement)
        await _as_task("closer", is_cancelled)
        await _as_task("bystander", writes_next)
        await _as_task("fetcher", fetch_resumes)
        await _as_task("culprit", rolls_back)
    (line,) = _write_records(caplog)
    assert "theirs: 1 row(s) task=bystander " in line
    assert ("1 row(s) task=fetcher " in line) is fetcher_named, line


async def _script_refused(sc):
    with pytest.raises(sqlite3.OperationalError, match="SQL statements in progress"):
        await sc.executescript("BEGIN; INSERT INTO t VALUES (8);")


async def _commit_refused(sc):
    with pytest.raises(sqlite3.OperationalError, match="SQL statements in progress"):
        await sc.commit()


@pytest.mark.parametrize("refused", [_script_refused, _commit_refused])
async def test_a_commit_refused_while_a_returning_fetch_is_pending_keeps_its_credit(
    sconn, caplog, refused
):
    """A script's implicit commit, or a commit, cannot end the transaction
    while the RETURNING statement is in progress: SQLite refuses it. The
    transaction is still the fetch's own, so its row is credited and the
    rollback that discards it names it."""
    with caplog.at_level(logging.INFO, logger=LOGGER):
        assert await _fetch_after(sconn, refused) == (7,)
        assert sconn._conn.in_transaction, "the fixture's commit was not refused"
        await _as_task("culprit", culprit_rolls_back, sconn)
    (line,) = _all_write_lines(caplog)
    assert line.startswith(f"{WRITES}outcome=discarded by=ROLLBACK ")
    assert "theirs: 1 row(s) task=original first=INSERT INTO t VALUES (7) RETURNING x " in line
    assert await _count(sconn) == 0


async def test_a_rollback_queued_behind_a_returning_fetch_names_its_rows(sconn, caplog):
    """The order the scheduler really produces: another task's rollback is
    queued on the worker right behind the fetch, so it runs before the fetch
    resumes, and the fetch's credit still comes before the rollback's own
    observation. The rollback discards the fetcher's row and names it."""
    queued = asyncio.Event()

    async def fetcher(sc):
        cur = await sc.execute("INSERT INTO t VALUES (7) RETURNING x")
        queued.set()  # the closer wakes only once the fetch is on the worker's queue
        return await cur.fetchone()

    async def closer(sc):
        await queued.wait()
        await sc.rollback()

    with caplog.at_level(logging.INFO, logger=LOGGER):
        fetch = asyncio.create_task(fetcher(sconn), name="fetcher")
        await _as_task("closer", closer, sconn)
        assert await fetch == (7,)
    (line,) = _all_write_lines(caplog)
    assert line.startswith(f"{WRITES}outcome=discarded by=ROLLBACK ")
    assert "task=closer; theirs: 1 row(s) task=fetcher " in line
    assert await _count(sconn) == 0


async def test_a_cursor_remembers_the_count_after_its_own_statement_is_observed(sconn, caplog):
    """A ROLLBACK cancelled mid-run has already run on the worker; the next
    operation, an ``INSERT ... RETURNING`` that opens a new transaction,
    settles it, which counts an end. The cursor must remember the count after
    that observation: taken before it, the statement's own fetch would look
    stale, and the rollback that later discards its row would not name it."""

    async def is_cancelled(sc):
        await sc._conn.rollback()  # ran on the worker; its coroutine never resumed
        sc._txn_hold.cancelled_closer = ("ROLLBACK", "ROLLBACK", *_txn_hold._task())

    async def writes_and_reads_back(sc):
        ended = sc._txn_hold.ended
        cur = await sc.execute("INSERT INTO t VALUES (7) RETURNING x")
        assert sc._txn_hold.ended == ended + 1, "the fixture's cancelled rollback was not settled"
        assert await cur.fetchone() == (7,)

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _as_task("closer", is_cancelled, sconn)
        await _as_task("fetcher", writes_and_reads_back, sconn)
        await _as_task("culprit", culprit_rolls_back, sconn)
    (line,) = _all_write_lines(caplog)
    assert "task=culprit; theirs: 1 row(s) task=fetcher " in line
    assert await _count(sconn) == 0


# ── The discard counter (#4511) ──────────────────────────────────────────
#
# Every discard the line above names is also counted, per process, by
# (event, closer kind, writer origin), BEFORE the line's rate limit, so a
# repeat logged at INFO is counted too. The counter is flushed to a table
# elsewhere (tests/test_db/test_write_counts.py).

from genesis.db import write_counts  # noqa: E402


@pytest.fixture
def counts(monkeypatch):
    monkeypatch.setattr(write_counts, "enabled", lambda: True)
    write_counts._reset()
    yield
    write_counts._reset()


def _key(event, closer, func):
    return (event, closer, f"{__name__}:{func}")


async def writes_waits_commits(sc, wrote, go):
    await sc.execute("INSERT INTO t VALUES (1)")
    wrote.set()
    await go.wait()
    await sc.commit()


async def _forced_interleave(sc):
    """Task A writes and waits, task B rolls back, task A commits (#4511)."""
    go, wrote = asyncio.Event(), asyncio.Event()
    victim = asyncio.create_task(writes_waits_commits(sc, wrote, go), name="victim")
    await asyncio.wait_for(wrote.wait(), 30)
    await _as_task("culprit", culprit_rolls_back, sc)
    go.set()
    await victim


@contextlib.asynccontextmanager
async def _each_turn_held(ms=2.0):
    """The lagged arm: a task that blocks the event loop for ``ms`` on every
    turn it gets, so each turn of the loop is held that long."""
    import time

    stop = asyncio.Event()

    async def hog():
        while not stop.is_set():
            time.sleep(ms / 1000)
            await asyncio.sleep(0)

    task = asyncio.create_task(hog())
    try:
        yield
    finally:
        stop.set()
        await task


@pytest.mark.parametrize("lagged", [False, True], ids=["prompt", "each-turn-held-2ms"])
async def test_a_forced_interleave_is_counted_with_the_writers_origin_and_rows(
    sconn, clock, caplog, counts, lagged
):
    arm = _each_turn_held() if lagged else contextlib.nullcontext()
    async with arm:
        with caplog.at_level(logging.INFO, logger=LOGGER):
            await _forced_interleave(sconn)
            first = write_counts.take()
            await _forced_interleave(sconn)  # within 60 s: logged at INFO, still counted
    assert first == {_key("discarded", "rollback", "writes_waits_commits"): [1, 1, 0]}
    assert write_counts.take() == first
    assert len(_write_records(caplog)) == 1
    assert len(_write_records(caplog, logging.INFO)) == 1


async def test_three_tasks_writing_from_one_origin_are_one_event(sconn, caplog, counts):
    with caplog.at_level(logging.INFO, logger=LOGGER):
        for name in ("one", "two", "three"):
            await _as_task(name, victim_writes, sconn)
        await _as_task("culprit", culprit_rolls_back, sconn)
    assert write_counts.take() == {_key("discarded", "rollback", "victim_writes"): [1, 3, 0]}


async def test_a_task_rolling_back_only_its_own_writes_is_not_counted(sconn, counts):
    async def writes_then_rolls_back(sc):
        await victim_writes(sc)
        await sc.rollback()

    await _as_task("alone", writes_then_rolls_back, sconn)
    assert write_counts.take() == {}


async def test_a_close_over_another_tasks_write_is_counted_as_close(sconn, counts):
    async def closes(sc):
        await sc.close()

    await _as_task("victim", victim_writes, sconn)
    await _as_task("culprit", closes, sconn)
    assert write_counts.take() == {_key("discarded", "close", "victim_writes"): [1, 1, 0]}


async def test_a_reconnect_over_another_tasks_write_is_counted_as_reconnect(
    tmp_path, clock, counts
):
    path = str(tmp_path / "reconnect.db")
    opened = []

    async def reconnect():
        opened.append(await aiosqlite.connect(path))
        return opened[-1]

    async def hits_the_lock_limit(shared):
        with pytest.raises(sqlite3.OperationalError):
            await shared._handle_lock_error(sqlite3.OperationalError("database is locked"))

    try:
        opened.append(await aiosqlite.connect(path))
        sc = SerializedConnection(opened[0], reconnect_fn=reconnect)
        object.__setattr__(sc, "_max_errors", 1)
        await sc.execute("CREATE TABLE t (x INTEGER)")
        await sc.commit()
        await _as_task("victim", victim_writes, sc)
        await _as_task("culprit", hits_the_lock_limit, sc)
        assert write_counts.take() == {_key("discarded", "reconnect", "victim_writes"): [1, 1, 0]}
    finally:
        for c in opened:
            with contextlib.suppress(Exception):
                await c.close()


async def test_an_ending_by_the_engine_is_counted_as_unknown_engine(sconn, counts):
    await sconn.execute("CREATE TABLE u (y INTEGER PRIMARY KEY)")
    await sconn.execute("INSERT INTO u VALUES (1)")
    await sconn.commit()

    async def conflict_rolls_everything_back(sc):
        with pytest.raises(sqlite3.IntegrityError):
            await sc.execute("INSERT OR ROLLBACK INTO u VALUES (1)")

    await _as_task("victim", victim_writes, sconn)
    await _as_task("other", conflict_rolls_everything_back, sconn)
    assert write_counts.take() == {_key("unknown", "engine", "victim_writes"): [1, 1, 0]}


async def test_a_cancelled_rollback_is_counted_as_rollback(clock, counts):
    tracker = _txn_hold.TxnHoldTracker()

    async def writes():
        tracker.observe(False, "SELECT 1", changes=0)
        tracker.observe(True, "INSERT INTO t VALUES (1)", changes=1)

    async def is_cancelled():
        tracker.observe(True, "ROLLBACK", cancelled=True, changes=1)

    async def comes_next():
        tracker.observe(False, "SELECT 1", changes=1)

    await _as_task("victim", writes)
    await _as_task("closer", is_cancelled)
    await _as_task("bystander", comes_next)
    assert write_counts.take() == {_key("discarded", "rollback", "writes"): [1, 1, 0]}


async def test_writers_past_the_cap_are_counted_as_others(sconn, counts, monkeypatch):
    monkeypatch.setattr(_txn_hold, "_MAX_WRITERS", 1)
    await _as_task("first", victim_writes, sconn)
    await _as_task("second", victim_writes, sconn, 2)
    await _as_task("culprit", culprit_rolls_back, sconn)
    assert write_counts.take() == {
        _key("discarded", "rollback", "victim_writes"): [1, 1, 0],
        ("discarded", "rollback", "others"): [1, 2, 0],
    }


async def test_an_upper_bound_row_count_is_flagged(sconn, counts):
    async def writes_until_one_fails(sc):
        await sc.execute("CREATE TABLE u (y INTEGER PRIMARY KEY)")
        with pytest.raises(sqlite3.IntegrityError):
            await sc.executemany("INSERT INTO u VALUES (?)", [(1,), (2,), (1,)])

    await _as_task("victim", writes_until_one_fails, sconn)
    await _as_task("culprit", culprit_rolls_back, sconn)
    # The origin of a failed executemany's rows is the instrument's to resolve
    # (credited after the call raised); the count pins only the flag.
    (((event, closer, _origin), value),) = write_counts.take().items()
    assert (event, closer, value) == ("discarded", "rollback", [1, 2, 1])


async def test_a_counting_error_leaves_the_warning_line_intact(sconn, caplog, counts, monkeypatch):
    def _broken(*a, **kw):
        raise RuntimeError("counter broke")

    monkeypatch.setattr(write_counts, "record", _broken)
    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _as_task("victim", victim_writes, sconn)
        await _as_task("culprit", culprit_rolls_back, sconn)
    (line,) = _write_records(caplog)
    assert "outcome=discarded by=ROLLBACK " in line


async def test_with_the_lever_off_nothing_is_counted_and_the_line_is_unchanged(
    sconn, caplog, counts, monkeypatch
):
    monkeypatch.setattr(write_counts, "enabled", lambda: False)
    write_counts.prime_lever()  # a count never reads the lever itself
    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _as_task("victim", victim_writes, sconn)
        await _as_task("culprit", culprit_rolls_back, sconn)
    assert write_counts.take() == {}
    assert len(_write_records(caplog)) == 1


def test_the_test_reset_clears_the_counter_too(counts):
    write_counts.record("discarded", "rollback", "a:f", rows=1)
    _txn_hold._reset()
    assert write_counts.take() == {}
