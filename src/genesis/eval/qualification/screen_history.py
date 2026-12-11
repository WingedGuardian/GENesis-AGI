"""Stream private histories into an expense census and a matched diagnostic baseline."""

from types import SimpleNamespace

from . import (
    accounting,
    continuation,
    execution,
    lineage,
    native,
    native_expense,
    pinned,
    run,
    study_report,
    study_state,
)
from .evidence import Incomplete, canonical

GENERATION_FIELDS = ("generation_id", "body_generation_id", "header_generation_id", "response_generation_id")


def generation_keys(row):
    spec = row["spec"]
    return {
        (spec["generation_namespace"], value)
        for event in row["observations"] + row["receipts"] + row["lookups"]
        if isinstance(event, dict)
        for value in (native_expense.generation_claims(event) if "cost_basis" in spec
                      else [event.get(key) for key in GENERATION_FIELDS])
        if isinstance(value, str) and value.strip()
    }


def claim(generations, row):
    keys = generation_keys(row)
    if generations & keys:
        raise Incomplete("judge screen duplicate generation across attempts")
    generations.update(keys)


async def read(plan, cohort, cases, stack):
    # Preserve full ancestor and sibling obligations without retaining all SDK
    # observations or a descriptor for every physical child at once.
    owners = study_state.Owners(plan["histories"], plan["expense_evidence"])
    stack.callback(owners.close)
    coords = {(c.contract, c.case_id): c.prompt_hash for c in cohort}
    baseline, generations, loaded, stamps, liabilities = {}, set(), set(), [owners], []
    baseline_owners = set()
    baseline_count = 0
    expenses = {}
    for entry in plan["expense_evidence"]:
        key = entry["journal_sha256"], entry["attempt"]
        if key in expenses:
            raise Incomplete("duplicate prior expense evidence")
        expenses[key] = entry
    for reference in plan["histories"]:
        with lineage.History(reference, owners=owners) as history:
            if history.hash in loaded:
                raise Incomplete("duplicate prior journal")
            loaded.add(history.hash)
            state = history._state
            from_baseline = history.owner is not None and history.owner.hash == plan["baseline_owner_plan_sha256"]
            if from_baseline:
                _verify_baseline_ancestry(history, owners, baseline_owners)
                if history.owner.terminal_state != "absent" and not history.closure_safe:
                    raise Incomplete("diagnostic Flash baseline has contradictory closure")
            liabilities.append(accounting.total([state.reserved, state.settled]))
            if state.collisions:
                raise Incomplete("prior generation collision")
            for attempt, row in state.attempts.items():
                claim(generations, row)
                expense = expenses.pop((history.hash, attempt), None)
                if expense:
                    _verify_expense(expense, row, stamps)
                measured = execution.observed_charge(row)
                charges = study_report._observation_charges(row)
                if measured:
                    charges.append(measured[1])
                if any(c is not None and c > accounting.currency(row["spec"]["max_charge"]) for c in charges):
                    raise Incomplete("prior receipt exceeds reservation")
                spec = row["spec"]
                key = spec["contract"], spec["case_id"]
                if (spec["model"] in plan["manifests"] and coords.get(key) == spec["prompt_hash"]
                        and (row["dispatched"] or row["reserved_at"] is not None)):
                    raise Incomplete("judge screen coordinate already acquired or reserved")
                if not from_baseline:
                    continue
                eligible = lineage.eligible_row(state, attempt, history.semantic_manifest)
                if eligible is None or spec["alias"] != native.ALIAS:
                    raise Incomplete("diagnostic Flash baseline population has invalid evidence")
                baseline_count += 1
                if spec["repetition"] != 1 or coords.get(key) != spec["prompt_hash"]:
                    continue
                if key in baseline:
                    raise Incomplete("diagnostic Flash baseline has ambiguous or invalid evidence")
                view = SimpleNamespace(state=state, attempt=state.attempts.__getitem__, ready=history.check)
                binding = history.semantic_manifest["binding"]["transports"][native.ALIAS]
                router = pinned.PinnedRouter(view, alias=native.ALIAS, params=binding["params"], dispatch=False)
                router.bind(spec["contract"], 1, case_id=spec["case_id"])
                grade = await run._case(spec["contract"], cases[key], router, None)
                if grade["error"] or type(grade["prediction"]) is not bool:
                    raise Incomplete("diagnostic Flash baseline lacks a valid grade")
                baseline[key] = grade["prediction"]
            stamps.append(continuation.SourceStamp(history.path, history.hash))
    if expenses or baseline_count != 2250 or set(baseline) != set(coords):
        raise Incomplete("judge screen requires complete baseline and expense associations")
    return [baseline[c.contract, c.case_id] for c in cohort], generations, stamps, accounting.total(liabilities)


