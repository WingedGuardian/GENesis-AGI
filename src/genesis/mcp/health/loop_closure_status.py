"""loop_closure_status MCP tool — the self-learning loop health surface.

The umbrella "is the loop actually closed?" view. Two things in one read-only
surface:

1. A per-artifact **funnel** — captured → surfaced → actuated → measured → leak
   — over the existing tables (procedures, skills, observations, reflections,
   follow-ups, ego proposals). It names each OPEN seam honestly: what's captured
   but never acted on or measured. This is the assurance the operator asked for.
   (Skills are file-based and NOT outcome-graded by design, so their funnel
   reports the honest instrumentation gap rather than a graded outcome.)
2. The **Outcome Bus** section (tiers, per-domain T1 success, ego calibration) —
   subsumes the former ``self_improvement_status`` tool, so there is ONE
   self-learning-health surface instead of two overlapping ones.

Read-only. Reuses existing CRUD; no new schema; does NOT change behaviour.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

# Canonical staleness cutoff lives beside the funnel queries it governs.
from genesis.db.crud.loop_closure import STALE_DAYS as _STALE_DAYS
from genesis.mcp.health import mcp

logger = logging.getLogger(__name__)

# Window and lookback for the tool-call miss block.
_MISS_WINDOW_DAYS = 30


async def _impl_loop_closure_status() -> dict:
    import genesis.mcp.health_mcp as health_mcp_mod

    _service = health_mcp_mod._service
    if _service is None or _service._db is None:
        return {"status": "unavailable", "message": "DB not initialized"}

    db = _service._db
    from genesis.db.crud import loop_closure as lc
    from genesis.mcp.health.self_improvement_status import (
        _impl_self_improvement_status,
    )

    stale_before = (datetime.now(UTC) - timedelta(days=_STALE_DAYS)).isoformat()

    funnel = [
        await lc.procedure_funnel(db),
        await lc.skill_funnel(db),
        await lc.observation_funnel(db, stale_before=stale_before),
        await lc.reflection_funnel(db),
        await lc.followup_funnel(db, stale_before=stale_before),
        await lc.proposal_funnel(db, stale_before=stale_before),
    ]

    # Honest leak report: name every open seam + non-zero leak.
    open_seams: list[str] = []
    for f in funnel:
        if f.get("loop") == "OPEN" and f["captured"] > 0:
            open_seams.append(
                f"{f['artifact']}: {f['captured']} captured, nothing flowing "
                "through (acted on / measured) — loop OPEN"
            )
        for key, val in f.items():
            if key.startswith("leak_") and isinstance(val, int) and val > 0:
                label = key.removeprefix("leak_").replace("_", " ")
                open_seams.append(f"{f['artifact']}: {val} {label}")

    # Tool-call misses (#4750): do the same failures keep coming back?
    now = datetime.now(UTC)
    try:
        misses = await lc.miss_funnel(
            db,
            since=(now - timedelta(days=_MISS_WINDOW_DAYS)).isoformat(),
            until=now.isoformat(),
            lookback_days=_MISS_WINDOW_DAYS,
        )
    except Exception as exc:  # noqa: BLE001 - one block must not fail the whole tool
        logger.warning("miss_funnel failed; misses block unavailable", exc_info=True)
        misses = {"status": "unavailable", "error": f"{type(exc).__name__}: {exc}"}
    seams = misses.get("seams", [])
    for seam in seams[: lc.TOP_REASONS]:
        open_seams.append(
            f"tool_call: '{seam['reason']}' recurred in {seam['sessions']} sessions "
            f"within {_MISS_WINDOW_DAYS}d"
        )
    if len(seams) > lc.TOP_REASONS:
        open_seams.append(
            f"tool_call: +{len(seams) - lc.TOP_REASONS} more recurring reasons "
            "(see misses.seams)"
        )

    # Subsumed: the Outcome Bus / calibration section (the "measured" layer for
    # outcome-bearing decisions). Reused, not duplicated.
    outcome_bus = await _impl_self_improvement_status()

    return {
        "status": "ok",
        "funnel": funnel,
        "misses": misses,
        "open_seams": open_seams,
        "outcome_bus": outcome_bus,
        "note": (
            "Self-learning loop health. funnel = captured→surfaced→actuated→"
            "measured per artifact; open_seams names what is leaking (captured "
            "but never acted on / measured). Read-only — does NOT change "
            f"behaviour. 'stale' = >{_STALE_DAYS}d un-actuated. Subsumes the "
            "former self_improvement_status (now the outcome_bus section). "
            f"misses = failed tool calls over {_MISS_WINDOW_DAYS}d and the share "
            "that repeat a reason another session hit earlier, or the same one at "
            "least a day before the window; see its "
            "reason_definition and limits."
        ),
    }


@mcp.tool()
async def loop_closure_status() -> dict:
    """Is Genesis's self-learning loop actually closed, or is learning falling
    through the cracks?

    Per-artifact funnel — captured → surfaced → actuated → measured → leak —
    across procedures, skills, observations, reflections, follow-ups and ego
    proposals, plus Outcome Bus health (signal tiers, per-domain success, ego
    calibration ECE trend), plus ``misses``: failed tool calls over 30 days and
    the share that repeat a failure reason another session hit earlier, or the
    same one at least a day before the window. ``open_seams`` names exactly
    what is captured but never acted on or measured. Read-only; does NOT
    change behaviour.
    """
    return await _impl_loop_closure_status()
