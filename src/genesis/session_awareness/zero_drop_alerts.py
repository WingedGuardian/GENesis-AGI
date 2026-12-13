"""zero-drop alert renderers — _bounded, _render_identity, _maintain_alert,
_manifest_blind_alert.

Co-locating these makes visible the divergence that previously required a
reviewer to catch: which fields the dedup hash covered, and whether untrusted
text was neutralised before it reached a model.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from pathlib import Path

from genesis.session_awareness.zero_drop import neutralise as _neutralise
from genesis.session_awareness.zero_drop_config import alert_priority, knob_int

logger = logging.getLogger(__name__)

# Display bound for one rendered identity. MEASURED on this install 2026-09-05:
# 211 local branches, longest name 45 chars (p95 36); longest worktree path 114,
# so the longest possible `@detached:<path>` identity is ~124. 160 clears every
# real value with headroom, and the value is NOT lost — the whole identity stays
# in `zero_drop_findings.branch` and comes back intact from `zero_drop_status`,
# which is also where you read the name to pass to `zero_drop_ack`. A bounded
# preview backed by an intact record is a selection; the key itself is never cut.
_RENDER_LIMIT = 160


def _now() -> str:
    from datetime import UTC, datetime

    return datetime.now(UTC).isoformat()


def _bounded(text: str, limit: int) -> str:
    """Bound a DISPLAY string, announcing the omission rather than cutting mute."""
    if len(text) <= limit:
        return text
    return f"{text[:limit]}<+{len(text) - limit} chars omitted>"


def _render_identity(value: str | None) -> str:
    """One untrusted identity, safe to splice into the alert's prose."""
    return _bounded(_neutralise(value) or "", _RENDER_LIMIT)


async def _keep_surfacing(
    db,
    *,
    source: str,
    created: str | None,
    content_hash: str,
    content: str,
    priority: str,
) -> None:
    """Keep the alert's morning-report history across sweeps.

    Each alert is replaced by a NEW row whenever its text changes, and the
    report surfaces a row once. Without the carry, the replacement starts at
    count 0 with no ``surfaced_at``: it is shown as new again, and a fault that
    lasts weeks never reaches Standing Items. Called after the create and
    before the supersede, while the predecessor is still open. A critical row
    carries the count only, so a changed critical state still reaches the
    pager (``get_unsurfaced``).

    A dedup-skipped create (``created`` is None) re-confirmed the open row, so
    its TTL restarts and its text is rewritten to ``content`` (the blind
    alert's hash ignores digits, so its counts would otherwise stay as first
    written): a row that stays open while the fault persists is what
    lets the carry trust only OPEN predecessors. Both are logged on failure and
    never stop the supersede.
    """
    from genesis.db.crud import observations

    try:
        if created:
            await observations.carry_surfacing(
                db,
                source=source,
                type="infrastructure_alert",
                to_id=created,
                carry_surfaced_at=priority != "critical",
            )
        else:
            await observations.refresh_open_expiry(
                db, source=source, type="infrastructure_alert", content_hash=content_hash, content=content
            )
    except Exception:
        logger.warning("zero_drop alert surfacing carry-over failed (%s)", source, exc_info=True)


async def _maintain_alert(
    db,
    *,
    cfg: dict,
    findings: list[dict],
    total: int,
    coverage: str,
) -> str:
    """Keep exactly ONE observation describing the current board (or none).

    Clone of the follow-up watchdog's alert shape: an offender-set content hash
    so a CHANGED set supersedes rather than dedupes against the old text, and
    an auto-resolve when the board comes clean. ``max_listed`` caps the NAMES
    rendered inline, never the count — the total is always stated beside them,
    so the cap is a display selection with a denominator, not a silent trim.

    ``coverage`` names which classes this run actually swept. The count comes
    from the whole store, so a run that froze a class is reporting numbers it
    did not measure this time; saying so is the difference between a count and
    a claim.

    Order matters: CREATE first, then supersede everything except the new hash.
    The reverse (supersede, then create) leaves a window in which every prior
    alert is resolved and the replacement does not exist yet — and if the
    create then fails, that window is where the board stays until the next
    sweep an hour later: findings in the store, nothing on any surface.
    """
    from genesis.db.crud import observations

    now_iso = _now()
    if not findings:
        try:
            await observations.resolve_by_source_and_type(
                db,
                source="zero_drop_detector",
                type="infrastructure_alert",
                resolved_at=now_iso,
                resolution_notes="zero-drop board is clean",
            )
        except Exception:
            logger.warning("zero_drop alert resolve failed", exc_info=True)
            return "resolve_failed"
        return "resolved"

    offender_key = ",".join(sorted(f"{f['class']}:{f['branch']}" for f in findings))
    try:
        max_listed = knob_int(cfg, "max_listed")
        listed = findings[:max_listed]
        rows = " | ".join(
            f"{_render_identity(f['branch'])} · {f['class']}"
            + (f" · +{f['ahead_count']}" if f.get("ahead_count") else "")
            for f in listed
        )
        more = len(findings) - len(listed)
        escalated = sum(1 for f in findings if f.get("escalated"))
        content = (
            f"{total} stranded-work finding(s) open [{coverage}] ({escalated} escalated "
            f"past the recurrence threshold): work that exists but is in no pipeline. "
            f"Disposition each one — land it, or acknowledge it with a reason via "
            f"zero_drop_ack (the ack expires the moment the branch moves). A PR comment "
            f"or a plan-file bullet is not a disposition. Pass the EXACT branch value "
            f"from zero_drop_status: the names below are display-bounded and had the "
            f"row grammar defused, so they are not always the key. [{rows}"
            + (f" | (+{more} more of {total})]" if more else "]")
        )
        content_hash = hashlib.sha256(
            f"zero_drop:{alert_priority(cfg)}\n{content}\n{offender_key}".encode()
        ).hexdigest()
        created = await observations.create(
            db,
            id=str(uuid.uuid4()),
            source="zero_drop_detector",
            type="infrastructure_alert",
            content=content,
            priority=alert_priority(cfg),
            created_at=now_iso,
            content_hash=content_hash,
            skip_if_duplicate=True,
        )
        await _keep_surfacing(
            db,
            source="zero_drop_detector",
            created=created,
            content_hash=content_hash,
            content=content,
            priority=alert_priority(cfg),
        )
        await observations.supersede_except_hash(
            db,
            source="zero_drop_detector",
            type="infrastructure_alert",
            keep_content_hash=content_hash,
            resolved_at=now_iso,
            resolution_notes="superseded by a new zero-drop board state",
        )
    except Exception:
        logger.warning("zero_drop alert write failed", exc_info=True)
        return "alert_failed"
    return "created" if created else "unchanged"


