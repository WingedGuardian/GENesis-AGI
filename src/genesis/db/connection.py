"""Database connection management for Genesis v3.

Provides async SQLite access via aiosqlite with WAL mode.
Wraps the connection in SerializedConnection to prevent concurrent
coroutines from interleaving execute+commit and locking the connection.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable, Generator, Iterable
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from threading import Thread
from typing import Any

import aiosqlite
from aiosqlite.context import Result

from genesis.db import lock_holders
from genesis.db._slow_log import timed
from genesis.db._txn_hold import TxnHoldTracker, rowcount, total_changes

# BUSY_TIMEOUT_MS moved to genesis.env (it is an env-tunable default; env.py
# sits below this module in the import graph) — re-exported here for the many
# historical `from genesis.db.connection import BUSY_TIMEOUT_MS` importers.
from genesis.env import BUSY_TIMEOUT_MS as BUSY_TIMEOUT_MS
from genesis.env import db_busy_timeout_ms, genesis_db_path

logger = logging.getLogger(__name__)

DEFAULT_DB_PATH = genesis_db_path()


class ConnectionCleanupError(RuntimeError):
    """An open failed and closing its partial connection also failed."""


async def drain_connection_worker(connection: aiosqlite.Connection) -> None:
    """Join a stopped driver worker before releasing owned connection capacity.

    aiosqlite 0.21 is a Thread; 0.22 holds one in _thread. Its failed-connect
    path queues a stop without awaiting it, and close() then does nothing.
    Retaining only the opening task therefore does not drain failed opens.
    Sources: omnilib/aiosqlite v0.21.0 and v0.22.1, core.py _connect/close.
    This must run after failure/close, within cancellation-protected ownership.
    """
    worker = getattr(connection, "_thread", connection)
    if not isinstance(worker, Thread):
        raise ConnectionCleanupError("Cannot establish database worker ownership")
    if worker.ident is not None:
        await asyncio.to_thread(worker.join)


def connect_sqlite_rw(
    path: str | Path = DEFAULT_DB_PATH, *args: Any, **kwargs: Any
) -> sqlite3.Connection:
    """Return a synchronous RW connection after enforcing DB admission.

    Admission is QUARANTINE — "this artifact failed an integrity check". It
    is deliberately not more than that: a maintenance fence was built and
    removed before shipping (see :mod:`genesis.db.admission`), so nothing here
    protects a database an operator is replacing. Do not write recovery
    procedure against a guarantee this does not make.

    The assertion takes the caller's spelling, before the ``.resolve()``
    below, so the path checked is the path the caller named.
    """
    from genesis.db.admission import assert_admitted

    admission_path = Path(path).expanduser()
    assert_admitted(admission_path)
    # A weakref-able subclass, so a lock-holder snapshot can name this
    # connection; skipped when the caller chose its own factory (keyword, or
    # positional: it is sqlite3.connect's 6th parameter).
    tracked = "factory" not in kwargs and len(args) < 5
    if tracked:
        kwargs["factory"] = lock_holders.TrackedSqliteConnection
    resolved = admission_path.resolve()
    conn = sqlite3.connect(str(resolved), *args, **kwargs)
    if tracked:
        lock_holders.register(conn, db_path=resolved, kind="sqlite3")
    return conn


class _GuardedAiosqliteConnector:
    """Preserve aiosqlite's dual await/context API with open-time guards."""

    def __init__(
        self, db_path: Path, kwargs: dict[str, Any], admission_path: Path | None = None,
        *, existing_only: bool = False, owned: bool = False,
    ) -> None:
        self._db_path = db_path
        # The caller's ORIGINAL spelling, kept for admission checks only, so
        # the path asserted is the path the caller named rather than whatever
        # it resolves to.
        self._admission_path = admission_path if admission_path is not None else db_path
        self._kwargs = kwargs
        self._existing_only = existing_only
        self._owned = owned
        self._connection: aiosqlite.Connection | None = None
        # Who asked for this connection, for a lock-holder snapshot; taken now,
        # while the requesting code is still on the stack.
        self._site = lock_holders.caller_site()

    async def _open(self) -> aiosqlite.Connection:
        from genesis.db.admission import assert_admitted

        # Construction and opening are separate for aiosqlite.  Re-check here
        # so a connector retained before admission changed cannot open after.
        assert_admitted(self._admission_path)
        target = (
            self._db_path.as_uri() + "?mode=rw"
            if self._existing_only else str(self._db_path)
        )
        connector = aiosqlite.connect(target, **self._kwargs)
        try:
            connection = await connector
        except BaseException as open_error:
            if self._owned:
                try:
                    await drain_connection_worker(connector)
                except BaseException as drain_error:
                    open_error.add_note(f"worker drain failed: {drain_error!r}")
                    raise ConnectionCleanupError("Could not drain failed open") from open_error
            raise
        try:
            # Quarantine may have become active while the worker thread
            # opened SQLite.  Never return that newly opened writable handle.
            assert_admitted(self._admission_path)
        except BaseException as open_error:
            try:
                await connection.close()
                if self._owned:
                    await drain_connection_worker(connection)
            except BaseException as close_error:
                open_error.add_note(f"connection cleanup failed: {close_error!r}")
                if self._owned:
                    raise ConnectionCleanupError("Could not close rejected connection") from open_error
            raise
        self._connection = connection
        lock_holders.register(connection, db_path=self._db_path, kind="aiosqlite", site=self._site)
        return connection

    def __await__(self) -> Generator[Any, None, aiosqlite.Connection]:
        return self._open().__await__()

    async def __aenter__(self) -> aiosqlite.Connection:
        return await self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        if self._connection is not None:
            await self._connection.close()


def connect_aiosqlite_rw(
    path: str | Path = DEFAULT_DB_PATH,
    *,
    existing_only: bool = False,
    owned: bool = False,
    **kwargs: Any,
) -> _GuardedAiosqliteConnector:
    """Return an awaitable/context-manager guarded through actual DB open.

    The default remains create-capable. ``existing_only=True`` opens an encoded
    file URI in SQLite's ``mode=rw`` so a missing database cannot be created,
    while retaining the same pre/post-open quarantine checks. This option
    requires URI handling; explicitly disabling it is an error.

    ``owned=True`` is for a caller that counts its connections: a failed open
    joins the driver's worker before returning, and a failed cleanup raises
    :class:`ConnectionCleanupError` so the caller keeps that capacity held.
    """
    from genesis.db.admission import assert_admitted

    if existing_only:
        if not kwargs.get("uri", True):
            raise ValueError("existing_only requires uri=True")
        kwargs["uri"] = True
    admission_path = Path(path).expanduser()
    assert_admitted(admission_path)
    db_path = admission_path.resolve()
    return _GuardedAiosqliteConnector(
        db_path, kwargs, admission_path=admission_path, existing_only=existing_only, owned=owned,
    )


