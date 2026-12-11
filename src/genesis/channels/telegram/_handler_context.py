"""HandlerContext — shared state for V2 Telegram handlers."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from genesis.channels.telegram._progress import halts

if TYPE_CHECKING:
    import aiosqlite
    from telegram import Update

    from genesis.cc.conversation import ConversationLoop
    from genesis.cc.types import StreamEvent
    from genesis.channels.telegram._progress import TurnProgress
    from genesis.channels.telegram.adapter_v2 import TelegramAdapterV2
    from genesis.channels.telegram.transport.streaming import DraftStreamer
    from genesis.channels.telegram.transport.typing_breaker import TypingCircuitBreaker
    from genesis.channels.telegram.transport.update_dedupe import TelegramUpdateDedupe
    from genesis.channels.voice import VoiceDeliveryHelper


log = logging.getLogger(__name__)

# The argument that says what a tool call is doing, in the order tools use them.
# The voice handler echoes the transcript as a bot message: owner words, never
# Genesis text, so a reply to it is not a reply to Genesis.
TRANSCRIPT_ECHO = "\U0001f3a4 "
_PREVIEW_KEYS = ("description", "command", "file_path", "path", "pattern", "query", "url")


def _tool_preview(tool_input: object) -> str:
    """One line naming what a tool call works on; the streamer shortens it."""
    if not isinstance(tool_input, dict):
        return ""
    for key in _PREVIEW_KEYS:
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


_QUOTED_KINDS = frozenset({"blockquote", "expandable_blockquote", "pre"})


def quoted_as_markdown(text: str, entities) -> str:
    """*text* with each blockquote or pre entity span as a Markdown block, padded
    with blank lines (an unpadded quote would absorb the next line). Entity
    offsets are UTF-16 code units, as Telegram counts them."""
    # Outer span first on equal starts, so a span nested at its start is skipped
    # inside it rather than cutting it short.
    spans = sorted(
        (
            (e.offset, e.offset + e.length, str(e.type))
            for e in entities
            if str(getattr(e, "type", "")) in _QUOTED_KINDS
        ),
        key=lambda span: (span[0], -span[1]),
    )
    if not spans:
        return text
    units = text.encode("utf-16-le")
    out, pos = [], 0
    for start, end, kind in spans:
        if start < pos:  # nested in a span already written
            continue
        out.append(units[2 * pos : 2 * start].decode("utf-16-le", "replace"))
        body = units[2 * start : 2 * end].decode("utf-16-le", "replace")
        if kind == "pre":
            longest = max((len(run) for run in re.findall(r"`+", body)), default=0)
            fence = "`" * max(3, longest + 1)
            block = f"{fence}\n{body}\n{fence}"
        else:
            block = "\n".join(f"> {line}" for line in body.split("\n"))
        out.append(f"\n\n{block}\n\n")
        pos = end
    out.append(units[2 * pos :].decode("utf-16-le", "replace"))
    return "".join(out)


@dataclass
class HandlerContext:
    """Shared state replacing closure variables in make_handlers_v2."""

    loop: ConversationLoop
    allowed_users: set[int]
    whisper_model: str
    voice_helper: VoiceDeliveryHelper | None = None
    adapter: TelegramAdapterV2 | None = None
    reply_waiter: object | None = None
    engagement_tracker: object | None = None
    db: aiosqlite.Connection | None = None
    typing_breaker: TypingCircuitBreaker | None = None
    dedupe: TelegramUpdateDedupe | None = None
    # Autonomous CLI approval gate — injected by the channels bridge so
    # ``handle_callback_query`` can resolve ``cli_approve:{id}`` buttons
    # and the text-message handler can resolve bare "approve"/"reject"
    # typed into the Approvals topic.  Optional: if unset, approvals fall
    # back to dashboard-only resolution.
    autonomous_cli_gate: object | None = None
    # Thread ID of the "Approvals" supergroup topic — needed so the text
    # handler only resolves bare approve/reject messages *inside* that
    # topic, not general conversation.  Set alongside autonomous_cli_gate.
    approvals_thread_id: int | None = None
    # Proposal approval workflow — injected by the channels bridge so
    # quote-replies to ego proposal digests can resolve proposals inline.
    proposal_workflow: object | None = None
    # Card-release approval (payments/approval.py); None on the legacy bridge.
    payment_approvals: object | None = None
    # The owner: the first TELEGRAM_ALLOWED_USERS id as written (bridge_config).
    owner_id: int | None = None

    draft_streaming_enabled: bool = True
    typing_breaker_instance: TypingCircuitBreaker = field(init=False)
    dedupe_instance: TelegramUpdateDedupe = field(init=False)
    chat_reply_mode: dict[int, str] = field(default_factory=dict)
    active_interrupts: dict[tuple[int, int], asyncio.Event] = field(default_factory=dict)
    pending_settings: dict[int, dict[str, str]] = field(default_factory=dict)

    def __post_init__(self):
        from genesis.channels.telegram.transport.typing_breaker import TypingCircuitBreaker
        from genesis.channels.telegram.transport.update_dedupe import TelegramUpdateDedupe

        self.typing_breaker_instance = self.typing_breaker or TypingCircuitBreaker()
        self.dedupe_instance = self.dedupe or TelegramUpdateDedupe()
        if not self.draft_streaming_enabled:
            log.info("Draft streaming DISABLED via GENESIS_TELEGRAM_DRAFT_STREAMING")

    def want_voice(self, chat_id: int, input_was_voice: bool) -> bool:
        if not self.voice_helper:
            return False
        mode = self.chat_reply_mode.get(chat_id, "match")
        if mode == "voice":
            return True
        if mode == "text":
            return False
        return input_was_voice

    def authorized(self, user_id: int | None) -> bool:
        if not self.allowed_users:
            return True
        return user_id in self.allowed_users

    @staticmethod
    def capture_text(msg, *, caption: bool = False) -> str:
        """The owner's text (or caption) for learned-rules capture, with Telegram's
        own quote and code-block spans written as Markdown quote and fence blocks,
        so capture treats them as pasted, not as the owner's words. Inline code
        stays: owners type commands inline."""
        text = (msg.caption if caption else msg.text) or ""
        entities = (msg.caption_entities if caption else msg.entities) or ()
        return quoted_as_markdown(text, entities)

    @staticmethod
    def reply_target_text(msg) -> str | None:
        """The text (or caption) of the Genesis message *msg* replies to, read from
        the update itself, so a voice or caption reply and a reply to one chunk of a
        split answer get the message the owner chose. None when *msg* replies to no
        message of this bot, or its id cannot be read."""
        target = getattr(msg, "reply_to_message", None)
        sender = getattr(target, "from_user", None)
        try:
            ours = sender is not None and sender.is_bot and sender.id == msg.get_bot().id
        except Exception:
            log.debug("Reply target not read; the stored row is used", exc_info=True)
            return None
        text = (getattr(target, "text", None) or getattr(target, "caption", None)) if ours else None
        if not isinstance(text, str) or not text.strip() or text.startswith(TRANSCRIPT_ECHO):
            return None
        return text

    def owner_message_id(self, msg, user) -> int | None:
        """*msg*'s id when the OWNER wrote it (not another allowed user, not a
        forward): the key learned-rules capture reads it by. Else None."""
        if self.owner_id is None or getattr(user, "id", None) != self.owner_id:
            return None
        if getattr(msg, "forward_origin", None) is not None:
            return None
        return msg.message_id

    def thread_id(self, update: Update) -> str | None:
        msg = update.message or update.effective_message
        if msg and msg.message_thread_id is not None:
            return str(msg.message_thread_id)
        return None

    def thread_id_from_msg(self, msg) -> str | None:
        if msg and msg.message_thread_id is not None:
            return str(msg.message_thread_id)
        return None

    def make_on_event(
        self,
        interrupt_event: asyncio.Event,
        streamer: DraftStreamer | None,
        progress: TurnProgress | None = None,
    ):
        """Factory for CC event routing callbacks."""

        async def _on_event(event: StreamEvent) -> None:
            if interrupt_event.is_set():
                return
            if progress is not None:
                await progress.on_event(
                    event.event_type,
                    event.text,
                    synthetic=event.is_synthetic,
                    raw=event.raw,
                )
            if streamer and event.event_type == "init":
                # Even on a disabled streamer: a failover peer's init follows the
                # home run's rate limit, and the final header must name the peer.
                running = (event.raw or {}).get("model")
                if isinstance(running, str) and running:
                    # The init carries the effort the run was actually dispatched
                    # with ("" when it took none, #5151); pass it through so the
                    # retitle does not restore the stored effort for a model
                    # that never ran with it. An init without the key keeps it.
                    effort = (event.raw or {}).get("effort")
                    streamer.set_running_model(running, effort if isinstance(effort, str) else None)
                    # A fresh draft still shows the requested model until the
                    # next text event: flush the retitle at once (#5151). The
                    # draft dedup makes a no-change flush a no-op, and a
                    # disabled streamer's flush is one too.
                    await streamer.flush()
                return
            if streamer and event.event_type == "session_opened":
                # This run opens a CC session (fresh, or a stale resume retried
                # fresh). Telegram sessions do not write their own header, so the
                # relay shows one here; init then names the model that ran.
                raw = event.raw or {}
                streamer.show_header(str(raw.get("model") or ""), str(raw.get("effort") or ""))
                await streamer.flush()
                return
            # A subagent's lines (the Agent tool) are not this turn's narration:
            # the draft leaves them out, as progress does.
            subagent = bool((event.raw or {}).get("parent_tool_use_id"))
            if streamer and streamer.enabled:
                if halts(event.event_type, event.raw):
                    streamer.disable()
                elif event.event_type == "thinking":
                    await streamer.on_thinking()
                elif subagent:
                    pass
                elif event.event_type == "text" and event.text:
                    await streamer.on_text(event.text)
                elif event.event_type == "tool_use":
                    tool_name = event.tool_name or "tool"
                    await streamer.on_tool_use(tool_name, _tool_preview(event.tool_input))

        return _on_event
