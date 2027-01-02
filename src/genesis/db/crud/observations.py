"""CRUD operations for observations table."""

from __future__ import annotations

import contextlib
import hashlib
import logging
import uuid
from collections.abc import Collection
from datetime import UTC, datetime, timedelta

import aiosqlite

logger = logging.getLogger(__name__)

# WS-3 read-side origin gate. The origin classes trusted to surface content into
# laundering-critical LLM context (essential_knowledge L1, the reflection /
# perception prompt pipeline). NULL is EXCLUDED (fail-closed): after the origin
# backfill (migration 0085) an unstamped row is an UNKNOWN-origin row, and an
# unknown-origin observation must never reach a privileged surface.
#
# Two forms of the SAME trusted set:
#  - SAFE_SURFACING_ORIGINS — for observations.query(origin_class_in=...) callers.
#  - SAFE_ORIGIN_SQL — a raw predicate for the two essential_knowledge readers
#    that build SQL directly (not via query()).
# Literals (not imported from memory.provenance) to avoid a crud→memory layering
# cycle; pinned equal to provenance.ORIGIN_OWNER/ORIGIN_FIRST_PARTY by
# tests/test_db/test_observations.py::test_safe_surfacing_origins_match_constants.
SAFE_SURFACING_ORIGINS: tuple[str, str] = ("owner", "first_party")
SAFE_ORIGIN_SQL = "origin_class IN ('owner', 'first_party')"

# Types that should NEVER expire — the observation IS the authoritative record.
_PERMANENT_TYPES: frozenset[str] = frozenset(
    {
        "feedback_rule",  # Learned behavioral rules
        "genesis_version_baseline",  # Single reference point, replaced on next version
        "cc_version_baseline",  # Single reference point, replaced on next version
        "execution_challenge",  # Task failure post-mortem — resolved manually
        # A milestone crossing is a one-time historical fact, and the
        # observation IS the wake-up for work parked behind that number.
        # Under the 14-day default it would expire before anyone acted on
        # it, which turns the watcher that wrote it into a no-op nobody
        # notices — the exact silent-miss this whole mechanism exists to
        # prevent. Permanent, and resolved by hand like the rows above.
        "repo_milestone_reached",
    }
)

# Observation types that are Genesis-internal telemetry and should NOT surface
# to the user in morning reports or the dashboard observations panel.
# Everything else surfaces by default — new types are user-visible unless
# explicitly excluded here.  Canonical source — imported by morning_report.py
# and dashboard routes.
INTERNAL_OBS_TYPES: frozenset[str] = frozenset(
    {
        # Reflection / awareness lifecycle
        "awareness_tick",
        "micro_reflection",
        "light_reflection",
        "deep_reflection",
        "reflection_observation",
        "reflection_summary",
        "reflection_output",
        "light_escalation_pending",
        "light_escalation_resolved",
        "light_reflection_candidate",
        # Session/conversation telemetry — per-session pivots; consumed internally
        # by L1 essential-knowledge (queried by type directly), never user-facing.
        "conversation_pivot",
        # Memory internals
        "memory_operation_executed",
        "memory_operation",
        "memory_index",
        "cc_memory_file",
        "merged_observation",
        # Version tracking internals
        "version_current",
        "version_change",
        "genesis_version_change",
        "cc_version_baseline",
        "cc_version_available",
        "genesis_version_baseline",
        "genesis_update_available",
        "genesis_update_failed",
        # Build / project state
        "build_state",
        "project_context",
        "model_downgrade",
        # Triage telemetry
        "triage_depth_3",
        "triage_depth_4",
        # Development internals
        "bugfix_committed",
        "interpretation_correction",
        "scope_clarification",
        "feedback_rule",
        # CC silent-cap detection — per-empty telemetry rows. Internal: only the
        # aggregate infrastructure_alert (raised by the awareness cap detector when
        # a run of these accumulates) surfaces to the user.
        "cc_cap_empty_event",
        # GitHub account-activity monitor — the Telegram ping (priority) and the
        # 6h digest campaign are the delivery paths; these rows must NOT surface
        # via the generic observation surfacers (would double-notify).
        "github_account_activity",
        "github_actor_seen",
        # Owed first-time ping the monitor retries each tick until delivered —
        # internal retry state, never a user-facing surface.
        "github_ping_pending",
        # Career-outreach monitor — per-draft "already nudged the owner" dedup
        # marker. The owner nudge (Telegram) is the delivery path; these rows must
        # NOT surface via the generic observation surfacers (would double-notify).
        "career_outreach_nudged",
        # Career bite-relay — per (company, stage) "already relayed this advance"
        # dedup marker. A stage-advance is a POINT EVENT; the owner Telegram nudge is
        # the delivery path, so these rows must NOT surface via the generic surfacers.
        "career_bite",
        # Ego questions channel — the Telegram question itself + the reactive
        # signal are the delivery paths. Surfacing user_reply would echo the
        # user's own answer back at them (double-notify); no_reply/not_delivered
        # are internal ego state.
        "user_reply",
        "no_reply",
        "not_delivered",
        # A runtime-minted connectivity observation (and similar
        # infrastructure alerts) must NOT surface to the user via the
        # generic observation surfacers (morning report, dashboard, scheduler),
        # as they are internal status signals, not user-facing outages.
        "connectivity_outage",
    }
)

# Default TTL for types not explicitly listed. Any new type that appears without
# an entry in _TTL_BY_TYPE gets this default + a warning log so we notice and
# categorize it properly.
_DEFAULT_TTL = timedelta(days=14)

