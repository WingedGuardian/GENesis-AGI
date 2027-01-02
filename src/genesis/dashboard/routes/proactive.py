"""Proactive recall endpoint — the UserPromptSubmit hook's server backend.

``POST /api/genesis/hook/recall`` : ``{prompt, session_id, profile,
file_keywords, suppress_ids, trigger}`` in → formatted injection context out (see
:func:`genesis.memory.proactive.proactive_context` for the response shape).

The ``scripts/proactive_memory_hook.py`` thin client calls this over loopback
every prompt and falls back to a degraded FTS5-only local path on any non-200.
External terminal hooks also send integer ``external_screening=1`` with
``profile=cc_hook`` and an empty session ID. Successful responses contain
``status``, screened ``lines``, the same version and zero-based ``cut_lines``
indices. Disabled responses remain silent and carry no recalled text.

Open (no bearer token) — same posture as ``/api/genesis/memory/search`` and
the guardian health probe (user decision 2026-07-19); loopback bind + the
memory system already being reachable via ``/api/genesis/memory/search`` mean
a token would add friction without closing a new surface. Bounded at 4.5s —
on expiry the worker returns 503 and the hook falls back rather than blocking
the prompt. The bound is sized to the MEASURED cold-path p99 of the production
engine (2026-07-21: DeepInfra embed ~0.4-1.0s + Voyage rerank ≤1.0s timebox +
retrieval/enrichment ~0.2-2.0s under load on a 60k-row corpus), with headroom
left inside the hook wrapper's 10s ceiling for the hook's own session-local
work. The original 2.0s value was validated on an install that silently ran
no reranker (missing API key), shadow graph expansion, and half the corpus —
see the #1169 timeout investigation.

With ``proactive.partial_results`` on, the handler passes that budget and the
decorator's submit stamp to the engine, which then returns what it has before
the limit instead of being cancelled at it (P9).
"""

from __future__ import annotations

import logging

from flask import jsonify, request

from genesis.dashboard._blueprint import _async_route, blueprint, route_submitted_at

logger = logging.getLogger(__name__)


# The route's limit. The engine's own budget (partial_results) is derived from it.
ROUTE_BUDGET_S = 4.5


@blueprint.route("/api/genesis/hook/recall", methods=["POST"])
@_async_route(timeout=ROUTE_BUDGET_S)
async def proactive_recall():
    """Build proactive injection context for one prompt (hook backend)."""
    from genesis.runtime import GenesisRuntime

    rt = GenesisRuntime.instance()
    if not rt.is_bootstrapped or rt.db is None:
        return jsonify({"error": "Not bootstrapped"}), 503

    data = request.get_json(silent=True) or {}
    prompt = (data.get("prompt") or "").strip()
    if not prompt:
        return jsonify({"error": "prompt required"}), 400

    from genesis.memory.proactive import (
        partial_results_enabled,
        proactive_context,
        proactive_enabled,
    )
    from genesis.memory.turn_kind import KINDS

    if not proactive_enabled():
        # Engine turned off in config — a CLEAN empty answer (status "disabled"),
        # not an error: the hook injects nothing this turn and does NOT flag
        # degraded (the server is healthy; recall was deliberately silenced).
        return jsonify(
            {
                "status": "disabled",
                "lines": [],
                "results": [],
                "procedure": None,
                "shadow": {},
                "budget": {},
                "embedding": None,
                "timings_ms": {},
                "engine": {},
            }
        )

    from genesis.memory.external_recall import VERSION

    external = "external_screening" in data
    if external:
        version = data["external_screening"]
        if (type(version) is not int or version != VERSION
                or data.get("profile") != "cc_hook" or data.get("session_id") != ""):
            return jsonify({"error": "unsupported external recall contract"}), 400
        budget_options = {"external_screening": True}
    else:
        budget_options = {}

    def _as_str_list(value: object) -> list[str]:
        return [str(v) for v in value if v] if isinstance(value, list) else []

    def _turn_kind() -> str:
        # For the recall trace. No key: a hook older than the field, or a dev
        # script. A value outside the set is a bug in whoever sent it.
        if "trigger" not in data:
            return "absent"
        value = data["trigger"]
        return value if isinstance(value, str) and value in KINDS else "unknown"

    budget = (
        {"budget_s": ROUTE_BUDGET_S, "started_at": route_submitted_at()}
        if partial_results_enabled()
        else {}
    )
    try:
        result = await proactive_context(
            prompt=prompt,
            session_id=str(data.get("session_id") or ""),
            profile=str(data.get("profile") or "cc_hook"),
            file_keywords=_as_str_list(data.get("file_keywords")),
            suppress_ids=_as_str_list(data.get("suppress_ids")),
            trigger=_turn_kind(),
            **budget_options,
            **budget,
        )
    except RuntimeError:
        # Memory subsystem not initialized yet (partial boot) — 503 so the hook
        # falls back, same class as the not-bootstrapped guard above.
        logger.debug("proactive recall: memory not initialized", exc_info=True)
        return jsonify({"error": "Memory not initialized"}), 503
    except Exception:
        logger.exception("proactive recall failed")
        return jsonify({"error": "recall failed"}), 500

    if external:
        # Do not return ambient embeddings, rankings or other session metadata.
        return jsonify({key: result[key] for key in ("status", "lines", "external_screening", "cut_lines")})
    return jsonify(result)
