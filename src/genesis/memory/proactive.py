"""Server-side proactive recall engine — the single-sited home for the
UserPromptSubmit injection context (and, later, voice W2 recall).

``scripts/proactive_memory_hook.py`` used to be a ~2,000-line hand-maintained
FORK of retrieval (FTS5 + Qdrant + RRF reimplemented in a subprocess), kept in
parity with ``genesis.memory.retrieval`` by comment discipline. It drifted:
the reranker (#1130), entity-lane probe (#1121), and 1-hop graph expansion
(#1069) all landed in the real engine and never in the fork.

This module ends the fork. The hook is now a thin HTTP client over
``/api/genesis/hook/recall`` → :func:`proactive_context`, which runs on the
warm in-server retriever via :func:`genesis.mcp.memory.core._proactive_impl`
(the SAME security pipeline the ``memory_proactive`` MCP tool uses — recall,
memory_operation filter, injection-defense wrap, gate-4 enforce-drop, graph
expansion, immunity emit). The presentation layer that only ever lived in the
hook — intent-aware result budget, KB slot cap, procedure surfacing, graph
breadcrumbs, the ``[Memory | age | wing | id]`` rendering, and the H-1
working-set shadow projection — lives here now, PROFILE-AWARE so a future
voice/s2s profile can share the engine and differ only in budget + renderer.

The hook keeps only session-local work (heartbeat, pivot trail, recent-activity
summary, working-set measurement, ambient fold) and a degraded FTS5-only
fallback for when the server is unreachable.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from genesis.learning.procedural.lesson_shape import LIVE_LESSON_SQL
from genesis.memory import external_recall as external
from genesis.memory import graph_expansion
from genesis.memory.intent import classify_intent, classify_stance
from genesis.memory.query_embedding import _MAX_QUERY_CHARS, prepare_recall_query
from genesis.memory.retrieval import RecallDeadlines
from genesis.util.loop_diag import default_executor_pending

logger = logging.getLogger(__name__)

# Recall sub-stage timers written incrementally into the engine ``stats`` dict by
# ``retrieval._proactive_impl`` as each stage completes (vector/FTS/expand/…). Folded
# into ``timings_ms`` on BOTH the success path and the cancellation path, so a 503 that
# dies mid-recall still names the last stage that finished (the stage AFTER the last
# present key is where the coroutine was starved). ``rerank_ms`` is folded separately
# because its ``timings`` key drops the ``_ms`` suffix like the rest but is set on its
# own stage. Keep in sync with the writers in ``retrieval.py``.
_RECALL_SUBSTAGE_KEYS: tuple[str, ...] = (
    "reembed_ms",
    "vector_queue_ms",
    "vector_call_ms",
    "vector_ms",
    "event_ms",
    "expand_ms",
    "fts_ms",
    "expired_ms",
    "activation_ms",
    "breadcrumbs_ms",
    "assembly_ms",
    "graph_links_ms",
    "graph_hydrate_ms",
    "graph_pairs_ms",
    "graph_ms",
    "graph_emit_ms",
    # P9: wall time of the two candidate lanes when they run side by side.
    "lanes_wait_ms",
    # P4: the lane's embed, split into cache read, provider call and cache write.
    "embed_cache_get_ms",
    "embed_remote_ms",
    "embed_cache_put_ms",
)
# Counters, not times: where the vector searches and the graph metric write were
# when the request ended. Written by ``retrieval._gather_vector_candidates`` /
# ``_timed_search`` and ``graph_expansion.maybe_expand``; read as documented
# there (e.g. vector_started > vector_done = inside the vector store call).
_RECALL_COUNT_KEYS: tuple[str, ...] = (
    "vector_planned",
    "vector_submitted",
    "vector_started",
    "vector_done",
    "graph_emit_deferred",
    "graph_emit_inline",
)
# timings key -> cgroup pressure counter (``hostmetrics.readings.read_psi_totals``).
_PRESSURE_KEYS: tuple[tuple[str, str], ...] = (
    ("psi_cpu_ms", "cpu_some"),
    ("psi_io_ms", "io_some"),
    ("psi_io_full_ms", "io_full"),
    ("psi_mem_ms", "memory_some"),
)


def _fold_engine_substages(timings: dict[str, Any], engine_stats: dict[str, Any]) -> None:
    """Copy whatever recall sub-stage timers have been populated into ``timings``.

    ``engine_stats`` is mutated in place by the engine as each stage finishes, so on a
    mid-recall cancellation the completed stages are already present — this surfaces
    them (minus the ``_ms`` suffix) so the 503 log attributes the stall to a stage.
    """
    # Counts BEFORE durations: the vector worker thread may still be writing,
    # and it writes each duration before its count, so a count read here always
    # has its duration in place by the time the duration is read.
    for key in _RECALL_COUNT_KEYS:
        if key in engine_stats:
            timings[key] = engine_stats[key]
    for key in _RECALL_SUBSTAGE_KEYS:
        if key in engine_stats:
            timings[key.removesuffix("_ms")] = engine_stats[key]
    if "rerank_ms" in engine_stats:
        timings["rerank"] = engine_stats["rerank_ms"]


def _pressure_totals() -> dict[str, int] | None:
    """This container's cumulative stall counters (microseconds), or None.

    cgroup files only: ``/proc/pressure`` is host-wide inside a container and
    must not be mixed in. Three small cgroupfs reads (measured 0.4 ms).
    """
    try:
        from genesis.hostmetrics.readings import read_psi_totals

        return read_psi_totals(cgroup_only=True)
    except Exception:
        logger.debug("pressure totals unreadable", exc_info=True)
        return None


def _pressure_deltas(start: dict[str, int] | None, cpu_start: float) -> dict[str, float | None]:
    """How long tasks in this container were stalled on CPU, I/O and memory
    since *start*, in ms (``None`` when unreadable, never 0), plus
    ``proc_cpu_ms``: CPU this whole server process used meanwhile (all threads
    and concurrent requests, not this request alone)."""
    now = _pressure_totals() if start is not None else None
    out: dict[str, float | None] = {
        name: round((now[key] - start[key]) / 1000, 1)
        if now is not None and start is not None and key in now and key in start
        else None
        for name, key in _PRESSURE_KEYS
    }
    out["proc_cpu_ms"] = round((time.process_time() - cpu_start) * 1000, 1)
    return out


# ---------------------------------------------------------------------------
# Config — intent-aware budget + rerank posture, live-read from
# config/memory_recall.yaml ``proactive:`` (shares load_recall_config's
# mtime cache + .local overlay merge). Code defaults below keep a trimmed
# install (no yaml) working, per the generalizability gate.
# ---------------------------------------------------------------------------

# stance -> injected-memory count. ``max`` caps question_decision. A command
# ("restart the server") still surfaces the single best hit (cautionary recall
# — "last restart wedged the container"); chatter/greetings get the same floor.
_DEFAULT_BUDGETS: dict[str, int] = {
    "command": 1,
    "chatter": 1,
    "general": 3,  # status quo: the old fork's fixed _MAX_RESULTS
    "question_decision": 6,
    "max": 8,
}

# Timebox on the cross-encoder rerank stage for THIS (per-prompt, latency-
# budgeted) path only — deep-search callers (memory_recall MCP) are unbounded.
# Measured 2026-07-21 on the production install: Voyage rerank ≈ 400ms typical,
# but its client allows 10s and a slow call alone can eat the route budget. On
# expiry the engine keeps RRF order (identical contract to an API failure).
# User-set value (2026-07-21): 1.0s.
_RERANK_TIMEOUT_S = 1.0

# P9 reserves inside the route's budget (``proactive.partial_results`` on).
# Lanes: the steps after the candidate lanes that cannot be skipped (expiry
# filter, scoring, graph boost, assembly) measured p98 ~1.2 s on 661 completed
# hook recalls (2026-12-16..24); rerank is bounded separately. Reply: what must
# be left after the skippable steps to build the reply and hand it back to the
# Flask thread; the unskippable steps after rerank measured p99 50 ms.
_LANES_RESERVE_S = 1.2
_REPLY_RESERVE_S = 0.3

# Emit one INFO journal line with the stage breakdown when a call exceeds this
# — slow calls become diagnosable from the journal without live probing.
_SLOW_RECALL_LOG_MS = 2000.0

# Stages carried by the compact every-call line, in a fixed order so the line is
# grep/awk-friendly (``total=… embed=… …``). A stage absent from a call is
# omitted rather than printed as 0 — absent and zero-cost are different facts.
_COMPACT_TIMING_KEYS: tuple[str, ...] = (
    "total",
    "embed",
    "recall",
    "vector",
    "expand",
    "fts",
    "activation",
    "rerank",
    "enrich",
    "procedure",
)


def _compact_timings(timings: dict[str, Any]) -> str:
    """``total=812.3 embed=120.0 …`` for the per-call INFO line."""
    return " ".join(f"{k}={timings[k]}" for k in _COMPACT_TIMING_KEYS if k in timings)


def _trace_enabled() -> bool:
    """``proactive.trace`` kill switch for the per-recall retrieval trace (live;
    default on). Anything but an explicit off/false/no keeps it on."""
    val = _proactive_config().get("trace", True)
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() not in {"off", "false", "no"}
    return True


# P9 stats flags -> trace reason, in the order they are reported.
_BUDGET_FLAG_REASONS: tuple[tuple[str, str], ...] = (
    ("fts_lane_missing", "fts_timed_out"),
    ("graph_timed_out", "graph_timed_out"),
    ("enrich_timed_out", "enrich_timed_out"),
    ("procedure_timed_out", "procedure_timed_out"),
)
_REASON_CODE_RE = re.compile(r"[a-z_]{1,40}")


def _reason_code(code: object) -> str:
    """A withheld-query reason as a trace token: the module's own codes pass,
    anything else reads ``other`` (the trace never carries free text)."""
    text = str(code)
    return text if _REASON_CODE_RE.fullmatch(text) else "other"


def _partial_notice(reasons: list[str]) -> str | None:
    """The one line a session sees when a budgeted recall may be missing
    memories (P9, AM-20/21): a search lane or the linked memories were skipped,
    or the prompt was kept from semantic search. None otherwise. A skipped
    rerank changes order only, and skipped hints or a skipped procedure line
    remove no memory, so those are recorded in ``degraded_reasons`` and not
    announced. Every withheld reason other than length reads "privacy check",
    so the line never tells a stored-credential match apart from a busy or
    timed-out check."""
    parts: list[str] = []
    withheld = next((r.split(":", 1)[1] for r in reasons if r.startswith("withheld:")), None)
    if "embed_timed_out" in reasons or "vector_timed_out" in reasons:
        parts.append("semantic search (ran out of time)")
    elif withheld == "query_too_long":
        parts.append(f"semantic search (prompt over {_MAX_QUERY_CHARS:,} characters)")
    elif withheld:
        parts.append("semantic search (privacy check)")
    if "fts_timed_out" in reasons:
        parts.append("keyword search (ran out of time)")
    if "graph_timed_out" in reasons:
        parts.append("linked memories (ran out of time)")
    if not parts:
        return None
    return (
        f"[Recall partial — skipped: {', '.join(parts)}; "
        "use memory_recall if prior context matters]"
    )


def _bounded(final: float | None) -> Any:
    """``asyncio.timeout_at`` at the budget's final instant (monotonic), or a
    no-op when there is no budget."""
    if final is None:
        return contextlib.nullcontext()
    loop = asyncio.get_running_loop()
    return asyncio.timeout_at(loop.time() + (final - time.monotonic()))


def _cut(bound: Any) -> bool:
    """Whether a :func:`_bounded` window ran out (False for the no-op)."""
    return isinstance(bound, asyncio.Timeout) and bound.expired()


def _fold_lane_embed(timings: dict[str, Any]) -> None:
    """In budget mode the embed runs inside recall's lane, so its time arrives
    as ``reembed``; fold it into ``embed`` so the stage keeps its meaning."""
    if "reembed" in timings:
        timings["embed"] = round(timings.get("embed", 0.0) + timings.pop("reembed"), 1)


def _degraded_reasons(
    engine_stats: dict[str, Any],
    vector: Any,
    rerank_requested: bool,
    trace: dict[str, Any] | None = None,
) -> list[str]:
    """Why this recall ran below its full pipeline (empty = not degraded)."""
    reasons: list[str] = []
    if engine_stats.get("budget_mode"):
        # P9: the lanes report what happened. There is no pre-embed in this
        # mode, so a missing vector is not proof the embed failed.
        if engine_stats.get("embed_done"):
            if engine_stats.get("embed_deadline_hit"):
                reasons.append("embed_timed_out")  # the embed's own deadline cut it
            elif not engine_stats.get("embedding_available"):
                reasons.append("no_embedding")  # FTS-only retrieval
            elif engine_stats.get("vector_lane_missing"):
                reasons.append("vector_timed_out")
        elif engine_stats.get("vector_lane_missing") or str(
            (trace or {}).get("outcome", "")
        ).startswith("cancelled"):
            reasons.append("embed_timed_out")
        if engine_stats.get("withheld_reason"):
            reasons.append(f"withheld:{_reason_code(engine_stats['withheld_reason'])}")
        for flag, reason in _BUDGET_FLAG_REASONS:
            if not engine_stats.get(flag):
                continue
            # A cut graph lookup only lost something when its neighbours are
            # shown: in shadow mode none are, so it is not a degradation.
            if flag == "graph_timed_out":
                graph_mode = engine_stats.get("graph_mode") or graph_expansion.expansion_mode()
                if graph_mode != "live":
                    continue
            reasons.append(reason)
    else:
        # Prefer recall's own verdict (it embeds independently); fall back to ours.
        emb = (trace or {}).get("embedding_available")
        if emb is False or (emb is None and vector is None):
            reasons.append("no_embedding")  # FTS-only retrieval
    if engine_stats.get("rerank_timed_out"):
        reasons.append("rerank_timed_out")
    if engine_stats.get("rerank_skipped_breaker_open"):
        reasons.append("rerank_breaker_open")
    if engine_stats.get("rerank_skipped_ratelimited"):
        reasons.append("rerank_ratelimited")
    if engine_stats.get("rerank_skipped_query_withheld"):
        reasons.append("rerank_query_withheld")
    if engine_stats.get("rerank_no_time"):
        reasons.append("rerank_no_time")
    rerank_specific = any(
        engine_stats.get(k)
        for k in (
            "rerank_timed_out",
            "rerank_skipped_breaker_open",
            "rerank_skipped_ratelimited",
            "rerank_skipped_query_withheld",
            "rerank_no_time",
        )
    )
    # Reranking runs on query TEXT + candidate content, not the vector, so a
    # missing embedding never explains a rerank that did not run — only a
    # rerank-specific reason replaces the generic one.
    # Do not flag rerank_not_executed when there were no candidates (zero-hit
    # recall returns early before reranking can execute).
    if rerank_requested and not engine_stats.get("rerank_executed") and not rerank_specific and not (trace or {}).get("zero_hit"):
        reasons.append("rerank_not_executed")
    return reasons


def _schedule_trace_write(db: Any, trace: dict[str, Any] | None, session_id: str) -> None:
    """Hand the trace to a background task — the request never waits on it."""
    if trace is None or db is None:
        return
    from genesis.memory.recall_trace import write_trace

    coro = write_trace(db, trace, session_id=session_id)
    try:
        from genesis.db.request_database import spawn_database_task

        spawn_database_task(db, coro, name="proactive_recall_trace")
    except Exception:
        coro.close()
        logger.debug("recall trace scheduling failed", exc_info=True)


def _proactive_config() -> dict[str, Any]:
    """The ``proactive`` section of the merged memory_recall config (live)."""
    try:
        cfg = graph_expansion.load_recall_config().get("proactive")
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        logger.debug("proactive config load failed — using defaults", exc_info=True)
        return {}


def proactive_enabled() -> bool:
    """Master on/off for the endpoint's engine — read live. Default on."""
    return bool(_proactive_config().get("enabled", True))