async def _maintain_blind_alert(
    db,
    *,
    degraded: dict,
    frozen: list[str] | None,
    db_path: Path | str | None = None,
    lock_evidence: dict | None = None,
) -> str:
    """Announce a BLIND detector — separately from what it found.

    This is the failure the rest of the design guards against arriving through
    the other door. A dead detector is caught by the heartbeat. A LIVE detector
    with a permanently failing leg is not: it keeps pulsing, keeps writing a
    run record, and keeps the board exactly as it was — so an expired ``gh``
    token freezes the branch classes forever while every health surface reads
    green and the last alert says whatever it said last week. That is the
    stale, confident, wrong zero this subsystem exists to prevent, reached
    without anything ever reporting an error.

    Emitted in ``observe`` mode as well as ``alert``: the mode lever governs
    egress about FINDINGS, and a broken instrument is not a finding. Hashed on
    the set of blind legs, so recovery resolves it and a change of legs
    supersedes rather than dedupes.
    """
    from genesis.db.crud import observations

    now_iso = _now()
    if not degraded:

        async def _resolve():
            await observations.resolve_by_source_and_type(
                db,
                source="zero_drop_detector_blind",
                type="infrastructure_alert",
                resolved_at=now_iso,
                resolution_notes="all zero-drop legs are reading again",
            )

        try:
            from genesis.session_awareness.zero_drop_worker import (
                _retry_on_lock,
            )

            _r, n, ms, lock_exc = await _retry_on_lock(db, _resolve, label="blind-alert resolve")
        except Exception:
            logger.warning("zero_drop blind-alert resolve failed", exc_info=True)
            return "resolve_failed"
        if lock_exc is not None:
            from genesis.session_awareness.zero_drop_worker import _record_lock_giveup

            await _record_lock_giveup(
                db_path,
                label="blind-alert resolve",
                exc=lock_exc,
                attempts=n,
                elapsed_ms=ms,
                sink=lock_evidence,
            )
            return "resolve_failed"
        return "resolved"

    legs = ",".join(sorted(degraded))
    causes = _bounded(_neutralise(json.dumps(degraded, default=str)), 400)
    if frozen:
        effect = (
            f"Classes FROZEN: {','.join(sorted(frozen))} — nothing new is detected there "
            f"and nothing already found is resolved, so those counts are not a "
            f"measurement until this clears."
        )
    else:
        effect = (
            "No class was frozen: the affected items are HELD individually and every "
            "other item reconciled normally, so the counts are current but incomplete."
        )
    content = f"The zero-drop detector is BLIND on: {legs}. {effect} Cause: {causes}"
    _identity = re.sub(r"\d+", "#", f"{content}\n{json.dumps(degraded, default=str, sort_keys=True)}")
    content_hash = hashlib.sha256(f"zero_drop_blind:{_identity}".encode()).hexdigest()
    first_created: dict[str, str | None] = {"id": None}

    async def _write():
        created = await observations.create(
            db,
            id=str(uuid.uuid4()),
            source="zero_drop_detector_blind",
            type="infrastructure_alert",
            content=content,
            priority="high",
            created_at=now_iso,
            content_hash=content_hash,
            skip_if_duplicate=True,
        )
        first_created["id"] = first_created["id"] or created
        await _keep_surfacing(
            db,
            source="zero_drop_detector_blind",
            created=first_created["id"],
            content_hash=content_hash,
            content=content,
            priority="high",
        )
        await observations.supersede_except_hash(
            db,
            source="zero_drop_detector_blind",
            type="infrastructure_alert",
            keep_content_hash=content_hash,
            resolved_at=now_iso,
            resolution_notes="superseded by a new zero-drop blindness state",
        )

    try:
        from genesis.session_awareness.zero_drop_worker import (
            _retry_on_lock,
        )

        _r, n, ms, lock_exc = await _retry_on_lock(db, _write, label="blind-alert write")
    except Exception:
        logger.warning("zero_drop blind-alert write failed", exc_info=True)
        return "alert_failed"
    if lock_exc is not None:
        from genesis.session_awareness.zero_drop_worker import _record_lock_giveup

        await _record_lock_giveup(
            db_path,
            label="blind-alert write",
            exc=lock_exc,
            attempts=n,
            elapsed_ms=ms,
            sink=lock_evidence,
        )
        return "alert_failed"
    return "created" if first_created["id"] else "unchanged"
