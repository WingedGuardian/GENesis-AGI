"""CRUD operations for memory_events table (SVO event calendar)."""

from __future__ import annotations

import uuid
from datetime import date, timedelta

import aiosqlite


def _end_date_clause(end: str) -> tuple[str, str]:
    """Return ``(sql_predicate, bound_value)`` for an upper date bound.

    When ``end`` is a bare ``YYYY-MM-DD`` date, use an exclusive next-day
    bound (``event_date < next_day``) so timestamped events on the last day
    (for example ``2026-05-03T10:00:00Z``) are included rather than dropped
    by lexicographic ``<= '2026-05-03'``.
    """
    if len(end) == 10:
        try:
            next_day = (date.fromisoformat(end) + timedelta(days=1)).isoformat()
            return ("event_date < ?", next_day)
        except ValueError:
            pass
    return ("event_date <= ?", end)


async def insert(
    db: aiosqlite.Connection,
    *,
    memory_id: str,
    subject: str,
    verb: str,
    object_: str | None = None,
    event_date: str | None = None,
    event_date_end: str | None = None,
    confidence: float = 0.5,
    source_session_id: str | None = None,
    _commit: bool = True,
) -> str:
    """Insert a memory event. Returns the event ID.

    Set ``_commit=False`` when called inside a batch loop where the caller
    manages transaction boundaries (e.g., extraction_job).
    """
    event_id = str(uuid.uuid4())
    await db.execute(
        "INSERT INTO memory_events "
        "(id, memory_id, subject, verb, object, event_date, event_date_end, "
        "confidence, source_session_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            event_id, memory_id, subject, verb, object_,
            event_date, event_date_end, confidence, source_session_id,
        ),
    )
    if _commit:
        await db.commit()
    return event_id


async def query_by_date_range(
    db: aiosqlite.Connection,
    start: str,
    end: str,
    *,
    limit: int = 50,
) -> list[dict]:
    """Query events within a date range (inclusive)."""
    cursor = await db.execute(
        "SELECT * FROM memory_events "
        "WHERE event_date >= ? AND event_date <= ? "
        "ORDER BY event_date DESC LIMIT ?",
        (start, end, limit),
    )
    return [dict(r) for r in await cursor.fetchall()]


async def query_by_subject(
    db: aiosqlite.Connection,
    subject: str,
    *,
    limit: int = 50,
) -> list[dict]:
    """Query events by subject (case-insensitive prefix match)."""
    cursor = await db.execute(
        "SELECT * FROM memory_events "
        "WHERE subject LIKE ? "
        "ORDER BY event_date DESC LIMIT ?",
        (f"{subject}%", limit),
    )
    return [dict(r) for r in await cursor.fetchall()]


async def query_timeline(
    db: aiosqlite.Connection,
    *,
    subject: str | None = None,
    verb: str | None = None,
    limit: int = 50,
) -> list[dict]:
    """Query events as a timeline, optionally filtered by subject/verb."""
    conditions: list[str] = []
    params: list[str | int] = []

    if subject:
        conditions.append("subject LIKE ?")
        params.append(f"{subject}%")
    if verb:
        conditions.append("verb = ?")
        params.append(verb)

    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    params.append(limit)

    cursor = await db.execute(
        f"SELECT * FROM memory_events {where} "  # noqa: S608
        "ORDER BY event_date DESC LIMIT ?",
        params,
    )
    return [dict(r) for r in await cursor.fetchall()]


async def upcoming_user_events(
    db: aiosqlite.Connection,
    *,
    days: int = 30,
    limit: int = 20,
) -> list[dict]:
    """Query upcoming user-world events (excludes system-internal events)."""
    cursor = await db.execute(
        "SELECT * FROM memory_events "
        "WHERE event_date >= datetime('now') "
        "AND event_date <= datetime('now', ?) "
        "AND subject != 'Genesis' "
        "AND subject != 'code review' "
        "ORDER BY event_date ASC LIMIT ?",
        (f"+{days} days", limit),
    )
    return [dict(r) for r in await cursor.fetchall()]


async def approaching_deadlines(
    db: aiosqlite.Connection,
    *,
    days: int = 7,
    limit: int = 10,
) -> list[dict]:
    """Query events approaching within N days (user-world only).

    Thin wrapper over upcoming_user_events with tighter defaults.
    """
    return await upcoming_user_events(db, days=days, limit=limit)


async def get_memory_ids_in_range(
    db: aiosqlite.Connection,
    start: str,
    end: str,
    *,
    limit: int = 50,
) -> list[str]:
    """Return distinct memory_ids for events in a date range.

    Used by the retrieval pipeline to boost temporally relevant memories.
    """
    end_clause, end_bound = _end_date_clause(end)
    cursor = await db.execute(
        "SELECT DISTINCT memory_id FROM memory_events "  # noqa: S608
        f"WHERE event_date >= ? AND {end_clause} "
        "ORDER BY event_date DESC LIMIT ?",
        (start, end_bound, limit),
    )
    return [row[0] for row in await cursor.fetchall()]


async def filter_memory_ids_in_range(
    db: aiosqlite.Connection,
    memory_ids: list[str] | set[str],
    start: str,
    end: str,
) -> set[str]:
    """Return the subset of ``memory_ids`` with an event in ``[start, end]``.

    Unlike :func:`get_memory_ids_in_range`, this is not a capped candidate
    pool ordered by recency: it checks membership for exactly the ids the
    caller already retrieved, so an in-range id is never dropped merely
    because more than the pool limit of other in-range events exist.
    """
    unique_ids = list(dict.fromkeys(memory_ids))
    if not unique_ids:
        return set()
    end_clause, end_bound = _end_date_clause(end)
    in_range: set[str] = set()
    # Chunk IN lists: SQLite caps bound variables (999 on older builds, and
    # runaway lists are wasteful anyway); retrieved result sets are small.
    for offset in range(0, len(unique_ids), 500):
        chunk = unique_ids[offset : offset + 500]
        placeholders = ", ".join("?" for _ in chunk)
        cursor = await db.execute(
            "SELECT DISTINCT memory_id FROM memory_events "  # noqa: S608
            f"WHERE event_date >= ? AND {end_clause} AND memory_id IN ({placeholders})",
            (start, end_bound, *chunk),
        )
        in_range.update(row[0] for row in await cursor.fetchall())
    return in_range
