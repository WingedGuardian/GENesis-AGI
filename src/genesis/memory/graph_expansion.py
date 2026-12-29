"""Recall-time 1-hop graph expansion over ``memory_links`` — shadow-first.

The A4 LongMemEval sprint proved that appending 1-hop linked neighbors to the
recalled top-K is worth +12.6pp overall (temporal +23pp, multi-session +17pp)
on the eval harness (memo: 2026-07-14 graph-DB decision). This module is the
production home of that mechanism, consumed by the MCP recall wrappers
(``genesis.mcp.memory.core``) — deliberately NOT a ``HybridRetriever.recall()``
kwarg, so:

- the ~11 direct ``.recall()`` callers (ego, voice, executor, CRAG…) are
  untouched — several post-filter results and must not receive neighbors;
- CRAG's corrective re-recall can never recurse through expansion;
- neighbors get no write-back/J-9 retrieval credit (they are linkage-reached,
  not query-relevant) — the merge happens after the retriever returns.

Three layers:

- config — ``DEFAULTS`` ← ``config/memory_recall.yaml`` ←
  ``~/.genesis/config/memory_recall.local.yaml``, re-read on EVERY call
  (``ws3_immunity`` pattern: no boot cache, a ``settings_update`` takes
  effect on the next recall in the running process). ``mode: off`` is the
  kill switch; there is no auto-demote — expansion never blocks anything.
- :func:`expand_neighbors` — the mode-independent primitive (also the
  LongMemEval graph arm's expansion, so the benchmark measures shipped prod
  code). Reads NO config; callers pass caps/exclusions explicitly.
- :func:`maybe_expand` — the surface wrapper: ``off`` passthrough, ``shadow``
  compute + emit metrics but return results unchanged, ``live`` append.
  Best-effort throughout — an expansion or metric failure never breaks
  recall.

Failure posture mirrors ``security/immunity.py``: missing/corrupt config
degrades layer-by-layer to DEFAULTS (mode ``shadow`` — observable, never
behavior-changing); an invalid mode VALUE degrades to ``shadow`` with a
warning, never silently ``live``.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import logging
import time
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import yaml

from genesis._config_overlay import merge_local_overlay
from genesis.db.crud import j9_eval
from genesis.db.crud import memory as memory_crud
from genesis.db.crud import memory_links as memory_links_crud
from genesis.db.request_database import run_resource_thread
from genesis.env import repo_root
from genesis.memory.provenance import RELAY_VOICE_SOURCE
from genesis.memory.types import RetrievalResult

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    import aiosqlite
    from qdrant_client import QdrantClient

logger = logging.getLogger(__name__)

MODES = ("off", "shadow", "live")

_CONFIG_NAME = "memory_recall.yaml"

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "graph_expansion": {
        "mode": "shadow",
        # eval parity: k=10 expansion won the +12.6pp
        "max_neighbors": 10,
        # proactive injection is token-budgeted — tiny cap
        "proactive_max_neighbors": 2,
        # never follow adversarial edges into LLM-visible context
        "exclude_link_types": ["contradicts"],
    },
    # PR-2 (entity lane in hybrid recall) reads this section; inert until then.
    "entity_lane": {
        "mode": "off",
    },
    # Voyage cross-encoder reranking on the MCP recall tools (memory_recall /
    # knowledge_recall / reference_lookup). off | live — DEFAULT live (the tools
    # promise reranking). Gates ONLY the MCP tool path, not the internal runtime
    # context stack or the LongMemEval harness (both pass explicit rerank kwargs
    # and must stay hermetic). Kill: mode off OR GENESIS_MEMORY_RERANK_OFF.
    "reranker": {
        "mode": "live",
    },
}

# Reranker is a binary on/off (no shadow) — unlike graph_expansion's tri-state.
_RERANKER_MODES = ("off", "live")

# Neighbor ordering score: organic RRF-fused scores are O(0.01)+ and rerank
# scores larger still, so 0.01 * strength (strength ∈ (0, 1]) sorts every
# neighbor strictly after every organic result while preserving
# strength order among neighbors.
_NEIGHBOR_SCORE_SCALE = 0.01


def _base_path():
    return repo_root() / "config" / _CONFIG_NAME


# (stat-key, parsed-config) memo — see load_recall_config. Reset in tests via
# the config_dirs fixture so a tmp-keyed entry can't leak across tests.
_config_cache: tuple[tuple, dict[str, Any]] | None = None


def _config_stat_key() -> tuple:
    """``(base, overlay)`` ``(st_mtime_ns, st_size)`` pairs — the cache key.

    A missing file contributes ``None``, so creating/removing/editing either
    file (base yaml or ``.local.yaml`` overlay) changes the key and forces a
    re-read on the next call.
    """
    from genesis._config_overlay import _resolve_overlay_path

    base_path = _base_path()

    def _key(p) -> tuple[int, int] | None:
        try:
            st = p.stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    return (_key(base_path), _key(_resolve_overlay_path(base_path)))


def load_recall_config() -> dict[str, Any]:
    """Read the merged memory_recall config — mtime-cached, effectively live.

    Deep-merges (defaults ← base yaml ← .local.yaml overlay). The parse result
    is memoized and reused until either file's ``(mtime, size)`` changes, so a
    ``settings_update`` / hand-edit still takes effect on the next recall while
    the steady-state hot path — ``recall()`` calls this per-recall for BOTH the
    graph-expansion and entity-lane gates — pays a ``stat`` + dict lookup, not
    two YAML reads and a parse. Missing or corrupt files degrade layer-by-layer
    toward DEFAULTS. Callers always receive a fresh deep copy (the memo is never
    handed out, so a caller mutation can't poison it).
    """
    global _config_cache
    stat_key = _config_stat_key()
    if _config_cache is not None and _config_cache[0] == stat_key:
        return copy.deepcopy(_config_cache[1])

    merged = copy.deepcopy(DEFAULTS)
    base_path = _base_path()
    base: dict[str, Any] = {}
    try:
        loaded = yaml.safe_load(base_path.read_text()) or {}
        if isinstance(loaded, dict):
            base = loaded
    except Exception:
        # The base file ships in-repo; its absence (tests, trimmed installs)
        # is normal — DEFAULTS are the same values.
        logger.debug("memory_recall base config unreadable at %s", base_path)
    try:
        base = merge_local_overlay(base, base_path)
    except Exception:
        logger.warning("memory_recall overlay merge failed", exc_info=True)
    for key, value in base.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = {**merged[key], **value}
        else:
            merged[key] = value
    _config_cache = (stat_key, merged)
    return copy.deepcopy(merged)


def _mode_from(cfg: dict[str, Any]) -> str:
    if not cfg.get("enabled", True):
        return "off"
    section = cfg.get("graph_expansion")
    mode = section.get("mode") if isinstance(section, dict) else None
    if mode is False:
        # Hand-edited unquoted `mode: off` parses as YAML-1.1 boolean False.
        mode = "off"
    if mode not in MODES:
        logger.warning(
            "memory_recall graph_expansion has invalid mode %r — degrading to shadow",
            mode,
        )
        return "shadow"
    return mode


def expansion_mode() -> str:
    """Effective graph-expansion mode: ``off | shadow | live`` — read live."""
    return _mode_from(load_recall_config())


def _reranker_mode_from(cfg: dict[str, Any]) -> str:
    """Effective reranker mode from a loaded config — ``off | live``.

    Master ``enabled: false`` forces off. An unquoted ``mode: off`` parses as
    YAML-1.1 boolean ``False``; any other invalid value degrades to ``live``
    (the tools promise reranking, so the safe default keeps it on).
    """
    if not cfg.get("enabled", True):
        return "off"
    section = cfg.get("reranker")
    mode = section.get("mode") if isinstance(section, dict) else None
    if mode is False:
        mode = "off"
    if mode not in _RERANKER_MODES:
        logger.warning(
            "memory_recall reranker has invalid mode %r — defaulting to live",
            mode,
        )
        return "live"
    return mode


def reranker_enabled() -> bool:
    """Whether the MCP recall tools should rerank — read live per call.

    True unless the ``reranker`` config mode is ``off`` OR the
    ``GENESIS_MEMORY_RERANK_OFF`` env kill is set. Gates ONLY the MCP tool
    path; the internal runtime context stack and the LongMemEval harness pass
    explicit ``rerank`` kwargs and never consult this.
    """
    from genesis.env import memory_rerank_off

    if memory_rerank_off():
        return False
    return _reranker_mode_from(load_recall_config()) == "live"


# The metadata ``collection`` column is unreliable, so a neighbour's collection
# is the one that holds its point. Results are merged in this order, so a point
# in both reports ``knowledge_base``: the external collection, which the
# injection gate's fallback treats as external.
_POINT_COLLECTIONS = ("episodic_memory", "knowledge_base")
# ``memory_metadata.embedding_status`` values of a memory that has no vector
# point yet or ever, so its text is read from FTS instead.
_NO_VECTOR_STATUSES = frozenset({"fts5_only", "pending", "failed"})


def _is_point_id(memory_id: str) -> bool:
    """Whether Qdrant accepts *memory_id* as a point id: a UUID string.

    A server rejects the whole ``retrieve`` (400) when any id is not one, so a
    single malformed link would cost every neighbour of that recall.
    """
    try:
        uuid.UUID(memory_id)
    except (ValueError, TypeError, AttributeError):
        return False
    return True


async def _neighbour_points(
    db: aiosqlite.Connection, qdrant: QdrantClient, ids: list[str]
) -> dict[str, tuple[str, dict]]:
    """memory_id → (collection, payload) for the asked-for ids that have a point.

    The client is synchronous, so each collection's ``retrieve`` runs in a
    worker thread, and the two run at once: hydration costs one round trip.
    """
    batches = await asyncio.gather(
        *(
            run_resource_thread(
                db,
                qdrant.retrieve,
                collection_name=collection,
                ids=ids,
                with_payload=["content", "source_type", "tags"],
                with_vectors=False,
            )
            for collection in _POINT_COLLECTIONS
        )
    )
    wanted = set(ids)
    found: dict[str, tuple[str, dict]] = {}
    for collection, points in zip(_POINT_COLLECTIONS, batches, strict=True):
        for point in points:
            if str(point.id) in wanted:
                found[str(point.id)] = (collection, point.payload or {})
    return found


async def hydrate_neighbours(
    db: aiosqlite.Connection, qdrant: QdrantClient, ids: list[str]
) -> dict[str, dict]:
    """memory_id → {content, source_type, tags, collection, origin_class,
    invalid_at, deprecated} for graph-expansion and entity-lane neighbours.

    Every read is keyed by id (#5052): one point ``retrieve`` per collection,
    concurrent and off the event loop, then the ``memory_metadata`` primary
    key. ``memory_fts``, whose ``memory_id`` column is UNINDEXED (a lookup by it
    scans the whole index), is read only for a memory that has no point.

    ``content``, ``source_type`` and ``tags`` come from the point payload
    (``tags`` as the space-separated string ``store()`` also writes to FTS);
    ``collection`` is the collection that holds the point. ``origin_class``,
    ``invalid_at`` and ``deprecated`` come from ``memory_metadata``, the
    authoritative copy.

    A memory that was never embedded (``memory_metadata`` says ``fts5_only``,
    ``pending`` or ``failed``) has no point, and its text exists only in FTS, so
    it is hydrated from there, as before #5052, with the visibility still from
    ``memory_metadata``. That read is the one scan left, and it runs only when
    such a neighbour is asked for.

    Any other id with no point is a dangling link and is omitted: no metadata
    row, or an embedded memory whose point is gone, even when a stale FTS row
    survives it (an id that is not a UUID is dropped before any read). So is a point
    with no ``memory_metadata`` row: that is a deleted memory's leftover vector,
    whose payload still holds the deleted text, and recall drops it as a ghost
    too (``retrieval.metadata_missing_ids``). A failed point read raises; both
    callers already log it and skip expansion.
    """
    # An id that is not a UUID cannot have a point, so it is dangling too.
    ids = [i for i in ids if _is_point_id(i)]
    if not ids:
        return {}
    points = await _neighbour_points(db, qdrant, ids)
    meta = await memory_crud.expansion_metadata_by_ids(db, ids)
    no_vector = [
        i
        for i in ids
        if i not in points and i in meta and meta[i].get("embedding_status") in _NO_VECTOR_STATUSES
    ]
    fts_rows = await memory_crud.expansion_fts_rows_by_ids(db, no_vector) if no_vector else {}
    out: dict[str, dict] = {}
    for mid, fts in fts_rows.items():
        row = meta[mid]
        out[mid] = {
            **fts,
            "origin_class": row.get("origin_class"),
            "invalid_at": row.get("invalid_at"),
            "deprecated": row["deprecated"],
            **({"relay_voice": row["relay_voice"]} if "relay_voice" in row else {}),
        }
    for mid, (collection, payload) in points.items():
        row = meta.get(mid)
        if row is None:
            continue  # a ghost: the memory was deleted, its point was not
        tags = payload.get("tags")
        out[mid] = {
            "content": payload.get("content"),
            "source_type": payload.get("source_type"),
            "tags": " ".join(map(str, tags)) if isinstance(tags, list) else tags or "",
            # The stored list itself: joining loses the boundary of a tag with a space.
            "tag_list": tags if isinstance(tags, list) else None,
            "collection": collection,
            "origin_class": row.get("origin_class"),
            "invalid_at": row.get("invalid_at"),
            "deprecated": row["deprecated"],
            **({"relay_voice": row["relay_voice"]} if "relay_voice" in row else {}),
        }
    return out


def _stage_ms(stats: dict | None, key: str, started: float) -> None:
    if stats is not None:
        stats[key] = round((time.monotonic() - started) * 1000, 1)


async def expand_neighbors(
    db: aiosqlite.Connection,
    qdrant: QdrantClient,
    seed_ids: Sequence[str],
    *,
    cap: int,
    exclude_ids: Iterable[str] = (),
    exclude_link_types: Sequence[str] = (),
    stats: dict | None = None,
) -> list[RetrievalResult]:
    """1-hop linked neighbors of *seed_ids* as ``RetrievalResult`` objects.

    *stats* (optional, caller-owned) receives the stage times in ms as each
    stage finishes: ``graph_links_ms`` (the neighbour query),
    ``graph_hydrate_ms`` (point reads + metadata) and ``graph_pairs_ms`` (the
    seed-to-neighbour pair list). Observation only.

    Mode-independent primitive — reads NO config (the LongMemEval graph arm
    calls it directly; :func:`maybe_expand` passes prod config values).

    *qdrant* is the vector store client the neighbours' text is read from
    (see :func:`hydrate_neighbours`).

    Provenance is STORED-FIRST and never synthetic: ``collection`` is the
    collection that holds the point, ``origin_class`` comes from the batched
    ``memory_metadata`` lookup
    (0054-backfilled; ``None`` for a hypothetical unbackfilled row keeps the
    gate's fail-closed normalization honest), and ``source_pipeline`` stays
    ``None`` — hydration does not read it (it has no SQLite column, and this
    change keeps the gate inputs as they were), and it must not be fabricated, because
    ``item_is_blockable`` re-derives from these exact fields when the stored
    class is absent.

    Neighbors score ``0.01 * strength`` (sorts after any organic result) and
    carry ``payload["graph_expansion"] = {"linked_from": [...], "strength": s}``
    plus the space-separated ``tags`` string (surfaces apply their own tag filters).
    Dangling links (edge rows whose neighbor no longer resolves) are skipped,
    as are neighbors normal recall would hide (bitemporally expired or
    deprecated/superseded rows) — expansion widens recall, it never
    resurfaces what the pipeline deliberately filters.
    """
    if not seed_ids or cap <= 0:
        return []
    _ts = time.monotonic()
    neighbors = await memory_links_crud.neighbors_of(
        db,
        list(seed_ids),
        exclude=list(exclude_ids),
        limit=cap,
        exclude_link_types=tuple(exclude_link_types),
    )
    _stage_ms(stats, "graph_links_ms", _ts)
    if not neighbors:
        return []

    neighbor_ids = [n["memory_id"] for n in neighbors]
    # One batched, id-keyed read hydrates content + provenance + the
    # visibility fields: point payloads for the text, memory_metadata for the
    # rest. Neighbor lists are cap-bounded (≤25), so no chunking needed.
    _ts = time.monotonic()
    hydrated = await hydrate_neighbours(db, qdrant, neighbor_ids)
    _stage_ms(stats, "graph_hydrate_ms", _ts)

    # Which seed(s) reach each neighbor — one bounded query over the
    # seed∪neighbor id set (direction-agnostic pair list).
    seed_set = set(seed_ids)
    linked_from: dict[str, set[str]] = {}
    _ts = time.monotonic()
    pairs = await memory_links_crud.inter_candidate_links(db, [*seed_ids, *neighbor_ids])
    _stage_ms(stats, "graph_pairs_ms", _ts)
    for src, tgt in pairs:
        if src in seed_set and tgt not in seed_set:
            linked_from.setdefault(tgt, set()).add(src)
        elif tgt in seed_set and src not in seed_set:
            linked_from.setdefault(src, set()).add(tgt)

    now_iso = datetime.now(UTC).isoformat()
    # Imported here: retrieval is the heavier module and does not import this one.
    from genesis.memory.retrieval import _result_tags

    results: list[RetrievalResult] = []
    for n in neighbors:
        mid = n["memory_id"]
        row = hydrated.get(mid)
        if not row or not row.get("content"):
            continue  # dangling link — edge outlived the memory
        # Visibility parity with normal recall (Codex #1069 P2): skip rows
        # normal recall hides — bitemporally expired (NULL invalid_at = valid
        # forever) or deprecated/superseded (search_ranked filters these).
        invalid_at = row.get("invalid_at")
        if (invalid_at is not None and invalid_at <= now_iso) or row.get("deprecated"):
            continue
        strength = float(n.get("strength") or 0.0)
        collection = row.get("collection") or "episodic_memory"
        relay_receipt, relay_peer = row.get("relay_voice") or (None, None)
        results.append(
            RetrievalResult(
                memory_id=mid,
                content=row["content"],
                source=row.get("source_type") or "memory",
                memory_type=collection,
                score=_NEIGHBOR_SCORE_SCALE * strength,
                vector_rank=None,
                fts_rank=None,
                activation_score=0.0,
                payload={
                    "tags": row.get("tags") or "",
                    "graph_expansion": {
                        "linked_from": sorted(linked_from.get(mid, ())),
                        "strength": strength,
                    },
                },
                source_pipeline=RELAY_VOICE_SOURCE if relay_receipt else None,
                source_session_id=relay_receipt,
                relay_voice_peer=relay_peer,
                # Same tags as a recall hit, so an observer note reached by a
                # link is labelled like one found directly.
                tags=_result_tags({"tags": row.get("tag_list") or row.get("tags")}),
                origin_class=row.get("origin_class"),
                collection=collection,
            ),
        )
    return results


async def maybe_expand(
    db: aiosqlite.Connection,
    qdrant: QdrantClient,
    results: list[RetrievalResult],
    *,
    surface: str,
    recall_event_id: str | None = None,
    neighbor_sink: list[RetrievalResult] | None = None,
    defer_metric: bool = False,
    stats: dict | None = None,
    deadline: float | None = None,
) -> list[RetrievalResult]:
    """Apply configured graph expansion to a recall surface's results.

    ``off`` → passthrough. ``shadow`` → compute + emit metrics, return
    *results* unchanged. ``live`` → return *results* + neighbors (neighbors
    sort after organic results by score; dedup vs results is by construction —
    seeds are excluded in ``neighbors_of``).

    *surface* ∈ ``compact | full | proactive`` selects the neighbor cap
    (``proactive_max_neighbors`` vs ``max_neighbors``). Best-effort: any
    failure logs and returns *results* unchanged — expansion must never
    break recall.

    *neighbor_sink* (optional, caller-owned) receives the COMPUTED neighbors in
    every mode that computes them — including ``shadow``, where they are not
    returned — so a caller's trace can record graph candidates it did not
    inject. Observation only; never changes what is returned.

    *defer_metric* (the latency-budgeted proactive path) writes the metric row
    in the background, under the same in-flight backstop recall's own deferred
    side effects use (``retrieval._schedule_deferred_side_effects``): at the cap
    or under queue pressure it is written inline instead, and during shutdown
    not at all. Every other caller keeps the inline write.

    *stats* (optional, caller-owned) receives ``graph_ms`` (the expansion), the
    stage times :func:`expand_neighbors` reports, and how the metric was written:
    ``graph_emit_deferred`` or ``graph_emit_inline`` (set BEFORE the inline
    await, so a request cancelled inside the write still says so) plus
    ``graph_emit_ms`` once an inline write finishes.

    *deadline* (the prompt-time budget's final instant, ``time.monotonic()``)
    bounds the neighbour lookup only: when it runs out the lookup is abandoned,
    *results* come back unchanged, ``stats["graph_timed_out"]`` is set and no
    metric row is written. The metric write itself is never cut.
    """
    if not results:
        return results
    cfg = load_recall_config()
    mode = _mode_from(cfg)
    if mode == "off":
        return results
    if stats is not None:
        stats["graph_mode"] = mode
    t0 = time.monotonic()
    bound: Any = contextlib.nullcontext()
    try:
        # Config value extraction stays INSIDE the guard: the overlay is a
        # hand-editable file (settings_update validates, a text editor does
        # not) — a malformed cap or exclude list must degrade like any other
        # expansion failure, never crash a recall surface.
        section = cfg.get("graph_expansion")
        if not isinstance(section, dict):
            section = DEFAULTS["graph_expansion"]
        cap_key = "proactive_max_neighbors" if surface == "proactive" else "max_neighbors"
        cap = section.get(cap_key, DEFAULTS["graph_expansion"][cap_key])
        exclude_types = tuple(section.get("exclude_link_types") or ())
        seed_ids = [r.memory_id for r in results]
        if deadline is not None:
            loop = asyncio.get_running_loop()
            bound = asyncio.timeout_at(loop.time() + (deadline - time.monotonic()))
        async with bound:
            neighbors = await expand_neighbors(
                db,
                qdrant,
                seed_ids,
                cap=cap,
                exclude_ids=seed_ids,
                exclude_link_types=exclude_types,
                stats=stats,
            )
    except Exception as exc:
        if isinstance(exc, TimeoutError) and isinstance(bound, asyncio.Timeout) and bound.expired():
            if stats is not None:
                stats["graph_timed_out"] = True
            logger.info("graph expansion cut at the recall deadline (surface=%s)", surface)
            return results
        logger.warning(
            "graph expansion failed (surface=%s) — recall unaffected",
            surface,
            exc_info=True,
        )
        return results
    latency_ms = int((time.monotonic() - t0) * 1000)
    _stage_ms(stats, "graph_ms", t0)
    if neighbor_sink is not None:
        neighbor_sink.extend(neighbors)

    async def _emit() -> None:
        try:
            await j9_eval.insert_event(
                db,
                dimension="memory",
                event_type=f"graph_expansion_{mode}",
                subject_id=recall_event_id,
                metrics={
                    "surface": surface,
                    "seed_count": len(seed_ids),
                    "neighbors_returned": len(neighbors),
                    "neighbor_ids": [n.memory_id for n in neighbors[:10]],
                    "latency_ms": latency_ms,
                },
            )
        except Exception:
            logger.warning("graph expansion metric emit failed", exc_info=True)

    # True = scheduled; False = queue pressure (write inline); None = shutdown
    # (nothing written, so neither flag is set).
    scheduled: bool | None = False
    if defer_metric:
        # Imported here: retrieval is the heavier module and does not import this one.
        from genesis.memory import retrieval

        if retrieval._deferred_side_effects_inflight() < retrieval._DEFERRED_SIDE_EFFECT_CAP:
            scheduled = retrieval._schedule_deferred_side_effects(
                _emit(), name="graph_expansion_metric", db=db
            )
    if scheduled is False:
        if stats is not None:
            stats["graph_emit_inline"] = 1
        _ts = time.monotonic()
        await _emit()
        _stage_ms(stats, "graph_emit_ms", _ts)
    elif scheduled is True and stats is not None:
        stats["graph_emit_deferred"] = 1
    logger.info(
        "graph_expansion mode=%s surface=%s seeds=%d neighbors=%d latency_ms=%d",
        mode,
        surface,
        len(results),
        len(neighbors),
        latency_ms,
    )

    if mode == "live" and neighbors:
        return [*results, *neighbors]
    return results
