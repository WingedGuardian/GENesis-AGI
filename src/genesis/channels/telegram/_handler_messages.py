"""Message handlers for V2 Telegram handlers."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING

from telegram import Update
from telegram.ext import ContextTypes

from genesis.cc.exceptions import CCError
from genesis.cc.model_names import effort_label, header_text, model_name_supports_effort
from genesis.cc.types import ChannelType
from genesis.channels import stt
from genesis.channels.telegram._handler_context import TRANSCRIPT_ECHO
from genesis.channels.telegram._handler_helpers import (
    _format_error,
    _reply_formatted,
    interrupt_key,
)
from genesis.channels.telegram._progress import PROGRESS_SENDER, TurnProgress
from genesis.channels.telegram.transport.streaming import DraftStreamer, generate_draft_id
from genesis.channels.telegram.transport.update_dedupe import message_key
from genesis.util.approval_words import phrase_decision, scoped_decision

if TYPE_CHECKING:
    from genesis.channels.telegram._handler_context import HandlerContext

#: Imported rather than re-spelled: comparing against a copied string is
#: how the rescue below silently stops firing when the notice is reworded.
from genesis.cc.conversation import _TRUNCATION_NOTICE, is_non_model_reply

log = logging.getLogger(__name__)

_MAX_VOICE_BYTES = 20 * 1024 * 1024
_MAX_MEDIA_BYTES = 20 * 1024 * 1024  # Telegram getFile() limit
_MEDIA_DIR = Path.home() / "tmp" / "tg_media"
_READABLE_MIMES = (
    "image/jpeg",
    "image/png",
    "image/gif",
    "image/webp",
    "application/pdf",
)


async def _persist_tg_message(
    ctx: HandlerContext,
    chat_id: int,
    message_id: int,
    sender: str,
    content: str,
    thread_id: str | None = None,
    reply_to: int | None = None,
    direction: str = "inbound",
) -> None:
    if ctx.db is None:
        return
    try:
        from genesis.db.crud.telegram_messages import store

        await store(
            ctx.db,
            chat_id=chat_id,
            message_id=message_id,
            sender=sender,
            content=content,
            thread_id=int(thread_id) if thread_id else None,
            reply_to_message_id=reply_to,
            direction=direction,
        )
    except Exception:
        log.warning("Failed to persist Telegram message %d", message_id, exc_info=True)


async def _send_typing_safe(ctx: HandlerContext, chat) -> None:
    """Send typing with circuit breaker."""
    if not ctx.typing_breaker_instance.should_send(chat.id):
        return
    try:
        await chat.send_action("typing")
        ctx.typing_breaker_instance.record_success(chat.id)
    except Exception:
        ctx.typing_breaker_instance.record_failure(chat.id)


async def _apply_pending_settings(ctx: HandlerContext, user_id: int, tid: str | None) -> None:
    """Pop and apply any pending /model or /effort settings for this user."""
    pending = ctx.pending_settings.pop(user_id, None)
    if not pending:
        return
    try:
        from genesis.db.crud import cc_sessions

        sess = await cc_sessions.get_active_foreground(
            ctx.loop._db,
            user_id=f"tg-{user_id}",
            channel=str(ChannelType.TELEGRAM),
            thread_id=tid,
        )
        if sess:
            await cc_sessions.update_model_effort(
                ctx.loop._db,
                sess["id"],
                model=pending.get("model"),
                effort=pending.get("effort"),
            )
        else:
            log.warning("Pending settings for user %s discarded — no active session", user_id)
    except Exception:
        log.error("Failed to apply pending settings for user %s", user_id, exc_info=True)


_MODEL_PREFIX_GAP_S = 3600  # Show model/effort prefix after 1h of silence


def _with_model_prefix(streamer: DraftStreamer | None, response: str) -> str:
    """Prepend the streamer's ``[Model / Effort]`` prefix to the final reply.

    The relay owns this header: a Telegram session is told not to write its own
    (``_session_control_block``), so the reply body is never edited here. A
    reply the loop wrote itself (contingency, an error, a timeout, a parked
    turn) was not written by the named model, so it gets no prefix: a header
    above it would name a model that did not answer.

    The header goes out once per turn, on the first model-written message: when
    an interim progress message already carried it, the final reply and any
    rescue send go without. Callers use this for every send of the model's own
    text, rescues included.
    """
    header = streamer.owed_header if streamer else ""
    if not header or not response or is_non_model_reply(response):
        return response
    streamer.header_delivered(header)
    return header + "\n" + response


async def _make_streamer(ctx: HandlerContext, msg, user, tid) -> DraftStreamer:
    """Create the reply's streamer: it carries the header state on every chat.

    Seeds the streamer with a model/effort prefix and flushes immediately
    so the user sees what model they're talking to before inference starts.
    Shows the prefix when >1h has elapsed since the last inbound message in this
    chat and topic (coming back cold), in direct, group and topic chats alike. A
    reply that opens a CC session gets it too, from the ``session_opened`` event
    (``HandlerContext.make_on_event``).

    Where drafts cannot be sent (a group or topic chat, drafts turned off, no
    bot) the streamer is built DISABLED rather than skipped: it sends nothing,
    but it still records the header, and the session was told not to write one.
    """
    app = ctx.adapter._app if ctx.adapter else None
    drafts = bool(ctx.draft_streaming_enabled and app and msg.chat.type == "private")

    # Determine whether to show model/effort prefix based on message gap
    prefix = ""
    effort = ""
    if ctx.db:
        try:
            from genesis.db.crud import cc_sessions

            # Time since the last inbound message in this chat and topic (a group's
            # topics are separate conversations; NULL is the chat outside topics).
            # The current message is excluded by id, not by OFFSET: text stores it
            # before this runs, voice and media only after.
            show_prefix = False
            row = await ctx.db.execute(
                """SELECT timestamp FROM telegram_messages
                   WHERE chat_id = ? AND thread_id IS ? AND direction = 'inbound'
                     AND message_id != ?
                   ORDER BY timestamp DESC LIMIT 1""",
                (msg.chat.id, int(tid) if tid else None, msg.message_id),
            )
            prev = await row.fetchone()
            if prev is None:
                # First message ever — show prefix
                show_prefix = True
            else:
                from datetime import UTC, datetime

                prev_ts = datetime.fromisoformat(prev[0])
                now = datetime.now(UTC)
                # Handle naive timestamps
                if prev_ts.tzinfo is None:
                    prev_ts = prev_ts.replace(tzinfo=UTC)
                show_prefix = (now - prev_ts).total_seconds() >= _MODEL_PREFIX_GAP_S

            if show_prefix:
                session = await cc_sessions.get_active_foreground(
                    ctx.db,
                    user_id=f"tg-{user.id}",
                    channel=str(ChannelType.TELEGRAM),
                    thread_id=tid,
                )
                if session:
                    model = session.get("model") or "sonnet"
                    # The row stores the session's effort, but a model that
                    # takes no effort setting never runs with one: keep it out
                    # of the stored effort, or the next model to answer regains
                    # it when the init retitles the header (#5151).
                    effort = (
                        effort_label(session.get("effort") or "medium")
                        if model_name_supports_effort(model)
                        else ""
                    )
                    prefix = header_text(model, effort)
        except Exception:
            log.debug("Could not resolve model/effort prefix", exc_info=True)

    streamer = DraftStreamer(
        bot=app.bot if app else None,
        chat_id=msg.chat.id,
        draft_id=generate_draft_id(),
        message_thread_id=msg.message_thread_id,
        prefix=prefix,
        stopping=lambda: getattr(ctx.adapter, "_stopping", False),
        prefix_effort=effort if prefix else "",
    )

    if not drafts:
        streamer.disable()
    # Flush immediately — user sees prefix before inference starts (a no-op
    # on a disabled streamer)
    if prefix:
        await streamer.flush()

    return streamer


def _rescue_text(progress: TurnProgress | None, streamer: DraftStreamer | None) -> str:
    """What a rescue may still send: everything streamed and not yet delivered."""
    if progress is not None and progress.saw_text:
        return progress.pending()
    return streamer.accumulated_text if streamer else ""


def _make_progress(
    ctx: HandlerContext, msg, tid, streamer: DraftStreamer | None, interrupt: asyncio.Event
) -> TurnProgress | None:
    """Interim delivery for a private chat (#4849); groups and topics get none."""
    if msg.chat.type != "private":
        return None

    async def deliver(text: str) -> None:
        sent = await _reply_formatted(msg, text)
        if sent:
            await _persist_tg_message(
                ctx,
                msg.chat.id,
                sent.message_id,
                PROGRESS_SENDER,
                text,
                thread_id=tid,
                direction="outbound",
            )

    progress = TurnProgress(deliver, streamer, interrupt)
    progress.start()
    return progress


async def _handle_text_inner(ctx: HandlerContext, msg, user, tid):
    """Inner implementation for text handling."""
    from genesis.channels.telegram._handler_helpers import _TypingKeepAliveV2

    interrupt_event = asyncio.Event()
    ikey = (user.id, msg.chat.id)
    ctx.active_interrupts[ikey] = interrupt_event

    streamer = await _make_streamer(ctx, msg, user, tid)
    progress = _make_progress(ctx, msg, tid, streamer, interrupt_event)
    on_event = ctx.make_on_event(interrupt_event, streamer, progress)
    typing_ka = _TypingKeepAliveV2(msg.chat, ctx.typing_breaker_instance)

    try:
        await _send_typing_safe(ctx, msg.chat)
        typing_ka.start()

        # Include reply-to message content so the LLM sees what the user
        # is responding to. Without this, quote-replies to ego digests or
        # outreach messages lose all context when falling through to the
        # conversation handler.
        prompt_text = msg.text
        replied = getattr(msg.reply_to_message, "text", None) if msg.reply_to_message else None
        composite = isinstance(replied, str) and bool(replied)
        if composite:
            if len(replied) > 2000:
                replied = replied[:2000] + "…"
            prompt_text = (
                f"[User replied to this message:]\n{replied}\n\n[User's reply:]\n{msg.text}"
            )

        try:
            response = await ctx.loop.handle_message_streaming(
                prompt_text,
                user_id=f"tg-{user.id}",
                channel=ChannelType.TELEGRAM,
                on_event=on_event,
                thread_id=tid,
                session_key=interrupt_key(*ikey),
                chat_id=str(msg.chat.id),
                # WS-3: on a quote-reply the prompt is a composite (quoted bot text +
                # owner reply); the quoted text can relay external content, so scan
                # slash intents (/task, /model, …) from the OWNER's reply only.
                intent_text=msg.text if composite else None,
                message_id=ctx.owner_message_id(msg, user),
                owner_text=ctx.capture_text(msg),  # quote and code blocks marked
                replied_text=ctx.reply_target_text(msg),
            )
        finally:
            if progress is not None:
                progress.finish()
        log.info("Response to %s (%d chars)", user.id, len(response or ""))

        await _apply_pending_settings(ctx, user.id, tid)

        sent_msg = None
        if interrupt_event.is_set():
            if streamer:
                await streamer.flush()
                streamer.disable()
            await msg.reply_text("Stopped.")
        else:
            if streamer:
                streamer.disable()
            # RESCUE the streamed answer before the notice replaces it.
            #
            # A truncated turn returns the notice as an ordinary response, not
            # an exception, so it takes this branch and never reaches the
            # accumulated-text rescues in the `except` handlers below. But
            # `disable()` above has just torn down the ephemeral draft, so the
            # only durable copy of what the user was reading is
            # `streamer.accumulated_text` — and sending the notice alone
            # replaces a completed answer with "Genesis lost this answer"
            # (Codex P1, PR #1625).
            #
            # Prepended, not substituted: the truncation is still true and the
            # user needs to know the turn ended early, so they get the answer
            # AND the warning. Guarded on the notice specifically rather than
            # on any response, because in every other case `response` is the
            # authoritative final text and the accumulated draft is a prefix of
            # it — concatenating there would duplicate the answer.
            if (
                _rescue_text(progress, streamer)
                and response
                and response.strip() == _TRUNCATION_NOTICE
            ):
                log.warning(
                    "Truncation notice would have replaced %d streamed chars "
                    "for user %s — delivering both",
                    len(_rescue_text(progress, streamer)),
                    user.id,
                )
                response = f"{_rescue_text(progress, streamer)}\n\n{response}"

            # Always send text first — voice is additional, never a replacement
            if progress is not None:
                response = progress.final_reply(response or "")
            # The header is text-only: TTS reads the reply, not the label (#5151).
            spoken = response or ""
            if response:
                response = response.lstrip("\n")
                spoken = response
                response = _with_model_prefix(streamer, response)
                sent_msg = await _reply_formatted(msg, response)

            # Then send voice if wanted (text already delivered; TTS failure is non-fatal)
            if ctx.want_voice(msg.chat.id, input_was_voice=False) and response and ctx.adapter:
                try:
                    await ctx.voice_helper.synthesize_and_deliver(
                        ctx.adapter,
                        str(msg.chat.id),
                        spoken,
                        reply_to_message_id=str(msg.message_id),
                    )
                except Exception:
                    log.warning("Voice delivery failed for %s", user.id, exc_info=True)

        if response:
            out_id = sent_msg.message_id if sent_msg else msg.message_id
            await _persist_tg_message(
                ctx,
                msg.chat.id,
                out_id,
                "genesis",
                response,
                thread_id=tid,
                direction="outbound",
            )

    except CCError as e:
        log.error("CC error for user %s: %s", user.id, e, exc_info=True)
        error_text = _format_error(e)
        try:
            sent = await msg.reply_text(error_text)
            await _persist_tg_message(
                ctx,
                msg.chat.id,
                sent.message_id,
                "genesis",
                error_text,
                thread_id=tid,
                direction="outbound",
            )
        except Exception:
            log.error("Failed to send error reply to user %s", user.id, exc_info=True)
    except (TimeoutError, ConnectionError, OSError):
        rescued = _with_model_prefix(streamer, _rescue_text(progress, streamer))
        if rescued or (progress is not None and progress.any_delivered):
            rescued = rescued or "(the connection dropped after the messages above)"
            log.warning(
                "Connection error for user %s after streaming %d chars — delivering accumulated text",
                user.id,
                len(rescued),
            )
            try:
                sent = await _reply_formatted(msg, rescued)
                if sent:
                    await _persist_tg_message(
                        ctx,
                        msg.chat.id,
                        sent.message_id,
                        "genesis",
                        rescued,
                        thread_id=tid,
                        direction="outbound",
                    )
            except Exception:
                log.error(
                    "Failed to deliver accumulated text after connection error for user %s",
                    user.id,
                    exc_info=True,
                )
        else:
            error_text = "Connection issue reaching Genesis."
            log.error("Connection/timeout error for user %s", user.id, exc_info=True)
            try:
                sent = await msg.reply_text(error_text)
                await _persist_tg_message(
                    ctx,
                    msg.chat.id,
                    sent.message_id,
                    "genesis",
                    error_text,
                    thread_id=tid,
                    direction="outbound",
                )
            except Exception:
                log.error(
                    "Failed to send connection-error reply for user %s", user.id, exc_info=True
                )
    except Exception as e:
        log.exception("CC request failed for user %s", user.id)
        error_text = _format_error(e)
        try:
            sent = await msg.reply_text(error_text)
            await _persist_tg_message(
                ctx,
                msg.chat.id,
                sent.message_id,
                "genesis",
                error_text,
                thread_id=tid,
                direction="outbound",
            )
        except Exception:
            log.error("Failed to send error reply to user %s", user.id, exc_info=True)
    finally:
        await typing_ka.stop()
        if progress is not None:
            progress.stop()
        ctx.active_interrupts.pop(ikey, None)


async def _handle_voice_inner(ctx: HandlerContext, msg, user, voice, context, whisper_model_name):
    """Inner implementation for voice handling."""
    from genesis.channels.telegram._handler_helpers import _TypingKeepAliveV2

    tid = ctx.thread_id_from_msg(msg)
    interrupt_event = asyncio.Event()
    ikey = (user.id, msg.chat.id)
    ctx.active_interrupts[ikey] = interrupt_event

    streamer = await _make_streamer(ctx, msg, user, tid)
    progress = _make_progress(ctx, msg, tid, streamer, interrupt_event)
    on_event = ctx.make_on_event(interrupt_event, streamer, progress)
    typing_ka = _TypingKeepAliveV2(msg.chat, ctx.typing_breaker_instance)

    try:
        await _send_typing_safe(ctx, msg.chat)

        file = await context.bot.get_file(voice.file_id)
        audio_bytes = await file.download_as_bytearray()
        text = await stt.transcribe(bytes(audio_bytes), model_name=whisper_model_name)

        if not text:
            await msg.reply_text("(couldn't transcribe audio)")
            return

        await _persist_tg_message(
            ctx,
            msg.chat.id,
            msg.message_id,
            "user",
            f"[voice] {text}",
            thread_id=tid,
        )

        typing_ka.start()

        try:
            response = await ctx.loop.handle_message_streaming(
                text,
                user_id=f"tg-{user.id}",
                channel=ChannelType.TELEGRAM,
                on_event=on_event,
                thread_id=tid,
                session_key=interrupt_key(*ikey),
                chat_id=str(msg.chat.id),
                message_id=ctx.owner_message_id(msg, user),
                replied_text=ctx.reply_target_text(msg),
            )
        finally:
            if progress is not None:
                progress.finish()
        log.info("Voice response to %s (%d chars)", user.id, len(response or ""))

        await _apply_pending_settings(ctx, user.id, tid)

        sent_msg = None
        if interrupt_event.is_set():
            if streamer:
                await streamer.flush()
                streamer.disable()
            await msg.reply_text("Stopped.")
        else:
            if streamer:
                streamer.disable()
            # Send response first — voice and transcription echo follow separately
            if progress is not None:
                response = progress.final_reply(response or "")
            # The header is text-only: TTS reads the reply, not the label (#5151).
            spoken = response or ""
            if response:
                response = response.lstrip("\n")
                spoken = response
                response = _with_model_prefix(streamer, response)
            if response or not (progress and progress.any_delivered):
                sent_msg = await _reply_formatted(msg, response or "(no response)")

            # Then send voice if wanted (text already delivered; TTS failure is non-fatal)
            if ctx.want_voice(msg.chat.id, input_was_voice=True) and response and ctx.adapter:
                try:
                    await ctx.voice_helper.synthesize_and_deliver(
                        ctx.adapter,
                        str(msg.chat.id),
                        spoken,
                        reply_to_message_id=str(msg.message_id),
                    )
                except Exception:
                    log.warning("Voice delivery failed for %s", user.id, exc_info=True)

            # Transcription echo — best-effort, after response delivery
            try:
                await msg.reply_text(f"{TRANSCRIPT_ECHO}{text}")
            except Exception:
                log.debug("Transcription echo failed for %s", user.id, exc_info=True)

        if response:
            out_id = sent_msg.message_id if sent_msg else msg.message_id
            await _persist_tg_message(
                ctx,
                msg.chat.id,
                out_id,
                "genesis",
                response,
                thread_id=tid,
                direction="outbound",
            )

    except CCError as e:
        log.error("CC error for voice user %s: %s", user.id, e, exc_info=True)
        error_text = _format_error(e)
        try:
            sent = await msg.reply_text(error_text)
            await _persist_tg_message(
                ctx,
                msg.chat.id,
                sent.message_id,
                "genesis",
                error_text,
                thread_id=tid,
                direction="outbound",
            )
        except Exception:
            log.error("Failed to send error reply to voice user %s", user.id, exc_info=True)
    except (TimeoutError, ConnectionError, OSError):
        rescued = _with_model_prefix(streamer, _rescue_text(progress, streamer))
        if rescued or (progress is not None and progress.any_delivered):
            rescued = rescued or "(the connection dropped after the messages above)"
            log.warning(
                "Connection error for voice %s after streaming %d chars — delivering accumulated text",
                user.id,
                len(rescued),
            )
            try:
                sent = await _reply_formatted(msg, rescued)
                if sent:
                    await _persist_tg_message(
                        ctx,
                        msg.chat.id,
                        sent.message_id,
                        "genesis",
                        rescued,
                        thread_id=tid,
                        direction="outbound",
                    )
            except Exception:
                log.error(
                    "Failed to deliver accumulated text after connection error for voice %s",
                    user.id,
                    exc_info=True,
                )
        else:
            error_text = "Connection issue processing your voice message."
            log.error("Connection/timeout for voice user %s", user.id, exc_info=True)
            try:
                sent = await msg.reply_text(error_text)
                await _persist_tg_message(
                    ctx,
                    msg.chat.id,
                    sent.message_id,
                    "genesis",
                    error_text,
                    thread_id=tid,
                    direction="outbound",
                )
            except Exception:
                log.error(
                    "Failed to send connection-error reply to voice %s",
                    user.id,
                    exc_info=True,
                )
    except Exception as e:
        log.exception("Voice handling failed for user %s", user.id)
        error_text = _format_error(e)
        try:
            sent = await msg.reply_text(error_text)
            await _persist_tg_message(
                ctx,
                msg.chat.id,
                sent.message_id,
                "genesis",
                error_text,
                thread_id=tid,
                direction="outbound",
            )
        except Exception:
            log.error("Failed to send error reply to voice user %s", user.id, exc_info=True)
    finally:
        await typing_ka.stop()
        if progress is not None:
            progress.stop()
        ctx.active_interrupts.pop(ikey, None)


async def _handle_media_inner(
    ctx: HandlerContext,
    msg,
    user,
    file_path: Path,
    caption: str | None,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Process a downloaded media file through CC."""
    from genesis.channels.telegram._handler_helpers import _TypingKeepAliveV2

    tid = ctx.thread_id_from_msg(msg)
    interrupt_event = asyncio.Event()
    ikey = (user.id, msg.chat.id)
    ctx.active_interrupts[ikey] = interrupt_event

    streamer = await _make_streamer(ctx, msg, user, tid)
    progress = _make_progress(ctx, msg, tid, streamer, interrupt_event)
    on_event = ctx.make_on_event(interrupt_event, streamer, progress)
    typing_ka = _TypingKeepAliveV2(msg.chat, ctx.typing_breaker_instance)

    # Build prompt — CC's Read tool will open the file (images, PDFs)
    if caption:
        prompt = f"{caption}\n\n[Attached file: {file_path}]"
    else:
        prompt = f"The user sent a file. Read and analyze it.\n\n[Attached file: {file_path}]"

    label = f"[media] {caption or file_path.name}"
    await _persist_tg_message(ctx, msg.chat.id, msg.message_id, "user", label, thread_id=tid)

    try:
        await _send_typing_safe(ctx, msg.chat)
        typing_ka.start()

        try:
            response = await ctx.loop.handle_message_streaming(
                prompt,
                user_id=f"tg-{user.id}",
                channel=ChannelType.TELEGRAM,
                on_event=on_event,
                thread_id=tid,
                session_key=interrupt_key(*ikey),
                chat_id=str(msg.chat.id),
                message_id=ctx.owner_message_id(msg, user),
                replied_text=ctx.reply_target_text(msg),
                # the caption, not the prompt around it (Genesis's wording)
                owner_text=ctx.capture_text(msg, caption=True),
            )
        finally:
            if progress is not None:
                progress.finish()
        log.info("Media response to %s (%d chars)", user.id, len(response or ""))

        await _apply_pending_settings(ctx, user.id, tid)

        sent_msg = None
        if interrupt_event.is_set():
            if streamer:
                await streamer.flush()
                streamer.disable()
            await msg.reply_text("Stopped.")
        else:
            if streamer:
                streamer.disable()
            if progress is not None:
                response = progress.final_reply(response or "")
            if response:
                response = response.lstrip("\n")
                response = _with_model_prefix(streamer, response)
                sent_msg = await _reply_formatted(msg, response)

        if response:
            out_id = sent_msg.message_id if sent_msg else msg.message_id
            await _persist_tg_message(
                ctx,
                msg.chat.id,
                out_id,
                "genesis",
                response,
                thread_id=tid,
                direction="outbound",
            )

    except CCError as e:
        log.error("CC error for media user %s: %s", user.id, e, exc_info=True)
        error_text = _format_error(e)
        try:
            sent = await msg.reply_text(error_text)
            await _persist_tg_message(
                ctx,
                msg.chat.id,
                sent.message_id,
                "genesis",
                error_text,
                thread_id=tid,
                direction="outbound",
            )
        except Exception:
            log.error("Failed to send error reply to media user %s", user.id, exc_info=True)
    except (TimeoutError, ConnectionError, OSError):
        rescued = _with_model_prefix(streamer, _rescue_text(progress, streamer))
        if rescued or (progress is not None and progress.any_delivered):
            rescued = rescued or "(the connection dropped after the messages above)"
            log.warning(
                "Connection error for media %s after streaming %d chars — delivering accumulated text",
                user.id,
                len(rescued),
            )
            try:
                sent = await _reply_formatted(msg, rescued)
                if sent:
                    await _persist_tg_message(
                        ctx,
                        msg.chat.id,
                        sent.message_id,
                        "genesis",
                        rescued,
                        thread_id=tid,
                        direction="outbound",
                    )
            except Exception:
                log.error(
                    "Failed to deliver accumulated text after connection error for media %s",
                    user.id,
                    exc_info=True,
                )
        else:
            error_text = "Connection issue processing your file."
            log.error("Connection/timeout for media user %s", user.id, exc_info=True)
            try:
                sent = await msg.reply_text(error_text)
                await _persist_tg_message(
                    ctx,
                    msg.chat.id,
                    sent.message_id,
                    "genesis",
                    error_text,
                    thread_id=tid,
                    direction="outbound",
                )
            except Exception:
                log.error(
                    "Failed to send connection-error reply to media %s",
                    user.id,
                    exc_info=True,
                )
    except Exception as e:
        log.exception("Media handling failed for user %s", user.id)
        error_text = _format_error(e)
        try:
            sent = await msg.reply_text(error_text)
            await _persist_tg_message(
                ctx,
                msg.chat.id,
                sent.message_id,
                "genesis",
                error_text,
                thread_id=tid,
                direction="outbound",
            )
        except Exception:
            log.error("Failed to send error reply to media user %s", user.id, exc_info=True)
    finally:
        await typing_ka.stop()
        if progress is not None:
            progress.stop()
        ctx.active_interrupts.pop(ikey, None)
        try:
            file_path.unlink(missing_ok=True)
        except Exception:
            log.warning("Failed to clean up temp media file %s", file_path, exc_info=True)


def _bare_decision(text: str) -> str | None:
    """Return 'approved'/'rejected' for a message typed in the Approvals
    topic (the caller enforces that scoping).

    Uses the CANONICAL shared vocabulary (genesis.util.approval_words) —
    the same words a quote-reply resolves with — via two matchers:
    exact standalone phrases ("sounds good", "go for it", a thumbs-up)
    and leading-token decisions ("Ok sounds good, ship it" → approved,
    matching the gate's own quote-reply semantics). Safe ONLY because the
    Approvals topic is a decision-scoped surface; never run this over
    general conversation.
    """
    return scoped_decision(text)


async def _try_button_only_reply_nudge(ctx: HandlerContext, msg, reply_to_id: str) -> bool:
    """A quote-reply to a button-only prompt (a host-change approval) does not
    answer it. Say so, and consume it rather than pass it to a conversation.
    """
    waiter = ctx.reply_waiter
    if waiter is None or not waiter.is_button_only_message(msg.chat.id, reply_to_id):
        return False
    try:
        await msg.reply_text("That request is answered only by its Approve or Reject button.")
    except Exception:
        log.debug("Failed to send button-only reply nudge", exc_info=True)
    return True


async def _try_bare_approval_resolution(
    ctx: HandlerContext,
    msg,
    user,
) -> bool:
    """Resolve a bare 'approve'/'reject' typed into the Approvals topic.

    Returns True if the message was consumed as an approval resolution
    (caller should return early).  False if the message is not a bare
    approval word, or is not inside the Approvals topic, or there is no
    pending autonomous_cli_fallback request to resolve.

    This is the fix for the "I typed 'approve' and nothing happened
    because I didn't formally quote-reply" UX bug: in the Approvals
    topic, a bare 'approve' resolves the most recent pending request.

    Exception: while a button-only ask (a host-change approval) waits, the
    word is consumed with a "tap the button" reply and resolves nothing.
    """
    # Quote-replies NEVER take this path: the user pointed at a specific
    # message, so the reply-specific resolution (which resolves the QUOTED
    # request) must handle it. Without this guard, the widened matcher
    # would intercept "Ok sounds good" quoted onto an OLDER approval and
    # resolve the most recent one instead.
    if getattr(msg, "reply_to_message", None) is not None:
        return False
    decision = _bare_decision(msg.text)
    if decision is None:
        return False
    # Must be inside a forum topic (not general chat or DM).
    thread_id = getattr(msg, "message_thread_id", None)
    if thread_id is None:
        return False
    # Must be the Approvals topic specifically.  Look up via the
    # OutreachPipeline's public topic_manager property.  The pipeline
    # is fetched from the runtime singleton because the topic_manager
    # is created AFTER the Telegram adapter starts (it needs adapter.
    # _app.bot), so we cannot wire it into HandlerContext at build time.
    # Adding "approvals" to the pre-create list in bridge.py means the
    # topic exists from startup and get_thread_id returns immediately.
    try:
        from genesis.runtime import GenesisRuntime

        rt = GenesisRuntime.instance()
        pipeline = rt.outreach_pipeline
        if pipeline is None:
            return False
        topic_manager = pipeline.topic_manager
        if topic_manager is None:
            return False
        approvals_thread_id = topic_manager.get_thread_id("approvals")
        if approvals_thread_id is None or approvals_thread_id != thread_id:
            return False
    except Exception:
        log.warning(
            "Topic manager lookup failed for bare approval resolution",
            exc_info=True,
        )
        return False

    # A host-change ask in this topic answers only to its buttons. While one
    # waits, a bare word here is ambiguous: it may be meant for that ask, and
    # resolving the newest CLI request with it would approve something the
    # owner did not point at. Say so and act on nothing; every CLI request
    # has its own button.
    if ctx.reply_waiter is not None and ctx.reply_waiter.button_only_pending():
        try:
            await msg.reply_text(
                "A request in this topic is waiting for a button tap, so a typed "
                "word does nothing here. Tap Approve or Reject on the message you mean.",
            )
        except Exception:
            log.debug("Failed to send button-only nudge", exc_info=True)
        return True

    if ctx.autonomous_cli_gate is None:
        return False
    try:
        resolved_id = await ctx.autonomous_cli_gate.resolve_most_recent_pending(
            decision=decision,
            resolved_by=f"telegram:bare_text:{user.id}",
        )
    except Exception:
        log.error("Failed to resolve bare approval", exc_info=True)
        try:
            await msg.reply_text("Failed to process approval — please try again.")
        except Exception:
            log.warning("Failed to send approval error reply", exc_info=True)
        return True  # Consume — user intended approval, not conversation
    if resolved_id is None:
        log.debug(
            "Bare %s in Approvals topic ignored — no pending requests",
            decision,
        )
        return False
    log.info(
        "Bare %s in Approvals topic resolved request %s (user %s)",
        decision,
        resolved_id,
        user.id,
    )
    try:
        ack = "✅ Approved" if decision == "approved" else "❌ Rejected"
        await msg.reply_text(f"{ack} request <code>{resolved_id}</code>", parse_mode="HTML")
    except Exception:
        log.debug("Failed to ack bare approval", exc_info=True)
    return True


_SWEEP_GRACE_SECONDS = 300  # 5-minute grace period before dispatching


async def _delayed_sweep() -> None:
    """Wait 5 minutes then sweep — gives user time to change their mind."""
    await asyncio.sleep(_SWEEP_GRACE_SECONDS)
    from genesis.runtime import GenesisRuntime

    rt = GenesisRuntime.instance()
    if rt.ego_session is not None:
        await rt.ego_session.sweep_approved_proposals()


def _trigger_immediate_sweep() -> None:
    """Schedule a sweep after a 5-minute grace period.

    The grace window lets the user revoke approval before dispatch
    starts.  The 30-min interval sweep remains as fallback.
    """
    try:
        from genesis.util.tasks import tracked_task

        tracked_task(
            _delayed_sweep(),
            name="delayed_proposal_sweep",
        )
    except Exception:
        pass  # Sweep will catch it on next 30-min interval


def _wake_inbox_monitor() -> None:
    """Nudge the inbox monitor to check immediately after an approval."""
    try:
        from genesis.runtime import GenesisRuntime

        rt = GenesisRuntime.instance()
        if rt and rt.inbox_monitor:
            rt.inbox_monitor.wake()
    except Exception:
        pass  # Monitor will pick it up on next interval


async def _try_proposal_resolution(ctx: HandlerContext, msg, reply_to_id: str) -> bool:
    """Resolve a proposal batch from a quote-reply to an ego digest.

    Returns True if resolved (caller should return), False to continue chain.
    """
    if ctx.proposal_workflow is None or ctx.db is None:
        return False
    try:
        from genesis.db.crud import ego as ego_crud
        from genesis.ego.proposals import parse_proposal_decisions

        batch_id = await ego_crud.get_batch_for_delivery(ctx.db, reply_to_id)
        if batch_id is None:
            return False

        decisions = parse_proposal_decisions(msg.text)
        if not decisions:
            return False  # Unparseable — fall through to correction store

        # Cancel/revoke approved proposals (works on approved, not pending)
        has_cancel = any(s == "cancelled" for s, _ in decisions.values())
        if has_cancel:
            proposals = await ego_crud.list_proposals_by_batch(ctx.db, batch_id)
            if 0 in decisions:
                revoked = await ctx.proposal_workflow.revoke_approved_proposals(batch_id)
            else:
                indices = [idx for idx, (s, _) in decisions.items() if s == "cancelled"]
                revoked = await ctx.proposal_workflow.revoke_approved_proposals(
                    batch_id,
                    proposal_indices=indices,
                )
            try:
                await msg.reply_text(f"✅ Cancelled: {revoked} proposal(s) revoked")
            except Exception:
                log.debug("Failed to send cancel ack", exc_info=True)
            return True

        # Cross-batch resolution (sentinel -1): resolve all pending
        if -1 in decisions:
            status, reason = decisions[-1]
            results = await ctx.proposal_workflow.resolve_all_pending_proposals(
                status,
                reason,
            )
            approved = sum(1 for s in results.values() if s == "approved")
            rejected = sum(1 for s in results.values() if s == "rejected")
            parts = []
            if approved:
                parts.append(f"{approved} approved")
            if rejected:
                parts.append(f"{rejected} rejected")
            summary = ", ".join(parts) or "no changes"
            try:
                await msg.reply_text(f"✅ Resolved: {summary}")
            except Exception:
                log.debug("Failed to send proposal resolution ack", exc_info=True)
            if approved > 0:
                _trigger_immediate_sweep()
            return True

        # Handle "approve all" / "reject all" (sentinel key 0)
        if 0 in decisions:
            status, reason = decisions[0]
            # Get all proposals in this batch and resolve them all
            proposals = await ego_crud.list_proposals_by_batch(ctx.db, batch_id)
            all_decisions = {i + 1: (status, reason) for i in range(len(proposals))}
            # reply_to_id IS the delivery id of the digest being replied to —
            # it pins the revision snapshot of that exact digest.
            results = await ctx.proposal_workflow.resolve_proposals(
                batch_id,
                all_decisions,
                delivery_id=reply_to_id,
            )
        else:
            results = await ctx.proposal_workflow.resolve_proposals(
                batch_id,
                decisions,
                delivery_id=reply_to_id,
            )

        # Send confirmation
        approved = sum(1 for s in results.values() if s == "approved")
        rejected = sum(1 for s in results.values() if s == "rejected")
        parts = []
        if approved:
            parts.append(f"{approved} approved")
        if rejected:
            parts.append(f"{rejected} rejected")
        already = len(decisions) - len(results) if 0 not in decisions else 0
        if already > 0:
            parts.append(f"{already} already resolved")
        summary = ", ".join(parts) or "no changes"
        try:
            await msg.reply_text(f"✅ Resolved: {summary}")
        except Exception:
            log.debug("Failed to send proposal resolution ack", exc_info=True)

        # Trigger immediate sweep if any proposals were approved
        if approved > 0:
            _trigger_immediate_sweep()

        return True
    except Exception:
        log.warning("Proposal resolution failed", exc_info=True)
        return False


async def _resolve_window_digest_reply(ctx: HandlerContext, msg, digest) -> bool:
    from genesis.db.crud.ego_window_digests import WindowDigestReceipt
    from genesis.ego.proposals import parse_proposal_decisions

    decisions = parse_proposal_decisions(msg.text)
    if not decisions:
        return False
    if -1 in decisions:
        await msg.reply_text("Send “approve all pending” or “reject all pending” as a separate message.")
        return True
    if 0 in decisions and digest.delivery_count != 1 and "all" not in msg.text.lower().split():
        await msg.reply_text(
            "Reply with “approve N” or “reject N” for one proposal, or say “approve all” or “reject all” for the digest.",
        )
        return True
    receipt = WindowDigestReceipt(digest.id, msg.chat.id, str(msg.reply_to_message.message_id))
    results = await ctx.proposal_workflow.resolve_window_digest(digest, decisions, receipt=receipt)
    statuses = list(results.values())
    summary = ", ".join(
        f"{count} {status}" for status in ("approved", "rejected", "cancelled")
        if (count := statuses.count(status))
    ) or "no changes. The proposal may have changed or already been resolved."
    with contextlib.suppress(Exception):
        await msg.reply_text(f"✅ Resolved: {summary}")
    if "approved" in statuses:
        _trigger_immediate_sweep()
    return True


async def _try_bare_proposal_resolution(ctx: HandlerContext, msg) -> bool:
    """Resolve the most recent pending proposal batch from a bare message.

    Fires for non-reply messages in the ego_proposals topic that parse
    as proposal decisions. Resolves the most recent unresolved batch.
    Returns True if resolved, False to fall through to correction store.
    """
    if ctx.proposal_workflow is None or ctx.db is None:
        return False

    thread_id = getattr(msg, "message_thread_id", None)
    if thread_id is None:
        return False

    # Check we're in the ego_proposals topic
    try:
        from genesis.runtime import GenesisRuntime

        rt = GenesisRuntime.instance()
        pipeline = rt.outreach_pipeline
        if pipeline is None:
            return False
        topic_manager = pipeline.topic_manager
        if topic_manager is None:
            return False
        ego_thread_id = topic_manager.get_thread_id("ego_proposals")
        if ego_thread_id is None or ego_thread_id != thread_id:
            return False
    except Exception:
        return False

    # Parse the text — if unparseable, fall through to correction store
    from genesis.ego.proposals import parse_proposal_decisions

    decisions = parse_proposal_decisions(msg.text)
    if not decisions:
        return False

    # Handle cancel/revoke (approved → rejected)
    has_cancel = any(s == "cancelled" for s, _ in decisions.values())
    if has_cancel:
        try:
            from genesis.db.crud import ego as ego_crud
            from genesis.db.crud import ego_window_digests

            approved = await ego_crud.list_proposals(ctx.db, status="approved", limit=10)
            if not approved:
                with contextlib.suppress(Exception):
                    await msg.reply_text("No approved proposals to cancel.")
                return True

            batch_id = approved[0].get("batch_id")
            if batch_id and await ego_window_digests.is_window_batch(ctx.db, batch_id):
                with contextlib.suppress(Exception):
                    await msg.reply_text("Reply to the window digest or use the dashboard to cancel a proposal.")
                return True
            if 0 in decisions:
                # "cancel all" — revoke all approved in this batch
                revoked = await ctx.proposal_workflow.revoke_approved_proposals(batch_id)
            else:
                # "cancel N" — revoke specific indices
                indices = [idx for idx, (s, _) in decisions.items() if s == "cancelled"]
                revoked = await ctx.proposal_workflow.revoke_approved_proposals(
                    batch_id,
                    proposal_indices=indices,
                )
            try:
                await msg.reply_text(f"\u2705 Cancelled: {revoked} proposal(s) revoked")
            except Exception:
                log.debug("Failed to send cancel ack", exc_info=True)
            return True
        except Exception:
            log.warning("Proposal cancel failed", exc_info=True)
            return False

    # Resolve proposals
    try:
        from genesis.db.crud import ego as ego_crud
        from genesis.db.crud import ego_window_digests

        # Cross-batch resolution: sentinel -1 resolves ALL pending
        if -1 in decisions:
            status, reason = decisions[-1]
            results = await ctx.proposal_workflow.resolve_all_pending_proposals(
                status,
                reason,
            )
        else:
            # Get most recent pending proposals — prefer user ego to avoid
            # cross-ego conflation (bare replies are from the user).
            pending = await ego_crud.list_pending_proposals(
                ctx.db, ego_source="user_ego_cycle",
            )
            if not pending:
                # Fall back to any pending (handles pre-migration NULL ego_source)
                pending = await ego_crud.list_pending_proposals(ctx.db)
            if not pending:
                # No pending proposals — check if user is approving something
                # that was withdrawn. If so, create a directive for the ego.
                is_approve = any(s == "approved" for s, _ in decisions.values())
                if is_approve:
                    try:
                        from genesis.ego.types import is_informational

                        recent_withdrawn = await ego_crud.list_proposals(
                            ctx.db, status="withdrawn", limit=5,
                        )
                        # Skip auto-cleared informational eval rows (j9/gauntlet)
                        # — they were never user-facing approvals to re-propose.
                        recent_withdrawn = [
                            w for w in recent_withdrawn
                            if not is_informational(w.get("action_type"))
                        ]
                        if recent_withdrawn:
                            top = recent_withdrawn[0]
                            await ego_crud.create_directive(
                                ctx.db,
                                content=(
                                    f"User tried to approve but all proposals "
                                    f"were withdrawn. Most recent withdrawn: "
                                    f"{(top.get('content') or '')[:200]}. "
                                    f"Re-propose if still valid."
                                ),
                                priority="high",
                                ego_target="user_ego",
                                source="user",
                            )
                            with contextlib.suppress(Exception):
                                await msg.reply_text(
                                    "That proposal was withdrawn \u2014 I've "
                                    "flagged it for the ego to reconsider on "
                                    "its next cycle."
                                )
                            return True
                    except Exception:
                        log.warning("Withdrawn re-validate failed", exc_info=True)
                with contextlib.suppress(Exception):
                    await msg.reply_text(
                        "No pending proposals to resolve. "
                        "Proposals may have expired or been resolved elsewhere."
                    )
                return True  # Consumed — gave feedback
            # Use the MOST RECENT batch (user sees latest digest at top)
            batch_id = pending[-1].get("batch_id")
            if not batch_id:
                with contextlib.suppress(Exception):
                    await msg.reply_text(
                        "Could not determine proposal batch. "
                        "Try 'approve all pending' or reply to a specific proposal."
                    )
                return True  # Consumed — gave feedback

            if await ego_window_digests.is_window_batch(ctx.db, batch_id):
                with contextlib.suppress(Exception):
                    await msg.reply_text("Reply to the window digest or use the dashboard to resolve a proposal.")
                return True

            # Handle "approve all" / "reject all" (sentinel key 0)
            if 0 in decisions:
                status, reason = decisions[0]
                # Use full batch for correct 1-based indexing — resolve_proposal
                # skips already-resolved proposals via WHERE status='pending'.
                full_batch = await ego_crud.list_proposals_by_batch(
                    ctx.db,
                    batch_id,
                )
                all_decisions = {i + 1: (status, reason) for i in range(len(full_batch))}
                results = await ctx.proposal_workflow.resolve_proposals(
                    batch_id,
                    all_decisions,
                )
            else:
                results = await ctx.proposal_workflow.resolve_proposals(
                    batch_id,
                    decisions,
                )

        approved = sum(1 for s in results.values() if s == "approved")
        rejected = sum(1 for s in results.values() if s == "rejected")
        parts = []
        if approved:
            parts.append(f"{approved} approved")
        if rejected:
            parts.append(f"{rejected} rejected")
        summary = ", ".join(parts) or "no changes"
        try:
            await msg.reply_text(f"\u2705 Resolved: {summary}")
        except Exception:
            log.debug("Failed to send bare proposal resolution ack", exc_info=True)

        # Trigger immediate sweep if any proposals were approved
        if approved > 0:
            _trigger_immediate_sweep()

        return True
    except Exception:
        log.warning("Bare proposal resolution failed", exc_info=True)
        return False


async def _try_ego_correction_store(ctx: HandlerContext, msg) -> bool:
    """Store non-reply messages in the ego_proposals topic as user corrections.

    These messages are general input to the ego (corrections, context,
    instructions) rather than proposal approve/reject replies.  Stored
    in the memory system so the ego can recall them in future cycles.
    """
    thread_id = getattr(msg, "message_thread_id", None)
    if thread_id is None:
        return False

    try:
        from genesis.runtime import GenesisRuntime

        rt = GenesisRuntime.instance()
        pipeline = rt.outreach_pipeline
        if pipeline is None:
            return False
        topic_manager = pipeline.topic_manager
        if topic_manager is None:
            return False
        ego_thread_id = topic_manager.get_thread_id("ego_proposals")
        if ego_thread_id is None or ego_thread_id != thread_id:
            return False
    except Exception:
        return False

    # This message is in the ego_proposals topic and is not a quote-reply.
    # Store it as a user correction for the ego.
    try:
        store = rt._memory_store
        if store is not None:
            await store.store(
                content=f"User correction (ego): {msg.text}",
                source="telegram_ego_correction",
                tags=["user_correction", "ego_correction", "ego"],
                memory_type="episodic",
                wing="autonomy",
                room="ego",
                # WS-3: the content IS the owner's own message text — the
                # one store() call site where "owner" is directly traceable.
                origin_class="owner",
            )
            log.info("Stored ego user correction (%d chars)", len(msg.text))
            try:
                await msg.reply_text("Noted — the ego will see this next cycle.")
            except Exception:
                log.debug("Failed to ack ego correction", exc_info=True)
            return True
    except Exception:
        log.warning("Failed to store ego correction in memory", exc_info=True)
    return False


def _is_topic_root_reply(msg) -> bool:
    """True if ``msg`` is a reply to a forum topic's ROOT service message rather
    than to a specific message. Telegram sets ``reply_to_message.message_id`` to
    the topic id (== ``message_thread_id``) for such replies; the root
    ``forum_topic_created`` service message carries no ``.text``, so it gives the
    conversation handler no context to act on."""
    reply_to = getattr(msg, "reply_to_message", None)
    thread_id = getattr(msg, "message_thread_id", None)
    if reply_to is None or thread_id is None:
        return False
    return getattr(reply_to, "message_id", None) == thread_id


async def _try_topic_root_decision_nudge(ctx: HandlerContext, msg) -> bool:
    """Catch a bare decision ("yes"/"approve"/…) that quote-replies the ROOT of a
    decision topic (Approvals / Content Review / Ego Proposals) but matched no
    pending item. Such a reply carries no item context, so letting it fall through
    would spawn a confused, context-free conversation session ("no charter — what
    are you confirming?"). Nudge the user to reply to the specific message instead.

    Deliberately does NOT auto-resolve anything (resolving most-recent-pending
    from an ambiguous topic-root reply risks acting on the WRONG item). Returns
    True if the message was consumed (caller should return early)."""
    if not _is_topic_root_reply(msg) or not msg.text:
        return False
    # Whole-message matcher (NOT the leading-token _bare_decision): a topic-root
    # reply is not scoped to any item, so "yes, but shorten the title" / "no, what
    # else?" carry a real instruction that must fall through to conversation — only
    # a standalone bare decision ("yes"/"approve"/👍) should trigger the nudge.
    if phrase_decision(msg.text) is None:
        return False
    thread_id = getattr(msg, "message_thread_id", None)
    try:
        from genesis.runtime import GenesisRuntime

        rt = GenesisRuntime.instance()
        pipeline = rt.outreach_pipeline
        if pipeline is None or pipeline.topic_manager is None:
            return False
        tm = pipeline.topic_manager
        decision_threads = {
            tm.get_thread_id("approvals"),
            tm.get_thread_id("content_review"),
            tm.get_thread_id("ego_proposals"),
        }
    except Exception:
        return False
    if thread_id not in decision_threads:
        return False
    try:
        await msg.reply_text(
            "You replied to the topic itself, so I can't tell which item you mean. "
            "Reply directly to the specific message (or tap its ✅ button) to "
            "act on it."
        )
    except Exception:
        log.debug("Failed to send topic-root decision nudge", exc_info=True)
    log.info("Topic-root bare decision nudged (thread %s)", thread_id)
    return True


async def handle_text(ctx: HandlerContext, update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or not ctx.authorized(user.id):
        return
    msg = update.message
    if not msg or not msg.text:
        return

    if ctx.dedupe_instance.should_skip(message_key(msg.chat.id, msg.message_id)):
        return

    log.info("Text from %s (%d chars)", user.id, len(msg.text))

    await _persist_tg_message(
        ctx,
        msg.chat.id,
        msg.message_id,
        "user",
        msg.text,
        thread_id=ctx.thread_id(update),
        reply_to=msg.reply_to_message.message_id if msg.reply_to_message else None,
    )

    window_digest = None
    if msg.reply_to_message:
        from genesis.db.crud import ego_window_digests
        from genesis.ego.proposals import WINDOW_DIGEST_CHUNK_PREFIX

        quoted_text = getattr(msg.reply_to_message, "text", None)
        has_quoted_text = isinstance(quoted_text, str) and bool(quoted_text)
        marked_digest = has_quoted_text and quoted_text.startswith(WINDOW_DIGEST_CHUNK_PREFIX)
        try:
            if ctx.db is not None and ctx.proposal_workflow is not None:
                window_digest = await ego_window_digests.get_by_delivery(
                    ctx.db, msg.chat.id, str(msg.reply_to_message.message_id),
                )
                if window_digest is not None and await _resolve_window_digest_reply(ctx, msg, window_digest):
                    return
            if window_digest is None and marked_digest:
                await msg.reply_text("That digest delivery is unconfirmed. Reply to its confirmed copy or use the dashboard.")
                return
        except Exception:
            log.warning("Could not verify or resolve continuous Ego proposal reply", exc_info=True)
            if window_digest is not None or marked_digest or not has_quoted_text:
                with contextlib.suppress(Exception):
                    await msg.reply_text("I couldn’t verify that proposal reply. Please check the dashboard.")
                return

    # Bare "approve"/"reject" typed into the Approvals topic — resolve
    # the most recent pending autonomous CLI approval without requiring
    # a formal Telegram quote-reply.  No-op for anything else.
    if window_digest is None and await _try_bare_approval_resolution(ctx, msg, user):
        return

    # Bare proposal decisions in the ego_proposals topic (no quote-reply needed)
    if not msg.reply_to_message and await _try_bare_proposal_resolution(ctx, msg):
        return

    # Messages in the ego_proposals topic that aren't parseable as decisions
    # fall through to the conversation handler below, which now has
    # topic-aware context injection (pending proposals + resolution
    # instructions). The CC session can discuss and resolve proposals
    # conversationally.

    if msg.reply_to_message and window_digest is None:
        reply_to_id = str(msg.reply_to_message.message_id)

        if await _try_button_only_reply_nudge(ctx, msg, reply_to_id):
            return

        # Resolve autonomous CLI fallback approvals before generic reply waiters.
        if ctx.autonomous_cli_gate is not None:
            try:
                if await ctx.autonomous_cli_gate.resolve_from_reply(reply_to_id, msg.text):
                    log.info("Autonomous CLI approval resolved for delivery %s", reply_to_id)
                    return
            except Exception:
                log.warning("Failed to resolve approval reply", exc_info=True)

        # Resolve proposal batch approvals from quote-reply to ego digest
        if await _try_proposal_resolution(ctx, msg, reply_to_id):
            log.info("Proposal batch resolved for delivery %s", reply_to_id)
            return

        # Record engagement if this is a reply to an outreach message
        if ctx.engagement_tracker and ctx.db:
            try:
                from genesis.db.crud.outreach import find_by_delivery_id

                outreach_record = await find_by_delivery_id(ctx.db, reply_to_id)
                if outreach_record:
                    await ctx.engagement_tracker.record_reply(
                        outreach_record["id"],
                        msg.text,
                    )
                    log.info("Engagement recorded for outreach %s", outreach_record["id"])
            except Exception:
                log.warning("Failed to record engagement for reply", exc_info=True)

        # Resolve ReplyWaiter for bidirectional outreach (send-and-wait)
        if ctx.reply_waiter and ctx.reply_waiter.resolve(reply_to_id, msg.text):
            log.info("Outreach reply resolved for delivery %s", reply_to_id)
            return

    # Standalone (non-quote-reply) waiter resolution — SCOPED to the message's
    # own chat+topic. The old unscoped resolve_any_pending stayed disabled for
    # months because a DM once resolved an alert-topic approval; the scoped
    # variant only matches a waiter whose prompt was DELIVERED to this exact
    # chat+thread, so cross-chat conflation is structurally impossible. A
    # waiter without recorded delivery context is never eligible.
    if window_digest is None and ctx.reply_waiter and msg.text:
        thread_key = f"{msg.chat.id}:{getattr(msg, 'message_thread_id', None) or 'dm'}"
        try:
            resolved_keys = ctx.reply_waiter.resolve_scoped_pending(
                msg.text, thread_key=thread_key,
            )
        except Exception:
            resolved_keys = []
            log.warning("Scoped waiter resolution failed", exc_info=True)
        if resolved_keys:
            log.info(
                "Standalone message resolved scoped waiter in %s", thread_key,
            )
            # Persist the reply on the outreach record, mirroring the
            # quote-reply path above — without this write-back the row never
            # learns it was answered (the waiter keys are the only
            # correlation, and they live in memory only). Any key may be a
            # UUID alias rather than the stored Telegram message_id, so try
            # each. Best-effort: a write-back failure never blocks the
            # already-resolved waiter.
            if ctx.engagement_tracker and ctx.db:
                try:
                    # Deferred import — matches this module's established
                    # idiom for db.crud (8 sites incl. the quote-reply block
                    # above): keeps db.crud off the handler's import path.
                    from genesis.db.crud.outreach import find_by_delivery_id

                    for key in resolved_keys:
                        outreach_record = await find_by_delivery_id(ctx.db, key)
                        if outreach_record:
                            await ctx.engagement_tracker.record_reply(
                                outreach_record["id"],
                                msg.text,
                            )
                            log.info(
                                "Engagement recorded for outreach %s (standalone reply)",
                                outreach_record["id"],
                            )
                            break
                except Exception:
                    log.warning(
                        "Failed to record engagement for standalone reply",
                        exc_info=True,
                    )
            return

    # A bare decision quote-replying a decision topic's ROOT (not a specific
    # item) matched nothing above — nudge instead of spawning a context-free
    # conversation session. No-op for anything else.
    if await _try_topic_root_decision_nudge(ctx, msg):
        return

    # Record implicit engagement: user is active after receiving outreach
    if ctx.engagement_tracker and ctx.db:
        try:
            from genesis.db.crud.outreach import find_recent_unengaged

            recent = await find_recent_unengaged(ctx.db)
            for rec in recent:
                await ctx.engagement_tracker.record_implicit_engagement(rec["id"])
        except Exception:
            log.debug("Implicit engagement check failed", exc_info=True)

    if ctx.adapter and ctx.adapter._watchdog:
        ctx.adapter._watchdog.record_activity()

    tid = ctx.thread_id(update)

    chat_lock = (
        ctx.adapter.get_chat_lock(msg.chat.id, msg.message_thread_id)
        if ctx.adapter
        else asyncio.Lock()
    )
    async with chat_lock:
        await _handle_text_inner(ctx, msg, user, tid)


async def _resolution_label(gate, request_id: str) -> str:
    """Look up actual approval status to show a meaningful label."""
    try:
        row = await gate.approval_manager.get_by_id(request_id)
        actual = row.get("status") if row else "unknown"
    except Exception:
        actual = "unknown"
    if actual == "expired":
        return "⏰ Expired"
    if actual == "approved":
        return "✅ Already approved"
    if actual == "cancelled":
        return "🚫 Cancelled"
    return f"⚠️ Already resolved ({actual})"


async def _handle_payment_tap(ctx: HandlerContext, query, user) -> None:
    """``payapprove:<nonce>`` / ``paydeny:<nonce>``: one answer per tap.

    "Approved" only for a grant, "Declined" only for a valid Deny, else "Refused".
    """
    registry = ctx.payment_approvals
    outcome = "refused"
    if registry is None:
        answer = "Payment approval is unavailable here"
    else:
        prefix, _, nonce = query.data.partition(":")
        try:
            outcome = await registry.handle_tap(
                nonce, user.id if user else None, query.message, deny=prefix == "paydeny"
            )
        except Exception:
            log.error("payment approval tap failed", exc_info=True)
        answer = {"granted": "Approved", "denied": "Declined"}.get(outcome, "Refused")
    settled = outcome in ("granted", "denied")
    try:
        await query.answer(answer, show_alert=not settled)
    except Exception:
        log.debug("Failed to answer payment approval tap", exc_info=True)
    if settled:
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            log.debug("Failed to remove the payment approval button", exc_info=True)


async def handle_callback_query(
    ctx: HandlerContext, update: Update, context: ContextTypes.DEFAULT_TYPE
):
    """Handle inline keyboard button presses (approval flows).

    Recognized callback_data prefixes:

    - ``approve:{waiter_key}`` / ``reject:{waiter_key}`` — Sentinel
      blocking-approval flow; resolves a ``ReplyWaiter`` keyed by
      ``waiter_key``.
    - ``cli_approve:{request_id}`` — autonomous CLI fallback single-approve;
      resolves the referenced request directly via
      ``AutonomousCliApprovalGate.resolve_request``.  Bypasses ReplyWaiter.
    - ``guardian:{APPROVE|DENY|READ}:{nonce}`` — a host Guardian gate's
      button; passed on to the Guardian through the shared folder
      (``_guardian_relay.py``). The old form without a nonce is answered as
      not recorded. Nothing resolves here.
    - ``cli_approve_all:{request_id}`` — autonomous CLI fallback batch-
      approve; resolves the triggering request first (for correct message
      edit) then calls ``approve_all_pending`` to clear every remaining
      pending ``autonomous_cli_fallback`` row.
    - ``tunblock:{choice}:{request_id}`` — a blocked autonomy task's card
      (Retry / Resume / Cancel); handled in ``_task_unblock_tap.py``.
    """
    query = update.callback_query
    if not query:
        return
    # Card-release and relayed-action approval: decided by the registry alone,
    # before the generic allowlist and before the approve/reject fall-through
    # to ReplyWaiter.
    if (query.data or "").startswith(("payapprove:", "paydeny:")):
        await _handle_payment_tap(ctx, query, update.effective_user)
        return

    user = update.effective_user
    if not user or not ctx.authorized(user.id):
        try:
            await query.answer("Not authorized", show_alert=True)
        except Exception:
            log.debug("Failed to answer unauthorized callback query", exc_info=True)
        return

    # A Guardian gate's button (guardian/alert/telegram.py). While this bot
    # reads Telegram the Guardian cannot, so the tap is passed on to it through
    # the shared folder (_guardian_relay.py).
    if (query.data or "").startswith("guardian:"):
        from genesis.channels.telegram._guardian_relay import handle_guardian_tap

        await handle_guardian_tap(ctx, update, query)
        return

    # A blocked autonomy task's card (autonomy/task_unblock.py).
    if (query.data or "").startswith("tunblock:"):
        from genesis.channels.telegram._task_unblock_tap import handle_task_unblock_tap

        await handle_task_unblock_tap(ctx, query, user)
        return

    # Dismiss spinner — purely cosmetic.  Stale callbacks (>30s old, common
    # after polling restarts) raise BadRequest here; the approval resolution
    # below must still proceed.
    try:
        await query.answer()
    except Exception:
        log.debug("Failed to answer callback query (stale?)", exc_info=True)

    data = query.data or ""
    parts = data.split(":", 1)
    if len(parts) != 2:
        return

    action, key = parts[0], parts[1]

    # --- Autonomous CLI fallback: single approve ---
    if action == "cli_approve":
        if ctx.autonomous_cli_gate is None:
            log.error(
                "cli_approve button pressed but autonomous_cli_gate is not "
                "wired into HandlerContext — approval request %s not resolved",
                key,
            )
            return
        try:
            ok = await ctx.autonomous_cli_gate.resolve_request(
                key,
                decision="approved",
                resolved_by=f"telegram:button:{user.id}",
            )
        except Exception:
            log.error(
                "Failed to resolve cli_approve for request %s",
                key,
                exc_info=True,
            )
            return
        if ok:
            label = "✅ Approved"
        else:
            label = await _resolution_label(ctx.autonomous_cli_gate, key)
        log.info("cli_approve %s → %s (user %s)", key, label, user.id)
        try:
            original = query.message.text_html or query.message.text or ""
            await query.edit_message_text(
                text=f"{original}\n\n<b>{label}</b>",
                parse_mode="HTML",
            )
        except Exception:
            log.warning("Failed to edit message after cli_approve", exc_info=True)
        _wake_inbox_monitor()
        return

    # --- Autonomous CLI fallback: batch approve ---
    if action == "cli_approve_all":
        if ctx.autonomous_cli_gate is None:
            log.error(
                "cli_approve_all button pressed but autonomous_cli_gate is not "
                "wired into HandlerContext — request %s not resolved",
                key,
            )
            return
        try:
            # Resolve the triggering request first so the message edit
            # reflects the click, even if approve_all_pending re-resolves
            # it as part of the batch sweep.
            triggered_ok = await ctx.autonomous_cli_gate.resolve_request(
                key,
                decision="approved",
                resolved_by=f"telegram:batch:{user.id}",
            )
            # Approve everything else that's pending — no subsystem scoping.
            batch_count = await ctx.autonomous_cli_gate.approve_all_pending(
                resolved_by=f"telegram:batch:{user.id}",
            )
        except Exception:
            log.error(
                "Failed to resolve cli_approve_all for %s",
                key,
                exc_info=True,
            )
            return
        total = batch_count + (1 if triggered_ok else 0)
        if total:
            label = f"✅ Approved ({total} total)"
        else:
            label = await _resolution_label(ctx.autonomous_cli_gate, key)
        log.info(
            "cli_approve_all triggered by %s: triggered=%s batch=%d total=%d (user %s)",
            key,
            triggered_ok,
            batch_count,
            total,
            user.id,
        )
        try:
            original = query.message.text_html or query.message.text or ""
            await query.edit_message_text(
                text=f"{original}\n\n<b>{label}</b>",
                parse_mode="HTML",
            )
        except Exception:
            log.warning("Failed to edit message after cli_approve_all", exc_info=True)
        _wake_inbox_monitor()
        return

    # --- Sentinel-style reply_waiter flow (existing behavior) ---
    if action not in ("approve", "reject"):
        log.warning("Unexpected callback action: %r", action)
        return

    if ctx.reply_waiter:
        resolved = ctx.reply_waiter.resolve(key, action)
        if resolved:
            decision = "Approved" if action == "approve" else "Rejected"
            log.info("Callback query resolved waiter %s: %s (user %s)", key, decision, user.id)
            try:
                original = query.message.text_html or query.message.text or ""
                await query.edit_message_text(
                    text=f"{original}\n\n<b>{decision}</b>",
                    parse_mode="HTML",
                )
            except Exception:
                log.warning("Failed to edit message after callback resolution", exc_info=True)
        else:
            # Waiter expired or already processed — feedback must NOT read
            # as if the decision was recorded ("Approved (expired)" implied
            # exactly that). Say plainly that nothing happened.
            decision_label = "Approved" if action == "approve" else "Rejected"
            log.info(
                "Callback for expired/processed waiter %s: %s NOT recorded (user %s)",
                key,
                decision_label,
                user.id,
            )
            try:
                original = query.message.text_html or query.message.text or ""
                await query.edit_message_text(
                    text=(
                        f"{original}\n\n<b>⏰ Prompt expired</b> — your "
                        f"“{decision_label.lower()}” was <b>not</b> recorded. "
                        "Request it again if it is still needed."
                    ),
                    parse_mode="HTML",
                )
            except Exception:
                log.warning("Failed to edit expired waiter message", exc_info=True)


async def handle_voice(ctx: HandlerContext, update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or not ctx.authorized(user.id):
        return
    msg = update.message
    voice = msg.voice or msg.audio if msg else None
    if not voice:
        return

    if ctx.dedupe_instance.should_skip(message_key(msg.chat.id, msg.message_id)):
        return

    if voice.file_size and voice.file_size > _MAX_VOICE_BYTES:
        await msg.reply_text(
            f"Voice file too large ({voice.file_size // (1024 * 1024)}MB). "
            f"Maximum is {_MAX_VOICE_BYTES // (1024 * 1024)}MB."
        )
        return

    log.info("Voice from %s: %s bytes", user.id, voice.file_size)

    if ctx.adapter and ctx.adapter._watchdog:
        ctx.adapter._watchdog.record_activity()

    chat_lock = (
        ctx.adapter.get_chat_lock(msg.chat.id, msg.message_thread_id)
        if ctx.adapter
        else asyncio.Lock()
    )
    async with chat_lock:
        await _handle_voice_inner(
            ctx,
            msg,
            user,
            voice,
            context,
            ctx.whisper_model,
        )


async def handle_photo(ctx: HandlerContext, update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or not ctx.authorized(user.id):
        return
    msg = update.message
    if not msg or not msg.photo:
        return
    if ctx.dedupe_instance.should_skip(message_key(msg.chat.id, msg.message_id)):
        return

    # Take largest resolution (last in array)
    photo = msg.photo[-1]
    if photo.file_size and photo.file_size > _MAX_MEDIA_BYTES:
        await msg.reply_text(
            f"Photo too large ({photo.file_size // (1024 * 1024)}MB). "
            f"Maximum is {_MAX_MEDIA_BYTES // (1024 * 1024)}MB."
        )
        return

    log.info("Photo from %s: %s bytes", user.id, photo.file_size)

    _MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    tg_file = await context.bot.get_file(photo.file_id)
    photo_bytes = await tg_file.download_as_bytearray()

    if len(photo_bytes) > _MAX_MEDIA_BYTES:
        await msg.reply_text("Photo too large after download. Maximum is 20MB.")
        return

    file_path = _MEDIA_DIR / f"photo_{msg.chat.id}_{msg.message_id}_{int(time.time())}.jpg"
    await asyncio.to_thread(file_path.write_bytes, photo_bytes)

    if ctx.adapter and ctx.adapter._watchdog:
        ctx.adapter._watchdog.record_activity()

    chat_lock = (
        ctx.adapter.get_chat_lock(msg.chat.id, msg.message_thread_id)
        if ctx.adapter
        else asyncio.Lock()
    )
    try:
        async with chat_lock:
            await _handle_media_inner(ctx, msg, user, file_path, msg.caption, context)
    finally:
        # Belt-and-suspenders: inner handler has its own cleanup, but this
        # catches CancelledError or any exception before inner handler entry
        try:
            file_path.unlink(missing_ok=True)
        except Exception:
            log.warning("Failed to clean up temp photo %s", file_path, exc_info=True)


async def handle_document(ctx: HandlerContext, update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or not ctx.authorized(user.id):
        return
    msg = update.message
    doc = msg.document if msg else None
    if not doc:
        return
    if ctx.dedupe_instance.should_skip(message_key(msg.chat.id, msg.message_id)):
        return

    mime = (doc.mime_type or "").lower()
    if mime not in _READABLE_MIMES:
        await msg.reply_text(
            f"I can read images (JPEG/PNG/GIF/WebP) and PDFs. "
            f"This file type ({mime or 'unknown'}) isn't supported yet."
        )
        return

    if doc.file_size and doc.file_size > _MAX_MEDIA_BYTES:
        await msg.reply_text(
            f"File too large ({doc.file_size // (1024 * 1024)}MB). "
            f"Maximum is {_MAX_MEDIA_BYTES // (1024 * 1024)}MB."
        )
        return

    log.info("Document from %s: %s (%s, %s bytes)", user.id, doc.file_name, mime, doc.file_size)

    _MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        ext = Path(doc.file_name).suffix if doc.file_name else ".bin"
    except (ValueError, TypeError):
        ext = ".bin"
    tg_file = await context.bot.get_file(doc.file_id)
    doc_bytes = await tg_file.download_as_bytearray()

    if len(doc_bytes) > _MAX_MEDIA_BYTES:
        await msg.reply_text("File too large after download. Maximum is 20MB.")
        return

    file_path = _MEDIA_DIR / f"doc_{msg.chat.id}_{msg.message_id}_{int(time.time())}{ext}"
    await asyncio.to_thread(file_path.write_bytes, doc_bytes)

    if ctx.adapter and ctx.adapter._watchdog:
        ctx.adapter._watchdog.record_activity()

    chat_lock = (
        ctx.adapter.get_chat_lock(msg.chat.id, msg.message_thread_id)
        if ctx.adapter
        else asyncio.Lock()
    )
    try:
        async with chat_lock:
            await _handle_media_inner(ctx, msg, user, file_path, msg.caption, context)
    finally:
        try:
            file_path.unlink(missing_ok=True)
        except Exception:
            log.warning("Failed to clean up temp doc %s", file_path, exc_info=True)
