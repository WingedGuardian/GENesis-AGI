"""Persist frozen digests and exact message-to-digest delivery pointers."""

from genesis.db.ego_window_digest_schema import install_ego_window_digest_schema


async def up(db) -> None:
    await install_ego_window_digest_schema(db)