def partial_results_enabled() -> bool:
    """``proactive.partial_results`` (P9) — read live. Default OFF.

    On: the endpoint passes its time budget, recall's lanes run side by side,
    and a recall that runs short returns what it has with a notice line. Only an
    explicit on/true/yes turns it on; anything else (a typo included) is off.
    """
    val = _proactive_config().get("partial_results", False)
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in {"on", "true", "yes"}
    return False


def _profile_config(profile: str) -> dict[str, Any]:
    profiles = _proactive_config().get("profiles")
    if isinstance(profiles, dict) and isinstance(profiles.get(profile), dict):
        return profiles[profile]
    return {}


def _budget_for(stance: str, profile: str) -> tuple[int, int]:
    """(count, max) for a stance under a profile — config over code defaults."""
    budgets = dict(_DEFAULT_BUDGETS)
    override = _profile_config(profile).get("budgets")
    if isinstance(override, dict):
        for key, val in override.items():
            if isinstance(val, int) and val >= 0:
                budgets[key] = val
    cap = budgets.get("max", _DEFAULT_BUDGETS["max"])
    count = budgets.get(stance, budgets.get("general", 3))
    return min(count, cap), cap


def _rerank_for(profile: str) -> bool:
    """Whether this profile reranks — config over code default (cc_hook: on).

    A ``rerank: off`` in config or a missing ``API_KEY_VOYAGE`` both degrade to
    no reranking downstream (the retriever's ``_maybe_rerank`` no-ops without a
    live reranker); this flag only decides whether we ASK for it.
    """
    val = _profile_config(profile).get("rerank")
    if isinstance(val, bool):  # YAML-1.1 unquoted on/off
        return val
    if isinstance(val, str):
        return val.strip().lower() not in {"off", "false", "no"}
    return _PROFILES[profile].rerank if profile in _PROFILES else True


