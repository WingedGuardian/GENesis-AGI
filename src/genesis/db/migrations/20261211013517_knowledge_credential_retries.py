"""Keep exact failed credential work outside the searchable knowledge stores."""

from __future__ import annotations

import aiosqlite

from genesis.db.schema._tables import TABLES


async def up(db: aiosqlite.Connection) -> None:
    await db.execute(TABLES["knowledge_credential_retries"])


async def down(db: aiosqlite.Connection) -> None:
    """Retain outstanding owner work across schema downgrade."""
