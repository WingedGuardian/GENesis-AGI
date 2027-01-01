"""Name a SQLite write transaction that stays open too long, and who opened it.

In WAL mode one connection at a time holds the database's writer slot, from its
first write in a transaction until COMMIT or ROLLBACK. While a shared
:class:`~genesis.db.connection.SerializedConnection` sits inside a transaction,
every other PROCESS that wants to write waits, and gives up with "database is
locked" after its busy_timeout (5 s here). The slow-statement log
(``_slow_log``) cannot see this: the statements are fast, it is the GAP between
the write that opened the transaction and the commit that closed it that holds
the slot. The hypothesis this instrument tests is that such gaps on the
server's shared connection are what other processes lose to.

``TxnHoldTracker`` is fed after every operation on one connection (from
``SerializedConnection._locked_timed``, and from ``close()``) with whether the
connection is now in a transaction. When a transaction opens it records when,
the statement, and the code that issued it; when it closes, if it was held at
least ``GENESIS_SQLITE_TXN_HOLD_MS`` (default 1000; ``0`` turns this off), it
logs one WARNING:

    sqlite txn held: <ms>ms opened_by=<label> at <site> via <origin> task=<name>
    closed_by=<label> at <site> loop_lag=<yes|no>

How to read it:

- ``site`` is the nearest caller outside the connection plumbing (usually a
  ``genesis.db.crud`` function); ``origin`` is the nearest caller outside
  ``genesis.db`` and its driver altogether, the code that owns the work.
  ``(cancelled)`` means the opening statement was cancelled, so its caller is
  gone from the stack.
- ``opened_by`` is the code that had the transaction OPEN, not necessarily the
  cause of the delay. A stalled event loop holds every open transaction for
  the whole stall, so with ``loop_lag=yes`` (the loop-lag sampler saw lag
  during the hold) the cause is most likely the stalled frame named in that
  window's ``loop-stall`` log line, and the opener is a bystander. ``no`` can
  also mean the sampler had not published yet; check the stall log either way.
- The clock starts when the opening statement RETURNS, so a stall that
  overlapped that statement's own run is not counted.
- Python's legacy transaction mode (the only one this repo uses) opens a
  transaction only before a write, so an open transaction normally means the
  connection holds the writer slot. A bare ``BEGIN`` or ``SAVEPOINT`` followed
  only by reads is reported too, though it may hold only a read snapshot.
- Labels are ``_slow_log.sql_label`` (no parameters ever). Rate limit, per
  (opener, origin): the first line is logged, then at most one per 60 s
  carrying how many were suppressed; a hold at least twice as long as the last
  one logged is never suppressed.

WHOSE WRITES A ROLLBACK TOOK. The same connection is shared by every
coroutine in the process and locked per STATEMENT, so one task's ROLLBACK
between another task's write and its COMMIT discards that write, and the
other task's COMMIT then returns normally (#4511). The tracker therefore also
credits row changes (the move of the connection's ``total_changes``) to the
task and code that made them, and when the transaction ends by anything but a
COMMIT while it holds ANOTHER task's changes, it logs one line, with no
duration threshold:

    sqlite pending writes of other tasks: outcome=<what> by=<label> at <site>
    via <origin> task=<name>; theirs: <n> row(s) task=<name> first=<label> at
    <site> via <origin>[; ...]

How to read it:

- ``outcome`` is ``discarded`` (a ROLLBACK, a close, or a reconnect that
  replaced the connection) or ``unknown`` (it ended on some other statement:
  one SQLite answered by rolling the transaction back, or a COMMIT that
  failed that way). COMMIT, END and a RELEASE that ends the transaction are
  commits, and so is an ``executescript`` that reached the driver: it
  commits what is pending before it runs the script, whether or not the
  script then fails (MEASURED), so what was pending is settled without a
  line. One the admission check refused settles nothing.
- ``by`` names what ended it. ``theirs`` names each other task whose rows
  were pending, with the first statement that wrote them.
- ``(cancelled)`` after the label: a COMMIT, END or ROLLBACK was cancelled
  while the transaction was still open. The worker thread runs operations in
  order, so it ran before the next operation did; that next operation settles
  the rows that were pending (a commit: no line; a rollback: ``discarded``)
  and is not itself named. Running is not succeeding: when the next operation
  leaves a transaction open and could not have opened one itself (in the
  driver's legacy mode only INSERT, UPDATE, DELETE, REPLACE, BEGIN and
  SAVEPOINT can; MEASURED), the transaction is still the old one, the closer
  did not end it, and the pending rows stay tracked. When the next operation
  is one of those, the two cases cannot be told apart and the closer is taken
  to have ended it. A closer cancelled with no call in the driver (asleep
  before a retry after a lock error) is not one of these: nothing is in
  flight, so the state read then is final.
- A task undoing only its own writes is ordinary and is not logged. Tasks are
  told apart by a weak reference, never by ``id()``: a finished task's address
  is reused by later ones, which would make a finished writer's rows read as
  the closer's own.
- A ``... RETURNING`` statement's rows reach the counter only when its cursor
  is exhausted or closed, which happens outside the connection's lock. The
  cursor's own ``rowcount`` grows at the same moment (MEASURED: 0 until the
  cursor is exhausted, then the statement's own rows; -1 for a read and for
  a ``WITH``-led statement; set at once for a write that returns nothing;
  the statement's triggers' rows are counted when it runs, under the lock).
  A fetch that made it grow credits that many rows to the fetching task and
  no more; what else the counter moved by then (another task's rows that
  landed meanwhile) is left to the next operation observed, and that credit
  says ``up to``. A COMMIT or ROLLBACK that ran right behind the fetch is
  observed after it and settles the fetch's rows like any others. A fetch
  that did not make its cursor's row count grow reads no counter. Nor does a
  fetch credit rows once an observation has seen the statement's
  transaction end since the statement ran: they are not pending in whatever
  transaction is open by then. While such a statement is in progress SQLite
  refuses every commit (MEASURED: COMMIT, END, a script's implicit commit and
  RELEASE; SQLite's transaction documentation: a COMMIT fails while write
  operations are pending), so that end discarded them (a rollback, a close or a reconnect;
  a cancelled ROLLBACK counts once the next operation settles it, a
  cancelled COMMIT does not).
- A statement or a fetch cancelled mid-run finishes on the worker thread, so
  its rows are credited to the next operation.
- An operation that raised is credited only when it was an ``executemany``
  or a script, and then as ``up to N row(s)``: the count includes whatever the
  failing statement's triggers did before SQLite undid it. For ``executemany``:
  the rows before the failing one stand. A single statement that fails is
  undone whole by SQLite, though its triggers may already have moved the
  counter (MEASURED: a two-row INSERT with an AFTER INSERT trigger that
  failed on the second row moved it by 1 and left nothing standing). The
  exception is ``OR FAIL`` / ``ON CONFLICT FAIL``, which keeps the rows before
  the failing one: those are not credited.
- Level: WARNING for the first line per (who ended it, whose writes) and then
  at most one per 60 s; the ones in between are logged at INFO, never dropped,
  and the next WARNING says how many. At most 32 writers (task and call
  site) are named per transaction; a writer past that keeps its task and
  loses its site, so its rows are still counted against the right task: the
  line names those tasks, and a closer's own rows past the limit stay silent.
- ``GENESIS_SQLITE_TXN_HOLD_MS`` does not switch this line off.

No line does not clear: a helper that rolls back a write made earlier in its
own task; a rollback that is the very next operation after a statement
cancelled mid-run (that statement's rows are counted by then, but belong to
no operation the tracker saw finish); rows a failed ``OR FAIL`` statement left
standing; pending DDL (it moves no row counter);
a ``ROLLBACK TO`` a savepoint
(not followed; the runtime runs one only while installing or migrating the
schema, and in topic configuration on a connection of its own); a
``... RETURNING`` cursor that is only partly fetched, or closed unfetched,
when the rollback comes (its rows are not counted yet; a close credits them to
whichever operation is observed next); a ``WITH``-led ``... RETURNING`` whose
rows are fetched separately (the driver keeps no row count for it); a
``... RETURNING`` statement whose fetch resumes after another task's
operation was observed (that operation takes its rows: it is credited them,
or, when it ended the transaction, as a ROLLBACK cancelled while queued
behind the fetch can, they are lost unnamed; the fetch credits none); a
``... RETURNING`` statement whose transaction another task
rolled back before its cursor was fetched (its rows were not counted when
that rollback was observed, and the fetch credits none); a transaction that
ended where no operation is observed (SQLite's transaction documentation
lists errors after which it may roll the whole transaction back on its own,
and a cursor's fetch is not observed), when a new transaction is open by the
time a stale fetch credits its rows; a ``RELEASE``
cancelled mid-run (it is not remembered: if it
ended the transaction, the next operation reports the pending rows as
``unknown`` though they were committed); an
``executescript`` whose own implicit commit
failed (what was pending is taken as committed).

COVERAGE: ``SerializedConnection`` only, which includes the server's shared
connection. Owned ``get_raw_db`` / raw ``aiosqlite`` connections (for example
the knowledge batch's own ``BEGIN IMMEDIATE`` envelope) are NOT observed, so
the absence of a line does not clear them. A transaction opened through the
unlocked ``cursor()`` route is not observed either (no production caller).

Observability only: it never changes how a statement runs, and a failure inside
it is swallowed (a broken instrument must not break the write path).
"""