# ---------------------------------------------------------------------------
# Rendering — profile-specific. cc_hook reproduces the old fork's one-line
# ``[Memory | age | wing | id]`` format. A voice profile (W2) would render one
# terse plain-English sentence and KEEP the injection-defense wrapper instead
# of stripping it — hence the seam.
# ---------------------------------------------------------------------------


def _format_age(iso_str: str | None) -> str:
    """ISO datetime → human age (``<1d``/``3d``/``2w``/``4mo``/``1y``)."""
    if not iso_str:
        return "?"
    try:
        dt = datetime.fromisoformat(iso_str)
        days = (datetime.now(UTC) - dt).days
        if days < 1:
            return "<1d"
        if days < 7:
            return f"{days}d"
        if days < 30:
            return f"{days // 7}w"
        if days < 365:
            return f"{days // 30}mo"
        return f"{days // 365}y"
    except (ValueError, TypeError):
        return "?"


def _normalized_content(content: str, *, keep_prefix: bool = False) -> str:
    """Remove injection markers and extraction prefixes before measuring the text."""
    from genesis.security.sanitizer import strip_boundary_markers

    content = strip_boundary_markers(content or "")
    # Drop extraction-pipeline prefixes ("[discovery] ", "[feature] ", ...)
    # A bracketed phrase may itself be the beginning of a value known
    # only to the terminal. Preserve it through the external handoff.
    if not keep_prefix and content.startswith("[") and "] " in content[:30]:
        content = content[content.index("] ") + 2 :]
    return content


def _clean_content(content: str, max_len: int) -> str:
    return _shorten(_normalized_content(content), max_len)


def _shorten(content: str, max_len: int) -> str:
    if len(content) > max_len:
        for i in range(max_len - 1, max(max_len - 60, 0), -1):
            if content[i] in ".!?":
                return content[: i + 1]
        return content[:max_len]
    return content


def _screen_results(rows: list[dict], screen: external.Screen) -> list[dict]:
    """Keep trace, shadow and rendering on the same verified set."""
    kept = []
    for row in rows:
        content = row.get("content")
        if not external.safe(screen, content, row.get("_wing") or "", row.get("memory_id") or ""):
            continue
        if not external.safe(screen, _normalized_content(content, keep_prefix=True)):
            continue
        # Labels have already been shortened. Rebuild only screened ID hints.
        ids = [mid for mid in row.get("_related_full") or () if external.safe(screen, mid)]
        kept.append(dict(row, _related_full=ids, related_ids=[mid[:8] for mid in ids], related_labels={}))
    return kept


def render_cc_hook(enriched: list[dict], *, cuts: list[int] | None = None) -> list[str]:
    """Render delivered memories as the CC hook's ``[Memory | ...]`` lines.

    ``enriched`` dicts carry the recall fields plus ``_created_at``/``_wing``
    (from metadata backfill) and ``related_ids`` (graph breadcrumbs). External
    content arrives wrapped by ``wrap_external_recall``; the one-line format
    can't carry a multi-line structural wrapper, so we strip it back and lean
    on the soft ``KB·source`` / ``Memory·external`` tier label instead — the
    old fork's deliberate CC-channel choice (the full-content MCP/expand paths
    keep the structural wrapper). A voice profile would keep the wrapper.
    """
    from genesis.memory.provenance import short_source

    lines: list[str] = []
    for rank, r in enumerate(enriched):
        is_rule = r.get("memory_class") == "rule"
        max_len = 300 if (rank == 0 or is_rule) else 200
        complete = _normalized_content(r.get("content", ""), keep_prefix=cuts is not None)
        content = _shorten(complete, max_len)
        if cuts is not None and len(content) < len(complete):
            cuts.append(len(lines))

        mid = r.get("memory_id", "")
        age = _format_age(r.get("_created_at"))
        wing = r.get("_wing") or ""
        is_kb = r.get("collection") == "knowledge_base"

        if is_kb:
            parts = [f"KB·{short_source(r.get('source_pipeline'))}"]
        elif r.get("origin_class") == "external_untrusted":
            parts = ["Memory·external"]
        else:
            parts = ["Memory"]
        if age != "?" and not is_kb:
            parts.append(age)
        if wing and wing != "memory":
            parts.append(wing)
        if mid and not mid.startswith("code:"):
            parts.append(f"id:{mid[:8]}")

        tag = " | ".join(parts)
        related = r.get("related_ids")
        if related:
            labels = r.get("related_labels") or {}
            tag += " | → " + ", ".join(
                f"id:{rid} ({labels[rid]})" if labels.get(rid) else f"id:{rid}" for rid in related
            )
        lines.append(f"[{tag}] {content}")

    if lines:
        lines.append(
            "Need more? Use `memory_recall` MCP (semantic search) "
            "or query `cc_sessions` in SQLite. Grep transcripts is last resort."
        )
    return lines


@dataclass(frozen=True)
class ProactiveProfile:
    """A channel's proactive-recall shape: budget curve + result renderer.

    Only ``cc_hook`` ships today. The voice/s2s profile (W2) plugs in here
    with a lower budget curve and a plain-English renderer that preserves the
    injection-defense wrapper — same engine, different presentation.
    """

    name: str
    rerank: bool
    renderer: Callable[[list[dict]], list[str]]
    # Budgets live in config (per-profile), not here — see _budget_for.


_PROFILES: dict[str, ProactiveProfile] = {
    "cc_hook": ProactiveProfile(
        name="cc_hook",
        rerank=True,  # user decision 2026-07-19 (config can flip via rerank: off)
        renderer=render_cc_hook,
    ),
}