# TTL per observation type. Canonical source — observation_writer.py imports from here.
_TTL_BY_TYPE: dict[str, timedelta] = {
    # ── 3-day (ephemeral) ──────────────────────────────────────────────
    "awareness_tick": timedelta(days=3),
    "light_reflection": timedelta(days=3),
    "reflection_summary": timedelta(days=3),
    "reflection_output": timedelta(days=3),
    "surplus_candidate": timedelta(days=3),
    "memory_operation_executed": timedelta(days=3),
    "cc_version_available": timedelta(days=3),
    "version_change": timedelta(days=3),
    "dead_letter_replay": timedelta(days=3),
    "light_reflection_candidate": timedelta(days=3),
    "process_reaper_kill": timedelta(days=3),
    "operational_alert": timedelta(days=3),
    # Ego questions channel — unanswered/undelivered are transient ego state.
    "no_reply": timedelta(days=3),
    "not_delivered": timedelta(days=3),
    "infrastructure_alert": timedelta(days=3),
    # A runtime-minted connectivity observation (#2325) — transient, self-resolving
    # and re-fireable runtime condition; same 3d tier as infrastructure_alert.
    # Registered explicitly so writes do not log "Unknown observation type".
    "connectivity_outage": timedelta(days=3),
    # ego cycle liveness: self-resolving + re-fireable, so a long TTL only delays
    # the next re-fire; matches infrastructure_alert. Surfaces in the dashboard
    # observations panel (deliberately NOT in INTERNAL_OBS_TYPES).
    "ego_alert": timedelta(days=3),
    "cc_cap_empty_event": timedelta(days=3),
    "strategic_reflection": timedelta(days=3),
    # ── 1-day (transient) ──────────────────────────────────────────────
    "light_escalation_resolved": timedelta(days=1),
    "light_escalation_pending": timedelta(days=1),
    "task_detected": timedelta(days=1),
    "model_downgrade": timedelta(days=1),
    # ── 7-day (version tracking, operational) ──────────────────────────
    # A captured user answer stays readable across a week of ego cycles.
    "user_reply": timedelta(days=7),
    "conversation_pivot": timedelta(days=7),
    "genesis_version_change": timedelta(days=7),
    "memory_index": timedelta(days=7),
    "db_maintenance": timedelta(days=7),
    "backup_verification": timedelta(days=7),
    "scheduled_review": timedelta(days=7),
    "micro_reflection": timedelta(days=7),
    "deep_reflection": timedelta(days=7),
    "reflection_observation": timedelta(days=7),
    "version_current": timedelta(days=7),
    "cc_memory_file": timedelta(days=7),
    "contradiction": timedelta(days=7),
    "pending_question": timedelta(days=7),
    "question_response": timedelta(days=7),
    "init_degradation": timedelta(days=7),
    "procedure_quarantined": timedelta(days=7),
    "escalation_to_user_ego": timedelta(days=7),
    "sentinel_escalated": timedelta(days=7),
    "guardian_diagnosis": timedelta(days=7),
    "infrastructure_drift": timedelta(days=7),
    # A server stop the exit watchdog cut off (runtime/stop_record.py), naming
    # the threads that held it. 30 days, about four times the journal's
    # retention on a live install, so a cutoff can still be traced to its
    # thread at a weekly look.
    "server_stop_cutoff": timedelta(days=30),
    # A dispatched session blocked against a user-gated wall (scripts/hooks/
    # needs_user.py). By construction there is no legitimate instance — the
    # session cannot pass it and will not recover — so it is an operator action
    # item, not ephemeral noise: 7d, not the 3d alert tier. Listed explicitly
    # because an unlisted type takes the 14d default AND logs an unknown-type
    # warning on every single write.
    "background_session_blocked_needs_user": timedelta(days=7),
    # entity-resolution adjudication run summaries — a per-run diagnostic
    # observation (memory/entity_adjudication.py), same class as guardian_diagnosis.
    "entity_adjudication": timedelta(days=7),
    # ── 14-day (learning artifacts & assessments — also the DEFAULT) ───
    "build_state": timedelta(days=14),
    "project_context": timedelta(days=14),
    "learning": timedelta(days=14),
    "learning_regression": timedelta(days=14),
    "skill_evolution": timedelta(days=14),
    "scope_clarification": timedelta(days=14),
    "interpretation_correction": timedelta(days=14),
    "merged_observation": timedelta(days=14),
    "self_assessment": timedelta(days=14),
    "quality_drift": timedelta(days=14),
    "quality_calibration": timedelta(days=14),
    "user_model_delta": timedelta(days=14),
    "capability_improvement": timedelta(days=14),
    "strategic_analysis": timedelta(days=14),
    # Legacy process-discovery audit type. The global sweep is observation-only;
    # this name is retained for historical consumers and a multi-day audit window.
    "process_reaper_would_kill": timedelta(days=14),
    # ── 30-day (intake signals, need processing time) ──────────────────
    "finding": timedelta(days=30),
    "bugfix_committed": timedelta(days=30),
    "user_signal": timedelta(days=30),
    "user_model_gap": timedelta(days=30),
    "reference_pointer": timedelta(days=30),
    "user_profile": timedelta(days=30),
    "test_isolation_gap": timedelta(days=30),
    "operational_gap": timedelta(days=30),
    "interaction_theme": timedelta(days=30),
    # ── GitHub steward (account-activity monitor) ──────────────────────
    # Activity events kept 30d for the 6h digest campaign to consume. The
    # per-actor "seen" marker is written once (first sighting) and never
    # deleted — the expiry sweep only flips resolved=1, it does not purge rows,
    # and exists_by_hash checks all rows regardless of resolved state, so a
    # contributor never decays back to "first-time". If a real purge job is ever
    # added, give this type a no-expiry TTL to preserve that invariant.
    "github_account_activity": timedelta(days=30),
    "github_actor_seen": timedelta(days=90),
    # Owed first-time ping, retried each ~2h tick. 7d cap: if a ping cannot be
    # delivered for a week something is badly wrong and the 30d activity row is
    # the backstop; short so an abandoned marker cannot linger.
    "github_ping_pending": timedelta(days=7),
    # Career-outreach monitor — per-draft "already nudged" dedup marker. 30d:
    # long enough that a still-open staged draft is not re-nudged, bounded so an
    # abandoned marker cannot linger. The external engine's own staged-draft state is
    # the source of truth for draft counts; this row only records "owner already nudged".
    "career_outreach_nudged": timedelta(days=30),
    # Career bite-relay — per (company, stage) advance-relayed dedup marker. 365d
    # (vs 30d for the re-emittable "N staged" nudge marker): a stage advance is a
    # POINT EVENT, so the marker must permanently suppress a re-nudge across a full
    # search cycle — long enough that a company sitting in one stage for months never
    # re-fires. Checked with unresolved_only=False (a point event never re-emits).
    # This TTL bounds the MARKER, not the guarantee: past 365d the row ages out, but the
    # relay then re-derives it from the UNWINDOWED `outreach_history` delivered-topic
    # lookup (`outreach.delivered_topic_exists`), which has no retention prune. So the
    # at-most-once contract outlives this window by design — the TTL only keeps the
    # observations table from carrying a marker it no longer needs to answer from.
    "career_bite": timedelta(days=365),
    # cognitive self-mod rollback audit (operator-visible correction event)
    "self_mod_rollback": timedelta(days=30),
    # skill-edit Critic shadow verdicts (WS1) — kept 30d (vs 14d for the
    # skill_evolution/skill_proposal events) so a multi-week shadow-bake
    # adjudication window survives. NOT in INTERNAL_OBS_TYPES: flagged
    # (high-priority) verdicts stay visible during the bake.
    "skill_edit_critic": timedelta(days=30),
    # skill-replay held-out gate verdicts (WS1) — same 30d shadow-bake window
    # as the diff-screen critic; a regression verdict is high-priority so it
    # stays visible for adjudication.
    "skill_replay_verdict": timedelta(days=30),
    # ── 60-day (action-required, real issues) ──────────────────────────
    # skill_proposal: the propose-only human-review queue — an autonomous skill
    # edit staged for a human/CC to review + apply. Must NOT self-erase quickly
    # (resolve_expired auto-resolves on TTL), which would silently empty the
    # only safety queue; 60d gives real review headroom.
    "skill_proposal": timedelta(days=60),
    "bug_identified": timedelta(days=60),
    "tech_debt": timedelta(days=60),
    "architecture_risk": timedelta(days=60),
    "concurrency_risk": timedelta(days=60),
    # ── Special: genesis update tracking ───────────────────────────────
    "genesis_update_available": timedelta(days=30),
    "genesis_update_failed": timedelta(days=30),
    # ── Memory operations ──────────────────────────────────────────────
    "memory_operation": timedelta(days=3),
    "quarantined_reflection": timedelta(days=14),
    "code_audit": timedelta(days=14),
    "cc_memory_staleness": timedelta(days=14),
    # WS-M PR-2 self-observation ideation — self-directed audits / gap-cluster /
    # unblock / prompt-review output routed here (instead of the immortal KB) by
    # surplus/intake.py Step 3a. Meta-observations about Genesis's own state:
    # NOT in INTERNAL_OBS_TYPES (they surface in the dashboard observations panel
    # for review), written at priority="low" so they never crowd the capped
    # morning-report digest. 14d matches the sibling audit/meta types above.
    "gap_clustering": timedelta(days=14),
    "wing_audit": timedelta(days=14),
    "self_unblock": timedelta(days=14),
    "memory_audit": timedelta(days=14),
    "procedure_audit": timedelta(days=14),
    "prompt_effectiveness_review": timedelta(days=14),
    # provider_failure resolves on breaker recovery (ProviderEscalation); the
    # explicit TTL is only a backstop for a provider that never comes back
    # (= the previous implicit default, made explicit to silence the warning).
    "provider_failure": timedelta(days=14),
}
_TTL_PREFIX: list[tuple[str, timedelta]] = [
    ("triage_depth_", timedelta(days=30)),
]


def _compute_ttl(obs_type: str) -> timedelta | None:
    """Look up TTL for an observation type.

    Returns None only for types in _PERMANENT_TYPES. All other unknown
    types get _DEFAULT_TTL (14 days) with a warning log. A namespaced
    ``untrusted:<type>`` gets ``<type>``'s TTL, and never None.
    """
    from genesis.memory.provenance import UNTRUSTED_OBS_PREFIX

    if obs_type.startswith(UNTRUSTED_OBS_PREFIX):
        # A row written by an untrusted session keeps its original type's TTL,
        # but never permanent retention: that is for Genesis's own records. The
        # type is free-form, so a repeated prefix is stripped in a loop.
        base = obs_type
        while base.startswith(UNTRUSTED_OBS_PREFIX):
            base = base[len(UNTRUSTED_OBS_PREFIX):]
        return _DEFAULT_TTL if base in _PERMANENT_TYPES else _compute_ttl(base)

    if obs_type in _PERMANENT_TYPES:
        return None

    ttl = _TTL_BY_TYPE.get(obs_type)
    if ttl is not None:
        return ttl

    for prefix, prefix_ttl in _TTL_PREFIX:
        if obs_type.startswith(prefix):
            return prefix_ttl

    logger.warning(
        "Unknown observation type %r — assigning default TTL of %d days. "
        "Add it to _TTL_BY_TYPE for explicit categorization.",
        obs_type,
        _DEFAULT_TTL.days,
    )
    return _DEFAULT_TTL


def _resolve_origin(origin_class: str | None, source: str) -> str | None:
    """WS-3 write-boundary origin derivation for an observation row.

    Delegates to :func:`genesis.memory.provenance.derive_observation_origin`
    (explicit → session env → source-string → None/fail-closed). Local import
    keeps the db.crud layer free of a module-level memory dependency. Returns
    ``None`` for an unknown source BY DESIGN — the read side treats ``None`` as
    external, so a missed writer degrades to cosmetically-excluded, never trusted.
    """
    from genesis.memory.provenance import derive_observation_origin

    return derive_observation_origin(origin_class=origin_class, source=source)


