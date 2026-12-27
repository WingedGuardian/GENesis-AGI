from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import math
import re
import time
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import aiosqlite
from qdrant_client import QdrantClient

from genesis.db._slow_log import timed
from genesis.db.connection import ReadConnectionPool, ReadPoolClosed
from genesis.db.crud import memory as memory_crud
from genesis.db.crud import memory_links, observations
from genesis.db.crud._fts import (
    FTS_MAX_TERMS,
    bounded_terms,
    drop_bm25_inert_terms,
    fts5_query_tokens,
    fts5_term,
)
from genesis.db.request_database import (
    BackgroundTaskCapacityError,
    DatabaseScopeError,
    run_resource_thread,
    spawn_database_task,
)
from genesis.memory.activation import compute_activation
from genesis.memory.embeddings import (
    EmbeddingDeadlineExceeded,
    EmbeddingProvider,
    EmbeddingUnavailableError,
)
from genesis.memory.intent import (
    QueryIntent,
    _tokenize_query,
    classify_intent,
    expand_query,
    rank_by_intent,
)
from genesis.memory.provenance import ORIGIN_EXTERNAL_UNTRUSTED, RELAY_VOICE_SOURCE
from genesis.memory.query_embedding import (
    QueryEmbeddingWithheld,
    RecallQuery,
    embed_prepared,
    resolve_recall_query,
)
from genesis.memory.reranker import VoyageReranker
from genesis.memory.types import RetrievalResult
from genesis.observability.call_site_recorder import record_last_run
from genesis.observability.provider_activity import track_operation
from genesis.qdrant import collections as qdrant_ops

if TYPE_CHECKING:
    from genesis.routing.circuit_breaker import CircuitBreaker
    from genesis.routing.rate_gate import ProviderRateGate

logger = logging.getLogger(__name__)


def _apply_relay_voice_attribution(
    results: list[RetrievalResult], attribution: dict[str, tuple[str, str]],
) -> list[RetrievalResult]:
    return [
        dataclasses.replace(
            result, origin_class=ORIGIN_EXTERNAL_UNTRUSTED, source_pipeline=RELAY_VOICE_SOURCE,
            source_session_id=attribution[result.memory_id][0],
            relay_voice_peer=attribution[result.memory_id][1],
        ) if result.memory_id in attribution else result
        for result in results
    ]

@dataclasses.dataclass(frozen=True)
class RecallDeadlines:
    """The prompt-time path's time budget, as ``time.monotonic()`` instants.

    ``lanes``: by then recall stops waiting for its two candidate lanes (embed
    + vector search; event + expansion + keyword search) and uses what came
    back. ``final``: the optional steps after it (rerank, graph neighbours,
    hints, procedure) are cut so the reply still leaves inside the route's
    limit. Only ``proactive_context`` builds one (``proactive.partial_results``
    on); every other caller passes none and recall runs as it always has.
    """

    lanes: float
    final: float


# Rerank needs this much of the final window left over for scoring, assembly and
# the reply after it returns. It runs only when its whole timebox still fits
# (owner, 2026-12-24): a timebox shortened to fit would expire as a timeout and
# feed the reranker's shared circuit breaker, turning reranking off for every
# caller after three tight prompts.
_RERANK_TAIL_S = 0.3

# A budgeted recall embed slower than this logs a WARNING (#1753): the
# observable whose absence let a slow embedding provider run unnoticed.
_SLOW_RECALL_EMBED_S = 1.5

# Under a deadline the embed's own limit sits this far ahead of the lanes
# deadline, so an attempt cut by it is recorded against its backend before the
# lane is abandoned (at the same instant the lane's cancel would win the race
# and the attempt would vanish unrecorded).
_EMBED_HEAD_START_S = 0.1


def _reap_lane(task: asyncio.Task) -> None:
    """Read an abandoned lane's outcome so it never logs as unretrieved."""
    if not task.cancelled():
        task.exception()


async def _wait_for_lanes(
    lanes: list[asyncio.Task], deadline: float
) -> set[asyncio.Task]:
    """Wait for both lanes until *deadline*; if neither is back by then, wait
    for the first one. Returns the finished lanes. A lane that raised re-raises
    here at once (its sibling is not waited for), so a failing lane fails the
    request as it did when they ran in turn, and before the caller records the
    other lane as one that ran out of time."""
    done, _ = await asyncio.wait(
        lanes,
        timeout=max(0.0, deadline - time.monotonic()),
        return_when=asyncio.FIRST_EXCEPTION,
    )
    if not done:
        done, _ = await asyncio.wait(lanes, return_when=asyncio.FIRST_COMPLETED)
    for task in done:
        if not task.cancelled() and task.exception() is not None:
            raise task.exception()
    return {task for task in done if not task.cancelled()}


# Backstop for deferred recall side effects (follow-up ac27b693). Each deferred
# task pins its recall's ``results`` + candidate maps until it drains, so an
# unbounded pending set would leak memory under a sustained burst. This is a
# task-COUNT backstop (not a hardware-scaled resource), so a fixed ceiling is
# install-agnostic: past it, the defer path runs INLINE instead — never dropping
# a write, only trading latency back. A steady state that regularly hits this
# means the write-back path itself is too slow (surface, don't silently cap).
_DEFERRED_SIDE_EFFECT_CAP = 256
_deferred_side_effects_count = 0


def _result_tags(source: dict | None) -> tuple[str, ...]:
    """Tags from a vector payload (a list) or an FTS row (stored as a JSON list
    or as space-separated words)."""
    raw = (source or {}).get("tags")
    if isinstance(raw, list):
        return tuple(str(t) for t in raw if t)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except ValueError:
            return tuple(raw.split())
        if isinstance(parsed, list):
            return tuple(str(t) for t in parsed if t)
        return tuple(raw.split())
    return ()


def _timed_search(stats: dict | None, submitted: float, client: Any, **kwargs: Any) -> list[dict]:
    """``qdrant_ops.search``, timed from inside its worker thread.

    Writes into the caller's ``stats`` at thread start and at thread end (also
    when the search raises), because the awaiting coroutine may be cancelled
    before the call returns and could then record nothing. Searches run one at a
    time per recall, so the sums need no lock. On a ``RequestDatabase`` the
    facade holds a cancellation until the thread settles, so there started and
    done are always equal by the time the caller sees the cancel.
    """
    if stats is None:
        return qdrant_ops.search(client, **kwargs)
    started = time.monotonic()
    stats["vector_started"] = stats.get("vector_started", 0) + 1
    stats["vector_queue_ms"] = round(
        stats.get("vector_queue_ms", 0.0) + (started - submitted) * 1000, 1
    )
    try:
        return qdrant_ops.search(client, **kwargs)
    finally:
        # Time first, count second: a reader that sees done == started also sees the time.
        stats["vector_call_ms"] = round(
            stats.get("vector_call_ms", 0.0) + (time.monotonic() - started) * 1000, 1
        )
        stats["vector_done"] = stats.get("vector_done", 0) + 1


def _deferred_side_effects_inflight() -> int:
    """Number of recall side-effect tasks reserved (scheduled or running)."""
    return _deferred_side_effects_count


def _schedule_deferred_side_effects(coro: Coroutine[Any, Any, None], *, name: str, db=None) -> bool | None:
    """Reserve a backstop slot SYNCHRONOUSLY, then schedule ``coro`` as a
    tracked task that releases the slot when it finishes.

    Return True when accepted, False for queue pressure (fresh inline retry),
    or None during shutdown (no inline resource use). Configuration errors
    propagate. Refused coroutine instances are closed, never reused.

    Reserving before ``tracked_task`` (not inside the task body) is what makes
    the cap real under a burst: several recalls resuming in the same event-loop
    tick each increment the counter before yielding, so the (N+1)th correctly
    sees the cap and runs inline instead of queueing an unbounded pile of
    scheduled-but-not-yet-started tasks (Codex P2). A shutdown cancellation
    before the task starts must release the reservation too; a task completion
    callback covers that state as well as normal and failed completion.
    """
    global _deferred_side_effects_count  # noqa: PLW0603
    _deferred_side_effects_count += 1
    if _deferred_side_effects_count == _DEFERRED_SIDE_EFFECT_CAP:
        logger.warning(
            "recall deferred-side-effect backstop reached (%d in flight) — "
            "further recalls run write-backs inline until it drains",
            _DEFERRED_SIDE_EFFECT_CAP,
        )

    def release(_task=None) -> None:
        global _deferred_side_effects_count  # noqa: PLW0603
        _deferred_side_effects_count -= 1

    try:
        task = spawn_database_task(db, coro, name=name)
    except BackgroundTaskCapacityError:
        coro.close()
        release()
        return False
    except DatabaseScopeError:
        coro.close()
        release()
        return None
    except BaseException:
        coro.close()
        release()
        raise
    task.add_done_callback(release)
    return True


def _has_temporal_markers(query: str) -> bool:
    """Quick check for temporal language in a query."""
    from genesis.memory.temporal import has_temporal_markers

    return has_temporal_markers(query)


_SOURCE_TO_COLLECTIONS: dict[str, list[str]] = {
    "episodic": ["episodic_memory"],
    "knowledge": ["knowledge_base"],
    "both": ["episodic_memory", "knowledge_base"],
}

# Subsystems that tag their own memory writes via ``source_subsystem``.
# Foreground recall excludes these by default so automated decisional
# content (ego corrections, triage signals, reflection observations)
# doesn't pollute user-facing answers. Surplus is intentionally absent —
# its direct-session profile blocks memory writes entirely.
# Autonomy: audit/gate data must never surface to ego context (opacity).
#
# A "subsystem" here is an INTERNAL Genesis cognitive component (ego, triage,
# reflection, autonomy). A ``module`` (``src/genesis/modules/**`` — an
# external, pluggable capability: "hands, not brain", see modules/base.py) is
# NEVER a subsystem: module memory writes MUST NOT set ``source_subsystem``.
# That invariant is enforced by tests/test_memory/test_store_subsystem_coverage.py.
_KNOWN_SUBSYSTEMS: tuple[str, ...] = ("ego", "triage", "reflection", "autonomy")

# ---------------------------------------------------------------------------
# Graph-boosted retrieval constants (spec Part 1)
# ---------------------------------------------------------------------------
_BACKLINK_BOOST_COEF = 0.05  # log-scale boost per inbound link
_ADJACENCY_BOOST = 1.05  # 5% bump for cluster-coherent results
_ADJACENCY_MIN_INLINKS = 2  # need ≥2 top-K peers linking to you
_ADJACENCY_TOP_K = 20  # adjacency check on top-K after backlink boost
_FLOOR_RATIO = 0.85  # skip boosts for results below 85% of top score


def _validate_subsystem_names(names: list[str], param: str) -> None:
    """Raise ``ValueError`` if any name is not a known subsystem.

    Guards against a silent empty result from a typo (e.g.
    ``only_subsystem='automation'``): an unknown name matches no rows and
    would return nothing, hiding the caller's mistake. Loud > silent.
    """
    unknown = [n for n in names if n not in _KNOWN_SUBSYSTEMS]
    if unknown:
        msg = (
            f"{param} contains unknown subsystem(s) {unknown!r}; "
            f"valid subsystems are {list(_KNOWN_SUBSYSTEMS)}"
        )
        raise ValueError(msg)


