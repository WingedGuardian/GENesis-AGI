"""zero_drop_status / zero_drop_ack — the read and disposition surfaces.

The detector answers "what work has fallen through the cracks?" by
enumeration. These are the two things that makes it worth having: a way to
READ the enumeration, and a way to DISPOSITION a row that is meant to sit
there.

The disposition half is not optional. The design deliberately has no
branch-name denylist — a backup or scratch branch is acknowledged with a
written reason instead, so the judgement is a record somebody can read rather
than a rule nobody can see. Without an ack surface that decision has no
expression, and a handful of permanent, undispositionable findings escalate
and stay in every alert forever, which is precisely how a signal dies.

The read half carries three things no count can be trusted without: the
detector's own last-run age (a stale zero is not a measured zero), which
classes the last run actually SWEPT (a frozen class reports leftovers), and
whether any leg is currently blind.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from genesis.mcp.health import mcp

logger = logging.getLogger(__name__)

# Beyond this, a "0 open findings" answer is not evidence of a clean board —
# it is evidence of an old board. Derived from the sweep cadence, not guessed:
# session boundaries sweep hourly and disk-hygiene provides a DAILY floor, so
# anything past a day plus a margin means even the floor did not run.
STALE_AFTER_S = 26 * 3600


def _freshness(last_run: dict, *, now: datetime) -> dict:
    from genesis.session_awareness.zero_drop import FUTURE_SKEW_TOLERANCE

    computed_at = last_run.get("computed_at")
    if not computed_at:
        return {
            "computed_at": None,
            "age_seconds": None,
            "stale": True,
            "verdict": "NEVER RUN — a zero here is unverified, not clean",
        }
    try:
        # read_last_run() parses UNVALIDATED json, so computed_at may be any
        # type (TypeError) or a naive timestamp (also TypeError, on the
        # subtraction against an aware `now`). Both mean the same thing here —
        # we cannot date the board — and both must report that rather than
        # raise out of a read-only status tool.
        parsed = datetime.fromisoformat(computed_at)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        age = (now - parsed).total_seconds()
    except (ValueError, TypeError):
        return {
            "computed_at": computed_at,
            "age_seconds": None,
            "stale": True,
            "verdict": "last-run timestamp unreadable — treat counts as unverified",
        }
    if age < -FUTURE_SKEW_TOLERANCE.total_seconds():
        # The other half of the same defect, and the half that made it silent:
        # a future-dated record reads as a NEGATIVE age, which is never greater
        # than STALE_AFTER_S — so the board announced itself FRESH while the
        # worker was wedged on that very record.
        return {
            "computed_at": computed_at,
            "age_seconds": int(age),
            "stale": True,
            "verdict": "last-run timestamp is in the FUTURE — treat counts as unverified",
        }
    stale = age > STALE_AFTER_S
    return {
        "computed_at": computed_at,
        "age_seconds": int(age),
        "stale": stale,
        "verdict": (
            f"UNVERIFIED — last swept {int(age // 3600)}h ago; counts are leftovers"
            if stale
            else "fresh"
        ),
    }


def _degraded_persistence(last_run: dict, *, now: datetime) -> dict:
    """Per-key degradation age: ``{key: {since, consecutive_runs, age_seconds}}``.

    The run record's ``degraded_since`` (#4017), validated on the way out: the
    record is unvalidated JSON beyond its container, so an entry that is not a
    dict with a string ``since`` and an int (not bool) run count is dropped
    rather than rendered — a read-only status tool reports what it can date
    and omits what it cannot, never raises on a hand-edited file. ``age_seconds``
    is computed against *now* (naive read as UTC, as everywhere here) and is
    None when ``since`` does not parse; a future ``since`` yields a negative
    age, which is left visible rather than clamped, for the same reason
    ``_freshness`` surfaces its future-dated verdict instead of hiding it.
    """
    raw = last_run.get("degraded_since")
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict] = {}
    for key, entry in raw.items():
        if not isinstance(key, str) or not isinstance(entry, dict):
            continue
        since = entry.get("since")
        runs = entry.get("consecutive_runs")
        if not isinstance(since, str) or not since:
            continue
        if not isinstance(runs, int) or isinstance(runs, bool):
            continue
        try:
            parsed = datetime.fromisoformat(since)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            age_seconds = int((now - parsed).total_seconds())
        except (ValueError, TypeError):
            age_seconds = None
        out[key] = {
            "since": since,
            "consecutive_runs": runs,
            "age_seconds": age_seconds,
        }
    return out


async def _impl_zero_drop_status(db, *, now: datetime, limit: int | None = None) -> dict:
    """Assemble the board. Untrusted repository text reaches a model here.

    Two kinds of field, treated differently on purpose:

    - ``branch`` is the ACK KEY. Callers pass it straight back to
      ``zero_drop_ack``, so it must round-trip byte for byte — neutralising it
      would merge two identities onto one key, which is a correctness bug worse
      than the problem it addresses. It is therefore emitted VERBATIM, and
      paired with ``branch_display``, which is not.

      The structural argument this docstring used to make for emitting it bare
      was FALSE, and false in the one direction that mattered. It said git
      refuses a ref name containing a control character, a space or any of
      ``~^:?*[`` — true — and concluded that a branch name therefore cannot
      carry anything deceptive. It can. ``check-ref-format`` says nothing about
      the Cf (format) category, and MEASURED 2026-09-13 on git 2.43 it ACCEPTS
      a branch whose name contains U+202E (right-to-left override), U+200B
      (zero-width space) or U+2066 (bidi isolate). Those render as nothing, or
      reorder the text around them, so a crafted local ref could make the
      branch a reader SEES differ from the key they are acknowledging — while
      this module's own ``_safe_identity`` classifies exactly those characters
      as unsafe (Codex P2, PR #1794).

      Hence three fields rather than one: the verbatim key, a neutralised
      ``branch_display`` safe to render, and ``identity_unrenderable`` so a
      reader is TOLD when the two differ instead of having to notice. Not
      quarantined the way a hostile worktree identity is — a quarantine there
      refuses to create a key, whereas here the finding already exists and
      dropping it would hide real stranded work to avoid an awkward name.
    - ``worktree_path`` and the ``degraded`` blob are DISPLAY, not keys.
      Nothing passes them back, and a filesystem path (unlike a ref name) may
      contain anything at all, so both are neutralised here.
    """
    from genesis.db.crud import zero_drop as zd
    from genesis.session_awareness.zero_drop import neutralise as _neutralise
    from genesis.session_awareness.zero_drop_worker import read_last_run

    counts = await zd.counts_by_status(db)
    findings = await zd.list_findings(db, statuses=("open", "acked"), limit=limit)
    last_run = read_last_run()
    degraded = last_run.get("degraded") or {}

    return {
        "status": "ok",
        # Every count with its denominator and its provenance: the counts are
        # of the STORE, and the coverage line says which classes the last sweep
        # actually looked at.
        "counts_by_status": counts,
        "open": counts.get("open", 0),
        "acked": counts.get("acked", 0),
        "listed": len(findings),
        "listed_of": counts.get("open", 0) + counts.get("acked", 0),
        "detector": {
            **_freshness(last_run, now=now),
            "coverage": last_run.get("coverage"),
            "frozen_classes": last_run.get("frozen_classes") or [],
            "degraded": {k: _neutralise(str(v)) for k, v in degraded.items()},
            # How long each degraded key has persisted (#4017): a chronic leg
            # (136 of 191 sweeps) and a one-off are the same key set until
            # this says otherwise. Validated and aged in `_degraded_persistence`.
            "degraded_since": _degraded_persistence(last_run, now=now),
            "blind": bool(degraded),
            # The record has carried this from the start and no surface showed
            # it, so a failed blindness-alert write was invisible to the one
            # tool a reader actually calls.
            "blind_alert": last_run.get("blind_alert"),
            "mode": last_run.get("mode"),
            "duration_s": last_run.get("duration_s"),
        },
        "stages": last_run.get("stages") or {},
        "findings": [
            {
                "class": r["class"],
                # VERBATIM: this is the value `zero_drop_ack` matches on.
                "branch": r["branch"],
                # SAFE TO RENDER, and never a key — `neutralise` deletes the
                # invisible/reordering characters and defuses the row grammar,
                # both of which merge identities if done to the key itself.
                "branch_display": _neutralise(r["branch"]),
                # Said out loud rather than left for a reader to spot. True
                # means the name carries characters that do not render as
                # themselves, so the display and the key are NOT interchangeable
                # and only `branch` will be accepted by the ack.
                "identity_unrenderable": _neutralise(r["branch"]) != r["branch"],
                "status": r["status"],
                "tip_sha": r["tip_sha"],
                "ahead_count": r["ahead_count"],
                "worktree_path": _neutralise(r["worktree_path"]),
                "consecutive_runs": r["consecutive_runs"],
                "escalated": bool(r["escalated_at"]),
                "first_seen_at": r["first_seen_at"],
                "last_seen_at": r["last_seen_at"],
                "ack_reason": r["ack_reason"],
                "details": r["details"],
            }
            for r in findings
        ],
    }


async def _impl_zero_drop_ack(db, *, class_: str, branch: str, reason: str, now: str) -> dict:
    from genesis.db.crud import zero_drop as zd

    if not (reason or "").strip():
        # An unexplained suppression is indistinguishable from a forgotten one.
        return {"status": "error", "message": "reason is required — an ack is a record"}
    if class_ not in zd.CLASSES:
        return {
            "status": "error",
            "message": f"unknown class {class_!r}; valid: {', '.join(zd.CLASSES)}",
        }
    row = await zd.ack(db, class_=class_, branch=branch, reason=reason.strip(), now=now)
    if row is None:
        return {
            "status": "not_found",
            "message": (
                f"no open/acked {class_} finding for {branch!r} — it may already be "
                "resolved, or the branch name may not match the finding's identity"
            ),
        }
    return {
        "status": "ok",
        "class": row["class"],
        "branch": row["branch"],
        "acked_tip_sha": row["acked_tip_sha"],
        "reason": row["ack_reason"],
        "note": (
            "This ack is keyed to the tip it was granted at — it expires by itself "
            "the moment new work lands on this branch."
        ),
    }


def _db_or_none():
    import genesis.mcp.health_mcp as health_mcp_mod

    _service = health_mcp_mod._service
    return _service._db if _service is not None else None


@mcp.tool()
async def zero_drop_status(limit: int | None = None) -> dict:
    """Stranded work: what exists but is in no pipeline, enumerated.

    Returns open + acknowledged findings (local branches with no PR, pushed
    branches with no PR, worktrees holding uncommitted work), each with how
    many consecutive sweeps it has survived and whether it has escalated.

    Read the ``detector`` block before trusting a zero. It carries the age of
    the last sweep (a stale board's zero is unverified, not clean), which
    classes that sweep actually covered, and whether any leg is currently
    blind — a detector with a failing leg keeps reporting its last numbers.

    ``limit`` pages the listing; ``listed_of`` is always the full total.
    """
    db = _db_or_none()
    if db is None:
        return {"status": "unavailable", "message": "DB not initialized"}
    return await _impl_zero_drop_status(db, now=datetime.now(UTC), limit=limit)


@mcp.tool()
async def zero_drop_ack(class_: str, branch: str, reason: str) -> dict:
    """Acknowledge a stranded-work finding — suppression with a reason.

    For work that is MEANT to sit there: a backup branch, a scratch experiment,
    a worktree deliberately parked. There is no denylist by design, so this is
    how such a decision gets recorded instead of hidden.

    The ack is keyed to the branch tip it was granted against and expires by
    itself the moment new work lands there — it says "I looked at this as it
    stood", never "mute this forever". ``reason`` is required.

    ``class_`` is one of ``unpushed_branch``, ``pushed_no_pr``,
    ``dirty_worktree``; ``branch`` is the finding's branch as
    ``zero_drop_status`` reports it.
    """
    db = _db_or_none()
    if db is None:
        return {"status": "unavailable", "message": "DB not initialized"}
    return await _impl_zero_drop_ack(
        db, class_=class_, branch=branch, reason=reason, now=datetime.now(UTC).isoformat()
    )