async def create(
    db: aiosqlite.Connection,
    *,
    id: str,
    source: str,
    type: str,
    content: str,
    priority: str,
    created_at: str,
    person_id: str | None = None,
    category: str | None = None,
    speculative: int = 0,
    expires_at: str | None = None,
    content_hash: str | None = None,
    skip_if_duplicate: bool = False,
    origin_class: str | None = None,
) -> str | None:
    origin_class = _resolve_origin(origin_class, source)

    # Auto-compute content_hash if not provided
    if content_hash is None and content and content.strip():
        content_hash = hashlib.sha256(content.encode()).hexdigest()

    # Auto-TTL: compute expires_at if not explicitly provided
    if expires_at is None:
        ttl = _compute_ttl(type)
        if ttl:
            try:
                created_dt = datetime.fromisoformat(created_at)
                if created_dt.tzinfo is None:
                    created_dt = created_dt.replace(tzinfo=UTC)
                expires_at = (created_dt + ttl).isoformat()
                logger.debug("Auto-TTL: type=%s, expires_at=%s", type, expires_at)
            except (ValueError, TypeError):
                pass  # Invalid created_at — skip TTL, don't fail the write

    params = (
        id,
        person_id,
        source,
        type,
        category,
        content,
        priority,
        speculative,
        created_at,
        expires_at,
        content_hash,
        origin_class,
    )

    if skip_if_duplicate and content_hash is not None:
        # Atomic dedup: one INSERT … WHERE NOT EXISTS statement. A separate
        # SELECT-then-INSERT is NOT a cross-process guard — two writers can
        # both pass the check before either commits. SQLite serializes
        # writers, so a single statement is race-free without needing a
        # schema-level unique index (which would change semantics for every
        # other observation writer).
        cursor = await db.execute(
            # WS-3: dedup identity includes origin_class (NULL-safe IS) so a
            # less-trusted duplicate can't suppress a more-trusted one — e.g. a
            # gateway (external) task_detected must NOT block the owner's identical
            # Telegram/terminal request from being recorded with owner authority.
            # Same-origin duplicates still dedup (monitors are single-origin).
            """INSERT INTO observations
               (id, person_id, source, type, category, content, priority,
                speculative, created_at, expires_at, content_hash, origin_class)
               SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
               WHERE NOT EXISTS (
                   SELECT 1 FROM observations
                   WHERE source = ? AND content_hash = ? AND resolved = 0
                     AND origin_class IS ?
               )""",
            (*params, source, content_hash, origin_class),
        )
        await db.commit()
        if cursor.rowcount == 0:
            logger.debug(
                "Observation dedup: skipping duplicate (source=%s, hash=%s)",
                source,
                content_hash[:12],
            )
            return None
        return id

    await db.execute(
        """INSERT INTO observations
           (id, person_id, source, type, category, content, priority,
            speculative, created_at, expires_at, content_hash, origin_class)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        params,
    )
    await db.commit()
    return id


# ---------------------------------------------------------------------------
# Sync version (for hook use — must be fast, no async overhead)
# ---------------------------------------------------------------------------


def create_sync(
    db_path: str,
    *,
    source: str,
    type: str,
    content: str,
    priority: str,
    category: str | None = None,
    content_hash: str | None = None,
    origin_class: str | None = None,
    skip_if_duplicate: bool = True,
    timeout: float = 1.0,
) -> bool:
    """Record an observation from a PreToolUse/PostToolUse hook. Never raises.

    Hooks run on a tight budget and cannot await, so they cannot use ``create``.
    They must not hand-roll the write either: a raw INSERT skips ``_compute_ttl``
    and ``_resolve_origin``, and a SELECT-then-INSERT dedupe is the cross-process
    race ``create`` documents against. This shares all three with the async path.

    Returns True when a row was written, False when it was deduped away or the
    write failed. Callers that need the block to hold regardless MUST NOT treat
    False as a reason to stop — recording is observability, never authorization.
    A caller that must tell a dedup from a failure uses ``create_sync_status``.
    """
    return (
        create_sync_status(
            db_path,
            source=source,
            type=type,
            content=content,
            priority=priority,
            category=category,
            content_hash=content_hash,
            origin_class=origin_class,
            skip_if_duplicate=skip_if_duplicate,
            timeout=timeout,
        )
        == "written"
    )


def create_sync_status(
    db_path: str,
    *,
    source: str,
    type: str,
    content: str,
    priority: str,
    category: str | None = None,
    content_hash: str | None = None,
    origin_class: str | None = None,
    skip_if_duplicate: bool = True,
    timeout: float = 1.0,
) -> str:
    """``create_sync``, returning ``"written"``, ``"duplicate"`` or ``"failed"``.

    For a caller that retries only a write that FAILED: a duplicate means an
    unresolved row with this hash is already recorded, and retrying it would
    repeat the write attempt forever. Never raises.
    """
    try:
        from genesis.db.connection import connect_sqlite_rw

        created_at = datetime.now(UTC).isoformat()
        origin = _resolve_origin(origin_class, source)
        if content_hash is None and content and content.strip():
            content_hash = hashlib.sha256(content.encode()).hexdigest()

        expires_at = None
        ttl = _compute_ttl(type)
        if ttl:
            with contextlib.suppress(ValueError, TypeError):
                expires_at = (datetime.fromisoformat(created_at) + ttl).isoformat()

        params = (
            str(uuid.uuid4()),
            None,
            source,
            type,
            category,
            content,
            priority,
            0,
            created_at,
            expires_at,
            content_hash,
            origin,
        )

        conn = connect_sqlite_rw(db_path, timeout=timeout)
        try:
            if skip_if_duplicate and content_hash is not None:
                cur = conn.execute(
                    """INSERT INTO observations
                       (id, person_id, source, type, category, content, priority,
                        speculative, created_at, expires_at, content_hash, origin_class)
                       SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                       WHERE NOT EXISTS (
                           SELECT 1 FROM observations
                           WHERE source = ? AND content_hash = ? AND resolved = 0
                             AND origin_class IS ?
                       )""",
                    (*params, source, content_hash, origin),
                )
            else:
                cur = conn.execute(
                    """INSERT INTO observations
                       (id, person_id, source, type, category, content, priority,
                        speculative, created_at, expires_at, content_hash, origin_class)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    params,
                )
            conn.commit()
            return "written" if cur.rowcount > 0 else "duplicate"
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - observability must never break its caller
        return "failed"


async def upsert(
    db: aiosqlite.Connection,
    *,
    id: str,
    source: str,
    type: str,
    content: str,
    priority: str,
    created_at: str,
    person_id: str | None = None,
    category: str | None = None,
    speculative: int = 0,
    expires_at: str | None = None,
    origin_class: str | None = None,
) -> str:
    """Idempotent write: insert or update on conflict."""
    origin_class = _resolve_origin(origin_class, source)
    await db.execute(
        """INSERT INTO observations
           (id, person_id, source, type, category, content, priority,
            speculative, created_at, expires_at, origin_class)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET
             person_id = excluded.person_id,
             source = excluded.source, type = excluded.type, category = excluded.category,
             content = excluded.content, priority = excluded.priority,
             speculative = excluded.speculative, expires_at = excluded.expires_at,
             origin_class = excluded.origin_class""",
        (
            id,
            person_id,
            source,
            type,
            category,
            content,
            priority,
            speculative,
            created_at,
            expires_at,
            origin_class,
        ),
    )
    await db.commit()
    return id


async def exists_by_hash(
    db: aiosqlite.Connection,
    *,
    source: str,
    content_hash: str,
    unresolved_only: bool = False,
) -> bool:
    """Check if an observation with this source + content_hash already exists.

    When *unresolved_only* is ``True``, only checks unresolved observations so
    that recurring conditions (e.g., a CPU spike that resolves then recurs) can
    be re-observed.  Default ``False`` checks all observations (permanent dedup).
    """
    sql = "SELECT 1 FROM observations WHERE source = ? AND content_hash = ?"
    if unresolved_only:
        sql += " AND resolved = 0"
    sql += " LIMIT 1"
    rows = await db.execute_fetchall(sql, (source, content_hash))
    return len(rows) > 0


async def unresolved_by_hash(
    db: aiosqlite.Connection,
    *,
    source: str,
    content_hash: str,
    limit: int = 10,
) -> list[dict]:
    """Unresolved observations for ONE ``(source, content_hash)``, OLDEST first.

    A hash-scoped read (covered by ``idx_observations_content_hash``) for
    callers that need a specific hash's rows. ``query()`` cannot express this
    — no ``content_hash`` parameter, no offset, a hard ``LIMIT`` bound — so
    its callers had to over-fetch the whole unresolved set and filter in
    Python, which silently starves any hash that falls outside the fetch
    window once the TOTAL unresolved population exceeds the limit (the
    starved caller reads "no rows", indistinguishable from "no outage").

    ``limit`` bounds a pathological same-hash pile-up only
    (``skip_if_duplicate`` holds same-hash rows to origin-class variants in
    practice — a handful); oldest-first means even a truncated read keeps the
    EARLIEST rows, which is the direction outage-clock callers need — a
    truncated NEWEST-first read would silently reset the clock.
    """
    rows = await db.execute_fetchall(
        "SELECT * FROM observations WHERE source = ? AND content_hash = ? "
        "AND resolved = 0 ORDER BY created_at ASC LIMIT ?",
        (source, content_hash, limit),
    )
    return [dict(r) for r in rows]


