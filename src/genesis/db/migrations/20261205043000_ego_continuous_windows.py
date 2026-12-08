"""Add continuous Ego lifecycle and telemetry alongside the classic journal."""

from genesis.db.ego_windows_schema import install_ego_window_schema


async def up(db) -> None:
    await install_ego_window_schema(db)
