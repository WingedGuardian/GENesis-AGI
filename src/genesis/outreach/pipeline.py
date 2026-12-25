"""Outreach pipeline — orchestrates governance → draft → format → deliver → track."""

from __future__ import annotations

import json
import logging
import re
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import aiosqlite

from genesis.channels.base import ChannelMessageSkippedError, ChannelNotConfiguredError
from genesis.content.drafter import SUBJECT_MAX_CHARS, ContentDrafter, clean_header
from genesis.content.egress import gate
from genesis.content.formatter import ContentFormatter
from genesis.content.limits import get_limits
from genesis.content.types import DraftRequest, FormatTarget, FormattedContent
from genesis.db.crud import autonomous_email_sends as aes
from genesis.db.crud import capability_grants as cg
from genesis.db.crud import outreach as outreach_crud
from genesis.outreach.config import OutreachConfig
from genesis.outreach.fresh_eyes import FreshEyesReview
from genesis.outreach.governance import GovernanceGate
from genesis.outreach.reply_waiter import DEFAULT_REPLY_TIMEOUT_S, ReplyWaiter
from genesis.outreach.types import (
    OWNER_RELAY_ALERT_SUBJECT,
    GovernanceVerdict,
    OutreachCategory,
    OutreachRequest,
    OutreachResult,
    OutreachStatus,
)

logger = logging.getLogger(__name__)

#: Safety net only: the author of an email writes its subject (outreach_send
#: and marketing_send refuse an email without one). The email adapter's own
#: default, stated here so a held email never shows an empty subject.
DEFAULT_EMAIL_SUBJECT = "Message from Genesis"

_ALERT_PROMPT_PATH = Path(__file__).resolve().parent.parent / "identity" / "OUTREACH_ALERT.md"
_URGENT_CATEGORIES = frozenset({OutreachCategory.BLOCKER, OutreachCategory.ALERT})

_CHANNEL_FORMAT = {
    "telegram": FormatTarget.TELEGRAM,
    "email": FormatTarget.EMAIL,
}


def _awaited_dup_key(request: OutreachRequest) -> str:
    """Identity of an awaited approval for the in-flight duplicate guard —
    the same (signal_type, topic) a duplicate prompt would collide on."""
    return f"{request.signal_type}\x00{request.topic}"


def _suppressed_awaited_result() -> OutreachResult:
    """Terminal result for a concurrent duplicate awaited approval that was
    suppressed (never sent) because an identical prompt is still pending."""
    return OutreachResult(
        outreach_id=str(uuid.uuid4()),
        status=OutreachStatus.REJECTED,
        channel="",
        message_content="",
        governance_result=None,
    )


def _is_relay_alert(request: OutreachRequest) -> bool:
    """An owner-relay alert: its subject is reserved (outreach_send refuses it)."""
    return (
        request.category == OutreachCategory.ALERT
        and request.email_subject == OWNER_RELAY_ALERT_SUBJECT
    )


def _relay_alert_without_summary(text: str) -> str:
    """The relay alert's head line, without the session's quoted summary."""
    head = text.split(" Session said: ", 1)[0]
    return head.split(" No summary recorded.", 1)[0]


_RELAY_ALERT_SID = re.compile(r"\A\[([0-9a-f]{8})\]")


def _relay_alert_fixed_notice(text: str) -> str:
    """The relay alert as a fixed line carrying only its session id, for when the
    content scan blocks even its head (the peer's name and tool names are not ours)."""
    match = _RELAY_ALERT_SID.match(text)
    prefix = f"[{match.group(1)}] " if match else ""
    return f"{prefix}A relayed session may have acted; details withheld by the content scan."