@asynccontextmanager
async def connect_aiosqlite_ro(
    path: Path, *, timeout: float,
) -> AsyncIterator[aiosqlite.Connection]:
    """Read committed WAL data with admission checked on both sides of open."""
    from genesis.db.admission import assert_admitted

    assert_admitted(path)
    async with aiosqlite.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=timeout) as db:
        assert_admitted(path)
        yield db


# Per-connection page cache. Negative = KiB (SQLite convention), so -262144 is
# 256 MiB. SQLite's default is ~2 MiB, which forces hot read paths to keep
# re-fetching pages instead of holding Genesis's working set resident. This is
# per *connection*, so the long-lived server + MCP connections each hold up to
# this much — a few GiB total against a 36 GiB budget, comfortably within range.
CACHE_SIZE_KIB = -262144

# Read-only recall pool (follow-up ac27b693). Recall's read stages open a
# dedicated mode=ro pool so they stop queuing behind the WHOLE server's write
# traffic on the single SerializedConnection lock. Per-connection page cache is
# deliberately MODEST here: the writer holds 256 MiB (CACHE_SIZE_KIB), but a read
# pool multiplies the cache by its size, so bound each RO connection to keep the
# pool cheap on small installs (64 MiB × a few connections stays comfortable).
RO_CACHE_SIZE_KIB = -65536  # 64 MiB per read-only connection

# Default read-pool size — DERIVED from the host, not a fixed number.
#
# The previous fixed 4 was justified as "reads are sub-second, so a handful of
# parallel readers clears the checkout queue fast". MEASURED 2026-09-08 on a live
# install, that premise is false: reads are NOT sub-second under concurrency (the
# recall stage alone reached ~2.4s at 6 concurrent recalls). MEASURED against the
# then-shipped pool of 4, varying CONCURRENCY: 0 request-budget timeouts at 1, 2
# and 4 concurrent recalls, 1/16 at 6, and 7/16 at 8, against a 4.5s route budget.
#
# STATE THE INFERENCE AS AN INFERENCE, because an earlier draft of this comment
# did not: the experiment varied concurrency and held pool size FIXED at 4, so it
# does not by itself establish that the knee sits AT the pool size — only that
# timeouts begin once concurrency exceeds 4. That reading is strongly supported
# by the mechanism (the (size+1)th recall blocks on checkout — designed
# backpressure documented on ReadConnectionPool below, not a defect) and by the
# `recall` stage scaling near-linearly with N while `embed` stays flat, which is
# the serialisation signature. It is NOT supported by a pool-size sweep, because
# none was run. A sweep varying size at fixed concurrency is what would close it.
#
# Each connection is one genuinely-parallel reader backed by one OS thread, so
# CPU count is the honest driver: more readers than cores buys queueing, not
# parallelism. Both bounds are explicit rather than implied:
#   floor 4    — the previously shipped value, so a low-core box never REGRESSES.
#   ceiling 12 — bounds the worst-case page cache (12 x RO_CACHE_SIZE_KIB =
#                768 MiB) and covers observed session concurrency with headroom.
#
# The ceiling reads alarming next to the "a read pool multiplies the cache by its
# size" note above, so the resident cost was MEASURED rather than assumed:
# SQLite's cache_size is a LAZY ceiling, not an allocation. Against a ~88k-row
# database driving real recall-shaped queries at full concurrency, a connection
# costs ~0.65 MiB to open and ~5 MiB resident after sustained traffic — so 8
# connections cost ~40 MiB, not 512 MiB. A much larger database or a wider scan
# could push nearer the ceiling, which is why the ceiling exists at all.
#
# Overridable per install via GENESIS_RECALL_READ_POOL_SIZE; floor of 1 enforced
# in the pool itself.
MIN_READ_POOL_SIZE = 4
MAX_READ_POOL_SIZE = 12

# Per-SESSION read-pool size — a different ROLE, so a different number.
#
# There are exactly two pool constructors, and they have different CARDINALITY:
#   runtime/init/memory.py    ONE per box  — the server, fielding EVERY session's
#                             per-prompt recall against a 4.5s route budget.
#   scripts/genesis_mcp_server.py  N per box — an MCP child per CC session,
#                             serving that ONE session's explicit memory_recall
#                             calls, which arrive essentially sequentially.
# Sizing both from one host-derived default multiplies it by N: MEASURED with 6
# live MCP children on an 8-core box, the derived size would open 7 x 8 = 56
# pooled connections instead of 7 x 4 = 28 — roughly +140 MiB at the measured
# ~5 MiB resident per connection, on a container already near its cgroup limit.
# The core-bounded-parallelism argument does not survive that either: N
# independent processes each sizing from the full host count share no budget.
#
# 2, and the number rests on the MEMORY arithmetic plus the bounded checkout
# below — NOT on the two rationales a first draft gave, both of which were false
# and are recorded here so they are not re-invented:
#   "a session's MCP recalls are one-at-a-time" — FALSE. The MCP SDK starts a
#     task per incoming message with no semaphore, and parallel subagents share
#     the parent's MCP connection, so one child genuinely receives concurrent
#     tool calls. Sequencing was an assumption about model behaviour, not a
#     property of the system.
#   "the second slot is headroom for a concurrent write-back" — IMPOSSIBLE. This
#     pool is mode=ro; a write through a pooled handle raises SQLITE_READONLY,
#     which tests/test_db/test_read_pool.py asserts directly. Write-backs run on
#     the shared SerializedConnection. The second slot buys exactly the parallel
#     read throughput that sentence denied.
# What actually makes a small per-session pool safe is that checkout is BOUNDED
# (DEFAULT_CHECKOUT_TIMEOUT_S): exhaustion degrades to the shared connection —
# the pre-pool path — so a small pool costs LATENCY, never liveness. Without
# that bound, halving the pool would have doubled the chance of an unbounded
# wait in a process with no route timeout to catch it.
# Net effect with 6 sessions: (6 x 2) + 8 = 20 connections, FEWER than today's 28,
# while the central pool that actually hit the checkout knee doubles.
DEFAULT_SESSION_READ_POOL_SIZE = 2

