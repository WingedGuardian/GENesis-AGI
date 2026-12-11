"""Schema shared by the numbered upgrade and the base schema bootstrap."""

from genesis.db.schema._tables import TABLES


async def install_ego_window_schema(db) -> None:
    cursor = await db.execute("PRAGMA table_info(ego_cycles)")
    columns = {row[1] for row in await cursor.fetchall()}
    # A standalone migration may be invoked before the base schema exists.
    if columns:
        for name, data_type in (("mode", "TEXT"), ("window_id", "TEXT"), ("turn_index", "INTEGER")):
            if name not in columns:
                await db.execute(f"ALTER TABLE ego_cycles ADD COLUMN {name} {data_type}")
        await db.execute(
            """CREATE UNIQUE INDEX IF NOT EXISTS idx_ego_cycle_window_turn
               ON ego_cycles(window_id, turn_index) WHERE window_id IS NOT NULL"""
        )
    for table in ("ego_continuous_windows", "ego_continuous_turns"):
        await db.execute(TABLES[table])
    await db.execute(
        """CREATE UNIQUE INDEX IF NOT EXISTS idx_ego_one_open_window
           ON ego_continuous_windows(ego_source) WHERE ended_at IS NULL"""
    )
    await db.execute(
        """CREATE INDEX IF NOT EXISTS idx_ego_windows_history
           ON ego_continuous_windows(ego_source, requested_at DESC, id DESC)"""
    )
    # All counters change in the same statement as the turn insert. Repeating
    # a turn insert with ON CONFLICT DO NOTHING cannot increment them twice.
    await db.execute(
        """CREATE TRIGGER IF NOT EXISTS ego_continuous_turn_totals
           AFTER INSERT ON ego_continuous_turns
           BEGIN
               UPDATE ego_continuous_windows
               SET turns = turns + 1,
                   idle_turns = idle_turns + (NEW.turn_class = 'idle'),
                   compactions = compactions + NEW.compacted,
                   input_tokens = input_tokens + COALESCE(NEW.input_tokens, 0),
                   cache_read_tokens = cache_read_tokens + COALESCE(NEW.cache_read_tokens, 0),
                   cache_creation_tokens = cache_creation_tokens + COALESCE(NEW.cache_creation_tokens, 0),
                   output_tokens = output_tokens + COALESCE(NEW.output_tokens, 0),
                   cost_usd = cost_usd + COALESCE(NEW.cost_usd, 0)
               WHERE id = NEW.window_id;
           END"""
    )
