"""Index normalized credential classifications for recall's privacy check."""

import aiosqlite

from genesis.db.credential_keys import CREDENTIAL_LOOKUP_INDEX


async def up(db: aiosqlite.Connection) -> None:
    table = await db.execute_fetchall(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'knowledge_units'",
    )
    if table:
        await db.execute(CREDENTIAL_LOOKUP_INDEX)


async def down(db: aiosqlite.Connection) -> None:
    """Keep the shared index usable by other credential readers."""