# How long a caller waits for a free connection before taking the documented
# fallback (the shared connection) instead of waiting longer.
#
# This exists because the pool's own class docstring outsources the bound to
# "the route's own timeout", which is TRUE ONLY inside genesis-server. An MCP
# child serves tool calls with no route budget, so an unbounded checkout there
# waits forever — and a hung MCP tool call is effectively unrecoverable short of
# the user interrupting, since the client-side tool timeout is enormous.
#
# 10s, and the two bounds that pick it:
#   ABOVE normal contention. A recall's individual pooled reads are short; the
#   slowest measured recall STAGE was ~2.4s and it spans several checkouts, so
#   10s is far above anything a healthy holder needs. Timing out below that
#   would thrash — every busy moment would abandon the pool.
#   BELOW the busy_timeout a holder can legitimately absorb (15000ms in MCP
#   children, per genesis_mcp_server.py; 5000ms default elsewhere). A reader
#   parked behind a WAL checkpoint can hold its slot for that whole window; the
#   right response for everyone BEHIND it is to stop waiting and use the shared
#   connection, not to inherit its stall.
# Falling back is cheap and correct: it is exactly the pre-pool code path, and
# the pool is documented as an OPTIMISATION that must never make a read worse.
DEFAULT_CHECKOUT_TIMEOUT_S = 10.0


def available_cpu_count() -> int | None:
    """CPUs available to THIS PROCESS, not to the host.

    ``os.cpu_count()`` reports the host's logical CPUs, so inside a container
    constrained by ``host-setup.sh --cpus N`` it OVERREPORTS: a 4-CPU container on
    a 32-core host would size the pool from 32 and open the ceiling's worth of
    readers, which is precisely the "more readers than cores buys queueing" case
    the bounds exist to avoid. ``sched_getaffinity`` is what ``nproc`` reads.

    Mirrors ``genesis.cc.session_cap._cpu_count``, whose docstring already
    records this container behaviour. Deliberately DUPLICATED rather than
    imported: ``db.connection`` is a low-level module and importing from
    ``genesis.cc`` would invert the dependency direction. Worth consolidating
    into a shared util if a third caller appears.
    """
    try:
        return len(os.sched_getaffinity(0)) or None
    except (AttributeError, OSError):
        # Not Linux, or affinity unreadable — fall back to the host count.
        return os.cpu_count()


def derive_read_pool_size(cpu_count: int | None) -> int:
    """Clamp a process-available CPU count into the read-pool bounds above.

    A function rather than an inline expression so the derivation has a testable
    seam: ``DEFAULT_READ_POOL_SIZE`` is evaluated at import time, so a test that
    monkeypatches the count source and re-reads the constant measures nothing
    (the module is already cached). ``cpu_count`` is passed in for the same
    reason. ``None`` (an unknowable count) takes the floor, never 1.
    """
    return max(MIN_READ_POOL_SIZE, min(cpu_count or MIN_READ_POOL_SIZE, MAX_READ_POOL_SIZE))


DEFAULT_READ_POOL_SIZE = derive_read_pool_size(available_cpu_count())

# Schema migrations run rarely (deploy / server startup) but must win the write
# lock even when other processes (concurrent CC-session MCP servers) are writing.
# A generous timeout lets the migration's BEGIN IMMEDIATE and its COMMIT-time
# autocheckpoint wait out that contention instead of failing with
# "database is locked". The runner reconciles against schema_migrations either
# way, but this keeps the common case quiet.
MIGRATION_BUSY_TIMEOUT_MS = 60000

# Application-level lock-retry schedule (WS-1 PR-1, follow-up 2d88740d).
# "database is locked" under a multi-process write convoy is usually a LOST
# busy-wait poll race, not a long-held lock: SQLite's busy_timeout handler has no
# queue fairness, so with N processes writing in bursts one waiter can lose every
# re-poll for its whole timeout. A short jittered retry re-enters the race
# desynchronized and wins the writer slot in almost all such episodes. Delays are
# sleeps BETWEEN attempts — every attempt still gets the full PRAGMA busy_timeout
# wait inside SQLite first.
#
# ACCEPTED WORST CASE (deliberate, per-process): an EXHAUSTED episode holds the
# SerializedConnection's asyncio lock for every attempt + backoff — on the
# server's 5s default ≈ 4x5s + ~1.75s ≈ 22s with all of that process's shared-
# connection DB ops queued behind it (MCP children set 15s → ≈62s, argued at
# their setdefault site in scripts/genesis_mcp_server.py). Why acceptable: an
# exhausted episode requires ONE write to lose four consecutive full
# busy_timeout waits — i.e. a continuously-wedged writer slot for the whole
# window, a regime where every write in every process is failing regardless and
# failing this one faster helps nothing. The common convoy-loss case clears in
# the first 250ms retry and never blocks anyone longer than today's single 5s
# wait. Regression signal: the exhaustion WARN below firing in a QUIET period
# (no concurrent sessions) means a genuine long-holder, not convoy loss —
# reopen that hunt rather than tuning these delays.
_WRITE_RETRY_DELAYS: tuple[float, ...] = (0.25, 0.5, 1.0)

# ±20% jitter so waiters that lost the SAME poll race don't re-collide in
# lockstep on each retry.
_JITTER_LOW = 0.8
_JITTER_HIGH = 1.2

# Test seam: tests patch `connection._async_sleep` rather than asyncio.sleep
# (patching the shared asyncio module would affect every other coroutine in the
# test process, including pytest-asyncio's own machinery).
_async_sleep = asyncio.sleep


def _is_lock_error(exc: BaseException) -> bool:
    """True for SQLite lock errors: "database is locked" (SQLITE_BUSY) AND
    "database table is locked" (SQLITE_LOCKED), case-insensitive.

    Same predicate shape as ``db/migrations/runner.py`` — duplicated, not
    imported: this module is lower-level than the migration runner and must not
    depend on it.
    """
    return isinstance(exc, sqlite3.OperationalError) and "locked" in str(exc).lower()


