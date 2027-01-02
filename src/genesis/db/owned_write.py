"""One write transaction on a connection the caller owns, never the shared one.

Moved unchanged from ``genesis.db.crud.board`` (#4511), which imports it back,
so other writers can use the same unit: a fresh connection on the same
database file, ``BEGIN IMMEDIATE`` inside the rollback envelope, one commit,
an unconditional rollback on any exception, and only taking the write lock
retried. The server's shared ``SerializedConnection`` is refused: it
serialises single statements, not a unit of them, so another task's ROLLBACK
could discard this unit's pending writes.

``genesis.db.connection`` is imported inside each function, never at the top:
``connection`` imports ``_txn_hold`` at import time, and tests patch
``connection._WRITE_RETRY_DELAYS`` and rely on it being read at call time.
"""

from __future__ import annotations

import contextlib
import logging
import sqlite3
from pathlib import Path

import aiosqlite

logger = logging.getLogger(__name__)


class WriteBusy(Exception):
    """The write lock was lost on every attempt; NOTHING was written."""


def _check_owned(db: aiosqlite.Connection, what: str) -> None:
    """Refuse the server's shared connection, and a connection already inside
    a transaction (a unit must never fold in, commit or roll back a caller's
    pending work). Checked BEFORE the unit's rollback envelope opens, so a
    refusal never touches that caller's transaction."""
    from genesis.db.connection import SerializedConnection

    if isinstance(db, SerializedConnection):
        raise TypeError(f"{what} needs a connection it owns (get_raw_db), not the shared one")
    if db.in_transaction:
        raise ValueError(f"{what} needs an idle connection; commit or roll back first")


async def _begin_immediate(db: aiosqlite.Connection) -> None:
    """Take the write lock before writing anything, retrying a lost lock race on
    the shared connection's schedule. This is the ONLY retried step: until it
    succeeds nothing has been written, so a retry can never repeat a write."""
    import asyncio
    import random

    from genesis.db.connection import (
        _JITTER_HIGH,
        _JITTER_LOW,
        _WRITE_RETRY_DELAYS,
        _is_lock_error,
    )

    for delay in (*_WRITE_RETRY_DELAYS, None):
        try:
            await db.execute("BEGIN IMMEDIATE")
            return
        except sqlite3.OperationalError as exc:
            if not _is_lock_error(exc):
                raise
            if delay is None:
                raise WriteBusy(str(exc)) from exc
            await asyncio.sleep(delay * random.uniform(_JITTER_LOW, _JITTER_HIGH))


async def _commit(db: aiosqlite.Connection) -> None:
    """Commit. A LOCK error that leaves the connection OUT of its transaction
    is treated as committed: ``db/connection.py`` (``_retry_locked``) documents
    such a case (WAL's post-commit autocheckpoint losing the race after the
    frame is durable); whether SQLite can report it is not measured here, so
    this is a defensive reading. It is safe either way: a lock error that
    leaves no transaction open cannot mean the write was rolled back. Any other
    failure leaves the transaction open, and the caller rolls it back."""
    from genesis.db.connection import _is_lock_error

    try:
        await db.commit()
    except sqlite3.OperationalError as exc:
        if _is_lock_error(exc) and not db.in_transaction:
            return
        raise


@contextlib.asynccontextmanager
async def owned_connection(db: aiosqlite.Connection):
    """A fresh connection the caller owns, on the SAME database file as ``db``
    (read from ``db``'s own ``PRAGMA database_list``, so it can never open a
    different database than the one the caller validated against). The board
    writers need it: they refuse the server's shared connection (see
    :func:`_write_unit`). An in-memory database has no file to share, so it is
    refused."""
    from genesis.db.connection import get_raw_db

    cur = await db.execute("PRAGMA database_list")
    path = next((row[2] for row in await cur.fetchall() if row[1] == "main"), "")
    if not path:
        raise ValueError("an in-memory database has no file for a second connection")
    async with get_raw_db(path) as own:
        yield own


@contextlib.asynccontextmanager
async def owned_connection_at(path: str | Path):
    """A fresh connection the caller owns, on the database file at ``path``, for
    a caller that has a path and no live connection to read one from (the
    shutdown flush of the discard counts runs after the shared connection has
    closed). The file must already exist: a missing database is refused, never
    created, so a wrong path cannot leave an empty database behind."""
    from genesis.db.connection import get_raw_db

    async with get_raw_db(path, existing_only=True) as own:
        yield own


@contextlib.asynccontextmanager
async def _write_unit(db: aiosqlite.Connection, what: str):
    """One owned write (every board-store writer uses it) as ONE
    transaction on a connection the caller
    OWNS (``get_raw_db``), never the server's shared ``SerializedConnection``:
    that one serialises single statements but not a unit of them, and the
    health MCP middleware rolls it back after any failed tool call, so another
    call's commit or rollback could land between this unit's statements, split
    a question from its blocks, or discard a write already reported saved. The
    shared connection is refused outright. All or nothing: any exception in the
    body (CancelledError included) rolls back; only taking the lock is retried.

    One window remains, and it is aiosqlite's, not this unit's: a cancellation
    that lands while COMMIT is queued cancels only the WAIT, so the write is
    saved while the caller sees CancelledError (measured, aiosqlite 0.22.1).
    A raise has no idempotency key, so a caller that retries after a cancel
    can raise the same question twice."""
    _check_owned(db, what)
    try:
        # BEGIN is inside the envelope: aiosqlite queues each call on its worker
        # thread before awaiting it, so a cancellation during BEGIN can leave the
        # BEGIN to complete after CancelledError has escaped. The rollback below
        # is queued behind it and undoes it.
        await _begin_immediate(db)
        yield
        await _commit(db)
    except BaseException:
        # Unconditional, for the same reason: `in_transaction` may not yet show
        # a BEGIN still on the worker thread. Rolling back with no transaction
        # open is a no-op. A failed rollback never masks the original error.
        try:
            await db.rollback()
        except Exception:
            logger.warning("rollback after a failed %s did not complete", what, exc_info=True)
        raise
