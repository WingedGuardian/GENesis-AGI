"""Rate-limit resume engine — re-dispatch parked CC work at its reset time.

The PR-2b consumer of the ``cc_rate_limit_parks`` substrate. On a CronTrigger
tick it reclaims stale claims, finds due parks, and (in ``live`` mode) claims and
re-dispatches each one's actual work through the direct-session queue with
``delivery_mode="result"`` — so the finished answer is delivered back to its
origin conversation via the shipped #1192 delivery path.

**No probe.** Subscription budgets are per-model-tier, so a cheap probe can't
gate an expensive resume — the re-run IS the probe. A still-limited retry hits
the same rate limit, and its background catch (``rate_limit_park``) re-limits the
SAME park in place (attempts+1, backoff), so the ``needs_user`` escalation stays
reachable. The park row is resolved by id via ``caller_context`` — the engine
never marks a park ``resumed`` itself; the retry's own outcome does.

**Gate posture.** A resume only completes work whose initiation was ALREADY
approved: a foreground turn (the user's typed prompt) or a direct_session that
already passed the autonomous-CLI approval gate at its original dispatch. It
creates no new ungated work, so it does not re-enter ``AutonomousCliApprovalGate``.
The resumed session runs under a bounded profile (never exceeding the origin
turn's surface). Master gate: ``cc_rate_limit_resume`` mode + the
``GENESIS_RATE_LIMIT_RESUME_DISABLED`` kill switch.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime

from genesis.cc import rate_limit_park as park_helpers
from genesis.cc import rate_limit_resume_config as cfg_mod
from genesis.db.crud import cc_rate_limit_parks as parks
from genesis.db.crud import direct_session_queue

logger = logging.getLogger("genesis.cc.rate_limit_resume")

# Reclaim a park stuck 'resuming' longer than this (retry lost to a crash/restart
# between claim and outcome). A park whose retry is still queued or running is
# never reclaimed, whatever its age (cc_rate_limit_parks.has_live_retry).
_STALE_RESUMING_S = 7200


def _runner_session_ids(rt) -> frozenset[str] | None:
    """The direct-session runner's live session ids (exact liveness for a
    park's retry), or None when there is no runner to ask, which falls back to
    the time-bounded check."""
    runner = getattr(rt, "_direct_session_runner", None)
    try:
        ids = runner.active_session_ids() if runner is not None else None
    except Exception:
        logger.warning("Could not read the direct-session runner's sessions", exc_info=True)
        return None
    return ids if isinstance(ids, frozenset) else None


def _iso(dt: datetime) -> str:
    return dt.isoformat()


async def _redispatch(db, park: dict) -> None:
    """Re-enqueue a parked unit of work as a RESULT-delivering direct session."""
    payload = json.loads(park["payload_json"])
    await direct_session_queue.enqueue(
        db,
        # A conversation capped after tool calls carries their inventory; the
        # note is rendered here so the stored prompt stays the bare request.
        prompt=park_helpers.with_already_ran_note(
            payload.get("prompt", ""),
            payload.get("ran"),
        ),
        profile=payload.get("profile", "research"),
        model=payload.get("model", "sonnet"),
        effort=payload.get("effort", "high"),
        timeout_s=int(payload.get("timeout_s", 3600)),
        roster_model=payload.get("roster_model"),
        # Preserve the parked request's full execution shape (system prompt,
        # attribution, skills) — legacy parks without these keys resume with
        # the old defaults. Delivery is deliberately overridden to
        # RESULT-to-origin regardless of the original notify flags.
        system_prompt=payload.get("system_prompt"),
        source_tag=payload.get("source_tag", "direct_session"),
        skills=payload.get("skills"),
        tool_exceptions=payload.get("tool_exceptions"),
        planning_instruction=payload.get("planning_instruction"),
        notify=False,
        notify_on_failure_only=False,
        delivery_mode="result",
        origin_session_id=park["origin_session_id"],
        caller_context=f"{park_helpers._RESUME_PREFIX}{park['id']}",
        # Carry the ORIGINAL dispatch context (e.g. "ego_proposal:<id>") across
        # the resume: caller_context above is the resume prefix (for park-lineage),
        # so proposal-outcome recording + dispatch follow-through resolve back to
        # this to survive the park→resume (see effective_caller_context).
        origin_caller_context=payload.get("origin_caller_context"),
    )


async def _alert(rt, *, topic: str, context: str) -> bool:
    """Governed (deduped) owner alert — best-effort, never breaks a tick.

    True when the alert will reach the owner: delivered now, or a failed send
    whose retry is confirmed open in the deferred-work queue (that retry is not
    deduped against a fresh alert, so alerting again would send it twice). The
    pipeline does not report whether it queued the retry (its enqueue failure is
    swallowed), so the queue itself is read. False otherwise: no pipeline, no
    channel (ignored), refused, quarantined, or a retry that was not queued."""
    pipeline = getattr(rt, "_outreach_pipeline", None)
    if pipeline is None:
        return False
    try:
        from genesis.outreach.types import OutreachCategory, OutreachRequest, OutreachStatus

        result = await pipeline.submit(
            OutreachRequest(
                category=OutreachCategory.ALERT,
                topic=topic,
                context=context,
                salience_score=0.85,
                signal_type="rate_limit_park",
                channel="telegram",
                verbatim=True,
            )
        )
        status = getattr(result, "status", None)
        if status == OutreachStatus.DELIVERED:
            return True
        db = getattr(rt, "_db", None)
        if status != OutreachStatus.FAILED or db is None:
            return False
        from genesis.db.crud import deferred_work

        return (
            await deferred_work.count_open_by_identity(
                db,
                work_type="outreach_delivery",
                topic=topic,
                category=OutreachCategory.ALERT.value,
                signal_type="rate_limit_park",
            )
            > 0
        )
    except Exception:
        logger.warning("rate_limit_resume alert failed", exc_info=True)
        return False


def _safe_prompt(payload_json: str) -> str:
    """Best-effort prompt from a park payload — never raises (a corrupt row must
    not sink the whole tick)."""
    try:
        return str(json.loads(payload_json).get("prompt", ""))[:200]
    except (json.JSONDecodeError, TypeError, AttributeError):
        return ""


async def _escalate_needs_user(rt, db) -> None:
    """One deduped alert per park that stopped: auto-resume attempts ran out,
    or a restart cut off its retry part-way (it may have acted, so it is not
    re-run unless the owner asks).

    Each park is isolated: a single corrupt row (bad payload_json, alert failure)
    must not abort the tick before the due-park loop runs (that would recur every
    10 min and block ALL resumes)."""
    # Cut-off parks first, by their own query: each closes once alerted, while
    # parks that ran out of attempts stay and could fill a shared page.
    cut_off = await parks.list_cut_off_needs_user(db, limit=50)
    cut_ids = {p["id"] for p in cut_off}
    stuck = cut_off + [
        p
        for p in await parks.list_by_status(db, status="needs_user", limit=50)
        if p["id"] not in cut_ids
    ]
    for park in stuck:
        try:
            if park["id"] in cut_ids:
                why = (
                    "a restart cut off the retry of a rate-limited request part-way, "
                    "so it may already have acted. It will not run again on its own. "
                    "To run it again, ask Genesis: the full request is stored on "
                    "this park. "
                )
            else:
                why = (
                    "a rate-limited request could not be auto-resumed after "
                    f"{park['attempts']} attempts and needs you. "
                )
            # The park id leads: alert dedup compares the first 200 characters.
            delivered = await _alert(
                rt,
                topic=f"Rate limit park {park['id']}",
                context=(
                    f"Park {park['id']}: {why}"
                    f"Original prompt: {_safe_prompt(park['payload_json'])}"
                ),
            )
            if delivered and park["id"] in cut_ids and not await parks.has_live_retry(
                db, park["id"], live_session_ids=lambda: _runner_session_ids(rt)
            ):
                # Not while a retry still runs: relimit sets needs_user from
                # inside a running retry, which then reads as cut off.
                await parks.close_alerted_cut_off(db, park["id"])
        except Exception:
            logger.warning(
                "needs_user escalation failed for park %s", park.get("id"), exc_info=True
            )


async def run_resume_tick(rt, *, now: datetime | None = None) -> None:
    """One resume pass. Injectable ``now`` for deterministic tests."""
    now = now or datetime.now(UTC)
    db = getattr(rt, "_db", None)
    if db is None:
        return
    try:
        # Always reclaim stale claims first — even in off/propose_only, a park
        # stranded 'resuming' by a restart must not stay there. A park whose
        # retry already completed is closed instead: reclaiming it would send
        # delivered work again. One whose retry a restart cut off part-way goes
        # to needs_user (the owner decides); any other returns to 'parked'.
        closed = await parks.close_delivered_resuming(db)
        if closed:
            logger.warning("Closed %d delivered park(s) left 'resuming'", closed)
        await parks.recover_stale_resuming(
            db,
            max_age_s=_STALE_RESUMING_S,
            live_session_ids=lambda: _runner_session_ids(rt),
        )

        mode = cfg_mod.effective_mode()
        if mode == "off":
            rt.record_job_success("rate_limit_resume")
            return

        # Surface parks that gave up, regardless of live/propose_only.
        await _escalate_needs_user(rt, db)

        cfg = cfg_mod.load_config()
        due = await parks.list_due(
            db, now=_iso(now), limit=cfg_mod.knob_int(cfg, "max_due_per_tick")
        )
        if not due:
            rt.record_job_success("rate_limit_resume")
            return

        if mode == "propose_only":
            await _alert(
                rt,
                topic="Rate limit parks ready",
                context=(
                    f"{len(due)} rate-limited request(s) are parked and ready to "
                    "resume. Set cc_rate_limit_resume mode to 'live' to auto-resume "
                    "and deliver them."
                ),
            )
            rt.record_job_success("rate_limit_resume")
            return

        # live: claim + re-dispatch each due park.
        dispatched = 0
        for park in due:
            if not await parks.claim(db, park["id"]):
                continue  # another tick/instance won the claim
            try:
                await _redispatch(db, park)
                dispatched += 1
            except Exception:
                # Dispatch failed (queue/db) — re-open with backoff so it retries
                # rather than stranding in 'resuming'.
                logger.error("Re-dispatch failed for park %s", park["id"], exc_info=True)
                attempts = park["attempts"] + 1
                await parks.relimit(
                    db,
                    park["id"],
                    reset_at=park["reset_at"],
                    next_attempt_at=park_helpers.backoff_next_attempt(attempts, now, cfg),
                    needs_user_at_attempts=cfg_mod.knob_int(cfg, "needs_user_attempts"),
                )
        if dispatched:
            logger.info("rate_limit_resume: re-dispatched %d/%d due park(s)", dispatched, len(due))
        rt.record_job_success("rate_limit_resume")
    except Exception as exc:  # noqa: BLE001 — job boundary
        rt.record_job_failure("rate_limit_resume", exc=exc)
        logger.exception("rate_limit_resume tick failed")
