"""SurplusScheduler — orchestrates surplus compute dispatch with own APScheduler."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import os
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import aiosqlite
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from genesis.env import user_timezone
from genesis.observability.events import GenesisEventBus
from genesis.observability.failure_details import error_summary, failure_details
from genesis.observability.types import Severity, Subsystem
from genesis.surplus import dispatch as dispatch_engine
from genesis.surplus.brainstorm import BrainstormRunner
from genesis.surplus.compute_availability import ComputeAvailability
from genesis.surplus.executor import StubExecutor
from genesis.surplus.idle_detector import IdleDetector
from genesis.surplus.jobs import dream as dream_jobs
from genesis.surplus.jobs import gates as gate_jobs
from genesis.surplus.jobs import gitnexus as gitnexus_jobs
from genesis.surplus.jobs import infra as infra_jobs
from genesis.surplus.jobs import runners as runner_jobs

# Re-export: tests/test_surplus/test_gitnexus_strip.py imports the strip
# helper from its historical home here.
from genesis.surplus.jobs.gitnexus import _strip_gitnexus_block  # noqa: F401
from genesis.surplus.queue import SurplusQueue
from genesis.surplus.types import SurplusExecutor, TaskType

if TYPE_CHECKING:
    from genesis.memory.store import MemoryStore
    from genesis.recon.account_activity import AccountActivityMonitor
    from genesis.recon.gatherer import ReconGatherer
    from genesis.routing.router import Router

logger = logging.getLogger(__name__)

# How long after bootstrap the boot jobs wait before running. The deploy scripts
# judge a restart by /api/genesis/health, which needs a full health snapshot within
# 15 s on the shared connection; measured 2026-12-28, the first healthy answer came
# 11 s after bootstrap, while one boot job's statement alone held the connection for
# 31 s on a cold cache. Same pattern as the data-migration runner's boot settle.
# Env-tunable (0 runs them at once; tests use it).
_DEFAULT_BOOT_DELAY_S = 60.0

# How long stop() lets a running boot step finish before cancelling it. The unit
# has systemd's default 90 s stop budget; over 30 days to 2026-12-28 the whole
# stop took 17 s at the median and 55 s at p90 (12 stops), so 25 s keeps a p90
# stop under 90 s. A cancelled step is logged by name.
_BOOT_STOP_GRACE_S = 25.0


def _boot_delay_s() -> float:
    """Seconds the boot jobs wait after bootstrap, from GENESIS_SURPLUS_BOOT_DELAY_S.

    Unset, unparseable or non-finite falls back to the default; negative clamps to 0.
    """
    raw = os.environ.get("GENESIS_SURPLUS_BOOT_DELAY_S")
    if raw is None:
        return _DEFAULT_BOOT_DELAY_S
    try:
        val = float(raw)
        if not math.isfinite(val):
            raise ValueError("non-finite")
        return max(0.0, val)
    except ValueError:
        logger.warning(
            "Invalid GENESIS_SURPLUS_BOOT_DELAY_S=%r; using default %.0fs",
            raw,
            _DEFAULT_BOOT_DELAY_S,
        )
        return _DEFAULT_BOOT_DELAY_S


def _pump_surplus_heartbeat(where: str) -> None:
    """Refresh the surplus job-health heartbeat; LOG (never swallow) on failure.

    The 900s zombie-scheduler watchdog reads ``job_health['surplus_dispatch'].last_run``
    (via status.json). This is the ONLY producer of that timestamp. A silently-failing
    ``record_job_success`` would starve the watchdog while the loop runs fine — a
    candidate cause of the 2026-09-01 no-task-running restarts. Logging the failure
    makes that (previously invisible) mode diagnosable.
    """
    try:
        from genesis.runtime import GenesisRuntime

        GenesisRuntime.instance().record_job_success("surplus_dispatch")
    except Exception as exc:
        # No exc_info: record_job_success does a DB persist, so a sustained outage
        # would emit up to ~4 tracebacks/loop. The exception repr names the cause
        # (e.g. 'database is locked') without flooding the log during that incident.
        logger.warning(
            "surplus heartbeat write failed (%s): %r — the 900s zombie watchdog may see a false stall",
            where,
            exc,
        )


def _restart_safe_hourly(hours: int, *, minute: int = 0):
    """Restart-safe replacement for ``IntervalTrigger(hours=N)``.

    A >1h IntervalTrigger measures from the last start and RESETS on every restart
    (the CLAUDE.md trap), so a server that restarts more often than N never fires the
    job. A CronTrigger fires on the wall clock and never resets. Callers keep their own
    ``_recently_completed(..., N)`` cooldown as the true cadence gate, so this trigger
    only needs to fire frequently ENOUGH: an every-N-hours step for sub-daily N, and a
    single daily fire for N >= 24 (a cadence the cooldown already rate-limits).
    """
    from apscheduler.triggers.cron import CronTrigger

    if hours >= 24:
        return CronTrigger(hour=4, minute=minute, timezone=user_timezone())
    return CronTrigger(hour=f"*/{max(1, hours)}", minute=minute, timezone=user_timezone())


class SurplusScheduler:
    """The surplus orchestrator — drives task dispatch on its own schedule.

    Owns a separate AsyncIOScheduler from the Awareness Loop.
    Two recurring jobs: brainstorm check (12h) and dispatch loop (5m).
    """

    def __init__(
        self,
        *,
        db: aiosqlite.Connection,
        queue: SurplusQueue,
        idle_detector: IdleDetector,
        compute_availability: ComputeAvailability,
        executor: SurplusExecutor | None = None,
        brainstorm_runner: BrainstormRunner | None = None,
        dispatch_interval_minutes: int = 5,
        brainstorm_check_hours: int = 12,
        task_expiry_hours: int = 72,
        terminal_retention_days: int = 30,
        code_index_hours: int = 4,
        recon_gather_hours: int = 84,
        maintenance_hours: int = 6,
        analytical_hours: int = 24,
        follow_up_dispatch_minutes: int | None = None,
        memory_extraction_hours: int = 2,
        j9_eval_batch_hours: int = 24,
        model_eval_hours: int = 24,
        clock=None,
        event_bus: GenesisEventBus | None = None,
    ):
        self._db = db
        self._event_bus = event_bus
        self._queue = queue
        self._idle_detector = idle_detector
        self._compute = compute_availability
        self._executor = executor or StubExecutor()
        self._brainstorm_runner = brainstorm_runner or BrainstormRunner(
            db,
            queue,
            executor=self._executor,
            clock=clock,
        )
        self._dispatch_interval = dispatch_interval_minutes
        self._brainstorm_interval = brainstorm_check_hours
        self._task_expiry_hours = task_expiry_hours
        self._terminal_retention_days = terminal_retention_days
        self._code_index_hours = code_index_hours
        self._recon_gather_hours = recon_gather_hours
        self._maintenance_hours = maintenance_hours
        self._analytical_hours = analytical_hours
        self._follow_up_dispatch_minutes = follow_up_dispatch_minutes or dispatch_interval_minutes
        self._memory_extraction_hours = memory_extraction_hours
        self._j9_eval_batch_hours = j9_eval_batch_hours
        self._model_eval_hours = model_eval_hours
        self._clock = clock or (lambda: datetime.now(UTC))
        # Dedicated per-task-type executors. dispatch_once falls back to
        # self._executor for any type without a registered entry.
        self._executors: dict[TaskType, SurplusExecutor] = {}
        self._recon_gatherer: ReconGatherer | None = None
        self._account_activity_monitor: AccountActivityMonitor | None = None
        self._career_outreach_monitor = None  # Set via set_career_outreach_monitor()
        self._model_intelligence_job = None  # Set via set_model_intelligence_job()
        self._models_md_synthesis_job = None  # Set via set_models_md_synthesis_job()
        self._skill_security_scan_job = None  # Set via set_skill_security_scan_job()
        self._github_discovery_job = None  # Set via set_github_discovery_job()
        self._extraction_store: MemoryStore | None = None
        self._extraction_router: Router | None = None
        # Router for the measurement-only surplus quality judge (set via
        # set_judge_router). Independent of extraction deps so the judge is
        # available whenever a router exists; None => judge records NULL verdicts.
        self._judge_router: Router | None = None
        self._follow_up_dispatcher = None  # Set via set_follow_up_dispatcher()
        self._topic_manager = None
        self._scheduler = AsyncIOScheduler()
        self._job_event_loop: asyncio.AbstractEventLoop | None = None
        self._boot_task: asyncio.Task | None = None
        self._boot_stop = asyncio.Event()
        self._boot_step: str | None = None

    def set_topic_manager(self, manager) -> None:
        """Set TopicManager for routing surplus reflections to Telegram topics."""
        self._topic_manager = manager
        if hasattr(self._executor, "set_topic_manager"):
            self._executor.set_topic_manager(manager)

    def set_executor(self, executor) -> None:
        """Replace the current executor (e.g., swap StubExecutor for a real one)."""
        self._executor = executor
        self._brainstorm_runner._executor = executor
        # Propagate topic_manager to the new executor
        if self._topic_manager and hasattr(executor, "set_topic_manager"):
            executor.set_topic_manager(self._topic_manager)

    def set_code_audit_executor(self, executor) -> None:
        """Set a dedicated executor for CODE_AUDIT tasks."""
        self._executors[TaskType.CODE_AUDIT] = executor

    def set_code_index_executor(self, executor: SurplusExecutor) -> None:
        """Set a dedicated executor for CODE_INDEX tasks (no LLM, pure AST)."""
        self._executors[TaskType.CODE_INDEX] = executor

    def set_bookmark_enrichment_executor(self, executor: SurplusExecutor) -> None:
        """Set a dedicated executor for BOOKMARK_ENRICHMENT tasks."""
        self._executors[TaskType.BOOKMARK_ENRICHMENT] = executor

    def set_model_eval_executor(self, executor: SurplusExecutor) -> None:
        """Set a dedicated executor for MODEL_EVAL tasks."""
        self._executors[TaskType.MODEL_EVAL] = executor

    def set_j9_eval_batch_executor(self, executor: SurplusExecutor) -> None:
        """Set executor for J9_EVAL_BATCH tasks (daily memory relevance scoring)."""
        self._executors[TaskType.J9_EVAL_BATCH] = executor

    def set_fresh_session_test_executor(self, executor: SurplusExecutor) -> None:
        """Set executor for FRESH_SESSION_TEST tasks (weekly documentation quality diagnostic)."""
        self._executors[TaskType.FRESH_SESSION_TEST] = executor
        # Late-registration: if scheduler already started, add the job now
        if self._scheduler.running and not self._scheduler.get_job("schedule_fresh_session_test"):
            from apscheduler.triggers.cron import CronTrigger

            self._scheduler.add_job(
                self._schedule_fresh_session_test,
                CronTrigger(day_of_week="sat", hour=9, timezone=user_timezone()),
                id="schedule_fresh_session_test",
                max_instances=1,
                misfire_grace_time=3600,
            )

    def set_maintenance_executors(
        self,
        *,
        disk_cleanup: SurplusExecutor | None = None,
        backup_verification: SurplusExecutor | None = None,
        dead_letter_replay: SurplusExecutor | None = None,
        db_maintenance: SurplusExecutor | None = None,
    ) -> None:
        """Set dedicated executors for infrastructure maintenance tasks."""
        if disk_cleanup:
            self._executors[TaskType.DISK_CLEANUP] = disk_cleanup
        if backup_verification:
            self._executors[TaskType.BACKUP_VERIFICATION] = backup_verification
        if dead_letter_replay:
            self._executors[TaskType.DEAD_LETTER_REPLAY] = dead_letter_replay
        if db_maintenance:
            self._executors[TaskType.DB_MAINTENANCE] = db_maintenance

    def set_cc_memory_staleness_executor(self, executor: SurplusExecutor) -> None:
        """Set a dedicated executor for CC_MEMORY_STALENESS tasks."""
        self._executors[TaskType.CC_MEMORY_STALENESS] = executor

    def set_recon_gatherer(self, gatherer: ReconGatherer) -> None:
        """Set the recon gatherer for scheduled release checking."""
        self._recon_gatherer = gatherer

    def set_account_activity_monitor(self, monitor: AccountActivityMonitor) -> None:
        """Set the GitHub account-activity monitor (2h external-activity poll)."""
        self._account_activity_monitor = monitor

    def set_career_outreach_monitor(self, monitor) -> None:
        """Set the career-outreach monitor (daily draft-staging driver + nudge)."""
        self._career_outreach_monitor = monitor

    def set_model_intelligence_job(self, job) -> None:
        """Set the ModelIntelligenceJob for scheduled model landscape scanning."""
        self._model_intelligence_job = job

    def set_models_md_synthesis_job(self, job) -> None:
        """Set the ModelsMdSynthesisJob for weekly models.md updates."""
        self._models_md_synthesis_job = job

    def set_skill_security_scan_job(self, job) -> None:
        """Set the SkillSecurityScanJob for the weekly skill-security scan."""
        self._skill_security_scan_job = job

    def set_github_discovery_job(self, job) -> None:
        """Set the GitHubDiscoveryJob for weekly curated repo discovery."""
        self._github_discovery_job = job

    def set_extraction_deps(
        self,
        *,
        store: MemoryStore,
        router: Router,
    ) -> None:
        """Set dependencies for the memory extraction job."""
        self._extraction_store = store
        self._extraction_router = router

    def set_judge_router(self, router: Router) -> None:
        """Wire the router used by the measurement-only surplus quality judge
        (surplus.quality_judge).

        Kept separate from set_extraction_deps so the judge is available whenever
        a router exists, even if memory extraction was not wired. If never set
        (degraded init with no router), the judge records NULL verdicts.
        """
        self._judge_router = router

    def set_follow_up_dispatcher(self, dispatcher) -> None:
        """Set the follow-up dispatcher for accountability tracking.

        Registers the dispatch job if the scheduler is already running.
        """
        self._follow_up_dispatcher = dispatcher
        # Register the job if the scheduler is already running (late wiring)
        if self._scheduler.running and not self._scheduler.get_job("follow_up_dispatch"):
            self._scheduler.add_job(
                self.dispatch_follow_ups,
                IntervalTrigger(minutes=self._follow_up_dispatch_minutes),
                id="follow_up_dispatch",
                max_instances=1,
                misfire_grace_time=60,
            )

    async def start(self) -> None:
        """Start the surplus scheduler with brainstorm check and dispatch jobs."""
        # Brainstorm check: twice daily (1am + 1pm local).
        # CronTrigger instead of IntervalTrigger — IntervalTrigger resets on
        # restart.  Config param brainstorm_check_hours is unused since this
        # conversion; the fixed schedule replaces the interval cadence.
        from apscheduler.triggers.cron import CronTrigger

        self._scheduler.add_job(
            self.brainstorm_check,
            CronTrigger(hour="1,13", minute=0, timezone=user_timezone()),
            id="surplus_brainstorm_check",
            max_instances=1,
            misfire_grace_time=3600,
        )
        self._scheduler.add_job(
            self._dispatch_loop,
            IntervalTrigger(minutes=self._dispatch_interval),
            id="surplus_dispatch",
            max_instances=1,
            misfire_grace_time=60,
        )
        # CronTrigger not IntervalTrigger — a >1h IntervalTrigger resets on every
        # restart (CLAUDE.md trap), so code indexing starves if the server restarts
        # more often than code_index_hours. _code_index_hours stays the
        # _recently_completed cooldown; the boot run is covered by run_boot_jobs()
        # (kicked by the runtime after bootstrap, kick_boot_jobs).
        self._scheduler.add_job(
            self.schedule_code_index,
            _restart_safe_hourly(self._code_index_hours, minute=10),
            id="schedule_code_index",
            max_instances=1,
            misfire_grace_time=300,
        )
        # Recon gather: Tue & Fri 1:45am local (~3.5 day cadence).
        # CronTrigger instead of IntervalTrigger — IntervalTrigger(hours=84)
        # never fires if server restarts within 84h.  Config param
        # recon_gather_hours is unused since this conversion.
        self._scheduler.add_job(
            self.run_recon_gather,
            CronTrigger(day_of_week="tue,fri", hour=1, minute=45, timezone=user_timezone()),
            id="recon_gather",
            max_instances=1,
            misfire_grace_time=3600,
        )
        # GitHub account-activity monitor: every 2h local. Deterministic (no
        # LLM) external-activity watch. CronTrigger, never IntervalTrigger
        # (which resets on restart).
        self._scheduler.add_job(
            self.run_account_activity_monitor,
            CronTrigger(hour="*/2", timezone=user_timezone()),
            id="account_activity_monitor",
            max_instances=1,
            misfire_grace_time=3600,
        )
        # Career-outreach monitor: daily at 08:00 local. ACTUATOR — drives the
        # external career-agent engine to stage first-touch outreach drafts, then
        # nudges the owner. ONE job (max_instances=1 is per-job; a second job would
        # race on the single remote engine). Ships OFF (career_outreach_config).
        # CronTrigger, never IntervalTrigger (which resets on restart).
        self._scheduler.add_job(
            self.run_career_outreach_monitor,
            CronTrigger(hour=8, timezone=user_timezone()),
            id="career_outreach_monitor",
            max_instances=1,
            misfire_grace_time=3600,
        )
        # Weekly DB integrity check: Sunday 3am local. A DETERMINISTIC full
        # PRAGMA integrity_check that ALARMS on corruption. The
        # DbMaintenanceExecutor already reports a fast quick_check, but on the
        # probabilistic surplus cadence and advisory-only — corruption
        # detection must not depend on idle scheduling.
        self._scheduler.add_job(
            self.run_db_integrity_check,
            CronTrigger(day_of_week="sun", hour=3, timezone=user_timezone()),
            id="db_integrity_check",
            max_instances=1,
            misfire_grace_time=3600,
        )
        # Model intelligence: weekly Sunday 8am local (after dream cycle clears)
        if self._model_intelligence_job is not None:
            self._scheduler.add_job(
                self.run_model_intelligence,
                CronTrigger(day_of_week="sun", hour=8, timezone=user_timezone()),
                id="model_intelligence",
                max_instances=1,
                misfire_grace_time=3600,
            )
        # Models.md synthesis: weekly Sunday 10am — updates model catalog from recon.
        # Runs 2h after model_intelligence to consume its findings (soft dep).
        if self._models_md_synthesis_job is not None:
            self._scheduler.add_job(
                self.run_models_md_synthesis,
                CronTrigger(day_of_week="sun", hour=10, timezone=user_timezone()),
                id="models_md_synthesis",
                max_instances=1,
                misfire_grace_time=3600,
            )
        # Skill-security scan: weekly Monday 2am — audits installed skills via SkillSpector.
        if self._skill_security_scan_job is not None:
            self._scheduler.add_job(
                self.run_skill_security_scan,
                CronTrigger(day_of_week="mon", hour=2, timezone=user_timezone()),
                id="skill_security_scan",
                max_instances=1,
                misfire_grace_time=3600,
            )
        # GitHub Discovery: weekly Wednesday 6am — finds new repos in the user's
        # domains and files the top few to the recon triage queue for review.
        if self._github_discovery_job is not None:
            self._scheduler.add_job(
                self.run_github_discovery,
                CronTrigger(day_of_week="wed", hour=6, timezone=user_timezone()),
                id="github_discovery",
                max_instances=1,
                misfire_grace_time=3600,
            )
        # Dream cycle: weekly Sunday 4am — clustering + worklist persist
        from apscheduler.triggers.cron import CronTrigger

        self._scheduler.add_job(
            self.run_dream_cycle,
            CronTrigger(day_of_week="sun", hour=4, timezone=user_timezone()),
            id="dream_cycle",
            max_instances=1,
            misfire_grace_time=3600,
        )
        # Dream synthesis drain: daily 8am — merges a bounded, value-ranked
        # slice of the weekly worklist (SHADOW until the user-gated live flip),
        # spreading synthesis load across the week instead of a Sunday spike.
        # 8am leaves ~4h after the weekly scan starts; if the weekly is still
        # running, the drain skips via the heavy_workload guard.
        self._scheduler.add_job(
            self.run_dream_synthesis_drain,
            CronTrigger(hour=8, timezone=user_timezone()),
            id="dream_synthesis_drain",
            max_instances=1,
            misfire_grace_time=3600,
        )
        # GitNexus reindex: Mon & Thu 5am local (~72h apart).
        # Uses CronTrigger (not IntervalTrigger) — IntervalTrigger resets
        # on restart and would never fire if server restarts more often.
        self._scheduler.add_job(
            self.run_gitnexus_reindex,
            CronTrigger(day_of_week="mon,thu", hour=5, timezone=user_timezone()),
            id="gitnexus_reindex",
            max_instances=1,
            misfire_grace_time=3600,
        )
        # Infrastructure body-schema refresh: daily 6:20am local. CronTrigger
        # (daily > 1h — IntervalTrigger would reset on restart). Cheap when
        # nothing changed: unchanged section hashes skip all LLM annotation.
        self._scheduler.add_job(
            self.run_infra_profile_refresh,
            CronTrigger(hour=6, minute=20, timezone=user_timezone()),
            id="infra_profile_refresh",
            max_instances=1,
            misfire_grace_time=3600,
        )
        # GitNexus CLAUDE.md strip: hourly. Decoupled from the reindex job above —
        # out-of-band reindexes (GitNexus's own staleness `analyze`) also re-inject
        # the block but never run that job's post-strip, so without this the block
        # would persist in CLAUDE.md until the next Mon/Thu reindex.
        self._scheduler.add_job(
            self.run_gitnexus_strip,
            CronTrigger(minute=0, timezone=user_timezone()),
            id="gitnexus_strip",
            max_instances=1,
            misfire_grace_time=300,
        )
        # Wing audit: twice-weekly memory taxonomy review (Tue & Fri 2am local).
        # Moved off Sunday to avoid dream cycle congestion.
        self._scheduler.add_job(
            self.schedule_wing_audit,
            CronTrigger(day_of_week="tue,fri", hour=2, timezone=user_timezone()),
            id="wing_audit",
            max_instances=1,
            misfire_grace_time=3600,
        )
        # CC memory staleness scan: weekly Wednesday 3am local.
        # Moved off Sunday to spread weekly jobs across the week.
        self._scheduler.add_job(
            self.schedule_cc_memory_staleness,
            CronTrigger(day_of_week="wed", hour=3, timezone=user_timezone()),
            id="cc_memory_staleness",
            max_instances=1,
            misfire_grace_time=3600,
        )
        # CronTrigger not IntervalTrigger — a >1h IntervalTrigger resets on every
        # restart (CLAUDE.md trap), starving maintenance (surplus TTL, pending_embeddings,
        # heartbeats, weak links, transcript archival) under frequent restarts.
        # _maintenance_hours stays the _recently_completed cooldown (the real cadence
        # gate); the boot run is covered by run_boot_jobs() (kicked by the runtime
        # after bootstrap, kick_boot_jobs).
        self._scheduler.add_job(
            self.schedule_maintenance,
            _restart_safe_hourly(self._maintenance_hours, minute=20),
            id="schedule_maintenance",
            max_instances=1,
            misfire_grace_time=300,
        )
        # Analytical tasks: daily 7am local — LLM-based gap clustering,
        # prompt effectiveness, anticipatory research.
        # CronTrigger instead of IntervalTrigger — IntervalTrigger resets on
        # restart.  Config param analytical_hours is unused since this
        # conversion.
        if self._analytical_hours > 0:
            self._scheduler.add_job(
                self.schedule_analytical,
                CronTrigger(hour=7, minute=0, timezone=user_timezone()),
                id="schedule_analytical",
                max_instances=1,
                misfire_grace_time=3600,
            )
        if self._j9_eval_batch_hours > 0:
            # CronTrigger instead of IntervalTrigger: IntervalTrigger resets
            # on server restart, so a 24h job never fires if the server
            # restarts more frequently.  Fixed hour ensures the batch runs
            # daily regardless of restart cadence.
            from apscheduler.triggers.cron import CronTrigger

            self._scheduler.add_job(
                self.schedule_j9_eval_batch,
                CronTrigger(hour=3, timezone=user_timezone()),  # 3 AM local daily
                id="schedule_j9_eval_batch",
                max_instances=1,
                misfire_grace_time=3600,
            )
        # Fresh session test: weekly Saturday 9 AM local.
        # Moved off Sunday to avoid dream cycle congestion.
        if self._executors.get(TaskType.FRESH_SESSION_TEST) is not None:
            self._scheduler.add_job(
                self._schedule_fresh_session_test,
                CronTrigger(day_of_week="sat", hour=9, timezone=user_timezone()),
                id="schedule_fresh_session_test",
                max_instances=1,
                misfire_grace_time=3600,
            )
        # Model eval: daily 7:30am local — model quality benchmarks.
        # CronTrigger instead of IntervalTrigger — IntervalTrigger resets on
        # restart.  Config param model_eval_hours is unused since this
        # conversion.
        if self._model_eval_hours > 0:
            self._scheduler.add_job(
                self.schedule_model_eval,
                CronTrigger(hour=7, minute=30, timezone=user_timezone()),
                id="schedule_model_eval",
                max_instances=1,
                misfire_grace_time=3600,
            )
        if self._follow_up_dispatcher is not None:
            self._scheduler.add_job(
                self.dispatch_follow_ups,
                IntervalTrigger(minutes=self._follow_up_dispatch_minutes),
                id="follow_up_dispatch",
                max_instances=1,
                misfire_grace_time=60,
            )
        # Register error listener so failed/missed jobs are observable.
        # The handler is sync (runs in the scheduler thread); async work
        # is bridged via call_soon_threadsafe, matching AwarenessLoop's
        # pattern (see genesis.awareness.loop._on_scheduler_job_event).
        try:
            from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_MISSED

            self._job_event_loop = asyncio.get_running_loop()
            self._scheduler.add_listener(
                self._on_scheduler_job_event,
                EVENT_JOB_ERROR | EVENT_JOB_MISSED,
            )
        except Exception:
            logger.warning("Failed to register scheduler error listener", exc_info=True)

        self._scheduler.start()

        # Emit initial heartbeats so the watchdog doesn't see stale
        # timestamps from the previous process and trigger a restart.
        try:
            from genesis.runtime import GenesisRuntime

            rt = GenesisRuntime.instance()
            rt.record_job_success("surplus_dispatch")
            logger.info("Surplus scheduler: initial heartbeat emitted")
        except Exception:
            logger.warning("Could not emit initial heartbeat", exc_info=True)

        # Reclaim tasks orphaned by the previous process. Dispatch is
        # single-worker, so any 'running' row at boot is dead — reset it now
        # (no age gate) instead of waiting for the 2h-gated per-cycle sweep,
        # and don't count the restart toward the task's retry budget.
        try:
            requeued, _ = await self._queue.recover_stuck(
                older_than_hours=0,
                bump_attempt=False,
            )
            if requeued:
                logger.info("Boot sweep: reclaimed %d orphaned running task(s)", requeued)
        except Exception:
            logger.warning("Boot orphan sweep failed", exc_info=True)

        # The jobs that also run once per boot are NOT awaited here: bootstrap
        # waited for them (51-119 s measured on 2026-12-28). The runtime starts
        # them through kick_boot_jobs() once every init step has run.
        logger.info(
            "Surplus scheduler started (dispatch=%dm, brainstorm=%dh)",
            self._dispatch_interval,
            self._brainstorm_interval,
        )

    def kick_boot_jobs(self) -> asyncio.Task | None:
        """Start the once-per-boot jobs in the background, once.

        Called by the runtime after bootstrap. Returns the task (the same one on a
        second call), or None when the scheduler is not running: start() failed or
        never ran, and then the boot jobs did not run before either.
        """
        if self._boot_task is not None:
            return self._boot_task
        if not self._scheduler.running:
            logger.warning("Surplus boot jobs not started: the scheduler is not running")
            return None
        from genesis.util.tasks import tracked_task

        delay_s = _boot_delay_s()
        logger.info("Surplus boot jobs start in %.0fs", delay_s)
        self._boot_task = tracked_task(
            self.run_boot_jobs(delay_s=delay_s),
            name="surplus_boot_jobs",
        )
        return self._boot_task

    async def run_boot_jobs(self, *, delay_s: float) -> None:
        """Run the jobs that also run once per boot, in order, after *delay_s*.

        Without this they would only fire at their next scheduled time. Each step
        is guarded, so one failing step never stops the ones after it. A stop()
        while a step runs lets that step finish and starts no later one.
        """
        if delay_s > 0:
            # A stop() during the delay ends it at once, and no step runs.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._boot_stop.wait(), delay_s)
        started = time.monotonic()

        async def _dream_cycle_check() -> None:
            # Incomplete dream-cycle runs left by the previous process.
            from genesis.memory.dream_cycle import check_incomplete_runs
            from genesis.runtime import GenesisRuntime

            rt = GenesisRuntime.instance()
            if rt.db is not None:
                await check_incomplete_runs(rt.db)

        steps = [
            ("dream cycle integrity check", _dream_cycle_check),
            ("brainstorm check", self.brainstorm_check),
            ("code index", self.schedule_code_index),
            ("recon gather", self.run_recon_gather),
            ("maintenance", self.schedule_maintenance),
        ]
        if self._j9_eval_batch_hours > 0:
            steps.append(("j9 eval batch", self.schedule_j9_eval_batch))
        if self._model_eval_hours > 0:
            steps.append(("model eval", self.schedule_model_eval))
        if self._analytical_hours > 0:
            steps.append(("analytical", self.schedule_analytical))
        # Clean any GitNexus block an out-of-band reindex left in CLAUDE.md.
        steps.append(("gitnexus strip", self.run_gitnexus_strip))

        for label, step in steps:
            if self._boot_stop.is_set():
                logger.info("Surplus boot jobs stopped before %s", label)
                break
            self._boot_step = label
            try:
                await step()
            except Exception:
                logger.warning("Surplus boot job %s failed", label, exc_info=True)
        self._boot_step = None
        logger.info("Surplus boot jobs done in %.1fs", time.monotonic() - started)

    async def stop(self) -> None:
        """Stop the scheduler.

        A boot run still in its settle delay ends without running a step. One
        already running finishes its current step, within _BOOT_STOP_GRACE_S, and
        starts no other: cancelling a step midway could cut a memory write between
        its vector and its metadata row. That makes such a cut less likely, not
        impossible: a step past the grace is cancelled (#6235 makes the store itself
        safe against it). The scheduler is paused meanwhile so no
        cron job starts. APScheduler's own shutdown cancels a running cron job;
        it does not wait for it.
        """
        task = self._boot_task
        if task is not None and not task.done():
            self._boot_stop.set()
            if self._scheduler.running:
                self._scheduler.pause()
            # asyncio.wait never forwards a cancel of stop() itself into the task.
            done, _ = await asyncio.wait({task}, timeout=_BOOT_STOP_GRACE_S)
            if not done:
                logger.warning(
                    "Surplus boot job %s still running %.0fs into stop; cancelling it",
                    self._boot_step,
                    _BOOT_STOP_GRACE_S,
                )
                task.cancel()
                await asyncio.wait({task})
        self._scheduler.shutdown(wait=True)
        logger.info("Surplus scheduler stopped")

    # ── APScheduler error/missed listener ───────────────────────────────

    def _on_scheduler_job_event(self, event) -> None:
        """APScheduler listener — runs in the scheduler thread (sync).

        Hands the event off to the asyncio loop so async work (DB writes,
        event bus) can run safely.  Pattern copied from AwarenessLoop.
        """
        job_id = getattr(event, "job_id", "unknown")
        loop = self._job_event_loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(
                lambda jid=job_id, ev=event: asyncio.ensure_future(
                    self._emit_job_error_event(jid, ev)
                ),
            )
        except Exception:
            logger.warning(
                "Failed to hand off scheduler event for %s",
                job_id,
                exc_info=True,
            )

    async def _emit_job_error_event(self, job_id: str, event) -> None:
        """Emit observability event for a failed or missed scheduled job."""
        exception = getattr(event, "exception", None)
        is_error = exception is not None
        # error_summary prefixes the exception TYPE — APScheduler exceptions here
        # routinely render as an empty str(), which is exactly when the type
        # carries all the signal (live: last_error was recorded as "" for
        # months). Build the message from the SAME summary that goes to
        # job_health so the message-only surfaces — health_errors output and the
        # grouped-error UI, which key on the event MESSAGE not its details —
        # are diagnosable too, not just the job_health row.
        detail = error_summary(exception, "missed") or "missed"
        msg = (
            f"Scheduled job '{job_id}' failed: {detail}"
            if is_error
            else f"Scheduled job '{job_id}' missed (past misfire grace time)"
        )
        if is_error:
            logger.error(msg)
        else:
            logger.warning(msg)

        # Record failure in job health tracking.
        try:
            from genesis.runtime import GenesisRuntime

            rt = GenesisRuntime.instance()
            rt.record_job_failure(
                job_id,
                detail,
                error_type=type(exception).__name__ if exception is not None else None,
            )
        except Exception:
            logger.warning("Failed to record job failure for %s", job_id, exc_info=True)

        # Emit to event bus for dashboard / alerting
        try:
            from genesis.runtime import GenesisRuntime

            rt = GenesisRuntime.instance()
            if rt.event_bus:
                await rt.event_bus.emit(
                    Subsystem.SURPLUS,
                    Severity.ERROR if is_error else Severity.WARNING,
                    "scheduler.job_failed" if is_error else "scheduler.job_missed",
                    msg,
                    job_id=job_id,
                    **failure_details(exc=exception),
                )
        except Exception:
            logger.warning("Failed to emit scheduler error event", exc_info=True)

    # ── Job delegates ────────────────────────────────────────────────────
    # Bodies live in genesis.surplus.jobs.*; each method here keeps the
    # original name so APScheduler job callables, runtime wiring
    # (_core.py JobRetryRegistry, init/surplus.py memory-extraction coro),
    # and tests keep working unchanged. Full docstrings live on the job
    # functions.

    async def brainstorm_check(self) -> None:
        """Ensure today's brainstorm sessions are queued."""
        await gate_jobs.brainstorm_check(self)

    async def _recently_completed(
        self,
        task_type,
        cooldown_hours: int | float,
    ) -> bool:
        """Return ``True`` if *task_type* completed within *cooldown_hours*."""
        return await gate_jobs.recently_completed(self, task_type, cooldown_hours)

    async def schedule_code_index(self) -> None:
        """Enqueue a code index task if none pending/running."""
        await gate_jobs.schedule_code_index(self)

    async def schedule_j9_eval_batch(self) -> None:
        """Enqueue a J9 eval batch task if none pending/running."""
        await gate_jobs.schedule_j9_eval_batch(self)

    async def _schedule_fresh_session_test(self) -> None:
        """Enqueue a FRESH_SESSION_TEST task if none pending/running."""
        await gate_jobs.schedule_fresh_session_test(self)

    async def schedule_model_eval(self) -> None:
        """Enqueue a MODEL_EVAL task if none pending/running."""
        await gate_jobs.schedule_model_eval(self)

    async def schedule_maintenance(self) -> None:
        """Enqueue mechanical infrastructure maintenance tasks if none active."""
        await gate_jobs.schedule_maintenance(self)

    async def schedule_analytical(self) -> None:
        """Enqueue LLM-based analytical tasks if none active."""
        await gate_jobs.schedule_analytical(self)

    async def schedule_wing_audit(self) -> None:
        """Enqueue a wing audit task if none pending/running."""
        await gate_jobs.schedule_wing_audit(self)

    async def run_db_integrity_check(self) -> None:
        """Weekly full PRAGMA integrity_check with an alarm on corruption."""
        await runner_jobs.run_db_integrity_check(self)

    async def _alarm_db_integrity(self, detail: str) -> None:
        """Persist + broadcast a DB-corruption alarm (observation + ERROR event)."""
        await runner_jobs.alarm_db_integrity(self, detail)

    async def schedule_cc_memory_staleness(self) -> None:
        """Enqueue a CC memory staleness scan if none pending/running."""
        await gate_jobs.schedule_cc_memory_staleness(self)

    async def schedule_pipeline(self, pipeline_name: str) -> str | None:
        """Enqueue step 1 of a named pipeline if not already running."""
        return await gate_jobs.schedule_pipeline(self, pipeline_name)

    async def dispatch_follow_ups(self) -> None:
        """Run the follow-up dispatcher cycle (always-on, not idle-gated)."""
        await runner_jobs.dispatch_follow_ups(self)

    async def run_recon_gather(self) -> None:
        """Check watchlist projects for new GitHub releases and star counts."""
        await runner_jobs.run_recon_gather(self)

    async def run_account_activity_monitor(self) -> None:
        """Poll owner repos for external GitHub activity (every 2h)."""
        await runner_jobs.run_account_activity_monitor(self)

    async def run_career_outreach_monitor(self) -> None:
        """Drive the career-agent engine to stage outreach drafts (daily)."""
        await runner_jobs.run_career_outreach_monitor(self)

    async def run_model_intelligence(self) -> None:
        """Run model intelligence scan (weekly)."""
        await runner_jobs.run_model_intelligence(self)

    async def run_skill_security_scan(self) -> None:
        """Run the weekly skill-security scan (SkillSpector → recon findings)."""
        await runner_jobs.run_skill_security_scan(self)

    async def run_github_discovery(self) -> None:
        """Run weekly curated GitHub Discovery (new repos → recon triage queue)."""
        await runner_jobs.run_github_discovery(self)

    async def run_models_md_synthesis(self) -> None:
        """Run weekly models.md synthesis (Sunday 8am UTC)."""
        await runner_jobs.run_models_md_synthesis(self)

    async def run_dream_cycle(self) -> None:
        """Run the WEEKLY dream-cycle clustering pass (Sunday 4am)."""
        await dream_jobs.run_dream_cycle()

    async def run_dream_synthesis_drain(self) -> None:
        """Drain a bounded slice of the dream-cycle synthesis worklist (daily 8am)."""
        await dream_jobs.run_dream_synthesis_drain()

    async def run_gitnexus_reindex(self) -> None:
        """Reindex the GitNexus code graph (Mon & Thu 5am UTC)."""
        await gitnexus_jobs.run_gitnexus_reindex()

    async def run_gitnexus_strip(self) -> None:
        """Strip GitNexus's auto-injected block from CLAUDE.md (hourly + on startup)."""
        await gitnexus_jobs.run_gitnexus_strip()

    async def run_infra_profile_refresh(self) -> None:
        """Refresh the infrastructure body schema (daily 6:20am local)."""
        await infra_jobs.run_infra_profile_refresh()

    async def run_memory_extraction(self) -> None:
        """Run periodic memory extraction from session transcripts."""
        await runner_jobs.run_memory_extraction(self)

    async def dispatch_once(self) -> bool:
        """Single dispatch cycle. Returns True if a task was processed.

        Facade over the dispatch engine (genesis.surplus.dispatch) — the
        pipeline reads scheduler state via live attribute lookups, so the
        staged-init executor swap (set_executor after start) keeps working.
        """
        return await dispatch_engine.dispatch_once(self)

    async def _maybe_observe_failure(self, task, reason: str) -> None:
        """Create an observation if a task type has 3+ consecutive failures."""
        await dispatch_engine.maybe_observe_failure(self, task, reason)

    async def _dispatch_loop(self) -> None:
        """Scheduled dispatch callback."""
        try:
            from genesis.runtime import GenesisRuntime

            if GenesisRuntime.instance().paused:
                logger.debug("Surplus dispatch skipped (Genesis paused)")
                return
        except Exception:
            pass
        try:
            # Refresh job_health at loop entry (and before each dispatch, below) so the
            # 900s zombie-scheduler watchdog sees liveness across a SEQUENCE of moderate
            # dispatches. The single-long-dispatch gap (a dispatch_once that itself blocks
            # 15-30 min — INCLUDING a setup-phase stall with NO task running, the
            # 2026-09-01 incident) is now covered by the heavy_workload flag set at
            # dispatch_once ENTRY (see dispatch.py). This heartbeat write is the OTHER
            # liveness signal; its failures are LOGGED (not swallowed) because a silent
            # failure here would starve the watchdog while the loop runs fine.
            _pump_surplus_heartbeat("loop-entry")

            for _ in range(3):
                # Refresh before each dispatch so a SEQUENCE of slow/failing tasks
                # doesn't trip the 900s watchdog (the single-long-dispatch gap is covered
                # by dispatch_once's entry-set heavy_workload flag).
                _pump_surplus_heartbeat("pre-dispatch")
                if not await self.dispatch_once():
                    break

            if self._event_bus:
                await self._event_bus.emit(
                    Subsystem.SURPLUS,
                    Severity.DEBUG,
                    "heartbeat",
                    "surplus_scheduler dispatch completed",
                )
        except Exception as exc:
            logger.exception("Surplus dispatch loop failed")
            if self._event_bus:
                await self._event_bus.emit(
                    Subsystem.SURPLUS,
                    Severity.ERROR,
                    "dispatch.failed",
                    "Surplus dispatch loop failed with exception",
                    **failure_details(exc=exc),
                )
            try:
                from genesis.runtime import GenesisRuntime

                GenesisRuntime.instance().record_job_failure(
                    "surplus_dispatch", exc=exc, emit_event=False
                )
            except Exception:
                pass
