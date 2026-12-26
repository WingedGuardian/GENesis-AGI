"""Alert writers for the zero-drop detector: the findings alert and the
blindness alert, with their rendering helpers and source constants.

Moved out of ``zero_drop_worker.py`` (#1972).
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path

from genesis.session_awareness.zero_drop import neutralise as _neutralise
from genesis.session_awareness.zero_drop_config import alert_priority, knob_int
from genesis.session_awareness.zero_drop_lock import _record_lock_giveup, _retry_on_lock

logger = logging.getLogger(__name__)


ALERT_SOURCE = "zero_drop_detector"
BLIND_SOURCE = "zero_drop_detector_blind"
ALERT_TYPE = "infrastructure_alert"


# Display bound for one rendered identity. MEASURED on this install 2026-09-05:
# 211 local branches, longest name 45 chars (p95 36); longest worktree path 114,
# so the longest possible `@detached:<path>` identity is ~124. 160 clears every
# real value with headroom, and the value is NOT lost — the whole identity stays
# in `zero_drop_findings.branch` and comes back intact from `zero_drop_status`,
# which is also where you read the name to pass to `zero_drop_ack`. A bounded
# preview backed by an intact record is a selection; the key itself is never cut.
_RENDER_LIMIT = 160


def _bounded(text: str, limit: int) -> str:
    """Bound a DISPLAY string, announcing the omission rather than cutting mute."""
    if len(text) <= limit:
        return text
    return f"{text[:limit]}<+{len(text) - limit} chars omitted>"


def _render_identity(value: str | None) -> str:
    """One untrusted identity, safe to splice into the alert's prose."""
    return _bounded(_neutralise(value) or "", _RENDER_LIMIT)


def _now() -> str:
    return datetime.now(UTC).isoformat()


#: Every source whose open alert row describes a condition that persists until
#: the detector reads it gone. The morning report keeps counting these toward
#: Standing Items while they stay open (``confirm_delivery``).
PERSISTENT_ALERT_SOURCES = (ALERT_SOURCE, BLIND_SOURCE)


async def _keep_surfacing(
    db, *, source: str, created: str | None, content_hash: str, content: str, priority: str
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
                type=ALERT_TYPE,
                to_id=created,
                carry_surfaced_at=priority != "critical",
            )
        else:
            await observations.refresh_open_expiry(
                db, source=source, type=ALERT_TYPE, content_hash=content_hash, content=content
            )
    except Exception:
        logger.warning("zero_drop surfacing carry-over failed (%s)", source, exc_info=True)