async def get_by_id(db: aiosqlite.Connection, id: str) -> dict | None:
    rows = await db.execute_fetchall("SELECT * FROM observations WHERE id = ?", (id,))
    row = rows[0] if rows else None
    return dict(row) if row else None


async def query(
    db: aiosqlite.Connection,
    *,
    person_id: str | None = None,
    source: str | None = None,
    source_in: list[str] | None = None,
    source_prefix: str | None = None,
    type: str | None = None,
    priority: str | None = None,
    category: str | None = None,
    resolved: bool | None = None,
    exclude_types: tuple[str, ...] | frozenset[str] | None = None,
    origin_class_in: list[str] | None = None,
    limit: int = 50,
) -> list[dict]:
    where, params = _query_filters(
        person_id=person_id,
        source=source,
        source_in=source_in,
        source_prefix=source_prefix,
        type=type,
        priority=priority,
        category=category,
        resolved=resolved,
        exclude_types=exclude_types,
        origin_class_in=origin_class_in,
    )
    rows = await db.execute_fetchall(
        f"SELECT * FROM observations {where} ORDER BY created_at DESC LIMIT ?",
        [*params, limit],
    )
    return [dict(r) for r in rows]


async def query_with_total(
    db: aiosqlite.Connection,
    *,
    person_id: str | None = None,
    source: str | None = None,
    source_in: list[str] | None = None,
    source_prefix: str | None = None,
    type: str | None = None,
    priority: str | None = None,
    category: str | None = None,
    resolved: bool | None = None,
    exclude_types: tuple[str, ...] | frozenset[str] | None = None,
    origin_class_in: list[str] | None = None,
    limit: int = 50,
) -> tuple[list[dict], int]:
    """``query()``'s rows AND the unlimited match count, from ONE statement.

    A caller that reads the page and then counts separately holds two SNAPSHOTS,
    and this database runs in WAL with concurrent writers — so between the two
    reads a row can be inserted or resolved, and any claim relating them is
    then false in a way nothing detects. Two shapes, both real:

    * an INSERT lands after the page read. The page is the 15 newest AS OF the
      first snapshot; the count is bigger; the caller reports "N older ones
      exist beyond this digest" while the omitted row is the NEWEST one.
    * a row ON THE PAGE is resolved before the count. The count can then fall to
      the page length and the truncation marker disappears — while unresolved
      rows outside the page still exist.

    `COUNT(*) OVER ()` is evaluated over the same result set the LIMIT is
    applied to, in one statement, so the page and its denominator cannot
    disagree. The filters come from the SAME builder `query()` uses: a second
    hand-written WHERE clause here would be a copy free to drift, and the
    drifted version would report a denominator for a different population than
    the rows — which is the exact defect this function exists to remove, one
    level up.

    Returns ``(rows, total)``. ``total`` is the count BEFORE the limit, so
    ``total > len(rows)`` is exactly "this page is truncated".
    """
    where, params = _query_filters(
        person_id=person_id,
        source=source,
        source_in=source_in,
        source_prefix=source_prefix,
        type=type,
        priority=priority,
        category=category,
        resolved=resolved,
        exclude_types=exclude_types,
        origin_class_in=origin_class_in,
    )
    if limit <= 0:
        # A caller can request a denominator without a page. A window count
        # attached to page rows disappears when LIMIT 0 returns none, so retain
        # the same one-statement snapshot with a count-only shape.
        rows = await db.execute_fetchall(
            f"SELECT COUNT(*) AS _total FROM observations {where}", params,
        )
        return [], int(rows[0]["_total"])

    # Materialise only matching ids before counting. ``COUNT(*) OVER ()`` on
    # ``SELECT *`` makes SQLite carry every matching content payload through its
    # window/sort coroutine before the page limit applies. This keeps one
    # statement (and therefore one WAL snapshot) while limiting payload reads to
    # the requested page.
    rows = await db.execute_fetchall(
        f"WITH matched AS MATERIALIZED (SELECT id FROM observations {where}), "
        "total AS (SELECT COUNT(*) AS _total FROM matched) "
        "SELECT observations.*, total._total FROM observations "
        "JOIN matched ON matched.id = observations.id CROSS JOIN total "
        "ORDER BY observations.created_at DESC LIMIT ?",
        [*params, limit],
    )
    if not rows:
        # No rows means no window to count over — and an empty page IS a
        # complete answer, so zero is the honest total rather than "unknown".
        return [], 0
    dicts = [dict(r) for r in rows]
    total = int(dicts[0]["_total"])
    for d in dicts:
        d.pop("_total", None)
    return dicts, total


def _query_filters(
    *,
    person_id: str | None = None,
    source: str | None = None,
    source_in: list[str] | None = None,
    source_prefix: str | None = None,
    type: str | None = None,
    priority: str | None = None,
    category: str | None = None,
    resolved: bool | None = None,
    exclude_types: tuple[str, ...] | frozenset[str] | None = None,
    origin_class_in: list[str] | None = None,
) -> tuple[str, list]:
    """The shared WHERE clause + params for the observation readers.

    Extracted so `query` and `query_with_total` cannot describe different
    populations. Ordering and LIMIT stay with the callers, because that is where
    they differ.
    """
    if sum(map(bool, (source, source_in, source_prefix))) > 1:
        raise ValueError("Specify at most one of 'source', 'source_in', 'source_prefix'")
    sql = "WHERE 1=1"
    params: list = []
    if person_id is not None:
        sql += " AND person_id = ?"
        params.append(person_id)
    if source:
        sql += " AND source = ?"
        params.append(source)
    if source_in:
        placeholders = ",".join("?" for _ in source_in)
        sql += f" AND source IN ({placeholders})"
        params.extend(source_in)
    if source_prefix:
        # Callers pass fixed literals (e.g. "session:"), never user-supplied
        # patterns, so no LIKE-wildcard escaping is needed.
        sql += " AND source LIKE ? || '%'"
        params.append(source_prefix)
    if type:
        sql += " AND type = ?"
        params.append(type)
    if priority:
        sql += " AND priority = ?"
        params.append(priority)
    if category:
        sql += " AND category = ?"
        params.append(category)
    if resolved is not None:
        sql += " AND resolved = ?"
        params.append(int(resolved))
    if exclude_types:
        type_placeholders = ",".join("?" for _ in exclude_types)
        sql += f" AND type NOT IN ({type_placeholders})"
        params.extend(exclude_types)
    if origin_class_in:
        # SQL-level origin filter — applied BEFORE the LIMIT so barred rows can
        # never crowd trusted rows out of the result window (the user-model
        # poisoning-gate consumers pass the trusted set here). NULL origin_class
        # is excluded by SQL IN-semantics (fail-closed), which is the intended
        # behaviour for the privileged-read consumers.
        oc_placeholders = ",".join("?" for _ in origin_class_in)
        sql += f" AND origin_class IN ({oc_placeholders})"
        params.extend(origin_class_in)
    return sql, params


async def distinct_unresolved_types(db: aiosqlite.Connection) -> list[str]:
    """Distinct ``type`` values among unresolved observations (dropdown feed)."""
    rows = await db.execute_fetchall(
        "SELECT DISTINCT type FROM observations WHERE resolved = 0 ORDER BY type"
    )
    return [row[0] for row in rows]


async def distinct_unresolved_sources(
    db: aiosqlite.Connection,
    *,
    exclude_types: tuple[str, ...] | frozenset[str] | None = None,
) -> list[str]:
    """Distinct ``source`` values among unresolved observations (dropdown feed).

    ``exclude_types`` drops observations of those types before deriving sources,
    so a source whose unresolved rows are ALL internal types (e.g. a
    ``session:<uuid>`` source with only ``conversation_pivot`` rows) never
    appears as a filter option the list endpoint would then show zero rows for.
    """
    sql = "SELECT DISTINCT source FROM observations WHERE resolved = 0"
    params: list = []
    if exclude_types:
        placeholders = ",".join("?" for _ in exclude_types)
        sql += f" AND type NOT IN ({placeholders})"
        params.extend(exclude_types)
    sql += " ORDER BY source"
    rows = await db.execute_fetchall(sql, params)
    return [row[0] for row in rows]


async def resolve(
    db: aiosqlite.Connection, id: str, *, resolved_at: str, resolution_notes: str
) -> bool:
    cursor = await db.execute(
        "UPDATE observations SET resolved = 1, resolved_at = ?, resolution_notes = ? WHERE id = ?",
        (resolved_at, resolution_notes, id),
    )
    await db.commit()
    return cursor.rowcount > 0


