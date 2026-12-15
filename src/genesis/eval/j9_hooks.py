"""Lightweight eval event emitters for J-9 instrumentation.

Each function is fire-and-forget — errors are logged but never propagate
to the caller. This ensures eval instrumentation cannot break production
code paths.
"""

from __future__ import annotations

import logging

import aiosqlite

from genesis.db.crud import j9_eval

logger = logging.getLogger(__name__)


def _resolve_session_id(explicit: str | None) -> str | None:
    """Resolve session_id via fallback chain: explicit → ContextVar → env var.

    MCP servers run in separate processes and can't see the ContextVar,
    but they inherit GENESIS_SESSION_ID from the CCInvoker's env.
    """
    if explicit:
        return explicit
    try:
        from genesis.observability.session_context import get_session_id
        ctx_sid = get_session_id()
        if ctx_sid:
            return ctx_sid
    except ImportError:
        pass  # MCP servers may not have session_context available
    from genesis.caller_context import caller_context

    return caller_context().session_id


async def emit_recall_fired(
    db: aiosqlite.Connection,
    *,
    query: str | None,
    result_count: int,
    top_scores: list[float],
    memory_ids: list[str],
    latency_ms: float,
    source: str,
    query_withheld: bool = False,
    session_id: str | None = None,
    mode: str | None = None,
    pipeline_used: str | None = None,
    intent_category: str | None = None,
    graph_boost_applied: bool = False,
    mean_score: float | None = None,
    wing: str | None = None,
    entrenchment_corr: float | None = None,
    mean_retrieved_count: float | None = None,
    mean_age_days: float | None = None,
    trace_id: str | None = None,
) -> str | None:
    """Log a memory recall() invocation as an eval event.

    ``trace_id`` joins this event to its ``recall_trace`` row (whose
    ``eval_events.id`` it is) — set only on the proactive endpoint path.

    Returns the event id so callers can link diagnostics events.

    ``entrenchment_corr`` / ``mean_retrieved_count`` / ``mean_age_days`` carry
    the MEM-005 activation-entrenchment signal (monitor-only): the rank
    correlation between a result's retrieval frequency and its final score,
    plus the mean retrieval count and age of the returned set.

    ``query`` is the recall request's OUTBOUND text (``RecallQuery.outbound``),
    because the relevance judge sends it to an external model. A withheld query
    records ``query_withheld`` and no text at all.
    """
    try:
        metrics: dict = {
            "result_count": result_count,
            "top_scores": top_scores[:10],
            "memory_ids": memory_ids[:10],
            "latency_ms": round(latency_ms, 1),
            "source": source,
            "graph_boost_applied": graph_boost_applied,
        }
        if query_withheld or query is None:
            metrics["query_withheld"] = True
        else:
            metrics["query"] = query[:500]
        if mode:
            metrics["mode"] = mode
        if pipeline_used:
            metrics["pipeline_used"] = pipeline_used
        if intent_category:
            metrics["intent_category"] = intent_category
        if mean_score is not None:
            metrics["mean_score"] = round(mean_score, 4)
        if wing:
            metrics["wing"] = wing
        if entrenchment_corr is not None:
            metrics["entrenchment_corr"] = round(entrenchment_corr, 4)
        if mean_retrieved_count is not None:
            metrics["mean_retrieved_count"] = mean_retrieved_count
        if mean_age_days is not None:
            metrics["mean_age_days"] = mean_age_days
        if trace_id:
            metrics["trace_id"] = trace_id
        return await j9_eval.insert_event(
            db,
            dimension="memory",
            event_type="recall_fired",
            session_id=_resolve_session_id(session_id),
            metrics=metrics,
        )
    except Exception:
        logger.debug("eval: failed to emit recall_fired", exc_info=True)
        return None


async def update_recall_metrics(
    db: aiosqlite.Connection, event_id: str, **fields: object,
) -> None:
    """Merge additional metrics into an already-emitted ``recall_fired`` event.

    MEM-003: the MCP recall layer (memory_recall / knowledge_recall) enriches
    the single event the retriever already emitted — adding mode, pipeline_used,
    and post-filter counts — instead of emitting a second recall_fired event
    that would double-count in the J-9 aggregator and batch judge. Fire-and-
    forget: errors are logged, never propagated.
    """
    try:
        await j9_eval.update_event_metrics(db, event_id, **fields)
    except Exception:
        logger.debug("eval: failed to update recall metrics", exc_info=True)


async def emit_proposal_resolved(
    db: aiosqlite.Connection,
    *,
    proposal_id: str,
    status: str,
    confidence: float | None = None,
    action_type: str | None = None,
) -> None:
    """Log an ego proposal resolution (approved/rejected/etc)."""
    try:
        await j9_eval.insert_event(
            db,
            dimension="ego",
            event_type="proposal_resolved",
            subject_id=proposal_id,
            metrics={
                "status": status,
                "confidence": confidence,
                "action_type": action_type,
            },
        )
    except Exception:
        logger.debug("eval: failed to emit proposal_resolved", exc_info=True)


