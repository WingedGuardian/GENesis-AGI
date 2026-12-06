"""Per-Ego read-only MCP server for explicit journal recall."""

import os
from datetime import UTC, datetime

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from genesis.db.connection import open_ro_connection
from genesis.db.crud import ego_cycle_search
from genesis.env import genesis_db_path

mcp = FastMCP("genesis-ego")
_SOURCES = ("user_ego_cycle", "genesis_ego_cycle")


@mcp.tool()
async def ego_cycle_recall(
    query: str, limit: int = 5, since: str | None = None,
    include_output_text: bool = False, ego_source: str | None = None,
) -> list[dict]:
    """Search past Ego cycles. Specify 'both' to search the two journals."""
    own_source = os.environ.get("GENESIS_EGO_SOURCE")
    if own_source not in _SOURCES:
        raise ToolError("Ego recall requires an Ego session")
    if ego_source not in (None, own_source, "both"):
        raise ToolError("Choose your own Ego or 'both'")
    if limit < 1:
        raise ToolError("Limit must be positive")
    if since is not None:
        try:
            stamp = datetime.fromisoformat(since)
            stamp = stamp.replace(tzinfo=UTC) if stamp.tzinfo is None else stamp.astimezone(UTC)
        except (OverflowError, ValueError) as exc:
            raise ToolError("Since must be an ISO 8601 date or timestamp") from exc
        since = stamp.isoformat()
    db = await open_ro_connection(genesis_db_path())
    try:
        return await ego_cycle_search.search(
            db, query, sources=_SOURCES if ego_source == "both" else (own_source,),
            limit=min(limit, 20), since=since, include_output_text=include_output_text,
        )
    finally:
        await db.close()
