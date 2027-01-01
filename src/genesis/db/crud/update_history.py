"""CRUD for the ``update_history`` ledger (Genesis self-update attempts).

``scripts/update.sh`` records each run. A row it could not insert (the database
was busy) waits in a spool file and is written later through
:func:`insert_row` / :func:`insert_row_sync` (see
``genesis.db.update_history_spool``); this module holds that SQL and the
readers, so callers never issue raw SQL against ``genesis.db``.

Both functions are FULL-ACTIVATION baselines: ``status = 'success'`` is the
whole predicate, and rows carrying ``genesis-server-not-restarted`` in
``degraded_subsystems`` deliberately still qualify — a not-restarted update
moved the checkout, ran migrations, and redeployed the host Guardian. For the
live-server fact on those rows, see
``genesis.observability.deploy_record.row_facts``.
"""

from __future__ import annotations

import sqlite3

import aiosqlite

#: Every column of a row, in insert order. A spooled row carries exactly these.
ROW_COLUMNS = (
    "id",
    "old_tag",
    "new_tag",
    "old_commit",
    "new_commit",
    "status",
    "rollback_tag",
    "failure_reason",
    "degraded_subsystems",
    "started_at",
    "completed_at",
)
_INSERT_SQL = (
    f"INSERT INTO update_history ({', '.join(ROW_COLUMNS)}) "
    f"VALUES ({', '.join('?' for _ in ROW_COLUMNS)})"
)
_EXISTS_SQL = "SELECT 1 FROM update_history WHERE id = ?"


def insert_row_sync(con: sqlite3.Connection, row: dict) -> None:
    """Insert one row (no commit). A plain INSERT, never OR IGNORE: OR IGNORE
    also swallows a CHECK or NOT NULL violation and reports nothing."""
    con.execute(_INSERT_SQL, tuple(row[c] for c in ROW_COLUMNS))


def row_exists_sync(con: sqlite3.Connection, row_id: str) -> bool:
    return con.execute(_EXISTS_SQL, (row_id,)).fetchone() is not None


async def insert_row(db: aiosqlite.Connection, row: dict) -> None:
    """Async twin of :func:`insert_row_sync` (no commit)."""
    await db.execute(_INSERT_SQL, tuple(row[c] for c in ROW_COLUMNS))


async def row_exists(db: aiosqlite.Connection, row_id: str) -> bool:
    cur = await db.execute(_EXISTS_SQL, (row_id,))
    return await cur.fetchone() is not None


async def last_successful_deploy_commit(db: aiosqlite.Connection) -> str | None:
    """Return ``new_commit`` of the most recent successful update, else None.

    Ordered by ``datetime(started_at)`` so ISO timestamps with differing
    timezone offsets compare by true instant rather than lexicographically.
    """
    cur = await db.execute(
        "SELECT new_commit FROM update_history "
        "WHERE status = 'success' AND new_commit IS NOT NULL "
        "ORDER BY datetime(started_at) DESC LIMIT 1",
    )
    row = await cur.fetchone()
    return str(row[0]).strip() if row and row[0] else None


async def last_successful_update(db: aiosqlite.Connection) -> tuple[str, str] | None:
    """``(completed_at, new_commit)`` of the most recent successful update.

    None when the table is empty (pre-first-update install). Ordered by
    ``datetime(completed_at)`` — the deploy-staleness age axis cares about
    when the update FINISHED, and datetime() compares mixed-offset ISO
    timestamps by true instant."""
    cur = await db.execute(
        "SELECT completed_at, new_commit FROM update_history "
        "WHERE status = 'success' ORDER BY datetime(completed_at) DESC LIMIT 1"
    )
    row = await cur.fetchone()
    if not row or not row[0]:
        return None
    return str(row[0]), str(row[1] or "")
