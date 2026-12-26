"""The dream-cycle pair — weekly clustering plus the daily synthesis drain.

Bodies extracted verbatim from ``SurplusScheduler``; the scheduler keeps both
method names as thin delegates. These jobs read no scheduler state — every
dependency comes from ``GenesisRuntime.instance()`` — so they take no
arguments. The two jobs share the runtime's ``_heavy_workload`` flag and MUST
stay together (see the owner-checked ``finally`` blocks). Function-scope
imports are intentional — they are both the tests' patch-target seam and the
import-cycle breaker; do not hoist them to module top.
"""

from __future__ import annotations

import contextlib
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

logger = logging.getLogger(__name__)


_SUMMARY_CAP = 500

# The longest the weekly run keeps its restart protection (#6092). Measured on a
# live install: a complete run is projected at about 106 minutes and has grown
# about 2 minutes a week, so 6 hours leaves years of headroom while bounding how
# long a slow or failing run keeps the watchdog and Sentinel waiting (owner
# ruling, 2026-12-25). A run past it keeps going; it is only no longer protected.
_WEEKLY_PROTECTION_CEILING = timedelta(hours=6)


def _weekly_outcome(report: dict[str, Any]) -> tuple[str, str]:
    """Summarize phase errors without repeating item IDs or report payloads.

    A phase that raised carries the error string it put in the report (#5285),
    so the job record says why after the log has rotated. Every failed phase
    stays named within the cap: the error texts share equally what is left of
    the cap once each is rendered empty, and a phase with no room or no text
    renders ``(failed)``.
    """
    if "aborted" in report:
        return "aborted", str(report["aborted"])[:_SUMMARY_CAP]
    failures: dict[str, str | None] = {}
    texts: dict[str, str] = {}
    for entry in report.get("errors", ()):
        failures[entry["phase"]] = None
        texts.setdefault(entry["phase"], str(entry.get("error") or ""))
    skipped = {}
    for phase in (
        "clustering", "cross_wing", "link_repair",
        "entity_resolution", "orphan_detection", "centrality",
    ):
        detail = report.get(phase, {})
        if "not_applicable" in detail:
            # Nothing to score on this install: not a failure, but still named.
            # Its own key: entity resolution's "skipped" is a count, not a skip.
            skipped[phase] = f"skipped: {detail['not_applicable']}"
        elif "error" in detail:
            failures[phase] = None
            texts.setdefault(phase, str(detail.get("error") or ""))
        else:
            item_failures = len(detail.get("errors", ())) + sum(detail.get("failure_counts", {}).values())
            if item_failures:
                failures[phase] = f"{item_failures} item error(s)"

    def render(shown: dict[str, str]) -> str:
        named = {
            phase: count if count is not None
            else ("failed" if phase not in shown else f"failed: {shown[phase]}")
            for phase, count in failures.items()
        }
        named.update(skipped)
        return ", ".join(f"{phase} ({reason})" for phase, reason in named.items())

    # A phase rendered as skipped shows no error text, so it takes no share.
    texted = [
        phase for phase, count in failures.items()
        if count is None and texts.get(phase) and phase not in skipped
    ]
    share = 0
    if texted:
        share = max(0, _SUMMARY_CAP - len(render(dict.fromkeys(texted, "")))) // len(texted)
    shown = {phase: texts[phase][:share] for phase in texted} if share > 0 else {}
    return ("partial" if failures else "complete"), render(shown)[:_SUMMARY_CAP]


