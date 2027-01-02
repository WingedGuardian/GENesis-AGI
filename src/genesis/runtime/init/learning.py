"""Init function: _init_learning."""

from __future__ import annotations

import hashlib
import logging
import time
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from genesis.env import cc_project_dir, genesis_home, user_timezone
from genesis.runtime.init.process_reaper import _wire_process_reaper
from genesis.runtime.init.rate_limit_resume import _wire_rate_limit_resume

if TYPE_CHECKING:
    from genesis.runtime._core import GenesisRuntime

logger = logging.getLogger("genesis.runtime")


#: Upper bound on the dead-pid sweep's poll interval, in minutes. CLAUDE.md:
#: an ``IntervalTrigger`` counts from scheduler start and RESETS on restart, so
#: anything longer than an hour may never fire on a box that restarts often.
_DEAD_PID_MAX_INTERVAL_MIN = 60


def _build_dead_pid_trigger(configured_minutes: int):
    """The ``session_reaper_dead_pid`` poll trigger for a configured value.

    ``dead_process_minutes`` answers *"how long before a dead process counts as
    dead"*. It is NOT *"how often we look"*, and fusing the two is what makes
    this cadence a hazard: ``knob_int`` enforces only ``> 0``, so an overlay —
    or ``settings_update``, which accepts any positive int — can drive the poll
    interval anywhere.

    So the interval is CAPPED rather than converted. Polling more often than
    the eligibility age is harmless (a ``dead_only`` pass is the cheap
    candidate query plus a ``/proc`` check; an early pass simply finds
    nothing), which makes the cap free, and it keeps this trigger inside the
    1-hour rule BY CONSTRUCTION at every config value.

    Deliberately NOT a ``CronTrigger`` above the cap, which an earlier revision
    of this fix used: it built ``hour="*/{N}"`` from the config value, and
    ``hour`` has range 0-23, so **N > 23 raised ValueError**. ``init()`` wraps
    its body in one broad ``except Exception``, so that raise would have been
    swallowed along with the remaining ``add_job`` calls and
    ``scheduler.start()`` — killing the entire learning scheduler over a config
    value that was harmless before the "fix". A guard against a bad overlay
    must not be the thing a bad overlay detonates. Returning one trigger type
    for every input is what makes that unrepeatable.
    """
    from apscheduler.triggers.interval import IntervalTrigger

    return IntervalTrigger(
        minutes=min(configured_minutes, _DEAD_PID_MAX_INTERVAL_MIN)
    )


def _wire_drip_retention_jobs(scheduler, rt) -> None:
    """Register restart-safe 90d retention jobs for the genesis.db drip tables.

    Extracted as a testable seam (cf. ``surplus._wire_memory_extraction_job``) so the
    registration itself is covered, not just the crud prune functions. execution_traces
    (per execution), cost_events (per LLM call), and the file_modifications audit trail
    (per file edit) each accrue a steady drip with no prior scheduled GC. Staggered
    off-peak after otel_span_prune; cost_events 90d stays well clear of the monthly budget
    window (``cost_tracker._period_start('this_month')`` looks back <= ~31d).
    """
    from apscheduler.triggers.cron import CronTrigger

    async def _prune_execution_traces() -> None:
        if rt._db is None:
            return
        try:
            from genesis.db.crud import execution_traces as _et

            removed = await _et.prune_older_than(rt._db, days=90)
            rt.record_job_success("execution_traces_prune")
            if removed:
                logger.info("execution_traces prune: removed %d rows (>90d)", removed)
        except Exception as exc:
            rt.record_job_failure("execution_traces_prune", exc=exc)
            logger.exception("execution_traces prune failed")

    scheduler.add_job(
        _prune_execution_traces,
        CronTrigger(hour=4, minute=40, timezone=user_timezone()),
        id="execution_traces_prune",
        max_instances=1,
        misfire_grace_time=3600,
    )

    async def _prune_cost_events() -> None:
        if rt._db is None:
            return
        try:
            from genesis.db.crud import cost_events as _ce

            removed = await _ce.prune_older_than(rt._db, days=90)
            rt.record_job_success("cost_events_prune")
            if removed:
                logger.info("cost_events prune: removed %d rows (>90d)", removed)
        except Exception as exc:
            rt.record_job_failure("cost_events_prune", exc=exc)
            logger.exception("cost_events prune failed")

    scheduler.add_job(
        _prune_cost_events,
        CronTrigger(hour=4, minute=50, timezone=user_timezone()),
        id="cost_events_prune",
        max_instances=1,
        misfire_grace_time=3600,
    )

    async def _prune_file_modifications() -> None:
        if rt._db is None:
            return
        try:
            from genesis.db.crud import file_modifications as _fm

            removed = await _fm.prune_older_than(rt._db, days=90)
            rt.record_job_success("file_modifications_prune")
            if removed:
                logger.info("file_modifications prune: removed %d rows (>90d)", removed)
        except Exception as exc:
            rt.record_job_failure("file_modifications_prune", exc=exc)
            logger.exception("file_modifications prune failed")

    scheduler.add_job(
        _prune_file_modifications,
        CronTrigger(hour=5, minute=0, timezone=user_timezone()),
        id="file_modifications_prune",
        max_instances=1,
        misfire_grace_time=3600,
    )

    async def _prune_job_run_events() -> None:
        if rt._db is None:
            return
        try:
            from genesis.db.crud import job_run_events as _jre

            removed = await _jre.prune_older_than(rt._db, days=90)
            rt.record_job_success("job_run_events_prune")
            if removed:
                logger.info("job_run_events prune: removed %d rows (>90d)", removed)
        except Exception as exc:
            rt.record_job_failure("job_run_events_prune", exc=exc)
            logger.exception("job_run_events prune failed")

    scheduler.add_job(
        _prune_job_run_events,
        CronTrigger(hour=5, minute=10, timezone=user_timezone()),
        id="job_run_events_prune",
        max_instances=1,
        misfire_grace_time=3600,
    )

    async def _prune_alert_events() -> None:
        if rt._db is None:
            return
        try:
            from genesis.db.crud import alert_events as _ae

            removed = await _ae.prune_older_than(rt._db, days=90)
            rt.record_job_success("alert_events_prune")
            if removed:
                logger.info("alert_events prune: removed %d resolved rows (>90d)", removed)
        except Exception as exc:
            rt.record_job_failure("alert_events_prune", exc=exc)
            logger.exception("alert_events prune failed")

    scheduler.add_job(
        _prune_alert_events,
        CronTrigger(hour=5, minute=20, timezone=user_timezone()),
        id="alert_events_prune",
        max_instances=1,
        misfire_grace_time=3600,
    )

    async def _prune_deferred_work() -> None:
        if rt._db is None:
            return
        try:
            from datetime import timedelta

            from genesis.db.crud import deferred_work as _dw

            cutoff = (datetime.now(UTC) - timedelta(days=45)).isoformat()
            removed = await _dw.prune_terminal(rt._db, cutoff_iso=cutoff)
            rt.record_job_success("deferred_work_prune")
            if removed:
                logger.info("deferred_work prune: removed %d terminal rows (>45d)", removed)
        except Exception as exc:
            rt.record_job_failure("deferred_work_prune", exc=exc)
            logger.exception("deferred_work prune failed")
        # The shared-connection discard counts (#4511) keep 400 days, so a year
        # of rates stays comparable. Its own try: a failure here (the table not
        # migrated yet) is not the deferred_work prune's failure.
        try:
            from genesis.db import write_counts as _wc

            counts_removed = await _wc.prune_older_than(rt._db)
            if counts_removed:
                logger.info(
                    "shared_db_write_counts prune: removed %d rows (>%dd)",
                    counts_removed, _wc.RETENTION_DAYS,
                )
        except Exception:
            logger.warning("shared_db_write_counts prune failed", exc_info=True)

    scheduler.add_job(
        _prune_deferred_work,
        CronTrigger(hour=5, minute=30, timezone=user_timezone()),
        id="deferred_work_prune",
        max_instances=1,
        misfire_grace_time=3600,
    )

    async def _prune_graduation_events() -> None:
        if rt._db is None:
            return
        try:
            from genesis.db.crud import graduation_events as _ge

            removed = await _ge.prune_older_than(rt._db, days=90)
            rt.record_job_success("graduation_events_prune")
            if removed:
                logger.info(
                    "graduation_events prune: removed %d dispositioned rows (>90d)",
                    removed,
                )
        except Exception as exc:
            rt.record_job_failure("graduation_events_prune", exc=exc)
            logger.exception("graduation_events prune failed")

    scheduler.add_job(
        _prune_graduation_events,
        CronTrigger(hour=5, minute=40, timezone=user_timezone()),
        id="graduation_events_prune",
        max_instances=1,
        misfire_grace_time=3600,
    )

    async def _prune_recall_traces() -> None:
        # Per-recall retrieval traces (memory/recall_trace.py) are one ~10 KB
        # eval_events row per proactive recall — a steady drip. Only that ONE
        # event type is pruned; the rest of eval_events is long-lived eval history.
        if rt._db is None:
            return
        try:
            from genesis.db.crud import j9_eval as _j9
            from genesis.memory import recall_trace as _rt

            removed = await _j9.prune_event_type_older_than(
                rt._db, event_type=_rt.EVENT_TYPE, days=_rt.RETENTION_DAYS
            )
            rt.record_job_success("recall_traces_prune")
            if removed:
                logger.info(
                    "recall_trace prune: removed %d rows (>%dd)", removed, _rt.RETENTION_DAYS
                )
        except Exception as exc:
            rt.record_job_failure("recall_traces_prune", exc=exc)
            logger.exception("recall_trace prune failed")

    scheduler.add_job(
        _prune_recall_traces,
        CronTrigger(hour=5, minute=45, timezone=user_timezone()),
        id="recall_traces_prune",
        max_instances=1,
        misfire_grace_time=3600,
    )

    async def _prune_graph_traverse() -> None:
        # Graph-traversal telemetry (memory/graph_telemetry.py) and the process
        # census (memory/graph_census.py): eval_events rows read by the FalkorDB
        # cutover verdict, plus the local lost-writes file. Only those two event
        # types are pruned.
        if rt._db is None:
            return
        try:
            from genesis.db.crud import j9_eval as _j9
            from genesis.memory import graph_telemetry as _graph
            from genesis.memory.graph_census import CENSUS_EVENT_TYPE

            removed = 0
            for event_type in (_graph.TELEMETRY_EVENT_TYPE, CENSUS_EVENT_TYPE):
                removed += await _j9.prune_event_type_older_than(
                    rt._db,
                    event_type=event_type,
                    days=_graph.TELEMETRY_RETENTION_DAYS,
                )
            _graph.prune_lost_writes()
            rt.record_job_success("graph_traverse_prune")
            if removed:
                logger.info(
                    "graph_traverse prune: removed %d rows (>%dd)",
                    removed, _graph.TELEMETRY_RETENTION_DAYS,
                )
        except Exception as exc:
            rt.record_job_failure("graph_traverse_prune", exc=exc)
            logger.exception("graph_traverse prune failed")

    scheduler.add_job(
        _prune_graph_traverse,
        # 06:10 — 05:00-05:50 and 06:00 are taken by the other drip prunes.
        CronTrigger(hour=6, minute=10, timezone=user_timezone()),
        id="graph_traverse_prune",
        max_instances=1,
        misfire_grace_time=3600,
    )

    async def _prune_events() -> None:
        # The observability event bus is the ONLY high-volume table with no
        # retention (45k+ rows / ~108d, growing ~12x month-over-month). Unlike
        # the sibling prunes, crud.events.prune takes an ISO cutoff, not days=;
        # every events.timestamp is stored as UTC isoformat (…+00:00), so the
        # DELETE's lexical `timestamp < cutoff` is a correct chronological
        # comparison. Consumers only ever read recent rows (ORDER BY timestamp
        # DESC LIMIT), so a 90-day window breaks nothing.
        if rt._db is None:
            return
        try:
            from datetime import timedelta

            from genesis.db.crud import events as _ev
            from genesis.sentinel.codex_mcp_inventory import EVENT_TYPE, EVIDENCE_HOURS

            cutoff = (datetime.now(UTC) - timedelta(days=90)).isoformat()
            removed = await _ev.prune(rt._db, older_than=cutoff)
            inventory_cutoff = (datetime.now(UTC) - timedelta(hours=EVIDENCE_HOURS)).isoformat()
            removed += await _ev.prune(rt._db, older_than=inventory_cutoff, event_type=EVENT_TYPE)
            rt.record_job_success("events_prune")
            if removed:
                logger.info("events prune: removed %d expired rows", removed)
        except Exception as exc:
            rt.record_job_failure("events_prune", exc=exc)
            logger.exception("events prune failed")

    scheduler.add_job(
        _prune_events,
        # 06:00 — the drip slots 05:00–05:50 are taken (…graduation 05:40,
        # voice_hygiene 05:50); a fresh slot avoids two DB-writing jobs at once.
        CronTrigger(hour=6, minute=0, timezone=user_timezone()),
        id="events_prune",
        max_instances=1,
        misfire_grace_time=3600,
    )

    async def _voice_hygiene() -> None:
        # Three observable-state duties (channels/voice/hygiene.py):
        # transcript files past the 1-year retention, legacy one-blob voice
        # memories from stale producers (a job, not a data migration — the
        # migration runner never re-runs, so it couldn't sweep blobs written
        # by a not-yet-updated edge bridge), and orphaned 'active' voice
        # session rows (crash between conversation start and close).
        if rt._db is None:
            return
        try:
            from datetime import timedelta

            from genesis.channels.voice import hygiene as _vh
            from genesis.db.crud import cc_sessions as _sessions

            pruned = await _vh.prune_old_transcripts(rt._db)
            idle_cutoff = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
            healed = await _sessions.complete_orphaned_voice_sessions(
                rt._db,
                idle_before=idle_cutoff,
            )
            swept = 0
            if rt._memory_store is not None:
                swept = await _vh.sweep_blob_memories(rt._db, rt._memory_store)
            rt.record_job_success("voice_hygiene")
            if pruned or swept or healed:
                logger.info(
                    "voice hygiene: pruned %d transcript(s), swept %d blob "
                    "memor(ies), healed %d orphan row(s)",
                    pruned,
                    swept,
                    healed,
                )
        except Exception as exc:
            rt.record_job_failure("voice_hygiene", exc=exc)
            logger.exception("voice hygiene failed")

    scheduler.add_job(
        _voice_hygiene,
        CronTrigger(hour=5, minute=50, timezone=user_timezone()),
        id="voice_hygiene",
        max_instances=1,
        misfire_grace_time=3600,
    )

    async def _prune_tool_call_outcomes() -> None:
        # Every main-session tool call gets a row (#4712), so the table grows
        # with all work; retention values live beside the CRUD.
        if rt._db is None:
            return
        try:
            from genesis.db.crud import tool_call_outcomes as _tco

            removed, cleared = await _tco.prune(rt._db)
            rt.record_job_success("tool_call_outcomes_prune")
            if removed or cleared:
                logger.info(
                    "tool_call_outcomes prune: removed %d rows (>%dd), cleared %d snippets (>%dd)",
                    removed, _tco.ROW_RETENTION_DAYS, cleared, _tco.SNIPPET_RETENTION_DAYS,
                )
        except Exception as exc:
            rt.record_job_failure("tool_call_outcomes_prune", exc=exc)
            logger.exception("tool_call_outcomes prune failed")

    scheduler.add_job(
        _prune_tool_call_outcomes,
        CronTrigger(hour=5, minute=55, timezone=user_timezone()),
        id="tool_call_outcomes_prune",
        max_instances=1,
        misfire_grace_time=3600,
    )


