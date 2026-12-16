"""SessionManager — CC session lifecycle: create, track, morning reset, health."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from genesis.cc.types import (
    CCModel,
    ChannelType,
    EffortLevel,
    SessionType,
    session_origin_for_channel,
)
from genesis.db.crud import cc_sessions
from genesis.util import tz
from genesis.util.tasks import tracked_task

logger = logging.getLogger(__name__)

# Callback signatures for session lifecycle hooks
OnSessionStart = Callable[
    [str, str, str], Awaitable[None]
]  # (session_id, session_type, source_tag)
OnSessionEnd = Callable[[str], Awaitable[None]]  # (session_id,)


class SessionManager:
    def __init__(self, *, db, invoker=None, event_bus=None, day_boundary_hour: int = 0):
        self._db = db
        self._invoker = invoker
        self._event_bus = event_bus
        self._day_boundary_hour = day_boundary_hour
        self._on_start_hooks: list[OnSessionStart] = []
        self._on_end_hooks: list[OnSessionEnd] = []
        self._live_background: Callable[[str], bool] = lambda _sid: False
        # Pending-bookmark extraction (the slow LLM phase, #3032) runs as a
        # tracked background task; kept here so it is not garbage-collected
        # mid-flight. Initial persistence (memory-store write + bookmark
        # index) is awaited in get_or_create_foreground so first-turn recall
        # can already find the bookmark.
        self._pending_bookmark_task: asyncio.Task | None = None
        # Background task persisting a handoff that arrived while the
        # extraction worker was busy; see _on_pending_bookmark_extraction_done.
        self._pending_bookmark_processing_task: asyncio.Task | None = None
        # Handoff claimed by rename to pending_bookmark.json.claimed-* (see
        # _claim_pending_bookmark_file) whose persistence has not completed.
        # The claimed file is deleted only after persistence succeeds, so
        # cancellation/failure leaves it recoverable (#5679).
        self._pending_bookmark_claimed_file: Path | None = None
        # Claimed files whose removal failed after persistence/discard: skipped
        # on subsequent claims so an unremovable file cannot starve new handoffs.
        self._pending_bookmark_unremovable: set[str] = set()
        # Set by aclose() before cancelling any task: done callbacks and
        # schedulers must not start replacement work during shutdown.
        self._pending_bookmark_closed = False
        # Extraction payloads waiting for the worker, in claim order.
        self._pending_bookmark_extraction_queue: list[dict] = []
        # Serializes claims/persistence: two concurrent foreground creations
        # must not both claim the same orphaned handoff and persist it twice.
        self._pending_bookmark_persist_lock = asyncio.Lock()

    @property
    def db(self):
        """The connection this manager writes cc_sessions rows through."""
        return self._db

    def set_background_liveness(self, probe: Callable[[str], bool]) -> None:
        self._live_background = probe

    async def start_prepared(self, session_id: str) -> None:
        """Fire normal lifecycle hooks after a prepared session is registered."""
        row = await cc_sessions.get_by_id(self._db, session_id)
        for hook in self._on_start_hooks:
            try:
                await hook(session_id, row["session_type"], row["source_tag"])
            except Exception:
                logger.error("Session start hook failed for %s", session_id[:8], exc_info=True)

    _PENDING_BOOKMARK_FILE = Path.home() / ".genesis" / "pending_bookmark.json"

    def add_on_start(self, hook: OnSessionStart) -> None:
        """Register a callback fired when a background session is created."""
        self._on_start_hooks.append(hook)

    def add_on_end(self, hook: OnSessionEnd) -> None:
        """Register a callback fired when a session completes or fails."""
        self._on_end_hooks.append(hook)

    async def get_or_create_foreground(
        self,
        *,
        user_id: str,
        channel: ChannelType | str,
        model: CCModel = CCModel.SONNET,
        effort: EffortLevel = EffortLevel.MEDIUM,
        thread_id: str | None = None,
        chat_id: str | None = None,
    ) -> dict:
        ch = str(channel)
        existing = await cc_sessions.get_active_foreground(
            self._db,
            user_id=user_id,
            channel=ch,
            thread_id=thread_id,
        )
        if existing:
            # A dark foreground session reaped to 'checkpointed' by the
            # liveness reaper (D3) is still resumable — flip it back to 'active'
            # on reuse so the turn resumes via --resume exactly as before the
            # reap (cc_session_id / model / effort are left untouched).
            if existing.get("status") == "checkpointed":
                await cc_sessions.update_status(self._db, existing["id"], status="active")
                existing["status"] = "active"
            return existing

        # Persist any pending auto-bookmark from the previous session
        # (#3032): await only initial persistence (memory-store write +
        # bookmark index, no LLM call) so the first turn's recall can
        # already find the bookmark, and run the LLM extraction phase in
        # the background. As before this change, a failure here — including
        # a filesystem error probing the handoff file — is logged and must
        # never block session creation.
        try:
            await self._persist_pending_bookmark()
        except Exception:
            logger.error("Failed to process pending bookmark", exc_info=True)
        now = datetime.now(UTC).isoformat()
        sess_id = str(uuid.uuid4())
        await cc_sessions.create(
            self._db,
            id=sess_id,
            session_type="foreground",
            model=str(model),
            effort=str(effort),
            status="active",
            user_id=user_id,
            channel=ch,
            started_at=now,
            last_activity_at=now,
            source_tag="foreground",
            thread_id=thread_id,
            chat_id=chat_id,
            # WS-3 durable gateway origin: a gateway conversation (web/OpenClaw,
            # WhatsApp, voice) stamps external_untrusted so reflection_window_origin
            # (which reads cc_sessions.origin_class) does not treat a reflection
            # overlapping it as first_party and launder its user_model_delta.
            # Owner-attended (terminal/Telegram) → None (foreground stays NULL,
            # read as first_party — unchanged).
            origin_class=session_origin_for_channel(channel),
        )
        return await cc_sessions.get_by_id(self._db, sess_id)

    async def create_background(
        self,
        *,
        session_type: SessionType,
        model: CCModel,
        effort: EffortLevel = EffortLevel.MEDIUM,
        source_tag: str = "background",
        skill_tags: list[str] | None = None,
        dispatch_mode: str | None = None,
        profile: str | None = None,
        origin: str | None = None,
        queue_id: str | None = None,
    ) -> dict:
        now = datetime.now(UTC).isoformat()
        sess_id = str(uuid.uuid4())
        meta: dict = {}
        if queue_id:
            # The direct-session queue claim this run serves: stale-claim
            # recovery reads it to tell a started claim from one never run.
            meta["queue_id"] = queue_id
        if skill_tags:
            meta["skill_tags"] = skill_tags
        if dispatch_mode:
            meta["dispatch_mode"] = dispatch_mode
        if profile:
            meta["profile"] = profile
        metadata = json.dumps(meta) if meta else None
        await cc_sessions.create(
            self._db,
            id=sess_id,
            session_type=str(session_type),
            model=str(model),
            effort=str(effort),
            status="active",
            started_at=now,
            last_activity_at=now,
            source_tag=source_tag,
            metadata=metadata,
            # WS-3 gate-2 substrate: durable session provenance, derived from
            # the DISPATCH PROFILE by the caller (never a tool scan — that
            # coarseness is exactly what sank gate-1's shadow signal). None =
            # first-party dispatch; foreground sessions also stay NULL
            # (owner-supervised, read as first_party).
            origin_class=origin,
        )
        sess = await cc_sessions.get_by_id(self._db, sess_id)
        for hook in self._on_start_hooks:
            try:
                await hook(sess_id, str(session_type), source_tag)
            except Exception:
                logger.error("Session start hook failed for %s", sess_id[:8], exc_info=True)
        return sess

    async def checkpoint(self, session_id: str) -> None:
        await cc_sessions.update_status(self._db, session_id, status="checkpointed")

    async def complete(
        self,
        session_id: str,
        *,
        cost_usd: float = 0.0,
        input_tokens: int = 0,
        output_tokens: int = 0,
        outcome: str | None = None,
        outcome_reason: str | None = None,
    ) -> None:
        """Clean exit. ``outcome`` says whether it did its job; omitted, the
        writer records ``unreported`` (it exited, nothing said how it went)."""
        await cc_sessions.update_status(
            self._db,
            session_id,
            status="completed",
            outcome=outcome,
            outcome_reason=outcome_reason,
        )
        if cost_usd > 0 or input_tokens > 0:
            try:
                await self._db.execute(
                    """UPDATE cc_sessions
                       SET cost_usd = ?, input_tokens = ?, output_tokens = ?
                       WHERE id = ?""",
                    (cost_usd, input_tokens, output_tokens, session_id),
                )
                await self._db.commit()
            except Exception:
                logger.error("Failed to record CC session cost data", exc_info=True)
        await self._fire_end_hooks(session_id)

    async def fail(
        self, session_id: str, *, reason: str | None = None, outcome: str = "failed"
    ) -> None:
        """Record the failure AND its reason, which this used to discard.

        ``outcome`` refines what kind of non-success it was: ``parked`` for
        work that resumes on its own (a rate-limit park, or an inbox item
        deferred to its retry lane), so it is not a stop to report; ``partial``
        for a run that exited cleanly without finishing.
        """
        await cc_sessions.update_status(
            self._db,
            session_id,
            status="failed",
            outcome=outcome,
            outcome_reason=reason,
        )
        await self._fire_end_hooks(session_id)

    async def _fire_end_hooks(self, session_id: str) -> None:
        for hook in self._on_end_hooks:
            try:
                await hook(session_id)
            except Exception:
                logger.error("Session end hook failed for %s", session_id[:8], exc_info=True)

    async def update_activity(self, session_id: str) -> None:
        now = datetime.now(UTC).isoformat()
        await cc_sessions.update_activity(self._db, session_id, last_activity_at=now)

    async def check_morning_reset(self, *, user_id: str, now: datetime | None = None) -> bool:
        """Check if sessions from a previous day boundary should be reset.

        Returns True if there are completed/expired sessions from before
        the current day boundary (suggesting a new day has started).

        The boundary is local-midnight (``day_boundary_hour`` in the user's
        timezone) serialized in UTC — matching the ``+00:00`` timestamps stored
        in ``cc_sessions`` so the ``query_stale`` string ``<`` comparison stays
        lexicographically correct (see :func:`genesis.util.tz.local_day_boundary`).

        *now* is injectable for deterministic tests; defaults to the current
        instant.
        """
        boundary_iso = tz.local_day_boundary(self._day_boundary_hour, now=now).isoformat()

        # Check if there are sessions that completed before today's boundary
        rows = await cc_sessions.query_stale(self._db, older_than=boundary_iso)
        return len(rows) > 0

    # Source tags that are safe to auto-expire. Reflection output is persisted
    # in the observations table (not cc_sessions), so expiring session records
    # does NOT lose reflection history or context continuity.
    _EXPIRABLE_SOURCE_TAGS = frozenset(
        {
            "reflection_light",
            "reflection_micro",
            "reflection_deep",
            "reflection_strategic",
            "brainstorm",
            "weekly_assessment",
            "quality_calibration",
            "code_audit",
            "infrastructure_monitor",
            "direct_session",
        }
    )
    # Source tags to NEVER auto-expire — currently empty. Only foreground
    # sessions are preserved (handled by the session_type check below).
    _PRESERVE_SOURCE_TAGS: frozenset[str] = frozenset()

    async def _relay_alert_before_expiry(self, row) -> bool:
        """Queue the owner alert a relayed session owes; False when it could not be."""
        from genesis.cc.managed_session import _notify_owner_relay, metadata, never_launched

        meta = metadata(row)
        if row.get("source_tag") != "agent_api" or not meta.get("owner_relay"):
            return True
        if never_launched(meta):
            return True  # Prepared and never launched: nothing ran to act.
        try:
            await _notify_owner_relay(
                self._db, row["id"], uncertain=True, ended="expired", reason="expired_idle"
            )
        except Exception as exc:
            logger.warning(
                "Owner-relay alert not queued for idle %s; not expired yet (exception=%s)",
                row["id"][:8],
                type(exc).__name__,
            )
            return False
        return True

    async def cleanup_stale(self, *, max_idle_minutes: int = 60) -> int:
        """Expire stale background sessions per type-specific policy.

        Policy:
        - Foreground: NEVER auto-expire (user might resume)
        - All background types: expire after idle
        """
        cutoff = (datetime.now(UTC) - timedelta(minutes=max_idle_minutes)).isoformat()
        stale = await cc_sessions.query_stale(self._db, older_than=cutoff)
        count = 0
        for row in stale:
            if self._live_background(row["id"]):
                continue
            session_type = row.get("session_type", "")
            source_tag = row.get("source_tag", "")

            # NEVER expire foreground sessions
            if session_type == "foreground":
                continue

            # Skip preserved tags (currently empty — foreground handled above)
            if source_tag in self._PRESERVE_SOURCE_TAGS:
                continue

            # Expire if source_tag is in the expirable set, OR if it's a
            # background_task type, OR if unrecognised (default: expire)
            if (
                source_tag in self._EXPIRABLE_SOURCE_TAGS
                or session_type == "background_task"
                or session_type != "foreground"
            ):
                # A relayed managed session that never finished may have acted:
                # its owner alert is queued before it leaves active, or it stays
                # for the next pass (boot reconciliation reads only active rows).
                if not await self._relay_alert_before_expiry(row):
                    continue
                # Conditional on the row still being active: a session that
                # finished between the read above and this write keeps its
                # real outcome instead of being stamped expired.
                expired = await cc_sessions.update_status(
                    self._db,
                    row["id"],
                    status="expired",
                    outcome="expired",
                    outcome_reason="expired_idle",
                    only_if_active=True,
                )
                if not expired:
                    continue
                await self._fire_end_hooks(row["id"])
                count += 1

        if count:
            logger.info(
                "Expired %d stale background sessions (idle > %d min)", count, max_idle_minutes
            )
        return count

    async def process_pending_bookmark(self) -> str | None:
        """Persist a pending auto-bookmark from the previous session.

        Returns the bookmark_id once persisted (memory-store write +
        bookmark index), None when nothing is pending. The LLM extraction
        phase is scheduled in the background: returning does not mean
        extraction finished, only that the bookmark is recallable.
        """
        return await self._persist_pending_bookmark()

    def _claim_pending_bookmark_file(self) -> Path | None:
        """Atomically claim the next pending handoff by renaming it.

        Renaming (rather than read-then-unlink of the pending path) is the
        identity mechanism that separates a new handoff from one a
        previous pass could not remove:

        - A SessionEnd that writes while we persist/extract creates a
          NEW pending file; our cleanup deletes only our claimed file
          (``pending_bookmark.json.claimed-*``), never that new file.
        - A claimed file left behind by a failed persistence or a failed
          removal is an orphan: it is picked up first on the next claim,
          but completion callbacks key off the pending path only, so an
          orphan alone never triggers an immediate retry loop.
        - The claimed file stays on disk until persistence succeeds, so
          cancellation during persistence leaves it recoverable instead
          of discarding the only copy of the handoff.

        Filesystem errors (including ``PermissionError`` from globbing
        an unsearchable directory, which ``Path.exists()`` propagates on
        Python 3.12) are logged and reported as "no handoff": they must
        never block foreground session creation.
        """
        pending = self._PENDING_BOOKMARK_FILE
        if self._pending_bookmark_unremovable:
            for name in list(self._pending_bookmark_unremovable):
                try:
                    (pending.parent / name).unlink(missing_ok=True)
                except OSError:
                    pass
                else:
                    self._pending_bookmark_unremovable.discard(name)
        try:
            orphans = [
                p
                for p in sorted(pending.parent.glob(f"{pending.name}.claimed-*"))
                if p.name not in self._pending_bookmark_unremovable
            ]
        except OSError:
            logger.warning("Cannot scan for claimed pending bookmark files", exc_info=True)
            return None
        if orphans:
            self._pending_bookmark_claimed_file = orphans[0]
            return orphans[0]
        claimed = pending.with_name(f"{pending.name}.claimed-{uuid.uuid4().hex}")
        try:
            pending.rename(claimed)
        except FileNotFoundError:
            return None
        except OSError:
            logger.warning("Cannot claim pending bookmark file", exc_info=True)
            return None
        self._pending_bookmark_claimed_file = claimed
        return claimed

    def _discard_claimed_pending_bookmark(self, claimed: Path) -> None:
        """Delete a claimed handoff that can never persist (corrupt/empty)."""
        try:
            claimed.unlink(missing_ok=True)
        except OSError:
            self._pending_bookmark_unremovable.add(claimed.name)
            if self._pending_bookmark_claimed_file == claimed:
                self._pending_bookmark_claimed_file = None
            logger.warning(
                "Failed to discard claimed pending bookmark %s", claimed.name, exc_info=True
            )
            return
        if self._pending_bookmark_claimed_file == claimed:
            self._pending_bookmark_claimed_file = None

    async def _persist_pending_bookmark(self) -> str | None:
        """Serialized entry point: concurrent creations claim one handoff once."""
        async with self._pending_bookmark_persist_lock:
            return await self._persist_pending_bookmark_locked()

    async def _persist_pending_bookmark_locked(self) -> str | None:
        """Claim and persist the pending handoff; schedule its extraction.

        The claimed file is deleted only after ``persist_micro`` returns.
        Runtime-unavailable and persistence failures leave it in place for
        the next foreground creation; cancellation likewise propagates
        with the file untouched. Corrupt or empty handoffs are discarded
        (they would only fail the same way on every retry).
        """
        claimed = self._claim_pending_bookmark_file()
        if claimed is None:
            return None

        try:
            data = json.loads(claimed.read_text())
        except (json.JSONDecodeError, OSError):
            logger.warning("Failed to read pending bookmark file", exc_info=True)
            self._discard_claimed_pending_bookmark(claimed)
            return None
        if not isinstance(data, dict):
            self._discard_claimed_pending_bookmark(claimed)
            return None

        session_id = data.get("session_id", "")
        messages = data.get("messages", [])
        transcript_path = data.get("transcript_path", "")

        if (
            not isinstance(session_id, str)
            or not session_id
            or not isinstance(messages, list)
            or not messages
        ):
            self._discard_claimed_pending_bookmark(claimed)
            return None

        try:
            from genesis.bookmark.manager import BookmarkManager
            from genesis.runtime import GenesisRuntime

            rt = GenesisRuntime.instance()
            if rt.memory_store is None or rt.hybrid_retriever is None:
                logger.warning(
                    "Runtime not ready to persist pending bookmark; "
                    "leaving claimed handoff for the next foreground creation"
                )
                return None

            mgr = BookmarkManager(
                memory_store=rt.memory_store,
                hybrid_retriever=rt.hybrid_retriever,
                db=self._db,
            )
            bookmark_id = await mgr.persist_micro(
                cc_session_id=session_id,
                context_messages=messages,
                transcript_path=transcript_path,
            )
        except Exception:
            logger.error("Failed to create auto-bookmark", exc_info=True)
            return None

        try:
            claimed.unlink(missing_ok=True)
        except OSError:
            self._pending_bookmark_unremovable.add(claimed.name)
            if self._pending_bookmark_claimed_file == claimed:
                self._pending_bookmark_claimed_file = None
            logger.warning(
                "Failed to remove claimed pending bookmark %s; "
                "skipping further re-claims so newer handoffs are not blocked",
                claimed.name,
                exc_info=True,
            )
        else:
            if self._pending_bookmark_claimed_file == claimed:
                self._pending_bookmark_claimed_file = None

        logger.info(
            "Auto-created bookmark %s for previous session %s",
            bookmark_id[:8],
            session_id[:8],
        )
        self._pending_bookmark_extraction_queue.append(
            {
                "bookmark_id": bookmark_id,
                "session_id": session_id,
                "messages": messages,
                "transcript_path": transcript_path,
            }
        )
        self._schedule_bookmark_extraction()
        return bookmark_id

    def _schedule_bookmark_extraction(self) -> None:
        """Start the extraction worker if none is running (#3032).

        The worker reference is kept on ``self._pending_bookmark_task`` so
        it is not garbage-collected mid-flight; while it runs, queued
        payloads are drained by its loop, so a second schedule is a no-op.
        """
        if self._pending_bookmark_closed:
            return
        task = self._pending_bookmark_task
        if task is not None and not task.done():
            return
        worker = tracked_task(
            self._run_bookmark_extraction_queue(),
            name="genesis-pending-bookmark",
        )
        self._pending_bookmark_task = worker
        worker.add_done_callback(self._on_pending_bookmark_extraction_done)

    async def _run_bookmark_extraction_queue(self) -> None:
        """Run deferred LLM extractions in claim order, one failure-safe pass each."""
        while self._pending_bookmark_extraction_queue and not self._pending_bookmark_closed:
            payload = self._pending_bookmark_extraction_queue.pop(0)
            try:
                from genesis.bookmark.manager import BookmarkManager
                from genesis.runtime import GenesisRuntime

                rt = GenesisRuntime.instance()
                if rt.memory_store is None or rt.hybrid_retriever is None:
                    logger.warning(
                        "Runtime not ready for bookmark extraction; skipping session %s",
                        str(payload.get("session_id", ""))[:8],
                    )
                    continue
                mgr = BookmarkManager(
                    memory_store=rt.memory_store,
                    hybrid_retriever=rt.hybrid_retriever,
                    db=self._db,
                )
                await mgr.run_micro_extraction(
                    bookmark_id=payload["bookmark_id"],
                    cc_session_id=payload["session_id"],
                    context_messages=payload["messages"],
                    transcript_path=payload["transcript_path"],
                )
            except Exception:
                logger.error(
                    "Failed to run deferred bookmark extraction for session %s",
                    str(payload.get("session_id", ""))[:8],
                    exc_info=True,
                )

    def _pending_bookmark_file_present(self) -> bool:
        """Whether a NEW handoff sits at the pending path (FS-errors logged)."""
        try:
            return self._PENDING_BOOKMARK_FILE.exists()
        except OSError:
            logger.warning("Cannot check for pending bookmark file", exc_info=True)
            return False

    def _on_pending_bookmark_extraction_done(self, task: asyncio.Task) -> None:
        """Drain a handoff written while extraction was running.

        The finished pass claimed its input by rename, so a file at the
        pending path now can only be a new handoff (e.g. a second
        SessionEnd with no foreground creation in between); a claimed
        orphan we failed to remove or persist is not at that path and
        does not retrigger a pass here. Both halves of that distinction
        are what the previous existed-before flag got wrong.
        """
        if self._pending_bookmark_closed or task.cancelled():
            return
        if self._pending_bookmark_extraction_queue:
            self._schedule_bookmark_extraction()
        elif self._pending_bookmark_file_present():
            self._schedule_pending_bookmark()

    def _schedule_pending_bookmark(self) -> None:
        """Start ``_persist_pending_bookmark`` as a tracked background task.

        Used for handoffs that arrive while the extraction worker is busy
        and no foreground creation awaits them. While a processing task
        is in flight a second schedule is a no-op: its done callback
        rechecks the pending path when it completes.
        """
        if self._pending_bookmark_closed:
            return
        task = self._pending_bookmark_processing_task
        if task is not None and not task.done():
            return
        processing = tracked_task(
            self._persist_pending_bookmark(),
            name="genesis-pending-bookmark-persist",
        )
        self._pending_bookmark_processing_task = processing
        processing.add_done_callback(self._on_pending_bookmark_processing_done)

    def _on_pending_bookmark_processing_done(self, task: asyncio.Task) -> None:
        """Follow up if a new handoff arrived during background persistence."""
        if self._pending_bookmark_closed or task.cancelled():
            return
        if self._pending_bookmark_file_present():
            self._schedule_pending_bookmark()

    async def aclose(self) -> None:
        """Stop pending-bookmark background work (public shutdown hook).

        The closed flag is set FIRST, before any task is cancelled, so a
        completion callback cannot start replacement work while shutdown
        awaits the cancelled task. Cancelling extraction is safe: the
        bookmark was persisted before extraction was queued. Cancelling
        in-flight persistence leaves the claimed handoff file on disk,
        recoverable by the next launch or foreground creation.
        """
        self._pending_bookmark_closed = True
        for task in (self._pending_bookmark_processing_task, self._pending_bookmark_task):
            if task is None or task.done():
                continue
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
