"""CLI approval gate for autonomous dispatch.

Manual-approval state machine: request → pending → approved/rejected.
Handles Telegram inline-button approvals, quote-reply resolution,
batch-approve, and re-ask cadence.

MANDATORY SUBSYSTEM — NON-NEGOTIABLE. This gate is the hard trust boundary that
requires explicit user approval before any autonomous background Claude Code
session runs. It must never be removed, bypassed, auto-approved, or
default-disabled — see the standing directive on ``AutonomousCliPolicy``
(cli_policy.py), CLAUDE.md ("## Traps"), and CC memory ``cli_gate_not_negotiable``.
Fix approval friction AROUND the gate (invalidation lifecycle, re-ask cadence,
approval-key stability), never by loosening it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from genesis.autonomy.cli_policy import load_autonomous_cli_policy
from genesis.cc.types import CCInvocation

# Canonical vocabulary — shared with the Telegram bare-text path and the
# ego proposal parser so the three surfaces can never drift again.
from genesis.util.approval_words import (
    APPROVE_TOKENS as _APPROVE_WORDS,
)
from genesis.util.approval_words import (
    REJECT_TOKENS as _REJECT_WORDS,
)

logger = logging.getLogger(__name__)


def _json_loads(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _context_dump(data: dict[str, Any]) -> str:
    return json.dumps(data, sort_keys=True)


def _voice_action_label(req: dict[str, Any]) -> str:
    """A short, speakable label for a pending approval (voice read-back)."""
    desc = str(req.get("description") or "").strip()
    if desc:
        return desc[:120]
    ctx = _json_loads(req.get("context"))
    label = ctx.get("action_label") or req.get("action_type") or "a pending action"
    return str(label)[:120]


def _approval_key(
    *,
    subsystem: str,
    policy_id: str,
    action_label: str,
    invocation: CCInvocation | None = None,
    extra: dict[str, Any] | None = None,
) -> str:
    payload: dict[str, Any] = {
        "subsystem": subsystem,
        "policy_id": policy_id,
        "action_label": action_label,
    }
    if invocation is not None:
        payload["prompt"] = invocation.prompt
        payload["model"] = str(invocation.model)
        payload["effort"] = str(invocation.effort)
        payload["system_prompt"] = invocation.system_prompt or ""
        payload["working_dir"] = invocation.working_dir or ""
    if extra:
        payload["extra"] = extra
    raw = json.dumps(payload, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _reply_decision(reply_text: str) -> str | None:
    import re

    text = (reply_text or "").strip().lower()
    if not text:
        return None
    first = re.sub(r"[^\w]", "", text.split()[0])
    if not first:
        return None
    if first in _APPROVE_WORDS:
        return "approved"
    if first in _REJECT_WORDS:
        return "rejected"
    return None


async def _is_timed_out(row: dict[str, Any], approval_manager: Any) -> bool:
    """Check if a pending approval has expired. Auto-resolves if so."""
    if str(row.get("status") or "") != "pending":
        return False
    timeout_at_str = row.get("timeout_at", "")
    if not timeout_at_str:
        return False
    try:
        timeout_dt = datetime.fromisoformat(timeout_at_str)
        if datetime.now(UTC) >= timeout_dt:
            await approval_manager.resolve(
                row["id"],
                status="expired",
                resolved_by="timeout_auto_expire",
            )
            logger.info("Auto-expired timed-out approval %s", row["id"])
            return True
    except (ValueError, TypeError):
        pass
    return False


# Sentinel approval types: each is approved on its own card only, never swept
# by "Approve all" and never offered the batch button.
SENTINEL_ACTION_TYPES = frozenset({"sentinel_dispatch", "sentinel_action"})

# Approval types that have their own consent surface, so no GENERIC path may
# resolve them: the per-item ``resolve_request`` (dashboard Approve, Telegram
# ``cli_approve`` and the ``cli_approve_all`` trigger row) and the quote-reply
# ``resolve_from_reply``, whose map ``hydrate_delivery_map`` never fills with
# them. Desktop control names its target window back to the owner, a card
# release is a tap on the one message that names the payment
# (payments/approval.py), and a blocked task's card offers only the choices its
# blocker allows (autonomy/task_unblock.py). Literals, because importing the
# owning modules here is heavy; a contract test pins them to those constants.
GENERIC_REFUSED_ACTION_TYPES = frozenset({
    "desktop_takeover_gate",  # desktop_gate.DESKTOP_GATE_ACTION_TYPE
    "task_unblock",  # task_unblock_config.TASK_UNBLOCK_ACTION_TYPE
    "payment_card_release",  # payments.approval.PAYMENT_APPROVAL_ACTION_TYPE
})


class AutonomousCliApprovalGate:
    """Manual-approval gate for autonomous CLI fallback dispatch."""

    # Approval types a voice "approve"/"reject" is allowed to resolve.
    _VOICE_GATED_TYPES = frozenset({
        "autonomous_cli_fallback",
        "sentinel_dispatch",
        "sentinel_action",
        "build_greenlight",
    })

    def __init__(
        self,
        *,
        runtime: Any,
        approval_manager: Any,
        policy_loader=load_autonomous_cli_policy,
    ) -> None:
        self._runtime = runtime
        self._approval_manager = approval_manager
        self._policy_loader = policy_loader
        self._delivery_to_request: dict[str, str] = {}
        self._approval_locks: dict[tuple[str, str], asyncio.Lock] = {}

    async def hydrate_delivery_map(self, db) -> int:
        """Rebuild _delivery_to_request from pending approvals in DB.

        Call at startup to restore quote-reply resolution after restart.
        Returns number of mappings restored.
        """
        from genesis.db.crud import approval_requests

        pending = await approval_requests.list_pending(db)
        count = 0
        for row in pending:
            request_id = row.get("id")
            context_raw = row.get("context")
            if not request_id or not context_raw:
                continue
            # A quote-reply must never resolve a type with its own consent
            # surface (a blocked task's card carries a delivery_id).
            if row.get("action_type") in GENERIC_REFUSED_ACTION_TYPES:
                continue
            context = _json_loads(context_raw)
            delivery_id = context.get("delivery_id")
            if delivery_id:
                self._delivery_to_request[str(delivery_id)] = request_id
                count += 1
        if count:
            logger.info(
                "Hydrated delivery-to-request map: %d pending approvals", count,
            )
        return count

    def _policy(self):
        return self._policy_loader()

    @property
    def approval_manager(self) -> Any:
        """Public accessor for the underlying ApprovalManager.

        Exposed so callers (specifically the inbox resume pass) can
        look up approval rows by id without reaching into the private
        ``_approval_manager`` attribute.  Using the public property
        means wrappers / test doubles that only mirror public API
        still work without silent fall-through.
        """
        return self._approval_manager

    async def ensure_approval(
        self,
        *,
        subsystem: str,
        policy_id: str,
        action_label: str,
        invocation: CCInvocation | None = None,
        api_call_site_id: str | None = None,
        api_error: str | None = None,
        extra_context: dict[str, Any] | None = None,
        action_type: str = "autonomous_cli_fallback",
    ) -> tuple[str, str | None, str]:
        """Return ``(status, request_id, reason)`` for CLI fallback.

        Status is one of: ``approved``, ``pending``, ``rejected``.

        For sentinel approvals, pass ``action_type="sentinel_dispatch"``
        or ``"sentinel_action"`` and include sentinel-specific details
        in ``extra_context``.
        """
        policy = self._policy()
        if not policy.manual_approval_required:
            # NON-NEGOTIABLE GATE: reachable ONLY when a config/test explicitly
            # sets manual_approval_required=False. The shipped default is True
            # and must stay True — never flip the default, and never add a code
            # path that reaches this branch implicitly. See AutonomousCliPolicy
            # (cli_policy.py) and CC memory `cli_gate_not_negotiable`.
            #
            # Clear any LEFTOVER pending row for THIS exact site (raised while
            # the gate was on): with the gate off it will never be delivered to
            # or resolved by the user, and the pre-flights (`_approval_pending`,
            # `find_site_pending`) now ignore it — so without this it would sit
            # pending forever, showing a stale "action required" on the
            # dashboard. Scoped strictly to this action_type + (subsystem,
            # policy_id); never touches email-gate / contributor-issue rows.
            # Best-effort — a cleanup failure must never block dispatch.
            await self._cancel_stale_site_approvals(
                subsystem=subsystem, policy_id=policy_id, action_type=action_type,
            )
            return ("approved", None, "manual approval disabled by config")

        # Serialize per (subsystem, policy_id) — prevents duplicate rows
        # from truly concurrent callers.
        lock_key = (subsystem, policy_id)
        if lock_key not in self._approval_locks:
            self._approval_locks[lock_key] = asyncio.Lock()
        async with self._approval_locks[lock_key]:
            return await self._ensure_approval_locked(
                subsystem=subsystem, policy_id=policy_id,
                action_label=action_label, invocation=invocation,
                api_call_site_id=api_call_site_id, api_error=api_error,
                extra_context=extra_context, action_type=action_type,
            )

    async def _ensure_approval_locked(
        self,
        *,
        subsystem: str,
        policy_id: str,
        action_label: str,
        invocation: CCInvocation | None = None,
        api_call_site_id: str | None = None,
        api_error: str | None = None,
        extra_context: dict[str, Any] | None = None,
        action_type: str = "autonomous_cli_fallback",
    ) -> tuple[str, str | None, str]:
        """Inner approval logic, called under per-site lock."""
        policy = self._policy()
        approval_key = _approval_key(
            subsystem=subsystem,
            policy_id=policy_id,
            action_label=action_label,
            invocation=invocation,
            extra=extra_context,
        )

        existing = await self._find_existing(
            approval_key, subsystem=subsystem, policy_id=policy_id,
            action_type=action_type,
        )
        if existing is not None:
            status = str(existing.get("status") or "pending")
            request_id = str(existing["id"])
            context = _json_loads(existing.get("context"))
            delivery_id = context.get("delivery_id")
            if delivery_id:
                self._delivery_to_request[str(delivery_id)] = request_id
            if status == "approved":
                logger.info(
                    "%s pre-approved for %s (%s)",
                    action_type, policy_id, request_id,
                )
                return ("approved", request_id, "existing approval found")
            if status == "rejected":
                logger.info(
                    "%s previously rejected for %s (%s)",
                    action_type, policy_id, request_id,
                )
                return ("rejected", request_id, "existing rejection found")

            resent = await self._maybe_resend(
                request_id=request_id,
                context=context,
                subsystem=subsystem,
                policy_id=policy_id,
                action_label=action_label,
                invocation=invocation,
                api_error=api_error,
            )
            if resent:
                return ("pending", request_id, "approval pending; reminder sent")
            return ("pending", request_id, "approval pending")

        description = (
            f"Approve {action_label}?"
            if action_type.startswith("sentinel_")
            else f"Approve Claude Code session for {action_label}?"
        )
        context = {
            "kind": "autonomous_cli_fallback",
            "approval_key": approval_key,
            "subsystem": subsystem,
            "policy_id": policy_id,
            "action_label": action_label,
            "action_type": action_type,
            "api_call_site_id": api_call_site_id,
            "api_error": api_error,
            "model": str(invocation.model) if invocation else None,
            "effort": str(invocation.effort) if invocation else None,
            "channel": policy.approval_channel,
            "delivery_id": None,
            "last_sent_at": None,
            "next_reask_at": None,
        }
        if extra_context:
            context["extra"] = extra_context

        request_id = await self._approval_manager.request_approval(
            action_type=action_type,
            action_class="costly_reversible",
            description=description,
            context=_context_dump(context),
            timeout_seconds=None,
        )

        await self._send_request(
            request_id=request_id,
            context=context,
            action_label=action_label,
            invocation=invocation,
            api_error=api_error,
        )
        return ("pending", request_id, "approval requested")

    async def resolve_from_reply(self, delivery_id: str, reply_text: str) -> bool:
        """Resolve an approval from a Telegram quote-reply to a specific
        message.

        Legacy fallback for users who formally quote-reply to a specific
        approval message.  The primary UX is inline ✅ buttons, and the
        secondary UX is a bare "approve"/"reject" text in the Approvals
        topic (handled separately in the Telegram handler, resolving the
        most recent pending request).  This path stays for the minority
        case of quote-reply to a specific historic message.

        IMPORTANT: single-reply *no longer* auto-batches.  If the user
        wants to approve multiple queued requests at once, they use the
        explicit "✅✅ Approve all N pending" inline button.  Silent
        batch-approve from a single reply was surprising and made it
        impossible to approve one-out-of-many.
        """
        request_id = self._delivery_to_request.get(str(delivery_id))
        if request_id is None:
            return False
        decision = _reply_decision(reply_text)
        if decision is None:
            return False
        row = await self.get_request(request_id)
        if row is not None and row.get("action_type") in GENERIC_REFUSED_ACTION_TYPES:
            logger.warning(
                "Refusing to resolve %s approval %s from a quote-reply: this "
                "type has its own consent surface",
                row.get("action_type"), request_id,
            )
            return False
        ok = await self._approval_manager.resolve(
            request_id,
            status=decision,
            resolved_by=f"{self._policy().approval_channel}:reply",
        )
        if ok:
            logger.info(
                "Resolved autonomous CLI approval %s as %s via %s reply",
                request_id, decision, self._policy().approval_channel,
            )
        return ok

    async def resolve_most_recent_pending(
        self, *, decision: str, resolved_by: str,
    ) -> str | None:
        """Resolve the most-recent pending autonomous_cli_fallback approval.

        Used by the Telegram "bare approve/reject in Approvals topic"
        handler so the user can type "approve" without having to quote-
        reply to a specific message.  Returns the resolved request_id,
        or ``None`` if no pending request exists.

        Only considers ``action_type == 'autonomous_cli_fallback'`` so
        unrelated approval requests (ego, modules, etc.) are not
        accidentally touched.
        """
        if decision not in ("approved", "rejected"):
            logger.warning(
                "resolve_most_recent_pending called with invalid decision "
                "%r (expected 'approved' or 'rejected') — no-op",
                decision,
            )
            return None
        pending = await self._approval_manager.get_pending()
        # Most recent first (get_pending returns ordered by created_at ASC)
        candidates = [
            req for req in pending
            if req.get("action_type") == "autonomous_cli_fallback"
        ]
        if not candidates:
            return None
        most_recent = candidates[-1]
        request_id = str(most_recent["id"])
        ok = await self._approval_manager.resolve(
            request_id, status=decision, resolved_by=resolved_by,
        )
        if ok:
            logger.info(
                "Resolved most-recent autonomous CLI approval %s as %s via %s",
                request_id, decision, resolved_by,
            )
            return request_id
        return None

    async def pending_voice_actions(self) -> list[dict[str, str]]:
        """Voice-gated pending approvals, oldest->newest.

        Each item is ``{id, action_type, label}`` where *label* is a short
        spoken-readback string.  Used to disambiguate when more than one
        approval is pending and to let the caller read back what it resolved.
        """
        pending = await self._approval_manager.get_pending()
        return [
            {
                "id": str(req["id"]),
                "action_type": str(req.get("action_type") or ""),
                "label": _voice_action_label(req),
            }
            for req in pending
            if req.get("action_type") in self._VOICE_GATED_TYPES
        ]

    async def resolve_pending_voice(
        self,
        *,
        decision: str,
        resolved_by: str,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Resolve a voice-gated pending approval, bound to a NAMED action.

        Returns a structured result so the voice layer can read back what it
        did and ask the user to disambiguate when needed:

        - ``{"status": "resolved", "request_id": id, "label": label}``
        - ``{"status": "none"}``        -- nothing pending
        - ``{"status": "not_found"}``   -- *request_id* isn't a pending voice-gated request
        - ``{"status": "ambiguous", "candidates": [{id, label}, ...]}``
          -- more than one pending and no *request_id* given
        - ``{"status": "invalid_decision"}``

        When *request_id* is None this resolves ONLY when exactly one
        voice-gated approval is pending.  With several pending it refuses to
        guess -- the previous behaviour silently resolved the most-recent one,
        which could be the wrong action.
        """
        if decision not in ("approved", "rejected"):
            logger.warning("resolve_pending_voice: invalid decision %r", decision)
            return {"status": "invalid_decision"}

        candidates = await self.pending_voice_actions()
        if not candidates:
            return {"status": "none"}

        if request_id is not None:
            target = next(
                (c for c in candidates if c["id"] == str(request_id)), None,
            )
            if target is None:
                return {"status": "not_found"}
        elif len(candidates) == 1:
            target = candidates[0]
        else:
            return {"status": "ambiguous", "candidates": candidates}

        ok = await self._approval_manager.resolve(
            target["id"], status=decision, resolved_by=resolved_by,
        )
        if not ok:
            return {"status": "not_found"}
        logger.info(
            "Resolved voice approval %s (%s) as %s via %s",
            target["id"], target["action_type"], decision, resolved_by,
        )
        return {
            "status": "resolved",
            "request_id": target["id"],
            "label": target["label"],
        }

    async def approve_all_pending(self, *, resolved_by: str) -> int:
        """Approve every pending approval request.  Returns count approved.

        Per-item-only action types are EXCLUDED from the batch sweep — each is
        an independent, irreversible external decision that must be approved
        individually, never swept by a single "approve all" click (dashboard
        button OR Telegram ``cli_approve_all``, which both funnel here):

        - WS-8 email capability-gate holds (each held email is one send).
        - Contributor Work-Log issue holds (each is one public-repo post).
        - Desktop-takeover holds AND session grants. This one is the sharpest:
          the sweep has no action-type allowlist, so without the exclusion a
          single "Approve all" tap — from the dashboard button or Telegram
          ``cli_approve_all`` — would hand Genesis control of the operator's
          keyboard and mouse alongside whatever the owner actually meant to
          approve. Desktop authority is never granted in a batch.
        - Blocked-task unblocks. Each answers ONE specific blocker question on
          ONE task; a blanket tap would release every blocked task at once, and
          the card cannot say what question it is answering. Registered here
          when the type was minted rather than when a producer lands, because
          this set is a DENYLIST with no allowlist — an unregistered type is
          swept BY DEFAULT, so "add it later" is a gap that opens silently.
        - Work-board promotions. Each turns ONE private record into a public
          issue; the drain also refuses a non-human resolver, but a sweep's
          resolver IS human, so only this exclusion keeps them per-item.
        - Card releases. Approval is a Telegram tap on the one message that
          names the payment (``payments/approval.py``), never a row here.
        - Sentinel dispatches and actions. A ``sentinel_dispatch`` row starts
          a remediation session and a ``sentinel_action`` row runs the shell
          commands it proposed; each is approved on its own card, which names
          the problem and the commands, never by a tap on another card.
        """
        from genesis.autonomy.contributor_worklog_config import (
            CONTRIBUTOR_ISSUE_ACTION_TYPE,
        )
        from genesis.autonomy.desktop_gate import DESKTOP_GATE_ACTION_TYPE
        from genesis.autonomy.email_gate import EMAIL_GATE_ACTION_TYPE
        from genesis.autonomy.task_unblock_config import TASK_UNBLOCK_ACTION_TYPE
        from genesis.board.promotion import BOARD_PROMOTION_ACTION_TYPE
        from genesis.payments.approval import PAYMENT_APPROVAL_ACTION_TYPE

        excluded = {
            PAYMENT_APPROVAL_ACTION_TYPE,
            EMAIL_GATE_ACTION_TYPE,
            CONTRIBUTOR_ISSUE_ACTION_TYPE,
            DESKTOP_GATE_ACTION_TYPE,
            TASK_UNBLOCK_ACTION_TYPE,
            BOARD_PROMOTION_ACTION_TYPE,
            *SENTINEL_ACTION_TYPES,
        }
        pending = await self._approval_manager.get_pending()
        count = 0
        for req in pending:
            if req.get("action_type") in excluded:
                continue
            ok = await self._approval_manager.resolve(
                req["id"], status="approved", resolved_by=resolved_by,
            )
            if ok:
                count += 1
        return count

    async def resolve_request(
        self, request_id: str, *, decision: str, resolved_by: str,
    ) -> bool:
        """Resolve one named approval — the generic per-item path.

        Desktop-takeover rows are REFUSED here. This is the funnel for the
        dashboard's per-item Approve button, Telegram ``cli_approve``, and the
        ``cli_approve_all`` button's own trigger row — that last one resolves
        directly, sidestepping ``approve_all_pending``'s exclusion set, so the
        exclusion has to exist at both. Handing over the operator's keyboard
        must come from the purpose-built consent path that names the target
        window back to them, never from a generic "approve this id" button
        whose card cannot say what it is granting.
        """
        # Excluding a type from approve_all_pending is not enough on its own.
        # A `cli_approve_all:<request_id>` callback resolves the TRIGGERING row
        # through THIS path first, and only then runs the filtered sweep -- so a
        # type the sweep skips is still approved when it is the row that
        # triggered the sweep. The exclusion has to exist at both ends, which is
        # why desktop is already here.
        row = await self.get_request(request_id)
        if row is not None and row.get("action_type") in GENERIC_REFUSED_ACTION_TYPES:
            logger.warning(
                "Refusing to resolve %s approval %s via the generic per-item "
                "path (%s) — this type has its own consent surface",
                row.get("action_type"), request_id, resolved_by,
            )
            return False
        return await self._approval_manager.resolve(
            request_id, status=decision, resolved_by=resolved_by,
        )

    async def _find_existing(
        self, approval_key: str,
        *,
        subsystem: str | None = None,
        policy_id: str | None = None,
        action_type: str = "autonomous_cli_fallback",
    ) -> dict[str, Any] | None:
        """Find an existing approval request that matches this call.

        Primary match: content-stable ``approval_key``. Skips resolved
        rows (rejected and consumed-approved) so each approval/rejection
        is instance-only — only pending or unconsumed-approved rows are
        reused for dedup.

        For recurring dispatches (ego cycles, inbox, reflections), callers
        set ``approval_key_stable=True`` on the dispatch request so the
        key is based on (subsystem, policy_id, action_label) only. This
        ensures one pending request per call site, and one approval
        authorizes exactly one dispatch.

        Race-safety fallback (sentinel only): if no approval_key match
        and the caller provided ``subsystem``/``policy_id``, match any
        *pending* row for the same site.  Skipped for
        ``autonomous_cli_fallback`` — periodic ticks should use stable
        keys instead.
        """
        recent = await self._approval_manager.get_recent(limit=200)
        # Pass 1: exact content-key match.
        for row in recent:
            context = _json_loads(row.get("context"))
            if (
                context.get("kind") == "autonomous_cli_fallback"
                and context.get("approval_key") == approval_key
            ):
                # Each approval/rejection is instance-only — skip resolved rows.
                status_str = str(row.get("status") or "")
                if status_str == "rejected":
                    continue
                if status_str in ("cancelled", "expired"):
                    continue
                if status_str == "approved" and row.get("consumed_at"):
                    continue
                # Timeout guard: auto-expire pending requests past timeout_at.
                if status_str == "pending" and await _is_timed_out(
                    row, self._approval_manager,
                ):
                    continue
                # Staleness guard: don't recycle approvals resolved >24h ago.
                # Prevents historical backlogs from silently bypassing the gate.
                if status_str == "approved":
                    resolved_at_str = row.get("resolved_at", "")
                    if resolved_at_str:
                        try:
                            resolved_dt = datetime.fromisoformat(resolved_at_str)
                            age_hours = (datetime.now(UTC) - resolved_dt).total_seconds() / 3600
                            if age_hours > 24:
                                continue
                        except (ValueError, TypeError):
                            pass
                return row
        # Pass 2: race-safety fallback — pending rows for the same site.
        # Sentinel retains this because alarm-based triggers should dedup.
        if (
            subsystem is not None
            and policy_id is not None
            and action_type != "autonomous_cli_fallback"
        ):
            for row in recent:
                if str(row.get("status") or "") != "pending":
                    continue
                if await _is_timed_out(row, self._approval_manager):
                    continue
                context = _json_loads(row.get("context"))
                if (
                    context.get("kind") == "autonomous_cli_fallback"
                    and context.get("subsystem") == subsystem
                    and context.get("policy_id") == policy_id
                ):
                    return row
        return None

    async def find_site_pending(
        self, *, subsystem: str, policy_id: str,
    ) -> dict[str, Any] | None:
        """Return the pending autonomous_cli_fallback approval for this
        call site, or ``None`` if nothing is pending.

        Used by callers to skip scheduling work while the call site is
        gated on an approval.  Correctness invariant: the returned row
        has ``status == 'pending'`` AND its context has matching
        ``subsystem`` and ``policy_id``.  Approved/rejected rows are
        *not* returned — their state has already been resolved and the
        caller should dispatch normally (which will hit ``ensure_approval``
        and get the resolved status).

        Policy-aware: when ``manual_approval_required`` is False (the user's
        sovereign gate-off choice), the authoritative gate auto-approves and
        creates NO new pending row. A LEFTOVER pending row (raised while the
        gate was on) must not keep the caller parked, so report nothing pending
        - the caller dispatches, and ``ensure_approval`` clears the stale row.
        Does NOT weaken the gate: the default stays True; with the gate on the
        pending-row scan below is unchanged.
        """
        try:
            gate_off = not self._policy().manual_approval_required
        except Exception:
            # Fail-safe toward the mandatory gate: a policy-read error keeps the
            # gate-on pending-row scan (never silently skips a real block). Log
            # it so a persistent policy misconfiguration is not invisible.
            logger.debug(
                "find_site_pending: policy read failed; keeping gate-on scan",
                exc_info=True,
            )
            gate_off = False
        if gate_off:
            return None
        pending = await self._approval_manager.get_pending()
        for row in pending:
            if row.get("action_type") != "autonomous_cli_fallback":
                continue
            if await _is_timed_out(row, self._approval_manager):
                continue
            context = _json_loads(row.get("context"))
            if (
                context.get("subsystem") == subsystem
                and context.get("policy_id") == policy_id
            ):
                return row
        return None

    async def _cancel_stale_site_approvals(
        self, *, subsystem: str, policy_id: str, action_type: str,
    ) -> int:
        """Cancel pending approvals for one call site (gate-off cleanup).

        Scoped strictly to rows whose ``action_type`` AND context
        ``(subsystem, policy_id)`` match this site, so a per-item type that is
        deliberately excluded from batch-approve (email gate, contributor
        issue) is never swept here either. Best-effort: returns the count
        cancelled and never raises into the dispatch path.
        """
        cancelled = 0
        try:
            pending = await self._approval_manager.get_pending()
        except Exception:
            logger.warning(
                "gate-off cleanup: get_pending failed for %s/%s",
                subsystem, policy_id, exc_info=True,
            )
            return 0
        for row in pending:
            if row.get("action_type") != action_type:
                continue
            context = _json_loads(row.get("context"))
            if (
                context.get("subsystem") != subsystem
                or context.get("policy_id") != policy_id
            ):
                continue
            try:
                ok = await self._approval_manager.resolve(
                    str(row["id"]),
                    status="cancelled",
                    resolved_by="approval_gate_disabled",
                )
                if ok:
                    cancelled += 1
            except Exception:
                logger.warning(
                    "gate-off cleanup: failed to cancel approval %s",
                    row.get("id"), exc_info=True,
                )
        if cancelled:
            logger.info(
                "Gate off: cancelled %d stale pending approval(s) for %s/%s",
                cancelled, subsystem, policy_id,
            )
        return cancelled

    async def find_recently_approved(
        self, *, subsystem: str, policy_id: str,
    ) -> dict[str, Any] | None:
        """Find an approved-but-unconsumed request for this call site.

        Used by the resume mechanism: when a user approves a blocked action
        (via Telegram/dashboard), the next awareness tick can pick it up and
        dispatch the action without waiting for the original trigger to re-fire.
        """
        from genesis.db.crud import approval_requests as ar_crud

        return await ar_crud.find_approved_unconsumed(
            self._approval_manager._db,
            subsystem=subsystem, policy_id=policy_id,
        )

    async def get_request(self, request_id: str) -> dict[str, Any] | None:
        """Fetch one approval request row by id, or None if it doesn't exist.

        Used by the sentinel resume mechanism to converge a parked dispatch
        on the row's OBSERVED status (approved/rejected/expired/cancelled)
        instead of only scanning for approvals — a rejection that is never
        delivered leaves the Sentinel parked forever.
        """
        from genesis.db.crud import approval_requests as ar_crud

        return await ar_crud.get_by_id(self._approval_manager._db, request_id)

    async def mark_consumed(self, request_id: str) -> bool:
        """Mark an approved request as consumed (action dispatched).

        Atomic: returns False if already consumed (double-dispatch guard).
        """
        from datetime import UTC, datetime

        from genesis.db.crud import approval_requests as ar_crud

        return await ar_crud.mark_consumed(
            self._approval_manager._db, request_id,
            consumed_at=datetime.now(UTC).isoformat(),
        )

    async def get_pending_count(self) -> int:
        """Return the count of pending gated approvals a batch tap would approve.

        Used by ``_send_request`` for the "✅✅ Approve all N pending" label and
        the "N other approval(s) pending" line. Sentinel rows are left out: the
        batch sweep never approves them (``approve_all_pending``).
        """
        pending = await self._approval_manager.get_pending()
        return sum(
            1 for req in pending
            if req.get("action_type") in self._VOICE_GATED_TYPES
            and req.get("action_type") not in SENTINEL_ACTION_TYPES
        )

    async def _maybe_resend(
        self,
        *,
        request_id: str,
        context: dict[str, Any],
        subsystem: str,
        policy_id: str,
        action_label: str,
        invocation: CCInvocation | None,
        api_error: str | None,
    ) -> bool:
        # Delivery-failure recovery comes FIRST and applies to every policy
        # regardless of re-ask settings: while no successful delivery is on
        # record, retry the send each tick — the user never received the one
        # message they are entitled to. Once delivered, the re-ask policy
        # below governs.
        if context.get("delivery_id") is None:
            await self._send_request(
                request_id=request_id,
                context=context,
                action_label=action_label,
                invocation=invocation,
                api_error=api_error,
            )
            logger.info(
                "Retried undelivered approval request %s for %s/%s",
                request_id, subsystem, policy_id,
            )
            return True

        # Re-ask 0 = NEVER remind about a delivered pending request. Checked
        # BEFORE the stored next_reask_at so legacy rows written pre-deploy
        # (with an already-elapsed window) cannot resend once.
        if self._policy().reask_hours_for(policy_id) <= 0:
            return False

        next_reask_at = context.get("next_reask_at")
        if next_reask_at:
            try:
                next_dt = datetime.fromisoformat(str(next_reask_at))
                if next_dt > datetime.now(UTC):
                    return False
            except ValueError:
                pass
        await self._send_request(
            request_id=request_id,
            context=context,
            action_label=action_label,
            invocation=invocation,
            api_error=api_error,
        )
        logger.info(
            "Re-sent autonomous CLI approval request %s for %s/%s",
            request_id, subsystem, policy_id,
        )
        return True

    async def _send_request(
        self,
        *,
        request_id: str,
        context: dict[str, Any],
        action_label: str,
        invocation: CCInvocation | None,
        api_error: str | None,
    ) -> None:
        """Deliver an approval notification via the outreach pipeline.

        Routes through ``OutreachPipeline.submit_raw`` with
        ``OutreachCategory.APPROVAL``, so topic routing sends the message
        to the "Approvals" supergroup topic.  Attaches an inline keyboard:

        - One row with a single ✅ Approve button keyed to this
          ``request_id``.
        - A second row with "✅✅ Approve all N pending" whenever at least
          one approval is pending at send time (this one included), except
          on a Sentinel card (``SENTINEL_ACTION_TYPES``), which offers only
          its own Approve.

        Fire-and-forget: the dispatcher stores the request in
        ``approval_requests`` with ``status='pending'`` and relies on the
        caller's next tick to notice resolution via ``find_site_pending``
        / ``ensure_approval``.  Does NOT use ``submit_raw_and_wait``: a
        blocking wait loses the request when it times out or the server
        restarts.
        """
        delivery_id: str | None = None
        pipeline = getattr(self._runtime, "_outreach_pipeline", None)

        if pipeline is None:
            logger.error(
                "Approval request %s cannot be delivered: "
                "outreach pipeline unavailable; dashboard-only fallback",
                request_id,
            )
        else:
            try:
                pending_count = await self.get_pending_count()
            except Exception:
                logger.warning(
                    "Failed to count pending approvals for %s", request_id,
                    exc_info=True,
                )
                pending_count = 1

            message = self._format_message(
                request_id=request_id,
                action_label=action_label,
                invocation=invocation,
                api_error=api_error,
                pending_count=pending_count,
                action_type=context.get("action_type", "autonomous_cli_fallback"),
                extra_context=context.get("extra"),
            )

            keyboard: object | None = None
            try:
                from telegram import InlineKeyboardButton, InlineKeyboardMarkup

                rows = [[InlineKeyboardButton(
                    "✅ Approve",
                    callback_data=f"cli_approve:{request_id}",
                )]]
                if (
                    pending_count >= 1
                    and context.get("action_type") not in SENTINEL_ACTION_TYPES
                ):
                    btn_label = (
                        f"Approve all {pending_count} pending"
                        if pending_count > 1
                        else "Approve all pending"
                    )
                    rows.append([InlineKeyboardButton(
                        f"✅✅ {btn_label}",
                        callback_data=f"cli_approve_all:{request_id}",
                    )])
                keyboard = InlineKeyboardMarkup(rows)
            except ImportError:
                logger.warning(
                    "python-telegram-bot not installed; approval %s will "
                    "deliver without inline buttons",
                    request_id,
                )

            try:
                from genesis.outreach.types import (
                    OutreachCategory,
                    OutreachRequest,
                    OutreachStatus,
                )

                outreach_request = OutreachRequest(
                    category=OutreachCategory.APPROVAL,
                    topic=f"Approval: {action_label[:80]}",
                    context=message,
                    salience_score=1.0,
                    signal_type="cli_approval",
                    source_id=f"cli-approval:{request_id}",
                )
                result = await pipeline.submit_raw(
                    message, outreach_request, reply_markup=keyboard,
                )
                if result.status == OutreachStatus.DELIVERED and result.delivery_id:
                    delivery_id = str(result.delivery_id)
                    self._delivery_to_request[delivery_id] = request_id
                else:
                    logger.error(
                        "Approval request %s delivery did not complete "
                        "(status=%s, error=%s); dashboard-only fallback",
                        request_id, result.status, result.error,
                    )
            except Exception:
                logger.error(
                    "Failed to deliver approval request %s via outreach pipeline",
                    request_id, exc_info=True,
                )

        context["delivery_id"] = delivery_id
        if delivery_id is not None:
            now = datetime.now(UTC)
            context["last_sent_at"] = now.isoformat()
            # Per-policy re-ask interval; 0 = never remind → no next_reask_at
            # (and _maybe_resend independently short-circuits on reask 0, so a
            # legacy value here is harmless).
            reask_hours = self._policy().reask_hours_for(
                str(context.get("policy_id") or ""),
            )
            context["next_reask_at"] = (
                (now + timedelta(hours=reask_hours)).isoformat()
                if reask_hours > 0
                else None
            )
        await self._approval_manager.update_context(
            request_id, context=_context_dump(context),
        )

    @staticmethod
    def _format_message(
        *,
        request_id: str,
        action_label: str,
        invocation: CCInvocation | None,
        api_error: str | None,
        pending_count: int = 1,
        action_type: str = "autonomous_cli_fallback",
        extra_context: dict[str, Any] | None = None,
    ) -> str:
        extra = extra_context or {}

        # Sentinel-specific message formatting
        if action_type == "sentinel_dispatch":
            tier_label = extra.get("tier_label", "Unknown tier")
            trigger_source = extra.get("trigger_source", "unknown")
            trigger_reason = extra.get("trigger_reason", "")
            lines = [
                "<b>Sentinel Activation Request</b>",
                "",
                f"The Sentinel detected a <b>{tier_label}</b> fire alarm and "
                f"wants to investigate and fix the issue.",
                "",
                f"<b>Trigger:</b> {trigger_source}",
                f"<b>Reason:</b> {trigger_reason}",
                f"Request ID: <code>{request_id}</code>",
            ]
        elif action_type == "sentinel_action":
            diagnosis = extra.get("diagnosis", "")[:200]
            actions = extra.get("proposed_actions", [])
            action_lines = []
            for i, action in enumerate(actions[:5], 1):
                desc = action.get("description", "Unknown action")
                cmd = action.get("command", "")
                safe = "safe" if action.get("safe") else "potentially unsafe"
                action_lines.append(f"{i}. {desc}\n   <code>{cmd}</code> ({safe})")
            lines = [
                "<b>Sentinel Action Approval</b>",
                "",
                f"<b>Diagnosis:</b> {diagnosis}",
                "",
                "<b>Proposed actions:</b>",
                *action_lines,
                "",
                f"Request ID: <code>{request_id}</code>",
            ]
        elif action_type == "build_greenlight":
            title = extra.get("title") or action_label
            summary = extra.get("summary", "")
            steps_count = extra.get("steps_count")
            paths = extra.get("intended_paths") or []
            plan_path = extra.get("plan_path", "")
            lines = [
                "<b>🔨 Build Greenlight</b>",
                "",
                "Genesis wants to autonomously build this capability and open "
                "a <b>draft PR</b> (human review + merge always required):",
                "",
                f"<b>{title}</b>",
            ]
            if summary:
                lines.append(summary)
            scope_bits = []
            if steps_count:
                scope_bits.append(f"{steps_count} step(s)")
            if paths:
                shown = ", ".join(str(p) for p in paths[:4])
                if len(paths) > 4:
                    shown += f" (+{len(paths) - 4} more)"
                scope_bits.append(f"touches {shown}")
            if scope_bits:
                lines.extend(["", f"<b>Scope:</b> {' · '.join(scope_bits)}"])
            if plan_path:
                lines.append(f"<b>Plan:</b> <code>{plan_path}</code>")
            lines.append(f"Request ID: <code>{request_id}</code>")
        else:
            lines = [
                "<b>Approval Needed</b>",
                "",
                f"Approve autonomous Claude Code fallback for <b>{action_label}</b>?",
                f"Request ID: <code>{request_id}</code>",
            ]
            if invocation:
                lines.extend([
                    f"Model: <code>{invocation.model}</code>",
                    f"Effort: <code>{invocation.effort}</code>",
                ])
            if api_error:
                lines.extend([
                    "",
                    "<b>Context</b>",
                    api_error[:500],
                ])

        if action_type in SENTINEL_ACTION_TYPES:
            # Approved on this card only: a bare "approve" resolves only CLI
            # fallback rows, and the batch button is not offered here.
            lines.extend([
                "",
                "Tap ✅ below, or reply <code>approve</code> or "
                "<code>reject</code> to this message.",
            ])
            return "\n".join(lines)
        lines.extend([
            "",
            "Tap ✅ below, or type <code>approve</code> in the Approvals "
            "topic (bare message or quote-reply both work).",
        ])
        if pending_count >= 2:
            lines.append(
                f"<i>{pending_count - 1} other approval(s) pending — "
                f"use the batch button to resolve them together.</i>",
            )
        return "\n".join(lines)
