"""Outreach scheduler — morning report, surplus outreach, health alerts, engagement polling."""

from __future__ import annotations

import dataclasses
import html
import logging

import aiosqlite
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from genesis.content.drafter import clean_header
from genesis.env import user_timezone
from genesis.outreach.config import OutreachConfig
from genesis.outreach.engagement import EngagementTracker
from genesis.outreach.morning_report import MorningReportGenerator
from genesis.outreach.pipeline import OutreachPipeline
from genesis.outreach.types import (
    # Discord SUB-CHANNEL names used by campaign sessions in pending_outreach.
    # The outreach pipeline routes via adapter name ("discord"), not sub-channel.
    # Lives in outreach.types so `outreach_send` and this module share ONE list;
    # the private alias keeps existing references here reading unchanged.
    DISCORD_CHANNELS as _DISCORD_CHANNELS,
)
from genesis.outreach.types import (
    OWNER_ALERT_SUBJECTS,
    OutreachCategory,
    OutreachRequest,
    OutreachStatus,
)

logger = logging.getLogger(__name__)

# The only channels a relay alert goes out on, in fallback order (owner ruling
# 2026-11-28). Discord is a public community webhook and the agent channel carries
# peer envelopes, so a preference for either, or for voice, counts as unconfigured
# and the alert falls back to the first of these that is configured.
_RELAY_ALERT_CHANNELS = ("telegram", "email")