from __future__ import annotations

import asyncio
import logging
import sys
import time
import weakref

from genesis.db import write_counts
from genesis.db._slow_log import sql_label
from genesis.env import sqlite_txn_hold_ms

logger = logging.getLogger(__name__)

_LOG_INTERVAL_S = 60.0
_MAX_KEYS = 1000
# The lag sampler publishes a stall once it CLEARS, about one interval (0.5 s)
# after it ends; widen the lookback by that much so a stall right before the
# commit is still seen.
_LAG_SLACK_S = 1.0
# Frames that are the DB plumbing or its driver, never the caller worth naming.
_SITE_SKIP = (
    "genesis.db.connection",
    "genesis.db.lock_holders",
    "genesis.db._",
    "aiosqlite",
    "contextlib",
    "asyncio",
)
_ORIGIN_SKIP = ("genesis.db", "aiosqlite", "contextlib", "asyncio")
# Distinct (task, site) writers named per open transaction; rows by any writer
# past this are counted in the log line, never dropped silently.
_MAX_WRITERS = 32
# RELEASE: releasing the outermost savepoint commits (MEASURED, SQLite 3.45.1).
_COMMITS = ("COMMIT", "END", "RELEASE")
_DISCARDS = ("ROLLBACK", "<CLOSE>", "<RECONNECT>")
# The statements that can leave a transaction open where there was none, in the
# driver's legacy transaction mode (MEASURED on Python 3.12: a SELECT, a PRAGMA
# and a `WITH ... INSERT` do not; an UPDATE matching no row does).
_WRITES = ("INSERT", "UPDATE", "DELETE", "REPLACE")
_OPENERS = (*_WRITES, "BEGIN", "SAVEPOINT")

