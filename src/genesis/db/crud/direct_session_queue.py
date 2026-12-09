"""CRUD operations for direct_session_queue table."""

from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, datetime, timedelta

import aiosqlite

logger = logging.getLogger(__name__)


def _now() -> str:
    return datetime.now(UTC).isoformat()


async def enqueue(
    db: aiosqlite.Connection,
    *,
    prompt: str,
    profile: str = "observe",
    model: str = "sonnet",
    effort: str = "high",
    timeout_s: int = 3600,
    notify: bool = True,
    notify_on_failure_only: bool = False,
    caller_context: str | None = None,
    origin_caller_context: str | None = None,
    roster_model: str | None = None,
    origin_session_id: str | None = None,
    delivery_mode: str | None = None,
    system_prompt: str | None = None,
    source_tag: str | None = None,
    skills: list[str] | None = None,
    tool_exceptions: list[str] | tuple[str, ...] | None = None,
    planning_instruction: str | None = None,
) -> str:
    """Insert a new queue item. Returns the queue_id.

    The optional execution-shape fields (system_prompt, source_tag, skills,
    tool_exceptions, planning_instruction) exist so a rate-limit-parked
    request round-trips VERBATIM — omitting them re-dispatches with defaults,
    which silently changes behavior (a parked campaign once resumed without
    its strategy doc).
    """
    queue_id = f"dsq-{uuid.uuid4().hex[:12]}"
    payload = {
        "prompt": prompt,
        "profile": profile,
        "model": model,
        "effort": effort,
        "timeout_s": timeout_s,
        "notify": notify,
        "notify_on_failure_only": notify_on_failure_only,
        "caller_context": caller_context,
        "origin_caller_context": origin_caller_context,
        "roster_model": roster_model,
        "origin_session_id": origin_session_id,
        "delivery_mode": delivery_mode,
        "system_prompt": system_prompt,
        "source_tag": source_tag,
        "skills": list(skills) if skills is not None else None,
        "tool_exceptions": (list(tool_exceptions) if tool_exceptions is not None else None),
        "planning_instruction": planning_instruction,
    }
    await db.execute(
        """INSERT INTO direct_session_queue
           (id, payload_json, status, created_at)
           VALUES (?, ?, 'pending', ?)""",
        (queue_id, json.dumps(payload), _now()),
    )
    await db.commit()
    return queue_id


async def claim_next(db: aiosqlite.Connection) -> dict | None:
    """Atomically claim the oldest pending queue item.

    Uses UPDATE...RETURNING for a single atomic statement (SQLite 3.35+).
    Returns None if the queue is empty.
    """
    now = _now()
    cursor = await db.execute(
        """UPDATE direct_session_queue
           SET status = 'claimed', claimed_at = ?
           WHERE id = (
               SELECT id FROM direct_session_queue
               WHERE status = 'pending'
               ORDER BY created_at
               LIMIT 1
           )
           RETURNING *""",
        (now,),
    )
    row = await cursor.fetchone()
    await db.commit()
    return dict(row) if row else None


async def mark_dispatched(
    db: aiosqlite.Connection,
    queue_id: str,
    session_id: str,
) -> None:
    """Mark a queue item as dispatched with the spawned session_id."""
    await db.execute(
        """UPDATE direct_session_queue
           SET status = 'dispatched', session_id = ?, dispatched_at = ?
           WHERE id = ?""",
        (session_id, _now(), queue_id),
    )
    await db.commit()


async def mark_failed(
    db: aiosqlite.Connection,
    queue_id: str,
    error: str,
) -> None:
    """Mark a queue item as failed."""
    await db.execute(
        """UPDATE direct_session_queue
           SET status = 'failed', error_message = ?
           WHERE id = ?""",
        (error, queue_id),
    )
    await db.commit()


async def get_by_id(db: aiosqlite.Connection, queue_id: str) -> dict | None:
    """Fetch a queue item by ID."""
    cursor = await db.execute(
        "SELECT * FROM direct_session_queue WHERE id = ?",
        (queue_id,),
    )
    row = await cursor.fetchone()
    return dict(row) if row else None


