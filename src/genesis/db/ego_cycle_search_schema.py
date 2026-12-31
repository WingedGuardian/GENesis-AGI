"""Full-text index over the Ego journal, using a stable FTS row identity."""

import aiosqlite


async def install_ego_cycle_search_schema(db: aiosqlite.Connection) -> None:
    # The numbered migrations can also run before base schema bootstrap.
    cursor = await db.execute("PRAGMA table_info(ego_cycles)")
    try:
        if not await cursor.fetchone():
            return
    finally:
        await cursor.close()
    try:
        await db.execute("""
            CREATE VIRTUAL TABLE IF NOT EXISTS ego_cycle_fts USING fts5(
                output_text, focus_summary, content='ego_cycle_search_content',
                content_rowid='search_id', tokenize='porter unicode61'
            )""")
    except aiosqlite.OperationalError as exc:
        if "no such module: fts5" in str(exc).lower():
            return  # The journal stays writable on SQLite builds without FTS5.
        raise
    # ego_cycles uses a text primary key. Keep the index independent of the
    # journal's implicit rowid, which SQLite can change during VACUUM.
    await db.execute("""
        CREATE TABLE IF NOT EXISTS ego_cycle_search_keys (
            search_id INTEGER PRIMARY KEY,
            cycle_id TEXT NOT NULL UNIQUE
        )""")
    await db.execute("""
        CREATE VIEW IF NOT EXISTS ego_cycle_search_content AS
        SELECT k.search_id, c.output_text, c.focus_summary
        FROM ego_cycle_search_keys k JOIN ego_cycles c ON c.id = k.cycle_id
        """)
    cursor = await db.execute("""
        SELECT 1 FROM sqlite_schema WHERE type = 'trigger' AND name = 'ego_cycle_search_insert'
        """)
    try:
        backfill = await cursor.fetchone() is None
    finally:
        await cursor.close()
    if backfill:
        await db.execute("""
            INSERT OR IGNORE INTO ego_cycle_search_keys(cycle_id)
            SELECT id FROM ego_cycles WHERE id IS NOT NULL
            """)
        await db.execute("INSERT INTO ego_cycle_fts(ego_cycle_fts) VALUES ('rebuild')")
    await db.execute("""
        CREATE TRIGGER IF NOT EXISTS ego_cycle_search_insert AFTER INSERT ON ego_cycles
        WHEN new.id IS NOT NULL
        BEGIN
            INSERT INTO ego_cycle_search_keys(cycle_id) VALUES (new.id);
            INSERT INTO ego_cycle_fts(rowid, output_text, focus_summary)
            SELECT search_id, new.output_text, new.focus_summary
            FROM ego_cycle_search_keys WHERE cycle_id = new.id;
        END
        """)
    await db.execute("""
        CREATE TRIGGER IF NOT EXISTS ego_cycle_search_remove BEFORE DELETE ON ego_cycles
        BEGIN
            INSERT INTO ego_cycle_fts(ego_cycle_fts, rowid, output_text, focus_summary)
            SELECT 'delete', search_id, old.output_text, old.focus_summary
            FROM ego_cycle_search_keys WHERE cycle_id = old.id;
            DELETE FROM ego_cycle_search_keys WHERE cycle_id = old.id;
        END
        """)
    await db.execute("""
        CREATE TRIGGER IF NOT EXISTS ego_cycle_search_update
        AFTER UPDATE OF id, output_text, focus_summary ON ego_cycles
        BEGIN
            INSERT INTO ego_cycle_fts(ego_cycle_fts, rowid, output_text, focus_summary)
            SELECT 'delete', search_id, old.output_text, old.focus_summary
            FROM ego_cycle_search_keys WHERE cycle_id = old.id;
            DELETE FROM ego_cycle_search_keys WHERE cycle_id = old.id;
            INSERT INTO ego_cycle_search_keys(cycle_id)
            SELECT new.id WHERE new.id IS NOT NULL;
            INSERT INTO ego_cycle_fts(rowid, output_text, focus_summary)
            SELECT search_id, new.output_text, new.focus_summary
            FROM ego_cycle_search_keys WHERE cycle_id = new.id;
        END
        """)