class SerializedConnection:
    """Proxy that serializes all DB operations through an asyncio.Lock.

    Genesis shares a single aiosqlite.Connection across all subsystems.
    Without serialization, concurrent coroutines can simultaneously call
    execute/commit on the underlying connection, corrupting the aiosqlite
    thread's transaction state and leaving in_transaction=True permanently
    (requiring a server restart).

    The lock ensures only one coroutine touches the underlying connection
    at a time.  Each method acquires and releases the lock independently,
    so two coroutines doing ``execute(); commit()`` may interleave at the
    method boundary (A.execute → B.execute → A.commit → B.commit).  This
    is safe: both operations execute serially on aiosqlite's background
    thread, and commit() flushes all pending work.  The lock prevents the
    actual failure mode — simultaneous access to the connection.

    Reads are serialized behind the same lock as writes.  SQLite
    operations are sub-millisecond (~1.8ms for write+commit), so the
    overhead is negligible.  A read-write lock could be used if read
    contention becomes measurable.

    execute/executemany/execute_fetchall/execute_insert/executescript
    return aiosqlite.context.Result objects (not coroutines) so that
    both ``await db.execute(...)`` and ``async with db.execute(...) as cur:``
    patterns continue to work transparently.
    """

    # Attributes that live on the proxy itself, not the wrapped connection.
    _OWN_ATTRS = frozenset(
        {
            "_conn",
            "_lock",
            "_reconnect_fn",
            "_consecutive_errors",
            "_max_errors",
            "_db_path",
            "_holder",
            "_cancelled_holder",
            "_inflight",
            "_txn_hold",
            "_driver_called",
        }
    )

    _MAX_LOCK_ERRORS = 5

    def __init__(
        self,
        conn: aiosqlite.Connection,
        *,
        reconnect_fn: Callable[[], Awaitable[aiosqlite.Connection]] | None = None,
        db_path: Path | None = None,
    ) -> None:
        object.__setattr__(self, "_conn", conn)
        object.__setattr__(self, "_lock", asyncio.Lock())
        object.__setattr__(self, "_reconnect_fn", reconnect_fn)
        object.__setattr__(self, "_consecutive_errors", 0)
        object.__setattr__(self, "_max_errors", self._MAX_LOCK_ERRORS)
        object.__setattr__(self, "_db_path", db_path)
        # Slow-statement attribution (genesis.db._slow_log): the SQL holding the
        # lock, the last one cancelled while holding it (its statement keeps
        # running on the worker thread), and the cursor fetches in progress, in
        # the order they were queued (one entry per fetch, removed by that fetch
        # alone: fetches on different cursors overlap and finish in any order).
        object.__setattr__(self, "_holder", None)
        object.__setattr__(self, "_cancelled_holder", None)
        object.__setattr__(self, "_inflight", {})
        # Whether the operation holding the lock has a call handed to the
        # driver: false while it is refused admission or sleeps before a retry.
        # Reset per operation and read only by that operation's observation.
        object.__setattr__(self, "_driver_called", False)
        # Long-held write transactions (genesis.db._txn_hold): who opened one
        # that kept the database's writer slot past the threshold.
        object.__setattr__(self, "_txn_hold", TxnHoldTracker())
        # Rows this connection changed before it was wrapped are nobody's here.
        self._txn_hold.changes = total_changes(conn)
        # Named in a lock-holder snapshot of its database (weakly held); the
        # site is the code that opened it (get_db's caller, for get_db).
        if db_path is not None:
            lock_holders.register(self, db_path=db_path, kind="serialized")

    # -- Attribute passthrough (e.g. row_factory, in_transaction) ----------

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name in self._OWN_ATTRS:
            object.__setattr__(self, name, value)
        else:
            setattr(self._conn, name, value)

    # -- Error tracking and recovery ----------------------------------------

    @asynccontextmanager
    async def _locked_timed(
        self, sql: str, *, many: bool = False, script: bool = False
    ) -> AsyncIterator[None]:
        """Hold ``self._lock`` for one operation, timing the wait and the run.

        A slow operation is named in the log (``genesis.db._slow_log``) with
        what it was most likely stuck behind: a cursor fetch still running on
        the worker thread, else the lock holder when it started waiting, else a
        statement cancelled while holding the lock (it keeps running after the
        lock is released). ``sql`` is the statement text; parameters never
        reach it."""
        if self._inflight:
            # aiosqlite runs one request queue, first in first out: the oldest
            # fetch still in progress is the one ahead of this statement.
            blocked_by = next(iter(self._inflight.values()))
        elif self._lock.locked():
            blocked_by = self._holder
        else:
            blocked_by = self._cancelled_holder
        with timed(sql, blocked_by=blocked_by) as t:
            async with self._lock:
                t.acquired()
                object.__setattr__(self, "_holder", sql)
                object.__setattr__(self, "_cancelled_holder", None)
                object.__setattr__(self, "_driver_called", False)
                cancelled = failed = False
                try:
                    yield
                except asyncio.CancelledError:
                    cancelled = True
                    object.__setattr__(self, "_cancelled_holder", sql)
                    raise
                except BaseException:
                    failed = True
                    raise
                finally:
                    # Still under the lock, so no other operation on this
                    # connection has run in between: the state read here is the
                    # one this operation left. Read the way lock_holders reads it
                    # (MEASURED safe across threads); None leaves it untouched.
                    self._txn_hold.observe(
                        lock_holders._in_transaction(self, "serialized"),
                        sql,
                        cancelled=cancelled,
                        changes=total_changes(self._conn),
                        failed=failed,
                        many=many,
                        script=script,
                        reached=self._driver_called,
                    )

    def _capture_lock_holders(self, exc: Exception, *, attempts: int, backoff_s: float) -> str:
        """Schedule sampled lock evidence; return the log text for it.

        Awaits nothing (the caller holds ``self._lock``, so it must not wait on
        /proc or the disk here) and never raises; see ``lock_holders``."""
        _target, text = lock_holders.schedule_capture(
            self,
            error=getattr(exc, "sqlite_errorname", None),
            attempts=attempts,
            backoff_s=backoff_s,
        )
        return text

    def _reset_error_count(self) -> None:
        object.__setattr__(self, "_consecutive_errors", 0)

    async def _handle_lock_error(self, exc: Exception) -> None:
        """Track lock errors and attempt reconnection after threshold."""
        count = self._consecutive_errors + 1
        object.__setattr__(self, "_consecutive_errors", count)
        if count >= self._max_errors and self._reconnect_fn is not None:
            logger.warning(
                "DB lock error %d/%d — attempting reconnection",
                count,
                self._max_errors,
            )
            try:
                old_conn = self._conn
                try:
                    await old_conn.close()
                    # Its open transaction went with it, whether or not the
                    # reconnect below succeeds: report the hold and whose
                    # pending writes it took, as close() does.
                    self._txn_hold.observe(False, "<reconnect>", changes=0)
                except Exception:
                    logger.debug("Old connection close failed", exc_info=True)
                new_conn = await self._reconnect_fn()
                object.__setattr__(self, "_conn", new_conn)
                # Again, for an old connection that would not close: it is
                # replaced all the same. Nothing is pending if it was reported.
                self._txn_hold.observe(False, "<reconnect>", changes=total_changes(new_conn))
                object.__setattr__(self, "_consecutive_errors", 0)
                logger.info("DB connection recovered after %d lock errors", count)
            except Exception:
                logger.error("DB reconnection failed", exc_info=True)
        raise exc

    async def _retry_locked(self, fn: Callable[[], Awaitable[Any]]) -> Any:
        """Run one DB call with bounded jittered retry on lock errors.

        The CALLER holds ``self._lock``, and it stays held across retries
        deliberately: releasing mid-episode would let another coroutine
        interleave its statements into this coroutine's still-open implicit
        transaction (the exact corruption this class exists to prevent).

        ``fn`` must dereference ``self._conn`` PER CALL (a lambda, never a
        captured bound method): an exhaustion-triggered reconnect in a previous
        episode swaps ``_conn``, and a captured method would pin the closed one.

        Retrying the same call is idempotent at the SQLite level (legacy
        implicit-BEGIN mode, the only mode this module uses — no
        ``isolation_level`` is ever set):
        - a locked ``execute``/``executemany`` never applied its statement;
        - a locked COMMIT leaves the transaction open (re-commit commits it) —
          or, in the WAL post-commit-autocheckpoint case, the frame is already
          durable and the connection is out of the transaction, so re-commit
          no-ops;
        - ROLLBACK likewise (and a permanently-failed ROLLBACK is the worse
          outcome: it wedges ``in_transaction=True`` until restart).
        ``executescript`` is deliberately NOT routed through this helper — a
        script can partially apply before the lock error, so re-running it is
        not idempotent.

        On exhaustion this falls through to ``_handle_lock_error``, so the
        consecutive-error counter now counts exhausted EPISODES rather than raw
        failed calls — reconnect-after-N semantics are preserved at an
        episode granularity. Only ``sqlite3.OperationalError`` lock errors are
        retried; everything else (including ``CancelledError`` during the
        sleep) propagates immediately.
        """
        attempts = len(_WRITE_RETRY_DELAYS) + 1
        slept = 0.0
        for attempt in range(1, attempts + 1):
            try:
                if self._db_path is not None:
                    from genesis.db.integrity import assert_not_quarantined

                    assert_not_quarantined(self._db_path)
                object.__setattr__(self, "_driver_called", True)
                result = await fn()
                self._reset_error_count()
                return result
            except sqlite3.OperationalError as e:
                if not _is_lock_error(e):
                    raise
                if attempt >= attempts:
                    snapshot = self._capture_lock_holders(e, attempts=attempts, backoff_s=slept)
                    logger.warning(
                        "DB lock persisted through %d attempts (%.2fs of retry backoff"
                        " on top of busy_timeout) — giving up; a lock error in a QUIET"
                        " period (no concurrent sessions) points at a long-holder, not"
                        " convoy loss; lock-holder snapshot: %s",
                        attempts,
                        slept,
                        snapshot,
                    )
                    await self._handle_lock_error(e)  # counts the episode; re-raises
                    raise  # unreachable (belt-and-suspenders, matches existing style)
                delay = _WRITE_RETRY_DELAYS[attempt - 1] * random.uniform(_JITTER_LOW, _JITTER_HIGH)
                slept += delay
                logger.debug(
                    "DB locked (attempt %d/%d) — retrying in %.0fms",
                    attempt,
                    attempts,
                    delay * 1000,
                )
                # The call came back locked: nothing is in flight while this sleeps.
                object.__setattr__(self, "_driver_called", False)
                await _async_sleep(delay)
        msg = "unreachable: retry loop exits via return or raise"
        raise AssertionError(msg)

    # -- Operations that return Result (support both await and async with) --

    def execute(
        self,
        sql: str,
        parameters: Iterable[Any] | None = None,
    ) -> Result:
        async def _locked() -> aiosqlite.Cursor:
            async with self._locked_timed(sql):
                cursor = await self._retry_locked(lambda: self._conn.execute(sql, parameters))
            return _TimedCursor(cursor, sql, self)  # type: ignore[return-value]

        return _CursorResult(_locked())

    def executemany(
        self,
        sql: str,
        parameters: Iterable[Iterable[Any]],
    ) -> Result:
        async def _locked() -> aiosqlite.Cursor:
            # Materialize BEFORE the retry loop: a generator argument would be
            # consumed by a failed first attempt, so the retry would silently
            # execute zero/partial rows and "succeed".
            params = list(parameters)
            async with self._locked_timed(sql, many=True):
                return await self._retry_locked(lambda: self._conn.executemany(sql, params))

        return Result(_locked())

    def execute_fetchall(
        self,
        sql: str,
        parameters: Iterable[Any] | None = None,
    ) -> Result:
        async def _locked() -> list[aiosqlite.Row]:
            async with self._locked_timed(sql):
                return await self._retry_locked(
                    lambda: self._conn.execute_fetchall(sql, parameters)
                )

        return Result(_locked())

    async def execute_committed_fetchall(self, sql: str, parameters: Iterable[Any]) -> list[tuple[Any, ...]]:
        """Isolate a committed snapshot from this shared writer's transaction."""
        if self._db_path is None:
            async with self._locked_timed(sql):
                # A cancelled statement may still be in the worker's queue.
                await self._conn.execute_fetchall("SELECT 1")
                if self._conn.in_transaction:
                    raise sqlite3.OperationalError("A committed read needs an independent connection")
                return await self._conn.execute_fetchall(sql, parameters)
        async with connect_aiosqlite_ro(self._db_path, timeout=db_busy_timeout_ms() / 1000) as reader:
            return await reader.execute_fetchall(sql, parameters)

    def execute_insert(
        self,
        sql: str,
        parameters: Iterable[Any] | None = None,
    ) -> Result:
        async def _locked() -> tuple | None:
            async with self._locked_timed(sql):
                return await self._retry_locked(lambda: self._conn.execute_insert(sql, parameters))

        return Result(_locked())

    def executescript(self, sql: str) -> Result:
        # Deliberately NOT retried (see _retry_locked docstring): a script can
        # partially apply before the lock error, so re-running it is not
        # idempotent. Keeps the pre-retry behavior: count + re-raise.
        async def _locked() -> aiosqlite.Cursor:
            async with self._locked_timed(sql, script=True):
                if self._db_path is not None:
                    from genesis.db.integrity import assert_not_quarantined

                    assert_not_quarantined(self._db_path)
                try:
                    # From here the driver commits what is pending.
                    object.__setattr__(self, "_driver_called", True)
                    result = await self._conn.executescript(sql)
                    self._reset_error_count()
                    return result
                except sqlite3.OperationalError as e:
                    if _is_lock_error(e):
                        logger.warning(
                            "DB lock on executescript (not retried); lock-holder snapshot: %s",
                            self._capture_lock_holders(e, attempts=1, backoff_s=0.0),
                        )
                        await self._handle_lock_error(e)
                    raise

        return Result(_locked())

    # -- Simple async operations -------------------------------------------

    async def commit(self) -> None:
        async with self._locked_timed("COMMIT"):
            await self._retry_locked(lambda: self._conn.commit())

    async def rollback(self) -> None:
        # Retried like commit (idempotent in legacy isolation mode): a locked
        # ROLLBACK that never lands leaves in_transaction=True permanently —
        # the exact wedge this class exists to prevent. Previously this path
        # had NO lock handling at all.
        async with self._locked_timed("ROLLBACK"):
            await self._retry_locked(lambda: self._conn.rollback())

    async def close(self) -> None:
        async with self._lock:
            object.__setattr__(self, "_holder", "<close>")
            # Closing with a transaction open discards it (an implicit
            # rollback); report the hold it ends like any other close.
            self._txn_hold.observe(False, "<close>")
            await self._conn.close()

    async def cursor(self) -> aiosqlite.Cursor:
        async with self._lock:
            object.__setattr__(self, "_holder", "<cursor>")
            if self._db_path is not None:
                from genesis.db.integrity import assert_not_quarantined

                assert_not_quarantined(self._db_path)
            return await self._conn.cursor()

    # -- Async iteration support (used by some callers) --------------------

    async def __aenter__(self) -> SerializedConnection:
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        pass


