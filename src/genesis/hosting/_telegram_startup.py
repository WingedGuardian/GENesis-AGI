"""Bring the Telegram adapter up, and retry a failed start (#5726).

At boot, one timed-out call inside ``adapter.start()`` used to leave
genesis-server with the channel registered for sending but never polling and
with no forum topics wired, until the next restart: every message went to the
direct chat and no message or button tap was read. ``bring_up`` returns False
only when ``start()`` itself failed; ``retry_start`` then retries with backoff
until it succeeds or the server stops, and tells the owner once if it keeps
failing. ``TelegramAdapterV2.start()`` releases a failed attempt itself.
"""

from __future__ import annotations

import logging
import time
from asyncio import wait_for
from typing import Any

logger = logging.getLogger("genesis.hosting.standalone")

# Seconds between attempts, the last repeated until a start succeeds; the owner
# is alerted after this many failed retries (about six minutes in).
RETRY_DELAYS_S = (15.0, 60.0, 300.0)
ALERT_AFTER = 3
# Telegram answering 401/404 (InvalidToken: usually a rejected token, but a
# proxy fault reads the same): retry rarely, and tell the owner at once.
REJECTED_RETRY_S = 1800.0


async def bring_up(host: Any, adapter: Any, config: dict) -> bool:
    """Start polling, then attach approvals and wire forum topics.

    False when ``start()`` itself failed (the caller retries). A failure after
    a successful start is logged and not retried: polling runs.
    """
    from genesis.payments.approval import attach_telegram

    rt = host._runtime
    host._telegram_token_rejected = False
    try:
        await adapter.start()
    except Exception as exc:
        from telegram.error import InvalidToken

        if isinstance(exc, InvalidToken):  # rejected token: retrying cannot help
            host._telegram_token_rejected = True
            logger.error(
                "Telegram rejected the bot token (%s); retrying every %d min",
                exc,
                int(REJECTED_RETRY_S // 60),
            )
            return False
        host._telegram_start_failures += 1
        if host._telegram_start_failures <= ALERT_AFTER + 1:
            logger.exception("Failed to start Telegram adapter")
        else:  # a long outage: keep the logs short
            logger.warning("Failed to start Telegram adapter: %s: %s", type(exc).__name__, exc)
        return False
    host._telegram_polling = True
    host._publish_status()
    logger.info("Telegram adapter started")
    try:
        attach_telegram(adapter.payment_approvals, adapter, config)

        # TopicManager wiring — forum topic routing for reflections,
        # outreach, and awareness.  Ported from channels/bridge.py.
        if config.get("forum_chat_id") and adapter._app:
            from genesis.channels.telegram.topics import TopicManager

            topic_manager = TopicManager(
                adapter._app.bot,
                config["forum_chat_id"],
                db=rt.db,
                stopping=lambda: adapter._stopping,
            )
            await topic_manager.load_persisted()

            # Pre-create persistent category topics (including Approvals
            # so bare-text approval resolution in that topic works from
            # startup, not just after the first approval is delivered).
            # Mirrors channels/bridge.py:236-241.
            for cat in (
                "conversation",
                "morning_report",
                "alert",
                "reflection_micro",
                "reflection_light",
                "reflection_deep",
                "reflection_strategic",
                "surplus",
                "recon",
                "approvals",
                "ego_proposals",
            ):
                await topic_manager.get_or_create_persistent(cat)

            if rt.cc_reflection_bridge:
                rt.cc_reflection_bridge.set_topic_manager(topic_manager)
            if rt.outreach_pipeline:
                rt.outreach_pipeline.set_topic_manager(topic_manager)
                rt.outreach_pipeline.set_forum_chat_id(config["forum_chat_id"])
            if rt.awareness_loop:
                rt.awareness_loop.set_topic_manager(topic_manager)
            if rt.surplus_scheduler:
                rt.surplus_scheduler.set_topic_manager(topic_manager)
            if rt._ego_proposal_workflow is not None:
                rt._ego_proposal_workflow.set_topic_manager(topic_manager)
                logger.info("Ego proposal workflow wired with TopicManager")

            logger.info(
                "Forum topics enabled (chat_id=%s) — %d categories",
                config["forum_chat_id"],
                len(topic_manager._persistent_topics),
            )
    except Exception:
        logger.exception("Telegram adapter started, but wiring it failed")
    return True


async def retry_start(host: Any, adapter: Any, config: dict) -> None:
    """Retry a failed Telegram start until it succeeds or the server stops."""
    failures = 0
    # One message per reason per boot: a token rejected after the generic
    # failure message still gets its own (it changes what the owner must do).
    told_generic = told_token = False
    while not host._shutdown_event.is_set():
        delay = RETRY_DELAYS_S[min(failures, len(RETRY_DELAYS_S) - 1)]
        if host._telegram_token_rejected:
            delay = REJECTED_RETRY_S
            if not told_token:
                told_token = await _tell_owner(
                    host,
                    "⚠️ Genesis cannot use Telegram: Telegram rejected the bot "
                    "token (or answered 'not found'). Check the bot token; Genesis "
                    "retries every 30 minutes. Your Telegram messages and taps are "
                    "not received meanwhile; use the dashboard.",
                    topic="Telegram bot token rejected",
                    signal_type="telegram_token_rejected",
                )
        try:
            await wait_for(host._shutdown_event.wait(), timeout=delay)
            return
        except TimeoutError:
            pass
        # The delay and a shutdown can end in the same loop step: never start
        # again once shutdown has begun.
        if host._shutdown_event.is_set():
            return
        if await bring_up(host, adapter, config):
            logger.info("Telegram adapter started after %d retries", failures + 1)
            if told_generic or told_token:
                await _tell_owner(
                    host,
                    "✅ Genesis is reading Telegram again: the bot started after "
                    f"{failures + 2} attempts.",
                    topic="Telegram bot reading again",
                    signal_type="telegram_start_recovered",
                )
            return
        failures += 1
        # A rejected token gets its own message at the top of the loop instead.
        if (
            failures >= ALERT_AFTER
            and not (told_generic or told_token)
            and not host._telegram_token_rejected
        ):
            told_generic = await _tell_owner(
                host,
                "⚠️ Genesis is not reading Telegram: the bot failed to start "
                f"{failures + 1} times since genesis-server started and keeps "
                "retrying every few minutes. Until it starts, your messages and "
                "button taps (approvals included) are not received; use the "
                "dashboard meanwhile.",
                topic="Telegram bot not reading messages",
                signal_type="telegram_start_failed",
            )


async def _tell_owner(host: Any, msg: str, *, topic: str, signal_type: str) -> bool:
    """One BLOCKER message. True once the owner has it or outreach owns its
    redelivery. A FAILED send counts only when the deferred queue holds an open
    row for it: outreach logs and swallows a failed enqueue, so FAILED alone
    does not say a retry was queued (#5800). Without that row the next cycle
    sends it again; a queued one is not sent again. REJECTED queued
    nothing, so it is not told either."""
    rt = host._runtime
    pipeline = getattr(rt, "outreach_pipeline", None) if rt else None
    if pipeline is None:
        return False
    try:
        from genesis.outreach.pipeline import OutreachCategory, OutreachRequest
        from genesis.outreach.types import OutreachStatus

        result = await pipeline.submit_raw(
            msg,
            OutreachRequest(
                category=OutreachCategory.BLOCKER,
                topic=topic,
                context=msg,
                salience_score=1.0,
                signal_type=signal_type,
                source_id=f"{signal_type}:{int(time.time())}",
            ),
        )
        status = getattr(result, "status", None)
        if status == OutreachStatus.FAILED:
            db = getattr(rt, "_db", None)
            if db is None:
                return False
            from genesis.db.crud import deferred_work

            return (
                await deferred_work.count_open_by_identity(
                    db,
                    work_type="outreach_delivery",
                    topic=topic,
                    category=OutreachCategory.BLOCKER.value,
                    signal_type=signal_type,
                )
                > 0
            )
        # REJECTED queued nothing (a dedup refusal): the owner was not told.
        return status != OutreachStatus.REJECTED
    except Exception:
        logger.error("Telegram start message to the owner failed", exc_info=True)
        return False