async def _maintain_alert(db, *, cfg: dict, findings: list[dict], total: int, coverage: str) -> str:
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
    import hashlib

    from genesis.db.crud import observations

    now_iso = _now()
    if not findings:
        try:
            await observations.resolve_by_source_and_type(
                db,
                source=ALERT_SOURCE,
                type=ALERT_TYPE,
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
        # Hash the TEXT, plus the full offender key. The hash existed to make a
        # changed board supersede the standing alert instead of deduping
        # against it, but it covered only the offender SET while the text also
        # carries the escalated count, each row's ahead count and the coverage
        # string — so escalation could advance, and the alert would still read
        # "0 escalated" until the 3-day TTL happened to re-mint it. Hashing the
        # rendered content closes that by construction: the two can no longer
        # drift, because there is nothing left to keep in sync. The offender
        # key is folded in as well because `max_listed` bounds what the text
        # names, and a change confined to the unlisted tail must still refresh.
        # PRIORITY is part of the identity, because it is part of what the row
        # publishes. Without it an operator who raises or lowers
        # `alert_priority` changes nothing: the text and hash are unchanged, so
        # `skip_if_duplicate` keeps the existing row at the old priority and the
        # supersede call deliberately preserves that same hash — the new setting
        # takes effect only when some finding text happens to change, or when
        # the 3-day TTL expires (Codex P2, PR #1794).
        content_hash = hashlib.sha256(
            f"zero_drop:{alert_priority(cfg)}\n{content}\n{offender_key}".encode()
        ).hexdigest()
        created = await observations.create(
            db,
            id=str(uuid.uuid4()),
            source=ALERT_SOURCE,
            type=ALERT_TYPE,
            content=content,
            priority=alert_priority(cfg),
            created_at=now_iso,
            content_hash=content_hash,
            skip_if_duplicate=True,
        )
        await _keep_surfacing(
            db,
            source=ALERT_SOURCE,
            created=created,
            content_hash=content_hash,
            content=content,
            priority=alert_priority(cfg),
        )
        await observations.supersede_except_hash(
            db,
            source=ALERT_SOURCE,
            type=ALERT_TYPE,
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
    frozen: list[str],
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
    import hashlib

    from genesis.db.crud import observations

    now_iso = _now()
    if not degraded:

        async def _resolve():
            await observations.resolve_by_source_and_type(
                db,
                source=BLIND_SOURCE,
                type=ALERT_TYPE,
                resolved_at=now_iso,
                resolution_notes="all zero-drop legs are reading again",
            )

        # NOT the class reconcile's failure: these are single-statement writes,
        # which DO wait out busy_timeout, so a lock lost here means a writer
        # held the slot past it (9 measured `alert_failed` runs; in 6 the
        # heartbeat also lost the lock seconds later). The retry is for that,
        # and a give-up records who held it — on this path the holder is the
        # whole answer. A non-lock failure is reported exactly as before.
        try:
            _r, n, ms, lock_exc = await _retry_on_lock(db, _resolve, label="blind-alert resolve")
        except Exception:
            logger.warning("zero_drop blind-alert resolve failed", exc_info=True)
            return "resolve_failed"
        if lock_exc is not None:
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
    # The cause text embeds WORKTREE PATHS (a failed status call names the path
    # it failed on), which this process did not author — the same untrusted
    # content the findings alert neutralises. Sanitising one renderer and not
    # its sibling is how that class survives: the findings alert got this
    # treatment and this one, written in the same change, did not. 400 is the
    # diagnostic budget, not the 160-char identity budget — a cause blob is
    # worth more room.
    causes = _bounded(_neutralise(json.dumps(degraded, default=str)), 400)
    # DERIVED from the frozen set the caller already computed, never asserted
    # alongside it. The old text said the affected classes were FROZEN in every
    # case, which is false for PARTIAL degradation: one unreadable worktree
    # holds that identity and reconciles the other 164, so the board DID move
    # and the alert said it could not have (Codex P2, PR #1794). A checkable
    # runtime claim that contradicts the code is worse than a vaguer one — it
    # tells an operator not to trust a board that is in fact current.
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
    # Hash the RENDERED content, plus the UNBOUNDED causes. The hash covered
    # only the degradation KEYS while the text carried the CAUSES, so a leg that
    # stayed broken for a NEW reason deduped against the standing alert and the
    # obsolete cause persisted until the 3-day TTL happened to re-mint it
    # (Codex P2, PR #1794). Hashing the text closes that by construction —
    # there is nothing left to keep in sync — and the full causes are folded in
    # because the rendered ones are bounded at 400 chars, so a change confined
    # to the truncated tail must still supersede. This is the shape the sibling
    # findings alert already used, one function away.
    #
    # DIGITS ARE QUANTISED FOR THE IDENTITY ONLY, and the rendered text keeps
    # the real numbers. Hashing them raw traded a stale alert for an alert
    # storm: the worktree cause reads "N of M worktrees unreadable" where M is
    # the REGISTERED WORKTREE COUNT — a property of the repository, not of the
    # fault, and one that moves constantly here (MEASURED 161 -> 165 inside a
    # single session, plus a daily reap). One permanently unreadable worktree
    # would therefore mint a fresh high-priority row every sweep for a fault
    # that had not changed, which forfeits the dedup this hash exists to
    # provide. What it costs: a fault whose SCALE changes but whose words do
    # not (1 unreadable -> 47) no longer supersedes. The open row's text is
    # rewritten in place on that sweep instead (`_keep_surfacing`), so it shows
    # the current numbers while keeping its row and its report history; the
    # live counts are also in the run record, re-rendered by `zero_drop_status`.
    # In the morning report's Standing Items such a rewrite still reads
    # [unchanged]: change is judged by row identity, not digits, the same
    # trade this hash makes.
    _identity = re.sub(
        r"\d+",
        "#",
        f"{content}\n{json.dumps(degraded, default=str, sort_keys=True)}",
    )
    content_hash = hashlib.sha256(f"zero_drop_blind:{_identity}".encode()).hexdigest()
    # The row an EARLIER attempt created, if any. Each step below commits on
    # its own, so a lock lost after the create leaves the row in place; the
    # retry's create then dedups to None, and without this it would report
    # "unchanged" and skip the surfacing carry-over the new row still needs
    # (carry_surfacing is idempotent, so running it again is safe).
    first_created: dict[str, str | None] = {"id": None}

    async def _write():
        created = await observations.create(
            db,
            id=str(uuid.uuid4()),
            source=BLIND_SOURCE,
            type=ALERT_TYPE,
            content=content,
            priority="high",
            created_at=now_iso,
            content_hash=content_hash,
            skip_if_duplicate=True,
        )
        first_created["id"] = first_created["id"] or created
        await _keep_surfacing(
            db,
            source=BLIND_SOURCE,
            created=first_created["id"],
            content_hash=content_hash,
            content=content,
            priority="high",
        )
        await observations.supersede_except_hash(
            db,
            source=BLIND_SOURCE,
            type=ALERT_TYPE,
            keep_content_hash=content_hash,
            resolved_at=now_iso,
            resolution_notes="superseded by a new zero-drop blindness state",
        )

    try:
        _r, n, ms, lock_exc = await _retry_on_lock(db, _write, label="blind-alert write")
    except Exception:
        logger.warning("zero_drop blind-alert write failed", exc_info=True)
        return "alert_failed"
    if lock_exc is not None:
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
