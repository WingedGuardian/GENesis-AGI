"""Owner approval of a card release or a relayed action: one Telegram tap, in server memory.

``PaymentApprovalRegistry.request(fields)`` builds the message text in code,
sends it to the owner's private chat with ``parse_mode=None`` and an Approve
button carrying ``payapprove:<nonce>``, and waits for one of three outcomes:
``granted``, ``refused`` or ``expired`` (no tap within ``DEFAULT_TIMEOUT_S``).

Two message kinds. ``CARD`` (the default) is the card release: its text, its
one Approve button and its ``approval_*`` audit rows are unchanged. ``ACTION``
is one relayed purchase action (``payments/action.py``): its own header and
footer, a Deny button (``paydeny:<nonce>``) beside Approve, a fourth outcome
``denied``, and ``action_*`` rows only. A Deny passes the same checks as an
Approve; on a card nonce, which shows no Deny button, it refuses the release.

The pending request records the chat id, message id and text of the Message
Telegram RETURNED for the send, so a tap counts only when it comes from that
exact, unedited message. ``handle_tap`` grants only when every check holds:
the tapper is the owner (the first id of ``TELEGRAM_ALLOWED_USERS``, in
written order), the nonce is pending, the message is accessible, its chat id,
message id and text equal the record, and ``edit_date`` is unset. Any other
tap on a pending nonce refuses it; a nonce answers one tap only. Nothing is
persisted: a restart forgets every nonce, so an old button refuses.

This path never uses the outreach pipeline (it rewrites text and picks the
chat), ``AutonomousCliApprovalGate._send_request`` or ``ReplyWaiter``, and
writes no ``approval_requests`` row. ``PAYMENT_APPROVAL_ACTION_TYPE`` is still
registered in the gate's approve-all denylist, ``refuse_generic`` and both
dashboard approval filters, so a row of this type could never be resolved
generically if one were ever written.

Every request, grant, refusal and expiry is written to ``payment_vault_events``
through the vault service's own connection (``attach_audit``). Rows are
value-light: the shown fields only as lengths, plus the caller's plain
``audit_detail``. Nothing with 12 or more digits in a run is sent or recorded
(``holds_long_digit_run``). It fails
closed: with no audit, or no bot attached (Telegram off or failed), every
request is refused, and a grant whose audit row cannot be written is refused.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import secrets
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal

from genesis.payments.vault_store import CARD_REF

logger = logging.getLogger(__name__)

PAYMENT_APPROVAL_ACTION_TYPE = "payment_card_release"
CALLBACK_PREFIX = "payapprove:"
DENY_PREFIX = "paydeny:"
DEFAULT_TIMEOUT_S = 10 * 60
# sendMessage text is "1-4096 characters after entities parsing"; Telegram
# counts UTF-16 code units, so a text over this is refused, never split.
_TG_MAX_UTF16 = 4096

GRANTED, REFUSED, EXPIRED, DENIED = "granted", "refused", "expired", "denied"
CARD, ACTION = "card", "action"
# The audit event each kind writes for each transition. None: the action
# manager writes that row itself (it cancelled the request, and knows why).
_EVENTS = {
    CARD: {
        "requested": "approval_requested",
        "granted": "approval_granted",
        "refused": "approval_refused",
        "expired": "approval_expired",
        "denied": "approval_refused",
        "cancelled": "approval_refused",
    },
    ACTION: {
        "requested": "action_requested",
        "granted": "action_granted",
        "refused": "action_refused",
        "expired": "action_expired",
        "denied": "action_denied",
        "cancelled": None,
    },
}
# The card-number guard for everything this module sends or records. A value is
# refused when it holds 12 or more digits (any Unicode digit, ``str.isdigit``,
# so fullwidth and other scripts count) with nothing between them but
# characters that are neither letters nor digits: any space, dash, dot or other
# separator keeps the run going, a letter ends it. Deliberately stricter than
# ``security.card_shapes`` (no brand, length or Luhn test, any separator), so a
# 12+ digit order number, phone number or timestamp in a field is refused too.
# That fails safe: the caller shows less, never a card number.
_DIGIT_RUN_LIMIT = 12
_SETTLED_KINDS = 64  # how many settled nonces remember their kind, for a late tap
_NONCE_SHAPE = re.compile(r"[A-Za-z0-9_-]{1,64}")

Audit = Callable[[str, dict | None], Awaitable[bool]]


@dataclass
class _Pending:
    future: asyncio.Future
    chat_id: int | None = None  # None until the send returns
    message_id: int | None = None
    text: str | None = None
    detail: dict = field(default_factory=dict)
    kind: str = CARD


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def holds_long_digit_run(text: str) -> bool:
    """True if ``text`` has ``_DIGIT_RUN_LIMIT`` digits joined only by non-alphanumerics."""
    run = 0
    for ch in text:
        if ch.isdigit():
            run += 1
            if run >= _DIGIT_RUN_LIMIT:
                return True
        elif ch.isalnum():
            run = 0
    return False


def _safe_str(value: str) -> str:
    # One line per value: a newline or other control character could draw a
    # line that reads as part of this message's own text.
    if not value.isprintable():
        raise ValueError("a value holds a control character")
    if holds_long_digit_run(value):
        raise ValueError("a value holds 12 or more digits")
    return value


def build_text(fields: Mapping[str, str]) -> str:
    """The card approval message. Raises ValueError on a field it will not show."""
    return _build(
        "Payment approval", fields, "Tap Approve to release the card for this payment, once."
    )


def build_action_text(fields: Mapping[str, str]) -> str:
    """The relayed-action approval message, with the same guards as ``build_text``."""
    return _build(
        "Purchase approval (relayed)",
        fields,
        "Approve lets this one action go through, once. Deny refuses.",
    )


def _build(header: str, fields: Mapping[str, str], footer: str) -> str:
    if not fields:
        raise ValueError("no fields")
    lines = [header]
    for key, value in fields.items():
        if not isinstance(key, str) or not isinstance(value, str) or not key or not value:
            raise ValueError("fields must be non-empty strings")
        lines.append(_safe_str(f"{key}: {value}"))
    lines.append(footer)
    text = "\n".join(lines)
    if holds_long_digit_run(text):  # a newline joins runs too: check the message whole
        raise ValueError("the message holds 12 or more digits")
    if _utf16_len(text) > _TG_MAX_UTF16:
        raise ValueError("the message is over Telegram's 4096-character limit")
    return text


def _is_card_ref(value) -> bool:
    """A plain str shaped exactly like a vault card ref (see ``_audit_detail``)."""
    return type(value) is str and CARD_REF.fullmatch(value) is not None


def _audit_detail(detail: Mapping | None) -> dict:
    """The caller's value-light audit facts: plain values, one level of dict.

    For ``card_ref``, host, amount, the label or last four digits already shown,
    and the requesting process. Free text (a page title) does not belong here;
    the shown fields are recorded only as lengths. Every value passes the digit
    guard: a str as written, a number on its decimal form (a short int such as
    a pid passes, an int or float card number does not). Any other type is
    refused, and so are NaN, infinities, a Decimal beyond 64 digits of
    exponent, and two keys that stringify alike.

    One exemption: the top-level ``card_ref`` key, when its value is a plain str
    that fullmatches the vault's ``CARD_REF`` (``card_`` and 12 hex characters).
    A generated ref is all digits about 0.36% of the time, and 12 digits cannot
    hold a card number (13 to 19). Any other key, a nested ``card_ref``, or a
    value of any other shape still passes the guard.
    """
    def number(value):
        # The exact base type first, so a subclass's __str__ cannot hide its digits.
        if isinstance(value, bool):
            return bool(value)
        if isinstance(value, int):
            return int.__int__(value)
        value = float.__float__(value) if isinstance(value, float) else Decimal(value)
        finite = math.isfinite(value) if isinstance(value, float) else value.is_finite()
        if not finite or (isinstance(value, Decimal) and abs(value.adjusted()) > 64):
            raise ValueError("an audit number is not a plain finite number")
        # Also the fixed-point form: an exponent form shows no run, the fixed-point one does.
        for form in (str(value), format(value, "f")):
            _safe_str(form)
        return str(value) if isinstance(value, Decimal) else value

    def mapping(items, depth):
        out: dict = {}
        for k, v in items:
            key = _safe_str(str(k))
            if key in out:
                raise ValueError("two audit keys collide")
            if depth == 0 and type(k) is str and k == "card_ref" and _is_card_ref(v):
                out[key] = v
            else:
                out[key] = clean(v, depth)
        return out

    def clean(value, depth):
        if value is None:
            return None
        if isinstance(value, str):
            return _safe_str(str.__str__(value))
        if isinstance(value, bool | int | float | Decimal):
            value = number(value)
            if isinstance(value, int) and not isinstance(value, bool):
                _safe_str(str(value))
            return value
        if isinstance(value, Mapping) and depth == 0:
            return mapping(value.items(), 1)
        raise ValueError("an audit value is not a plain value")

    return mapping((detail or {}).items(), 0)


class PaymentApprovalRegistry:
    """Pending card-release approvals, in memory, matched to the message sent."""

    def __init__(self, *, timeout_s: float = DEFAULT_TIMEOUT_S) -> None:
        self._timeout_s = timeout_s
        self._bot = None
        self._owner: int | None = None
        self._audit: Audit | None = None
        self._stopping: Callable[[], bool] = lambda: False
        self._pending: dict[str, _Pending] = {}
        self._settled: OrderedDict[str, str] = OrderedDict()  # nonce -> kind, newest last
        self._writes: set[asyncio.Task] = set()  # shielded audit writes still running

    def attach_audit(self, audit: Audit) -> None:
        self._audit = audit

    def attach_bot(self, bot, owner_id: int, *, stopping: Callable[[], bool] | None = None) -> None:
        """``stopping`` is the adapter's shutdown flag, so the send heals a closed client."""
        self._bot, self._owner = bot, owner_id
        self._stopping = stopping or (lambda: False)

    def ready(self) -> bool:
        """A request could be sent now: an audit and a bot are attached."""
        return self._audit is not None and self._bot is not None and self._owner is not None

    async def _record(self, event: str | None, detail: dict) -> bool:
        """Write one audit row; shielded, so cancelling the caller never cancels the write.

        The row still lands and the vault connection is never left between an
        INSERT and its COMMIT; the cancellation still reaches the caller. A
        ``None`` event is a row its kind leaves to the caller: nothing is written.
        """
        if event is None:
            return True
        if self._audit is None:
            return False
        return await asyncio.shield(self._spawn(event, detail))

    async def _complete(self, *writes: asyncio.Task | tuple[str, dict]) -> bool:
        """Cleanup writes, in order, run to the end; True if a cancel arrived meanwhile.

        For a cleanup or cancel path. Each write is a held task (or an
        ``(event, detail)`` pair, spawned only when its turn comes) awaited
        through a shield in a loop, so a further cancel never reaches the write
        and never skips the next one. The caller re-raises once afterwards.
        """
        cancelled = False
        for write in writes:
            if isinstance(write, tuple):
                if self._audit is None or write[0] is None:
                    continue
                write = self._spawn(*write)
            while not write.done():
                try:
                    await asyncio.shield(write)
                except asyncio.CancelledError:
                    cancelled = True
        return cancelled

    def _spawn(self, event: str, detail: dict) -> asyncio.Task:
        task = asyncio.ensure_future(self._write(event, detail))
        self._writes.add(task)  # held, so a write its caller abandoned is not collected
        task.add_done_callback(self._writes.discard)
        return task

    async def _write(self, event: str, detail: dict) -> bool:
        try:
            return bool(await self._audit(event, detail))
        except Exception as exc:  # noqa: BLE001 - a lost row is a refusal, never a crash
            logger.error("payment approval audit failed (%s)", type(exc).__name__)
            return False

    async def request(
        self,
        fields: Mapping[str, str],
        *,
        audit_detail: Mapping | None = None,
        timeout_s: float | None = None,
        kind: str = CARD,
    ) -> str:
        """Ask the owner; return ``granted``, ``refused``, ``expired`` or (ACTION) ``denied``.

        ``fields`` are shown in the message; ``audit_detail`` is recorded (see
        ``_audit_detail``). Both pass the digit-run guard or the request is refused.
        ``timeout_s`` replaces the registry's deadline for this request.
        """
        events = _EVENTS[kind]  # KeyError: a kind this module does not know
        nonce = secrets.token_urlsafe(16)
        detail: dict = {"nonce": nonce}
        if self._bot is None or self._owner is None:
            await self._record(events["refused"], {**detail, "reason": "telegram unavailable"})
            return REFUSED
        try:
            text = build_text(fields) if kind == CARD else build_action_text(fields)
            detail.update(_audit_detail(audit_detail))
        except ValueError as exc:  # the messages are this module's own fixed texts
            await self._record(events["refused"], {**detail, "reason": str(exc)})
            return REFUSED
        detail["nonce"] = nonce
        detail["field_lengths"] = {k: len(v) for k, v in fields.items()}
        # Shielded like every row; on a cancel, wait for it so the closing
        # refusal lands after it, then let the cancel through.
        write = self._spawn(events["requested"], detail) if self._audit else None
        try:
            requested = bool(write) and await asyncio.shield(write)
        except asyncio.CancelledError:
            await self._complete(
                write, (events["cancelled"], {**detail, "reason": "requester cancelled"})
            )
            raise
        if not requested:
            return REFUSED  # no trail, no request: nothing was sent
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup

        from genesis.channels.telegram.transport.send import (
            safe_send_message,
            send_with_client_heal,
        )

        pending = _Pending(asyncio.get_running_loop().create_future(), detail=detail, kind=kind)
        # Registered before the send: a tap that races the send's response
        # finds the nonce and refuses it rather than being answered "unknown"
        # while the request stays open.
        self._pending[nonce] = pending
        try:
            try:
                buttons = [InlineKeyboardButton("Approve", callback_data=CALLBACK_PREFIX + nonce)]
                if kind == ACTION:
                    buttons.append(InlineKeyboardButton("Deny", callback_data=DENY_PREFIX + nonce))
                markup = InlineKeyboardMarkup([buttons])
                # The adapter's own path: rebuilds a shutdown-closed client once.
                msg = await send_with_client_heal(
                    self._bot,
                    lambda: safe_send_message(
                        self._bot, self._owner, text, parse_mode=None, reply_markup=markup
                    ),
                    stopping=self._stopping,
                )
            except Exception as exc:  # noqa: BLE001 - a failed send is a refusal
                msg, why = None, f"send failed ({type(exc).__name__})"
            else:
                why = "send failed"
            if pending.future.done():  # a tap raced the send; handle_tap recorded it
                return pending.future.result()
            if msg is None or getattr(msg, "text", None) is None:
                self._pending.pop(nonce, None)
                pending.future.set_result(REFUSED)
                await self._record(events["refused"], {**detail, "reason": why})
                return REFUSED
            pending.chat_id, pending.message_id, pending.text = (
                msg.chat.id,
                msg.message_id,
                msg.text,
            )
            # The deadline belongs to this wait, not to the dict: a tap that
            # popped the nonce and then died cannot leave it waiting forever.
            try:
                return await asyncio.wait_for(
                    asyncio.shield(pending.future),
                    self._timeout_s if timeout_s is None else timeout_s,
                )
            except TimeoutError:
                if pending.future.done():  # a tap settled it as the deadline fired
                    return pending.future.result()
                pending.future.set_result(EXPIRED)  # a tap still writing its grant row loses
                await self._record(events["expired"], detail)
                return EXPIRED
        finally:
            self._pending.pop(nonce, None)
            self._remember_kind(nonce, kind)
            if not pending.future.done():  # the requester was cancelled: no grant can land
                pending.future.cancel()
                if await self._complete(
                    (events["cancelled"], {**detail, "reason": "requester cancelled"})
                ):
                    raise asyncio.CancelledError  # a further cancel, re-raised once

    def _remember_kind(self, nonce: str, kind: str) -> None:
        self._settled[nonce] = kind
        while len(self._settled) > _SETTLED_KINDS:
            self._settled.popitem(last=False)

    async def notify(self, text: str) -> bool:
        """Tell the owner something, with no button: True if Telegram took the message.

        For the release flow's own fixed texts. The same guards as a request:
        one plain-text message to the owner, nothing with a long digit run.
        """
        if self._bot is None or self._owner is None:
            return False
        if holds_long_digit_run(text) or _utf16_len(text) > _TG_MAX_UTF16:
            return False
        from genesis.channels.telegram.transport.send import (
            safe_send_message,
            send_with_client_heal,
        )

        try:
            msg = await send_with_client_heal(
                self._bot,
                lambda: safe_send_message(self._bot, self._owner, text, parse_mode=None),
                stopping=self._stopping,
            )
        except Exception as exc:  # noqa: BLE001 - a lost notice is logged, never raised
            logger.error("payment notice send failed (%s)", type(exc).__name__)
            return False
        return msg is not None

    def _mismatch(self, pending: _Pending, user_id: int | None, message) -> str | None:
        """Why this tap must not grant, or None."""
        if self._owner is None or user_id != self._owner:
            return "not the owner"
        if pending.message_id is None:
            return "tapped before the send returned"
        # InaccessibleMessage (date 0) carries no text or edit state to check.
        if message is None or getattr(message, "is_accessible", False) is not True:
            return "message inaccessible"
        if message.chat.id != pending.chat_id:
            return "other chat"
        if message.message_id != pending.message_id:
            return "other message"
        if message.edit_date is not None:
            return "message edited"
        if message.text != pending.text:
            return "text changed"
        return None

    async def handle_tap(
        self, nonce: str, user_id: int | None, message, *, deny: bool = False
    ) -> str:
        """Settle one tap: ``granted``, ``denied`` or ``refused``. Any tap consumes the nonce.

        ``deny`` is a Deny tap. It passes the same checks as an Approve; on a
        CARD nonce (no Deny button was sent) it refuses the release.
        """
        pending = self._pending.pop(nonce, None)  # before any await: one tap only
        if pending is not None:
            self._remember_kind(nonce, pending.kind)
        if pending is None:  # never sent, already settled, or from before a restart
            kind = self._settled.get(nonce, CARD) if isinstance(nonce, str) else CARD
            await self._record(
                _EVENTS[kind]["refused"],
                {
                    "nonce": nonce if _NONCE_SHAPE.fullmatch(nonce) else None,
                    "reason": "unknown nonce",
                    "tapper": user_id,
                },
            )
            return REFUSED
        events = _EVENTS[pending.kind]
        closed = False  # True once this tap wrote its own terminal row
        try:
            reason = self._mismatch(pending, user_id, message)
            if reason is None and pending.future.done():  # the requester stopped waiting
                reason = "the request is no longer waiting"
            if reason is None and deny:
                if pending.kind != ACTION:
                    reason = "deny on a card release"
                else:
                    # A Deny settles before its row: a failed write still refuses.
                    pending.future.set_result(DENIED)
                    await self._record(events["denied"], {**pending.detail, "tapper": user_id})
                    return DENIED
            if reason is None:
                if not await self._record(events["granted"], pending.detail):
                    reason = "the audit write failed"
                elif pending.future.done():  # expired or gone while the row was written
                    reason = "requester gone after grant row"
            if reason is None:
                pending.future.set_result(GRANTED)
                return GRANTED
            await self._record(
                events["refused"], {**pending.detail, "reason": reason, "tapper": user_id}
            )
            closed = True
            return REFUSED
        finally:
            # A cancelled or failed tap still settles the request it consumed,
            # and closes its trail.
            if not pending.future.done():
                pending.future.set_result(REFUSED)
                if not closed and await self._complete(
                    (events["refused"], {**pending.detail, "reason": "tap interrupted"})
                ):
                    raise asyncio.CancelledError  # a further cancel, re-raised once


async def start_payment_services(runtime):
    """For ``serve()``: the registry, then the vault service whose connection audits it."""
    from genesis.payments.vault_service import start_vault_service

    registry = PaymentApprovalRegistry()
    return registry, await start_vault_service(runtime, registry)


def attach_telegram(registry: PaymentApprovalRegistry | None, adapter, config: dict) -> None:
    """After Telegram starts: attach its bot, with the owner = first allowlist id as written."""
    owner = (config.get("allowed_users_ordered") or (None,))[0]
    if registry is not None and owner is not None and getattr(adapter, "_app", None) is not None:
        registry.attach_bot(adapter._app.bot, owner, stopping=lambda: adapter._stopping)