async def run_dream_cycle() -> None:
    """Run the WEEKLY dream-cycle clustering pass (Sunday 4am).

    Scans + clusters episodic memory, runs the additive link/centrality
    layer, and persists the value-ranked synthesis worklist that
    ``run_dream_synthesis_drain`` consumes daily. Destructive phases
    (entity resolution, link repair) are dry-run by default — set the
    ``GENESIS_DREAM_CYCLE_LIVE=1`` environment variable (there is NO
    config-file key for this) after reviewing dry-run reports.
    """
    try:
        from genesis.runtime import GenesisRuntime

        if GenesisRuntime.instance().paused:
            logger.debug("Dream cycle skipped (Genesis paused)")
            return
    except Exception:
        logger.warning("Pause check failed — skipping dream cycle", exc_info=True)
        return

    # Record start so crashes mid-execution are visible in job_health.
    # The June 1 crash left last_run at May 17 because neither
    # record_job_success nor record_job_failure was reached.
    try:
        from genesis.runtime import GenesisRuntime

        GenesisRuntime.instance().record_job_start("dream_cycle")
    except Exception:
        pass  # Don't let health tracking prevent the actual job

    try:
        from genesis.memory import dream_cycle
        from genesis.runtime import GenesisRuntime

        rt = GenesisRuntime.instance()
        store = rt.memory_store
        if rt.db is None or store is None or rt.router is None:
            logger.warning("Dream cycle aborted — missing runtime dependencies")
            rt.record_job_failure("dream_cycle", error="aborted: missing runtime dependencies")
            return

        # MemoryStore always holds the QdrantClient it was constructed with.
        qdrant = store.qdrant_client
        if qdrant is None:
            logger.warning("Dream cycle aborted — MemoryStore has no Qdrant client")
            rt.record_job_failure("dream_cycle", error="aborted: missing Qdrant client")
            return

        # Signal heavy workload so Sentinel and watchdog defer restarts.
        flag_set_at = datetime.now(UTC)
        rt._heavy_workload = "dream_cycle"
        rt._heavy_workload_since = flag_set_at
        protection_until = flag_set_at + _WEEKLY_PROTECTION_CEILING
        warned: set[str] = set()
        renewals: list[datetime] = []

        def renew_flag() -> None:
            # The run calls this after each chunk whose searches mostly answered,
            # so the flag outlives the two-hour expiry while the run is working,
            # and never past the ceiling (#6092).
            if datetime.now(UTC) >= protection_until:
                if "ceiling" not in warned:
                    warned.add("ceiling")
                    logger.warning(
                        "Dream cycle passed its %s restart-protection ceiling; "
                        "progress no longer renews the heavy-workload flag",
                        _WEEKLY_PROTECTION_CEILING,
                    )
                return
            try:
                rt.renew_heavy_workload("dream_cycle", until=protection_until)
                if rt.heavy_workload == "dream_cycle":
                    renewals.append(datetime.now(UTC))
            except Exception:
                if "error" not in warned:
                    warned.add("error")
                    logger.warning(
                        "Dream cycle could not renew its heavy-workload flag", exc_info=True,
                    )

        # Default dry-run until user enables live mode.
        # Set GENESIS_DREAM_CYCLE_LIVE=1 to enable actual merges.
        import os

        dry_run = os.environ.get("GENESIS_DREAM_CYCLE_LIVE", "") not in ("1", "true")

        report = await dream_cycle.run(
            qdrant=qdrant,
            db=rt.db,
            router=rt.router,
            store=store,
            dry_run=dry_run,
            progress=renew_flag,
        )
        # How the run's restart protection went, kept in the report and the
        # observation: a working renewal shows a recent last renewal even on a
        # run too short to need it.
        ended_at = datetime.now(UTC)
        protection = (
            f"restart protection renewed {len(renewals)} times, last "
            f"{(ended_at - renewals[-1]).total_seconds():.0f}s before the end"
            if renewals else "restart protection never renewed"
        )
        if ended_at >= protection_until:
            protection += " (its ceiling was reached)"
        report["restart_protection"] = protection
        outcome, detail = _weekly_outcome(report)
        report["outcome"] = outcome
        enqueued = report.get("worklist_enqueued", 0)
        worklist = (
            "worklist publication error, " if enqueued is None
            else f"{enqueued} enqueued for daily drain, "
        )
        if enqueued is not None and report.get("worklist_partial"):
            worklist += "partial worklist published, "

        # Write observation with the report
        try:
            import uuid as _uuid  # noqa: PLC0415

            from genesis.db.crud import observations as obs_crud

            await obs_crud.create(
                rt.db,
                id=str(_uuid.uuid4()),
                source="dream_cycle",
                type="dream_cycle_report",
                content=(
                    f"Dream cycle {'DRY RUN' if dry_run else 'LIVE'} "
                    f"(weekly clustering, {outcome}): "
                    f"{report.get('clusters_found', 0)} clusters found, "
                    f"{worklist}"
                    f"{'prior worklist kept, ' if report.get('worklist_preserved') else ''}"
                    f"{report.get('oversize_flagged', 0)} oversize flagged, "
                    f"{report.get('shield', {}).get('members_shielded', 0)} "
                    f"members shielded, "
                    f"{protection}, "
                    f"{detail or 'no phase failures'}"
                ),
                priority="low",
                created_at=datetime.now(UTC).isoformat(),
            )
        except Exception:
            pass

        logger.info("Dream cycle %s: %s", outcome, report)
        with contextlib.suppress(Exception):
            if outcome == "complete":
                rt.record_job_success("dream_cycle")
            else:
                # A partial week (phase or item errors) is not fixed by re-running
                # the whole cycle: it still counts as a failure, but never
                # triggers the consecutive-failure retry.
                rt.record_job_failure(
                    "dream_cycle", error=f"{outcome}: {detail}", retry=outcome != "partial"
                )
    except Exception as exc:
        logger.exception("Dream cycle failed: %s", exc)
        try:
            from genesis.runtime import GenesisRuntime

            GenesisRuntime.instance().record_job_failure(
                "dream_cycle",
                exc=exc,
            )
        except Exception as rec_err:
            logger.error(
                "Failed to record dream_cycle failure: %s (original error: %s)",
                rec_err,
                exc,
            )
    finally:
        # Always clear heavy workload flag, even on failure — but ONLY if
        # this job set it: an early return above fires before the flag is
        # set, and an unconditional clear would clobber a flag held by the
        # daily synthesis drain (the two dream jobs share the flag).
        # Use the captured `rt` reference from the try block above —
        # re-looking up GenesisRuntime.instance() here introduces a
        # second failure mode during shutdown races.  If `rt` is
        # unbound (import/lookup failed), NameError is caught below.
        try:
            if rt._heavy_workload == "dream_cycle":
                rt._heavy_workload = None
                rt._heavy_workload_since = None
        except Exception:
            pass