# What may precede a statement's first word. The driver does not skip a
# leading ";" when it decides whether a statement opens a transaction, so
# ";INSERT" opens none; SQLite still runs ";COMMIT" and ";ROLLBACK".
_BLANK = "; \t\r\n\f"
# Rows past the limit by more tasks than are named: nobody's, never the closer's.
_OVERFLOW = "<overflow>"
_clock = time.monotonic  # test seam
_last: dict[tuple[str, str], tuple[float, float]] = {}
_suppressed: dict[tuple[str, str], int] = {}
# The writes line's own rate-limit state, so filling one table never clears the other's.
_last_writes: dict[tuple, float] = {}
_suppressed_writes: dict[tuple, int] = {}


def total_changes(conn: object) -> int | None:
    """``conn.total_changes`` (rows changed since the connection opened), or
    None when it cannot be read (closed, reconnecting).

    Read across threads, the way ``in_transaction`` is. MEASURED 2026-12-25 on
    aiosqlite 0.22.1 with SQLite 3.45.1: readable from the loop thread; it
    moves only when rows really change (an UPDATE matching no row and a failed
    INSERT leave it alone; rows of a multi-row statement that stand before a
    later row fails are counted) and a ROLLBACK does not lower it."""
    try:
        return int(conn.total_changes)  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - attribution is best-effort
        return None


