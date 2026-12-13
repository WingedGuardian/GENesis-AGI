"""Read an interrupted per-contract screen without releasing its liability."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from . import accounting, lineage, screen_history, screen_plan, screen_prior
from .evidence import Campaign, Incomplete, canonical, digest, load_json


@dataclass(frozen=True)
class Archive:
    plan: dict
    report: dict
    states: dict
    dispatched: dict
    quarantine: tuple[str, str]
    charges_and_reserves: Decimal
    generations: frozenset
    inputs: tuple

    def check(self, *, final=False):
        for item in self.inputs:
            item.check(final=final)

    @property
    def successor_root(self):
        root = Path(self.plan["root"])
        return root.with_name(root.name + "-continuation")


def record(plan, report, exit_code):
    """The saved `screen-report --record` result that `read` accepts as its report reference."""
    return {"plan_sha256": digest(plan), "source_commit": plan["source"]["source_commit"],
            "exit_code": exit_code, "report": report}


def _freeze(stack, references):
    return {name: stack.enter_context(lineage.Frozen(ref["path"], ref["sha256"]))
            for name, ref in references.items()}


def _events(path, evidence):
    if evidence.path != path / "answers.jsonl":
        raise Incomplete("interrupted screen evidence path changed")
    snapshot = Campaign.read(path)
    evidence.check(final=True)
    if snapshot.torn_tail:
        raise Incomplete("interrupted screen has a torn journal")
    return snapshot.lines


def _read_authority(stack, refs):
    if set(refs) != {"plan", "decision", "owner", "report", "children", "quarantine"}:
        raise Incomplete("invalid interrupted screen evidence references")
    inputs = _freeze(stack, {k: refs[k] for k in ("plan", "decision", "owner", "report")})
    plan, decision, result = (load_json(inputs[k].raw) for k in ("plan", "decision", "report"))
    if (set(plan) != screen_plan.KEYS | {"prior_screen", "holdout_offset"}
            or type(plan["version"]) is not int or plan["version"] != 2
            or plan["protocol"] != screen_plan.CONTRACT_PROTOCOL
            or plan["max_new_attempts"] != screen_plan.MAX_NEW_ATTEMPTS
            or plan["holdout_offset"] not in screen_plan.HOLDOUT_OFFSETS
            or set(plan["manifests"]) != set(screen_plan.CANDIDATES)
            or set(refs["children"]) != set(plan["manifests"])):
        raise Incomplete("interrupted screen must use the per-contract protocol")
    screen_plan.verify_consent(plan, decision)
    if (result["plan_sha256"] != digest(plan) or result["source_commit"] != plan["source"]["source_commit"]
            or result["exit_code"] != 2 or result["report"]["status"] != "incomplete"
            or result["report"]["closure"] != "interrupted_or_unsealed"
            or set(result["report"]["arms"]) != set(plan["manifests"])):
        raise Incomplete("interrupted screen report authority changed")
    return plan, result["report"], inputs


def _child(root, evidence, expected, owner_window):
    lines = _events(root, evidence)
    state = accounting.reconstruct(lines)
    if canonical(state.manifest) != canonical(expected):
        raise Incomplete("interrupted screen child manifest changed")
    dispatched = [line for line in lines if line["kind"] == "dispatch"]
    ids = tuple(line["attempt"] for line in dispatched)
    dispatched_ids = set(ids)
    if ids != tuple(row["id"] for row in expected["attempts"] if row["id"] in dispatched_ids):
        raise Incomplete("interrupted screen dispatch order changed")
    # Each contract dispatches its own schedule in order until it is decided, so
    # within a contract the dispatched attempts are a prefix of its schedule.
    for contract in {row["contract"] for row in expected["attempts"]}:
        scheduled = [row["id"] in dispatched_ids for row in expected["attempts"] if row["contract"] == contract]
        if scheduled != sorted(scheduled, reverse=True):
            raise Incomplete("interrupted screen skipped an attempt within a contract")
    if any(row.get("reserved_at") is not None and not row["dispatched"] for row in state.attempts.values()):
        raise Incomplete("interrupted screen has a reservation without dispatch")
    for line in dispatched:
        spec = state.attempts[line["attempt"]]["spec"]
        binding = expected["binding"]["transports"][spec["alias"]]
        fingerprint = spec.get("credential_fingerprint")
        if (not lineage.is_hash(fingerprint) or binding.get("credential_fingerprint") != fingerprint
                or line.get("credential_fingerprint") != fingerprint):
            raise Incomplete("interrupted screen dispatch credential differs from the frozen request")
    timestamps = tuple(datetime.fromisoformat(line["at"]) for line in lines)
    started_at, stopped_at = owner_window
    if (any(date.utcoffset() != timedelta(0) or not started_at <= date <= stopped_at for date in timestamps)
            or timestamps != tuple(sorted(timestamps))):
        raise Incomplete("interrupted screen child events differ from the owner timeline")
    return state, ids, timestamps[1:], (lines[-1]["kind"], lines[-1].get("attempt"))


def _validate_quarantine(state, identity):
    row = state.attempts[identity]
    if (state.blockers != {f"billing:{identity}"} or state.collisions
            or row["spec"]["generation_namespace"] != "openrouter"
            or "cost_basis" in row["spec"] or row["failed"] or row["acknowledged"]
            or len(row["observations"]) != 1 or len(row["receipts"]) != 1):
        raise Incomplete("interrupted screen incident is not isolated to billing")
    spec, receipt = row["spec"], row["receipts"][0]
    if any(receipt.get(key) != spec[target] for key, target in (
        ("attempt", "id"), ("request_hash", "request_hash"), ("model", "model"), ("upstream", "upstream"),
    )):
        raise Incomplete("interrupted screen incident receipt is not bound to the request")
    response_cost, (receipt_cost,) = lineage.gateway_charges(row, state.manifest)
    reserve = accounting.currency(spec["max_charge"])
    difference = accounting.total((response_cost, receipt_cost.copy_negate()))
    if not (0 < difference < Decimal("0.000000001") and response_cost <= reserve == state.reserved):
        raise Incomplete("interrupted screen incident has incompatible charge evidence")


def _read(refs, rendered, prior_generations, stack):
    plan, report, inputs = _read_authority(stack, refs)
    root = Path(plan["root"])
    census = screen_prior.ClosedRoot(root, plan["manifests"])
    lines = _events(root, inputs["owner"])
    owner = {"kind": screen_plan.CONTRACT_PROTOCOL, "plan_hash": digest(plan)}
    # J9 absorbs the transport error and the qualification adapter raises Incomplete.
    # The child evidence below establishes that either stop came from the billing incident.
    if ([line["kind"] for line in lines] != ["manifest", "failure"]
            or lines[0].get("manifest") != owner
            or lines[1].get("error") not in ("LocalFailure", "Incomplete")):
        raise Incomplete("interrupted screen owner did not record an eligible stop")
    owner_window = tuple(datetime.fromisoformat(line["at"]) for line in lines)
    if any(date.utcoffset() != timedelta(0) for date in owner_window) or owner_window[0] > owner_window[1]:
        raise Incomplete("interrupted screen owner timestamps are contradictory")

    quarantine = refs["quarantine"]
    if set(quarantine) != {"alias", "attempt"} or quarantine["alias"] not in plan["manifests"]:
        raise Incomplete("interrupted screen quarantine is missing")
    incident = quarantine["alias"], quarantine["attempt"]
    children = _freeze(stack, refs["children"])
    states, dispatched = {}, {}
    generations = set(prior_generations)
    physical_timeline = []
    final_dispatch = None
    for alias in screen_plan.CANDIDATES:
        manifest = plan["manifests"][alias]
        expected = {**manifest, "binding": {
            **manifest["binding"], "admission": {"plan": rendered},
            "study": {**owner, "alias": alias},
        }}
        state, ids, timestamps, last = _child(root / digest(alias), children[alias], expected, owner_window)
        if alias == incident[0] and last != ("billing", incident[1]):
            raise Incomplete("interrupted screen disputed receipt did not end the child journal")
        states[alias], dispatched[alias] = state, ids
        physical_timeline.extend(timestamps)
        if ids:
            final_dispatch = alias, ids[-1]
        if report["arms"][alias]["attempts"] != len(ids):
            raise Incomplete("interrupted screen dispatch count differs from report")
        verified = 0
        for identity in ids:
            screen_history.claim(generations, state.attempts[identity])
            if (alias, identity) == incident:
                _validate_quarantine(state, identity)
            elif lineage.eligible_row(state, identity, state.manifest) is None:
                raise Incomplete("interrupted screen has another ineligible dispatch")
            else:
                verified += 1
        if alias != incident[0] and (state.blockers or state.collisions or state.reserved):
            raise Incomplete("interrupted screen has another incident")
        if report["arms"][alias]["eligible_prefix"] != verified:
            raise Incomplete("interrupted screen eligible count differs from report")
    if final_dispatch != incident or physical_timeline != sorted(physical_timeline):
        raise Incomplete("interrupted screen quarantine was not the final dispatch")
    charges = accounting.total(amount for state in states.values() for amount in (state.settled, state.reserved))
    archive = Archive(plan, report, states, dispatched, incident, charges,
                      frozenset(generations), (*inputs.values(), *children.values(), census))
    archive.check(final=True)
    return archive


def read(refs, rendered, prior_generations, stack):
    """Retain immutable, audited sources for detached replay by the successor."""
    try:
        return _read(refs, rendered, prior_generations, stack)
    except (KeyError, TypeError, IndexError, OSError, ValueError) as error:
        if isinstance(error, Incomplete):
            raise
        raise Incomplete("invalid interrupted screen evidence") from error
