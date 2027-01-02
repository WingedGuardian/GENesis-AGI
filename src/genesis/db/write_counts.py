"""Count the shared connection's discards of other tasks' writes, and save the counts.

The shared ``SerializedConnection`` serialises statements, not transactions,
so one task's ROLLBACK, a ``close()`` or a reconnect discards every other
task's uncommitted writes, while their later COMMIT returns normally (#4511).
The write-tracking instrument (``_txn_hold.TxnHoldTracker._report``) names
each such discard in a log line; it also calls :func:`record` here, so the
rate survives the journal's retention.

One counter per process, shared by all of its tracked connections, keyed by
(event, closer kind, writer origin) and holding [events, rows, rows upper
bound flag]. ``event`` is ``discarded`` or ``unknown`` as the instrument names
its outcome; the closer kind is ``rollback``, ``close``, ``reconnect``, or
``engine`` for an ``unknown`` outcome; the origin is the writer's ``via``
origin, or ``others`` for writes past the instrument's writer cap.

:func:`record` runs under the shared connection's lock: it is synchronous dict
arithmetic and awaits nothing. :func:`flush` adds the counts to
``shared_db_write_counts`` on a connection it owns (``owned_write``), never the
shared one; it takes its delta by swapping the counter for an empty one with
no await in between, so two overlapping flushes never write the same events,
and merges a delta back only when its write failed with an ``Exception``.

Top-level imports are the standard library only: ``genesis.db.connection``
imports ``_txn_hold`` at import time, which imports this module.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
import weakref
from datetime import UTC, datetime, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)

TABLE = "shared_db_write_counts"
DISCARD_EVENTS = ("discarded", "unknown")
# Shutdown and process-exit flush limit (owner decision, 5 s): a stop that
# overruns systemd's 90 s timeout skips the clean-stop record. A bounded flush
# uses FLUSH_LOCK_WAIT_MS, so its lock retries end near 4 s; only the open's
# journal_mode read, which runs before that PRAGMA, can wait longer (the 5 s
# connect timeout, and only behind a lock that also blocks readers).
FLUSH_LIMIT_S = 5.0
RETENTION_DAYS = 400
# The flush connection's SQLite lock wait. Cancelling a flush cancels only the
# await: a BEGIN IMMEDIATE blocked on the driver's thread keeps waiting out its
# busy_timeout (MEASURED: a 1 s limit took 5.07 s at the server's 5 s timeout,
# 15.1 s at the MCP processes' 15 s). At 500 ms per try, the owned unit's
# retries (4 tries plus about 2 s of backoff) end near 4 s, inside
# FLUSH_LIMIT_S; a flush that loses keeps its delta for the next one. Every
# flush that can be cancelled uses it: at stop, an MCP process's periodic
# flush (its exit cancels it), and the server's 10-minute job (the scheduler's
# shutdown cancels a running job, and the job's delta merges back only after
# its lock wait, which must end before the final flush runs).
FLUSH_LOCK_WAIT_MS = 500
# An MCP tool process's flush period (spec AM-19, owner decision 706ca89b).
# Claude Code ends a stdio MCP process on Linux with SIGINT, SIGTERM 100 ms
# later and SIGKILL 400 ms after that, and closes stdin only on Windows, so
# the exit flush never runs there (MEASURED: 0 rows in 6 of 6 runs of a real
# FastMCP stdio server under that sequence). This period bounds what a
# session end loses. A flush with nothing counted opens no connection.
MCP_FLUSH_INTERVAL_S = 30.0

_counts: dict[tuple[str, str, str], list[int]] = {}
_flush_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)
_missing_table_logged = False
# The lever as last read (None: not read yet). record() runs under the shared
# connection's lock, so it never reads the settings file: it counts until the
# lever has been read (at priming or a flush), and a flush that finds the lever
# off drops what was counted. Each flush re-reads the file, so a change takes
# effect within one flush interval.
_enabled: bool | None = None

_UPSERT = """
    INSERT INTO shared_db_write_counts
        (day, process, event, closer, origin, events, rows, rows_upper_bound)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT (day, process, event, closer, origin) DO UPDATE SET
        events = events + excluded.events,
        rows = rows + excluded.rows,
        rows_upper_bound = MAX(rows_upper_bound, excluded.rows_upper_bound)
