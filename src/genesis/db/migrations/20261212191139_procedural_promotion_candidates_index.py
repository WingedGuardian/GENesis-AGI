"""Add ``idx_procedural_promotion_candidates`` — covering index for the hourly
promotion-candidate read (#4960).

The promoter's candidate read was an unbounded ``SELECT *`` over every active
procedural_memory row (``list_active(lessons=False, limit=None)`` plus
``list_lessons``). #4960 reports measured hourly executions of 12.107 s,
8.071 s and 2.966 s against a 2 s target, with lock acquisition at only
12-14 ms; #4960 leaves the cause open, so this migration does not assert
that any single column (e.g. the 4 KB ``principle_embedding`` blob) caused
those timings. What is measured locally is in the PR discussion.

``procedural.list_promotion_candidates`` now projects only the twelve columns
the promoter reads, still unbounded and over the same candidate population.
This partial covering index carries those columns in confidence order, plus
the predicate columns ``deprecated``/``quarantined`` after ``id`` (without
them SQLite 3.40 plans the read as USING INDEX, not USING COVERING INDEX),
under the same ``deprecated = 0 AND quarantined = 0`` predicate, so the
read is an index-only scan with no sorter and no table-page fetches.
Canonical DDL mirrored in ``db/schema/_tables.py``
INDEXES for the fresh-DB path; this migration covers existing installs (the
INDEXES pass also runs at boot, so on an upgraded install the name may
already exist -- ``IF NOT EXISTS`` makes both orders safe). Additive and
idempotent; one index row per active candidate, at a fraction of the table
row's size.
"""

from __future__ import annotations

import aiosqlite

_INDEX_DDL = "CREATE INDEX IF NOT EXISTS idx_procedural_promotion_candidates ON procedural_memory(confidence DESC, id, deprecated, quarantined, task_type, activation_tier, success_count, failure_count, failure_modes, promotion_history, draft, invocation_count, tool_trigger, lesson) WHERE deprecated = 0 AND quarantined = 0"


async def up(db: aiosqlite.Connection) -> None:
    # Guard for the base table: fresh/test DBs get the index from the canonical
    # DDL in db/schema/_tables.py, and the runner's lifecycle tests apply
    # migrations to a bare DB where procedural_memory does not yet exist.
    cursor = await db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='procedural_memory'"
    )
    if await cursor.fetchone():
        await db.execute(_INDEX_DDL)


async def down(db: aiosqlite.Connection) -> None:
    await db.execute("DROP INDEX IF EXISTS idx_procedural_promotion_candidates")
