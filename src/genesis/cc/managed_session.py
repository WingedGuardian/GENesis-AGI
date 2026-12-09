"""Prepared native receipts, without a second execution queue or task store."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import html
import json
import logging
import shutil
import time
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

from genesis.db.crud import cc_sessions
from genesis.outreach.types import OWNER_RELAY_ALERT_SUBJECT
from genesis.util.atomic import atomic_write_text
from genesis.util.execution_privacy import private_execution

logger = logging.getLogger(__name__)

# Terminal native states, written only by _finalize, mapped to the row status
# its complete()/fail() call would have set.
_COMMITTED_STATUS = {"succeeded": "completed", "failed": "failed", "cancelled": "failed"}


async def _notify_owner_relay(
    db, sid: str, tool_names=None, *, uncertain=False, ended=None, reason=None
) -> bool:
    """Queue one owner alert for a relayed peer session that acted or may have.

    ``tool_names`` is the full, uncapped tool record when the caller has it; the
    stored ``tools_summary`` is capped, so it is only the fallback. ``uncertain``
    marks a record that may be missing calls (a partial stream, a restart): the
    owner is then told the session may have acted even if no acting tool is seen.
    ``ended`` and ``reason`` are the outcome about to be committed; callers queue
    the alert BEFORE committing the terminal status, so a restart between the two
    cannot lose it (``reconcile_orphans`` reads only active sessions). Without
    them the row's committed outcome is used.
    Idempotent per session: a retried finalization finds the alert already queued.
    """
    from genesis.db.crud import pending_outreach
    from genesis.peers import relay

    row = await cc_sessions.get_by_id(db, sid)
    meta = metadata(row) if row else {}
    if not meta.get("owner_relay"):
        return False
    if tool_names is None:
        summary = meta.get("tools_summary")
        tool_names = list(summary) if isinstance(summary, dict) else []
        uncertain = uncertain or not isinstance(summary, dict)
    tools = relay.acting(tool_names)
    if not tools and not uncertain:
        return False
    pending_id = relay.notice_id(sid)
    if await pending_outreach.exists(db, pending_id):
        return False
    peer = meta.get("peer_id", "a peer")
    if ended is None:
        ended = row.get("outcome") or row.get("status") or "unknown"
        reason = row.get("outcome_reason")
    if tools:
        head = (
            f"[{sid[:8]}] Acted on your behalf via {peer}: used {', '.join(tools)}; ended {ended}."
        )
        if uncertain:
            head += " Its tool record may be incomplete."
    else:
        head = (
            f"[{sid[:8]}] A relayed session via {peer} may have acted: its tool record "
            f"is incomplete; ended {ended}."
        )
    channel = _owner_alert_channel()
    # The pipeline drops the summary only if the outbound content scan would
    # otherwise block the alert (OutreachPipeline._relay_alert_without_summary).
    text = f"{head} {relay.quoted(reason)}"
    await pending_outreach.enqueue(
        db,
        # Escaped where the channel renders HTML: the summary is model-written.
        message=text if channel == "email" else html.escape(text, quote=False),
        category="alert",
        channel=channel,
        email_subject=OWNER_RELAY_ALERT_SUBJECT,
        pending_id=pending_id,
    )
    return True


def _owner_alert_channel() -> str:
    """The owner's alert channel, as the outreach pipeline chooses one: the queue
    stores a channel, so a literal would bypass the install's preference."""
    from genesis.outreach.config import load_outreach_config

    try:
        prefs = load_outreach_config().channel_preferences
    except Exception as exc:
        logger.warning(
            "Outreach config unreadable; owner alert on telegram (exception=%s)", type(exc).__name__
        )
        return "telegram"
    channel = prefs.get("alert", prefs.get("default", "telegram"))
    # The queue's channel column is NOT NULL: a blank or null preference would
    # otherwise fail every finalization retry.
    # The agent channel carries peer envelopes, never an owner alert.
    if not isinstance(channel, str) or not channel.strip() or channel == "agent":
        return "telegram"
    return channel


def never_launched(meta: dict) -> bool:
    """A prepared receipt that never reached _execute: no child ran, so nothing
    acted. Read by the paths that end a session without finalizing it (the idle
    reaper, boot reconciliation); _execute moves the state off pending before it
    invokes the child, and a spawn marks execution_started.

    Still pending, or marked not_started: an adoption that failed before its task
    existed writes that state first and the row's status second, so a lost second
    write leaves it active. A cancel between start_prepared and "running" leaves
    "cancelling" and still alerts at boot, the safe side."""
    if meta.get("execution_started"):
        return False
    return meta.get("native_state") == "pending" or (
        meta.get("native_state") == "failed" and meta.get("error") == "not_started"
    )


