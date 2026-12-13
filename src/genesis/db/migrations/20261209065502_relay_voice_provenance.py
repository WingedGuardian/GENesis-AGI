"""Add receipt projection state and server-authored memory attribution."""

from genesis.db.relay_voice_schema import RELAY_VOICE_PENDING_INDEX, add_relay_voice_columns


async def up(db) -> None:
    await add_relay_voice_columns(db)
    if await db.execute_fetchall("PRAGMA table_info(cc_sessions)"):
        await db.execute(RELAY_VOICE_PENDING_INDEX)