async def resolve_batch(
    db: aiosqlite.Connection,
    ids: list[str],
    *,
    resolved_at: str,
    resolution_notes: str,
) -> int:
    """Resolve multiple observations in one statement. Returns count resolved."""
    if not ids:
        return 0
    placeholders = ",".join("?" for _ in ids)
    cursor = await db.execute(
        f"UPDATE observations SET resolved = 1, resolved_at = ?, resolution_notes = ? "
        f"WHERE id IN ({placeholders}) AND resolved = 0",
        [resolved_at, resolution_notes, *ids],
    )
    await db.commit()
    return cursor.rowcount


async def increment_retrieved(db: aiosqlite.Connection, id: str) -> bool:
    cursor = await db.execute(
        "UPDATE observations SET retrieved_count = retrieved_count + 1 WHERE id = ?",
        (id,),
    )
    await db.commit()
    return cursor.rowcount > 0


async def increment_retrieved_batch(db: aiosqlite.Connection, ids: list[str]) -> int:
    """Increment retrieved_count for multiple observations. Returns count updated."""
    if not ids:
        return 0
    placeholders = ",".join("?" for _ in ids)
    cursor = await db.execute(
        f"UPDATE observations SET retrieved_count = retrieved_count + 1 "
        f"WHERE id IN ({placeholders})",
        ids,
    )
    await db.commit()
    return cursor.rowcount


# GROUNDWORK(observation-feedback-loop): called when autonomy/reflection acts on an observation
async def mark_influenced(db: aiosqlite.Connection, id: str) -> bool:
    """Mark an observation as having influenced an action."""
    cursor = await db.execute(
        "UPDATE observations SET influenced_action = 1 WHERE id = ?",
        (id,),
    )
    await db.commit()
    return cursor.rowcount > 0


async def mark_influenced_batch(db: aiosqlite.Connection, ids: list[str]) -> int:
    """Mark multiple observations as having influenced an action. Returns count updated."""
    if not ids:
        return 0
    placeholders = ",".join("?" for _ in ids)
    cursor = await db.execute(
        f"UPDATE observations SET influenced_action = 1 WHERE id IN ({placeholders})",
        ids,
    )
    await db.commit()
    return cursor.rowcount


async def resolve_expired(db: aiosqlite.Connection) -> int:
    """Resolve all unresolved observations past their expires_at.

    Returns the number of observations resolved.
    """
    from datetime import UTC, datetime

    now = datetime.now(UTC).isoformat()
    cursor = await db.execute(
        "UPDATE observations SET resolved = 1, resolved_at = ?, "
        "resolution_notes = 'auto-expired (TTL)' "
        "WHERE resolved = 0 AND expires_at IS NOT NULL AND datetime(expires_at) < datetime(?)",
        (now, now),
    )
    await db.commit()
    return cursor.rowcount


async def resolve_stale_persistent(
    db: aiosqlite.Connection,
    *,
    max_age_days: int = 60,
) -> int:
    """Resolve unresolved persistent observations older than *max_age_days*.

    Only targets low/medium priority.  High/critical persist until manually
    resolved so they remain visible for human review.
    """
    now = datetime.now(UTC).isoformat()
    cutoff = (datetime.now(UTC) - timedelta(days=max_age_days)).isoformat()
    cursor = await db.execute(
        "UPDATE observations SET resolved = 1, resolved_at = ?, "
        "resolution_notes = 'auto-resolved (stale persistent)' "
        "WHERE resolved = 0 AND expires_at IS NULL "
        "AND created_at < ? AND priority IN ('low', 'medium')",
        (now, cutoff),
    )
    await db.commit()
    return cursor.rowcount


async def exists_recent_by_type(
    db: aiosqlite.Connection,
    *,
    source: str,
    type: str,
    window_minutes: int = 30,
    category: str | None = None,
    category_like: str | None = None,
    category_not_like: str | None = None,
) -> bool:
    """Check if an unresolved observation of this source+type was created recently.

    Used as a cooldown gate to prevent near-duplicate observations from
    LLM reflections that produce different wording for the same system state.
    ``category`` scopes the check to an EXACT category (use this when the value
    may contain SQL ``LIKE`` metacharacters, e.g. a skill name with ``_``).
    ``category_like`` / ``category_not_like`` scope the check to categories
    matching (or not matching) a SQL LIKE pattern (e.g. ``"%:user"``) so
    cooldowns can mirror an ego-visibility partition — a reflection visible to
    one ego does not suppress one visible to a different ego.

    Uses Python-side ISO cutoff (not SQLite ``datetime('now')``) so the
    comparison works correctly with ISO 8601 timestamps stored in created_at.
    """
    cutoff = (datetime.now(UTC) - timedelta(minutes=window_minutes)).isoformat()
    query = (
        "SELECT 1 FROM observations "
        "WHERE source = ? AND type = ? AND resolved = 0 "
        "AND created_at > ? "
    )
    params: list = [source, type, cutoff]
    if category is not None:
        query += "AND category = ? "
        params.append(category)
    if category_like is not None:
        query += "AND category LIKE ? "
        params.append(category_like)
    if category_not_like is not None:
        # NULL categories are treated as matching (i.e. NOT the excluded
        # pattern) — this mirrors GenesisEgoContextBuilder, which counts a
        # NULL-category observation as Genesis-visible via `category IS NULL`.
        query += "AND (category IS NULL OR category NOT LIKE ?) "
        params.append(category_not_like)
    query += "LIMIT 1"
    rows = await db.execute_fetchall(query, tuple(params))
    return len(rows) > 0


async def delete(db: aiosqlite.Connection, id: str) -> bool:
    cursor = await db.execute("DELETE FROM observations WHERE id = ?", (id,))
    await db.commit()
    return cursor.rowcount > 0


async def delete_by_source_and_type(
    db: aiosqlite.Connection,
    *,
    source: str,
    type: str,
) -> int:
    """Delete all observations matching a source + type pair.

    Returns the number of rows deleted.
    """
    cursor = await db.execute(
        "DELETE FROM observations WHERE source = ? AND type = ?",
        (source, type),
    )
    await db.commit()
    return cursor.rowcount


async def resolve_by_source_and_type(
    db: aiosqlite.Connection,
    *,
    source: str,
    type: str,
    resolved_at: str,
    resolution_notes: str,
    category: str | None = None,
    content_hashes: Collection[str] | None = None,
    exclude_content_hashes: Collection[str] | None = None,
    priority: str | None = None,
) -> int:
    """Resolve all unresolved observations matching a source + type pair.

    ``category`` optionally narrows the resolve to rows with that exact
    category (rows with a NULL/other category are left open). Used for
    slot-scoped self-healing — e.g. a passing cheap git probe clears only
    ``git_cheap`` alerts, never a deep content-corruption alert. Omit it to
    clear every matching row regardless of category (including legacy
    NULL-category rows).

    ``content_hashes`` narrows it further to exactly those rows; an EMPTY
    collection resolves nothing (it names no row), which is different from
    omitting it. ``exclude_content_hashes`` leaves those rows open, and
    ``priority`` narrows to one priority.

    Returns the number of rows resolved.
    """
    if content_hashes is not None and not content_hashes:
        return 0
    sql = (
        "UPDATE observations SET resolved = 1, resolved_at = ?, "
        "resolution_notes = ? "
        "WHERE source = ? AND type = ? AND resolved = 0"
    )
    params: list[str] = [resolved_at, resolution_notes, source, type]
    if category is not None:
        sql += " AND category = ?"
        params.append(category)
    if content_hashes is not None:
        wanted = sorted(set(content_hashes))
        sql += f" AND content_hash IN ({','.join('?' for _ in wanted)})"
        params += wanted
    if exclude_content_hashes:
        unwanted = sorted(set(exclude_content_hashes))
        sql += f" AND content_hash NOT IN ({','.join('?' for _ in unwanted)})"
        params += unwanted
    if priority is not None:
        sql += " AND priority = ?"
        params.append(priority)
    cursor = await db.execute(sql, params)
    await db.commit()
    return cursor.rowcount


async def resolve_by_content_hash(
    db: aiosqlite.Connection,
    *,
    source: str,
    content_hash: str,
    resolved_at: str,
    resolution_notes: str,
) -> int:
    """Resolve all unresolved observations matching a source + content_hash pair.

    Used for condition-recheck resolution where the writer derives a stable,
    subject-specific content_hash (e.g. one per provider): the recovery signal
    resolves exactly that subject's row and nothing else. Idempotent — a cheap
    no-op when no unresolved row matches.

    Returns the number of rows resolved.
    """
    cursor = await db.execute(
        "UPDATE observations SET resolved = 1, resolved_at = ?, "
        "resolution_notes = ? "
        "WHERE source = ? AND content_hash = ? AND resolved = 0",
        (resolved_at, resolution_notes, source, content_hash),
    )
    await db.commit()
    return cursor.rowcount