def _wire_write_count_jobs(scheduler, rt) -> None:
    """Register the 10-minute flush of the shared-connection discard counts (#4511).

    The write-tracking instrument counts, in memory, every discard of another
    task's pending writes on the server's shared connection; this job adds the
    counts to ``shared_db_write_counts`` on a connection of its own. The server
    also flushes once in shutdown; where this scheduler does not run, the
    counts wait for that. Their 400-day retention runs in the daily
    ``deferred_work_prune`` job (``_wire_drip_retention_jobs``).
    """
    from apscheduler.triggers.cron import CronTrigger

    from genesis.db import owned_write
    from genesis.db import write_counts as _wc

    _wc.prime_lever()  # read it here, not under the connection lock on a count
    # A busy database defers a flush (the counts are kept); six deferrals in a
    # row, an hour at this cadence with nothing saved, are reported as a failure.
    deferrals = 0

    async def _flush_write_counts() -> None:
        nonlocal deferrals
        path = getattr(rt._db, "_db_path", None) if rt._db is not None else None
        if path is None or str(path) == ":memory:":
            return
        try:
            from genesis.db import write_counts

            await write_counts.flush(
                path, process="server", reraise=True,
                lock_wait_ms=write_counts.FLUSH_LOCK_WAIT_MS,
            )
            deferrals = 0
            rt.record_job_success("shared_db_write_counts_flush")
        except owned_write.WriteBusy as exc:
            # Another writer held the lock through every retry: the counts are
            # kept for the next run, so one deferral is not a failure.
            deferrals += 1
            logger.info(
                "shared_db_write_counts flush deferred (%d in a row): the database was busy",
                deferrals,
            )
            if deferrals >= 6:
                rt.record_job_failure("shared_db_write_counts_flush", exc=exc)
            else:
                rt.record_job_success("shared_db_write_counts_flush")
        except Exception as exc:
            # The flush kept its counts for the next run and logged the cause.
            rt.record_job_failure("shared_db_write_counts_flush", exc=exc)

    scheduler.add_job(
        _flush_write_counts,
        CronTrigger(minute="*/10", timezone=user_timezone()),
        id="shared_db_write_counts_flush",
        max_instances=1,
        misfire_grace_time=600,
        coalesce=True,
    )


