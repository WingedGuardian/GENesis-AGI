"""CRUD operations for outreach_history table."""

from __future__ import annotations

import sqlite3

import aiosqlite

from genesis.outreach.types import OWNER_FACING_CHANNELS_SQL_IN as _OWNER_CHANNELS
from genesis.outreach.types import POSITIVE_ENGAGEMENT_SQL_IN as _POSITIVE_IN


async def create(
    db: aiosqlite.Connection,
    *,
    id: str,
    signal_type: str,
    topic: str,
    category: str,
    salience_score: float,
    channel: str,
    message_content: str,
    created_at: str,
    person_id: str | None = None,
    drive_alignment: str | None = None,
    labeled_surplus: int = 0,
    delivery_id: str | None = None,
    content_hash: str | None = None,
    delivered_at: str | None = None,
) -> str:
    """Insert one history row and commit it.

    Pass ``delivered_at`` only where delivery is already confirmed: the row
    and its timestamp then land in this single INSERT/commit, so a stop can
    never leave a committed success row with a NULL ``delivered_at`` (which
    ``delivered_topic_exists`` and the dedup checks rightly cannot see).
    Omit it (the default) for pending/failed records written before any
    send; ``record_delivery`` remains the stamp for such pre-existing rows.
    """
    await db.execute(
        """INSERT INTO outreach_history
           (id, person_id, signal_type, topic, category, salience_score, channel,
             message_content, drive_alignment, labeled_surplus, delivery_id,
             content_hash, delivered_at, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (id, person_id, signal_type, topic, category, salience_score, channel,
         message_content, drive_alignment, labeled_surplus, delivery_id,
         content_hash, delivered_at, created_at),
    )
    await db.commit()
    return id


async def upsert(
    db: aiosqlite.Connection,
    *,
    id: str,
    signal_type: str,
    topic: str,
    category: str,
    salience_score: float,
    channel: str,
    message_content: str,
    created_at: str,
    person_id: str | None = None,
    drive_alignment: str | None = None,
    labeled_surplus: int = 0,
    delivery_id: str | None = None,
    content_hash: str | None = None,
) -> str:
    """Idempotent write: insert or update on conflict (outreach_id assigned at queue time)."""
    await db.execute(
        """INSERT INTO outreach_history
           (id, person_id, signal_type, topic, category, salience_score, channel,
            message_content, drive_alignment, labeled_surplus, delivery_id,
            content_hash, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET
             person_id = excluded.person_id,
             signal_type = excluded.signal_type, topic = excluded.topic,
             category = excluded.category, salience_score = excluded.salience_score,
             channel = excluded.channel, message_content = excluded.message_content,
             drive_alignment = excluded.drive_alignment,
             labeled_surplus = excluded.labeled_surplus,
             delivery_id = excluded.delivery_id,
             content_hash = excluded.content_hash""",
        (id, person_id, signal_type, topic, category, salience_score, channel,
         message_content, drive_alignment, labeled_surplus, delivery_id,
         content_hash, created_at),
    )
    await db.commit()
    return id


async def get_by_id(db: aiosqlite.Connection, id: str) -> dict | None:
    cursor = await db.execute("SELECT * FROM outreach_history WHERE id = ?", (id,))
    row = await cursor.fetchone()
    return dict(row) if row else None


async def list_by_channel(
    db: aiosqlite.Connection,
    channel: str,
    *,
    person_id: str | None = None,
    limit: int = 50,
) -> list[dict]:
    sql = "SELECT * FROM outreach_history WHERE channel = ?"
    params: list = [channel]
    if person_id is not None:
        sql += " AND person_id = ?"
        params.append(person_id)
    sql += " ORDER BY created_at DESC LIMIT ?"
    params.append(limit)
    cursor = await db.execute(sql, params)
    return [dict(r) for r in await cursor.fetchall()]


async def record_engagement(
    db: aiosqlite.Connection,
    id: str,
    *,
    engagement_outcome: str,
    engagement_signal: str | None = None,
    prediction_error: float | None = None,
) -> bool:
    cursor = await db.execute(
        """UPDATE outreach_history SET
           engagement_outcome = ?, engagement_signal = ?, prediction_error = ?
           WHERE id = ?""",
        (engagement_outcome, engagement_signal, prediction_error, id),
    )
    await db.commit()
    return cursor.rowcount > 0


async def record_delivery(
    db: aiosqlite.Connection, id: str, *, delivered_at: str
) -> bool:
    cursor = await db.execute(
        "UPDATE outreach_history SET delivered_at = ? WHERE id = ?",
        (delivered_at, id),
    )
    await db.commit()
    return cursor.rowcount > 0


async def delete(db: aiosqlite.Connection, id: str) -> bool:
    cursor = await db.execute("DELETE FROM outreach_history WHERE id = ?", (id,))
    await db.commit()
    return cursor.rowcount > 0


async def delivered_topic_exists(
    db: aiosqlite.Connection, *, signal_type: str, topic: str
) -> bool:
    """Was this EXACT (signal_type, topic) ever DELIVERED — at any time?

    The unwindowed twin of ``OutreachGovernance._is_duplicate``'s primary key. That
    check is deliberately bounded (24h by default) so a recurring signal can re-alert;
    this one is for a POINT EVENT that must be delivered at most once for its whole
    lifetime, where a caller's own permanent marker may have failed to commit after a
    successful send. ``outreach_history`` carries no retention prune (only an
    id-scoped ``delete``), so a delivered row is a durable record of that send.

    Deliberately NOT keyed on ``category``: the caller owns the ``topic`` namespace
    (it embeds its own dedup key), so signal_type + topic is already exact, and adding
    a column a caller could change would silently weaken the guarantee.
    """
    cursor = await db.execute(
        "SELECT 1 FROM outreach_history "
        "WHERE signal_type = ? AND topic = ? AND delivered_at IS NOT NULL LIMIT 1",
        (signal_type, topic),
    )
    return await cursor.fetchone() is not None


async def delivered_topic_since(
    db: aiosqlite.Connection,
    *,
    signal_type: str,
    topics: list[str],
    since_epoch: float,
) -> bool:
    """Was any of ``topics`` (under ``signal_type``) DELIVERED at or after
    ``since_epoch`` (Unix seconds)?

    For a follow-up that is only meaningful if an earlier message reached the
    owner, such as the disk guardian's all-clear for its page. ``datetime()``
    wraps both sides for the reason ``OutreachGovernance._is_duplicate`` gives:
    stored values are ISO-8601 with a 'T' and an offset, so a raw string compare
    is wrong. Both sides then compare at whole seconds, inclusive.
    """
    if not topics:
        return False
    marks = ",".join("?" * len(topics))
    cursor = await db.execute(
        "SELECT 1 FROM outreach_history "
        f"WHERE signal_type = ? AND topic IN ({marks}) "  # noqa: S608 - placeholders only
        "AND delivered_at IS NOT NULL "
        "AND datetime(delivered_at) >= datetime(?, 'unixepoch') LIMIT 1",
        (signal_type, *topics, since_epoch),
    )
    return await cursor.fetchone() is not None


async def find_by_delivery_id(
    db: aiosqlite.Connection, delivery_id: str
) -> dict | None:
    """Find outreach record by platform delivery ID."""
    cursor = await db.execute(
        "SELECT * FROM outreach_history WHERE delivery_id = ?",
        (delivery_id,),
    )
    row = await cursor.fetchone()
    return dict(row) if row else None


async def get_engagement_stats(db: aiosqlite.Connection, *, days: int = 7) -> dict:
    """Return EXTERNAL engagement statistics for the last N days.

    Counts only external (non-owner) channels — owner-facing relay traffic
    (Genesis→owner approvals/digests over Telegram/voice) is not outreach
    engagement, and including it distorts every consumer: the owner ignoring
    their own approval pings would inflate the ignore-rate and wrongly throttle
    genuine external outreach (see governance._engagement_throttle) and mislead
    the morning report. Channel — not category — is the reliable signal (see
    genesis.outreach.types). Trusted module constant, not user input.

    Returns: {total, engaged, ignored, ambivalent, pending}
    """
    cursor = await db.execute(
        f"""SELECT
            COUNT(*) AS total,
            SUM(CASE WHEN engagement_outcome IN ({_POSITIVE_IN}) THEN 1 ELSE 0 END) AS engaged,
            SUM(CASE WHEN engagement_outcome = 'ignored' THEN 1 ELSE 0 END) AS ignored,
            SUM(CASE WHEN engagement_outcome = 'ambivalent' THEN 1 ELSE 0 END) AS ambivalent,
            SUM(CASE WHEN engagement_outcome IS NULL THEN 1 ELSE 0 END) AS pending
        FROM outreach_history
        WHERE delivered_at >= datetime('now', ?)
          AND channel NOT IN ({_OWNER_CHANNELS})""",  # noqa: S608 - trusted module constant
        (f"-{days} days",),
    )
    row = await cursor.fetchone()
    if row is None:
        return {"total": 0, "engaged": 0, "ignored": 0, "ambivalent": 0, "pending": 0}
    return {
        "total": row[0] or 0,
        "engaged": row[1] or 0,
        "ignored": row[2] or 0,
        "ambivalent": row[3] or 0,
        "pending": row[4] or 0,
    }


async def find_recent_unengaged(
    db: aiosqlite.Connection, *, hours: int = 4,
) -> list[dict]:
    """Find outreach messages within the last N hours that have no engagement recorded."""
    cursor = await db.execute(
        """SELECT id, delivery_id, delivered_at, category
        FROM outreach_history
        WHERE engagement_outcome IS NULL
          AND delivered_at IS NOT NULL
          AND delivered_at >= datetime('now', ?)
        ORDER BY delivered_at DESC LIMIT 5""",
        (f"-{hours} hours",),
    )
    return [dict(r) for r in await cursor.fetchall()]


async def get_previous_report(
    db: aiosqlite.Connection,
) -> dict | None:
    """Return the most recent morning report the user was sent, or None.

    ``{"created_at", "message_content"}`` of the newest ``morning_report`` row.
    The pipeline writes that row only AFTER delivery, so while today's report
    is being generated the newest row IS the previous report. (An earlier
    version skipped it with OFFSET 1 and read the report before it.)
    """
    cursor = await db.execute(
        "SELECT created_at, message_content FROM outreach_history "
        "WHERE signal_type = 'morning_report' "
        "ORDER BY created_at DESC LIMIT 1",
    )
    row = await cursor.fetchone()
    if not row:
        return None
    return {"created_at": row[0], "message_content": row[1] or ""}


async def count_recent(
    db: aiosqlite.Connection,
    *,
    days: int = 7,
) -> int:
    """Count outreach messages sent within the given time window."""
    cursor = await db.execute(
        "SELECT COUNT(*) FROM outreach_history "
        "WHERE created_at >= datetime('now', ? || ' days')",
        (f"-{days}",),
    )
    row = await cursor.fetchone()
    return row[0] if row else 0


# ---------------------------------------------------------------------------
# Sync version (for hook context)
# ---------------------------------------------------------------------------


def get_notifications_by_topic_sync(
    db_path: str,
    *,
    topic_like: str,
    timeout: float = 2.0,
) -> list[dict]:
    """Delivered owner-notifications whose topic matches ``topic_like`` (SQL
    LIKE), newest first. Read-only (``mode=ro``, WAL-safe). Returns [] on any
    error.

    Sync sibling of the async readers above -- mirrors the session_heartbeats
    async+sync split: a SessionStart hook needs a fast synchronous read and
    cannot drive the async runtime connection.
    """
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=timeout)
        try:
            conn.execute("PRAGMA busy_timeout=300")
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT id, topic, delivered_at FROM outreach_history "
                "WHERE category = 'notification' AND topic LIKE ? "
                "AND delivered_at IS NOT NULL "
                "ORDER BY delivered_at DESC",
                (topic_like,),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()
    except Exception:
        return []
