"""Add ``lesson_cap_reservations``, the lesson builder's cross-worker cap hold (#4965).

The per-session lesson cap (#4717) was only checked before a builder call, so
two concurrent rebuild workers for the same session could each see the last
slot, run their builders, and store two lessons over a cap of one. A worker
now reserves the slots it is about to use in this table, in one atomic
``INSERT ... SELECT`` whose guard counts stored lessons plus live reservations,
before its builder call starts; the row is deleted when the call ends (stored
lessons then count against the cap themselves), and ``expires_at`` frees the
slots of a holder that died mid-build. Additive and idempotent; the DDL is the
canonical one in ``schema/_tables.py``, read from there so the two build paths
cannot drift.
"""

from __future__ import annotations

import aiosqlite

from genesis.db.schema._tables import TABLES


async def up(db: aiosqlite.Connection) -> None:
    await db.execute(TABLES["lesson_cap_reservations"])
