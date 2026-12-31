"""CRUD operations for cc_sessions table."""

from __future__ import annotations

import contextlib
import json
import logging
from datetime import UTC, datetime
from pathlib import Path

import aiosqlite


async def create(
    db: aiosqlite.Connection,
    *,
    id: str,
    session_type: str,
    model: str,
    started_at: str,
    last_activity_at: str,
    effort: str = "medium",
    status: str = "active",
    user_id: str | None = None,
    channel: str | None = None,
    pid: int | None = None,
    source_tag: str = "foreground",
    metadata: str | None = None,
    thread_id: str | None = None,
    origin_class: str | None = None,
    chat_id: str | None = None,
    relay_voice_projection_state: str | None = None,
    commit: bool = True,
) -> str:
    await db.execute(
        """INSERT INTO cc_sessions
           (id, session_type, user_id, channel, model, effort, status,
            pid, started_at, last_activity_at, source_tag, metadata, thread_id,
            origin_class, chat_id, relay_voice_projection_state)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            id,
            session_type,
            user_id,
            channel,
            model,
            effort,
            status,
            pid,
            started_at,
            last_activity_at,
            source_tag,
            metadata,
            thread_id,
            origin_class,
            chat_id,
            relay_voice_projection_state,
        ),
    )
    if commit:
        await db.commit()
    return id


async def get_by_id(db: aiosqlite.Connection, id: str) -> dict | None:
    cursor = await db.execute("SELECT * FROM cc_sessions WHERE id = ?", (id,))
    row = await cursor.fetchone()
    return dict(row) if row else None


async def list_by_cc_session_id(db: aiosqlite.Connection, cc_session_id: str) -> list[dict]:
    """All rows sharing one CC transcript session id, newest started first.

    A conversation can accumulate multiple lifecycle rows (restarts,
    re-registrations) — the dashboard cockpit shows the newest and the count.
    """
    cursor = await db.execute(
        "SELECT * FROM cc_sessions WHERE cc_session_id = ? ORDER BY datetime(started_at) DESC",
        (cc_session_id,),
    )
    return [dict(r) for r in await cursor.fetchall()]


async def get_active_foreground(
    db: aiosqlite.Connection,
    *,
    user_id: str,
    channel: str,
    thread_id: str | None = None,
) -> dict | None:
    if thread_id is not None:
        cursor = await db.execute(
            """SELECT * FROM cc_sessions
               WHERE session_type = 'foreground'
                 AND status IN ('active', 'checkpointed')
                 AND user_id = ?
                 AND channel = ?
                 AND thread_id = ?
               ORDER BY started_at DESC LIMIT 1""",
            (user_id, channel, thread_id),
        )
    else:
        cursor = await db.execute(
            """SELECT * FROM cc_sessions
               WHERE session_type = 'foreground'
                 AND status IN ('active', 'checkpointed')
                 AND user_id = ?
                 AND channel = ?
                 AND thread_id IS NULL
               ORDER BY started_at DESC LIMIT 1""",
            (user_id, channel),
        )
    row = await cursor.fetchone()
    return dict(row) if row else None


#: How a session ENDED. ``unreported`` = it exited cleanly and nothing said
#: whether it did its job; ``parked`` = stopped for a rate limit, resumed later.
OUTCOMES = frozenset(
    {
        "finished",
        "blocked",
        "failed",
        "partial",
        "unreported",
        "expired",
        "parked",
        "refused",
    }
)
#: The outcome a terminal status implies when the writer judged nothing, so a
#: terminal row can never be left unjudged by a writer that forgot the field.
_DEFAULT_OUTCOME = {"completed": "unreported", "failed": "failed", "expired": "expired"}
#: Every status in which a session has ended.
TERMINAL_STATUSES = frozenset(_DEFAULT_OUTCOME)


async def update_status(
    db: aiosqlite.Connection,
    id: str,
    *,
    status: str,
    ts: str | None = None,
    outcome: str | None = None,
    outcome_reason: str | None = None,
    only_if_active: bool = False,
) -> bool:
    """Single status writer, with terminal-timestamp discipline.

    Measured origin (2026-09-04): ``completed_at`` had ZERO writers across
    4556 live rows because this function wrote ``status`` alone and every
    complete/fail/expire path routes through it. The discipline lives HERE —
    one writer — so all callers are fixed at once and a new caller cannot
    reintroduce the omission:

    - ``completed``/``failed``/``expired`` also stamp ``completed_at``
      (``ts`` or UTC now — tests inject ``ts``).
    - ``checkpointed`` also stamps ``checkpointed_at`` (fixes
      SessionManager.checkpoint, which never stamped it; the reaper's
      ``checkpoint_dark`` keeps its own rowcount-guarded variant).
    - ``active`` (reopen) clears ``completed_at`` — the pair
      (active, completed_at set) lies in both directions.
      ``checkpointed_at`` is left as history, deliberately.

    The same single-writer argument carries the OUTCOME (how it ended): every
    terminal write through here records ``outcome`` and ``outcome_reason`` in
    the same UPDATE, defaulting from the status when the caller judged nothing,
    so the background writers that bypass SessionManager (spawn failure, boot
    orphan reconcile, peers) are recorded too, and no crash can land between
    status and outcome. (Foreground adoption and voice sweeps write their own
    SQL and leave it NULL; readers of outcome scope to background rows.)
    A later terminal write overwrites the outcome (the real result wins) but
    never ``outcome_paged_at``: a stop already reported is not reported again.
    Reopening (``active``) clears all three, so the next end is judged afresh.
    An unknown outcome is logged and replaced by the default rather than
    raised: the outcome only adds information, and it must never veto the
    status write (two callers retry status writes in a loop).
    ``only_if_active`` makes the write conditional on the row still being
    active, for a writer that decided from an earlier read (the idle reaper).
    """
    stamp = ts or datetime.now(UTC).isoformat()
    if outcome is not None and outcome not in OUTCOMES:
        _logger.error("unknown session outcome %r for %s; using the status default", outcome, id)
        outcome_reason = outcome_reason or f"invalid_outcome:{outcome}"
        outcome = None
    guard = " AND status = 'active'" if only_if_active else ""
    if status in TERMINAL_STATUSES:
        cursor = await db.execute(
            "UPDATE cc_sessions SET status = ?, completed_at = ?, outcome = ?,"
            " outcome_reason = ? WHERE id = ?" + guard,
            (status, stamp, outcome or _DEFAULT_OUTCOME[status], outcome_reason, id),
        )
    elif status == "checkpointed":
        cursor = await db.execute(
            "UPDATE cc_sessions SET status = ?, checkpointed_at = ? WHERE id = ?" + guard,
            (status, stamp, id),
        )
    elif status == "active":
        cursor = await db.execute(
            "UPDATE cc_sessions SET status = ?, completed_at = NULL, outcome = NULL,"
            " outcome_reason = NULL, outcome_paged_at = NULL WHERE id = ?" + guard,
            (status, id),
        )
    else:
        cursor = await db.execute(
            "UPDATE cc_sessions SET status = ? WHERE id = ?" + guard,
            (status, id),
        )
    await db.commit()
    return cursor.rowcount > 0


def register_terminal_session_sync(
    db_path: str,
    cc_session_id: str,
    *,
    pid: int | None = None,
    model: str | None = None,
) -> None:
    """SessionStart registration for a terminal CC session (sync, hook-safe).

    The prompt hook re-runs it on every prompt of an interactive session
    (best effort), so a registration that failed at session start heals at
    the next prompt.

    The write half of the 2026-09-04 fix: terminal sessions had NO creation
    event — a 2-hourly extraction poll adopted them late (and, before this
    branch, as 'completed'). This registers an honest ``active`` row the
    moment the session starts, with the ``id == cc_session_id`` terminal
    convention and the claude process's pid (the reaper's death-evidence
    key). INSERT OR IGNORE + the reopen UPDATE below make it idempotent
    across --resume and adoption races in either order; the pid refresh is
    unconditional on the terminal row (a resumed session has a NEW pid).

    Hook conventions throughout: plain sqlite3, 1s timeout, silence on any
    failure — registration degrades to the adoption backstop, never blocks
    a session start. Never creates the DB file (pre-bootstrap empty-state:
    the caller guards existence; the sqlite_master check below guards the
    pre-migration window).
    """
    import sqlite3

    from genesis.db.connection import connect_sqlite_rw
    from genesis.db.integrity import DatabaseIntegrityError

    now = datetime.now(UTC).isoformat()
    try:
        # NEVER CREATE, and never write a QUARANTINED database. Two separate
        # obligations, and they need two mechanisms:
        #
        #  - never create: an explicit exists() check. The `?mode=rw` URI this
        #    replaces did it more tightly (no TOCTOU), but a URI cannot go
        #    through the canonical factory below — `connect_sqlite_rw` calls
        #    `Path(...).resolve()` on its argument, which mangles `file:...?`
        #    into a bogus relative path. The residual window is between this
        #    check and the open, and its worst case is the stray empty file the
        #    URI form prevented; the caller's own pre-bootstrap guard still
        #    stands in front of it.
        #  - never write a quarantined DB: `connect_sqlite_rw` asserts
        #    admission at open time. The URI form bypassed that entirely, which
        #    is a hook writing to a database already judged corrupt.
        if not Path(db_path).exists():
            return
        with connect_sqlite_rw(db_path, timeout=1.0) as conn:
            cur = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cc_sessions'"
            )
            if cur.fetchone() is None:
                return
            conn.execute(
                "INSERT OR IGNORE INTO cc_sessions "
                "(id, cc_session_id, session_type, model, source_tag, "
                " status, pid, started_at, last_activity_at) "
                "VALUES (?, ?, 'foreground', ?, 'foreground', 'active', ?, ?, ?)",
                (cc_session_id, cc_session_id, model or "unknown", pid, now, now),
            )
            # Row already existed (--resume, or a prior adoption): reopen a
            # non-active terminal row and refresh liveness facts. Same
            # predicate as touch_terminal_session_row_sync, plus pid/model.
            conn.execute(
                "UPDATE cc_sessions SET status = 'active', completed_at = NULL, "
                "last_activity_at = ?, pid = COALESCE(?, pid), "
                "model = COALESCE(?, model) "
                "WHERE id = ? AND id = cc_session_id AND client IS NULL "
                "  AND COALESCE(source_tag, '') != 'voice' "
                "  AND status IN ('active', 'checkpointed', 'completed', 'expired')",
                (now, pid, model, cc_session_id),
            )
            conn.commit()
    except (sqlite3.Error, DatabaseIntegrityError):
        # DatabaseIntegrityError is the QUARANTINE refusal from the factory's
        # admission check. Named EXPLICITLY rather than relied upon: it does
        # subclass sqlite3.DatabaseError today, so `sqlite3.Error` alone would
        # in fact catch it — but that is an inherited detail of where the
        # exception happens to sit, not a contract this module is entitled to
        # assume. Spelling it out means a future re-parenting cannot silently
        # let a quarantine refusal raise out of a SessionStart hook or a
        # prompt-time write, which is the one thing these helpers promise never
        # to do. (An earlier revision of this comment asserted it was NOT a
        # sqlite3.Error. That was simply wrong.)
        return


def touch_terminal_session_row_sync(db_path: str, cc_session_id: str) -> None:
    """Prompt-time truth repair for a TERMINAL session row (sync, hook-safe).

    Called from the UserPromptSubmit heartbeat path, so it follows the
    heartbeats plane's conventions exactly: plain sqlite3, 1s timeout,
    swallow-and-return on any error — a locked or pre-migration DB must
    never slow a prompt.

    Terminal rows (``id == cc_session_id`` — the registration/adoption
    convention; channel rows are uuid4-plus-link and managed by
    SessionManager, voice by its own sweep) historically froze
    ``last_activity_at`` at insert (measured 2026-09-04: 98% of 4556 rows),
    starving the reaper's idle clock — and adoption-era rows could carry a
    ``completed`` lie while the user is typing. Every prompt: advance the
    clock, and if the row sits in a non-active state, reopen it (the user
    IS here) and clear the terminal timestamp.
    """
    import sqlite3

    from genesis.db.connection import connect_sqlite_rw
    from genesis.db.integrity import DatabaseIntegrityError

    now = datetime.now(UTC).isoformat()
    try:
        # Same two obligations as the registration write above, same split:
        # exists() for never-create, the canonical factory for admission.
        if not Path(db_path).exists():
            return
        with connect_sqlite_rw(db_path, timeout=1.0) as conn:
            conn.execute(
                "UPDATE cc_sessions SET last_activity_at = ?, status = 'active', "
                "completed_at = NULL "
                "WHERE id = ? AND id = cc_session_id AND client IS NULL "
                "  AND COALESCE(source_tag, '') != 'voice' "
                "  AND status IN ('active', 'checkpointed', 'completed', 'expired')",
                (now, cc_session_id),
            )
            conn.commit()
    except (sqlite3.Error, DatabaseIntegrityError):
        # DatabaseIntegrityError is the QUARANTINE refusal from the factory's
        # admission check. Named EXPLICITLY rather than relied upon: it does
        # subclass sqlite3.DatabaseError today, so `sqlite3.Error` alone would
        # in fact catch it — but that is an inherited detail of where the
        # exception happens to sit, not a contract this module is entitled to
        # assume. Spelling it out means a future re-parenting cannot silently
        # let a quarantine refusal raise out of a SessionStart hook or a
        # prompt-time write, which is the one thing these helpers promise never
        # to do. (An earlier revision of this comment asserted it was NOT a
        # sqlite3.Error. That was simply wrong.)
        return


async def update_activity(
    db: aiosqlite.Connection,
    id: str,
    *,
    last_activity_at: str,
) -> bool:
    cursor = await db.execute(
        "UPDATE cc_sessions SET last_activity_at = ? WHERE id = ?",
        (last_activity_at, id),
    )
    await db.commit()
    return cursor.rowcount > 0


async def query_active(db: aiosqlite.Connection) -> list[dict]:
    cursor = await db.execute(
        "SELECT * FROM cc_sessions WHERE status = 'active' ORDER BY started_at DESC",
    )
    return [dict(r) for r in await cursor.fetchall()]


#: Outcomes that mean a background session STOPPED without doing its job.
#: ``parked`` resumes on its own and ``unreported`` is a clean exit with no
#: verdict, so neither is a stop. ``refused`` is one: the model declined the
#: ask and its refusal text is not a deliverable.
STOP_OUTCOMES = ("failed", "partial", "blocked", "expired", "refused")


async def list_unpaged_stops(
    db: aiosqlite.Connection,
    *,
    since: str,
    until: str,
    limit: int,
) -> tuple[list[dict], int]:
    """Background sessions that stopped in ``[since, until]`` and nobody has paged.

    Returns ``(rows, total)``: the oldest *limit* rows, whole, and the full
    count, so a caller listing a page can say how many it left out. Foreground
    rows are excluded (an owner's own conversation is not a background stop).
    ``until`` lets a caller leave a just-finished row to its own immediate
    notifier, which stamps it a few seconds after the terminal write.
    """
    marks = ",".join("?" * len(STOP_OUTCOMES))
    where = (
        "session_type != 'foreground' AND outcome_paged_at IS NULL"
        f" AND outcome IN ({marks}) AND completed_at >= ? AND completed_at <= ?"
    )
    args = (*STOP_OUTCOMES, since, until)
    cursor = await db.execute(f"SELECT COUNT(*) FROM cc_sessions WHERE {where}", args)  # noqa: S608 -- fixed predicate, values bound
    total = (await cursor.fetchone())[0]
    cursor = await db.execute(
        f"SELECT * FROM cc_sessions WHERE {where} ORDER BY completed_at LIMIT ?",  # noqa: S608 -- fixed predicate, values bound
        (*args, limit),
    )
    return [dict(r) for r in await cursor.fetchall()], total


async def count_unreported(db: aiosqlite.Connection, *, since: str, until: str) -> int:
    """Background sessions that ended in ``[since, until]`` without reporting a status."""
    cursor = await db.execute(
        "SELECT COUNT(*) FROM cc_sessions WHERE session_type != 'foreground'"
        " AND outcome = 'unreported' AND completed_at >= ? AND completed_at <= ?",
        (since, until),
    )
    return (await cursor.fetchone())[0]


async def mark_outcome_paged(db: aiosqlite.Connection, ids: list[str], *, ts: str) -> int:
    """Record that the owner was told about these stops. Never re-stamps."""
    if not ids:
        return 0
    marks = ",".join("?" * len(ids))
    cursor = await db.execute(
        f"UPDATE cc_sessions SET outcome_paged_at = ? WHERE outcome_paged_at IS NULL"  # noqa: S608 -- placeholders only
        f" AND id IN ({marks})",
        (ts, *ids),
    )
    await db.commit()
    return cursor.rowcount


async def query_stale(
    db: aiosqlite.Connection,
    *,
    older_than: str,
) -> list[dict]:
    """Return active non-foreground sessions older than *older_than*.

    Foreground sessions are excluded at the SQL level — they should never
    be auto-expired (the user might resume).
    """
    cursor = await db.execute(
        """SELECT * FROM cc_sessions
           WHERE status = 'active'
             AND session_type != 'foreground'
             AND last_activity_at < ?
           ORDER BY last_activity_at ASC""",
        (older_than,),
    )
    return [dict(r) for r in await cursor.fetchall()]


async def query_stale_foreground(
    db: aiosqlite.Connection,
    *,
    older_than: str,
) -> list[dict]:
    """Return active FOREGROUND sessions idle since before *older_than*.

    The inverse of :func:`query_stale` (which excludes foreground). Used by
    the foreground-liveness reaper (D3): a foreground row stays ``active`` by
    design so the next turn can ``--resume`` it, so a crash / OOM / restart
    mid-turn leaves it ``active`` forever — indistinguishable from a healthy
    resumable session. Voice foreground rows are excluded (they have their own
    orphan sweep, :func:`complete_orphaned_voice_sessions`); a NULL source_tag
    is treated as non-voice so legacy foreground rows are still swept.
    """
    cursor = await db.execute(
        """SELECT * FROM cc_sessions
           WHERE status = 'active'
             AND session_type = 'foreground'
             AND COALESCE(source_tag, '') != 'voice'
             AND last_activity_at < ?
           ORDER BY last_activity_at ASC""",
        (older_than,),
    )
    return [dict(r) for r in await cursor.fetchall()]


async def query_dead_candidate_foreground(
    db: aiosqlite.Connection,
    *,
    older_than: str,
) -> list[dict]:
    """Terminal-registered foreground rows eligible for the pid-evidence
    fast path: ``pid`` known AND ``id == cc_session_id`` (the terminal-row
    discriminator — channel rows are uuid4-plus-link, so a pid set on them
    by the reflection bridge can never match here) AND idle since before
    *older_than*. Voice excluded as in :func:`query_stale_foreground`.
    """
    cursor = await db.execute(
        """SELECT * FROM cc_sessions
           WHERE status = 'active'
             AND session_type = 'foreground'
             AND COALESCE(source_tag, '') != 'voice'
             AND pid IS NOT NULL
             AND id = cc_session_id
             AND last_activity_at < ?
           ORDER BY last_activity_at ASC""",
        (older_than,),
    )
    return [dict(r) for r in await cursor.fetchall()]


_ACTIVITY_UNSET = object()


async def checkpoint_dark(
    db: aiosqlite.Connection,
    id: str,
    *,
    checkpointed_at: str,
    expected_last_activity: str | None | object = _ACTIVITY_UNSET,
    heartbeat_fresh_after: str | None = None,
) -> bool:
    """Relabel a dark (abandoned) foreground row ``active`` → ``checkpointed``.

    Non-destructive: touches only ``status`` / ``checkpointed_at``, never
    ``cc_session_id`` / model / effort / metadata, so the row stays resumable
    (``get_active_foreground`` matches ``checkpointed`` and
    ``get_or_create_foreground`` flips it back to ``active`` on reuse). The
    ``status = 'active'`` guard makes this a no-op (rowcount 0) when a
    concurrent turn flipped the row's status between the reaper's read and
    this write.

    ``expected_last_activity`` tightens that guard to the EVIDENCE the caller
    selected on: a prompt reviving an already-active row only refreshes
    ``last_activity_at`` (status stays ``active``), so status alone cannot
    catch that race. Passing the candidate row's observed
    ``last_activity_at`` makes the write conditional on the liveness stamp
    being unchanged — a revived row is left active for the next pass.

    ``heartbeat_fresh_after`` closes the REMAINING race, which neither guard
    above can reach. The reaper snapshots the alive-proof set
    (``_fresh_heartbeat_ids``) once per pass and then processes rows one at a
    time; a heartbeat committed after that snapshot leaves BOTH guards
    satisfied, because ``session_observer_hook`` writes ``session_heartbeats``
    ONLY — it never touches ``cc_sessions.last_activity_at`` — and the
    proactive hook writes the two in separate transactions. The window is
    sub-millisecond for the first row and seconds-to-minutes for the tail of a
    full ``max_per_tick`` pass, against a 10-minute staleness threshold, and
    the cost of losing it is an alert telling the user nothing is running on a
    session that IS running. Passing the cutoff re-checks freshness INSIDE
    this statement, so the read and the write are one atomic operation rather
    than two with a pass between them.
    """
    clauses = ["id = ?", "status = 'active'"]
    params: list[object] = [checkpointed_at, id]
    if expected_last_activity is not _ACTIVITY_UNSET:
        clauses.append("COALESCE(last_activity_at, '') = COALESCE(?, '')")
        params.append(expected_last_activity)
    if heartbeat_fresh_after is not None:
        # Correlated on cc_session_id, which is what the heartbeat plane keys
        # on. A row with a NULL cc_session_id matches nothing here and so is
        # NOT protected — that is pre-existing (the reaper's own filter keys
        # on the same column) and is left alone deliberately rather than
        # silently changed under a race fix.
        clauses.append(
            "NOT EXISTS (SELECT 1 FROM session_heartbeats h "
            "WHERE h.cc_session_id = cc_sessions.cc_session_id "
            "AND h.client IS cc_sessions.client "
            "AND h.updated_at > ?)"
        )
        params.append(heartbeat_fresh_after)
    cursor = await db.execute(
        "UPDATE cc_sessions SET status = 'checkpointed', checkpointed_at = ? "
        "WHERE " + " AND ".join(clauses),
        tuple(params),
    )
    await db.commit()
    return cursor.rowcount > 0


# reap_stale (bulk UPDATE → 'completed') was deleted. It relabeled
# crashed/orphaned sessions as successes; the session reaper now routes
# through ``SessionManager.cleanup_stale()`` (policy-aware, → 'expired',
# fires end-hooks). See runtime/init/learning.py::_reap_stale_sessions.


async def set_pid(db: aiosqlite.Connection, id: str, pid: int) -> bool:
    """Write the subprocess PID to an existing cc_sessions row."""
    cursor = await db.execute(
        "UPDATE cc_sessions SET pid = ? WHERE id = ?",
        (pid, id),
    )
    await db.commit()
    return cursor.rowcount > 0


async def update_cc_session_id(
    db: aiosqlite.Connection,
    id: str,
    *,
    cc_session_id: str,
) -> bool:
    cursor = await db.execute(
        "UPDATE cc_sessions SET cc_session_id = ? WHERE id = ?",
        (cc_session_id, id),
    )
    await db.commit()
    return cursor.rowcount > 0


async def clear_cc_session_id(
    db: aiosqlite.Connection,
    id: str,
) -> bool:
    """Set cc_session_id to NULL for a given session (stale resume recovery)."""
    cursor = await db.execute(
        "UPDATE cc_sessions SET cc_session_id = NULL WHERE id = ?",
        (id,),
    )
    await db.commit()
    return cursor.rowcount > 0


async def merge_metadata(
    db: aiosqlite.Connection,
    id: str,
    patch: dict,
    *,
    unless_true: str | None = None,
) -> bool:
    """Shallow-merge a patch into the session's JSON ``metadata``.

    Used to persist roster endpoint context (model-diversification) without a
    migration. Tolerates absent/corrupt existing metadata (treats as ``{}``).
    The write is a compare-and-swap on the value read, retried when another
    writer changed the row in between, so a concurrent merge to the same row is
    never lost. With ``unless_true``, the merge is skipped when that key is
    already truthy in the stored metadata. Returns True if the row exists and
    was updated.
    """
    while True:
        cursor = await db.execute(
            "SELECT metadata FROM cc_sessions WHERE id = ?",
            (id,),
        )
        row = await cursor.fetchone()
        if row is None:
            return False
        existing: dict = {}
        if row[0]:
            try:
                loaded = json.loads(row[0])
                if isinstance(loaded, dict):
                    existing = loaded
            except (json.JSONDecodeError, TypeError):
                existing = {}
        if unless_true is not None and existing.get(unless_true):
            return False
        existing.update(patch)
        cursor = await db.execute(
            "UPDATE cc_sessions SET metadata = ? WHERE id = ? AND metadata IS ?",
            (json.dumps(existing), id, row[0]),
        )
        await db.commit()
        if cursor.rowcount > 0:
            return True


async def set_turn_totals(
    db: aiosqlite.Connection,
    id: str,
    *,
    cost_usd: float | None,
    input_tokens: int,
    output_tokens: int,
) -> bool:
    """Write absolute totals, so a retried finalization never counts twice.

    ``cost_usd=None`` leaves the cost column as it is: a cancelled run never got
    the result event that reports cost, so its cost is unknown, not zero.
    """
    if cost_usd is None:
        cursor = await db.execute(
            "UPDATE cc_sessions SET input_tokens = ?, output_tokens = ? WHERE id = ?",
            (input_tokens, output_tokens, id),
        )
    else:
        cursor = await db.execute(
            "UPDATE cc_sessions SET cost_usd = ?, input_tokens = ?, output_tokens = ? WHERE id = ?",
            (cost_usd, input_tokens, output_tokens, id),
        )
    await db.commit()
    return cursor.rowcount > 0


async def record_launch(
    db: aiosqlite.Connection,
    id: str,
    *,
    cc_session_id: str,
    meta_patch: dict,
) -> bool:
    """Record a running session's CC id on the column and in metadata, in one
    transaction (#5933, D7).

    ``BEGIN IMMEDIATE`` comes first, so a caller that cancels this while it waits
    for the write lock cancels it before any change: MEASURED on aiosqlite, a
    write cancelled while blocked there never ran its UPDATE, and the connection's
    close rolled the transaction back. Use an owned connection (it runs beside the
    runtime connection's own writes).
    """
    await db.execute("BEGIN IMMEDIATE")
    try:
        cursor = await db.execute("SELECT metadata FROM cc_sessions WHERE id = ?", (id,))
        row = await cursor.fetchone()
        if row is None:
            await db.rollback()
            return False
        existing: dict | None = {}
        if row[0]:
            existing = None
            with contextlib.suppress(json.JSONDecodeError, TypeError):
                loaded = json.loads(row[0])
                if isinstance(loaded, dict):
                    existing = loaded
        if existing is None:
            # Metadata it cannot read is left whole; finalize records the id.
            await db.rollback()
            return False
        existing.update(meta_patch)
        await db.execute(
            "UPDATE cc_sessions SET metadata = ?, cc_session_id = ? WHERE id = ?",
            (json.dumps(existing), cc_session_id, id),
        )
        await db.commit()
        return True
    except BaseException:
        with contextlib.suppress(Exception):
            await db.rollback()
        raise


async def _per_model_effort(db: aiosqlite.Connection, id: str, model: str) -> str | None:
    """The configured effort for ``model`` on this session's channel, or None.

    Never raises: an unreadable config or row leaves the effort unchanged, and the
    model switch itself still happens. Whether this is a SWITCH is not decided
    here: ``update_model_effort`` checks that inside its UPDATE, against the row
    as it is when the write lands.
    """
    try:
        cursor = await db.execute("SELECT channel FROM cc_sessions WHERE id = ?", (id,))
        row = await cursor.fetchone()
        if not row or not row[0]:
            return None
        from genesis.channels.config import default_effort_for_model

        effort = default_effort_for_model(row[0], model)
    except Exception:
        _logger.warning("Per-model effort lookup failed for session %s", id, exc_info=True)
        return None
    return effort.value if effort else None


async def update_model_effort(
    db: aiosqlite.Connection,
    id: str,
    *,
    model: str | None = None,
    effort: str | None = None,
) -> bool:
    """Update model and/or effort on an existing session; True when a row changed.

    See ``apply_model_effort``, which also returns the effort the row now holds."""
    return await apply_model_effort(db, id, model=model, effort=effort) is not None


async def apply_model_effort(
    db: aiosqlite.Connection,
    id: str,
    *,
    model: str | None = None,
    effort: str | None = None,
) -> str | None:
    """Update model and/or effort on an existing session; return the stored effort.

    The effort comes back from the write itself (``RETURNING``), so it is the
    effort this update left in the row, never a later read that another writer
    could have changed. None when nothing was updated (no such row, or nothing to set).

    A model given without an effort takes the session channel's per-model default
    when one is configured (``default_effort_for_model``, #4854); every model
    switch goes through here, so no caller has to remember it. The default applies
    only to a real switch, and that test runs in the same statement as the write
    (SQLite evaluates ``SET`` against the old row), so a concurrent explicit
    choice is never overwritten on a stale read. Re-stating the current model
    keeps the effort the user set.
    """
    updates = []
    params: list = []
    if model is not None and effort is None:
        default = await _per_model_effort(db, id, model)
        if default is not None:
            updates.append("effort = CASE WHEN model IS NOT ? THEN ? ELSE effort END")
            params.extend([model, default])
    if model is not None:
        updates.append("model = ?")
        params.append(model)
    if effort is not None:
        updates.append("effort = ?")
        params.append(effort)
    if not updates:
        return None
    params.append(id)
    # Run and consume the RETURNING statement as one operation: on the shared
    # server connection, execute() releases the lock before a separate fetch,
    # and another coroutine's commit would then meet a statement in progress.
    rows = await db.execute_fetchall(
        f"UPDATE cc_sessions SET {', '.join(updates)} WHERE id = ? AND client IS NULL RETURNING effort",
        tuple(params),
    )
    await db.commit()
    return rows[0][0] if rows else None


async def query_by_skill_tag(
    db: aiosqlite.Connection,
    *,
    skill_tag: str,
    status: str | None = None,
) -> list[dict]:
    """Find sessions tagged with a specific skill."""
    if status:
        cursor = await db.execute(
            """SELECT * FROM cc_sessions
               WHERE metadata LIKE ? AND status = ?
               ORDER BY started_at DESC""",
            (f'%"{skill_tag}"%', status),
        )
    else:
        cursor = await db.execute(
            """SELECT * FROM cc_sessions
               WHERE metadata LIKE ?
               ORDER BY started_at DESC""",
            (f'%"{skill_tag}"%',),
        )
    return [dict(r) for r in await cursor.fetchall()]


async def dispatch_info_for_proposals(
    db: aiosqlite.Connection,
    proposal_ids: list[str],
) -> dict[str, dict]:
    """Map ``proposal_id -> {session_id, transcript_path, output_excerpt}`` for
    ego-dispatch sessions whose ego-proposal linkage is ``ego_proposal:<id>``
    (set by ``direct_session._store_result``).

    Matches on ``COALESCE(origin_caller_context, caller_context)``: a rate-limit
    park→resume rewrites ``caller_context`` to ``rate_limit_resume:<park_id>`` and
    carries the original ``ego_proposal:<id>`` on ``origin_caller_context``, so the
    resumed (delivering) session would otherwise be invisible to this read (see
    ``rate_limit_park.effective_caller_context``). One bounded query over the
    passed id set (the caller caps it). Newest session wins per proposal — a resume
    started later than its parked original, so its output correctly supersedes.
    The excerpt is capped so the dashboard payload stays small — the full text
    lives in ``metadata.output_text`` and the CC transcript at ``transcript_path``.
    An unindexed scan of cc_sessions, acceptable for an on-demand dashboard read.
    """
    if not proposal_ids:
        return {}
    keys = [f"ego_proposal:{pid}" for pid in proposal_ids]
    placeholders = ",".join("?" * len(keys))
    _ctx = (
        "COALESCE(json_extract(metadata, '$.origin_caller_context'), "
        "json_extract(metadata, '$.caller_context'))"
    )
    cursor = await db.execute(
        f"""SELECT id AS session_id,
                   {_ctx} AS caller_context,
                   json_extract(metadata, '$.transcript_path') AS transcript_path,
                   json_extract(metadata, '$.output_text') AS output_text
            FROM cc_sessions
            WHERE json_valid(metadata)
              AND {_ctx} IN ({placeholders})
            ORDER BY started_at DESC""",
        tuple(keys),
    )
    out: dict[str, dict] = {}
    for r in await cursor.fetchall():
        cc = r["caller_context"] or ""
        pid = cc.split(":", 1)[1] if ":" in cc else ""
        if not pid or pid in out:  # newest wins (DESC order above)
            continue
        out[pid] = {
            "session_id": r["session_id"],
            "transcript_path": r["transcript_path"],
            "output_excerpt": (r["output_text"] or "")[:4000],
        }
    return out


async def get_by_session_types(
    db: aiosqlite.Connection,
    session_types: set[str],
) -> list[dict]:
    """Return all sessions whose session_type is in the given set.

    Used by the skill-effectiveness baseline computation, which then filters
    in Python on skill_tags membership. Returns [] for an empty input.
    """
    types = list(session_types)
    if not types:
        return []
    placeholders = ",".join("?" * len(types))
    cursor = await db.execute(
        f"SELECT * FROM cc_sessions WHERE session_type IN ({placeholders})",  # noqa: S608
        (*types,),
    )
    return [dict(r) for r in await cursor.fetchall()]


async def update_rate_limit(
    db: aiosqlite.Connection,
    id: str,
    *,
    rate_limited_at: str,
    rate_limit_resumes_at: str | None = None,
) -> bool:
    cursor = await db.execute(
        """UPDATE cc_sessions
           SET rate_limited_at = ?, rate_limit_resumes_at = ?
           WHERE id = ?""",
        (rate_limited_at, rate_limit_resumes_at, id),
    )
    await db.commit()
    return cursor.rowcount > 0


# How many CC sessions' running totals one row remembers (record_turn_cost). A
# row normally spans ONE CC session, and two only after a failed resume
# reconstruction, so this bounds a pathological fallback loop rather than any
# real workload: ~60 bytes per entry, rewritten on every turn. An evicted
# session that later returns has its total added whole, the reading before
# cursors existed — so the bound costs accuracy only past 16 distinct sessions.
_COST_CURSOR_LIMIT = 16


async def record_turn_cost(
    db: aiosqlite.Connection,
    id: str,
    *,
    cc_session_id: str,
    reported_cost_usd: float,
    cumulative: bool,
    input_tokens: int = 0,
    output_tokens: int = 0,
) -> bool:
    """Record one conversation turn's cost on a row that SUMS turns.

    From CC 2.1.277 a RESUMED session reports a session-cumulative
    ``total_cost_usd`` (see ``CCOutput.cost_is_cumulative``). Adding that value
    re-adds every earlier turn, so this records the DIFFERENCE from the last total
    reported for the same CC session. Those totals are kept per CC session in
    ``metadata.cost_cursors`` = ``{cc_session_id: total}``, because one row can
    span several and return to one: ``_reconstruct_resume`` may degrade to a fresh
    CC session on the same row, and a later turn may resume the original again.

    Rules, for a report with a non-empty CC session id:

    - per-call (``cumulative`` False): added whole;
    - cumulative, no cursor for this CC session: added whole — the only reading;
    - cumulative, at or above its cursor: adds ``reported - cursor``;
    - cumulative, BELOW its cursor: adds nothing. CC saves a session's totals only
      when its process EXITS, so a process killed after reporting T(k) leaves the
      next resume restoring the older T(k-1) and reporting T(k-1) + c. Adding that
      whole would count the earlier session twice; adding nothing under-counts the
      one call, c. The smaller error wins.

    Every report with an id moves that session's cursor, including a per-call
    one: after a CC upgrade under a live row, the first running total is diffed
    against the last per-call figure, under-counting that turn once rather than
    re-adding the session. A row active at deploy time has no cursor, so its first
    cumulative report is added whole once; earlier over-counted rows are not
    repaired. An empty id never reads or writes a cursor. Tokens are always per
    call and always added. Corrupt ``metadata`` is treated as ``{}`` (as
    ``merge_metadata`` does) and rewritten with the cursor. Turns on one row are
    serialised by the conversation loop's per-session lock, which is what makes
    this read-modify-write safe.
    """
    cursor = await db.execute("SELECT metadata FROM cc_sessions WHERE id = ?", (id,))
    row = await cursor.fetchone()
    if row is None:
        return False
    meta: dict = {}
    if row[0]:
        try:
            loaded = json.loads(row[0])
            if isinstance(loaded, dict):
                meta = loaded
        except (json.JSONDecodeError, TypeError):
            meta = {}
    reported = float(reported_cost_usd or 0.0)
    cursors = meta.get("cost_cursors")
    if not isinstance(cursors, dict):
        cursors = {}
    prev = cursors.get(cc_session_id) if cc_session_id else None
    delta = reported
    if cumulative and isinstance(prev, (int, float)) and not isinstance(prev, bool):
        # Below the cursor means restored-older totals (see the docstring): 0.
        delta = max(reported - float(prev), 0.0)
    if cc_session_id:
        cursors.pop(cc_session_id, None)  # re-insert last: dict order = recency
        cursors[cc_session_id] = reported
        while len(cursors) > _COST_CURSOR_LIMIT:
            cursors.pop(next(iter(cursors)))
        meta["cost_cursors"] = cursors
    cursor = await db.execute(
        """UPDATE cc_sessions
           SET cost_usd = COALESCE(cost_usd, 0) + ?,
               input_tokens = COALESCE(input_tokens, 0) + ?,
               output_tokens = COALESCE(output_tokens, 0) + ?,
               metadata = ?
           WHERE id = ?""",
        (delta, input_tokens, output_tokens, json.dumps(meta), id),
    )
    await db.commit()
    return cursor.rowcount > 0


async def delete(db: aiosqlite.Connection, id: str) -> bool:
    # Agent receipts are retained retry/correlation anchors, not disposable jobs.
    cursor = await db.execute(
        "DELETE FROM cc_sessions WHERE id = ? AND COALESCE(source_tag, '') != 'agent_api'",
        (id,),
    )
    await db.commit()
    return cursor.rowcount > 0


# -- Extraction helpers -------------------------------------------------------


async def get_all_cc_session_ids(db: aiosqlite.Connection) -> set[str]:
    """Return set of all non-null cc_session_id values."""
    cursor = await db.execute(
        "SELECT cc_session_id FROM cc_sessions WHERE cc_session_id IS NOT NULL"
    )
    return {row[0] for row in await cursor.fetchall()}


async def register_from_filesystem(
    db: aiosqlite.Connection,
    *,
    id: str,
    cc_session_id: str,
    started_at: str,
    status: str = "completed",
    completed_at: str | None = None,
) -> bool:
    """Auto-register a session discovered from filesystem transcripts.

    Uses INSERT OR IGNORE so duplicates are silently skipped.
    Returns True if a new row was inserted.

    The CALLER decides ``status`` from liveness evidence (fresh heartbeat /
    transcript mtime) — the old hardcoded ``'completed'`` recorded LIVE
    sessions as finished (measured 2026-09-04: a session with a 4-second-old
    heartbeat carried status='completed'). A dead adoption should pass
    ``completed_at`` (best-known end = transcript mtime) so terminal rows
    carry an honest timestamp.

    Convention note (load-bearing): terminal-adopted/registered rows use
    ``id == cc_session_id``, unlike ``create()``'s uuid4-plus-link — the
    equality is the discriminator the reaper's pid fast path and the
    heartbeat repair use to touch ONLY terminal rows.
    """
    cursor = await db.execute(
        "INSERT OR IGNORE INTO cc_sessions "
        "(id, cc_session_id, session_type, model, source_tag, "
        " status, started_at, last_activity_at, completed_at) "
        "VALUES (?, ?, 'foreground', 'unknown', 'foreground', ?, ?, ?, ?)",
        (id, cc_session_id, status, started_at, started_at, completed_at),
    )
    await db.commit()
    return cursor.rowcount > 0


async def register_voice_session(
    db: aiosqlite.Connection,
    *,
    id: str,
    started_at: str,
    channel: str = "voice_s2s",
    satellite_id: str | None = None,
) -> bool:
    """Register a voice conversation session for memory extraction.

    Voice sessions are not CC invocations: they carry ``source_tag='voice'``
    so extraction picks them up while the CC-budget counter and ego
    capability aggregator exclude them. ``session_type='foreground'`` is the
    closest CHECK-constraint member (user-facing conversation).

    INSERT OR IGNORE + deterministic ids (uuid5 of the external session id)
    make re-registration idempotent across restarts and replays.
    Returns True if a new row was inserted.
    """
    # WS-3: voice is a gateway channel — far-field, multi-speaker STT means the
    # user_text may be a non-owner human in the room, so it is NOT owner-attended
    # (is_owner_attended_channel excludes it). Stamp external_untrusted durably so
    # reflection_window_origin (which reads cc_sessions.origin_class) treats a
    # reflection overlapping a voice session as external and does NOT launder its
    # user_model_delta to first_party. A speaker-authenticated upgrade to owner is
    # future W1b work. NULL would read as first_party — the exact hole this closes.
    cursor = await db.execute(
        "INSERT OR IGNORE INTO cc_sessions "
        "(id, cc_session_id, session_type, channel, model, source_tag, "
        " status, started_at, last_activity_at, satellite_id, origin_class) "
        "VALUES (?, ?, 'foreground', ?, 'voice', 'voice', "
        " 'active', ?, ?, ?, 'external_untrusted')",
        (id, id, channel, started_at, started_at, satellite_id),
    )
    await db.commit()
    return cursor.rowcount > 0


async def complete_orphaned_voice_sessions(
    db: aiosqlite.Connection,
    *,
    idle_before: str,
) -> int:
    """Mark ``active`` voice sessions idle since before ``idle_before`` completed.

    Voice sessions never survive a server restart, but the foreground
    session_type exempts them from ``cleanup_stale`` — without this, a crash
    between conversation start and close leaves an ``active`` row forever.
    The idle gate (appends refresh last_activity_at) protects a conversation
    that is live at heal time, so this is safe at boot AND from the daily
    hygiene job.
    """
    # completed_at = the row's OWN last activity, not sweep time: the best-
    # known end of an orphan is its last sign of life; sweep-time would
    # inflate snapshot durations by up to the sweep interval.
    cursor = await db.execute(
        "UPDATE cc_sessions SET status = 'completed', "
        "completed_at = last_activity_at "
        "WHERE source_tag = 'voice' AND status = 'active' "
        "  AND last_activity_at < ?",
        (idle_before,),
    )
    await db.commit()
    return cursor.rowcount


async def external_transcript_owner(db: aiosqlite.Connection, row_id: str, transcript_id: str) -> bool:
    """A queued rebuild can outlive the row that originally scheduled it."""
    cursor = await db.execute(
        "SELECT 1 FROM cc_sessions WHERE client IS NOT NULL "
        "AND (id = ? OR cc_session_id = ?) LIMIT 1", (row_id, transcript_id),
    )
    return await cursor.fetchone() is not None


async def get_extractable(
    db: aiosqlite.Connection,
    *,
    source_tags: tuple[str, ...],
    statuses: tuple[str, ...] = ("active", "completed", "checkpointed"),
) -> list[dict]:
    """Query sessions eligible for memory extraction."""
    tag_ph = ",".join("?" for _ in source_tags)
    status_ph = ",".join("?" for _ in statuses)
    cursor = await db.execute(
        f"SELECT id, cc_session_id, source_tag, last_extracted_at, "
        f"       last_extracted_line, last_extracted_byte, started_at "
        f"FROM cc_sessions "
        f"WHERE client IS NULL AND source_tag IN ({tag_ph}) "
        f"  AND status IN ({status_ph}) "
        f"ORDER BY started_at DESC",
        (*source_tags, *statuses),
    )
    columns = [d[0] for d in cursor.description]
    return [dict(zip(columns, row, strict=True)) for row in await cursor.fetchall()]


async def update_extraction_watermark(
    db: aiosqlite.Connection,
    id: str,
    *,
    last_extracted_line: int,
    last_extracted_at: str,
    last_extracted_byte: int | None = None,
) -> bool:
    """Update the extraction watermark for a session.

    ``last_extracted_byte`` is the incremental-resume hint (byte offset of the
    START of line ``last_extracted_line``). When None the column is left
    untouched, preserving any prior value — callers that computed a byte offset
    pass it; legacy/reference paths omit it.
    """
    if last_extracted_byte is None:
        cursor = await db.execute(
            "UPDATE cc_sessions SET last_extracted_at = ?, last_extracted_line = ? WHERE id = ?",
            (last_extracted_at, last_extracted_line, id),
        )
    else:
        cursor = await db.execute(
            "UPDATE cc_sessions SET last_extracted_at = ?, last_extracted_line = ?, "
            "last_extracted_byte = ? WHERE id = ?",
            (last_extracted_at, last_extracted_line, last_extracted_byte, id),
        )
    await db.commit()
    return cursor.rowcount > 0


async def get_lesson_built_through(db: aiosqlite.Connection, id: str) -> str | None:
    """The ``tool_use_id`` of the last tool entry the lesson builder judged (#4807)."""
    cursor = await db.execute("SELECT lesson_built_through FROM cc_sessions WHERE id = ?", (id,))
    row = await cursor.fetchone()
    return row[0] if row else None


async def has_session(db: aiosqlite.Connection, id: str) -> bool:
    """Whether the ``cc_sessions`` row exists (a NULL marker and a missing row
    both read as None from :func:`get_lesson_built_through`)."""
    cursor = await db.execute("SELECT 1 FROM cc_sessions WHERE id = ?", (id,))
    return await cursor.fetchone() is not None


async def advance_lesson_built_through(
    db: aiosqlite.Connection,
    id: str,
    *,
    expected: str | None,
    new: str,
) -> bool:
    """Move the lesson builder's progress marker from ``expected`` to ``new``.

    Compare-and-set: the update applies only while the stored value is still
    ``expected``, so a second process running a full cycle
    (``scripts/backfill_session_memories.py`` beside the server) cannot move the
    marker backwards. False when it did not apply, including when the row is gone.
    """
    cursor = await db.execute(
        "UPDATE cc_sessions SET lesson_built_through = ? WHERE id = ? AND lesson_built_through IS ?",
        (new, id, expected),
    )
    await db.commit()
    return cursor.rowcount > 0


async def get_keywords(db: aiosqlite.Connection, id: str) -> str | None:
    """Get the keywords string for a session."""
    cursor = await db.execute(
        "SELECT keywords FROM cc_sessions WHERE id = ?",
        (id,),
    )
    row = await cursor.fetchone()
    return row[0] if row else None


async def update_topic_and_keywords(
    db: aiosqlite.Connection,
    id: str,
    *,
    topic: str,
    keywords: str,
    topic_updated_at: str | None = None,
) -> bool:
    """Update the session topic and keywords index.

    Stamps ``topic_updated_at`` alongside. ``last_extracted_at`` is NOT a
    substitute and must not be used as the topic's age: it is written by
    ``update_extraction_watermark``, a different function, and the extraction
    job advances it unconditionally while calling THIS function only when it
    actually has a topic. MEASURED on a live install: 219 of 899 rows carry a
    watermark with no topic. The concurrent-session peer line compares this
    stamp against the charter's ``mission_updated_at`` to decide which is the
    more recent account of what a session is doing; using the watermark there
    would let a pass that produced no topic suppress a genuinely newer mission.
    """
    from datetime import UTC, datetime  # local, matching this module's idiom

    stamp = topic_updated_at or datetime.now(UTC).isoformat()
    cursor = await db.execute(
        "UPDATE cc_sessions SET topic = ?, keywords = ?, topic_updated_at = ? WHERE id = ?",
        (topic, keywords, stamp, id),
    )
    await db.commit()
    return cursor.rowcount > 0


# -- Aggregate helpers (morning report, etc.) ---------------------------------


async def get_status_counts(
    db: aiosqlite.Connection,
    *,
    hours: int = 24,
) -> dict[str, int]:
    """Count sessions by status within the given time window.

    Compares through ``julianday()`` on BOTH operands, for the reason the
    snapshot reader documents: ``started_at`` is ISO-8601 text with a ``T``
    while ``datetime('now', …)`` renders with a SPACE, and ``T`` (0x54) sorts
    after ``' '`` (0x20) — so a lexical compare admits every row sharing the
    cutoff's calendar date regardless of its time.

    The size of the error is therefore TIME-OF-DAY dependent, not a constant:
    it is zero just after midnight UTC and grows through the day as more rows
    fall inside the over-admitted date. MEASURED on the live table on
    2026-09-23, three times across ~90 minutes, the lexical form returned 45
    where this one returned 41, then 36, then 33 — same defect, three
    different numbers, which is why the mechanism is stated here and the
    figure is not.
    """
    cursor = await db.execute(
        "SELECT status, COUNT(*) FROM cc_sessions "
        "WHERE julianday(started_at) >= julianday('now', ? || ' hours') "
        "GROUP BY status",
        (f"-{hours}",),
    )
    return {row[0]: row[1] for row in await cursor.fetchall()}


async def get_recent_topics(
    db: aiosqlite.Connection,
    *,
    hours: int = 24,
    session_type: str = "foreground",
    limit: int = 15,
) -> list[str]:
    """Get recent non-empty session topics.

    ``julianday()`` on both operands — same reason as ``get_status_counts``
    above: a lexical ISO-vs-``datetime('now')`` compare widens the window to
    the whole cutoff calendar date.
    """
    cursor = await db.execute(
        "SELECT topic FROM cc_sessions "
        "WHERE julianday(started_at) >= julianday('now', ? || ' hours') "
        "AND session_type = ? "
        "AND topic != '' AND topic IS NOT NULL "
        "ORDER BY started_at DESC LIMIT ?",
        (f"-{hours}", session_type, limit),
    )
    return [row[0] for row in await cursor.fetchall()]


async def any_external_session_overlapping(
    db: aiosqlite.Connection,
    *,
    since_iso: str,
    end_iso: str,
) -> bool:
    """True iff any ``external_untrusted`` session's lifespan OVERLAPS the
    window [since_iso, end_iso] (WS-3 gate-2 run-level provenance aggregate).

    Reflection runs are ABOUT a tick window, not one session — the reflection
    context carries no per-session refs, so the honest granularity is: did any
    external-origin session overlap the material window?

    Overlap, not a point test on ``last_activity_at``: that column is set at
    creation for background sessions and only advanced by the foreground
    ``update_activity`` path, so a long-running inbox/direct session that
    STARTED before the window but is still active (or completed) inside it
    would have a stale ``last_activity_at`` and be missed by a naive
    ``last_activity_at >= since`` filter. A session overlaps iff it started
    at/before the window end AND either it is still active OR its last
    recorded activity is at/after the window start. Conservative direction:
    over-tag external (a still-active external session always counts), never
    under-tag. NULL ``origin_class`` rows (foreground / pre-substrate /
    first-party dispatch) never match.
    """
    cursor = await db.execute(
        """SELECT 1 FROM cc_sessions
           WHERE origin_class = 'external_untrusted'
             AND started_at <= ?
             AND (status = 'active' OR last_activity_at >= ?)
           LIMIT 1""",
        (end_iso, since_iso),
    )
    return await cursor.fetchone() is not None


# Material window for the reflection-run provenance aggregate. Light
# reflections run on an adaptive cadence well under an hour; 60 minutes
# over-covers deliberately (conservative direction: over-tag external, never
# under-tag). Shadow data will show whether this needs tightening.
REFLECTION_ORIGIN_WINDOW_MINUTES = 60

_logger = logging.getLogger(__name__)


async def reflection_window_origin(db: aiosqlite.Connection, *, end_iso: str) -> str:
    """Run-level origin aggregate for a reflection ending at ``end_iso``.

    Returns ``"external_untrusted"`` iff any external-origin session was
    active in the material window, else ``"first_party"``. NEVER raises —
    reflection delta writes must not break on a provenance lookup; on any
    error it defaults to first_party (shadow-safe: gate-2 self-guards to no
    row for first_party, and nothing enforces on this value).
    """
    try:
        from datetime import datetime, timedelta

        since = (
            datetime.fromisoformat(end_iso) - timedelta(minutes=REFLECTION_ORIGIN_WINDOW_MINUTES)
        ).isoformat()
        if await any_external_session_overlapping(db, since_iso=since, end_iso=end_iso):
            return "external_untrusted"
    except Exception:
        _logger.debug("reflection_window_origin failed; defaulting first_party", exc_info=True)
    return "first_party"
