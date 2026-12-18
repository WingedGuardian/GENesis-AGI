"""Telegram alert channel — stdlib-only implementation.

Uses urllib.request to POST to Telegram Bot API. No python-telegram-bot
dependency. The Guardian must run with minimal dependencies (stdlib + pyyaml).
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import threading
import urllib.error
import urllib.request
from collections.abc import Iterable
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from genesis.guardian.alert.base import Alert, AlertChannel, AlertSeverity

logger = logging.getLogger(__name__)

_SEVERITY_EMOJI = {
    AlertSeverity.INFO: "\u2705",        # ✅
    AlertSeverity.WARNING: "\u26a0\ufe0f",  # ⚠️
    AlertSeverity.CRITICAL: "\U0001f6a8",   # 🚨
    AlertSeverity.EMERGENCY: "\U0001f198",  # 🆘
}

_API_BASE = "https://api.telegram.org/bot{token}"


class _DisplayedText(HTMLParser):
    """Extract text from our formatter's HTML, including decoded entities."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def _display_text(text: str) -> str:
    parser = _DisplayedText()
    parser.feed(text)
    parser.close()
    return "".join(parser.parts)


def _utf16_units(text: str) -> int:
    """Length as Telegram counts it: UTF-16 code units, so a character outside the
    Basic Multilingual Plane (most emoji) counts twice. Per character, so a lone
    surrogate cannot raise the way an encode would."""
    return sum(2 if ord(ch) > 0xFFFF else 1 for ch in text)


def _cut(text: str, limit: int) -> str:
    """Bound one raw field BEFORE it is escaped, so no tag or entity is split.
    Telegram refuses a message over 4,096 UTF-16 units of parsed text, which
    would drop the alert itself; the field limits below, in the same units, sum
    to well under that (escapes parse back to one character each)."""
    if _utf16_units(text) <= limit:
        return text
    kept, used = [], 0
    for ch in text:
        used += 2 if ord(ch) > 0xFFFF else 1
        if used > limit:
            break
        kept.append(ch)
    return "".join(kept) + " … (cut)"

def _gate_id_set(value: int | Iterable[int] | None) -> frozenset[int]:
    """Gate message ids to match: one id, several (a later run re-attached to
    an earlier run's still-open prompt waits on both), or none."""
    if value is None:
        return frozenset()
    if isinstance(value, int) and not isinstance(value, bool):
        return frozenset({value})
    return frozenset(
        v for v in value if isinstance(v, int) and not isinstance(v, bool)
    )


def _is_numeric_id(value: str) -> bool:
    """A Telegram chat or thread id in its numeric form (``-100…`` or digits)."""
    value = str(value)
    digits = value[1:] if value.startswith("-") else value
    return digits.isascii() and digits.isdigit()


# Sentinel returned by _poll_for_keyword_sync when getUpdates reports a 409
# Conflict. A 409 means another consumer (the main Genesis bot) is actively
# long-polling the SAME bot token — i.e. the main bot is alive. The caller
# uses this to alert "cannot confirm Genesis is down" rather than treating it
# as "no reply yet".
CONFLICT_SENTINEL = "__CONFLICT__"

# Sentinel returned by _poll_for_keyword_sync when the owner answers a gate
# prompt that is no longer the gate being waited on (superseded or closed,
# #5348): the caller says so and keeps waiting, instead of the reply being
# silently ignored. Reported once per Telegram update on this channel
# instance (with no offset, the same update is replayed on every poll).
STALE_SENTINEL = "__STALE__"

# Inline buttons on an approval gate. A tap arrives as a callback_query whose
# data is this prefix plus the keyword the callers already branch on. A tap the
# main bot reads instead (it is up, so the Guardian is not reading) is answered
# there as not recorded (channels/telegram/_handler_messages.py).
_GATE_CALLBACK_PREFIX = "guardian:"
_GATE_KEYBOARD: dict[str, Any] = {
    "inline_keyboard": [[
        {"text": "Approve", "callback_data": f"{_GATE_CALLBACK_PREFIX}APPROVE"},
        {"text": "Deny", "callback_data": f"{_GATE_CALLBACK_PREFIX}DENY"},
    ]],
}


