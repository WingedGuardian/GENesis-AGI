"""Provisioning flow — approval ownership split under ONE shared Telegram bot.

Telegram allows exactly one ``getUpdates`` consumer per bot token, and the main
Genesis bot polls continuously while it is up. So approval is owned by whoever
can actually read the user's reply this instant:

  • **Genesis UP → the CONTAINER owns approval.** It approves via its own bot
    (``outreach_send_and_wait``) — zero contention — then invokes the host
    gateway verb, which runs :func:`execute_provisioning_action` (execute-only:
    fresh re-check + execute + ledger, NO Telegram gate).
  • **Genesis DOWN → the GUARDIAN owns approval** via ``getUpdates`` (uncontended
    — the main bot is dead). This is the pool-full → rootfs-RO → Genesis-down
    outage-recovery path. :func:`run_provisioning_flow` is that path: it layers
    the getUpdates gate on top of the shared execute core.

:func:`execute_provisioning_action` is the shared execute-only core used by BOTH
owners AFTER approval:

  1. RE-RUN capacity+gate fresh (state may have moved since approval; also
     enforces the rate cap) — fail ⇒ abort + alert, no mutation
  2. execute exactly once, ledger it (even unverified — it may have landed),
     optionally run in-process storage-expand to absorb a disk grow
  3. result alert — CRITICAL + "no auto-retry" on failure/unverified

:func:`run_provisioning_flow` wraps that core with the getUpdates approval gate
(capacity → gate → propose → APPROVE/DENY → core). Kept import-light and free of
any check.py import so check.py can import THIS for the pool-crit propose hook
without a cycle.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import wraps
from html import escape as html_escape
from inspect import signature

from genesis.guardian.alert.base import Alert, AlertSeverity
from genesis.guardian.alert.dispatcher import AlertDispatcher
from genesis.guardian.alert.telegram import CONFLICT_SENTINEL, TelegramAlertChannel
from genesis.guardian.config import GuardianConfig
from genesis.guardian.provisioning import disk_limits
from genesis.guardian.provisioning.base import ProvisioningAdapter
from genesis.guardian.provisioning.expand import expand_storage
from genesis.guardian.provisioning.gate import (
    DueDiligenceReport,
    evaluate_disk_grow,
    evaluate_disk_limits,
    evaluate_memory_grow,
    evaluate_vzdump,
)
from genesis.guardian.provisioning.ledger import (
    LedgerUnavailable,
    ProvisioningBusy,
    ProvisioningLedger,
)

logger = logging.getLogger(__name__)

_CONFLICT_BACKOFF_S = 5
_CONFLICT_ALERT_THRESHOLD = 3
_APPROVE_DENY = frozenset({"APPROVE", "DENY"})


async def _ledger_refusal(dispatcher: AlertDispatcher, reason: str) -> dict:
    await dispatcher.send(Alert(
        severity=AlertSeverity.CRITICAL,
        title="Provisioning ledger unavailable",
        body=reason,
    ))
    return {"ok": False, "stage": "ledger_unavailable", "error": reason}


def _pending_refusal(pending: dict) -> dict:
    return {
        "ok": False,
        "stage": "reconciliation_required",
        "operation_id": pending["row_id"],
        "requested": pending.get("requested", ""),
        "upid": pending.get("upid", ""),
        "error": "An earlier operation may have reached the provider.",
    }


def _serialize_dispatch(action_prefix: str):
    def decorate(func):
        parameters = signature(func)

        @wraps(func)
        async def execute(*args, **kwargs):
            bound = parameters.bind(*args, **kwargs).arguments
            ledger = bound["ledger"]
            try:
                with ledger.execution_lock(action_prefix):
                    pending = ledger.pending_dispatch(action_prefix)
                    if pending and not (action_prefix == "vzdump" and pending.get("upid")):
                        return _pending_refusal(pending)
                    return await func(*args, **kwargs)
            except ProvisioningBusy:
                return {"ok": False, "stage": "busy", "error": "Another approved operation is running."}
            except LedgerUnavailable as exc:
                return await _ledger_refusal(bound["dispatcher"], str(exc))

        return execute

    return decorate


@dataclass
class ProvisionRequest:
    kind: str  # "disk" | "memory"
    disk: str = ""
    add_gib: int = 0
    new_mib: int = 0
    absorb_after: bool = False  # run storage-expand after a verified disk grow
    origin: str = "manual"  # "manual" | "autonomous"


def _find_telegram_channel(dispatcher: AlertDispatcher) -> TelegramAlertChannel | None:
    # Duplicated (3 lines) rather than importing check.py — flow.py must stay
    # importable BY check.py without a cycle.
    for channel in dispatcher._channels:
        if isinstance(channel, TelegramAlertChannel):
            return channel
    return None


def _evaluate(
    request: ProvisionRequest,
    cap,
    config: GuardianConfig,
    actions_in_window: int,
    backup_age_days: float | None,
) -> DueDiligenceReport:
    pc = config.provisioning
    if request.kind == "disk":
        return evaluate_disk_grow(
            cap, pc, request.disk, request.add_gib, actions_in_window, backup_age_days,
        )
    return evaluate_memory_grow(
        cap, pc, request.new_mib, actions_in_window, backup_age_days,
    )


def _proposal_html(request: ProvisionRequest, report: DueDiligenceReport) -> str:
    header = "🔧 <b>Provisioning proposal</b>"
    action = (
        f"Action: <b>{html_escape(report.action)}</b> — "
        f"{html_escape(report.requested)}"
    )
    origin = f"Origin: {html_escape(request.origin)}"
    checks = "\n".join(html_escape(line) for line in report.as_lines())
    footer = (
        "\n<b>Tap Approve</b> to execute or <b>Deny</b> to cancel "
        "(or reply APPROVE or DENY).\n"
        "⚠️ This grow is irreversible. One attempt, no auto-retry."
    )
    return f"{header}\n{action}\n{origin}\n\nDue diligence:\n{checks}\n{footer}"


async def _wait_for_provision_reply(
    channel: TelegramAlertChannel,
    dispatcher: AlertDispatcher,
    gate_msg_id: int,
    timeout_s: int,
) -> str | None:
    """Bounded wait for an Approve/Deny tap (or typed reply). Returns the
    keyword, or None on timeout.

    Guardian-only (Genesis-DOWN) path. A getUpdates 409 here means the main
    Genesis bot started polling again mid-approval — i.e. Genesis RECOVERED and
    now owns approval. We back off and keep trying to the deadline (the user can
    still re-initiate the grow from Genesis). Unlike the recovery gate, this
    NEVER self-cancels on health recovery and IS time-bounded.
    """
    deadline = time.monotonic() + timeout_s
    conflicts = 0
    while time.monotonic() < deadline:
        kw = await channel.poll_for_keyword(gate_msg_id, _APPROVE_DENY)
        if kw == CONFLICT_SENTINEL:
            conflicts += 1
            logger.warning(
                "provisioning approval getUpdates 409 (consecutive=%d)", conflicts,
            )
            if conflicts >= _CONFLICT_ALERT_THRESHOLD:
                await dispatcher.send(Alert(
                    severity=AlertSeverity.WARNING,
                    title="Guardian approval yielded — Genesis is back",
                    body=(
                        "The main Genesis bot is polling again, so Genesis has "
                        "recovered and now owns approval. Re-initiate the grow "
                        "from Genesis (it can read your answer); Guardian stands "
                        "down on this one."
                    ),
                ))
                conflicts = 0
            await asyncio.sleep(_CONFLICT_BACKOFF_S)
            continue
        conflicts = 0
        if kw in _APPROVE_DENY:
            return kw
        # None → poll window elapsed with no reply; loop until the deadline.
    return None


async def _execute(
    request: ProvisionRequest, adapter: ProvisioningAdapter,
    before_put: Callable[[str, int | None], None],
    on_task: Callable[[str], None],
):
    if request.kind == "disk":
        return await adapter.grow_vm_disk(request.disk, request.add_gib, before_put, on_task)
    return await adapter.grow_vm_memory(request.new_mib, before_put, on_task)


@_serialize_dispatch("grow_")
async def _dispatch_grow(
    config: GuardianConfig,
    request: ProvisionRequest,
    adapter: ProvisioningAdapter,
    dispatcher: AlertDispatcher,
    ledger: ProvisioningLedger,
) -> dict:
    """Execute an ALREADY-APPROVED provisioning action. No approval gate here.

    Shared admission and dispatch for both owners of approval. Re-runs
    due diligence against fresh state, records intent, and attempts one
    provider mutation.

    Callers MUST have obtained a fresh APPROVE before invoking this.
    """
    # 1. Fresh re-check (capacity + backup + rate cap) — no mutation on failure.
    cap = await adapter.get_capacity()
    backup_age = await adapter.newest_backup_age_days()
    try:
        grow_count = ledger.actions_in_window(action_prefix="grow_")
        pending = ledger.latest_unverified_disk(request.disk) if request.kind == "disk" else None
    except LedgerUnavailable as exc:
        return await _ledger_refusal(dispatcher, str(exc))
    report = _evaluate(request, cap, config, grow_count, backup_age)
    if not report.passed:
        await dispatcher.send(Alert(
            severity=AlertSeverity.WARNING,
            title=f"Provisioning aborted before execution: {report.requested}",
            body="Due-diligence re-check failed at execute time:\n"
                 + "\n".join(report.as_lines()),
        ))
        return {"ok": False, "stage": "recheck_failed", "requested": report.requested,
                "checks": report.as_lines(),
                "failed_checks": report.failed_names()}

    # 1b. Anti-stack guard (disk only): a RELATIVE disk grow is non-idempotent.
    # If a prior grow of this disk was recorded unverified but the live size has
    # since reached that grow's target, it DID land — issuing another +NG would
    # stack a second grow. Detect it, clear the latch, and refuse to stack.
    # (Memory grows are absolute + grow-only, so they need no such guard.)
    if request.kind == "disk":
        current = cap.disks.get(request.disk)
        target = pending.get("target_bytes") if pending else None
        if pending and target and current is not None and current >= target:
            if not ledger.mark_latest_disk_verified(request.disk, expected=pending):
                return await _ledger_refusal(dispatcher, "Could not record the prior disk grow result.")
            await dispatcher.send(Alert(
                severity=AlertSeverity.INFO,
                title=f"Prior disk grow already landed: {request.disk}",
                body=(f"{request.disk} is already {current / 1024**3:.0f}G — a "
                      "previously-unverified grow did land. Not stacking another "
                      "grow. Re-request only if you truly want MORE space."),
            ))
            return {"ok": True, "stage": "already_landed", "action": "grow_vm_disk",
                    "requested": f"{request.disk} +{request.add_gib}G", "verified": True}

    row_id = uuid.uuid4().hex
    recorded = False

    def before_put(requested: str, target_bytes: int | None) -> None:
        nonlocal recorded
        recorded = ledger.record_action(
            f"grow_vm_{request.kind}", requested, False, False,
            target_bytes=target_bytes, outcome="unverified", row_id=row_id, dispatch_pending=True,
        )
        if not recorded:
            raise LedgerUnavailable("Could not record grow intent before dispatch.")

    def on_task(upid: str) -> None:
        if not ledger.finish_dispatch(row_id, outcome="unverified", ok=False, verified=False, upid=upid):
            logger.warning("Could not record task %s for operation %s", upid, row_id)

    result = await _execute(request, adapter, before_put, on_task)
    if recorded:
        outcome = "unverified"
        if result.verified:
            outcome = "applied"
        elif result.definitely_refused:
            outcome = "failed"
        if not ledger.finish_dispatch(
            row_id, outcome=outcome, ok=result.ok, verified=result.verified, upid=result.upid,
        ):
            return {
                **await _ledger_refusal(dispatcher, "Could not record the grow result."),
                "operation_id": row_id, "upid": result.upid,
            }
    return result, row_id if recorded else ""


async def execute_provisioning_action(
    config: GuardianConfig, request: ProvisionRequest, adapter: ProvisioningAdapter,
    dispatcher: AlertDispatcher, ledger: ProvisioningLedger,
) -> dict:
    """Run a previously approved grow, then perform its local follow-up."""
    execution = await _dispatch_grow(config, request, adapter, dispatcher, ledger)
    if isinstance(execution, dict):
        return execution
    result, operation_id = execution
    expand_result = None
    if request.kind == "disk" and request.absorb_after and result.ok and result.verified:
        # Bound the absorb to exactly the approved grow amount (btrfs substrate
        # extends its backing LV by this; LVM-thin ignores it — pvresize only).
        expand_result = await expand_storage(config, add_gib=request.add_gib or None)

    # 3. Result alert.
    if result.ok and result.verified:
        extra = ""
        if result.requires_reboot:
            extra = "\n⚠️ Takes effect after a VM reboot (schedule a downtime window)."
        if expand_result is not None:
            if expand_result.get("driver") == "btrfs":
                detail = f"fs_size={expand_result.get('fs_size_bytes')}"
            else:
                detail = f"vg_free={expand_result.get('vg_free_bytes')}"
            extra += (f"\nstorage-expand: {'ok' if expand_result['ok'] else 'FAILED'} "
                      f"({detail})")
        await dispatcher.send(Alert(
            severity=AlertSeverity.INFO,
            title=f"Provisioning done: {result.requested}",
            body=f"{result.before} → {result.after}.{extra}",
        ))
    else:
        await dispatcher.send(Alert(
            severity=AlertSeverity.CRITICAL,
            title=f"Provisioning FAILED/unverified: {result.requested}",
            body=f"{result.error or 'unknown'}\nNo auto-retry — manual check needed."
                 + (f"\nOperation: {operation_id}" if operation_id else ""),
        ))

    return {
        "ok": result.ok and result.verified,
        "stage": "reconciliation_required" if operation_id and not (
            result.verified or result.definitely_refused
        ) else "executed",
        "action": result.action,
        "requested": result.requested,
        "before": result.before,
        "after": result.after,
        "verified": result.verified,
        "requires_reboot": result.requires_reboot,
        "error": result.error,
        "expand": expand_result,
        "operation_id": operation_id,
        "upid": result.upid,
    }


def _limits_text(limits: dict[str, str] | None) -> str:
    if limits is None:
        return "unknown"
    return ", ".join(f"{k}={v}" for k, v in sorted(limits.items())) or "none"


@_serialize_dispatch("set_disk_limits")
async def execute_disk_limits_action(
    config: GuardianConfig,
    disk: str,
    request_text: str,
    adapter: ProvisioningAdapter,
    dispatcher: AlertDispatcher,
    ledger: ProvisioningLedger,
) -> dict:
    """Set one disk's IO limits, ALREADY APPROVED (#5161, spec A A2). No gate here.

    The execute-only core for the host verb: a fresh capacity read and gate
    (state may have moved since approval; it also enforces the weekly cap),
    then one adapter call. Its ``before_put`` callback writes the ledger row
    just before the PUT, with a fresh id and ``outcome="unverified"``, and
    raises when that write fails, so nothing is sent unledgered (AM-13). The
    outcome is then marked on that row by id. Never retries.

    Callers MUST have obtained a fresh APPROVE before invoking this.
    """
    requested = f"{disk} {request_text}"
    cap = await adapter.get_capacity()
    try:
        limits_count = ledger.actions_in_window(action_prefix="set_disk_limits")
    except LedgerUnavailable as exc:
        return {
            **await _ledger_refusal(dispatcher, str(exc)),
            "action": "set_disk_limits", "outcome": "refused", "disk": disk,
            "requested": request_text,
        }
    report = evaluate_disk_limits(
        cap, config.provisioning, disk, request_text,
        limits_count,
    )
    if not report.passed:
        await dispatcher.send(Alert(
            severity=AlertSeverity.WARNING,
            title=f"Disk limits not set: {requested}",
            body="Due-diligence re-check failed at execute time:\n"
                 + "\n".join(report.as_lines()),
        ))
        return {"ok": False, "action": "set_disk_limits", "outcome": "refused",
                "stage": "recheck_failed", "disk": disk, "requested": request_text,
                "checks": report.as_lines(), "failed_checks": report.failed_names()}

    row_id = uuid.uuid4().hex

    def ledger_intent(_req: dict[str, str]) -> None:
        if not ledger.record_action(
            "set_disk_limits", requested, ok=False, verified=False,
            outcome="unverified", row_id=row_id, dispatch_pending=True,
        ):
            raise RuntimeError("the provisioning ledger row could not be written")

    result = await adapter.set_vm_disk_limits(
        disk, disk_limits.parse_request(request_text), ledger_intent,
    )
    marked = True
    if result.attempted:
        marked = ledger.finish_dispatch(
            row_id, outcome=result.outcome, ok=result.outcome in ("applied", "pending"),
            verified=result.outcome == "applied",
        )
        if not marked:
            return {
                **await _ledger_refusal(
                    dispatcher, f"Could not record the outcome of disk limits operation {row_id}.",
                ),
                "action": "set_disk_limits", "outcome": result.outcome, "disk": disk,
                "requested": request_text, "ledger_marked": False,
                "before": result.before, "after": result.after,
            }

    before, after = _limits_text(result.before), _limits_text(result.after)
    if result.outcome == "applied":
        await dispatcher.send(Alert(
            severity=AlertSeverity.INFO,
            title=f"Disk limits applied: {disk}",
            body=f"{before} → {after}. In force now.",
        ))
    elif result.outcome == "pending":
        # A pending change after an error means Proxmox tried to apply it and
        # failed; the next VM start applies it again (spec A AM-10).
        await dispatcher.send(Alert(
            severity=AlertSeverity.WARNING if result.error else AlertSeverity.INFO,
            title=f"Disk limits pending: {disk}",
            body=f"{request_text} takes effect at the next VM restart "
                 f"(in force now: {before})."
                 + (f"\nProxmox could not apply it live: {result.error}" if result.error else ""),
        ))
    elif result.outcome == "refused":
        await dispatcher.send(Alert(
            severity=AlertSeverity.WARNING,
            title=f"Disk limits not set: {requested}",
            body=f"Refused before anything was sent: {result.error or 'unknown'}",
        ))
    else:
        await dispatcher.send(Alert(
            severity=AlertSeverity.CRITICAL,
            title=f"Disk limits {result.outcome.upper()}: {requested}",
            body=f"{result.error or 'unknown'}\n"
                 + ("Proxmox applied nothing." if result.outcome == "failed"
                    else f"The change may have landed; check the disk's Bandwidth tab. Operation: {row_id}.")
                 + "\nNo auto-retry.",
        ))

    return {
        "ok": result.outcome in ("applied", "pending"),
        "action": "set_disk_limits",
        "outcome": result.outcome,
        "stage": "executed" if result.attempted else "refused",
        "disk": disk,
        "requested": request_text,
        "before": result.before,
        "after": result.after,
        "error": result.error,
        "ledger_marked": marked,
        "operation_id": row_id if result.attempted else "",
    }


async def run_provisioning_flow(
    config: GuardianConfig,
    request: ProvisionRequest,
    adapter: ProvisioningAdapter,
    dispatcher: AlertDispatcher,
    ledger: ProvisioningLedger,
) -> dict:
    """Genesis-DOWN approval path: getUpdates gate → shared execute core.

    Used ONLY when the main Genesis bot is not polling (container down/dead) —
    otherwise getUpdates 409s against it. When Genesis is UP the CONTAINER owns
    approval (outreach) and calls :func:`execute_provisioning_action` via the
    host gateway verb.
    """
    pc = config.provisioning

    # 1-2. Capacity + due-diligence gate — fail ⇒ refuse + alert, NEVER propose.
    cap = await adapter.get_capacity()
    backup_age = await adapter.newest_backup_age_days()
    try:
        grow_count = ledger.actions_in_window(action_prefix="grow_")
        if pending := ledger.pending_dispatch("grow_"):
            await dispatcher.send(Alert(
                severity=AlertSeverity.CRITICAL,
                title="Disk grow requires reconciliation",
                body=f"Operation {pending['row_id']} may have reached the provider. "
                     "Check the provider and reconcile the operation before requesting another grow.",
            ))
            return _pending_refusal(pending)
    except LedgerUnavailable as exc:
        return await _ledger_refusal(dispatcher, str(exc))
    report = _evaluate(request, cap, config, grow_count, backup_age)

    if not report.passed:
        body = "Due-diligence gate failed:\n" + "\n".join(report.as_lines())
        if "recent backup" in report.failed_names():
            # Deliberate, audited escape hatch — named, not hidden. This path
            # runs when Genesis is DOWN (host likely degraded); an hour-scale
            # vzdump is NOT chained here in that state.
            body += (
                "\nBackup is stale/unknown. Take one from Genesis when it is "
                "up (provision vzdump), or for THIS emergency only: gateway "
                "verb `configure-provisioning require_recent_backup=false` "
                "(audited; re-enable after)."
            )
        await dispatcher.send(Alert(
            severity=AlertSeverity.WARNING,
            title=f"Provisioning refused: {report.requested}",
            body=body,
        ))
        return {"ok": False, "stage": "refused_gate", "requested": report.requested,
                "checks": report.as_lines(),
                "failed_checks": report.failed_names()}

    # 3. No channel ⇒ we cannot obtain approval ⇒ never mutate.
    channel = _find_telegram_channel(dispatcher)
    if channel is None:
        await dispatcher.send(Alert(
            severity=AlertSeverity.WARNING,
            title=f"Provisioning not executed: {report.requested}",
            body="No Telegram channel configured — cannot obtain approval; refusing.",
        ))
        return {"ok": False, "stage": "no_channel", "requested": report.requested}

    # 4. Propose + block for approval (getUpdates).
    msg_id = await channel.send_gate(_proposal_html(request, report))
    if not msg_id:
        return {"ok": False, "stage": "no_channel", "requested": report.requested,
                "error": "failed to send proposal"}
    try:
        kw = await _wait_for_provision_reply(channel, dispatcher, msg_id, pc.approval_timeout_s)
    finally:
        await channel.close_gate(msg_id)  # no buttons left once nothing reads them
    if kw != "APPROVE":
        stage = "denied" if kw == "DENY" else "timeout"
        await dispatcher.send(Alert(
            severity=AlertSeverity.INFO if kw == "DENY" else AlertSeverity.WARNING,
            title=f"Provisioning {stage}: {report.requested}",
            body=("Denied by user." if kw == "DENY"
                  else f"No reply within {pc.approval_timeout_s}s — not executed."),
        ))
        return {"ok": False, "stage": stage, "requested": report.requested}

    # 5. Approved → hand to the shared execute core (fresh re-check inside).
    return await execute_provisioning_action(
        config, request, adapter, dispatcher, ledger,
    )


async def maybe_propose_pool_grow(
    config: GuardianConfig,
    adapter: ProvisioningAdapter,
    dispatcher: AlertDispatcher,
    ledger: ProvisioningLedger,
) -> dict | None:
    """Autonomous path (pool TIER_CRIT): PROPOSE a disk grow, damped by
    min_repropose_hours. Never executes without the same APPROVE gate."""
    pc = config.provisioning
    hrs = ledger.hours_since_last_proposal("pool_grow")
    if hrs is not None and hrs < pc.min_repropose_hours:
        logger.info(
            "pool-grow proposal damped (%.1fh since last, min %dh)",
            hrs, pc.min_repropose_hours,
        )
        return None
    ledger.mark_proposed("pool_grow")  # damp even if the flow blocks/fails
    request = ProvisionRequest(
        kind="disk", disk=pc.target_disk, add_gib=pc.max_disk_step_gib,
        absorb_after=True, origin="autonomous (pool critical)",
    )
    return await run_provisioning_flow(config, request, adapter, dispatcher, ledger)


def _vzdump_in_flight_upid(config: GuardianConfig, ledger: ProvisioningLedger) -> str:
    """The UPID of a still-latched backup, or "".

    Latch = the latest vzdump ledger entry is unverified, HAS a upid (an entry
    without one is a failed start — nothing to resume, must never latch), is
    NOT yet resolved (a terminal-failed row carries ``resolved_ts`` while
    staying ``verified: false`` — the task is over, so it must not latch), and
    legacy rows cease to latch at the configured wall bound. Durable intents
    continue to hold until a terminal result or operator reconciliation.
    """
    entry = ledger.latest_backup()
    if (not entry or entry.get("verified") or entry.get("resolved_ts")
            or not entry.get("upid")):
        return ""
    if entry.get("dispatch_pending"):
        return str(entry["upid"])
    try:
        started = datetime.fromisoformat(str(entry.get("ts")))
    except (TypeError, ValueError):
        return ""
    age_s = (datetime.now(UTC) - started).total_seconds()
    if age_s >= config.provisioning.vzdump_timeout_s:
        return ""
    return str(entry.get("upid"))


@_serialize_dispatch("vzdump")
async def execute_vzdump_start(
    config: GuardianConfig,
    adapter: ProvisioningAdapter,
    dispatcher: AlertDispatcher,
    ledger: ProvisioningLedger,
) -> dict:
    """START an ALREADY-APPROVED vzdump (phase 1 of 2). No approval gate here.

    Mirrors :func:`execute_provisioning_action`'s execute-only contract: fresh
    gate re-check → record intent → launch once → record the task handle.
    The row counts towards the rate cap and supports restart recovery.
    Returns immediately with the UPID; verification is
    :func:`verify_vzdump_step`, driven on the caller's cadence.
    """
    cap = await adapter.get_capacity()
    try:
        backup_count = ledger.actions_in_window(action_prefix="vzdump")
        in_flight_upid = _vzdump_in_flight_upid(config, ledger)
    except LedgerUnavailable as exc:
        return await _ledger_refusal(dispatcher, str(exc))
    report = evaluate_vzdump(cap, config.provisioning, backup_count, in_flight_upid=in_flight_upid)
    if not report.passed:
        await dispatcher.send(Alert(
            severity=AlertSeverity.WARNING,
            title=f"Backup aborted before start: {report.requested}",
            body="Due-diligence re-check failed at start time:\n"
                 + "\n".join(report.as_lines()),
        ))
        return {"ok": False, "stage": "recheck_failed", "requested": report.requested,
                "checks": report.as_lines(),
                "failed_checks": report.failed_names()}

    row_id = uuid.uuid4().hex

    def before_post(requested: str) -> None:
        if not ledger.record_action(
            "vzdump", requested, False, False, outcome="unverified",
            row_id=row_id, dispatch_pending=True,
        ):
            raise LedgerUnavailable("Could not record backup intent before dispatch.")

    res = await adapter.vzdump_start(before_post)
    outcome = "unverified"
    if res.ok:
        outcome = "started"
    elif res.definitely_refused:
        outcome = "failed"
    if res.attempted and not ledger.finish_dispatch(
        row_id, outcome=outcome, ok=res.ok, verified=False, upid=res.upid,
    ):
        return {
            **await _ledger_refusal(
                dispatcher, "Could not record the backup start. Check the provider before retrying.",
            ),
            "upid": res.upid,
            "operation_id": row_id,
        }
    if not res.ok:
        await dispatcher.send(Alert(
            severity=AlertSeverity.CRITICAL,
            title=f"Backup start FAILED: {res.requested}",
            body=f"{res.error or 'unknown'}\nNo auto-retry — manual check needed."
                 + (f"\nOperation: {row_id}" if res.attempted else ""),
        ))
        stage = "reconciliation_required" if res.attempted and not res.definitely_refused else "start_failed"
        return {"ok": False, "stage": stage, "requested": res.requested,
                "error": res.error, "operation_id": row_id if res.attempted else ""}
    logger.info("vzdump started: %s (%s)", res.requested, res.upid)
    return {"ok": True, "stage": "started", "requested": res.requested,
            "upid": res.upid, "operation_id": row_id}


async def verify_vzdump_step(
    config: GuardianConfig,
    adapter: ProvisioningAdapter,
    dispatcher: AlertDispatcher,
    ledger: ProvisioningLedger,
    upid: str = "",
) -> dict:
    """One verification probe for a started vzdump (phase 2 of 2).

    No ``upid`` = resume the latest unverified ledger entry (restart-safe: a
    new process can pick up an in-flight backup with zero extra state). The
    result's ``state`` is the caller's contract — running/unknown are
    TRANSIENT (retry to the wall bound), only ``failed`` is terminal;
    ``ok`` only means "this probe reached a usable answer".

    On ``verified``: flip the start row, rotate (prune to keep-last), alert.
    On ``failed``: flip the row terminally, alert CRITICAL. Never auto-retries
    the backup itself.
    """
    if not upid:
        try:
            entry = ledger.latest_backup()
        except LedgerUnavailable as exc:
            return await _ledger_refusal(dispatcher, str(exc))
        if not entry or entry.get("verified") or not entry.get("upid"):
            return {"ok": False, "stage": "no_backup_in_flight",
                    "error": "no unverified backup with a task handle in the ledger"}
        upid = str(entry["upid"])

    status = await adapter.vzdump_status(upid)

    if status.state in ("verified", "failed") and not ledger.mark_latest_backup_verified(
        upid, ok=status.state == "verified",
    ):
        return {
            **await _ledger_refusal(dispatcher, "Could not record the backup task result."),
            "upid": upid,
        }

    if status.state == "verified":
        prune_ok, prune_detail = await adapter.prune_backups()
        await dispatcher.send(Alert(
            severity=AlertSeverity.INFO,
            title="Backup verified",
            body=(f"{status.volid or 'backup'} is on the datastore "
                  f"(age {status.age_days:.2f}d).\n"
                  f"Rotation: {'ok' if prune_ok else 'FAILED'} — {prune_detail}"
                  if status.age_days is not None else
                  f"{status.volid or 'backup'} is on the datastore.\n"
                  f"Rotation: {'ok' if prune_ok else 'FAILED'} — {prune_detail}"),
        ))
        return {"ok": True, "stage": "verified", "state": "verified",
                "upid": upid, "volid": status.volid,
                "prune_ok": prune_ok, "prune": prune_detail}

    if status.state == "failed":
        await dispatcher.send(Alert(
            severity=AlertSeverity.CRITICAL,
            title="Backup task FAILED",
            body=f"{upid}\n{status.detail}\nNo auto-retry — manual check needed.",
        ))
        return {"ok": False, "stage": "task_failed", "state": "failed",
                "upid": upid, "error": status.detail}

    # running / unknown — transient by contract; no ledger change, no alert.
    return {"ok": True, "stage": "pending", "state": status.state,
            "upid": upid, "detail": status.detail}