DEFAULT_PROFILE = "cc_hook"


# ---------------------------------------------------------------------------
# Procedure surfacing — cosine of the query embedding against procedural
# principle embeddings. Tiered bar: 0.7 for PROVEN tiers, 0.78 for DORMANT
# drafts (stricter — unproven). Top-1 only. Ported from the old fork.
# ---------------------------------------------------------------------------

_PROCEDURE_SURFACE_THRESHOLD = 0.7
_DORMANT_SURFACE_THRESHOLD = 0.78

# TTL for the surfaceable-procedure cache. Procedure principle embeddings change
# rarely (novelty-gated writes), so a stale-by-≤300s cache on a soft top-1
# advisory is fine — and it keeps the ~300-row read + BLOB unpack + row
# normalization off the per-prompt hot path (they run once per TTL, not every
# call). The pure-Python O(n·d) cosine loop that dominated the old path
# (~98ms/call — DB read + unpack + scalar cosine over ~300×1024) becomes one
# cached matmul (~0.25ms). Single event loop → no lock needed (a concurrent
# rebuild just recomputes identical data, last writer wins).
_PROCEDURE_CACHE_TTL_S = 300.0


@dataclass(frozen=True)
class _ProcedureCache:
    """Pre-normalized principle-embedding matrix + row-aligned metadata."""

    matrix: Any  # (N, D) L2-normalized float64 ndarray (np.empty((0, 0)) when N=0)
    meta: list[tuple[str, str, str, str]]  # (id, task_type, principle, tier), row-aligned
    built_at: float  # time.monotonic() at build


_procedure_cache: _ProcedureCache | None = None
# Single-flight guard for the background refresh (one event loop → a plain flag).
_procedure_refresh_in_flight = False


def _build_procedure_matrix(rows: list[Any], built_at: float) -> _ProcedureCache:
    """CPU-bound half of a rebuild (BLOB unpack + row normalisation).

    Pure and synchronous so it can run in a worker thread: MEASURED on a
    1,000-row read of a production-shaped copy, a full rebuild costs 263–573ms,
    almost all of it here, which is too much to spend on the event loop.
    """
    import numpy as np

    from genesis.learning.procedural.embedding import normalize_rows, unpack_embedding

    vectors: list[list[float]] = []
    meta: list[tuple[str, str, str, str]] = []
    for row in rows:
        vec = unpack_embedding(row[3])
        if vec is None:
            continue
        vectors.append(vec)
        # Principle is truncated to the returned width here so the cache doesn't
        # pin full principle text for every row over the TTL (only [:200] is ever
        # surfaced). float64 matrix is deliberate — the scalar cosine_similarity
        # computes in Python float; a float32 matmul would diverge ~1e-6 and can
        # flip a near-threshold surface, so keep float64 for parity.
        meta.append((row[0], row[1] or "", (row[2] or "")[:200], row[4] or "DORMANT"))

    matrix = normalize_rows(np.asarray(vectors, dtype=np.float64)) if vectors else np.empty((0, 0))
    return _ProcedureCache(matrix=matrix, meta=meta, built_at=built_at)


async def _rebuild_procedure_cache(db: Any) -> _ProcedureCache | None:
    """Read + rebuild the cache; on a DB/read error keep (and return) the prior one."""
    global _procedure_cache
    now = time.monotonic()
    try:
        rows = await db.execute_fetchall(
            # LIVE_LESSON_SQL is a constant, not input.
            "SELECT id, task_type, principle, principle_embedding, activation_tier "  # noqa: S608
            "FROM procedural_memory "
            "WHERE deprecated = 0 AND quarantined = 0 "
            f"AND ({LIVE_LESSON_SQL}) "
            "AND principle_embedding IS NOT NULL "
            "ORDER BY confidence DESC LIMIT 1000"
        )
        from genesis.db.request_database import run_resource_thread

        built = await run_resource_thread(db, _build_procedure_matrix, list(rows), now)
    except Exception:
        logger.debug("procedure cache reload failed — keeping prior cache", exc_info=True)
        return _procedure_cache  # table absent / DB error — never block the endpoint
    _procedure_cache = built
    return built


def _procedure_refresh_finished(_task=None) -> None:
    global _procedure_refresh_in_flight
    _procedure_refresh_in_flight = False


async def _load_procedure_cache(db: Any) -> _ProcedureCache | None:
    """Return the cached surfaceable-procedure matrix (stale-while-revalidate).

    The FIRST build runs inline (nothing to serve yet). Past the TTL the current
    snapshot is served and ONE background rebuild is scheduled, so the per-prompt
    path never pays for a rebuild. Why: recall calls on a single-user install
    arrive minutes apart — MEASURED 385 calls in ~41h, a mean gap above the 300s
    TTL — so under refresh-on-read almost every call found the cache expired and
    rebuilt inline (59 of 87 journal slow-lines showed ≥200ms in this stage).

    Staleness is bounded by TTL + one rebuild, and the one surfaced winner is
    still re-verified live in :func:`_surface_procedure`, so a procedure
    quarantined since the snapshot is never advised. On a DB/read error the last
    good cache is kept (returns None only when one was never built). The cache
    is process-global and NOT keyed on ``db`` — correct because the runtime
    passes one database (``memory_mod._db``) for its whole lifetime, either a
    legacy connection or a stable request-owned facade for that same database.
    """
    global _procedure_refresh_in_flight
    cache = _procedure_cache
    if cache is None:
        return await _rebuild_procedure_cache(db)
    if (
        time.monotonic() - cache.built_at
    ) >= _PROCEDURE_CACHE_TTL_S and not _procedure_refresh_in_flight:
        _procedure_refresh_in_flight = True
        from genesis.db.request_database import spawn_database_task

        refresh = _rebuild_procedure_cache(db)
        try:
            task = spawn_database_task(db, refresh, name="procedure_cache_refresh")
            task.add_done_callback(_procedure_refresh_finished)
        except Exception:
            refresh.close()  # never scheduled — don't leak an un-awaited coroutine
            _procedure_refresh_in_flight = False
            logger.debug("procedure cache refresh scheduling failed", exc_info=True)
    return cache


