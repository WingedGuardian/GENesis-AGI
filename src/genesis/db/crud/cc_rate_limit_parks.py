"""CRUD for cc_rate_limit_parks — durable rate-limit park + resume lineage.

A park row is the durable lineage object for one logical unit of work that hit a
CC rate limit. It survives restarts (DB-backed) and is resolved by ``id`` across
an async re-dispatch cycle: the resume engine claims ``parked→resuming`` and
re-runs the work; the retry's outcome resolves THIS row — ``resumed`` on success,
or ``relimit`` (attempts+1, fresh reset, backoff) on a re-limit. Marking a park
terminal at dispatch would sever that lineage (attempts never accumulate, the
``needs_user`` escalation becomes unreachable) — so the row stays ``resuming``
between dispatch and outcome, settled by ``recover_stale_resuming`` if the
process dies mid-flight: back to ``parked`` when its retry never started, or to
``needs_user`` when the retry started and was cut off (it may have acted).

Mirrors ``direct_session_queue`` (single-statement claim via UPDATE…RETURNING).
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import aiosqlite

# Open states hold the partial-unique dedup index — one open park per dedup_key.
_OPEN = ("parked", "resuming")


# A park's retry is the direct_session_queue row _redispatch enqueued for it,
# whose caller_context is "rate_limit_resume:<park id>" (the prefix is
# cc.rate_limit_park._RESUME_PREFIX). A retry may run as long as
# direct_session_run allows (4 h), so a claim's age alone cannot tell a live
# retry from one lost to a crash. It is LIVE while its queue row waits
# (pending/claimed; a started session whose dispatched write failed stays
# claimed), or, once dispatched:
# - with the runner's in-process session ids (the resume engine and the
#   campaign runner pass them): while its session is among them. That set holds
#   a run from spawn, through any wait for a runner slot, to after delivery and
#   the park's close. A restart cancels those runs (the child is killed with its
#   process group on a graceful stop; after a hard kill it is unproven that the
#   child dies at once), and the set is then empty.
# - without them (no runner in this process, so nothing here can be running
#   it): while its session is 'active' within its timeout plus 30 min of
#   dispatch, or completed under 30 min ago (delivery runs before the park is
#   closed). A run still waiting for a slot past that window can read as dead.
# A retry that completed closes its park (close_delivered_resuming), so the
# park of a completed retry is never reclaimed even when its close was lost.
# A payload that is not valid JSON never matches (CASE guards json_extract,
# which would otherwise fail the whole statement).
_RETRY_ROW = """
    SELECT 1 FROM direct_session_queue q
    LEFT JOIN cc_sessions s ON s.id = q.session_id
    WHERE CASE WHEN json_valid(q.payload_json)
               THEN json_extract(q.payload_json, '$.caller_context') END
          = 'rate_limit_resume:' || {park}
      AND (q.status IN ('pending', 'claimed') OR {dispatched})"""
# A completed retry counts too: its park closes (close_delivered_resuming), and
# a reclaim must not race that close when the session left the set in between.
# The timed fallback counts one only for 30 min; it relies on that close, which
# every resume tick runs before its reclaim.
_DISPATCHED_IN_PROCESS = (
    "(q.status = 'dispatched' AND (q.session_id IN (SELECT value FROM json_each(?))"
    " OR s.status = 'completed'))"
)
# The fallback when 7200 s is assumed for a payload with no timeout_s is the
# conservative side: _redispatch would run such a retry with 3600 s.
_DISPATCHED_BY_TIME = """(
           (q.status = 'dispatched' AND s.status = 'active'
            AND (julianday('now') - julianday(q.dispatched_at)) * 86400.0
                < COALESCE(CASE WHEN json_valid(q.payload_json)
                                THEN json_extract(q.payload_json, '$.timeout_s') END,
                           7200) + 1800)
           OR (q.status = 'dispatched' AND s.status = 'completed'
               AND (julianday('now') - julianday(s.completed_at)) * 86400.0 < 1800))"""


# A retry that started and then died without finishing: a restart cut it off.
# Its session is 'expired' (swept after a hard kill), 'failed' with the cancel
# error the runner records on a graceful stop, or still 'active' (a hard kill
# the sweep has not reached; callers combine this with NOT live). It may already
# have acted, so its park is not re-run on its own (owner ruling 2026-12-09). A
# retry that re-limited or failed for another reason is not cut off. Only the
# park's newest retry counts: an older one from an earlier cycle says nothing
# about the run now in question.
_RESUME_CONTEXT = """CASE WHEN json_valid({q}.payload_json)
               THEN json_extract({q}.payload_json, '$.caller_context') END
          = 'rate_limit_resume:' || {park}"""
_CUT_OFF_RETRY = """
    SELECT 1 FROM direct_session_queue q
    JOIN cc_sessions s ON s.id = q.session_id
    WHERE q.id = (SELECT q2.id FROM direct_session_queue q2
                  WHERE """ + _RESUME_CONTEXT.format(q="q2", park="{park}") + """
                  ORDER BY q2.created_at DESC, q2.rowid DESC LIMIT 1)
      AND q.status = 'dispatched'
      AND (s.status IN ('active', 'expired')
           OR (s.status = 'failed'
               AND CASE WHEN json_valid(s.metadata)
                        THEN json_extract(s.metadata, '$.error') END
                   LIKE 'CancelledError%'))"""


def _live_retry(park: str, live_session_ids) -> tuple[str, tuple]:
    """(EXISTS clause, its parameters) for a park's live retry.

    *live_session_ids* may be a zero-argument callable; it is read here, with no
    await before the caller's one statement. Read earlier, a retry dispatched in
    between would show 'dispatched' with an id the snapshot lacks and read as
    dead. Read here it cannot: every caller shares one aiosqlite connection,
    which runs statements in order, and the runner holds a session's id before
    mark_dispatched is submitted.
    """
    if callable(live_session_ids):
        try:
            live_session_ids = live_session_ids()
        except Exception:
            live_session_ids = None
    if live_session_ids is None:
        return f"EXISTS ({_RETRY_ROW.format(park=park, dispatched=_DISPATCHED_BY_TIME)})", ()
    clause = _RETRY_ROW.format(park=park, dispatched=_DISPATCHED_IN_PROCESS)
    return f"EXISTS ({clause})", (json.dumps(sorted(live_session_ids)),)


def _now() -> str:
    return datetime.now(UTC).isoformat()


async def upsert_open_park(
    db: aiosqlite.Connection,
    *,
    kind: str,
    dedup_key: str,
    payload: dict,
    origin_session_id: str | None,
    limit_kind: str,
    raw_signal: str | None,
    reset_at: str | None,
    next_attempt_at: str,
) -> str:
    """Insert a fresh park, or bump the existing OPEN park with the same
    dedup_key (idempotent concurrent parks). Returns the park id.

    Used for FRESH parks (foreground turn, first background rate-limit) that
    carry no lineage. A re-limit of an already-resumed job is resolved by id via
    ``relimit`` instead — never through this path.
    """
    park_id = f"rlp-{uuid.uuid4().hex[:12]}"
    now = _now()
    cursor = await db.execute(
        """INSERT INTO cc_rate_limit_parks
               (id, kind, dedup_key, payload_json, origin_session_id, limit_kind,
                raw_signal, reset_at, status, attempts, next_attempt_at,
                created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'parked', 0, ?, ?, ?)
           ON CONFLICT(dedup_key) WHERE status IN ('parked', 'resuming')
           DO UPDATE SET
               attempts        = attempts + 1,
               reset_at        = excluded.reset_at,
               next_attempt_at = excluded.next_attempt_at,
               raw_signal      = excluded.raw_signal,
               limit_kind      = excluded.limit_kind,
               updated_at      = excluded.updated_at
           RETURNING id""",
        (
            park_id,
            kind,
            dedup_key,
            json.dumps(payload),
            origin_session_id,
            limit_kind,
            raw_signal,
            reset_at,
            next_attempt_at,
            now,
            now,
        ),
    )
    row = await cursor.fetchone()
    await db.commit()
    return row[0] if row else park_id


async def list_due(
    db: aiosqlite.Connection,
    *,
    now: str | None = None,
    limit: int = 50,
) -> list[dict]:
    """Open parks whose next_attempt_at is due (<= now). Oldest first."""
    now = now or _now()
    cursor = await db.execute(
        """SELECT * FROM cc_rate_limit_parks
           WHERE status = 'parked'
             AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
           ORDER BY created_at
           LIMIT ?""",
        (now, limit),
    )
    rows = await cursor.fetchall()
    return [dict(r) for r in rows]


async def list_by_status(
    db: aiosqlite.Connection,
    *,
    status: str,
    limit: int = 50,
) -> list[dict]:
    """Parks in a given status. Oldest first."""
    cursor = await db.execute(
        """SELECT * FROM cc_rate_limit_parks
           WHERE status = ?
           ORDER BY created_at
           LIMIT ?""",
        (status, limit),
    )
    rows = await cursor.fetchall()
    return [dict(r) for r in rows]


async def claim(db: aiosqlite.Connection, park_id: str) -> bool:
    """Atomically claim a due park (parked→resuming). True iff this caller won."""
    now = _now()
    cursor = await db.execute(
        """UPDATE cc_rate_limit_parks
           SET status = 'resuming', claimed_at = ?, updated_at = ?
           WHERE id = ? AND status = 'parked'""",
        (now, now, park_id),
    )
    await db.commit()
    return cursor.rowcount == 1


async def mark_resumed(db: aiosqlite.Connection, park_id: str) -> bool:
    """Terminal success: resuming→resumed. Called from the retry's completion
    hook AFTER the result is delivered. True iff the row was resuming."""
    now = _now()
    cursor = await db.execute(
        """UPDATE cc_rate_limit_parks
           SET status = 'resumed', claimed_at = NULL, updated_at = ?
           WHERE id = ? AND status = 'resuming'""",
        (now, park_id),
    )
    await db.commit()
    return cursor.rowcount == 1


async def relimit(
    db: aiosqlite.Connection,
    park_id: str,
    *,
    reset_at: str | None,
    next_attempt_at: str,
    needs_user_at_attempts: int,
) -> str:
    """A resumed retry hit the limit again — update THIS row in place (attempts+1,
    fresh reset, backoff). Escalates to ``needs_user`` once attempts reaches the
    threshold. Returns the resulting status ('parked' | 'needs_user' | '' if the
    row was not resolvable). Increments regardless of the prior status so a
    re-limit is never lost, but only re-opens (→parked) from an in-flight row.
    """
    now = _now()
    cursor = await db.execute(
        """UPDATE cc_rate_limit_parks
           SET attempts        = attempts + 1,
               reset_at        = ?,
               next_attempt_at = ?,
               claimed_at      = NULL,
               status          = CASE
                   WHEN attempts + 1 >= ? THEN 'needs_user'
                   ELSE 'parked'
               END,
               updated_at      = ?
           WHERE id = ? AND status IN ('resuming', 'parked')
           RETURNING status""",
        (reset_at, next_attempt_at, needs_user_at_attempts, now, park_id),
    )
    row = await cursor.fetchone()
    await db.commit()
    return row[0] if row else ""


async def close_delivered_resuming(db: aiosqlite.Connection) -> int:
    """Close as resumed any 'resuming' park whose retry has completed.

    A retry's session is marked completed (after its result is stored) only on
    the run's normal end, which then closes the park (mark_resumed_if_lineage).
    If that close was lost (a failed write, or a restart between the two), the
    park would stay 'resuming' and the stale-claim reclaim would send the same
    work again. Runs before ``recover_stale_resuming`` on every resume tick.
    """
    now = _now()
    cursor = await db.execute(
        """UPDATE cc_rate_limit_parks
           SET status = 'resumed', claimed_at = NULL, updated_at = ?
           WHERE status = 'resuming'
             AND EXISTS (
                 SELECT 1 FROM direct_session_queue q
                 JOIN cc_sessions s ON s.id = q.session_id
                 WHERE CASE WHEN json_valid(q.payload_json)
                            THEN json_extract(q.payload_json, '$.caller_context') END
                       = 'rate_limit_resume:' || cc_rate_limit_parks.id
                   AND q.status = 'dispatched' AND s.status = 'completed')""",
        (now,),
    )
    await db.commit()
    return cursor.rowcount


async def recover_stale_resuming(
    db: aiosqlite.Connection,
    *,
    max_age_s: int = 7200,
    live_session_ids=None,
) -> int:
    """Settle parks stuck in 'resuming' longer than max_age_s (retry lost to a
    crash/restart between claim and outcome). Returns how many were settled.

    A park whose retry started and was cut off (_CUT_OFF_RETRY) goes to
    'needs_user': the retry may have acted, so the owner decides whether it runs
    again. Any other goes back to 'parked' for another try. One statement picks
    the destination, so the cut-off check and the live check see one state.

    A park whose retry is still live (see _live_retry) is never reclaimed,
    however old its claim: a retry can run up to 4 h, and reclaiming it would
    queue a second copy of the same work beside the running one. Pass the
    runner's ``live_session_ids`` (or a callable returning them) for an exact
    answer.
    """
    live_sql, live_params = _live_retry("cc_rate_limit_parks.id", live_session_ids)
    cutoff = (datetime.now(UTC) - timedelta(seconds=max_age_s)).isoformat()
    now = _now()
    # One statement chooses the destination: with two, a retry leaving the
    # runner's live set between them would skip the first and be re-parked by
    # the second.
    cursor = await db.execute(
        """UPDATE cc_rate_limit_parks
           SET status = CASE WHEN EXISTS ("""
        + _CUT_OFF_RETRY.format(park="cc_rate_limit_parks.id")
        + """) THEN 'needs_user' ELSE 'parked' END,
               claimed_at = NULL, updated_at = ?
           WHERE status = 'resuming'
             AND (claimed_at IS NULL OR claimed_at < ?)
             AND NOT """
        + live_sql,
        (now, cutoff, *live_params),
    )
    await db.commit()
    return cursor.rowcount


async def list_cut_off_needs_user(
    db: aiosqlite.Connection, *, limit: int = 50, live_session_ids=None
) -> list[dict]:
    """needs_user parks whose retry was cut off, oldest first. Each is closed
    once its alert is delivered, so older parks that ran out of attempts never
    crowd one out of an alert.

    A park whose retry is still live is not cut off: relimit sets needs_user from
    inside a retry that ran out of attempts, before its session is marked failed.
    """
    live_sql, live_params = _live_retry("cc_rate_limit_parks.id", live_session_ids)
    cursor = await db.execute(
        "SELECT * FROM cc_rate_limit_parks WHERE status = 'needs_user' AND EXISTS ("
        + _CUT_OFF_RETRY.format(park="cc_rate_limit_parks.id")
        + ") AND NOT "
        + live_sql
        + " ORDER BY created_at LIMIT ?",
        (*live_params, limit),
    )
    return [dict(r) for r in await cursor.fetchall()]


async def close_alerted_cut_off(
    db: aiosqlite.Connection, park_id: str, *, live_session_ids=None
) -> bool:
    """Close a cut-off park once its owner alert is delivered (owner ruling
    2026-12-09: alert once). It stays readable (terminal rows are pruned after
    45 days) so its request can be run again on request.

    The cut-off condition is checked again in this statement, with no live
    retry: a retry that re-limited while the alert was sent is no longer cut
    off, and its park keeps its own repeating alert."""
    live_sql, live_params = _live_retry("cc_rate_limit_parks.id", live_session_ids)
    cursor = await db.execute(
        """UPDATE cc_rate_limit_parks
           SET status = 'cancelled', updated_at = ?
           WHERE id = ? AND status = 'needs_user' AND EXISTS ("""
        + _CUT_OFF_RETRY.format(park="cc_rate_limit_parks.id")
        + ") AND NOT "
        + live_sql,
        (_now(), park_id, *live_params),
    )
    await db.commit()
    return cursor.rowcount == 1


async def was_cut_off(db: aiosqlite.Connection, park_id: str) -> bool:
    """Did a retry of *park_id* start and then die without finishing?"""
    cursor = await db.execute(
        "SELECT EXISTS (" + _CUT_OFF_RETRY.format(park="?") + ")", (park_id,)
    )
    row = await cursor.fetchone()
    return bool(row and row[0])


async def has_live_retry(db: aiosqlite.Connection, park_id: str, live_session_ids=None) -> bool:
    """Is a retry of *park_id* still waiting to run, running or delivering?"""
    live_sql, live_params = _live_retry("?", live_session_ids)
    cursor = await db.execute("SELECT " + live_sql, (park_id, *live_params))
    row = await cursor.fetchone()
    return bool(row and row[0])


async def mark_terminal(db: aiosqlite.Connection, park_id: str, status: str) -> None:
    """Force a terminal status (cancelled/expired) — e.g. a cancel-path absorb."""
    now = _now()
    await db.execute(
        """UPDATE cc_rate_limit_parks
           SET status = ?, claimed_at = NULL, updated_at = ?
           WHERE id = ?""",
        (status, now, park_id),
    )
    await db.commit()


async def mark_terminal_if_unchanged(
    db: aiosqlite.Connection,
    park_id: str,
    status: str,
    *,
    expected_status: str,
    expected_claimed_at: str | None,
    expected_updated_at: str,
) -> bool:
    """Force a terminal status ONLY if the row still holds (expected_status,
    expected_claimed_at, expected_updated_at) — the atomic guard for a
    check-then-cancel decision.

    Versions on status, claimed_at, AND updated_at. updated_at is a monotonic
    version bumped by EVERY writer (claim/mark_resumed/relimit/recover), so it
    closes the ABA hole that (status, claimed_at) alone leaves: a concurrent
    claim→relimit can return the row to the SAME (parked, NULL) the caller read
    while refreshing attempts + retry schedule — versioning on updated_at makes
    the cancel no-op against that freshly re-limited work. NULL-safe on
    claimed_at. True iff exactly this row was updated (the read was still
    current)."""
    now = _now()
    if expected_claimed_at is None:
        cursor = await db.execute(
            """UPDATE cc_rate_limit_parks
               SET status = ?, claimed_at = NULL, updated_at = ?
               WHERE id = ? AND status = ? AND claimed_at IS NULL
                 AND updated_at = ?""",
            (status, now, park_id, expected_status, expected_updated_at),
        )
    else:
        cursor = await db.execute(
            """UPDATE cc_rate_limit_parks
               SET status = ?, claimed_at = NULL, updated_at = ?
               WHERE id = ? AND status = ? AND claimed_at = ?
                 AND updated_at = ?""",
            (status, now, park_id, expected_status, expected_claimed_at, expected_updated_at),
        )
    await db.commit()
    return cursor.rowcount == 1


async def set_open_payload(db: aiosqlite.Connection, park_id: str, payload: dict) -> bool:
    """Replace an OPEN park's payload (a later attempt merged its record in).
    True iff the row was still open."""
    cursor = await db.execute(
        """UPDATE cc_rate_limit_parks
           SET payload_json = ?, updated_at = ?
           WHERE id = ? AND status IN ('parked', 'resuming')""",
        (json.dumps(payload), _now(), park_id),
    )
    await db.commit()
    return cursor.rowcount == 1


async def get_by_id(db: aiosqlite.Connection, park_id: str) -> dict | None:
    cursor = await db.execute(
        "SELECT * FROM cc_rate_limit_parks WHERE id = ?",
        (park_id,),
    )
    row = await cursor.fetchone()
    return dict(row) if row else None


async def count_open(db: aiosqlite.Connection) -> int:
    cursor = await db.execute(
        "SELECT COUNT(*) FROM cc_rate_limit_parks WHERE status IN ('parked', 'resuming')",
    )
    row = await cursor.fetchone()
    return row[0] if row else 0


async def prune_terminal(db: aiosqlite.Connection, *, older_than_days: int = 45) -> int:
    """Delete finished parks (resumed/cancelled/expired) past the retention
    window. ``needs_user`` is NEVER pruned — it awaits the user."""
    cutoff = (datetime.now(UTC) - timedelta(days=older_than_days)).isoformat()
    cursor = await db.execute(
        """DELETE FROM cc_rate_limit_parks
           WHERE status IN ('resumed', 'cancelled', 'expired')
             AND updated_at < ?""",
        (cutoff,),
    )
    await db.commit()
    return cursor.rowcount


async def has_open_for_origin(db: aiosqlite.Connection, origin_session_id: str) -> bool:
    """True iff an OPEN park (parked/resuming/needs_user) exists for this origin.

    An open park means the rate-limit machinery still owns notifying the user
    about this session's work (auto-resume delivery or a needs_user escalation),
    so the foreground-liveness reaper (D3) must not ALSO notify. Terminal parks
    (resumed/cancelled/expired) are done and do not suppress.
    """
    cursor = await db.execute(
        "SELECT 1 FROM cc_rate_limit_parks "
        "WHERE origin_session_id = ? "
        "AND status IN ('parked', 'resuming', 'needs_user') LIMIT 1",
        (origin_session_id,),
    )
    return await cursor.fetchone() is not None
