"""SessionManager — CC session lifecycle: create, track, morning reset, health."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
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


def _pid_alive(pid: int) -> bool:
    """Whether a process with this pid exists (another user's counts as alive)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class SessionManager:
    def __init__(self, *, db, invoker=None, event_bus=None, day_boundary_hour: int = 0):
        self._db = db
        self._invoker = invoker
        self._event_bus = event_bus
        self._day_boundary_hour = day_boundary_hour
        self._on_start_hooks: list[OnSessionStart] = []
        self._on_end_hooks: list[OnSessionEnd] = []
        self._live_background: Callable[[str], bool] = lambda _sid: False
        # Strong references to fire-and-forget work: the event loop holds
        # tasks only weakly, so an unreferenced one can be collected mid-run.
        self._background: set[asyncio.Task] = set()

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
            # A reused session never takes the pending file (a SessionEnd may
            # be writing it), but it recovers a claim a stopped server left,
            # so a long-lived thread does not strand one until a new session.
            self._drain_pending_bookmarks_in_background(include_pending=False)
            return existing

        # Bookmark the previous session in the background. The pending file is
        # written by whichever session ended last, and bookmarking it runs an
        # LLM extraction (104 s once, after a provider fallback) that the new
        # session's first reply must not wait for.
        self._drain_pending_bookmarks_in_background(include_pending=True)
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
        self,
        session_id: str,
        *,
        reason: str | None = None,
        outcome: str = "failed",
        cost_usd: float = 0.0,
        input_tokens: int = 0,
        output_tokens: int = 0,
    ) -> None:
        """Record the failure AND its reason, which this used to discard.

        ``outcome`` refines what kind of non-success it was: ``parked`` for
        work that resumes on its own (a rate-limit park, or an inbox item
        deferred to its retry lane), so it is not a stop to report; ``partial``
        for a run that exited cleanly without finishing.

        Usage observed before the failure is recorded too (#3045): a timed-out
        session is the most expensive kind, and ``fail`` writing only the
        status made it report as free. Same guard as ``complete`` -- nothing
        is written when nothing was spent.
        """
        await cc_sessions.update_status(
            self._db,
            session_id,
            status="failed",
            outcome=outcome,
            outcome_reason=reason,
        )
        if cost_usd > 0 or input_tokens > 0 or output_tokens > 0:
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

    def _drain_pending_bookmarks_in_background(self, *, include_pending: bool) -> None:
        task = tracked_task(
            self._drain_pending_bookmarks(include_pending=include_pending),
            name="pending-bookmark",
            logger=logger,
        )
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _drain_pending_bookmarks(self, *, include_pending: bool) -> None:
        """Bookmark every request there is to claim, not only the first.

        Each claim is released or dropped before the next is taken, and a
        claim this process holds is never re-taken, so the loop ends.
        """
        while (claim := self._claim_pending_bookmark(include_pending=include_pending)) is not None:
            await self._process_bookmark_claim(claim)

    def _claim_pending_bookmark(self, *, include_pending: bool = True) -> Path | None:
        """Take the pending request, or a claim a stopped process left behind.

        The request is renamed to a claim named after this process, so two new
        sessions can never both take it. The claim is deleted only once the
        bookmark is indexed: a server stopped mid-bookmark leaves it, and the
        next start (a new process) picks it up.
        """
        pending = self._PENDING_BOOKMARK_FILE
        prefix = f"{pending.name}.claim-"
        leftovers = []
        for path in pending.parent.glob(f"{prefix}*"):
            owner = path.name[len(prefix):].split("-", 1)[0]
            if owner.isdigit() and int(owner) != os.getpid() and not _pid_alive(int(owner)):
                leftovers.append(path)
        # The pending file first: a SessionEnd can overwrite it, while a left
        # claim waits safely, so it must not sit behind slow leftover work.
        for path in [*([pending] if include_pending else []), *sorted(leftovers)]:
            claim = pending.with_name(f"{prefix}{os.getpid()}-{uuid.uuid4().hex[:8]}")
            try:
                os.rename(path, claim)
            except FileNotFoundError:
                continue
            except OSError:
                logger.warning("Failed to claim pending bookmark %s", path.name, exc_info=True)
                continue
            return claim
        return None

    async def process_pending_bookmark(self) -> str | None:
        """Check for and process a pending auto-bookmark from the previous session.

        Returns the bookmark_id if created, None otherwise.
        Called on foreground session creation to pick up SessionEnd hook data.
        """
        claim = self._claim_pending_bookmark()
        if claim is None:
            return None
        return await self._process_bookmark_claim(claim)

    async def _process_bookmark_claim(self, claim: Path) -> str | None:
        def drop() -> None:
            with contextlib.suppress(OSError):
                claim.unlink(missing_ok=True)

        try:
            data = json.loads(claim.read_text())
        except (json.JSONDecodeError, OSError):
            logger.warning("Failed to read pending bookmark file", exc_info=True)
            drop()
            return None
        if not isinstance(data, dict):
            logger.warning("Pending bookmark file is not an object; dropped")
            drop()
            return None

        session_id = data.get("session_id", "")
        messages = data.get("messages", [])
        transcript_path = data.get("transcript_path", "")

        if not session_id or not messages:
            drop()
            return None

        try:
            from genesis.bookmark.manager import BookmarkManager
            from genesis.runtime import GenesisRuntime

            rt = GenesisRuntime.instance()
            if rt.memory_store is None or rt.hybrid_retriever is None:
                drop()
                return None

            mgr = BookmarkManager(
                memory_store=rt.memory_store,
                hybrid_retriever=rt.hybrid_retriever,
                db=self._db,
            )

            indexed = False

            async def release_claim() -> None:
                nonlocal indexed
                indexed = True
                drop()

            bookmark_id = await mgr.create_micro(
                cc_session_id=session_id,
                context_messages=messages,
                transcript_path=transcript_path,
                on_indexed=release_claim,
            )
            if not indexed:
                # create_micro logged the failed index write and returned; a
                # claim kept now would be re-run on every restart.
                logger.error(
                    "Auto-bookmark for previous session %s was not indexed; request dropped",
                    session_id[:8],
                )
                drop()
                return None
            logger.info(
                "Auto-created bookmark %s for previous session %s",
                bookmark_id[:8],
                session_id[:8],
            )
            return bookmark_id
        except Exception:
            # An ordinary failure drops the request, as before, so a broken
            # one is not retried forever; only an interruption leaves the claim.
            logger.error("Failed to create auto-bookmark", exc_info=True)
            drop()
            return None
