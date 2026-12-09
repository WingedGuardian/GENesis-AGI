"""Durable delivery envelopes for continuous Ego proposals."""

from genesis.db.schema._tables import TABLES


async def install_ego_window_digest_schema(db) -> None:
    cursor = await db.execute("PRAGMA table_info(ego_proposals)")
    columns = {row[1] for row in await cursor.fetchall()}
    if columns and "window_digest_revision" not in columns:
        await db.execute(
            """ALTER TABLE ego_proposals ADD COLUMN window_digest_revision
               INTEGER CHECK (window_digest_revision >= 1)"""
        )
    for table in ("ego_window_digests", "ego_window_digest_deliveries"):
        await db.execute(TABLES[table])
    cursor = await db.execute("PRAGMA table_info(ego_window_digests)")
    if "final_attempt" not in {row[1] for row in await cursor.fetchall()}:
        await db.execute(
            """ALTER TABLE ego_window_digests ADD COLUMN final_attempt
               INTEGER NOT NULL DEFAULT 0 CHECK (final_attempt IN (0, 1))""",
        )
    await db.execute(
        """CREATE UNIQUE INDEX IF NOT EXISTS idx_ego_window_digest_undelivered
           ON ego_window_digests(window_id) WHERE delivered_at IS NULL"""
    )
    await db.execute(
        """CREATE INDEX IF NOT EXISTS idx_ego_window_digest_history
           ON ego_window_digests(window_id, created_at DESC)"""
    )
    await db.execute(
        """CREATE UNIQUE INDEX IF NOT EXISTS idx_ego_window_digest_final
           ON ego_window_digests(window_id) WHERE final_attempt = 1"""
    )
    # Delivery pointers become visible in the same statement as the receipt.
    await db.execute(
        """CREATE TRIGGER IF NOT EXISTS ego_window_digest_delivery_index
           AFTER UPDATE OF delivered_at ON ego_window_digests
           WHEN OLD.delivered_at IS NULL AND NEW.delivered_at IS NOT NULL
           BEGIN
               INSERT INTO ego_window_digest_deliveries(chat_id, delivery_id, digest_id)
               SELECT NEW.delivery_chat_id, value, NEW.id FROM json_each(NEW.delivery_ids);
           END"""
    )