"""


def enabled() -> bool:
    """The operator lever (setting ``db_write_counts`` and the environment
    switch), read fresh. Anything unreadable reads as off."""
    try:
        from genesis.db.write_counts_config import effective_mode

        return effective_mode() == "on"
    except Exception:
        logger.debug("db_write_counts lever unreadable; reading it as off", exc_info=True)
        return False


def record(
    event: str, closer: str, origin: str, *, events: int = 1, rows: int = 0, upper: bool = False
) -> None:
    """Add one key's events and rows to this process's counter (synchronous;
    nothing when the lever is off)."""
    if _enabled is False:
        return
    entry = _counts.get((event, closer, origin))
    if entry is None:
        _counts[(event, closer, origin)] = [events, rows, int(bool(upper))]
    else:
        entry[0] += events
        entry[1] += rows
        entry[2] = entry[2] or int(bool(upper))


def take() -> dict[tuple[str, str, str], list[int]]:
    """The counter's contents, leaving it empty (a swap, no await)."""
    global _counts
    delta, _counts = _counts, {}
    return delta


def merge_back(delta: dict[tuple[str, str, str], list[int]]) -> None:
    """Return a delta whose write failed, adding to what was counted since."""
    for key, (events, rows, upper) in delta.items():
        entry = _counts.get(key)
        if entry is None:
            _counts[key] = [events, rows, upper]
        else:
            entry[0] += events
            entry[1] += rows
            entry[2] = entry[2] or upper


def pending_events() -> int:
    """Events counted and not yet taken by a flush."""
    return sum(entry[0] for entry in _counts.values())


def _flush_lock() -> asyncio.Lock:
    """This event loop's flush lock. Every flush holds it from its lever read
    and emptiness check to its commit or merge-back, so a flush cancelled
    mid-write (the server's scheduled job, at stop) puts its counts back
    before the next flush (the final one at stop) reads the counter. One per
    loop, because a process's tests run several loops."""
    loop = asyncio.get_running_loop()
    lock = _flush_locks.get(loop)
    if lock is None:
        lock = _flush_locks[loop] = asyncio.Lock()
    return lock


async def flush(
    db_path: str | Path,
    *,
    process: str,
    reraise: bool = False,
    lock_wait_ms: int | None = None,
) -> int | None:
    """Add this process's counts to ``shared_db_write_counts``, on the UTC day
    of the flush, in one owned write unit on the database file at ``db_path``.

    Returns the number of events written (0 when nothing was counted, or the
    lever is off: then no connection is opened), or None when the write
    failed. A failed write (any ``Exception``, a missing table included) keeps
    its delta for the next flush, logs, and raises only with ``reraise``. A
    cancellation merges back only before COMMIT was queued; after that the
    rows may already be saved. ``lock_wait_ms`` shortens the connection's
    SQLite lock wait, for a flush that may be cancelled. With the lever off,
    counts already held are dropped, so none is saved later under the wrong
    day. Flushes in one process run one at a time (``_flush_lock``); only
    this function takes that lock, since the others call it."""
    async with _flush_lock():
        return await _flush_locked(
            db_path, process=process, reraise=reraise, lock_wait_ms=lock_wait_ms
        )


async def _flush_locked(
    db_path: str | Path, *, process: str, reraise: bool, lock_wait_ms: int | None
) -> int | None:
    global _missing_table_logged, _enabled
    _enabled = enabled()
    if not _enabled:
        take()
        return 0
    if not _counts:
        return 0
    from genesis.db import owned_write  # before take(): an import error keeps the counts

    delta = take()
    day = datetime.now(UTC).strftime("%Y-%m-%d")
    params = [
        (day, process, event, closer, origin, events, rows, upper)
        for (event, closer, origin), (events, rows, upper) in delta.items()
    ]
    committing = False
    try:
        async with owned_write.owned_connection_at(db_path) as own:
            if lock_wait_ms is not None:
                await own.execute(f"PRAGMA busy_timeout={int(lock_wait_ms)}")
            async with owned_write._write_unit(own, "discard-count flush"):
                await own.executemany(_UPSERT, params)
                committing = True
    except asyncio.CancelledError:
        if not committing:
            merge_back(delta)
        raise
    except Exception as exc:
        merge_back(delta)
        if isinstance(exc, sqlite3.OperationalError) and f"no such table: {TABLE}" in str(exc):
            if not _missing_table_logged:
                _missing_table_logged = True
                logger.info(
                    "%s is absent (schema not migrated yet); %d discard event(s) kept in memory",
                    TABLE,
                    sum(row[5] for row in params),
                )
        elif isinstance(exc, owned_write.WriteBusy):
            # Another writer held the lock through every retry: a deferral.
            # A caller that asked for the raise (the server job) logs it itself.
            if not reraise:
                logger.info(
                    "discard-count flush deferred (database busy); "
                    "%d event(s) kept for the next flush",
                    sum(row[5] for row in params),
                )
        else:
            logger.warning(
                "discard-count flush failed; %d event(s) kept for the next flush",
                sum(row[5] for row in params),
                exc_info=True,
            )
        if reraise:
            raise
        return None
    return sum(row[5] for row in params)


