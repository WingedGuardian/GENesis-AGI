"""Add ``resume_marks.prompt_hash``: which judge prompts produced the stored verdict.

The done-marker sweep skips re-judging a session whose transcript size and last
entry are unchanged. An owner edit to a CAPS judge prompt changes what a verdict
would be, so the rejudge key also holds a hash of the three prompts. NULL (a row
from before this column) never matches, so such a session is judged once more.

Nullable, no default, no backfill. Mirrored in ``_migrations.py::_migrate_add_columns``
for the base schema path. Skips a database without the table.
"""

from __future__ import annotations

import aiosqlite


async def up(db: aiosqlite.Connection) -> None:
    cursor = await db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='resume_marks'"
    )
    if await cursor.fetchone() is None:
        return
    cursor = await db.execute("PRAGMA table_info(resume_marks)")
    if "prompt_hash" not in {row[1] for row in await cursor.fetchall()}:
        await db.execute("ALTER TABLE resume_marks ADD COLUMN prompt_hash TEXT")