async def run_dream_synthesis_drain() -> None:
    """Drain a bounded, value-ranked slice of the dream-cycle synthesis
    worklist (DAILY 8am — the weekly clustering job persists the worklist).

    SHADOW mode: exercises the full queue + rehydration lifecycle but makes
    no LLM calls and no memory mutations, reporting what it WOULD merge.
    The live flip (honoring ``GENESIS_DREAM_CYCLE_LIVE``) is a separate,
    user-gated change (T2-D PR2).
    """
    try:
        from genesis.runtime import GenesisRuntime

        rt = GenesisRuntime.instance()
        if rt.paused:
            logger.debug("Dream synthesis drain skipped (Genesis paused)")
            return
        if rt.heavy_workload:
            # Weekly clustering (or another batch job) still running —
            # don't overlap; today's slice re-surfaces tomorrow.
            logger.info(
                "Dream synthesis drain skipped — heavy workload active (%s)",
                rt.heavy_workload,
            )
            return
        # Dependency checks BEFORE record_job_start — a skip on a
        # misconfigured deploy must not leave the job perpetually
        # "started" in job_health (masks real stuck-job detection).
        store = rt.memory_store
        if rt.db is None or store is None or rt.router is None:
            logger.warning("Dream synthesis drain skipped — missing runtime dependencies")
            return
        qdrant = store.qdrant_client
        if qdrant is None:
            logger.warning("Dream synthesis drain skipped — MemoryStore has no Qdrant client")
            return
    except Exception:
        logger.warning(
            "Pause check failed — skipping dream synthesis drain",
            exc_info=True,
        )
        return

    with contextlib.suppress(Exception):
        GenesisRuntime.instance().record_job_start("dream_synthesis_drain")

    try:
        from genesis.memory import dream_cycle

        rt._heavy_workload = "dream_synthesis_drain"
        rt._heavy_workload_since = datetime.now(UTC)

        # SHADOW hardwired: the live flip is a separate user-gated change.
        report = await dream_cycle.run_synthesis_drain(
            qdrant=qdrant,
            db=rt.db,
            router=rt.router,
            store=store,
            dry_run=True,
        )

        try:
            import uuid as _uuid  # noqa: PLC0415

            from genesis.db.crud import observations as obs_crud

            await obs_crud.create(
                rt.db,
                id=str(_uuid.uuid4()),
                source="dream_cycle",
                type="dream_synthesis_drain_report",
                content=(
                    f"Dream synthesis drain "
                    f"{'SHADOW' if report.get('dry_run') else 'LIVE'}: "
                    f"{report.get('drained', 0)} drained, "
                    f"{report.get('would_merge', 0)} would merge, "
                    f"{report.get('stale_skipped', 0)} stale, "
                    f"{report.get('shield_members_skipped', 0)} members shielded, "
                    f"{report.get('shield_skipped', 0)} shield-skipped, "
                    f"{report.get('shield_missing_thresholds', 0)} missing-thresholds, "
                    f"{len(report.get('errors', []))} errors"
                ),
                priority="low",
                created_at=datetime.now(UTC).isoformat(),
            )
        except Exception:
            pass

        logger.info("Dream synthesis drain complete: %s", report)
        with contextlib.suppress(Exception):
            GenesisRuntime.instance().record_job_success("dream_synthesis_drain")
    except Exception as exc:
        logger.exception("Dream synthesis drain failed: %s", exc)
        try:
            from genesis.runtime import GenesisRuntime

            GenesisRuntime.instance().record_job_failure(
                "dream_synthesis_drain",
                exc=exc,
            )
        except Exception as rec_err:
            logger.error(
                "Failed to record dream_synthesis_drain failure: %s (original error: %s)",
                rec_err,
                exc,
            )
    finally:
        # Clear only if this job set the flag (see run_dream_cycle note).
        try:
            if rt._heavy_workload == "dream_synthesis_drain":
                rt._heavy_workload = None
                rt._heavy_workload_since = None
        except Exception:
            pass
