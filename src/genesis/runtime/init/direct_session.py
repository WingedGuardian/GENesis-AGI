"""Init function: direct session spawner.

Creates a dedicated CCInvoker + DirectSessionRunner and wires the MCP
tools.  Placed after ``cc_relay`` in bootstrap (needs session_manager)
but accesses ``outreach_pipeline`` lazily via runtime ref.

Also starts a background poll loop that claims items from the
``direct_session_queue`` table and dispatches them to the runner.
This decouples session lifecycle from MCP server processes — sessions
outlive the calling CC session.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from genesis.cc.direct_session import DirectSessionRunner
    from genesis.runtime._core import GenesisRuntime

logger = logging.getLogger("genesis.runtime")

_POLL_INTERVAL_S = 5
# Re-run stale-claim recovery roughly every 60s inside the poll loop (not just
# once at startup): a claim made <120s before a fast restart is missed by the
# one-shot startup pass and would otherwise stay 'claimed' until a later restart.
_RECOVERY_EVERY_N_POLLS = max(1, 60 // _POLL_INTERVAL_S)


async def _recover_stale_claims(db, held: dict[str, str] | None = None) -> None:
    """Settle items stuck in 'claimed': linked to their session if one started,
    otherwise back to pending (dsq.recover_stale_claims).

    Items in 'dispatched' status are intentionally excluded — they track a running
    session in cc_sessions. 'claimed' is a sub-second transient between
    claim_next() and mark_dispatched(), except for a started claim whose
    dispatched write failed: the poller holds those (*held*), and they are
    skipped. Best-effort — a failure here must not kill the poll loop.
    """
    from genesis.db.crud import direct_session_queue as dsq

    try:
        recovered = await dsq.recover_stale_claims(db, exclude_ids=frozenset(held or ()))
        if recovered:
            logger.info("Recovered %d stale direct session queue claims", recovered)
    except Exception:
        logger.error("Direct session stale claim recovery failed", exc_info=True)


def request_from_payload(payload: dict):
    """Build a DirectSessionRequest from a queue payload — the single mapping
    between the serialized queue/park shape and the live request.

    Every execution-affecting field must round-trip here: an unmapped field
    silently reverts to its default on resume (a parked campaign once resumed
    without its strategy doc because system_prompt was dropped). Legacy
    payloads without the newer keys keep the old defaults.
    """
    from genesis.cc.direct_session import DirectSessionRequest
    from genesis.cc.types import CCModel, DeliveryMode, EffortLevel

    delivery_mode_raw = payload.get("delivery_mode")
    tool_exceptions = payload.get("tool_exceptions")
    return DirectSessionRequest(
        prompt=payload["prompt"],
        profile=payload.get("profile", "observe"),
        model=CCModel(payload.get("model", "sonnet")),
        effort=EffortLevel(payload.get("effort", "high")),
        timeout_s=payload.get("timeout_s", 3600),
        notify=payload.get("notify", True),
        notify_on_failure_only=payload.get("notify_on_failure_only", False),
        caller_context=payload.get("caller_context"),
        origin_caller_context=payload.get("origin_caller_context"),
        roster_model=payload.get("roster_model"),
        system_prompt=payload.get("system_prompt"),
        source_tag=payload.get("source_tag") or "direct_session",
        skills=payload.get("skills"),
        tool_exceptions=(tuple(tool_exceptions) if tool_exceptions is not None else ()),
        planning_instruction=payload.get("planning_instruction"),
        # Origin-delivery (added by the deliver_to_origin dispatch path);
        # absent on legacy rows → None → derived legacy behavior.
        origin_session_id=payload.get("origin_session_id"),
        delivery_mode=(DeliveryMode(delivery_mode_raw) if delivery_mode_raw else None),
    )


async def _record_dispatch(db, queue_id: str, session_id: str, held: dict[str, str]) -> bool:
    """Mark a started session's queue row dispatched; True once it is written.

    The session is already running, so a failed write must never mark the row
    failed, or leave it for stale-claim recovery to re-pend: either would let it
    run a second time. It is held instead and retried on every poll; a held row
    stays 'claimed', which a rate-limit park also counts as a live retry.
    """
    from genesis.db.crud import direct_session_queue as dsq

    try:
        await dsq.mark_dispatched(db, queue_id, session_id)
    except Exception:
        held[queue_id] = session_id
        logger.error(
            "Could not record direct session %s as dispatched (%s); its session "
            "is running, retrying the write next poll",
            queue_id,
            session_id,
            exc_info=True,
        )
        return False
    held.pop(queue_id, None)
    return True


async def _direct_session_poll(runner: DirectSessionRunner, db) -> None:
    """Poll direct_session_queue for pending items, dispatch to runner."""
    from genesis.db.crud import direct_session_queue as dsq

    # Crash recovery on boot: reset claims orphaned before a crash/restart.
    await _recover_stale_claims(db)

    # Claims whose session started but whose dispatched write failed (queue id
    # -> session id), retried each poll. Across a restart, recovery finds the
    # session through the queue id spawn wrote on its row, and links the claim
    # to it instead of re-pending it.
    held: dict[str, str] = {}
    poll_count = 0
    while True:
        try:
            await asyncio.sleep(_POLL_INTERVAL_S)

            for queue_id, session_id in list(held.items()):
                await _record_dispatch(db, queue_id, session_id, held)

            # Periodic re-run so a claim younger than the 120s floor at a fast
            # restart doesn't stay stuck. Runs BEFORE the capacity check so a
            # saturated runner can't starve recovery.
            poll_count += 1
            if poll_count % _RECOVERY_EVERY_N_POLLS == 0:
                await _recover_stale_claims(db, held)

            # Don't over-claim: if runner is at capacity, wait for a slot.
            # spawn() returns immediately but sessions queue behind the
            # internal Semaphore — claiming more just wastes queue items.
            if runner.active_count() >= runner._MAX_CONCURRENT:
                continue

            row = await dsq.claim_next(db)
            if row is None:
                continue

            queue_id = row["id"]
            try:
                payload = json.loads(row["payload_json"])
                request = request_from_payload(payload)
                session_id = await runner.spawn(request, queue_id=queue_id)
            except Exception as exc:
                await dsq.mark_failed(db, queue_id, str(exc))
                logger.error(
                    "Failed to dispatch direct session %s: %s",
                    queue_id,
                    exc,
                    exc_info=True,
                )
                continue
            if await _record_dispatch(db, queue_id, session_id, held):
                logger.info(
                    "Dispatched direct session %s → %s (profile=%s)",
                    queue_id,
                    session_id,
                    request.profile,
                )

        except asyncio.CancelledError:
            break
        except Exception:
            logger.error("Direct session poll loop error", exc_info=True)


# A session completed less than this long ago whose result never went out is
# sent at startup; older results are left to the transcript and dashboard.
_RESEND_LOOKBACK_S = 24 * 3600
# The outreach pipeline is wired later in startup than this module, and the
# Telegram channel later still (the host registers it after bootstrap); a send
# before then is dropped, not retried. The re-send waits for the channel,
# checking every _RESEND_POLL_S, for at most _RESEND_WAIT_S.
_RESEND_POLL_S = 10.0
_RESEND_WAIT_S = 1800.0


def _telegram_ready(rt) -> bool:
    pipeline = getattr(rt, "_outreach_pipeline", None)
    try:
        return pipeline is not None and bool(pipeline.channel_configured("telegram"))
    except Exception:
        return False


async def _resend_cut_off_results(runner: DirectSessionRunner, db) -> None:
    """Send the results a restart cut off mid-delivery (once, after startup).

    A restart during a finished session's result send leaves the session
    completed with nothing delivered, and nothing else retries it: re-running
    the work could repeat it, so the stored result is sent instead. Only RESULT
    mode sessions that came through the queue are covered (the payload is the
    original request); one still running in this process is skipped.
    """
    from datetime import UTC, datetime, timedelta

    from genesis.cc.types import DeliveryMode
    from genesis.db.crud import direct_session_queue as dsq

    try:
        rt = getattr(runner, "_rt", None)
        waited = 0.0
        while not _telegram_ready(rt):
            if waited >= _RESEND_WAIT_S:
                if getattr(rt, "_outreach_pipeline", None) is None:
                    logger.warning("Cut-off results not re-sent: no outreach pipeline after startup")
                    return
                # No Telegram channel: a result whose origin is unaddressable goes
                # to the default surface; one addressed to a Telegram chat is
                # dropped, and a later restart within the lookback tries again.
                break
            await asyncio.sleep(_RESEND_POLL_S)
            waited += _RESEND_POLL_S
        since = (datetime.now(UTC) - timedelta(seconds=_RESEND_LOOKBACK_S)).isoformat()
        # Live ids first: a session that has left the set has finished its
        # delivery writes, so the query below already excludes a result it sent.
        live = runner.active_session_ids()
        # A restart can cut off a session whose dispatched write had failed; its
        # claim is linked here, since the poller's recovery may not have run yet.
        await dsq.link_started_claims(db)
        rows = await dsq.list_unsent_results(db, since=since)
        sent = 0
        for row in rows:
            if row["id"] in live:
                continue
            try:
                request = request_from_payload(json.loads(row["payload_json"]))
            except Exception:
                logger.warning("Unsent result %s: unreadable payload", row["id"], exc_info=True)
                continue
            if request.delivery_mode != DeliveryMode.RESULT:
                continue
            await runner.redeliver_result(request, row["id"], row)
            sent += 1
        if sent:
            logger.warning("Re-sent %d result(s) a restart had cut off", sent)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.error("Re-sending cut-off results failed", exc_info=True)


async def init(rt: GenesisRuntime) -> None:
    """Initialize the direct session spawner and queue poll loop."""
    if rt._session_manager is None:
        logger.warning("Session manager not available — skipping direct session")
        return

    if rt._db is None:
        logger.warning("DB not available — skipping direct session")
        return

    try:
        from genesis.cc.direct_session import DirectSessionRunner
        from genesis.cc.invoker import CCInvoker
        from genesis.cc.session_config import SessionConfigBuilder
        from genesis.util.tasks import tracked_task

        # Dedicated invoker for the runner — avoids _active_proc race
        # under Semaphore(2) with the shared invoker (architect finding #5).
        # Uses simpler callbacks: status changes log only, no resilience
        # state machine wiring (the shared invoker handles that).
        async def _on_status_change(status_str: str) -> None:
            logger.info("Direct session invoker status: %s", status_str)

        invoker = CCInvoker(on_cc_status_change=_on_status_change)

        runner = DirectSessionRunner(
            invoker=invoker,
            session_manager=rt._session_manager,
            config_builder=SessionConfigBuilder(),
            runtime=rt,
        )
        from genesis.cc.managed_session import reconcile_orphans

        await reconcile_orphans(rt._db)
        rt._direct_session_runner = runner

        # Inject protected paths for background session prompt hardening
        if getattr(rt, "_protected_paths", None) is not None:
            runner.set_protected_paths(rt._protected_paths)
            logger.info("ProtectedPathRegistry wired into DirectSessionRunner")

        # Inject post-execution auditor for autonomy feedback loop
        if getattr(rt, "_post_execution_auditor", None) is not None:
            runner.set_auditor(rt._post_execution_auditor)
            logger.info("PostExecutionAuditor wired into DirectSessionRunner")

        # Wire MCP tools (pass db so they can enqueue, runner for active_count)
        from genesis.mcp.health.direct_session_tools import init_direct_session_tools

        init_direct_session_tools(db=rt._db, runner=runner)

        # Start background poll loop to claim and dispatch queued sessions
        rt._direct_session_poll = tracked_task(
            _direct_session_poll(runner, rt._db),
            name="direct-session-poll",
        )

        rt._direct_session_resend = tracked_task(
            _resend_cut_off_results(runner, rt._db),
            name="direct-session-resend",
        )

        # Completion marker for _INIT_CHECKS: set only here, at the end of
        # the success path, so a failure swallowed below (e.g. MCP tools
        # wiring) records "degraded" rather than "ok" (issue #1782).
        rt._direct_session_ready = True
        logger.info("Direct session spawner initialized (with queue poll loop)")

    except Exception:
        logger.exception("Failed to initialize direct session spawner")
