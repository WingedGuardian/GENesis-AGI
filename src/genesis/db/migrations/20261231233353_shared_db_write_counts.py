"""Add ``shared_db_write_counts``, the durable count of shared-connection discards (#4511).

One task's ROLLBACK, a close or a reconnect on the shared connection discards
every other task's uncommitted writes. Each process counts those discards in
memory (``genesis.db.write_counts``) and adds them here (the server every 10
minutes and at stop, an MCP tool process every 30 seconds), one row per (UTC day, process, event, closer kind, writer
origin). Additive and idempotent; the DDL is the canonical one in
``schema/_tables.py``, read from there so the two build paths cannot drift.
"""

from __future__ import annotations

import aiosqlite

from genesis.db.schema._tables import TABLES


async def up(db: aiosqlite.Connection) -> None:
    await db.execute(TABLES["shared_db_write_counts"])
