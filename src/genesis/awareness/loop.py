"""AwarenessLoop — the system's heartbeat.

Orchestrates the tick pipeline: collect signals → score → classify → store.
APScheduler drives the 5-minute interval. perform_tick() is the testable core.

When running inside Agent Zero (later phases), the scheduler will be started
via DeferredTask, matching AZ's job_loop.py pattern. Phase 1 tests run standalone.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import aiosqlite
from apscheduler.events import EVENT_JOB_MAX_INSTANCES, EVENT_JOB_MISSED
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from genesis.awareness.classifier import classify_depth
from genesis.awareness.scorer import compute_scores, get_staleness_context
from genesis.awareness.signals import SignalCollector, collect_all
from genesis.awareness.types import Depth, TickResult
from genesis.cc.constants import RATE_LIMIT_DEFERRAL_TTL_S
from genesis.db.crud import awareness_ticks, observations
from genesis.infra_profile import cgroup_io as _cgroup_io
from genesis.infra_profile import container_io_limits as _container_io
from genesis.infra_profile import hypervisor_disks as _hypervisor_disks
from genesis.infra_profile.codebase_mcp import SLUG as _CODEBASE_MCP_SLUG
from genesis.infra_profile.codebase_mcp import needs_setup as codebase_mcp_needs_setup
from genesis.infra_profile.store import load_profile
from genesis.observability.events import GenesisEventBus
from genesis.observability.failure_details import failure_details
from genesis.observability.types import Severity, Subsystem
from genesis.resilience.state import CloudStatus
from genesis.routing.types import DegradationLevel

if TYPE_CHECKING:
    from genesis.routing.circuit_breaker import CircuitBreakerRegistry

logger = logging.getLogger(__name__)


async def _sqlite_wal_checkpoint(db) -> None:
    """Run a non-blocking PASSIVE WAL checkpoint via the async API.

    MUST go through ``db.execute`` (the aiosqlite worker thread). Reaching into
    ``db._conn._conn`` and calling it synchronously from the event-loop thread
    raises ``ProgrammingError`` (sqlite3 connections are thread-bound) — which a
    bare ``except`` silently swallows, making the checkpoint a no-op (this was a
    latent bug). ``execute_fetchall`` consumes+closes the cursor (cancellation-
    safe). SQLite-specific; best-effort."""
    with contextlib.suppress(Exception):  # best-effort; failure is harmless
        await db.execute_fetchall("PRAGMA wal_checkpoint(PASSIVE)")


async def _sqlite_wal_truncate(db) -> None:
    """Run a TRUNCATE WAL checkpoint via the async API to reclaim WAL *file* space.

    PASSIVE checkpoints recycle WAL frames in place but never shrink the file;
    TRUNCATE resets it to zero bytes once all readers have caught up. No-op
    (busy) if a reader still holds a snapshot — that case is surfaced by
    :func:`_check_wal_health`. Run on a slow cadence (not every tick) so it
    doesn't needlessly contend with active readers. Goes through ``db.execute``
    (worker thread); ``execute_fetchall`` is cancellation-safe. SQLite-specific;
    best-effort."""
    try:
        rows = await db.execute_fetchall("PRAGMA wal_checkpoint(TRUNCATE)")
        if rows and rows[0][0] == 1:
            logger.debug("WAL TRUNCATE checkpoint blocked by an active reader")
    except Exception:
        pass  # Best-effort; failure is harmless


# WAL-health detection: a pinned checkpoint (e.g. a long-lived connection holding
# a read snapshot from an unclosed/cancelled cursor) makes the WAL file grow
# unbounded. Alert on abnormal WAL size so a stuck reader is caught in minutes,
# not days. Surfaces via the critical-observations job (Telegram) + morning report.
_WAL_SIZE_WARN_BYTES = 100 * 1024 * 1024  # 100 MB → "high" (morning report)
_WAL_SIZE_CRIT_BYTES = 500 * 1024 * 1024  # 500 MB → "critical" (Telegram now)
_WAL_ALERT_COOLDOWN_S = 3600  # one alert per hour max
#: Hourly TRUNCATE (tick ≈ 5 min). NOTE the first fire is NOT at T+60m: the
#: scheduler uses ``next_run_time=now`` so tick 1 lands at T+0, ``_tick_count``
#: is incremented before the ``% N`` test, and tick 12 therefore falls at
#: T + 11x5 = T+55m. The CADENCE is 60m; only the first interval is 55m. Both
#: halves of that have been misread — 12x5=60 ignores the immediate first tick,
#: and "every 55 minutes" over-generalises one interval — and it matters when
#: correlating this block against an incident timeline, where T is the awareness
#: loop's start, not the server's (init lag was ~4 min on one measured restart).
_WAL_TRUNCATE_EVERY_N_TICKS = 12
# None = "never alerted". Must NOT be 0.0: time.monotonic() is since boot, so on a
# freshly-booted host `now - 0.0` is small and would wrongly suppress the first alert.
_last_wal_alert_at: float | None = None


async def _check_wal_health(db) -> None:
    """Create a high/critical observation when the SQLite WAL file is abnormally
    large — the direct symptom of a pinned checkpoint or chronic under-checkpointing.
    Best-effort; never raises into the tick."""
    global _last_wal_alert_at
    try:
        from genesis.env import genesis_db_path

        wal_path = Path(f"{genesis_db_path()}-wal")
        if not wal_path.exists():
            return
        size = wal_path.stat().st_size
    except Exception:
        return  # can't stat — nothing to alert on

    if size < _WAL_SIZE_WARN_BYTES or db is None:
        return
    now = time.monotonic()
    if _last_wal_alert_at is not None and now - _last_wal_alert_at < _WAL_ALERT_COOLDOWN_S:
        return

    mb = size / (1024 * 1024)
    priority = "critical" if size >= _WAL_SIZE_CRIT_BYTES else "high"
    # Set the cooldown BEFORE the write so a failed create (e.g. DB locked — the
    # very scenario this alerts on) still suppresses per-tick retries for an hour.
    _last_wal_alert_at = now
    try:
        await observations.create(
            db,
            id=str(uuid.uuid4()),
            source="wal_health_monitor",
            type="infrastructure_alert",
            content=(
                f"SQLite WAL file is {mb:.0f} MB (warn at "
                f"{_WAL_SIZE_WARN_BYTES // 1024 // 1024} MB). Likely cause: a long-lived "
                f"connection holding a read snapshot (unclosed/cancelled read cursor) "
                f"pinning the WAL checkpoint, or chronic under-checkpointing. Find the "
                f"stuck reader/MCP; a wal_checkpoint(TRUNCATE) reclaims the space once "
                f"it is gone."
            ),
            priority=priority,
            created_at=datetime.now(UTC).isoformat(),
        )
        logger.warning("WAL health alert: %.0f MB (%s)", mb, priority)
    except Exception:
        logger.debug("Failed to create WAL health alert observation", exc_info=True)


async def _record_tailscale_watchdog_events(db) -> None:
    """Best-effort: never raises into the tick (see resilience.tailscale_watchdog_events)."""
    try:
        from genesis.resilience.tailscale_watchdog_events import record_new_events

        await record_new_events(db)
    except Exception:
        logger.debug("tailscale watchdog event check skipped", exc_info=True)


async def _drain_update_history_spool(db) -> None:
    """Best-effort: write update.sh rows left in the spool (genesis.db.update_history_spool)."""
    try:
        from genesis.db.update_history_spool import drain, pending, spool_dir
        from genesis.env import genesis_db_path, update_in_progress

        sdir = spool_dir(genesis_db_path())
        if not pending(sdir):
            return
        if update_in_progress():
            # An update may roll the database back to its pre-update snapshot;
            # a row written now would be erased by that restore while its file
            # is gone. The row waits until the update has finished.
            return
        # Asked again after each write: an update that started since the check
        # above may have taken its snapshot first, so the file is kept.
        # update_in_progress() errs toward "no update" (right for the watchdog),
        # so an unreadable state file or an update past its 4 h cutoff can still
        # read as none here: the window that remains, named rather than closed.
        written, bad = await drain(db, sdir, keep=update_in_progress)
        if written:
            logger.info("Wrote %d spooled update_history row(s)", written)
        if bad:
            logger.warning("Set aside %d unreadable update_history spool file(s) in %s", bad, sdir)
    except Exception:
        logger.warning("update_history spool drain failed; will retry next tick", exc_info=True)


async def _persist_health_alerts(db) -> None:
    """WS-2 M10: reconcile the durable ``alert_events`` open-set from live health.

    The single DESIGNATED writer for alert persistence — runs once per tick in the
    one runtime process. It recomputes the firing alert set via the pure
    ``_compute_alerts()`` and reconciles the durable open-set (open a row per
    newly-firing alert, stamp ``resolved_at`` on any that stopped firing). Writing
    here rather than inside the multi-caller ``_impl_health_alerts`` read path
    avoids the cross-process double-write; the partial unique index makes the
    reconcile idempotent regardless. Best-effort; never raises into the tick.
    """
    if db is None:
        return
    try:
        from genesis.db.crud import alert_events as _ae
        from genesis.mcp.health.errors import _compute_alerts
        from genesis.observability.agent_api_alerts import ALERT_ID, active_alerts, notify_pending
        from genesis.runtime import GenesisRuntime

        observation = {}
        queue_unknown_ids: set[str] = set()
        alerts, _current_ids = await _compute_alerts(
            agent_api_observation=observation, queue_unknown_ids=queue_unknown_ids,
        )
        # Also preserve an open API incident if the health service itself could
        # not initialize and _compute_alerts returned before taking a snapshot.
        alerts = [a for a in alerts if a.get("id") != ALERT_ID]
        alerts.extend(await active_alerts(db, observation))
        active = [
            {
                "alert_id": a["id"],
                "source": a["id"].split(":", 1)[0] if ":" in a["id"] else "health",
                "severity": a.get("severity", "WARNING"),
                "message": a.get("message", ""),
            }
            for a in alerts
            if a.get("id")
        ]
        state = observation.get("status")
        reasons = {ALERT_ID: state} if state in {"healthy", "disabled"} else None
        await _ae.reconcile_open_set(db, active=active, now=datetime.now(UTC).isoformat(),
                                     resolution_reasons=reasons, preserve_ids=queue_unknown_ids)
        runtime = GenesisRuntime.peek()
        await notify_pending(db, getattr(runtime, "_outreach_pipeline", None))
    except Exception:
        logger.debug("alert_events persistence failed (best-effort)", exc_info=True)


# Embedding-backlog degradation: memories stuck at embedding_status='failed' —
# the embedding recovery worker gave up, so they are permanently keyword-only
# (no vector/semantic search) and invisible to every rate/per-run embedding
# alert (the outage that created them is over). Baseline is 0 (verified live).
# HYBRID surfacing: a real-but-modest pile records a NON-paging 'high'
# observation (dashboard / morning report only); only a large pile — a serious
# permanent-loss backlog (HIGH ~= 1.8% of a ~55k store) — escalates to
# 'critical', which the critical-observations job pages to Telegram. The
# always-on count also feeds the neural-monitor via memory_health(). The metric
# fluctuates and partially self-heals, so band + cooldown + auto-resolve is the
# right shape (mirrors the dead-letter accumulation alert). Thresholds are
# tunable module constants. NOTE: 'pending' (self-healing) is context in the
# alert text only; a sustained-pending stuck-worker signal is a separate
# recovery-worker health concern, tracked as a follow-up, not alerted here.
_EMBED_BACKLOG_LOW = 50  # below this: quiet (+ resolve any prior alert)
_EMBED_BACKLOG_HIGH = 1000  # at/above this: 'critical' (pages); else 'high'
_EMBED_BACKLOG_COOLDOWN_S = 3600  # one alert per band per hour max
# Safe as 0.0/"" (unlike _check_wal_health): the band guard below means a fresh
# boot never matches the empty band, so the first real backlog always alerts.
_last_embed_backlog_alert_at: float = 0.0
_last_embed_backlog_band: str = ""

# WS-2 M7 — user-model-delta stream staleness. The reflection user-impact path
# writes deltas to observations(type='user_model_delta'). The stream is honestly
# SPARSE by design: deltas are emitted only when the model of the user genuinely
# changes (the anti-confabulation prompt returns "no change" otherwise). The
# 2026-08-06 diagnosis confirmed the pipeline is healthy — a 288-delta burst in
# an intense March session, then ~3 deltas across 4 months of heavy interaction,
# all correct. So silence is NOT a defect on its own; the alarm must not flap.
#   - 45d threshold: well clear of observed honest gaps (19d with heavy use).
#   - Interaction gate: alert only if foreground sessions ran in the window —
#     silence during a genuine user absence is expected.
#   - Episode-scoped DB dedup: one alert per silence episode, immune to the
#     3-day infrastructure_alert TTL that used to re-mint the same alert every
#     few days (each re-mint re-triggered a paid ego investigation).
#   - 'medium' priority: a slow user-model stream is never urgent.
_USER_MODEL_STALE_DAYS = 45
# Minimum foreground (interactive CC + voice) sessions ACTIVE since the last
# delta for a silence to count as a possible defect rather than an expected quiet
# stretch. Counted by last_activity_at (reused long-lived sessions advance it), so
# 1 is the meaningful floor: a single persistently-reused topic session is enough
# to mean "the user was present." The 45d threshold + episode dedup keep this from
# over-firing (at most one medium alert per drought episode).
_USER_MODEL_MIN_INTERACTION_SESSIONS = 1


def _embed_backlog_band(failed: int) -> str:
    """Bucket the failed-embedding count into a stable band (only meaningful at
    or above ``_EMBED_BACKLOG_LOW``). The alert's content_hash keys on the band,
    not the raw count, so per-tick count drift does not defeat dedup; the exact
    count still appears in the content. A band change is escalation-worthy and
    bypasses the cooldown."""
    if failed < 200:
        return "50-199"
    if failed < _EMBED_BACKLOG_HIGH:
        return "200-999"
    if failed < 5000:
        return "1000-4999"
    return "5000+"


async def _check_embedding_backlog(db) -> None:
    """Alert when embedding_status='failed' memories accumulate.

    Hybrid: a modest pile records a non-paging 'high' observation (dashboard
    only); a large pile (>= HIGH) records a 'critical' one that pages Telegram
    via the critical-observations job. Best-effort — the whole body is guarded
    and never raises into the tick."""
    global _last_embed_backlog_alert_at, _last_embed_backlog_band
    if db is None:
        return
    try:
        from genesis.db.crud.memory import embedding_status_counts

        counts = await embedding_status_counts(db)
        failed = counts.get("failed", 0)

        if failed < _EMBED_BACKLOG_LOW:
            # Under threshold — clear any standing alert and stop.
            await _resolve_embedding_backlog(db)
            return

        band = _embed_backlog_band(failed)
        now = time.monotonic()
        # Same-band re-alerts respect the cooldown; a band change (worsening or
        # improving transition) is escalation-worthy and bypasses it.
        if (
            now - _last_embed_backlog_alert_at < _EMBED_BACKLOG_COOLDOWN_S
            and band == _last_embed_backlog_band
        ):
            return

        priority = "critical" if failed >= _EMBED_BACKLOG_HIGH else "high"
        pending = counts.get("pending", 0)
        content_hash = hashlib.sha256(f"embedding_backlog:{band}".encode()).hexdigest()
        # Keep exactly ONE active alert = the current band. Resolve any
        # stale other-band rows so a worsening (high->critical) OR a partial
        # recovery (critical->high) transition leaves only the current-band
        # row active, instead of a lingering peak-severity row until the
        # backlog fully clears (< LOW). DB-based (not the in-memory band), so
        # it is restart-safe; a no-op in steady state at a fixed band.
        await observations.supersede_except_hash(
            db,
            source="embedding_backlog_monitor",
            type="infrastructure_alert",
            keep_content_hash=content_hash,
            resolved_at=datetime.now(UTC).isoformat(),
            resolution_notes="superseded by a new embedding-backlog band",
        )
        created = await observations.create(
            db,
            id=str(uuid.uuid4()),
            source="embedding_backlog_monitor",
            type="infrastructure_alert",
            content=(
                f"{failed} memories are stuck at embedding_status='failed' — the "
                f"embedding recovery worker gave up on them, so they are "
                f"permanently keyword-only (no vector/semantic search) and "
                f"invisible to the rate-based embedding-failure alert (the outage "
                f"that created them is over). {pending} more are 'pending' and "
                f"still self-healing. Recovery: these failed rows have no "
                f"live pending_embeddings queue entry (it was reaped), so a "
                f"plain failed->pending reset will NOT retry them (nothing "
                f"auto-recovers a reaped failure) — re-enqueue the affected "
                f"memories for embedding (a fresh pending_embeddings row "
                f"each) after checking embedding-provider health."
            ),
            priority=priority,
            created_at=datetime.now(UTC).isoformat(),
            content_hash=content_hash,
            skip_if_duplicate=True,
        )
        if created is None:
            return  # An unresolved alert for this band already exists.
        _last_embed_backlog_alert_at = now
        _last_embed_backlog_band = band
        logger.warning(
            "Embedding backlog alert: %d failed memories (%s observation created)",
            failed,
            priority,
        )
    except Exception:
        logger.debug("Failed embedding backlog check", exc_info=True)


async def _resolve_embedding_backlog(db) -> None:
    """Resolve outstanding embedding-backlog alerts once the failed count drops
    back under ``_EMBED_BACKLOG_LOW``.

    Unconditional (no in-memory "is an alert active?" guard) so it survives a
    restart; the UPDATE is a cheap no-op when nothing matches. Resolving on a
    non-zero count clears the cooldown globals so a genuine recovery -> re-spike
    re-alerts cleanly."""
    global _last_embed_backlog_alert_at, _last_embed_backlog_band
    if db is None:
        return
    try:
        resolved = await observations.resolve_by_source_and_type(
            db,
            source="embedding_backlog_monitor",
            type="infrastructure_alert",
            resolved_at=datetime.now(UTC).isoformat(),
            resolution_notes=(
                f"auto-resolved: failed-embedding backlog back under {_EMBED_BACKLOG_LOW}"
            ),
        )
        if resolved:
            _last_embed_backlog_alert_at = 0.0
            _last_embed_backlog_band = ""
            logger.info(
                "Auto-resolved %d embedding-backlog alert observation(s) on recovery",
                resolved,
            )
    except Exception:
        logger.debug("Failed to resolve embedding backlog alerts", exc_info=True)


async def _check_user_model_staleness(db) -> None:
    """WS-2 M7: alert (non-paging 'medium') when the user_model_delta stream is
    silent for >= _USER_MODEL_STALE_DAYS DESPITE recent user interaction.

    The stream is sparse BY DESIGN, so silence alone is not a defect (see the
    module-level rationale). This is a false-positive-reduced "worth a look"
    nudge, not a "broken" claim: it requires foreground activity in the window,
    fires at most once per silence episode, and is medium priority. Surfaced via
    the infrastructure_alert observation idiom (dashboard + morning report).
    Auto-resolves when a fresh delta lands. Best-effort; never raises into tick."""
    if db is None:
        return
    try:
        async with db.execute(
            "SELECT MAX(created_at) FROM observations WHERE type = 'user_model_delta'"
        ) as cur:
            row = await cur.fetchone()
        last = row[0] if row and row[0] else None

        now_dt = datetime.now(UTC)
        age_days: int | None = None
        if last is not None:
            try:
                age_days = (now_dt - datetime.fromisoformat(last)).days
            except (ValueError, TypeError):
                age_days = None

        is_stale = last is None or (age_days is not None and age_days >= _USER_MODEL_STALE_DAYS)
        if not is_stale:
            await _resolve_user_model_staleness(db)
            return

        # Episode-scoped dedup (DB-backed → restart- and TTL-proof): surface a
        # given silence episode only ONCE.
        #  - Has a last delta: the episode is "silence since that delta" → an
        #    alert created after it means already surfaced.
        #  - No delta EVER: the whole history is one standing episode → ANY prior
        #    alert (regardless of when) means already surfaced. Anchoring on
        #    `now - window` here would slide, re-firing every ~window days.
        if last is not None:
            dedup_sql = (
                "SELECT 1 FROM observations WHERE source = 'user_model_staleness_monitor' "
                "AND type = 'infrastructure_alert' AND created_at > ? LIMIT 1"
            )
            dedup_args: tuple = (last,)
        else:
            dedup_sql = (
                "SELECT 1 FROM observations WHERE source = 'user_model_staleness_monitor' "
                "AND type = 'infrastructure_alert' LIMIT 1"
            )
            dedup_args = ()
        async with db.execute(dedup_sql, dedup_args) as cur:
            if await cur.fetchone() is not None:
                return

        # Interaction gate: alert only if the user was actually interacting in the
        # window (foreground = interactive CC + voice sessions). Silence during a
        # genuine absence is expected, not a defect. The window is the silence
        # since the last delta, or (never-delta) the recent staleness window — so
        # a long-idle install with no recent sessions stays quiet.
        #
        # Match on last_activity_at, NOT started_at: a foreground row can be REUSED
        # across day boundaries (Telegram supergroup topics keep one session and
        # only advance last_activity_at), so a heavily-used but long-lived session
        # that STARTED before the anchor would otherwise be miscounted as no
        # activity — permanently suppressing the alert. last_activity_at reflects
        # real recent use of both fresh and reused sessions.
        interaction_since = (
            last
            if last is not None
            else (now_dt - timedelta(days=_USER_MODEL_STALE_DAYS)).isoformat()
        )
        async with db.execute(
            "SELECT COUNT(*) FROM cc_sessions "
            "WHERE session_type = 'foreground' AND last_activity_at > ?",
            (interaction_since,),
        ) as cur:
            irow = await cur.fetchone()
        interaction = irow[0] if irow and irow[0] is not None else 0
        if interaction < _USER_MODEL_MIN_INTERACTION_SESSIONS:
            return

        detail = (
            "no user_model_delta has ever been recorded under the current pipeline"
            if last is None
            else f"the last user_model_delta was {age_days}d ago ({last})"
        )
        content_hash = hashlib.sha256(b"user_model_staleness").hexdigest()
        created = await observations.create(
            db,
            id=str(uuid.uuid4()),
            source="user_model_staleness_monitor",
            type="infrastructure_alert",
            content=(
                f"User-model learning stream: {detail}, despite {interaction} "
                f"foreground session(s) since. Reflection user-impact deltas "
                f"(observations type='user_model_delta') feed the user-model "
                f"evolution job. NOTE: this stream is sparse BY DESIGN — deltas are "
                f"emitted only when the model of the user genuinely changes, so "
                f"silence is often correct; treat this as a 'worth a look' nudge, "
                f"not a confirmed defect. Do NOT lower MIN_DELTA_CONFIDENCE or "
                f"loosen the user_impact prompt to force emissions — that "
                f"confabulates deltas and corrupts the measured signal. If "
                f"investigating, trace the user_impact rotation's emission path "
                f"(reflection proposes a delta -> observations write), not the gate."
            ),
            priority="medium",
            created_at=now_dt.isoformat(),
            content_hash=content_hash,
            skip_if_duplicate=True,
        )
        if created is None:
            return  # An unresolved staleness alert already exists.
        logger.info("User-model staleness alert (medium): %s", detail)
    except Exception:
        logger.debug("Failed user-model staleness check", exc_info=True)


async def _resolve_user_model_staleness(db) -> None:
    """Resolve a standing user-model staleness alert once a fresh delta lands.

    Unconditional (no in-memory guard) so it survives restart; a cheap no-op when
    nothing matches. Episode dedup is DB-backed (keyed on the last delta), so a
    recovery -> re-staleness naturally re-alerts once against the new anchor."""
    if db is None:
        return
    try:
        resolved = await observations.resolve_by_source_and_type(
            db,
            source="user_model_staleness_monitor",
            type="infrastructure_alert",
            resolved_at=datetime.now(UTC).isoformat(),
            resolution_notes="auto-resolved: a fresh user_model_delta arrived within the window",
        )
        if resolved:
            logger.info("Auto-resolved %d user-model staleness alert(s)", resolved)
    except Exception:
        logger.debug("Failed to resolve user-model staleness alerts", exc_info=True)


# Infra protection posture (silent-skip closure, Phase 3): a memory-plane
# protection that is MISSING must raise a visible alert. infra_profile records
# the effective facts but only emits infrastructure_drift on a fact-hash
# CHANGE (diff.py) — a STABLE unprotected box produced no signal at all
# (observed live: a sibling install ran for weeks with container swap disabled
# and no systemd-oomd, silently, until a memory spike wedged it — the 2026-07
# incident class). Rules read the profile's effective facts; only an EXPLICIT
# defect value alerts — absent/None facts are silence (no guardian host plane,
# cgroup v1, pre-first-refresh), never a false alarm on a public install.
_INFRA_POSTURE_SOURCE = "infra_protection_posture_monitor"
_INFRA_PROFILE_STALE_DAYS = 3.0  # refresh is boot + daily; >3d = refresh broken
# Same-state re-alert bound; the atomic dedup + daily profile-refresh cadence
# are the real guards, this only saves no-op writes (deploy-staleness idiom:
# a CHANGED state bypasses the cooldown via the key comparison).
_INFRA_POSTURE_COOLDOWN_S = 86400.0
_INFRA_POSTURE_SUPERSEDED_NOTE = "superseded: protection posture changed"
_last_infra_posture_alert_at: float = 0.0
_last_infra_posture_key: str = ""

# Memory integrity posture (Phase 0 "make silence loud"): reads the LATEST
# persisted consistency-report / recall-probe rows (the jobs never alert
# themselves — decoupled surfacing) and raises ONE standing 'high'
# infrastructure_alert describing the current state. Fires on: a degraded
# consistency report, a degraded recall probe, OR a stale/stuck checker (the
# checker has run before but produced no non-unknown report within the window —
# a checker stuck on 'unknown' is itself a silent failure and must escalate).
# 'unknown' single runs never alert; pre-migration / no-run-yet is silent.
_MEMORY_INTEGRITY_SOURCE = "memory_integrity_posture_monitor"
_MEMORY_INTEGRITY_COOLDOWN_S = 86400.0
_MEMORY_INTEGRITY_SUPERSEDED_NOTE = "superseded: memory integrity posture changed"
_last_memory_integrity_alert_at: float = 0.0
_last_memory_integrity_key: str = ""


# Shared by every graph-engine posture text. Standing the engine down while the
# lever still selects it is not safe: with `mode: falkordb` every traversal read
# depends on it (each recall degrades to NetworkX with a warning) and
# `probe_falkordb` reports it DOWN. So the lever moves back first.
_FALKORDB_STAND_DOWN = (
    "To stand it down instead, first set graphstore `mode: networkx` "
    '(settings_update("graphstore", {"mode": "networkx"}), or '
    "~/.genesis/config/graphstore.local.yaml) — while `mode: falkordb` is "
    "selected, memory-graph reads depend on the engine, every recall falls back "
    "to NetworkX with a warning, and the health probe reports it DOWN — then "
    "`systemctl --user disable --now genesis-falkordb`, and list "
    "`genesis-falkordb.service` in ~/.genesis/config/disabled_timers so the "
    "installers do not enable it again. This alert reads the "
    "infrastructure profile, refreshed at boot and daily, so after either fix "
    "take a refresh (`infrastructure_profile(refresh=true)`) and it clears at "
    "the next hourly posture check"
)

# Human-readable defect + remediation per rule slug (alert content).
_INFRA_POSTURE_DETAIL = {
    "container_swap_disabled": (
        "container cgroup memory.swap.max is 0 — memory spikes thrash in D-state "
        "instead of spilling to swap (the 2026-07 wedge state). The host "
        "guardian's swap reconciler normally heals this within a tick: check "
        "guardian health on the host, or re-run scripts/host-setup.sh"
    ),
    "oomd_pressure_kill_off": (
        "no systemd-oomd pressure-kill monitor is confirmed in force: either "
        "systemd-oomd is not running, or the user.slice backstop is not "
        "configured and the user-manager monitor is not confirmed live. Nothing "
        "may gracefully kill a memory hog before a hard OOM wedge. Re-run "
        "scripts/bootstrap.sh as the Genesis user (lib/memory_resilience.sh "
        "installs systemd-oomd, lays the user-manager and user.slice drop-ins, "
        "and says which monitor it could not verify)"
    ),
    "oomd_user_manager_unmonitored": (
        "systemd-oomd is running but does not list the user manager, so no "
        "monitor honours genesis-server's kill-me-last preference: a "
        "memory-pressure kill can come only from the root-owned user.slice "
        "backstop, where configured, which ignores it. Re-run "
        "scripts/bootstrap.sh as the Genesis user: lib/memory_resilience.sh "
        "lays the user-manager root-slice drop-in (it survives `systemctl --user "
        "daemon-reload`, systemd issue #43174) and names the check that failed"
    ),
    "pid_ceiling_unprovisioned": (
        "the per-user systemd slice PID/task ceiling is still on systemd's stock "
        "33% default (user-.slice.d/10-defaults.conf) — many concurrent Claude "
        "Code sessions (each spawns MCP subprocess trees) can exhaust it and hit "
        "'Cannot fork' while memory/CPU read green. Re-run scripts/bootstrap.sh "
        "(lib/memory_resilience.sh's pid_budget_apply lays a user-.slice "
        "TasksMax=80% drop-in), or raise TasksMax manually if resources permit"
    ),
    "oom_adj_declaration_not_applied": (
        "a genesis unit's DECLARED OOMScoreAdjust is not the value the kernel is "
        "actually using — the manager's write was refused and failed SILENTLY (no "
        "journal entry, no start failure), so `systemctl show` and the unit file "
        "still agree with each other while the kernel disagrees with both. The "
        "usual cause is a negative value: a user manager cannot lower "
        "oom_score_adj below the oom_score_adj_min of 0 it inherits from init "
        "without CAP_SYS_RESOURCE. Until it matches, that unit's place in the OOM "
        "kill order is not what the unit file says. Compare "
        "`systemctl --user show <unit> -p OOMScoreAdjust` against "
        "`/proc/$(systemctl --user show <unit> -p MainPID --value)/oom_score_adj`, "
        "then set an ACHIEVABLE value — note deleting the line lands on systemd's "
        "unset default of 200, which is more killable, not less"
    ),
    "host_swap_absent": (
        "the host has no swap — the container's swap allowance has nowhere to "
        "spill, so it is protection on paper only. Add host swap "
        "(scripts/host-setup.sh prints the swapfile recipe)"
    ),
    "container_swap_knob_off": (
        "incus limits.memory.swap holds an Incus false value (false/0/no/off, "
        "any case, or a zero byte size) — swap stays disabled across container "
        "restarts. On the host: incus config set <container> "
        "limits.memory.swap true (scripts/host-setup.sh sets this; the host "
        "guardian also reconciles it when healthy)"
    ),
    "networkd_keepconfig_missing": (
        "systemd-networkd manages the default route but its link carries no "
        "KeepConfiguration — a networkd failure under memory pressure DROPS the "
        "address (the 2026-07 eth0 wedge) instead of retaining it. Re-run "
        "scripts/bootstrap.sh (lib/network_resilience.sh sets "
        "KeepConfiguration=true on the default-route link)"
    ),
    "network_watchdog_absent": (
        "the genesis-network-watchdog.timer is not enabled (missing, or its "
        "enable was skipped/failed) — a wedged or route-less systemd-networkd is "
        "never auto-healed and stays down until a manual restart. Re-run "
        "scripts/bootstrap.sh (installs + enables the watchdog timer via "
        "lib/network_resilience.sh)"
    ),
    "tailscale_watchdog_absent": (
        "tailscaled is installed but genesis-tailscale-watchdog.timer is not "
        "enabled (missing, or its install or enable failed) — a stuck Tailscale "
        "tunnel is never auto-healed or reported, and SSH over Tailscale stays "
        "dead until a manual `systemctl restart tailscaled`. Re-run "
        "scripts/bootstrap.sh (lib/network_resilience.sh installs and enables "
        "it). If it is meant to be off, set NETWD_TS_MODE=off in a drop-in on "
        "genesis-tailscale-watchdog.service and leave the timer enabled: the "
        "installer re-enables a disabled timer, and a unit installed in "
        "/etc/systemd/system cannot be masked"
    ),
    "cc_tmp_shared_fs": (
        "the Claude Code scratch dir (~/.genesis/cc-tmp) shares a filesystem "
        "with the container root — a runaway temp write can fill the root disk "
        "and take every CC session down (the watchgod can only mitigate, not "
        "prevent). On the host: re-run scripts/host-setup.sh, or the guardian "
        "gateway redeploy applies scripts/lib/cc_tmp_volume.sh automatically "
        "when no CC session is live (moves cc-tmp onto a dedicated storage "
        "volume, size-capped so a runaway can never reach the rootfs; requires "
        "a block/CoW-backed storage pool — lvm/zfs/btrfs/ceph)"
    ),
    "cc_tmp_apply_blocked_on_cc": (
        "the Claude Code scratch dir (~/.genesis/cc-tmp) still shares a filesystem "
        "with the container root, but the dedicated-volume apply is CONVERGING: its "
        "last attempt skipped only because a CC session was live (attaching would "
        "shadow open temp files). It re-attempts on the next CC-quiet cold-start and "
        "on a periodic timer (genesis-cc-tmp-align) — no action needed unless this "
        "persists across many quiet windows. To close it immediately, a deliberate "
        "container restart runs the apply in the guaranteed-quiet boot window"
    ),
    "falkordb_socket_missing": (
        "the graph engine's unit (genesis-falkordb) is ACTIVE but its unix socket "
        "is absent, so every reader will fail to connect while systemd reports the "
        "service healthy. The unit is Type=notify, so it reached readiness with the "
        "socket open — something removed it afterwards (usually the data dir "
        "~/.genesis/falkordb). `systemctl --user restart genesis-falkordb` "
        "recreates it. " + _FALKORDB_STAND_DOWN
    ),
    "falkordb_unit_failed": (
        "the graph engine's unit (genesis-falkordb) is ARMED (enabled, or selected "
        "by graphstore `mode: falkordb`) but FAILED: it never signalled readiness, "
        "so the start limiter gave up and no reader can connect. Usually the module "
        "failed to load — check `journalctl --user -u genesis-falkordb -n 30` for a "
        "load error (a module without the execute bit, or a redis older than "
        "8.0.0, both refuse at startup; a redis built without systemd support "
        "never signals ready). Re-run scripts/bootstrap.sh to re-provision, then "
        "`systemctl --user reset-failed genesis-falkordb` and start it again. "
        + _FALKORDB_STAND_DOWN
    ),
    "falkordb_selected_not_running": (
        "graphstore `mode: falkordb` selects the graph engine, but nothing is "
        "serving it: its unit (genesis-falkordb) is stopped, or absent with no "
        "socket. A unit that was only STARTED (the documented path) does not come "
        "back after a reboot. `systemctl --user start genesis-falkordb` brings it "
        "back; `systemctl --user enable genesis-falkordb` makes it survive the "
        "next reboot. " + _FALKORDB_STAND_DOWN
    ),
    _CODEBASE_MCP_SLUG: (
        "codebase-memory-mcp is registered (this checkout's .mcp.json or the "
        "user-scope ~/.claude.json), but its managed setup is incomplete — the "
        "settings file ~/.genesis/config/codebase-managed.json is missing or fails "
        "validation (`scripts/codebase_managed.py status` names the error), or the "
        "query unit genesis-cbm-query.service is not enabled — so its launcher refuses and "
        "every Claude Code session shows the server as failed to connect. Fix: "
        "run `configure` (with an already obtained pinned binary) and then "
        "`enable`, per docs/reference/codebase-managed.md, section \"If you see "
        "the 'registered but unconfigured' alert\". Not wanted? Create the "
        "kill-switch file (the `sentinel` path in the settings file if one exists, "
        "else ~/.genesis/codebase-memory-mcp.disabled or the path "
        "CODEBASE_MEMORY_MCP_DISABLE_FILE names) and this alert stops. It reads "
        "the infrastructure profile, so after either fix take a refresh "
        "(`infrastructure_profile(refresh=true)`)"
    ),
    _cgroup_io.SLUG: _cgroup_io.warning_detail(),
    _hypervisor_disks.SLUG: _hypervisor_disks.warning_detail(),
    **{slug: _container_io.warning_detail(slug) for slug in _container_io.SLUGS},
}

# Slugs that are a developer-tooling gap rather than a crash-resilience one, so
# the alert's crash-resilience trailer does not claim otherwise for them.
_INFRA_POSTURE_TOOLING_SLUGS = frozenset({_CODEBASE_MCP_SLUG})

# Slugs for a resource setting that has no effect on this install: advisory,
# and not a crash-resilience gap either.
_INFRA_POSTURE_INERT_SLUGS = frozenset(
    {_cgroup_io.SLUG, _container_io.SLUG_INERT, _container_io.SLUG_UNVERIFIED}
)


def _codebase_mcp_could_alert(section: dict) -> bool:
    """Whether retained codebase_mcp facts could have fed its posture rule."""
    facts = section.get("facts")
    return isinstance(facts, dict) and codebase_mcp_needs_setup(facts) is True

# UnitFileState values that mean an operator ENABLED the graph engine.
_FALKORDB_ENABLED_STATES = frozenset({"enabled", "enabled-runtime"})

# Unit states that mean nothing is serving the engine. The transitional ones
# (activating, deactivating, reloading) are deliberately absent: the profile is a
# point-in-time sample, and a restart it happened to catch is not a posture.
_FALKORDB_STOPPED_STATES = frozenset({"inactive", "failed"})


def _falkordb_selected(facts: dict) -> bool:
    """Does the graphstore lever SELECT the engine (reads depend on it)?

    The lever, not the unit's enablement, is what makes reads depend on the
    engine. The repo's own guidance arms it START-only
    (`systemctl --user start genesis-falkordb`, in config/graphstore.yaml and
    the settings tool's refusal text), so a selected engine is often a DISABLED
    unit, and keying "armed" on enablement alone left exactly that engine
    without an alert when it failed.
    """
    return facts.get("graphstore_mode") == "falkordb"


def _falkordb_armed(facts: dict) -> bool:
    """Selected by the lever, or enabled by an operator — either is intent."""
    return _falkordb_selected(facts) or facts.get("unit_enabled") in _FALKORDB_ENABLED_STATES


def _falkordb_could_alert(section: dict) -> bool:
    """Whether this falkordb section's state could feed a posture rule.

    Mirrors the falkordb rules in _infra_missing_protections: an ACTIVE unit
    (the socket rule) or an ARMED one (the failed and not-running rules). The
    collector always records the unit name and socket path, so non-empty facts
    alone do not mean an engine that was ever in play.
    """
    facts = section.get("facts")
    metrics = section.get("metrics")
    facts = facts if isinstance(facts, dict) else {}
    metrics = metrics if isinstance(metrics, dict) else {}
    return _falkordb_armed(facts) or metrics.get("unit_active_state") == "active"


def _infra_profile_age_days(profile: dict) -> float | None:
    """Age of the profile snapshot in days; None = missing/unparseable stamp."""
    collected_at = profile.get("collected_at")
    if not collected_at:
        return None
    try:
        collected = datetime.fromisoformat(collected_at)
    except (TypeError, ValueError):
        return None
    if collected.tzinfo is None:
        collected = collected.replace(tzinfo=UTC)
    return (datetime.now(UTC) - collected).total_seconds() / 86400.0


def _infra_missing_protections(profile: dict) -> list[str]:
    """Evaluate the memory-, network-, and storage-plane protection rules against profile facts.

    Only an EXPLICIT defect value counts — absent/None facts stay silent.
    Tri-state contract for cgroup_memory_swap_max (collectors/container.py):
    int 0 = the wedge state, "max"/nonzero int = healthy, None = unreadable
    (cgroup v1). Returns sorted rule slugs (keys of _INFRA_POSTURE_DETAIL)."""
    sections = profile.get("sections") or {}

    def _facts(plane: str) -> dict:
        # Only a status=="ok" section is trusted: on a per-section collector
        # failure _merge_section RETAINS the previous facts (status=error/
        # unavailable) while still bumping the top-level collected_at, so
        # without this gate the rules would assert posture from stale facts
        # that the >3d staleness check cannot see (Codex P2, PR #1096).
        section = sections.get(plane)
        if not isinstance(section, dict) or section.get("status") != "ok":
            return {}
        facts = section.get("facts")
        return facts if isinstance(facts, dict) else {}

    def _metrics(plane: str) -> dict:
        # Same status gate as _facts: a not-ok section RETAINS its previous
        # values, and asserting posture from stale readings is the defect that
        # gate exists to prevent. Metrics (not facts) because volatile states
        # must not be hashed — see infra_profile/types.py.
        section = sections.get(plane)
        if not isinstance(section, dict) or section.get("status") != "ok":
            return {}
        metrics = section.get("metrics")
        return metrics if isinstance(metrics, dict) else {}

    def _explicit_zero(value: object) -> bool:
        # bool is an int subclass (False == 0), so a malformed bool fact must
        # never read as "explicitly zero".
        return isinstance(value, int) and not isinstance(value, bool) and value == 0

    missing: list[str] = []
    memory = _facts("memory")
    swap_max = memory.get("cgroup_memory_swap_max")
    if _explicit_zero(swap_max):
        missing.append("container_swap_disabled")
    # Gated on a readable cgroup swap knob (a cgroup-v2 proxy): on v1 the
    # pressure-kill policy cannot work, so False there is not actionable.
    # oomd not running is the alarm whatever is configured. Otherwise either
    # monitor is protection: the user manager (live, the operative one) or
    # user.slice (the backstop, configured). Neither is the alarm; an unknown
    # user-manager state with user.slice off is treated as neither.
    if swap_max is not None and (
        memory.get("oomd_active") is False
        or (
            memory.get("oomd_user_slice_kill") is False
            and memory.get("oomd_user_manager_monitored") is not True
        )
    ):
        missing.append("oomd_pressure_kill_off")
    # The user-manager monitor explicitly not live: protection degrades to the
    # backstop, where kill-me-last is ignored. Explicit False only (None means
    # oomctl or a user manager is absent: nothing to act on).
    if swap_max is not None and memory.get("oomd_user_manager_monitored") is False:
        missing.append("oomd_user_manager_unmonitored")
    # PID/task ceiling still on systemd's stock 33% default. Explicit False only
    # (the collector reports the EFFECTIVE cap vs the container root budget);
    # None/absent (unreadable / no container cap) stays silent.
    if memory.get("pid_ceiling_effective_ok") is False:
        missing.append("pid_ceiling_unprovisioned")
    # A unit whose DECLARED OOMScoreAdjust is not what the kernel applied. Explicit
    # False only: the collector returns None when the question does not apply (not
    # under a genesis systemd unit, nothing declared) or cannot be answered, and
    # None stays silent. This is the generalised form of a defect that sat unnoticed
    # for as long as the declaration existed, because the failed write is silent on
    # every surface EXCEPT a direct /proc read.
    if memory.get("oom_score_adj_declared_ok") is False:
        missing.append("oom_adj_declaration_not_applied")
    # host_system comes from the guardian host plane; absent = no guardian =
    # no signal. NOT memory.facts.swap_total — that reads 0 on a HEALTHY
    # container (meminfo swap isn't virtualized; verified live 2026-07-16).
    if _explicit_zero(_facts("host_system").get("swap_total_kb")):
        missing.append("host_swap_absent")
    # Persistent incus knob, visible container-side. Any nonempty Incus false
    # value is off; the Incus default is true, so absent/unset is healthy.
    # Covers installs WITHOUT a working guardian (the guardian reconciles this
    # knob itself).
    limits = _facts("host_virt").get("container_limits")
    raw = limits.get("limits.memory.swap") if isinstance(limits, dict) else None
    if isinstance(raw, str) and raw.strip():
        from genesis.guardian.swap_watch import is_swap_on

        if not is_swap_on(raw):
            missing.append("container_swap_knob_off")
    # Network plane, gated on networkd actually managing the default route
    # (collectors/container.py::_networkd_manages_link). On a NetworkManager
    # box the fact is False/absent, so these rules stay silent — the
    # KeepConfiguration + watchdog protections only apply under networkd.
    network = _facts("network")
    if network.get("networkd_manages_default_route") is True:
        if network.get("networkd_default_route_keepconfig") is False:
            missing.append("networkd_keepconfig_missing")
        if network.get("network_watchdog_enabled") is False:
            missing.append("network_watchdog_absent")
    # Independent of networkd: wherever tailscaled is installed, its watchdog
    # should be. A mask, where one exists (masked before install), is
    # deliberate; the durable off switch is a NETWD_TS_MODE=off drop-in, which
    # leaves the timer enabled. Unknown (None) stays silent.
    ts_state = network.get("tailscale_watchdog_unit_state")
    if (
        network.get("tailscaled_loaded") is True
        and isinstance(ts_state, str)
        and ts_state not in ("enabled", "masked", "masked-runtime")
    ):
        missing.append("tailscale_watchdog_absent")
    # Storage plane: cc-tmp blast-radius isolation (EFFECTIVE-state fact from
    # collectors/container.py::collect_storage). Gated on an lxc container —
    # the remedy is a dedicated incus volume, which only exists on a container
    # install; a bare-metal/other topology where the fact reads False is not
    # actionable, so stay silent there.
    if (
        _facts("virt").get("container") == "lxc"
        and _facts("storage").get("cc_tmp_isolated") is False
    ):
        # cc-tmp is on the rootfs either way (fact stays False), but distinguish
        # the CONVERGING state — the opportunistic apply skipped only because a CC
        # session was live, and will attach on the next quiet cold-start/lull —
        # from a state that needs a human (unsupported pool, verify-failed, or
        # never-attempted). Only the surfaced detail differs; the alert still fires
        # so the posture stays honest that isolation is not yet in place.
        if _facts("storage").get("cc_tmp_apply_blocked_on_cc") is True:
            missing.append("cc_tmp_apply_blocked_on_cc")
        else:
            missing.append("cc_tmp_shared_fs")
    # IOWeight-family settings Genesis puts on user units and scopes, with no io
    # controller for the user manager to apply them: systemd accepts and
    # ignores them silently. Explicit False only (None/absent = unread).
    if _facts("storage").get("user_manager_io_delegated") is False and _cgroup_io.SETTERS:
        missing.append(_cgroup_io.SLUG)
    # Graph engine. An unselected engine (no unit, so the shipped falkordb
    # default reads quietly from NetworkX; or an overlay pinning networkx) stays
    # silent when disabled or stopped — alerting there would fire on every
    # install that never provisioned it. Three states are wrong. Active-without-a-socket: systemd
    # reports the service healthy while every reader would fail to connect.
    # Armed-and-failed: the unit is Type=notify, so a module that will not load
    # (or a redis that never signals readiness) never reaches `active` at all —
    # it cycles through the start limiter into `failed`. Selected-and-not-
    # running: the lever routes reads to an engine nothing is serving — the
    # state a START-only unit is in after any reboot, which never reaches
    # `failed` and which enablement cannot see. Explicit values only, per this
    # function's contract.
    falkordb = _metrics("falkordb")
    falkordb_facts = _facts("falkordb")
    falkordb_state = falkordb.get("unit_active_state")
    if falkordb_state == "active" and falkordb.get("socket_present") is False:
        missing.append("falkordb_socket_missing")
    elif falkordb_state == "failed" and _falkordb_armed(falkordb_facts):
        missing.append("falkordb_unit_failed")
    elif _falkordb_selected(falkordb_facts) and (
        falkordb_state in _FALKORDB_STOPPED_STATES
        or (falkordb_state is None and falkordb.get("socket_present") is False)
    ):
        missing.append("falkordb_selected_not_running")
    # codebase-memory-mcp registered (so every session tries it) but not set up,
    # and the owner has not opted out with the kill-switch file. The verdict is
    # the SAME function the installers' notice runs; None (could not tell)
    # stays silent, per this function's contract.
    if codebase_mcp_needs_setup(_facts("codebase_mcp")) is True:
        missing.append(_CODEBASE_MCP_SLUG)
    # A Proxmox VM disk with no IO ceiling in its in-force config, unless the
    # owner switched the rule off with its kill-switch file.
    if not _hypervisor_disks.disabled() and _hypervisor_disks.unlimited_disks(
        _facts(_hypervisor_disks.SECTION)
    ):
        missing.append(_hypervisor_disks.SLUG)
    # Container disk IO limits, by what backs the root filesystem: a note on
    # virtual-device storage, where Incus limits cannot apply; on a physical
    # device, an alert when none are configured or the kernel holds none.
    missing.extend(
        _container_io.findings(
            _facts(_container_io.CONTAINER_SECTION),
            _facts(_container_io.HOST_SECTION),
            _metrics(_container_io.HOST_SECTION),
            _facts("virt").get("container"),
        )
    )
    return sorted(missing)


# How each subject-bearing slug labels its subjects in the alert text.
_SUBJECT_LABEL = {
    _hypervisor_disks.SLUG: "Disks",
    **{slug: "Devices" for slug in _container_io.SLUGS},
}


def _infra_posture_subjects(profile: dict) -> dict[str, list[str]]:
    """The things each subject-bearing slug is about (disk or device names).

    They are appended to that slug's static detail and folded into the alert
    key, so a change in WHICH disks are affected re-raises the alert. A slug
    absent here keeps its bare key, byte-identical to before.
    """
    sections = profile.get("sections") or {}
    subjects: dict[str, list[str]] = {}
    section = sections.get(_hypervisor_disks.SECTION)
    if isinstance(section, dict) and section.get("status") == "ok":
        disks = _hypervisor_disks.unlimited_disks(section.get("facts"))
        if disks:
            subjects[_hypervisor_disks.SLUG] = disks
    section = sections.get(_container_io.CONTAINER_SECTION)
    if isinstance(section, dict) and section.get("status") == "ok":
        devices = _container_io.device_names(section.get("metrics"))
        if devices:
            subjects.update({slug: devices for slug in _container_io.SLUGS})
    return subjects


_POSTURE_PLANES = (
    "memory",
    "host_system",
    "host_virt",
    "network",
    "storage",
    # The falkordb rules' only inputs come from this section. Without it here, a
    # collector failure (which RETAINS stale values under status=error) would
    # make the rules fall silent AND leave `unverifiable` empty — resolving an
    # open engine alert while the engine is still broken and unobservable.
    "falkordb",
    # Same reason: the codebase-memory-mcp rule's only input.
    "codebase_mcp",
    # The hypervisor-disk-limits rule's only input.
    _hypervisor_disks.SECTION,
    # The container disk IO-limit rules' two inputs (#4691).
    _container_io.CONTAINER_SECTION,
    _container_io.HOST_SECTION,
)

# Planes whose retained facts are non-empty even when they could never have fed
# a rule. For these, "retained facts" is not evidence of a prior posture, so the
# hold applies only when the retained state could actually have alerted.
# Each check gets the plane's section and the whole sections map: whether one
# plane's retained facts could have alerted can depend on another plane.
_POSTURE_PLANE_RELEVANT = {
    "falkordb": lambda section, _sections: _falkordb_could_alert(section),
    "codebase_mcp": lambda section, _sections: _codebase_mcp_could_alert(section),
    # False while the kill switch is armed or provisioning is unconfigured, so
    # neither holds an open alert (#5161).
    _hypervisor_disks.SECTION: lambda section, _sections: _hypervisor_disks.could_alert(section),
    # Only physical block backing can raise a real container IO-limit alert.
    _container_io.CONTAINER_SECTION: lambda section, sections: _container_io.could_alert(
        _container_io.CONTAINER_SECTION, section, sections
    ),
    _container_io.HOST_SECTION: lambda section, sections: _container_io.could_alert(
        _container_io.HOST_SECTION, section, sections
    ),
}


def _infra_unverifiable_planes(profile: dict) -> list[str]:
    """Posture planes whose section is present but NOT ok while carrying
    retained (stale) facts — we previously knew something there and currently
    cannot verify it, so an all-clear must be held. A not-ok section with
    EMPTY facts (e.g. host planes on a guardian-less install, permanently
    "unavailable") never contributed a rule and blocks nothing; neither does
    a plane whose retained state its relevance check rules out (an unarmed
    graph engine)."""
    sections = profile.get("sections") or {}
    unverifiable: list[str] = []
    for plane in _POSTURE_PLANES:
        section = sections.get(plane)
        if (
            isinstance(section, dict)
            and section.get("status") != "ok"
            and isinstance(section.get("facts"), dict)
            and section.get("facts")
            and _POSTURE_PLANE_RELEVANT.get(plane, lambda _s, _all: True)(section, sections)
        ):
            unverifiable.append(plane)
    return unverifiable


async def _check_infra_protection_posture(db) -> None:
    """Alert when a memory-, network-, or storage-plane protection is missing or the profile is stale.

    One 'high' infrastructure_alert (dashboard + morning report; the WS-2 M10
    reconciler absorbs it into the durable open-set), or one 'low' informational
    note when every finding is a setting with no effect here
    (_INFRA_POSTURE_INERT_SLUGS; dashboard only, the morning report reads
    critical/high/medium), describing the CURRENT
    posture. Invariant: at most one open row for this source — a posture
    change supersedes the previous row (same "exactly one active alert = the
    current state" pattern as deploy staleness). A stale profile (>3d; refresh
    is boot + daily) raises its own distinct alert INSTEAD of asserting
    posture from dead facts. Auto-resolves when the profile is fresh and no
    protection is missing. Best-effort; never raises into the tick."""
    global _last_infra_posture_alert_at, _last_infra_posture_key
    if db is None:
        return
    try:
        profile = await asyncio.to_thread(load_profile)
        if not profile:
            return  # pre-first-refresh (fresh install) — nothing to assert
        age_days = _infra_profile_age_days(profile)
        if age_days is None:
            return  # no usable collected_at stamp — cannot assert anything
        collected_at = profile.get("collected_at")
        priority = "high"

        if age_days > _INFRA_PROFILE_STALE_DAYS:
            key = "profile_stale"
            content = (
                f"Infra protection posture is UNKNOWN — the infrastructure "
                f"profile is stale (collected {collected_at}, {age_days:.1f}d "
                f"ago; the refresh runs at boot + daily). The refresh pipeline "
                f"is broken — check genesis-server logs for infra_profile "
                f"refresh errors. Posture rules were skipped; any prior "
                f"posture findings are unverifiable until a fresh profile lands."
            )
        else:
            missing = _infra_missing_protections(profile)
            unverifiable = _infra_unverifiable_planes(profile)
            # Informational notes are not posture: with only notes left they
            # must not decide between hold and replace, or an unverifiable
            # plane's open high alert would be superseded by a low note.
            real = [slug for slug in missing if slug not in _INFRA_POSTURE_INERT_SLUGS]
            if not real and unverifiable:
                # A plane with retained-but-unverifiable facts: neither
                # alarm nor all-clear — hold the current state until the
                # section collector recovers.
                return
            if not missing:
                await _resolve_infra_protection_posture(db)
                return
            subjects = _infra_posture_subjects(profile)
            key = ",".join(
                f"{slug}[{','.join(subjects[slug])}]" if subjects.get(slug) else slug
                for slug in missing
            )
            details = "; ".join(
                f"[{slug}] {_INFRA_POSTURE_DETAIL[slug]}"
                + (f". {_SUBJECT_LABEL.get(slug, 'Affected')}: {', '.join(subjects[slug])}"
                   if subjects.get(slug) else "")
                for slug in missing
            )
            # Informational findings alone are a low note, never the high
            # alert (the deploy-staleness informational-class pattern). Any
            # other finding beside them keeps the row high.
            if set(missing) <= _INFRA_POSTURE_INERT_SLUGS:
                priority = "low"
                content = (
                    f"Infra posture note (informational, profile collected "
                    f"{collected_at}): {details}."
                )
            else:
                content = (
                    f"Infra protection posture: {len(missing)} protection(s) "
                    f"missing on this install (profile collected {collected_at}): "
                    f"{details}."
                )
            if any(
                slug not in _INFRA_POSTURE_TOOLING_SLUGS | _INFRA_POSTURE_INERT_SLUGS
                for slug in missing
            ):
                content += (
                    " Each missing protection removes a crash-resilience "
                    "guarantee this box relies on (2026-07 incident class)."
                )
            tooling = [slug for slug in missing if slug in _INFRA_POSTURE_TOOLING_SLUGS]
            if tooling:
                content += (
                    f" {', '.join(tooling)}: a developer-tooling gap, not a "
                    f"crash-resilience one."
                )
            inert = [slug for slug in missing if slug in _INFRA_POSTURE_INERT_SLUGS]
            if inert and priority == "high":
                content += (
                    f" {', '.join(inert)}: informational, a setting with no effect "
                    f"here, not a missing protection."
                )
            if unverifiable:
                content += (
                    f" Additionally unverifiable (section collector failing, "
                    f"facts retained but stale): {', '.join(unverifiable)}."
                )

        now = time.monotonic()
        if (
            _last_infra_posture_alert_at
            and now - _last_infra_posture_alert_at < _INFRA_POSTURE_COOLDOWN_S
            and key == _last_infra_posture_key
        ):
            return
        content_hash = hashlib.sha256(f"infra_posture:{key}".encode()).hexdigest()
        # Keep exactly ONE active alert = the current state (deploy-staleness
        # pattern): retire any other-state sibling — including a prior
        # stale-profile row once fresh facts arrive, and vice versa.
        await observations.supersede_except_hash(
            db,
            source=_INFRA_POSTURE_SOURCE,
            type="infrastructure_alert",
            keep_content_hash=content_hash,
            resolved_at=datetime.now(UTC).isoformat(),
            resolution_notes=_INFRA_POSTURE_SUPERSEDED_NOTE,
        )
        created = await observations.create(
            db,
            id=str(uuid.uuid4()),
            source=_INFRA_POSTURE_SOURCE,
            type="infrastructure_alert",
            content=content,
            priority=priority,
            created_at=datetime.now(UTC).isoformat(),
            content_hash=content_hash,
            skip_if_duplicate=True,
        )
        _last_infra_posture_alert_at = now
        _last_infra_posture_key = key
        if created is not None:
            logger.warning("Infra protection posture %s (%s): %s",
                           "note" if priority == "low" else "alert", priority, key)
    except Exception:
        logger.debug("Failed infra protection posture check", exc_info=True)


async def _resolve_infra_protection_posture(db) -> None:
    """Resolve standing posture alerts once the profile is fresh and complete.

    Unconditional (no in-memory guard) so it survives restart; a cheap no-op
    when nothing matches. Clears the cooldown key so recovery → re-degradation
    re-alerts promptly."""
    global _last_infra_posture_alert_at, _last_infra_posture_key
    if db is None:
        return
    try:
        resolved = await observations.resolve_by_source_and_type(
            db,
            source=_INFRA_POSTURE_SOURCE,
            type="infrastructure_alert",
            resolved_at=datetime.now(UTC).isoformat(),
            resolution_notes=(
                "auto-resolved: all memory/network protections present and the profile is fresh"
            ),
        )
        if resolved:
            _last_infra_posture_alert_at = 0.0
            _last_infra_posture_key = ""
            logger.info("Auto-resolved %d infra protection posture alert(s)", resolved)
    except Exception:
        logger.debug("Failed to resolve infra posture alerts", exc_info=True)


_EGO_LIVENESS_TYPE = "ego_alert"
_EGO_LIVENESS_SOURCES = {
    "user_ego_cycle": "ego_liveness:user_ego_cycle",
    "genesis_ego_cycle": "ego_liveness:genesis_ego_cycle",
}
_EGO_LIVENESS_LABELS = {
    "user_ego_cycle": "User ego (CEO)",
    "genesis_ego_cycle": "Genesis ego (COO)",
}


async def _check_ego_liveness(db) -> None:
    """Alert when an ego has completed NO real cycle well past its cadence.

    Reads the durable ``job_health.last_success`` (advanced ONLY on a completed
    cycle) — never the ``is_running`` / heartbeat / ``next_fire_at`` proxies that
    stay green while an ego is deadlocked (the 3-day-stall-reads-healthy bug).
    Conservative thresholds (``ego.liveness``) so a legitimate adaptive backoff
    or quiet-hours lull never trips; ``gated`` (waiting on the user) and
    ``is_paused`` (a chosen state) are NOT stalls. One self-superseding 'high'
    observation PER EGO (its own source), auto-resolved when a cycle completes.
    Best-effort; never raises into the tick."""
    if db is None:
        return
    try:
        from genesis.autonomy.cli_policy import load_autonomous_cli_policy
        from genesis.db.crud import ego as ego_crud
        from genesis.db.crud import job_health as job_health_crud
        from genesis.ego.liveness import compute_ego_liveness
        from genesis.runtime import GenesisRuntime

        rt = GenesisRuntime.instance()
        try:
            gate_on = load_autonomous_cli_policy().manual_approval_required
        except Exception:
            gate_on = True
        managers = (
            ("user_ego_cycle", getattr(rt, "_ego_cadence_manager", None)),
            ("genesis_ego_cycle", getattr(rt, "_genesis_ego_cadence_manager", None)),
        )
        for source_tag, mgr in managers:
            source = _EGO_LIVENESS_SOURCES[source_tag]
            # A disabled ego (no manager) has no cadence to be overdue against —
            # clear any standing stall alert rather than leaving it open forever.
            if mgr is None:
                await observations.resolve_by_source_and_type(
                    db,
                    source=source,
                    type=_EGO_LIVENESS_TYPE,
                    resolved_at=datetime.now(UTC).isoformat(),
                    resolution_notes="auto-resolved: ego disabled (no cadence manager)",
                )
                continue
            try:
                last_success = await job_health_crud.get_job_last_success(
                    db,
                    source_tag,
                )
                last_intent = await ego_crud.get_state(
                    db,
                    f"last_proactive_fire:{source_tag}",
                )
                last_gated = await ego_crud.get_state(
                    db,
                    f"last_gated:{source_tag}",
                )
                gated = (
                    await ego_crud.has_pending_cli_approval(db, source_tag) if gate_on else False
                )
                live = compute_ego_liveness(
                    last_success_at=last_success,
                    last_intent_at=last_intent,
                    current_interval_minutes=mgr.current_interval_minutes,
                    gated=gated,
                    last_gated_at=last_gated,
                )
            except Exception:
                logger.debug(
                    "ego liveness compute failed for %s",
                    source_tag,
                    exc_info=True,
                )
                continue

            if not live.stalled:
                # Covers a completed cycle OR the ego going gated/paused/globally
                # paused since the last alert — all legitimately non-stalled.
                await observations.resolve_by_source_and_type(
                    db,
                    source=source,
                    type=_EGO_LIVENESS_TYPE,
                    resolved_at=datetime.now(UTC).isoformat(),
                    resolution_notes=(
                        "auto-resolved: ego no longer stalled "
                        "(cycle completed, or now gated/paused)"
                    ),
                )
                continue

            label = _EGO_LIVENESS_LABELS.get(source_tag, source_tag)
            overdue_h = (live.overdue_minutes or 0.0) / 60.0
            content = (
                f"{label} is actively trying to cycle but has completed none in "
                f"{overdue_h:.1f}h (expected every ~{int(mgr.current_interval_minutes)}m; "
                f"stall threshold {live.threshold_minutes / 60:.0f}h). It keeps "
                f"pushing cycle signals but they never finish — check the ego "
                f"consumer and any dispatch gate in the genesis-server logs."
            )
            # Stable per-ego hash: skip_if_duplicate keeps a persisting stall from
            # re-creating each tick; the row auto-resolves when a cycle lands.
            content_hash = hashlib.sha256(source.encode()).hexdigest()
            await observations.supersede_except_hash(
                db,
                source=source,
                type=_EGO_LIVENESS_TYPE,
                keep_content_hash=content_hash,
                resolved_at=datetime.now(UTC).isoformat(),
                resolution_notes="superseded: ego liveness state changed",
            )
            created = await observations.create(
                db,
                id=str(uuid.uuid4()),
                source=source,
                type=_EGO_LIVENESS_TYPE,
                content=content,
                priority="high",
                created_at=datetime.now(UTC).isoformat(),
                content_hash=content_hash,
                skip_if_duplicate=True,
            )
            if created is not None:
                logger.warning("Ego liveness alert: %s stalled", source_tag)
    except Exception:
        logger.debug("Failed ego liveness check", exc_info=True)


async def _check_memory_integrity_posture(db) -> None:
    """Alert when memory storage consistency or recall health has degraded.

    Reads the LATEST persisted memory_consistency_reports / recall_probe_runs
    rows (the jobs self-persist; this is the decoupled alerting layer, matching
    infra posture). One 'high' infrastructure_alert = the current state; a
    posture change supersedes the prior row. Fires on: a degraded consistency
    report, a degraded recall probe, or a stale/stuck checker (has run before
    but no non-unknown consistency report within stale_report_days — a checker
    frozen on 'unknown' is itself a silent failure). 'unknown' single runs never
    alert; pre-migration / no-run-yet is silent. Auto-resolves when clear.
    Best-effort; never raises into the tick."""
    global _last_memory_integrity_alert_at, _last_memory_integrity_key
    if db is None:
        return
    try:
        from genesis.db.crud import memory_integrity as mi_crud
        from genesis.memory import integrity_config

        latest_consistency = await mi_crud.latest_consistency_report(db)
        latest_probe = await mi_crud.latest_recall_probe_run(db)
        # Pre-migration or no run yet → nothing to assert (silent, not "healthy").
        if latest_consistency is None and latest_probe is None:
            return

        findings: list[tuple[str, str]] = []

        if latest_consistency is not None and latest_consistency.get("status") == "degraded":
            try:
                counts = json.loads(latest_consistency.get("counts_json") or "{}")
            except (json.JSONDecodeError, TypeError):
                counts = {}
            nonzero = ", ".join(
                f"{k}={v}" for k, v in sorted(counts.items()) if isinstance(v, int) and v > 0
            )
            findings.append(
                (
                    "consistency_degraded",
                    f"cross-backend consistency DEGRADED ({nonzero or 'see report'}) — "
                    f"memories exist that are silently unreachable via a retrieval lane "
                    f"or points with no owning row",
                )
            )

        if latest_probe is not None and latest_probe.get("status") == "degraded":
            hr = latest_probe.get("hit_rate")
            base = latest_probe.get("baseline_hit_rate")
            findings.append(
                (
                    "recall_degraded",
                    f"recall-health DEGRADED (hit_rate={hr}, baseline={base}) — golden "
                    f"queries are returning their expected memories less often than the "
                    f"trailing baseline",
                )
            )

        # Stale/stuck detection: a signal that has run LONGER than the window
        # (earliest row predates it) yet produced no conclusive run within it is
        # dead or wedged-on-unknown — NOT a fresh install. Applies to both the
        # consistency checker AND the recall probe. Only when mode != off.
        if integrity_config.effective_mode() != "off":
            cfg = integrity_config.load_config()
            stale_days = integrity_config.knob_int(cfg, "stale_report_days")
            # Match the stored `datetime('now')` format (space-separated, no tz)
            # so BOTH the SQL `created_at >= ?` and the Python `earliest < since`
            # comparisons sort lexically = chronologically. isoformat()'s 'T' +
            # offset would break same-date lexical ordering.
            since_iso = (datetime.now(UTC) - timedelta(days=stale_days)).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
            # Consistency checker staleness.
            if latest_consistency is not None:
                earliest = await mi_crud.earliest_report_at(db)
                if (
                    earliest is not None
                    and earliest < since_iso
                    and not await mi_crud.has_recent_non_unknown_report(db, since_iso=since_iso)
                ):
                    findings.append(
                        (
                            "reports_stale",
                            f"the consistency checker has produced no conclusive "
                            f"(non-unknown) report in {stale_days}d — the job is dead or "
                            f"stuck reporting 'unknown' (e.g. Qdrant persistently "
                            f"unreachable); memory integrity is currently UNVERIFIED",
                        )
                    )
            # Recall-probe staleness — EXEMPT a never-configured/unseeded golden
            # set (latest unknown='golden_set_too_small' is needs-setup, not a
            # failure); only a real measurement failure (retriever error) escalates.
            if latest_probe is not None and not (
                latest_probe.get("status") == "unknown"
                and latest_probe.get("unknown_reason") == "golden_set_too_small"
            ):
                earliest_p = await mi_crud.earliest_probe_run_at(db)
                if (
                    earliest_p is not None
                    and earliest_p < since_iso
                    and not await mi_crud.has_recent_conclusive_probe(db, since_iso=since_iso)
                ):
                    findings.append(
                        (
                            "recall_stale",
                            f"the recall-health probe has produced no conclusive run in "
                            f"{stale_days}d — the retriever is failing or the probe is "
                            f"wedged; recall health is currently UNVERIFIED",
                        )
                    )

        if not findings:
            # Do NOT treat an inconclusive measurement as recovery. If the latest
            # consistency report is 'unknown' (Qdrant down), or the latest probe
            # is 'unknown' for a real reason (not needs-setup), a prior degraded
            # posture must PERSIST until a conclusive healthy run demonstrates it.
            consistency_inconclusive = (
                latest_consistency is not None and latest_consistency.get("status") == "unknown"
            )
            probe_inconclusive = (
                latest_probe is not None
                and latest_probe.get("status") == "unknown"
                and latest_probe.get("unknown_reason") != "golden_set_too_small"
            )
            if consistency_inconclusive or probe_inconclusive:
                return  # hold the current posture — recovery not demonstrated
            await _resolve_memory_integrity_posture(db)
            return

        key = ",".join(slug for slug, _ in findings)
        now = time.monotonic()
        if (
            _last_memory_integrity_alert_at
            and now - _last_memory_integrity_alert_at < _MEMORY_INTEGRITY_COOLDOWN_S
            and key == _last_memory_integrity_key
        ):
            return
        details = "; ".join(detail for _, detail in findings)
        content = (
            f"Memory integrity posture: {details}. Recall silently degrades when "
            f"these drift — this is the 'make silence loud' signal (Phase 0 is "
            f"detect-only; repair is a separate lane)."
        )
        content_hash = hashlib.sha256(f"memory_integrity:{key}".encode()).hexdigest()
        await observations.supersede_except_hash(
            db,
            source=_MEMORY_INTEGRITY_SOURCE,
            type="infrastructure_alert",
            keep_content_hash=content_hash,
            resolved_at=datetime.now(UTC).isoformat(),
            resolution_notes=_MEMORY_INTEGRITY_SUPERSEDED_NOTE,
        )
        created = await observations.create(
            db,
            id=str(uuid.uuid4()),
            source=_MEMORY_INTEGRITY_SOURCE,
            type="infrastructure_alert",
            content=content,
            priority="high",
            created_at=datetime.now(UTC).isoformat(),
            content_hash=content_hash,
            skip_if_duplicate=True,
        )
        _last_memory_integrity_alert_at = now
        _last_memory_integrity_key = key
        if created is not None:
            logger.warning("Memory integrity posture alert: %s", key)
    except Exception:
        logger.debug("Failed memory integrity posture check", exc_info=True)


async def _resolve_memory_integrity_posture(db) -> None:
    """Resolve standing memory-integrity alerts once posture is clear.

    Unconditional (survives restart); a cheap no-op when nothing matches."""
    global _last_memory_integrity_alert_at, _last_memory_integrity_key
    if db is None:
        return
    try:
        resolved = await observations.resolve_by_source_and_type(
            db,
            source=_MEMORY_INTEGRITY_SOURCE,
            type="infrastructure_alert",
            resolved_at=datetime.now(UTC).isoformat(),
            resolution_notes="auto-resolved: memory consistency and recall health nominal",
        )
        if resolved:
            _last_memory_integrity_alert_at = 0.0
            _last_memory_integrity_key = ""
            logger.info("Auto-resolved %d memory integrity posture alert(s)", resolved)
    except Exception:
        logger.debug("Failed to resolve memory integrity posture alerts", exc_info=True)


# Deploy staleness (WS-B): merged ≠ deployed. A bare git-merge between
# update.sh runs deploys code but silently skips tier-2 activation (systemd
# unit installation, guardian host redeploy, CC/Node pins) — observed live
# 2026-07-13: six days of manual merges left a shipped timer uninstalled and
# the host guardian a week behind, with zero signal anywhere. The collectors
# live in observability/snapshots/deploy_health.py (shared with the health
# snapshot); this check is the alerting layer. Hybrid severity: any drift is
# a non-paging 'high' (dashboard), except commits-behind-upstream alone, which
# is 'medium' (routine maintenance); 'critical' (pages Telegram) only when
# SUSTAINED — the 'stale_update' finding class (last successful update ≥7
# days old AND ≥20 commits behind; thresholds live beside derive_findings in
# deploy_health.py, the single producer of finding keys), or a missing
# systemd unit that has been alerted for >24h.
# The same check also reports tracked files edited in place in the deploy
# checkout (main_checkout_dirty, judged by the deploy scripts' own predicate):
# not drift, but the state in which the next deploy refuses. Its own wording,
# no update.sh advice (update.sh refuses a dirty tree), never critical.
# Slow-moving by nature → hourly cadence (the WAL-truncate block).
_DEPLOY_MISSING_UNIT_CRITICAL_S = 24 * 3600
_DEPLOY_ALERT_COOLDOWN_S = 6 * 3600  # same-state re-alerts at most every 6h
# The exact note written when a row is superseded by a state change. The >24h
# missing-unit escalation anchors on the OLDEST row still carrying this note
# (or unresolved) so escalating cannot reset its own clock; recovery rewrites
# the note so retired anchors can never resurrect a future alert.
_DEPLOY_SUPERSEDED_NOTE = "superseded by a new deploy-staleness alert state"


def _finding_like(finding_class: str) -> str:
    """A LIKE pattern matching an alert row by a finding class in its
    structured `[findings: ...]` suffix, never by the prose before it, which
    carries free text (edited file names, a probe's error) that can contain the
    class name; `_` is a LIKE wildcard, so `missing-units` would match too."""
    return f"%[findings: %{finding_class}%"


_last_deploy_alert_at: float = 0.0
_last_deploy_alert_key: str = ""
# The deploy checkout's status on the previous tick (deploy_health's
# main_checkout["status"]). An unreadable status raises its finding only on the
# SECOND consecutive tick, so one slow git call never alerts.
_last_main_checkout_status: str = ""
# The main_checkout dict from the last tick whose reading the check acted on.
# A tick whose own reading cannot be acted on (the first unreadable one, or one
# during a deploy) uses this instead: the checkout component keeps its previous
# state while every other finding class is reconciled as usual. Acting on the
# reading itself would resolve a standing dirty alert as if the tree had been
# restored; holding the whole check would also hold missing-unit and staleness
# findings that were read conclusively on the same tick. None until this
# process's first actionable tick, which after a restart (several a day) is
# usually the first check. Then the store decides: with no unresolved dirty
# alert, the checkout contributes nothing; with one standing, the dirty class
# is carried with its count and names unknown, so a drift-only alert never
# supersedes it. Either way every other finding class is reconciled on the
# same tick.
_last_actionable_main_checkout: dict | None = None
# Likewise for the `live` classes (deploy_health's live["state"]): a deploy in
# progress, or the FIRST unreadable tick, carries the last actionable tick's
# live findings rather than resolving or raising them.
_last_live_state: str = ""
_last_actionable_live_findings: list[str] | None = None
# Whether the previous tick's live reading was unknown (off `live`, the engine
# did not answer). A second consecutive one is not carried again: it raises
# live_unreadable while a live alert stands in the store, else nothing, so an
# install that never uses `live` never alerts on a slow engine.
_last_live_unknown: bool = False
# On `live` the tier-2 and Guardian comparisons run against the base `live` was
# built on. A tick with no base (unreadable, mid-deploy, ambiguous bases) runs
# neither, so their findings are carried from the last tick that had one, never
# resolved by a comparison that did not run.
_BASE_DEPENDENT_CLASSES = frozenset(
    {"tier2_pending", "host_guardian_drift", "host_guardian_unknown_commit"}
)
_last_actionable_base_findings: list[str] | None = None


async def _check_deploy_staleness(db) -> None:
    """Alert when merged changes have not been DEPLOYED here (see block comment).

    Best-effort — the whole body is guarded and never raises into the tick."""
    global _last_deploy_alert_at, _last_deploy_alert_key
    global _last_main_checkout_status, _last_actionable_main_checkout
    global _last_live_state, _last_actionable_live_findings, _last_live_unknown
    global _last_actionable_base_findings
    if db is None:
        return
    try:
        # Submodule import (the package __init__ shadows the submodule name
        # with the function of the same name) — resolved per call, so tests
        # can monkeypatch the module attribute.
        from genesis.observability.snapshots.deploy_health import (
            deploy_health,
            live_unknown,
            main_checkout_findings,
        )

        snap = await deploy_health(db)
        if snap.get("status") == "error":
            return
        findings = snap.get("findings") or []
        checkout = snap.get("main_checkout") or {}
        checkout_status = checkout.get("status") or ""
        previous_checkout_status = _last_main_checkout_status
        _last_main_checkout_status = checkout_status
        # A deploy in progress (its own merge reads as dirty) or the FIRST
        # unreadable tick: this tick's checkout reading is not acted on. Its
        # checkout findings are replaced by the last actionable reading's, so a
        # standing dirty alert is neither resolved as if the tree had been
        # restored nor superseded, while every other finding class on the tick
        # is reconciled as usual. A second consecutive unreadable tick IS acted
        # on: it raises main_checkout_unreadable, which supersedes the dirty
        # row. One tick is an hour.
        carried = False
        if checkout_status == "deploying" or (
            checkout_status == "unknown" and previous_checkout_status != "unknown"
        ):
            if _last_actionable_main_checkout is not None:
                checkout = _last_actionable_main_checkout
                carried = True
            elif await observations.has_unresolved_matching(
                db,
                source="deploy_staleness_monitor",
                content_like=_finding_like("main_checkout_dirty"),
            ):
                # A dirty alert stands and nothing in memory says its count or
                # names: carry the class alone, so the alert is kept (or
                # superseded, never resolved) while the rest is reconciled.
                checkout = {"status": "dirty", "count": None, "paths": []}
                carried = True
            elif await observations.has_unresolved_matching(
                db,
                source="deploy_staleness_monitor",
                content_like=_finding_like("main_checkout_unreadable"),
            ):
                # Likewise for a standing unreadable alert: nothing was read on
                # this tick, so it stands rather than being resolved here and
                # re-raised by the next unreadable tick.
                checkout = {
                    "status": "unknown",
                    "count": 0,
                    "paths": [],
                    "reason": "carried from the standing alert",
                }
                carried = True
            else:
                checkout = {}
            findings = [
                f for f in findings if f.split(":", 1)[0] not in _DEPLOY_CHECKOUT_CLASSES
            ] + main_checkout_findings(checkout)
        else:
            _last_actionable_main_checkout = checkout
        live = snap.get("live") or {}
        live_state = live.get("state") or ""
        previous_live_state = _last_live_state
        _last_live_state = live_state
        unknown = live_unknown(live)
        previous_unknown = _last_live_unknown
        _last_live_unknown = unknown
        # Not acted on: a deploy in progress, the FIRST unreadable tick, or the
        # FIRST reading that says nothing either way (off `live`, the engine did
        # not answer). The last actionable live findings are carried.
        if unknown and previous_unknown:
            # A second unknown tick in a row: escalate from the store, not from
            # memory (a restart clears memory several times a day). With a live
            # alert standing it becomes live_unreadable; with none, nothing.
            standing = False
            for cls in sorted(_DEPLOY_LIVE_CLASSES):
                if await observations.has_unresolved_matching(
                    db, source="deploy_staleness_monitor", content_like=_finding_like(cls)
                ):
                    standing = True
                    break
            if not standing:
                logger.info("deploy staleness: live reading unknown twice, no live alert stands")
            findings = [f for f in findings if f.split(":", 1)[0] not in _DEPLOY_LIVE_CLASSES] + (
                ["live_unreadable"] if standing else []
            )
        elif (
            live_state == "deploying"
            or (live_state == "unreadable" and previous_live_state != "unreadable")
            or unknown
        ):
            carried_live = _last_actionable_live_findings
            if carried_live is None:
                # Nothing in memory (the process restarted): carry the class of
                # every standing live alert, as the checkout path does, so it is
                # kept (or superseded), never resolved by a tick that read nothing.
                carried_live = []
                for cls in sorted(_DEPLOY_LIVE_CLASSES):
                    if await observations.has_unresolved_matching(
                        db, source="deploy_staleness_monitor", content_like=_finding_like(cls)
                    ):
                        carried_live.append(cls if cls == "live_unreadable" else f"{cls}:?")
            findings = [
                f for f in findings if f.split(":", 1)[0] not in _DEPLOY_LIVE_CLASSES
            ] + list(carried_live)
        else:
            _last_actionable_live_findings = [
                f for f in findings if f.split(":", 1)[0] in _DEPLOY_LIVE_CLASSES
            ]
        on_live = live_state == "live" or bool(live.get("on_live_branch"))
        if on_live and not live.get("base"):
            carried_base = _last_actionable_base_findings
            if carried_base is None:
                # A restart cleared memory: carry the class of each standing alert.
                carried_base = []
                for cls in sorted(_BASE_DEPENDENT_CLASSES):
                    if await observations.has_unresolved_matching(
                        db, source="deploy_staleness_monitor", content_like=_finding_like(cls)
                    ):
                        carried_base.append(f"{cls}:?" if cls == "tier2_pending" else cls)
            findings = [
                f for f in findings if f.split(":", 1)[0] not in _BASE_DEPENDENT_CLASSES
            ] + list(carried_base)
        else:
            _last_actionable_base_findings = [
                f for f in findings if f.split(":", 1)[0] in _BASE_DEPENDENT_CLASSES
            ]
        # Older repair report dirs not read (dismissed ones included) are named
        # beside another finding, never an alert of their own.
        if {f.split(":", 1)[0] for f in findings} == {"live_repair_unread_older"}:
            findings = []
        if not findings:
            await _resolve_deploy_staleness(db)
            return

        # Alert identity keys on the finding CLASSES, not the raw keys —
        # per-run count drift (behind_upstream:52 -> :53) must not defeat
        # dedup or churn out a new observation every hour.
        classes = sorted({f.split(":", 1)[0] for f in findings})

        update = snap.get("last_update") or {}
        git_facts = snap.get("git") or {}
        age_days = update.get("age_days")
        behind = git_facts.get("commits_behind_upstream")
        # The sustained condition is a finding CLASS (derive_findings owns the
        # ≥7d AND ≥20-commits formula) — deriving it from raw facts here would
        # re-open the gap where the facts say "critical" but no finding
        # survived the gate, so nothing alerted at all.
        critical = "stale_update" in classes
        if "missing_units" not in classes:
            # Partial recovery: the missing-units class cleared while OTHER
            # drift persists. Retire any superseded missing-units anchors NOW
            # (full recovery does this in _resolve_deploy_staleness) — else a
            # new missing unit months later would inherit this incident's
            # clock via MIN(created_at) and page instantly instead of after
            # 24h. Cheap no-op when nothing matches.
            await observations.rewrite_resolution_notes(
                db,
                source="deploy_staleness_monitor",
                from_notes=_DEPLOY_SUPERSEDED_NOTE,
                to_notes="deploy staleness cleared",
                content_like=_finding_like("missing_units"),
            )
        if not critical and "missing_units" in classes:
            # Escalate a missing unit that has been alerted for >24h. Anchor =
            # oldest prior alert naming missing units that is either still
            # unresolved or was superseded by a state change (NOT one resolved
            # by genuine recovery) — restart-safe, and immune to the
            # escalated row resetting the clock.
            anchor_created_at = await observations.oldest_created_at(
                db,
                source="deploy_staleness_monitor",
                content_like=_finding_like("missing_units"),
                resolution_notes=_DEPLOY_SUPERSEDED_NOTE,
            )
            if anchor_created_at:
                try:
                    first = datetime.fromisoformat(anchor_created_at)
                    if first.tzinfo is None:
                        first = first.replace(tzinfo=UTC)
                    age_s = (datetime.now(UTC) - first).total_seconds()
                    critical = age_s >= _DEPLOY_MISSING_UNIT_CRITICAL_S
                except ValueError:
                    pass

        # Being behind upstream (or holding live-move repair reports older than
        # the newest read) and nothing else is routine: medium, so the morning
        # report does not raise it as a blocker every day. Any other drift class
        # beside it keeps the row at high.
        if critical:
            priority = "critical"
        elif set(classes) <= _DEPLOY_INFORMATIONAL_CLASSES:
            priority = "medium"
        else:
            priority = "high"
        alert_key = ",".join(classes) + ":" + priority
        if set(classes) & _DEPLOY_REPAIR_CLASSES:
            # The repair paragraph names reports specific to this snapshot: a
            # new report is another alert, never the standing one left naming
            # only the old.
            alert_key += ":" + _deploy_repair_identity(snap.get("live_repairs") or {})
        now = time.monotonic()
        if (
            now - _last_deploy_alert_at < _DEPLOY_ALERT_COOLDOWN_S
            and alert_key == _last_deploy_alert_key
        ):
            return

        content_hash = hashlib.sha256(f"deploy_staleness:{alert_key}".encode()).hexdigest()
        # Keep exactly ONE active alert = the current state (same rationale as
        # the embedding-backlog band supersede above).
        await observations.supersede_except_hash(
            db,
            source="deploy_staleness_monitor",
            type="infrastructure_alert",
            keep_content_hash=content_hash,
            resolved_at=datetime.now(UTC).isoformat(),
            resolution_notes=_DEPLOY_SUPERSEDED_NOTE,
        )

        paragraphs: list[str] = []
        # The drift paragraph (and its update.sh recovery sentence) only when a
        # drift class is present: update.sh REFUSES a dirty deploy checkout, so
        # telling someone to run it for a dirty-only state is wrong advice.
        if (
            set(classes)
            - _DEPLOY_CHECKOUT_CLASSES
            - _DEPLOY_LIVE_CLASSES
            - _DEPLOY_REPAIR_CLASSES
            - _DEPLOY_RECORD_CLASSES
        ):
            paragraphs.append(_deploy_drift_paragraph(snap, age_days, behind, git_facts))
        if set(classes) & _DEPLOY_RECORD_CLASSES:
            paragraphs.append(_deploy_record_paragraph(snap.get("history_spool") or {}))
        if set(classes) & _DEPLOY_LIVE_CLASSES:
            paragraphs.append(_deploy_live_paragraph(snap, findings))
        if set(classes) & _DEPLOY_REPAIR_CLASSES:
            paragraphs.append(_deploy_repair_paragraph(snap.get("live_repairs") or {}))
        if "main_checkout_dirty" in classes:
            paragraph = _deploy_checkout_dirty_paragraph(checkout)
            if carried and checkout.get("count") is not None:
                paragraph += (
                    " (As of the previous check: this check could not read the deploy checkout.)"
                )
            paragraphs.append(paragraph)
        if "main_checkout_unreadable" in classes:
            paragraphs.append(
                "The deploy checkout's tracked-file status could not be read on two "
                f"consecutive checks ({checkout.get('reason') or 'no reason given'}), so "
                "whether the next deploy would refuse is unknown."
            )
        created = await observations.create(
            db,
            id=str(uuid.uuid4()),
            source="deploy_staleness_monitor",
            type="infrastructure_alert",
            # Text a database column can always hold: one field that is not
            # valid Unicode (a lone surrogate) is escaped, never the whole alert lost.
            content=(" ".join(paragraphs) + f" [findings: {', '.join(findings)}]")
            .encode("utf-8", "backslashreplace")
            .decode("utf-8"),
            priority=priority,
            created_at=datetime.now(UTC).isoformat(),
            content_hash=content_hash,
            skip_if_duplicate=True,
        )
        if created is None:
            return  # An unresolved alert for this exact state already exists.
        _last_deploy_alert_at = now
        _last_deploy_alert_key = alert_key
        logger.warning("Deploy staleness alert (%s): %s", priority, ", ".join(findings))
    except Exception:
        logger.debug("Failed deploy staleness check", exc_info=True)


#: Finding classes about the deploy checkout's own tree, not about merged code
#: that has not been deployed. They get their own wording and never page:
#: the critical branch keys only on stale_update and missing_units.
_DEPLOY_CHECKOUT_CLASSES = frozenset({"main_checkout_dirty", "main_checkout_unreadable"})
#: Finding classes about `live`, the integration branch scripts/deploy_candidates
#: rebuilds from the deploy manifest (deploy_health.live_findings). Their own
#: wording, no update.sh drift paragraph, and they never page.
_DEPLOY_LIVE_CLASSES = frozenset(
    {
        "live_unbound",
        "live_unreadable",
        "live_off_branch",
        "live_unbuilt",
        "live_unlisted",
        "live_candidate_tier2",
    }
)

#: Finding classes from the live-move repair's reports
#: (deploy_health.live_repair_findings): their own wording, and they never page.
_DEPLOY_REPAIR_CLASSES = frozenset(
    {
        "live_repair_saved",
        "live_repair_unread_older",
        "live_repair_unresolved",
        "live_repair_refused",
        "live_repair_hooks_pending",
        "live_repair_hooks_saved",
        "live_repair_kit",
    }
)
#: What each live_repair_kit finding means (deploy_health._KIT_FINDINGS).
_DEPLOY_KIT_STATES = {
    "missing": "is not installed (no `current` link, or a dangling one), so genesis-server "
    "starts without its boot repair",
    "partial": "is missing files its KIT.json lists, so the boot repair may not run",
    "corrupt": "holds a file that differs from what was installed (or no valid KIT.json), "
    "so the boot repair may fail or run code nobody installed",
    "foreign": "is not the installer's (its `current` is not a link into live-repair.d), "
    "yet the boot repair runs whatever it holds",
    "stale": "is not the deploy checkout's HEAD (a pull no install followed, or a rollback "
    "past it), so the boot repair runs other code than the checkout's",
}
#: update.sh history rows waiting in, or set aside from, the spool beside the
#: database (genesis.db.update_history_spool): their own wording, never page.
_DEPLOY_RECORD_CLASSES = frozenset(
    {
        "update_history_spooled",
        "update_history_spool_stuck",
        "update_history_spool_bad",
        "update_history_spool_unreadable",
    }
)


def _deploy_record_paragraph(spool: dict) -> str:
    parts = []
    if spool.get("waiting"):
        parts.append(
            f"{spool['waiting']} update.sh history row(s) are waiting in the spool beside "
            "the database (the database was busy when the update finished, or the "
            "update is recording right now); genesis-server writes them on its next "
            "awareness tick, and until then the last update shown here may be older "
            "than the real one."
        )
    if spool.get("stuck"):
        parts.append(
            f"{spool['stuck']} of them have waited more than 6 hours, so no drain has been "
            "able to write them (an unreadable file, or no spool-aware code running); "
            "check data/update_history_spool and the server log."
        )
    if spool.get("bad"):
        parts.append(
            f"{spool['bad']} update.sh history spool file(s) could not be written and were "
            "set aside as .bad in data/update_history_spool; those updates are missing "
            "from the history."
        )
    if spool.get("unreadable"):
        parts.append(
            "The update.sh history spool in data/update_history_spool could not be read, "
            "so whether update rows are waiting there is unknown (see the server log); "
            "a row waiting in it is written only once it can be read."
        )
    return " ".join(parts)


#: Classes that alone are routine (a medium observation, not a blocker).
_DEPLOY_INFORMATIONAL_CLASSES = frozenset(
    # A spooled history row is normally written within one tick; one still
    # waiting is routine. A set-aside (bad) one is a lost record: not here.
    {"behind_upstream", "live_repair_unread_older", "update_history_spooled"}
)


def _deploy_repair_identity(repairs: dict) -> str:
    """What the repair paragraph names, hashed: per report its ts, saved count,
    dismissal and unresolved flag, then the refused and unread counts. A new
    report inside the cooldown is another alert, never the standing one."""
    named = {
        "reports": [
            [r.get("ts"), r.get("saved"), r.get("dismissed"), r.get("unresolved"),
             r.get("restore_refused")]
            for r in repairs.get("reports") or []
            if isinstance(r, dict)
        ],
        "refused": repairs.get("refused"),
        "unread_older": repairs.get("unread_older"),
    }
    for key in ("hooks_pending", "hooks_saved"):  # only when set: a deploy must not
        if repairs.get(key):  # re-raise every standing alert
            named[key] = repairs[key]
    if repairs.get("kit") in _DEPLOY_KIT_STATES:  # the kit finding, as above
        named["kit"] = repairs["kit"]
    return hashlib.sha256(json.dumps(named, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _deploy_restore_refused(r: dict) -> str:
    """The sentence for a report whose last restore refused parts (#3492 B2b)."""
    n = r.get("restore_refused")
    if type(n) is not int or n <= 0:
        return ""
    return (
        f" Its last restore refused {n} part(s): its output names each, and where any newer "
        "content it found was kept; a part it can never write (a socket, a file too large to "
        f"hash, one with no record) goes back by hand from {r['backup_dir']}/tree, then "
        f"--dismiss {r['ts']}."
    )


def _deploy_repair_paragraph(repairs: dict) -> str:
    # Each ts is the writer's dir-name format (load_report's report_ts:
    # digits, T, Z and -), so it needs no quoting in a command.
    parts: list[str] = []
    shown = [
        r
        for r in repairs.get("reports") or []
        if isinstance(r, dict) and not r.get("dismissed") and r.get("saved")
    ]
    if shown:
        each = [
            f"Repair {r['ts']}: {r['saved']} path(s) the update did not write were recorded "
            f"(their files, index entries or flags are in {r['backup_dir']}). To put them back: "
            f"scripts/deploy_candidates repair-move --restore {r['ts']} (once both the installed "
            "repair kit and scripts/deploy_candidates include --restore; an exit 2 saying "
            "restoring is not available yet means the installed kit is older than that); to "
            f"keep the checkout as it is: scripts/deploy_candidates repair-move --dismiss {r['ts']}."
            + _deploy_restore_refused(r)
            for r in shown
        ]
        parts.append(
            "A repair of a half-written `live` checkout, moving it back to its rollback "
            "tag, saved what it found there that was not the update's (someone's edits). "
            + " ".join(each)
            + " Restoring puts the saved files back as uncommitted edits: tracked ones make "
            "deploy_code_only.sh and update.sh refuse to deploy until they are committed "
            "(on a branch, as a PR), moved out, or removed; untracked ones block "
            "deploy_code_only.sh only under src/, config/ or pyproject.toml. A report "
            "nobody restored or dismissed is never pruned; a restored or dismissed one, "
            "and other backups, are pruned 90 days after the last write to their folder."
        )
    refused = repairs.get("refused") or 0
    if refused:
        parts.append(
            f"{refused} live-move repair report(s) under ~/.genesis/deploy-backups/ could "
            "not be read; they are named in the server log, and each is kept with its "
            "saved files until `scripts/deploy_candidates repair-move --dismiss <ts>` "
            "dismisses it (once the installed repair kit includes it; an older kit "
            "refuses an unreadable report)."
        )
    unread = repairs.get("unread_older") or 0
    if unread:
        parts.append(
            f"{unread} older live-move repair report dir(s) not read, dismissed ones included "
            "(only the newest are read); one nobody restored or dismissed is kept with "
            "its backups, the others are pruned 90 days after their last write."
        )
    hooks = repairs.get("hooks_pending") or 0
    if hooks:
        parts.append(
            f"{hooks} live-move repair(s) finished a killed rollback but could not put the "
            "git hooks back yet (readiness refuses every rebuild until it does); every later "
            "run of scripts/deploy_candidates repair-move retries."
        )
    replaced = [
        r
        for r in repairs.get("reports") or []
        if isinstance(r, dict) and r.get("hooks_saved") and not r.get("dismissed")
    ]
    if replaced:
        parts.append(
            "A live-move repair reinstalled the git hooks of the code that ran before the "
            "update and moved the installed ones that differed aside (a hand-edited hook's "
            "only copy may be among them): "
            + " ".join(
                f"repair {r['ts']}: {r['backup_dir']}/hooks-before; once you have what you "
                f"want from it, scripts/deploy_candidates repair-move --dismiss {r['ts']}."
                for r in replaced
            )
            + " The report is kept until it is dismissed."
        )
    if repairs.get("unresolved"):
        parts.append(
            "The last live-move repair did not finish (it was killed partway, or its "
            "REPAIR.json under ~/.genesis/deploy-backups/ names the reason); "
            "scripts/deploy_candidates repair-move runs it again."
        )
    kit = repairs.get("kit")
    if kit in _DEPLOY_KIT_STATES:
        parts.append(
            "The live-move repair kit under ~/.genesis/lib/live-repair/ (what heals a "
            f"half-written `live` checkout at boot, and what repair-move runs) {_DEPLOY_KIT_STATES[kit]}."
            " To reinstall it from the deploy checkout's HEAD: python3 -I -S "
            "<repo>/scripts/lib/live_repair_kit.py install <repo> <home> (<repo> the deploy "
            "checkout, <home> the HOME holding ~/.genesis); bootstrap.sh and "
            "deploy_code_only.sh run the same install."
        )
    return " ".join(parts)


def _deploy_drift_paragraph(snap: dict, age_days, behind, git_facts: dict) -> str:
    missing_units = snap.get("missing_units") or []
    tier2 = snap.get("tier2_pending") or []
    host = snap.get("host_gateway") or {}
    detail: list[str] = []
    if age_days is not None:
        detail.append(f"last successful update.sh: {age_days} days ago")
    if behind is not None:
        fetch_age = git_facts.get("fetch_age_hours")
        detail.append(
            f"{behind} commits behind upstream"
            + (f" (as of last fetch, {fetch_age}h ago)" if fetch_age is not None else "")
        )
    if missing_units:
        detail.append("missing systemd units: " + ", ".join(missing_units))
    if tier2:
        detail.append(f"{len(tier2)} update.sh-only file(s) changed since the last update")
    if host.get("status") in ("drift", "unknown_commit"):
        detail.append(
            f"host guardian: {host.get('status')} (deployed_commit={host.get('deployed_commit')})"
        )
    return (
        "Merged changes are NOT fully deployed on this install — "
        + "; ".join(detail)
        + ". Bare git merges deploy code but skip tier-2 activation "
        "(systemd units, guardian host redeploy, CC/Node pins). "
        + (
            "Recovery: run scripts/update.sh from ~/genesis (on `live` it rebuilds "
            "`live` from the deploy manifest first)."
            if (git_facts.get("live") == "live")
            else "Recovery: run scripts/update.sh from ~/genesis."
        )
    )


def _deploy_live_paragraph(snap: dict, findings: list[str]) -> str:
    live = snap.get("live") or {}
    parts: list[str] = []
    for f in findings:
        cls, _, value = f.partition(":")
        if cls == "live_unreadable":
            parts.append(
                "Whether this install runs the `live` integration branch as its deploy "
                "manifest says could not be read on two consecutive checks "
                f"({live.get('reason') or 'no reason given'}): scripts/deploy_candidates "
                "status shows what the engine reads."
            )
        elif cls == "live_unbound":
            parts.append(
                "HEAD is the branch `live`, but no deploy manifest of this repository "
                "binds it (the manifest is missing or names another repository). The "
                "deploy scripts refuse this checkout, restart included, until the "
                "manifest is restored or the checkout leaves `live` "
                "(scripts/deploy_candidates status shows what it holds)."
            )
        elif cls == "live_unbuilt":
            parts.append(
                "The deploy manifest lists "
                + ("candidates" if value == "?" else f"{value} candidate(s)")
                + " that `live` does not hold: added since the last rebuild, or left out "
                "of it (a conflict, a hook without approval, a failed check). "
                "scripts/deploy_candidates status names each one and why; a rebuild "
                "brings in the ones it can."
            )
        elif cls == "live_unlisted":
            parts.append(
                "`live` holds "
                + ("candidates" if value == "?" else f"{value} candidate(s)")
                + " that no deploy manifest of this repository lists (dropped without a "
                "rebuild, or the manifest is missing), so their code is checked out with "
                "nothing tracking it. scripts/deploy_candidates status names them; the "
                "next rebuild removes them from `live`."
            )
        elif cls == "live_off_branch":
            parts.append(
                "The deploy manifest lists "
                + (
                    "candidates (their count was not read on this check)"
                    if value == "?"
                    else f"{value} candidate(s)"
                )
                + ", but the checkout is not "
                "on `live`, so its files do not have them. To run them: scripts/deploy_candidates "
                "rebuild (it rebuilds `live` from the manifest and moves the checkout onto "
                "it; a bare git switch would run whatever `live` held before), then "
                "scripts/deploy_code_only.sh restart. To stop listing one: "
                "scripts/deploy_candidates drop <branch>. A candidate whose PR has "
                "merged stays listed until the next rebuild retires it, or until that "
                "drop; scripts/deploy_candidates status shows which."
            )
        elif cls == "live_candidate_tier2":
            parts.append(
                "`live` carries "
                + ("update.sh-only files" if value == "?" else f"{value} update.sh-only file(s)")
                + " from its candidates, over "
                "the base it was built on; they are active only if scripts/update.sh ran "
                "after the last rebuild."
            )
    return " ".join(parts)


def _deploy_checkout_dirty_paragraph(checkout: dict) -> str:
    count = checkout.get("count")
    names = ", ".join(checkout.get("paths") or [])
    omitted = checkout.get("paths_omitted") or 0
    if omitted:
        names += f", and {omitted} more"
    if count is None:
        # Carried from a standing alert after a restart: the class is known,
        # its count and names are not.
        lead = (
            "Tracked files edited in place in the deploy checkout, as an earlier "
            "alert recorded (this process has not yet read the checkout; the "
            "deploy-health snapshot's main_checkout field has the live list)."
        )
    else:
        lead = (
            f"{count} tracked file(s) edited in place in the deploy checkout "
            f"(as first detected: {names}; the deploy-health snapshot's main_checkout "
            "field has the live list)."
        )
    return (
        lead + " Deploys refuse until each is restored or brought "
        "in through a pull request. In-place writers include hand edits, coding "
        "clients without the repo's edit hooks, and runtime writers such as the "
        "learning pipeline's steering rules and the dashboard's config and file "
        "editors."
    )


async def _resolve_deploy_staleness(db) -> None:
    """Resolve outstanding deploy-staleness alerts once no findings remain.

    Also rewrites the superseded-row note so retired rows stop serving as
    >24h escalation anchors — without this, a missing unit months from now
    would inherit an ancient anchor and page instantly."""
    global _last_deploy_alert_at, _last_deploy_alert_key
    if db is None:
        return
    try:
        resolved = await observations.resolve_by_source_and_type(
            db,
            source="deploy_staleness_monitor",
            type="infrastructure_alert",
            resolved_at=datetime.now(UTC).isoformat(),
            resolution_notes="auto-resolved: deploy staleness cleared",
        )
        await observations.rewrite_resolution_notes(
            db,
            source="deploy_staleness_monitor",
            from_notes=_DEPLOY_SUPERSEDED_NOTE,
            to_notes="deploy staleness cleared",
        )
        if resolved:
            _last_deploy_alert_at = 0.0
            _last_deploy_alert_key = ""
            logger.info(
                "Auto-resolved %d deploy-staleness alert observation(s) on recovery",
                resolved,
            )
    except Exception:
        logger.debug("Failed to resolve deploy staleness alerts", exc_info=True)


# ── Follow-up hygiene watchdog ────────────────────────────────────────────────
# Flags hot-lane follow_ups that fell into an invisible/stuck state (the failure
# class behind the July-2026 graph-bake-off loss): status='scheduled' with no
# linked_task_id (invisible to every surface — the follow_up_update H2 gate now
# prevents new ones; this catches pre-gate/programmatic strays), and scheduled_task
# rows the dispatcher never actuated. Read-and-alert only — one deduped,
# self-resolving infrastructure_alert (→ morning report). Slow-moving → hourly.
_FU_WATCHDOG_SOURCE = "follow_up_watchdog"
_FU_WATCHDOG_COOLDOWN_S = 6 * 3600  # same-state re-alerts at most every 6h
_last_fu_watchdog_alert_at: float = 0.0
_last_fu_watchdog_alert_key: str = ""

_CTX_INJECTION_SUPERSEDED_NOTE = "superseded by current context-injection state"


async def _check_context_injection_health(db) -> None:
    """Alert when the harness has FILED a hook's stdout instead of injecting it.

    The ground-truth watcher for the silent-context-loss class: a fresh
    ``hook-*-stdout.txt`` under a session's tool-results dir IS the harness
    saying "I withheld a hook's output from the model" — independent of every
    assumption in the emitter (whose budget constant is version-volatile: it
    dropped ~3x in one CC update and tripled the filing rate overnight). This
    check never reads that constant, which is what keeps it correct when the
    constant is not. Priority defaults to critical: the ~5-minute Telegram
    path, because this class ran unnoticed for a MONTH on this install.

    Best-effort — the whole body is guarded and never raises into the tick.
    """
    if db is None:
        return
    try:
        from genesis.awareness import context_injection_watch_config as _cfg_mod
        from genesis.observability.snapshots.context_injection import (
            alert_identity,
            context_injection,
            derive_findings,
        )

        if not _cfg_mod.is_enabled():
            # Resolve on the way out: an operator who DISABLES the watcher must
            # not be left with its last critical alert standing forever on the
            # health and outreach surfaces. Same posture as the follow-up
            # watchdog, which resolves on this exact transition.
            await observations.resolve_by_source_and_type(
                db,
                source="context_injection_monitor",
                type="infrastructure_alert",
                resolved_at=datetime.now(UTC).isoformat(),
                resolution_notes="context-injection watcher disabled",
            )
            return
        cfg = _cfg_mod.load_config()
        health = await context_injection(
            lookback_hours=float(_cfg_mod.knob_int(cfg, "lookback_hours"))
        )
        findings = derive_findings(health, max_listed=_cfg_mod.knob_int(cfg, "max_listed"))
        if not findings:
            await observations.resolve_by_source_and_type(
                db,
                source="context_injection_monitor",
                type="infrastructure_alert",
                resolved_at=datetime.now(UTC).isoformat(),
                resolution_notes="no fresh hook-stdout filings; injection within budget",
            )
            return

        # The identity is owned by the module that owns the state. Assembling it
        # here meant this call site had to name every field, and it silently
        # missed one (mis-wires): a fresh mis-wire beside an unchanged filing
        # count hashed the same, so supersede_except_hash kept the OLD alert and
        # skip_if_duplicate dropped the new content — the alert looked live while
        # never reporting the condition or its remedy.
        alert_key = alert_identity(health)
        content_hash = hashlib.sha256(f"context_injection:{alert_key}".encode()).hexdigest()
        await observations.supersede_except_hash(
            db,
            source="context_injection_monitor",
            type="infrastructure_alert",
            keep_content_hash=content_hash,
            resolved_at=datetime.now(UTC).isoformat(),
            resolution_notes=_CTX_INJECTION_SUPERSEDED_NOTE,
        )
        await observations.create(
            db,
            id=str(uuid.uuid4()),
            source="context_injection_monitor",
            type="infrastructure_alert",
            content=(
                "SESSION CONTEXT IS BEING SILENTLY LOST — " + " | ".join(findings) + " "
                "Recovery: check the per-part sizes in scripts/genesis_session_context.py "
                "(each SessionStart hook entry has its own ~10,000-char harness cap, "
                "measured per docs/reference/cc-compatibility.md; re-measure with "
                "GENESIS_CTX_PROBE_BYTES after any CC update)."
            ),
            priority=_cfg_mod.alert_priority(cfg),
            created_at=datetime.now(UTC).isoformat(),
            content_hash=content_hash,
            skip_if_duplicate=True,
        )
    except Exception:
        # WARNING, not debug. This check is the only ground-truth witness for
        # the silent-context-loss class, and a crash here is indistinguishable
        # from "nothing to report" on every surface the operator can see. At
        # debug level the watcher can stop running indefinitely with no trace —
        # the failure mode it exists to catch, applied to itself.
        logger.warning("Failed context-injection health check", exc_info=True)


def _created_before(row: dict, cutoff: datetime) -> bool:
    """True if the row's created_at is older than cutoff (grace boundary).

    Un-parseable/missing created_at → treat as old (flag it) rather than hide it.
    """
    raw = row.get("created_at")
    if not raw:
        return True
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt <= cutoff
    except (ValueError, TypeError):
        return True


async def _check_follow_up_watchdog(db) -> None:
    """Alert when hot-lane follow-ups are stuck invisible/undispatched.

    Best-effort — the whole body is guarded and never raises into the tick."""
    global _last_fu_watchdog_alert_at, _last_fu_watchdog_alert_key
    if db is None:
        return
    try:
        from genesis.awareness import follow_up_watchdog_config as cfg_mod

        if not cfg_mod.is_enabled():
            # Turning the watchdog off must not strand an already-open alert as
            # permanently unresolved (every other check reaches its _resolve_*).
            # Clear its own alerts, then stay quiet.
            await _resolve_follow_up_watchdog(db)
            return
        cfg = cfg_mod.load_config()
        grace_hours = cfg_mod.knob_int(cfg, "grace_hours")
        max_listed = cfg_mod.knob_int(cfg, "max_listed")
        base_priority = cfg_mod.alert_priority(cfg)

        from genesis.db.crud import follow_ups as fu_crud

        cutoff = datetime.now(UTC) - timedelta(hours=grace_hours)
        orphaned = [
            r for r in await fu_crud.get_orphaned_scheduled(db) if _created_before(r, cutoff)
        ]
        past_due = await fu_crud.get_past_due_scheduled(db, grace_hours=grace_hours)

        findings: list[tuple[str, dict]] = [("orphaned_scheduled", r) for r in orphaned]
        findings += [("past_due_scheduled", r) for r in past_due]
        if not findings:
            await _resolve_follow_up_watchdog(db)
            return

        classes = sorted({c for c, _ in findings})
        critical = any(r.get("priority") == "critical" for _, r in findings)
        priority = "critical" if critical else base_priority
        # Key on the FULL offender id set (ALL findings, not the display slice) as well
        # as class + priority. When the offender set changes but class + priority don't,
        # a class-only key leaves the stale alert deduped forever with its original
        # ids/count while the newly-stuck row stays hidden — defeating the watchdog (P1).
        offender_key = ",".join(sorted(r["id"] for _, r in findings))
        alert_key = ",".join(classes) + ":" + priority + "|" + offender_key
        now = time.monotonic()
        if (
            now - _last_fu_watchdog_alert_at < _FU_WATCHDOG_COOLDOWN_S
            and alert_key == _last_fu_watchdog_alert_key
        ):
            return

        content_hash = hashlib.sha256(f"follow_up_watchdog:{alert_key}".encode()).hexdigest()
        # Keep exactly ONE active alert = the current state.
        await observations.supersede_except_hash(
            db,
            source=_FU_WATCHDOG_SOURCE,
            type="infrastructure_alert",
            keep_content_hash=content_hash,
            resolved_at=datetime.now(UTC).isoformat(),
            resolution_notes="superseded by a new follow-up watchdog alert state",
        )

        listed = findings[:max_listed]
        rows = " | ".join(
            f"{r['id'][:8]} · {(r.get('content') or '')[:80]} · {cls}" for cls, r in listed
        )
        more = len(findings) - len(listed)
        content = (
            f"{len(findings)} hot-lane follow-up(s) are stuck invisible/undispatched: "
            f"{len(orphaned)} orphaned-scheduled (status='scheduled' with no linked task — "
            f"in NO surface: not actionable, not dispatched, not linked-active), "
            f"{len(past_due)} past-due scheduled (scheduled_at elapsed, dispatcher never "
            f"actuated). Fix each via follow_up_update (the 8-char id prefix now resolves): "
            f"set status='blocked' with a blocked_reason (+ a revisit_condition), or "
            f"complete/fail it. NOTE: work_state alone changes the lane/kind, NOT status — "
            f"an orphan left status='scheduled' stays invisible. [{rows}"
            + (f" | (+{more} more)]" if more else "]")
        )
        created = await observations.create(
            db,
            id=str(uuid.uuid4()),
            source=_FU_WATCHDOG_SOURCE,
            type="infrastructure_alert",
            content=content,
            priority=priority,
            created_at=datetime.now(UTC).isoformat(),
            content_hash=content_hash,
            skip_if_duplicate=True,
        )
        if created is None:
            return  # An unresolved alert for this exact state already exists.
        _last_fu_watchdog_alert_at = now
        _last_fu_watchdog_alert_key = alert_key
        logger.warning(
            "Follow-up watchdog alert (%s): %d orphaned-scheduled, %d past-due",
            priority,
            len(orphaned),
            len(past_due),
        )
    except Exception:
        logger.debug("Failed follow-up watchdog check", exc_info=True)


async def _resolve_follow_up_watchdog(db) -> None:
    """Resolve outstanding follow-up watchdog alerts once no findings remain."""
    global _last_fu_watchdog_alert_at, _last_fu_watchdog_alert_key
    if db is None:
        return
    try:
        resolved = await observations.resolve_by_source_and_type(
            db,
            source=_FU_WATCHDOG_SOURCE,
            type="infrastructure_alert",
            resolved_at=datetime.now(UTC).isoformat(),
            resolution_notes="auto-resolved: follow-up hygiene cleared",
        )
        if resolved:
            _last_fu_watchdog_alert_at = 0.0
            _last_fu_watchdog_alert_key = ""
            logger.info("Auto-resolved %d follow-up watchdog alert observation(s)", resolved)
    except Exception:
        logger.debug("Failed to resolve follow-up watchdog alerts", exc_info=True)


# nodatacow (chattr +C) drift detection: on btrfs, a CoW SQLite DB suffers WAL
# write-amplification + chronic fragmentation. The install sets +C on data/;
# this catches regressions (a restore/recreate that dropped the flag). Static
# condition → probe on the slow WAL cadence, alert at most once per day.
_NOCOW_ALERT_COOLDOWN_S = 24 * 3600
# None = "never alerted" (same monotonic-since-boot caveat as the WAL alert).
_last_nocow_alert_at: float | None = None
#: The one probe child we SIGKILLed and could not collect, if any. Holds the
#: accumulation bounded at ONE — see :func:`_nocow_flag`'s "at most one
#: survivor" clause. None means there is nothing outstanding.
_stuck_nocow_probe = None
#: When that survivor was recorded (``time.monotonic``). Only for the WARNING
#: that says how long this monitor has been disabled — nothing branches on it,
#: deliberately: a deadline that re-probed would re-open the very leak the
#: survivor represents.
_stuck_nocow_probe_since: float | None = None
_FS_IOC_GETFLAGS = 0x80086601
_FS_NOCOW_FL = 0x00800000


def _fs_type_for(path) -> str | None:
    """Filesystem type of the mount containing ``path`` (longest-prefix match
    over /proc/mounts). None if it can't be determined."""
    try:
        target = str(path)
        best, fstype = "", None
        with open("/proc/mounts") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) < 3:
                    continue
                mnt, typ = parts[1], parts[2]
                if (target == mnt or target.startswith(mnt.rstrip("/") + "/")) and len(mnt) > len(
                    best
                ):
                    best, fstype = mnt, typ
        return fstype
    except OSError:
        return None


#: Reads FS_IOC_GETFLAGS in a CHILD process and prints 1/0 for the nodatacow bit.
#: The ioctl needs a descriptor on the file, and that is the whole problem — see
#: :func:`_nocow_flag` for why this cannot run in the server's own process. The
#: constants are passed in as argv rather than re-spelled here so this string
#: cannot drift away from the module-level definitions above.
_NOCOW_PROBE_SRC = (
    "import fcntl, os, struct, sys\n"
    "path, getflags, nocow = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])\n"
    "fd = os.open(path, os.O_RDONLY)\n"
    "try:\n"
    "    raw = fcntl.ioctl(fd, getflags, struct.pack('l', 0))\n"
    "finally:\n"
    "    os.close(fd)\n"
    "print(1 if struct.unpack('l', raw)[0] & nocow else 0)\n"
)


#: Bound on the flag probe. MEASURED latency over 15 runs: median 25.9 ms, max
#: 28.9 ms. The failure mode this guards is a child wedged in uninterruptible
#: sleep on a stuck filesystem — not slowness, which does not happen here. 3s is
#: ~100x the measured worst case and stays far under the tick's
#: ``misfire_grace_time=60``, which matters because the tick awaits this inline
#: and a stall delays every check after it.
_NOCOW_PROBE_TIMEOUT_S = 3

#: Separate, much SHORTER bound on reaping a child we have already SIGKILLed.
#: Reusing the probe timeout here silently doubled the worst-case tick stall to
#: 6s (measured at a scaled constant), and bought nothing for it: a killed child
#: that has not been collected within a few hundred milliseconds is in
#: uninterruptible sleep and will not exit in three seconds either. MEASURED: a
#: killed child reaches GONE within 0.5s via asyncio's child watcher. So the only
#: outcomes are "collected almost immediately" or "not collected at all", and a
#: long bound merely delays the tick before reaching the same conclusion.
_NOCOW_REAP_TIMEOUT_S = 0.5


async def _kill_probe(proc) -> None:
    """Reap a probe child we are abandoning. Never raises, never blocks forever.

    The wait is BOUNDED, and that bound is the whole point. SIGKILL cannot
    complete while the child sits in uninterruptible sleep — which is precisely
    the failure mode :data:`_NOCOW_PROBE_TIMEOUT_S` exists to bound. An unbounded
    ``await proc.wait()`` here would therefore defeat that timeout and hang the
    awareness tick indefinitely: the probe would be bounded and its reaper would
    not.

    If the bounded wait expires the child is left UN-REAPED — not, as an earlier
    revision of this docstring claimed, "left for the OS to reap". The OS cannot
    reap a live parent's child; only a wait from this process does. MEASURED: a
    killed child whose ``wait()`` is never awaited still reaches ``GONE`` within
    0.5s, collected by asyncio's own ``PidfdChildWatcher`` independently of any
    awaiter — and in the one case this bound exists for, a genuinely
    uninterruptible child, nothing collects it at all and the pidfd registration
    stays. So: the watcher will collect it if it ever leaves uninterruptible
    sleep, and one leaked registration is strictly better than a stalled tick.
    The decision was right; the reason given for it was false.

    "ONE leaked registration" is only true because the CALLER makes it true.
    Review pointed out that this function alone bounds nothing: the check runs
    hourly, so a filesystem wedged for a week would leave ~168 un-reaped
    children and as many watcher registrations, not one. :func:`_nocow_flag`
    records the survivor in :data:`_stuck_nocow_probe` and declines to spawn
    beside it, which is where the bound actually lives. Do not read this
    docstring as a guarantee this function provides.

    ``CancelledError`` derives from ``BaseException``, so neither handler below
    catches it and it propagates by construction — correct, because this is
    called from the cancellation path and must not convert a cancellation into a
    shrug. VERIFIED rather than recalled: ``TimeoutError is asyncio.TimeoutError``
    and its MRO is (TimeoutError, OSError, Exception, BaseException, object), so
    ``except TimeoutError`` catches what ``wait_for`` raises while
    ``CancelledError`` passes through both handlers untouched.
    """
    with contextlib.suppress(ProcessLookupError):
        proc.kill()
    try:
        await asyncio.wait_for(proc.wait(), timeout=_NOCOW_REAP_TIMEOUT_S)
    except TimeoutError:
        logger.debug(
            "nodatacow probe child survived SIGKILL for %ss (uninterruptible?); "
            "leaving it un-reaped rather than blocking the tick",
            _NOCOW_REAP_TIMEOUT_S,
        )
    except Exception:
        logger.debug("nodatacow probe reap failed", exc_info=True)


async def _nocow_flag(db_path: Path) -> bool | None:
    """Is the nodatacow (+C) attribute set on *db_path*? None = could not tell.

    Runs the ioctl in a SHORT-LIVED CHILD PROCESS, and that indirection is the
    entire point of this function.

    POSIX releases EVERY record lock a process holds on a file as soon as that
    process closes ANY descriptor to it — not merely the descriptor that took
    the lock. SQLite's unix VFS defends against this for descriptors IT opened
    (``unixInodeInfo`` defers the real close) but it cannot see a descriptor
    opened by other code in the same process. This function runs inside the
    server, which holds SQLite's locks on this exact file.

    So the obvious spelling — ``open(db_path, "rb")`` for the ioctl — silently
    dropped the server's SHARED lock on the main database every time it ran.
    The next short-lived opener could then take an exclusive lock, conclude it
    was the last connection, checkpoint its partial view into the main file and
    unlink the ``-shm`` and ``-wal``. The server kept writing through the now
    detached descriptors while other processes wrote the live ones, and the
    database was malformed inside two minutes.

    MEASURED 2026-09-21, five arms with controls, on both ext4 and btrfs:
    with the in-process open the holder's main-file lock went 1 -> 0 and a
    following opener orphaned the sidecars while the holder was still writing;
    without it the identical opener left the lineage untouched. A child process
    closing its own descriptor cannot release this process's locks, and the
    same harness measured the lock surviving (1 -> 1) through this path.

    Two alternatives were measured rather than reasoned about:

    * ``O_PATH`` — REFUTED. ``FS_IOC_GETFLAGS`` on such a descriptor fails with
      ``EBADF``.
    * **A descriptor on the parent DIRECTORY** — works, and preserves the locks
      (confirmed independently on btrfs). Rejected only because it answers a
      PROXY question: the directory's flag governs files created inside it, not
      the flag on the database that is actually there. The two normally agree —
      ``restore.sh`` stages at ``${DB_FILE}.restore-stage.$$``, inside the same
      directory, so its swap inherits ``+C`` and does NOT diverge — but they can
      part company if the file is renamed in from a directory without the
      attribute, or has it cleared explicitly. Reading the file keeps the check
      answering the question its own alert text asks.

    The cost of that fidelity is one short-lived process per hourly check.

    AT MOST ONE SURVIVOR, EVER. A child wedged in uninterruptible sleep cannot
    be collected — :func:`_kill_probe` gives up on it deliberately rather than
    stall the tick. Left there, the hourly cadence would accumulate one such
    child (and one asyncio child-watcher registration) per hour for as long as
    the filesystem stayed wedged. So the survivor is recorded in
    :data:`_stuck_nocow_probe` and no new probe is spawned while it is still
    running; the check simply reports "could not tell", which is the same answer
    the spawn would have produced. The latch clears itself the first time the
    child's ``returncode`` is set — asyncio's watcher does that without an
    awaiter — so recovery needs no timer and no cleanup path.

    Returns None — never raises — for EVERY failure mode: spawn failure, a
    timeout, a non-zero exit, unparseable output. The caller's own blanket
    ``except`` would swallow an exception anyway, so raising here would only
    make the failure harder to see, not safer.
    """
    global _stuck_nocow_probe, _stuck_nocow_probe_since

    if _stuck_nocow_probe is not None:
        if _stuck_nocow_probe.returncode is None:
            # A previous probe is STILL wedged. Spawning beside it is what turns
            # one leaked child into one per hour, so decline instead — the answer
            # would be "could not tell" either way, which is what we return.
            #
            # WARNING, not debug, and that is the point. While this holds, the
            # nodatacow monitor is OFF: it reports "could not tell" every hour
            # and raises nothing. The shipped log level is INFO, so a debug line
            # here would make a disabled health check invisible — which is the
            # failure this very function's spawn-failure comment warns about.
            # It does not self-clear on a timer: a child that never leaves
            # uninterruptible sleep keeps the monitor off until the server
            # restarts, and saying so out loud is the remedy, because retrying
            # into a wedged filesystem buys nothing and re-opens the leak.
            held_for = (
                time.monotonic() - _stuck_nocow_probe_since
                if _stuck_nocow_probe_since is not None
                else float("nan")
            )
            logger.warning(
                "nodatacow check SKIPPED and will stay skipped: probe pid %s has "
                "not exited after %.0fs (uninterruptible — a wedged filesystem?). "
                "This monitor is disabled until that child exits or the server "
                "restarts.",
                getattr(_stuck_nocow_probe, "pid", "?"),
                held_for,
            )
            return None
        # It exited on its own. asyncio's child watcher sets ``returncode``
        # without anyone awaiting — MEASURED on this install (Python 3.12.3,
        # PidfdChildWatcher, returncode set ~10ms after SIGKILL with no awaiter)
        # — so this clears itself on the next check with no extra machinery and
        # no timer.
        _stuck_nocow_probe = None
        _stuck_nocow_probe_since = None

    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            _NOCOW_PROBE_SRC,
            str(db_path),
            str(_FS_IOC_GETFLAGS),
            str(_FS_NOCOW_FL),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError:
        # A broken/missing interpreter path. The contract is bool | None, and
        # the caller's blanket except would hide this entirely — log it, because
        # a permanently failing probe silently disables the monitor forever on
        # the one filesystem where its alert matters.
        logger.debug("nodatacow probe could not be spawned", exc_info=True)
        return None

    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=_NOCOW_PROBE_TIMEOUT_S)
    except TimeoutError:
        # RECORD FIRST, clear on success — never the other way round. `_kill_probe`
        # awaits, so it is a cancellation point: a tick cancelled during the reap
        # would propagate CancelledError straight past a trailing assignment,
        # leaving the child killed but UNTRACKED and the next check free to spawn
        # beside it. That is precisely the accumulation this latch exists to stop,
        # so the window must not exist. Review found this by executing it:
        # `kills=1 latch=None -> LEAKED, UNTRACKED`.
        _stuck_nocow_probe = proc
        _stuck_nocow_probe_since = time.monotonic()
        await _kill_probe(proc)
        if proc.returncode is not None:
            # collected; nothing is outstanding
            _stuck_nocow_probe = None
            _stuck_nocow_probe_since = None
        logger.debug("nodatacow probe timed out after %ss", _NOCOW_PROBE_TIMEOUT_S)
        return None
    except asyncio.CancelledError:
        # Shutdown, or the tick being cancelled. The old code was synchronous
        # and had no await point, so this window is NEW: without the kill the
        # child outlives us. Reap it, then let cancellation propagate — never
        # convert it into a verdict.
        #
        # Same record-first ordering, and here it is not a corner: this handler
        # runs BECAUSE something cancelled us, so a second cancellation arriving
        # during the reap is the ordinary case rather than the exotic one.
        _stuck_nocow_probe = proc
        _stuck_nocow_probe_since = time.monotonic()
        await _kill_probe(proc)
        if proc.returncode is not None:
            _stuck_nocow_probe = None
            _stuck_nocow_probe_since = None
        raise

    if proc.returncode != 0:
        logger.debug(
            "nodatacow probe exited %s: %s",
            proc.returncode,
            stderr.decode(errors="replace").strip()[:200],
        )
        return None
    out = stdout.decode(errors="replace").strip()
    if out in ("0", "1"):
        return out == "1"
    logger.debug("nodatacow probe returned unparseable output: %r", out[:80])
    return None


async def _check_db_nodatacow(db) -> None:
    """Create a 'high' observation (morning-report tier) when the SQLite DB
    sits on btrfs WITHOUT the nodatacow attribute. Non-btrfs filesystems are
    exempt (the flag is meaningless there). Best-effort; never raises into the
    tick, and never alerts on a probe failure.

    The flag read is delegated to :func:`_nocow_flag`, which runs it out of
    process. Do NOT inline it back here: this function runs on the server's own
    event loop, and a descriptor opened on the database from inside that process
    drops SQLite's locks on close. That is not a theoretical hazard — it was the
    root cause of repeated database corruption on a btrfs install, and this
    branch is reached ONLY on btrfs, which is exactly why one install corrupted
    and its ext4 sibling never did."""
    global _last_nocow_alert_at
    try:
        from genesis.env import genesis_db_path

        db_path = genesis_db_path()
        if not db_path.exists() or _fs_type_for(db_path) != "btrfs":
            return
        flag = await _nocow_flag(db_path)
        if flag is not False:
            # True  -> +C set, healthy.
            # None  -> could not determine; never alert on a probe failure.
            return
    except Exception:
        return  # can't determine — nothing to alert on

    if db is None:
        return
    now = time.monotonic()
    if _last_nocow_alert_at is not None and now - _last_nocow_alert_at < _NOCOW_ALERT_COOLDOWN_S:
        return
    _last_nocow_alert_at = now
    try:
        await observations.create(
            db,
            id=str(uuid.uuid4()),
            source="nodatacow_monitor",
            type="infrastructure_alert",
            content=(
                "genesis.db is on btrfs WITHOUT nodatacow (+C): CoW + SQLite WAL "
                "means write-amplification and chronic fragmentation. Restore the "
                "attribute: stop the server, `chattr +C` the data/ directory, "
                "recreate the DB files inside it (cp, not mv — the flag only "
                "applies to freshly-created files), verify with lsattr, restart."
            ),
            priority="high",
            created_at=datetime.now(UTC).isoformat(),
        )
        logger.warning("nodatacow drift alert: genesis.db is CoW on btrfs")
    except Exception:
        logger.debug("Failed to create nodatacow alert observation", exc_info=True)


# Git-repository health (F.1): the thin-pool outage zeroed .git/config,
# packed-refs, and loose objects with ZERO detection, silently disabling the
# guardian's REVERT_CODE recovery lever. A cheap per-tick structural probe (plus
# a rootfs-RO write-probe) catches that class within one tick and writes a
# verdict to the shared mount so the host guardian can enrich its own alert.
# Same monotonic-since-boot caveat as the WAL alert: None = "never alerted".
_GIT_ALERT_COOLDOWN_S = 6 * 3600  # one critical observation per 6h max
_last_git_alert_at: float | None = None


async def _check_git_health(db) -> None:
    """Probe local git integrity + rootfs writability; write a shared-mount
    verdict and, on failure, create a critical observation pointing at the
    local-git repair procedure (recovery runbook).

    Deliberately NOT gated on ``db_available`` — git health matters MOST when the
    DB is broken, and the observation write is guarded on ``db`` internally.
    Best-effort; never raises into the tick."""
    global _last_git_alert_at
    try:
        from genesis.observability import git_health

        report = await git_health.check_git_cheap()
        # Always publish the verdict (best-effort) so the guardian can read it.
        git_health.write_git_health_verdict(report)
    except Exception:
        logger.debug("git health probe failed", exc_info=True)
        return

    if report.ok:
        # Self-heal: a passing structural probe clears any open cheap-scan
        # alert so a transient failure can't sit as a stale critical and be
        # amplified later (the 2026-07-16 false "git corruption" alarm).
        # Scoped to category="git_cheap" — a structural pass says nothing
        # about content integrity, so deep (fsck) alerts must survive it.
        if db is not None:
            try:
                healed = await observations.resolve_by_source_and_type(
                    db,
                    source="git_health_monitor",
                    type="infrastructure_alert",
                    category="git_cheap",
                    resolved_at=datetime.now(UTC).isoformat(),
                    resolution_notes="auto-resolved: cheap git probe passed",
                )
                if healed:
                    logger.info("git health recovered: resolved %d cheap alert(s)", healed)
            except Exception:
                logger.debug("git health auto-resolve failed", exc_info=True)
        return
    if db is None:
        return
    now = time.monotonic()
    if _last_git_alert_at is not None and now - _last_git_alert_at < _GIT_ALERT_COOLDOWN_S:
        return
    # Set the cooldown BEFORE the write so a failed create still suppresses
    # per-tick retries (the DB may be on the same wedged fs this is detecting).
    _last_git_alert_at = now
    failures = ", ".join(report.failures)
    try:
        created = await observations.create(
            db,
            id=str(uuid.uuid4()),
            source="git_health_monitor",
            type="infrastructure_alert",
            # category tags the scan slot so recovery is slot-scoped (see the
            # report.ok branch above); skip_if_duplicate is the DB-level dedup
            # AND the only cross-process guard — two concurrent awareness
            # loops share the DB, so an in-memory cooldown can't stop the
            # second one (it double-fired 12 min apart on 2026-07-15).
            category="git_cheap",
            skip_if_duplicate=True,
            content=(
                f"Local git repository is UNHEALTHY ({failures}). This disables the "
                f"guardian's REVERT_CODE recovery lever, which needs a healthy local "
                f"git. Diagnose and repair the local git repository in ~/genesis — see "
                f"the recovery runbook (docs/reference/recovery-and-portability-workflow.md). "
                f"If 'rootfs_readonly', the container filesystem "
                f"has gone read-only (thin-pool exhaustion) — check host storage first."
            ),
            priority="critical",
            created_at=datetime.now(UTC).isoformat(),
        )
        if created:
            logger.error("git health alert: %s", failures)
        else:
            logger.debug("git health alert suppressed (duplicate unresolved): %s", failures)
    except Exception:
        logger.debug("Failed to create git health alert observation", exc_info=True)


# Daily deep git-integrity scan (F.1). `git fsck --full` catches deep-only
# corruption — a zeroed-but-present reachable blob — that the cheap per-tick
# probe cannot see. Driven from the awareness loop (NOT the learning scheduler)
# so it still runs in a router-degraded startup, the exact window a
# belt-and-suspenders integrity check matters. A monotonic >=24h guard gives a
# daily cadence that also fires once on the first tick after any restart (no
# interval-reset starvation). The tick dispatches it OUT-OF-BAND (fsck can run up
# to its 900 s timeout, twice with the re-check, and must not hold the tick lock);
# the daily slot is claimed before the run, so overlapping ticks stay
# single-flight. None = "never run this boot".
_GIT_DEEP_INTERVAL_S = 24 * 3600
_last_git_deep_run_at: float | None = None
_git_deep_task = None  # strong reference to the out-of-band run
# Set by a service stop, cleared by start: a tick that resumes after the stop
# signal must not launch a scan nothing will cancel before the DB closes.
_git_deep_stopped = False
_git_deep_stuck_warned = False


def _git_deep_stuck_s() -> int:
    """Two fsck timeouts, the re-check wait and the object lookup, plus 5 min."""
    from genesis.observability import git_health as g

    return 2 * g._DEEP_TIMEOUT_S + g._FSCK_RECHECK_DELAY_S + g._LOOKUP_TIMEOUT_S + 300


def _cancel_git_deep_task() -> None:
    """Stop an in-flight deep scan at shutdown: a scan cut off by the stop
    proves nothing and must not leave a verdict or a page behind. Also refuses
    every later dispatch until the loop starts again."""
    global _git_deep_stopped
    _git_deep_stopped = True
    if _git_deep_task is not None and not _git_deep_task.done():
        _git_deep_task.cancel()


def _dispatch_git_health_deep(db) -> None:
    """Start the daily deep scan as a background task when it is due and not
    already running, and never after a service stop; the tick never awaits it."""
    global _git_deep_task, _git_deep_stuck_warned
    if _git_deep_stopped:
        return
    if _git_deep_task is not None and not _git_deep_task.done():
        # Two fsck timeouts plus the re-check wait bound a healthy run; past that
        # the git child is stuck in uninterruptible I/O (a timeout kills any other)
        # and the daily scan has stopped.
        started = _last_git_deep_run_at
        limit = _git_deep_stuck_s()
        stalled = started is not None and time.monotonic() - started > limit
        if stalled and not _git_deep_stuck_warned:
            _git_deep_stuck_warned = True
            logger.warning("git deep fsck still running after %ds; daily scan stalled", limit)
        return
    _git_deep_stuck_warned = False
    last = _last_git_deep_run_at
    if last is not None and time.monotonic() - last < _GIT_DEEP_INTERVAL_S:
        return
    from genesis.util.tasks import tracked_task

    _git_deep_task = tracked_task(
        _check_git_health_deep(db), name="git-deep-fsck", subsystem=Subsystem.AWARENESS
    )


async def _check_git_health_deep(db) -> None:
    """Daily `git fsck --full` content-verifying scan: writes the deep verdict
    slot and, on failure, a critical observation. Best-effort; never raises except
    CancelledError, which a service stop uses to abort the scan with no verdict.

    Runs at most once per ``_GIT_DEEP_INTERVAL_S`` (and once on the first tick
    after a restart). NOT gated on ``db``: git integrity matters most when the DB
    is broken; the observation write is guarded on ``db`` internally."""
    global _last_git_deep_run_at
    now = time.monotonic()
    if _last_git_deep_run_at is not None and now - _last_git_deep_run_at < _GIT_DEEP_INTERVAL_S:
        return
    # Claim the daily slot BEFORE running so an error can't retry every tick.
    _last_git_deep_run_at = now
    try:
        from genesis.observability import git_health

        report = await git_health.check_git_deep()
        git_health.write_git_health_verdict(report)
    except Exception:
        logger.debug("git deep-health scan failed", exc_info=True)
        return

    if report.ok:
        # Self-heal: a passing content-verifying fsck clears open DEEP alerts
        # (category="git_deep" only; git_deep_transient rows are records of past
        # events and expire on their own TTL). The verdict file already self-heals per
        # slot; without this, the observations outlive recovery as stale
        # criticals and get amplified into false actions (2026-07-16 "git
        # corruption" alarm, seeded by a transient fsck race across ~112
        # worktrees). Deliberately NOT unscoped: fsck only READS the object
        # store, so a passing fsck proves nothing about cheap-probe failures
        # like rootfs_readonly — clearing those here would silence a live
        # incident for the 6h cheap cooldown (Codex P1, PR #1085). Cheap
        # alerts self-heal via the per-tick cheap probe instead.
        if db is not None:
            try:
                healed = await observations.resolve_by_source_and_type(
                    db,
                    source="git_health_monitor",
                    type="infrastructure_alert",
                    category="git_deep",
                    resolved_at=datetime.now(UTC).isoformat(),
                    resolution_notes="auto-resolved: git fsck --full passed",
                )
                if healed:
                    logger.info("git deep-health recovered: resolved %d alert(s)", healed)
            except Exception:
                logger.debug("git deep-health auto-resolve failed", exc_info=True)
            transient = report.details.get("fsck_transient")
            if transient:
                await _record_git_deep_transient(db, transient, report.checked_at)
        return
    if db is None:
        return
    failures = ", ".join(report.failures)
    # Truthful alert: surface the ACTUAL fsck stderr rather than a fixed
    # "objects missing/corrupt → REVERT_CODE disabled" narrative. Both halves of
    # that old text were false in practice: the failure may be any fsck problem
    # (not necessarily object corruption), and the deep verdict does NOT gate
    # REVERT_CODE — the guardian preflight uses a live cheap probe
    # (guardian/git_watch.py::container_git_supports_revert), never this file.
    # Collapse duplicate stderr lines and cap at 5 so a repeated error can't wall
    # off the message.
    stderr = (report.details.get("fsck_stderr") or "").strip()
    detail_lines: list[str] = []
    for line in stderr.splitlines():
        line = line.strip()
        if line and line not in detail_lines:
            detail_lines.append(line)
        if len(detail_lines) >= 5:
            break
    detail = ("\n" + "\n".join(detail_lines)) if detail_lines else ""
    recheck = report.details.get("fsck_recheck")
    if report.details.get("fsck_reproduced"):
        failures += " (reproduced on re-check)"
    elif recheck:
        failures += f" (re-check did not complete: {recheck})"
    try:
        created = await observations.create(
            db,
            id=str(uuid.uuid4()),
            source="git_health_monitor",
            type="infrastructure_alert",
            # Slot tag + an explicit STABLE content_hash → DB-level dedup keys on
            # the failure-CLASS, not the (now run-varying) stderr body. create()
            # otherwise hashes `content`; since the body embeds live fsck stderr,
            # two failures with differing stderr would NOT dedup and would pile up
            # stale criticals — the exact accumulation the self-heal guards against.
            # NO extra alert cooldown: the 24h run-interval bounds this to ~one
            # alert per process-day, and the category-scoped self-heal clears the
            # whole git_deep slot on recovery (resolve_by_source_and_type, above).
            category="git_deep",
            skip_if_duplicate=True,
            content_hash=hashlib.sha256(
                f"git_deep:{','.join(sorted(report.failures))}".encode()
            ).hexdigest(),
            content=(
                f"`git fsck --full --no-reflogs` reported problems ({failures}) "
                f"in ~/genesis.{detail}\n"
                "Investigate with `scripts/git_repair.py` — see "
                "docs/reference/recovery-and-portability-workflow.md."
            ),
            priority="critical",
            created_at=datetime.now(UTC).isoformat(),
        )
        if created:
            logger.error("git deep-health alert: %s", failures)
        else:
            logger.debug("git deep-health alert suppressed (duplicate unresolved): %s", failures)
    except Exception:
        logger.debug("Failed to create git deep-health observation", exc_info=True)


async def _record_git_deep_transient(db, transient: dict, checked_at: str) -> None:
    """One 'high' row PER transient event (a fsck failure that passed on
    re-check): shown in the morning report and dashboard, never paged (only
    critical rows reach Telegram). A clean run does not resolve it; it expires on
    the infrastructure_alert TTL, so a recurrence shows as more rows. The verdict
    leads the body because those surfaces truncate content."""
    lines = (transient.get("lines") or "").strip()
    if transient.get("recheck_lines"):
        lines += f"\nre-check reported (all present on lookup):\n{transient['recheck_lines']}"
    if transient.get("race"):
        verdict = (
            "git fsck failed twice, but every object the re-check called missing exists "
            "— a scan race with another writer"
        )
    else:
        verdict = f"git fsck failed once and PASSED on re-check {transient.get('delay_s')}s later"
    try:
        await observations.create(
            db,
            id=str(uuid.uuid4()),
            source="git_health_monitor",
            type="infrastructure_alert",
            category="git_deep_transient",
            skip_if_duplicate=True,
            content_hash=hashlib.sha256(f"git_deep_transient:{checked_at}".encode()).hexdigest(),
            content=(
                f"{verdict} — transient, no action needed unless this recurs "
                f"(rc={transient.get('rc')}).\n{lines}"
            ),
            priority="high",
            created_at=datetime.now(UTC).isoformat(),
        )
    except Exception:
        logger.debug("Failed to create git deep-transient observation", exc_info=True)


# Daily offline git-bundle publish (F.4). Publishes a *verified* `git bundle` of
# the main repo to the shared mount so the host guardian can archive it OUTSIDE
# the container's blast radius — the offline re-clone lifeline for when both the
# local git AND the network are gone. Monotonic >=24h guard (same rationale as the
# deep fsck above: fires once on the first tick after any restart; no
# IntervalTrigger reset-starvation). publish_repo_bundle is health-gated,
# verify-gated, and does its own to_thread for the blocking git work, so this
# never blocks the tick. None = "never run this boot".
_BUNDLE_PUBLISH_INTERVAL_S = 24 * 3600
_last_bundle_publish_at: float | None = None


async def _publish_repo_bundle_if_due() -> None:
    """Publish the offline repo-bundle lifeline at most once per ~24h (and once on
    the first tick after a restart). Best-effort; never raises. The health gate
    (skip when the repo is unhealthy) and verify gate live in publish_repo_bundle."""
    global _last_bundle_publish_at
    now = time.monotonic()
    if (
        _last_bundle_publish_at is not None
        and now - _last_bundle_publish_at < _BUNDLE_PUBLISH_INTERVAL_S
    ):
        return
    # Claim the slot BEFORE running so an error can't retry every tick.
    _last_bundle_publish_at = now
    try:
        from genesis.guardian.repo_bundle import publish_repo_bundle

        result = await publish_repo_bundle()
        if result and result.get("action") == "published":
            logger.info("Offline repo bundle published: %s", result.get("bundle"))
    except Exception:
        logger.debug("repo bundle publish failed", exc_info=True)


# Per-CC-slot RSS alerting. Same monotonic-since-boot caveat as WAL above: use a
# key-existence check (a missing key means "never alerted"), NEVER a default of
# 0.0 — on a host booted <cooldown ago, `now - 0.0` is small and would wrongly
# suppress the first alert for a slot.
# pid-key -> (last alert monotonic time, priority it was sent at). The priority
# rides along because the cooldown must NOT swallow an ESCALATION: a WARN
# ("high") at minute 0 used to silence the CRIT that crossed ten minutes later
# for the rest of the hour — and CRIT is the tier that actually reaches
# Telegram. With the tree denominator this is a live shape, not a theoretical
# one: a session that starts a heavy job can cross WARN->CRIT within one window.
_last_slot_alert_at: dict[str, tuple[float, str]] = {}
_SLOT_ALERT_COOLDOWN_S = 3600  # one alert per slot per hour (per severity step)


async def _check_cc_slot_memory(db, slots: list[dict] | None = None) -> None:
    """Alert when a single CC slot's RSS is abnormally high (a session leak).

    Reads /proc (no DB dependency — runs even during a DB hiccup); only the
    observation write needs `db`. WARN → priority 'high' (morning report); CRIT
    → 'critical' (rides the critical-observations job to Telegram). Best-effort;
    never raises into the tick. `slots` may be passed pre-collected (tests /
    future sharing); otherwise it enumerates."""
    try:
        from genesis.observability.cc_slots import (
            SLOT_RSS_CRIT_MB,
            SLOT_RSS_WARN_MB,
            enumerate_cc_slots,
        )

        if slots is None:
            # /proc scan is ~1s of sync syscalls — keep it off the event loop.
            slots = await asyncio.to_thread(enumerate_cc_slots)
    except Exception:
        logger.debug("cc_slot memory check: enumeration failed", exc_info=True)
        return

    now = time.monotonic()
    # Evict expired cooldown entries so the pid-keyed map stays bounded to
    # currently-cooling sessions. Keys are pids (unbounded over the loop's
    # lifetime); an entry older than the cooldown no longer suppresses anything,
    # so dropping it is behaviour-neutral and prevents slow growth on a
    # long-running server.
    for k in [k for k, v in _last_slot_alert_at.items() if now - v[0] >= _SLOT_ALERT_COOLDOWN_S]:
        del _last_slot_alert_at[k]
    for slot in slots:
        # `rss_mb` is the slot's WHOLE TREE (claude + Serena + the MCP fleet).
        # Comparing the threshold against the root process alone — which is what
        # this did before — meant the alert could not fire in the regime it
        # exists for: the root stays ~0.8 GB while the tree balloons.
        # `or`, not a .get default, on BOTH keys: a present-None survives a
        # default, and `rss` is compared outside the inner try, where a None
        # raises out of a function whose contract is "never raises into the
        # tick". Defensive — no production caller passes rows today (the one
        # call site enumerates live slots).
        rss = slot.get("rss_mb") or 0.0
        proc_rss = slot.get("proc_rss_mb") or rss
        if rss < SLOT_RSS_WARN_MB:
            continue
        # Key the cooldown by PID (unique per process), never the slot label: rows
        # are pid-keyed and two live claude procs can share a label (or have none),
        # so a label key would let one process suppress another's alert for an hour.
        # (Cognitive `claude -p` calls are excluded upstream, so every row here is a
        # real session.) The display label still prefers the slot when known.
        raw_slot = slot.get("slot")
        pid = slot.get("pid")
        key = f"pid:{pid}"
        label = f"slot cc-{raw_slot}" if raw_slot is not None else f"pid {pid}"
        priority = "critical" if rss >= SLOT_RSS_CRIT_MB else "high"
        last = _last_slot_alert_at.get(key)
        # Within the window a repeat at the SAME (or lower) severity stays
        # suppressed; an escalation high -> critical always re-alerts, since
        # critical is the tier that reaches Telegram.
        if (
            last is not None
            and (now - last[0]) < _SLOT_ALERT_COOLDOWN_S
            and not (priority == "critical" and last[1] == "high")
        ):
            continue
        if db is None:
            continue  # can't write the observation now; retry next tick
        # Consumed only once we can actually write (after the db-None guard), and
        # set before the await so a failed create still suppresses per-tick retries.
        _last_slot_alert_at[key] = (now, priority)
        try:
            await observations.create(
                db,
                id=str(uuid.uuid4()),
                source="cc_slot_monitor",
                type="infrastructure_alert",
                content=(
                    f"CC {label} (pid {pid}) is using "
                    f"{rss / 1024:.1f} GB RAM across its whole process tree "
                    f"({proc_rss / 1024:.1f} GB in the claude process itself, the rest "
                    f"in its Serena and MCP children) — warn "
                    f"{SLOT_RSS_WARN_MB // 1024} GB, crit {SLOT_RSS_CRIT_MB // 1024} GB. "
                    f"A single Claude Code session may be leaking — or may be "
                    f"running a legitimately memory-heavy job (the tree counts "
                    f"anything the session started). Check {label}'s process "
                    f"tree before restarting it."
                ),
                priority=priority,
                created_at=datetime.now(UTC).isoformat(),
            )
            logger.warning("CC slot memory alert: %s %.1f GB (%s)", label, rss / 1024, priority)
        except Exception:
            logger.debug("Failed to create cc_slot alert observation", exc_info=True)


# scope -> (severity_rank, last-alert monotonic ts). A per-SCOPE map, not a single
# slot: the collector reports whichever cgroup level BINDS, and that scope can
# oscillate between near-tied levels. Keyed on scope (not scope+severity) with the
# last severity stored, so we fire on a NEW scope or an ESCALATION (degraded→error)
# but suppress a same-or-LOWER severity within the window — no storm, no A→B→A
# oscillation flood, and no alert announcing a de-escalation (an improvement).
# scope -> (severity rank, monotonic time of the last alert, resolved since?).
_last_pid_alerts: dict[str | None, tuple[int, float, bool]] = {}
# Indirection so tests can drive the cooldown clock without patching
# time.monotonic, which the asyncio event loop itself reads.
_pid_clock = time.monotonic
_PID_BUDGET_ALERT_COOLDOWN_S = 3600  # one alert per scope per hour unless it escalates
_PID_SEVERITY_RANK = {"degraded": 1, "error": 2}
# Resolve an open alert only once utilization is clearly back down: the alert
# fires at 80% (the collector's degraded threshold), and resolving anywhere
# under 80% would close and reopen it on every tick of a load hovering at the
# line. 5 points of hysteresis.
_PID_RESOLVE_PCT = 75.0


async def _resolve_pid_budget_alert(db, pct: float | None) -> None:
    """Resolve open PID-budget alerts on a healthy tick below _PID_RESOLVE_PCT.

    Keeps a peak from an earlier tick from reading as a current condition (the
    morning report shows the live figure beside it). No in-memory guard: an
    alert written before a restart or deploy must resolve too, so the store is
    asked. A read-only probe gates the write, so a healthy tick with nothing
    open writes nothing. A resolve that closed rows marks every scope's cooldown
    as resolved: a new degradation then re-alerts after a quarter of the
    cooldown instead of the full hour, while load oscillating around the line
    still cannot alert every other tick.
    ``pct`` None (no finite sub-cap visible) is resolvable.
    """
    global _last_pid_alerts  # noqa: PLW0603
    if db is None or (pct is not None and pct >= _PID_RESOLVE_PCT):
        return
    try:
        if not await observations.has_unresolved_matching(
            db, source="pid_budget_monitor", content_like="%"
        ):
            return
        note = (
            "PID budget healthy: no sub-cap visible"
            if pct is None
            else f"PID budget back below {_PID_RESOLVE_PCT:.0f}%"
        )
        resolved = await observations.resolve_by_source_and_type(
            db,
            source="pid_budget_monitor",
            type="infrastructure_alert",
            resolved_at=datetime.now(UTC).isoformat(),
            resolution_notes=note,
        )
    except Exception:
        logger.debug("Failed to resolve pid_budget alert observation", exc_info=True)
        return
    if resolved:
        _last_pid_alerts = {s: (v[0], v[1], True) for s, v in _last_pid_alerts.items()}
        logger.info("PID budget healthy again: resolved %d alert observation(s)", resolved)


_SESSIONS_SLICE = "genesis.slice"
_SESSIONS_ALERT_PCT = 90.0
# Below this the note resolves; the gap to the alert line stops a reading that
# swings around 90% from opening and closing a row every tick.
_SESSIONS_RESOLVE_PCT = 80.0
_SESSIONS_SOURCE = "sessions_budget_monitor"
_SESSIONS_ALERT_COOLDOWN_S = 3600.0
_last_sessions_alert: float = 0.0
# The note's identity is its slice, not its text (the text carries the reading),
# so the open row can be found again to restart its expiry.
_SESSIONS_HASH = hashlib.sha256(f"{_SESSIONS_SOURCE}:{_SESSIONS_SLICE}".encode()).hexdigest()
_last_sessions_refresh: float = 0.0


def _sessions_slice_dir(proc_self_cgroup: str = "/proc/self/cgroup",
                        cgroup_root: str = "/sys/fs/cgroup") -> Path | None:
    """The Claude Code sessions' slice directory, or None.

    The slice is a sibling of the server's app.slice under the user manager, so
    it is found from the server's own cgroup path. None when that path cannot be
    read or is not under a user manager. The directory itself may not exist.
    """
    try:
        lines = Path(proc_self_cgroup).read_text().splitlines()
        # The unified (v2) entry: "0::<path>" (on a hybrid host it is not first).
        path = next(ln[3:] for ln in lines if ln.startswith("0::"))
    except (OSError, ValueError, StopIteration):
        return None
    i = path.find("/user@")
    if i < 0:
        return None
    j = path.find("/", i + 1)
    manager = path if j < 0 else path[:j]
    return Path(cgroup_root + manager) / _SESSIONS_SLICE


def _sessions_budget(proc_self_cgroup: str = "/proc/self/cgroup",
                     cgroup_root: str = "/sys/fs/cgroup") -> tuple[int, int] | None:
    """(current, max) tasks of the Claude Code sessions' slice, or None.

    None when the slice, its files or a finite cap are missing (an install
    without the slice cap).
    """
    base = _sessions_slice_dir(proc_self_cgroup, cgroup_root)
    if base is None:
        return None
    try:
        cap = (base / "pids.max").read_text().strip()
        if cap == "max":
            return None
        return int((base / "pids.current").read_text().strip()), int(cap)
    except (OSError, ValueError):
        return None


async def _sessions_holders(current: int, maximum: int) -> dict | None:
    """The PID alert's breakdown, taken of the sessions' own slice, or None.

    When the sessions fill their cap, the user slice still has room, so its
    reading is healthy and the PID alert takes no breakdown: this is the one
    place that can name who holds the sessions' tasks.
    """
    base = _sessions_slice_dir()
    if base is None:
        return None
    from genesis.observability import pid_breakdown

    budget = {"path": str(base), "scope": _SESSIONS_SLICE, "current": current, "max": maximum}
    try:
        try:
            return await asyncio.to_thread(pid_breakdown.snapshot_for, budget)
        except RuntimeError:
            # No worker thread could start: the server's own share of the
            # task budget is full, so take it inline.
            return pid_breakdown.snapshot_for(budget)
    except Exception:
        logger.warning("sessions budget breakdown could not run", exc_info=True)
        return None


async def _check_sessions_budget(db, reading: tuple[int, int] | None = None) -> None:
    """Note, without paging, when Claude Code sessions near their shared task cap.

    The sessions' slice is capped below the user's budget on purpose
    (scripts/systemd/genesis.slice.template), so the server shares the rest of
    the budget with its own background sessions, services and login shells:
    reaching that cap means a new session may fail to start, not that Genesis is
    at risk. So it is a 'high' observation at most once an hour, never a page,
    under its own source so the user slice's resolve never closes it; it
    resolves here once the reading drops below _SESSIONS_RESOLVE_PCT. While the
    reading stays at or over that line the open note's expiry is restarted, at
    most once an hour: an 'infrastructure_alert' row otherwise expires after
    three days, and a cap that never eased would then be noted a second time.
    A refresh that fails is tried again on the next tick, and so is a note
    lookup or write that fails: the hour is spent only by a lookup that found
    the open note or a write that succeeded. The note names the top task
    holders from a breakdown of the sessions' own slice, taken only on a tick
    that writes or refreshes the note.
    """
    global _last_sessions_alert, _last_sessions_refresh  # noqa: PLW0603
    if db is None:
        return
    if reading is None:
        reading = _sessions_budget()
    if reading is None:
        return
    current, maximum = reading
    if maximum <= 0:
        return
    pct = current * 100.0 / maximum
    if pct < _SESSIONS_RESOLVE_PCT:
        try:
            if await observations.has_unresolved_matching(
                db, source=_SESSIONS_SOURCE, content_like="%"
            ):
                await observations.resolve_by_source_and_type(
                    db,
                    source=_SESSIONS_SOURCE,
                    type="infrastructure_alert",
                    resolved_at=datetime.now(UTC).isoformat(),
                    resolution_notes=f"Claude Code sessions back below {_SESSIONS_RESOLVE_PCT:.0f}% of their cap",
                )
                _last_sessions_alert = 0.0
        except Exception:
            logger.debug("Failed to resolve sessions budget observation", exc_info=True)
        return
    now = _pid_clock()
    refresh_due = (
        not _last_sessions_refresh or now - _last_sessions_refresh >= _SESSIONS_ALERT_COOLDOWN_S
    )
    note_due = pct >= _SESSIONS_ALERT_PCT and (
        not _last_sessions_alert or now - _last_sessions_alert >= _SESSIONS_ALERT_COOLDOWN_S
    )
    if not (refresh_due or note_due):
        return
    holders = await _sessions_holders(current, maximum)
    content = (
        f"Claude Code sessions are at {current}/{maximum} tasks of their shared "
        f"cap ({_SESSIONS_SLICE}). A new session, or a tool inside one, may fail "
        "with 'Cannot fork' until some sessions close. The server, its "
        "services and the background sessions it launches run outside this cap."
        + (f" {holders['text']}" if holders else "")
        + (
            " Full breakdown: "
            + str(holders["file"]).encode("utf-8", "backslashreplace").decode("utf-8")
            if holders and holders.get("file")
            else ""
        )
    )
    if refresh_due:
        try:
            # The row's identity ignores the reading, so the refresh also brings
            # its text up to date: a note open for days shows today's numbers.
            await observations.refresh_open_expiry(
                db,
                source=_SESSIONS_SOURCE,
                type="infrastructure_alert",
                content_hash=_SESSIONS_HASH,
                content=content,
            )
            # Only a refresh that succeeded spends the hour; a failed one is
            # tried again on the next tick.
            _last_sessions_refresh = now
        except Exception:
            logger.warning("Failed to refresh the sessions budget observation", exc_info=True)
    if not note_due:
        return
    try:
        # One row per episode: while a note is still open, the reading is not
        # news (the tick calls this every time).
        if await observations.has_unresolved_matching(db, source=_SESSIONS_SOURCE, content_like="%"):
            _last_sessions_alert = now
            return
        await observations.create(
            db,
            id=str(uuid.uuid4()),
            source=_SESSIONS_SOURCE,
            type="infrastructure_alert",
            content=content,
            priority="high",
            created_at=datetime.now(UTC).isoformat(),
            content_hash=_SESSIONS_HASH,
        )
        # Only a found open note or a note that was written spends the hour; a
        # failed lookup or write is tried again on the next tick.
        _last_sessions_alert = now
    except Exception:
        logger.warning("sessions budget observation failed", exc_info=True)


async def _check_pid_budget(db, budget: dict | None = None) -> None:
    """Alert (explanatorily) when the BINDING cgroup PID/task budget runs low.

    The task budget maxes under many concurrent CC sessions — each `claude` spawns
    MCP subprocess trees — and precedes `Cannot fork`, while memory/cpu/disk still
    read green (the blind spot this closes). The collector walks the cgroup chain and
    reports whichever level binds (session scope / user slice / container root); this
    emits a scope-matched remedy at degraded (>=80%) -> 'high'; error (>=90%) ->
    'critical'. A later HEALTHY read below _PID_RESOLVE_PCT resolves any open alert
    (see `_resolve_pid_budget_alert`). Fork-free cgroup read; best-effort — never raises
    into the tick. `budget` may be injected (tests); otherwise it reads live.

    The user slice is judged with the Claude Code sessions' own cap in view.
    Four maintainer decisions shape this: interactive sessions yield first when
    the budget is short (2026-12-16); sessions filling their own cap is a
    dashboard note from `_check_sessions_budget`, not a critical page to raise
    the slice (2026-12-16); the user slice gets 80% of the container's budget
    (2026-12-22); and the server is only partly protected until background
    sessions move under the sessions' cap, which the docs say plainly
    (2026-12-22). Sessions filling that cap is the cap working.
    So the slice's reading is the lower of its own fill and the fill of the
    share outside the sessions' cap (`_outside_child_cap`). There is no separate
    path for that case: the adjusted level takes part in the same ranking,
    thresholds, cooldown and resolve as every other level, so another level
    that is low still wins the ranking and a squeezed server share still pages."""
    global _last_pid_alerts  # noqa: PLW0603
    # Read in the same pass as the budget, before anything awaits: the two
    # readings are compared, and a wait between them would make them describe
    # different moments.
    sessions = _sessions_budget()
    try:
        from genesis.observability.snapshots.infrastructure import (
            _collect_pid_budget,
            _outside_child_cap,
        )

        if budget is None:
            budget = _collect_pid_budget(sessions=sessions)
        else:
            budget = _outside_child_cap(budget, sessions)
    except Exception:
        logger.debug("pid budget check: read failed", exc_info=True)
        return

    status = budget.get("status")
    if status == "healthy":
        # Only a definite healthy read resolves; unavailable/unknown never does.
        await _resolve_pid_budget_alert(db, budget.get("pct"))
        return
    if status not in ("degraded", "error"):
        return  # unavailable / unknown → nothing to alert, nothing to resolve
    scope = budget.get("scope")
    # Record WHO holds the budget on every low tick, cooldown or not: the holders
    # may be gone by the next alert, and the count alone cannot name them.
    breakdown = None
    if budget.get("path"):
        from genesis.observability import pid_breakdown

        try:
            try:
                breakdown = await asyncio.to_thread(pid_breakdown.snapshot_for, budget)
            except RuntimeError:
                # No worker thread could start: the budget itself is exhausted,
                # the tick this exists for. The collector's finite work limits
                # also apply inline. (The executor queued the work before failing
                # to start a thread, so a later worker may take a second,
                # harmless snapshot file.)
                breakdown = pid_breakdown.snapshot_for(budget)
        except Exception:
            logger.warning("pid budget breakdown could not run", exc_info=True)
    now = _pid_clock()
    # Per-scope cooldown with escalation bypass: fire when the scope is new, its
    # window expired, or it ESCALATED to a higher severity; suppress a same-or-lower
    # severity within the window — that covers a repeat, an A→B→A oscillation (each
    # scope cools independently), AND a de-escalation error→degraded (never alert
    # because things improved).
    # After a resolve the scope's window shrinks to a quarter of the cooldown: a
    # fresh episode is news, but a load swinging across the line every tick must
    # still not alert every other tick (critical at >=90%).
    rank = _PID_SEVERITY_RANK[status]
    prev = _last_pid_alerts.get(scope)
    if prev is not None and rank <= prev[0]:
        window = _PID_BUDGET_ALERT_COOLDOWN_S / 4 if prev[2] else _PID_BUDGET_ALERT_COOLDOWN_S
        if (now - prev[1]) < window:
            return
    if db is None:
        return  # can't write the observation now; retry next tick (cooldown not consumed)
    pct = budget.get("pct")
    current = budget.get("current")
    maximum = budget.get("max")
    outside = budget.get("outside")
    priority = "critical" if status == "error" else "high"
    # Remedy matched to the BINDING cgroup level (the collector walks the chain and
    # names it): a service-scope raise, a user-slice raise, and a container-wide
    # limit are different levers — a generic "raise the user-.slice TasksMax" is
    # wrong (unactionable) when the server unit or the shared container root binds.
    if scope == "container-root":
        where = "Container-wide PID budget"
        remedy = (
            "This is the CONTAINER-WIDE task budget, shared with system and any other "
            "processes, so it can fill from load outside Genesis. Reduce total load or "
            "raise the container pids.max (a host/incus change)."
        )
    elif isinstance(scope, str) and scope.endswith(".service"):
        where = f"{scope} PID budget"
        remedy = (
            f"This is the {scope} unit's TasksMax sub-cap — the server core plus the "
            f"git/subprocess trees it spawns. Raise its TasksMax or reduce parallel "
            f"subprocess work."
        )
    elif isinstance(scope, str) and scope.endswith(".scope"):
        where = f"{scope} PID budget"
        remedy = (
            "This is a single session scope's TasksMax sub-cap — it bounds one session. "
            "If it recurs, raise DefaultTasksMax or reduce that session's fan-out."
        )
    else:
        # user slice (a *.slice) or unlabeled — the aggregate per-user budget.
        where = f"{scope} PID budget" if scope else "User-slice PID budget"
        remedy = (
            "This is the per-user systemd TasksMax sub-cap. Raise the user-.slice "
            "TasksMax (Genesis provisions 80% of the container PID budget by default) "
            "or reduce concurrent sessions."
        )
        if outside:
            remedy = (
                "The Claude Code sessions have their own capped share of this slice, so "
                "it is judged on the rest: the server, its services, the background "
                "sessions it launches and login shells. Reduce what runs there, or raise "
                "the user-.slice TasksMax."
            )
    # Set before the await so a failed create still cools per-tick retries for the
    # same scope+severity. Prune scopes older than the cooldown to bound the map
    # (the server's own chain is a small fixed set, but keep it tidy regardless).
    _last_pid_alerts[scope] = (rank, now, False)
    _last_pid_alerts = {
        s: v for s, v in _last_pid_alerts.items() if now - v[1] < _PID_BUDGET_ALERT_COOLDOWN_S
    }
    try:
        await observations.create(
            db,
            id=str(uuid.uuid4()),
            source="pid_budget_monitor",
            type="infrastructure_alert",
            content=(
                f"{where} at {pct:.0f}% "
                + (
                    f"of the share outside the Claude Code sessions' cap "
                    f"({outside['current']}/{outside['max']} tasks; the whole slice holds "
                    f"{current}/{maximum}). "
                    if outside
                    else f"({current}/{maximum} tasks). "
                )
                + "When it fills, new "
                f"processes fail with 'Cannot fork' (a task limit, separate from memory). "
                f"Each Claude Code session spawns MCP subprocess trees. {remedy}"
                + (f" {breakdown['text']}" if breakdown else "")
                + (
                    " Full breakdown: "
                    + str(breakdown["file"]).encode("utf-8", "backslashreplace").decode("utf-8")
                    if breakdown and breakdown.get("file")
                    else ""
                )
            ),
            priority=priority,
            created_at=datetime.now(UTC).isoformat(),
        )
        logger.warning(
            "PID budget alert: %s%% (%s/%s, scope=%s, %s%s)",
            pct,
            current,
            maximum,
            scope,
            priority,
            f", judged on {outside['current']}/{outside['max']} outside the sessions' cap" if outside else "",
        )
    except Exception:
        logger.debug("Failed to create pid_budget alert observation", exc_info=True)


# CC silent-cap detection. A capped Anthropic subscription makes `claude -p`
# return empty output (no text, no error, no rate-limit signal) on OUTPUT-EXPECTING
# cognitive invocations — it reads as a successful completion, so nothing alerts
# (this happened for ~2 days in late June). The invoker records one
# `cc_cap_empty_event` observation per such empty (opt-in via
# CCInvocation.expect_output; see runtime/init/cc_relay._on_cc_empty_output). This
# check aggregates a run of them into a single critical alert. Same monotonic-
# since-boot caveat as WAL/slot: None = "never alerted", never 0.0.
_CAP_EMPTY_WINDOW_MIN = 60  # look back this many minutes for empties
_CAP_EMPTY_THRESHOLD = 3  # ≥ this many empties in the window → alert
_CAP_ALERT_COOLDOWN_S = 3600  # one alert per hour max
_last_cap_alert_at: float | None = None


async def _check_cc_login_expiry(db) -> None:
    """Warn ahead of the interactive CC login's refresh-token expiry.

    The claude.ai OAuth refresh token has a FIXED lifetime (routine access-
    token refresh does not extend it); when it lapses, every CC request —
    including all background autonomy — fails until an interactive /login.
    CC's own terminal warning is invisible on a headless box, so this raises
    ONE critical observation (rides the critical-observations job to
    Telegram) when expiry is inside the warning window, and auto-resolves
    after the user re-logs in. Missing/unreadable credentials (fresh or
    API-key-only installs, mid-rewrite reads) are silent — no signal is
    never treated as expired. Best-effort; never raises into the tick.
    """
    if db is None:
        return
    try:
        from genesis.cc.login_health import refresh_token_expiry

        try:
            warn_days = max(
                1,
                int(os.environ.get("GENESIS_CC_LOGIN_EXPIRY_WARN_DAYS", "5")),
            )
        except ValueError:
            warn_days = 5

        expiry = refresh_token_expiry()
        now = datetime.now(UTC)
        if expiry is None:
            # No signal (missing/unreadable/mid-rewrite credentials) is NOT a
            # verdict: neither alert nor resolve — a transient read failure
            # must not clear a real standing warning.
            return
        if (expiry - now) > timedelta(days=warn_days):
            await observations.resolve_by_source_and_type(
                db,
                source="cc_login_monitor",
                type="infrastructure_alert",
                resolved_at=now.isoformat(),
                resolution_notes=(
                    "auto-resolved: CC login expiry no longer inside the "
                    f"{warn_days}-day warning window"
                ),
            )
            return

        days_left = max(0.0, (expiry - now).total_seconds() / 86400)
        content_hash = hashlib.sha256(b"cc_login_expiry_alert").hexdigest()
        await observations.create(
            db,
            id=str(uuid.uuid4()),
            source="cc_login_monitor",
            type="infrastructure_alert",
            content=(
                f"CC interactive login expires {expiry.isoformat()} "
                f"(~{days_left:.1f} days). Routine refresh does NOT extend it — "
                "run /login in a foreground session before then, or ALL Claude "
                "Code work (foreground + background autonomy) stops. Durable "
                "backstop: `claude setup-token` once + scripts/store_cc_token.sh "
                "stores a 1-year fallback token background sessions can use "
                "when the login is confirmed dead."
            ),
            priority="critical",
            created_at=now.isoformat(),
            content_hash=content_hash,
            skip_if_duplicate=True,
        )
    except Exception:
        logger.debug("cc login expiry check failed", exc_info=True)


async def _check_file_viewer_secrets_exposure(db) -> None:
    """Raise or resolve the file-viewer secrets alert from the lever's state.

    Thin wrapper so the tick owns the call and its guard; the logic lives
    beside the settings writers that raise the same alert
    (``genesis.mcp.health.settings.reconcile_file_viewer_secrets_alert``).
    """
    if db is None:
        return
    try:
        from genesis.mcp.health.settings import reconcile_file_viewer_secrets_alert

        await reconcile_file_viewer_secrets_alert(db)
    except Exception:
        logger.debug("file viewer secrets exposure check failed", exc_info=True)


async def _check_approval_gate_disabled(db) -> None:
    """Raise or resolve the approval-gate-off alert from the gate's state.

    Thin wrapper so the tick owns the call and its guard; the logic lives
    beside the settings writer that raises the same alert
    (``genesis.mcp.health.settings.reconcile_gate_disable_alert``).
    """
    if db is None:
        return
    try:
        from genesis.mcp.health.settings import reconcile_gate_disable_alert

        await reconcile_gate_disable_alert(db)
    except Exception:
        logger.warning("approval gate effective-state check failed", exc_info=True)


async def _check_provider_outage_notify(db) -> None:
    """Notify once when a provider outage passes the hour floor (5-min band).

    The DECISION lives in `routing/escalation.py::sweep_due_notifications` —
    this wrapper supplies only the clock (the tick) and the operator lever.
    Driving it from here rather than from `breaker.tripped` events is the
    redesign's point: "has an hour passed" is a clock question, and answering
    it from trip events made delivery depend on traffic (a provider whose
    traffic stopped after escalating was never reported at all — found
    independently by two reviewers on PR #1573).

    Best-effort — never raises into the tick. Dedup is durable
    (`skip_if_duplicate` on the unresolved notify row), so overlapping ticks
    and restarts cannot double-send.
    """
    if db is None:
        return
    try:
        from genesis.awareness import provider_notify_config as cfg_mod
        from genesis.routing.escalation import sweep_due_notifications

        mode = cfg_mod.effective_mode()  # fresh read per tick — no cache
        if mode == "off":
            # Loop contract: a disabled check resolves its own open alerts so
            # flipping the lever off never strands one. USER-DECIDED cost:
            # off→on re-notifies a still-dead provider.
            await _resolve_provider_outage_notify(db)
            return
        priority = "critical" if mode == "live" else "high"

        # LIVENESS SOURCE for the sweep (its BLOCKER fence): the breaker
        # registry, when this process has one. A provider whose breaker reads
        # CLOSED has proven recovery with real calls — a stale row must not
        # page for it. Registry absent (partial boot, tests) → None, and the
        # sweep then behaves as before; a KeyError (provider dropped from
        # config) is raised through so the sweep's own catch skips that
        # provider — fail toward silence.
        provider_still_failing = None
        current_incident_identity = None
        incident_owner = None
        # SEVERITY FOLLOWS COVERAGE: a dead provider pages (critical) only when
        # an essential call site that uses it has no available provider left.
        # Otherwise its notice is "high" — dashboard + morning report, not
        # Telegram — because fallback is working. Unknown coverage keeps the
        # mode's priority. (MEASURED 2026-10-07: neither the NIM nor the Gemini
        # outage that paged critical left any essential site uncovered.)
        coverage_for = None
        try:
            from genesis.routing.types import ProviderState
            from genesis.runtime import GenesisRuntime

            _breakers = getattr(GenesisRuntime.instance(), "_circuit_breakers", None)
            if _breakers is not None:
                current_incident_identity = _breakers.current_incident_identity
                incident_owner = _breakers.incident_owner

                def provider_still_failing(name, _reg=_breakers):
                    return _reg.get(name).state != ProviderState.CLOSED

                coverage_for = _breakers.uncovered_essential_sites_for
                # The router skips some providers whose breakers read healthy:
                # a spent daily quota, and a paid one on a never_pays site or
                # while the spend budget is exceeded (router.py's chain walk and
                # _filter_chain). Those cover nothing.
                _router = getattr(GenesisRuntime.instance(), "_router", None)
                if _router is not None:
                    _ledger = getattr(_router, "_daily_budget", None)
                    _exceeded = False
                    try:
                        from genesis.routing.types import BudgetStatus

                        _ct = getattr(_router, "cost_tracker", None)
                        if _ct is not None:
                            _exceeded = await _ct.check_budget() == BudgetStatus.EXCEEDED
                    except Exception:
                        _exceeded = False  # unknown: the breaker's word stands

                    def _ineligible(name, site, _r=_router, _l=_ledger, _x=_exceeded):
                        cfg = _r.config.providers.get(name)
                        if cfg is None:
                            return False
                        if _l is not None and _l.exhausted(cfg):
                            return True
                        if not cfg.is_free:
                            cs = _r.config.call_sites.get(site)
                            return _x or bool(cs is not None and cs.never_pays)
                        return False

                    def coverage_for(name, _reg=_breakers, _d=_ineligible):
                        return _reg.uncovered_essential_sites_for(name, also_unavailable=_d)
        except Exception:
            provider_still_failing = None

        if mode == "live":
            # MODE-UPGRADE contract (propose_only -> live): an open notify row
            # written at priority="high" would satisfy `skip_if_duplicate`
            # forever, so the critical row — the ONE that reaches Telegram —
            # could never be written and the upgrade would silently deliver
            # nothing. Resolve the demoted rows; the sweep below re-creates
            # them at critical in this same tick, which delivers the pending
            # notification — the point of turning the lever up.
            await _promote_demoted_provider_notify(
                db,
                coverage_for=coverage_for,
                incident_owner=incident_owner,
            )

        written = await sweep_due_notifications(
            db,
            priority=priority,
            provider_still_failing=provider_still_failing,
            current_incident_identity=current_incident_identity,
            incident_owner=incident_owner,
            coverage_for=coverage_for,
        )
        if written:
            logger.info(
                "provider-outage sweep wrote %d notification(s) (mode=%s)",
                written,
                mode,
            )
    except Exception:
        logger.warning("provider-outage notify check failed", exc_info=True)


async def _open_notify_rows(db) -> list[dict]:
    """The open NOTIFICATION rows (never the failure rows they derive from).

    Discriminator: notify rows are the only writer of `outage_started_at` into
    this (source, type) — failure rows carry `first_trip_at` instead, and no
    third writer exists (enumerated at review). A row whose content is not JSON
    matches neither and is left alone.
    """
    import json as _json

    from genesis.db.crud import observations

    rows = await observations.query(
        db, source="routing", type="provider_failure", resolved=False, limit=200
    )
    out = []
    for r in rows:
        try:
            blob = _json.loads(r.get("content") or "")
        except (TypeError, ValueError):
            continue
        if isinstance(blob, dict) and "outage_started_at" in blob:
            out.append(r)
    return out


async def _promote_demoted_provider_notify(
    db,
    *,
    coverage_for=None,
    incident_owner=None,
) -> None:
    """Resolve high-priority notify rows so live mode can rewrite them critical.

    Without this, a row written under `propose_only` blocks the critical write
    via `skip_if_duplicate` (dedup keys exclude priority) and upgrading the
    lever silently delivers nothing — found at review.

    With ``coverage_for``, only rows whose provider would be written critical
    NOW are resolved (an essential site it serves is uncovered, or coverage is
    unknown). A covered provider's row is high on purpose: resolving it would
    only have the sweep re-create it at high, every tick. A row whose provider
    later becomes the cause of an uncovered site is promoted then.
    """
    try:
        import json as _json

        from genesis.db.crud import observations

        def _now_critical(row) -> bool:
            if coverage_for is None:
                return True
            try:
                blob = _json.loads(row.get("content") or "")
                name = blob.get("provider")
                if incident_owner is not None:  # same mapping as the sweep
                    name = incident_owner(name, blob.get("incident_identity"))
                if name is None:
                    return True
                return coverage_for(name) != []
            except Exception:
                return True  # unknown → the sweep keeps critical, so promote

        demoted = [
            r["id"]
            for r in await _open_notify_rows(db)
            if r.get("priority") == "high" and _now_critical(r)
        ]
        if demoted:
            from datetime import UTC, datetime

            await observations.resolve_batch(
                db,
                demoted,
                resolved_at=datetime.now(UTC).isoformat(),
                resolution_notes=(
                    "superseded: lever raised to live, or essential coverage lost — "
                    "re-created at critical"
                ),
            )
            logger.info(
                "provider-outage notify: promoted %d propose_only row(s) to live",
                len(demoted),
            )
    except Exception:
        logger.warning("provider-outage notify promotion failed", exc_info=True)


async def _resolve_provider_outage_notify(db) -> None:
    """Resolve open notify rows when the lever is off (the check's pair)."""
    try:
        from genesis.db.crud import observations

        ids = [r["id"] for r in await _open_notify_rows(db)]
        if ids:
            from datetime import UTC, datetime

            await observations.resolve_batch(
                db,
                ids,
                resolved_at=datetime.now(UTC).isoformat(),
                resolution_notes="provider-outage notify lever turned off",
            )
            logger.info(
                "provider-outage notify disabled — resolved %d open notification(s)",
                len(ids),
            )
    except Exception:
        logger.warning("provider-outage notify resolve failed", exc_info=True)


async def _check_cc_cap_detection(db) -> None:
    """Alert when output-expecting cognitive CC invocations return empty in a run.

    Counts recent `cc_cap_empty_event` observations (written by the invoker's
    empty-output callback) and raises ONE critical infrastructure_alert when
    ``>=_CAP_EMPTY_THRESHOLD`` land inside ``_CAP_EMPTY_WINDOW_MIN`` — the silent-
    cap signature. Rides the critical-observations job to Telegram. Detection only;
    the invoker never altered control flow to produce these. Best-effort; never
    raises into the tick. The cooldown + the window rolling forward mean a
    persisting cap re-alerts at most hourly (correct), and a transient blip that
    ages out of the window stops re-firing."""
    global _last_cap_alert_at
    if db is None:
        return
    # ONE best-effort guard around the whole thing: this runs on every tick, so any
    # failure (a DB hiccup, an unexpected row shape) must skip the check, never break
    # the tick. Query first (always) so we can BOTH alert on a run AND resolve on
    # recovery.
    try:
        cutoff = (datetime.now(UTC) - timedelta(minutes=_CAP_EMPTY_WINDOW_MIN)).isoformat()
        count = await observations.count_recent_unresolved_by_type_and_source(
            db,
            type="cc_cap_empty_event",
            source="cc_cap_monitor",
            since=cutoff,
        )

        if count < _CAP_EMPTY_THRESHOLD:
            # Recovery: clear any outstanding cap alert so it doesn't linger for its
            # 3-day TTL after the cap lifts, and reset the cooldown on a genuine
            # resolve so a fresh cap re-alerts immediately (mirrors the DLQ path).
            resolved = await observations.resolve_by_source_and_type(
                db,
                source="cc_cap_monitor",
                type="infrastructure_alert",
                resolved_at=datetime.now(UTC).isoformat(),
                resolution_notes=(
                    f"auto-resolved: {count} empty cognitive completions in the last "
                    f"{_CAP_EMPTY_WINDOW_MIN} min (< {_CAP_EMPTY_THRESHOLD})"
                ),
            )
            if resolved:
                _last_cap_alert_at = None
            return

        now = time.monotonic()
        if _last_cap_alert_at is not None and now - _last_cap_alert_at < _CAP_ALERT_COOLDOWN_S:
            return
        # Set the cooldown BEFORE the write so a failed create still suppresses retries.
        _last_cap_alert_at = now
        # DB-backed dedup: a stable content_hash + skip_if_duplicate means a cap
        # persisting for hours produces ONE unresolved alert, not one per hour (the
        # same discipline as the DLQ accumulation alert). It clears via the resolve
        # path above and re-alerts on a fresh cap.
        content_hash = hashlib.sha256(b"cc_cap_alert").hexdigest()
        created = await observations.create(
            db,
            id=str(uuid.uuid4()),
            source="cc_cap_monitor",
            type="infrastructure_alert",
            content=(
                f"CC subscription likely capped: {count} output-expecting cognitive "
                f"sessions returned EMPTY in the last {_CAP_EMPTY_WINDOW_MIN} min "
                f"(no text, no error, no rate-limit signal — the silent-cap signature). "
                f"CC cognitive work (ego, reflections, weekly jobs) is degraded until "
                f"the Anthropic usage limit resets."
            ),
            priority="critical",
            created_at=datetime.now(UTC).isoformat(),
            content_hash=content_hash,
            skip_if_duplicate=True,
        )
        if created is None:
            return  # an unresolved cap alert already exists — don't duplicate
        logger.warning(
            "CC cap detection alert: %d empty cognitive completions in %d min",
            count,
            _CAP_EMPTY_WINDOW_MIN,
        )
    except Exception:
        logger.debug("cc_cap detection failed — skipping this tick", exc_info=True)


# Micro ticks are silent by default (counted for cascade, no LLM call).
# LLM fires only when these critical operational signals are active.
_MICRO_CRITICAL_SIGNALS = frozenset({"software_error_spike", "critical_failure"})
_SENTINEL_ANOMALY_THRESHOLD = 0.7

# Maps circuit-breaker degradation levels to resilience cloud axis states.
_DEGRADATION_TO_CLOUD: dict[DegradationLevel, CloudStatus] = {
    DegradationLevel.NORMAL: CloudStatus.NORMAL,
    DegradationLevel.FALLBACK: CloudStatus.FALLBACK,
    DegradationLevel.REDUCED: CloudStatus.REDUCED,
    DegradationLevel.ESSENTIAL: CloudStatus.ESSENTIAL,
    DegradationLevel.MEMORY_IMPAIRED: CloudStatus.REDUCED,
    DegradationLevel.LOCAL_COMPUTE_DOWN: CloudStatus.OFFLINE,
}


async def perform_tick(
    db: aiosqlite.Connection,
    collectors: list,
    *,
    source: str = "scheduled",
    reason: str | None = None,
    reflection_engine=None,
    cc_reflection_bridge=None,
    deferred_queue=None,
    dispatch_reflection: bool = True,
) -> TickResult:
    """Execute one awareness tick. Testable without the scheduler."""
    now = datetime.now(UTC).isoformat()
    tick_id = str(uuid.uuid4())

    # 1. Collect signals (DB-independent — always succeeds)
    signals = await collect_all(collectors)

    # 2-5. DB-dependent operations — wrapped for fault tolerance.
    # If the DB is locked/unavailable, the tick still "succeeds" as degraded:
    # signals are collected, _last_tick_at updates, but scoring/classification
    # are skipped and the resilience memory axis is set to DOWN.
    scores: list = []
    decision = None
    classified_depth = None
    trigger_reason = reason
    escalation_source: str | None = None
    escalation_pending_id: str | None = None
    db_available = True

    try:
        # 2. Score urgency per depth
        scores = await compute_scores(db, signals, now=now)

        # 3. Classify depth
        bypass = source == "critical_bypass"
        decision = await classify_depth(db, scores, bypass_ceiling=bypass)

        classified_depth = decision.depth if decision else None
        trigger_reason = decision.reason if decision else reason

        # 3b. Check for pending light->deep escalation
        if cc_reflection_bridge is not None:
            try:
                # Fix 3A: expire stale escalations (>8h) before checking
                _STALE_ESCALATION_HOURS = 8
                all_pending = await observations.query(
                    db,
                    type="light_escalation_pending",
                    resolved=False,
                    limit=10,
                )
                for stale in all_pending:
                    stale_created = stale.get("created_at", "")
                    try:
                        stale_age = (
                            datetime.now(UTC) - datetime.fromisoformat(stale_created)
                        ).total_seconds() / 3600
                    except (ValueError, TypeError):
                        stale_age = 999
                    if stale_age >= _STALE_ESCALATION_HOURS:
                        await observations.resolve(
                            db,
                            stale["id"],
                            resolved_at=now,
                            resolution_notes=f"Expired (age {stale_age:.1f}h > {_STALE_ESCALATION_HOURS}h TTL)",
                        )
                        logger.info(
                            "Auto-resolved stale escalation %s (%.1fh old)", stale["id"], stale_age
                        )

                # Re-query after cleanup
                pending_escalations = await observations.query(
                    db,
                    type="light_escalation_pending",
                    resolved=False,
                    limit=1,
                )
                if pending_escalations:
                    esc_created = pending_escalations[0].get("created_at", "")
                    try:
                        esc_age_hours = (
                            datetime.now(UTC) - datetime.fromisoformat(esc_created)
                        ).total_seconds() / 3600
                    except (ValueError, TypeError):
                        esc_age_hours = 999  # treat unparseable as expired

                    if esc_age_hours < _STALE_ESCALATION_HOURS:
                        # Fix 2A: daily escalation budget (max 2 per 24h)
                        _ESCALATION_BUDGET_PER_DAY = 2
                        resolved_recent = await observations.query(
                            db,
                            type="light_escalation_resolved",
                            limit=20,
                        )
                        resolved_24h_count = 0
                        resolved_2h_count = 0
                        for r in resolved_recent:
                            r_created = r.get("created_at", "")
                            try:
                                r_age = (
                                    datetime.now(UTC) - datetime.fromisoformat(r_created)
                                ).total_seconds() / 3600
                                if r_age < 2:
                                    resolved_2h_count += 1
                                if r_age < 24:
                                    resolved_24h_count += 1
                            except (ValueError, TypeError):
                                pass

                        # Check emergency bypass -- critical signals override budget
                        esc_content = pending_escalations[0].get("content", "").lower()
                        is_emergency = any(
                            kw in esc_content
                            for kw in (
                                "critical_failure",
                                "data_loss",
                                "security_breach",
                                "all providers",
                                "container memory critical",
                            )
                        )

                        if resolved_2h_count >= 1 and not is_emergency:
                            logger.info("Light escalation cooldown active (2h), skipping")
                        elif resolved_24h_count >= _ESCALATION_BUDGET_PER_DAY and not is_emergency:
                            logger.info(
                                "Escalation budget exhausted (%d/%d in 24h), skipping",
                                resolved_24h_count,
                                _ESCALATION_BUDGET_PER_DAY,
                            )
                        else:
                            if is_emergency:
                                logger.warning(
                                    "Emergency escalation bypassing budget: %s", esc_content[:100]
                                )
                            classified_depth = Depth.DEEP
                            escalation_source = "light_escalation"
                            trigger_reason = f"light escalation: {pending_escalations[0].get('content', 'unknown')}"
                            logger.info("Forcing DEEP reflection due to light escalation")

                            # Fix 3B: defer resolution until after successful dispatch
                            escalation_pending_id = pending_escalations[0]["id"]
            except Exception:
                logger.warning("Failed to check light escalation state", exc_info=True)

        # 4. Store tick result
        await awareness_ticks.create(
            db,
            id=tick_id,
            source=source,
            signals_json=json.dumps(
                [
                    {
                        "name": s.name,
                        "value": s.value,
                        "source": s.source,
                        "collected_at": s.collected_at,
                        # Additive: ground-truth context (e.g. "Baseline: 4.0/day,
                        # Recent: 27.0/day") so downstream consumers can't misread
                        # a symmetric deviation score's direction.
                        **({"baseline_note": s.baseline_note} if s.baseline_note else {}),
                        # Additive: a collector's stub reading on error. Without
                        # it a later comparison reads the stub as a real value.
                        **({"failed": True} if s.failed else {}),
                    }
                    for s in signals
                ]
            ),
            scores_json=json.dumps(
                [
                    {
                        "depth": s.depth.value,
                        "raw_score": s.raw_score,
                        "time_multiplier": s.time_multiplier,
                        "final_score": s.final_score,
                        "threshold": s.threshold,
                        "triggered": s.triggered,
                    }
                    for s in scores
                ]
            ),
            classified_depth=classified_depth.value if classified_depth else None,
            trigger_reason=trigger_reason,
            created_at=now,
        )

        # 5. If triggered, also create an observation (with content-hash dedup)
        if decision is not None:
            obs_content = json.dumps(
                {
                    "tick_id": tick_id,
                    "depth": classified_depth.value,
                    "reason": trigger_reason,
                    "scores": {s.depth.value: s.final_score for s in scores},
                },
                sort_keys=True,
            )
            content_hash = hashlib.sha256(obs_content.encode()).hexdigest()
            is_dup = await observations.exists_by_hash(
                db,
                source="awareness_loop",
                content_hash=content_hash,
                unresolved_only=True,
            )
            if not is_dup:
                obs_id = str(uuid.uuid4())
                await observations.create(
                    db,
                    id=obs_id,
                    source="awareness_loop",
                    type="awareness_tick",
                    content=obs_content,
                    priority="high"
                    if classified_depth in (Depth.DEEP, Depth.STRATEGIC)
                    else "medium",
                    created_at=now,
                    content_hash=content_hash,
                    skip_if_duplicate=True,
                )

    except Exception as db_exc:
        db_available = False
        logger.warning(
            "Tick DB operations failed — degraded tick (signals collected, "
            "scoring/persistence skipped): %s",
            db_exc,
        )

    result = TickResult(
        tick_id=tick_id,
        timestamp=now,
        source=source,
        signals=signals,
        scores=scores,
        classified_depth=classified_depth,
        trigger_reason=trigger_reason,
        escalation_source=escalation_source if db_available else None,
        escalation_pending_id=escalation_pending_id if db_available else None,
        signal_staleness=get_staleness_context(),
        db_available=db_available,
    )

    if not dispatch_reflection:
        return result

    if reflection_engine is not None and classified_depth == Depth.MICRO:
        ref_result = None
        try:
            ref_result = await reflection_engine.reflect(classified_depth, result, db=db)
        except Exception:
            logger.exception("Reflection crashed for tick %s", tick_id)

        if (ref_result is None or not ref_result.success) and deferred_queue:
            try:
                await deferred_queue.enqueue(
                    work_type="reflection",
                    call_site_id="reflection_micro",
                    priority=30,
                    payload=json.dumps({"tick_id": tick_id, "depth": "Micro"}),
                    reason="reflection_failed",
                    staleness_policy="ttl",
                    staleness_ttl_s=RATE_LIMIT_DEFERRAL_TTL_S,
                )
            except Exception:
                logger.warning("Failed to enqueue deferred reflection")

    if (
        classified_depth == Depth.LIGHT
        and cc_reflection_bridge is None
        and reflection_engine is not None
    ):
        try:
            await reflection_engine.reflect(classified_depth, result, db=db)
        except Exception:
            logger.exception("Light reflection fallback (API) failed for tick %s", tick_id)
            if deferred_queue:
                try:
                    await deferred_queue.enqueue(
                        work_type="reflection",
                        call_site_id="reflection_light",
                        priority=30,
                        payload=json.dumps({"tick_id": tick_id, "depth": "Light"}),
                        reason="reflection_failed",
                        staleness_policy="ttl",
                        staleness_ttl_s=RATE_LIMIT_DEFERRAL_TTL_S,
                    )
                except Exception:
                    logger.warning("Failed to enqueue deferred reflection")
    elif cc_reflection_bridge is not None and classified_depth in (
        Depth.LIGHT,
        Depth.DEEP,
        Depth.STRATEGIC,
    ):
        try:
            ref_result = await cc_reflection_bridge.reflect(
                classified_depth,
                result,
                db=db,
                escalation_source=escalation_source if classified_depth == Depth.DEEP else None,
            )
            # A non-success result here is normally a gated CC fallback awaiting
            # approval (not a crash, so no exception fires). Log it so the
            # deferral is observable rather than a silent no-op; the approved
            # request is picked up later by _resume_approved_reflections.
            if ref_result is not None and not ref_result.success:
                logger.info(
                    "%s reflection deferred for tick %s: %s",
                    classified_depth.value,
                    tick_id,
                    ref_result.reason or "unknown",
                )
            # Resolve escalation after successful dispatch
            if escalation_pending_id and classified_depth == Depth.DEEP:
                try:
                    await observations.resolve(
                        db,
                        escalation_pending_id,
                        resolved_at=now,
                        resolution_notes="Escalation consumed by deep reflection",
                    )
                    await observations.create(
                        db,
                        id=str(uuid.uuid4()),
                        source="awareness_loop",
                        type="light_escalation_resolved",
                        content=f"Escalation {escalation_pending_id} consumed",
                        priority="low",
                        created_at=now,
                    )
                except Exception:
                    logger.warning(
                        "Failed to resolve escalation %s", escalation_pending_id, exc_info=True
                    )
        except Exception:
            logger.exception("CC reflection failed for tick %s", tick_id)
            if deferred_queue and classified_depth:
                try:
                    await deferred_queue.enqueue(
                        work_type="reflection",
                        call_site_id=f"reflection_{classified_depth.value.lower()}",
                        priority=30,
                        payload=json.dumps({"tick_id": tick_id, "depth": classified_depth.value}),
                        reason="reflection_failed",
                        staleness_policy="ttl",
                        staleness_ttl_s=RATE_LIMIT_DEFERRAL_TTL_S,
                    )
                except Exception:
                    logger.warning("Failed to enqueue deferred reflection")

    return result


def _approval_age(resolved_at: str | None) -> str:
    """How long ago an approval was granted, for a log line — never a raise.

    `resolved_at` is a DB column reached through a resume path that dispatches
    real work; a log line must not be what breaks it. Anything unparseable or
    absent degrades to "age unknown", which is also the honest rendering.
    """
    if not resolved_at:
        return "age unknown"
    try:
        resolved = datetime.fromisoformat(str(resolved_at))
    except (TypeError, ValueError):
        return "age unknown"
    if resolved.tzinfo is None:
        resolved = resolved.replace(tzinfo=UTC)
    minutes = int((datetime.now(UTC) - resolved).total_seconds() // 60)
    if minutes < 0:
        return "age unknown"
    if minutes < 60:
        return f"{minutes}m ago"
    return f"{minutes // 60}h{minutes % 60:02d}m ago"


class AwarenessLoop:
    """The metronome — drives the 5-minute awareness tick via APScheduler."""

    def __init__(
        self,
        db: aiosqlite.Connection,
        collectors: list[SignalCollector],
        *,
        interval_minutes: int = 5,
        event_bus: GenesisEventBus | None = None,
        reflection_engine=None,
        cc_reflection_bridge=None,
        resilience_state_machine=None,
        deferred_queue=None,
    ):
        self._db = db
        self._collectors = list(collectors)
        self._interval = interval_minutes
        self._scheduler = AsyncIOScheduler()
        self._tick_lock = asyncio.Lock()
        # Single-flight guard for the session observer, which now runs
        # out-of-band (no longer serialized by _tick_lock). Prevents
        # overlapping runs from racing the .jsonl→.processing file renames.
        self._session_observer_lock = asyncio.Lock()
        self._event_bus = event_bus
        self._reflection_engine = reflection_engine
        self._cc_reflection_bridge = cc_reflection_bridge
        self._resilience_state_machine = resilience_state_machine
        self._deferred_queue = deferred_queue
        self._circuit_breakers: CircuitBreakerRegistry | None = None
        self._degradation_tracker = None
        self._tick_event_loop: asyncio.AbstractEventLoop | None = None
        self._topic_manager = None
        self._guardian_watchdog = None
        self._remediation_registry = None
        self._sentinel = None
        self._credential_bridge_fn = None
        self._cred_integrity_fn = None
        self._alert_queue_drainer_fn = None
        self._autonomous_cli_policy_export_fn = None
        self._briefing_writer_fn = None
        self._findings_ingest_fn = None
        self._guardian_sent_log_ingest_fn = None
        self._session_observer_fn = None
        self._stopping: bool = False
        self._tick_count: int = 0
        self._last_tick_at: str | None = None
        self._last_tick_result: TickResult | None = None
        self._last_degradation_level: DegradationLevel | None = None

    def request_stop(self) -> None:
        """Signal that shutdown is imminent — skip deferred retries.

        Called from the bridge signal handler to prevent the ~650ms race
        between SIGTERM receipt and runtime.shutdown() reaching stop().
        Does NOT stop the scheduler — that happens in stop().
        """
        self._stopping = True
        _cancel_git_deep_task()

    @property
    def tick_count(self) -> int:
        """Total ticks since this loop instance started."""
        return self._tick_count

    @property
    def last_tick_at(self) -> str | None:
        """ISO timestamp of the most recent tick completion."""
        return self._last_tick_at

    def set_circuit_breakers(self, breakers: CircuitBreakerRegistry) -> None:
        """Inject circuit breaker registry for resilience state updates."""
        self._circuit_breakers = breakers

    def set_degradation_tracker(self, tracker) -> None:
        """Inject the routing DegradationTracker so the awareness tick can latch
        composite resilience state into it (see _on_tick). Without this the
        tracker's cloud degradation level never leaves NORMAL."""
        self._degradation_tracker = tracker

    async def _update_resilience_cognitive_state(self, level: DegradationLevel) -> None:
        """Write or clear cognitive state when resilience level changes."""
        try:
            from genesis.db.crud import cognitive_state

            now = datetime.now(UTC).isoformat()
            if level == DegradationLevel.NORMAL:
                content = "All providers normal — no degradation."
            else:
                # Identify which providers are down
                down = []
                if self._circuit_breakers:
                    down = [
                        name
                        for name, cb in self._circuit_breakers._breakers.items()
                        if not cb.is_available()
                    ]
                detail = f"Providers down: {', '.join(sorted(down))}" if down else ""
                content = f"Resilience {level.value}: {detail}"

            await cognitive_state.replace_section(
                self._db,
                section="resilience_degradation",
                id=str(uuid.uuid4()),
                content=content,
                generated_by="awareness_loop",
                created_at=now,
            )
            logger.info(
                "Resilience cognitive state updated: %s → %s", self._last_degradation_level, level
            )
        except Exception:
            logger.warning("Failed to update resilience cognitive state", exc_info=True)

    async def start(self) -> None:
        """Start the scheduler with the tick job.

        Uses next_run_time=now so the first tick fires immediately rather than
        waiting one full interval.  This keeps status.json fresh from the
        moment the bridge starts, preventing watchdog false-positives.
        """
        global _git_deep_stopped
        _git_deep_stopped = False
        self._scheduler.add_job(
            self._on_tick,
            IntervalTrigger(minutes=self._interval),
            id="awareness_tick",
            max_instances=1,
            misfire_grace_time=60,
            next_run_time=datetime.now(UTC),
        )
        # Surface dropped-tick events. APScheduler emits these synchronously
        # on its own thread; bounce to our event loop via call_soon_threadsafe
        # so we can await event_bus.emit safely.
        try:
            self._tick_event_loop = asyncio.get_running_loop()
            self._scheduler.add_listener(
                self._on_scheduler_job_event,
                EVENT_JOB_MISSED | EVENT_JOB_MAX_INSTANCES,
            )
        except Exception:
            logger.warning(
                "Failed to register scheduler job-event listener",
                exc_info=True,
            )
        self._scheduler.start()
        logger.info("Awareness Loop started (interval=%dm, immediate first tick)", self._interval)

    def _on_scheduler_job_event(self, event) -> None:
        """APScheduler listener — runs in scheduler thread.

        Hand the event off to the asyncio loop so async emit can run safely.
        """
        if getattr(event, "job_id", None) != "awareness_tick":
            return
        event_code = getattr(event, "code", None)
        try:
            loop = self._tick_event_loop
            if loop is None or loop.is_closed():
                return
            loop.call_soon_threadsafe(
                lambda: asyncio.ensure_future(self._emit_tick_drop_event(event_code)),
            )
        except Exception:
            logger.warning("Failed to hand off scheduler event", exc_info=True)

    async def _emit_tick_drop_event(self, event_code: int | None) -> None:
        """Emit an observability event for a dropped / missed tick."""
        if self._event_bus is None:
            return
        if event_code == EVENT_JOB_MAX_INSTANCES:
            event_type = "tick.max_instances"
            message = "Awareness tick dropped: previous tick still running (max_instances=1)"
        elif event_code == EVENT_JOB_MISSED:
            event_type = "tick.missed"
            message = "Awareness tick missed (past misfire grace time)"
        else:
            event_type = "tick.dropped"
            message = f"Awareness tick dropped (code={event_code})"
        try:
            await self._event_bus.emit(
                Subsystem.AWARENESS,
                Severity.ERROR,
                event_type,
                message,
            )
        except Exception:
            logger.warning("Failed to emit tick drop event", exc_info=True)

    async def stop(self) -> None:
        """Stop the scheduler, waiting for any running tick to finish."""
        self._stopping = True
        _cancel_git_deep_task()
        self._scheduler.shutdown(wait=True)
        # getattr: a bare instance (built without __init__, as the stop-path
        # tests do) has no registry attribute.
        registry = getattr(self, "_remediation_registry", None)
        if registry is not None:
            # A disk notice's listing can still be running; stop it before
            # the runtime closes the database it would write to.
            try:
                await registry.aclose()
            except Exception:
                logger.warning("Failed to stop remediation notices", exc_info=True)
        logger.info("Awareness Loop stopped")

    async def force_tick(self, reason: str) -> TickResult:
        """Critical event bypass — immediate out-of-cycle tick."""
        async with self._tick_lock:
            logger.info("Force tick triggered: %s", reason)
            result = await perform_tick(
                self._db,
                self._collectors,
                source="critical_bypass",
                reason=reason,
                reflection_engine=self._reflection_engine,
                cc_reflection_bridge=self._cc_reflection_bridge,
                deferred_queue=self._deferred_queue,
                dispatch_reflection=False,
            )

        if result.classified_depth is not None:
            from genesis.util.tasks import tracked_task

            tracked_task(
                self._dispatch_reflection(result),
                name=f"reflection-force-{result.tick_id[:8]}",
                subsystem=Subsystem.AWARENESS,
            )

        return result

    async def _on_tick(self) -> None:
        """Scheduled tick callback."""
        result = None
        async with self._tick_lock:
            try:
                result = await perform_tick(
                    self._db,
                    self._collectors,
                    source="scheduled",
                    reflection_engine=self._reflection_engine,
                    cc_reflection_bridge=self._cc_reflection_bridge,
                    deferred_queue=self._deferred_queue,
                    dispatch_reflection=False,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # perform_tick itself shouldn't raise (it has internal
                # try/except for DB ops), but guard against unexpected
                # failures in signal collection or other non-DB code.
                logger.exception("Awareness tick failed unexpectedly")
                if self._event_bus:
                    await self._event_bus.emit(
                        Subsystem.AWARENESS,
                        Severity.ERROR,
                        "tick.failed",
                        "Awareness tick failed with exception",
                        **failure_details(exc=exc),
                    )
                try:
                    from genesis.runtime import GenesisRuntime

                    GenesisRuntime.instance().record_job_failure(
                        "awareness_tick", exc=exc, emit_event=False
                    )
                except Exception:
                    pass
                # Even on unexpected failure, don't leave _last_tick_at stale
                self._last_tick_at = datetime.now(UTC).isoformat()

            if result is not None:
                # Always update tick tracking — even degraded ticks count
                # as "alive" to prevent false overdue alerts.
                self._tick_count += 1
                self._last_tick_at = datetime.now(UTC).isoformat()
                self._last_tick_result = result

                if result.classified_depth:
                    logger.info(
                        "Tick triggered %s: %s",
                        result.classified_depth.value,
                        result.trigger_reason,
                    )

                if not result.db_available:
                    logger.warning(
                        "Tick %d completed DEGRADED (DB unavailable)",
                        self._tick_count,
                    )

                # Heartbeat — lets health MCP detect silent death
                if self._event_bus:
                    await self._event_bus.emit(
                        Subsystem.AWARENESS,
                        Severity.DEBUG,
                        "heartbeat",
                        "awareness_loop tick completed"
                        + (" (degraded)" if not result.db_available else ""),
                    )
                try:
                    from genesis.runtime import GenesisRuntime

                    if result.db_available:
                        GenesisRuntime.instance().record_job_success("awareness_tick")
                    else:
                        GenesisRuntime.instance().record_job_failure(
                            "awareness_tick", "DB unavailable (degraded tick)"
                        )
                except Exception:
                    pass  # Runtime may not be available in tests

            # Update resilience memory axis based on DB availability
            if self._resilience_state_machine and result is not None:
                from genesis.resilience.state import MemoryStatus

                if result.db_available:
                    self._resilience_state_machine.update_memory(MemoryStatus.NORMAL)
                else:
                    self._resilience_state_machine.update_memory(MemoryStatus.DOWN)

            # Update resilience cloud axis from circuit breaker state
            if self._resilience_state_machine and self._circuit_breakers:
                try:
                    level = self._circuit_breakers.compute_degradation_level()
                    cloud = _DEGRADATION_TO_CLOUD.get(level)
                    if cloud is None:
                        logger.warning("Unknown degradation level %s, defaulting to OFFLINE", level)
                        cloud = CloudStatus.OFFLINE
                    self._resilience_state_machine.update_cloud(cloud)

                    # Track degradation transitions in cognitive state
                    if level != self._last_degradation_level:
                        await self._update_resilience_cognitive_state(level)
                        self._last_degradation_level = level
                except Exception:
                    logger.warning("Resilience state update failed", exc_info=True)

            # Update resilience tmp_pressure axis from watchgod state
            if self._resilience_state_machine:
                try:
                    from genesis.observability.service_status import collect_cc_tmp_usage
                    from genesis.resilience.state import TmpPressureStatus

                    _TIER_TO_TMP = {
                        "green": TmpPressureStatus.NORMAL,
                        "yellow": TmpPressureStatus.MODERATE,
                        "orange": TmpPressureStatus.HIGH,
                        "red": TmpPressureStatus.CRITICAL,
                    }
                    cc_tmp = collect_cc_tmp_usage()
                    tier = cc_tmp.get("cc_tier", "unknown")
                    tmp_status = _TIER_TO_TMP.get(tier)
                    if tmp_status is not None:
                        self._resilience_state_machine.update_tmp_pressure(tmp_status)
                except Exception:
                    logger.debug("tmp_pressure axis update failed", exc_info=True)

            # Latch the composite resilience state into the routing degradation
            # tracker so cloud/provider degradation actually sheds background
            # call sites (_L2_SKIP at REDUCED, _L3_KEEP at ESSENTIAL). Without
            # this per-tick refresh the tracker's cloud level is frozen at
            # NORMAL and shedding never fires on provider degradation (the
            # tmp_pressure axis reads live state and was unaffected). Runs after
            # all axis updates so the freshest composite state is latched.
            # (ego goal af5c59b8: surplus L0-skip)
            if self._degradation_tracker is not None:
                try:
                    self._degradation_tracker.update_from_resilience()
                except Exception:
                    logger.debug("degradation tracker update failed", exc_info=True)

            # Per-CC-slot RSS leak check — reads /proc (no DB dependency, so it
            # still runs during a DB hiccup); the observation write is guarded on
            # db inside the function. Surfaces a single ballooning CC session.
            await _check_cc_slot_memory(self._db)

            # Binding-cgroup PID/task-budget check (walks the chain: session scope /
            # user slice / container root) — fork-free cgroup read, guarded on db
            # internally. The blind spot that let a `Cannot fork` happen while every
            # other axis read green; the alert explains the binding sub-cap + remedy.
            await _check_pid_budget(self._db)
            await _check_sessions_budget(self._db)

            # CC silent-cap detection — counts recent empty-output cognitive
            # completions (recorded by the invoker) and alerts on a run. Guarded
            # on db internally; a query failure no-ops (never breaks the tick).
            await _check_cc_cap_detection(self._db)
            # Inbox sync staleness — reads one heartbeat file the timer-run sync
            # writes; alerts when it stops succeeding (#3183). Every tick, not
            # the hourly block: the hourly count resets on restart, and a dead
            # sync went unnoticed for 17 days. Silent when no vault is set.
            from genesis.inbox.sync_health import check_inbox_sync_health

            await check_inbox_sync_health(self._db)
            # Dead-provider notification sweep — clock-driven ON PURPOSE (the
            # trip-driven version starved when traffic stopped; PR #1573).
            # Guarded on db internally; lever: provider_outage_notify domain +
            # GENESIS_PROVIDER_NOTIFY_DISABLED.
            await _check_provider_outage_notify(self._db)
            # Call-site outage page (#6115): one page per outage of call sites
            # whose providers keep failing, 429-only outages included. Lever:
            # callsite_outage_notify domain + GENESIS_CALLSITE_OUTAGE_NOTIFY_DISABLED.
            from genesis.routing import exhaustion_notify

            await exhaustion_notify.run_tick(self._db)
            # File-viewer secrets lever: the alert follows its EFFECTIVE state,
            # whatever path turned it on (settings tool, dashboard, config
            # editor, a hand or shell edit of the YAML). One cheap YAML read;
            # deduped on a fixed hash, so an "on" lever keeps exactly one open
            # critical alert and "off" resolves it. Never raises into the tick.
            await _check_file_viewer_secrets_exposure(self._db)
            # Mandatory approval gate: the alert follows its EFFECTIVE state,
            # whatever route turned it off (a direct edit of the YAML or its
            # overlay, the env var, a settings writer, or a future route). The
            # backstop behind the per-route confirmations. One cheap YAML read;
            # deduped on a fixed hash, so an "off" gate keeps exactly one open
            # critical alert and "on" resolves it. Never raises into the tick.
            await _check_approval_gate_disabled(self._db)
            # Git-repository health (F.1) — cheap structural probe + rootfs-RO
            # write-probe. NOT gated on db_available: git health matters most
            # when the DB is broken (the observation write is guarded on db
            # inside). Writes a verdict to the shared mount for the guardian.
            await _check_git_health(self._db)
            # Daily deep fsck (F.1) — content-verifying scan for zeroed-but-present
            # objects the cheap probe misses. Self-guards to ~daily; dispatched
            # OUT-OF-BAND so its fsck (and a failing run's re-check) never holds
            # the tick lock. Loop-driven (not the learning scheduler) so it
            # survives a router-degraded startup.
            _dispatch_git_health_deep(self._db)
            # Daily offline git-bundle publish (F.4) — a verified `git bundle` of
            # the repo to the shared mount, health-gated, so the host guardian can
            # archive an offline re-clone lifeline. Self-guards to ~daily and runs
            # its blocking work in a thread. Loop-driven for the same
            # degraded-startup coverage as the deep fsck above.
            await _publish_repo_bundle_if_due()

            # SQLite WAL checkpoint — prevent unbounded WAL growth from
            # external scripts or concurrent writers. PASSIVE is non-blocking.
            # (SQLite-specific; remove when migrating to PostgreSQL.)
            if result is not None and result.db_available:
                await _sqlite_wal_checkpoint(self._db)
                # update.sh's history rows the busy database would not take
                # (#6234), written through this connection, never racing it.
                # Before the hourly deploy check, so it never alerts on a row
                # this tick is about to write.
                await _drain_update_history_spool(self._db)
                # Hourly TRUNCATE reclaims WAL *file* space (PASSIVE can't), and a
                # WAL-size check alerts if a stuck reader is pinning the checkpoint.
                if self._tick_count % _WAL_TRUNCATE_EVERY_N_TICKS == 0:
                    await _sqlite_wal_truncate(self._db)
                    # nodatacow drift check (btrfs-only, daily alert cooldown) —
                    # static condition, so the slow hourly cadence is plenty.
                    await _check_db_nodatacow(self._db)
                    # Embedding-backlog degradation — count memories permanently
                    # stuck at embedding_status='failed'. Slow-moving and self-
                    # healing, so the hourly cadence fits; self-resolves when the
                    # backlog clears. Best-effort (guarded internally).
                    await _check_embedding_backlog(self._db)
                    # Deploy staleness — merged-vs-deployed drift (update.sh age,
                    # commits behind, missing units, host guardian), plus tracked
                    # edits in the deploy checkout that would refuse a deploy. Day-scale
                    # signal → hourly; self-resolves on recovery. Best-effort
                    # (guarded internally); collectors never do network I/O.
                    await _check_deploy_staleness(self._db)
                    # User-model-delta stream staleness (WS-2 M7) — flap-resistant:
                    # alerts (medium) only when silent >=45d DESPITE recent
                    # foreground interaction, once per episode (DB dedup, TTL-proof);
                    # self-resolves on a fresh delta. Slow signal → hourly.
                    await _check_user_model_staleness(self._db)
                    # Infra protection posture (silent-skip closure, Phase 3) —
                    # a stable-unprotected box must never be silent: a missing
                    # memory/network protection (or a stale profile) raises one
                    # 'high' infrastructure_alert; self-resolves on recovery.
                    # Facts change at most ~daily (profile refresh) → hourly.
                    await _check_infra_protection_posture(self._db)
                    # CC login refresh-token expiry: fixed lifetime, invisible
                    # on a headless box until everything stops. Day-scale
                    # signal → hourly; self-resolves after /login.
                    await _check_cc_login_expiry(self._db)
                    # Memory integrity posture: reads the latest persisted
                    # consistency/recall-probe rows; slow-moving (daily jobs) →
                    # hourly is ample.
                    await _check_memory_integrity_posture(self._db)
                    # Follow-up hygiene: hot-lane rows stuck invisible
                    # (orphaned-scheduled) or undispatched (past-due scheduled).
                    # Day-scale lifecycle signal → hourly; self-resolves when
                    # rows gain a trigger or close.
                    await _check_follow_up_watchdog(self._db)
                    await _check_context_injection_health(self._db)
                    # Steering nearing its session part's room (#2862): a level
                    # check over the resolved text, so hand edits and deploys
                    # count too; size grows by rules, so hourly is ample.
                    # Self-resolves under 80%; never raises into the tick.
                    try:
                        from genesis.identity.steering_size import check_steering_size

                        await check_steering_size(self._db)
                    except Exception:
                        logger.warning("steering size check could not run", exc_info=True)
                    # Ego liveness: an ego completing NO real cycle well past its
                    # cadence (job_health.last_success gap), NOT the is_running /
                    # heartbeat proxies that stay green while deadlocked.
                    # Conservative threshold; self-resolves when a cycle lands.
                    await _check_ego_liveness(self._db)
                await _check_wal_health(self._db)
                # The root Tailscale watchdog writes only its own /run file; its
                # events become observations here. Every tick, so a failed
                # restart pages within ~5 minutes.
                await _record_tailscale_watchdog_events(self._db)
                # WS-2 M10: persist the alert/incident open-set to alert_events.
                # Every tick (5 min), not hourly — a short-lived alert that fires
                # and clears within the hour must still leave a durable incident
                # row. Single designated writer; best-effort (guarded internally).
                await _persist_health_alerts(self._db)

            # Status file writes are handled by a dedicated loop in
            # runtime/init/memory.py (status-writer-loop). Decoupled from
            # the awareness tick so a slow tick (e.g. long Light reflection)
            # does not cause the watchdog to see a stale status.json.

            # Guardian bidirectional monitoring — check heartbeat, auto-recover
            if self._guardian_watchdog:
                try:
                    await self._guardian_watchdog.check_and_recover()
                except Exception:
                    logger.warning("Guardian watchdog check failed", exc_info=True)

            # Mechanical self-healing — run remediation registry against health probes
            if self._remediation_registry:
                try:
                    from genesis.observability.health import collect_probe_results

                    probe_results = await collect_probe_results(self._db)
                    outcomes = await self._remediation_registry.check_and_remediate(
                        probe_results,
                    )
                    acted = [o for o in outcomes if o.executed]
                    if acted:
                        logger.info(
                            "Remediation tick: %d actions executed (%s)",
                            len(acted),
                            ", ".join(o.action.name for o in acted),
                        )
                except Exception:
                    logger.warning("Remediation registry check failed", exc_info=True)

            # Propagate Telegram credentials to shared mount for Guardian
            if self._credential_bridge_fn:
                try:
                    self._credential_bridge_fn()
                except Exception:
                    logger.error("Credential bridge write failed", exc_info=True)

            # Credential-file integrity: detect corruption + self-heal from backup
            # (first responder; the host guardian steps in only if this doesn't).
            if self._cred_integrity_fn:
                try:
                    self._cred_integrity_fn()
                except Exception:
                    logger.error("Credential integrity self-heal failed", exc_info=True)

            # F.3: drain durable alert queue (shell/Python alerts → Telegram).
            # Async; never breaks the tick.
            if self._alert_queue_drainer_fn:
                try:
                    await self._alert_queue_drainer_fn()
                except Exception:
                    logger.error("Alert queue drain failed", exc_info=True)

            if self._autonomous_cli_policy_export_fn:
                try:
                    self._autonomous_cli_policy_export_fn()
                except Exception:
                    logger.error("Autonomous CLI policy export failed", exc_info=True)

            # Write dynamic Guardian briefing to shared mount
            if self._briefing_writer_fn:
                try:
                    await self._briefing_writer_fn(self._db)
                except Exception:
                    logger.error("Guardian briefing write failed", exc_info=True)

            # Ingest Guardian diagnosis results from shared mount
            if self._findings_ingest_fn:
                try:
                    count = await self._findings_ingest_fn(self._db)
                    if count:
                        logger.info("Ingested %d Guardian findings", count)
                except Exception:
                    logger.error("Guardian findings ingest failed", exc_info=True)

            # Record the alerts the host Guardian sent to Telegram (it posts
            # outside the channel adapter, so nothing else stores them).
            if self._guardian_sent_log_ingest_fn:
                try:
                    count = await self._guardian_sent_log_ingest_fn(self._db)
                    if count:
                        logger.info("Recorded %d Guardian-sent alerts", count)
                except Exception:
                    logger.warning("Guardian sent-log ingest failed", exc_info=True)

            # Sentinel fire alarm check — evaluate conditions and dispatch if needed
            if self._sentinel:
                try:
                    await self._sentinel.check_fire_alarms()
                except Exception:
                    logger.warning("Sentinel fire alarm check failed", exc_info=True)

            # NOTE: the session observer used to run here, awaited inside the
            # tick lock. It made an LLM call that, under provider exhaustion,
            # held the lock for 16+ min and starved the heartbeat. It is now
            # dispatched OUT-OF-BAND below (single-flight guarded).

        if result is None:
            return

        from genesis.util.tasks import tracked_task

        # Session observer: process tool observations into memories. Dispatched
        # OUT-OF-BAND (previously awaited inside the tick lock) so the heartbeat
        # fires on cadence even when its LLM call grinds through an exhausted
        # provider chain. Single-flight (_session_observer_lock) prevents
        # overlapping ticks from racing the observation-file renames. Runs
        # regardless of the pause kill-switch (internal memory work, no external
        # dispatch) — matching the prior in-lock behavior.
        if self._session_observer_fn:
            tracked_task(
                self._run_session_observer(),
                name=f"session-observer-{result.tick_id[:8]}",
                subsystem=Subsystem.AWARENESS,
            )

        # Kill switch — tick/heartbeats still run but no dispatches when paused
        try:
            from genesis.runtime import GenesisRuntime

            if GenesisRuntime.instance().paused:
                logger.debug("Skipping reflection dispatch (Genesis paused)")
                return
        except Exception:
            pass

        if result.classified_depth is not None:
            tracked_task(
                self._dispatch_reflection(result),
                name=f"reflection-{result.classified_depth.value.lower()}-{result.tick_id[:8]}",
                subsystem=Subsystem.AWARENESS,
            )
        else:
            # Idle alive-pulse: a quiet tick (depth=None) ran no reflection.
            # Refresh the reflection heartbeat so subsystem_heartbeats does not
            # falsely report reflection "dark" during calm periods. Degraded
            # ticks are filtered inside the helper so a real outage still alarms.
            await self._emit_reflection_idle_heartbeat(result)

        if not self._stopping:
            tracked_task(
                self._retry_deferred_if_pending(result),
                name=f"deferred-retry-{result.tick_id[:8]}",
                subsystem=Subsystem.AWARENESS,
            )
            tracked_task(
                self._resume_approved_reflections(),
                name=f"approval-resume-{result.tick_id[:8]}",
                subsystem=Subsystem.AWARENESS,
            )
            tracked_task(
                self._resume_approved_sentinel_dispatches(),
                name=f"sentinel-resume-{result.tick_id[:8]}",
                subsystem=Subsystem.AWARENESS,
            )

    async def _run_session_observer(self) -> None:
        """Run the session observer with single-flight (out-of-band of the tick).

        If a prior run is still in progress (e.g. its LLM call is grinding
        through an exhausted provider chain), skip this tick's run rather than
        overlap — overlapping runs would race the observer's atomic
        ``.jsonl→.processing`` file renames. The ``locked()`` check followed by
        ``async with`` is safe in asyncio: there is no ``await`` between them, so
        no other coroutine can acquire the lock in the gap.
        """
        if self._session_observer_fn is None:
            return
        if self._session_observer_lock.locked():
            logger.debug("Session observer still running from a prior tick — skipping")
            return
        async with self._session_observer_lock:
            try:
                # The observer logs its own per-run counts (read/sent/kept).
                await self._session_observer_fn()
            except Exception:
                logger.warning("Session observer processing failed", exc_info=True)

    async def _emit_reflection_idle_heartbeat(self, result: TickResult) -> None:
        """Emit a reflection heartbeat for a quiet tick that ran no reflection.

        A tick that classified to ``depth=None`` (nothing triggered, or a
        ceiling/floor throttle) correctly ran no reflection. Emitting a
        heartbeat keeps ``subsystem_heartbeats`` fresh during the quiet ticks
        that dominate calm periods (``depth=None`` is ~93% of ticks), so
        reflection is not falsely reported "dark" overnight while the loop is
        healthy. Called from ``_on_tick`` on the depth=None dispatch branch.

        Skipped for a DEGRADED tick (``db_available`` is False — the DB was
        unavailable so scoring/classification was skipped): a genuine
        reflection outage must still age out past the heartbeat threshold and
        alarm, rather than being masked by this pulse.
        """
        if not (result.db_available and self._event_bus):
            return
        with contextlib.suppress(Exception):
            await self._event_bus.emit(
                Subsystem.REFLECTION,
                Severity.DEBUG,
                "heartbeat",
                "reflection idle (no depth triggered)",
            )

    async def _dispatch_reflection(self, result: TickResult) -> None:
        depth = result.classified_depth
        if depth is None:
            return

        tick_id = result.tick_id
        db = self._db
        logger.info(
            "Dispatch reflection: depth=%s, tick=%s, bridge=%s, engine=%s",
            depth.value,
            tick_id[:8],
            self._cc_reflection_bridge is not None,
            self._reflection_engine is not None,
        )

        if self._reflection_engine is not None and depth == Depth.MICRO:
            # Check for critical operational signals that warrant LLM analysis.
            # Routine micro ticks are silent (counted for escalation cascade only).
            critical_active = any(
                s.value > 0 for s in result.signals if s.name in _MICRO_CRITICAL_SIGNALS
            ) or any(
                s.value >= _SENTINEL_ANOMALY_THRESHOLD
                for s in result.signals
                if s.name == "sentinel_activity"
            )

            if critical_active:
                # Anomaly path: full LLM reflection for genuine operational events
                ref_result = None
                try:
                    ref_result = await self._reflection_engine.reflect(depth, result, db=db)
                except Exception:
                    logger.exception("Micro anomaly reflection crashed for tick %s", tick_id)

                if ref_result and ref_result.success and self._event_bus:
                    try:
                        await self._event_bus.emit(
                            Subsystem.REFLECTION,
                            Severity.DEBUG,
                            "heartbeat",
                            "micro-reflection completed",
                        )
                    except Exception:
                        logger.warning("Failed to emit reflection heartbeat", exc_info=True)

                if ref_result and ref_result.success and ref_result.output and self._topic_manager:
                    micro = ref_result.output
                    try:
                        anomaly_flag = " [ANOMALY]" if micro.anomaly else ""
                        tags_str = ", ".join(micro.tags[:5]) if micro.tags else ""
                        text = (
                            f"<b>Micro Reflection</b>{anomaly_flag}\n\n"
                            f"{micro.summary}\n\n"
                            f"<i>Salience: {micro.salience:.2f}"
                            f"{f' | Tags: {tags_str}' if tags_str else ''}</i>"
                        )
                        await self._topic_manager.send_to_category("reflection_micro", text)
                        logger.info(
                            "Posted micro reflection to Telegram (tick=%s, salience=%.2f)",
                            tick_id[:8],
                            micro.salience,
                        )
                    except Exception:
                        logger.warning("Failed to post micro reflection to topic", exc_info=True)

                if (ref_result is None or not ref_result.success) and self._deferred_queue:
                    try:
                        await self._deferred_queue.enqueue(
                            work_type="reflection",
                            call_site_id="reflection_micro",
                            priority=30,
                            payload=json.dumps({"tick_id": tick_id, "depth": "Micro"}),
                            reason="reflection_failed",
                            staleness_policy="ttl",
                            staleness_ttl_s=RATE_LIMIT_DEFERRAL_TTL_S,
                        )
                    except Exception:
                        logger.warning("Failed to enqueue deferred reflection")
            else:
                logger.debug(
                    "Micro tick %s silent (no critical signals active)",
                    tick_id[:8],
                )
                # Idle alive-pulse: a calm tick correctly ran no reflection.
                # Emit a heartbeat so subsystem_heartbeats does not falsely
                # report reflection "dark" during legitimately quiet periods.
                # This fires ONLY on the silent path — a tick that ATTEMPTS and
                # fails a reflection does not pulse, so a real outage still ages
                # out and alarms.
                if self._event_bus:
                    with contextlib.suppress(Exception):
                        await self._event_bus.emit(
                            Subsystem.REFLECTION,
                            Severity.DEBUG,
                            "heartbeat",
                            "reflection idle (no critical signals)",
                        )

            # Always mark dispatched — cascade counting works on ticks
            try:
                await awareness_ticks.mark_dispatched(db, tick_id)
            except Exception:
                logger.warning("Failed to mark tick %s dispatched", tick_id[:8])
            return

        if (
            depth == Depth.LIGHT
            and self._cc_reflection_bridge is None
            and self._reflection_engine is not None
        ):
            try:
                await self._reflection_engine.reflect(depth, result, db=db)
                # Emit reflection heartbeat so subsystem_heartbeats doesn't
                # report overdue when only the API path fires.
                if self._event_bus:
                    with contextlib.suppress(Exception):
                        await self._event_bus.emit(
                            Subsystem.REFLECTION,
                            Severity.DEBUG,
                            "heartbeat",
                            "light-reflection completed (API)",
                        )
            except Exception:
                logger.exception("Light reflection fallback (API) failed for tick %s", tick_id)
                if self._deferred_queue:
                    try:
                        await self._deferred_queue.enqueue(
                            work_type="reflection",
                            call_site_id="reflection_light",
                            priority=30,
                            payload=json.dumps({"tick_id": tick_id, "depth": "Light"}),
                            reason="reflection_failed",
                            staleness_policy="ttl",
                            staleness_ttl_s=RATE_LIMIT_DEFERRAL_TTL_S,
                        )
                    except Exception:
                        logger.warning("Failed to enqueue deferred reflection")
            return

        if self._cc_reflection_bridge is not None and depth in (
            Depth.LIGHT,
            Depth.DEEP,
            Depth.STRATEGIC,
        ):
            try:
                ref_result = await self._cc_reflection_bridge.reflect(
                    depth,
                    result,
                    db=db,
                    escalation_source=result.escalation_source if depth == Depth.DEEP else None,
                )
                # Mark tick as dispatched only when the bridge confirmed
                # success.  Throttled / gate-blocked attempts (success=False)
                # leave dispatched=0 so the floor/ceiling checks don't count
                # them — preventing rate-limit cascades that block future
                # reflections for 48h+.
                if ref_result and ref_result.success:
                    try:
                        await awareness_ticks.mark_dispatched(db, tick_id)
                    except Exception:
                        logger.warning("Failed to mark tick %s dispatched", tick_id[:8])
                    # Emit reflection heartbeat so subsystem_heartbeats
                    # tracks Light/Deep/Strategic dispatches, not just
                    # micro-reflection anomaly ticks and weekly jobs.
                    if self._event_bus:
                        with contextlib.suppress(Exception):
                            await self._event_bus.emit(
                                Subsystem.REFLECTION,
                                Severity.DEBUG,
                                "heartbeat",
                                f"{depth.value.lower()}-reflection completed",
                            )
                # Fix 3B: resolve escalation AFTER successful dispatch
                if result.escalation_pending_id and depth == Depth.DEEP:
                    await self._resolve_escalation(result.escalation_pending_id, result.timestamp)
            except Exception:
                logger.exception("CC reflection failed for tick %s", tick_id)
                if result.escalation_pending_id:
                    logger.info(
                        "Escalation %s left pending (dispatch failed, will retry)",
                        result.escalation_pending_id,
                    )
                if self._deferred_queue:
                    try:
                        await self._deferred_queue.enqueue(
                            work_type="reflection",
                            call_site_id=f"reflection_{depth.value.lower()}",
                            priority=30,
                            payload=json.dumps({"tick_id": tick_id, "depth": depth.value}),
                            reason="reflection_failed",
                            staleness_policy="ttl",
                            staleness_ttl_s=RATE_LIMIT_DEFERRAL_TTL_S,
                        )
                    except Exception:
                        logger.warning("Failed to enqueue deferred reflection")

    async def _retry_deferred_if_pending(self, current_tick: TickResult) -> None:
        try:
            await self._retry_deferred_reflection(current_tick)
        except Exception:
            logger.warning("Deferred reflection retry failed", exc_info=True)

    async def _resume_approved_reflections(self) -> None:
        """Resume light/deep/strategic reflections whose approvals were granted.

        When a user approves a reflection's CC fallback via Telegram or
        dashboard, the awareness loop's scoring may never independently reach
        that depth's threshold again. This method checks for approved-but-
        unconsumed reflection approvals and dispatches them immediately.

        Light is included because its free API chain (dispatch=dual) can
        exhaust during a provider outage and escalate to the gated CC
        fallback; without a resume path the approved request would never run.
        """
        if not self._cc_reflection_bridge:
            return
        # The autonomous dispatcher is set on the reflection bridge, not
        # directly on the awareness loop. Access the gate via the bridge.
        dispatcher = getattr(self._cc_reflection_bridge, "_autonomous_dispatcher", None)
        if dispatcher is None:
            return
        gate = getattr(dispatcher, "approval_gate", None)
        if gate is None:
            return

        tick = self._last_tick_result
        if tick is None:
            return  # No tick yet — can't build reflection prompt

        # Explicit name→depth map (NOT a binary): each policy_id must resolve
        # to its own depth, otherwise an added name would mis-dispatch (e.g.
        # light running as an expensive STRATEGIC reflection).
        resumable_depths = {
            "deep": Depth.DEEP,
            "strategic": Depth.STRATEGIC,
            "light": Depth.LIGHT,
        }
        for depth_name, depth in resumable_depths.items():
            try:
                approved = await gate.find_recently_approved(
                    subsystem="reflection",
                    policy_id=f"reflection_{depth_name}",
                )
                if not approved:
                    continue
                # Atomic consume — prevents double-dispatch across ticks.
                # Must happen HERE, not inside route(), because skip_approval
                # bypasses the approval gate (and its mark_consumed call).
                consumed = await gate.mark_consumed(approved["id"])
                if not consumed:
                    continue  # Another tick already consumed it
                # Name the tick this actually runs against, and say plainly
                # that it is not the tick that asked. A resumed reflection is
                # dispatched with `self._last_tick_result` — the CURRENT tick —
                # so what a person approved and what runs are about different
                # moments. Per this method's own docstring the current tick is
                # the only one available (the loop's scoring may never reach
                # that depth again), NOT a freshness preference; either way the
                # gap was invisible, because the line named only the approval.
                #
                # The ORIGINATING tick is not recoverable. Nothing records it:
                # the approval context is built from a fixed key set with no
                # tick field, and the approval key deliberately excludes
                # per-invocation identity so recurring dispatches reuse one
                # pending row. So this states what is known, and what is not.
                logger.info(
                    "Resuming %s reflection from approval %s (approved %s) — "
                    "running against the current tick %s, NOT the tick that "
                    "requested it, which is not recorded",
                    depth_name,
                    approved["id"][:8],
                    _approval_age(approved.get("resolved_at")),
                    tick.tick_id[:8],
                )
                await self._cc_reflection_bridge.reflect(
                    depth,
                    tick,
                    db=self._db,
                    skip_approval=True,
                )
            except Exception:
                logger.error(
                    "Failed to resume %s reflection",
                    depth_name,
                    exc_info=True,
                )

    async def _resume_approved_sentinel_dispatches(self) -> None:
        """Converge a parked sentinel dispatch on its approval's REAL status.

        State-keyed: when the sentinel is AWAITING_*, the dispatcher looks
        up the exact pending request row and applies whatever actually
        happened to it — approved → resume, rejected → apply the rejection
        (24h pattern suppression + HEALTHY), expired/cancelled/missing →
        clear the park, no-pending-id-recorded → clear the inconsistent
        park. The previous implementation only scanned for approved rows,
        so a rejection was never delivered and the sentinel stayed parked
        forever (Gate 2 blocks all other dispatches while parked — this
        blinded the Sentinel for 26 days in June/July 2026). The old
        approved-row scan fallback was removed outright: for a park with no
        recorded pending id it consumed an approval whose id could never
        match, eating the user's decision while staying parked.
        """
        if self._sentinel is None:
            return
        if getattr(self._sentinel, "_approval_gate", None) is None:
            return

        from genesis.sentinel.state import SentinelState as _SS

        # Only resume if sentinel is actually waiting for an approval
        state = self._sentinel.state
        if state.state not in (_SS.AWAITING_DISPATCH_APPROVAL, _SS.AWAITING_ACTION_APPROVAL):
            return

        try:
            await self._sentinel.converge_pending_approval()
        except Exception:
            logger.error(
                "Failed to converge sentinel on pending approval",
                exc_info=True,
            )

    async def _retry_deferred_reflection(self, current_tick: TickResult) -> None:
        """Retry ONE deferred reflection per tick using current tick's fresh data.

        Rate-limited: one item per 5-min tick. On failure, attempts increment
        and the item stays pending. After 3 failed attempts, escalate via
        WARNING event (not silently discarded).
        """
        if not self._deferred_queue:
            return

        if self._stopping:
            logger.debug("Skipping deferred reflection retry — loop is stopping")
            return

        item = await self._deferred_queue.next_pending(work_type="reflection", max_priority=40)
        if not item:
            return

        item_id = item["id"]
        payload = json.loads(item.get("payload_json", "{}"))
        depth_str = payload.get("depth", "")

        try:
            depth = Depth(depth_str)
        except ValueError:
            logger.warning("Deferred reflection has invalid depth=%s, discarding", depth_str)
            await self._deferred_queue.mark_discarded(item_id, f"invalid depth: {depth_str}")
            return

        attempts = item.get("attempts", 0)
        await self._deferred_queue.mark_processing(item_id)
        logger.info(
            "Retrying deferred reflection: id=%s depth=%s attempt=%d",
            item_id,
            depth.value,
            attempts + 1,
        )

        try:
            if depth in (Depth.LIGHT, Depth.DEEP, Depth.STRATEGIC) and self._cc_reflection_bridge:
                result = await self._cc_reflection_bridge.reflect(depth, current_tick, db=self._db)
            elif self._reflection_engine:
                result = await self._reflection_engine.reflect(depth, current_tick, db=self._db)
            else:
                logger.warning(
                    "No reflection handler for depth=%s — leaving pending",
                    depth.value,
                )
                await self._deferred_queue.reset_to_pending(item_id)
                return

            if result.success:
                await self._deferred_queue.mark_completed(item_id)
                logger.info("Deferred reflection succeeded: id=%s depth=%s", item_id, depth.value)
            else:
                # Operational failure (rate limit, throttle, etc.) — reset for retry.
                # Don't count as a discard-worthy attempt; TTL handles expiry.
                await self._deferred_queue.reset_to_pending(item_id)
                logger.info(
                    "Deferred reflection not ready: id=%s depth=%s reason=%s — will retry",
                    item_id,
                    depth.value,
                    result.reason or "unknown",
                )
        except Exception:
            new_attempts = attempts + 1  # mark_processing already incremented in DB
            logger.warning(
                "Deferred reflection retry failed: id=%s depth=%s attempt=%d",
                item_id,
                depth.value,
                new_attempts,
                exc_info=True,
            )
            if new_attempts >= 3:
                await self._deferred_queue.mark_discarded(
                    item_id,
                    f"max attempts ({new_attempts}) exceeded — retry failed",
                )
                if self._event_bus:
                    await self._event_bus.emit(
                        Subsystem.AWARENESS,
                        Severity.WARNING,
                        "deferred.max_attempts",
                        f"Deferred {depth.value} reflection failed after {new_attempts} attempts",
                    )
            else:
                # Reset to pending so next tick can retry
                await self._deferred_queue.reset_to_pending(item_id)

    async def _resolve_escalation(self, pending_id: str, now: str) -> None:
        """Resolve a consumed escalation and record the cooldown marker."""
        from genesis.db.crud import observations

        try:
            await observations.resolve(
                self._db,
                pending_id,
                resolved_at=now,
                resolution_notes="Escalation consumed by deep reflection",
            )
            await observations.create(
                self._db,
                id=str(uuid.uuid4()),
                source="awareness_loop",
                type="light_escalation_resolved",
                content=f"Escalation {pending_id} consumed",
                priority="low",
                created_at=now,
            )
            logger.info("Escalation %s resolved after successful dispatch", pending_id)
        except Exception:
            logger.warning("Failed to resolve escalation %s", pending_id, exc_info=True)

    def set_resilience_state_machine(self, sm) -> None:
        """Inject resilience state machine after construction."""
        self._resilience_state_machine = sm

    def set_deferred_queue(self, dq) -> None:
        """Inject deferred queue after construction."""
        self._deferred_queue = dq

    def set_reflection_engine(self, engine) -> None:
        """Inject reflection engine after construction."""
        self._reflection_engine = engine

    def set_cc_reflection_bridge(self, bridge) -> None:
        """Inject CC reflection bridge after construction."""
        self._cc_reflection_bridge = bridge

    def set_topic_manager(self, manager) -> None:
        """Inject TopicManager for posting micro reflections to forum topics."""
        self._topic_manager = manager

    def set_guardian_watchdog(self, watchdog) -> None:
        """Inject Guardian watchdog for bidirectional host monitoring."""
        self._guardian_watchdog = watchdog

    def set_remediation_registry(self, registry) -> None:
        """Inject remediation registry for mechanical self-healing."""
        self._remediation_registry = registry

    def set_sentinel(self, sentinel) -> None:
        """Inject Sentinel dispatcher for autonomous fire alarm response."""
        self._sentinel = sentinel

    def set_credential_bridge(self, fn) -> None:
        """Inject credential bridge for Telegram credential propagation."""
        self._credential_bridge_fn = fn

    def set_cred_integrity_fn(self, fn) -> None:
        """Inject the credential-file integrity check + self-heal (per tick)."""
        self._cred_integrity_fn = fn

    def set_alert_queue_drainer(self, fn) -> None:
        """Inject the async container alert-queue drainer (per tick).

        ``fn`` is an awaitable that flushes ``~/.genesis/alerts/queue`` to
        Telegram via the outreach pipeline (F.3). Wired independently of the
        guardian, since shell-written alerts (watchgod/backup) are valuable
        guardian-or-not.
        """
        self._alert_queue_drainer_fn = fn

    def set_autonomous_cli_policy_exporter(self, fn) -> None:
        """Inject shared-mount exporter for effective autonomous CLI policy."""
        self._autonomous_cli_policy_export_fn = fn

    def set_briefing_writer(self, fn) -> None:
        """Inject dynamic briefing writer for Guardian context updates."""
        self._briefing_writer_fn = fn

    def set_findings_ingest(self, fn) -> None:
        """Inject Guardian findings ingest for reading diagnosis results."""
        self._findings_ingest_fn = fn

    def set_guardian_sent_log_ingest(self, fn) -> None:
        """Inject the per-tick pull of Guardian-sent alerts into telegram_messages."""
        self._guardian_sent_log_ingest_fn = fn

    def set_session_observer(self, fn) -> None:
        """Inject session observer processor for tool activity notes."""
        self._session_observer_fn = fn

    def replace_collectors(self, collectors: list) -> None:
        """Replace signal collectors (late-binding upgrade from stubs to real).

        WARNING: this is a **full replacement**, not a superset merge. Any
        collector produced by ``runtime/init/awareness.py::build_bootstrap_collectors``
        that should survive the swap MUST also be produced by
        ``runtime/init/learning.py::build_learning_collectors``. Otherwise it is
        silently dropped from the awareness loop and its signal stops being
        measured (the bug that dropped ``scheduled_job_health`` /
        ``scheduler_liveness`` for months).

        Invariant, enforced by ``tests/test_learning/test_extension_wiring.py``:
        the steady-state (learning) signal set is a SUPERSET of the bootstrap
        signal set, except for names in
        ``genesis.awareness.types.BOOTSTRAP_ONLY_SIGNALS`` (currently
        ``event_loop_latency``, a documented deferral). The learning set is
        additionally pinned to ``STEADY_STATE_SIGNALS``, which the j9
        signal-completeness metric scores against.
        """
        self._collectors = list(collectors)

    # GROUNDWORK(category-2-rhythms): add_rhythm(name, interval, callback)
    # GROUNDWORK(category-3-crons): add_cron(name, cron_expr, callback)