def resolve_by_content_hash_sync(
    db_path: str,
    *,
    source: str,
    content_hash: str,
    resolution_notes: str,
    timeout: float = 1.0,
) -> int | None:
    """``resolve_by_content_hash`` for a caller with no event loop (a data
    migration's worker thread). Returns the rows resolved, or None when the
    write failed. Never raises."""
    try:
        from genesis.db.connection import connect_sqlite_rw

        conn = connect_sqlite_rw(db_path, timeout=timeout)
        try:
            cur = conn.execute(
                "UPDATE observations SET resolved = 1, resolved_at = ?, "
                "resolution_notes = ? "
                "WHERE source = ? AND content_hash = ? AND resolved = 0",
                (datetime.now(UTC).isoformat(), resolution_notes, source, content_hash),
            )
            conn.commit()
            return cur.rowcount
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - observability must never break its caller
        logger.warning("resolving observations %s/%s failed", source, content_hash, exc_info=True)
        return None


async def latest_by_hash(
    db: aiosqlite.Connection,
    *,
    source: str,
    content_hash: str,
) -> dict | None:
    """The newest observation for ONE ``(source, content_hash)``, resolved or
    not, or None. For a writer whose rows are one alert per subject and that
    decides between raising, reopening and leaving it by the latest row's
    state (``unresolved_by_hash`` sees only open rows)."""
    rows = await db.execute_fetchall(
        "SELECT * FROM observations WHERE source = ? AND content_hash = ? "
        "ORDER BY created_at DESC LIMIT 1",
        (source, content_hash),
    )
    return dict(rows[0]) if rows else None


async def reopen(
    db: aiosqlite.Connection,
    id: str,
    *,
    expires_at: str | None = None,
) -> bool:
    """Mark a resolved observation unresolved again, clearing its resolution
    and setting ``expires_at``. ``surfaced_at`` is left as it is, so a row
    that already paged does not page again. True if a resolved row changed."""
    cursor = await db.execute(
        "UPDATE observations SET resolved = 0, resolved_at = NULL, "
        "resolution_notes = NULL, expires_at = ? WHERE id = ? AND resolved = 1",
        (expires_at, id),
    )
    await db.commit()
    return cursor.rowcount > 0


async def update_content(db: aiosqlite.Connection, id: str, content: str) -> bool:
    """Rewrite an UNRESOLVED observation's content, e.g. a condition alert
    whose details changed while it stays open. ``content_hash`` and
    ``surfaced_at`` are untouched, so it neither dedups differently nor pages
    again. True if a row changed."""
    cursor = await db.execute(
        "UPDATE observations SET content = ? WHERE id = ? AND resolved = 0 AND content != ?",
        (content, id, content),
    )
    await db.commit()
    return cursor.rowcount > 0


async def set_expires_at(db: aiosqlite.Connection, id: str, expires_at: str | None) -> bool:
    """Move an UNRESOLVED observation's expiry, e.g. to keep a condition alert
    alive for a window after it was last confirmed. True if a row changed."""
    cursor = await db.execute(
        "UPDATE observations SET expires_at = ? WHERE id = ? AND resolved = 0",
        (expires_at, id),
    )
    await db.commit()
    return cursor.rowcount > 0


async def supersede_except_hash(
    db: aiosqlite.Connection,
    *,
    source: str,
    type: str,
    keep_content_hash: str,
    resolved_at: str,
    resolution_notes: str,
) -> int:
    """Resolve every unresolved source+type row EXCEPT the given content_hash.

    The "exactly one active alert = the current state" pattern (embedding
    backlog, deploy staleness): the caller is about to create/keep the
    current-state row and retires any other-state siblings so a state
    transition never leaves a stale peak-severity row standing.

    Returns the number of rows superseded.
    """
    cursor = await db.execute(
        "UPDATE observations SET resolved = 1, resolved_at = ?, "
        "resolution_notes = ? "
        "WHERE source = ? AND type = ? AND resolved = 0 AND content_hash != ?",
        (resolved_at, resolution_notes, source, type, keep_content_hash),
    )
    await db.commit()
    return cursor.rowcount


async def oldest_created_at(
    db: aiosqlite.Connection,
    *,
    source: str,
    content_like: str,
    resolution_notes: str,
) -> str | None:
    """MIN(created_at) over rows of a source whose content matches
    ``content_like`` (SQL LIKE pattern) and that are either unresolved or
    carry exactly ``resolution_notes``.

    The deploy-staleness >24h escalation anchor: superseded-by-state-change
    rows keep anchoring (so escalating can't reset its own clock) while
    genuinely-recovered rows (different notes) never do.
    """
    cursor = await db.execute(
        "SELECT MIN(created_at) FROM observations "
        "WHERE source = ? AND content LIKE ? "
        "AND (resolved = 0 OR resolution_notes = ?)",
        (source, content_like, resolution_notes),
    )
    row = await cursor.fetchone()
    return row[0] if row and row[0] else None


async def has_unresolved_matching(
    db: aiosqlite.Connection,
    *,
    source: str,
    content_like: str,
) -> bool:
    """Whether any unresolved row of ``source`` has content matching
    ``content_like`` (SQL LIKE pattern). The deploy-staleness check uses it to
    learn, from the store rather than process memory, whether a dirty-checkout
    alert is standing: that has to survive a server restart."""
    cursor = await db.execute(
        "SELECT 1 FROM observations WHERE source = ? AND content LIKE ? AND resolved = 0 LIMIT 1",
        (source, content_like),
    )
    return await cursor.fetchone() is not None


async def rewrite_resolution_notes(
    db: aiosqlite.Connection,
    *,
    source: str,
    from_notes: str,
    to_notes: str,
    content_like: str | None = None,
) -> int:
    """Rewrite ``resolution_notes`` on a source's rows (optionally content-
    filtered) — retiring rows from note-keyed roles such as the escalation
    anchor above. Returns the number of rows rewritten.
    """
    if content_like is None:
        cursor = await db.execute(
            "UPDATE observations SET resolution_notes = ? "
            "WHERE source = ? AND resolution_notes = ?",
            (to_notes, source, from_notes),
        )
    else:
        cursor = await db.execute(
            "UPDATE observations SET resolution_notes = ? "
            "WHERE source = ? AND resolution_notes = ? AND content LIKE ?",
            (to_notes, source, from_notes, content_like),
        )
    await db.commit()
    return cursor.rowcount


# -- Surfacing ----------------------------------------------------------------


async def get_unsurfaced(
    db: aiosqlite.Connection,
    *,
    priority_filter: tuple[str, ...] = ("critical", "high", "medium"),
    exclude_types: tuple[str, ...] | frozenset[str] = (),
    limit: int = 10,
) -> list[dict]:
    """Return unsurfaced, unresolved observations for user delivery.

    Results are ordered by priority weight (critical > high > medium)
    then by creation time descending (newest first).
    """
    if not priority_filter:
        return []
    prio_placeholders = ",".join("?" for _ in priority_filter)
    sql = (
        "SELECT id, source, type, category, content, priority, created_at "
        "FROM observations "
        f"WHERE surfaced_at IS NULL AND resolved = 0 AND priority IN ({prio_placeholders})"
    )
    params: list = list(priority_filter)

    if exclude_types:
        type_placeholders = ",".join("?" for _ in exclude_types)
        sql += f" AND type NOT IN ({type_placeholders})"
        params.extend(exclude_types)

    sql += (
        " ORDER BY CASE priority "
        "   WHEN 'critical' THEN 0 WHEN 'high' THEN 1 "
        "   WHEN 'medium' THEN 2 ELSE 3 END, "
        " created_at DESC "
        f" LIMIT {limit}"
    )
    async with db.execute(sql, params) as cursor:
        rows = await cursor.fetchall()
        cols = [d[0] for d in cursor.description]
        return [dict(zip(cols, r, strict=False)) for r in rows]


async def count_unsurfaced(
    db: aiosqlite.Connection,
    *,
    priority_filter: tuple[str, ...] = ("critical", "high", "medium"),
    exclude_types: tuple[str, ...] | frozenset[str] = (),
) -> int:
    """COUNT mirror of :func:`get_unsurfaced` (same WHERE, no rows fetched).

    The dashboard badge polls this every 15s — a COUNT keeps that O(1) rows
    instead of pulling up to ``limit`` full rows (with content) to ``len()``
    them, and doesn't silently cap at the fetch limit.
    """
    if not priority_filter:
        return 0
    prio_placeholders = ",".join("?" for _ in priority_filter)
    sql = (
        "SELECT COUNT(*) FROM observations "
        f"WHERE surfaced_at IS NULL AND resolved = 0 AND priority IN ({prio_placeholders})"
    )
    params: list = list(priority_filter)
    if exclude_types:
        type_placeholders = ",".join("?" for _ in exclude_types)
        sql += f" AND type NOT IN ({type_placeholders})"
        params.extend(exclude_types)
    rows = await db.execute_fetchall(sql, params)
    return int(rows[0][0]) if rows else 0


