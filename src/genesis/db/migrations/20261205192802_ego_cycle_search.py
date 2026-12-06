"""Index the Ego journal for explicit recall."""

from genesis.db.ego_cycle_search_schema import install_ego_cycle_search_schema


async def up(db) -> None:
    await install_ego_cycle_search_schema(db)