def _resolve_subsystem_filter(
    include_subsystem: bool | list[str],
    only_subsystem: str | list[str] | None,
) -> tuple[list[str] | None, list[str] | None]:
    """Translate the public two-param API into filter primitives.

    Returns ``(exclude_subsystems, include_only_subsystems)``:

    - ``exclude_subsystems`` — drop rows whose ``source_subsystem``
      matches; NULL (user-sourced) always passes.
    - ``include_only_subsystems`` — keep ONLY rows whose
      ``source_subsystem`` matches; NULL is excluded.

    The two primitives are mutually exclusive. ``include_subsystem``
    and ``only_subsystem`` are themselves mutually exclusive — raises
    ``ValueError`` if both are non-default.

    Empty containers (e.g. ``only_subsystem=[]``) raise ``ValueError``
    rather than silently disabling the filter. The intended "no
    subsystem opt-ins" is the default ``include_subsystem=False``.

    Resolution table:
        include_subsystem=False (default) → exclude all known subsystems
        include_subsystem=True            → no filter
        include_subsystem=["ego"]         → user content + ego
        only_subsystem="ego"              → ego writes only
    """
    if only_subsystem is not None and include_subsystem is not False:
        msg = "include_subsystem and only_subsystem are mutually exclusive; pass at most one"
        raise ValueError(msg)

    if only_subsystem is not None:
        if isinstance(only_subsystem, str):
            if not only_subsystem:
                msg = "only_subsystem must be a non-empty string or list"
                raise ValueError(msg)
            names = [only_subsystem]
        else:
            names = list(only_subsystem)
            if not names:
                msg = "only_subsystem must be a non-empty string or list"
                raise ValueError(msg)
        _validate_subsystem_names(names, "only_subsystem")
        return (None, names)

    if include_subsystem is True:
        return (None, None)

    if include_subsystem is False:
        return (list(_KNOWN_SUBSYSTEMS), None)

    # list form — include_subsystem=["ego"] means user content + ego
    if not include_subsystem:
        msg = (
            "include_subsystem list must be non-empty; "
            "pass False (default) to exclude all subsystems"
        )
        raise ValueError(msg)
    _validate_subsystem_names(include_subsystem, "include_subsystem")
    keep = set(include_subsystem)
    exclude = [s for s in _KNOWN_SUBSYSTEMS if s not in keep]
    return (exclude, None)


def _rrf_fuse(
    ranked_lists: list[list[str]],
    *,
    k: int = 60,
) -> dict[str, float]:
    """Reciprocal Rank Fusion. Returns {memory_id: fused_score}."""
    scores: dict[str, float] = {}
    for ranked in ranked_lists:
        for rank, mid in enumerate(ranked, 1):
            scores[mid] = scores.get(mid, 0.0) + 1.0 / (k + rank)
    return scores


def _rank(values: list[float]) -> list[float]:
    """Average (tie-corrected) ranks of ``values``, 1-based. Ties share the
    mean of the positions they span."""
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        avg = (i + j) / 2 + 1  # 1-based mean position across the tie group
        for k in range(i, j + 1):
            ranks[order[k]] = avg
        i = j + 1
    return ranks


def _spearman_rank_corr(xs: list[float], ys: list[float]) -> float | None:
    """Spearman rank correlation in [-1, 1] (Pearson on tie-corrected ranks).

    Hand-rolled — scipy is not a dependency (MEM-005). Returns ``None`` when
    undefined: fewer than 2 points, mismatched lengths, or zero ranking
    variance in either input (e.g. all values equal).
    """
    n = len(xs)
    if n < 2 or len(ys) != n:
        return None
    rx, ry = _rank(xs), _rank(ys)
    mx, my = sum(rx) / n, sum(ry) / n
    cov = sum((a - mx) * (b - my) for a, b in zip(rx, ry, strict=True))
    vx = sum((a - mx) ** 2 for a in rx)
    vy = sum((b - my) ** 2 for b in ry)
    if vx <= 0 or vy <= 0:
        return None
    return cov / (vx**0.5 * vy**0.5)


def _get_candidate_content(
    mid: str,
    qdrant_by_id: dict[str, dict],
    fts_by_id: dict[str, dict],
) -> str:
    """Get content for a memory candidate from either Qdrant or FTS source."""
    qhit = qdrant_by_id.get(mid)
    if qhit:
        return qhit.get("payload", {}).get("content", "")
    fhit = fts_by_id.get(mid)
    if fhit:
        return fhit.get("content", "")
    return ""


def _apply_diversity_penalty(
    candidates: list[str],
    fused: dict[str, float],
    qdrant_by_id: dict[str, dict],
    fts_by_id: dict[str, dict],
    *,
    jaccard_threshold: float = 0.80,
    penalty: float = 0.5,
    max_per_cluster: int = 3,
) -> list[str]:
    """Penalize echo clusters in retrieval results.

    When multiple candidates have near-identical content (Jaccard >= threshold),
    only the highest-scored one keeps its full score. Others get penalized by
    ``penalty`` multiplier. At most ``max_per_cluster`` candidates survive from
    any echo cluster.

    Prevents sycophantic memory clusters from dominating retrieval.

    **Mutates ``fused`` in-place** — penalized scores are written directly
    into the dict. Callers that need pre-penalty scores must copy first.
    """
    from genesis.memory.source_verification import extract_terms

    if len(candidates) < 2:
        return candidates

    # Sort by score first so we process highest-scored candidates first
    sorted_cands = sorted(candidates, key=lambda m: fused.get(m, 0.0), reverse=True)

    # Track which cluster each candidate belongs to (Union-Find light)
    cluster_of: dict[str, int] = {}
    cluster_count: dict[int, int] = {}
    next_cluster = 0

    # Pre-tokenize each candidate's content ONCE. ``compute_jaccard`` extracts a
    # stopword-filtered term set from BOTH texts on every call, so the O(n²)
    # comparison loop below otherwise re-tokenizes each candidate's content ~n
    # times — the dominant cost of recall on large pools (measured 100-550ms on
    # this call site, blocking the event loop). Hoisting the extraction out is
    # exact-parity (same terms → same Jaccard, same empty-set → 0.0 rule) and
    # collapses each comparison to two set operations.
    content_cache: dict[str, str] = {}
    terms_cache: dict[str, set[str]] = {}
    for mid in sorted_cands:
        content = _get_candidate_content(mid, qdrant_by_id, fts_by_id)
        content_cache[mid] = content
        terms_cache[mid] = extract_terms(content) if content else set()

    # Greedy clustering: compare each candidate against earlier (higher-scored) ones
    for i, mid in enumerate(sorted_cands):
        if not content_cache[mid]:
            continue
        terms_i = terms_cache[mid]

        matched_cluster = None
        for j in range(i):
            earlier = sorted_cands[j]
            if not content_cache.get(earlier, ""):
                continue
            terms_j = terms_cache[earlier]
            # Jaccard over the precomputed term sets — identical to
            # compute_jaccard(content_i, content_j): 0.0 when either set is empty.
            jaccard = (
                len(terms_i & terms_j) / len(terms_i | terms_j) if terms_i and terms_j else 0.0
            )
            if jaccard >= jaccard_threshold:
                matched_cluster = cluster_of.get(earlier)
                break

        if matched_cluster is not None:
            cluster_of[mid] = matched_cluster
            cluster_count[matched_cluster] = cluster_count.get(matched_cluster, 0) + 1
            # Penalize if cluster already has max members
            if cluster_count[matched_cluster] > max_per_cluster:
                # Remove entirely — too many echoes
                fused[mid] = 0.0
            else:
                # Penalize but keep
                fused[mid] *= penalty
        else:
            # New cluster
            cluster_of[mid] = next_cluster
            cluster_count[next_cluster] = 1
            next_cluster += 1

    # Return candidates that still have positive scores
    return [mid for mid in candidates if fused.get(mid, 0.0) > 0.0]


def _build_intent_ranked(
    intent: QueryIntent,
    all_ids: set[str],
    qdrant_by_id: dict[str, dict],
    fts_by_id: dict[str, dict],
) -> list[str]:
    """Build the intent-biased ranked list for RRF (empty for GENERAL — no bias)."""
    intent_ranked: list[str] = []
    if intent.category != "GENERAL":
        candidate_meta: dict[str, dict] = {}
        for mid in all_ids:
            qhit = qdrant_by_id.get(mid)
            fhit = fts_by_id.get(mid)
            if qhit:
                p = qhit.get("payload", {})
                candidate_meta[mid] = {
                    "source": p.get("source", ""),
                    "tags": p.get("tags") or [],
                    "content": p.get("content", ""),
                }
            elif fhit:
                candidate_meta[mid] = {
                    "source": fhit.get("source_type", ""),
                    "tags": [],
                    "content": fhit.get("content", ""),
                }
        intent_ranked = rank_by_intent(intent, candidate_meta)
    return intent_ranked


def _filter_scope_fts_only(
    candidates: list[str],
    qdrant_by_id: dict[str, dict],
    fts_by_id: dict[str, dict],
    *,
    wing: str | None,
    room: str | None,
    life_domain: str | None,
) -> list[str]:
    """Filter FTS5-only candidates by wing/room/life_domain (Qdrant results
    are already filtered at query time; this catches FTS5-only candidates
    that don't match the requested filters). No-op when no filter is set.

    FTS5-only candidates carry no vector, so they never appear in Qdrant's
    already-filtered results. We verify their membership against the
    AUTHORITATIVE ``wing``/``room`` now projected onto the FTS row by
    ``search_ranked`` (from the joined ``memory_metadata``) — not the
    denormalized FTS ``tags`` token, which can drift from metadata (that
    stale-token dependence is exactly why fts5_only rows were previously
    unreachable by wing-filtered recall). ``life_domain`` has no metadata
    column, so it is derived from the authoritative wing via the same
    mapping the write path uses.
    """
    if not (wing or room or life_domain):
        return candidates

    filtered: list[str] = []
    for mid in candidates:
        if qdrant_by_id.get(mid):
            # Qdrant already applied wing/room/life_domain at query time —
            # a returned hit is a guaranteed match.
            filtered.append(mid)
            continue
        fhit = fts_by_id.get(mid)
        if fhit is None:
            # No FTS row to verify against — can't confirm membership, exclude.
            continue
        row_wing = fhit.get("wing")
        if wing and row_wing != wing:
            continue
        if room and fhit.get("room") != room:
            continue
        if life_domain:
            # No life_domain column on memory_metadata; derive it the same way
            # the write path does — classify_life_domain honors an explicit
            # ``life_domain:`` tag (carried in the FTS ``tags`` string) and
            # otherwise infers from wing. This keeps the FTS path consistent
            # with the stored payload the Qdrant path filters on.
            from genesis.memory.taxonomy import classify_life_domain

            tags_str = fhit.get("tags") or ""
            tag_list = tags_str.split() if tags_str else None
            if classify_life_domain(row_wing or "general", tags=tag_list) != life_domain:
                continue
        filtered.append(mid)
    return filtered