async def mark_surfaced(
    db: aiosqlite.Connection,
    ids: list[str],
    surfaced_at: str,
) -> int:
    """Mark observations as surfaced and increment surfaced_count.

    Uses COALESCE to preserve the original surfaced_at timestamp on
    re-surfacing while always incrementing the count.
    """
    if not ids:
        return 0
    placeholders = ",".join("?" for _ in ids)
    cursor = await db.execute(
        f"UPDATE observations SET surfaced_at = COALESCE(surfaced_at, ?), "
        f"surfaced_count = surfaced_count + 1 "
        f"WHERE id IN ({placeholders})",
        [surfaced_at, *ids],
    )
    await db.commit()
    return cursor.rowcount


async def unsurfaced_among(db: aiosqlite.Connection, ids: list[str]) -> list[str]:
    """The ids among *ids* that carry no surfaced mark, resolved or not.

    For a writer checking that its own :func:`mark_surfaced` persisted. On the
    server's shared connection the read is of COMMITTED state: that
    connection's own view also shows a mark that is written and not yet
    committed, which another coroutine's rollback can still discard (#4511). A
    connection without a committed-snapshot read is owned by its caller, and
    its own view is the answer.
    """
    if not ids:
        return []
    placeholders = ",".join("?" for _ in ids)
    sql = f"SELECT id FROM observations WHERE surfaced_at IS NULL AND id IN ({placeholders})"
    committed = getattr(db, "execute_committed_fetchall", None)
    rows = await (committed(sql, list(ids)) if committed else db.execute_fetchall(sql, list(ids)))
    return [row[0] for row in rows]


async def newest_open(
    db: aiosqlite.Connection,
    *,
    source: str,
    type: str,
    exclude_id: str | None = None,
) -> dict | None:
    """The newest OPEN row of ``source`` and ``type``, or None.

    Newest is ``created_at`` then ``rowid``, so two rows written in the same
    instant still order by insertion. ``exclude_id`` leaves one row out (a row
    the caller has just created). The one definition of "the row this replaces"
    for writers that keep one open row per condition: :func:`carry_surfacing`
    copies from it, and a writer that compares against its predecessor reads it
    here, so both always mean the same row. Needs ``row_factory=aiosqlite.Row``,
    as every read in this module does.
    """
    cursor = await db.execute(
        "SELECT * FROM observations WHERE source = ? AND type = ? AND resolved = 0 "
        "AND id IS NOT ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (source, type, exclude_id),
    )
    row = await cursor.fetchone()
    return dict(row) if row else None


async def carry_surfacing(
    db: aiosqlite.Connection,
    *,
    source: str,
    type: str,
    to_id: str,
    carry_surfaced_at: bool = True,
) -> bool:
    """Copy the surfacing history of the open row ``to_id`` replaces onto ``to_id``.

    For writers that keep one open row per condition and replace it with a new
    row when its text changes. Without this, every replacement starts at
    ``surfaced_count`` 0 with ``surfaced_at`` NULL: it is shown as new again and
    never reaches :func:`get_standing`'s threshold.

    The predecessor is the newest other OPEN row of the same ``source`` and
    ``type``, so the caller calls this after creating ``to_id`` and before
    superseding the old row. A resolved row never carries, whatever closed it:
    a writer whose condition persists keeps its open row's TTL running with
    :func:`refresh_open_expiry`, so an expired row means nothing confirmed the
    condition. ``carry_surfaced_at=False`` carries the count only and leaves the
    new row unsurfaced (a critical row must still reach the pager). Returns
    whether anything was carried.
    """
    row = await newest_open(db, source=source, type=type, exclude_id=to_id)
    if row is None or (not row["surfaced_count"] and row["surfaced_at"] is None):
        return False
    await db.execute(
        "UPDATE observations SET surfaced_count = MAX(surfaced_count, ?), "
        "surfaced_at = COALESCE(surfaced_at, ?) WHERE id = ?",
        (
            row["surfaced_count"] or 0,
            row["surfaced_at"] if carry_surfaced_at else None,
            to_id,
        ),
    )
    await db.commit()
    return True


async def refresh_open_expiry(
    db: aiosqlite.Connection,
    *,
    source: str,
    type: str,
    content_hash: str,
    content: str | None = None,
    priority: str | None = None,
) -> int:
    """Restart the type's TTL on the open row for this exact state.

    For a writer that has just re-confirmed a condition whose create was
    dedup-skipped: the row stays open while the condition keeps being
    confirmed, and expires one TTL after the last confirmation rather than one
    TTL after it was first written. ``content``, when given, replaces the row's
    text too, for a writer whose hash deliberately ignores part of the text (a
    count): the row then shows current numbers instead of its first ones.
    ``priority``, when given, matches only rows of that priority.
    Returns the number of rows changed (0 for a type without a TTL).
    """
    ttl = _compute_ttl(type)
    if not ttl:
        return 0
    cursor = await db.execute(
        "UPDATE observations SET expires_at = ?, content = COALESCE(?, content) "
        "WHERE source = ? AND type = ? AND content_hash = ? AND resolved = 0 "
        "AND (? IS NULL OR priority = ?)",
        (
            (datetime.now(UTC) + ttl).isoformat(),
            content,
            source,
            type,
            content_hash,
            priority,
            priority,
        ),
    )
    await db.commit()
    return cursor.rowcount


# Writers that page ONCE per period of a condition (an alert that must not
# nag) keep the period in the rows' IDENTITY, never in their notes: any of the
# generic resolvers (a reflection dedup, a session's observation_resolve, the
# dashboard, a TTL sweep) may rewrite a row's resolution, but none of them
# changes its ``content_hash``. Such a writer gives the condition a fixed
# identity that ``observation_write``'s sha256 hashes cannot produce (not a hex
# digest), and a second one for history:
#
# - while the condition holds, every row of the current period sits under the
#   live identity, and :func:`resume_period` decides from its newest row
#   whether the period has already paged;
# - when the writer sees the condition clear, it closes the open row and moves
#   every row under the live identity to the ended one in ONE statement
#   (:func:`end_period`), so the next period starts with nothing under the live
#   identity and pages once.
#
# The writers run in more than one process and every helper here saves after
# each statement, so the statement that ends a period, and the reopen, are each
# ONE statement whose WHERE names the state it decided on: a second statement
# is a gap another writer's row lands in. Anything a writer runs after them
# must leave the live identity alone.


async def rekey(
    db: aiosqlite.Connection,
    *,
    source: str,
    type: str,
    from_hash: str,
    to_hash: str,
    priority: str | None = None,
    open_only: bool = False,
) -> int:
    """Move the ``source`` + ``type`` rows from one ``content_hash`` to another.

    For a writer whose fixed identity changed. A period that ENDED goes through
    :func:`end_period`, never a resolve followed by this. Every moved row keeps
    the rest of its state: resolution, surfacing and expiry. ``priority``, when
    given, moves only rows of that priority; ``open_only`` moves only
    unresolved rows. Returns the number of rows moved.
    """
    cursor = await db.execute(
        "UPDATE observations SET content_hash = ? "
        "WHERE source = ? AND type = ? AND content_hash = ? "
        "AND (? IS NULL OR priority = ?) AND (? = 0 OR resolved = 0)",
        (to_hash, source, type, from_hash, priority, priority, int(open_only)),
    )
    await db.commit()
    return cursor.rowcount


async def end_period(
    db: aiosqlite.Connection,
    *,
    source: str,
    type: str,
    content_hash: str,
    ended_hash: str,
    resolved_at: str,
    resolution_notes: str,
) -> int:
    """End a period (see the identity scheme above) in ONE statement.

    Closes the open rows under the live ``content_hash`` and moves every row
    under it to ``ended_hash``. A row that was already closed keeps who closed
    it and when; surfacing and expiry are untouched. As two statements (resolve,
    then :func:`rekey`) a row another writer created in between was moved while
    still open, to an identity nothing closes (#6026). An open row already under
    ``ended_hash``, left there by that older sequence, is closed too. Returns
    the number of rows changed.
    """
    cursor = await db.execute(
        "UPDATE observations SET "
        "resolved_at = CASE WHEN resolved = 0 THEN ? ELSE resolved_at END, "
        "resolution_notes = CASE WHEN resolved = 0 THEN ? ELSE resolution_notes END, "
        "resolved = 1, content_hash = ? "
        "WHERE source = ? AND type = ? "
        "AND (content_hash = ? OR (content_hash = ? AND resolved = 0))",
        (resolved_at, resolution_notes, ended_hash, source, type, content_hash, ended_hash),
    )
    await db.commit()
    return cursor.rowcount


_TTL_EXPIRED_PREFIX = "auto-expired"