def _failure_outcome(partial, error) -> tuple[str, str | None]:
    """The (outcome, reason) a failed run records; one rule for _finalize and boot.

    A clean exit that was truncated or never sent its result: _execute turned it
    into a failure (error "execution_failed"), but it is a partial run. A cancel,
    deadline or artifact-write failure keeps its own reason, even on a result
    that was also partial.
    """
    if partial and error == "execution_failed":
        return "partial", "partial_result"
    return "failed", error


# How long a held uncertain receipt sleeps between (write-free) wakeups.
_HOLD_PARK_S = 3600.0


def fingerprint(request) -> str:
    fields = asdict(request)
    for flag in ("contained_peer", "owner_relay", "relay_peer"):
        if not fields.get(flag):
            fields.pop(flag, None)  # Preserve all existing prepared receipts.
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def prepared_metadata(request) -> dict:
    """Metadata for the caller's atomic cc_sessions.create(commit=False)."""
    if not request.managed:
        raise ValueError("A managed request is required")
    return {
        "managed_fingerprint": fingerprint(request),
        "native_state": "pending",
        "profile": request.profile,
        "caller_context": request.caller_context,
        "deadline_at": (datetime.now(UTC) + timedelta(seconds=request.timeout_s)).isoformat(),
        "result_committed": False,
    }


def metadata(row) -> dict:
    try:
        value = json.loads(row.get("metadata") or "{}")
        return value if isinstance(value, dict) else {}
    except (ValueError, TypeError):
        return {}


async def update_state(db, sid: str, state: str, **fields) -> None:
    if not await cc_sessions.merge_metadata(db, sid, {"native_state": state, **fields}):
        raise ValueError("Prepared receipt is unavailable")


async def hold_uncertain(db, sid: str) -> None:
    """Never return: no safe process identity remains after uncertain cleanup.

    The caller keeps everything it holds (receipt, runner slot) until runtime
    teardown; an owner restart reconciles the receipt as outcome_unknown. Even
    repeated cancellation cannot turn uncertainty into confirmation. The state
    is written until one write succeeds, then held without further writes.
    """
    delay = 1.0
    recorded = False
    while True:
        try:
            if not recorded:
                # Persistence refusal also cannot establish cleanup: retry.
                with contextlib.suppress(Exception):
                    await update_state(
                        db,
                        sid,
                        "cancelling",
                        error="cleanup_unconfirmed",
                        cleanup_unconfirmed=True,
                    )
                    recorded = True
                    # This module's logger is outside the private-execution
                    # filter, so the hold is visible; the line carries no content.
                    logger.warning(
                        "Managed receipt %s held: process cleanup unconfirmed; "
                        "its runner slot is kept until restart",
                        sid,
                    )
            if recorded:
                await asyncio.sleep(_HOLD_PARK_S)
            else:
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60.0)
        except asyncio.CancelledError:
            continue


async def reconcile_orphans(db) -> int:
    """Boot-only reconciliation, before exposing a newly created runner.

    A prior process may have executed effects. Never replay its receipt or
    report confirmed cancellation merely because the new registry is empty.
    Only prepared receipts (rows carrying a managed fingerprint) are touched.
    A receipt whose finalization already committed its terminal outcome lost
    only the status write, so it is finished with that outcome, not overwritten.
    """
    orphaned = [
        row
        for row in await cc_sessions.query_active(db)
        if row.get("source_tag") == "agent_api" and "managed_fingerprint" in metadata(row)
    ]
    skipped = 0
    for row in orphaned:
        meta = metadata(row)
        finished = _COMMITTED_STATUS.get(meta.get("native_state"))
        outcome = reason = None
        if finished == "failed":
            outcome, reason = _failure_outcome(meta.get("result_partial"), meta.get("error"))
        elif finished is None:
            reason = "outcome_unknown"
        # A relayed session cut off by a restart may have acted unseen. The alert
        # is queued before the status leaves active: if it cannot be queued, the
        # row stays active and the next boot tries again, rather than losing it.
        try:
            if meta.get("owner_relay") and not never_launched(meta):
                # The outcome update_status is about to store, its default included.
                status = finished or "failed"
                await _notify_owner_relay(
                    db,
                    row["id"],
                    uncertain=True,
                    ended=outcome or cc_sessions._DEFAULT_OUTCOME.get(status, status),
                    reason=reason,
                )
        except Exception as exc:
            logger.warning(
                "Owner-relay notice not queued for orphan %s; left for the next boot "
                "(exception=%s)",
                row["id"][:8],
                type(exc).__name__,
            )
            skipped += 1
            continue
        if finished is not None:
            usage = meta.get("usage")
            if isinstance(usage, dict):
                with contextlib.suppress(TypeError, ValueError, OverflowError):
                    await cc_sessions.set_turn_totals(
                        db,
                        row["id"],
                        cost_usd=float(usage.get("cost_usd") or 0.0),
                        input_tokens=int(usage.get("input_tokens") or 0),
                        output_tokens=int(usage.get("output_tokens") or 0),
                    )
            # The outcome _finalize would have recorded, from what it committed.
            await cc_sessions.update_status(
                db, row["id"], status=finished, outcome=outcome, outcome_reason=reason
            )
            continue
        await update_state(db, row["id"], "failed", error="outcome_unknown")
        await cc_sessions.update_status(
            db, row["id"], status="failed", outcome_reason="outcome_unknown"
        )
    return len(orphaned) - skipped  # the rows reconciled; skipped ones stay active