def _assemble_results(
    *,
    top: list[str],
    qdrant_by_id: dict[str, dict],
    fts_by_id: dict[str, dict],
    fused: dict[str, float],
    raw_fused: dict[str, float],
    activation_by_id: dict[str, float],
    vector_ranked_dedup: list[str],
    seen: set[str],
    fts_ranked: list[str],
    embedding_available: bool,
    intent: QueryIntent,
) -> list[RetrievalResult]:
    """Build RetrievalResult objects for the top-ranked candidates.

    Vector/FTS ranks are recomputed positionally against the stage-6 ranked
    lists (``vector_ranked_dedup``/``seen``/``fts_ranked``) — that reach-back
    is deliberate and explicit in the parameters.

    ``fused`` carries the final (diversity-penalized) ordering scores;
    ``raw_fused`` is the pre-penalty snapshot so J-9 logging can
    read genuine retrieval quality via ``RetrievalResult.retrieval_score``.
    """
    results: list[RetrievalResult] = []
    for mid in top:
        qdrant_hit = qdrant_by_id.get(mid)
        fts_hit = fts_by_id.get(mid)

        # Determine content and metadata. ``_collection`` is the
        # authoritative first-party/external discriminator (audit D12):
        # the Qdrant collection on a vector hit (set at recall time, ~L367),
        # or the FTS row's collection tag for an FTS5-only hit.
        if qdrant_hit:
            payload = qdrant_hit.get("payload", {})
            content = payload.get("content", "")
            src = payload.get("source", "")
            mem_type = payload.get("memory_type", "")
            _collection = qdrant_hit.get("_collection", "episodic_memory")
        elif fts_hit:
            content = fts_hit.get("content", "")
            src = fts_hit.get("source_type", "")
            mem_type = fts_hit.get("collection", "")
            payload = fts_hit
            _collection = fts_hit.get("collection", "episodic_memory")
        else:
            continue

        # Determine ranks
        if embedding_available:
            v_rank = (
                vector_ranked_dedup.index(mid) + 1
                if mid in seen and mid in set(vector_ranked_dedup)
                else None
            )
        else:
            v_rank = None
        f_rank = fts_ranked.index(mid) + 1 if mid in set(fts_ranked) else None

        # Extract provenance from Qdrant payload if available
        _p = payload if qdrant_hit else {}
        _line_range = _p.get("source_line_range")
        results.append(
            RetrievalResult(
                memory_id=mid,
                content=content,
                source=src,
                memory_type=mem_type,
                score=fused[mid],
                vector_rank=v_rank,
                fts_rank=f_rank,
                activation_score=activation_by_id.get(mid, 0.0),
                payload=_p,
                source_session_id=_p.get("source_session_id"),
                transcript_path=_p.get("transcript_path"),
                source_line_range=tuple(_line_range) if _line_range else None,
                source_pipeline=_p.get("source_pipeline"),
                tags=_result_tags(payload if qdrant_hit else fts_hit),
                # WS-3 stored provenance: read from ``payload`` (not ``_p``)
                # so FTS5-only hits recover it too — their row dict carries
                # ``origin_class`` from the search_ranked LEFT JOIN. COALESCE
                # to the FTS row for a Qdrant hit whose payload predates the
                # 0054 backfill — SQLite is authoritative when the payload
                # key is absent/None. ``source_pipeline`` stays Qdrant-only:
                # it has no SQLite column and is NOT recoverable on FTS.
                origin_class=(
                    payload.get("origin_class")
                    if payload.get("origin_class") is not None
                    else (fts_hit.get("origin_class") if fts_hit else None)
                ),
                memory_class=_p.get("memory_class", "fact"),
                query_intent=intent.category,
                intent_confidence=intent.confidence,
                collection=_collection,
                # Pre-penalty score; falls back to the final score
                # for ids that predate the snapshot (defensive — every id in
                # ``top`` is in the snapshot today).
                retrieval_score=raw_fused.get(mid, fused[mid]),
            ),
        )
    return results


def _entrenchment_metrics(
    results: list[RetrievalResult],
    _scores: list[float],
    retrieved_count_by_id: dict[str, int],
    created_at_by_id: dict[str, str],
    now_str: str,
) -> tuple[float | None, float | None, float | None]:
    """MEM-005: entrenchment signal — does retrieval frequency predict final
    ranking? A positive corr(retrieved_count, score) means the activation
    loop is rewarding mere frequency in the ranking. Monitor-only (D7:
    instrument, do NOT re-rank); a sustained strong-positive trend over
    time flags entrenchment of stale-but-popular memories. Defensive — it
    reads external payload data and must never break recall.

    Returns ``(entrenchment_corr, mean_retrieved_count, mean_age_days)``.
    """
    _entrenchment = _mean_retrieved = _mean_age_days = None
    try:
        _ret_counts = [float(retrieved_count_by_id.get(r.memory_id, 0)) for r in results]
        if _ret_counts:
            _entrenchment = _spearman_rank_corr(_ret_counts, _scores)
            _mean_retrieved = round(sum(_ret_counts) / len(_ret_counts), 2)
            _now_dt = datetime.fromisoformat(now_str.replace("Z", "+00:00"))
            _ages: list[float] = []
            for r in results:
                _ca = created_at_by_id.get(r.memory_id)
                if not _ca:
                    continue
                try:
                    _ages.append(
                        (
                            _now_dt - datetime.fromisoformat(_ca.replace("Z", "+00:00"))
                        ).total_seconds()
                        / 86400.0
                    )
                except (ValueError, AttributeError):
                    continue
            if _ages:
                _mean_age_days = round(sum(_ages) / len(_ages), 1)
    except Exception:
        logger.debug("MEM-005 entrenchment metric failed", exc_info=True)
    return _entrenchment, _mean_retrieved, _mean_age_days


async def _expired_candidate_ids(
    db: aiosqlite.Connection,
    candidate_ids: set[str],
    *,
    as_of: str | None = None,
) -> set[str]:
    """Return the subset of ``candidate_ids`` whose ``invalid_at <= as_of``.

    Bitemporal post-filter for the Qdrant + event-calendar paths. The
    FTS5 path filters in-SQL via ``search_ranked``; this batched lookup
    catches candidates that entered the union from Qdrant vector search
    or the event calendar (neither sees ``memory_metadata.invalid_at``).

    NULL ``invalid_at`` is "valid forever" — never expired.
    """
    if not candidate_ids:
        return set()
    if as_of is None:
        as_of = datetime.now(UTC).isoformat()
    placeholders = ",".join("?" * len(candidate_ids))
    sql = (
        f"SELECT memory_id FROM memory_metadata "  # noqa: S608 - literal SQL fragments; values bound as parameters
        f"WHERE memory_id IN ({placeholders}) "
        f"AND invalid_at IS NOT NULL AND invalid_at <= ?"
    )
    cursor = await db.execute(sql, (*candidate_ids, as_of))
    rows = await cursor.fetchall()
    return {row[0] for row in rows}


async def metadata_missing_ids(
    db: aiosqlite.Connection,
    candidate_ids: set[str],
) -> set[str]:
    """Return the subset of ``candidate_ids`` with NO ``memory_metadata`` row.

    Ghost detector for the recall path: a Qdrant point whose metadata row is
    gone is a deleted memory's leftover vector ("ghost" — e.g. the recovery
    worker's upsert racing a cross-process delete). Its payload carries the
    deleted content, so without a filter it flows straight back into recall
    until the nightly reconcile sweep removes it. Callers must apply this ONLY
    to vector-only candidates — legacy FTS rows without metadata are
    deliberately kept (the long-standing fail-open for pre-metadata content).
    """
    if not candidate_ids:
        return set()
    placeholders = ",".join("?" * len(candidate_ids))
    sql = (
        f"SELECT memory_id FROM memory_metadata "  # noqa: S608 - literal SQL fragments; values bound as parameters
        f"WHERE memory_id IN ({placeholders})"
    )
    cursor = await db.execute(sql, tuple(candidate_ids))
    rows = await cursor.fetchall()
    return candidate_ids - {str(row[0]) for row in rows}