async def emit_procedure_invoked(
    db: aiosqlite.Connection,
    *,
    procedure_id: str,
    confidence: float,
    matched_tags: list[str],
    session_id: str | None = None,
) -> None:
    """Log a procedure recall invocation."""
    try:
        await j9_eval.insert_event(
            db,
            dimension="procedure",
            event_type="procedure_invoked",
            subject_id=procedure_id,
            session_id=_resolve_session_id(session_id),
            metrics={
                "confidence_at_invoke": confidence,
                "matched_tags": matched_tags[:10],
            },
        )
    except Exception:
        logger.debug("eval: failed to emit procedure_invoked", exc_info=True)


async def emit_procedure_outcome(
    db: aiosqlite.Connection,
    *,
    procedure_id: str,
    success: bool,
    confidence_after: float,
) -> None:
    """Log a procedure success/failure outcome."""
    try:
        await j9_eval.insert_event(
            db,
            dimension="procedure",
            event_type="procedure_outcome",
            subject_id=procedure_id,
            metrics={
                "success": success,
                "confidence_after": confidence_after,
            },
        )
    except Exception:
        logger.debug("eval: failed to emit procedure_outcome", exc_info=True)


async def emit_gate_decision(
    db: aiosqlite.Connection,
    *,
    task_type: str,
    outcome: str,
    allowed: bool,
    confidence: float,
    flags: list[str],
) -> None:
    """Log a validation gate decision for procedural extraction."""
    try:
        await j9_eval.insert_event(
            db,
            dimension="procedure",
            event_type="gate_decision",
            metrics={
                "task_type": task_type,
                "outcome": outcome,
                "allowed": allowed,
                "confidence": confidence,
                "flags": flags[:5],
            },
        )
    except Exception:
        logger.debug("eval: failed to emit gate_decision", exc_info=True)


async def emit_recall_diagnostics(
    db: aiosqlite.Connection,
    *,
    recall_event_id: str | None,
    qdrant_pool_size: int,
    fts_pool_size: int,
    event_pool_size: int,
    total_candidates: int,
    overlap_count: int,
    score_spread: float | None,
    embedding_available: bool,
    intent_category: str,
    intent_confidence: float,
    query_expanded: bool,
) -> None:
    """Log intermediate retrieval pipeline diagnostics for a recall.

    Captures source pool sizes, overlap statistics, and RRF score
    distribution — data that exists in local variables during recall()
    but otherwise goes out of scope.
    """
    try:
        await j9_eval.insert_event(
            db,
            dimension="memory",
            event_type="recall_diagnostics",
            subject_id=recall_event_id,
            metrics={
                "qdrant_pool": qdrant_pool_size,
                "fts_pool": fts_pool_size,
                "event_pool": event_pool_size,
                "total_candidates": total_candidates,
                "overlap": overlap_count,
                "score_spread": score_spread,
                "embedding_available": embedding_available,
                "intent": intent_category,
                "intent_confidence": round(intent_confidence, 3),
                "query_expanded": query_expanded,
            },
        )
    except Exception:
        logger.debug("eval: failed to emit recall_diagnostics", exc_info=True)


async def emit_recall_corrected(
    db: aiosqlite.Connection,
    *,
    recall_event_id: str | None,
    bucket: str,
    grades: list[float | None],
    action_taken: str,
    result_count_before: int,
    result_count_after: int,
    latency_ms: float,
) -> None:
    """Log a selective-corrective-retrieval (CRAG) decision for calibration.

    Fired by ``genesis.memory.corrective.maybe_correct_recall`` for every graded
    recall — including the dark ``Ambiguous`` branch that takes no action — so the
    grader's bucket thresholds can be calibrated against real recalls before the
    corrective loop is widened beyond the conservative ``Incorrect``-only action.
    Linked to the originating recall via ``subject_id=recall_event_id``.
    """
    try:
        await j9_eval.insert_event(
            db,
            dimension="memory",
            event_type="recall_corrected",
            subject_id=recall_event_id,
            metrics={
                "bucket": bucket,
                "grades": [round(g, 3) if g is not None else None for g in grades],
                "action_taken": action_taken,
                "count_before": result_count_before,
                "count_after": result_count_after,
                "latency_ms": round(latency_ms, 1),
            },
        )
    except Exception:
        logger.debug("eval: failed to emit recall_corrected", exc_info=True)


async def emit_recall_used(
    db: aiosqlite.Connection,
    *,
    memory_ids: list[str],
    source: str = "memory_expand",
    session_id: str | None = None,
    claude_pid: int | None = None,
    claude_started: str | None = None,
) -> None:
    """Log that specific memories were accessed/used downstream.

    This provides the implicit relevance signal that
    _compute_memory_quality() in j9_aggregator expects from
    'recall_used' events. ``session_id`` is stored as given (no fallback
    chain); ``claude_pid`` and ``claude_started`` (the expanding Claude Code
    process and its start time, which tells a reused pid apart) go in the
    metrics, so an expand can be joined to the hook hints that process was shown
    through ``cc_sessions.pid`` even after a conversation reset.
    """
    try:
        await j9_eval.insert_event(
            db,
            dimension="memory",
            event_type="recall_used",
            metrics={
                "memory_ids": memory_ids[:20],
                "source": source,
                "used": True,
                "count": len(memory_ids),
                **({"claude_pid": claude_pid} if claude_pid else {}),
                **({"claude_started": claude_started} if claude_pid and claude_started else {}),
            },
            session_id=session_id,
        )
    except Exception:
        logger.debug("eval: failed to emit recall_used", exc_info=True)