async def get_db(
    path: str | Path = DEFAULT_DB_PATH,
    *,
    foreign_keys: bool = True,
    existing_only: bool = False,
    reconnect: bool = True,
) -> SerializedConnection:
    """Open a connection to the Genesis SQLite database.

    Enables WAL mode and (by default) foreign keys.  Returns a
    SerializedConnection that prevents concurrent coroutine interleaving.
    Caller is responsible for closing.

    Set ``foreign_keys=False`` for the long-lived MCP server connections, which
    historically opened raw connections without FK enforcement — keeping FK off
    avoids surprising them with newly-enforced constraints (turning it on is a
    deliberate, separate decision).

    ``existing_only`` refuses to create a missing database. ``reconnect=False``
    is for a caller that owns the connection's capacity: a unit of work stays on
    its original connection even after lock errors, a failed open joins the
    driver's worker, and a failed cleanup raises :class:`ConnectionCleanupError`.
    """
    path = Path(path)
    from genesis.db.admission import assert_admitted

    assert_admitted(path)
    if not existing_only:
        path.parent.mkdir(parents=True, exist_ok=True)

    async def _configure(conn: aiosqlite.Connection) -> None:
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA journal_mode=WAL")
        if foreign_keys:
            await conn.execute("PRAGMA foreign_keys=ON")
        # Env-tunable per PROCESS (GENESIS_DB_BUSY_TIMEOUT_MS): MCP children
        # raise it to ride out server-side write bursts; default 5000.
        await conn.execute(f"PRAGMA busy_timeout={db_busy_timeout_ms()}")
        await conn.execute("PRAGMA journal_size_limit=67108864")  # 64 MB WAL file cap
        # synchronous=NORMAL is the safe, standard setting under WAL (no
        # corruption risk; at most the last txn is lost on power loss). get_db
        # previously relied on the default FULL, so the hot serialized
        # connection fsynced on every commit for durability get_raw_db already
        # forgoes — align them.
        await conn.execute("PRAGMA synchronous=NORMAL")
        await conn.execute(f"PRAGMA cache_size={CACHE_SIZE_KIB}")  # 256 MiB page cache

    db = (
        await connect_aiosqlite_rw(path, existing_only=True, owned=not reconnect)
        if existing_only
        else await aiosqlite.connect(str(path))
    )
    try:
        await _configure(db)
    except BaseException as open_error:
        try:
            await db.close()
            if not reconnect:
                await drain_connection_worker(db)
        except BaseException as close_error:
            open_error.add_note(f"connection cleanup failed: {close_error!r}")
            if not reconnect:
                raise ConnectionCleanupError("Could not close unconfigured connection") from open_error
        raise

    # Build reconnect closure (SQLite-specific; replace for PostgreSQL)
    async def _reconnect() -> aiosqlite.Connection:
        assert_admitted(path)
        conn = (
            await connect_aiosqlite_rw(path, existing_only=True)
            if existing_only
            else await aiosqlite.connect(str(path))
        )
        await _configure(conn)
        return conn

    return SerializedConnection(db, reconnect_fn=_reconnect if reconnect else None, db_path=path)


