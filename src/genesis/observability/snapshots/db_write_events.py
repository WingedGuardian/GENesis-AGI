"""Shared-connection discards in the last 7 days — one health line (#4511).

Reads ``shared_db_write_counts``, which every process that counts (the server
and each session's MCP tool process) adds to every 10 minutes and when it
stops. Discard events (``discarded``, ``unknown``) are summed by event and
closer kind, with the 3 writer origins whose discarded rows were most; the
memory store's own ``owned_write`` / ``owned_fallback`` counts are shown apart,
and only when they exist. Observability only: it raises no alert and sends no
message, and it never raises.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import aiosqlite

logger = logging.getLogger(__name__)

WINDOW_DAYS = 7
TOP_ORIGINS = 3
_DISCARDS = ("discarded", "unknown")
_OWNED = ("owned_write", "owned_fallback")
# Scripts count in memory and never save, so they are not in the line.
_TITLE = f"shared-db discards (server and MCP processes), last {WINDOW_DAYS} days"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


async def _table_exists(db: aiosqlite.Connection) -> bool | None:
    try:
        cursor = await db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'shared_db_write_counts'"
        )
        return (await cursor.fetchone()) is not None
    except Exception:
        logger.debug("db_write_events: could not probe for the table", exc_info=True)
        return None


def _counting_is_off() -> bool:
    """The lever as this process reads it. An unreadable lever reads as off,
    as the counter itself reads it."""
    try:
        from genesis.db.write_counts_config import effective_mode

        return effective_mode() != "on"
    except Exception:
        return True


async def db_write_events(db: aiosqlite.Connection | None) -> dict:
    """The health section: ``status`` (ok, none, off, unavailable, error),
    ``line``, and the figures behind it. ``off`` means counting is switched off
    (or its setting is unreadable), so an empty table says nothing about
    discards."""
    if db is None:
        return {"status": "unavailable", "line": f"{_TITLE}: unavailable (no database)"}
    since = (datetime.now(UTC) - timedelta(days=WINDOW_DAYS - 1)).strftime("%Y-%m-%d")
    try:
        cursor = await db.execute(
            "SELECT event, closer, origin, SUM(events), SUM(rows), MAX(rows_upper_bound) "
            "FROM shared_db_write_counts WHERE day >= ? GROUP BY event, closer, origin",
            (since,),
        )
        rows = await cursor.fetchall()
    except Exception as exc:
        if (
            isinstance(exc, sqlite3.OperationalError)
            and "no such table" in str(exc)
            and await _table_exists(db) is False
        ):
            return {"status": "unavailable", "line": f"{_TITLE}: unavailable (table absent)"}
        logger.warning("db_write_events read failed", exc_info=True)
        return {"status": "error", "line": f"{_TITLE}: unreadable ({type(exc).__name__})"}

    kinds: dict[tuple[str, str], list] = {}
    origins: dict[str, list] = {}
    owned: dict[str, int] = {}
    for event, closer, origin, events, nrows, upper in rows:
        events, nrows = int(events or 0), int(nrows or 0)
        if event in _DISCARDS:
            kind = kinds.setdefault((event, closer), [0, 0, False])
            kind[0] += events
            kind[1] += nrows
            kind[2] = kind[2] or bool(upper)
            by_origin = origins.setdefault(origin, [0, 0, False])
            by_origin[0] += events
            by_origin[1] += nrows
            by_origin[2] = by_origin[2] or bool(upper)
        elif event in _OWNED:
            owned[event] = owned.get(event, 0) + events

    discards = [
        {"event": e, "closer": c, "events": n, "rows": r, "rows_upper_bound": up}
        for (e, c), (n, r, up) in sorted(
            kinds.items(), key=lambda kv: (-kv[1][1], -kv[1][0], kv[0])
        )
    ]
    top = [
        {"origin": o, "events": n, "rows": r, "rows_upper_bound": up}
        for o, (n, r, up) in sorted(origins.items(), key=lambda kv: (-kv[1][1], -kv[1][0], kv[0]))[
            :TOP_ORIGINS
        ]
    ]
    if discards:
        body = "; ".join(
            f"{d['event']}/{d['closer']} {_plural(d['events'], 'event')} "
            f"{'up to ' if d['rows_upper_bound'] else ''}{_plural(d['rows'], 'row')}"
            for d in discards
        )
        body += "; top origins by rows: " + ", ".join(
            f"{o['origin']} {'up to ' if o['rows_upper_bound'] else ''}{o['rows']}" for o in top
        )
    else:
        body = "none"
    off = _counting_is_off()
    if off:
        body = ("not counted: " if not discards else body + "; ") + (
            "counting is off (setting db_write_counts, or GENESIS_DB_WRITE_COUNTS_DISABLED)"
        )
    if owned:
        body += "; memory store " + ", ".join(
            f"{event} {owned[event]}" for event in _OWNED if event in owned
        )
    result: dict = {
        "status": "off" if off else ("ok" if discards else "none"),
        "line": f"{_TITLE}: {body}",
        "days": WINDOW_DAYS,
        "discards": discards,
        "top_origins": top,
    }
    if owned:
        result["owned"] = owned
    return result