async def link_started_claims(db: aiosqlite.Connection) -> int:
    """Mark each claim whose session started as dispatched to that session.

    spawn records the queue id on the session row before the run begins, so
    this holds across a restart that lost the dispatched write. A claim with a
    session is started whatever its age, so no age floor applies: the write is
    the one mark_dispatched makes. Returns how many claims were linked.
    """
    # CASE, not AND: SQLite does not promise to test json_valid first, and
    # json_extract on invalid JSON fails the whole statement.
    session_for_claim = (
        "SELECT s.id FROM cc_sessions s WHERE CASE WHEN json_valid(s.metadata)"
        " THEN json_extract(s.metadata, '$.queue_id') END = direct_session_queue.id"
    )
    linked = await db.execute(
        f"""UPDATE direct_session_queue
           SET status = 'dispatched', dispatched_at = ?,
               session_id = ({session_for_claim} ORDER BY s.started_at LIMIT 1)
           WHERE status = 'claimed' AND EXISTS ({session_for_claim})""",
        (_now(),),
    )
    await db.commit()
    if linked.rowcount:
        logger.warning(
            "Linked %d direct-session claim(s) to the session already started "
            "for each; not re-queued",
            linked.rowcount,
        )
    return linked.rowcount


async def recover_stale_claims(
    db: aiosqlite.Connection,
    max_age_s: int = 120,
    exclude_ids: frozenset[str] = frozenset(),
) -> int:
    """Settle claimed items; returns how many were re-pended.

    A claim whose session started (spawn wrote the queue id on its session row)
    is marked dispatched to that session at any age (link_started_claims); any
    other claim older than max_age_s goes back to pending.
    ``exclude_ids`` are claims whose session has already started (the poller
    is still retrying their dispatched write): re-pending one would run it twice.
    """
    cutoff_iso = (datetime.now(UTC) - timedelta(seconds=max_age_s)).isoformat()
    # A claim whose session started is linked to it, never re-pended.
    await link_started_claims(db)
    cursor = await db.execute(
        """UPDATE direct_session_queue
           SET status = 'pending', claimed_at = NULL
           WHERE status = 'claimed' AND claimed_at < ?
             AND id NOT IN (SELECT value FROM json_each(?))""",
        (cutoff_iso, json.dumps(sorted(exclude_ids))),
    )
    await db.commit()
    return cursor.rowcount


async def count_pending(db: aiosqlite.Connection) -> int:
    """Count items in pending status."""
    cursor = await db.execute(
        "SELECT COUNT(*) FROM direct_session_queue WHERE status = 'pending'",
    )
    row = await cursor.fetchone()
    return row[0] if row else 0


async def has_open_for_origin(db: aiosqlite.Connection, origin_session_id: str) -> bool:
    """True iff a not-yet-run queued session (pending/claimed) exists for this
    origin — work that WILL deliver its outcome to the origin (delivery model)
    but hasn't yet, so the foreground-liveness reaper (D3) must not also notify.

    NOTE: 'dispatched' is deliberately EXCLUDED — a queue row is left in
    'dispatched' permanently after its background session completes (there is no
    terminal 'completed' status), so treating it as open would suppress the
    dark-session notify FOREVER for any origin that ever dispatched work.
    """
    # origin_session_id is stored inside payload_json (not a column), so extract it.
    cursor = await db.execute(
        "SELECT 1 FROM direct_session_queue "
        "WHERE json_extract(payload_json, '$.origin_session_id') = ? "
        "AND status IN ('pending', 'claimed') LIMIT 1",
        (origin_session_id,),
    )
    return await cursor.fetchone() is not None


async def list_unsent_results(db: aiosqlite.Connection, *, since: str) -> list[dict]:
    """Queued sessions that completed since *since* and whose result never went out.

    A session's result send stamps ``outcome_paged_at`` and leaves an
    ``outreach_history`` row (topic ``bg_result:<session id>``) once delivered;
    a row with neither was cut off before its send (a restart during delivery).
    A send that failed and sits in the deferred-work queue is excluded: that
    queue retries it, and a resend beside it would deliver it twice.
    Each row carries the session's id, metadata, outcome and outcome reason, and
    the queue payload (the original request).
    """
    cursor = await db.execute(
        """SELECT s.id, s.metadata, s.outcome, s.outcome_reason, q.payload_json
           FROM direct_session_queue q
           JOIN cc_sessions s ON s.id = q.session_id
           WHERE q.status = 'dispatched' AND s.status = 'completed'
             AND s.outcome_paged_at IS NULL AND s.completed_at >= ?
             AND NOT EXISTS (
                 SELECT 1 FROM outreach_history h WHERE h.topic = 'bg_result:' || s.id)
             AND NOT EXISTS (
                 SELECT 1 FROM deferred_work_queue d
                 WHERE d.work_type = 'outreach_delivery'
                   AND d.status IN ('pending', 'processing')
                   AND (CASE WHEN json_valid(d.payload_json)
                             THEN json_extract(d.payload_json, '$.topic') END)
                       = 'bg_result:' || s.id)
           ORDER BY s.completed_at""",
        (since,),
    )
    return [dict(r) for r in await cursor.fetchall()]