async def _surface_procedure(
    db: Any, vector: list[float], *, screen: external.Screen | None = None
) -> dict | None:
    """Return ``{"id", "task_type", "principle", "tier"}`` for the best
    procedure clearing its tier-dependent cosine bar, else None.

    Vectorized against the TTL-cached, pre-normalized matrix (see
    :func:`_load_procedure_cache`) — parity with the old per-row scalar loop
    within floating-point tolerance (measured Δ ~1e-16 vs the scalar cosine):
    same confidence-DESC row order, same strict ``>`` tie-break (first/highest-
    confidence wins), same per-tier thresholds. The only conceivable divergence
    is a cosine sitting within ~machine-ε of a tier bar flipping surface/skip —
    measure-zero on continuous embeddings and immaterial for a soft advisory.
    """
    from genesis.learning.procedural.embedding import cosine_similarity_batch

    cache = await _load_procedure_cache(db)
    if cache is None or not cache.meta:
        return None

    sims = cosine_similarity_batch(cache.matrix, vector)

    best_idx = -1
    best_sim = -1.0
    for idx, (_pid, _task, _principle, tier) in enumerate(cache.meta):
        threshold = (
            _DORMANT_SURFACE_THRESHOLD if tier == "DORMANT" else _PROCEDURE_SURFACE_THRESHOLD
        )
        sim = float(sims[idx])
        if sim < threshold:
            continue
        if sim > best_sim:
            best_sim = sim
            best_idx = idx

    if best_idx < 0:
        return None
    proc_id, task_type, principle, tier = cache.meta[best_idx]

    # The cache is up to TTL stale, so it can still hold a procedure that was
    # quarantined/deprecated since the build — the exclusion the bulk SQL filter
    # (deprecated=0 AND quarantined=0) would otherwise re-apply every call. Verify
    # the single winner live before surfacing: one PK lookup, only on the surface
    # path (a minority of prompts). Fail-closed — if it is gone, excluded, or the
    # check errors, surface nothing this turn (self-heals at the next rebuild)
    # rather than advise a procedure the rest of the system now excludes.
    #
    # The same lookup also returns the winner's LIVE text and tier, which are
    # what get surfaced. Under stale-while-revalidate the snapshot can be older
    # than the TTL (the first call after an idle gap is served the old snapshot),
    # so surfacing the cached principle could advise text that was since
    # rewritten; the live tier is re-checked against its own bar for the same
    # reason (a promotion/demotion changes which threshold applies).
    #
    # A refine rewrites principle AND embedding together, so the live text must
    # also be SCORED on the live embedding — a prompt matching the old advice
    # must not surface revised advice that does not clear the bar on its own
    # vector. An unusable live embedding fails closed (surface nothing).
    try:
        live = await db.execute_fetchall(
            "SELECT principle, activation_tier, principle_embedding FROM procedural_memory "  # noqa: S608
            f"WHERE id = ? AND deprecated = 0 AND quarantined = 0 AND ({LIVE_LESSON_SQL}) LIMIT 1",
            (proc_id,),
        )
    except Exception:
        return None
    if not live:
        return None
    from genesis.learning.procedural.embedding import cosine_similarity, unpack_embedding

    live_vec = unpack_embedding(live[0][2])
    if live_vec is None:
        return None
    live_sim = cosine_similarity(live_vec, vector)
    # The cached principle is already shortened. Never screen that fallback.
    if screen and not external.safe(screen, live[0][0], task_type, proc_id):
        return None
    live_principle = live[0][0] if live[0][0] is not None else principle
    live_tier = live[0][1] or "DORMANT"
    live_bar = (
        _DORMANT_SURFACE_THRESHOLD if live_tier == "DORMANT" else _PROCEDURE_SURFACE_THRESHOLD
    )
    if live_sim < live_bar:
        return None

    return {
        "id": proc_id,
        "task_type": task_type,
        "principle": live_principle[:200],
        **({"cut": len(live_principle) > 200} if screen else {}),
        "tier": live_tier,
    }


def _render_procedure_line(proc: dict) -> str:
    label = (
        "Procedure (unproven draft — suggestion, not authoritative)"
        if proc["tier"] == "DORMANT"
        else "Procedure"
    )
    task_type = proc.get("task_type") or ""
    pid = proc["id"][:8]
    tag = f"{label} | {task_type} | id:{pid}" if task_type else f"{label} | id:{pid}"
    return f"[{tag}] {proc['principle']}"


# ---------------------------------------------------------------------------
# Enrichment + breadcrumbs — async batch queries on the runtime db.
# ---------------------------------------------------------------------------


async def _enrich(db: Any, dicts: list[dict]) -> None:
    """Backfill ``_created_at`` + ``_wing`` from memory_metadata (in place).

    Lets a DB read error PROPAGATE — the caller routes this through
    ``HybridRetriever._ro_read``, whose fallback retries on the shared connection,
    and guards the whole enrichment step best-effort. Swallowing here would defeat
    that fallback on a transient pooled-read failure (Codex #1197 P2). Idempotent,
    so a fallback re-run is safe.
    """
    ids = [
        d["memory_id"]
        for d in dicts
        if d.get("memory_id") and not str(d["memory_id"]).startswith("code:")
    ]
    if not ids:
        return
    placeholders = ",".join("?" for _ in ids)
    rows = await db.execute_fetchall(
        f"SELECT memory_id, created_at, wing FROM memory_metadata "  # noqa: S608
        f"WHERE memory_id IN ({placeholders})",
        ids,
    )
    meta = {row[0]: (row[1], row[2]) for row in rows}
    for d in dicts:
        created_at, wing = meta.get(d.get("memory_id"), (None, None))
        d["_created_at"] = created_at
        # Prefer a wing already on the recall payload; fall back to metadata.
        payload_wing = (d.get("payload") or {}).get("wing")
        d["_wing"] = payload_wing or wing


# Strong links read per delivered memory before hidden neighbours are dropped,
# so visible ones can fill the 2 hint slots. A bound, not a scan: if all 10
# strongest links are hidden, the memory gets no breadcrumb even when a weaker
# visible link exists past them.
_BREADCRUMB_CANDIDATES = 10


async def _breadcrumbs(db: Any, dicts: list[dict]) -> None:
    """Attach up to 2 strongly-linked neighbor id-prefixes to the top 3
    delivered memories (``related_ids``), for memory_expand follow-up.

    Never offers a memory normal recall hides (deprecated or expired, the
    predicate ``memory_recall``'s graph traversal uses by default; stricter than
    ``memory_expand``, which shows deprecated neighbours): those are dropped
    before the cap, so a visible neighbour takes the freed slot. A target linked
    by several relationship types takes one slot.

    Lets a DB read error PROPAGATE (see :func:`_enrich`): the caller's ``_ro_read``
    fallback + best-effort guard handle it, and the writes are idempotent. A
    failed visibility read therefore costs the breadcrumbs, never shows a
    hidden id. Nothing is written until every read has succeeded.
    """
    if not dicts:
        return
    from genesis.memory.graphstore import invalid_memory_ids_among

    seen = {d.get("memory_id") for d in dicts}
    candidates: list[tuple[dict, list[str]]] = []
    for d in dicts[:3]:
        mid = d.get("memory_id")
        if not mid:
            continue
        rows = await db.execute_fetchall(
            "SELECT target_id FROM memory_links "
            "WHERE source_id = ? AND strength >= 0.5 "
            "ORDER BY strength DESC LIMIT ?",
            (mid, _BREADCRUMB_CANDIDATES),
        )
        if rows:
            candidates.append((d, [row[0] for row in rows]))
    if not candidates:
        return
    hidden = await invalid_memory_ids_among(db, {i for _, ids in candidates for i in ids})
    for d, ids in candidates:
        # Cap the distinct visible links, then drop delivered ones (as before
        # hidden ids were filtered), so a delivered neighbour still uses a slot.
        visible = list(dict.fromkeys(i for i in ids if i not in hidden))[:2]
        full = [i for i in visible if i not in seen]
        if full:
            d["related_ids"] = [mid[:8] for mid in full]
            # Full ids for the label step and the recall trace; never rendered.
            d["_related_full"] = full


async def _breadcrumb_label_plan(db: Any, dicts: list[dict]) -> Any:
    """The SQLite half of the breadcrumb labels: which hint ids may be labelled.

    Runs on a pooled read connection (``_ro_read``); the vector-store read in
    :func:`_attach_breadcrumb_labels` runs after that connection is released, so
    a slow label read never holds a pool slot. Never labels a hidden memory
    (:func:`_breadcrumbs` already drops them; a hint can expire between the two
    reads). ``None`` means every label is withheld.
    """
    from genesis.memory.neighbour_labels import LabelPlan, label_plan

    ids = [mid for d in dicts for mid in d.get("_related_full") or ()]
    if not ids:
        return LabelPlan()
    return await label_plan(db, ids, include_hidden=False)


async def _attach_breadcrumb_labels(db: Any, dicts: list[dict], qdrant: Any, plan: Any) -> None:
    """Attach ``related_labels`` ({8-char id: a few words}) to the breadcrumbs.

    Separate from :func:`_breadcrumbs` so a failure here costs only the labels.
    Shares the label exclusions with ``memory_expand``
    (``memory.neighbour_labels``). ``db`` only owns the worker thread. Never
    raises.
    """
    if qdrant is None or plan is None:
        return
    from genesis.memory.neighbour_labels import labels_from_plan

    try:
        labels = await labels_from_plan(db, qdrant, plan, max_words=6)
    except Exception:
        logger.debug("breadcrumb labels failed", exc_info=True)
        return
    for d in dicts:
        shown = {
            mid[:8]: labels[mid] for mid in d.get("_related_full") or () if labels and mid in labels
        }
        if shown:
            d["related_labels"] = shown