class TelegramAlertChannel(AlertChannel):
    """Send alerts via Telegram Bot API using stdlib urllib."""

    def __init__(
        self,
        bot_token: str,
        chat_id: str,
        thread_id: str | None = None,
        timeout_s: float = 30.0,
        sent_log_path: Path | None = None,
    ) -> None:
        self._bot_token = bot_token
        self._chat_id = chat_id
        self._thread_id = thread_id
        self._timeout = timeout_s
        self._api_base = _API_BASE.format(token=bot_token)
        # Where delivered alerts are recorded for the container to ingest
        # (alert/sent_log.py). None = not recorded (e.g. a container-side use).
        self._sent_log_path = sent_log_path
        self._sent_log_skip_warned = False
        # Opaque fingerprint of the bot + chat (+ thread) this channel's gate
        # prompts belong to (#5348): Telegram message ids are only unique per
        # chat, so a prompt id is persisted WITH this destination and only
        # re-attached to when the destination still matches — a chat/bot
        # change must issue a fresh prompt, never reuse the id in a new chat
        # where an unrelated message may carry it. Hashed, so neither the
        # token nor the chat id lands in the persisted guardian state.
        self._gate_destination = hashlib.sha256(
            f"{bot_token}\0{chat_id}\0{thread_id or ''}".encode()
        ).hexdigest()[:32]
        # Update ids already reported as stale answers, or already consumed
        # as an active gate's answer (#5348), so one replayed update is
        # answered at most once: with no offset every poll replays it, and a
        # Gate 1 answer replayed during Gate 2's wait must not read as a
        # stale reply to the now-closed Gate 1 prompt.
        self._stale_seen: set[int] = set()
        # A tap counts only from the configured chat (message ids are per
        # chat). Decided once here so the poll never parses the config: a
        # numeric id compares as int, an @name with the chat's username.
        if _is_numeric_id(chat_id):
            self._chat_numeric: int | None = int(chat_id)
            self._chat_username = ""
        else:
            self._chat_numeric = None
            self._chat_username = str(chat_id).lstrip("@").lower()

    @property
    def gate_destination(self) -> str:
        """Fingerprint of this channel's bot/chat/thread (see __init__):
        persisted beside each open gate's message id so a later run only
        re-attaches to a prompt sent to this same destination (#5348)."""
        return self._gate_destination

    async def send(self, alert: Alert) -> bool:
        """Format and send alert as HTML message to Telegram.

        AlertChannel interface contract: returns True on success. The
        underlying _send_message now returns a message_id (or None), so we
        coerce to bool here to preserve the interface.
        """
        text = self._format_alert(alert)
        loop = asyncio.get_running_loop()
        msg_id = await loop.run_in_executor(
            None, self._send_message, text, "HTML",
        )
        if msg_id is not None:
            # Off the event loop: the append takes a file lock. Guarded, because
            # the alert is already out: raising here would read as undelivered
            # and the queue would re-send it.
            try:
                await loop.run_in_executor(None, self._record_sent, _display_text(text), msg_id)
            except Exception:
                logger.warning("Could not record sent alert %s", msg_id, exc_info=True)
        return msg_id is not None

    def _record_sent(self, text: str, message_id: int) -> None:
        """Append a delivered alert to the sent log. Best-effort, never raises:
        the alert is already out, and a logging failure must not report it as
        undelivered (that would re-queue and re-send it)."""
        if self._sent_log_path is None:
            return
        if not _is_numeric_id(self._chat_id) or (
            self._thread_id and not _is_numeric_id(self._thread_id)
        ):
            # An @channel chat id (valid for Telegram) cannot key a stored row.
            # Say so once, not on every alert.
            if not self._sent_log_skip_warned:
                self._sent_log_skip_warned = True
                logger.warning("Sent alerts not recorded: chat/thread id is not numeric")
            return
        try:
            from genesis.guardian.alert.sent_log import append_sent

            append_sent(
                self._sent_log_path,
                chat_id=int(self._chat_id),
                thread_id=int(self._thread_id) if self._thread_id else None,
                message_id=message_id,
                text=text,
                kind="alert",
            )
        except Exception:
            logger.warning("Could not record sent alert %s", message_id, exc_info=True)

    async def send_text(self, text: str) -> int | None:
        """Send a plain message and return its message_id (or None on failure).

        Used by the recovery-approval gate to send a prompt the user must
        REPLY to (the gate's message_id is the reply target). The text is
        sent with HTML parse mode so the existing bold/escape conventions
        work, matching `send`.
        """
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, self._send_message, text, "HTML",
        )

    async def send_gate(self, text: str) -> int | None:
        """Send an approval prompt with Approve/Deny buttons; return its message_id.

        A tap is read by `poll_for_keyword`, as is a typed APPROVE/DENY reply
        to the message (kept as a backup route).
        """
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, self._send_message, text, "HTML", _GATE_KEYBOARD,
        )

    async def close_gate(self, gate_message_id: int) -> None:
        """Remove a gate's buttons once its wait is over, whatever ended it, so
        no tap is offered that nothing will read. Best effort, never raises."""
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(
            None, self._api_call, "editMessageReplyMarkup",
            {"chat_id": self._chat_id, "message_id": gate_message_id},
        )

    def _api_call(self, method: str, payload: dict[str, Any]) -> bool:
        """A side call (answer a tap, drop buttons). Never raises: its failure,
        common for a stale tap, must not decide or lose a gate's answer."""
        req = urllib.request.Request(  # noqa: S310 - stdlib-only guardian; https endpoint from config
            f"{self._api_base}/{method}", data=json.dumps(payload).encode("utf-8"),
            method="POST", headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:  # noqa: S310 - stdlib-only guardian; https endpoint from config
                return bool(json.loads(resp.read()).get("ok"))
        except Exception as exc:
            logger.info("Telegram %s failed (ignored): %s", method, exc)
            return False

    def _chat_matches(self, chat: object) -> bool:
        if not isinstance(chat, dict):
            return False
        if self._chat_numeric is not None:
            return chat.get("id") == self._chat_numeric
        username = chat.get("username")
        return isinstance(username, str) and username.lower() == self._chat_username

    def _gate_tap(
        self, update: dict, gate_message_ids: frozenset[int], keywords: frozenset[str]
    ):
        """(keyword, callback id) for a tap on a waited-on gate's button, else None."""
        query = update.get("callback_query")
        if not isinstance(query, dict):
            return None
        message = query.get("message")
        if not isinstance(message, dict) or message.get("message_id") not in gate_message_ids:
            return None
        if not self._chat_matches(message.get("chat")):
            return None
        data = query.get("data")
        if not isinstance(data, str) or not data.startswith(_GATE_CALLBACK_PREFIX):
            return None
        keyword = data[len(_GATE_CALLBACK_PREFIX):]
        if keyword not in keywords:
            return None
        return keyword, query.get("id")

    async def poll_for_keyword(
        self,
        gate_message_id: int | Iterable[int],
        keywords: frozenset[str],
        timeout_s: int = 25,
        stale_message_ids: int | Iterable[int] = (),
    ) -> str | None:
        """Async wrapper over _poll_for_keyword_sync (mirrors `send`).

        Returns the matched keyword (uppercased), CONFLICT_SENTINEL on a 409
        getUpdates conflict, STALE_SENTINEL for a first answer to a stale
        (closed/superseded) prompt in ``stale_message_ids``, or None if no
        matching reply arrived in this long-poll window.
        """
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, self._poll_for_keyword_sync, gate_message_id, keywords, timeout_s,
            stale_message_ids,
        )

    async def test_connectivity(self) -> bool:
        """Test Telegram API connectivity via getMe."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._test_connectivity_sync)

    def _test_connectivity_sync(self) -> bool:
        """Synchronous connectivity test."""
        try:
            url = f"{self._api_base}/getMe"
            req = urllib.request.Request(url, method="GET")  # noqa: S310 - stdlib-only guardian; https endpoint from config
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:  # noqa: S310 - stdlib-only guardian; https endpoint from config
                data = json.loads(resp.read())
                return data.get("ok", False)
        except Exception as exc:
            logger.warning("Telegram connectivity test failed: %s", exc)
            return False

    def _format_alert(self, alert: Alert) -> str:
        """Format alert as HTML for Telegram."""
        emoji = _SEVERITY_EMOJI.get(alert.severity, "")
        parts = [f"{emoji} <b>Guardian: {html.escape(_cut(alert.title, 200))}</b>"]

        if alert.body:
            parts.append(f"\n{html.escape(_cut(alert.body, 2000))}")

        if alert.failed_probes:
            probes = html.escape(_cut(", ".join(alert.failed_probes), 1000))
            parts.append(f"\n<b>Failed probes:</b> {probes}")

        if alert.duration_s is not None:
            if alert.duration_s < 60:
                duration = f"{alert.duration_s:.0f}s"
            elif alert.duration_s < 3600:
                duration = f"{alert.duration_s / 60:.0f}m"
            else:
                duration = f"{alert.duration_s / 3600:.1f}h"
            parts.append(f"<b>Duration:</b> {duration}")

        if alert.likely_cause:
            parts.append(f"<b>Likely cause:</b> {html.escape(_cut(alert.likely_cause, 500))}")

        if alert.proposed_action:
            parts.append(
                f"<b>Proposed action:</b> {html.escape(_cut(alert.proposed_action, 100))}"
            )

        return "\n".join(parts)

    def _send_message(
        self, text: str, parse_mode: str = "HTML",
        reply_markup: dict[str, Any] | None = None,
    ) -> int | None:
        """Send a message via Telegram sendMessage API.

        Returns the sent message_id on success, or None on failure. The
        message_id is what the approval gate polls taps and replies for.
        """
        url = f"{self._api_base}/sendMessage"
        payload: dict[str, Any] = {
            "chat_id": self._chat_id,
            "text": text,
            "parse_mode": parse_mode,
            "disable_web_page_preview": True,
        }
        if self._thread_id:
            payload["message_thread_id"] = int(self._thread_id)
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup

        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(  # noqa: S310 - stdlib-only guardian; https endpoint from config
            url, data=data, method="POST",
            headers={"Content-Type": "application/json"},
        )

        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:  # noqa: S310 - stdlib-only guardian; https endpoint from config
                result = json.loads(resp.read())
                if result.get("ok"):
                    msg_id = result.get("result", {}).get("message_id")
                    return int(msg_id) if msg_id is not None else None
                logger.warning("Telegram API returned not ok: %s", result)
                return None
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            logger.error(
                "Telegram sendMessage failed: HTTP %d: %s", exc.code, body,
                exc_info=True,
            )
            # Retry without HTML on parse error
            if exc.code == 400 and "can't parse" in body.lower() and parse_mode == "HTML":
                logger.info("Retrying as plain text")
                return self._send_message(
                    _display_text(text),
                    parse_mode="",
                    reply_markup=reply_markup,
                )
            return None
        except Exception as exc:
            logger.error("Telegram sendMessage failed: %s", exc, exc_info=True)
            return None

    def _answer_tap(self, query_id: object, text: str = "Received") -> None:
        """Answer a tap on a separate thread (see the poll's tap path): the
        acknowledgement is cosmetic and must never delay or lose a keyword."""
        if query_id:
            threading.Thread(
                target=self._api_call,
                args=("answerCallbackQuery",
                      {"callback_query_id": query_id, "text": text}),
                daemon=True,
            ).start()

    def _remember_update(self, update: dict) -> None:
        """Record an update id as dealt with (stale-reported or consumed as
        an active answer), without advancing the shared bot offset."""
        update_id = update.get("update_id")
        if not isinstance(update_id, int) or isinstance(update_id, bool):
            return
        if len(self._stale_seen) >= 1000:  # bound a very long wait's memory
            self._stale_seen.clear()
        self._stale_seen.add(update_id)

    def _first_stale(self, update: dict) -> bool:
        """True once per update id for a stale answer (#5348). An update
        without an integer id cannot be deduped and is reported each poll."""
        update_id = update.get("update_id")
        if not isinstance(update_id, int) or isinstance(update_id, bool):
            return True
        if update_id in self._stale_seen:
            return False
        self._remember_update(update)
        return True

    def _poll_for_keyword_sync(
        self,
        gate_message_id: int | Iterable[int],
        keywords: frozenset[str],
        timeout_s: int = 25,
        stale_message_ids: int | Iterable[int] = (),
    ) -> str | None:
        """Long-poll getUpdates for a button tap on, or a keyword REPLY to, the gate message.

        Reads updates via getUpdates with a server-side long-poll
        (``timeout``=timeout_s). Critically, NO ``offset`` is sent: the main
        Genesis bot shares this token and owns the global update offset.
        Advancing the offset here would consume/ack updates the main bot must
        see, dropping its messages. We instead filter on
        ``message.reply_to_message.message_id == gate_message_id`` to find
        only replies to our own gate prompt — which the main bot's handlers
        ignore — so we never need to ack.

        SHARED-TOKEN SAFETY (offset's sibling): ``allowed_updates`` is *also*
        sticky and bot-global, so we must NEVER narrow it here. Sending
        ["message"] once silently disabled the main bot's ``callback_query``
        (inline-button) delivery for ~5 days (#666 regression). We send an empty
        list, which Telegram treats as the default set (message + callback_query
        + …; the main bot sends the same) — never narrowing it to fewer types
        than that. Sending it on every poll also re-sets the
        filter to that default, so taps are subscribed for as long as a gate
        waits; the Bot API does not report the filter to a polling bot, so a
        test pins this value.

        A tap counts only on the gate message's own button, in the configured
        chat. It is answered ("Received") on a separate thread, in a call that
        cannot raise, so the acknowledgement neither delays the keyword (a tap
        just before a deadline stays on time) nor can lose it (a stale tap's
        answer often fails, and with no offset the same update returns every
        poll, so a lost keyword would leave the gate unanswerable).

        Returns:
            - the matched keyword (uppercased) if a tap or reply matches one
              of the gate ids (one id, or several when a later run waits on an
              earlier run's still-open prompt as well as its own, #5348),
            - STALE_SENTINEL for the first tap/reply to a stale gate id,
            - CONFLICT_SENTINEL on HTTP 409 (main bot is long-polling the same
              token — proof it's alive),
            - None if no matching reply arrived in this window (caller loops).
        """
        gate_ids = _gate_id_set(gate_message_id)
        stale_ids = _gate_id_set(stale_message_ids) - gate_ids
        url = f"{self._api_base}/getUpdates"
        payload: dict[str, Any] = {
            "timeout": timeout_s,
            # Empty list = Telegram's default update set (includes message AND
            # callback_query). Do NOT narrow this to ["message"]: allowed_updates
            # is sticky + bot-global and this token is shared with the main bot,
            # so narrowing it disables the main bot's inline-button callbacks (#666).
            "allowed_updates": [],
        }
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(  # noqa: S310 - stdlib-only guardian; https endpoint from config
            url, data=data, method="POST",
            headers={"Content-Type": "application/json"},
        )

        # getUpdates blocks server-side up to timeout_s; give the socket a
        # margin beyond the long-poll window so a slow round-trip is not cut
        # short and misreported as "no reply".
        socket_timeout = max(self._timeout, timeout_s + 10)

        try:
            with urllib.request.urlopen(req, timeout=socket_timeout) as resp:  # noqa: S310 - stdlib-only guardian; https endpoint from config
                result = json.loads(resp.read())
            if not result.get("ok"):
                logger.warning("Telegram getUpdates returned not ok: %s", result)
                return None
            for update in result.get("result", []):
                if not isinstance(update, dict):
                    continue
                tap = self._gate_tap(update, gate_ids, keywords)
                if tap is not None:
                    keyword, query_id = tap
                    # Consumed as this gate's answer: remember the update so
                    # its replay during a later gate's wait (its prompt now
                    # stale) is not reported as a stale reply (#5348).
                    self._remember_update(update)
                    # Off the answer path: the acknowledgement is cosmetic
                    # and can take up to the socket timeout, which must
                    # never turn a tap made before a deadline into a late one.
                    self._answer_tap(query_id)
                    return keyword
                stale_tap = self._gate_tap(update, stale_ids, keywords) if stale_ids else None
                if stale_tap is not None:
                    if self._first_stale(update):
                        self._answer_tap(stale_tap[1], "No longer active")
                        return STALE_SENTINEL
                    continue
                message = update.get("message")
                if not isinstance(message, dict):
                    continue
                # Message ids are per chat: a reply counts only in the gate's chat.
                if not self._chat_matches(message.get("chat")):
                    continue
                reply_to = message.get("reply_to_message")
                if not isinstance(reply_to, dict):
                    continue
                text = message.get("text")
                if not isinstance(text, str):
                    continue
                candidate = text.strip().upper()
                if candidate not in keywords:
                    continue
                replied_to = reply_to.get("message_id")
                if replied_to in gate_ids:
                    self._remember_update(update)  # consumed, see the tap path
                    return candidate
                if replied_to in stale_ids and self._first_stale(update):
                    return STALE_SENTINEL
            return None
        except urllib.error.HTTPError as exc:
            if exc.code == 409:
                # Conflict: another getUpdates consumer (the main Genesis bot)
                # is polling the same token. The main bot being alive is itself
                # diagnostic — surface it to the caller, do not treat as silence.
                logger.warning(
                    "Telegram getUpdates 409 Conflict — main bot is polling "
                    "the same token (Genesis likely alive)",
                )
                return CONFLICT_SENTINEL
            body = exc.read().decode("utf-8", errors="replace")
            logger.error(
                "Telegram getUpdates failed: HTTP %d: %s", exc.code, body,
            )
            return None
        except Exception as exc:
            logger.error("Telegram getUpdates failed: %s", exc, exc_info=True)
            return None