async def flush_within(db_path: str | Path, *, process: str, limit: float | None = None) -> None:
    """One flush under a time limit (default :data:`FLUSH_LIMIT_S`, read at
    call time), for a stopping process. Never raises an ``Exception``; at the
    limit it logs how many events were dropped."""
    limit = FLUSH_LIMIT_S if limit is None else limit
    waiting = pending_events()
    try:
        await asyncio.wait_for(
            flush(db_path, process=process, lock_wait_ms=FLUSH_LOCK_WAIT_MS), limit
        )
    except TimeoutError:
        # Both counts, since neither alone is the loss: the first misses counts
        # a cancelled flush had taken and not yet put back; the second misses a
        # write cut off at COMMIT, which may or may not have been saved.
        logger.warning(
            "discard-count flush did not finish within %.0f s; %d event(s) left in "
            "memory and lost at exit; %d were pending when it began (a write cut "
            "off at COMMIT may or may not have been saved)",
            limit,
            pending_events(),
            waiting,
        )
    except Exception:
        logger.warning("discard-count flush at stop failed", exc_info=True)


async def _flush_every(db_path: str | Path, process: str, interval: float) -> None:
    while True:
        await asyncio.sleep(interval)
        await flush(db_path, process=process, lock_wait_ms=FLUSH_LOCK_WAIT_MS)


def prime_lever() -> None:
    """Read the lever now, outside any lock, so no count reads the file."""
    global _enabled
    _enabled = enabled()


@contextlib.asynccontextmanager
async def flushing(db_path: str | Path, *, process: str, interval: float = MCP_FLUSH_INTERVAL_S):
    """For a process with no scheduler (a session's MCP tool process, the
    shared HTTP service): a background task flushes every ``interval`` seconds,
    and one bounded flush runs when the context exits, a cancelled exit
    included. Tool calls never wait on it: it writes on its own connection.

    A process killed before its exit (Claude Code's stdio close, see
    ``MCP_FLUSH_INTERVAL_S``) loses what it counted since the last period."""
    # Imported before the yield: an import error inside ``finally`` would
    # replace the exception in flight and skip the flush.
    import anyio

    from genesis.util.tasks import tracked_task

    prime_lever()
    task = tracked_task(
        _flush_every(db_path, process, interval),
        name=f"discard-count flush ({process})",
        logger=logger,
    )
    try:
        yield
    finally:
        task.cancel()
        # Shielded from anyio's cancel scopes, which cancel every await inside
        # them; asyncio.wait never consumes a cancellation of this task. A
        # cancellation that brought us here propagates when the block ends. The
        # cancelled periodic flush ends after at most one SQLite lock wait (its
        # counts merge back first); flush_within's limit bounds the final one.
        with anyio.CancelScope(shield=True):
            await asyncio.wait([task])
            await flush_within(db_path, process=process)


async def prune_older_than(db, *, days: int = RETENTION_DAYS) -> int:
    """Delete rows whose UTC day is more than ``days`` days ago; the number deleted."""
    cutoff = (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%d")
    cursor = await db.execute("DELETE FROM shared_db_write_counts WHERE day < ?", (cutoff,))
    await db.commit()
    return cursor.rowcount


def _reset() -> None:
    """Clear the counter, the cached lever and the once-only notes (tests)."""
    global _missing_table_logged, _enabled
    _counts.clear()
    _missing_table_logged = False
    _enabled = None
    from genesis.db import write_counts_config

    write_counts_config._last_problem = None
