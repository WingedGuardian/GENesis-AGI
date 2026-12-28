"""Telegram channel adapter V2 — resilient adapter with transport layer.

Improvements over V1:
- Per-chat asyncio.Lock for message sequencing (prevents edit races)
- Polling watchdog (90s stall → force restart)
- Update deduplication (skip replays after reconnection)
- Typing circuit breaker (no infinite 401 loops)
- send_document() support
- Safe send with pre/post-connect error classification
"""
from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import time
from typing import TYPE_CHECKING

from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)

from genesis.channels.base import ChannelAdapter
from genesis.channels.telegram.handlers_v2 import make_handlers_v2
from genesis.channels.telegram.transport.offset_store import read_offset, write_offset
from genesis.channels.telegram.transport.polling import (
    LivenessHTTPXRequest,
    PollingWatchdog,
)
from genesis.channels.telegram.transport.send import (
    safe_send_document,
    safe_send_message,
    safe_send_voice,
    send_with_client_heal,
)
from genesis.channels.telegram.transport.typing_breaker import TypingCircuitBreaker
from genesis.channels.telegram.transport.update_dedupe import TelegramUpdateDedupe
from genesis.util.tasks import tracked_task

if TYPE_CHECKING:
    from genesis.cc.conversation import ConversationLoop
    from genesis.channels.tts_config import TTSConfigLoader
    from genesis.providers.tts import TTSProvider

log = logging.getLogger(__name__)


def _get_updates_request_shutdown(app):
    """The getUpdates request's shutdown() awaitable, or None. PTB keeps it as
    ``Bot._request[0]`` (no public accessor); absent or reshaped, nothing to do."""
    reqs = getattr(app.bot, "_request", None)
    if isinstance(reqs, tuple) and reqs:
        return reqs[0].shutdown()
    return None


