"""CRUD for ``spec_pr_links``: pull requests that name a spec in a ``Spec:`` line.

The repo-pulse worker is the only writer, through :func:`replace_all`, which
swaps the whole table for one complete GitHub read in a single transaction.
The spec list is the reader. Workers do not run migrations, so the writer
checks that the table exists and reports False when it does not, rather than
creating it (the migration is the schema authority).
"""

from __future__ import annotations

from collections.abc import Iterable

import aiosqlite


async def table_exists(db: aiosqlite.Connection) -> bool:
    cur = await db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='spec_pr_links'"
    )
    return await cur.fetchone() is not None


async def replace_all(db: aiosqlite.Connection, rows: Iterable[dict], read_id: str) -> bool:
    """Replace every row with ``rows``, each stamped ``read_id``, in one transaction.

    Each row carries ``repo``, ``spec_name``, ``pr_number``, ``pr_state`` and
    ``merged_at``. Returns False, writing nothing, when the table does not
    exist yet. Any failure rolls the whole replacement back, so a reader sees
    either the previous set or this one, never a mix.
    """
    if db.in_transaction:
        # The rollback below would also discard the caller's own pending writes.
        raise RuntimeError("replace_all needs a connection with no open transaction")
    if not await table_exists(db):
        return False
    values = [
        (r["repo"], r["spec_name"], int(r["pr_number"]), r["pr_state"], r.get("merged_at"), read_id)
        for r in rows
    ]
    try:
        await db.execute("BEGIN IMMEDIATE")
        await db.execute("DELETE FROM spec_pr_links")
        await db.executemany(
            "INSERT INTO spec_pr_links (repo, spec_name, pr_number, pr_state, merged_at, read_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            values,
        )
        await db.commit()
    except BaseException:
        await db.rollback()
        raise
    return True


async def list_rows(db: aiosqlite.Connection, repo: str) -> list[dict]:
    """Every row for ``repo``, with the read id each carries."""
    cur = await db.execute(
        "SELECT repo, spec_name, pr_number, pr_state, merged_at, read_id FROM spec_pr_links "
        "WHERE repo = ? ORDER BY spec_name, pr_number",
        (repo,),
    )
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, row, strict=True)) for row in await cur.fetchall()]
