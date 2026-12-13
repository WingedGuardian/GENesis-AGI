"""Calibration status MCP tool — the WS-2 unified calibration table, per cell.

Read surface over ``calibration_cells`` + ``calibration_cell_history``
(the mechanically-graded ledger record — distinct from ``ego_calibration_status``,
which reads the ego's snapshot ECE). Cold-start honesty is enforced at the
rendering layer: ``thin``/``unknown`` cells NEVER show a bare percentage — they
carry the escalation phrasing instead (design §3.4/§4.3; consumers must treat
unknown calibration as "escalate to the user", not as a number).

WS-2 P3 secondary falsifier: stated confidence share from ``ledger_predictions``.
If fewer than 20% of rows in the four-week window carry ``provenance = 'stated'``
AND the ledger itself holds at least four weeks of data, a standing observation
is raised — advisory only, no behaviour change.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from genesis.db.crud import observations as obs_crud
from genesis.db.timeutil import canonical_iso
from genesis.mcp.health import mcp

logger = logging.getLogger(__name__)

# Confidence-vs-reality gap on ok cells that flags a domain as miscalibrated.
_GAP_FLOOR = 0.15
_TOP_N = 5

# WS-2 P3 secondary falsifier: stated-confidence share floor and its window.
_STATED_SHARE_FLOOR = 0.2
_STATED_WINDOW_DAYS = 28


def _readable(cell: dict) -> str:
    """One human line per cell — escalation phrasing for thin/unknown."""
    key = f"{cell['domain']}/{cell['metric']} [{cell['provenance']}, {_window_label(cell['window_days'])}]"
    if cell["status"] == "ok":
        if cell["mean_confidence"] is not None:
            return (
                f"{key}: says ~{cell['mean_confidence']:.0%} → right "
                f"{cell['shrunk_estimate']:.0%} (n={cell['n']}, brier={cell['brier']:.3f})"
            )
        # tool-lane cells: observed base rate, nothing predicted
        return f"{key}: base rate {cell['base_rate']:.0%} (n={cell['n']}, observed only)"
    if cell["status"] == "thin":
        return (
            f"{key}: thin sample (n={cell['n']}) — calibration not yet "
            "trustworthy; treat as unverified and lean on user judgment"
        )
    return (
        f"{key}: calibration unknown (n={cell['n']}) — escalate to user; "
        "do not discount or trust confidence in this domain yet"
    )


def _window_label(days: int) -> str:
    return "all-time" if days == 0 else f"{days}d"


async def _impl_calibration_status(domain: str = "", include_history: bool = False) -> dict:
    import genesis.mcp.health_mcp as health_mcp_mod

    _service = health_mcp_mod._service
    if _service is None or _service._db is None:
        return {"status": "unavailable", "message": "DB not initialized"}

    db = _service._db
    from genesis.db.crud import calibration_cells as cc_crud
    from genesis.db.crud import ledger_predictions as lp_crud

    now = datetime.now(UTC)

    # ── WS-2 P3 secondary falsifier: stated confidence share ──────────────
    # Computed BEFORE the cell check: the ledger summary is global (it does
    # not depend on the domain or on resolved cells), so a domain with no
    # cells must still report it and still raise the standing observation.
    window = await lp_crud.stated_share_window(
        db, window_days=_STATED_WINDOW_DAYS, now=now
    )
    total_pred = window["total"]
    stated_pred = window["stated"]
    stated_share = stated_pred / total_pred if total_pred else None
    stated_fields = {
        "stated_share": stated_share,
        "stated_numerator": stated_pred,
        "stated_denominator": total_pred,
        "stated_window_days": _STATED_WINDOW_DAYS,
        "stated_window_mature": window["mature"],
        "stated_cohort_fingerprint": window["cohort_fingerprint"],
    }
    if (
        stated_share is not None
        and stated_share < _STATED_SHARE_FLOOR
        and window["mature"]
    ):
        await _raise_stated_share_observation(
            db, now, total_pred, stated_pred, stated_share, window["cohort_fingerprint"]
        )

    cells = await cc_crud.list_cells(db, domain=domain or None)
    if not cells:
        return {
            "status": "no_data",
            "message": (
                "No calibration cells yet"
                + (f" for domain={domain!r}" if domain else "")
                + ". Cells are recomputed at the end of each scheduled grading "
                "pass (twice daily) from resolved ledger_predictions rows and "
                "tool_call_outcomes — expected until predictions cross their "
                "deadlines and get graded."
            ),
            **stated_fields,
        }

    # Miscalibration ranking: ok cells only (thin/unknown are never ranked —
    # ranking them would be exactly the bare-percentage trust the design bans).
    ranked = [
        c
        for c in cells
        if c["status"] == "ok"
        and c["provenance"] == "stated"
        and c["mean_confidence"] is not None
        and c["shrunk_estimate"] is not None
    ]
    gaps = sorted(ranked, key=lambda c: c["mean_confidence"] - c["shrunk_estimate"], reverse=True)
    overconfident = [
        {
            "domain": c["domain"],
            "metric": c["metric"],
            "window_days": c["window_days"],
            "gap": round(c["mean_confidence"] - c["shrunk_estimate"], 4),
            "n": c["n"],
        }
        for c in gaps
        if c["mean_confidence"] - c["shrunk_estimate"] >= _GAP_FLOOR
    ][:_TOP_N]
    underconfident = [
        {
            "domain": c["domain"],
            "metric": c["metric"],
            "window_days": c["window_days"],
            "gap": round(c["mean_confidence"] - c["shrunk_estimate"], 4),
            "n": c["n"],
        }
        for c in reversed(gaps)
        if c["shrunk_estimate"] - c["mean_confidence"] >= _GAP_FLOOR
    ][:_TOP_N]

    status_counts = {"ok": 0, "thin": 0, "unknown": 0}
    for c in cells:
        status_counts[c["status"]] += 1

    # Carry the raw numbers into the result surface
    result: dict = {
        "status": "ok",
        "cell_count": len(cells),
        "status_counts": status_counts,
        **stated_fields,
        "computed_at": cells[0]["computed_at"],
        "cells": cells,
        "cells_readable": [_readable(c) for c in cells],
        "overconfident_domains": overconfident,
        "underconfident_domains": underconfident,
        "earnback": await _earnback_evidence(db),
        "note": (
            "Cells are read-only; thin/unknown cells carry escalation phrasing "
            "by design — never treat them as a usable percentage. Rankings use "
            "the stated lane's shrunk estimates on ok cells only. One disclosed "
            "write: when the ledger is mature and the stated share is below "
            "20%, this read upserts the stated-share standing advisory "
            "observation (idempotent per cohort)."
        ),
    }
    if include_history:
        if not domain:
            result["history"] = []
            result["history_note"] = "include_history requires a domain filter"
        else:
            result["history"] = await cc_crud.list_history(db, domain=domain)
    return result


async def _raise_stated_share_observation(
    db, now: datetime, total: int, stated: int, share: float, cohort_fingerprint: str
) -> None:
    """Raise the stated-share falsifier as an idempotent standing observation.

    The id is derived from the counts AND the window cohort fingerprint, so a
    later status read of the SAME evidence must UPDATE that row, not INSERT
    it again: ``observations.id`` is a primary key and ``obs_crud.create`` is
    a plain INSERT, so the second read would raise ``IntegrityError`` and
    lose the whole report. ``upsert`` is the idempotent form, and it never
    clears ``resolved``, so an advisory the owner acknowledged is not
    re-raised for the same evidence.

    The cohort half of the id matters: counts alone collide across disjoint
    windows. After an advisory for ``(1, 0)`` is acknowledged, the share
    recovers, and a later disjoint 28-day window again holds one unstated
    prediction, a counts-only id would silently reuse the resolved row and
    no unresolved advisory would ever surface. A different cohort is new
    evidence and must raise afresh; the identical cohort re-read days later
    keeps the same fingerprint and stays idempotent.

    ``origin_class="first_party"`` is stated explicitly: the derivation
    prefers the calling session's env origin over the source allowlist, so a
    read from an external-origin session would otherwise downgrade (and, via
    upsert, overwrite) this fixed ledger-derived advisory's origin and drop
    it from the trusted-only reflection feed. ``refresh_created_at=True``
    re-stamps an unresolved advisory on each re-read while the breach holds,
    so age-guarded ego readers (48h at deep depth) keep surfacing a standing
    falsifier nobody has acknowledged; a resolved row keeps its stamp.

    Advisory only: a failed write is logged and must never break the read.
    """
    cohort_suffix = cohort_fingerprint[:16]
    try:
        await obs_crud.upsert(
            db,
            id=f"stated_share_low_{total}_{stated}_{cohort_suffix}",
            source="calibration_status",
            type="standing_falsifier",
            content=(
                f"Stated confidence share under {_STATED_SHARE_FLOOR:.0%} in "
                f"{_STATED_WINDOW_DAYS}-day window: {stated} of {total} "
                f"ledger_predictions rows provenance='stated' ({share:.1%}, "
                f"cohort {cohort_suffix}) — "
                f"cognition-originated confidence premise may have failed. "
                f"Advisory only; no behaviour change."
            ),
            priority="medium",
            created_at=canonical_iso(now.isoformat()),
            category="calibration_status",
            origin_class="first_party",
            refresh_created_at=True,
        )
    except Exception:  # noqa: BLE001 — advisory write, never breaks the status read
        logger.debug("stated-share observation write failed", exc_info=True)


# Default evidence window — mirrors AutonomyManager._earnback_window_days
# (autonomy config `earnback.window_days`, default 45). This surface is
# read-only observability; the AUTHORITATIVE earn-back proposal path is the
# ego cadence, which reads the live config.
_EARNBACK_WINDOW_DAYS = 45


async def _earnback_evidence(db) -> dict:
    """E1 earn-back evidence stream (WS-2 P4, design §5.2 — surfaced here
    instead of a ``v_earnback_evidence`` SQL view; declared deviation).

    For every DEMOTED autonomy category (current_level < earned_level):
    windowed success/correction counts from the append-only ``autonomy_events``
    ledger, the windowed Bayesian posterior, and ``evidence_supports_earned``
    (whether recent evidence alone re-reaches the earned level — the same
    predicate ``detect_earnback_candidates`` gates on). Empty list = nothing
    demoted. Never raises — degrades to an ``unavailable`` marker.
    """
    try:
        from genesis.db.crud import autonomy as autonomy_crud

        demoted = []
        for row in await autonomy_crud.list_all(db):
            if row["current_level"] >= row["earned_level"]:
                continue
            successes, corrections = await autonomy_crud.windowed_counts(
                db, row["category"], window_days=_EARNBACK_WINDOW_DAYS
            )
            demoted.append(
                {
                    "category": row["category"],
                    "current_level": row["current_level"],
                    "earned_level": row["earned_level"],
                    "window_days": _EARNBACK_WINDOW_DAYS,
                    # This surface uses the DEFAULT window; the authoritative
                    # gate (ego cadence → detect_earnback_candidates) reads
                    # the live autonomy config and may differ if the operator
                    # changed earnback.window_days.
                    "window_source": "default",
                    "window_successes": successes,
                    "window_corrections": corrections,
                    "posterior": round(autonomy_crud.bayesian_posterior(successes, corrections), 4),
                    "evidence_supports_earned": (
                        autonomy_crud.bayesian_level(successes, corrections) >= row["earned_level"]
                    ),
                    "last_regression_at": row["last_regression_at"],
                }
            )
        return {"demoted_categories": demoted}
    except Exception:  # noqa: BLE001 — observability add-on, never breaks the tool
        logger.debug("earnback evidence read failed", exc_info=True)
        return {"demoted_categories": [], "unavailable": True}


@mcp.tool()
async def calibration_status(domain: str = "", include_history: bool = False) -> dict:
    """Genesis's mechanically-graded calibration record, per cell.

    Reads the WS-2 unified calibration table: one cell per (domain,
    action_class, metric, lane, window) with n, base rate, Brier + Murphy
    decomposition, ECE, and a shrunk estimate. ``domain`` filters exactly or
    by dotted prefix (e.g. ``outreach``); ``include_history`` adds trend
    snapshots (requires a domain). Cells labelled thin/unknown render
    escalation phrasing instead of percentages — that is the cold-start
    honesty contract, not missing data. The ``earnback`` key surfaces the
    E1 evidence stream: windowed graded evidence for every demoted autonomy
    category. Distinct from ``ego_calibration_status``
    (the ego's snapshot ECE surface).
    """
    return await _impl_calibration_status(domain, include_history)
