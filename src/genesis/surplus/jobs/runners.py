"""Direct-run jobs — scheduled work delegating to wired components.

Bodies extracted from ``SurplusScheduler``; the scheduler keeps every
original method name as a thin delegate. Job-health recording goes through
the swallow-safe ``_guard`` helpers; each job's pause check, not-wired
guard, and event emissions stay in its body (they vary per job — see
``_guard.py``). Function-scope imports are intentional — they are both the
tests' patch-target seam and the import-cycle breaker; do not hoist them to
module top.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from genesis.observability.failure_details import failure_details
from genesis.observability.types import Severity, Subsystem
from genesis.surplus.jobs._guard import record_failure, record_success

if TYPE_CHECKING:
    from genesis.surplus.jobs.context import SchedulerContext

logger = logging.getLogger(__name__)


async def dispatch_follow_ups(sched: SchedulerContext) -> None:
    """Run the follow-up dispatcher cycle (always-on, not idle-gated)."""
    if sched._follow_up_dispatcher is None:
        return
    try:
        from genesis.runtime import GenesisRuntime
        if GenesisRuntime.instance().paused:
            logger.debug("Follow-up dispatch skipped (Genesis paused)")
            return
    except Exception:
        pass
    try:
        summary = await sched._follow_up_dispatcher.run_cycle()
        record_success("follow_up_dispatch")
        if summary.get("failures_detected", 0) > 0:
            logger.warning(
                "Follow-up dispatch detected %d failure(s)",
                summary["failures_detected"],
            )
    except Exception as exc:
        logger.exception("Follow-up dispatch failed")
        record_failure("follow_up_dispatch", str(exc))


async def run_recon_gather(sched: SchedulerContext) -> None:
    """Check watchlist projects for new GitHub releases and star counts."""
    if sched._recon_gatherer is None:
        record_failure("recon_gather", "gatherer not wired")
        return
    try:
        result = await sched._recon_gatherer.gather_releases()
        if result.new_findings > 0:
            logger.info(
                "Recon gather found %d new release(s): %s",
                result.new_findings, "; ".join(result.details),
            )
        try:
            star_result = await sched._recon_gatherer.gather_stars()
            if star_result.new_findings > 0:
                logger.info(
                    "Star gather found %d change(s): %s",
                    star_result.new_findings, "; ".join(star_result.details),
                )
        except Exception:
            logger.exception("Star gather failed (releases unaffected)")
        if sched._event_bus:
            await sched._event_bus.emit(
                Subsystem.RECON, Severity.DEBUG,
                "heartbeat", "recon_gather completed",
            )
        record_success("recon_gather")
    except Exception as exc:
        logger.exception("Recon gather failed")
        if sched._event_bus:
            await sched._event_bus.emit(
                Subsystem.RECON, Severity.ERROR,
                "recon_gather.failed",
                "Recon gather failed with exception",
                **failure_details(exc=exc),
            )
        record_failure("recon_gather", str(exc))


async def run_account_activity_monitor(sched: SchedulerContext) -> None:
    """Poll owner repos for EXTERNAL GitHub activity; ping first-time contributors."""
    if sched._account_activity_monitor is None:
        record_failure("account_activity_monitor", "monitor not wired")
        return
    try:
        result = await sched._account_activity_monitor.gather()
        if result.new_events or result.pinged or result.errors:
            logger.info(
                "GitHub steward: mode=%s repos=%d new=%d pinged=%d errors=%d",
                result.mode, result.checked_repos, result.new_events,
                result.pinged, result.errors,
            )
        if sched._event_bus:
            await sched._event_bus.emit(
                Subsystem.RECON, Severity.DEBUG,
                "heartbeat", "account_activity_monitor completed",
            )
        record_success("account_activity_monitor")
    except Exception as exc:
        logger.exception("Account activity monitor failed")
        if sched._event_bus:
            await sched._event_bus.emit(
                Subsystem.RECON, Severity.ERROR,
                "account_activity_monitor.failed",
                "Account activity monitor failed with exception",
                **failure_details(exc=exc),
            )
        record_failure("account_activity_monitor", str(exc))


async def run_career_outreach_monitor(sched: SchedulerContext) -> None:
    """Drive the external career-agent engine to stage outreach drafts; nudge owner."""
    if sched._career_outreach_monitor is None:
        record_failure("career_outreach_monitor", "monitor not wired")
        return
    try:
        from genesis.runtime import GenesisRuntime

        if GenesisRuntime.instance().paused:
            logger.debug("Career outreach monitor skipped (Genesis paused)")
            return
    except Exception:
        pass
    try:
        result = await sched._career_outreach_monitor.gather()
        if result.mode == "off" and result.bite_mode == "off":
            # BOTH levers disabled-by-config: record NOTHING (neither success nor
            # failure) so the actuator stays invisible in job-health on installs that
            # never enabled it (surplus convention — cf. _guard.SKIP). If EITHER
            # sub-capability ran, its health is recorded below. An unreachable bridge is
            # NOT this case — it surfaces errors=1 and is recorded as a failure below.
            return
        if (
            result.auto_runs
            or result.nudged
            or result.verify_failed
            or result.bites
            or result.errors
        ):
            logger.info(
                "Career outreach: mode=%s bite_mode=%s auto_runs=%d working=%d nudged=%d "
                "verify_failed=%d bites=%d errors=%d",
                result.mode, result.bite_mode, result.auto_runs, result.drafts_working,
                result.nudged, result.verify_failed, result.bites, result.errors,
            )
        # No-progress visibility: the engine drafted but its own accuracy gate refused
        # every attempt (verify_failed) and nothing staged/nudged. verify_failed is
        # correctly NOT a job-health failure (the gate working), so a SINGLE such tick
        # is normal; but a PERSISTENT run of them = a possibly-broken verifier that
        # record_success would otherwise hide. Surface it loudly per-tick (WARNING).
        # Gate on `not errors`: on a MIXED tick (a hard dispatch/read/nudge error also
        # occurred) the failure is recorded below — a "verifier refused every attempt"
        # warning would be a second, misleading diagnosis. Cross-tick threshold
        # alerting (durable counters) is a tracked follow-up.
        # NOTE: `result.bites` is deliberately EXCLUDED from this suppression. The
        # bite-relay is an INDEPENDENT sub-capability (a pipeline read), unrelated to the
        # auto-run's verifier; a successful bite must not mask a persistently-broken
        # auto-run verifier. This warning is about auto-run progress only (auto_runs /
        # nudged). Bites still appear in the info-log above.
        if (
            result.verify_failed
            and not result.errors
            and not (result.auto_runs or result.nudged)
        ):
            logger.warning(
                "Career outreach: NO-PROGRESS tick — %d verify_failed, 0 staged/nudged "
                "(engine drafted but its own gate refused all). Persistent recurrence "
                "signals a possibly-broken verifier job-health cannot see.",
                result.verify_failed,
            )
            if sched._event_bus:
                await sched._event_bus.emit(
                    Subsystem.RECON, Severity.WARNING,
                    "career_outreach.no_progress",
                    f"{result.verify_failed} verify_failed, 0 staged this tick",
                )
        if sched._event_bus:
            await sched._event_bus.emit(
                Subsystem.RECON, Severity.DEBUG,
                "heartbeat", "career_outreach_monitor completed",
            )
        # An adapter-level dispatch failure is surfaced as result.errors (NOT an
        # exception — execute_operation returns an error dict), so a bare
        # record_success would lie on every failed dispatch. Record failure when
        # a dispatch errored; an unhealthy remote (health_ok=False, errors=0) is a
        # clean skip and records success.
        if result.errors:
            # A sub-capability that RAISED was caught inside gather() so the sibling
            # capability could still run — which also means it never reaches the `except`
            # below, the only emitter of the ERROR-severity `career_outreach_monitor.failed`
            # event carrying the traceback. Re-emit it here so an isolated crash is still
            # visible in the ERROR stream (dashboard / health_errors), not just in
            # job-health's last_error and the log.
            if result.raised is not None and sched._event_bus:
                await sched._event_bus.emit(
                    Subsystem.RECON, Severity.ERROR,
                    "career_outreach_monitor.failed",
                    "Career outreach sub-capability raised (isolated from its sibling)",
                    **failure_details(exc=result.raised),
                )
            record_failure(
                "career_outreach_monitor", "; ".join(result.details) or "dispatch error"
            )
        else:
            record_success("career_outreach_monitor")
    except Exception as exc:
        logger.exception("Career outreach monitor failed")
        if sched._event_bus:
            await sched._event_bus.emit(
                Subsystem.RECON, Severity.ERROR,
                "career_outreach_monitor.failed",
                "Career outreach monitor failed with exception",
                **failure_details(exc=exc),
            )
        record_failure("career_outreach_monitor", str(exc))


async def run_model_intelligence(sched: SchedulerContext) -> None:
    """Run model intelligence scan (weekly)."""
    if sched._model_intelligence_job is None:
        record_failure("model_intelligence", "job not wired")
        return
    try:
        result = await sched._model_intelligence_job.run()
        total = result.get("total_findings", 0)
        logger.info("Model intelligence scan: %d findings", total)
        if sched._event_bus:
            await sched._event_bus.emit(
                Subsystem.RECON, Severity.DEBUG,
                "heartbeat", "model_intelligence completed",
            )
        record_success("model_intelligence")
    except Exception as exc:
        logger.exception("Model intelligence scan failed")
        if sched._event_bus:
            await sched._event_bus.emit(
                Subsystem.RECON, Severity.ERROR,
                "model_intelligence.failed",
                "Model intelligence scan failed",
                **failure_details(exc=exc),
            )
        record_failure("model_intelligence", str(exc))


async def run_skill_security_scan(sched: SchedulerContext) -> None:
    """Run the weekly skill-security scan (SkillSpector → recon findings)."""
    if sched._skill_security_scan_job is None:
        record_failure("skill_security_scan", "job not wired")
        return
    try:
        result = await sched._skill_security_scan_job.run()
        total = result.get("total_findings", 0)
        logger.info("Skill-security scan: %d untrusted findings", total)
        if sched._event_bus:
            await sched._event_bus.emit(
                Subsystem.RECON, Severity.DEBUG,
                "heartbeat", "skill_security_scan completed",
            )
        record_success("skill_security_scan")
    except Exception as exc:
        logger.exception("Skill-security scan failed")
        if sched._event_bus:
            await sched._event_bus.emit(
                Subsystem.RECON, Severity.ERROR,
                "skill_security_scan.failed",
                "Skill-security scan failed",
                **failure_details(exc=exc),
            )
        record_failure("skill_security_scan", str(exc))


async def run_github_discovery(sched: SchedulerContext) -> None:
    """Run weekly curated GitHub Discovery (new repos → recon triage queue)."""
    try:
        from genesis.runtime import GenesisRuntime
        if GenesisRuntime.instance().paused:
            logger.debug("GitHub Discovery skipped (Genesis paused)")
            return
    except Exception:
        pass
    if sched._github_discovery_job is None:
        record_failure("github_discovery", "job not wired")
        return
    try:
        result = await sched._github_discovery_job.run()
        filed = result.get("filed", 0)
        logger.info("GitHub Discovery: %d new repo(s) filed for triage", filed)
        if sched._event_bus:
            await sched._event_bus.emit(
                Subsystem.RECON, Severity.DEBUG,
                "heartbeat", "github_discovery completed",
            )
        record_success("github_discovery")
    except Exception as exc:
        logger.exception("GitHub Discovery failed")
        if sched._event_bus:
            await sched._event_bus.emit(
                Subsystem.RECON, Severity.ERROR,
                "github_discovery.failed",
                "GitHub Discovery failed",
                **failure_details(exc=exc),
            )
        record_failure("github_discovery", str(exc))


async def run_models_md_synthesis(sched: SchedulerContext) -> None:
    """Run weekly models.md synthesis (Sunday 8am UTC).

    Dispatches a CC background session to refresh the LOCAL models.md overlay
    (``~/.genesis/output/models.md``) from recent model intelligence findings —
    no git commit, so a clone's weekly run never diverges tracked source.
    Fire-and-forget: job health records the dispatch outcome, not the session
    completion.
    """
    try:
        from genesis.runtime import GenesisRuntime
        if GenesisRuntime.instance().paused:
            logger.debug("Models.md synthesis skipped (Genesis paused)")
            return
    except Exception:
        pass
    from genesis.env import models_md_synthesis_enabled
    if not models_md_synthesis_enabled():
        logger.debug("Models.md synthesis skipped (disabled via lever)")
        return
    if sched._models_md_synthesis_job is None:
        record_failure("models_md_synthesis", "job not wired")
        return
    try:
        result = await sched._models_md_synthesis_job.run()
        skipped = result.get("skipped", False)
        if skipped:
            logger.info("Models.md synthesis skipped: %s", result.get("reason"))
        else:
            logger.info(
                "Models.md synthesis dispatched: %d findings (session=%s)",
                result.get("findings_count", 0),
                result.get("session_id", "?"),
            )
        if sched._event_bus:
            await sched._event_bus.emit(
                Subsystem.RECON, Severity.DEBUG,
                "heartbeat", "models_md_synthesis dispatched",
            )
        record_success("models_md_synthesis")
    except Exception as exc:
        logger.exception("Models.md synthesis failed")
        if sched._event_bus:
            await sched._event_bus.emit(
                Subsystem.RECON, Severity.ERROR,
                "models_md_synthesis.failed",
                "Models.md synthesis failed",
                **failure_details(exc=exc),
            )
        record_failure("models_md_synthesis", str(exc))


async def run_db_integrity_check(sched: SchedulerContext) -> None:
    """Weekly full PRAGMA integrity_check with an alarm on corruption.

    Deterministic counterpart to the DbMaintenanceExecutor's fast
    quick_check — guaranteed cadence plus a real alarm (observation +
    ERROR event) so DB corruption can't go silent. The scan reads the file the
    job's connection uses on its own read-only connection (#6191). A checked
    verdict alarms (problem rows, no rows, an error that proves corruption); a
    scan that could not decide (busy, I/O, stopped after 30 min) is a job
    failure with no alarm. It never quarantines.
    """
    try:
        from genesis.runtime import GenesisRuntime
        if GenesisRuntime.instance().paused:
            logger.debug("DB integrity check skipped (Genesis paused)")
            return
    except Exception:
        pass
    try:
        # The file the job's connection uses, not the default path: a connection
        # with no path on record (in memory) has no file to read.
        path = getattr(sched._db, "_db_path", None)
        if path is None:
            logger.info("Weekly DB integrity check skipped: the connection has no database file")
            record_success("db_integrity_check")
            return
        from genesis.surplus.maintenance import check_db_integrity

        result = await check_db_integrity(path)
        if result.healthy:
            if result.missing:
                logger.info("Weekly DB integrity check skipped: %s", result.detail)
            else:
                logger.info("Weekly DB integrity check passed")
                from genesis.db.integrity import mark_last_ok

                mark_last_ok(path, source="weekly")
        elif result.checked_fingerprint is None:
            # Could not decide: not evidence of corruption, so no alarm.
            logger.warning("Weekly DB integrity check did not finish: %s", result.detail[:500])
            if result.stopped_by == "deadline":
                await _warn_db_integrity_unfinished(sched, result.detail)
            record_failure("db_integrity_check", result.detail[:2000])
            return
        else:
            status = result.detail.replace("\n", "; ")[:2000]
            logger.error("DB integrity check FAILED: %s", status[:500])
            await sched._alarm_db_integrity(status)
        record_success("db_integrity_check")
    except Exception as exc:
        logger.exception("DB integrity check job failed")
        record_failure("db_integrity_check", str(exc))


async def _warn_db_integrity_unfinished(sched: SchedulerContext, detail: str) -> None:
    """A weekly check stopped by its time limit checked nothing for corruption that
    week: leave a warning-level observation each time it happens, so a check that
    never finishes is seen (owner ruling d2e6a483). Not an alarm, not Telegram."""
    import uuid

    when = datetime.now(UTC)
    try:
        from genesis.db.crud import observations

        await observations.create(
            sched._db,
            id=uuid.uuid4().hex,
            source="surplus_scheduler",
            type="db_integrity_unfinished",
            content=(
                f"The weekly database integrity check was {detail} on "
                f"{when.date().isoformat()}; corruption was not checked this week."
            ),
            priority="high",
            created_at=when.isoformat(),
            skip_if_duplicate=True,
        )
    except Exception:
        logger.warning("Failed to write db_integrity_unfinished observation", exc_info=True)


async def alarm_db_integrity(sched: SchedulerContext, detail: str) -> None:
    """Persist + broadcast a DB-corruption alarm (observation + ERROR event)."""
    import uuid

    # Observation — surfaces in the morning report / health views.
    # skip_if_duplicate so a persistent corruption doesn't re-alarm weekly.
    try:
        from genesis.db.crud import observations
        await observations.create(
            sched._db,
            id=uuid.uuid4().hex,
            source="surplus_scheduler",
            type="db_integrity_failure",
            content=f"PRAGMA integrity_check failed: {detail[:1000]}",
            priority="critical",
            created_at=datetime.now(UTC).isoformat(),
            skip_if_duplicate=True,
        )
    except Exception:
        logger.warning("Failed to write db_integrity_failure observation", exc_info=True)

    # Event bus — dashboard / Sentinel alerting path.
    if sched._event_bus:
        try:
            await sched._event_bus.emit(
                Subsystem.SURPLUS, Severity.ERROR,
                "db.integrity_failed",
                f"SQLite integrity_check failed: {detail[:300]}",
            )
        except Exception:
            logger.warning("Failed to emit db integrity event", exc_info=True)


async def run_memory_extraction(sched: SchedulerContext) -> None:
    """Run periodic memory extraction from session transcripts."""
    try:
        from genesis.runtime import GenesisRuntime
        if GenesisRuntime.instance().paused:
            logger.debug("Memory extraction skipped (Genesis paused)")
            return
    except Exception:
        logger.warning("Pause check failed — skipping extraction as precaution", exc_info=True)
        return
    if sched._extraction_store is None or sched._extraction_router is None:
        record_failure("memory_extraction", "extraction deps not wired")
        return
    try:
        from genesis.memory.extraction_job import run_extraction_cycle

        # Get linker from store for typed link creation
        linker = sched._extraction_store.linker
        summary = await run_extraction_cycle(
            db=sched._db,
            store=sched._extraction_store,
            router=sched._extraction_router,
            linker=linker,
        )
        logger.info(
            "Memory extraction completed: %d sessions, %d entities, %d errors",
            summary["sessions_processed"],
            summary["entities_extracted"],
            summary["errors"],
        )
        if sched._event_bus:
            await sched._event_bus.emit(
                Subsystem.SURPLUS, Severity.DEBUG,
                "heartbeat", "memory_extraction completed",
            )
        record_success("memory_extraction")
    except Exception as exc:
        logger.exception("Memory extraction failed")
        if sched._event_bus:
            await sched._event_bus.emit(
                Subsystem.SURPLUS, Severity.ERROR,
                "memory_extraction.failed",
                "Memory extraction failed with exception",
                **failure_details(exc=exc),
            )
        record_failure("memory_extraction", str(exc))

    try:
        from genesis.memory.relay_voice import project_relay_voice

        relay_summary = await project_relay_voice(sched._db)
        if any(relay_summary.values()):
            logger.info("Relay voice projection results: %s", relay_summary)
    except Exception as exc:
        logger.warning("Relay voice projection unavailable (%s)", type(exc).__name__)