class OutreachScheduler:
    """Owns APScheduler jobs for outreach: morning report, surplus, engagement."""

    def __init__(
        self,
        pipeline: OutreachPipeline,
        morning_report: MorningReportGenerator,
        engagement: EngagementTracker,
        config: OutreachConfig,
        db: aiosqlite.Connection,
        *,
        event_bus: object | None = None,
    ) -> None:
        self._pipeline = pipeline
        self._morning = morning_report
        self._engagement = engagement
        self._config = config
        self._db = db
        self._event_bus = event_bus
        self._scheduler: AsyncIOScheduler | None = None
        # In-memory alert dedup — DB-independent fallback.
        # When DB is locked, the outreach_history dedup query fails silently
        # (returns empty set), causing repeated alerts. This dict survives
        # across health check cycles as a reliable dedup layer.
        self._alert_last_sent: dict[str, float] = {}  # alert_id → monotonic time
        # Critical observation dedup — prevents re-alerting if mark_surfaced
        # fails after successful delivery. Entries expire after 30 minutes.
        self._critical_obs_sent: dict[str, float] = {}  # obs_id → monotonic time
        # Pages this process delivered whose surfaced mark is not yet committed
        # in the database. Unlike the window above it does not expire: only the
        # mark ends it, so a delivered page is never sent twice by one process.
        # See _remark_delivered_critical_obs.
        self._critical_obs_delivered: set[str] = set()
        # Cache of last successful critical observation fetch — used as
        # fallback when the DB query fails (e.g., lock contention).
        self._cached_critical_obs: list[dict] = []
        self._cached_critical_obs_at: float = 0.0  # monotonic time of cache
        # Ambient-capture health — last-known status (alert only on a state change).
        self._ambient_health_status: str = "ok"
        # Cause keys already alerted on (from AmbientVerdict.causes). A bare
        # status-edge gate would swallow a NEW independent fault that appears
        # while the bridge is already degraded/down (e.g. an RSS regression
        # during a diar-worker outage) — track causes so new ones re-alert.
        self._ambient_health_causes: set[str] = set()

    @property
    def is_running(self) -> bool:
        """Whether the APScheduler event loop is active."""
        return self._scheduler is not None

    def start(self) -> None:
        if self._scheduler is not None:
            self._scheduler.shutdown(wait=False)
            logger.warning("OutreachScheduler.start() called while already running — restarting")
        self._scheduler = AsyncIOScheduler()
        hour, minute = self._config.morning_report_time.split(":")
        tz = user_timezone()
        self._scheduler.add_job(
            self._morning_report_job,
            "cron",
            hour=int(hour),
            minute=int(minute),
            timezone=tz,
            id="outreach_morning_report",
            replace_existing=True,
        )
        # NOTE: _surplus_outreach_job registration REMOVED — surplus findings
        # must not reach user without passing through Genesis proper (executor).
        # Findings are staged in surplus_insights for reflection to review.
        self._scheduler.add_job(
            self._engagement_poll_job,
            "interval",
            minutes=self._config.engagement_poll_minutes,
            id="outreach_engagement_poll",
            replace_existing=True,
        )
        # Health check — surfaces critical infrastructure problems to user
        self._scheduler.add_job(
            self._health_check_job,
            "interval",
            minutes=30,
            id="outreach_health_check",
            replace_existing=True,
        )
        # Drain pending outreach queue — picks up messages from foreground sessions
        self._scheduler.add_job(
            self._drain_pending_job,
            "interval",
            minutes=5,
            id="outreach_drain_pending",
            replace_existing=True,
        )
        # Critical observation alerting — surfaces critical observations to Telegram
        self._scheduler.add_job(
            self._critical_observations_job,
            "interval",
            minutes=5,
            id="outreach_critical_observations",
            replace_existing=True,
        )
        # Ambient capture health — alert if the edge ambient bridge goes dark.
        # No-op when ~/.genesis/ambient_remote.yaml is absent (other installs).
        self._scheduler.add_job(
            self._ambient_health_job,
            "interval",
            minutes=10,
            id="outreach_ambient_health",
            replace_existing=True,
        )
        # Stopped background sessions — at most one page an hour. Cron, not an
        # interval (an interval resets on restart); state is per row, so a
        # coalesced or missed fire neither skips nor repeats a stop.
        self._scheduler.add_job(
            self._stopped_sessions_job,
            "cron",
            minute=5,
            timezone=tz,
            id="outreach_stopped_sessions",
            replace_existing=True,
            coalesce=True,
            misfire_grace_time=3000,
        )
        self._scheduler.start()
        logger.info(
            "OutreachScheduler started (morning=%s:%s %s, engagement=%dm, health=30m, drain=5m, critical_obs=5m)",
            hour,
            minute,
            tz,
            self._config.engagement_poll_minutes,
        )

    async def stop(self) -> None:
        if self._scheduler:
            self._scheduler.shutdown(wait=False)
            self._scheduler = None

    async def _record_job_result(
        self, name: str, *, error: str | None = None, exc: BaseException | None = None
    ) -> None:
        """Record success/failure in runtime + emit event.

        Pass *exc* whenever an exception caused the failure — it is what makes
        the event diagnosable (``error_type`` + frames). A failure reported only
        as a semantic *error* string carries no ``error_type``, which is how
        consumers tell an internal defect from an external blocker.
        """
        from genesis.runtime import GenesisRuntime

        rt = GenesisRuntime.instance()
        if error or exc is not None:
            from genesis.observability.failure_details import error_summary, failure_details

            # One detail string for both sinks, so job_health.last_error and the
            # event message agree — and so passing only *exc* (no *error*) can
            # never render the message as "failed: None".
            detail = error_summary(exc, error) or "unknown"
            rt.record_job_failure(
                name,
                detail,
                error_type=type(exc).__name__ if exc is not None else None,
            )
            if self._event_bus:
                from genesis.observability.types import Severity, Subsystem

                await self._event_bus.emit(
                    Subsystem.OUTREACH,
                    Severity.ERROR,
                    f"{name}.failed",
                    f"Scheduled job {name} failed: {detail}",
                    **failure_details(exc=exc, reason=None if exc is not None else error),
                )
        else:
            rt.record_job_success(name)
            # Heartbeat — lets health MCP detect silent death
            if self._event_bus:
                from genesis.observability.types import Severity, Subsystem

                await self._event_bus.emit(
                    Subsystem.OUTREACH,
                    Severity.DEBUG,
                    "heartbeat",
                    f"{name} completed",
                )

    @staticmethod
    def _is_paused() -> bool:
        try:
            from genesis.runtime import GenesisRuntime

            return GenesisRuntime.instance().paused
        except Exception:
            return False

    async def _morning_report_job(self) -> None:
        if self._is_paused():
            logger.debug("Morning report skipped (Genesis paused)")
            return
        try:
            req = await self._morning.generate()
            result = await self._pipeline.submit(req)
            logger.info("Morning report: %s", result.status.value)

            # Confirm observation surfacing after successful delivery.
            if result.status.value == "delivered":
                try:
                    await self._morning.confirm_delivery()
                except Exception:
                    logger.warning("Failed to confirm morning report delivery", exc_info=True)

            # Auto-acknowledge digest so it doesn't appear as "urgent unread"
            if result.outreach_id and result.status.value == "delivered":
                try:
                    from genesis.db.crud.outreach import record_engagement

                    await record_engagement(
                        self._pipeline._db,
                        result.outreach_id,
                        engagement_outcome="ambivalent",
                        engagement_signal="auto_digest",
                    )
                except Exception:
                    logger.warning(
                        "Failed to auto-acknowledge morning report",
                        exc_info=True,
                    )

            await self._record_job_result("morning_report")
        except Exception as exc:
            logger.exception("Morning report job failed")
            await self._record_job_result("morning_report", error=str(exc), exc=exc)

    async def _surplus_outreach_job(self) -> None:
        if self._is_paused():
            logger.debug("Surplus outreach skipped (Genesis paused)")
            return
        try:
            insight = await self._pick_best_insight()
            if not insight:
                logger.info("No pending surplus insights for daily outreach")
                await self._record_job_result("surplus_outreach")
                return
            req = OutreachRequest(
                category=OutreachCategory.SURPLUS,
                topic=insight["content"][:100],
                context=insight["content"],
                salience_score=insight.get("confidence", 0.7),
                signal_type="surplus_insight",
                drive_alignment=insight.get("drive_alignment"),
                labeled_surplus=True,
                source_id=insight["id"],
            )
            result = await self._pipeline.submit(req)
            if result.status.value == "delivered":
                await self._db.execute(
                    "UPDATE surplus_insights SET promotion_status = 'promoted', "
                    "promoted_to = ? WHERE id = ?",
                    (result.outreach_id, insight["id"]),
                )
                await self._db.commit()
            logger.info("Surplus outreach: %s (insight=%s)", result.status.value, insight["id"])
            await self._record_job_result("surplus_outreach")
        except Exception as exc:
            logger.exception("Surplus outreach job failed")
            await self._record_job_result("surplus_outreach", error=str(exc), exc=exc)

    async def _engagement_poll_job(self) -> None:
        if self._is_paused():
            return
        try:
            count = await self._engagement.check_timeouts(
                timeout_hours=self._config.engagement_timeout_hours,
            )
            if count:
                logger.info("Engagement poll: %d items timed out", count)
            await self._record_job_result("engagement_poll")
        except Exception as exc:
            logger.exception("Engagement poll failed")
            await self._record_job_result("engagement_poll", error=str(exc), exc=exc)

    async def _health_check_job(self) -> None:
        """Check health alerts and send outreach for critical issues.

        Note: health checks still run when paused — they're observability, not dispatches.

        Only alerts in the immediate_escalation whitelist (CRITICAL severity)
        reach Telegram. Everything else stays internal (dashboard, morning
        report, awareness signals). Multiple alerts are batched into one message.
        """
        try:
            import time
            from datetime import datetime

            from genesis.outreach.health_outreach import HealthOutreachBridge

            escalation_ids = frozenset(self._config.immediate_escalation_alerts)
            bridge = HealthOutreachBridge(self._db, escalation_ids=escalation_ids)
            requests = await bridge.check_and_generate()

            if not requests:
                await self._record_job_result("health_check")
                return

            # In-memory dedup — filter out alerts sent recently.
            # This is the primary dedup layer; the DB query in
            # HealthOutreachBridge is the secondary (cross-restart) layer.
            from genesis.outreach.health_outreach import _DEDUP_HOURS

            dedup_window_s = _DEDUP_HOURS * 3600
            now_mono = time.monotonic()
            deduped = []
            for req in requests:
                aid = req.source_id or ""
                last = self._alert_last_sent.get(aid)
                if last is not None and (now_mono - last) < dedup_window_s:
                    continue
                deduped.append(req)
            if not deduped:
                logger.info(
                    "Health outreach: %d alert(s) suppressed by in-memory dedup",
                    len(requests),
                )
                await self._record_job_result("health_check")
                return
            requests = deduped

            # Batch all immediate alerts into one Telegram message
            lines = ["\u26a0\ufe0f INFRASTRUCTURE ALERT", ""]
            for req in requests:
                lines.append(f"\U0001f534 {req.context}")
            lines.append("")
            from datetime import UTC
            from zoneinfo import ZoneInfo

            from genesis.env import user_timezone

            try:
                _alert_tz = ZoneInfo(user_timezone())
            except Exception:
                _alert_tz = UTC
            lines.append(
                f"({len(requests)} critical alert(s) at "
                f"{datetime.now(_alert_tz).strftime('%H:%M %Z')})"
            )
            batched_text = "\n".join(lines)

            # Use BLOCKER category for the batched envelope
            envelope = OutreachRequest(
                category=OutreachCategory.BLOCKER,
                topic="Infrastructure Alert (batched)",
                context=batched_text,
                salience_score=1.0,
                signal_type="health_alert",
                source_id=",".join(r.source_id or "" for r in requests),
            )

            result = await self._pipeline.submit_raw(batched_text, envelope)
            logger.info(
                "Health outreach (batched %d alert(s)): %s",
                len(requests),
                result.status.value,
            )
            # Record send time in memory — regardless of whether DB
            # write succeeded. This prevents re-send on next cycle.
            for req in requests:
                if req.source_id:
                    self._alert_last_sent[req.source_id] = now_mono
            await self._record_job_result("health_check")
        except Exception as exc:
            logger.exception("Health check outreach job failed")
            await self._record_job_result("health_check", error=str(exc), exc=exc)

    async def _critical_observations_job(self) -> None:
        """Alert user via Telegram when critical observations are created.

        Polls every 5 minutes for unsurfaced critical observations, batches
        them into one message, marks them as surfaced after delivery. Runs
        even when paused (like health checks — observability, not dispatches).
        """
        try:
            # Only surface critical observations that haven't been seen yet.
            # Cache results so we can still alert during DB lock contention.
            import time
            from datetime import UTC, datetime
            from zoneinfo import ZoneInfo

            from genesis.db.crud import observations as obs_crud
            from genesis.db.crud.observations import INTERNAL_OBS_TYPES
            from genesis.env import user_timezone

            # Cache window must be shorter than dedup_window (30min) to avoid
            # re-alerting items that aged out of the in-memory dedup dict.
            _MAX_CACHE_AGE_S = 20 * 60  # 20 min (< 30 min dedup window)

            db_ok = True
            try:
                observations = await obs_crud.get_unsurfaced(
                    self._db,
                    priority_filter=("critical",),
                    exclude_types=tuple(INTERNAL_OBS_TYPES),
                    limit=10,
                )
                # Always update cache on successful query — even if empty
                # (clears stale items that have since been surfaced).
                self._cached_critical_obs = observations
                self._cached_critical_obs_at = time.monotonic()
            except Exception:
                db_ok = False
                cache_age = time.monotonic() - self._cached_critical_obs_at
                if self._cached_critical_obs and cache_age < _MAX_CACHE_AGE_S:
                    logger.warning(
                        "Critical obs DB query failed — using cache (%d items, %.0fs old)",
                        len(self._cached_critical_obs),
                        cache_age,
                    )
                    observations = self._cached_critical_obs
                else:
                    logger.warning("Critical obs DB query failed — no usable cache")
                    observations = []

            # Taken before the repair, which forgets an id once it reads the
            # mark as committed: this run's listing was read before that, so a
            # row in it that this process already delivered is still not sent.
            delivered = set(self._critical_obs_delivered)
            if db_ok:
                await self._remark_delivered_critical_obs()

            if not observations:
                await self._record_job_result("critical_observations")
                return

            # In-memory dedup — filter out observations already alerted recently
            # (protects against mark_surfaced DB failure causing repeat alerts)
            import time

            now_mono = time.monotonic()
            dedup_window = 30 * 60  # 30 minutes
            # Evict expired entries
            self._critical_obs_sent = {
                k: v for k, v in self._critical_obs_sent.items() if (now_mono - v) < dedup_window
            }
            observations = [
                obs for obs in observations
                if obs["id"] not in self._critical_obs_sent
                and obs["id"] not in delivered
            ]
            if not observations:
                await self._record_job_result("critical_observations")
                return

            # Format the alert
            try:
                alert_tz = ZoneInfo(user_timezone())
            except Exception:
                alert_tz = UTC

            header = "\U0001f6a8 CRITICAL OBSERVATION" + ("S" if len(observations) > 1 else "")
            if not db_ok:
                header += " \u26a0\ufe0f [DB unavailable — cached]"
            lines = [header, ""]
            for obs in observations:
                content = (obs.get("content") or "")[:200]
                obs_type = obs.get("type", "unknown")
                lines.append(f"\u2022 [{obs_type}] {content}")
            lines.append("")
            lines.append(
                f"({len(observations)} critical observation(s) at "
                f"{datetime.now(alert_tz).strftime('%H:%M %Z')})"
            )
            batched_text = "\n".join(lines)

            envelope = OutreachRequest(
                category=OutreachCategory.BLOCKER,
                topic="Critical Observations",
                context=batched_text,
                salience_score=1.0,
                signal_type="critical_observation",
                source_id=",".join(obs["id"] for obs in observations),
            )

            result = await self._pipeline.submit_raw(batched_text, envelope)
            logger.info(
                "Critical observations outreach (%d obs): %s",
                len(observations),
                result.status.value,
            )

            # Only mark surfaced if delivery succeeded AND DB is available
            from genesis.outreach.types import OutreachStatus

            ids = [obs["id"] for obs in observations]
            if result.status == OutreachStatus.DELIVERED:
                # Remembered until the mark is seen in the database, whether or
                # not the mark below is attempted or persists.
                self._critical_obs_delivered.update(ids)
            if result.status == OutreachStatus.DELIVERED and db_ok:
                try:
                    now = datetime.now(UTC).isoformat()
                    await obs_crud.mark_surfaced(self._db, ids, now)
                except Exception:
                    logger.warning("Failed to mark critical obs as surfaced", exc_info=True)

            # In-memory dedup — prevent re-alerting if mark_surfaced fails
            # after delivery, or if delivery was rejected by dedup layer.
            import time

            now_mono = time.monotonic()
            for obs_id in ids:
                self._critical_obs_sent[obs_id] = now_mono

            await self._record_job_result("critical_observations")
        except Exception as exc:
            logger.exception("Critical observations outreach job failed")
            await self._record_job_result("critical_observations", error=str(exc), exc=exc)

    async def _remark_delivered_critical_obs(self) -> None:
        """Mark again the pages this process delivered whose mark did not persist.

        ``mark_surfaced`` can return normally and still lose its UPDATE: the
        runtime's connection is shared, and another coroutine's ROLLBACK
        between that UPDATE and its COMMIT discards it (#4511). The row would
        then be paged again once the 30-minute window expired. The delivered
        ids are looked up by id, resolved or not, so a row dismissed before
        the repair ran is still marked: a writer's ``resume_period`` then reads
        it as paged and does not reopen it to page again. An id is forgotten
        only once its mark is committed (or its row is gone).

        Not covered: a restart before the mark lands. The delivered set is in
        memory, so the next process pages such a row once more.
        """
        if not self._critical_obs_delivered:
            return
        from datetime import UTC, datetime

        from genesis.db.crud import observations as obs_crud

        try:
            lost = await obs_crud.unsurfaced_among(self._db, sorted(self._critical_obs_delivered))
        except Exception:
            logger.warning("Could not check the surfaced mark of delivered critical obs", exc_info=True)
            return
        forgotten = self._critical_obs_delivered.difference(lost)
        self._critical_obs_delivered = set(lost)
        if forgotten:
            # The cached listing can be older than the mark just read: an id now
            # known to be marked must not page from it when a later query fails.
            self._cached_critical_obs = [
                obs for obs in self._cached_critical_obs if obs["id"] not in forgotten
            ]
        if not lost:
            return
        try:
            await obs_crud.mark_surfaced(self._db, lost, datetime.now(UTC).isoformat())
            logger.warning(
                "Critical observations: %d delivered page(s) had no surfaced mark in the "
                "database (lost, or never written while the database was unavailable); "
                "marked again",
                len(lost),
            )
        except Exception:
            logger.warning("Failed to re-mark delivered critical obs as surfaced", exc_info=True)

    async def _stopped_sessions_job(self) -> None:
        """Page the owner once about background sessions that stopped.

        Runs even when paused, like the critical-observations job: it reports,
        it never dispatches. See ``outreach.stopped_sessions``.
        """
        try:
            from genesis.outreach.stopped_sessions import run_page

            paged = await run_page(self._db, self._pipeline)
            if paged:
                logger.info("Stopped-session page sent (%d stop(s))", paged)
            await self._record_job_result("stopped_sessions")
        except Exception as exc:
            logger.exception("Stopped-session page job failed")
            await self._record_job_result("stopped_sessions", error=str(exc), exc=exc)

    async def _ambient_health_job(self) -> None:
        """Alert when the edge ambient-capture bridge goes dark or regresses.

        SSH-reads the edge health file, evaluates it, and alerts the user
        (Telegram) on a transition into a bad state OR when a new independent
        fault cause appears while already bad (see ``AmbientVerdict.causes``),
        with a recovery note when it comes back. No-op if
        ~/.genesis/ambient_remote.yaml is not configured. Runs even when paused
        (observability, not a dispatch). A single "unknown" (transient SSH
        failure) does not flip the alert state.
        """
        try:
            from genesis.observability.ambient_health import (
                AmbientRemoteConfigError,
                evaluate_ambient_health,
                load_ambient_remote_config,
                read_edge_health,
            )

            try:
                cfg = load_ambient_remote_config()
            except AmbientRemoteConfigError as cfg_err:
                # Present-but-malformed config: log loudly + record a clean run (the
                # job itself didn't fail). The dashboard's degraded ambient card
                # carries the detail; this avoids flapping a phantom job failure.
                logger.error(
                    "ambient_remote.yaml misconfigured — ambient health monitor disabled: %s",
                    cfg_err,
                )
                await self._record_job_result("ambient_health")
                return
            if cfg is None:
                return  # no ambient edge on this install — silent no-op

            verdict = evaluate_ambient_health(await read_edge_health(cfg))
            prev = self._ambient_health_status

            if verdict.status in ("down", "degraded"):
                # Alert ONCE on entering a bad state — no nagging on the same
                # persisting cause — but DO re-alert when a NEW independent
                # fault appears while already bad (cause keys are value-free,
                # so a changing RSS number never counts as "new").
                new_causes = set(verdict.causes) - self._ambient_health_causes
                if prev not in ("down", "degraded") or new_causes:
                    emoji = "\U0001f534" if verdict.status == "down" else "\U0001f7e1"
                    text = (
                        f"{emoji} Ambient capture {verdict.status.upper()}\n"
                        + "\n".join(f"• {r}" for r in verdict.reasons)
                        + f"\n\n{self._ambient_remedy_hint(verdict.causes)}"
                    )
                    envelope = OutreachRequest(
                        category=OutreachCategory.BLOCKER,
                        topic="Ambient Capture Health",
                        context=text,
                        salience_score=1.0,
                        signal_type="ambient_health",
                        source_id=f"ambient_health:{verdict.status}",
                    )
                    result = await self._pipeline.submit_raw(text, envelope)
                    logger.info(
                        "Ambient health alert (%s): %s", verdict.status, result.status.value
                    )
                self._ambient_health_status = verdict.status
                self._ambient_health_causes = set(verdict.causes)
            elif verdict.status == "ok":
                if prev in ("down", "degraded"):
                    text = "\U0001f7e2 Ambient capture recovered (healthy)."
                    envelope = OutreachRequest(
                        category=OutreachCategory.BLOCKER,
                        topic="Ambient Capture Health",
                        context=text,
                        salience_score=0.7,
                        signal_type="ambient_health",
                        source_id="ambient_health:ok",
                    )
                    await self._pipeline.submit_raw(text, envelope)
                    logger.info("Ambient health recovered")
                self._ambient_health_status = "ok"
                self._ambient_health_causes = set()
            # status == "unknown": transient — leave _ambient_health_status as-is

            await self._record_job_result("ambient_health")
        except Exception as exc:
            logger.exception("Ambient health monitor job failed")
            await self._record_job_result("ambient_health", error=str(exc), exc=exc)

    @staticmethod
    def _ambient_remedy_hint(causes: tuple[str, ...]) -> str:
        """Cause-aware remediation line for the ambient alert (worst cause wins).

        "degraded" is a multi-cause bucket (dead diar worker, RSS regression,
        auto-recovery exhausted) — a fixed "process down/hung" suffix misdiagnoses a
        live-but-leaking bridge. Precedence: bridge-dead > recovery-failing > diar >
        rss (most-specific/actionable wins).
        """
        if "bridge-dead" in causes:
            return "(ambient bridge process down/hung — check/restart ambient-bridge.service)"
        if "recovery-failing" in causes:
            return (
                "(auto-recovery exhausted — the device is dark and reboot attempts failed; "
                "check the device's power/network or the ESPHome API on the Voice PE)"
            )
        if "diar-worker" in causes:
            return "(diarization worker crashed — a bridge restart respawns it: systemctl --user restart ambient-bridge)"
        if "rss-total" in causes or "rss-diar-child" in causes:
            return (
                "(RSS past the healthy plateau — possible leak regression; a bridge "
                "restart reclaims memory, but investigate before the VM feels it)"
            )
        return "(check the bridge: journalctl --user -u ambient-bridge)"

    async def _mark_row_delivered(self, row: dict, delivered_at: str) -> None:
        """Mark a drained row delivered, keying on ``id`` or falling back to
        ``rowid`` when ``id`` is NULL.

        Legacy rows with a NULL ``id`` would otherwise never clear (``WHERE
        id = NULL`` matches nothing), so every drain cycle re-processes and
        re-logs them forever. ``rowid`` is always present, so the fallback
        always clears the exact row.
        """
        from genesis.db.crud import pending_outreach

        if row.get("id") is not None:
            await pending_outreach.mark_delivered(
                self._db,
                row["id"],
                delivered_at=delivered_at,
            )
        else:
            await pending_outreach.mark_delivered_by_rowid(
                self._db,
                row["rowid"],
                delivered_at=delivered_at,
            )

    async def _drain_pending_job(self) -> None:
        """Drain pending_outreach table — deliver queued messages from foreground sessions."""
        if self._is_paused():
            return
        try:
            from datetime import UTC, datetime, timedelta

            from genesis.db.crud import pending_outreach

            now = datetime.now(UTC).isoformat()
            rows = await pending_outreach.drain(self._db, now=now)
            if not rows:
                await self._record_job_result("drain_pending")
                return

            for row in rows:
                try:
                    # Retry-age cap: a row that never reaches a terminal status
                    # (e.g. a recipient-less email perpetually rejected) must not
                    # churn forever — that loop locked the DB. Drop it after 24h.
                    created_at = row.get("created_at")
                    if created_at:
                        try:
                            parsed = datetime.fromisoformat(created_at)
                            if parsed.tzinfo is None:
                                # A naive timestamp must not silently bypass the
                                # cap (subtracting naive from aware raises) — treat
                                # it as UTC, which is how created_at is written.
                                parsed = parsed.replace(tzinfo=UTC)
                            # Age the retry cap from when the row became DUE, not
                            # when it was created — a reminder scheduled far ahead
                            # (deliver_after) is not "stuck" until its delivery
                            # time passes, so the cap must not drop it before it
                            # is ever attempted.
                            deliver_after_ts = row.get("deliver_after")
                            if deliver_after_ts:
                                try:
                                    _da = datetime.fromisoformat(deliver_after_ts)
                                    if _da.tzinfo is None:
                                        _da = _da.replace(tzinfo=UTC)
                                    if _da > parsed:
                                        parsed = _da
                                except (ValueError, TypeError):
                                    pass
                            age = datetime.now(UTC) - parsed
                        except (ValueError, TypeError):
                            age = None
                        if age is not None and age > timedelta(hours=24):
                            await self._mark_row_delivered(row, datetime.now(UTC).isoformat())
                            logger.warning(
                                "Pending outreach %s aged out (%.1fh, never delivered) — dropping",
                                row.get("id") or f"rowid:{row.get('rowid')}",
                                age.total_seconds() / 3600,
                            )
                            continue

                    # Re-read the cancel state immediately before committing to a
                    # send. `drain` took a snapshot up to 20 rows ago, and each
                    # row ahead of this one can cost an LLM draft plus an adapter
                    # round-trip — so the snapshot is stale by seconds to minutes,
                    # and that is precisely the window in which someone cancels
                    # (they cancel because the message is about to go out). Without
                    # this, `pending_outreach.cancel` returns "cancelled" and the
                    # message ships anyway, leaving a row recorded as both
                    # cancelled and delivered. A narrow race remains between this
                    # read and the send itself; that one is inherent without row
                    # locking, and it is microseconds rather than minutes.
                    _cancel_cursor = await self._db.execute(
                        "SELECT cancelled_at FROM pending_outreach WHERE rowid = ?",
                        (row["rowid"],),
                    )
                    _cancel_row = await _cancel_cursor.fetchone()
                    if _cancel_row is not None and _cancel_row[0] is not None:
                        logger.info(
                            "Pending outreach %s cancelled after drain — not sending",
                            row.get("id") or f"rowid:{row.get('rowid')}",
                        )
                        continue

                    # Validate category — map known non-enum values, fall
                    # back to DIGEST (not ALERT) for truly unknown ones.
                    _CATEGORY_ALIASES = {
                        "follow_up": OutreachCategory.DIGEST,
                        "reminder": OutreachCategory.DIGEST,
                    }
                    raw_cat = row["category"]
                    try:
                        cat = OutreachCategory(raw_cat)
                    except ValueError:
                        cat = _CATEGORY_ALIASES.get(raw_cat, OutreachCategory.DIGEST)
                        if raw_cat not in _CATEGORY_ALIASES:
                            logger.warning(
                                "Unknown category '%s' in pending outreach %s, using DIGEST",
                                raw_cat,
                                row["id"],
                            )

                    # Map Discord sub-channel names to adapter name.
                    # Campaign sessions queue with channel="announcements" etc.,
                    # but the pipeline adapter is registered as "discord".
                    #
                    # AND CARRY THE SUB-CHANNEL. Mapping the name away without
                    # keeping it is how a queued "announcements" post silently
                    # became a dev-discussion post: _deliver then resolves the
                    # recipient from OUTREACH_RECIPIENT_DISCORD (default
                    # "dev-discussion"), and the webhook adapter falls back to
                    # the default webhook rather than failing, so nothing
                    # anywhere reports the redirect. MEASURED 2026-09-07 with a
                    # real v3.0b18 announcement, caught before it drained.
                    raw_channel = row.get("channel", "telegram")
                    message = row["message"]
                    # A relay alert and the disk notice go to the owner only,
                    # on whichever owner channel can deliver here.
                    # Normalized as the pipeline does before its email-gate
                    # exemption, so the two agree on what an owner alert is.
                    owner_alert = (
                        cat == OutreachCategory.ALERT
                        and clean_header(row.get("email_subject") or "") in OWNER_ALERT_SUBJECTS
                    )
                    if owner_alert:
                        raw_channel, message = self._relay_alert_route(raw_channel, message, row)
                    is_discord_subchannel = raw_channel in _DISCORD_CHANNELS
                    channel = "discord" if is_discord_subchannel else raw_channel

                    req = OutreachRequest(
                        category=cat,
                        topic=message[:100],
                        email_subject=row.get("email_subject"),
                        context=message,
                        salience_score=0.7,
                        signal_type="pending_queue",
                        channel=channel,
                        thread_id=row.get("thread_id"),
                        validated_recipient=row.get("validated_recipient"),
                        # The sub-channel the row asked for. _deliver resolves
                        # validated_recipient or target_chat_id or <default>, so
                        # an explicit recipient on the row still wins.
                        target_chat_id=raw_channel if is_discord_subchannel else None,
                        # Preserve the BULK/campaign flag through the queue so a
                        # QUEUED cold-marketing send classifies BULK at the
                        # autonomy gate (a legacy row lacking the column → False).
                        labeled_surplus=bool(row.get("labeled_surplus")),
                        # The queue stores already-final agent messages
                        # (outreach_send bridge path). Deliver them EXACTLY —
                        # the LLM drafter must never re-word a stored message.
                        verbatim=True,
                    )
                    if owner_alert:
                        # An owner alert's queue row is its one retry owner: no
                        # second copy in the deferred-work queue.
                        req = dataclasses.replace(req, defer_retry=False)
                    if channel == "agent":
                        from genesis.peers.outbox import PeerEnvelope

                        # Typed identity, never message-prefix dedup or urgent bypass.
                        req = PeerEnvelope.decode(row["message"]).request(defer_retry=False)
                    if row.get("urgency") == "high" and channel != "agent":
                        result = await self._pipeline.submit_urgent(req)
                    else:
                        result = await self._pipeline.submit(req)

                    # Terminal dispositions stop the retry. DELIVERED/ENGAGED =
                    # sent; HELD = handed off to the gate's approval queue (the
                    # watcher owns its lifecycle — re-submitting just re-holds);
                    # IGNORED = the pipeline deliberately dropped it (self-send /
                    # no recipient). Anything else (REJECTED via quiet_hours,
                    # FAILED) is transient and retried next cycle.
                    # As in deferred recovery, exact agent-history dedup means
                    # the retained message was already delivered; close its queue row.
                    agent_duplicate = (
                        channel == "agent"
                        and result.status == OutreachStatus.REJECTED
                        and result.governance_result
                        and any(
                            check.startswith("dedup")
                            for check in result.governance_result.checks_failed
                        )
                    )
                    if (
                        result.status
                        in (
                            OutreachStatus.DELIVERED,
                            OutreachStatus.ENGAGED,
                            OutreachStatus.HELD,
                            OutreachStatus.IGNORED,
                        )
                        or agent_duplicate
                    ):
                        delivered_at = datetime.now(UTC).isoformat()
                        await self._mark_row_delivered(row, delivered_at)
                        # Carry result.error, as the retry branch below already
                        # does. A terminal disposition is not always a success:
                        # IGNORED covers a self-send, a missing recipient, AND a
                        # channel this install cannot reach — and that last one
                        # is a misconfiguration the operator has to fix. Marking
                        # the row delivered while logging only "ignored" turns a
                        # refused announcement into a silent drop.
                        logger.info(
                            "Drained pending outreach %s: %s (terminal)%s",
                            row.get("id") or f"rowid:{row.get('rowid')}",
                            result.status.value,
                            f" — {result.error}" if result.error else "",
                        )
                    else:
                        logger.warning(
                            "Pending outreach %s not delivered (%s: %s) — will retry",
                            row["id"],
                            result.status.value,
                            result.error or "",
                        )
                except Exception:
                    logger.error(
                        "Failed to deliver pending outreach %s — will retry next cycle",
                        row["id"],
                        exc_info=True,
                    )

            await self._record_job_result("drain_pending")
        except Exception as exc:
            logger.exception("Drain pending outreach job failed")
            await self._record_job_result("drain_pending", error=str(exc), exc=exc)

    def _relay_alert_route(self, channel: str, message: str, row: dict) -> tuple[str, str]:
        """The channel an owner alert (a relay alert or the disk notice) goes out on,
        with its message re-encoded.

        An owner alert must reach the owner, and only the owner: it goes by
        Telegram or email. When the channel it was queued for is neither, or has no
        adapter or recipient here, it goes by the first configured of the two. It was queued escaped for HTML
        except on email, so a move to or from email re-encodes it.
        """
        configured = self._pipeline.channel_configured
        if channel in _RELAY_ALERT_CHANNELS and configured(channel):
            return channel, message
        target = next((c for c in _RELAY_ALERT_CHANNELS if c != channel and configured(c)), None)
        if target is None:
            logger.error(
                "Owner alert %s has no configured owner channel (queued for %s): it "
                "cannot reach the owner on this install",
                row.get("id") or f"rowid:{row.get('rowid')}",
                channel,
            )
            # Always Telegram: a Discord webhook or voice would carry the alert
            # elsewhere, and the agent channel would fail its envelope decode every
            # drain. Telegram has no adapter here, so the pipeline ends the row as
            # IGNORED; the error is logged above.
            if channel == "email":
                message = html.escape(message, quote=False)
            return "telegram", message
        if channel != "email" and target == "email":
            message = html.unescape(message)
        elif channel == "email" and target != "email":
            message = html.escape(message, quote=False)
        logger.warning(
            "Owner alert %s rerouted from %s (not an available owner channel) to %s",
            row.get("id") or f"rowid:{row.get('rowid')}",
            channel,
            target,
        )
        return target, message

    async def _pick_best_insight(self) -> dict | None:
        cursor = await self._db.execute(
            "SELECT id, content, confidence, drive_alignment FROM surplus_insights "
            "WHERE promotion_status = 'pending' "
            "AND ttl > datetime('now') "
            "ORDER BY confidence DESC LIMIT 1"
        )
        row = await cursor.fetchone()
        if not row:
            return None
        return {"id": row[0], "content": row[1], "confidence": row[2], "drive_alignment": row[3]}
