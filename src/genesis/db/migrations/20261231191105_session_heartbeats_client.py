"""Label heartbeats from registered external coding terminals."""


async def up(db):
    columns = await db.execute_fetchall("PRAGMA table_info(session_heartbeats)")
    if columns and "client" not in {row[1] for row in columns}:
        await db.execute("ALTER TABLE session_heartbeats ADD COLUMN client TEXT")
