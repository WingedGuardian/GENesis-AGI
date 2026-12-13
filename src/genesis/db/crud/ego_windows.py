"""Durable lifecycle and turn telemetry for continuous Ego windows."""

from dataclasses import dataclass

import aiosqlite

# The dispatch gate persists request.context inside its "extra" field.
# Validate the actual durable row, including when launch resumes after boot.
_APPROVAL_MATCH = """
    a.action_type = 'autonomous_cli_fallback'
    AND CASE WHEN json_valid(a.context) THEN
        json_extract(a.context, '$.subsystem') = 'ego'
        AND json_extract(a.context, '$.extra.window_id') = ego_continuous_windows.id
        AND json_extract(a.context, '$.action_label') = ego_continuous_windows.action_label
        AND json_extract(a.context, '$.policy_id') = CASE ego_continuous_windows.ego_source
            WHEN 'user_ego_cycle' THEN 'ego_continuous_user'
            WHEN 'genesis_ego_cycle' THEN 'ego_continuous_genesis'
        END
    END
"""


@dataclass(frozen=True)
class WindowTurn:
    window_id: str
    turn_index: int
    wake_kind: str
    turn_class: str
    model: str
    effort: str
    started_at: str
    ended_at: str
    gap_since_previous_s: float | None = None
    input_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_creation_tokens: int | None = None
    output_tokens: int | None = None
    cache_ttl_bucket: str | None = None
    cost_usd: float | None = None
    compacted: bool = False


async def create_window(
    db: aiosqlite.Connection, *, window_id: str, ego_source: str,
    action_label: str, model: str, window_minutes: int, requested_at: str,
) -> bool:
    cursor = await db.execute(
        """INSERT INTO ego_continuous_windows
               (id, ego_source, action_label, model, window_minutes, requested_at)
           VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT (ego_source) WHERE ended_at IS NULL DO NOTHING""",
        (window_id, ego_source, action_label, model, window_minutes, requested_at),
    )
    await db.commit()
    return cursor.rowcount == 1


async def list_open_windows(db: aiosqlite.Connection, ego_source: str) -> list[dict]:
    cursor = await db.execute(
        """SELECT w.*, a.status AS approval_status, a.consumed_at, a.timeout_at,
                  a.resolved_at AS approval_resolved_at
           FROM ego_continuous_windows w
           LEFT JOIN approval_requests a ON a.id = w.approval_request_id
           WHERE w.ego_source = ? AND w.ended_at IS NULL""",
        (ego_source,),
    )
    return [dict(row) for row in await cursor.fetchall()]


async def bind_approval(
    db: aiosqlite.Connection, window_id: str, approval_request_id: str,
) -> bool:
    cursor = await db.execute(
        f"""UPDATE ego_continuous_windows SET approval_request_id = ?
           WHERE id = ? AND ended_at IS NULL
             AND (approval_request_id IS NULL OR approval_request_id = ?)
             AND EXISTS (SELECT 1 FROM approval_requests a WHERE a.id = ? AND {_APPROVAL_MATCH})""",
        (approval_request_id, window_id, approval_request_id, approval_request_id),
    )
    await db.commit()
    return cursor.rowcount == 1


async def record_start(
    db: aiosqlite.Connection, window_id: str, *, approval_request_id: str,
    cc_session_id: str, pid: int, start_ticks: int, started_at: str, ends_at: str,
) -> bool:
    """Commit the process identity before the launcher can execute Claude."""
    cursor = await db.execute(
        f"""UPDATE ego_continuous_windows
           SET cc_session_id = ?, pid = ?, process_started_at = ?, started_at = ?, ends_at = ?
           WHERE id = ? AND approval_request_id = ? AND started_at IS NULL AND ended_at IS NULL
             AND julianday(?) > julianday(?)
             AND julianday(?) <= julianday(?, '+' || window_minutes || ' minutes')
             AND EXISTS (SELECT 1 FROM approval_requests a
                         WHERE a.id = ? AND a.status = 'approved' AND a.consumed_at IS NOT NULL
                           AND {_APPROVAL_MATCH})""",
        (cc_session_id, pid, start_ticks, started_at, ends_at,
         window_id, approval_request_id, ends_at, started_at, ends_at, started_at,
         approval_request_id),
    )
    await db.commit()
    return cursor.rowcount == 1


async def shorten_window(db: aiosqlite.Connection, window_id: str, ends_at: str) -> bool:
    cursor = await db.execute(
        """UPDATE ego_continuous_windows SET ends_at = ?
           WHERE id = ? AND ended_at IS NULL AND julianday(ends_at) > julianday(?)""",
        (ends_at, window_id, ends_at),
    )
    await db.commit()
    return cursor.rowcount == 1


async def end_window(
    db: aiosqlite.Connection, window_id: str, *, ended_at: str, reason: str,
) -> bool:
    cursor = await db.execute(
        """UPDATE ego_continuous_windows SET ended_at = ?, end_reason = ?
           WHERE id = ? AND ended_at IS NULL""",
        (ended_at, reason, window_id),
    )
    await db.commit()
    return cursor.rowcount == 1


async def record_turn(db: aiosqlite.Connection, turn: WindowTurn) -> bool:
    cursor = await db.execute(
        """INSERT INTO ego_continuous_turns
              (window_id, turn_index, wake_kind, turn_class, model, effort, started_at,
               ended_at, gap_since_previous_s, input_tokens, cache_read_tokens,
               cache_creation_tokens, output_tokens, cache_ttl_bucket, cost_usd, compacted)
           SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
           WHERE EXISTS (SELECT 1 FROM ego_continuous_windows
                         WHERE id = ? AND started_at IS NOT NULL AND ended_at IS NULL)
           ON CONFLICT(window_id, turn_index) DO NOTHING""",
        (turn.window_id, turn.turn_index, turn.wake_kind, turn.turn_class, turn.model,
         turn.effort, turn.started_at, turn.ended_at, turn.gap_since_previous_s,
         turn.input_tokens, turn.cache_read_tokens, turn.cache_creation_tokens,
         turn.output_tokens, turn.cache_ttl_bucket, turn.cost_usd, turn.compacted,
         turn.window_id),
    )
    await db.commit()
    return cursor.rowcount == 1
