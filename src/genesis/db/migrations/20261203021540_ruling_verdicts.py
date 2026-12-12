"""Add ``ruling_verdicts``, the shadow ruling judge's store (memory spec 3a, AM-8).

One row per judged source item, keyed (source_kind, source_id): structured
answers now, extraction and agreement candidates later. Additive and
idempotent (CREATE TABLE IF NOT EXISTS). The DDL is the canonical one in
``schema/_tables.py``, read from there so the two build paths cannot drift; a
later change to its columns needs its own ALTER migration.

Single writer: ``genesis.memory.ruling_judge``. No reader of rulings selects
from it in 3a (shadow). Retention: none needed, one row per source item.
Backup: rides genesis.db.
"""

from __future__ import annotations

import aiosqlite

from genesis.db.schema._tables import TABLES


async def up(db: aiosqlite.Connection) -> None:
    await db.execute(TABLES["ruling_verdicts"])