def rowcount(cursor: object) -> int:
    """``cursor.rowcount`` when it is a positive count, else 0 (a read, a
    ``WITH``-led statement, a stand-in, or a cursor that cannot be read)."""
    try:
        n = cursor.rowcount  # type: ignore[attr-defined]
        return n if type(n) is int and n > 0 else 0
    except Exception:  # noqa: BLE001 - attribution is best-effort
        return 0


def _callers() -> tuple[str, str]:
    """(nearest frame outside the connection plumbing, nearest outside genesis.db)."""
    site = origin = "?"
    try:
        frame = sys._getframe(2)
        while frame is not None:
            module = frame.f_globals.get("__name__", "?")
            if site == "?" and not module.startswith(_SITE_SKIP):
                site = f"{module}:{frame.f_code.co_name}"
            if not module.startswith(_ORIGIN_SKIP):
                origin = f"{module}:{frame.f_code.co_name}"
                break
            frame = frame.f_back
    except Exception:  # noqa: BLE001 - attribution is best-effort
        pass
    return site, origin


def _task_name() -> str:
    try:
        task = asyncio.current_task()
    except RuntimeError:
        return "-"
    return task.get_name() if task is not None else "-"


def _task() -> tuple[weakref.ref | None, str]:
    """(a weak reference to the running task, its name); ``(None, "-")``
    outside one. Not ``id()``: MEASURED, 20 tasks run one after another used 3
    addresses, so a finished writer and a later closer can share one."""
    try:
        task = asyncio.current_task()
    except RuntimeError:
        return None, "-"
    return (weakref.ref(task), task.get_name()) if task is not None else (None, "-")


def _same_task(a: weakref.ref | None, b: weakref.ref | None) -> bool:
    if a is None or b is None:
        return a is b
    task = a()
    return task is not None and task is b()


def _verb(sql: object) -> str:
    """The statement's first word, upper-cased, past any leading comments: the
    driver skips them before it decides a statement opens a transaction
    (MEASURED: a comment-led INSERT leaves one open). Leading statement
    separators are skipped too. Reads the first 2000 characters only, so a
    longer leading comment yields ``""``."""
    text = str(sql)[:2000].lstrip(_BLANK)
    while text.startswith(("--", "/*")):
        text = text.partition("\n" if text.startswith("--") else "*/")[2].lstrip(_BLANK)
    words = text.split(None, 1)
    return words[0].rstrip(";").upper() if words else ""


def _due(key: tuple) -> int | None:
    """Rate limit for the other-tasks'-writes line: None when *key* had a
    WARNING less than 60 s ago (the caller logs at INFO, and it is counted),
    else how many were logged at INFO since that WARNING."""
    now = _clock()
    prev = _last_writes.get(key)
    if prev is not None and now - prev < _LOG_INTERVAL_S:
        _suppressed_writes[key] = _suppressed_writes.get(key, 0) + 1
        return None
    if prev is None and len(_last_writes) >= _MAX_KEYS:
        _last_writes.clear()
        _suppressed_writes.clear()
    _last_writes[key] = now
    return _suppressed_writes.pop(key, 0)


def _loop_lagged(held_s: float) -> str:
    """Whether the loop-lag sampler recorded lag during the hold (``yes``/``no``)."""
    try:
        from genesis.util import loop_health

        return "yes" if loop_health.recently_lagging(held_s + _LAG_SLACK_S) else "no"
    except Exception:  # noqa: BLE001 - attribution is best-effort
        return "?"