def _wire_ledger_escalation_job(scheduler, rt) -> None:
    """Register the hourly ledger-escalation sweep on the learning scheduler.

    Extracted as a testable seam (cf. ``_wire_drip_retention_jobs`` above) so
    the job-health recording — in particular that a half-run records FAILURE,
    not success — is covered without standing up the whole learning init.
    """
    from apscheduler.triggers.cron import CronTrigger

    async def _ledger_escalation_sweep() -> None:
        # Escalate a session_ledger row nobody can dispose of any more (row
        # untouched >= stale_days AND its session quiet >= quiet_days) into a
        # user_input_needed follow-up, and complete escalations whose row has
        # since been disposed. Lives here (learning scheduler) rather than in
        # the awareness loop because it MUTATES — it creates follow-ups — and
        # the awareness _check_* family is documented read-and-alert only.
        # Hourly, so the reverse sync closes a follow-up within the hour of
        # its row being disposed.
        try:
            if rt.paused:
                return
        except Exception:
            logger.warning(
                "Pause check failed — skipping ledger escalation",
                exc_info=True,
            )
            return
        if rt._db is None:
            return
        try:
            from genesis.session_awareness.ledger_escalation import run_sweep
            from genesis.session_awareness.ledger_escalation_config import (
                is_enabled,
            )

            if not is_enabled():
                rt.record_job_success("ledger_escalation")
                return
            result = await run_sweep(
                rt._db,
                now=datetime.now(UTC),
                sessions_dir=genesis_home() / "sessions",
            )
            if result["reconcile_failed"]:
                # The forward pass ran but the reverse sync did not. Half a
                # run is not a successful run: recording success here would
                # let a permanently dead reverse sync — escalations stuck
                # pending for rows disposed weeks ago — sit behind a green
                # job-health tile indefinitely. The message names the reverse
                # sync rather than a ledger READ: the failure can equally be
                # a follow-up completion WRITE, and a read-only message would
                # send whoever reads job health looking in the wrong place.
                rt.record_job_failure(
                    "ledger_escalation",
                    "reverse sync failed to reconcile disposed ledger rows",
                )
            else:
                rt.record_job_success("ledger_escalation")
            if result["created"] or result["reconciled"]:
                logger.info(
                    "Ledger escalation: created %d, reconciled %d, deferred %d",
                    result["created"],
                    result["reconciled"],
                    result["deferred"],
                )
        except Exception as exc:
            rt.record_job_failure("ledger_escalation", exc=exc)
            logger.exception("Ledger escalation sweep failed")

    scheduler.add_job(
        _ledger_escalation_sweep,
        CronTrigger(minute=17, timezone=user_timezone()),
        id="ledger_escalation",
        max_instances=1,
        misfire_grace_time=1800,
    )


def _wire_dead_letter_expiry_job(scheduler, rt) -> None:
    """Register the hourly dead-letter expiry on the learning scheduler.

    Expiry is the only way a dead-letter row leaves ``pending``: nothing
    replays a row. It runs hourly so a row counts as stuck, and keeps the
    queue's oldest-age warning lit, for at most an hour past its TTL rather
    than until a once-a-day sweep. The TTLs themselves are unchanged
    (``DeadLetterQueue._OPERATION_TTL_HOURS``, else 72 h).

    The same run then deletes finished rows (expired or replayed) older than
    ``FINISHED_RETENTION_DAYS``, so the table holds about a week of failures
    instead of growing for good (#6157). Each step has its own ``try``, so a
    failed expiry still prunes and a failed prune does not undo the expiry. A
    run records one job-health result: one failure naming every step that
    failed (each call to ``record_job_failure`` counts as a failed run), or
    success when both ran. Extracted as a testable seam (cf.
    ``_wire_ledger_escalation_job`` above).
    """
    from apscheduler.triggers.cron import CronTrigger

    from genesis.routing.dead_letter import FINISHED_RETENTION_DAYS

    async def _expire_dead_letters() -> None:
        queue = rt._dead_letter_queue
        if queue is None:
            return
        failed: list[tuple[str, BaseException]] = []
        try:
            expired = await queue.expire_old(max_age_hours=72)
            if expired:
                logger.info("Expired %d dead letter items past their TTL", expired)
        except Exception as exc:
            failed.append(("expiry failed", exc))
            logger.exception("Dead letter expiry failed")
        try:
            started = time.monotonic()
            pruned = await queue.prune_finished()
            if pruned.deleted:
                logger.info(
                    "Pruned %d finished dead letters older than %d days in %d batches "
                    "(%.1fs, slowest batch %.0f ms)",
                    pruned.deleted,
                    FINISHED_RETENTION_DAYS,
                    pruned.batches,
                    time.monotonic() - started,
                    pruned.worst_batch_s * 1000,
                )
        except Exception as exc:
            failed.append(("prune failed", exc))
            logger.exception("Dead letter prune failed")
        if failed:
            rt.record_job_failure(
                "dead_letter_expiry", "; ".join(step for step, _ in failed), exc=failed[0][1]
            )
        else:
            rt.record_job_success("dead_letter_expiry")

    scheduler.add_job(
        _expire_dead_letters,
        CronTrigger(minute=30, timezone=user_timezone()),
        id="dead_letter_expiry",
        max_instances=1,
        misfire_grace_time=1800,
    )


def build_learning_collectors(rt: GenesisRuntime) -> list:
    """Build the steady-state signal-collector set installed after learning init.

    This is the AUTHORITATIVE steady-state collector list — swapped in via
    ``AwarenessLoop.replace_collectors`` (a FULL replacement of the bootstrap set
    from ``runtime/init/awareness.py::build_bootstrap_collectors``). Any collector
    that must keep being measured post-bootstrap MUST appear here, or its signal
    stops being collected. The parity guard in
    ``tests/test_learning/test_extension_wiring.py`` enforces that every bootstrap
    signal (minus ``BOOTSTRAP_ONLY_SIGNALS``) is covered here, and pins the emitted
    name set to ``genesis.awareness.types.STEADY_STATE_SIGNALS``.

    Imports are kept function-local (lazy) to preserve init-order/cycle safety —
    the outreach/memory getters resolve dependencies that may not be ready when
    the learning subsystem is constructed.
    """
    from genesis.awareness.signals import (
        ContainerMemoryCollector,
        JobHealthCollector,
        ProcessHealthCollector,
        SchedulerLivenessCollector,
        StrategicTimerCollector,
    )
    from genesis.env import ollama_enabled
    from genesis.learning.signals.autonomy_activity import (
        AutonomyActivityCollector,
    )
    from genesis.learning.signals.budget import BudgetCollector
    from genesis.learning.signals.conversation import ConversationCollector
    from genesis.learning.signals.critical_failure import (
        CriticalFailureCollector,
    )
    from genesis.learning.signals.error_spike import ErrorSpikeCollector
    from genesis.learning.signals.guardian_activity import (
        GuardianActivityCollector,
    )
    from genesis.learning.signals.light_cascade import LightCascadeCollector
    from genesis.learning.signals.micro_cascade import MicroCascadeCollector
    from genesis.learning.signals.outreach_engagement import (
        OutreachEngagementCollector,
    )
    from genesis.learning.signals.pending_items import (
        PendingItemCollector,
    )
    from genesis.learning.signals.recon_findings import (
        ReconFindingsCollector,
    )
    from genesis.learning.signals.sentinel_activity import (
        SentinelActivityCollector,
    )
    from genesis.learning.signals.surplus_activity import (
        SurplusActivityCollector,
    )
    from genesis.learning.signals.task_quality import TaskQualityCollector
    from genesis.learning.signals.user_goal_staleness import (
        UserGoalStalenessCollector,
    )
    from genesis.learning.signals.user_session_pattern import (
        UserSessionPatternCollector,
    )
    from genesis.observability.health import (
        probe_db,
        probe_ollama,
        probe_qdrant,
    )

    # DB and Qdrant are non-optional — Genesis cannot function
    # without them, so their absence is a critical_failure. Ollama
    # is opt-in (cloud-primary architecture): only treat its
    # absence as critical when the install configures it as
    # enabled. Without this gate, every cloud-only install would
    # fire critical_failure=1.0 forever on a service that was
    # never required, polluting reflections and observation
    # writes with phantom emergencies.
    probes = [
        partial(probe_db, rt._db),
        probe_qdrant,
    ]
    if ollama_enabled():
        probes.append(probe_ollama)
    # The graph engine is part of the memory architecture when reads use it
    # (graphstore_config.selection says falkordb, an overlay choice included) or
    # its unit is enabled. With neither, reads stay quietly on networkx, so
    # probing it would pin such an install at critical_failure=1.0 for a
    # service it does not run. Decided at build time: a selection or unit that
    # changes later takes effect at the next server start.
    from genesis.memory.graphstore_config import engine_unit_present, selection

    if engine_unit_present() or selection()[0] == "falkordb":
        from genesis.observability.health import probe_falkordb

        probes.append(probe_falkordb)

    from genesis.learning.signals.cc_version import CCVersionCollector
    from genesis.learning.signals.genesis_version import GenesisVersionCollector

    return [
        ConversationCollector(rt._db),
        TaskQualityCollector(rt._db),
        OutreachEngagementCollector(rt._db),
        ReconFindingsCollector(rt._db),
        BudgetCollector(rt._db),
        ErrorSpikeCollector(rt._db),
        CriticalFailureCollector(probes),
        StrategicTimerCollector(rt._db),
        ContainerMemoryCollector(),
        # Restored to the steady-state swap (were bootstrap-only → dropped
        # post-bootstrap). event_loop_latency is intentionally NOT restored here
        # (deferred — see BOOTSTRAP_ONLY_SIGNALS).
        JobHealthCollector(runtime=rt),
        SchedulerLivenessCollector(runtime=rt),
        PendingItemCollector(rt._db),
        MicroCascadeCollector(rt._db),
        LightCascadeCollector(rt._db),
        SentinelActivityCollector(),
        GuardianActivityCollector(),
        SurplusActivityCollector(rt._db),
        AutonomyActivityCollector(rt._db),
        GenesisVersionCollector(
            rt._db,
            pipeline_getter=lambda: rt._outreach_pipeline,
        ),
        # Detect-and-record only — no router/pipeline/memory_store: this
        # collector deliberately runs no impact analysis (see its docstring).
        CCVersionCollector(rt._db),
        ProcessHealthCollector(),
        UserGoalStalenessCollector(rt._db),
        UserSessionPatternCollector(rt._db),
    ]