async def run_managed(runner, request, sid: str, cancel: asyncio.Event):
    """Strongly own execution and finalization until effects are drained.

    Cancellation is a signal, never abandonment of the supervisor. If result
    persistence fails, keep capacity reserved until persistence succeeds.
    """
    from genesis.cc.direct_session import DirectSessionResult
    from genesis.cc.provider_readiness import isolated_provider

    db = runner._session_manager.db
    worker = None
    state, error = "failed", "execution_failed"
    result = DirectSessionResult(session_id=sid)
    isolation = (
        isolated_provider(contained=True) if request.contained_peer else contextlib.nullcontext()
    )
    with isolation, private_execution():
        try:
            row = await cc_sessions.get_by_id(db, sid)
            deadline = datetime.fromisoformat(metadata(row)["deadline_at"])
            remaining = (deadline - datetime.now(UTC)).total_seconds()
            if cancel.is_set():
                state, error = "cancelled", "cancelled"
            elif remaining <= 0:
                error = "deadline_exceeded"
            else:
                worker = asyncio.create_task(_execute(runner, request, sid))
                signal = asyncio.create_task(cancel.wait())
                try:
                    done, _ = await asyncio.wait(
                        (worker, signal),
                        timeout=remaining,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if worker in done:
                        result = worker.result()
                        state = "succeeded" if result.success else "failed"
                        error = None if result.success else "execution_failed"
                    else:
                        state = "cancelled" if cancel.is_set() else "failed"
                        error = "cancelled" if cancel.is_set() else "deadline_exceeded"
                        worker.cancel()
                        # A held uncertain receipt keeps its classification:
                        # cancelling it does not make its child go away. The
                        # check and the write are one statement, so a hold
                        # recorded concurrently is never overwritten.
                        if (
                            not await cc_sessions.merge_metadata(
                                db,
                                sid,
                                {"native_state": "cancelling", "error": error},
                                unless_true="cleanup_unconfirmed",
                            )
                            and await cc_sessions.get_by_id(db, sid) is None
                        ):
                            raise ValueError("Prepared receipt is unavailable")
                finally:
                    signal.cancel()
                    await asyncio.gather(signal, return_exceptions=True)
        except asyncio.CancelledError:
            state, error = "cancelled", "cancelled"
            if worker is not None:
                worker.cancel()
        except Exception:
            # Never propagate private provider/hook details to tracked_task.
            state, error = "failed", "execution_failed"
        finally:
            if worker is not None:
                while not worker.done():
                    try:
                        await asyncio.shield(worker)
                    except asyncio.CancelledError:
                        continue
                    except Exception:
                        break
                # Retrieve all exceptions without printing them.
                if not worker.cancelled() and worker.exception() is None:
                    result = worker.result()
            result.success = state == "succeeded"
            result.error = error
            # Cancellation cannot interrupt the receipt/artifact commit.
            finalizer = asyncio.create_task(_finalize(runner, request, result, state))
            while not finalizer.done():
                try:
                    await asyncio.shield(finalizer)
                except asyncio.CancelledError:
                    continue
            finalizer.result()
            # Capacity is held until the receipt is persisted, not merely
            # until the subprocess exits.
            runner.release_managed_slot(sid)
    return result


async def _execute(runner, request, sid):
    from genesis.cc.direct_session import DirectSessionResult, _bg_session_root, _set_obs_session

    _set_obs_session(sid)
    await runner._check_background(request)
    await runner._session_manager.start_prepared(sid)
    await update_state(runner._session_manager.db, sid, "running")
    start = time.monotonic()
    telemetry = []

    async def on_event(event):
        for name, _input in event.tool_uses():
            telemetry.append({"name": name})

    error = "execution_failed"
    try:
        output = await runner._invoke(request, sid, on_event)
        result = runner._result(sid, output, telemetry, time.monotonic() - start)
        result.success = result.success and output.result_received and not output.bg_truncated
        return result
    except asyncio.CancelledError:
        error = "cancelled"
    except Exception:
        pass  # Classified below; never park/replay or propagate private details.
    finally:
        shutil.rmtree(_bg_session_root(sid), ignore_errors=True)
    return DirectSessionResult(
        session_id=sid,
        error=error,
        tools_called=telemetry,
        duration_s=round(time.monotonic() - start, 1),
    )


async def _finalize(runner, request, result, state):
    path = Path.home() / ".genesis" / "output" / f"bg-session-{result.session_id}.md"
    committed = False
    try:
        atomic_write_text(path, result.output_text, encoding="utf-8")
        committed = True
    except Exception:
        state, result.success, result.error = "failed", False, "result_unavailable"
    launched = None
    while True:
        try:
            if launched is None:
                # Read before _store_result rewrites the metadata: only a run whose
                # child launched can have stopped with part of its stream unread.
                row = await cc_sessions.get_by_id(runner._session_manager.db, result.session_id)
                meta = metadata(row) if row else {}
                # execution_started is written when the child process spawns, after
                # its slot and provider were admitted (managed_fallback), and no later
                # state change clears it, so a cancel or deadline cannot hide a launch.
                launched = result.session_id in getattr(
                    runner, "_spawned_sessions", ()
                ) or bool(meta.get("execution_started"))
            await runner._store_result(
                result.session_id,
                request,
                result,
                extra_metadata={
                    "native_state": state,
                    "result_committed": committed,
                    "result_path": str(path) if committed else None,
                    # Readers verify the file against this: later sessions can
                    # write in the same output directory.
                    "result_sha256": hashlib.sha256(result.output_text.encode("utf-8")).hexdigest()
                    if committed
                    else None,
                    "stream_lines_dropped": result.stream_lines_dropped,
                    "result_partial": result.partial,
                    # Written with the terminal state, so a restart before
                    # set_turn_totals below can still restore them.
                    "usage": {
                        "cost_usd": result.cost_usd,
                        "input_tokens": result.input_tokens,
                        "output_tokens": result.output_tokens,
                    },
                },
            )
            # Absolute fresh-turn values: retries of finalization do not add cost twice.
            await cc_sessions.set_turn_totals(
                runner._session_manager.db,
                result.session_id,
                cost_usd=result.cost_usd,
                input_tokens=result.input_tokens,
                output_tokens=result.output_tokens,
            )
            if result.success:
                outcome, reason = None, result.outcome_reason
                ended = result.outcome or "unreported"  # what complete() would store
            else:
                outcome, reason = _failure_outcome(result.partial, result.error)
                ended = outcome or "failed"
            # Queued before the terminal status: a restart after that commit would
            # otherwise lose the alert, since boot reconciliation reads only active
            # sessions. Inside the retry loop, so a failed insert is retried, not
            # dropped; the notice id makes a retry queue nothing twice.
            await _notify_owner_relay(
                runner._session_manager.db,
                result.session_id,
                [t.get("name") for t in result.tools_called or () if isinstance(t, dict)],
                # A launched run that did not succeed may have stopped before its
                # stream was read to the end, so its tool record may be missing calls.
                uncertain=bool(
                    result.partial
                    or result.stream_lines_dropped
                    or (launched and state != "succeeded")
                ),
                ended=ended,
                reason=reason,
            )
            if result.success:
                await runner._session_manager.complete(
                    result.session_id,
                    cost_usd=result.cost_usd,
                    input_tokens=result.input_tokens,
                    output_tokens=result.output_tokens,
                    # The session's own report (cc/final_status.py), via _result.
                    outcome=result.outcome,
                    outcome_reason=result.outcome_reason,
                )
            else:
                await runner._session_manager.fail(
                    result.session_id, reason=reason, outcome=outcome
                )
            from genesis.cc.managed_fallback import record_managed_outcome

            await record_managed_outcome(runner, result.session_id, result)
            return
        except Exception as exc:
            logger.warning(
                "Managed receipt persistence unavailable; capacity retained "
                "(exception=%s, sqlite_errorname=%s)",
                type(exc).__name__,
                getattr(exc, "sqlite_errorname", None),
            )
            await asyncio.sleep(1)