@asynccontextmanager
async def get_raw_db(
    path: str | Path = DEFAULT_DB_PATH,
    *,
    existing_only: bool = False,
) -> AsyncIterator[aiosqlite.Connection]:
    """Open a plain aiosqlite connection with Genesis's standard pragmas.

    For short-lived, **standalone** opens — MCP fallback paths and one-shot
    reads/writes that own their own connection lifetime. Applies the same
    contention-safe pragmas every connection should have: WAL, ``synchronous=
    NORMAL`` (safe + standard with WAL), ``busy_timeout`` (so a concurrent write
    lock waits instead of failing immediately with "database is locked"), and a
    ``Row`` factory.

    Unlike :func:`get_db` this is **not** a :class:`SerializedConnection` — it
    has no cross-coroutine lock, so use it only for connections that are not
    shared across coroutines. Yields the connection and closes it on exit.

    ``existing_only`` refuses a missing database instead of creating it (and
    its directory), through :func:`connect_aiosqlite_rw`'s ``mode=rw`` open.
    """
    path = Path(path)
    from genesis.db.admission import assert_admitted

    assert_admitted(path)
    if existing_only:
        # Registers the lock holder itself, with the same admission checks.
        db = await connect_aiosqlite_rw(path, existing_only=True)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        db = await aiosqlite.connect(str(path))
        lock_holders.register(db, db_path=path, kind="aiosqlite")
    try:
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute("PRAGMA synchronous=NORMAL")
        await db.execute(f"PRAGMA busy_timeout={db_busy_timeout_ms()}")
        await db.execute("PRAGMA journal_size_limit=67108864")  # 64 MB WAL file cap
        await db.execute(f"PRAGMA cache_size={CACHE_SIZE_KIB}")  # 256 MiB page cache
        # NOTE: intentionally NOT setting `foreign_keys=ON` here (get_db does).
        # These standalone sites never enforced FKs before, and none touch
        # FK-cascading tables. If a future caller needs cascade deletes, enable
        # it explicitly rather than relying on this helper.
        yield db
    finally:
        await db.close()