async def _seed_shipped_lessons(rt: GenesisRuntime) -> None:
    """Seed shipped lessons at start and record the outcome in job health.

    Job health is the durable signal (in memory and in the database): at this
    point in startup the reflex bus that would carry ``task.failed`` is not
    installed yet, and learning init has already returned.
    """
    from genesis.learning.procedural.shipped_lessons import seed_at_start

    try:
        await seed_at_start(rt._db)
    except Exception as exc:
        rt.record_job_failure("shipped_lesson_seed", exc=exc)
    else:
        rt.record_job_success("shipped_lesson_seed")


async def _render_learned_rules(rt: GenesisRuntime) -> None:
    """Render the learned-rules files once at start; never raises.

    A store change that rendered nothing (a failed render, a change made while
    the server was down) reaches the files on the next start.
    """
    try:
        from genesis.identity.learned import render_all
        from genesis.learning.learned_rules_config import mode

        if mode() != "off":
            await render_all(rt._db)
    except Exception:
        logger.error("learned rules not rendered at start", exc_info=True)


async def init(rt: GenesisRuntime) -> None:
    """Initialize learning pipeline, triage, calibration, harvest, and all scheduled jobs."""
    if rt._db is not None:
        # First, and needing only the database: shipped lessons reach the
        # advisor on every deploy path, whatever the rest of this step does.
        from genesis.util.tasks import tracked_task

        tracked_task(_seed_shipped_lessons(rt), name="shipped_lesson_seed")
        tracked_task(_render_learned_rules(rt), name="learned_rules_render")
    if rt._db is None or rt._router is None:
        logger.warning(
            "Learning skipped — missing prerequisites (db=%s, router=%s)",
            rt._db is not None,
            rt._router is not None,
        )
        return

    try:
        if rt._awareness_loop is not None:
            collectors = build_learning_collectors(rt)
            rt._awareness_loop.replace_collectors(collectors)
            logger.info("Installed %d signal collectors", len(collectors))

        from genesis.learning.classification.delta import DeltaAssessor
        from genesis.learning.classification.outcome import OutcomeClassifier
        from genesis.learning.observation_writer import ObservationWriter
        from genesis.learning.pipeline import build_triage_pipeline
        from genesis.learning.triage.calibration import TriageCalibrator
        from genesis.learning.triage.classifier import TriageClassifier

        triage_classifier = TriageClassifier(rt._router)
        outcome_classifier = OutcomeClassifier(rt._router)
        delta_assessor = DeltaAssessor(rt._router)
        rt._observation_writer = ObservationWriter(memory_store=rt._memory_store)
        observation_writer = rt._observation_writer

        rt._triage_pipeline = build_triage_pipeline(
            db=rt._db,
            triage_classifier=triage_classifier,
            outcome_classifier=outcome_classifier,
            delta_assessor=delta_assessor,
            observation_writer=observation_writer,
            event_bus=rt._event_bus,
            router=rt._router,
            runtime=rt,
        )
        logger.info("Genesis triage pipeline created")

        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        from apscheduler.triggers.cron import CronTrigger
        from apscheduler.triggers.interval import IntervalTrigger

        calibrator = TriageCalibrator(
            rt._router,
            rt._db,
            memory_store=rt._memory_store,
            event_bus=rt._event_bus,
        )

        rt._learning_scheduler = AsyncIOScheduler()

        if rt._event_bus is not None:
            from genesis.sentinel import codex_mcp_inventory

            rt._learning_scheduler.add_job(
                codex_mcp_inventory.sample,
                IntervalTrigger(seconds=codex_mcp_inventory.SAMPLE_INTERVAL_S),
                args=[rt._event_bus], id="codex_mcp_inventory", max_instances=1, coalesce=True,
            )

        _original_calibration = calibrator.run_daily_calibration

        async def _calibration_with_health() -> None:
            try:
                if rt.paused:
                    logger.debug("Triage calibration skipped (Genesis paused)")
                    return
            except Exception:
                logger.warning(
                    "Pause check failed — skipping calibration as precaution", exc_info=True
                )
                return
            try:
                result = await _original_calibration()
                if result is None:
                    rt.record_job_success("triage_calibration_daily")
                    logger.info("Triage calibration: no data or validation failed, skipped")
                else:
                    rt.record_job_success("triage_calibration_daily")
            except Exception as exc:
                rt.record_job_failure("triage_calibration_daily", exc=exc)
                raise

        rt._learning_scheduler.add_job(
            _calibration_with_health,
            CronTrigger(hour=3, minute=0, timezone=user_timezone()),
            id="triage_calibration_daily",
            max_instances=1,
            misfire_grace_time=3600,
        )

        # WS-8: email autonomy gate resolution watcher — the correctness
        # guarantee for held email sends. Drains pending_email_sends: approved →
        # send below the gate + record_success; rejected → record_correction;
        # orphaned/expired → close out. max_instances=1 ⇒ no in-drain races.
        from genesis.autonomy.email_gate_watcher import drain_pending_email_sends

        async def _email_gate_drain() -> None:
            try:
                if rt.paused:
                    return
            except Exception:
                logger.warning(
                    "Pause check failed — skipping email gate drain",
                    exc_info=True,
                )
                return
            try:
                n = await drain_pending_email_sends(rt)
                rt.record_job_success("email_gate_drain")
                if n:
                    logger.info("Email gate drain resolved %d held send(s)", n)
            except Exception as exc:
                rt.record_job_failure("email_gate_drain", exc=exc)
                raise

        rt._learning_scheduler.add_job(
            _email_gate_drain,
            CronTrigger(minute="*/5", timezone=user_timezone()),
            id="email_gate_drain",
            max_instances=1,
            misfire_grace_time=300,
        )

        # Peer collection: answer what another Genesis queued for this install.
        from genesis.peers import collector as peer_collector

        peer_collector.register(rt._learning_scheduler, rt)

        # Contributor Work-Log poster — the resolution watcher for held public
        # GitHub-issue drafts. Drains pending_issue_posts: approved + live → post
        # via `gh issue create`; approved + propose_only → dry-run terminal;
        # rejected/expired/orphaned → close out. Mode read live each tick; `off`
        # short-circuits. max_instances=1 ⇒ no in-drain races.
        from genesis.autonomy.contributor_issue_watcher import (
            drain_pending_issue_posts,
        )

        async def _contributor_issue_drain() -> None:
            try:
                if rt.paused:
                    return
            except Exception:
                logger.warning(
                    "Pause check failed — skipping contributor issue drain",
                    exc_info=True,
                )
                return
            try:
                n = await drain_pending_issue_posts(rt)
                rt.record_job_success("contributor_issue_drain")
                if n:
                    logger.info("Contributor issue drain resolved %d held draft(s)", n)
            except Exception as exc:
                rt.record_job_failure("contributor_issue_drain", exc=exc)
                raise

        rt._learning_scheduler.add_job(
            _contributor_issue_drain,
            CronTrigger(minute="*/5", timezone=user_timezone()),
            id="contributor_issue_drain",
            max_instances=1,
            misfire_grace_time=300,
        )

        # WS-8 PR-D capability staleness decay — a GRANTED email cell idle past
        # the half-life lapses back to NOT_DETERMINED (holds again on next use),
        # so standing autonomy can't entrench unused. Daily, INFO-level.
        from genesis.db.crud import capability_grants as _cg

        async def _capability_decay_sweep() -> None:
            try:
                if rt.paused:
                    return
            except Exception:
                logger.warning(
                    "Pause check failed — skipping capability decay",
                    exc_info=True,
                )
                return
            try:
                decayed = await _cg.decay_stale_cells(
                    rt._db,
                    now=datetime.now(UTC).isoformat(),
                )
                rt.record_job_success("capability_decay_sweep")
                if decayed:
                    logger.info(
                        "Capability decay: %d stale grant(s) lapsed: %s",
                        len(decayed),
                        ", ".join(decayed),
                    )
            except Exception as exc:
                rt.record_job_failure("capability_decay_sweep", exc=exc)
                raise

        rt._learning_scheduler.add_job(
            _capability_decay_sweep,
            CronTrigger(hour=3, minute=30, timezone=user_timezone()),
            id="capability_decay_sweep",
            max_instances=1,
            misfire_grace_time=3600,
        )

        from genesis.db.crud import observations
        from genesis.learning.harvesting.auto_memory import harvest_auto_memory

        def _classify_memory_type(filename: str) -> str:
            name = filename.lower()
            if name == "memory.md":
                return "memory_index"
            if name.startswith("build"):
                return "build_state"
            if name.startswith("feedback_"):
                return "feedback_rule"
            if name.startswith("project_"):
                return "project_context"
            if name.startswith("user_"):
                return "user_profile"
            if name.startswith("reference_"):
                return "reference_pointer"
            return "cc_memory_file"

        async def _harvest_and_store() -> None:
            try:
                memory_dir = Path.home() / ".claude" / "projects" / cc_project_dir() / "memory"
                items = harvest_auto_memory(memory_dir)
                stored = 0
                skipped = 0
                for item in items:
                    content = item.get("content", "")[:2000]
                    content_hash = hashlib.sha256(content.encode()).hexdigest()[:16]

                    if await observations.exists_by_hash(
                        rt._db,
                        source="auto_memory_harvest",
                        content_hash=content_hash,
                    ):
                        skipped += 1
                        continue

                    obs_type = _classify_memory_type(item.get("file", ""))
                    await observation_writer.write(
                        rt._db,
                        source="auto_memory_harvest",
                        type=obs_type,
                        content=content,
                        priority="low",
                        content_hash=content_hash,
                    )
                    stored += 1
                if items:
                    logger.info(
                        "Harvested %d auto-memory items (%d new, %d dedup-skipped)",
                        len(items),
                        stored,
                        skipped,
                    )
                rt.record_job_success("auto_memory_harvest")
            except Exception as exc:
                rt.record_job_failure("auto_memory_harvest", exc=exc)
                logger.exception("Auto-memory harvest failed")

        rt._learning_scheduler.add_job(
            _harvest_and_store,
            CronTrigger(hour="*/6", minute=15, timezone=user_timezone()),
            id="auto_memory_harvest",
            max_instances=1,
            misfire_grace_time=3600,
        )

        async def _observation_expiry_sweep() -> None:
            try:
                count = await observations.resolve_expired(rt._db)
                stale = await observations.resolve_stale_persistent(rt._db, max_age_days=60)
                rt.record_job_success("observation_expiry_sweep")
                if count or stale:
                    logger.info(
                        "Observation expiry sweep: resolved %d expired, %d stale persistent",
                        count,
                        stale,
                    )
            except Exception as exc:
                rt.record_job_failure("observation_expiry_sweep", exc=exc)
                logger.exception("Observation expiry sweep failed")

        rt._learning_scheduler.add_job(
            _observation_expiry_sweep,
            CronTrigger(hour=2, minute=0, timezone=user_timezone()),
            id="observation_expiry_sweep",
            max_instances=1,
            misfire_grace_time=3600,
        )

        async def _follow_up_retention_sweep() -> None:
            try:
                from genesis.db.crud import follow_ups

                count = await follow_ups.purge_completed(rt._db)
                rt.record_job_success("follow_up_retention_sweep")
                if count:
                    logger.info(
                        "Follow-up retention sweep: purged %d old records",
                        count,
                    )
            except Exception as exc:
                rt.record_job_failure("follow_up_retention_sweep", exc=exc)
                logger.exception("Follow-up retention sweep failed")

        rt._learning_scheduler.add_job(
            _follow_up_retention_sweep,
            CronTrigger(hour=2, minute=30, timezone=user_timezone()),
            id="follow_up_retention_sweep",
            max_instances=1,
            misfire_grace_time=3600,
        )

        async def _inbox_marker_decay_sweep() -> None:
            # Soft-age-out stale inbox WATCH/BOOKMARK attention markers (the
            # tabled lane): status→completed after 60d. Mechanical TTL, so it
            # lives here (learning scheduler), NOT in the ego — the ego has no
            # authority to close a user-curated marker.
            try:
                if rt.paused:
                    return
            except Exception:
                logger.warning(
                    "Pause check failed — skipping inbox marker decay",
                    exc_info=True,
                )
                return
            try:
                from genesis.db.crud import follow_ups

                decayed = await follow_ups.decay_stale_inbox_markers(rt._db)
                rt.record_job_success("inbox_marker_decay")
                if decayed:
                    logger.info(
                        "Inbox marker decay: aged out %d stale attention marker(s)",
                        decayed,
                    )
            except Exception as exc:
                rt.record_job_failure("inbox_marker_decay", exc=exc)
                logger.exception("Inbox marker decay sweep failed")

        rt._learning_scheduler.add_job(
            _inbox_marker_decay_sweep,
            CronTrigger(hour=4, minute=35, timezone=user_timezone()),
            id="inbox_marker_decay",
            max_instances=1,
            misfire_grace_time=3600,
        )

        async def _idea_lane_decay_sweep() -> None:
            # Soft-age-out un-triaged ideas in the surplus-ideation review lane
            # (source='surplus_ideation', kind='idea'): status→completed after
            # 45d, then reaped by the retention sweep. Mechanical TTL, like the
            # inbox marker decay above — the review lane must not grow unbounded.
            try:
                if rt.paused:
                    return
            except Exception:
                logger.warning(
                    "Pause check failed — skipping idea lane decay",
                    exc_info=True,
                )
                return
            try:
                from genesis.db.crud import follow_ups

                decayed = await follow_ups.decay_stale_ideas(rt._db)
                rt.record_job_success("idea_lane_decay")
                if decayed:
                    logger.info(
                        "Idea lane decay: aged out %d un-triaged idea(s)",
                        decayed,
                    )
            except Exception as exc:
                rt.record_job_failure("idea_lane_decay", exc=exc)
                logger.exception("Idea lane decay sweep failed")

        rt._learning_scheduler.add_job(
            _idea_lane_decay_sweep,
            CronTrigger(hour=4, minute=45, timezone=user_timezone()),
            id="idea_lane_decay",
            max_instances=1,
            misfire_grace_time=3600,
        )

        _wire_ledger_escalation_job(rt._learning_scheduler, rt)

        async def _run_recovery() -> None:
            if rt._recovery_orchestrator is not None:
                try:
                    report = await rt._recovery_orchestrator.run_recovery()
                    rt.record_job_success("recovery_orchestrator")
                    if report.embeddings_recovered:
                        logger.info(
                            "Recovery: embeddings=%d dead_letters_pending=%s pending=%d",
                            report.embeddings_recovered,
                            report.dead_letters_pending,
                            report.items_pending,
                        )
                except Exception as exc:
                    rt.record_job_failure("recovery_orchestrator", "recovery failed", exc=exc)
                    logger.exception("Recovery orchestrator failed")

        rt._learning_scheduler.add_job(
            _run_recovery,
            IntervalTrigger(minutes=30),
            id="recovery_orchestrator",
            max_instances=1,
            misfire_grace_time=300,
        )

        async def _validate_keys() -> None:
            if rt._health_data is not None:
                try:
                    await rt._health_data.validate_api_keys()
                    rt.record_job_success("api_key_validation")
                except Exception as exc:
                    rt.record_job_failure("api_key_validation", "validation failed", exc=exc)
                    logger.exception("API key validation failed")

        rt._learning_scheduler.add_job(
            _validate_keys,
            IntervalTrigger(minutes=30),
            id="api_key_validation",
            max_instances=1,
            misfire_grace_time=300,
        )
        from genesis.util.tasks import tracked_task as _tt

        _tt(_validate_keys(), name="initial_api_key_validation")
        # Boot kick: run recovery housekeeping (stuck-processing expiry,
        # pending embeddings) immediately instead of waiting up to 30 min for
        # the first interval fire. The expiry's own 2h age gate still applies
        # to each row.
        _tt(_run_recovery(), name="initial_recovery")

        _wire_dead_letter_expiry_job(rt._learning_scheduler, rt)

        async def _expire_stale_messages() -> None:
            try:
                from genesis.db.crud import message_queue

                now = datetime.now(UTC).isoformat()
                expired = await message_queue.expire_older_than(
                    rt._db,
                    max_age_hours=168,
                    expired_at=now,
                )
                rt.record_job_success("message_queue_expiry")
                if expired:
                    logger.info("Expired %d stale message queue items (>7d)", expired)
            except Exception as exc:
                rt.record_job_failure("message_queue_expiry", exc=exc)
                logger.exception("Message queue expiry failed")

        rt._learning_scheduler.add_job(
            _expire_stale_messages,
            CronTrigger(hour=2, minute=30, timezone=user_timezone()),
            id="message_queue_expiry",
            max_instances=1,
            misfire_grace_time=3600,
        )

        async def _run_entity_adjudication() -> None:
            try:
                if rt.paused:
                    logger.debug("Entity adjudication skipped (Genesis paused)")
                    return
            except Exception:
                logger.warning(
                    "Pause check failed — skipping adjudication as precaution",
                    exc_info=True,
                )
                return
            if rt._db is None or rt._router is None:
                return
            try:
                from genesis.memory import entity_adjudication as _adj
                from genesis.memory.entity_adjudication_config import (
                    effective_mode,
                    knob_int,
                    load_config,
                )

                mode = effective_mode()
                if mode == "off":
                    rt.record_job_success("entity_adjudication_drain")
                    return
                cfg = load_config()
                budget = knob_int(cfg, "drain_budget")
                counts = await _adj.run_adjudication_drain(
                    rt._db, rt._router, mode=mode, budget=budget
                )
                if cfg.get("sweep_enabled", True):
                    await _adj.maybe_run_sweep(
                        rt._db,
                        drain_budget=budget,
                        slice_size=knob_int(cfg, "sweep_slice_size"),
                        enqueue_cap=knob_int(cfg, "sweep_enqueue_cap"),
                    )
                rt.record_job_success("entity_adjudication_drain")
                if counts.get("judged") or counts.get("merged") or counts.get("proposed"):
                    logger.info("entity_adjudication drain (mode=%s): %s", mode, counts)
            except Exception as exc:
                rt.record_job_failure("entity_adjudication_drain", exc=exc)
                logger.exception("entity_adjudication drain failed")

        # CronTrigger (not IntervalTrigger — resets on restart). :25 is a clean
        # minute (:15 process_reaper, :30 procedure_promotion, :45 dead-letter).
        rt._learning_scheduler.add_job(
            _run_entity_adjudication,
            CronTrigger(minute=25),
            id="entity_adjudication_drain",
            max_instances=1,
            misfire_grace_time=600,
        )

        async def _run_procedure_promotion() -> None:
            try:
                from genesis.learning.procedural.promoter import promote_and_demote

                result = await promote_and_demote(rt._db)
                rt.record_job_success("procedure_promotion")
                if any(v > 0 for v in result.values()):
                    logger.info("Procedure promotion: %s", result)
            except Exception as exc:
                rt.record_job_failure("procedure_promotion", exc=exc)
                logger.exception("Procedure promotion failed")
            # Self-healing embedding backfill — independent of promotion so a
            # backfill failure never fails the promotion job. Repairs procedures
            # whose principle_embedding is NULL (transient embed failure at
            # create) so they rejoin the proactive-surfacing pool.
            try:
                from genesis.learning.procedural.promoter import (
                    backfill_missing_embeddings,
                )

                await backfill_missing_embeddings(rt._db)
            except Exception:
                logger.exception("Procedure embedding backfill failed")

        # CronTrigger instead of IntervalTrigger: IntervalTrigger resets its
        # countdown on every server restart, so under frequent restarts the job
        # can keep slipping its hour and never fire (same class of bug that bit
        # user_model_evolution / process_reaper).  Runs at :30 past every hour
        # (:15 is the process_reaper; hour-boundary minutes carry heavier jobs).
        rt._learning_scheduler.add_job(
            _run_procedure_promotion,
            CronTrigger(minute=30),
            id="procedure_promotion",
            max_instances=1,
            misfire_grace_time=600,
        )

        from genesis.memory.user_model import UserModelEvolver

        user_model_evolver = UserModelEvolver(db=rt._db)

        async def _evolve_user_model() -> None:
            try:
                # WS-3 gate-2: collect the ids of deltas accepted THIS run so
                # the identity-write emit below can aggregate their stored
                # origin_class instead of hardcoding first_party.
                accepted_delta_ids: list[str] = []
                result = await user_model_evolver.process_pending_deltas(
                    accepted_ids_out=accepted_delta_ids,
                )
                if result:
                    logger.info(
                        "User model evolved to v%d (%d evidence)",
                        result.version,
                        result.evidence_count,
                    )
                    # USER.md auto-synthesis is PERMANENTLY DISABLED — USER.md
                    # is user-edited only. Instead, synthesize USER_KNOWLEDGE.md
                    # (system-owned cache, safe to overwrite).
                    #
                    # Synthesis path: try call site 11 (LLM narrative via the
                    # router's free chain) first. If that fails (all free
                    # providers exhausted, malformed response), fall back to
                    # the rules-based dict rendering. Either way the file
                    # gets refreshed.
                    identity_loader = getattr(rt, "_identity_loader", None)
                    if identity_loader is None:
                        logger.warning(
                            "identity_loader not available, skipping USER_KNOWLEDGE.md synthesis",
                        )
                    else:
                        narrative: str | None = None
                        if rt._router is not None:
                            try:
                                narrative = await user_model_evolver.synthesize_narrative(
                                    rt._router,
                                    evidence_count=result.evidence_count,
                                )
                            except Exception:
                                logger.exception(
                                    "synthesize_narrative raised — falling "
                                    "back to rules-based rendering",
                                )
                        try:
                            # Capture the pre-image before the loader overwrites it,
                            # then record into the cognitive self-mod ledger so a bad
                            # synthesis can be rolled back (Option B: no loader change).
                            uk_path = identity_loader._dir / "USER_KNOWLEDGE.md"
                            prior_uk = (
                                uk_path.read_text(encoding="utf-8") if uk_path.exists() else None
                            )
                            identity_loader.write_user_knowledge_md(
                                result.model,
                                evidence_count=result.evidence_count,
                                narrative=narrative,
                            )
                            # WS-3 gate-2 (identity): shadow-record the
                            # USER_KNOWLEDGE write with REAL provenance — the
                            # aggregate of the accepted deltas' stored
                            # origin_class (run-level; stamped by the
                            # reflection writers from the session-window
                            # aggregate). External iff ANY contributing delta
                            # is external. NULL/legacy deltas read as
                            # first_party — pre-substrate rows must not
                            # manufacture signal. Counts only, never content.
                            # Gate-2 stays SHADOW: this substrate needs real
                            # bake time before any enforce discussion.
                            from genesis.security import immunity_shadow

                            ext_deltas = 0
                            if accepted_delta_ids:
                                try:
                                    from genesis.db.crud import (
                                        observations as obs_crud,
                                    )

                                    ext_deltas = await obs_crud.count_external_by_ids(
                                        rt._db, accepted_delta_ids
                                    )
                                except Exception:
                                    logger.debug(
                                        "gate-2 delta origin aggregate failed",
                                        exc_info=True,
                                    )
                            await immunity_shadow.record_would_block(
                                gate="identity",
                                source_kind="identity_write",
                                source_ref=("runtime/init/learning.py::_evolve_user_model"),
                                process="server",
                                blockable_count=max(ext_deltas, 1),
                                origin_class=(
                                    "external_untrusted" if ext_deltas else "first_party"
                                ),
                                db=rt._db,
                                detail={
                                    "mode": "narrative" if narrative else "rules",
                                    "evidence_count": result.evidence_count,
                                    "accepted_deltas": len(accepted_delta_ids),
                                    "external_deltas": ext_deltas,
                                },
                            )
                            try:
                                from genesis.learning.cognitive_ledger import (
                                    record_existing,
                                )

                                await record_existing(
                                    rt._db,
                                    actor="user_model_evolution",
                                    path=uk_path,
                                    prior_content=prior_uk,
                                    applied_content=uk_path.read_text(encoding="utf-8"),
                                    summary="USER_KNOWLEDGE synthesis ("
                                    + ("narrative" if narrative else "rules")
                                    + ")",
                                    metadata={
                                        "evidence_count": result.evidence_count,
                                        "mode": "narrative" if narrative else "rules",
                                    },
                                )
                            except Exception:
                                logger.warning(
                                    "cognitive_ledger: USER_KNOWLEDGE record failed "
                                    "(write unaffected)",
                                    exc_info=True,
                                )
                            if narrative:
                                logger.info(
                                    "USER_KNOWLEDGE.md updated via LLM synthesis (call site 11)",
                                )
                            else:
                                logger.info(
                                    "USER_KNOWLEDGE.md updated via rules "
                                    "fallback (no narrative available)",
                                )
                        except Exception:
                            logger.exception("Failed to synthesize USER_KNOWLEDGE.md")
                rt.record_job_success("user_model_evolution")
            except Exception as exc:
                rt.record_job_failure("user_model_evolution", exc=exc)
                logger.exception("User model evolution failed")

        rt._learning_scheduler.add_job(
            _evolve_user_model,
            CronTrigger(
                hour=6, minute=30, timezone=user_timezone()
            ),  # moved from 4:30 to avoid dream cycle window
            id="user_model_evolution",
            max_instances=1,
            misfire_grace_time=3600,
        )

        async def _reap_stale_sessions() -> None:
            if rt._db is None:
                return
            try:
                from genesis.db.crud.session_heartbeats import (
                    cleanup_stale as cleanup_stale_heartbeats,
                )

                # Policy-aware sweep via SessionManager — stale
                # non-foreground 'active' rows → 'expired' (outcome UNKNOWN:
                # the process is gone; it may have crashed or been killed),
                # with session end-hooks fired. Replaces the old crud
                # reap_stale, which relabeled these rows 'completed' and made
                # crashes read as successes in J-9's success rates.
                reaped = 0
                if rt._session_manager is not None:
                    reaped = await rt._session_manager.cleanup_stale(
                        max_idle_minutes=360,
                    )
                cleaned = await cleanup_stale_heartbeats(rt._db)

                # D3 — foreground-session liveness reaper. Isolated in its OWN
                # try/except so a notify/observation failure can NEVER abort the
                # stale-session / heartbeat cleanup above (which is the job's
                # primary contract).
                try:
                    from genesis.cc.foreground_reaper import reap_dark_foreground

                    fg = await reap_dark_foreground(rt)
                    if fg.get("reaped"):
                        logger.info(
                            "Session reaper: checkpointed %d dark foreground "
                            "session(s) (notified=%d, shadow=%d)",
                            fg["reaped"],
                            fg.get("notified", 0),
                            fg.get("shadow", 0),
                        )
                except Exception:
                    logger.warning(
                        "Foreground liveness reaper failed (stale-session cleanup unaffected)",
                        exc_info=True,
                    )

                rt.record_job_success("session_reaper")
                if reaped:
                    logger.info("Session reaper: expired %d stale sessions", reaped)
                if cleaned:
                    logger.info("Session reaper: cleaned %d stale heartbeats", cleaned)
            except Exception as exc:
                rt.record_job_failure("session_reaper", exc=exc)
                logger.exception("Session reaper failed")

        rt._learning_scheduler.add_job(
            _reap_stale_sessions,
            CronTrigger(hour="1,7,13,19", minute=30, timezone=user_timezone()),
            id="session_reaper",
            max_instances=1,
            misfire_grace_time=3600,
        )
        # The dead-pid fast path needs its own frequent cadence: on the
        # 6-hourly session_reaper a dead terminal process would sit 'active'
        # for up to ~6h, voiding the early-evidence path entirely. dead_only
        # keeps this pass to the cheap candidate query + /proc check.
        async def _reap_dead_foreground() -> None:
            try:
                from genesis.cc.foreground_reaper import reap_dark_foreground

                await reap_dark_foreground(rt, dead_only=True)
                rt.record_job_success("session_reaper_dead_pid")
            except Exception as exc:
                rt.record_job_failure("session_reaper_dead_pid", exc=exc)
                logger.warning("Foreground dead-pid sweep failed", exc_info=True)

        from apscheduler.triggers.interval import IntervalTrigger

        from genesis.cc.foreground_reaper_config import knob_int, load_config

        rt._learning_scheduler.add_job(
            _reap_dead_foreground,
            _build_dead_pid_trigger(knob_int(load_config(), "dead_process_minutes")),
            id="session_reaper_dead_pid",
            max_instances=1,
            misfire_grace_time=3600,
        )
        # `session_reaper`'s boot-time sweep kick lives at the END of
        # GenesisRuntime.bootstrap() (not here) — session end-hooks (e.g. the
        # ego's dispatch-outcome tracker) register during LATER init steps,
        # and a sweep fired from learning init would expire orphaned rows
        # before those hooks exist.
        #
        # It kicks `get_job("session_reaper")` SPECIFICALLY, not this job —
        # this comment sat directly under `session_reaper_dead_pid`'s add_job
        # and read as though it covered it. `session_reaper_dead_pid` has no
        # boot kick of its own and needs none: `session_reaper`'s handler
        # calls `reap_dark_foreground(rt)` with `dead_only=False`, which runs
        # the dead-pid fast path too. What a restart costs is this job's
        # dedicated cadence, not the capability.

        async def _refresh_capability_map() -> None:
            if rt._db is None:
                return
            try:
                from genesis.ego.capability_aggregator import refresh_capability_map

                count = await refresh_capability_map(rt._db)
                rt.record_job_success("capability_map_refresh")
                if count:
                    logger.info("Capability map refreshed: %d domains", count)
            except Exception as exc:
                rt.record_job_failure("capability_map_refresh", exc=exc)
                logger.exception("Capability map refresh failed")

        rt._learning_scheduler.add_job(
            _refresh_capability_map,
            CronTrigger(
                hour="9,21", minute=15, timezone=user_timezone()
            ),  # moved from 4:15/16:15 to avoid dream cycle window
            id="capability_map_refresh",
            max_instances=1,
            misfire_grace_time=3600,
        )

        async def _run_outcome_harvest() -> None:
            # Fold existing siloed outcome signals into the outcome_events
            # ledger. DARK: nothing consumes the ledger yet, so this is
            # behaviour-neutral — it only populates a new table. The one-shot
            # backfill (guarded by an ego_state marker) runs once; run() keeps
            # the recent window fresh thereafter.
            if rt._db is None:
                return
            try:
                from genesis.feedback.harvest import OutcomeHarvester

                harvester = OutcomeHarvester(rt._db)
                backfill = await harvester.run_backfill()
                incremental = await harvester.run()
                rt.record_job_success("outcome_harvest")
                if not backfill.get("skipped"):
                    logger.info("Outcome backfill: %s", backfill)
                if any(incremental.values()):
                    logger.info("Outcome harvest: %s", incremental)
            except Exception as exc:
                rt.record_job_failure("outcome_harvest", exc=exc)
                logger.exception("Outcome harvest failed")

        rt._learning_scheduler.add_job(
            _run_outcome_harvest,
            # 30 min before capability_map_refresh (9:15/21:15) in CLOCK time —
            # APScheduler fires by trigger time, not registration order — so the
            # map step (a future PR) reads a fresh harvest. Avoids the loaded
            # 0-6h windows (calibration, reapers, dream cycle, user-model).
            CronTrigger(hour="8,20", minute=45, timezone=user_timezone()),
            id="outcome_harvest",
            max_instances=1,
            misfire_grace_time=3600,
        )

        async def _run_ego_calibration() -> None:
            # Compute the ego's confidence calibration from the Outcome Bus T1
            # rows and snapshot it (ECE-over-time trend). Writes
            # ego_calibration_snapshots, which the genesis ego's context builder
            # (_confidence_calibration_section) reads back and injects each cycle
            # (gated on calibration_injection_enabled). Runs 15 min after
            # outcome_harvest
            # (8:45/20:45) so it reads a fresh harvest, 15 min before
            # capability_map_refresh (9:15/21:15) — a clean WAL gap.
            if rt._db is None:
                return
            try:
                from genesis.feedback.calibration import compute_ego_calibration

                snap = await compute_ego_calibration(rt._db)
                rt.record_job_success("ego_calibration")
                if snap is not None:
                    logger.info(
                        "Ego calibration: ECE=%.4f n=%d%s",
                        snap["ece"],
                        snap["sample_count"],
                        " (low-confidence)" if snap["low_confidence"] else "",
                    )
            except Exception as exc:
                rt.record_job_failure("ego_calibration", exc=exc)
                logger.exception("Ego calibration failed")

        rt._learning_scheduler.add_job(
            _run_ego_calibration,
            CronTrigger(hour="9,21", minute=0, timezone=user_timezone()),
            id="ego_calibration",
            max_instances=1,
            misfire_grace_time=3600,
        )

        async def _run_ledger_grader() -> None:
            # WS-2 P2: mechanically grade open predictions past their deadline.
            # Reads evidence straight off state tables (outreach_history,
            # task_states, job_run_events, build_candidates, ego_proposals) —
            # ZERO LLM calls. A second daily pass keeps same-day (24h) task
            # deadlines from waiting overnight; cheap when nothing is due.
            if rt._db is None:
                return
            import os

            if os.environ.get("GENESIS_LEDGER_GRADER_DISABLED") == "1":
                return
            try:
                from genesis.ledger.grader import grade_due_predictions

                # Pass the autonomy manager for the P2b earn-back feed; its mode
                # (off/shadow/live, default shadow) is read live per pass from
                # the ws2_ledger settings domain inside the grader.
                report = await grade_due_predictions(
                    rt._db, autonomy_manager=getattr(rt, "_autonomy_manager", None)
                )
                rt.record_job_success("ledger_grader")
                if report.scanned:
                    logger.info("Ledger grader: %s", report.summary())
            except Exception as exc:
                rt.record_job_failure("ledger_grader", exc=exc)
                logger.exception("Ledger grader failed")

        rt._learning_scheduler.add_job(
            _run_ledger_grader,
            CronTrigger(hour="6,18", minute=15, timezone=user_timezone()),
            id="ledger_grader",
            max_instances=1,
            misfire_grace_time=3600,
        )

        # WS-2 B5 substrate: re-sync DB-backed learned knobs from the knob
        # file at startup (file = source of truth; a fresh/restored DB
        # re-converges here). Best-effort — never blocks learning init; no-op
        # while the overlay has no entries (v1 propose-only, nothing writes
        # autonomously).
        if rt._db is not None:
            try:
                from genesis.ledger.learned_knobs import apply_learned_knobs_to_db

                await apply_learned_knobs_to_db(rt._db)
            except Exception:
                logger.warning("learned-knob startup apply failed", exc_info=True)

        async def _reap_activity_log() -> None:
            if rt._activity_tracker is None:
                return
            try:
                reaped = await rt._activity_tracker.reap_old_records()
                rt.record_job_success("activity_log_reaper")
                if reaped:
                    logger.info("Activity log reaper: deleted %d old records", reaped)
            except Exception as exc:
                rt.record_job_failure("activity_log_reaper", exc=exc)
                logger.exception("Activity log reaper failed")

        rt._learning_scheduler.add_job(
            _reap_activity_log,
            CronTrigger(hour="2,8,14,20", minute=0, timezone=user_timezone()),
            id="activity_log_reaper",
            max_instances=1,
            misfire_grace_time=3600,
        )

        async def _ingest_cc_spans() -> None:
            """Drain CC-tool span flat-files into otel_spans (tracing backbone)."""
            if rt._db is None:
                return
            try:
                from genesis.observability.span_ingest import ingest_pending_spans

                n = await ingest_pending_spans(rt._db)
                rt.record_job_success("cc_span_ingest")
                if n:
                    logger.debug("CC span ingest: %d spans", n)
            except Exception as exc:
                rt.record_job_failure("cc_span_ingest", exc=exc)
                logger.exception("CC span ingest failed")

        # Frequent (every 2 min) so dispatched-session tool spans land in the
        # trace shortly after the session runs. minute-cron survives restart
        # (no IntervalTrigger reset trap). No-op cost when idle (empty dir).
        rt._learning_scheduler.add_job(
            _ingest_cc_spans,
            CronTrigger(minute="*/2"),
            id="cc_span_ingest",
            max_instances=1,
            misfire_grace_time=60,
        )

        async def _prune_otel_spans() -> None:
            """Retention: delete spans older than config retention_days."""
            if rt._span_writer is None:
                return
            try:
                from genesis.observability.span_config import load_spans_config

                _, retention_days = load_spans_config()
                removed = await rt._span_writer.prune(older_than_days=retention_days)
                rt.record_job_success("otel_span_prune")
                if removed:
                    logger.info("otel_spans prune: removed %d old spans", removed)
            except Exception as exc:
                rt.record_job_failure("otel_span_prune", exc=exc)
                logger.exception("otel_spans prune failed")

        rt._learning_scheduler.add_job(
            _prune_otel_spans,
            CronTrigger(hour=4, minute=30, timezone=user_timezone()),
            id="otel_span_prune",
            max_instances=1,
            misfire_grace_time=3600,
        )

        # genesis.db drip-table retention (restart-safe CronTrigger; extracted to a
        # testable seam so the registration is covered, not just the crud prunes).
        _wire_drip_retention_jobs(rt._learning_scheduler, rt)

        # Shared-connection discard counts: 10-minute flush to their table (#4511).
        _wire_write_count_jobs(rt._learning_scheduler, rt)

        # Memory integrity Phase 0 — read-only consistency check + recall-health
        # probe (off-peak CronTrigger; mode-gated, self-persisting).
        from genesis.runtime.init.memory_integrity import _wire_memory_integrity_jobs

        _wire_memory_integrity_jobs(rt._learning_scheduler, rt)

        # /resume done-marker morning sweep (mode-gated; off by default).
        from genesis.runtime.init.resume_marker import _wire_resume_marker_job

        _wire_resume_marker_job(rt._learning_scheduler, rt)

        # NOTE: the daily deep `git fsck --full` (F.1) is NOT wired here. It runs
        # from the awareness loop (`_check_git_health_deep`) on a ~daily guard so
        # it survives a router-degraded startup that skips this learning init.

        # Process reaper (leaked opencode/browser by age; claude by IDLE
        # policy — activity markers + live-terminal gate, dry-run→auto-arm).
        # Extracted to a testable seam; see process_reaper.py.
        _wire_process_reaper(rt._learning_scheduler, rt)

        # Hourly census of memory-server processes: when the FalkorDB cutover
        # clock may start (see memory/graph_census.py).
        from genesis.memory.graph_census import _wire_graph_census

        _wire_graph_census(rt._learning_scheduler, rt)

        # Rate-limit resume engine (re-dispatch parked CC work at reset; gated
        # per-tick by cc_rate_limit_resume mode). Testable seam; CronTrigger */10.
        _wire_rate_limit_resume(rt._learning_scheduler, rt)

        # ── Skill evolution pipeline (weekly backup trigger) ────────────────
        async def _run_skill_evolution() -> None:
            try:
                from genesis.learning.skills.pipeline import SkillEvolutionPipeline

                outreach_fn = None
                outreach_pipeline = getattr(rt, "_outreach_pipeline", None)
                if outreach_pipeline is not None:
                    outreach_fn = outreach_pipeline.submit

                pipeline = SkillEvolutionPipeline(
                    db=rt._db,
                    router=rt._router,
                    outreach_fn=outreach_fn,
                )
                result = await pipeline.run()
                if result["proposed"] > 0 or result["applied"] > 0:
                    logger.info("Skill evolution completed: %s", result)
                rt.record_job_success("skill_evolution")
            except Exception as exc:
                rt.record_job_failure("skill_evolution", exc=exc)
                logger.exception("Skill evolution pipeline failed")

        rt._learning_scheduler.add_job(
            _run_skill_evolution,
            CronTrigger(
                day_of_week="sat", hour=4, minute=0, timezone=user_timezone()
            ),  # moved off Sunday to avoid dream cycle
            id="skill_evolution",
            max_instances=1,
            misfire_grace_time=3600,
        )

        # J-9 eval weekly aggregation (Sundays 7am — after dream cycle clears).
        # Hard dep on 7-day rolling window — must stay Sunday.
        async def _run_j9_eval_aggregation():
            try:
                from genesis.eval.j9_aggregator import run_weekly_aggregation

                results = await run_weekly_aggregation(rt._db)
                dims_computed = len(results)
                logger.info("J9 weekly aggregation: %d dimensions computed", dims_computed)
                # Close the J-9 loop: a subsystem-grade regression becomes a
                # control path — a BLOCKER alert + a human-gated proposal. Wrapped
                # so a surfacing failure never fails the aggregation job.
                try:
                    from genesis.eval.regression_alert import (
                        check_and_alert_regressions,
                    )

                    regressions = await check_and_alert_regressions(
                        rt._db,
                        getattr(rt, "_outreach_pipeline", None),
                    )
                    if regressions:
                        logger.info(
                            "J9 regression check surfaced %d regression(s)",
                            len(regressions),
                        )
                except Exception:
                    logger.warning("J9 regression check failed", exc_info=True)
                rt.record_job_success("j9_eval_aggregation")
            except Exception as exc:
                rt.record_job_failure("j9_eval_aggregation", exc=exc)
                logger.exception("J9 weekly aggregation failed")

        rt._learning_scheduler.add_job(
            _run_j9_eval_aggregation,
            CronTrigger(
                day_of_week="sun", hour=7, minute=30, timezone=user_timezone()
            ),  # :30 to avoid schedule_analytical at 7:00
            id="j9_eval_aggregation",
            max_instances=1,
            misfire_grace_time=3600,
        )

        # PR-review findings harvest (Sundays 6:45am — 45 min BEFORE the
        # 07:30 j9_eval_aggregation reads the pr_review_findings rows, and
        # in the SAME timezone so the ordering can't invert across DST).
        async def _run_pr_review_harvest():
            try:
                from genesis.eval.pr_review_harvest import (
                    harvest_pr_review_findings,
                )

                summary = await harvest_pr_review_findings(rt._db)
                if summary.get("error"):
                    # Error-dict return (repo-resolve / pr-list failure):
                    # the harvest didn't raise, but the job did no work —
                    # surface it as a job failure, not a false green.
                    raise RuntimeError(str(summary["error"]))
                logger.info(
                    "PR review harvest: %d PRs, %d findings, %d errors",
                    summary.get("prs_seen", 0),
                    summary.get("findings_total", 0),
                    len(summary.get("errors") or []),
                )
                rt.record_job_success("pr_review_harvest")
            except Exception as exc:
                rt.record_job_failure("pr_review_harvest", exc=exc)
                logger.exception("PR review harvest failed")

        rt._learning_scheduler.add_job(
            _run_pr_review_harvest,
            CronTrigger(day_of_week="sun", hour=6, minute=45, timezone=user_timezone()),
            id="pr_review_harvest",
            max_instances=1,
            misfire_grace_time=3600,
        )

        # Model-roster gauntlet (weekly, Sat 5am). Validates each runnable roster
        # member can still drive CC through a coding fix-loop; a PASS->FAIL
        # regression surfaces an advisory BLOCKER alert + human-gated proposal
        # (NEVER auto-removes a model). OFF by default (spends inference on paid
        # peers) — gated on roster `gauntlet.scheduled`; manual CLI always works.
        async def _run_model_gauntlet() -> None:
            try:
                if rt.paused:
                    logger.debug("Model gauntlet skipped (Genesis paused)")
                    return
            except Exception:
                logger.warning("Pause check failed — skipping model gauntlet", exc_info=True)
                return
            try:
                from genesis.cc.roster import RosterError, load_roster
                from genesis.eval.gauntlet import GauntletBusyError, run_gauntlet
                from genesis.eval.gauntlet_regression import check_gauntlet_regression
                from genesis.eval.types import EvalTrigger

                roster_cfg = load_roster()
                if not (roster_cfg.get("gauntlet") or {}).get("scheduled", False):
                    logger.debug("Model gauntlet: scheduled auto-run disabled")
                    rt.record_job_success("model_gauntlet")
                    return

                models = list((roster_cfg.get("models") or {}).keys())
                ran = 0
                for model in models:
                    try:
                        summary = await run_gauntlet(
                            model,
                            db=rt._db,
                            trigger=EvalTrigger.SCHEDULE,
                        )
                    except RosterError:
                        logger.info(
                            "gauntlet: %s not runnable (unconfigured/keyless) — skipping",
                            model,
                        )
                        continue
                    except GauntletBusyError:
                        logger.info("gauntlet: %s already running — skipping", model)
                        continue
                    ran += 1
                    try:
                        await check_gauntlet_regression(
                            rt._db,
                            summary,
                            getattr(rt, "_outreach_pipeline", None),
                        )
                    except Exception:
                        logger.warning(
                            "gauntlet regression check failed for %s",
                            model,
                            exc_info=True,
                        )
                logger.info("Model gauntlet: ran %d/%d roster model(s)", ran, len(models))
                rt.record_job_success("model_gauntlet")
            except Exception as exc:
                rt.record_job_failure("model_gauntlet", exc=exc)
                logger.exception("Model gauntlet job failed")

        rt._learning_scheduler.add_job(
            _run_model_gauntlet,
            CronTrigger(day_of_week="sat", hour=5, minute=0, timezone=user_timezone()),
            id="model_gauntlet",
            max_instances=1,
            misfire_grace_time=3600,
        )

        rt._learning_scheduler.start()
        logger.info("Genesis learning scheduler started")

    except ImportError:
        logger.warning("genesis.learning not available")
    except Exception as exc:
        logger.exception("Failed to initialize learning")
        from genesis.runtime._degradation import record_init_degradation

        await record_init_degradation(
            rt._db, rt._event_bus, "learning", "learning_scheduler", str(exc), severity="error"
        )