def _verify_baseline_ancestry(history, owners, seen):
    if history.owner is None:
        raise Incomplete("diagnostic baseline has no frozen native study owner")
    owner_hash = history.owner.hash
    if owner_hash in seen:
        return
    binding = history.semantic_manifest["binding"]
    envelope = binding.get("session_financial_envelope")
    if (seen or not isinstance(envelope, dict) or not envelope.get("histories")
            or any(canonical(r) not in owners.reference_set for r in envelope["histories"])
            or any(canonical(e) not in owners.expense_set for e in envelope["expense_evidence"])):
        raise Incomplete("judge screen omitted the native baseline owner's historical liabilities")
    seen.add(owner_hash)


def _verify_expense(entry, row, stamps, *, enforce_reservation=True):
    spec = row["spec"]
    with lineage.Frozen(entry["path"], entry["sha256"]) as frozen:
        raw = pinned.financial_json(frozen.raw, (("data", "total_cost"),))
        data = raw["data"]
        if ("error" in raw or "cost_basis" in spec or not row["dispatched"]
                or entry["request_hash"] != spec["request_hash"]
                or entry["generation_id"] != lineage._generation(row)
                or data["id"] != entry["generation_id"]
                or data["model"] != entry["model"] or data["provider_name"] != entry["provider"]
                or entry["model"] != pinned.model_identities(spec)[2]
                or entry["provider"] != spec["receipt_provider"]):
            raise Incomplete("prior expense association changed")
        amount = accounting.currency(data["total_cost"])
        if enforce_reservation and amount > accounting.currency(spec["max_charge"]):
            raise Incomplete("prior expense exceeds reservation")
        costs = [o.get("usage", {}).get("cost") for o in row["observations"]]
        recorded = execution.observed_charge(row)
        if (recorded is not None and recorded[1] != amount
                or any(accounting.currency(c) != amount for c in costs if c is not None)):
            raise Incomplete("prior expenses disagree")
        # A separate GET never releases an existing reservation here.
        stamps.append(continuation.SourceStamp(frozen.path, frozen.hash))
        return amount


def recovered_expenses(entries, states, hashes, stamps, *, conflicts=()):
    if not isinstance(entries, list):
        raise Incomplete("invalid screen expense attachments")
    by_hash = {sha: states[alias] for alias, sha in hashes.items()}
    seen, amounts, above = set(), [], 0
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {
            "journal_sha256", "attempt", "path", "sha256", "request_hash", "generation_id", "model", "provider"
        } or any(not isinstance(v, str) or not v for v in entry.values()):
            raise Incomplete("invalid screen expense attachment")
        key = entry["journal_sha256"], entry["attempt"]
        state = by_hash.get(key[0])
        if key in seen or state is None or key[1] not in state.attempts:
            raise Incomplete("screen expense attachment lacks a unique current attempt")
        seen.add(key)
        row = state.attempts[key[1]]
        if (row["spec"]["generation_namespace"], entry["generation_id"]) in conflicts:
            raise Incomplete("screen expense attachment has conflicting generation ownership")
        amount = _verify_expense(entry, row, stamps, enforce_reservation=False)
        amounts.append(amount)
        above += amount > accounting.currency(row["spec"]["max_charge"])
    return {"verified_attachments": len(amounts), "recorded_charges": str(accounting.total(amounts)),
            "above_allocation": above}