async def open_ro_connection(
    path: str | Path = DEFAULT_DB_PATH,
    *,
    cache_size_kib: int = RO_CACHE_SIZE_KIB,
    busy_timeout_ms: int | None = None,
) -> aiosqlite.Connection:
    """Open a standalone READ-ONLY aiosqlite connection (``mode=ro``, WAL-aware).

    The shared seam for zero-write readers that need the live DB without
    contending on the runtime's :class:`SerializedConnection` write lock.
    ``mode=ro`` (NOT ``immutable=1``) reads the live ``-wal``, so it sees
    committed writes — a change committed on the writer moments earlier IS
    visible here.

    Reader-safe pragmas ONLY: ``busy_timeout`` (a checkpoint's brief exclusive
    moment can otherwise throw ``SQLITE_BUSY`` at a reader), a modest
    ``cache_size``, and the ``Row`` factory for parity with :func:`get_db`.
    Deliberately does NOT run ``journal_mode=WAL`` or ``synchronous`` — those
    need write access to the DB header and are no-ops (or raise
    ``SQLITE_READONLY`` on some builds) on a read-only handle.

    Admission (quarantine) is enforced here like every other open-time
    factory. Read-only is not a reason to skip it: a reader still opens the
    file and its ``-wal``, still holds a descriptor on it, and still surfaces
    rows from an artifact already judged untrustworthy. This was the one
    connect site in
    this module guarded by nothing at all.
    """
    from genesis.db.admission import assert_admitted

    assert_admitted(Path(path))
    uri = f"file:{Path(path)}?mode=ro"
    conn = await aiosqlite.connect(uri, uri=True)
    try:
        conn.row_factory = aiosqlite.Row
        timeout = db_busy_timeout_ms() if busy_timeout_ms is None else busy_timeout_ms
        await conn.execute(f"PRAGMA busy_timeout={int(timeout)}")
        await conn.execute(f"PRAGMA cache_size={cache_size_kib}")
    except BaseException:
        await conn.close()
        raise
    return conn


class ReadPoolClosed(Exception):
    """Raised by :meth:`ReadConnectionPool.acquire` when the pool is closed or
    was never opened. Callers treat it as "use the shared connection instead."
    """


class _TimedCursor:
    """The cursor ``SerializedConnection.execute`` hands back, with its row
    fetches timed under the statement's SQL.

    Rows are fetched AFTER ``execute`` returns and the lock is released, so for
    a streaming read the fetch is where the work happens. Timing it names the
    scan itself, and marks it in flight so a statement queued behind it on the
    worker thread is attributed to it. Everything else, reads and writes of
    attributes alike, passes through to the aiosqlite cursor.
    """

    __slots__ = ("_cursor", "_sql", "_owner", "_ended")

    def __init__(self, cursor: aiosqlite.Cursor, sql: str, owner: SerializedConnection) -> None:
        object.__setattr__(self, "_cursor", cursor)
        object.__setattr__(self, "_sql", sql)
        object.__setattr__(self, "_owner", owner)
        # Built once the statement has run and been observed: the transaction
        # it ran in is the one whose end a later fetch checks for.
        object.__setattr__(self, "_ended", owner._txn_hold.ended)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cursor, name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._cursor, name, value)  # e.g. row_factory, arraysize

    async def _timed_fetch(self, fetch: Callable[..., Awaitable[Any]], *args: Any) -> Any:
        owner = self._owner
        token = object()  # this fetch's own entry; another cursor's may overlap it
        with timed(self._sql) as t:
            t.acquired()  # a fetch queues for no lock of ours: all of it is run time
            owner._inflight[token] = self._sql
            # The statement's own row count so far: all of its rows for a plain
            # write, none yet for one that returns rows.
            before = rowcount(self._cursor)
            try:
                return await fetch(*args)
            except asyncio.CancelledError:
                # Its fetch keeps running on the worker thread, like a cancelled
                # statement: let the next statement name it.
                object.__setattr__(owner, "_cancelled_holder", self._sql)
                raise
            finally:
                owner._inflight.pop(token, None)
                # A `... RETURNING` statement's rows are counted only once its
                # cursor is exhausted, which is in this fetch: its own row count
                # grows then. A fetch that did not make it grow reads no
                # counter: it would take another task's rows.
                counted = rowcount(self._cursor) - before
                if counted > 0:
                    owner._txn_hold.credit_fetch(
                        lock_holders._in_transaction(owner, "serialized"),
                        self._sql,
                        total_changes(owner._conn),
                        counted,
                        self._ended,
                    )

    async def fetchone(self) -> Any:
        return await self._timed_fetch(self._cursor.fetchone)

    async def fetchmany(self, size: int | None = None) -> Any:
        return await self._timed_fetch(self._cursor.fetchmany, size)

    async def fetchall(self) -> Any:
        return await self._timed_fetch(self._cursor.fetchall)

    async def __aiter__(self) -> AsyncIterator[Any]:
        # aiosqlite's own iteration batch (64), not sqlite3's arraysize (1).
        while rows := await self.fetchmany(self._cursor.iter_chunk_size):
            for row in rows:
                yield row

    async def close(self) -> None:
        await self._cursor.close()

    async def __aenter__(self) -> _TimedCursor:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()


class _CursorResult(Result):
    """``Result`` for ``execute``: aiosqlite's ``Result.__aexit__`` closes only a
    real ``aiosqlite.Cursor`` (an isinstance check), so ``async with
    db.execute(...)`` would leave a ``_TimedCursor`` open. This closes it."""

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self._obj.close()


