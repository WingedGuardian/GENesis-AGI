"""Index ``deferred_work_queue`` on ``(work_type, status, completed_at)``.

Completed memory-delete records are now kept a year: they are the nightly
reconcile's only licence to remove a leftover vector point. Every lookup of
one id's record (open, completed, the link-insert guard) filtered on work_type
alone through ``idx_deferred_work_type``, so it read every row of the type.
Additive and idempotent; DDL byte-identical to the ``db/schema/_tables.py``
``INDEXES`` mirror. The runner owns the transaction — no commit here.
"""

from __future__ import annotations

import aiosqlite

_INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS idx_deferred_work_type_status "
    "ON deferred_work_queue(work_type, status, completed_at)"
)


async def up(db: aiosqlite.Connection) -> None:
    cursor = await db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='deferred_work_queue'"
    )
    if await cursor.fetchone() is None:
        return  # Pre-base path: create_all_tables builds the canonical shape.
    await db.execute(_INDEX_DDL)


async def down(db: aiosqlite.Connection) -> None:
    await db.execute("DROP INDEX IF EXISTS idx_deferred_work_type_status")