class HybridRetriever:
    """Hybrid retrieval: Qdrant vectors + FTS5 text + activation scoring, fused via RRF."""

    def __init__(
        self,
        *,
        embedding_provider: EmbeddingProvider,
        qdrant_client: QdrantClient,
        db: aiosqlite.Connection,
        reranker: VoyageReranker | None = None,
        read_pool: ReadConnectionPool | None = None,
        rerank_gate: ProviderRateGate | None = None,
        rerank_breaker: CircuitBreaker | None = None,
    ) -> None:
        from genesis.db.request_database import RequestDatabase

        if isinstance(db, RequestDatabase) and read_pool is not None:
            raise ValueError("Request-owned retrieval must use read_pool=None")
        self._embeddings = embedding_provider
        self._qdrant = qdrant_client
        self._db = db
        self._reranker = reranker
        # Optional read-only pool for recall's read stages (follow-up ac27b693).
        # When wired (server path), pure-read helpers run on a dedicated mode=ro
        # connection off the shared write lock; None (eval, tests, other callers)
        # keeps every read on self._db — byte-identical to the pre-pool path.
        self._read_pool = read_pool
        # Optional rate-gate + circuit-breaker guarding the Voyage rerank call
        # (follow-up ac27b693, PR-3). Shared instances (one per process) enforce
        # Voyage's account-global RPM across all concurrent recalls: gate-denied
        # skips the rerank INSTANTLY to the RRF+graph floor instead of burning a
        # 429, and the breaker skips after repeated hangs. None (eval, tests,
        # other callers, or the GENESIS_RECALL_RERANK_GATE_OFF kill) = today's
        # unguarded behavior.
        self._rerank_gate = rerank_gate
        self._rerank_breaker = rerank_breaker

    async def _ro_read(
        self,
        fn: Callable[..., Coroutine[Any, Any, Any]],
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """Run a pure-read helper on a pooled read-only connection, off the
        shared write lock. Called as ``fn(conn, *args, **kwargs)``.

        Falls back to ``self._db`` on any pool miss/error — the pool is an
        OPTIMIZATION, never a hard dependency, so a read is never WORSE than the
        pre-pool path. This also means a security-relevant read (the WS-3
        origin_class backfill) that hits a transient pool error is re-run on the
        real write connection and returns true data, NOT a fail-open ``None``.

        NOTE: a pooled read sees only COMMITTED state (mode=ro snapshot). Every
        current recall read is safe (none depends on an uncommitted write made
        earlier in the same recall); a future read that does must not route here.
        """
        pool = self._read_pool
        if pool is not None:
            try:
                # Labelled by the helper's name, never its arguments (they carry
                # the prompt). The fallback below is timed per statement by the
                # shared connection itself, so it is not timed again here.
                with timed(f"ro:{getattr(fn, '__qualname__', 'read')}") as t:
                    async with pool.acquire() as ro:
                        t.acquired()
                        return await fn(ro, *args, **kwargs)
            except ReadPoolClosed:
                pass  # pool closed / not opened — use the shared connection
            except Exception:
                logger.debug(
                    "recall RO-pool read failed; retrying on shared connection",
                    exc_info=True,
                )
        return await fn(self._db, *args, **kwargs)

    async def _maybe_entity_lane_shadow(
        self,
        *,
        query: str,
        ranked_lists: list[list[str]],
        all_ids: set[str],
        limit: int,
        embedding_available: bool,
        recall_event_id: str | None,
    ) -> None:
        """Fire the entity-lane SHADOW probe (off by default). Fully contained
        (its own guard belts the helper's internal try/except) — appends one
        eval_event, never touches recall output. Called on BOTH the
        empty-candidate early return (the lane's highest-value case: organic
        recall found nothing) and the normal tail.
        """
        try:
            from genesis.memory import entity_query

            await entity_query.maybe_entity_lane_shadow(
                self._db,
                self._qdrant,
                query=query,
                ranked_lists=ranked_lists,
                all_ids=all_ids,
                limit=limit,
                embedding_available=embedding_available,
                recall_event_id=recall_event_id,
            )
        except Exception:
            logger.debug("entity_lane_shadow call failed — recall unaffected", exc_info=True)

    async def recall(
        self,
        query: str,
        *,
        source: str | None = None,
        limit: int = 10,
        min_activation: float = 0.0,
        expand_query_terms: bool = True,
        wing: str | None = None,
        room: str | None = None,
        life_domain: str | None = None,
        project_type: str | None = None,
        include_subsystem: bool | list[str] = False,
        only_subsystem: str | list[str] | None = None,
        rerank: bool = True,
        include_deprecated: bool = False,
        event_id_sink: list[str] | None = None,
        skip_writeback: Callable[[RetrievalResult], bool] | None = None,
        extra_fts_terms: list[str] | None = None,
        rerank_timeout_s: float | None = None,
        stats: dict | None = None,
        defer_side_effects: bool = False,
        trace: dict | None = None,
        prepared: RecallQuery | None = None,
        deadlines: RecallDeadlines | None = None,
    ) -> list[RetrievalResult]:
        """Hybrid retrieval: Qdrant + FTS5 + activation, fused via RRF.

        ``deadlines``: the prompt-time budget (``RecallDeadlines``), passed only
        by the proactive endpoint with ``proactive.partial_results`` on. With
        it, the outbound lane (embed, vector search) and the local lane (event
        calendar, query expansion, keyword search) run side by side and recall
        uses whatever is back at ``deadlines.lanes``; a lane that is not is
        cancelled and recorded in ``stats`` (``vector_lane_missing`` /
        ``fts_lane_missing``), with ``embed_done``, ``embedding_available``,
        ``query_vector``, ``withheld_reason`` and ``lanes_wait_ms`` beside them.
        Reranking runs only if its whole timebox still fits before
        ``deadlines.final`` (else ``rerank_no_time``). Without it the stages run
        one after the other in their original order.

        ``prepared``: the request's decision about this query from
        ``prepare_recall_query``, when the caller already made it for other
        outbound uses. ``None`` makes it here. Only its ``outbound`` text
        reaches the embedding provider or the reranker; a withheld query
        skips both and recalls by keyword.

        ``trace``: optional caller-owned sink for the per-recall retrieval trace
        (``genesis.memory.recall_trace``). Only REFERENCES and one dict copy are
        dropped into it on this path (the ranked lane lists, the pre-rerank fused
        scores, raw reranker scores, the final results); the per-candidate record
        is assembled off-path by the caller. ``trace["trace_id"]`` (if set) is
        stamped onto the ``recall_fired`` event as the join key. ``None`` (every
        caller but the proactive endpoint) is a byte-for-byte no-op.

        ``rerank_timeout_s``: optional wall-clock bound on the cross-encoder
        rerank stage ONLY (latency-budgeted callers, e.g. the per-prompt
        proactive path). On expiry the stage degrades to RRF order — the
        same contract as a reranker API failure. ``None`` (default, all
        deep-search callers) keeps the reranker's own HTTP timeout as the
        only bound.

        ``stats``: optional caller-owned dict populated with rerank stage
        telemetry (``rerank_executed``, ``rerank_ms``, ``rerank_timed_out``)
        plus per-stage read timings (``vector_ms``, ``event_ms``, ``expand_ms``,
        ``fts_ms``, ``expired_ms``, ``activation_ms``, ``breadcrumbs_ms``,
        ``assembly_ms``). These decompose the ``recall`` wall-time so a residual
        (e.g. read-lock contention) is attributable to a stage from the journal
        alone. Caller-owned so concurrent recalls on the shared retriever can
        never race each other's numbers.

        ``defer_side_effects``: when True, the post-result WRITE-BACKS and
        eval/telemetry emits (retrieved_count bumps, ``recall_fired`` +
        diagnostics, entity-lane shadow) are moved OFF the caller's latency
        path into one background ``tracked_task`` — the results return
        immediately. For the per-prompt proactive path (follow-up ac27b693),
        where those writes were the dominant serialized cost under concurrent
        sessions. Mutually exclusive with ``event_id_sink`` (which needs the
        emitted id synchronously): a caller passing a sink keeps inline emits.
        All deferred writes are already individually best-effort, so a shutdown
        cancellation loses at most one prompt's usage bumps.

        Source selection:
            - ``source=None`` (default): classify the query's intent and
              use ``intent.recommended_source``. WHY/WHEN/WHERE/STATUS
              route to episodic; WHAT/HOW/GENERAL route to ``both`` and
              let RRF + activation sort the candidates.
            - ``source='episodic' | 'knowledge' | 'both'``: explicit
              override; intent inference is skipped for the source
              decision but still informs RRF biasing.

        ``skip_writeback``: optional predicate over the assembled
        ``RetrievalResult``s — items it returns True for are excluded from
        the retrieved_count/activation write-backs (enforce-drop surfaces
        pass their drop predicate so blocked items gain no retrieval
        credit). Fail-open: a raising predicate restores full write-backs.

            Callers that want to force ``both`` regardless of intent
            should pass ``source='both'`` explicitly.

        Subsystem filtering (mutually exclusive):
            - ``include_subsystem=False`` (default): exclude all
              automated-subsystem writes (ego/triage/reflection) —
              user-facing queries see user content only.
            - ``include_subsystem=True``: no filter — return everything.
            - ``include_subsystem=["ego"]``: user content + named
              subsystems (additive mode).
            - ``only_subsystem="ego"``: return ONLY rows from the named
              subsystem(s) — user content excluded. Used by ego's own
              self-recall path.
        """
        _t0 = time.monotonic()

        # Resolve subsystem-filter API → primitives shared with drift_recall
        # and the underlying Qdrant + FTS5 calls.
        exclude_subsystems, include_only_subsystems = _resolve_subsystem_filter(
            include_subsystem,
            only_subsystem,
        )

        # Classify intent up-front — used for both source-selection
        # (when source is None) and RRF bias (always, downstream).
        intent = classify_intent(query)

        if source is None:
            source = intent.recommended_source
        if source not in _SOURCE_TO_COLLECTIONS:
            msg = f"source must be one of {list(_SOURCE_TO_COLLECTIONS)}, got {source!r}"
            raise ValueError(msg)

        collections = _SOURCE_TO_COLLECTIONS[source]
        candidate_limit = limit * 3

        # 1. Decide once what of the query may leave the box, then embed it
        # (with fallback to FTS5-only). Timed: on the proactive path without a
        # budget this is the SECOND embed of the same text (a cache hit when
        # warm); with ``deadlines`` it is the request's only embed.
        _ts_embed = time.monotonic()
        recall_query = await resolve_recall_query(query, self._db, prepared)
        # The lanes report into a sink even when the caller passed no stats.
        lane_stats: dict = stats if stats is not None else {}

        async def _outbound_lane() -> tuple[bool, list[dict], dict[str, dict]]:
            if deadlines is None:
                vector, embedding_available = await self._embed_query(recall_query)
            else:
                # The embed writes its sub-timers and a deadline cut straight
                # into the stats, so a lane abandoned mid-embed still shows
                # where its time went (cache read, provider, cache write).
                vector, embedding_available = await self._embed_query(
                    recall_query,
                    deadline=deadlines.lanes - _EMBED_HEAD_START_S,
                    sink=lane_stats,
                )
            if stats is not None:
                stats["reembed_ms"] = round((time.monotonic() - _ts_embed) * 1000, 1)
            if deadlines is not None:
                # Written the moment the embed returns, so a cancel later in
                # the request still knows whether an embedding existed.
                lane_stats["embed_done"] = True
                lane_stats["embedding_available"] = embedding_available
                if vector is not None:
                    lane_stats["query_vector"] = vector
                if recall_query.outbound is None:
                    lane_stats["withheld_reason"] = recall_query.reason or "withheld"

            # 2. Qdrant vector search across collections (skip if no embedding)
            qdrant_results: list[dict] = []
            qdrant_by_id: dict[str, dict] = {}
            if embedding_available and vector is not None:
                _ts = time.monotonic()
                qdrant_results, qdrant_by_id = await self._gather_vector_candidates(
                    vector=vector,
                    collections=collections,
                    candidate_limit=candidate_limit,
                    wing=wing,
                    room=room,
                    life_domain=life_domain,
                    project_type=project_type,
                    exclude_subsystems=exclude_subsystems,
                    include_only_subsystems=include_only_subsystems,
                    include_deprecated=include_deprecated,
                    stats=stats,
                )
                if stats is not None:
                    stats["vector_ms"] = round((time.monotonic() - _ts) * 1000, 1)
            return embedding_available, qdrant_results, qdrant_by_id

        async def _local_lane() -> tuple[list[str], str, list[dict], dict[str, dict], dict]:
            # 2b. Event-calendar search (temporal queries)
            _ts = time.monotonic()
            event_memory_ids = await self._gather_event_candidates(
                query,
                intent,
                candidate_limit,
            )
            if stats is not None:
                stats["event_ms"] = round((time.monotonic() - _ts) * 1000, 1)

            # 2c. Expand query via tag co-occurrence (SWR — stale index rebuilds in
            # the background, never inline on this path; see intent.expand_query)
            _ts = time.monotonic()
            fts_query, fts_fallback_query = await self._expand_fts_query(
                query,
                collections,
                expand_query_terms=expand_query_terms,
                extra_fts_terms=extra_fts_terms,
            )
            if stats is not None:
                stats["expand_ms"] = round((time.monotonic() - _ts) * 1000, 1)

            # 3. FTS5 text search (using expanded query)
            _ts = time.monotonic()
            fts_info: dict = {}
            fts_results, fts_by_id = await self._gather_fts_candidates(
                query=query,
                fts_query=fts_query,
                fallback_query=fts_fallback_query,
                collections=collections,
                candidate_limit=candidate_limit,
                exclude_subsystems=exclude_subsystems,
                include_only_subsystems=include_only_subsystems,
                include_deprecated=include_deprecated,
                info=fts_info,
            )
            if stats is not None:
                stats["fts_ms"] = round((time.monotonic() - _ts) * 1000, 1)
            return event_memory_ids, fts_query, fts_results, fts_by_id, fts_info

        if deadlines is None:
            embedding_available, qdrant_results, qdrant_by_id = await _outbound_lane()
            event_memory_ids, fts_query, fts_results, fts_by_id, _fts_info = await _local_lane()
        else:
            # P9: both lanes at once; take what is back at the lanes deadline.
            _ts = time.monotonic()
            outbound = asyncio.ensure_future(_outbound_lane())
            local = asyncio.ensure_future(_local_lane())
            for lane in (outbound, local):
                lane.add_done_callback(_reap_lane)
            try:
                done = await _wait_for_lanes([outbound, local], deadlines.lanes)
                if local not in done and outbound in done and not outbound.result()[2]:
                    # The outbound lane came back with no candidates (a withheld
                    # prompt, a failed embed, a search with no hits), so the
                    # keyword lane is the only source left. Wait for it as when
                    # neither lane is back: answering now would be an empty 200,
                    # which takes the hook's own fallback away.
                    done |= await _wait_for_lanes([local], deadlines.lanes)
            except asyncio.CancelledError:
                lane_stats["lanes_wait_ms"] = round((time.monotonic() - _ts) * 1000, 1)
                if not outbound.done():
                    lane_stats["vector_lane_missing"] = True
                if not local.done():
                    lane_stats["fts_lane_missing"] = True
                raise
            finally:
                # Cancelling an unfinished lane returns at once: a vector search
                # already in its worker thread runs on and is discarded (bounded
                # by the client's own timeout), as on a route cancel.
                for lane in (outbound, local):
                    if not lane.done():
                        lane.cancel()
            lane_stats["lanes_wait_ms"] = round((time.monotonic() - _ts) * 1000, 1)
            if outbound in done:
                embedding_available, qdrant_results, qdrant_by_id = outbound.result()
            else:
                lane_stats["vector_lane_missing"] = True
                # An embed that finished keeps its verdict (its vector stays in
                # stats); only the search results are missing, and empty lists
                # fuse exactly like no list.
                embedding_available = bool(lane_stats.get("embedding_available"))
                qdrant_results, qdrant_by_id = [], {}
            if local in done:
                event_memory_ids, fts_query, fts_results, fts_by_id, _fts_info = local.result()
            else:
                lane_stats["fts_lane_missing"] = True
                event_memory_ids, fts_query = [], query
                fts_results, fts_by_id, _fts_info = [], {}, {}
        if trace is not None:
            # Set BEFORE the zero-hit early return below, so a completed recall
            # with no candidates is distinguishable from a partial trace.
            trace["recall_limit"] = limit
            trace["embedding_available"] = embedding_available
            # True when tag expansion AND/OR the file-keyword lane rewrote the
            # FTS expression — deliberately not called 'expanded'.
            trace["fts_query_rewritten"] = fts_query != query
            # ONLY the inert-file-term fallback (``_gather_fts_candidates``).
            # search_ranked's own AND->OR retry and bare-term syntax retry are
            # not surfaced here, so the name says which fallback this is.
            trace["file_lane_fallback_used"] = bool(_fts_info.get("fallback_used"))
            trace["lane_hits"] = {
                "vector": len(qdrant_by_id),
                "fts": len(fts_by_id),
                "event": len(event_memory_ids),
            }

        # 4. Union of all candidate memory_ids
        all_ids = set(qdrant_by_id) | set(fts_by_id) | set(event_memory_ids)

        # 4b. Phase 1.5e: drop candidates past their bitemporal invalid_at.
        # (No-op on an empty set — guard the call so both empty exits share one
        # path below.)
        if all_ids:
            _ts = time.monotonic()
            all_ids, event_memory_ids = await self._filter_expired_candidates(
                all_ids,
                qdrant_by_id,
                fts_by_id,
                event_memory_ids,
            )
            if stats is not None:
                stats["expired_ms"] = round((time.monotonic() - _ts) * 1000, 1)
        if not all_ids:
            # No organic candidates from vector/FTS/event lanes. Still measure
            # whether the entity lane would surface something — its highest-value
            # case (Codex #1121 P2: don't skip the zero-hit path). No ranked
            # lists exist here, so lane novelty = its valid candidates.
            async def _zero_hit_shadow() -> None:
                await self._maybe_entity_lane_shadow(
                    query=query,
                    ranked_lists=[],
                    all_ids=set(),
                    limit=limit,
                    embedding_available=embedding_available,
                    recall_event_id=None,
                )
            # Same deferral contract as the has-results path (ac27b693): the
            # shadow probe is pure observation, so on the latency-budgeted
            # proactive path it must not run inline here either. Inert today
            # (entity_lane.mode: off), but keeps the zero-candidate prompt off
            # the shared connection if that mode is ever flipped to shadow.
            if (
                defer_side_effects
                and event_id_sink is None
                and _deferred_side_effects_inflight() < _DEFERRED_SIDE_EFFECT_CAP
            ):
                if _schedule_deferred_side_effects(
                    _zero_hit_shadow(), name="recall_zero_hit_shadow", db=self._db,
                ) is False:
                    await _zero_hit_shadow()
            else:
                await _zero_hit_shadow()
            if trace is not None:
                trace["zero_hit"] = True
            return []

        now_str = datetime.now(UTC).isoformat()

        # 5/5b. Batch-fetch link counts + compute activation scores
        _ts = time.monotonic()
        (
            activation_by_id,
            inbound_by_id,
            retrieved_count_by_id,
            created_at_by_id,
        ) = await self._compute_activations(all_ids, qdrant_by_id, now_str)
        if stats is not None:
            stats["activation_ms"] = round((time.monotonic() - _ts) * 1000, 1)

        # 6. Build ranked lists for RRF (or FTS5-only if no embedding)
        vector_ranked_dedup: list[str] = []
        seen: set[str] = set()
        if embedding_available:
            vector_ranked = [h["id"] for h in qdrant_results if h["id"] in all_ids]
            for mid in vector_ranked:
                if mid not in seen:
                    seen.add(mid)
                    vector_ranked_dedup.append(mid)

        # FTS5 rank is negative, lower = better; results already ordered by rank
        fts_ranked = [r["memory_id"] for r in fts_results if r["memory_id"] in all_ids]

        activation_ranked = sorted(all_ids, key=lambda m: activation_by_id[m], reverse=True)

        # 6b. Build intent-biased ranked list (empty for GENERAL — no bias)
        intent_ranked = _build_intent_ranked(
            intent,
            all_ids,
            qdrant_by_id,
            fts_by_id,
        )

        # 7. Fusion: RRF if we have vector results, otherwise FTS5 + activation only
        if embedding_available:
            ranked_lists = [vector_ranked_dedup, fts_ranked, activation_ranked]
        else:
            ranked_lists = [fts_ranked, activation_ranked]
        if intent_ranked:
            ranked_lists.append(intent_ranked)
        if event_memory_ids:
            ranked_lists.append(event_memory_ids)
        fused = _rrf_fuse(ranked_lists)
        if trace is not None:
            # References only (these lists are not mutated below) + ONE copy of
            # ``fused``, which rerank may replace and graph boost mutates.
            trace["lanes"] = {
                "vector": vector_ranked_dedup,
                "fts": fts_ranked,
                "event": event_memory_ids,
                "activation": activation_ranked,
                "intent": intent_ranked or [],
            }
            trace["fused"] = dict(fused)

        # 7.5 Cross-encoder reranking (optional, off by default) — the ONLY
        # post-fusion point where ``fused`` is reassigned rather than mutated.
        # Under a deadline the rerank runs only if its whole timebox still fits
        # before the final deadline; otherwise it is skipped outright (not a
        # timeout, so the shared breaker is not fed). Same condition
        # _maybe_rerank runs under, so a disabled reranker or a withheld query
        # is never reported as skipped for time. A caller that passes deadlines
        # but no timebox gets a rerank the deadline does not bound: it is
        # skipped only when no time is left at all (the one budgeted caller,
        # proactive_context, always passes a timebox).
        rerank_now = rerank
        if (
            deadlines is not None
            and rerank
            and self._reranker
            and self._reranker.enabled
            and fused
            and recall_query.outbound is not None
        ):
            left = deadlines.final - time.monotonic() - _RERANK_TAIL_S
            if left < (rerank_timeout_s if rerank_timeout_s is not None else 0.0) or left <= 0:
                rerank_now = False
                lane_stats["rerank_no_time"] = True
        fused = await self._maybe_rerank(
            query=recall_query.outbound,
            fused=fused,
            qdrant_by_id=qdrant_by_id,
            fts_by_id=fts_by_id,
            limit=limit,
            rerank=rerank_now,
            timeout_s=rerank_timeout_s,
            stats=stats,
            trace=trace,
        )

        # 7b. Graph boost: backlink + adjacency (floor-gated); mutates
        # ``fused`` in place.
        _ts = time.monotonic()
        graph_boost_applied = await self._apply_graph_boost(fused, inbound_by_id)
        if stats is not None:
            stats["breadcrumbs_ms"] = round((time.monotonic() - _ts) * 1000, 1)

        # 8. Filter by min_activation
        _ts_asm = time.monotonic()
        candidates = [mid for mid in fused if activation_by_id.get(mid, 0.0) >= min_activation]

        # 8b. Diversity penalty — collapse echo clusters
        # If multiple candidates have near-identical content (Jaccard ≥ 0.80),
        # penalize lower-ranked echoes to prevent sycophantic memory clusters
        # from dominating retrieval results.
        # Snapshot the pre-penalty scores first — the penalty mutates
        # ``fused`` in place, and J-9 must log retrieval QUALITY, not the
        # halved dedup artifact. ``fused`` (penalized) still drives ordering.
        raw_fused = dict(fused)
        if trace is not None:
            trace["post_rerank"] = raw_fused  # a copy already; read-only below
        candidates = _apply_diversity_penalty(
            candidates,
            fused,
            qdrant_by_id,
            fts_by_id,
        )

        # 9. Sort by fused score descending
        candidates.sort(key=lambda m: fused[m], reverse=True)

        # 9b. Filter FTS5-only candidates by wing/room/life_domain
        candidates = _filter_scope_fts_only(
            candidates,
            qdrant_by_id,
            fts_by_id,
            wing=wing,
            room=room,
            life_domain=life_domain,
        )

        # 10. Take top limit
        top = candidates[:limit]

        # (11/11b/11c retrieval write-backs moved BELOW step 12b — they need
        # the assembled results' stored origin_class for `skip_writeback`.)

        # 12. Build RetrievalResult objects
        results = _assemble_results(
            top=top,
            qdrant_by_id=qdrant_by_id,
            fts_by_id=fts_by_id,
            fused=fused,
            raw_fused=raw_fused,
            activation_by_id=activation_by_id,
            vector_ranked_dedup=vector_ranked_dedup,
            seen=seen,
            fts_ranked=fts_ranked,
            embedding_available=embedding_available,
            intent=intent,
        )

        # 12b. Stored-origin backfill (WS-3): a vector-only hit whose Qdrant
        # payload predates the origin_class payload backfill assembles with
        # origin_class=None (the FTS coalesce can't help when there's no FTS
        # row for it) — but memory_metadata has the value. Fill it here, at
        # the retriever, so EVERY RetrievalResult consumer (MCP recall/
        # proactive, voice, research, context injector) sees the stored origin
        # and the injection gate can't be bypassed by a stale payload. In the
        # steady state (payload backfill complete, store stamps at write) the
        # id list is empty and no query runs. Best-effort: on error, results
        # keep payload values.
        _no_origin = [r.memory_id for r in results if r.origin_class is None]
        if _no_origin:
            try:
                # RO-pool read (WS-3 injection-gate backfill): _ro_read re-reads
                # on self._db if the pool errs, so a transient pool miss returns
                # true origin data, never the fail-open None in the except below.
                _origin_by_id = await self._ro_read(memory_crud.origin_class_by_ids, _no_origin)
                results = [
                    dataclasses.replace(r, origin_class=_origin_by_id.get(r.memory_id))
                    if r.origin_class is None and _origin_by_id.get(r.memory_id)
                    else r
                    for r in results
                ]
            except Exception:
                logger.debug("origin_class backfill on recall failed", exc_info=True)

        try:
            attribution = await self._ro_read(
                memory_crud.relay_voice_by_ids, [r.memory_id for r in results],
            )
            results = _apply_relay_voice_attribution(results, attribution)
        except Exception:
            logger.debug("Relay voice attribution lookup failed", exc_info=True)

        if stats is not None:
            stats["assembly_ms"] = round((time.monotonic() - _ts_asm) * 1000, 1)
        if trace is not None:
            trace["results"] = [(r.memory_id, r.retrieval_score, r.score) for r in results]

        # 11/11b/11c. Retrieval write-backs (Qdrant counts, observation +
        # knowledge_units sync) — each individually swallowed. Runs AFTER
        # assembly + the 12b origin backfill so `skip_writeback` sees the
        # STORED origin: an item the caller will enforce-drop must not gain
        # retrieved_count/activation credit from the very recall that blocks
        # it (Codex #1048 — blocked external content would otherwise farm
        # ranking energy from dispatched sessions). With no predicate the
        # write-back set is identical to the pre-move behavior (all of `top`).
        _wb_ids = top
        if skip_writeback is not None:
            try:
                _wb_ids = [r.memory_id for r in results if not skip_writeback(r)]
            except Exception:
                logger.debug("skip_writeback predicate failed open", exc_info=True)
                _wb_ids = top

        # Snapshot the recall latency NOW: when the side effects are deferred,
        # the ``recall_fired`` emit runs later on a background task, so
        # recomputing (now - _t0) there would record the deferral delay, not the
        # actual recall time. Capture it here and pass the fixed value in.
        _recall_latency_ms = (time.monotonic() - _t0) * 1000

        async def _run_side_effects() -> None:
            """Post-result write-backs + J-9 emits + entity-lane shadow.

            Runs inline for deep-search callers (byte-for-byte the pre-change
            behavior) or as ONE background ``tracked_task`` for the latency-
            budgeted proactive path (``defer_side_effects``). Every step is
            already individually best-effort — a failure never blocks results.
            """
            # 11/11b/11c. Retrieval write-backs (Qdrant counts, observation +
            # knowledge_units sync). Runs AFTER assembly + the 12b origin
            # backfill so `skip_writeback` saw the STORED origin (Codex #1048).
            await self._record_retrievals(_wb_ids, qdrant_by_id, fts_by_id, now_str)

            # J-9 eval: log recall event for memory retrieval quality measurement
            from genesis.eval.j9_hooks import (
                emit_recall_diagnostics,
                emit_recall_fired,
            )

            # J-9 logs the PRE-diversity-penalty scores. ``score`` is an
            # ordering value (echo penalty applied); logging it understated the
            # quality of penalized results in top_scores/mean_score/score_spread
            # and skewed the entrenchment correlation.
            _scores = [r.retrieval_score for r in results]
            # MEM-005: entrenchment signal (monitor-only) — see _entrenchment_metrics.
            _entrenchment, _mean_retrieved, _mean_age_days = _entrenchment_metrics(
                results,
                _scores,
                retrieved_count_by_id,
                created_at_by_id,
                now_str,
            )

            recall_event_id = await emit_recall_fired(
                self._db,
                query=recall_query.outbound,
                query_withheld=recall_query.withheld,
                result_count=len(results),
                top_scores=[r.retrieval_score for r in results[:5]],
                memory_ids=[r.memory_id for r in results[:10]],
                latency_ms=_recall_latency_ms,
                source=source,
                intent_category=intent.category,
                graph_boost_applied=graph_boost_applied,
                mean_score=sum(_scores) / len(_scores) if _scores else None,
                wing=wing,
                entrenchment_corr=_entrenchment,
                mean_retrieved_count=_mean_retrieved,
                mean_age_days=_mean_age_days,
                trace_id=trace.get("trace_id") if trace is not None else None,
            )

            # MEM-003: hand the emitted event id back to an MCP caller so it can
            # enrich THIS event instead of emitting a second recall_fired. Only
            # the inline path carries a sink — a deferred caller passes None
            # (guaranteed by the defer guard below), so no id is lost.
            if event_id_sink is not None and recall_event_id is not None:
                event_id_sink.append(recall_event_id)

            # Recall diagnostics: capture intermediate pipeline metrics
            _overlap = len(set(qdrant_by_id) & set(fts_by_id))
            await emit_recall_diagnostics(
                self._db,
                recall_event_id=recall_event_id,
                qdrant_pool_size=len(qdrant_by_id),
                fts_pool_size=len(fts_by_id),
                event_pool_size=len(event_memory_ids),
                total_candidates=len(all_ids),
                overlap_count=_overlap,
                score_spread=round(max(_scores) - min(_scores), 4) if _scores else None,
                embedding_available=embedding_available,
                intent_category=intent.category,
                intent_confidence=intent.confidence,
                query_expanded=fts_query != query,
            )

            # Entity-lane SHADOW probe (off by default; entity_lane.mode: shadow).
            # Pure observation that appends one eval_event and NEVER touches
            # ``results``. Placed after the write-backs so its insert_event
            # commit can't flush partial recall state.
            await self._maybe_entity_lane_shadow(
                query=query,
                ranked_lists=ranked_lists,
                all_ids=all_ids,
                limit=limit,
                embedding_available=embedding_available,
                recall_event_id=recall_event_id,
            )

        # Defer only when the caller opted in AND isn't waiting on the emitted
        # event id (``event_id_sink`` needs it synchronously). Otherwise run
        # inline — byte-for-byte the pre-change behavior for deep-search callers.
        # Defer only when the caller opted in, isn't waiting on the emitted id,
        # AND we're under the in-flight backstop. The backstop bounds memory:
        # each deferred task pins ``results``/candidate maps until it drains, so
        # a sustained burst that outruns the drain rate falls back to inline
        # (queue pressure trades latency for inline completion; shutdown refuses
        # new work, and accepted jobs remain best effort rather than durable).
        if (
            defer_side_effects
            and event_id_sink is None
            and _deferred_side_effects_inflight() < _DEFERRED_SIDE_EFFECT_CAP
        ):
            if _schedule_deferred_side_effects(
                _run_side_effects(), name="recall_side_effects", db=self._db,
            ) is False:
                await _run_side_effects()
        else:
            await _run_side_effects()

        return results

    # --- recall() stage helpers (read-only gathers/computes) ---
    # Bodies are verbatim moves out of recall(); the orchestration order,
    # guards, and early returns live in recall() itself.

    async def _embed_query(
        self,
        recall_query: RecallQuery,
        *,
        deadline: float | None = None,
        sink: dict | None = None,
    ) -> tuple[list[float] | None, bool]:
        """Stage 1: embed the request's authorized query text, degrading to
        FTS5-only when it is withheld or embedding fails.

        ``deadline`` bounds each embedding attempt (``EmbeddingProvider.embed``);
        a cut sets ``sink["embed_deadline_hit"]``. ``sink`` also receives the
        embed's sub-timers. Returns ``(vector, embedding_available)``.
        """
        embedding_available = True
        vector = None
        started = time.monotonic()
        try:
            vector = await embed_prepared(
                self._embeddings, recall_query, deadline=deadline, sink=sink
            )
            # Fire the call-site heartbeat OFF the hot path (ac27b693): it's
            # best-effort telemetry, and blocking embed_ms on this write — which
            # queues behind the whole server's writes under load — is pure
            # latency waste. Nothing reads call_site_last_run synchronously
            # during recall, so a fire-and-forget task is correct here.
            try:
                spawn_database_task(
                    self._db,
                    record_last_run(
                        self._db,
                        "21b_query_embedding",
                        provider="embedding",
                        model_id="cloud-primary",
                        response_text="Query embedding completed",
                    ),
                    name="embed_last_run",
                )
            except DatabaseScopeError:
                logger.debug("Embedding heartbeat refused by database admission")
        except QueryEmbeddingWithheld as exc:
            embedding_available = False
            logger.debug("Recall query embedding withheld: %s", exc)
        except EmbeddingDeadlineExceeded:
            embedding_available = False
            if sink is not None:
                sink["embed_deadline_hit"] = True
            logger.warning(
                "Recall embed cut at its deadline after %.1f s, falling back to FTS5-only retrieval",
                time.monotonic() - started,
            )
        except EmbeddingUnavailableError:
            embedding_available = False
            logger.warning("Embedding unavailable, falling back to FTS5-only retrieval")
        else:
            took = time.monotonic() - started
            # Only where the embed is timed in parts (a sink, so the budgeted
            # path): without them a slow disk-cache read and a slow provider
            # read the same, and the unbudgeted path is left as it was.
            if sink is not None and took > _SLOW_RECALL_EMBED_S:
                logger.warning(
                    "Recall embed took %.1f s (cache read %s ms, provider %s ms, cache write %s ms)",
                    took,
                    sink.get("embed_cache_get_ms", 0.0),
                    sink.get("embed_remote_ms", 0.0),
                    sink.get("embed_cache_put_ms", 0.0),
                )
        return vector, embedding_available

    async def _gather_vector_candidates(
        self,
        *,
        vector: list[float],
        collections: list[str],
        candidate_limit: int,
        wing: str | None,
        room: str | None,
        life_domain: str | None,
        project_type: str | None,
        exclude_subsystems: list[str] | None,
        include_only_subsystems: list[str] | None,
        include_deprecated: bool,
        stats: dict | None = None,
    ) -> tuple[list[dict], dict[str, dict]]:
        """Stage 2: Qdrant vector search across collections.

        Returns ``(qdrant_results, qdrant_by_id)`` — the score-sorted hit
        list and a first-hit-wins dedup map.

        ``stats`` (optional) receives where each search is, so a request
        cancelled mid-stage still says: ``vector_planned`` (collections to
        search) and ``vector_submitted`` are written here on the loop;
        ``vector_started``, ``vector_queue_ms``, ``vector_done`` and
        ``vector_call_ms`` by the worker thread (:func:`_timed_search`).
        submitted > started = waiting for a thread; started > done = inside the
        client call; submitted == done with no ``vector_ms`` = waiting to resume.
        """
        qdrant_results: list[dict] = []
        qdrant_by_id: dict[str, dict] = {}
        if stats is not None:
            stats["vector_planned"] = len(collections)
        for coll in collections:
            # Qdrant's client is SYNCHRONOUS (no AsyncQdrantClient exists in
            # Genesis), so offload each blocking search to a worker thread — it
            # must never block the shared event loop while other coroutines (other
            # recalls, the rest of the server) are waiting, which matters under
            # the user's 5-7 concurrent-session norm (ac27b693, PR-2). track_operation
            # stays ON the event loop wrapping the await, so per-collection
            # "qdrant.search" telemetry (the provider:qdrant_unreachable signal in
            # mcp/health/errors.py) is byte-identical to the inline version, and
            # The resource helper re-raises Qdrant errors after settlement.
            if stats is not None:
                stats["vector_submitted"] = stats.get("vector_submitted", 0) + 1
            with track_operation(self._embeddings.tracker, "qdrant.search"):
                hits = await run_resource_thread(
                    self._db,
                    _timed_search,
                    stats,
                    time.monotonic(),
                    self._qdrant,
                    collection=coll,
                    query_vector=vector,
                    limit=candidate_limit,
                    wing=wing,
                    room=room,
                    life_domain=life_domain,
                    project_type=project_type,
                    exclude_subsystems=exclude_subsystems,
                    include_only_subsystems=include_only_subsystems,
                    include_deprecated=include_deprecated,
                )
            for hit in hits:
                hit["_collection"] = coll
            qdrant_results.extend(hits)

        qdrant_results.sort(key=lambda h: h["score"], reverse=True)

        for hit in qdrant_results:
            mid = hit["id"]
            if mid not in qdrant_by_id:
                qdrant_by_id[mid] = hit
        return qdrant_results, qdrant_by_id

    async def _gather_event_candidates(
        self,
        query: str,
        intent: QueryIntent,
        candidate_limit: int,
    ) -> list[str]:
        """Stage 2b: event-calendar search for temporal queries.

        (Intent classified at the top of recall(); reused downstream for
        RRF bias in step 7 and for the temporal-marker check here.)
        """
        event_memory_ids: list[str] = []
        if intent.category == "WHEN" or _has_temporal_markers(query):
            try:
                from genesis.memory.temporal import parse_temporal_reference

                time_range = parse_temporal_reference(query)
                if time_range:
                    from genesis.db.crud import memory_events

                    event_memory_ids = await self._ro_read(
                        memory_events.get_memory_ids_in_range,
                        time_range[0],
                        time_range[1],
                        limit=candidate_limit,
                    )
            except Exception:
                logger.warning("Event-calendar search failed", exc_info=True)
        return event_memory_ids

    async def _expand_fts_query(
        self,
        query: str,
        collections: list[str],
        *,
        expand_query_terms: bool,
        extra_fts_terms: list[str] | None = None,
    ) -> tuple[str, str | None]:
        """Stage 2c: expand the FTS query via tag co-occurrence (degrades to
        the original query on failure).

        ``extra_fts_terms`` (proactive hook's file-context keywords) are
        OR-appended so a memory can surface on a recent-file term alone —
        preserving the old subprocess hook's file-keyword lane. FTS-only:
        they never touch the embedding or intent. Appended in boolean form.
        When they're present the result differs from ``query`` and the caller's
        ``fts_is_boolean`` flag flips on automatically.

        Each extra term is sanitised through ``fts5_term`` and dropped if nothing
        survives. This docstring previously claimed that ``search_ranked``'s
        ``_prepare_fts5(boolean=True)`` "re-sanitizes, so raw terms can't cause
        an FTS5 syntax error" — that was FALSE. Sanitising the finished
        expression reduces a punctuation-only term to whitespace and leaves
        ``(retrieval py OR  )``, which is parenthesis-balanced (so it passes the
        only structural check there) and then fails in FTS5 with ``syntax error
        near ")"``. These terms are FILE keywords, so punctuation is routine and
        the old ``if t`` filter caught only the empty string, not ``"---"``.
        """
        fts_query = query
        if expand_query_terms:
            try:
                fts_query = await expand_query(
                    query,
                    self._qdrant,
                    collections,
                    max_expansions=5,
                    db=self._db,
                )
            except Exception:
                logger.warning("Query expansion failed, using original", exc_info=True)
        fallback: str | None = None
        if extra_fts_terms:
            safe_terms = [t for t in (fts5_term(t) for t in extra_fts_terms) if t]
            # This lane is a TOP-LEVEL disjunction, so terms FTS5's bm25 treats
            # as inert (in >= half the rows — e.g. ``genesis``/``memory`` from a
            # src/genesis/memory/... path, which every row carries as a tag) are
            # dropped: they add only ~0-scored rows but force FTS5 to score the
            # whole corpus. That is rank-neutral only while the selective part
            # FILLS the candidate window — RRF consumes positions, not bm25
            # magnitude, so in an underfilled window the inert term's rows were
            # the remaining candidates. So the unpruned expression is returned as
            # ``fallback`` and ``_gather_fts_candidates`` runs it when the pruned
            # query comes back short. MEASURED on a 100k-row copy over 150 real
            # recent queries with a 4-term file lane: FTS stage p50 456→115ms,
            # p95 1291→614ms; top-48 set identical on 144/150, every difference a
            # near-tie swap at ranks 44–48. See ``_fts.drop_bm25_inert_terms``.
            kept = await self._ro_read(drop_bm25_inert_terms, safe_terms) if safe_terms else []
            base = fts_query
            # The raw prompt enters boolean mode here as an implicit-AND group, so a
            # long paste would AND every one of its words. Bounded only when it
            # exceeds the cap, so a short prompt keeps its exact form, and only when
            # it IS the raw prompt: an expanded expression is already bounded and
            # must not be re-tokenised. The cap is judged by EVERY word the raw
            # prompt puts into the MATCH, not only the meaningful ones: a long paste
            # of stopwords filters to few or no terms, yet would reach FTS5 whole.
            if base == query and fts5_query_tokens(query) > FTS_MAX_TERMS:
                # The same meaningful tokens as the expanded query (site A); when
                # there are none, the words themselves, as the OR retry does.
                raw = _tokenize_query(query) or re.findall(r"\w+", query.lower())
                base = " ".join(bounded_terms(raw, site="lane-base"))
            if kept:
                fts_query = f"({base}) OR ({' OR '.join(kept)})"
            elif safe_terms:
                # Whole lane inert: keep the base PARENTHESISED so it stays on the
                # same boolean path the unpruned ``(base) OR (…)`` took, instead of
                # silently entering the non-boolean AND→OR-retry path.
                fts_query = f"({base})"
            if len(kept) != len(safe_terms):
                fallback = f"({base}) OR ({' OR '.join(safe_terms)})"
        return fts_query, fallback

    async def _gather_fts_candidates(
        self,
        *,
        query: str,
        fts_query: str,
        collections: list[str],
        candidate_limit: int,
        exclude_subsystems: list[str] | None,
        include_only_subsystems: list[str] | None,
        include_deprecated: bool,
        fallback_query: str | None = None,
        info: dict | None = None,
    ) -> tuple[list[dict], dict[str, dict]]:
        """Stage 3: FTS5 text search using the expanded query.

        FTS5 respects the caller's source choice — searching the wrong
        pool here is how knowledge_base entries flood episodic recall
        results purely by candidate volume. When source="both" we pass
        None so FTS5 sees every row; for a single-collection source we
        filter at the SQL level so the candidate set matches Qdrant's
        filtered search and RRF fuses comparable lists.

        ``fallback_query`` (set only when inert file terms were pruned — see
        ``_expand_fts_query``) is the unpruned expression; it runs only when the
        pruned query returns fewer than ``candidate_limit`` rows, so the cheap
        query answers whenever it fills the window and the original behaviour
        is kept exactly when it does not.

        Returns ``(fts_results, fts_by_id)``.
        """
        fts_is_boolean = fts_query != query  # expansion produced boolean syntax
        fts_collection = collections[0] if len(collections) == 1 else None

        async def _search(q: str, boolean: bool) -> list[dict]:
            return await self._ro_read(
                memory_crud.search_ranked,
                query=q,
                collection=fts_collection,
                limit=candidate_limit,
                boolean=boolean,
                exclude_subsystems=exclude_subsystems,
                include_only_subsystems=include_only_subsystems,
                include_deprecated=include_deprecated,
            )

        fts_results = await _search(fts_query, fts_is_boolean)
        if fallback_query is not None and len(fts_results) < candidate_limit:
            fts_results = await _search(fallback_query, True)
            if info is not None:
                info["fallback_used"] = True

        fts_by_id: dict[str, dict] = {}
        for row in fts_results:
            mid = row["memory_id"]
            if mid not in fts_by_id:
                fts_by_id[mid] = row
        return fts_results, fts_by_id

    async def _filter_expired_candidates(
        self,
        all_ids: set[str],
        qdrant_by_id: dict[str, dict],
        fts_by_id: dict[str, dict],
        event_memory_ids: list[str],
    ) -> tuple[set[str], list[str]]:
        """Stage 4b (Phase 1.5e): drop candidates past their bitemporal
        invalid_at.

        FTS5 already filtered (search_ranked has SQL WHERE on invalid_at);
        Qdrant and the event calendar don't see invalid_at, so a batched
        lookup here catches their candidates before we waste activation/
        link computation on expired rows.
        Wrapped in try/except: a DB failure here should degrade to
        "no expiry filter applied" rather than crash the entire recall.

        **Mutates ``qdrant_by_id``/``fts_by_id`` in place** (pops expired
        ids); returns the shrunk ``(all_ids, event_memory_ids)``.
        """
        try:
            expired = await self._ro_read(_expired_candidate_ids, all_ids)
        except Exception:
            logger.warning(
                "invalid_at filter failed, returning unfiltered candidates",
                exc_info=True,
            )
            expired = set()
        if expired:
            all_ids -= expired
            for mid in expired:
                qdrant_by_id.pop(mid, None)
                fts_by_id.pop(mid, None)
            event_memory_ids = [m for m in event_memory_ids if m not in expired]

        # Ghost filter: a VECTOR-ONLY candidate (Qdrant hit, no FTS hit) with
        # no memory_metadata row is a deleted memory's leftover point — its
        # payload would resurface deleted content until the nightly reconcile
        # sweep. Scoped to vector-only ids ON PURPOSE: an FTS row without
        # metadata is legacy pre-metadata content and stays recallable (the
        # long-standing fail-open). Same degrade-open posture as the expiry
        # filter: a DB failure keeps candidates rather than crashing recall.
        vector_only = {mid for mid in all_ids if mid in qdrant_by_id and mid not in fts_by_id}
        if vector_only:
            try:
                ghost_ids = await self._ro_read(metadata_missing_ids, vector_only)
            except Exception:
                logger.warning(
                    "ghost filter failed, returning unfiltered candidates",
                    exc_info=True,
                )
                ghost_ids = set()
            if ghost_ids:
                logger.info(
                    "recall: dropped %d ghost candidate(s) (vector without metadata row)",
                    len(ghost_ids),
                )
                all_ids -= ghost_ids
                for mid in ghost_ids:
                    qdrant_by_id.pop(mid, None)
                event_memory_ids = [m for m in event_memory_ids if m not in ghost_ids]
        return all_ids, event_memory_ids

    async def _compute_activations(
        self,
        all_ids: set[str],
        qdrant_by_id: dict[str, dict],
        now_str: str,
    ) -> tuple[dict[str, float], dict[str, int], dict[str, int], dict[str, str]]:
        """Stages 5/5b: batch-fetch link counts (replaces N+1 per-ID loop)
        and compute activation scores using the batched link data.

        Returns ``(activation_by_id, inbound_by_id, retrieved_count_by_id,
        created_at_by_id)`` — inbound counts feed graph boost in step 7b;
        the MEM-005 maps capture retrieval frequency + age per id to measure
        (not act on) whether the activation loop entrenches frequently-
        retrieved memories.
        """
        link_counts = await self._ro_read(memory_links.batch_link_counts, list(all_ids))

        # FTS-only rows (no Qdrant hit) otherwise fall back to now_str for
        # created_at, giving them an unearned recency = exp(0) = 1.0 and a
        # phantom age of 0 in the MEM-005 entrenchment metric. Fetch their
        # real created_at from memory_metadata (NOT NULL there); legacy FTS
        # ghosts with no metadata row keep the now_str fallback below.
        fts_only_ids = [mid for mid in all_ids if mid not in qdrant_by_id]
        meta_created_at = (
            await self._ro_read(memory_crud.batch_created_at, fts_only_ids) if fts_only_ids else {}
        )

        activation_by_id: dict[str, float] = {}
        inbound_by_id: dict[str, int] = {}  # saved for graph boost in step 7b
        retrieved_count_by_id: dict[str, int] = {}
        created_at_by_id: dict[str, str] = {}
        for mid in all_ids:
            total_links, inbound_links = link_counts.get(mid, (0, 0))
            inbound_by_id[mid] = inbound_links

            qdrant_hit = qdrant_by_id.get(mid)
            if qdrant_hit:
                payload = qdrant_hit.get("payload", {})
                confidence = payload.get("confidence", 0.5)
                created_at = payload.get("created_at", now_str)
                retrieved_count = payload.get("retrieved_count", 0)
            else:
                confidence = 0.5
                created_at = meta_created_at.get(mid, now_str)
                retrieved_count = 0

            mem_class = payload.get("memory_class", "fact") if qdrant_hit else "fact"
            act = compute_activation(
                confidence=confidence,
                created_at=created_at,
                retrieved_count=retrieved_count,
                link_count=total_links,
                source=payload.get("source", "") if qdrant_hit else "",
                tags=payload.get("tags") or [] if qdrant_hit else [],
                now=now_str,
                memory_class=mem_class,
                last_retrieved_at=payload.get("last_retrieved_at") if qdrant_hit else None,
            )
            activation_by_id[mid] = act.final_score
            retrieved_count_by_id[mid] = retrieved_count
            created_at_by_id[mid] = created_at
        return activation_by_id, inbound_by_id, retrieved_count_by_id, created_at_by_id

    # --- recall() stage helpers (mutators / side effects) ---

    async def _maybe_rerank(
        self,
        *,
        query: str | None,
        fused: dict[str, float],
        qdrant_by_id: dict[str, dict],
        fts_by_id: dict[str, dict],
        limit: int,
        rerank: bool,
        timeout_s: float | None = None,
        stats: dict | None = None,
        trace: dict | None = None,
    ) -> dict[str, float]:
        """Stage 7.5: cross-encoder reranking (optional, off by default).

        ``query`` is the request's authorized outbound text. ``None`` (the
        query was withheld) keeps RRF order without calling the reranker.

        Voyage scores live in a different range (0.0–1.0) than RRF scores
        (~0.01–0.05). To keep the score space uniform for graph boost and
        final sort, we replace the entire fused dict with positional scores
        derived from the reranker's ordering. Candidates the reranker
        didn't score are dropped — if they lacked content or fell below
        top_k, they weren't strong enough to keep.

        ``timeout_s`` bounds the reranker call for latency-budgeted callers;
        on expiry the stage keeps RRF order (identical to an API failure,
        which already returns ``[]``). ``stats`` (caller-owned) records
        whether reranking actually EXECUTED — distinct from "was requested":
        a missing API key, empty candidate set, API failure, or timebox
        expiry all leave results in RRF order while ``rerank=True``.

        Returns the SAME ``fused`` object when reranking is skipped, or a
        replacement positional-score dict when it ran.
        """
        if stats is not None:
            stats.setdefault("rerank_executed", False)
        if rerank and self._reranker and self._reranker.enabled and fused:
            if query is None:
                if stats is not None:
                    stats["rerank_skipped_query_withheld"] = True
                return fused
            rerank_candidates = sorted(
                fused,
                key=fused.get,
                reverse=True,  # type: ignore[arg-type]
            )[: limit * 3]
            rerank_docs: list[dict[str, str]] = []
            for mid in rerank_candidates:
                content = ""
                qhit = qdrant_by_id.get(mid)
                if qhit:
                    content = qhit.get("payload", {}).get("content", "")
                elif mid in fts_by_id:
                    content = fts_by_id[mid].get("content", "")
                if content:
                    rerank_docs.append({"id": mid, "text": content})
            if rerank_docs:
                # Rerank resilience (ac27b693, PR-3): skip straight to the
                # RRF+graph floor rather than pay a doomed Voyage call. Breaker
                # (open only after repeated genuine hangs) first, then the
                # account-global rate gate — a denied gate means we'd exceed
                # Voyage's RPM (free tier = 3 RPM), so skipping INSTANTLY beats
                # burning a 429 round-trip. Both are optional; unset (eval/tests/
                # kill switch) = today's unguarded behavior.
                if self._rerank_breaker is not None and not self._rerank_breaker.is_available():
                    if stats is not None:
                        stats["rerank_skipped_breaker_open"] = True
                    return fused
                if self._rerank_gate is not None and not await self._rerank_gate.try_acquire():
                    if stats is not None:
                        stats["rerank_skipped_ratelimited"] = True
                    return fused
                t0 = time.monotonic()
                coro = self._reranker.rerank(
                    query,
                    rerank_docs,
                    top_k=limit * 2,
                )
                try:
                    if timeout_s is not None:
                        reranked = await asyncio.wait_for(coro, timeout=timeout_s)
                    else:
                        reranked = await coro
                except TimeoutError:
                    logger.warning(
                        "Rerank exceeded %.1fs timebox — keeping RRF order",
                        timeout_s,
                    )
                    # A timebox expiry is a genuine hang (NOT a 429) → feed the
                    # breaker so a persistently-slow Voyage trips it OPEN and we
                    # skip instantly during the cooldown. 429/empty returns never
                    # reach here and never trip it — the rate gate is the RPM brake.
                    if self._rerank_breaker is not None:
                        from genesis.routing.types import ErrorCategory

                        self._rerank_breaker.record_failure(ErrorCategory.TIMEOUT)
                    if stats is not None:
                        stats["rerank_timed_out"] = True
                        stats["rerank_ms"] = round((time.monotonic() - t0) * 1000, 1)
                    return fused
                if stats is not None:
                    stats["rerank_ms"] = round((time.monotonic() - t0) * 1000, 1)
                if reranked:
                    # A real result set proves Voyage responsive → heal the breaker
                    # (resets consecutive failures / closes a HALF_OPEN). An empty
                    # return (429/5xx) is left as no-signal: RRF floor, no trip.
                    if self._rerank_breaker is not None:
                        self._rerank_breaker.record_success()
                    if stats is not None:
                        stats["rerank_executed"] = True
                    if trace is not None:
                        # The reranker's own relevance scores — the positional
                        # rewrite below discards them.
                        trace["rerank"] = {item["id"]: item.get("score") for item in reranked}
                    # Rebuild fused with only reranked candidates, using
                    # positional scores so graph boost floor-gating works.
                    fused = {item["id"]: 1.0 / (1 + rank) for rank, item in enumerate(reranked)}
        return fused

    async def _apply_graph_boost(
        self,
        fused: dict[str, float],
        inbound_by_id: dict[str, int],
    ) -> bool:
        """Stage 7b: graph boost — backlink + adjacency (floor-gated).

        **Mutates ``fused`` in place** (multiplicative boosts); never
        rebinds it. Returns whether any boost was applied.
        """
        graph_boost_applied = False
        if fused:
            top_fused = max(fused.values())
            floor_score = top_fused * _FLOOR_RATIO

            # 7b-i. Backlink boost: reward memories referenced by many others
            for mid in fused:
                if fused[mid] < floor_score:
                    continue  # floor-gated: skip weak candidates
                inbound = inbound_by_id.get(mid, 0)
                if inbound > 0:
                    fused[mid] *= 1 + _BACKLINK_BOOST_COEF * math.log(1 + inbound)
                    graph_boost_applied = True

            # 7b-ii. Adjacency boost: reward cluster coherence in top-K
            # Recompute floor after backlink boost — the top score may
            # have changed, and the adjacency gate should use the new top.
            floor_score = max(fused.values()) * _FLOOR_RATIO
            boosted_ranked = sorted(fused, key=fused.get, reverse=True)  # type: ignore[arg-type]
            top_k = boosted_ranked[:_ADJACENCY_TOP_K]
            if len(top_k) >= 3:
                try:
                    edges = await self._ro_read(
                        memory_links.inter_candidate_links,
                        top_k,
                    )
                    intra_inbound: dict[str, int] = {}
                    for src, tgt in edges:
                        if src != tgt:
                            intra_inbound[tgt] = intra_inbound.get(tgt, 0) + 1
                    for mid, count in intra_inbound.items():
                        if count >= _ADJACENCY_MIN_INLINKS and fused[mid] >= floor_score:
                            fused[mid] *= _ADJACENCY_BOOST
                            graph_boost_applied = True
                except Exception:
                    logger.warning(
                        "Adjacency boost query failed, skipping",
                        exc_info=True,
                    )
        return graph_boost_applied

    async def _record_retrievals(
        self,
        top: list[str],
        qdrant_by_id: dict[str, dict],
        fts_by_id: dict[str, dict],
        now_str: str,
    ) -> None:
        """Stages 11/11b/11c: retrieval write-backs for the returned
        candidates. Every write is individually swallowed — a failed
        write-back must never block returning results.
        """
        # Eval-harness seam: a frozen-snapshot bench must not mutate usage
        # tracking — neither prod Qdrant payloads (shared instance; only
        # SQLite is redirected) nor its own snapshot (earlier tasks would
        # re-rank memories for later ones). See env.memory_writebacks_off.
        from genesis.env import memory_writebacks_off

        if memory_writebacks_off():
            return

        # 11. Increment retrieved_count + stamp last_retrieved_at. The Qdrant
        # client is SYNCHRONOUS, so run the whole per-item write-back loop in a
        # worker thread: otherwise these blocking HTTP calls stall the shared
        # event loop when the deferred task runs, stealing time from concurrent
        # recalls and from the request's own remaining work — which would leave
        # Qdrant-backed prompts still paying the write-back cost on the loop even
        # though the work is "deferred" (Codex P2 on the ac27b693 deferral). Each
        # write stays individually swallowed.
        def _write_qdrant_counts() -> None:
            for mid in top:
                qdrant_hit = qdrant_by_id.get(mid)
                if not qdrant_hit:
                    continue
                coll = qdrant_hit.get("_collection", "episodic_memory")
                old_count = qdrant_hit.get("payload", {}).get("retrieved_count", 0)
                try:
                    qdrant_ops.update_payload(
                        self._qdrant,
                        collection=coll,
                        point_id=mid,
                        payload={
                            "retrieved_count": old_count + 1,
                            "last_retrieved_at": now_str,
                        },
                    )
                except Exception:
                    logger.warning(
                        "Failed to update retrieved_count for %s in %s",
                        mid,
                        coll,
                        exc_info=True,
                    )

        await run_resource_thread(self._db, _write_qdrant_counts)

        # 11b. Sync observation retrieved_count in SQLite
        #       Extract obs:<uuid> tags from Qdrant payloads to find linked observations
        obs_ids: list[str] = []
        for mid in top:
            qdrant_hit = qdrant_by_id.get(mid)
            if qdrant_hit:
                tags = qdrant_hit.get("payload", {}).get("tags") or []
                for tag in tags:
                    if tag.startswith("obs:"):
                        obs_ids.append(tag[4:])
        if obs_ids:
            try:
                await observations.increment_retrieved_batch(self._db, obs_ids)
            except Exception:
                logger.warning(
                    "Failed to sync observation retrieved_count for %d obs",
                    len(obs_ids),
                    exc_info=True,
                )

        # 11c. Sync knowledge_units retrieved_count in SQLite
        #       Match via qdrant_id (Qdrant point ID == knowledge_units.qdrant_id)
        ku_qdrant_ids: list[str] = []
        for mid in top:
            qdrant_hit = qdrant_by_id.get(mid)
            if qdrant_hit:
                if qdrant_hit.get("_collection") == "knowledge_base":
                    ku_qdrant_ids.append(mid)
            else:
                # FTS5-only hit — check collection tag
                fts_hit = fts_by_id.get(mid)
                if fts_hit and fts_hit.get("collection") == "knowledge_base":
                    ku_qdrant_ids.append(mid)
        if ku_qdrant_ids:
            try:
                from genesis.db.crud import knowledge as knowledge_crud

                await knowledge_crud.increment_retrieved_batch(
                    self._db,
                    ku_qdrant_ids,
                )
            except Exception:
                logger.warning(
                    "Failed to sync knowledge retrieved_count for %d units",
                    len(ku_qdrant_ids),
                    exc_info=True,
                )