class OutreachPipeline:
    """Main outreach orchestrator."""

    def _owner_relay_alert(self, request: OutreachRequest, recipient: str) -> bool:
        """An owner-relay alert addressed to the configured owner, and nothing else.

        The one email that skips the autonomy gate: it tells the owner what a
        relayed session did, so holding it for the owner's approval defeats it.
        Only the configured owner address passes; no session can send the
        reserved subject (outreach_send refuses it). Every other email stays gated.
        """
        owner = self._recipients.get("email", "")
        return bool(
            owner
            and recipient == owner
            and request.category == OutreachCategory.ALERT
            and request.email_subject == OWNER_RELAY_ALERT_SUBJECT
        )

    def channel_configured(self, channel: str) -> bool:
        """Whether an owner notice has a local adapter and default recipient."""
        return bool(self._channels.get(channel) and self._recipients.get(channel))

    def __init__(
        self,
        governance: GovernanceGate,
        drafter: ContentDrafter,
        formatter: ContentFormatter,
        channels: dict[str, object],
        *,
        fresh_eyes: FreshEyesReview | None = None,
        deferred_queue: object | None = None,
        db: aiosqlite.Connection | None = None,
        config: OutreachConfig | None = None,
        recipients: dict[str, str] | None = None,
        # GROUNDWORK(outreach-voice): Voice delivery for outreach notifications.
        # When voice_helper is available and adapter supports voice, outreach
        # could deliver voice notifications for high-priority items.
        voice_helper: object | None = None,
    ) -> None:
        self._governance = governance
        self._drafter = drafter
        self._formatter = formatter
        self._channels = channels
        self._fresh_eyes = fresh_eyes
        self._deferred_queue = deferred_queue
        self._db = db
        self._config = config
        self._recipients = recipients or {}
        self._voice_helper = voice_helper  # GROUNDWORK(outreach-voice)
        self._reply_waiter: ReplyWaiter | None = None
        self._thread_tracker: object | None = None  # Set via set_thread_tracker()
        self._topic_manager = None
        self._forum_chat_id: str | None = None
        # WS-8 email autonomy gate — injected via set_autonomy_gate() during
        # autonomy init (runs after outreach init, so ApprovalManager exists).
        # None ⇒ no gating (e.g. pre-wiring / standalone tests).
        self._autonomy_gate: object | None = None
        # WS-8 PR-D — per-send owner notification for autonomous (GRANTED-cell)
        # email sends.  MUTED by default; the dashboard "Activity" ledger is the
        # primary visibility path.  Toggled via set_autonomous_send_notify().
        self._autonomous_send_notify: bool = False
        # In-flight awaited approvals, keyed by (signal_type, topic). While
        # one is pending, a concurrent duplicate awaited-approval is
        # SUPPRESSED rather than delivered as a second prompt: two identical
        # pending prompts in one chat make resolve_scoped_pending ambiguous
        # (len(eligible) != 1), so a plain APPROVE would resolve NEITHER. The
        # key is released when the wait ends (answer OR timeout), so a retry
        # after a timed-out approval is never blocked — the distinction the
        # stateless governance dedup window cannot make.
        self._inflight_awaited: set[str] = set()

    def set_reply_waiter(self, waiter: ReplyWaiter) -> None:
        """Attach a ReplyWaiter for bidirectional outreach."""
        self._reply_waiter = waiter

    def supports_reply_wait(self) -> bool:
        """True when reply-wait infra is wired. Without it, submit_and_wait
        degrades to fire-and-forget (returns immediately, reply always None),
        so an awaited prompt can never be answered — callers that REQUIRE a
        reply (e.g. the ego questions channel) should check this first."""
        return self._reply_waiter is not None

    def set_thread_tracker(self, tracker: object) -> None:
        """Attach a ThreadTracker for email thread auto-registration."""
        self._thread_tracker = tracker

    def set_autonomy_gate(self, gate: object) -> None:
        """Attach the WS-8 email autonomy gate (deterministic owner-authorization
        check applied to outbound email in ``_deliver``)."""
        self._autonomy_gate = gate

    def set_autonomous_send_notify(self, enabled: bool) -> None:
        """Toggle the per-send owner notification for autonomous email sends
        (WS-8 PR-D).  Muted by default; the dashboard Activity tab is primary."""
        self._autonomous_send_notify = bool(enabled)

    async def _record_autonomous_send(
        self,
        request: OutreachRequest,
        cell: tuple[str, str, str],
        recipient: str,
        outreach_id: str,
        sent_at: str,
    ) -> None:
        """Log an autonomous (GRANTED-cell) email send (WS-8 PR-D).  Best-effort:
        the email is already delivered, so a ledger/notify failure must NEVER
        unwind it.  Writes the owner-visible ledger row + bumps the cell's
        ``last_used_at`` (an autonomous send is not a competence signal — only the
        ABSENCE of corrections is — so it does NOT record a success)."""
        domain, verb, risk = cell
        try:
            await aes.create(
                self._db,
                id=str(uuid.uuid4()),
                recipient=recipient,
                subject=request.email_subject or "",
                thread_id=getattr(request, "thread_id", None),
                outreach_id=outreach_id,
                cell_domain=domain,
                cell_verb=verb,
                cell_risk_class=risk,
                sent_at=sent_at,
            )
            await cg.touch_used(
                self._db, domain=domain, verb=verb, risk_class=risk, used_at=sent_at,
            )
        except Exception:
            logger.warning("autonomous-send ledger write failed", exc_info=True)
        await self._maybe_notify_autonomous_send(request, recipient)

    async def _maybe_notify_autonomous_send(
        self, request: OutreachRequest, recipient: str,
    ) -> None:
        """Owner notification for an autonomous send — MUTED by default (WS-8
        PR-D); the dashboard Activity tab is the primary visibility path."""
        if not self._autonomous_send_notify:
            return
        adapter = self._channels.get("telegram")
        owner = self._recipients.get("telegram")
        if adapter is None or not owner:
            return
        subject = request.email_subject or "(no subject)"
        try:
            await adapter.send_message(
                owner,
                f'Autonomous email sent to {recipient} — "{subject}". '
                "Review or flag it in the dashboard Activity tab.",
            )
        except Exception:
            logger.warning("autonomous-send notification failed", exc_info=True)

    def reload_config(self, config: OutreachConfig) -> None:
        """Hot-reload outreach config on pipeline and governance gate."""
        self._config = config
        self._governance._config = config

    def set_topic_manager(self, topic_manager) -> None:
        """Attach a TopicManager for routing outreach to forum topics."""
        self._topic_manager = topic_manager

    @property
    def topic_manager(self):
        """Public accessor for the attached TopicManager, or None.

        Exposed so handlers (e.g. the Telegram bare-text approval
        resolver) can look up topic thread_ids via a stable public
        API instead of reaching into the private ``_topic_manager``
        attribute.
        """
        return self._topic_manager

    def set_forum_chat_id(self, chat_id: int) -> None:
        """Set the supergroup chat ID for forum topic delivery."""
        self._forum_chat_id = str(chat_id)

    async def submit(self, request: OutreachRequest) -> OutreachResult:
        outreach_id = str(uuid.uuid4())

        gov = await self._governance.check(request)
        if gov.verdict == GovernanceVerdict.DENY:
            logger.info("Outreach denied: %s", gov.reason)
            return OutreachResult(
                outreach_id=outreach_id,
                status=OutreachStatus.REJECTED,
                channel="",
                message_content="",
                governance_result=gov,
                error=gov.reason,  # surface the reason so retry logs aren't blank
            )

        if request.category == OutreachCategory.SURPLUS and self._fresh_eyes:
            review = await self._fresh_eyes.review(request.context, request.topic)
            if not review.approved:
                logger.info("Fresh-eyes rejected surplus: %s", review.reason)
                return OutreachResult(
                    outreach_id=outreach_id,
                    status=OutreachStatus.REJECTED,
                    channel="",
                    message_content="",
                    governance_result=gov,
                    error=f"Fresh-eyes rejected (score {review.score}): {review.reason}",
                )

        channel = request.channel or self._select_channel(request.category)
        format_target = _CHANNEL_FORMAT.get(channel, FormatTarget.GENERIC)

        if request.verbatim:
            # Machine-factual notification (e.g. task status): deliver the
            # context EXACTLY, with no LLM in the path, so it can never be
            # creatively rewritten or invent detail. Governance already ran
            # above; this only removes the drafter. Fall back to topic if a
            # caller ever leaves context empty — never deliver an empty string.
            formatted = self._formatter.format(
                request.context or request.topic, format_target,
            )
        else:
            is_urgent = request.category in _URGENT_CATEGORIES
            draft = await self._drafter.draft(DraftRequest(
                topic=request.topic,
                context=request.context,
                target=format_target,
                tone="urgent" if is_urgent else "conversational",
                max_length=None,
                system_prompt=self._load_alert_prompt() if is_urgent else None,
            ))
            formatted = self._formatter.format(draft.content.text, format_target)

        return await self._deliver(outreach_id, channel, formatted, request, gov)

    async def submit_raw(
        self, text: str, request: OutreachRequest,
        *, reply_markup: object | None = None, best_effort: bool = False,
    ) -> OutreachResult:
        """Deliver pre-formatted text. Skips governance and LLM drafter.

        For urgent infrastructure alerts where speed matters more than prose.
        Still applies dedup to prevent alert spam (e.g. sentinel approvals).
        ``reply_markup`` is forwarded to the adapter for inline keyboard buttons.

        ``best_effort=True`` makes delivery fire-and-forget: a missing adapter/
        recipient or a send failure returns a non-DELIVERED result WITHOUT
        deferring to the recovery queue (no retries, no delivery-exhausted
        observation). For notifications whose source data is already durably
        recorded elsewhere, so a transient miss is acceptable — e.g. the
        marketing reply-ping, where the reply lives in outreach_history/
        email_threads regardless. Prevents an email-only install or a Telegram
        outage from turning each such ping into hours of retry work + health noise.
        """
        outreach_id = str(uuid.uuid4())

        # Lightweight dedup — only check, skip other governance.
        # Wrapped in try/except: submit_raw must stay reliable even if DB is down.
        try:
            if await self._governance.is_duplicate(request):
                logger.warning(
                    "submit_raw dedup suppressed: signal=%s topic=%r",
                    request.signal_type, request.topic,
                )
                return OutreachResult(
                    outreach_id=outreach_id,
                    status=OutreachStatus.REJECTED,
                    channel="",
                    message_content="",
                    governance_result=None,
                )
        except Exception:
            logger.debug("submit_raw dedup check failed, proceeding", exc_info=True)

        channel = request.channel or self._select_channel(request.category)
        format_target = _CHANNEL_FORMAT.get(channel, FormatTarget.GENERIC)
        formatted = self._formatter.format(text, format_target)
        return await self._deliver(outreach_id, channel, formatted, request, None,
                                   reply_markup=reply_markup, best_effort=best_effort)

    async def submit_urgent(self, request: OutreachRequest) -> OutreachResult:
        outreach_id = str(uuid.uuid4())
        channel = request.channel or self._select_channel(request.category)
        format_target = _CHANNEL_FORMAT.get(channel, FormatTarget.GENERIC)

        if request.verbatim:
            # Deliver `context` EXACTLY — no LLM in the path — same contract as
            # submit(). An urgent caller that opts into verbatim is relaying a
            # machine fact (e.g. process_reaper kill alerts) that must never be
            # creatively rewritten. Fall back to `topic` so an empty context
            # never delivers an empty string.
            formatted = self._formatter.format(
                request.context or request.topic, format_target,
            )
        else:
            draft = await self._drafter.draft(DraftRequest(
                topic=request.topic,
                context=request.context,
                target=format_target,
                tone="urgent",
                max_length=None,
                system_prompt=self._load_alert_prompt(),
            ))
            formatted = self._formatter.format(draft.content.text, format_target)
        return await self._deliver(outreach_id, channel, formatted, request, None)

    async def submit_and_wait(
        self,
        request: OutreachRequest,
        *,
        timeout_s: float = DEFAULT_REPLY_TIMEOUT_S,
        standalone_resolvable: bool = True,
    ) -> tuple[OutreachResult, str | None]:
        """Submit outreach and wait for user reply. Returns (result, reply_text).

        When ``standalone_resolvable`` is False, the waiter is NOT given a
        chat+topic context, so a bare (non-quote-reply) message in that chat can
        never resolve it — only an explicit Telegram quote-reply does (via the
        delivery_id key). Use this for prompts delivered into a general-purpose
        conversation (e.g. the owner's DM) where unrelated messages would
        otherwise be silently consumed as the answer. Approvals keep the default
        (True) because they live in a dedicated topic with no unrelated traffic.
        """
        if not self._reply_waiter:
            logger.warning("submit_and_wait called without reply_waiter — falling back to submit")
            result = await self.submit(request)
            return result, None

        key = _awaited_dup_key(request)
        if key in self._inflight_awaited:
            logger.warning(
                "submit_and_wait: concurrent duplicate awaited approval suppressed "
                "(signal=%s topic=%r already awaiting a reply)",
                request.signal_type,
                request.topic,
            )
            return _suppressed_awaited_result(), None
        self._inflight_awaited.add(key)
        try:
            result = await self.submit(request)
            if result.status != OutreachStatus.DELIVERED or not result.delivery_id:
                return result, None

            # Register BEFORE attaching context: set_context drops keys with no
            # registered waiter, so the old order (context first, registration
            # deferred to wait_for_reply) left every waiter on this path
            # contextless — standalone replies were structurally unresolvable
            # (observed live 2026-07-16; every reply degraded to
            # implicit_activity).
            self._reply_waiter.register(result.delivery_id)
            if standalone_resolvable:
                self._attach_waiter_context(result, result.delivery_id)
            reply = await self._reply_waiter.wait_for_reply(
                result.delivery_id, timeout_s=timeout_s,
            )
            return result, reply
        finally:
            self._inflight_awaited.discard(key)

    def _attach_waiter_context(self, result: OutreachResult, *keys: str) -> None:
        """Record the delivered chat+topic on waiter *keys* so standalone
        text in that same topic can resolve them (scoped, never cross-chat).
        """
        if not self._reply_waiter or not result.chat_id:
            return
        thread_key = f"{result.chat_id}:{result.thread_id if result.thread_id is not None else 'dm'}"
        for key in keys:
            try:
                if not self._reply_waiter.set_context(key, thread_key):
                    # Tripwire: a dropped context means an ordering bug —
                    # the waiter must be registered before context attach.
                    logger.warning(
                        "set_context dropped for unregistered waiter %s — "
                        "standalone replies will not resolve it", key,
                    )
            except Exception:
                logger.debug("set_context failed for %s", key, exc_info=True)

    async def submit_raw_and_wait(
        self,
        text: str,
        request: OutreachRequest,
        *,
        timeout_s: float = DEFAULT_REPLY_TIMEOUT_S,
        reply_markup: object | None = None,
        waiter_key: str | None = None,
        button_only: bool = False,
    ) -> tuple[OutreachResult, str | None]:
        """Submit pre-formatted text and wait for user reply.

        Skips governance and LLM drafting. Supports inline keyboard buttons:
        pass a pre-generated ``waiter_key`` (used in button callback_data) and
        ``reply_markup`` (the InlineKeyboardMarkup). After send, delivery_id is
        aliased to waiter_key so quote-reply also resolves the waiter.

        ``button_only=True`` (requires ``waiter_key``) skips that alias and the
        chat+topic context, so only a button tap resolves the waiter: no typed
        or quote-replied text can, including a bare "approve" meant for another
        pending request in the same topic.
        """
        if button_only and not waiter_key:
            raise ValueError("button_only requires a waiter_key")
        if not self._reply_waiter:
            logger.warning("submit_raw_and_wait called without reply_waiter")
            result = await self.submit_raw(text, request, reply_markup=reply_markup)
            return result, None

        key = _awaited_dup_key(request)
        if key in self._inflight_awaited:
            logger.warning(
                "submit_raw_and_wait: concurrent duplicate awaited approval suppressed "
                "(signal=%s topic=%r already awaiting a reply)",
                request.signal_type,
                request.topic,
            )
            return _suppressed_awaited_result(), None
        self._inflight_awaited.add(key)
        try:
            # Pre-register waiter if button key provided. The future is held,
            # not looked up again: a tap during the send resolves and pops it.
            pre_registered = self._reply_waiter.register(waiter_key) if waiter_key else None
            if button_only:
                # Before the send: the prompt is visible before submit_raw
                # returns, and a typed word in that gap must still get "tap
                # the button" rather than resolve another pending request.
                self._reply_waiter.mark_button_only(waiter_key)

            result = await self.submit_raw(text, request, reply_markup=reply_markup)
            if result.status != OutreachStatus.DELIVERED or not result.delivery_id:
                if waiter_key:
                    self._reply_waiter.cancel(waiter_key)
                return result, None

            # Alias so quote-reply (by Telegram message_id) also resolves the waiter
            actual_key = waiter_key or result.delivery_id
            if button_only:
                # Button taps resolve waiter_key directly; no text path. The
                # message is recorded so the handlers can answer a quote-reply
                # to it with "tap the button".
                self._reply_waiter.attach_button_only_message(
                    waiter_key, result.chat_id, result.delivery_id,
                )
            elif waiter_key and result.delivery_id != waiter_key:
                self._reply_waiter.add_alias(result.delivery_id, waiter_key)
            elif not waiter_key:
                # No pre-registered button key: register the delivery_id NOW,
                # before attaching context — same ordering trap as
                # submit_and_wait (set_context silently drops unregistered
                # keys, leaving the waiter ineligible for standalone replies).
                self._reply_waiter.register(result.delivery_id)
            if not button_only:
                self._attach_waiter_context(result, actual_key, result.delivery_id)

            try:
                reply = await self._reply_waiter.wait_for_reply(
                    actual_key, timeout_s=timeout_s, future=pre_registered,
                )
            finally:
                # Clean up both keys to prevent stale entries (resolve only
                # pops one key; the counterpart would leak)
                if button_only:
                    self._reply_waiter.remove(waiter_key)
                elif waiter_key and result.delivery_id != waiter_key:
                    self._reply_waiter.remove(result.delivery_id, waiter_key)

            return result, reply
        finally:
            if button_only:
                # Every exit, including a send that raised or was not delivered.
                self._reply_waiter.cancel(waiter_key)
                self._reply_waiter.clear_button_only(waiter_key)
            self._inflight_awaited.discard(key)

    @staticmethod
    def _load_alert_prompt() -> str | None:
        """Load the alert drafting system prompt from OUTREACH_ALERT.md."""
        try:
            return _ALERT_PROMPT_PATH.read_text(encoding="utf-8")
        except FileNotFoundError:
            logger.warning("OUTREACH_ALERT.md not found at %s", _ALERT_PROMPT_PATH)
            return None
        except OSError:
            logger.warning("Failed to read OUTREACH_ALERT.md", exc_info=True)
            return None

    def _select_channel(self, category: OutreachCategory) -> str:
        if self._config:
            prefs = self._config.channel_preferences
            return prefs.get(category.value, prefs.get("default", "telegram"))
        return "telegram"

    async def _deliver(
        self,
        outreach_id: str,
        channel: str,
        formatted: FormattedContent,
        request: OutreachRequest,
        gov: object | None,
        *,
        reply_markup: object | None = None,
        gate_cleared: bool = False,
        best_effort: bool = False,
    ) -> OutreachResult:
        if channel == "agent" and request.peer_envelope is None:
            return OutreachResult(
                outreach_id=outreach_id, status=OutreachStatus.REJECTED,
                channel=channel, message_content="", error="agent channel requires a peer envelope",
            )
        adapter = self._channels.get(channel)
        recipient = (
            request.validated_recipient
            or request.target_chat_id
            or self._recipients.get(channel, "")
        )

        # Email self-send / no-recipient terminal skip (WS-8 spam-loop fix). A
        # send to the agent's OWN address, or an email with no resolved
        # recipient, is never valid outreach — drop it terminally (IGNORED)
        # here, BEFORE the no-recipient defer below (which would retry-loop in
        # the deferred-work queue) and BEFORE the gate below (which would HELD
        # it and flood approvals). Fires regardless of gate_cleared: an approved
        # self-send must still never be sent.
        if channel == "email":
            self_addr = getattr(self._channels.get("email"), "from_address", None)
            if not recipient:
                logger.warning(
                    "Outreach %s: email has no resolved recipient — "
                    "skipping (IGNORED)", outreach_id,
                )
                return OutreachResult(
                    outreach_id=outreach_id, status=OutreachStatus.IGNORED,
                    channel=channel, message_content=formatted.text,
                    error="no recipient resolved",
                )
            if self_addr and recipient == self_addr:
                logger.warning(
                    "Outreach %s: email recipient is the agent's own address "
                    "(%s) — skipping self-send (IGNORED)", outreach_id, recipient,
                )
                return OutreachResult(
                    outreach_id=outreach_id, status=OutreachStatus.IGNORED,
                    channel=channel, message_content=formatted.text,
                    error="self-addressed email suppressed",
                )

        if not adapter:
            # NO ADAPTER IS PERMANENT, and that is what separates this from the
            # missing-recipient case below. `self._channels` is injected once at
            # construction by `runtime/init/outreach.py` from environment read at
            # that moment, and nothing mutates it afterwards (verified: the map
            # has no writer outside the constructor). So within this process the
            # channel is unreachable, and deferring buys the full retry ladder —
            # 5 attempts over ~2.35h, then re-attempts every drain cycle until
            # the 24h age-out — rebuilding a channel that cannot appear.
            #
            # This is the same misconfiguration the ChannelNotConfiguredError
            # handler below treats as terminal, arriving one branch earlier: an
            # install with no default Discord webhook configured never registers
            # the Discord adapter at all (see `runtime/init/outreach.py`, which
            # owns that variable's name — the external-io guard keeps it there),
            # so a Discord send returned HERE and was deferred, never reaching
            # that handler. Naming the specific channel was not enough; the
            # unconfigured-entirely case is the more common one.
            #
            # IGNORED, not FAILED, for the reason spelled out below: the drain
            # treats FAILED as transient and retries it.
            msg = (
                f"No adapter for channel {channel} — this install has no way to "
                f"reach it, so the message is dropped rather than retried."
            )
            logger.error("%s", msg)
            return OutreachResult(
                outreach_id=outreach_id,
                status=OutreachStatus.IGNORED,
                channel=channel,
                message_content=formatted.text,
                error=msg,
            )
        if not recipient:
            # A missing RECIPIENT is genuinely transient — a reply thread or a
            # later configuration read can supply one — so this keeps deferring.
            if best_effort:
                logger.warning(
                    "No recipient for channel %s — dropping (best-effort)", channel,
                )
            else:
                logger.warning("No recipient for channel %s — deferring", channel)
                await self._defer(
                    outreach_id, channel, formatted.text, request,
                    f"No recipient for {channel}",
                )
            return OutreachResult(
                outreach_id=outreach_id,
                status=OutreachStatus.FAILED,
                channel=channel,
                message_content=formatted.text,
                error=f"No recipient for {channel}",
            )

        # The subject is fixed here BEFORE the gate, so the owner approves exactly
        # the subject that is sent. The resume path (gate_cleared) delivers the
        # approved subject as it is.
        if channel == "email" and not gate_cleared:
            subject = await self._resolve_subject(request)
            if subject is None:
                # Refused here, like the body scan, rather than held for an
                # approval that the scan at delivery would refuse anyway.
                return OutreachResult(
                    outreach_id=outreach_id, status=OutreachStatus.FAILED,
                    channel=channel, message_content=formatted.text,
                    error="Subject scan quarantine",
                )
            request = replace(request, email_subject=subject)

        # WS-8 autonomy capability gate — deterministic owner-authorization for
        # outbound email, BELOW the LLM tool call (Tenet 0). This is the sole
        # unbypassable chokepoint: every send path converges on _deliver. A held
        # send is recorded for owner approval and later resumed below the gate by
        # the resolution watcher (gate_cleared=True). Non-email channels and the
        # resume path skip it.
        # WS-8 PR-D: capture whether this send is AUTONOMOUS (gate allowed a
        # GRANTED cell) so the post-send block can log it to the owner-visible
        # ledger.  Stays None for non-email, the gate_cleared resume path, no
        # gate, or a held send.
        gate_cell: tuple[str, str, str] | None = None
        if (
            channel == "email"
            and not gate_cleared
            and self._autonomy_gate is not None
            and not self._owner_relay_alert(request, recipient)
        ):
            decision = await self._autonomy_gate.check(
                request=request, recipient=recipient, message_text=formatted.text,
            )
            if not decision.allow:
                logger.info(
                    "Outreach %s HELD by email autonomy gate (pending=%s)",
                    outreach_id, decision.pending_id,
                )
                return OutreachResult(
                    outreach_id=outreach_id,
                    status=OutreachStatus.HELD,
                    channel=channel,
                    message_content=formatted.text,
                )
            if decision.reason == "granted":
                gate_cell = decision.cell

        # Determine delivery routing: supergroup, dm, or both
        routing = "supergroup"  # default
        if self._config:
            routing = self._config.delivery_routing.get(
                request.category.value,
                self._config.delivery_routing.get("default", "supergroup"),
            )

        # Resolve forum topic + supergroup routing.
        #
        # Forum topics and the supergroup ``forum_chat_id`` are TELEGRAM-ONLY
        # concepts (``forum_chat_id``/``topic_manager`` are wired solely from
        # the Telegram startup paths). They must never touch email/discord/voice
        # delivery: doing so overwrote prospect email recipients with the
        # Telegram forum chat id (a large negative integer), which Gmail rejects
        # as an invalid RFC 5321 address — the deferred-queue poison + blocking
        # SMTP that starved the event loop on 2026-06-14. Gate ALL forum routing
        # on the Telegram channel; other channels deliver to their own recipient
        # with no thread_id.
        thread_id = None
        topic_cat: str | None = None
        delivery_recipient = recipient
        # Origin-targeted telegram delivery (a background result routed back to
        # the exact conversation it was requested in): the caller already
        # resolved the chat + topic, so bypass the category->forum-topic routing
        # entirely and deliver straight to that chat/thread.
        if channel == "telegram" and request.target_chat_id:
            delivery_recipient = request.target_chat_id
            thread_id = request.target_thread_id
        elif channel == "telegram":
            if routing in ("supergroup", "both") and self._topic_manager is not None:
                topic_cat = self._topic_manager.resolve_outreach_category(
                    request.category.value,
                )
                # Relay reports and skill proposals stay ALERTs (governance, urgency,
                # dedup and, for relay reports, the content-scan fallback key on that)
                # but post to the Activity topic, not Alerts (#5287).
                if _is_relay_alert(request) or request.signal_type == "skill_proposal":
                    topic_cat = "activity"
                thread_id = await self._topic_manager.get_or_create_persistent(topic_cat)

            # Primary delivery — supergroup if available, fallback to DM
            if routing in ("supergroup", "both") and thread_id is not None and self._forum_chat_id:
                delivery_recipient = self._forum_chat_id
            else:
                # DM delivery — never pass thread_id to non-forum chats.
                # If we WANTED the topic but couldn't resolve a thread_id,
                # surface the fallback so operators know messages are landing
                # in DM instead of silently disappearing from the forum topic.
                # (This is the "where did my approval go?" signal that was
                # missing on 2026-04-10 when 7 approvals routed to DM.)
                if (
                    routing in ("supergroup", "both")
                    and self._forum_chat_id
                    and self._topic_manager is not None
                ):
                    logger.info(
                        "outreach category=%s wanted supergroup topic "
                        "routing but thread_id is None — falling back to DM "
                        "(target category=%s); check earlier ERROR logs from "
                        "TopicManager for the underlying cause",
                        request.category.value, topic_cat or "?",
                    )
                thread_id = None

        # Outbound egress gate — deterministic anti-slop scrub (+ PII scan for
        # external-delivery channels). Fires for external channels (email/
        # discord) and CONTENT review drafts; user-facing channels (telegram/
        # voice) are left untouched. The spaced-em-dash fix is applied to the
        # delivered text; non-fixable tells are logged. PII on an external send
        # quarantines (don't leak secrets to a third party).
        egress = gate(
            formatted.text, channel=channel, category=request.category.value,
        )
        if egress.applied:
            if egress.fixes_applied or egress.flags:
                logger.info(
                    "Egress gate [%s/%s]: fixes=%s flags=%s",
                    channel, request.category.value,
                    egress.fixes_applied, egress.flags,
                )
            if egress.quarantined and _is_relay_alert(request):
                # The owner must hear that a relayed session acted: send the alert
                # without the session's own summary, then as a fixed line with only
                # its session id, rather than not at all. A FAILED result would be
                # retried every drain until the 24h age-out drops it unsent.
                for reduced, what in (
                    (_relay_alert_without_summary(formatted.text), "summary"),
                    (_relay_alert_fixed_notice(formatted.text), "details"),
                ):
                    retry = gate(reduced, channel=channel, category=request.category.value)
                    if not retry.quarantined:
                        logger.warning(
                            "Relay alert %s withheld by the content scan: %s",
                            what,
                            egress.scan.detected,
                        )
                        egress = retry
                        formatted = replace(formatted, text=reduced)
                        break
            if egress.quarantined:
                logger.warning(
                    "Outbound %s quarantined: %s patterns %s",
                    channel, egress.scan.risk_level, egress.scan.detected,
                )
                return OutreachResult(
                    outreach_id=outreach_id,
                    status=OutreachStatus.FAILED,
                    channel=channel,
                    message_content=formatted.text,
                    error=f"Content scan quarantine: {egress.scan.detected}",
                )
            if egress.fixes_applied:
                # The scrub can GROW the text -- a bare em dash becomes two
                # hyphens -- and the platform limit was applied BEFORE this ran.
                # Without re-applying it, a message sitting at the limit
                # overflows and the adapter hard-cuts it downstream, which is
                # both an unwanted second message and a split dash pair.
                text = egress.text
                target = _CHANNEL_FORMAT.get(channel, FormatTarget.GENERIC)
                if len(text) > get_limits(target).max_length:
                    text = self._formatter.format(text, target).text
                formatted = replace(formatted, text=text)

        email_subject = None
        if channel == "email" and request.email_subject:
            subject_egress = gate(
                " ".join(request.email_subject.splitlines()),
                channel=channel, category=request.category.value,
            )
            if subject_egress.quarantined:
                return OutreachResult(
                    outreach_id=outreach_id, status=OutreachStatus.FAILED,
                    channel=channel, message_content=formatted.text,
                    error="Subject scan quarantine",
                )
            email_subject = subject_egress.text

        try:
            delivery_id = await adapter.send_message(
                delivery_recipient, formatted.text,
                message_thread_id=thread_id,
                reply_markup=reply_markup,
                **({"subject": email_subject} if email_subject else {}),
                **({"peer_envelope": request.peer_envelope} if channel == "agent" else {}),
            )
            if isinstance(delivery_id, str) and not delivery_id:
                # An empty delivery id is a skipped send, never a delivered
                # one: accepting it would write delivered_at history for
                # speech/messages that never went out and suppress an
                # identical resubmission as a delivered duplicate. Route it
                # through the same terminal skipped outcome below. (The
                # voice adapter raises ChannelMessageSkippedError itself;
                # this guard covers adapters that still return "".)
                raise ChannelMessageSkippedError(
                    "Channel adapter returned no delivery id — message skipped"
                )
            # Secondary DM copy for "both" mode (no buttons — primary only)
            if (routing == "both" and delivery_recipient != recipient
                    and self._forum_chat_id and thread_id is not None):
                try:
                    await adapter.send_message(recipient, formatted.text)
                except Exception:
                    logger.warning("DM copy failed for 'both' routing", exc_info=True)
        except ChannelMessageSkippedError as exc:
            # PERMANENT for this text (e.g. nothing speakable after speech
            # shaping — fenced-code-only input), so retrying the same text
            # cannot help. Must be caught BEFORE the generic handler below,
            # which defers. IGNORED is terminal in the drain (see the
            # ChannelNotConfiguredError handler), and returning here --
            # before the delivery-history block below -- means no
            # delivered_at row is written for a message never sent, so
            # dedup is not blinded by a phantom delivery.
            logger.warning(
                "Delivery skipped on %s: %s", channel, exc,
            )
            return OutreachResult(
                outreach_id=outreach_id,
                status=OutreachStatus.IGNORED,
                channel=channel,
                message_content=formatted.text,
                error=str(exc),
            )
        except ChannelNotConfiguredError as exc:
            # PERMANENT: this install has no way to reach the named channel, so
            # retrying cannot help. Must be caught BEFORE the generic handler
            # below, which defers — and a deferred row is then retried 5 times
            # over ~2.35h rebuilding the same unreachable channel
            # (resilience/outreach_recovery.py), each exhaustion filing a
            # priority="high" observation that does not dedupe across rows
            # (its content embeds deferred_id), while the drain re-attempts a
            # FAILED row every cycle until the 24h age-out.
            #
            # IGNORED rather than FAILED is what makes it terminal: the drain
            # treats DELIVERED/ENGAGED/HELD/IGNORED as terminal and FAILED as
            # "transient and retried next cycle" (outreach/scheduler.py), so
            # FAILED here would still buy a day of pointless re-sends. IGNORED
            # already means "the pipeline deliberately dropped it", which is
            # exactly what a misconfigured channel is.
            logger.error(
                "Delivery refused on %s (not configured): %s", channel, exc,
            )
            return OutreachResult(
                outreach_id=outreach_id,
                status=OutreachStatus.IGNORED,
                channel=channel,
                message_content=formatted.text,
                error=str(exc),
            )
        except Exception as exc:
            logger.error("Delivery failed on %s: %s", channel, exc, exc_info=True)
            if not gate_cleared and not best_effort:
                # Gate-cleared (resume) sends are retried by the WS-8 email-gate
                # drain, NOT the deferred-work queue: deferring here would route
                # the retry back through _deliver and re-gate it. The drain owns
                # resume retries (it leaves the hold 'held' on failure).
                # best_effort sends (e.g. the marketing reply-ping) intentionally
                # drop on failure — no retry, no delivery-exhausted observation.
                await self._defer(outreach_id, channel, formatted.text, request, str(exc))
            return OutreachResult(
                outreach_id=outreach_id,
                status=OutreachStatus.FAILED,
                channel=channel,
                message_content=formatted.text,
                error=str(exc),
            )

        # Recipients the email server refused on a partly accepted send
        # (EmailDeliveryId.refused); empty for every other channel and result.
        _refused = getattr(delivery_id, "refused", None)
        refused_recipients = (
            tuple(sorted(str(a) for a in _refused))
            if isinstance(_refused, (frozenset, set, tuple, list))
            else ()
        )

        now = datetime.now(UTC).isoformat()
        if self._db:
            from genesis.outreach.governance import content_hash

            # WRAPPED like every other post-send hook in this block, and for
            # the same reason those carry their own comments: the send at the
            # top of this region is IRREVERSIBLE, so a raise from anything
            # after it propagates to the alert queue's drain, which keeps the
            # entry and resends -- one alert, two pages, the exact class
            # issue #1781 was. Worse, a failed history write leaves dedup
            # blind (it requires a delivered_at row), so the retry cannot be
            # suppressed. A delivered message with no history row is an ERROR
            # to log loudly, never an exception to surface.
            #
            # The history row and its delivered_at are written in ONE insert
            # (issue #4144): delivery is already confirmed here, so the row
            # and timestamp commit together or not at all. The old
            # create-then-record_delivery pair committed twice, and a stop
            # between them left a committed success row with NULL
            # delivered_at that delivered_topic_exists cannot recognize.
            # What one write cannot close: a stop after the external send
            # but BEFORE this commit leaves no row at all (the error path
            # below logs that boundary loud). No transaction makes an
            # external send exactly-once; this only removes the
            # missing-timestamp state of an already-recorded success.
            try:
                await outreach_crud.create(
                    self._db,
                    id=outreach_id,
                    signal_type=request.signal_type or request.category.value,
                    topic=request.topic,
                    category=request.category.value,
                    salience_score=request.salience_score,
                    channel=channel,
                    message_content=formatted.text,
                    created_at=now,
                    drive_alignment=request.drive_alignment,
                    labeled_surplus=1 if request.labeled_surplus else 0,
                    delivery_id=str(delivery_id),
                    content_hash=content_hash(request.context),
                    delivered_at=now,
                )
            except Exception:  # noqa: BLE001 - post-send; a raise here resends a delivered message
                logger.error(
                    "Outreach %s: history write failed AFTER delivery - dedup is blind to this send",
                    outreach_id,
                    exc_info=True,
                )

            # WS-2 P1b: ledger prediction hook — write reply_received +
            # positive_engagement predictions for the send that just committed.
            # The hook is fire-and-forget by contract (never raises, counts
            # its own failures); wrapped anyway so even an import failure can
            # never break the completed send (uniform with the shadow door).
            try:
                from genesis.ledger import writers as ledger_writers

                await ledger_writers.on_outreach_delivered(
                    self._db,
                    outreach_id=outreach_id,
                    category=request.category.value,
                    channel=channel,
                    stated_confidence=request.stated_confidence,
                )
            except Exception:  # noqa: BLE001 — ledger is best-effort; never break the send
                logger.debug("ledger prediction hook failed", exc_info=True)

            # WS5 Discord capability SHADOW-gate: observe (never hold) autonomous Discord
            # sends AFTER the post is already out, so the community-facing send is NEVER
            # delayed by the shadow write (any WAL contention only defers the internal
            # record). Records what a capability gate WOULD decide. Best-effort + read-
            # only; the gate_cleared resume path is below-the-gate → not observed.
            if channel == "discord" and not gate_cleared:
                # Import + call are wrapped so a shadow/import failure can never break the
                # already-completed send (uniform with the poll/reply doors).
                try:
                    from genesis.autonomy.shadow_gate import observe_discord_send

                    await observe_discord_send(
                        self._db, path="deliver", verb="send", risk_class="bulk",
                        target=str(delivery_recipient), content=formatted.text,
                    )
                except Exception:  # noqa: BLE001 — shadow is best-effort; never break the send
                    logger.debug("deliver capability shadow observe failed", exc_info=True)

            # WS-8 PR-D: log autonomous (GRANTED-cell) email sends for owner
            # visibility (Activity tab), the flag-as-bad correction, and the
            # per-cell rate-limit guard.  Owner-APPROVED holds resume via
            # deliver_approved (gate_cleared, gate_cell None) and are NOT logged.
            if gate_cell is not None:
                await self._record_autonomous_send(
                    request, gate_cell, recipient, outreach_id, now,
                )
                # LOOP-FIX: autonomous (GRANTED-cell) delivery advances a matching
                # curated prospect active → contacted (a no-op for a non-prospect
                # recipient) so the campaign's list_active stops re-pitching it. The
                # HELD → owner-approved path stamps in the email-gate drain; this is
                # the GRANTED-cell path, which delivers INLINE here and never touches
                # that drain — without this the loop-fix would silently regress once
                # the cell graduates to autonomous. Same active-guarded CRUD.
                #
                # Wrapped best-effort (uniform with the ledger/shadow hooks above):
                # this runs AFTER the irreversible adapter.send, so a transient DB/WAL
                # error must NOT raise out of _deliver — that would strand the thread
                # registration below (reply-tracking lost) and surface a post-send
                # exception for an already-delivered message (re-attempt → dup risk).
                # Unlike the drain-branch stamps (whose CronTrigger re-run + held-state
                # owns retry, so fail-loud is correct there), this inline path has no
                # retry owner; a logged miss is strictly safer than a post-send raise.
                # A missed stamp here degrades to at most one re-pitch, not a re-send.
                try:
                    from genesis.db.crud import marketing_prospects as _mp

                    await _mp.mark_contacted_in_recipient(
                        self._db, recipient, contacted_at=now, refused=refused_recipients,
                    )
                except Exception:  # noqa: BLE001 — stamp is best-effort post-send; never break the send
                    logger.warning(
                        "granted-cell prospect contact-stamp failed (post-send); "
                        "list_active may re-pitch until next stamp",
                        exc_info=True,
                    )

        # Auto-register email threads for reply tracking
        if channel == "email" and self._thread_tracker is not None:
            try:
                await self._thread_tracker.register(
                    message_id=str(delivery_id),
                    recipient=delivery_recipient,
                    subject=request.email_subject or "",
                    context={"signal_type": request.signal_type or request.category.value,
                             "outreach_id": outreach_id},
                )
            except Exception:
                logger.warning("Email thread registration failed", exc_info=True)

        # Voice secondary delivery — non-blocking (must not delay primary path).
        # A request may carry a short, factual `voice_text` TL;DR for the ear
        # (no file paths / tokens / commands read aloud); when absent, speak the
        # full delivered text (unchanged for every existing caller).
        if channel != "voice" and self._should_voice(request):
            voice = self._channels.get("voice")
            if voice:
                from genesis.channels.tts_config import sanitize_for_speech
                from genesis.util.tasks import tracked_task
                # Same speech rendering as the synthesis path: markdown
                # stripped, symbols spoken ("$" -> "dollars"), truncation
                # marked. The delivered text itself stays untouched.
                spoken = sanitize_for_speech(request.voice_text or formatted.text)
                if spoken:
                    tracked_task(
                        voice.send_message("", spoken),
                        name=f"voice-chime-{outreach_id[:8]}",
                    )
                    logger.info("Voice chime queued for %s", outreach_id)
                else:
                    logger.debug(
                        "Voice chime skipped for %s: nothing speakable after shaping",
                        outreach_id,
                    )

        logger.info("Outreach %s delivered via %s (delivery_id=%s)", outreach_id, channel, delivery_id)
        return OutreachResult(
            outreach_id=outreach_id,
            status=OutreachStatus.DELIVERED,
            channel=channel,
            message_content=formatted.text,
            delivery_id=str(delivery_id),
            governance_result=gov,
            chat_id=str(delivery_recipient) if channel == "telegram" else None,
            thread_id=thread_id if channel == "telegram" else None,
            refused_recipients=refused_recipients,
        )

    async def _resolve_subject(self, request: OutreachRequest) -> str | None:
        """The subject this email is sent with: the one its author wrote,
        header-safe and egress-scrubbed. The author (the session or tool that
        wrote the email) writes the subject with it; the fixed default is only
        a safety net for a send that arrives without one. None means the egress
        scan quarantined it."""
        subject = clean_header(request.email_subject or "", max_chars=None) or DEFAULT_EMAIL_SUBJECT
        scrubbed = gate(subject, channel="email", category=request.category.value)
        if scrubbed.quarantined:
            return None
        # Cap only new subjects: adding Re: must never cut a thread's title.
        max_chars = None if request.thread_id else SUBJECT_MAX_CHARS
        return clean_header(scrubbed.text, max_chars=max_chars) or DEFAULT_EMAIL_SUBJECT

    async def deliver_approved(
        self, pending: dict, *, subject: str | None = None,
    ) -> OutreachResult:
        """Send a previously-held email BELOW the autonomy gate.

        Called ONLY by the resolution watcher after the owner approved the
        hold.  The body was drafted + formatted when held, so it is delivered
        verbatim (no re-draft, no governance).  ``gate_cleared=True`` skips
        re-gating — the flag is set only here (trusted code), never by the LLM,
        so it cannot be a re-entry / bypass vector.
        """
        req = OutreachRequest(
            category=OutreachCategory(pending["category"]),
            topic=subject or "",
            email_subject=subject or DEFAULT_EMAIL_SUBJECT,
            context=pending["message"],
            salience_score=0.5,
            signal_type="email_gate_resume",
            channel="email",
            validated_recipient=pending["validated_recipient"],
            thread_id=pending.get("thread_id"),
        )
        formatted = FormattedContent(text=pending["message"], target=FormatTarget.EMAIL)
        return await self._deliver(
            str(uuid.uuid4()), "email", formatted, req, None, gate_cleared=True,
        )

    def _should_voice(self, request: OutreachRequest) -> bool:
        """Check if this request qualifies for voice (spoken-aloud) delivery.

        Pure allowlist: ``config.voice_alert_ids`` IS the menu of what gets
        spoken. A request voices only if its ``signal_type`` or any part of
        its ``source_id`` matches an allowlist entry by prefix — the same
        matching convention as the immediate-escalation list in
        ``health_outreach.py``. There is no category-based fallback, so
        nothing is voiced by an invisible rule: every spoken alert is one
        editable line in ``voice_alert_ids`` (config.py / outreach.yaml).
        Everything still reaches Telegram regardless; this gate only
        controls what interrupts the user out loud.

        Matching notes:
        - ``source_id`` is comma-split to handle the batched health-alert
          envelope (``scheduler.py`` joins ids with commas).
        - prefix match (``startswith``) lets a family entry like
          ``provider:credit_exhaustion`` match ``…:<provider>``; keep
          entries specific to avoid unintended prefix hits.
        - ``signal_type`` matching is how non-health signals opt in
          (e.g. ``sentinel_escalation``; ``task_complete`` / ``task_alert`` are
          set by ``autonomy/executor/engine.py`` ``_notify`` for attention-worthy
          task notifications — routine ``task_progress`` is deliberately absent).
        """
        if not self._channels.get("voice"):
            return False
        if not self._config:
            return False
        if not self._in_voice_hours():
            return False
        # Pre-strip allowlist entries so a stray space in hand-edited
        # outreach.yaml doesn't silently break a match.
        allow = [aid.strip() for aid in self._config.voice_alert_ids if aid.strip()]
        candidates = [request.signal_type or "", *(request.source_id or "").split(",")]
        return any(
            cand.strip().startswith(aid)
            for cand in candidates
            if cand.strip()
            for aid in allow
        )

    def _in_voice_hours(self) -> bool:
        """Check if current time is within voice notification hours."""
        if not self._config:
            return False
        try:
            import zoneinfo

            from genesis.env import user_timezone
            tz = zoneinfo.ZoneInfo(user_timezone())
            now = datetime.now(tz)
            start, end = self._config.voice_hours
            if start < end:
                return start <= now.hour < end
            # Wraps midnight (e.g., 9am–2am)
            return now.hour >= start or now.hour < end
        except Exception:
            logger.debug("Voice hours check failed", exc_info=True)
            return False

    async def _defer(
        self, outreach_id: str, channel: str, content: str,
        request: OutreachRequest, reason: str,
    ) -> None:
        """Hand the failed delivery to the deferred-work queue.

        Returns early WITHOUT deferring when the caller carries its own durable
        retry (``request.defer_retry=False`` — the alert-queue drain, or a
        recovery re-submission whose row is still open), so two retriers never
        own one delivery (issue #1781).

        Deliberately returns nothing. An earlier draft returned a bool and
        documented it as reaching callers via ``OutreachResult.retry_deferred``
        — a field that does not exist on that dataclass, and neither call site
        read the value. Ownership is decided by ``defer_retry`` on the way IN;
        nothing downstream needs a signal on the way out.
        """
        if not request.defer_retry:
            # The caller carries its OWN durable retry (alert-queue drain, or a
            # recovery re-submission whose row is still open) — deferring here
            # would put two retriers on one delivery (issue #1781).
            return
        if not self._deferred_queue:
            return
        try:
            # Dedup-at-defer: a repeated delivery failure of the SAME topic must
            # not enqueue a fresh row each time (2026-07 outage: 690 duplicate
            # rows for one backup-alert topic, from the recovery-worker retry
            # loop AND the alert-drain re-submit loop). Suppress when an open
            # (pending/processing) row for this topic already exists. Empty topic
            # → never suppress (can't distinguish distinct sends).
            if request.topic and await self._deferred_queue.has_open(
                "outreach_delivery",
                request.topic,
                request.category.value,
                request.signal_type,
            ):
                logger.info(
                    "Defer suppressed for %s — open deferred outreach for "
                    "topic %r already queued",
                    outreach_id, request.topic,
                )
                # Suppressed-as-duplicate still means recovery OWNS a retry for
                # this topic — the open row's delivery covers this send.
                return
            # "outreach_fallback" — deferred-queue work tag (not in model_routing.yaml).
            # No own routing chain; used for cost/event tracking only.
            await self._deferred_queue.enqueue(
                work_type="outreach_delivery",
                call_site_id="outreach_fallback",
                priority=20,
                payload=json.dumps({
                    "outreach_id": outreach_id,
                    "channel": channel,
                    "content": content,
                    "category": request.category.value,
                    "signal_type": request.signal_type,
                    "topic": request.topic,
                    # A retry keeps the subject the owner saw and the caller gave.
                    "email_subject": request.email_subject,
                    # Origin-targeted delivery must survive a transient-failure
                    # retry, or a result that failed once lands in the default
                    # surface instead of the exact origin thread it promised.
                    "target_chat_id": request.target_chat_id,
                    "target_thread_id": request.target_thread_id,
                    "peer_envelope": request.peer_envelope.encode() if request.peer_envelope else None,
                }),
                reason=reason,
                # "ttl" (not "drain"): expire_by_policy honors staleness_ttl_s
                # only for the 'ttl' policy — under 'drain' the row NEVER expired,
                # so failed-forever items accumulated (2026-07 outage). 4h covers
                # 5 retries with backoff (sum ≈ 2.35h); RecoveryOrchestrator's
                # 30-min expire_stale() sweep enforces it.
                staleness_policy="ttl",
                staleness_ttl_s=14400,
            )
        except Exception:
            logger.exception("Failed to defer outreach %s", outreach_id)