class TelegramAdapterV2(ChannelAdapter):
    """Telegram bot adapter V2 — resilient polling with transport layer."""

    def __init__(
        self,
        token: str,
        conversation_loop: ConversationLoop,
        allowed_users: set[int] | None = None,
        whisper_model: str = "whisper-large-v3",
        tts_provider: TTSProvider | None = None,
        config_loader: TTSConfigLoader | None = None,
        reply_waiter: object | None = None,
        engagement_tracker: object | None = None,
        autonomous_cli_gate: object | None = None,
        proposal_workflow: object | None = None,
        owner_id: int | None = None,
        # Ordered providers (config-first, then fallback) go last so every
        # pre-existing positional argument keeps its original slot.
        tts_ordered_providers: list[TTSProvider] | tuple[TTSProvider, ...] | None = None,
    ):
        self.token = token
        self.owner_id = owner_id
        self.conversation_loop = conversation_loop
        self.allowed_users = allowed_users or set()
        self.whisper_model = whisper_model
        # Legacy single-provider callers (tts_provider=) keep working: the
        # provider joins the ordered list as fallback after any explicitly
        # ordered providers, so passing only tts_provider= still builds the
        # voice helper instead of silently losing voice.
        effective_tts_providers: list = list(tts_ordered_providers or [])
        if tts_provider is not None and not any(
            p is tts_provider for p in effective_tts_providers
        ):
            effective_tts_providers.append(tts_provider)
        self.tts_ordered_providers = effective_tts_providers or None
        self.tts_provider = tts_provider
        self._reply_waiter = reply_waiter
        self._engagement_tracker = engagement_tracker
        self._autonomous_cli_gate = autonomous_cli_gate
        self._proposal_workflow = proposal_workflow
        self.payment_approvals = None  # set by genesis-server before start()
        self._app = None
        # Set True at the top of stop() so background senders healing a
        # shutdown-closed httpx client don't resurrect a client the process
        # is deliberately tearing down (send_with_client_heal reads this).
        self._stopping = False

        # Transport layer components
        self._dedupe = TelegramUpdateDedupe()
        self._typing_breaker = TypingCircuitBreaker()
        self._watchdog: PollingWatchdog | None = None
        # One lock for every updater stop/start outside start()/stop(): the stall
        # restart and the Guardian pause (pause_polling), so neither meets a
        # half-started updater. _resume_task is set while a pause runs.
        self._polling_lock = asyncio.Lock()
        self._resume_task: asyncio.Task | None = None
        self._chat_locks: dict[str, asyncio.Lock] = {}
        # None = never persisted; first call must persist regardless of uptime.
        # Using 0.0 here would silently suppress the first persist on fresh
        # processes because time.monotonic() is system-wide: if system uptime
        # is under _OFFSET_PERSIST_INTERVAL_S, (now - 0.0) < interval holds and
        # the debounce check would block the first write. Same bug class as
        # the litellm_delegate._should_log_failure fix (commit cf71db2).
        self._last_offset_write: float | None = None

        if effective_tts_providers:
            from genesis.channels.voice import VoiceDeliveryHelper

            self._voice_helper = VoiceDeliveryHelper(effective_tts_providers, config_loader)
        else:
            self._voice_helper = None

    def get_chat_lock(self, chat_id: int | str, thread_id: int | None = None) -> asyncio.Lock:
        """Return per-chat lock for message sequencing."""
        key = f"{chat_id}:{thread_id}" if thread_id else str(chat_id)
        if key not in self._chat_locks:
            self._chat_locks[key] = asyncio.Lock()
        return self._chat_locks[key]

    _OFFSET_PERSIST_INTERVAL_S = 30.0  # Debounce: persist at most once per 30s

    def _persist_offset(self, *, force: bool = False) -> None:
        """Save the current polling offset to disk for restart recovery.

        Debounced to avoid blocking I/O on every update. Called with
        force=True on stop() to ensure the final offset is persisted.
        """
        if not self._app or not self._app.updater:
            return
        now = time.monotonic()
        if (
            not force
            and self._last_offset_write is not None
            and (now - self._last_offset_write) < self._OFFSET_PERSIST_INTERVAL_S
        ):
            return
        offset = getattr(self._app.updater, "_last_update_id", 0)
        if offset > 0:
            bot_id = str(self._app.bot.id)
            write_offset(bot_id, offset)
            self._last_offset_write = now

    async def start(self) -> None:
        handlers = make_handlers_v2(
            self.conversation_loop,
            self.allowed_users,
            self.whisper_model,
            voice_helper=self._voice_helper,
            adapter=self,
            reply_waiter=self._reply_waiter,
            engagement_tracker=self._engagement_tracker,
            db=getattr(self.conversation_loop, "_db", None),
            typing_breaker=self._typing_breaker,
            dedupe=self._dedupe,
            autonomous_cli_gate=self._autonomous_cli_gate,
            proposal_workflow=self._proposal_workflow,
            payment_approvals=self.payment_approvals,
            owner_id=self.owner_id,
        )

        if self._app is not None and not self._app.running:
            # A previous attempt failed (#5726); a send since then may have
            # reopened its client, so close it again before it is replaced.
            await self._release_failed_app()
        self._app = (
            ApplicationBuilder()
            .token(self.token)
            .read_timeout(30.0)
            .write_timeout(30.0)
            .connect_timeout(10.0)
            .concurrent_updates(4)  # Bounded concurrency — prevents callback TTL stalls
            # while limiting race exposure on shared HandlerContext state
            # Dedicated getUpdates pool (pool_size=1 mirrors PTB's default for
            # it) that records poll liveness on every successful round trip —
            # empty polls included — so idle chat ≠ stalled poller.
            # self._watchdog is created below, before polling starts.
            .get_updates_request(LivenessHTTPXRequest(
                connection_pool_size=1,
                on_success=lambda: (
                    w.record_activity()
                    if (w := getattr(self, "_watchdog", None)) is not None
                    else None
                ),
            ))
            .build()
        )

        # Register command handlers
        self._app.add_handler(CommandHandler("start", handlers["start"]))
        self._app.add_handler(CommandHandler("new", handlers["new"]))
        self._app.add_handler(CommandHandler("status", handlers["status"]))
        self._app.add_handler(CommandHandler("usage", handlers["usage"]))
        self._app.add_handler(CommandHandler("tts", handlers["tts"]))
        self._app.add_handler(CommandHandler("stop", handlers["stop"]))
        self._app.add_handler(CommandHandler("model", handlers["model"]))
        self._app.add_handler(CommandHandler("effort", handlers["effort"]))
        self._app.add_handler(CommandHandler("help", handlers["help"]))
        self._app.add_handler(CommandHandler("pause", handlers["pause"]))

        # Message handlers
        self._app.add_handler(
            MessageHandler(filters.TEXT & ~filters.COMMAND, handlers["text"])
        )
        self._app.add_handler(
            MessageHandler(filters.VOICE | filters.AUDIO, handlers["voice"])
        )
        self._app.add_handler(
            MessageHandler(filters.PHOTO, handlers["photo"])
        )
        self._app.add_handler(
            MessageHandler(filters.Document.ALL, handlers["document"])
        )

        # Inline keyboard button callback handler (approval flows)
        if "callback_query" in handlers:
            self._app.add_handler(CallbackQueryHandler(handlers["callback_query"]))

        # Stall watchdog. Liveness is recorded from two directions: the
        # LivenessHTTPXRequest above on every successful getUpdates round
        # trip (idle chat ≠ stall), and the TypeHandler below on every
        # processed update (belt — also persists the offset).
        self._watchdog = PollingWatchdog(on_stall=self._handle_polling_stall)

        async def _record_any_update(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            self._watchdog.record_activity()
            self._persist_offset()

        self._app.add_handler(TypeHandler(Update, _record_any_update), group=-1)

        # Global error handler — catches unhandled exceptions in any handler
        # so they are logged with full traceback rather than silently dropped.
        async def _on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
            log.error(
                "Unhandled exception in Telegram handler: %s",
                context.error,
                exc_info=context.error,
            )

        self._app.add_error_handler(_on_error)

        log.info("Starting Telegram bot V2 (polling)...")
        try:
            await self._app.initialize()
            await self._app.start()

            # Restore persisted offset to skip replaying already-processed updates
            bot_id = str(self._app.bot.id)
            stored_offset = read_offset(bot_id)
            if stored_offset is not None:
                self._app.updater._last_update_id = stored_offset
                log.info("Restored polling offset %d for bot %s", stored_offset, bot_id)

            await self._start_updater_polling()
        except BaseException:  # a cancel at shutdown releases too
            await self._release_failed_app()
            raise
        self._watchdog.start()

    async def _release_failed_app(self) -> None:
        """Close what a failed start() opened, so a retry (#5726) does not leak.

        ``Application.shutdown()`` returns early when ``initialize()`` raised,
        but the bot's HTTP clients were already opened; ``bot.shutdown()``
        closes them (a no-op when already closed). Best effort, never raises.
        The Application object stays: a send reopens its client on first use
        (``send_with_client_heal``), so outreach keeps working while polling
        is retried.
        """
        app = self._app
        for step in (
            # A cancel inside start_polling leaves the updater marked running.
            lambda: app.updater.stop() if app.updater and app.updater.running else None,
            lambda: app.stop() if app.running else None,
            app.shutdown,
            app.bot.shutdown,
            # A send's heal reopens this client without marking the bot
            # initialized, so bot.shutdown() would skip it (PTB 22.7).
            app.bot.request.shutdown,
            # PTB 21.0's bot.shutdown() can skip both requests after a failed
            # get_me, and the getUpdates one has no public accessor: close it too.
            lambda: _get_updates_request_shutdown(app),
        ):
            try:
                result = step()
                if result is not None:
                    await result
            except Exception:
                log.debug("Releasing a failed Telegram start failed", exc_info=True)

    async def stop(self) -> None:
        # Signal in-flight/background senders to stop healing the client we are
        # about to close — a heal during shutdown would just leak a client the
        # process is discarding.
        self._stopping = True
        if self._resume_task is not None and not self._resume_task.done():
            self._resume_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._resume_task
        if self._watchdog:
            await self._watchdog.stop()
        if self._app:
            # Persist offset before stopping so next restart skips replays
            self._persist_offset(force=True)
            log.info("Stopping Telegram bot V2...")
            steps = [("app", self._app.stop), ("shutdown", self._app.shutdown)]
            if self._app.updater.running:  # not running during a Guardian pause
                steps.insert(0, ("updater", self._app.updater.stop))
            for step_name, step in steps:
                try:
                    await step()
                except Exception:
                    log.exception("Failed to stop Telegram %s", step_name)

    async def send_message(
        self, channel_id: str, text: str, *,
        message_thread_id: int | None = None,
        parse_mode: str | None = None,
        reply_markup: object | None = None,
    ) -> str:
        if not self._app:
            raise RuntimeError("Adapter not started")

        msg = await send_with_client_heal(
            self._app.bot,
            lambda: safe_send_message(
                self._app.bot,
                int(channel_id),
                text,
                parse_mode=parse_mode or "HTML",
                message_thread_id=message_thread_id,
                reply_markup=reply_markup,
            ),
            stopping=lambda: self._stopping,
        )
        if msg is None:
            raise RuntimeError("Failed to send message after retries")

        # Persist outreach/system messages
        try:
            db = getattr(self.conversation_loop, "_db", None)
            if db is not None:
                from genesis.db.crud.telegram_messages import store

                await store(
                    db,
                    chat_id=int(channel_id),
                    message_id=msg.message_id,
                    sender="genesis",
                    content=text,
                    thread_id=message_thread_id,
                    direction="outbound",
                )
        except Exception:
            log.warning("Failed to persist outreach message %s", msg.message_id, exc_info=True)

        return str(msg.message_id)

    async def send_typing(self, channel_id: str) -> None:
        if not self._app:
            return
        chat_id = int(channel_id)
        if not self._typing_breaker.should_send(chat_id):
            return
        try:
            await self._app.bot.send_chat_action(chat_id=chat_id, action="typing")
            self._typing_breaker.record_success(chat_id)
        except Exception:
            self._typing_breaker.record_failure(chat_id)

    def get_capabilities(self) -> dict:
        return {
            "markdown": True,
            "buttons": True,
            "reactions": False,
            "voice": True,
            "documents": True,
            "max_length": 4096,
        }

    async def send_voice(
        self,
        channel_id: str,
        audio_bytes: bytes,
        reply_to_message_id: str | None = None,
    ) -> str:
        if not self._app:
            raise RuntimeError("Adapter not started")
        msg = await send_with_client_heal(
            self._app.bot,
            lambda: safe_send_voice(
                self._app.bot,
                int(channel_id),
                io.BytesIO(audio_bytes),
                reply_to_message_id=int(reply_to_message_id) if reply_to_message_id else None,
            ),
            stopping=lambda: self._stopping,
        )
        if msg is None:
            raise RuntimeError("Failed to send voice after retries")
        return str(msg.message_id)

    async def send_document(
        self,
        channel_id: str,
        document: bytes | str,
        *,
        caption: str | None = None,
        filename: str | None = None,
        message_thread_id: int | None = None,
    ) -> str:
        """Send a document/file to a chat."""
        if not self._app:
            raise RuntimeError("Adapter not started")

        # Build a FRESH stream per send attempt. PTB's InputFile reads a
        # file-like document to EOF at construction — which happens before the
        # closed-client error is raised — so reusing one BytesIO across a
        # heal-retry would silently upload zero bytes. String file_id/URL docs
        # are stateless, so the factory just returns them.
        def _doc_input() -> io.BytesIO | str:
            if isinstance(document, bytes):
                stream = io.BytesIO(document)
                if filename:
                    stream.name = filename
                return stream
            return document  # file_id or URL

        msg = await send_with_client_heal(
            self._app.bot,
            lambda: safe_send_document(
                self._app.bot,
                int(channel_id),
                _doc_input(),
                caption=caption,
                message_thread_id=message_thread_id,
            ),
            stopping=lambda: self._stopping,
        )
        if msg is None:
            raise RuntimeError("Failed to send document after retries")
        return str(msg.message_id)

    async def get_engagement_signals(self, delivery_id: str) -> dict:
        """Query recorded engagement state for an outreach delivery."""
        db = getattr(self.conversation_loop, "_db", None)
        if db is None:
            return {"signal": "neutral", "details": {}}
        try:
            from genesis.db.crud.outreach import find_by_delivery_id
            row = await find_by_delivery_id(db, delivery_id)
            if not row:
                return {"signal": "neutral", "details": {}}
            outcome = row.get("engagement_outcome")
            if outcome in ("useful",):
                return {"signal": "engaged", "details": {"outcome": outcome, "response": row.get("user_response")}}
            if outcome == "ignored":
                return {"signal": "ignored", "details": {"outcome": outcome}}
            if outcome == "ambivalent":
                return {"signal": "ambivalent", "details": {"outcome": outcome}}
            return {"signal": "neutral", "details": {"outcome": outcome}}
        except Exception:
            log.warning("Failed to query engagement signals for %s", delivery_id, exc_info=True)
            return {"signal": "neutral", "details": {}}

    async def _start_updater_polling(self) -> None:
        """Start PTB getUpdates polling with a non-narrowing ``allowed_updates``.

        ``allowed_updates`` is a STICKY, bot-global Telegram setting: once any
        getUpdates call narrows it, the bot keeps dropping the excluded update
        types until a later call explicitly resets it. A secondary poller sharing
        this token (the Guardian recovery gate, ``guardian/alert/telegram.py``)
        narrowed it to ["message"], silently killing all ``callback_query``
        (inline-button) delivery for ~5 days. Sending ``[]`` — Telegram's default
        update set, which includes message + callback_query — resets and never
        narrows it (PTB sends the empty list; only ``None`` is dropped). Both the
        initial start and every stall-restart call this, so neither call site can
        diverge or inherit a narrowed filter.
        """
        await self._app.updater.start_polling(
            allowed_updates=[], drop_pending_updates=False,
        )

    async def pause_polling(self, seconds: float) -> str | None:
        """Stop reading Telegram for *seconds*, then resume on its own.

        The host Guardian shares this bot's token and can read the owner's tap
        on its question only while nothing else reads Telegram
        (``_guardian_relay.py``). ``Updater.stop`` confirms only the updates it
        already fetched, which this bot still handles; anything sent during the
        pause stays in Telegram for the Guardian, and for this bot on resume.
        The watchdog is stopped so it does not restart polling, and restarted on
        resume even if polling fails to start, so its stall restart retries it.
        Returns ``"started"`` for a new pause, ``"already"`` when one is running,
        None when nothing was paused.
        """
        async with self._polling_lock:
            if self._resume_task is not None and not self._resume_task.done():
                return "already"
            if self._stopping or not self._app or not self._app.updater:
                return None
            if not self._app.updater.running:
                return None
            if self._watchdog:
                await self._watchdog.stop()
            try:
                await self._app.updater.stop()
            except Exception:
                log.error("Could not stop Telegram polling for the Guardian", exc_info=True)
                if self._watchdog:
                    self._watchdog.start()
                return None
            try:  # best effort: the resume below must be armed either way
                self._persist_offset(force=True)
            except Exception:
                log.error("Could not save the Telegram offset before the pause", exc_info=True)
            if self._stopping:  # stop() began meanwhile; it shuts the rest down
                return None
            self._resume_task = tracked_task(
                self._resume_polling_after(seconds), name="telegram-guardian-pause",
            )
        log.warning("Telegram polling paused for %.0fs so the Guardian can read a tap", seconds)
        return "started"

    async def _resume_polling_after(self, seconds: float) -> None:
        await asyncio.sleep(seconds)
        async with self._polling_lock:
            if self._stopping:
                return
            try:
                await self._start_updater_polling()
                log.info("Telegram polling resumed after the Guardian pause")
            except Exception:
                log.error(
                    "Resuming Telegram polling failed; the stall watchdog retries it",
                    exc_info=True,
                )
            if self._watchdog:
                self._watchdog.start()

    async def _handle_polling_stall(self) -> None:
        """Called by watchdog when polling stalls — force restart polling."""
        async with self._polling_lock:
            if self._resume_task is not None and not self._resume_task.done():
                log.info("Polling is paused for the Guardian; stall restart skipped")
                return
            await self._restart_stalled_updater()

    async def _restart_stalled_updater(self) -> None:
        log.warning("Polling stall detected — restarting updater")
        if not self._app or not self._app.updater:
            return
        try:
            await self._app.updater.stop()
        except RuntimeError as exc:
            if "not running" in str(exc).lower():
                # Updater is already cleanly stopped (e.g. after a network error
                # killed start_polling on a prior recovery). Safe to restart.
                log.info("Updater already stopped — proceeding to start_polling()")
            else:
                log.exception("Failed to stop updater — skipping restart")
                return
        except Exception:
            log.exception("Failed to stop updater — skipping restart")
            return
        # Try up to 2 attempts with a short delay between them.
        # Without this, a single TimedOut failure (e.g. on bootstrap_del_webhook)
        # leaves polling dead for the full stall-backoff period (up to 15 min).
        for attempt in range(2):
            try:
                await self._start_updater_polling()
                log.info("Polling restarted successfully after stall")
                return
            except Exception:
                if attempt == 0:
                    log.warning(
                        "start_polling attempt 1 failed — retrying in 5s",
                        exc_info=True,
                    )
                    await asyncio.sleep(5)
                else:
                    log.exception(
                        "Failed to restart polling after 2 attempts — "
                        "will retry on next stall cycle"
                    )
