"""Schema additions shared by bootstrap and the numbered migration."""


async def add_relay_voice_columns(db) -> None:
    for table, columns in (
        ("cc_sessions", ("relay_voice_projection_state",)),
        ("memory_metadata", ("relay_voice_receipt_id", "relay_voice_peer")),
    ):
        rows = await db.execute_fetchall(f"PRAGMA table_info({table})")
        present = {row[1] for row in rows}
        if present:
            for column in columns:
                if column not in present:
                    await db.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")  # noqa: S608


RELAY_VOICE_PENDING_INDEX = (
    "CREATE INDEX IF NOT EXISTS idx_cc_sess_relay_voice_pending "
    "ON cc_sessions(started_at, id) "
    "WHERE source_tag='agent_api' AND relay_voice_projection_state='pending'"
)