class ReadConnectionPool:
    """Small fixed pool of read-only aiosqlite connections for hot read paths.

    Each connection is a ``mode=ro`` handle (:func:`open_ro_connection`). WAL
    allows unlimited concurrent readers, so N connections give N genuinely-
    parallel readers that never queue behind the ``SerializedConnection`` write
    lock — the fix for recall reads stalling behind the whole server's writes
    under concurrent sessions (follow-up ac27b693).

    Checkout is **exclusive** (an ``asyncio.Queue``): ``async with
    pool.acquire() as conn`` hands ONE connection to ONE coroutine at a time,
    which is exactly why the pooled connections need no per-connection lock (a
    raw aiosqlite connection is safe for a single owner; the ``SerializedConnection``
    lock only exists because many coroutines share one connection). The
    (size+1)th concurrent reader blocks on the queue until a slot frees —
    natural backpressure; the route's own timeout is the ultimate bound.

    A pooled ``mode=ro`` autocommit ``SELECT`` never opens a transaction, so a
    read that errors or is cancelled leaves no dangling state — the connection
    is always safe to return to the pool, so there is deliberately no
    replace-on-error logic (which would ``await`` in a ``finally`` under route-
    timeout cancellation).

    The pool is an OPTIMIZATION, never a hard dependency: callers fall back to
    the shared write connection on any pool miss/error, so it can never make a
    read WORSE than the pre-pool behavior.
    """

    def __init__(
        self,
        path: str | Path = DEFAULT_DB_PATH,
        *,
        size: int = DEFAULT_READ_POOL_SIZE,
        cache_size_kib: int = RO_CACHE_SIZE_KIB,
        checkout_timeout_s: float = DEFAULT_CHECKOUT_TIMEOUT_S,
    ) -> None:
        self._path = str(Path(path))
        self._size = max(1, size)
        self._cache_size_kib = cache_size_kib
        self._checkout_timeout_s = checkout_timeout_s
        self._queue: asyncio.Queue[aiosqlite.Connection] = asyncio.Queue()
        self._all: list[aiosqlite.Connection] = []
        self._closed = False
        self._opened = False

    @property
    def size(self) -> int:
        return self._size

    async def open(self) -> None:
        """Open all connections and fill the checkout queue. Idempotent.

        TRANSACTIONAL: if any connection fails to open, every one already opened
        is closed before the error propagates. Without that, a partial open
        leaked permanently — the caller
        (``runtime/init/memory.py``) catches, logs "degraded, not broken", and
        sets the pool reference to ``None``, so the half-built pool became
        unreachable with live connections still open, and EACH aiosqlite
        connection owns a running worker thread. A larger default makes the
        partial case likelier (an fd or thread ceiling is reached mid-loop), which
        is what turned a latent leak into a real one.

        ``BaseException`` on purpose: a ``CancelledError`` during shutdown leaks
        exactly the same way, and it is not an ``Exception``.
        """
        if self._opened:
            return
        try:
            for _ in range(self._size):
                conn = await open_ro_connection(self._path, cache_size_kib=self._cache_size_kib)
                self._all.append(conn)
                self._queue.put_nowait(conn)
        except BaseException:
            await self._rollback_partial_open()
            raise
        self._opened = True

    async def _rollback_partial_open(self) -> None:
        """Close and forget every connection opened by a failed :meth:`open`.

        Leaves ``_closed`` False: the pool is simply UN-opened, so ``acquire``
        raises ``ReadPoolClosed`` and callers take their documented fallback to
        the shared connection. Marking it closed would be indistinguishable to
        callers but would make a retry of ``open()`` impossible.
        """
        for conn in self._all:
            with suppress(Exception):
                await conn.close()
        self._all.clear()
        while not self._queue.empty():  # drop the handles we just closed
            with suppress(asyncio.QueueEmpty):
                self._queue.get_nowait()

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[aiosqlite.Connection]:
        """Check out one connection for the duration of the ``async with`` block.

        Raises :class:`ReadPoolClosed` if the pool is closed or not yet opened
        (the caller falls back to the shared connection). The connection is
        returned to the queue on exit — including on error/cancellation, which
        is safe for autocommit ``mode=ro`` reads (no dangling transaction). If
        the pool was closed while the connection was held, it is dropped rather
        than returned (``close()`` closes every ``self._all`` connection).

        CHECKOUT IS BOUNDED. The class docstring above outsources the bound to
        "the route's own timeout", and that is only true inside genesis-server:
        an MCP child serves tool calls with NO route budget, so a bare
        ``queue.get()`` there waits forever. That matters because a pooled reader
        can legitimately park for the full ``busy_timeout`` (15s in MCP children)
        behind a WAL checkpoint — on a small pool two such readers hold every
        slot, and everything behind them blocked with no timeout at any layer,
        silently, since nothing logs contention.
        Exhaustion now degrades to ``ReadPoolClosed``, which every caller already
        handles by falling back to the shared connection — the pre-pool
        behaviour. That is what keeps the pool's founding promise (an
        OPTIMISATION, "never worse than without it") true under saturation
        instead of only under failure, and it is what makes a SMALL pool cost
        latency rather than liveness.
        """
        if self._closed or not self._opened:
            raise ReadPoolClosed
        try:
            conn = await asyncio.wait_for(self._queue.get(), timeout=self._checkout_timeout_s)
        except TimeoutError:
            # Not an error: the documented fallback, taken deliberately.
            raise ReadPoolClosed from None
        try:
            yield conn
        finally:
            # No ``await`` here: put_nowait can't fail (unbounded queue), so the
            # slot is returned even under route-timeout cancellation. On a
            # close() race we drop the handle — close() owns closing self._all.
            if not self._closed:
                self._queue.put_nowait(conn)

    async def close(self) -> None:
        """Close every connection. Idempotent; safe to call at shutdown."""
        if self._closed:
            return
        self._closed = True
        for conn in self._all:
            with suppress(Exception):
                await conn.close()
        self._all.clear()


async def init_db(path: str | Path = DEFAULT_DB_PATH) -> SerializedConnection:
    """Initialize the database: create all tables, indexes, and seed data.

    Returns the open SerializedConnection.
    """
    from genesis.db.schema import create_all_tables, seed_data

    db = await get_db(path)
    await create_all_tables(db)
    await seed_data(db)
    await db.commit()
    return db
