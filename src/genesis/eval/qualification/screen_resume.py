"""Recover graded progress and bound the undispatched part of a stopped screen."""

import copy
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from . import accounting, pinned, run, screen_interrupted, screen_plan, screen_progress
from .evidence import Incomplete, canonical, digest


@dataclass(frozen=True)
class Resume:
    progress: dict
    schedule: dict
    inherited_counts: dict
    quarantine: tuple[str, str]
    allocation: Decimal

    def fresh(self, alias):
        return copy.deepcopy(self.progress[alias])

    def evidence(self):
        model, contract = self.quarantine
        return {"retained_verified_attempts": self.inherited_counts, "quarantined_model": model,
                "quarantined_contract": contract,
                "eligible_new_attempts": {alias: len(rows) for alias, rows in self.schedule.items()}}


def _wire_authority(manifest):
    """Native tariff source evidence can refresh at identical published rates."""
    manifest = copy.deepcopy(manifest)
    for entry in (*manifest["binding"]["transports"].values(), *manifest["attempts"]):
        if "native_tariff" in entry:
            entry["native_tariff"].pop("pricing_evidence", None)
    return canonical(manifest)


def _validate(plan, archive):
    if Path(plan["root"]) != archive.successor_root:
        raise Incomplete("invalid judge screen successor root")
    for field in ("sample_sha256", "holdout_offset", "baseline_owner_plan_sha256", "histories",
                  "expense_evidence", "prior_screen", "receipt_evidence", "probe_authority"):
        if canonical(plan[field]) != canonical(archive.plan[field]):
            raise Incomplete("judge screen continuation changed the sample or historical authority")
    for alias in plan["manifests"]:
        if _wire_authority(plan["manifests"][alias]) != _wire_authority(archive.plan["manifests"][alias]):
            raise Incomplete("judge screen continuation changed a frozen request or rate")


async def _progress(archive, alias, cohort, baseline, cases, config, params):
    # Re-grade retained physical evidence with the normal offline report path.
    from .screen_acquisition import _report_arm

    progress = screen_progress.ArmProgress(cohort, baseline, independent=True)
    if not archive.dispatched[alias]:
        return progress
    state = archive.states[alias]
    root = Path(archive.plan["root"])
    view = run.ReadView(root / digest(alias))
    archive.check()
    read = SimpleNamespace(state=state, attempt=state.attempts.__getitem__, ready=archive.check)
    adapter = pinned.PinnedRouter(read, alias=alias, params=params[alias], config=config, dispatch=False)
    measured, decisions = await _report_arm(view, state, adapter, progress, cases, set())
    prior = archive.report["arms"][alias]
    if (measured["eligible_prefix"] != prior["eligible_prefix"]
            or canonical(decisions) != canonical(prior["replayed_prefix"])):
        raise Incomplete("judge screen continuation could not reproduce historical grades")
    return progress


async def prepare(plan, cohort, manifests, cases, baseline, config, params, generations, stack):
    rendered = next(iter(manifests.values()))["binding"]["admission"]["plan"]
    archive = screen_interrupted.read(plan["interrupted_screen"], rendered, generations, stack)
    _validate(plan, archive)
    bad_model, bad_id = archive.quarantine
    bad_contract = archive.states[bad_model].attempts[bad_id]["spec"]["contract"]
    progress_by_alias, schedule, counts = {}, {}, {}
    preceding_incident = True
    for alias in screen_plan.CANDIDATES:
        progress = await _progress(archive, alias, cohort, baseline, cases, config, params)
        acquired = set(archive.dispatched[alias])
        if alias == bad_model:
            preceding_incident = False
        if preceding_incident and progress.result()["outcome"] == "pending":
            raise Incomplete("judge screen continued past an unfinished predecessor arm")
        if not preceding_incident and alias != bad_model and acquired:
            raise Incomplete("judge screen dispatched past the quarantined predecessor arm")
        rows = manifests[alias]["attempts"]
        progress.skip_acquired(index for index, row in enumerate(rows) if row["id"] in acquired)
        if alias == bad_model:
            progress.quarantine(bad_contract)
        progress_by_alias[alias] = progress
        schedule[alias] = [row for index, row in enumerate(rows) if progress.pending(index)]
        counts[alias] = len(acquired) - (alias == bad_model)
    allocation = accounting.total(accounting.currency(row["max_charge"])
                                  for rows in schedule.values() for row in rows)
    if sum(map(len, schedule.values())) != plan["max_new_attempts"] or not allocation:
        raise Incomplete("judge screen continuation attempt count differs from approval")
    resume = Resume(progress_by_alias, schedule, counts, (bad_model, bad_contract), allocation)
    archive.check(final=True)
    return resume, archive
