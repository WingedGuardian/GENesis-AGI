"""CRUD operations for follow_ups table — the accountability ledger."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from string import ascii_letters, digits

import aiosqlite

from genesis.observability.session_context import get_session_id

# Sentinel for ``create``'s source_session: distinguishes "caller said nothing"
# (default from the ambient session scope) from an INTENDED NULL (store
# nothing). Without it, a caller that resolved provenance and failed — e.g. the
# MCP tool refusing to store a truncated id — could not express that refusal:
# ``None`` would fall through to the ContextVar and store a substituted ambient
# id, the exact outcome the contract forbids.
_UNSET: object = object()


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


#: Separates a finding key's component from its defect words
#: (``<repo path or component>::<defect-words>``). Machine keys (inbox hashes,
#: ``codex_private:``) never contain it.
FINDING_KEY_SEP = "::"


def _new_id() -> str:
    return uuid.uuid4().hex


def _normalize_scheduled_at(iso_str: str | None) -> str | None:
    """Normalize a scheduled_at ISO timestamp to UTC for safe DB comparison."""
    if not iso_str:
        return iso_str
    dt = datetime.fromisoformat(iso_str)
    dt = dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    return dt.isoformat()


def _domain_eq(domain: str | None) -> tuple[str, list[str]]:
    """Build an exact-match domain WHERE fragment for the reader queries.

    Returns ``("", [])`` when ``domain`` is None (no-op — the caller behaves
    byte-identically to before), else ``(" AND domain = ?", [domain])``. Exact
    match only: when a domain is given, NULL-domain rows are excluded. This
    mirrors the cockpit's ``_build_filter_where`` exact-match semantics — it is
    deliberately NOT a second NULL-handling idiom (no "domain OR NULL" union).
    """
    if domain is None:
        return "", []
    return " AND domain = ?", [domain]


_INSERT_SQL = """INSERT INTO follow_ups
           (id, source, source_session, content, reason, strategy,
            scheduled_at, status, priority, pinned, kind, revisit_condition,
            domain, goal_id, dedup_key, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?)"""


def _insert_values(
    fid, source, source_session, content, reason, strategy, scheduled_at,
    priority, pinned, kind, revisit_condition, domain, goal_id, dedup_key,
) -> tuple:
    """One row assembly shared by legacy and explicitly owned creation."""
    return (
        fid, source, source_session, content, reason, strategy,
        _normalize_scheduled_at(scheduled_at), priority, int(pinned), kind,
        revisit_condition.strip() if revisit_condition and revisit_condition.strip() else None,
        domain, goal_id, dedup_key, _now_iso(),
    )


async def create(
    db: aiosqlite.Connection,
    *,
    content: str,
    source: str,
    strategy: str,
    reason: str | None = None,
    source_session: str | None | object = _UNSET,
    scheduled_at: str | None = None,
    priority: str = "medium",
    pinned: bool = False,
    kind: str = "follow_up",
    revisit_condition: str | None = None,
    domain: str | None = None,
    goal_id: str | None = None,
    dedup_key: str | None = None,
    id: str | None = None,
) -> str:
    """Create a follow-up and return its ID.

    source_session: which session this work originated from — the CC TRANSCRIPT
    session id, the namespace every live producer writes and every consumer
    joins on (repo_pulse reads it as ``item_session_id``; charter/dashboard key
    on transcript ids). Three-valued:
      - a string: stored (empty normalizes to NULL — a degraded CC result can
        carry ``session_id=""``, and "" is invisible to IS NULL consumers);
      - None: an INTENDED NULL — the caller resolved provenance and refused to
        substitute (e.g. an unresolvable prefix). Stored as NULL, never
        defaulted away;
      - omitted: defaults from the runtime session ContextVar
        (``observability.session_context``). FORWARD-PROVISION, honestly: at
        this writing NO ``create`` caller runs inside a scoped task tree, so
        the branch has no live producer — and any future producer MUST set the
        ContextVar to the CC transcript id, NOT ``cc_sessions.id`` (today's
        setters store the internal row id, an indistinguishable-but-wrong
        namespace for this column).

    THIS FUNCTION DOES NOT VALIDATE THE ID'S SHAPE, BY CHOICE. The shape check
    (``session_charters.is_full_session_id``) lives at the MCP tool boundary,
    because that is the only place the value is TYPED by a model rather than
    passed through from a store that already holds a full id — the inbox
    evaluator, the task executor and the ledger escalator each forward an id
    they read, and re-validating a value we ourselves stored would buy nothing.
    The column is therefore NOT guaranteed canonical: it already carries four
    16-hex ``ego_cycle`` rows (2026-05) that match no session in any store,
    written before any of this existed. A new DIRECT caller that accepts a
    model- or user-supplied id must apply the predicate itself.
    NOTHING guesses: a wrong id is worse than none — measured 513/513 NULL
    before this existed, while repo_pulse_worker read the column on every row
    it ever annotated.

    kind:     'follow_up' (intended for action) or 'tabled' (tracked, not for action).
    domain:   'internal' | 'user_world' | None (None = not yet classified).
    goal_id:  optional link to a unified goal (user_goals.id) for future promotion.
    dedup_key: optional idempotency key. Callers that may re-run (e.g. inbox
              re-evaluation) pass a stable hash so the same recommendation does
              not create duplicate rows; a partial unique index backstops races.
    """
    if source_session is _UNSET:
        source_session = get_session_id()
    # One chokepoint, every caller: "" is not provenance. A degraded CC result
    # constructs CCOutput with session_id="" on three invoker paths, and a
    # per-site `or None` convention would have to be REMEMBERED at each of the
    # six call sites (one already forgot).
    source_session = source_session or None
    fid = id or _new_id()
    await db.execute(_INSERT_SQL, _insert_values(
        fid, source, source_session, content, reason, strategy, scheduled_at,
        priority, pinned, kind, revisit_condition, domain, goal_id, dedup_key,
    ))
    await db.commit()
    return fid


async def exists_by_dedup_key(
    db: aiosqlite.Connection,
    dedup_key: str,
) -> bool:
    """Return True if any follow-up already exists with *dedup_key*.

    Dedup spans all statuses so a re-evaluation never recreates a follow-up the
    user already completed/dismissed. NULL/empty keys never match.
    """
    if not dedup_key:
        return False
    cursor = await db.execute(
        "SELECT 1 FROM follow_ups WHERE dedup_key = ? LIMIT 1",
        (dedup_key,),
    )
    return await cursor.fetchone() is not None


async def find_by_dedup_key(
    db: aiosqlite.Connection,
    dedup_key: str,
) -> dict | None:
    """The follow-up holding *dedup_key*, in any status, or None.

    Returns ``id``, ``status``, ``kind`` and ``escalated_to`` (where a tabled
    finding promoted to an issue records the issue's URL). NULL/empty keys
    never match. The partial unique index keeps it to one row.
    """
    if not dedup_key:
        return None
    cursor = await db.execute(
        "SELECT id, status, kind, escalated_to FROM follow_ups WHERE dedup_key = ? LIMIT 1",
        (dedup_key,),
    )
    row = await cursor.fetchone()
    if row is None:
        return None
    return {"id": row[0], "status": row[1], "kind": row[2], "escalated_to": row[3]}


async def get_by_id(db: aiosqlite.Connection, id: str) -> dict | None:
    cursor = await db.execute("SELECT * FROM follow_ups WHERE id = ?", (id,))
    row = await cursor.fetchone()
    return dict(row) if row else None


async def resolve_id(db: aiosqlite.Connection, id_or_prefix: str) -> tuple[list[str], str]:
    """Resolve a full id OR a short hex prefix to the follow_up row(s).

    Thin wrapper over the shared resolver so ``follow_up_update`` accepts the
    same short handles the proactive hook / memory_expand hand out. Returns
    ``(matches, outcome)`` — see ``crud/_id_resolve``. follow_up ids are
    ``uuid4().hex`` (32-char, no dashes).
    """
    from genesis.db.crud._id_resolve import resolve_unique_prefix

    return await resolve_unique_prefix(
        db, table="follow_ups", id_column="id", raw_id=id_or_prefix, full_len=32
    )


async def get_pending(
    db: aiosqlite.Connection,
    *,
    source: str | None = None,
    strategy: str | None = None,
    include_tabled: bool = False,
    domain: str | None = None,
) -> list[dict]:
    """Get pending follow-ups, optionally filtered by source/strategy/domain.

    Tabled follow-ups (kind='tabled') are excluded unless include_tabled=True —
    tabled items are tracked but never dispatched or surfaced as action.
    domain (exact match) scopes to that domain only; None = all domains (no-op).
    """
    query = "SELECT * FROM follow_ups WHERE status = 'pending'"
    params: list[str] = []
    if not include_tabled:
        query += " AND kind = 'follow_up'"
    if source is not None:
        query += " AND source = ?"
        params.append(source)
    if strategy is not None:
        query += " AND strategy = ?"
        params.append(strategy)
    dom_clause, dom_params = _domain_eq(domain)
    query += dom_clause
    params.extend(dom_params)
    query += " ORDER BY created_at ASC"
    cursor = await db.execute(query, params)
    return [dict(row) for row in await cursor.fetchall()]


async def get_by_status(
    db: aiosqlite.Connection,
    status: str,
    *,
    domain: str | None = None,
    include_tabled: bool = True,
) -> list[dict]:
    """Get follow-ups by status. domain (exact match) scopes to that domain
    only; None = all domains (no-op, identical to the prior behaviour).

    include_tabled defaults True (existing callers see every kind); pass False
    to restrict to the actionable ``follow_up`` lane."""
    dom_clause, dom_params = _domain_eq(domain)
    kind_and = "" if include_tabled else "AND kind = 'follow_up' "
    cursor = await db.execute(
        f"SELECT * FROM follow_ups WHERE status = ?{dom_clause} {kind_and}ORDER BY created_at ASC",
        (status, *dom_params),
    )
    return [dict(row) for row in await cursor.fetchall()]


async def get_open_followups(db: aiosqlite.Connection) -> list[dict]:
    """Hot follow_up rows still open (pending or in_progress), oldest first.

    ONE statement, so it is a single consistent snapshot: a concurrent writer
    moving a row in_progress<->pending can never make it fall between two
    queries (the repo-pulse reconciler's loader must not silently drop such a
    row and then advance its PR cursor past it). Cold ``tabled``/``idea`` rows
    are excluded (kind='follow_up')."""
    cursor = await db.execute(
        "SELECT * FROM follow_ups WHERE kind = 'follow_up' "
        "AND status IN ('pending', 'in_progress') ORDER BY created_at ASC"
    )
    return [dict(row) for row in await cursor.fetchall()]


async def get_actionable(
    db: aiosqlite.Connection,
    *,
    limit: int = 50,
    include_tabled: bool = False,
    domain: str | None = None,
) -> list[dict]:
    """Get follow-ups needing attention: pending, failed, blocked.

    Tabled follow-ups are excluded unless include_tabled=True. Capped at `limit`
    to prevent unbounded growth from flooding contexts. domain (exact match)
    scopes to that domain only — applied in SQL BEFORE the LIMIT, so the cap
    samples within the scoped domain (None = all domains, identical to before).
    """
    kind_clause = "" if include_tabled else "AND kind = 'follow_up' "
    dom_clause, dom_params = _domain_eq(domain)
    cursor = await db.execute(
        "SELECT * FROM follow_ups WHERE status IN ('pending', 'failed', 'blocked') "
        f"{kind_clause}{dom_clause} "
        "ORDER BY CASE priority "
        "  WHEN 'critical' THEN 0 WHEN 'high' THEN 1 "
        "  WHEN 'medium' THEN 2 ELSE 3 END, created_at ASC "
        "LIMIT ?",
        (*dom_params, limit),
    )
    return [dict(row) for row in await cursor.fetchall()]


async def get_scheduled_due(
    db: aiosqlite.Connection,
    *,
    include_tabled: bool = False,
) -> list[dict]:
    """Get scheduled follow-ups whose time has arrived.

    Tabled follow-ups are excluded unless include_tabled=True.
    """
    kind_clause = "" if include_tabled else "AND kind = 'follow_up' "
    cursor = await db.execute(
        "SELECT * FROM follow_ups "
        "WHERE strategy = 'scheduled_task' AND status = 'pending' "
        f"{kind_clause}"
        "AND scheduled_at IS NOT NULL "
        "AND datetime(scheduled_at) <= datetime('now') "
        "ORDER BY scheduled_at ASC",
    )
    return [dict(row) for row in await cursor.fetchall()]


async def get_orphaned_scheduled(db: aiosqlite.Connection) -> list[dict]:
    """Hot-lane rows stuck in status='scheduled' with NO linked_task_id.

    status='scheduled' is only legitimate when set by ``link_task`` atomically
    with a ``linked_task_id`` (so ``get_linked_active`` surfaces it). A scheduled
    row missing the link is INVISIBLE to every surface — not in ``get_actionable``
    (excludes 'scheduled'), not in ``get_scheduled_due`` (needs status='pending' +
    scheduled_at), not in ``get_linked_active`` (needs linked_task_id). This is the
    black hole the follow_up_update H2 gate now prevents; this reader catches any
    that pre-date the gate or were written programmatically. Hot lane only.
    """
    cursor = await db.execute(
        "SELECT * FROM follow_ups "
        "WHERE status = 'scheduled' AND linked_task_id IS NULL AND kind = 'follow_up' "
        "ORDER BY created_at ASC",
    )
    return [dict(row) for row in await cursor.fetchall()]


async def get_past_due_scheduled(db: aiosqlite.Connection, *, grace_hours: int) -> list[dict]:
    """Hot-lane scheduled_task rows the dispatcher never actuated, >grace_hours past due.

    The dispatcher consumes EXACTLY ``get_scheduled_due``'s set — strategy=
    'scheduled_task' AND status='pending' AND scheduled_at<=now — and on dispatch
    the row moves to in_progress then to status='scheduled' with a linked_task_id
    (tracked thereafter by ``get_linked_active``). So the ONLY state that means
    "never actuated" is a row STILL in status='pending' with no linked_task_id whose
    scheduled_at is now >grace_hours old. Narrowing to that avoids false-positiving on
    healthy dispatched rows simply waiting on idle-gated surplus compute (they are
    status='scheduled'+linked with a frozen scheduled_at) and avoids double-counting
    genuine orphans (status='scheduled', caught by get_orphaned_scheduled). Reuses the
    ``datetime(scheduled_at) <= datetime('now', '-N hours')`` shape. Hot lane only.
    """
    cursor = await db.execute(
        "SELECT * FROM follow_ups "
        "WHERE strategy = 'scheduled_task' AND status = 'pending' AND linked_task_id IS NULL "
        "AND kind = 'follow_up' AND scheduled_at IS NOT NULL "
        "AND datetime(scheduled_at) <= datetime('now', ?) "
        "ORDER BY scheduled_at ASC",
        (f"-{int(grace_hours)} hours",),
    )
    return [dict(row) for row in await cursor.fetchall()]


async def get_linked_active(
    db: aiosqlite.Connection,
    *,
    include_tabled: bool = False,
) -> list[dict]:
    """Get follow-ups linked to surplus tasks that are in flight.

    Tabled follow-ups are excluded unless include_tabled=True.
    """
    kind_clause = "" if include_tabled else "AND kind = 'follow_up' "
    cursor = await db.execute(
        "SELECT * FROM follow_ups "
        "WHERE linked_task_id IS NOT NULL "
        "AND status IN ('scheduled', 'in_progress') "
        f"{kind_clause}"
        "ORDER BY created_at ASC",
    )
    return [dict(row) for row in await cursor.fetchall()]


# Append a note to any existing resolution_notes, separated by a blank line.
# The same expression absorb_followup / retire_by_dedup_keys use; on a row with
# no notes yet it is just the new note.
_APPEND_RESOLUTION_NOTES = (
    "resolution_notes = TRIM("
    "COALESCE(resolution_notes || char(10) || char(10), '') || ?)"
)


async def update_status(
    db: aiosqlite.Connection,
    id: str,
    status: str,
    *,
    resolution_notes: str | None = None,
    blocked_reason: str | None = None,
    verified_at: str | None = None,
    verification_notes: str | None = None,
    append_notes: bool = False,
) -> bool:
    """Update follow-up status. Sets completed_at on terminal states.

    ``append_notes=True`` appends ``resolution_notes`` to the existing notes
    instead of replacing them (the MCP follow_up_update contract).
    """
    parts = ["status = ?"]
    params: list[str | None] = [status]
    if status in ("completed", "failed"):
        # Stamp completed_at fresh only on a genuine transition INTO a terminal
        # state; preserve it on an idempotent re-write (same status back — e.g.
        # a notes-only update) so a mechanical re-write never resets the
        # reaper/GC windows keyed off completed_at. SQLite evaluates SET RHS
        # against the pre-update row, so `status` in the CASE is the OLD status.
        parts.append("completed_at = CASE WHEN status = ? THEN completed_at ELSE ? END")
        params.append(status)
        params.append(_now_iso())
    else:
        # Non-terminal status: clear any completed_at left orphaned by a prior
        # terminal→non-terminal transition (a row wrongly flipped to completed,
        # then corrected back). completed_at means "reached terminal"; a
        # non-terminal row must not carry one, or GC/report windows keyed off it
        # mis-key the row (follow-up d67c83c7). No-op when already NULL.
        parts.append("completed_at = NULL")
    if resolution_notes is not None:
        parts.append(_APPEND_RESOLUTION_NOTES if append_notes else "resolution_notes = ?")
        params.append(resolution_notes)
    if blocked_reason is not None:
        parts.append("blocked_reason = ?")
        params.append(blocked_reason)
    if verified_at is not None:
        parts.append("verified_at = ?")
        params.append(verified_at)
    if verification_notes is not None:
        parts.append("verification_notes = ?")
        params.append(verification_notes)
    params.append(id)
    cursor = await db.execute(
        f"UPDATE follow_ups SET {', '.join(parts)} WHERE id = ?",
        params,
    )
    await db.commit()
    return cursor.rowcount > 0


async def update_notes(
    db: aiosqlite.Connection,
    id: str,
    *,
    resolution_notes: str | None = None,
    blocked_reason: str | None = None,
    append_notes: bool = False,
) -> bool:
    """Write resolution_notes / blocked_reason WITHOUT touching status.

    ``append_notes=True`` appends ``resolution_notes`` to the existing notes
    instead of replacing them (the MCP follow_up_update contract).

    A notes-only update must never re-write ``status``. The MCP follow_up_update
    previously re-applied the status it had read moments earlier; against
    Genesis's own live background writers (ego resolve_follow_ups, concurrent
    sessions) racing the same row, that silently reverts a status change made in
    between — a lost update (follow-up d67c83c7). This writes only the columns
    actually provided, leaving status (and completed_at) untouched.
    """
    parts: list[str] = []
    params: list[str | None] = []
    if resolution_notes is not None:
        parts.append(_APPEND_RESOLUTION_NOTES if append_notes else "resolution_notes = ?")
        params.append(resolution_notes)
    if blocked_reason is not None:
        parts.append("blocked_reason = ?")
        params.append(blocked_reason)
    if not parts:
        return False
    params.append(id)
    cursor = await db.execute(
        f"UPDATE follow_ups SET {', '.join(parts)} WHERE id = ?",
        params,
    )
    await db.commit()
    return cursor.rowcount > 0


async def absorb_followup(
    db: aiosqlite.Connection,
    id: str,
    *,
    evidence: str,
    require_unpinned: bool = False,
    commit: bool = True,
) -> bool:
    """Mark a still-open HOT follow_up 'completed' with PR evidence (repo-pulse absorb).

    Conditional by design — only a row still in ``('pending','in_progress')``
    transitions. The detached repo-pulse worker races ego/foreground writers, so
    an unconditional ``update_status`` would clobber a concurrent transition (e.g.
    a user just set it 'blocked'); the WHERE guard makes the absorb
    lost-update-safe and replay-idempotent (a re-covered enumeration window
    matches nothing on the second run).

    Lane invariants are enforced ATOMICALLY here, not from the caller's stale
    load-time snapshot (a concurrent pin or ``kind``→``tabled`` between load and
    this UPDATE could otherwise slip past them): ``kind='follow_up'`` is ALWAYS
    required, so the cold ``tabled``/``idea`` lanes are never absorbed by either
    caller. ``require_unpinned=True`` (the worker's auto-absorb) additionally
    refuses pinned rows atomically — honouring "automation never auto-resolves a
    pinned row"; the dashboard confirm passes ``False`` because a human
    explicitly confirming a pinned proposal is an intended override. ``evidence``
    is APPENDED to any existing ``resolution_notes`` (prior context is never
    lost). Returns True iff a row changed.
    """
    where = "id = ? AND kind = 'follow_up' AND status IN ('pending', 'in_progress')"
    if require_unpinned:
        where += " AND pinned = 0"
    cursor = await db.execute(
        "UPDATE follow_ups SET status = 'completed', completed_at = ?, "
        "resolution_notes = TRIM("
        "COALESCE(resolution_notes || char(10) || char(10), '') || ?"
        f") WHERE {where}",  # noqa: S608 — where is composed of string literals only
        (_now_iso(), evidence, id),
    )
    # commit=False lets a caller stage this completion and commit it in the SAME
    # transaction as a related write (the worker commits the absorb + its audit
    # annotation together via repo_pulse.insert_annotation).
    if commit:
        await db.commit()
    return cursor.rowcount > 0


async def retire_by_dedup_keys(
    db: aiosqlite.Connection,
    dedup_keys: list[str],
    *,
    note: str,
) -> int:
    """Mark still-PENDING rows carrying one of *dedup_keys* 'completed', appending *note*.

    For a producer whose own record has been superseded by a different owner:
    the inbox's lane-off BUILD fallback, once the live build lane has taken the
    item over (its greenlight card or calibration row now records the decision).
    The row is RETIRED, never deleted: it keeps its history, and its dedup_key
    keeps blocking a re-creation (pinned rows are exempt from
    ``purge_completed``, so for those that is permanent).

    PINNED ROWS — a deliberate, narrow exception to "only the user closes a
    pinned follow-up" (migration 0008). The rows this retires are pinned
    because they STAND IN for the lane's greenlight card while the lane is off;
    when the lane takes the item, the card replaces the row as the user's
    decision point, so nothing the user owns is decided on their behalf. The
    exception is scoped by the caller's dedup keys, never by pinned state.

    Only ``pending`` rows transition — the untouched state the producer created.
    A row the user or a worker has moved (``blocked``/``failed``, taken up as
    ``in_progress``/``scheduled``, or closed) is a human-or-worker decision and
    is left alone, as ``absorb_followup`` does for a row "a user just set
    blocked". Both lanes (``follow_up`` and ``tabled``) are covered — the key
    identifies the record, the lane does not. A single conditional UPDATE, so
    no check-then-act window. Returns the number of rows retired.
    """
    keys = [k for k in dedup_keys if k]
    if not keys:
        return 0
    placeholders = ", ".join("?" for _ in keys)
    cursor = await db.execute(
        "UPDATE follow_ups SET status = 'completed', completed_at = ?, "
        "resolution_notes = TRIM("
        "COALESCE(resolution_notes || char(10) || char(10), '') || ?"
        f") WHERE dedup_key IN ({placeholders}) "  # noqa: S608 — placeholders only
        "AND status = 'pending'",
        (_now_iso(), note, *keys),
    )
    await db.commit()
    return cursor.rowcount


async def link_task(
    db: aiosqlite.Connection,
    id: str,
    surplus_task_id: str,
) -> bool:
    """Link a follow-up to a surplus task and mark as scheduled."""
    cursor = await db.execute(
        "UPDATE follow_ups SET linked_task_id = ?, status = 'scheduled' WHERE id = ?",
        (surplus_task_id, id),
    )
    await db.commit()
    return cursor.rowcount > 0


async def escalate(
    db: aiosqlite.Connection,
    id: str,
    target: str,
) -> bool:
    """Mark follow-up as escalated to ego or promoted to task."""
    cursor = await db.execute(
        "UPDATE follow_ups SET escalated_to = ? WHERE id = ?",
        (target, id),
    )
    await db.commit()
    return cursor.rowcount > 0


async def set_pinned(
    db: aiosqlite.Connection,
    id: str,
    pinned: bool,
) -> bool:
    """Pin or unpin a follow-up."""
    cursor = await db.execute(
        "UPDATE follow_ups SET pinned = ? WHERE id = ?",
        (int(pinned), id),
    )
    await db.commit()
    return cursor.rowcount > 0


async def get_summary_counts(
    db: aiosqlite.Connection,
    *,
    include_tabled: bool = True,
    kind: str | None = None,
) -> dict[str, int]:
    """Get counts by status for dashboard badges.

    include_tabled defaults True (existing callers unchanged); pass False to
    count only the actionable ``follow_up`` lane. When ``kind`` is set, count
    ONLY that specific kind (overrides include_tabled) — so a lane like
    ``'tabled'`` or ``'idea'`` is counted directly rather than by subtraction,
    which would conflate the non-follow_up kinds once a third kind exists."""
    if kind is not None:
        kind_where = "WHERE kind = ? "
        params: tuple = (kind,)
    else:
        kind_where = "" if include_tabled else "WHERE kind = 'follow_up' "
        params = ()
    cursor = await db.execute(
        f"SELECT status, COUNT(*) FROM follow_ups {kind_where}GROUP BY status",
        params,
    )
    return {row[0]: row[1] for row in await cursor.fetchall()}


LANE_ACTIONABLE = "actionable"
LANE_DEFERRED = "deferred"


async def get_lane_counts(db: aiosqlite.Connection) -> dict[str, dict[str, int]]:
    """Per-status counts for BOTH lanes of this store, from ONE statement.

    Everything a caller needs to describe this store comes back together, and
    that is the point rather than a convenience. A board assembled from several
    reads of one population can publish figures that were never simultaneously
    true: the connection is shared and releases its lock per database method,
    so a row deleted or reclassified between two SELECTs yields arithmetic true
    at no instant — ``unresolved > total``, or a negative remainder. A single
    aggregate cannot disagree with itself.

    Returns ``{lane: {status: count}}`` for exactly two lanes:
    :data:`LANE_ACTIONABLE` (``kind = 'follow_up'`` — where work is dispatched
    from) and :data:`LANE_DEFERRED` (every other kind). Both lanes are always
    present, empty when they have no rows, so a caller never distinguishes
    "no rows" from "key absent".

    TWO LANES, EACH WITH ITS OWN STATUS MAP, and that shape is the fix rather
    than an elaboration. An earlier version returned ONE status map with the
    deferred rows folded in under a sentinel key: every caller then had to
    strip that key before summing, the two lanes shared a single denominator
    the second one did not belong to, and a deferred row in a terminal status
    was silently counted as outstanding. Separate maps make the denominator of
    each lane derivable from the lane itself, which is the property the surface
    reading these numbers actually needs.

    The deferred lane is a COMPLEMENT (``ELSE``) rather than an enumeration of
    ``tabled``/``idea``: a kind added later lands in it automatically, where a
    named list would drop those rows from both lanes — the exact under-count
    this function exists to prevent. ``kind`` is NOT NULL with a CHECK
    constraint (``db/schema/_tables.py``), so every row falls in exactly one
    lane and none escapes both.

    ``GROUP BY 1, 2`` uses ordinals deliberately. Grouping by an alias binds to
    a real COLUMN of that name if one ever exists, which would collapse both
    lanes into one group silently — verified on SQLite 3.45.1. Ordinals cannot
    be shadowed.
    """
    cursor = await db.execute(
        "SELECT CASE WHEN kind = 'follow_up' THEN ? ELSE ? END AS lane, "
        "status, COUNT(*) FROM follow_ups GROUP BY 1, 2",
        (LANE_ACTIONABLE, LANE_DEFERRED),
    )
    lanes: dict[str, dict[str, int]] = {LANE_ACTIONABLE: {}, LANE_DEFERRED: {}}
    for lane, status, count in await cursor.fetchall():
        lanes[lane][status] = count
    return lanes


async def get_recent(
    db: aiosqlite.Connection,
    *,
    limit: int = 20,
    exclude_source: str | None = None,
    source_mode: str = "all",
    include_tabled: bool = True,
) -> list[dict]:
    """Get recent follow-ups for dashboard display.

    Parameters
    ----------
    exclude_source:
        If set, exclude rows where ``source LIKE %{exclude_source}%``.
        Use ``"ego"`` to hide ego-generated follow-ups from the user view.
    source_mode:
        Filter by source category:
        - ``"all"`` — no filter (default)
        - ``"mine"`` — attended foreground_session or codex_interactive sources
        - ``"system"`` — other non-NULL sources
        Takes precedence over ``exclude_source`` when not ``"all"``.
    include_tabled:
        Defaults True (existing callers unchanged); pass False to restrict to
        the actionable ``follow_up`` lane.
    """
    kind_and = "" if include_tabled else "AND kind = 'follow_up' "
    if source_mode == "mine":
        cursor = await db.execute(
            "SELECT * FROM follow_ups "
            f"WHERE source IN ('foreground_session', 'codex_interactive') {kind_and}"
            "ORDER BY created_at DESC LIMIT ?",
            (limit,),
        )
    elif source_mode == "system":
        cursor = await db.execute(
            "SELECT * FROM follow_ups "
            f"WHERE source NOT IN ('foreground_session', 'codex_interactive') {kind_and}"
            "ORDER BY created_at DESC LIMIT ?",
            (limit,),
        )
    elif exclude_source:
        cursor = await db.execute(
            "SELECT * FROM follow_ups "
            f"WHERE source NOT LIKE ? {kind_and}"
            "ORDER BY created_at DESC LIMIT ?",
            (f"%{exclude_source}%", limit),
        )
    else:
        where_kind = "" if include_tabled else "WHERE kind = 'follow_up' "
        cursor = await db.execute(
            f"SELECT * FROM follow_ups {where_kind}ORDER BY created_at DESC LIMIT ?",
            (limit,),
        )
    return [dict(row) for row in await cursor.fetchall()]


async def get_by_source(
    db: aiosqlite.Connection,
    source: str,
    *,
    status: str | None = None,
    days: int | None = None,
    limit: int = 50,
    include_tabled: bool = False,
) -> list[dict]:
    """Get follow-ups by source, optionally filtered by status and recency.

    Tabled follow-ups are excluded unless include_tabled=True.
    """
    query = "SELECT * FROM follow_ups WHERE source = ?"
    params: list[str | int] = [source]
    if not include_tabled:
        query += " AND kind = 'follow_up'"
    if status:
        query += " AND status = ?"
        params.append(status)
    if days:
        query += " AND created_at >= datetime('now', ? || ' days')"
        params.append(f"-{days}")
    query += " ORDER BY created_at DESC LIMIT ?"
    params.append(limit)
    cursor = await db.execute(query, params)
    return [dict(row) for row in await cursor.fetchall()]


async def get_recently_resolved(
    db: aiosqlite.Connection,
    *,
    source: str | None = None,
    days: int = 7,
    limit: int = 20,
    include_tabled: bool = False,
) -> list[dict]:
    """Get recently completed follow-ups, optionally filtered by source.

    Tabled follow-ups are excluded unless include_tabled=True. A decayed inbox
    attention marker is flipped to ``completed`` by the decay sweep, so without
    this filter it would surface here as if the ego had actively resolved it —
    misreporting a mechanical TTL as work done (e.g. in the morning report /
    inbox digest). The two callers both want the exclusion.
    """
    days = max(1, days)
    query = "SELECT * FROM follow_ups WHERE status = 'completed'"
    params: list[str | int] = []
    if not include_tabled:
        query += " AND kind = 'follow_up'"
    if source:
        query += " AND source = ?"
        params.append(source)
    query += " AND completed_at >= datetime('now', ? || ' days')"
    params.append(f"-{days}")
    query += " ORDER BY completed_at DESC LIMIT ?"
    params.append(limit)
    cursor = await db.execute(query, params)
    return [dict(row) for row in await cursor.fetchall()]


async def purge_completed(
    db: aiosqlite.Connection,
    *,
    max_age_days: int = 30,
) -> int:
    """Delete completed/failed follow-ups older than *max_age_days*.

    Pinned follow-ups are always preserved regardless of age, and so is a
    tabled finding keyed ``<component>::<defect>`` (``FINDING_KEY_SEP``): its
    key is what stops the same finding being tabled again, and it holds the
    issue link once the finding is filed, so it must outlive the purge.
    Returns the number of records deleted.
    """
    cutoff = (datetime.now(UTC) - timedelta(days=max_age_days)).isoformat()
    cursor = await db.execute(
        "DELETE FROM follow_ups "
        "WHERE status IN ('completed', 'failed') "
        "AND pinned = 0 "
        "AND NOT (kind = 'tabled' AND dedup_key IS NOT NULL AND instr(dedup_key, ?) > 0) "
        "AND completed_at IS NOT NULL AND completed_at < ?",
        (FINDING_KEY_SEP, cutoff),
    )
    await db.commit()
    return cursor.rowcount


async def _decay_stale(
    db: aiosqlite.Connection,
    *,
    source: str,
    kind: str,
    older_than_days: int,
) -> int:
    """Soft-decay stale NON-TERMINAL follow_ups of a ``(source, kind)`` lane.

    A status flip (not a DELETE): every non-terminal row (``pending`` and —
    defensively — ``blocked``/``in_progress``/``scheduled``) older than
    *older_than_days* is flipped to ``completed`` with a decay note, so the
    retention sweep (``purge_completed``) can later hard-delete it. Terminal
    ``completed``/``failed`` rows already carry a ``completed_at`` and are the
    purge sweep's job — excluding them keeps the two sweeps' responsibilities
    disjoint (without this breadth a ``blocked`` marker would be immortal, skipped
    by both). Shared by the inbox-marker and idea-lane decays.
    """
    older_than_days = max(1, older_than_days)
    cutoff = (datetime.now(UTC) - timedelta(days=older_than_days)).isoformat()
    cursor = await db.execute(
        "UPDATE follow_ups "
        "SET status = 'completed', completed_at = ?, resolution_notes = ? "
        "WHERE source = ? "
        "AND kind = ? "
        "AND status NOT IN ('completed', 'failed') "
        "AND created_at < ?",
        (
            _now_iso(),
            f"decayed: not promoted within {older_than_days}d",
            source,
            kind,
            cutoff,
        ),
    )
    await db.commit()
    return cursor.rowcount


async def decay_stale_inbox_markers(
    db: aiosqlite.Connection,
    *,
    older_than_days: int = 60,
) -> int:
    """Soft-decay stale inbox attention markers (the WATCH/BOOKMARK tabled lane).

    Inbox evaluation routes WATCH/BOOKMARK recommendations into the ``tabled``
    lane as attention markers — tracked, never dispatched, and never resolved by
    ego judgment (the ego has no authority to discard a user-curated marker). A
    marker that is never promoted eventually goes stale; this sweep ages such
    markers out by marking them ``completed`` with a decay note after
    *older_than_days*. Non-inbox / non-tabled follow-ups are left untouched.

    Returns the number of markers decayed.
    """
    return await _decay_stale(
        db, source="inbox_evaluation", kind="tabled", older_than_days=older_than_days
    )


async def decay_stale_ideas(
    db: aiosqlite.Connection,
    *,
    older_than_days: int = 45,
) -> int:
    """Soft-decay un-triaged staged-ideation ideas (``source='surplus_ideation'``,
    ``kind='idea'``) never converted to an actionable follow-up or dismissed — so
    the review lane doesn't grow unbounded. Same soft-flip → ``purge_completed``
    reap lifecycle as the inbox marker decay.

    Returns the number of ideas decayed.
    """
    return await _decay_stale(
        db, source="surplus_ideation", kind="idea", older_than_days=older_than_days
    )


async def get_recently_completed(
    db: aiosqlite.Connection,
    *,
    hours: int = 24,
    limit: int = 5,
    domain: str | None = None,
    include_tabled: bool = False,
) -> list[dict]:
    """Get follow-ups completed within the given time window.

    domain (exact match) scopes to that domain only and is applied in SQL
    BEFORE the LIMIT (so the cap samples within the scoped domain — a Python
    post-filter would be wrong here). None = all domains (no-op).

    Tabled follow-ups are excluded unless include_tabled=True. A decayed inbox
    attention marker is flipped to ``completed`` by the decay sweep, so without
    this filter it would appear in the morning report's "Completed (24h)"
    section as if the ego actively resolved it. The one caller wants exclusion.
    """
    dom_clause, dom_params = _domain_eq(domain)
    kind_and = "" if include_tabled else "AND kind = 'follow_up' "
    cursor = await db.execute(
        "SELECT content, resolution_notes, source FROM follow_ups "
        "WHERE status = 'completed' "
        f"{kind_and}"
        f"AND completed_at >= datetime('now', ? || ' hours'){dom_clause} "
        "ORDER BY completed_at DESC LIMIT ?",
        (f"-{hours}", *dom_params, limit),
    )
    return [dict(row) for row in await cursor.fetchall()]


# ---------------------------------------------------------------------------
# Cockpit support — mutations + paginated/filtered query (consumed by the
# dashboard Follow-ups tab). Pure data layer; kept here alongside the table.
# ---------------------------------------------------------------------------

_VALID_KIND = {"follow_up", "tabled", "idea"}
_VALID_DOMAIN = {"internal", "user_world"}
_VALID_PRIORITY = {"low", "medium", "high", "critical"}
_VALID_STATUS = {
    "pending",
    "scheduled",
    "in_progress",
    "completed",
    "failed",
    "blocked",
}

# Work-state → lane derivation. The MCP follow_up_create/update handlers take a
# `work_state` (the item's actual state) and DERIVE `kind`, so priority can't leak
# into the hot(follow_up)/cold(tabled) lane choice. `blocked_on_trigger` additionally
# requires a `revisit_condition` (the trigger being waited on). See CC memory
# followup_kind_conflation. Enforced at the MCP handler (judgment callers); rule-based
# programmatic callers (e.g. inbox WATCH/BOOKMARK markers) set `kind` directly.
WORK_STATE_TO_KIND = {
    "ready": "follow_up",
    "blocked_on_trigger": "follow_up",
    "deferred_cold": "tabled",
}
VALID_WORK_STATE = frozenset(WORK_STATE_TO_KIND)

_PRIVATE_STATUSES = frozenset({"pending", "in_progress", "blocked", "completed", "failed"})
PRIVATE_FOLLOW_UP_SQL = """
strategy = 'user_input_needed' AND scheduled_at IS NULL AND linked_task_id IS NULL
AND status IN ('pending', 'in_progress', 'blocked', 'completed', 'failed')
AND kind IN ('follow_up', 'tabled')
AND NOT EXISTS (
    SELECT 1 FROM board_links b
    WHERE b.source_kind = 'follow_up' AND b.source_id = follow_ups.id
)
AND NOT EXISTS (
    SELECT 1 FROM pending_issue_posts p WHERE p.status IN ('held', 'posted')
    AND ((p.source = 'board' AND p.source_ref = 'follow_up:' || follow_ups.id)
         OR (p.source != 'board' AND p.source_ref = follow_ups.id))
)
"""


def _private_text(value: str | None, *, limit: int = 4000, required: bool = False) -> None:
    if value is None and not required:
        return
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        raise ValueError("Private follow-up text is missing, invalid or over its limit")


async def create_private(
    db, *, request_key: str, content: str, reason: str, work_state: str, priority: str = "medium",
    domain: str | None = None, revisit_condition: str | None = None,
) -> str:
    """Create or replay a private request while its dedup row is retained.

    A replay never updates an existing row. Changed or ineligible requests
    refuse; cancellation after commit may persist, so retry the same key.
    No session, schedule, task, goal or pin authority.
    """
    if not isinstance(request_key, str) or not 1 <= len(request_key) <= 128 or any(
        char not in ascii_letters + digits + "_-"
        for char in request_key
    ):
        raise ValueError("Invalid private follow-up request key")
    _private_text(content, required=True)
    _private_text(reason, required=True)
    _private_text(revisit_condition)
    if work_state not in VALID_WORK_STATE or priority not in _VALID_PRIORITY:
        raise ValueError("Invalid private follow-up state or priority")
    if domain not in (None, "internal", "user_world"):
        raise ValueError("Invalid private follow-up domain")
    if work_state == "blocked_on_trigger" and not (revisit_condition or "").strip():
        raise ValueError("A blocked private follow-up needs a revisit condition")
    fid = _new_id()
    dedup_key = "codex_private:" + request_key
    kind = WORK_STATE_TO_KIND[work_state]
    condition = None if work_state == "ready" else (revisit_condition or "").strip() or None
    # Resolve every predicate table even for an empty ledger, before INSERT.
    await db.execute(f"SELECT id FROM follow_ups WHERE {PRIVATE_FOLLOW_UP_SQL} LIMIT 0")  # noqa: S608
    cursor = await db.execute(
        _INSERT_SQL + " ON CONFLICT(dedup_key) WHERE dedup_key IS NOT NULL DO NOTHING",
        _insert_values(
        fid, "codex_interactive", None, content, reason, "user_input_needed", None,
        priority, False, kind, condition, domain, None, dedup_key,
    ))
    await db.commit()
    if cursor.rowcount:
        return fid
    async with db.execute(
        f"SELECT id FROM follow_ups WHERE dedup_key = ? AND {PRIVATE_FOLLOW_UP_SQL} "
        "AND source = 'codex_interactive' AND source_session IS NULL "
        "AND content = ? AND reason = ? AND kind = ? AND revisit_condition IS ? "
        "AND domain IS ? AND priority = ?",  # noqa: S608 -- fixed eligibility, values bound
        (dedup_key, content, reason, kind, condition, domain, priority),
    ) as cursor:
        row = await cursor.fetchone()
    if row is None:
        raise RuntimeError("Private follow-up request cannot be replayed")
    return row[0]


async def update_private(
    db, id: str, *, status: str | None = None, resolution_notes: str | None = None,
    blocked_reason: str | None = None, priority: str | None = None,
) -> bool:
    """Commit one eligible update; a human pin cannot be cleared or closed.

    Eligibility is evaluated by the UPDATE, not an earlier read. Notes-only
    updates never copy a stale status. Future promotion is a separate action.
    ``resolution_notes`` is appended to any existing notes, as the
    follow_up_update tool documents.
    """
    if status is not None and status not in _PRIVATE_STATUSES:
        raise ValueError("Invalid private follow-up status")
    if priority is not None and priority not in _VALID_PRIORITY:
        raise ValueError("Invalid private follow-up priority")
    _private_text(resolution_notes, limit=16000)
    _private_text(blocked_reason)
    effective_status = status if status is not None else (
        "blocked" if blocked_reason is not None else None
    )
    if effective_status == "blocked" and blocked_reason is not None and not blocked_reason.strip():
        raise ValueError("A blocked private follow-up needs a meaningful reason")
    parts, params = [], []
    if effective_status is not None:
        parts.append("status = ?")
        params.append(effective_status)
        if effective_status in ("completed", "failed"):
            parts.append("completed_at = CASE WHEN status = ? THEN completed_at ELSE ? END")
            params.extend((effective_status, _now_iso()))
        else:
            parts.append("completed_at = NULL")
    if resolution_notes is not None:
        parts.append(_APPEND_RESOLUTION_NOTES)
        params.append(resolution_notes)
    for column, value in (("blocked_reason", blocked_reason), ("priority", priority)):
        if value is not None:
            parts.append(f"{column} = ?")
            params.append(value)
    if not parts:
        raise ValueError("No private follow-up fields supplied")
    cursor = await db.execute(
        f"UPDATE follow_ups SET {', '.join(parts)} WHERE id = ? AND {PRIVATE_FOLLOW_UP_SQL} "
        "AND (? IS NULL OR ? NOT IN ('completed', 'failed') OR pinned = 0)",  # noqa: S608 -- closed columns/predicate, values bound
        (*params, id, effective_status, effective_status),
    )
    await db.commit()
    return cursor.rowcount > 0

# Allowlisted sort keys → ORDER BY fragment (never interpolate caller input).
# Every fragment floats pinned rows to the top (pinned is a "keep visible"
# flag, honored regardless of the chosen sort). The status sort ranks by
# actionability — active work first, terminal states last — not alphabetically
# (plain ``status ASC`` buried pending/blocked items under completed ones).
_SORT_MAP: dict[str, str] = {
    "priority": (
        "pinned DESC, "
        "CASE priority WHEN 'critical' THEN 0 WHEN 'high' THEN 1 "
        "WHEN 'medium' THEN 2 ELSE 3 END, created_at DESC"
    ),
    "created_desc": "pinned DESC, created_at DESC",
    "created_asc": "pinned DESC, created_at ASC",
    "status": (
        "pinned DESC, "
        "CASE status WHEN 'in_progress' THEN 0 WHEN 'blocked' THEN 1 "
        "WHEN 'pending' THEN 2 WHEN 'scheduled' THEN 3 "
        "WHEN 'failed' THEN 4 WHEN 'completed' THEN 5 ELSE 6 END, "
        "created_at DESC"
    ),
    "source": "pinned DESC, source ASC, created_at DESC",
}


async def delete(db: aiosqlite.Connection, id: str) -> bool:
    """Permanently delete a follow-up. Returns True if a row was removed."""
    cursor = await db.execute("DELETE FROM follow_ups WHERE id = ?", (id,))
    await db.commit()
    return cursor.rowcount > 0


async def set_kind(db: aiosqlite.Connection, id: str, kind: str) -> bool:
    """Move a follow-up between the 'follow_up' and 'tabled' lanes."""
    if kind not in _VALID_KIND:
        raise ValueError(f"invalid kind {kind!r}; must be one of {sorted(_VALID_KIND)}")
    cursor = await db.execute(
        "UPDATE follow_ups SET kind = ? WHERE id = ?",
        (kind, id),
    )
    await db.commit()
    return cursor.rowcount > 0


async def set_revisit_condition(
    db: aiosqlite.Connection, id: str, revisit_condition: str | None
) -> bool:
    """Set/clear a follow-up's revisit_condition — the trigger that resurfaces a
    tabled item or the event a blocked follow_up waits on. None/whitespace clears it.

    Targeted single-column write (mirrors set_kind/set_pinned): never a
    read-modify-write of the row, so it can't reopen the #1198 lost-update race.
    """
    value = revisit_condition.strip() if revisit_condition and revisit_condition.strip() else None
    cursor = await db.execute(
        "UPDATE follow_ups SET revisit_condition = ? WHERE id = ?",
        (value, id),
    )
    await db.commit()
    return cursor.rowcount > 0


async def set_domain(db: aiosqlite.Connection, id: str, domain: str | None) -> bool:
    """Set/override a follow-up's domain (or clear it with None)."""
    if domain is not None and domain not in _VALID_DOMAIN:
        raise ValueError(
            f"invalid domain {domain!r}; must be one of {sorted(_VALID_DOMAIN)} or None"
        )
    cursor = await db.execute(
        "UPDATE follow_ups SET domain = ? WHERE id = ?",
        (domain, id),
    )
    await db.commit()
    return cursor.rowcount > 0


async def set_priority(db: aiosqlite.Connection, id: str, priority: str) -> bool:
    """Set a follow-up's priority (validated against the schema CHECK set)."""
    if priority not in _VALID_PRIORITY:
        raise ValueError(f"invalid priority {priority!r}; must be one of {sorted(_VALID_PRIORITY)}")
    cursor = await db.execute(
        "UPDATE follow_ups SET priority = ? WHERE id = ?",
        (priority, id),
    )
    await db.commit()
    return cursor.rowcount > 0


# Batch mutations — single-statement WHERE id IN (...) so a multi-row cockpit
# action is one transaction (no silent partial failure on a 200-id selection).
async def delete_batch(db: aiosqlite.Connection, ids: list[str]) -> int:
    """Permanently delete multiple follow-ups in one statement. Returns count."""
    if not ids:
        return 0
    placeholders = ",".join("?" for _ in ids)
    cursor = await db.execute(
        f"DELETE FROM follow_ups WHERE id IN ({placeholders})",
        ids,
    )
    await db.commit()
    return cursor.rowcount


async def set_kind_batch(db: aiosqlite.Connection, ids: list[str], kind: str) -> int:
    """Move multiple follow-ups between lanes in one statement. Returns count."""
    if kind not in _VALID_KIND:
        raise ValueError(f"invalid kind {kind!r}; must be one of {sorted(_VALID_KIND)}")
    if not ids:
        return 0
    placeholders = ",".join("?" for _ in ids)
    cursor = await db.execute(
        f"UPDATE follow_ups SET kind = ? WHERE id IN ({placeholders})",
        [kind, *ids],
    )
    await db.commit()
    return cursor.rowcount


async def update_status_batch(
    db: aiosqlite.Connection,
    ids: list[str],
    status: str,
    *,
    resolution_notes: str | None = None,
) -> int:
    """Update status for multiple follow-ups in one statement. Returns count.

    Mirrors update_status: stamps completed_at on terminal states.
    """
    if status not in _VALID_STATUS:
        raise ValueError(f"invalid status {status!r}; must be one of {sorted(_VALID_STATUS)}")
    if not ids:
        return 0
    parts = ["status = ?"]
    params: list[str | None] = [status]
    if status in ("completed", "failed"):
        # Stamp completed_at fresh only on a genuine transition INTO a terminal
        # state; preserve it on an idempotent re-write (same status back — e.g.
        # a notes-only update) so a mechanical re-write never resets the
        # reaper/GC windows keyed off completed_at. SQLite evaluates SET RHS
        # against the pre-update row, so `status` in the CASE is the OLD status.
        parts.append("completed_at = CASE WHEN status = ? THEN completed_at ELSE ? END")
        params.append(status)
        params.append(_now_iso())
    else:
        # Mirror update_status: clear completed_at on a non-terminal transition
        # so a bulk reopen never leaves orphaned terminal timestamps (d67c83c7).
        parts.append("completed_at = NULL")
    if resolution_notes is not None:
        parts.append("resolution_notes = ?")
        params.append(resolution_notes)
    placeholders = ",".join("?" for _ in ids)
    cursor = await db.execute(
        f"UPDATE follow_ups SET {', '.join(parts)} WHERE id IN ({placeholders})",
        [*params, *ids],
    )
    await db.commit()
    return cursor.rowcount


async def get_distinct_sources(db: aiosqlite.Connection) -> list[str]:
    """Distinct source values present, for cockpit filter dropdowns."""
    cursor = await db.execute("SELECT DISTINCT source FROM follow_ups ORDER BY source")
    return [row[0] for row in await cursor.fetchall()]


def _build_filter_where(
    *,
    kind: str | None,
    domain: str | None,
    status: str | None,
    source: str | None,
    search: str | None,
    status_exclude: list[str] | None = None,
) -> tuple[str, list]:
    """Build a parameterized WHERE clause shared by query_page/count_filtered.

    Only static column/clause text is assembled here; every caller value is
    bound via a ``?`` placeholder. ``domain='__null__'`` matches unclassified
    rows (domain IS NULL). ``status_exclude`` hides terminal states (e.g.
    completed/failed) and is ignored when an explicit ``status`` is requested
    — filtering *to* a status and excluding it are mutually exclusive intents.
    """
    clauses: list[str] = []
    params: list = []
    if kind is not None:
        clauses.append("kind = ?")
        params.append(kind)
    if domain is not None:
        if domain == "__null__":
            clauses.append("domain IS NULL")
        else:
            clauses.append("domain = ?")
            params.append(domain)
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    elif status_exclude:
        placeholders = ",".join("?" for _ in status_exclude)
        clauses.append(f"status NOT IN ({placeholders})")
        params.extend(status_exclude)
    if source is not None:
        clauses.append("source = ?")
        params.append(source)
    if search:
        clauses.append("(content LIKE ? OR reason LIKE ?)")
        like = f"%{search}%"
        params.extend([like, like])
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    return where, params


async def count_filtered(
    db: aiosqlite.Connection,
    *,
    kind: str | None = None,
    domain: str | None = None,
    status: str | None = None,
    source: str | None = None,
    search: str | None = None,
    status_exclude: list[str] | None = None,
) -> int:
    """Count follow-ups matching the cockpit filters."""
    where, params = _build_filter_where(
        kind=kind,
        domain=domain,
        status=status,
        source=source,
        search=search,
        status_exclude=status_exclude,
    )
    cursor = await db.execute(f"SELECT COUNT(*) FROM follow_ups{where}", params)
    row = await cursor.fetchone()
    return row[0] if row else 0


async def query_page(
    db: aiosqlite.Connection,
    *,
    kind: str | None = None,
    domain: str | None = None,
    status: str | None = None,
    source: str | None = None,
    search: str | None = None,
    status_exclude: list[str] | None = None,
    sort: str = "priority",
    offset: int = 0,
    limit: int = 50,
) -> list[dict]:
    """Paginated/sorted/filtered follow-up query for the cockpit.

    ``sort`` is allowlisted (see ``_SORT_MAP``); unknown values fall back to
    priority. ``domain='__null__'`` matches rows with no domain set.
    ``status_exclude`` hides terminal states (ignored when ``status`` is set).
    """
    where, params = _build_filter_where(
        kind=kind,
        domain=domain,
        status=status,
        source=source,
        search=search,
        status_exclude=status_exclude,
    )
    order = _SORT_MAP.get(sort, _SORT_MAP["priority"])
    limit = max(1, min(limit, 200))
    offset = max(0, offset)
    cursor = await db.execute(
        f"SELECT * FROM follow_ups{where} ORDER BY {order} LIMIT ? OFFSET ?",
        [*params, limit, offset],
    )
    return [dict(row) for row in await cursor.fetchall()]