class TxnHoldTracker:
    """Per-connection open-transaction bookkeeping. Not thread-safe: it is fed
    on the event-loop thread only, under the owning connection's asyncio lock,
    except :meth:`credit_fetch`, which a cursor's fetch calls outside that
    lock."""

    __slots__ = (
        "opened_at",
        "opener",
        "site",
        "origin",
        "task",
        "changes",
        "writes",
        "untracked",
        "cancelled_closer",
        "spill",
        "ended",
    )

    def __init__(self) -> None:
        self.opened_at: float | None = None
        self.opener = self.site = self.origin = self.task = ""
        # The connection's change counter at the last reading.
        self.changes: int | None = None
        # (task, site) -> [rows, task name, first statement, origin, rows is
        # an upper bound], for the open transaction. A writer past
        # _MAX_WRITERS keeps its task and loses its site: task -> [rows,
        # task name, rows is an upper bound]; past that many tasks too, the
        # rows go under no task.
        self.writes: dict[tuple[weakref.ref | None, str], list] = {}
        self.untracked: dict[weakref.ref | str | None, list] = {}
        # A COMMIT, END or ROLLBACK cancelled while the transaction was still
        # open: (verb, label, task, task name). The next operation settles it.
        self.cancelled_closer: tuple | None = None
        # A fetch left part of the counter's move uncredited: the next credit
        # may hold rows that are not its operation's own.
        self.spill = False
        # How many times an observation has seen a transaction end. A cursor
        # remembers it when its statement has run, and a fetch credits rows
        # only while it is unchanged: once the statement's transaction ended,
        # the rows the fetch counts are not pending in whatever is open now.
        self.ended = 0

    def observe(
        self,
        in_transaction: bool | None,
        sql: object,
        *,
        cancelled: bool = False,
        changes: int | None = None,
        failed: bool = False,
        many: bool = False,
        script: bool = False,
        reached: bool = True,
    ) -> None:
        """Record the connection's state after one operation (``sql``);
        ``changes`` is its change counter then (:func:`total_changes`),
        ``failed`` says the operation raised, ``many`` that it was an
        ``executemany`` (whose earlier rows stand when a later one fails),
        ``script`` that it was an ``executescript`` (which commits what is
        pending before it runs), and ``reached`` that a call was handed to the
        driver (for a cancelled operation: that one is still in flight)."""
        if in_transaction is not None:
            try:
                self._track_writes(
                    in_transaction,
                    sql,
                    cancelled,
                    changes,
                    failed and not many and not script,
                    script and reached,
                    failed,
                    cancelled and reached,
                )
            except Exception:  # noqa: BLE001 - observability must not break writes
                logger.debug("write attribution failed", exc_info=True)
        try:
            if in_transaction is None:
                return  # unreadable (closed, reconnecting): change nothing
            if in_transaction and self.opened_at is None:
                if sqlite_txn_hold_ms() <= 0:
                    return
                self.opened_at = _clock()
                self.opener = sql_label(sql)
                if cancelled:
                    self.site = self.origin = "(cancelled)"
                else:
                    self.site, self.origin = _callers()
                self.task = _task_name()
            elif not in_transaction and self.opened_at is not None:
                held_ms = (_clock() - self.opened_at) * 1000
                self.opened_at = None
                threshold = sqlite_txn_hold_ms()
                if threshold > 0 and held_ms >= threshold:
                    closer_site = "(cancelled)" if cancelled else _callers()[0]
                    _emit(
                        held_ms,
                        self.opener,
                        self.site,
                        self.origin,
                        self.task,
                        sql_label(sql),
                        closer_site,
                        _loop_lagged(held_ms / 1000),
                    )
        except Exception:  # noqa: BLE001 - observability must not break writes
            logger.debug("txn-hold tracking failed", exc_info=True)

    def credit_fetch(
        self,
        in_transaction: bool | None,
        sql: object,
        changes: int | None,
        rows: int,
        ended: int,
    ) -> None:
        """A fetch made its cursor's own row count grow by ``rows`` (``sql`` is
        the statement): a ``... RETURNING`` statement's rows are counted only
        when its cursor is exhausted, which is here. Credits that many to the
        fetching task, unless the statement's transaction has ended since it
        ran (``ended`` is :attr:`ended` as its cursor saw it then), and leaves
        the rest of the counter's move where it is."""
        try:
            if changes is None or self.changes is None or changes < self.changes:
                return
            moved = changes - self.changes
            if moved < rows:
                # An earlier observation already took this fetch's rows; what
                # moved since is some other operation's.
                self.spill = self.spill or moved > 0
                return
            # The rows are this fetch's own either way: the next operation is
            # not credited them.
            self.changes += rows
            self.spill = self.spill or moved > rows
            # Credited also when no transaction is open by now: the closer
            # that ran right behind the fetch is observed after it and settles
            # them. Not once an observation has seen the statement's
            # transaction end: a rollback discarded them then.
            if in_transaction is not None and ended == self.ended:
                self._credit(rows, sql, False)
        except Exception:  # noqa: BLE001 - observability must not break reads
            logger.debug("write attribution failed", exc_info=True)

    def _moved(self, changes: int | None) -> int:
        """Rows changed since the last reading of the counter."""
        if changes is None:
            return 0
        moved = changes - self.changes if self.changes is not None and changes > self.changes else 0
        self.changes = changes  # a reconnect starts the counter again
        return moved

    def _track_writes(
        self,
        in_transaction: bool,
        sql: object,
        cancelled: bool,
        changes: int | None,
        undone: bool,
        committed_first: bool,
        failed: bool,
        in_flight: bool,
    ) -> None:
        """Credit this operation's row changes to its task; when the pending
        changes end without a COMMIT, name whose they were. ``undone``: the
        operation raised and SQLite undid all of it. ``committed_first``: it
        was a script, and the driver committed what was pending before it."""
        earlier, self.cancelled_closer = self.cancelled_closer, None
        if earlier is not None and (
            not in_transaction or committed_first or _verb(sql) in _OPENERS
        ):
            # The worker thread runs operations in order, so the cancelled
            # COMMIT or ROLLBACK ran before this one did, and no transaction is
            # open now, or this operation may have opened it: what was pending
            # then is settled. (A transaction still open after an operation
            # that cannot open one is the old one: the closer did not end it.)
            if earlier[0] == "ROLLBACK":
                # Ended even with nothing pending: a `... RETURNING` statement
                # not fetched yet has no rows counted. A cancelled COMMIT is
                # not counted: SQLite refuses a commit while such a statement
                # is in progress (MEASURED), so it did not end that one.
                self.ended += 1
            if self.writes or self.untracked:
                pending, untracked = self.writes, self.untracked
                self.writes, self.untracked = {}, {}
                if earlier[0] == "ROLLBACK":
                    closer = (earlier[2], earlier[3], "(cancelled)", "(cancelled)")
                    self._report(
                        pending, "discarded", f"{earlier[1]} (cancelled)", closer, untracked
                    )
        if committed_first:
            # Whatever the script then left open is its own, new transaction.
            self.writes, self.untracked = {}, {}
        changed = self._moved(changes)
        spill, self.spill = self.spill, False
        if in_transaction:
            if changed and not undone:
                # A failed executemany or script is credited too: what ran
                # before the failing statement stands (an upper bound: the
                # failing one's triggers may have moved the counter). A failed
                # single statement is not: SQLite undid it whole.
                self._credit(changed, sql, cancelled, failed or spill)
            if in_flight:
                label = sql_label(sql)
                verb = _verb(sql)
                if verb in ("COMMIT", "END", "ROLLBACK") and not label.upper().startswith(
                    "ROLLBACK TO"
                ):
                    self.cancelled_closer = (verb, label, *_task())
            return
        self.ended += 1
        if not self.writes and not self.untracked:
            return
        # Out of a transaction: whatever was pending is settled, one way or the other.
        pending, untracked = self.writes, self.untracked
        self.writes, self.untracked = {}, {}
        verb = _verb(sql)
        if verb in _COMMITS and not undone:
            return
        outcome = "discarded" if verb in _DISCARDS else "unknown"
        closer = (*_task(), *(("(cancelled)", "(cancelled)") if cancelled else _callers()))
        self._report(pending, outcome, sql_label(sql), closer, untracked)

    def _credit(self, rows: int, sql: object, cancelled: bool, bound: bool = False) -> None:
        ref, task = _task()
        site, origin = ("(cancelled)", "(cancelled)") if cancelled else _callers()
        entry = self.writes.get((ref, site))
        if entry is not None:
            entry[0] += rows
            entry[4] = entry[4] or bound
        elif len(self.writes) < _MAX_WRITERS:
            self.writes[(ref, site)] = [rows, task, sql_label(sql), origin, bound]
        else:
            if ref not in self.untracked and len(self.untracked) >= _MAX_WRITERS:
                ref, task = _OVERFLOW, "others"  # too many tasks as well
            entry = self.untracked.setdefault(ref, [0, task, False])
            entry[0] += rows
            entry[2] = entry[2] or bound

    def _report(
        self, writes: dict, outcome: str, label: str, closer: tuple, untracked: dict
    ) -> None:
        ref, task, site, origin = closer
        theirs = [(key, w) for key, w in writes.items() if not _same_task(key[0], ref)]
        over = [w for key, w in untracked.items() if key is _OVERFLOW or not _same_task(key, ref)]
        if not theirs and not over:
            return  # a task undoing only its own writes is ordinary
        # Counted before the rate limit below, so a repeat logged at INFO, or
        # not logged, is counted too (#4511). Its own guard: a counting error
        # must never cost the line.
        try:
            _count_discard(outcome, label, theirs, over)
        except Exception:  # noqa: BLE001 - the count is best-effort
            logger.debug("shared-connection discard count failed", exc_info=True)
        skipped = _due(
            ("writes", site, origin, tuple(sorted({(key[1], w[3]) for key, w in theirs})))
        )
        (logger.info if skipped is None else logger.warning)(
            "sqlite pending writes of other tasks: outcome=%s by=%s at %s via %s task=%s; "
            "theirs: %s%s%s",
            outcome,
            label,
            site,
            origin,
            task,
            "; ".join(
                f"{'up to ' if w[4] else ''}{w[0]} row(s) task={w[1]} first={w[2]} "
                f"at {key[1]} via {w[3]}"
                for key, w in theirs
            )
            or f"none of the first {_MAX_WRITERS} writers",
            f" (+{'up to ' if any(w[2] for w in over) else ''}{sum(w[0] for w in over)} "
            f"row(s) past the first {_MAX_WRITERS} writers, "
            f"by task {', '.join(w[1] for w in over)})"
            if over
            else "",
            f" (+{skipped} more at INFO since the last warning)" if skipped else "",
        )


