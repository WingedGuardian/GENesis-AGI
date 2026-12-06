"""TopicManager — persistent category-based forum topics in Telegram supergroups.

Manages forum topics grouped by category (Conversation, Alerts, Morning Reports,
per-depth Reflections, Surplus, Recon) rather than per-session. Topics are
created once and reused forever, stored in the ``telegram_topics`` DB table
for persistence across restarts.

Requires: bot must be admin in a supergroup with topics enabled.
Graceful degradation: if not configured or permissions insufficient,
all topic operations are silent no-ops.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from telegram.error import BadRequest

from genesis.channels.telegram.transport.send import send_with_client_heal

if TYPE_CHECKING:
    from collections.abc import Callable

    import aiosqlite
    from telegram import Bot

logger = logging.getLogger(__name__)

# Default category → display name mapping
DEFAULT_CATEGORIES: dict[str, str] = {
    "conversation": "Conversation",
    "morning_report": "Morning Reports",
    "alert": "Alerts",
    "reflection_micro": "Micro Reflections",
    "reflection_light": "Light Reflections",
    "reflection_deep": "Deep Reflections",
    "reflection_strategic": "Strategic Reflections",
    "surplus": "Surplus",
    "recon": "Recon",
    "ego_proposals": "Ego Proposals",
    # Dispatch lifecycle: "Dispatching..." on spawn, after-action debrief on completion.
    "ego_dispatches": "Ego Dispatches",
    # Autonomous CLI approval prompts — inline ✅ buttons + optional
    # "approve all N pending" batch button.  Bare "approve"/"reject"
    # text messages in this topic resolve the most recent pending request.
    "approvals": "Approvals",
    # Content pipeline drafts awaiting user review before external publishing.
    "content_review": "Content Review",
    # Marketing campaign updates (tick digest / reply pings) — its own topic so
    # they don't share the Morning Reports topic that generic digests use.
    "marketing": "Marketing",
    # Records of what ran, not problems: a relayed session's report that a peer
    # acted for the owner, and skill-improvement proposals. Kept out of Alerts so
    # that topic holds only things that need attention (#5287).
    "activity": "Activity",
}


class TopicManager:
    """Manages persistent category-based forum topics in a Telegram supergroup."""

    def __init__(
        self,
        bot: Bot,
        forum_chat_id: int,
        *,
        db: aiosqlite.Connection | None = None,
        categories: dict[str, str] | None = None,
        stopping: Callable[[], bool] | None = None,
    ) -> None:
        self._bot = bot
        self._chat_id = forum_chat_id
        self._db = db
        self._categories = categories or DEFAULT_CATEGORIES
        self._persistent_topics: dict[str, int] = {}  # category → thread_id
        self._create_lock = asyncio.Lock()
        self._delivery_locks: dict[str, asyncio.Lock] = {}
        # Heal a shutdown-closed send client on outbound topic messages. The
        # host wires this to the Telegram adapter's stopping flag so we never
        # resurrect a client mid-shutdown; default = never stopping.
        self._stopping = stopping or (lambda: False)

    def delivery_lock(self, category: str) -> asyncio.Lock:
        """Serialize a caller's history/decision/delivery within this manager.

        Topic creation has its own lock; sends must not reacquire this one.
        There is no await between lookup and creation on the owning event loop.
        """
        if category not in self._delivery_locks:
            self._delivery_locks[category] = asyncio.Lock()
        return self._delivery_locks[category]

    async def load_persisted(self) -> None:
        """Load persisted topic mappings from DB. Call once after construction."""
        if self._db is None:
            return
        try:
            async with self._db.execute(
                "SELECT category, thread_id FROM telegram_topics WHERE chat_id = ?",
                (self._chat_id,),
            ) as cur:
                rows = await cur.fetchall()
                for row in rows:
                    self._persistent_topics[row[0]] = row[1]
            if self._persistent_topics:
                logger.info(
                    "Loaded %d persisted topic mappings",
                    len(self._persistent_topics),
                )
        except Exception:
            logger.warning("Failed to load persisted topics (table may not exist)", exc_info=True)

    async def _persist_topic(self, category: str, thread_id: int) -> None:
        """Save a category → thread_id mapping to DB."""
        if self._db is None:
            return
        try:
            await self._db.execute(
                "INSERT OR REPLACE INTO telegram_topics (category, thread_id, chat_id, created_at) "
                "VALUES (?, ?, ?, datetime('now'))",
                (category, thread_id, self._chat_id),
            )
            await self._db.commit()
        except Exception:
            logger.warning("Failed to persist topic mapping for %s", category, exc_info=True)

    async def get_or_create_persistent(
        self, category: str, display_name: str | None = None,
    ) -> int | None:
        """Get existing persistent topic or create a new one. Returns thread_id or None."""
        if category in self._persistent_topics:
            return self._persistent_topics[category]

        async with self._create_lock:
            # Re-check after acquiring lock (another coroutine may have created it)
            if category in self._persistent_topics:
                return self._persistent_topics[category]

            name = (display_name or self._categories.get(category, category))[:128]
            try:
                topic = await self._bot.create_forum_topic(
                    chat_id=self._chat_id, name=name,
                )
                thread_id = topic.message_thread_id
                self._persistent_topics[category] = thread_id
                await self._persist_topic(category, thread_id)
                logger.info(
                    "Created persistent topic '%s' (thread_id=%d) for category '%s'",
                    name, thread_id, category,
                )
                return thread_id
            except Exception:
                # Log every failure at ERROR, not warn-once at WARNING.
                # The caller retries lazy-creation on every delivery, so a
                # persistent failure (rate limit, perms regression, Telegram
                # API flake) used to be invisible after the first hit and
                # silently routed messages to DM fallback.  Logging every
                # attempt makes the problem visible in health_errors MCP and
                # the dashboard error feed immediately.
                logger.error(
                    "Failed to create forum topic for category '%s' "
                    "(chat_id=%d, name=%r); caller will fall back to DM "
                    "delivery",
                    category, self._chat_id, name, exc_info=True,
                )
                return None

    def get_thread_id(self, category: str) -> int | None:
        """Get the thread_id for a category without creating. Returns None if not created yet."""
        return self._persistent_topics.get(category)

    async def recent_outbound(self, category: str, *, limit: int) -> list[dict] | None:
        """What this bot last posted in ``category``'s topic, newest first.

        Read back from the outbound rows ``_send_single`` persists, so it
        survives a restart. ``None`` means it cannot be known (no database, or
        the topic does not exist yet), which is not the same as "nothing
        posted". A failed read raises.
        """
        thread_id = self.get_thread_id(category)
        if self._db is None or thread_id is None:
            return None
        from genesis.db.crud.telegram_messages import latest_outbound

        return await latest_outbound(self._db, self._chat_id, thread_id, limit=limit)

    async def send_to_category(
        self,
        category: str,
        text: str,
        *,
        parse_mode: str | None = "HTML",
    ) -> str | None:
        """Send a message to a category's persistent topic. Returns message_id or None.

        Splits long messages to stay within Telegram's 4096-char limit.
        Returns the message_id of the first chunk (used for reply mapping).
        """
        receipts, _complete = await self._send_category_chunks(category, text, parse_mode=parse_mode)
        return receipts[0] if receipts else None

    async def send_complete_to_category(
        self, category: str, text: str, *, parse_mode: str | None = "HTML", chunk_prefix: str = "",
    ) -> tuple[int, tuple[str, ...]] | None:
        """Return the chat and all message IDs only when every chunk was sent."""
        receipts, complete = await self._send_category_chunks(
            category, text, parse_mode=parse_mode, must_stay_in_thread=True, chunk_prefix=chunk_prefix,
        )
        return (self._chat_id, receipts) if complete and receipts else None

    async def _send_category_chunks(
        self, category: str, text: str, *, parse_mode: str | None,
        must_stay_in_thread: bool = False, chunk_prefix: str = "",
    ) -> tuple[tuple[str, ...], bool]:
        from genesis.channels.telegram._handler_helpers import _TG_MAX_LEN, _split_for_telegram

        thread_id = await self.get_or_create_persistent(category)
        if thread_id is None:
            return (), False

        chunks = _split_for_telegram(text, limit=_TG_MAX_LEN - len(chunk_prefix))
        receipts: list[str] = []

        for i, chunk in enumerate(chunks):
            msg_id = await self._send_single(
                chunk_prefix + chunk, thread_id=thread_id, category=category,
                parse_mode=parse_mode,
            )
            if must_stay_in_thread and self.get_thread_id(category) != thread_id:
                return tuple(receipts), False
            if msg_id is None:
                if receipts:
                    logger.warning(
                        "Partial delivery to '%s': %d/%d chunks sent", category, i, len(chunks),
                    )
                return tuple(receipts), False
            receipts.append(msg_id)

        return tuple(receipts), True

    async def _send_message_healed(self, **kwargs):
        """Send via the bot, self-healing a shutdown-closed httpx client once.

        Wraps the raw ``bot.send_message`` (TopicManager holds the bot directly,
        bypassing the adapter's send methods) so a closed send client is rebuilt
        and retried instead of failing permanently.
        """
        return await send_with_client_heal(
            self._bot,
            lambda: self._bot.send_message(**kwargs),
            stopping=self._stopping,
        )

    async def _send_single(
        self,
        text: str,
        *,
        thread_id: int,
        category: str,
        parse_mode: str | None = "HTML",
    ) -> str | None:
        """Send a single message chunk to a topic. Handles retries for
        deleted topics and parse failures. Returns message_id or None."""
        try:
            kwargs: dict = {
                "chat_id": self._chat_id,
                "text": text,
                "message_thread_id": thread_id,
            }
            if parse_mode:
                kwargs["parse_mode"] = parse_mode
            try:
                msg = await self._send_message_healed(**kwargs)
            except BadRequest as exc:
                err_msg = str(exc).lower()
                if "thread not found" in err_msg:
                    # Topic was deleted — recreate it
                    logger.warning("Topic for '%s' was deleted, recreating", category)
                    self._persistent_topics.pop(category, None)
                    thread_id = await self.get_or_create_persistent(category)
                    if thread_id is None:
                        return None
                    kwargs["message_thread_id"] = thread_id
                    msg = await self._send_message_healed(**kwargs)
                elif parse_mode and ("can't parse" in err_msg or "parse entities" in err_msg):
                    logger.warning(
                        "Topic send with %s failed, retrying plain",
                        parse_mode, exc_info=True,
                    )
                    kwargs.pop("parse_mode", None)
                    msg = await self._send_message_healed(**kwargs)
                else:
                    raise
            # Persist outbound message for audit trail + reply resolution
            if self._db is not None:
                try:
                    from genesis.db.crud.telegram_messages import store

                    await store(
                        self._db,
                        chat_id=self._chat_id,
                        message_id=msg.message_id,
                        sender="genesis",
                        content=text,
                        thread_id=thread_id,
                        direction="outbound",
                    )
                except Exception:
                    logger.debug(
                        "Failed to persist topic message %s",
                        msg.message_id,
                        exc_info=True,
                    )

            return str(msg.message_id)
        except Exception:
            logger.error(
                "Failed to send to topic category '%s'",
                category, exc_info=True,
            )
            return None

    async def close_orphaned_topics(self, thread_ids: set[int]) -> int:
        """Close orphaned forum topics by thread_id. Returns count closed."""
        closed = 0
        for tid in sorted(thread_ids):
            try:
                await self._bot.close_forum_topic(
                    chat_id=self._chat_id, message_thread_id=tid,
                )
                closed += 1
                logger.info("Closed orphaned topic thread_id=%d", tid)
            except BadRequest:
                logger.debug("Topic thread_id=%d already closed or deleted", tid)
            except Exception:
                logger.warning(
                    "Failed to close orphaned topic thread_id=%d", tid, exc_info=True,
                )
        return closed

    def resolve_outreach_category(self, outreach_category: str) -> str:
        """Map an outreach category to a topic category.

        E.g., "blocker" → "alert", "surplus" → "surplus".
        """
        mapping = {
            "blocker": "alert",
            "alert": "alert",
            "morning_report": "morning_report",
            "digest": "morning_report",
            "surplus": "surplus",
            "recon": "recon",
            "ego_proposals": "ego_proposals",
            "ego_dispatches": "ego_dispatches",
            # Autonomous CLI approvals get their own topic so the inline
            # button UX and "approve all N pending" semantics are clearly
            # scoped — they don't mix with general alerts.
            "approval": "approvals",
            "content": "content_review",
            # Marketing campaign updates get their OWN topic — NOT the shared
            # "morning_report" that generic 'digest' messages route to.
            "marketing": "marketing",
        }
        topic = mapping.get(outreach_category)
        if topic is None:
            # Unmapped category — route to the visible conversation topic,
            # NOT surplus (the debug dump where the Jun 2026 ego_notification
            # misroute silently landed). Log so a missing mapping surfaces
            # instead of vanishing.
            logger.warning(
                "No topic mapping for outreach category %r — routing to "
                "'conversation'. Add an explicit mapping if this is real.",
                outreach_category,
            )
            return "conversation"
        return topic
