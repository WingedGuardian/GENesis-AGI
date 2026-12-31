"""Label external coding terminals. Legacy rows retain NULL without a backfill."""


async def up(db):
    columns = await db.execute_fetchall("PRAGMA table_info(cc_sessions)")
    if columns and "client" not in {row[1] for row in columns}:
        await db.execute("ALTER TABLE cc_sessions ADD COLUMN client TEXT")