async def _breadcrumb_labels(db: Any, dicts: list[dict], qdrant: Any) -> None:
    """Both halves on one connection (tests and callers without a pool)."""
    if qdrant is None:
        return
    try:
        plan = await _breadcrumb_label_plan(db, dicts)
    except Exception:
        logger.debug("breadcrumb label plan failed", exc_info=True)
        return
    await _attach_breadcrumb_labels(db, dicts, qdrant, plan)


def _shown_hints(dicts: list[dict]) -> list[str]:
    """The full ids of the breadcrumb hints shown, once each, in order (recall trace).

    Two delivered memories can share a neighbour; the metric counts ids shown.
    """
    return list(dict.fromkeys(mid for d in dicts for mid in d.get("_related_full") or ()))


# ---------------------------------------------------------------------------
# H-1 working-set shadow projection (post-selection, degraded).
# ---------------------------------------------------------------------------


def _shadow_projection(dicts: list[dict], suppress_ids: frozenset[str]) -> dict:
    """Project the PR2b novelty gate over the DELIVERED set (H-1 measurement).

    Post-selection (Option C): the endpoint reuses ``memory_proactive``'s
    delivered set, not the full scored candidate pool the old in-process fork
    saw, so the serendipity-boost promotion of never-seen items from deeper in
    the pool can't be measured — only suppression of already-surfaced ids and
    the never-surfaced count among the delivered. The PR2a window re-baselines
    at flip (user decision 2026-07-19), which this degraded projection matches.
    """
    delivered = [d.get("memory_id") for d in dicts if d.get("memory_id")]
    suppressed = sum(1 for mid in delivered if mid in suppress_ids)
    projected = [mid for mid in delivered if mid not in suppress_ids]
    serendipity = sum(
        1
        for d in dicts
        if d.get("collection") != "knowledge_base"
        and (d.get("payload") or {}).get("retrieved_count", -1) == 0
    )
    return {
        "projected_ids": projected,
        "projected_injected": len(projected),
        "suppressed": suppressed,
        "serendipity_boosted": serendipity,
    }


# ---------------------------------------------------------------------------
# The engine.
# ---------------------------------------------------------------------------


def _kind(d: dict) -> str:
    mid = str(d.get("memory_id", ""))
    if mid.startswith("code:"):
        return "code"
    if d.get("collection") == "knowledge_base":
        return "kb"
    return "memory"


def _result_row(d: dict) -> dict:
    """The per-result structured payload the hook's H-1 measurement consumes.

    ``retrieved_count`` is the recall payload's PRE-bump value (recall's own
    write-back runs after result assembly); a missing key (FTS-only hit) is
    left absent so the hook's ``_retrieved_count`` default (-1) excludes it
    from the never-surfaced stat, exactly as the old fork did.
    """
    payload = d.get("payload") or {}
    row = {
        "memory_id": d.get("memory_id"),
        "collection": d.get("collection"),
        "kind": _kind(d),
        "via_graph": bool(d.get("via_graph")),
        "score": d.get("score"),
        "origin_class": d.get("origin_class"),
        "source_pipeline": d.get("source_pipeline"),
    }
    if "retrieved_count" in payload:
        row["retrieved_count"] = payload["retrieved_count"]
    return row