async def resume_period(
    db: aiosqlite.Connection,
    *,
    source: str,
    type: str,
    content_hash: str,
) -> bool:
    """Is a re-confirmed condition still in the period its newest row covers?

    For a writer that keeps one row per period under a fixed identity (see the
    identity scheme above) and has just re-confirmed the condition with no row
    open (:func:`refresh_open_expiry` changed nothing). The newest row of
    ``source`` + ``type`` + ``content_hash`` decides:

    - none: a new period. Returns False: the caller creates a row, which pages.
    - still open (another writer raced this one): nothing to do.
    - resolved with notes starting ``auto-expired``: only a TTL sweep closed it
      (the daily :func:`resolve_expired` job or the boot-time migration sweep,
      typically after an outage longer than the TTL), so the condition never
      ended. The row is reopened: ``resolved`` 0, resolution cleared,
      ``expires_at`` one TTL from now (NULL for a type without one).
      ``surfaced_at`` and ``surfaced_count`` are untouched, so a row that
      already paged does not page again.
    - resolved before it was ever surfaced, by anything: reopened the same way,
      so it still pages.
    - resolved after it was surfaced, by anything else (the owner's dismiss, a
      reflection dedup, a session's ``observation_resolve``): the period has
      paged and was closed, so it stays quiet until the writer sees the
      condition clear and moves its rows away.

    The reopen is conditional on what another writer may have changed since
    the read: the row is still closed and still under ``content_hash`` (a
    period end moves it away), and no other row is open under it (a second
    open row is a second page). When it changes nothing, the caller still
    creates nothing: the next confirmation decides from the new state.

    Returns True whenever the caller must not create a row.
    """
    cursor = await db.execute(
        "SELECT id, resolved, COALESCE(resolution_notes, ''), surfaced_at FROM observations "
        "WHERE source = ? AND type = ? AND content_hash = ? "
        "ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (source, type, content_hash),
    )
    row = await cursor.fetchone()
    if row is None:
        return False
    row_id, resolved, notes, surfaced_at = row[0], row[1], row[2], row[3]
    if not resolved:
        return True
    ttl_closed = notes.startswith(_TTL_EXPIRED_PREFIX)
    if ttl_closed or surfaced_at is None:
        ttl = _compute_ttl(type)
        expires_at = (datetime.now(UTC) + ttl).isoformat() if ttl else None
        cursor = await db.execute(
            "UPDATE observations SET resolved = 0, resolved_at = NULL, "
            "resolution_notes = NULL, expires_at = ? "
            "WHERE id = ? AND resolved = 1 AND content_hash = ? "
            "AND NOT EXISTS (SELECT 1 FROM observations WHERE source = ? AND type = ? "
            "AND content_hash = ? AND resolved = 0)",
            (expires_at, row_id, content_hash, source, type, content_hash),
        )
        await db.commit()
        if cursor.rowcount:
            logger.info(
                "Reopened a closed observation (source=%s type=%s): its condition never "
                "ended and %s",
                source,
                type,
                "its TTL closed it" if ttl_closed else "it was closed before it was surfaced",
            )
        return True
    logger.debug(
        "Observation closed after it was surfaced (source=%s type=%s): its condition "
        "persists, staying quiet until it is seen to clear",
        source,
        type,
    )
    return True


async def open_surfaced_ids(
    db: aiosqlite.Connection,
    *,
    sources: Collection[str],
    type: str,
) -> list[str]:
    """Ids of open rows of ``type`` from ``sources`` that were surfaced before.

    :func:`get_unsurfaced` never returns these again, so a report that wants a
    persisting condition to keep counting toward :func:`get_standing` passes
    these ids to :func:`mark_surfaced` itself.
    """
    if not sources:
        return []
    placeholders = ",".join("?" for _ in sources)
    rows = await db.execute_fetchall(
        "SELECT id FROM observations WHERE resolved = 0 AND surfaced_at IS NOT NULL "
        f"AND type = ? AND source IN ({placeholders})",
        [type, *sources],
    )
    return [r[0] for r in rows]


async def get_standing(
    db: aiosqlite.Connection,
    *,
    priority_filter: tuple[str, ...] = ("critical", "high", "medium"),
    exclude_types: tuple[str, ...] | frozenset[str] = (),
    threshold: int = 3,
    limit: int = 5,
) -> list[dict]:
    """Return observations surfaced >= threshold times but still unresolved.

    These are "standing items" — known conditions that have been brought
    to attention multiple times without being resolved.
    """
    prio_placeholders = ",".join("?" for _ in priority_filter)
    sql = (
        "SELECT id, source, type, category, content, priority, "
        "created_at, surfaced_at, surfaced_count "
        f"FROM observations WHERE surfaced_count >= ? AND resolved = 0 "
        f"AND priority IN ({prio_placeholders})"
    )
    params: list = [threshold, *priority_filter]
    if exclude_types:
        type_placeholders = ",".join("?" for _ in exclude_types)
        sql += f" AND type NOT IN ({type_placeholders})"
        params.extend(exclude_types)
    sql += (
        " ORDER BY CASE priority "
        "  WHEN 'critical' THEN 0 WHEN 'high' THEN 1 "
        "  WHEN 'medium' THEN 2 ELSE 3 END, "
        "surfaced_count DESC, created_at DESC "
        "LIMIT ?"
    )
    params.append(limit)
    rows = await db.execute_fetchall(sql, params)
    return [
        {
            "id": r[0],
            "source": r[1],
            "type": r[2],
            "category": r[3],
            "content": r[4],
            "priority": r[5],
            "created_at": r[6],
            "surfaced_at": r[7],
            "surfaced_count": r[8],
        }
        for r in rows
    ]


async def unsurfaced_counts_by_priority(db: aiosqlite.Connection) -> dict[str, int]:
    """Count unsurfaced, unresolved observations grouped by priority."""
    rows = await db.execute_fetchall(
        "SELECT priority, COUNT(*) FROM observations "
        "WHERE surfaced_at IS NULL AND resolved = 0 "
        "GROUP BY priority"
    )
    return {row[0]: row[1] for row in rows}


async def count_unresolved(
    db: aiosqlite.Connection,
    *,
    exclude_types: tuple[str, ...] | frozenset[str] = (),
) -> int:
    """Count unresolved observations, optionally excluding internal types."""
    sql = "SELECT COUNT(*) FROM observations WHERE resolved = 0"
    params: list = []
    if exclude_types:
        placeholders = ",".join("?" for _ in exclude_types)
        sql += f" AND type NOT IN ({placeholders})"
        params.extend(exclude_types)
    rows = await db.execute_fetchall(sql, params)
    row = rows[0] if rows else None
    return row[0] if row else 0


async def count_unresolved_by_types(
    db: aiosqlite.Connection,
    *,
    types: tuple[str, ...] | frozenset[str],
) -> int:
    """Count unresolved observations matching a set of types."""
    if not types:
        return 0
    placeholders = ",".join("?" for _ in types)
    rows = await db.execute_fetchall(
        f"SELECT COUNT(*) FROM observations WHERE resolved = 0 AND type IN ({placeholders})",
        tuple(types),
    )
    row = rows[0] if rows else None
    return row[0] if row else 0


async def count_external_by_ids(
    db: aiosqlite.Connection,
    ids: list[str],
) -> int:
    """Count observations among ``ids`` stored with external provenance.

    Used by the gate-2 (identity) shadow emit to aggregate the origin of the
    just-accepted user-model deltas: external iff ANY contributing delta row
    carries ``origin_class='external_untrusted'``. NULL/legacy rows count as
    first-party by omission — pre-substrate rows must not manufacture signal.

    WS-3 CAVEAT: this bare ``= 'external_untrusted'`` predicate treats NULL as
    first-party, the OPPOSITE of the fail-closed READ contract
    (``immunity.effective_origin_class(None) -> external``). Safe TODAY only
    because this feeds the identity gate-2 SHADOW emit (observability, not
    enforcement). Before that gate flips to ENFORCE, route this through
    ``effective_origin_class`` (None->external) so a missed-writer / pre-backfill
    NULL external row is not trusted. Tracked with the WS-3 read-side PR.
    """
    if not ids:
        return 0
    marks = ",".join("?" * len(ids))
    rows = await db.execute_fetchall(
        "SELECT COUNT(*) FROM observations "
        f"WHERE id IN ({marks}) "  # noqa: S608 -- placeholders bound
        "AND origin_class = 'external_untrusted'",
        ids,
    )
    row = rows[0] if rows else None
    return row[0] if row else 0


async def count_recent_unresolved_by_type_and_source(
    db: aiosqlite.Connection,
    *,
    type: str,
    source: str,
    since: str,
) -> int:
    """Count unresolved observations of a type+source created after ``since`` (ISO).

    Used by the awareness silent-cap detector to count recent
    ``cc_cap_empty_event`` telemetry rows without embedding raw SQL in the loop.
    """
    rows = await db.execute_fetchall(
        "SELECT COUNT(*) FROM observations "
        "WHERE type = ? AND source = ? AND created_at > ? AND resolved = 0",
        (type, source, since),
    )
    row = rows[0] if rows else None
    return row[0] if row else 0