def _closer_kind(outcome: str, label: str) -> str:
    """The counter's closer kind, from the closing statement's word: an
    ``unknown`` outcome is the engine's own ending; ``<close>`` and
    ``<reconnect>`` are the connection's; anything else that discards is a
    ROLLBACK (a cancelled one included)."""
    if outcome == "unknown":
        return "engine"
    verb = _verb(label)
    if verb == "<CLOSE>":
        return "close"
    if verb == "<RECONNECT>":
        return "reconnect"
    return "rollback"


def _count_discard(outcome: str, label: str, theirs: list, over: list) -> None:
    """One event per writer origin among the discarded writes (``theirs``
    entries are ``(key, [rows, task, first, origin, upper])``), and one for the
    writes past the writer cap (``over`` entries are ``[rows, task, upper]``)
    under the origin ``others``. Synchronous: this runs under the connection's
    lock."""
    kind = _closer_kind(outcome, label)
    by_origin: dict[str, list] = {}
    for _key, w in theirs:
        entry = by_origin.setdefault(w[3], [0, False])
        entry[0] += w[0]
        entry[1] = entry[1] or bool(w[4])
    for origin, (rows, upper) in by_origin.items():
        write_counts.record(outcome, kind, origin, rows=rows, upper=upper)
    if over:
        write_counts.record(
            outcome, kind, "others", rows=sum(w[0] for w in over), upper=any(w[2] for w in over)
        )


def _emit(held_ms, opener, site, origin, task, closer, closer_site, loop_lag) -> None:
    now = _clock()
    key = (opener, origin)
    prev = _last.get(key)
    if prev is not None:
        last_at, last_held = prev
        if now - last_at < _LOG_INTERVAL_S and held_ms < 2 * last_held:
            _suppressed[key] = _suppressed.get(key, 0) + 1
            return
    elif len(_last) >= _MAX_KEYS:
        _last.clear()
        _suppressed.clear()
    _last[key] = (now, held_ms)
    skipped = _suppressed.pop(key, 0)
    logger.warning(
        "sqlite txn held: %.0fms opened_by=%s at %s via %s task=%s closed_by=%s at %s "
        "loop_lag=%s%s",
        held_ms,
        opener,
        site,
        origin,
        task,
        closer,
        closer_site,
        loop_lag,
        f" (+{skipped} suppressed)" if skipped else "",
    )


def _reset() -> None:
    """Clear the rate-limit tables and the discard counter (tests)."""
    _last.clear()
    _suppressed.clear()
    _last_writes.clear()
    _suppressed_writes.clear()
    write_counts._reset()
