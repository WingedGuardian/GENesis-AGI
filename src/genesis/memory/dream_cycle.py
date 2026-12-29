"""Dream cycle — retroactive episodic memory consolidation.

Sweeps the episodic_memory Qdrant collection, identifies clusters of
semantically near-duplicate memories, synthesizes each into a single canonical
memory via LLM, and soft-deletes the originals.  Analogy: the brain consolidates
episodic memories during sleep.

**Two cadences (weekly-cluster / daily-drain split):**
- ``run()`` — WEEKLY. Does the expensive full-collection scan + clustering (the
  ~3h cost) and the additive link/centrality layer, then persists a value-ranked
  worklist of the top clusters (``_persist_worklist``). It no longer synthesizes.
- ``run_synthesis_drain()`` — DAILY. Merges a bounded, value-ranked *slice* of
  that worklist (``DAILY_SYNTHESIS_BUDGET`` clusters/day), so provider load is
  spread across days instead of a single weekly spike. The low-value tail is
  dropped and re-ranked by the next weekly re-cluster (value-ranked, not
  exhaustive).

**Key design decisions:**
- Episodic only — knowledge_base excluded (low volume, upsert handles dedup)
- No time-based confidence decay — evidence-based changes only
- deprecated supplements invalid_at (independent dimensions)
- Merges are OFF by default (env ``GENESIS_DREAM_CYCLE_LIVE``); the additive
  link/centrality layer in ``run()`` runs regardless of merge mode (it is
  cheap non-destructive maintenance, not gated by dry-run)
- ``DAILY_SYNTHESIS_BUDGET`` cluster merges per daily drain slice
- Clusters > ``MAX_CLUSTER_SIZE`` flagged for manual review, not auto-merged
- Capacity breaker: the synthesis loop aborts after N consecutive provider
  exhaustions, so a run during a provider outage fails fast instead of grinding
  every cluster (bounds attempts, not just successes)

Spec: docs/superpowers/specs/2026-05-14-dream-cycle-design.md
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import sqlite3
import statistics
import uuid
from collections import Counter, defaultdict
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

    import aiosqlite
    from qdrant_client import QdrantClient

    from genesis.memory.store import MemoryStore
    from genesis.routing.router import Router

from genesis.memory._locks import memory_id_lock, write_memory_ids
from genesis.memory.adversarial_review import SynthesisBlockedError
from genesis.memory.provenance import RELAY_VOICE_SOURCE
from genesis.observability.failure_details import error_summary

logger = logging.getLogger(__name__)


# ── Configuration ────────────────────────────────────────────────────────

SIMILARITY_THRESHOLD: float = 0.87
MAX_CLUSTER_SIZE: int = 10
MAX_BUCKET_SIZE: int = 500
MIN_AVAILABLE_MB: int = 256
_YIELD_EVERY: int = 50  # yield to event loop every N search calls
CALL_SITE_ID: str = "dream_cycle_synthesis"
COLLECTION: str = "episodic_memory"
# Abort the synthesis loop after this many CONSECUTIVE provider-exhaustion
# failures. Prevents a run during a provider outage from grinding every cluster
# into a saturated chain (root cause of the 2026-06-14 near-total failure:
# the loop bounded successes, not attempts, so a degraded run attempted ~782
# clusters). Genuine quality blocks reset the streak.
_CAPACITY_ABORT_THRESHOLD: int = 5

# ── Weekly-cluster / daily-drain split ─────────────────────────────────────
# Destructive synthesis is no longer done in one weekly pass. The weekly run
# persists a value-ranked worklist; a daily drain job merges a bounded top-value
# slice, spreading provider load across days (see run_synthesis_drain).
WORKLIST_WORK_TYPE: str = "dream_synthesis_slice"
# Max clusters merged per daily drain (→ ~2 LLM calls each). Absolute cap so one
# slice can't exhaust providers at once — complements the reactive capacity
# breaker (a % would scale the budget UP on backlog-heavy weeks, the worst time).
DAILY_SYNTHESIS_BUDGET: int = 100
# Max top-value clusters the weekly pass persists. Kept under the deferred-work
# overflow alarm (resilience queue_overflow_threshold=1000) with headroom.
WORKLIST_CAP: int = 500
# Max times a capacity-failed drain slice is reset to pending before it is
# completed with a WARNING instead (no infinite retry). Bounds queue CLAIMS
# (deferred_work_queue.attempts, ++ on each claim_pending), so ~3 daily drains
# will re-attempt an outage-blocked slice before it is let go; the weekly
# re-cluster re-surfaces its members regardless (staleness_policy=DRAIN).
_SLICE_ATTEMPT_CAP: int = 3


class ProvidersExhaustedError(Exception):
    """A dream-cycle LLM call exhausted its entire provider chain — a capacity
    failure (not a logic error). Drives the capacity breaker; counted as a run
    error, distinct from a genuine quality block."""


class _CapacityBreaker:
    """Tracks consecutive provider-exhaustion failures and trips once the
    threshold is hit. Any progress (a success or a genuine quality block)
    resets the streak, so only sustained saturation aborts the run."""

    def __init__(self, threshold: int) -> None:
        self._threshold = threshold
        self._consecutive = 0

    def record_exhaustion(self) -> None:
        self._consecutive += 1

    def record_progress(self) -> None:
        self._consecutive = 0

    @property
    def tripped(self) -> bool:
        return self._consecutive >= self._threshold

# ── Union-Find ───────────────────────────────────────────────────────────


class _UnionFind:
    """Disjoint-set (union-find) with path compression and union by rank."""

    def __init__(self) -> None:
        self._parent: dict[str, str] = {}
        self._rank: dict[str, int] = {}

    def find(self, x: str) -> str:
        if x not in self._parent:
            self._parent[x] = x
            self._rank[x] = 0
        if self._parent[x] != x:
            self._parent[x] = self.find(self._parent[x])
        return self._parent[x]

    def union(self, x: str, y: str) -> None:
        rx, ry = self.find(x), self.find(y)
        if rx == ry:
            return
        if self._rank[rx] < self._rank[ry]:
            rx, ry = ry, rx
        self._parent[ry] = rx
        if self._rank[rx] == self._rank[ry]:
            self._rank[rx] += 1

    def components(self) -> dict[str, list[str]]:
        """Return {root: [members]} for all groups."""
        groups: dict[str, list[str]] = defaultdict(list)
        for x in self._parent:
            groups[self.find(x)].append(x)
        return groups


def _read_mem_available_mb() -> int | None:
    """Read MemAvailable from /proc/meminfo in MB.

    Returns None if unavailable (non-Linux).  Inlined to avoid importing
    the heavy ``genesis.observability.snapshots.infrastructure`` module.
    """
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024  # kB → MB
    except (OSError, ValueError, IndexError):
        pass
    return None


# ── Core ─────────────────────────────────────────────────────────────────


async def run(
    *,
    qdrant: QdrantClient,
    db: aiosqlite.Connection,
    router: Router,
    store: MemoryStore,
    dry_run: bool = True,
    similarity_threshold: float = SIMILARITY_THRESHOLD,
    progress: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Execute one WEEKLY dream cycle pass.

    Scans + clusters the episodic collection, runs the additive link/centrality
    layer, and persists a value-ranked synthesis worklist for the daily drain.
    Destructive synthesis/deprecate is NOT done here — it moved to
    ``run_synthesis_drain`` (bounded daily slices). ``dry_run`` still gates the
    Sprint-2 destructive phases (link repair, entity resolution). Returns a
    report dict with cluster counts, worklist-enqueue count, and any errors.

    ``progress`` is called on the event loop after each clustering and
    entity-resolution chunk in which more searches answered than failed, so
    the caller can tell a run that is working from one that is stuck or
    failing (#6092). It must not raise.
    """
    run_id = str(uuid.uuid4())
    # Synthesis-outcome keys (clusters_merged, memories_deprecated, breaker
    # state, …) live in run_synthesis_drain's report now — the weekly report
    # carries only clustering + worklist facts, so a permanent "0 merged" here
    # can't masquerade as a synthesis result.
    report: dict[str, Any] = {
        "run_id": run_id,
        "dry_run": dry_run,
        "threshold": similarity_threshold,
        "clusters_found": 0,
        "worklist_enqueued": 0,
        "oversize_flagged": 0,
        "errors": [],
    }

    # Phase 0 — Memory preflight
    avail_mb = _read_mem_available_mb()
    if avail_mb is not None and avail_mb < MIN_AVAILABLE_MB:
        report["aborted"] = f"low_memory ({avail_mb}MB < {MIN_AVAILABLE_MB}MB)"
        logger.error(
            "Dream cycle %s: aborting — only %dMB available (need %dMB)",
            run_id[:8], avail_mb, MIN_AVAILABLE_MB,
        )
        return report

    # Phase 1 — Scroll and group by (wing, room)
    buckets = await _scroll_and_group(qdrant)
    total_points = sum(len(pts) for pts in buckets.values())
    report["total_points"] = total_points
    report["buckets"] = len(buckets)
    logger.info(
        "Dream cycle %s: %d points across %d (wing,room) buckets",
        run_id[:8], total_points, len(buckets),
    )

    # Phase 2 — Cluster within each bucket (chunked for safety)
    from genesis.memory.entity_resolution import searches_failed

    all_clusters: list[list[dict]] = []
    clustering_failures: Counter[str] = Counter()
    bucket_sizes: dict[str, int] = {}
    for (wing, room), points in buckets.items():
        bucket_sizes[f"{wing}/{room}"] = len(points)
        if len(points) < 2:
            continue

        # Chunk large buckets to prevent I/O saturation.
        # Shuffling rotates chunk boundaries across weekly runs,
        # giving cross-chunk convergence over 2-3 cycles.
        if len(points) > MAX_BUCKET_SIZE:
            logger.info(
                "Bucket (%s, %s): %d points — splitting into %d chunks of %d",
                wing, room, len(points),
                -(-len(points) // MAX_BUCKET_SIZE),  # ceil division
                MAX_BUCKET_SIZE,
            )
            random.shuffle(points)

        for chunk_start in range(0, len(points), MAX_BUCKET_SIZE):
            chunk = points[chunk_start:chunk_start + MAX_BUCKET_SIZE]
            if len(chunk) < 2:
                continue
            failed_before = searches_failed(clustering_failures)
            answered: Counter[str] = Counter()
            clusters = await _cluster_bucket(
                qdrant, chunk, wing, room,
                threshold=similarity_threshold, failures=clustering_failures,
                answered=answered,
            )
            all_clusters.extend(clusters)
            failed = searches_failed(clustering_failures) - failed_before
            if progress is not None and answered["search"] > failed:
                progress()

    report["bucket_sizes"] = bucket_sizes
    report["clustering"] = {"failure_counts": dict(clustering_failures)}
    incomplete_worklist = bool(clustering_failures)

    report["clusters_found"] = len(all_clusters)
    logger.info("Dream cycle %s: found %d clusters", run_id[:8], len(all_clusters))

    # Always populate cluster report data (useful in both dry_run and live)
    report["cluster_sizes"] = _size_distribution(all_clusters)
    if dry_run:
        report["sample_clusters"] = _sample_clusters(all_clusters, n=5)

    # Phase 2b — Cross-wing similarity scan (detection only)
    # Finds memories that are similar across different wings. Creates links
    # but never merges or deprecates cross-wing. Runs in both dry_run and live.
    try:
        cross_wing, errors = await _cross_wing_scan(
            qdrant=qdrant, db=db, buckets=buckets, run_id=run_id,
        )
        report["cross_wing_findings"] = cross_wing
        report["cross_wing"] = {"failure_counts": errors}
        # Cross-wing links contribute to the activation scores used by the shield.
        incomplete_worklist |= bool(errors)
        if cross_wing:
            logger.info(
                "Dream cycle %s: %d cross-wing finding(s)",
                run_id[:8], len(cross_wing),
            )
    except Exception as exc:
        incomplete_worklist = True
        logger.warning("Cross-wing scan failed", exc_info=True)
        report["cross_wing_findings"] = []
        report["errors"].append({"phase": "cross_wing", "error": error_summary(exc)})
    finally:
        # A link insert that failed after its implicit BEGIN leaves the shared
        # connection holding the write lock, so the owned writers for the
        # worklist and centrality would wait on it until busy_timeout. Commit,
        # not rollback: a rollback would discard other tasks' pending statements.
        if db.in_transaction:
            try:
                await db.commit()
            except Exception:
                logger.warning(
                    "Dream cycle %s: settling the shared connection failed",
                    run_id[:8], exc_info=True,
                )

    # Phase 2c — Importance shield. Remove high-salience members (percentile
    # activation / centrality, or a confidence floor) from clusters BEFORE they
    # are enqueued, so the merge path never consolidates them away. Thresholds
    # are computed over the true (non-deprecated) population in `buckets` here
    # and frozen into each slice for the drain's live re-check. If the shield
    # fails, the prior worklist remains available with its original thresholds.
    shield_thresholds: dict[str, Any] | None = None
    shield_failed = False
    try:
        from genesis.memory import dream_shield

        flat_points = [p for pts in buckets.values() for p in pts]
        shield_state = await dream_shield.compute_shield_state(db, flat_points)
        all_clusters, shield_stats = dream_shield.apply_shield_to_clusters(
            all_clusters, shield_state,
        )
        if shield_state is not None:
            shield_thresholds = {
                "activation_threshold": shield_state.activation_threshold,
                "centrality_threshold": shield_state.centrality_threshold,
            }
        report["shield"] = {
            "enabled": shield_state is not None,
            "activation_threshold": (
                shield_state.activation_threshold if shield_state else None
            ),
            "centrality_threshold": (
                shield_state.centrality_threshold if shield_state else None
            ),
            "population": shield_state.population if shield_state else 0,
            **shield_stats,
        }
    except Exception as exc:
        incomplete_worklist = shield_failed = True
        report["errors"].append({"phase": "shield", "error": error_summary(exc)})
        report["shield"] = {"enabled": False, "error": str(exc)}
        logger.warning(
            "Dream cycle %s: importance shield failed: %s",
            run_id[:8], exc, exc_info=True,
        )

    # Phase 3 — Persist the value-ranked synthesis worklist for the daily drain.
    # Destructive synthesis/deprecate moved OUT of this weekly pass into
    # run_synthesis_drain (bounded daily slices). This enqueue runs in ALL modes:
    # clustering + worklist maintenance IS the weekly job; the merge decision is
    # gated on the drain side. A complete candidate list is authoritative,
    # even if it is empty. After an incomplete scan, the prior list is kept
    # only while it still has pending slices, or when the shield failed (an
    # unshielded list is unsafe). Otherwise the fresh ranked list is published
    # and flagged partial, so the drain is not left idle until the next week.
    # A failed count keeps the prior list. The count runs before the replace
    # transaction; the daily drain is scheduled hours after the weekly scan.
    keep_prior = shield_failed
    if incomplete_worklist and not keep_prior:
        from genesis.resilience.deferred_work import DeferredWorkQueue

        try:
            keep_prior = await DeferredWorkQueue(db).count_pending(WORKLIST_WORK_TYPE) > 0
        except Exception as exc:
            keep_prior = True
            report["errors"].append({"phase": "worklist_pending_count", "error": error_summary(exc)})
            logger.warning(
                "Dream cycle %s: pending worklist count failed", run_id[:8], exc_info=True,
            )
    if incomplete_worklist and keep_prior:
        report["worklist_preserved"] = True
        logger.warning(
            "Dream cycle %s: incomplete candidate scan — keeping prior worklist", run_id[:8],
        )
    else:
        if incomplete_worklist:
            report["worklist_partial"] = True
            logger.warning(
                "Dream cycle %s: incomplete candidate scan — no pending prior slices, "
                "publishing the partial worklist", run_id[:8],
            )
        try:
            worklist = await _persist_worklist(
                db, all_clusters, weekly_run_id=run_id, cap=WORKLIST_CAP,
                shield_thresholds=shield_thresholds,
            )
            report["worklist_enqueued"] = worklist["enqueued"]
            report["oversize_flagged"] = worklist["oversize_flagged"]
            if "writer_close_error" in worklist:
                # The batch committed and is visible; only the writer's close failed.
                report["errors"].append(
                    {"phase": "worklist_writer_close", "error": worklist["writer_close_error"]},
                )
        except Exception as exc:
            report["worklist_enqueued"] = None
            report["errors"].append({"phase": "worklist_persist", "error": error_summary(exc)})
            logger.warning(
                "Dream cycle %s: worklist persist failed: %s",
                run_id[:8], exc, exc_info=True,
            )

    # ── Sprint 2 phases (each handles dry_run internally) ──────────────

    phase_kwargs = dict(
        qdrant=qdrant, db=db, router=router, store=store,
        run_id=run_id, dry_run=dry_run,
    )

    # Phase 5 — Link repair
    try:
        from genesis.memory.dream_link_repair import run_link_repair

        report["link_repair"] = await run_link_repair(**phase_kwargs)
    except Exception as exc:
        report["errors"].append({"phase": "link_repair", "error": error_summary(exc)})
        logger.warning("Dream phase link_repair failed: %s", exc, exc_info=True)

    # Phase 6 — Entity resolution (dedup + contradiction detection).
    # The old "skip when synthesis aborted on capacity" guard is gone: synthesis
    # moved to run_synthesis_drain, so run() has no capacity signal to read.
    # Equivalent protection (provider probe or an internal breaker) lands with
    # the live flip (T2-D PR2 / FM-8); until then entity resolution is bounded
    # by its own MAX_ENTITY_CHECKS_PER_RUN cap and gated by dry_run.
    try:
        from genesis.memory.dream_entity_scan import run_entity_resolution

        report["entity_resolution"] = await run_entity_resolution(
            **phase_kwargs, buckets=buckets, progress=progress,
        )
    except Exception as exc:
        report["errors"].append({"phase": "entity_resolution", "error": error_summary(exc)})
        logger.warning("Dream phase entity_resolution failed: %s", exc, exc_info=True)

    # Phase 7 — Orphan detection
    try:
        from genesis.memory.dream_orphan_detection import run_orphan_detection

        report["orphan_detection"] = await run_orphan_detection(**phase_kwargs)
    except Exception as exc:
        report["errors"].append({"phase": "orphan_detection", "error": error_summary(exc)})
        logger.warning("Dream phase orphan_detection failed: %s", exc, exc_info=True)

    # Phase 8 — Centrality recomputation (runs even in dry_run)
    try:
        from genesis.memory.dream_centrality import run_centrality_recompute

        report["centrality"] = await run_centrality_recompute(**phase_kwargs)
    except Exception as exc:
        report["errors"].append({"phase": "centrality", "error": error_summary(exc)})
        logger.warning("Dream phase centrality failed: %s", exc, exc_info=True)

    return report


# ── Worklist persistence + daily synthesis drain ───────────────────────────


def _rank_and_cap_clusters(
    clusters: list[list[dict]], *, cap: int,
    max_cluster_size: int = MAX_CLUSTER_SIZE,
) -> list[list[dict]]:
    """Rank MERGEABLE clusters by VALUE (size desc = dedup payoff), top ``cap``.

    Clusters over ``max_cluster_size`` are excluded up front — synthesis skips
    them (manual-review territory), so enqueueing them would put unmergeable
    items at the TOP of a size-ranked worklist, wasting drain budget every week
    and making shadow "would merge" reports unfaithful to live behavior (FM-1).

    Size is the v1 value signal (matches the existing synthesis sort). The daily
    drain works this list top-down within its budget, so the highest-value merges
    happen first; the low-value tail is dropped and re-ranked next weekly cycle.
    (A similarity tiebreak is a deferred enhancement — the union edge-scores are
    computed during clustering but not currently retained past ``_cluster_bucket``.)
    """
    mergeable = [c for c in clusters if len(c) <= max_cluster_size]
    return sorted(mergeable, key=len, reverse=True)[:cap]


async def _persist_worklist(
    db: aiosqlite.Connection,
    clusters: list[list[dict]],
    *,
    weekly_run_id: str,
    cap: int = WORKLIST_CAP,
    shield_thresholds: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Persist the top-value clusters as the daily-drain worklist.

    Returns enqueued, oversize-flagged, and superseded counts on success, plus
    ``writer_close_error`` when the writer failed to close after its commit.

    ``shield_thresholds`` (when set) is frozen into each slice payload as a
    ``shield`` block, so the daily drain re-checks live members against the same
    activation/centrality bar the weekly pass used (catching salience that rose
    during the drain week). Absent it, slices carry no block — backward
    compatible with pre-shield rows.

    Replaces the prior non-processing ``dream_synthesis_slice`` rows in one
    transaction. Enqueues in value order under one priority so the drain
    processes higher-value slices first.
    Stores only member ids + (wing, room) + weekly_run_id; the drain re-fetches
    live payloads (rehydrate), so a stale snapshot can't merge deprecated members.
    Oversize clusters (> MAX_CLUSTER_SIZE) are never enqueued — flagged for
    manual review here instead (FM-1).
    """
    from genesis.resilience.deferred_work import MEMORY_OPS, DeferredWorkQueue

    oversize = [c for c in clusters if len(c) > MAX_CLUSTER_SIZE]
    for cluster in oversize:
        logger.info(
            "Dream cycle %s: cluster of %d in %s/%s exceeds MAX_CLUSTER_SIZE — "
            "flagged for manual review, not enqueued",
            weekly_run_id[:8], len(cluster),
            cluster[0].get("wing", "?"), cluster[0].get("room", "?"),
        )
    ranked = _rank_and_cap_clusters(clusters, cap=cap)

    payloads: list[str] = []
    for cluster in ranked:
        payload_dict: dict[str, Any] = {
            "member_ids": [item["id"] for item in cluster],
            "wing": cluster[0].get("wing", "general"),
            "room": cluster[0].get("room", "uncategorized"),
            "weekly_run_id": weekly_run_id,
            "value_score": len(cluster),
        }
        if shield_thresholds is not None:
            payload_dict["shield"] = shield_thresholds
        payloads.append(json.dumps(payload_dict))

    superseded, close_error = await DeferredWorkQueue(db).replace_worklist(
        WORKLIST_WORK_TYPE, priority=MEMORY_OPS, payloads=payloads,
        reason="dream_cycle weekly synthesis worklist",
    )
    enqueued = len(payloads)

    logger.info(
        "Dream cycle %s: worklist superseded %d prior, enqueued %d clusters, "
        "%d oversize flagged",
        weekly_run_id[:8], superseded, enqueued, len(oversize),
    )
    result: dict[str, Any] = {
        "enqueued": enqueued,
        "oversize_flagged": len(oversize),
        "superseded": superseded,
    }
    if close_error is not None:
        logger.warning(
            "Dream cycle %s: worklist committed, but its writer failed to close",
            weekly_run_id[:8], exc_info=close_error,
        )
        result["writer_close_error"] = error_summary(close_error)
    return result


def _rehydrate_cluster(
    qdrant: QdrantClient, member_ids: list[str], wing: str, room: str,
) -> list[dict]:
    """Re-fetch a persisted cluster's live members from Qdrant (one batch call).

    A worklist slice stores only ids; by drain time members may have been
    deprecated (by an earlier slice or entity resolution). Fetch current payloads,
    drop deprecated members, and return survivors in the shape
    ``_synthesize_and_deprecate`` consumes. The caller skips a cluster with < 2
    live members (nothing left to consolidate). Union-find components are disjoint,
    so a member belongs to exactly one cluster — no cross-cluster double-merge.

    Synchronous (call via ``asyncio.to_thread``). Deliberately does NOT swallow
    Qdrant errors: a genuinely-deleted point is simply absent from the batch
    result, while an unreachable Qdrant RAISES — the drain must not mistake an
    infrastructure outage for "members gone" and mass-discard the worklist (FM-2).
    """
    points = qdrant.retrieve(
        collection_name=COLLECTION,
        ids=member_ids,
        with_payload=True,
        with_vectors=False,
    )
    live: list[dict] = []
    for point in points:
        payload = point.payload or {}
        if payload.get("deprecated") is True:
            continue
        live.append({
            "id": str(point.id), "payload": payload,
            "wing": wing, "room": room,
        })
    return live


async def run_synthesis_drain(
    *,
    qdrant: QdrantClient,
    db: aiosqlite.Connection,
    router: Router,
    store: MemoryStore,
    budget: int = DAILY_SYNTHESIS_BUDGET,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Drain a bounded, value-ranked slice of the synthesis worklist (runs DAILY).

    Pulls up to ``budget`` clusters (highest-value first — the weekly pass enqueued
    them in value order), rehydrates each against live Qdrant, then:
      * SHADOW (``dry_run``) — exercises the full queue + rehydration lifecycle but
        performs NO LLM calls and NO memory mutations (reports what it WOULD merge).
      * LIVE — synthesizes+deprecates via the same capacity-breaker loop as the old
        weekly path (``_synthesize_clusters`` with ``max_merges=budget``).

    Slice disposition after synthesis:
      * merged / quality-blocked / non-capacity error / stale no-op → COMPLETED
        (the design is value-ranked, not exhaustive — a merged slice is done, and
        blocked/errored clusters re-surface in next week's re-cluster).
      * CAPACITY failure (provider chain exhausted, adversarial review exhausted,
        or a breaker-trip/budget cutoff that left the slice untried) → RESET to
        pending so a future drain retries it. This is the recovery net for
        cognition lost to a transient provider outage — the prior behavior
        completed these unconditionally and dropped the work. The
        ``_SLICE_ATTEMPT_CAP`` retry cap (complete-with-WARNING, no infinite
        retry) is charged ONLY to a slice that exhausts its OWN synthesis in a
        drain that did not abort on capacity — never to un-attempted slices, nor
        to any slice during a provider-outage abort (see the disposition loop).
      * infrastructure failure (Qdrant unreachable) aborts the drain WITHOUT
        consuming items — a preflight ping guards the start, and a mid-drain
        rehydrate error resets the in-flight item to pending (FM-2).
      * stale slice (<2 live members) is completed as a no-op, not discarded —
        discard implies failure on the dashboard errors view (FM-5).
    """
    from genesis.resilience.deferred_work import DeferredWorkQueue

    run_id = str(uuid.uuid4())
    report: dict[str, Any] = {
        "run_id": run_id, "dry_run": dry_run,
        "drained": 0, "stale_skipped": 0, "would_merge": 0,
        "clusters_merged": 0, "clusters_skipped_large": 0,
        "memories_deprecated": 0, "links_copied": 0, "adversarial_blocked": 0,
        "shrink_gate_blocked": 0, "rollback_flagged": False,
        "aborted_capacity": False, "aborted_infra": False, "errors": [],
        # Importance-shield drain re-check (see dream_shield.shield_filter_live):
        #  - shield_members_skipped: individual members removed from clusters
        #  - shield_skipped: clusters completed as no-op because shielding left
        #    <2 mergeable members (distinct from stale_skipped)
        #  - shield_missing_thresholds: slices with no frozen shield block while
        #    the shield is enabled (older slices or slices enqueued while
        #    the shield was disabled) — must reach 0 before the live-merge flip
        "shield_members_skipped": 0, "shield_skipped": 0,
        "shield_missing_thresholds": 0,
        # Capacity-recovery lifecycle (see the per-slice completion loop below):
        #  - slices_reset: capacity-failed/unattempted slices put back to pending
        #    for a future drain (recoverable lost work — the FM this PR closes)
        #  - slices_capped: slices that hit _SLICE_ATTEMPT_CAP and were completed
        #    with a WARNING instead of retried again (no infinite retry)
        "slices_reset": 0, "slices_capped": 0,
    }

    # Preflight: don't consume the worklist when Qdrant is unreachable — a dead
    # Qdrant makes every member look "gone" and would mass-discard the week's
    # top-value slices as stale (FM-2).
    try:
        await asyncio.to_thread(qdrant.get_collection, COLLECTION)
    except Exception as exc:
        report["aborted_infra"] = True
        report["errors"].append({"phase": "preflight", "error": str(exc)})
        logger.warning(
            "Dream drain %s: Qdrant preflight failed — aborting without "
            "consuming worklist: %s", run_id[:8], exc,
        )
        return report

    queue = DeferredWorkQueue(db)
    pending: list[tuple[dict, list[dict]]] = []
    for _ in range(budget):
        item = await queue.next_pending(work_type=WORKLIST_WORK_TYPE)
        if item is None:
            break
        if not await queue.claim_pending(item["id"]):
            # A replacement or another drain won after this row was selected.
            continue
        try:
            payload = json.loads(item["payload_json"])
        except Exception as exc:
            await queue.mark_discarded(item["id"], f"corrupt payload: {exc}")
            report["errors"].append({"phase": "payload", "error": str(exc)})
            continue
        try:
            cluster = await asyncio.to_thread(
                _rehydrate_cluster,
                qdrant,
                payload.get("member_ids", []),
                payload.get("wing", "general"),
                payload.get("room", "uncategorized"),
            )
        except Exception as exc:
            # Infrastructure error mid-drain (Qdrant died after preflight):
            # put the item back and stop — never discard on infra failure.
            await queue.reset_to_pending(item["id"])
            report["aborted_infra"] = True
            report["errors"].append({"phase": "rehydrate", "error": str(exc)})
            logger.warning(
                "Dream drain %s: rehydrate infra error — item reset to "
                "pending, aborting drain: %s", run_id[:8], exc,
            )
            break
        report["drained"] += 1

        # Importance-shield re-check against the FROZEN thresholds in the slice.
        # A member whose salience rose during the drain week (e.g. retrieved
        # more) is removed here even though it passed at enqueue. Enable state
        # is read LIVE inside shield_filter_live, so an operator can disable the
        # shield mid-week. Older slices and slices made with the shield
        # disabled can lack thresholds. Count these when the shield is enabled:
        # this counter must be 0 before the live flip.
        from genesis.memory import dream_shield, dream_shield_config

        shield_block = payload.get("shield")
        n_shielded = 0
        if shield_block is not None:
            cluster, n_shielded = await dream_shield.shield_filter_live(
                db, cluster,
                activation_threshold=shield_block.get("activation_threshold"),
                centrality_threshold=shield_block.get("centrality_threshold"),
            )
            report["shield_members_skipped"] += n_shielded
        elif dream_shield_config.shield_enabled():
            report["shield_missing_thresholds"] += 1

        if len(cluster) < 2:
            # <2 mergeable members: a normal lifecycle no-op — completed, so it
            # doesn't surface on the dashboard errors view (FM-5). Attribute the
            # skip to the shield when shielding caused the shrink, else to
            # staleness (members deprecated since Sunday).
            await queue.mark_completed(item["id"])
            if n_shielded > 0:
                report["shield_skipped"] += 1
                logger.info(
                    "Dream drain %s: slice shielded below 2 members — completed "
                    "as no-op", run_id[:8],
                )
            else:
                report["stale_skipped"] += 1
                logger.info(
                    "Dream drain %s: slice stale (<2 live members) — completed "
                    "as no-op", run_id[:8],
                )
            continue
        pending.append((item, cluster))

    if dry_run:
        for item, cluster in pending:
            report["would_merge"] += 1
            logger.info(
                "Dream drain %s SHADOW: would merge cluster of %d (%s/%s)",
                run_id[:8], len(cluster),
                cluster[0].get("wing", "?"), cluster[0].get("room", "?"),
            )
            await queue.mark_completed(item["id"])
    elif pending:
        outcomes = await _synthesize_clusters(
            [c for _, c in pending],
            run_id=run_id, qdrant=qdrant, db=db, router=router, store=store,
            max_merges=budget, max_cluster_size=MAX_CLUSTER_SIZE, report=report,
        )
        # Per-slice disposition. Capacity failures are RECOVERABLE — reset to
        # pending so a future drain retries. Everything else — merged,
        # quality-blocked, non-capacity error — is completed, matching the
        # value-ranked "attempted once, then re-cluster" design.
        #
        # The retry cap is charged ONLY to a slice that genuinely got an LLM
        # attempt and exhausted in a drain that did NOT hit a global capacity
        # abort — i.e. a slice that keeps failing its OWN synthesis while the
        # system is otherwise healthy (a poison slice). It is deliberately NOT
        # charged to:
        #   * "unattempted" slices — the breaker tripped (or budget cut off)
        #     before they got an LLM call, yet the claim already bumped their
        #     attempts; charging them would drop never-tried work (during an
        #     outage the breaker lets only ~_CAPACITY_ABORT_THRESHOLD slices
        #     through per drain, so the rest would hit the cap in 3 outage days
        #     and recreate the cognition-loss this fix prevents), and
        #   * ANY slice when the whole drain aborted on capacity — those
        #     failures are systemic (provider outage), not slice-specific.
        # Un-capped slices survive to the next drain; the weekly supersede()
        # replaces the worklist wholesale, so they can't accumulate forever.
        capacity_abort = report["aborted_capacity"]
        for (item, _cluster), outcome in zip(pending, outcomes, strict=True):
            if outcome not in ("exhausted", "unattempted"):
                await queue.mark_completed(item["id"])
                continue
            # attempts was bumped by the claim_pending call above, so
            # item["attempts"] (pre-claim) + 1 is this drain's claim number.
            attempt_no = item["attempts"] + 1
            charge_cap = outcome == "exhausted" and not capacity_abort
            if charge_cap and attempt_no >= _SLICE_ATTEMPT_CAP:
                report["slices_capped"] += 1
                logger.warning(
                    "Dream drain %s: slice %s exhausted its own synthesis on "
                    "attempt %d (cap %d) — completing without further retry; "
                    "members re-surface in next week's re-cluster.",
                    run_id[:8], item["id"][:8], attempt_no, _SLICE_ATTEMPT_CAP,
                )
                await queue.mark_completed(item["id"])
            else:
                report["slices_reset"] += 1
                logger.info(
                    "Dream drain %s: slice %s capacity-failed (%s) on attempt "
                    "%d — reset to pending for retry.",
                    run_id[:8], item["id"][:8], outcome, attempt_no,
                )
                await queue.reset_to_pending(item["id"])

    logger.info(
        "Dream drain %s (%s): drained=%d stale=%d would_merge=%d merged=%d deprecated=%d",
        run_id[:8], "SHADOW" if dry_run else "LIVE",
        report["drained"], report["stale_skipped"], report["would_merge"],
        report["clusters_merged"], report["memories_deprecated"],
    )
    return report


# ── Phase 1: Scroll and Group ────────────────────────────────────────────


def _scroll_and_group_sync(
    qdrant: QdrantClient,
) -> dict[tuple[str, str], list[dict]]:
    """Scroll all episodic_memory points, group by (wing, room).

    Synchronous — runs in a thread pool via ``_scroll_and_group()`` so
    the blocking Qdrant I/O never starves the async event loop.

    Skips already-deprecated points.
    """
    from genesis.qdrant.collections import scroll_points

    buckets: dict[tuple[str, str], list[dict]] = defaultdict(list)
    offset: str | None = None

    while True:
        points, next_offset = scroll_points(
            qdrant, collection=COLLECTION, limit=1000, offset=offset,
        )
        for point in points:
            payload = point.get("payload", {})
            # Skip already-deprecated memories
            if payload.get("deprecated") is True or payload.get("source_pipeline") == RELAY_VOICE_SOURCE:
                continue
            wing = payload.get("wing") or "general"
            room = payload.get("room") or "uncategorized"
            buckets[(wing, room)].append({
                "id": point["id"],
                "payload": payload,
            })

        if next_offset is None or not points:
            break
        offset = next_offset

    return buckets


async def _scroll_and_group(
    qdrant: QdrantClient,
) -> dict[tuple[str, str], list[dict]]:
    """Async wrapper — offloads blocking Qdrant scroll I/O to thread pool."""
    return await asyncio.to_thread(_scroll_and_group_sync, qdrant)


async def _cross_wing_scan(
    *,
    qdrant: QdrantClient,
    db: aiosqlite.Connection,
    buckets: dict[tuple[str, str], list[dict]],
    run_id: str,
    top_n_per_wing: int = 20,
    similarity_threshold: float = 0.90,
) -> tuple[list[dict], dict[str, int]]:
    """Scan for similar memories across different wings.

    Takes the top-N highest-confidence memories from each wing and searches
    for cross-wing matches via Qdrant similarity search. Creates links for
    findings but never merges or deprecates.

    Returns the findings and item failure counts for the report.
    """
    from genesis.qdrant.collections import search as qdrant_search

    # Group points by wing (collapse rooms within each wing)
    wing_points: dict[str, list[dict]] = defaultdict(list)
    for (_wing, _room), points in buckets.items():
        wing_points[_wing].extend(points)

    wings = list(wing_points.keys())
    if len(wings) < 2:
        return [], {}

    # Take top-N per wing by confidence
    wing_top: dict[str, list[dict]] = {}
    for wing, points in wing_points.items():
        sorted_pts = sorted(
            points,
            key=lambda p: p.get("payload", {}).get("confidence", 0.0),
            reverse=True,
        )
        wing_top[wing] = sorted_pts[:top_n_per_wing]

    # Get vectors for the points used as queries; the last wing is only searched.
    all_top_ids = [p["id"] for wing in wings[:-1] for p in wing_top[wing]]
    errors: Counter[str] = Counter()
    vectors = await asyncio.to_thread(
        _batch_get_vectors, qdrant, all_top_ids, failures=errors,
    )

    findings: list[dict] = []
    link_count = 0

    for i, wing_a in enumerate(wings):
        for wing_b in wings[i + 1:]:
            # Search wing_b for memories similar to wing_a's top memories
            for point in wing_top.get(wing_a, []):
                vec = vectors.get(point["id"])
                if not vec:
                    continue

                try:
                    hits = await asyncio.to_thread(
                        qdrant_search,
                        qdrant,
                        collection=COLLECTION,
                        query_vector=vec,
                        limit=5,
                        wing=wing_b,
                    )
                except Exception as exc:
                    errors[f"search/{type(exc).__name__}"] += 1
                    continue

                for hit in hits:
                    score = hit.get("score", 0.0)
                    if score < similarity_threshold:
                        continue

                    content_a = point.get("payload", {}).get("content", "")[:200]
                    content_b = hit.get("payload", {}).get("content", "")[:200]

                    # Cosine similarity alone cannot detect contradiction —
                    # high cosine means similar, not contradictory. Use
                    # related_to for all cross-wing findings. Contradiction
                    # detection would require an LLM semantic check.
                    link_type = "related_to"

                    # Create link between cross-wing memories (skip if exists)
                    try:
                        from genesis.db.crud import memory_links
                        # Check for existing link to avoid UNIQUE constraint
                        # failures on subsequent runs
                        existing = await db.execute(
                            "SELECT 1 FROM memory_links "
                            "WHERE source_id = ? AND target_id = ? LIMIT 1",
                            (point["id"], hit["id"]),
                        )
                        if not await existing.fetchone():
                            await memory_links.create(
                                db,
                                source_id=point["id"],
                                target_id=hit["id"],
                                link_type=link_type,
                                strength=round(score, 4),
                                created_at=datetime.now(UTC).isoformat(),
                            )
                            link_count += 1
                    except Exception as exc:
                        if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY:
                            errors[f"link/{type(exc).__name__}"] += 1

                    findings.append({
                        "wing_a": wing_a,
                        "wing_b": wing_b,
                        "memory_a": point["id"][:8],
                        "memory_b": hit["id"][:8],
                        "cosine": round(score, 3),
                        "link_type": link_type,
                        "content_a_preview": content_a,
                        "content_b_preview": content_b,
                    })

    if link_count:
        try:
            from genesis.memory.graph import invalidate_graph_cache
            invalidate_graph_cache()
        except Exception:
            pass

    return findings, dict(errors)



# ── Phase 2: Cluster ────────────────────────────────────────────────────


def _cluster_bucket_sync(
    qdrant: QdrantClient,
    points: list[dict],
    wing: str,
    room: str,
    *,
    threshold: float,
    failures: Counter[str] | None = None,
    answered: Counter[str] | None = None,
) -> list[list[dict]]:
    """Find connected components of similar memories within a (wing, room) bucket.

    Synchronous — runs in a thread pool via ``_cluster_bucket()`` so the
    blocking Qdrant search I/O never starves the async event loop.

    For each point, searches Qdrant for neighbors above threshold,
    then extracts connected components via union-find. ``answered["search"]``
    counts the searches that returned, so the caller can tell a working chunk
    from one whose searches failed.
    """
    from genesis.qdrant.collections import search

    uf = _UnionFind()
    point_map = {p["id"]: p for p in points}

    # Batch-retrieve all vectors for this bucket in one call
    # (avoids N sync blocking calls to Qdrant)
    vector_map = _batch_get_vectors(qdrant, [p["id"] for p in points], failures=failures)

    # Build similarity graph
    n_points = len(points)
    for idx, point in enumerate(points):
        pid = point["id"]
        vec = vector_map.get(pid)
        if not vec:
            continue
        try:
            neighbors = search(
                qdrant,
                collection=COLLECTION,
                query_vector=vec,
                limit=20,
                wing=wing,
                room=room,
            )
        except Exception as exc:
            if failures is not None:
                failures[f"search/{type(exc).__name__}"] += 1
            logger.debug("Could not search neighbors for %s", pid)
            continue
        if answered is not None:
            answered["search"] += 1

        for neighbor in neighbors:
            nid = neighbor["id"]
            score = neighbor["score"]
            if nid == pid:
                continue
            if nid not in point_map:
                continue  # Different bucket or deprecated
            if score >= threshold:
                uf.union(pid, nid)

        if (idx + 1) % 100 == 0:
            logger.info(
                "Bucket (%s, %s): searched %d/%d points",
                wing, room, idx + 1, n_points,
            )

    # Extract components with >= 2 members
    clusters: list[list[dict]] = []
    for _root, members in uf.components().items():
        if len(members) >= 2:
            cluster = [point_map[m] for m in members if m in point_map]
            if len(cluster) >= 2:
                # Tag wing/room for downstream use
                for item in cluster:
                    item["wing"] = wing
                    item["room"] = room
                clusters.append(cluster)

    return clusters


async def _cluster_bucket(
    qdrant: QdrantClient,
    points: list[dict],
    wing: str,
    room: str,
    *,
    threshold: float,
    failures: Counter[str] | None = None,
    answered: Counter[str] | None = None,
) -> list[list[dict]]:
    """Async wrapper — offloads blocking Qdrant search I/O to thread pool."""
    return await asyncio.to_thread(
        _cluster_bucket_sync, qdrant, points, wing, room,
        threshold=threshold, failures=failures, answered=answered,
    )


def _batch_get_vectors(
    qdrant: QdrantClient, point_ids: list[str], *, failures: Counter[str] | None = None,
) -> dict[str, list[float]]:
    """Batch-retrieve vectors — delegates to shared Qdrant utility."""
    from genesis.qdrant.collections import batch_retrieve_vectors

    return batch_retrieve_vectors(
        qdrant, point_ids, collection=COLLECTION, failures=failures, count_missing=True,
    )


def _get_vector(qdrant: QdrantClient, point_id: str) -> list[float]:
    """Retrieve a single point's vector from Qdrant (used by tests)."""
    result = qdrant.retrieve(
        collection_name=COLLECTION,
        ids=[point_id],
        with_vectors=True,
    )
    if not result:
        raise ValueError(f"Point {point_id} not found in {COLLECTION}")
    return result[0].vector


# ── Phase 3+4: Synthesize and Deprecate ──────────────────────────────────


async def _synthesize_clusters(
    all_clusters: list[list[dict]],
    *,
    run_id: str,
    qdrant: QdrantClient,
    db: aiosqlite.Connection,
    router: Router,
    store: MemoryStore,
    max_merges: int,
    max_cluster_size: int,
    report: dict[str, Any],
) -> list[str]:
    """Synthesize/deprecate clusters with a capacity breaker (mutates report).

    Aborts early (``report['aborted_capacity']=True``) after
    ``_CAPACITY_ABORT_THRESHOLD`` CONSECUTIVE provider-exhaustion failures, so a
    run during a provider outage fails fast instead of grinding every cluster
    into a saturated chain. Genuine quality blocks reset the streak and never
    trip the breaker.

    Returns a per-cluster outcome list ALIGNED TO ``all_clusters`` input order
    (not attempt order) so the drain can decide each slice's queue disposition:
    ``"merged"`` | ``"blocked"`` (quality gate — permanent for this cluster) |
    ``"exhausted"`` (capacity failure — recoverable, reset for retry) |
    ``"error"`` (non-capacity error — re-cluster next week) |
    ``"skipped_large"`` (permanent) | ``"unattempted"`` (breaker trip or
    max_merges cutoff left this cluster untried — recoverable, reset).
    """
    # Attempt biggest-first (post-rehydration size is the fresher value signal
    # than the enqueue-time rank), but record outcomes by ORIGINAL index so the
    # caller can map each result back to its worklist slice — synthesis is not
    # slice-aware, so the drain owns the queue disposition.
    order = sorted(
        range(len(all_clusters)), key=lambda i: len(all_clusters[i]), reverse=True
    )
    outcomes: list[str] = ["unattempted"] * len(all_clusters)
    merged = 0
    breaker = _CapacityBreaker(_CAPACITY_ABORT_THRESHOLD)

    for idx in order:
        cluster = all_clusters[idx]
        if merged >= max_merges:
            break

        if breaker.tripped:
            report["aborted_capacity"] = True
            logger.error(
                "Dream cycle %s: aborting synthesis — provider chains exhausted "
                "(%d consecutive). Deferring remaining clusters to a future run.",
                run_id[:8], _CAPACITY_ABORT_THRESHOLD,
            )
            break

        if len(cluster) > max_cluster_size:
            report["clusters_skipped_large"] += 1
            outcomes[idx] = "skipped_large"
            logger.info(
                "Dream cycle %s: skipping cluster of %d in %s/%s (too large)",
                run_id[:8], len(cluster),
                cluster[0].get("wing", "?"), cluster[0].get("room", "?"),
            )
            continue

        try:
            result = await _synthesize_and_deprecate(
                cluster=cluster,
                run_id=run_id,
                qdrant=qdrant,
                db=db,
                router=router,
                store=store,
            )
            merged += 1
            report["memories_deprecated"] += result["deprecated_count"]
            report["links_copied"] = (
                report.get("links_copied", 0) + result.get("links_copied", 0)
            )
            breaker.record_progress()
            outcomes[idx] = "merged"
        except SynthesisBlockedError as exc:
            # Adversarial review or shrink gate blocked this cluster.
            if exc.exhausted:
                # Block caused by provider exhaustion (capacity), not quality —
                # recoverable, so the drain retries this slice.
                report["adversarial_blocked"] += 1
                breaker.record_exhaustion()
                outcomes[idx] = "exhausted"
            else:
                # Genuine quality gate working as intended — resets the breaker.
                # Permanent for this cluster; the slice is completed (re-cluster
                # next week may reshape it).
                if "catastrophic shrink" in str(exc):
                    report["shrink_gate_blocked"] += 1
                else:
                    report["adversarial_blocked"] += 1
                breaker.record_progress()
                outcomes[idx] = "blocked"
            logger.info(
                "Dream cycle %s: cluster of %d blocked: %s",
                run_id[:8], len(cluster), exc,
            )
        except ProvidersExhaustedError as exc:
            report["errors"].append({
                "cluster_size": len(cluster),
                "error": str(exc),
            })
            breaker.record_exhaustion()
            outcomes[idx] = "exhausted"
            logger.warning(
                "Dream cycle %s: synthesis exhausted for cluster of %d: %s",
                run_id[:8], len(cluster), exc,
            )
        except Exception as exc:
            # Non-capacity error — record it but do NOT trip the capacity breaker.
            report["errors"].append({
                "cluster_size": len(cluster),
                "error": str(exc),
            })
            breaker.record_progress()
            outcomes[idx] = "error"
            logger.warning(
                "Dream cycle %s: synthesis failed for cluster of %d: %s",
                run_id[:8], len(cluster), exc, exc_info=True,
            )

    report["clusters_merged"] = merged
    logger.info(
        "Dream cycle %s: merged %d clusters, deprecated %d memories, %d errors",
        run_id[:8], merged, report["memories_deprecated"], len(report["errors"]),
    )

    # ── Rollback flagging ──
    # If >50% of synthesis attempts were blocked, flag for manual review.
    # Skip when we aborted on capacity — the abort is the signal, and a small
    # "all blocked" count from an early abort is not a quality problem.
    if not report["aborted_capacity"]:
        total_blocked = report["adversarial_blocked"] + report["shrink_gate_blocked"]
        total_attempted = merged + total_blocked
        if total_attempted > 0 and (total_blocked / total_attempted) > 0.50:
            report["rollback_flagged"] = True
            logger.critical(
                "Dream cycle %s: %.0f%% of syntheses blocked (%d/%d). "
                "Manual review recommended. Run rollback('%s') if needed.",
                run_id[:8], (total_blocked / total_attempted) * 100,
                total_blocked, total_attempted, run_id,
            )

    return outcomes


async def _synthesize_and_deprecate(
    *,
    cluster: list[dict],
    run_id: str,
    qdrant: QdrantClient,
    db: aiosqlite.Connection,
    router: Router,
    store: MemoryStore,
) -> dict[str, Any]:
    """Synthesize a cluster into one canonical memory, deprecate originals."""
    from genesis.db.crud import memory as memory_crud

    wing = cluster[0]["wing"]
    room = cluster[0]["room"]

    # Members come from Qdrant's payload; SQLite is the truth. A member SQLite
    # already retired (an explicit supersede whose Qdrant mirror failed, an
    # adjudication, an earlier run) must not have its text folded into a new
    # live memory, so it leaves the cluster before the LLM sees it.
    ids = [item["id"] for item in cluster]
    from genesis.db.crud.memory import relay_voice_by_ids

    if await relay_voice_by_ids(db, ids):
        raise SynthesisBlockedError(error="Relayed voice observations retain their original attribution")
    marks = ",".join("?" * len(ids))
    retired = {
        row[0]
        for row in await db.execute_fetchall(
            f"SELECT memory_id FROM memory_metadata "  # noqa: S608 - placeholders only
            f"WHERE deprecated = 1 AND memory_id IN ({marks})",
            ids,
        )
    }
    if retired:
        from genesis.qdrant.collections import update_payload

        # They reached us live in Qdrant: a failed earlier mirror. Re-assert
        # only the flag; their successor and run stay as SQLite records them.
        for mid in retired:
            async with memory_id_lock(mid):
                meta = await memory_crud.get_metadata(db, mid)
                if meta and meta["deprecated"]:
                    update_payload(
                        qdrant, collection=COLLECTION, point_id=mid, payload={"deprecated": True},
                    )
        cluster = [item for item in cluster if item["id"] not in retired]
        if len(cluster) < 2:
            raise SynthesisBlockedError(
                error=f"{len(retired)} member(s) already retired in SQLite; "
                f"{len(cluster)} live left",
            )
    original_ids = [item["id"] for item in cluster]

    # Build synthesis prompt
    prompt = _build_synthesis_prompt(cluster, wing, room)
    messages = [{"role": "user", "content": prompt}]

    # LLM synthesis via router. suppress_dead_letter: dream-cycle ops re-cluster
    # fresh each run, so dead-lettering exhausted syntheses is pointless and
    # floods the queue (it tripled the backlog on 2026-06-14).
    result = await router.route_call(CALL_SITE_ID, messages, suppress_dead_letter=True)
    if not result.success:
        raise ProvidersExhaustedError(f"LLM synthesis failed: {result.error}")

    synthesis = _parse_synthesis_response(result.content, wing, room)

    # ── Adversarial review ──
    # A different-provider LLM reviews the synthesis for information loss.
    # Fail-safe: if review fails or errors, block this cluster.
    from genesis.memory.adversarial_review import check_synthesis_faithfulness
    adversarial_verdict = await check_synthesis_faithfulness(
        router=router,
        originals=[
            {"content": item["payload"].get("content", ""),
             "confidence": item["payload"].get("confidence", 0.5)}
            for item in cluster
        ],
        synthesis_text=synthesis.get("content", ""),
    )
    if not adversarial_verdict.passed:
        raise SynthesisBlockedError(
            missing=adversarial_verdict.missing,
            error=adversarial_verdict.error,
            exhausted=adversarial_verdict.exhausted,
        )

    # ── Catastrophic-shrink gate ──
    # Block synthesis if it's <50% the combined length of originals.
    originals_length = sum(
        len(item["payload"].get("content", "")) for item in cluster
    )
    synthesis_length = len(synthesis.get("content", ""))
    if originals_length > 0 and synthesis_length < originals_length * 0.5:
        raise SynthesisBlockedError(
            error=(
                f"catastrophic shrink: synthesis {synthesis_length} chars "
                f"vs originals {originals_length} chars "
                f"({synthesis_length / originals_length:.0%})"
            ),
        )

    # Merge tags from originals + synthesis
    all_tags = set()
    for item in cluster:
        for tag in item["payload"].get("tags", []):
            if tag != "deprecated":
                all_tags.add(tag)
    for tag in synthesis.get("tags", []):
        all_tags.add(tag)
    all_tags.add("synthesized")
    all_tags.add(f"dream_cycle_run_id:{run_id}")

    # Store synthesized memory via MemoryStore.
    # Use median confidence with a ceiling to prevent confidence inflation
    # through consolidation cycles. max() lets a single high-confidence
    # memory inflate the synthesis; median is resistant to outliers.
    # Ceiling prevents unbounded growth across dream cycle runs.
    source_confidences = [
        item["payload"].get("confidence", 0.5)
        for item in cluster
    ]
    median_confidence = statistics.median(source_confidences)
    _CONFIDENCE_CEILING = 0.85

    # store_reporting_creation, not store(): rollback COMPENSATES for this write
    # by hard-deleting the synthesis, so it must know whether the id is new.
    new_memory_id, created = await store.store_reporting_creation(
        synthesis["content"],
        source="dream_cycle",
        memory_type="episodic",
        tags=sorted(all_tags),
        confidence=min(median_confidence, _CONFIDENCE_CEILING),
        source_pipeline="dream_cycle",
        wing=synthesis.get("wing", wing),
        room=synthesis.get("room", room),
        auto_link=False,  # We create provenance links explicitly below
    )

    # Exact-content dedup handed back an EXISTING memory (one of this cluster's
    # originals, an earlier synthesis, or anything else). Every write below
    # would then go wrong: it would be stamped as this run's synthesis, which
    # rollback HARD-DELETES, and the originals would point at a memory this run
    # did not create (or, for an original, at themselves). The dedup is a pure
    # read, so blocking here leaves nothing behind.
    if not created:
        raise SynthesisBlockedError(
            error=f"synthesis deduplicated onto existing memory {new_memory_id[:8]}",
        )

    async def publish() -> tuple[int, int]:
        from genesis.memory.delete_tombstones import has_open_tombstone

        meta = await memory_crud.get_metadata(db, new_memory_id)
        deprecated_at = datetime.now(UTC).isoformat()
        if (
            meta is None or meta["deprecated"]
            or (meta["invalid_at"] is not None and meta["invalid_at"] <= deprecated_at)
            or await has_open_tombstone(db, memory_id=new_memory_id)
        ):
            raise SynthesisBlockedError(error="new synthesis is no longer eligible for publication")
        # Set synthesized_from on the new memory's Qdrant payload
        from genesis.qdrant.collections import update_payload
        update_payload(
            qdrant,
            collection=COLLECTION,
            point_id=new_memory_id,
            payload={"synthesized_from": original_ids},
        )

        # Stamp synthesis memory with run_id for rollback (prefixed to
        # distinguish from deprecated originals in the same column)
        await db.execute(
            "UPDATE memory_metadata SET dream_cycle_run_id = ? WHERE memory_id = ?",
            (f"synthesis:{run_id}", new_memory_id),
        )

        # Deprecate originals.
        deprecated_count = 0
        for original_id in original_ids:
            try:
                # SQLite first, and only a LIVE row: one SQLite already retired
                # keeps its successor and run, and its Qdrant point is left for
                # that retirement's own repair. deprecated_at is the authoritative
                # deprecation time for link aging — the synthesis's created_at is
                # unreliable (store()'s exact-dedup can return an old memory).
                # superseded_by/superseded_at record the synthesis as successor in
                # SQLite (same columns as memory_crud.mark_superseded), not only in
                # Qdrant's synthesized_into. No recall path reads it yet; the edge
                # re-attach (#2993) and forward-pointing recall will.
                outcome = await memory_crud.mark_dream_retired(
                    db,
                    original_id,
                    run_id=run_id,
                    successor_id=new_memory_id,
                    timestamp=deprecated_at,
                    deprecated_at=deprecated_at,
                )
                if outcome == "already_retired":
                    # Keep that retirement's successor and run; only re-assert
                    # Qdrant's flag, which a failed earlier mirror leaves false.
                    logger.info(
                        "Dream cycle: %s was already retired in SQLite; kept",
                        original_id,
                    )
                    update_payload(
                        qdrant,
                        collection=COLLECTION,
                        point_id=original_id,
                        payload={"deprecated": True},
                    )
                    continue
                if outcome == "successor_retired":
                    continue
                update_payload(
                    qdrant,
                    collection=COLLECTION,
                    point_id=original_id,
                    payload={
                        "deprecated": True,
                        "synthesized_into": new_memory_id,
                    },
                )
                deprecated_count += 1
            except Exception:
                logger.warning(
                    "Failed to deprecate memory %s", original_id, exc_info=True,
                )

        # Rewire the originals' external edges onto the synthesis (COPY): without
        # this, deprecating the originals leaves every external neighbour's edge
        # dangling on a soft-deleted node. COPY (not MOVE) keeps the originals'
        # edges in place so the dream rollback stays reversible — it hard-deletes
        # the synthesis's links (including these copies); the originals' now-stale
        # edges are pruned later, aged, by dream_link_repair. Best-effort: a rewire
        # failure must not undo a completed merge.
        links_copied = 0
        try:
            from genesis.db.crud import memory_links as links_crud
            links_copied = await links_crud.copy_external_links(
                db, from_ids=original_ids, to_id=new_memory_id,
            )
        except Exception:
            logger.warning(
                "Dream cycle: external link rewire failed for %s",
                new_memory_id, exc_info=True,
            )

        # Create links from synthesis to originals
        if store.linker:
            for original_id in original_ids:
                try:
                    from genesis.db.crud import memory_links as links_crud
                    now_iso = datetime.now(UTC).isoformat()
                    await links_crud.create(
                        db,
                        source_id=new_memory_id,
                        target_id=original_id,
                        link_type="extends",
                        strength=1.0,
                        created_at=now_iso,
                    )
                except Exception:
                    logger.debug(
                        "Dream cycle: link %s → %s failed",
                        new_memory_id, original_id, exc_info=True,
                    )
        return deprecated_count, links_copied

    deprecated_count, links_copied = await write_memory_ids(db, publish, new_memory_id, *original_ids)
    logger.info(
        "Dream cycle: synthesized %d memories into %s (%s/%s)",
        len(cluster), new_memory_id[:8], wing, room,
    )

    return {
        "new_memory_id": new_memory_id,
        "deprecated_count": deprecated_count,
        "original_ids": original_ids,
        "links_copied": links_copied,
    }


# ── Rollback ─────────────────────────────────────────────────────────────


async def rollback(
    run_id: str,
    *,
    qdrant: QdrantClient,
    db: aiosqlite.Connection,
) -> dict[str, Any]:
    """Reverse a dream cycle run.

    1. Find all memories deprecated by this run_id
    2. Clear their deprecated flag (Qdrant + SQLite)
    3. Find synthesized memories created by this run (by tag)
    4. Hard-delete the syntheses (they're derived, not original data)

    Link handling: the merge COPIES each original's external edges onto the
    synthesis, so deleting the synthesis (step 4, which also removes all of its
    ``memory_links`` rows) cleans up the copies — the restored originals keep
    their own edges, which were never touched. This holds only INSIDE the
    ``deprecated_edge_prune_days`` window: after it, ``dream_link_repair`` prunes
    the aged originals' (non-``extends``) edges, and rollback cannot recreate
    them. Run rollbacks within that window.

    A synthesis that some row still names in ``superseded_by`` when step 4
    runs is KEPT. Step 2 has already cleared (and committed) this run's own
    originals' pointers, so a pointer left is normally someone else's (an
    explicit supersede onto the synthesis, or an entity merge into it), and
    deleting the synthesis would leave that row pointing at nothing. The one
    exception is an original whose step-2 write failed: it keeps its pointer,
    so its synthesis is kept too, and a re-run of the rollback finishes both.
    The run's restored originals then sit beside a kept synthesis in recall: a
    duplicate, not a dangling pointer.
    """
    from genesis.db.connection import ConnectionCleanupError, get_db
    from genesis.db.crud import pending_embeddings
    from genesis.memory.delete_tombstones import record_completed_delete
    from genesis.qdrant.collections import delete_point, update_payload

    report: dict[str, Any] = {
        "run_id": run_id,
        "restored": 0,
        "syntheses_deleted": 0,
        "errors": [],
    }

    # 1. Restore deprecated originals in SQLite
    cursor = await db.execute(
        "SELECT memory_id FROM memory_metadata "
        "WHERE dream_cycle_run_id = ? AND deprecated = 1",
        (run_id,),
    )
    deprecated_ids = [row[0] for row in await cursor.fetchall()]

    async def restore(mid: str) -> None:
        try:
            # Conditional on the row still being this run's retirement: an
            # explicit supersede that committed after the SELECT above clears
            # dream_cycle_run_id, and must keep its deprecation and successor.
            cursor = await db.execute(
                "UPDATE memory_metadata SET deprecated = 0, "
                "dream_cycle_run_id = NULL, deprecated_at = NULL, "
                "superseded_by = NULL, superseded_at = NULL "
                "WHERE memory_id = ? AND dream_cycle_run_id = ? AND deprecated = 1",
                (mid, run_id),
            )
            if cursor.rowcount == 0:
                return
            update_payload(
                qdrant,
                collection=COLLECTION,
                point_id=mid,
                payload={"deprecated": False, "synthesized_into": None, "merged_into": None},
            )
            report["restored"] += 1
        except Exception as exc:
            report["errors"].append({"memory_id": mid, "error": str(exc)})
    for mid in deprecated_ids:
        await write_memory_ids(db, partial(restore, mid), mid)

    # 2. Delete synthesized memories created by this run
    # Syntheses are stamped with "synthesis:{run_id}" in dream_cycle_run_id
    cursor = await db.execute(
        "SELECT memory_id FROM memory_metadata WHERE dream_cycle_run_id = ?",
        (f"synthesis:{run_id}",),
    )
    synthesis_ids = [row[0] for row in await cursor.fetchall()]
    databases = await db.execute_fetchall("PRAGMA database_list") if synthesis_ids else ()
    path = next((row[2] for row in databases if row[1] == "main"), "")
    cleanup_failed = False

    async def delete_synthesis(sid: str) -> None:
        nonlocal cleanup_failed
        writer = None
        committed = False
        try:
            # A runtime connection is shared. Its next unrelated commit can
            # release the guard while Qdrant still has the synthesis.
            writer = await get_db(path, existing_only=True, reconnect=False) if path else db
            if path:
                async with writer.execute("BEGIN IMMEDIATE"):
                    pass
            # A pathless database has only the process-local ordering. Keep
            # its stamp until Qdrant succeeds without rolling back shared work.
            guard = (
                "DELETE FROM memory_metadata" if path
                else "UPDATE memory_metadata SET dream_cycle_run_id = dream_cycle_run_id"
            )
            cursor = await writer.execute(
                f"{guard} WHERE memory_id = ? "  # noqa: S608 - fixed statements
                "AND dream_cycle_run_id = ? AND NOT EXISTS ("
                "SELECT 1 FROM memory_metadata WHERE superseded_by = ?)",
                (sid, f"synthesis:{run_id}", sid),
            )
            if cursor.rowcount == 0:
                await writer.commit()
                return
            delete_point(qdrant, collection=COLLECTION, point_id=sid)
            await record_completed_delete(writer, memory_id=sid, reason="dream rollback")
            await pending_embeddings.delete_by_memory(writer, memory_id=sid, _commit=False)
            await writer.execute(
                "DELETE FROM memory_fts WHERE memory_id = ?", (sid,),
            )
            await writer.execute(
                "DELETE FROM memory_links WHERE source_id = ? OR target_id = ?",
                (sid, sid),
            )
            if not path:
                await writer.execute("DELETE FROM memory_metadata WHERE memory_id = ?", (sid,))
            await writer.commit()
            committed = True
            report["syntheses_deleted"] += 1
        except Exception as exc:
            report["errors"].append({"synthesis_id": sid, "error": str(exc)})
            if isinstance(exc, ConnectionCleanupError):
                cleanup_failed = True
            if writer is not None:
                try:
                    if path:
                        await writer.rollback()
                    else:
                        await writer.commit()
                except Exception as cleanup_error:
                    cleanup_failed = True
                    report["errors"].append({
                        "synthesis_id": sid,
                        "phase": "writer_rollback" if path else "writer_commit",
                        "error": str(cleanup_error),
                    })
        finally:
            try:
                if path and writer is not None:
                    await writer.close()
            except Exception as close_error:
                cleanup_failed = True
                report["errors"].append({
                    "synthesis_id": sid, "phase": "writer_close", "error": str(close_error),
                })
            finally:
                if committed:
                    from genesis.memory.graph import invalidate_graph_cache

                    invalidate_graph_cache()
    for sid in synthesis_ids:
        await write_memory_ids(db, partial(delete_synthesis, sid), sid, commit=False)
        if cleanup_failed:
            break

    logger.info(
        "Dream cycle rollback %s: restored %d, deleted %d syntheses, %d errors",
        run_id[:8], report["restored"], report["syntheses_deleted"],
        len(report["errors"]),
    )
    return report


# ── Startup Integrity Check ──────────────────────────────────────────────


async def check_incomplete_runs(
    db: aiosqlite.Connection,
) -> list[dict[str, Any]]:
    """Detect dream cycle runs that may have left inconsistent state.

    If the process was killed mid-merge, some originals may be deprecated
    in SQLite without a corresponding synthesis, or vice versa. This check
    runs at startup and logs warnings — it does NOT auto-rollback (that
    needs user confirmation).

    Returns list of {run_id, deprecated_count} for suspicious runs.
    """
    try:
        cursor = await db.execute(
            "SELECT dream_cycle_run_id, COUNT(*) as cnt "
            "FROM memory_metadata "
            "WHERE deprecated = 1 AND dream_cycle_run_id IS NOT NULL "
            "AND dream_cycle_run_id NOT LIKE 'synthesis:%' "
            "GROUP BY dream_cycle_run_id"
        )
        rows = await cursor.fetchall()
    except Exception:
        logger.debug("Dream cycle integrity check skipped (query failed)", exc_info=True)
        return []

    suspicious: list[dict[str, Any]] = []
    for row in rows:
        run_id = row[0]
        count = row[1]
        # Check if synthesis exists for this run
        try:
            synth_cursor = await db.execute(
                "SELECT COUNT(*) FROM memory_metadata "
                "WHERE dream_cycle_run_id = ?",
                (f"synthesis:{run_id}",),
            )
            synth_count = (await synth_cursor.fetchone())[0]
        except Exception:
            synth_count = -1

        if synth_count == 0:
            logger.warning(
                "Dream cycle run %s: %d deprecated memories with NO synthesis — "
                "possible incomplete run. Use dream_cycle.rollback('%s') to restore.",
                run_id[:8], count, run_id,
            )
            suspicious.append({"run_id": run_id, "deprecated_count": count})

    if suspicious:
        logger.warning(
            "Found %d potentially incomplete dream cycle run(s)", len(suspicious),
        )
    return suspicious


# ── Prompt and Parsing ───────────────────────────────────────────────────

_SYNTHESIS_PROMPT = """\
You are synthesizing a cluster of related memories into a single canonical record.

These memories are all tagged wing={wing}, room={room}. They share high semantic \
similarity (cosine >= 0.87). Your job is to produce ONE memory that is strictly \
more informative than any individual original, preserving all unique facts while \
eliminating redundancy.

Input memories ({n} total):
{memories}

Output JSON (no markdown fences, just raw JSON):
{{
  "content": "<synthesized content — complete, self-contained>",
  "tags": ["<merged relevant tags — deduplicated>"],
  "confidence": <float 0-1, max of inputs as baseline>,
  "memory_class": "<fact|reference|procedure|insight>",
  "wing": "<one of: {wing_choices}>",
  "room": "<room>",
  "synthesis_notes": "<why these were merged, what was dropped>"
}}

Rules:
- Never invent facts not present in the inputs
- Preserve all unique details — err on the side of keeping too much
- If memories contradict, note the contradiction explicitly in content
- If memories represent temporal evolution (X was true, then Y), preserve the timeline
- If one memory has much higher confidence, it likely supersedes the others — note this\
"""


def _build_synthesis_prompt(
    cluster: list[dict], wing: str, room: str,
) -> str:
    """Build the synthesis prompt from cluster memories."""
    memory_blocks = []
    for i, item in enumerate(cluster, 1):
        payload = item["payload"]
        confidence = payload.get("confidence", 0.5)
        source = payload.get("source", "unknown")
        created = payload.get("created_at", "unknown")
        content = payload.get("content", "")
        memory_blocks.append(
            f"--- Memory {i} (confidence {confidence}, source {source}, "
            f"created {created}) ---\n{content}"
        )
    from genesis.memory.taxonomy import WINGS

    return _SYNTHESIS_PROMPT.format(
        wing=wing,
        room=room,
        n=len(cluster),
        # Enumerate the controlled vocabulary rather than asking for free text.
        # The write-path guard is a backstop; the prompt is the root cause, and
        # a schema that says "<wing>" invites a plausible invention.
        wing_choices="|".join(sorted(WINGS)),
        memories="\n\n".join(memory_blocks),
    )


def _valid_wing_or(candidate: object, fallback: str) -> str:
    """The candidate wing if it is in the controlled vocabulary, else fallback.

    `dict.get(key, default)` only falls back on a MISSING key, so a model that
    emits an invalid wing beats the caller's known-good default. Here the
    fallback is the cluster's own wing — derived from the memories being
    merged — which is better information than re-classifying from content.
    """
    from genesis.memory.taxonomy import WINGS

    if isinstance(candidate, str) and candidate.strip() in WINGS:
        return candidate.strip()
    return fallback


def _parse_synthesis_response(
    response: str, default_wing: str, default_room: str,
) -> dict[str, Any]:
    """Parse the LLM's JSON synthesis response.

    Falls back gracefully if the response isn't valid JSON — uses the
    raw response as content with defaults for other fields.
    """
    # Strip markdown fences if present
    text = response.strip()
    if text.startswith("```"):
        lines = text.split("\n")
        # Remove first and last fence lines
        if lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()

    try:
        data = json.loads(text)
        # Validate required fields
        if "content" not in data or not data["content"]:
            raise ValueError("Missing 'content' field")
        return {
            "content": data["content"],
            "tags": data.get("tags", []),
            "confidence": data.get("confidence", 0.8),
            "memory_class": data.get("memory_class", "fact"),
            # Fall back on an INVALID wing too, not only a missing one. The
            # cluster's own wing is known-valid and derived from the very
            # memories being merged — strictly better than letting store()
            # discard a bad value and re-guess from content, whose terminal
            # fallback is general/uncategorized.
            "wing": _valid_wing_or(data.get("wing"), default_wing),
            "room": data.get("room", default_room),
            "synthesis_notes": data.get("synthesis_notes", ""),
        }
    except (json.JSONDecodeError, ValueError) as exc:
        logger.warning("Failed to parse synthesis JSON: %s", exc)
        # Fallback: use raw response as content
        return {
            "content": response,
            "tags": [],
            "confidence": 0.8,
            "memory_class": "fact",
            "wing": default_wing,
            "room": default_room,
            "synthesis_notes": f"JSON parse failed: {exc}",
        }


# ── Helpers ──────────────────────────────────────────────────────────────


def _size_distribution(clusters: list[list[dict]]) -> dict[str, int]:
    """Categorize clusters by size for dry-run reporting."""
    dist: dict[str, int] = {"2-3": 0, "4-5": 0, "6-10": 0, "11+": 0}
    for c in clusters:
        n = len(c)
        if n <= 3:
            dist["2-3"] += 1
        elif n <= 5:
            dist["4-5"] += 1
        elif n <= 10:
            dist["6-10"] += 1
        else:
            dist["11+"] += 1
    return dist


def _sample_clusters(
    clusters: list[list[dict]], *, n: int = 5,
) -> list[dict]:
    """Return summaries of the first N clusters for dry-run review."""
    samples = []
    for cluster in clusters[:n]:
        samples.append({
            "size": len(cluster),
            "wing": cluster[0].get("wing", "?"),
            "room": cluster[0].get("room", "?"),
            "sample_content": [
                item["payload"].get("content", "")[:100]
                for item in cluster[:3]
            ],
        })
    return samples
