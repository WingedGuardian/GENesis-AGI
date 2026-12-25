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


async def test_a_plain_read_fetch_never_reads_the_change_counter(sconn, monkeypatch):
    """A fetch runs outside the connection's lock. Reading the counter there
    would take the rows of a statement another task ran meanwhile, so only a
    ``... RETURNING`` cursor's fetch does."""
    credited = []
    monkeypatch.setattr(
        _txn_hold.TxnHoldTracker, "credit_fetch", lambda _self, *args: credited.append(args[1])
    )
    await sconn.execute("INSERT INTO t VALUES (1)")
    cur = await sconn.execute("SELECT x FROM t")
    assert await cur.fetchall() == [(1,)]
    cur = await sconn.execute("SELECT 'RETURNING' AS returning_count")
    assert await cur.fetchall() == [("RETURNING",)]
    assert credited == []
    cur = await sconn.execute("INSERT INTO t VALUES (2) RETURNING x")
    assert await cur.fetchall() == [(2,)]
    assert credited == ["INSERT INTO t VALUES (2) RETURNING x"]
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


@pytest.mark.parametrize(
    ("sql", "yields_written_rows"),
    [
        ("INSERT INTO t VALUES (1) RETURNING x", True),
        ("/* c */ update t set x = 2 returning x", True),
        ("INSERT INTO t VALUES (1)", False),
        ("SELECT 'RETURNING'", False),
        ("SELECT returning_count FROM t", False),
        ("DELETE FROM t WHERE note = 'not_returning'", False),
        ("WITH c AS (SELECT 1) INSERT INTO t SELECT * FROM c RETURNING x", False),
        ("INSERT INTO t VALUES ('returning')", False),
        ("INSERT INTO t VALUES ('it''s returning') -- returning\n", False),
        ('/* returning */ INSERT INTO t ("returning", [returning], `returning`) VALUES (1)', False),
        ("INSERT INTO t VALUES ('it''s returning') RETURNING x", True),
        ("INSERT INTO t VALUES ('a -- b', '/* c') RETURNING x", True),
        ("INSERT INTO [a 'b] VALUES (1) /* 'c */ RETURNING x", True),
        pytest.param(
            "INSERT INTO t VALUES ('" + "x" * 100_000 + " returning')",
            True,
            id="past-the-strip-limit",
        ),
    ],
)
def test_only_a_write_with_a_returning_clause_has_its_fetch_credited(sql, yields_written_rows):
    assert _txn_hold.returns_written_rows(sql) is yields_written_rows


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


def test_a_read_or_the_word_in_a_literal_a_comment_or_a_quoted_name_is_no_returning_clause():
    for sql in (
        "SELECT x FROM t WHERE note = returning",
        "INSERT INTO t VALUES (1) /* RETURNING x",
        "INSERT INTO t VALUES ('a -- b', '/* c') -- returning x",
        "INSERT INTO t VALUES ('returning')",
        "UPDATE t SET x = 1 -- returning\n",
        "/* returning */ DELETE FROM t",
        'INSERT INTO t ("returning", [returning], `returning`) VALUES (1, 2, 3)',
    ):
        assert _txn_hold.returns_written_rows(sql) is False, sql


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
