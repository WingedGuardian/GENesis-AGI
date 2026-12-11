"""Add ``resume_marks.prompt_hash`` and ``context_hash``: what else a stored verdict depends on.

The done-marker sweep skips re-judging a session whose transcript size and last
entry are unchanged. Two inputs live outside the transcript. An owner edit to a
CAPS judge prompt changes what a verdict would be, so the rejudge key holds a
hash of the three prompts. A ledger row added, reopened or closed (by any
session) changes the open-ledger veto and what the judges read, so the key also
holds a hash of the charter and ledger the judges saw. NULL (a row from before
these columns) never matches, so such a session is judged once more.

Nullable, no default, no backfill. Mirrored in ``_migrations.py::_migrate_add_columns``
for the base schema path. Skips a database without the table.
"""

from __future__ import annotations

import aiosqlite

_COLUMNS = ("prompt_hash", "context_hash")


async def up(db: aiosqlite.Connection) -> None:
    cursor = await db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='resume_marks'"
    )
    if await cursor.fetchone() is None:
        return
    cursor = await db.execute("PRAGMA table_info(resume_marks)")
    present = {row[1] for row in await cursor.fetchall()}
    for column in _COLUMNS:
        if column not in present:
            await db.execute(f"ALTER TABLE resume_marks ADD COLUMN {column} TEXT")