async def proactive_context(
    *,
    prompt: str,
    session_id: str = "",
    profile: str = DEFAULT_PROFILE,
    file_keywords: list[str] | None = None,
    suppress_ids: frozenset[str] | list[str] | None = None,
    budget_s: float | None = None,
    started_at: float | None = None,
    trigger: str = "absent",
    external_screening: bool = False,
) -> dict:
    """Build the proactive injection context for one prompt.

    ``trigger`` is the hook's turn kind (``genesis.memory.turn_kind``), saved in
    the recall trace and used for nothing else; ``absent`` when the caller sent
    none.

    ``budget_s`` / ``started_at`` (P9, the route passes them only with
    ``proactive.partial_results`` on): the route's limit and the monotonic
    instant its clock started. With them recall runs its lanes side by side
    against :class:`RecallDeadlines`, the steps after recall are cut at the
    final deadline, and a recall that skipped a search lane or the linked
    memories leads ``lines`` with a ``[Recall partial — skipped: …]`` notice
    (see ``_partial_notice`` for what is trace-only). Without them, today's
    behaviour (including the pre-embed below).

    Returns a JSON-serializable dict (see routes/proactive.py for the wire
    contract): ``lines`` (print-ready, server-owned), ``results`` (structured,
    for the hook's H-1 measurement), ``procedure``, ``shadow``, ``budget``,
    ``embedding`` (for the hook's ambient fold), ``timings_ms``, ``engine``.

    Never raises for content reasons — every enrichment stage is best-effort;
    a hard failure propagates so the route can 5xx and the hook falls back.
    """
    t0 = time.monotonic()
    # Read once here and again when the request ends (either way), so a slow or
    # cancelled recall says how stalled the box was while it ran.
    pressure0, cpu0 = _pressure_totals(), time.process_time()
    deadlines: RecallDeadlines | None = None
    if budget_s is not None:
        # Count from the route's own clock when its stamp is plausible; a stamp
        # from the future or older than the whole budget is ignored.
        start = (
            started_at
            if started_at is not None and 0.0 <= t0 - started_at < budget_s
            else t0
        )
        deadlines = RecallDeadlines(
            lanes=start + budget_s - _LANES_RESERVE_S,
            final=start + budget_s - _REPLY_RESERVE_S,
        )
    if profile not in _PROFILES:
        profile = DEFAULT_PROFILE
    prof = _PROFILES[profile]
    screen = await asyncio.to_thread(external.request_screen) if external_screening else None
    cuts: list[int] = []
    proof = {"external_screening": external.VERSION, "cut_lines": cuts} if screen else {}
    suppress = frozenset(suppress_ids or ())

    stance = classify_stance(prompt)
    budget, cap = _budget_for(stance, profile)

    empty = {
        **proof,
        "status": "ok",
        "lines": [],
        "results": [],
        "procedure": None,
        "shadow": {},
        "budget": {"stance": stance, "limit": budget, "kb_slots": 0},
        "embedding": None,
        "timings_ms": {},
        "engine": {},
    }
    if budget <= 0:
        # A configured zero budget skips retrieval entirely, but the call still
        # happened: it gets the every-call timing line and (if on) a trace row
        # saying WHY nothing was injected, so the journal/trace denominators
        # count every endpoint call.
        total = round((time.monotonic() - t0) * 1000, 1)
        empty["timings_ms"] = {"total": total}
        logger.info("proactive recall timing: total=%s skipped=zero_budget", total)
        if _trace_enabled():
            from genesis.memory.recall_trace import new_trace_id

            try:
                from genesis.mcp.memory import core as _core

                skip_db = _core._memory_mod()._db
            except Exception:
                skip_db = None
            if skip_db is not None:
                skip_trace = {
                    "trace_id": new_trace_id(),
                    "caller": "proactive_endpoint",
                    "profile": profile,
                    "trigger": trigger,
                    "stance": stance,
                    "budget": budget,
                    "outcome": "skipped:zero_budget",
                    "timings_ms": {"total": total},
                }
                _schedule_trace_write(skip_db, skip_trace, session_id)
                empty["engine"] = {"trace_id": skip_trace["trace_id"]}
        return empty

    from genesis.mcp.memory import core as _core

    memory_mod = _core._memory_mod()
    memory_mod._require_init()
    retriever = memory_mod._retriever
    db = memory_mod._db

    # The whole awaited phase sequence runs inside a try/except CancelledError.
    # When the dashboard route's budget expires it cancels this coroutine
    # (dashboard/_blueprint.py `_async_route` calls future.cancel(), which
    # schedules a thread-safe task-cancel on the loop) and CancelledError is
    # raised HERE at whatever await is in flight. Without this catch the
    # accumulated phase timings die with the frame and the 503 logs nothing —
    # the exact observability gap behind the #1169 timeout hunt (the completion
    # path below only logs when the coroutine finishes). We record each phase
    # into `timings` as it completes and track the in-flight `phase`, then on
    # cancellation WARN with the phase + partials and RE-RAISE so the task still
    # completes as cancelled. CancelledError is a BaseException, so the inner
    # best-effort `except Exception` blocks never swallow it.
    timings: dict[str, Any] = {}
    phase = "embed"
    # Monotonic clock at the start of the in-flight `phase`, so on cancellation we can
    # report how long the coroutine was stuck in the phase that got cancelled
    # (`phase_wall_ms`) — the recall phase completes in ~0.5s but a 503 burns ~4s in it,
    # and that gap is the whole question PR-2c answers. Updated at each phase transition.
    phase_started_at = time.monotonic()
    vector: list[float] | None = None
    engine_stats: dict[str, Any] = {}
    if deadlines is not None:
        engine_stats["budget_mode"] = True
    rerank_live = False
    # Per-recall retrieval trace (recall_trace.py): a caller-owned sink the
    # engine drops references into; built + written OFF-path at the end.
    trace: dict[str, Any] | None = None
    if _trace_enabled():
        from genesis.memory.recall_trace import new_trace_id

        trace = {
            "trace_id": new_trace_id(),
            "caller": "proactive_endpoint",
            "profile": profile,
            "trigger": trigger,
            "stance": stance,
            "budget": budget,
        }
    try:
        # Decide once what of the prompt may leave the box; recall below reuses
        # the decision. Embed once (cache-shared with recall's internal embed of
        # the same text → a warm hit) — reused for procedure cosine + returned
        # for the ambient fold.
        t_embed = time.monotonic()
        recall_query = None  # recall decides for itself if this step fails
        try:
            recall_query = await prepare_recall_query(prompt, db)
            if deadlines is None:
                # With a budget the embed runs inside recall's outbound lane
                # instead, beside the keyword lane (one embedding per request).
                vector, _available = await retriever._embed_query(recall_query)
        except Exception:
            logger.debug("proactive embed failed — degrading", exc_info=True)
        timings["embed"] = round((time.monotonic() - t_embed) * 1000, 1)

        # Rerank posture is read LIVE from config (proactive.profiles.<p>.rerank)
        # so the documented ``rerank: off`` latency/cost kill switch takes effect
        # without a restart — _PROFILES only supplies the default when config is
        # silent, and reranking still no-ops downstream without API_KEY_VOYAGE.
        rerank_live = _rerank_for(profile)

        # The shared security pipeline (recall + filters + wrap + enforce + graph
        # expansion + immunity emit + retrieved_count write-back).
        # filter_noise + kb_slots restore the pre-flip hook's content guards
        # (garbage rows + non-intentional knowledge_base + the KB slot budget)
        # INSIDE the engine's backfill loop and BEFORE external-content wrapping —
        # so a dropped noisy/over-cap hit is backfilled from the deeper safe pool
        # (not left as a hole), the garbage check sees raw content, and dropped
        # items skip retrieved_count write-backs (Codex on #1169). memory_proactive
        # (the MCP tool) passes neither, so it is byte-for-byte unchanged.
        kb_slots = max(1, budget // 3)
        phase = "recall"
        t_recall = time.monotonic()
        phase_started_at = t_recall
        dicts = await _core._proactive_impl(
            prompt,
            limit=budget,
            rerank=rerank_live,
            extra_fts_terms=[k for k in (file_keywords or []) if k] or None,
            filter_noise=True,
            kb_slots=kb_slots,
            rerank_timeout_s=_RERANK_TIMEOUT_S,
            stats=engine_stats,
            # This is THE latency-budgeted per-prompt path: push recall's
            # write-backs/emits + the immunity emit off the request path so the
            # 4.5s route budget isn't spent on post-result DB writes (ac27b693).
            defer_side_effects=True,
            trace=trace,
            prepared=recall_query,
            **({"screen": screen} if screen else {}),
            **({"deadlines": deadlines} if deadlines is not None else {}),
        )
        timings["recall"] = round((time.monotonic() - t_recall) * 1000, 1)
        if deadlines is not None:
            # The lane's vector, for the procedure cosine and the ambient fold.
            vector = engine_stats.pop("query_vector", None)

        phase = "enrich"
        t_enrich = time.monotonic()
        phase_started_at = t_enrich
        # PR-4b (ac27b693): route these post-recall reads off the shared write
        # lock onto recall's read-only pool via the same _ro_read seam recall's
        # own reads use. Both are pure indexed SELECTs (memory_metadata PK /
        # memory_links source_id), so under concurrency they were queuing behind
        # server writes, not query cost. _ro_read runs fn(pooled_conn, *args) and,
        # on any pool miss/error, retries on the shared connection — so the
        # helpers deliberately do NOT swallow their own DB errors (that would hide
        # a transient pooled-read failure from the fallback; Codex #1197 P2). The
        # best-effort catch lives HERE so that if BOTH the pooled and shared reads
        # fail, enrichment degrades to nothing rather than failing recall (the
        # pre-pool best-effort contract). retriever is genesis.mcp.memory._retriever
        # (see CC memory two_retriever_wiring) — the same instance the pool was
        # wired into in PR-4.
        # Under a budget the whole step is cut at the final deadline: the
        # helpers write into the dicts only after their reads return, so a cut
        # leaves rows with or without hints, never half-written ones.
        bound = _bounded(deadlines.final if deadlines is not None else None)
        try:
            async with bound:
                try:
                    await retriever._ro_read(_enrich, dicts)
                    await retriever._ro_read(_breadcrumbs, dicts)
                except Exception:
                    logger.debug("post-recall enrichment/breadcrumbs failed", exc_info=True)
                # Labels in their own try: a failure keeps the bare hint ids above.
                qdrant = getattr(retriever, "_qdrant", None)
                if qdrant is not None and not screen:
                    try:
                        # SQLite on the pool; the vector read after the slot is released.
                        plan = await retriever._ro_read(_breadcrumb_label_plan, dicts)
                        await _attach_breadcrumb_labels(db, dicts, qdrant, plan)
                    except Exception:
                        logger.debug("breadcrumb labels failed", exc_info=True)
        except TimeoutError:
            if not _cut(bound):
                raise
            engine_stats["enrich_timed_out"] = True
        timings["enrich"] = round((time.monotonic() - t_enrich) * 1000, 1)

        if screen:
            screened = await asyncio.to_thread(_screen_results, dicts, screen)
            if trace is not None:
                kept_ids = {row["memory_id"] for row in screened}
                trace.setdefault("drops", {}).update(
                    {row["memory_id"]: "screening" for row in dicts if row["memory_id"] not in kept_ids}
                )
            dicts = screened
            lines = render_cc_hook(dicts, cuts=cuts)
        else:
            lines = prof.renderer(dicts)

        phase = "procedure"
        t_proc = time.monotonic()
        phase_started_at = t_proc
        procedure = None
        if vector:
            bound = _bounded(deadlines.final if deadlines is not None else None)
            try:
                async with bound:
                    procedure = await _surface_procedure(db, vector, **({"screen": screen} if screen else {}))
            except TimeoutError:
                if not _cut(bound):
                    raise
                engine_stats["procedure_timed_out"] = True
                procedure = None
            if procedure:
                if screen and procedure.get("cut"):
                    cuts.append(len(lines))
                lines.append(_render_procedure_line(procedure))
                # HONEST funnel signal: bump surfaced_count (NOT invocation_count
                # — passive surfacing must never feed the promoter, which reads
                # invocation_count). This lives server-side so EVERY profile
                # records it in one place; the pre-flip fork bumped it in the hook
                # (_record_procedure_surfaced), which the thin-client flip removes.
                # SEMANTIC: counts "the engine included this procedure in a
                # RETURNED recall response." Under the split client/server model
                # this can marginally over-count vs "the user saw it": if this
                # response is slow enough that the client times out (past its
                # budget, see the hook's _SERVER_TIMEOUT_S) and falls back to the
                # degraded path, the bump already committed but the line was never
                # injected. Accepted — surfaced_count is advisory (never feeds
                # promotion) and the window is a narrow race; a perfect fix would
                # need the client to report surfaced-shown back (tracked follow-up).
                # Best-effort: a bump failure must never fail recall. Deferred off
                # the latency path (ac27b693) — this is an advisory funnel counter,
                # never read synchronously, so a background write is strictly safe.
                _proc_id = procedure["id"]

                async def _bump_surfaced(proc_id: str = _proc_id) -> None:
                    try:
                        await db.execute(
                            "UPDATE procedural_memory SET surfaced_count = surfaced_count + 1 WHERE id = ?",
                            (proc_id,),
                        )
                        await db.commit()
                    except Exception:
                        logger.debug("surfaced_count bump failed", exc_info=True)

                from genesis.db.request_database import DatabaseScopeError, spawn_database_task

                try:
                    spawn_database_task(db, _bump_surfaced(), name="proactive_surfaced_count")
                except DatabaseScopeError:
                    logger.debug("Surfaced-count observation refused by database admission")

        timings["procedure"] = round((time.monotonic() - t_proc) * 1000, 1)
    except asyncio.CancelledError:
        # Dominant cause is the route's 4.5s budget expiring mid-flight (the 503
        # path); the route logs its own "exceeded timeout" line at the same
        # timestamp to correlate against. Surface which phase was in flight + the
        # timings gathered so far — the signal the 503 previously discarded —
        # rather than assert a cause, then re-raise so the task completes as
        # cancelled.
        #
        # PR-2c: the ~4s that a cancelled recall burns is the open question, so pull in
        # three signals the bare phase name lacked. (1) Fold the recall sub-stage timers
        # the engine already wrote into `engine_stats` before the cancel — the stage
        # after the last present key is where it starved (an EMPTY fold ⇒ died in the
        # first stage, the Qdrant `to_thread` vector search). (2) `phase_wall_ms` — how
        # long we sat in the cancelled phase, so recall's ~0.5s success cost vs the ~4s
        # cancel is explicit. (3) The default-executor pending depth: a deep queue with
        # low loop-lag means `to_thread` (Qdrant/git) saturation, NOT loop starvation —
        # the alternative the lag sampler can't see. All best-effort, log-only.
        _fold_engine_substages(timings, engine_stats)
        if deadlines is not None:
            _fold_lane_embed(timings)
            if vector is None:  # cancelled before recall returned it
                vector = engine_stats.get("query_vector")
        timings["phase_wall_ms"] = round((time.monotonic() - phase_started_at) * 1000, 1)
        timings["cancelled_after_ms"] = round((time.monotonic() - t0) * 1000, 1)
        timings.update(_pressure_deltas(pressure0, cpu0))
        logger.warning(
            "proactive recall CANCELLED at phase=%s; executor=%s; partial timings=%s",
            phase,
            default_executor_pending(),
            timings,
        )
        if trace is not None:
            trace["outcome"] = f"cancelled:{phase}"
            trace["timings_ms"] = dict(timings)
            trace["degraded_reasons"] = _degraded_reasons(engine_stats, vector, rerank_live, trace)
            _schedule_trace_write(db, trace, session_id)
        raise
    except Exception:
        if trace is not None:
            trace["outcome"] = f"error:{phase}"
            trace["timings_ms"] = dict(timings)
            trace["degraded_reasons"] = _degraded_reasons(engine_stats, vector, rerank_live, trace)
            _schedule_trace_write(db, trace, session_id)
        raise

    shadow = _shadow_projection(dicts, suppress)
    results = [_result_row(d) for d in dicts]

    timings["total"] = round((time.monotonic() - t0) * 1000, 1)
    total_ms = timings["total"]
    # Sub-stage breakdown of the `recall` bucket (ac27b693): surfaced so a slow
    # recall can be attributed to a specific stage from the journal alone,
    # instead of guessed. PR-4 added the read-stage timers (event/expired/
    # breadcrumbs) + assembly so the previously-unaccounted recall residual
    # (read-lock contention) is now attributable. Present only when recall
    # populated them. Same fold the cancellation path uses (PR-2c) so both the
    # success and 503 logs carry an identical sub-stage vocabulary.
    _fold_engine_substages(timings, engine_stats)
    if deadlines is not None:
        _fold_lane_embed(timings)
    timings.update(_pressure_deltas(pressure0, cpu0))
    reasons = _degraded_reasons(engine_stats, vector, rerank_live, trace)
    if deadlines is not None:
        notice = _partial_notice(reasons)
        if notice is not None:
            lines.insert(0, notice)
            cuts[:] = [index + 1 for index in cuts]
            # The notice, not the reasons: a withheld reason code can say the
            # prompt matched a stored credential, which the journal need not.
            logger.info("proactive recall partial: %s", notice)
    if total_ms > _SLOW_RECALL_LOG_MS:
        # One INFO line per slow call so a latency regression is diagnosable
        # from the journal alone (the 503 path discards timings_ms entirely —
        # this was the observability gap behind the #1169 timeout hunt).
        logger.info("proactive recall slow: %s", timings)
    else:
        # Every OTHER completed call gets one compact line too. Logging only the
        # slow tail made true p50/p95 unmeasurable — the journal held a sample
        # conditioned on being slow. Slow calls keep their original full line
        # (existing greps depend on it) and 503s keep the CANCELLED warning, so
        # together the three lines cover every call exactly once. Volume is one
        # line per prompt (hundreds per day on a busy install).
        logger.info("proactive recall timing: %s", _compact_timings(timings))
    intent_category = classify_intent(prompt).category
    if trace is not None:
        trace["outcome"] = "ok"
        trace["intent"] = intent_category
        trace["timings_ms"] = dict(timings)
        trace["delivered"] = [d.get("memory_id") for d in dicts if d.get("memory_id")]
        trace["hints"] = _shown_hints(dicts)
        trace["degraded_reasons"] = reasons
        _schedule_trace_write(db, trace, session_id)
    return {
        **proof,
        "status": "ok",
        "lines": lines,
        "results": results,
        "procedure": ({"id": procedure["id"], "tier": procedure["tier"]} if procedure else None),
        "shadow": shadow,
        "budget": {"stance": stance, "limit": budget, "kb_slots": kb_slots, "cap": cap},
        "embedding": vector,
        "timings_ms": timings,
        "engine": {
            # EXECUTED, not requested — a missing Voyage key, API failure, or
            # timebox expiry leaves results in RRF order even when the profile
            # asked to rerank. (The requested-not-executed reading of this flag
            # is how the 2.0s budget got validated against a no-rerank install.)
            "reranked": bool(engine_stats.get("rerank_executed", False)),
            "rerank_requested": rerank_live,
            "rerank_timed_out": bool(engine_stats.get("rerank_timed_out", False)),
            "graph_expansion": graph_expansion.expansion_mode(),
            "intent": intent_category,
            "profile": profile,
            # Join key for the off-path ``recall_trace`` eval row (None = off).
            "trace_id": trace["trace_id"] if trace is not None else None,
        },
    }
