"""Serial one-shot acquisition and read-only evidence reconstruction for the paired screen."""

from collections import Counter
from contextlib import ExitStack, closing
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from . import (
    accounting,
    continuation,
    execution,
    lineage,
    native_expense,
    pinned,
    preflight,
    run,
    screen,
    screen_history,
    screen_plan,
    study_report,
)
from .evidence import (
    Campaign,
    Incomplete,
    canonical,
    check_directory,
    digest,
    load_json,
    sync_directory,
)

ZERO = Decimal(0)
TARGETS = {(screen.CONTRACTS[0], False), (screen.CONTRACTS[1], False), (screen.CONTRACTS[2], True)}


def grade_prefix(cohort, baseline, grades):
    counts = Counter()
    agreements = Counter()
    paired = Counter()
    outcome = "pending"
    if len(baseline) != len(cohort) or len(grades) > len(cohort):
        raise Incomplete("invalid judge screen grade count")
    for case, grade, prior in zip(cohort, grades, baseline, strict=False):
        if outcome != "pending":
            raise Incomplete("judge screen acquired past a decisive stop")
        key = case.contract, case.label
        counts[key] += 1
        if type(grade) is not bool:
            outcome = "invalid_grade"
            continue
        agreements[key] += grade is case.label
        paired[key] += prior is case.label
        if counts[key] - agreements[key] == 2:
            outcome = "eliminated"
    strata = [(contract, label) for contract in screen.CONTRACTS for label in (False, True)]
    if outcome == "pending" and len(grades) == len(cohort):
        survivor = all(agreements[k] >= 4 and agreements[k] >= paired[k] + (k in TARGETS) for k in strata)
        outcome = "survives" if survivor else "eliminated"
    return {"outcome": outcome, "classes": [
        {"contract": k[0], "reference_passed": k[1], "scheduled": screen.CASES_PER_CLASS,
         "observed": counts[k], "correct": agreements[k], "paired_baseline_correct": paired[k]}
        for k in strata
    ]}


def fund(allowance, *amounts):
    if accounting.total(amounts) > allowance:
        raise Incomplete("judge screen combined allowance exceeded")


def checked_states(allowance, inherited, views, *, next_charge=ZERO):
    states = {alias: view.state for alias, view in views.items()}
    report = execution.cost_report(states)
    if (any(state.blockers or state.reserved for state in states.values())
            or report["over_allocation_attempts"] or report["unresolved_attempts"]):
        raise Incomplete("judge screen has unresolved or above-allocation evidence")
    fund(allowance, inherited, next_charge, *(state.settled for state in states.values()))
    return report


async def grade_case(row, case, router):
    router.bind(row["contract"], 1, case_id=row["case_id"])
    grade = await run._case(row["contract"], case, router, None)
    eligible = lineage.eligible_row(router.campaign.state, row["id"], router.manifest)
    if eligible is None:
        raise Incomplete("judge screen retained answer or receipt could not be verified")
    observation, = eligible["observations"]
    if grade["error"] or not usable_answer(observation, router.params[pinned.route(row["contract"])]):
        return None
    return grade["prediction"]


def usable_answer(observation, params):
    raw = load_json(observation["raw_body"])
    choices = raw.get("choices")
    usage = raw.get("usage")
    if (not isinstance(choices, list) or len(choices) != 1
            or not isinstance(choices[0], dict) or not isinstance(usage, dict)):
        return False
    choice = choices[0]
    message = choice.get("message")
    if not isinstance(message, dict):
        return False
    details = usage.get("completion_tokens_details")
    if details is not None and not isinstance(details, dict):
        return False
    completion = usage.get("completion_tokens")
    thinking = (details or {}).get("reasoning_tokens", 0)
    if (observation["finish_reason"] != "stop" or choice.get("finish_reason") != "stop"
            or type(completion) is not int or not 0 <= completion <= params["max_tokens"]
            or type(thinking) is not int or not 0 <= thinking <= completion
            or message.get("refusal") not in (None, "") or message.get("tool_calls") or "error" in raw):
        return False
    return not (params.get("reasoning") == {"enabled": False} and
                (thinking or message.get("reasoning") or message.get("reasoning_content")))


def path_for(root, alias):
    return root / digest(alias)


def _check(inputs, *, final=False):
    for item in inputs:
        item.check(final=final)


class SourceCensus:
    """Stamps protect known files; re-enumerate the checkout at final boundaries."""

    def __init__(self, source, production):
        self.source, self.production = source, production

    def check(self, *, final=False):
        if final and (
            study_report.source_identity() != self.source
            or preflight.production_source_inventory(preflight.production_modules()) != self.production
        ):
            raise Incomplete("judge screen source population changed")


async def _acquire(plan, cohort, manifests, config, params, cases, baseline, generations,
                  inherited, lock_keys, inputs, *, transport=None):
    root = Path(plan["root"])
    allowance = accounting.currency(plan["combined_allowance"])
    seen = set(generations)
    if root.parent.resolve() != root.parent or root.name in ("", ".", ".."):
        raise Incomplete("judge screen requires a canonical study parent")
    check_directory(root.parent)
    with ExitStack() as outer:
        for key in lock_keys:
            outer.enter_context(execution.comparison_lock(key))
        _check(inputs, final=True)
        try:
            root.mkdir(mode=0o700)
        except FileExistsError:
            raise Incomplete("judge screen already launched, never resend") from None
        sync_directory(root.parent)
        with Campaign(root) as owner:
            owner.append("manifest", manifest={"kind": screen_plan.PROTOCOL, "plan_hash": digest(plan)})
            try:
                with ExitStack() as children:
                    journals = {a: children.enter_context(accounting.Journal(path_for(root, a), m))
                                for a, m in manifests.items()}
                    decisions = {}
                    for alias, manifest in manifests.items():
                        predictions = []

                        async def admission(_router, attempt, _info, *, alias=alias):
                            _check(inputs)
                            spec = journals[alias].attempt(attempt)["spec"]
                            checked_states(allowance, inherited, journals,
                                           next_charge=accounting.currency(spec["max_charge"]))

                        adapter = pinned.PinnedRouter(journals[alias], alias=alias, params=params[alias],
                                                       config=config, dispatch=True, transport=transport,
                                                       dispatch_admission=admission, credential_mode="shared_existing")
                        for row in manifest["attempts"]:
                            case = cases[row["contract"], row["case_id"]]
                            predictions.append(await grade_case(row, case, adapter))
                            screen_history.claim(seen, journals[alias].attempt(row["id"]))
                            checked_states(allowance, inherited, journals)
                            verdict = grade_prefix(cohort, baseline, predictions)
                            if verdict["outcome"] != "pending":
                                break
                        decisions[alias] = verdict
                    hashes = {a: continuation.written_hash(j) for a, j in journals.items()}
                    _check(inputs, final=True)
                owner.append("answer", terminal={"children": hashes, "decisions": decisions})
            except BaseException as error:
                try:
                    owner.append("failure", error=type(error).__name__)
                except Exception as append_error:
                    error.add_note("screen failure journal append failed: " + type(append_error).__name__)
                if not isinstance(error, Exception):
                    raise

        return await report(plan, cohort, manifests, config, params, cases, baseline,
                            generations, inherited, inputs)


def _measure(view, verified):
    counts, samples, latency = Counter(), Counter(), []
    fields = ("prompt_tokens", "completion_tokens", "reasoning_tokens")
    times = {(event["attempt"], event["kind"]): event["at"] for event in view.lines
             if event["kind"] in ("dispatch", "observation")}
    for attempt, observation in verified.items():
        raw = load_json(observation["raw_body"])
        usage = raw.get("usage", {})
        details = usage.get("completion_tokens_details") if isinstance(usage, dict) else None
        for field in fields:
            source = details if field == "reasoning_tokens" else usage
            value = source.get(field) if isinstance(source, dict) else None
            if type(value) is int and value >= 0:
                counts[field] += value
                samples[field] += 1
        try:
            start = datetime.fromisoformat(times[attempt, "dispatch"])
            finish = datetime.fromisoformat(times[attempt, "observation"])
            seconds = (finish - start).total_seconds()
        except (KeyError, TypeError, ValueError):
            continue
        if seconds >= 0:
            latency.append(round(seconds, 6))
    return {"observed_upstreams": sorted({o["upstream"] for o in verified.values()}),
            "tokens": {field: {"total": counts[field], "observations": samples[field]}
                       for field in fields}, "dispatch_to_observation_seconds": latency}


async def _report_arm(alias, view, state, config, params, cohort, baseline, cases, conflicts):
    # A later failed attempt must not suppress an earlier verified answer in
    # the read-only report. Require eligibility of each row before grading it.
    read = SimpleNamespace(state=state, attempt=state.attempts.__getitem__, ready=lambda: None)
    adapter = pinned.PinnedRouter(read, alias=alias, params=params[alias], config=config, dispatch=False)
    predictions, verified = [], {}
    dispatched = sum(r["dispatched"] for r in state.attempts.values())
    for row in state.manifest["attempts"][:dispatched]:
        attempt = state.attempts[row["id"]]
        eligible = lineage.eligible_row(state, row["id"], state.manifest)
        if eligible is None or screen_history.generation_keys(attempt) & conflicts:
            break
        verified[row["id"]], = eligible["observations"]
        predictions.append(await grade_case(row, cases[row["contract"], row["case_id"]], adapter))
    verdict = grade_prefix(cohort, baseline, predictions)
    return {"attempts": dispatched, "eligible_prefix": len(verified), **_measure(view, verified)}, verdict


async def report(plan, cohort, manifests, config, params, cases, baseline, generations, inherited, inputs,
                 *, expense_attachments=None):
    """A completed verdict must be reproducible from closed private journals."""
    root = Path(plan["root"])
    generations = set(generations)
    if not root.exists() and not root.is_symlink():
        return {"status": "incomplete", "closure": "unstarted"}
    result = {"status": "incomplete", "scope": "diagnostic judge screen", "baseline_cases": len(baseline),
              "inherited_settled_plus_reserved": str(inherited)}
    try:
        check_directory(root)
        with closing(execution.Input(root / "answers.jsonl", decode=bytes)) as stamp:
            owner_hash = stamp.hash
            owner = Campaign.read(root)
            lines = owner.lines
            stamp.check(final=True)
    except (Incomplete, OSError):
        return {**result, "closure": "unreadable"}
    if (not lines or lines[0]["kind"] != "manifest" or lines[0].get("manifest") !=
            {"kind": screen_plan.PROTOCOL, "plan_hash": digest(plan)}):
        return {**result, "closure": "invalid"}
    names = {digest(a) for a in manifests}
    children = {p.name for p in root.iterdir()} - {"campaign.lock", "answers.jsonl"}
    views, hashes, faults = {}, {}, {}
    with ExitStack() as stack:
        child_inputs = []
        for alias, manifest in manifests.items():
            path = path_for(root, alias)
            if path.name not in children:
                faults[alias] = "missing"
                continue
            try:
                handle = execution.Input(path / "answers.jsonl", decode=bytes)
                stack.callback(handle.close)
                child_inputs.append(handle)
                view = run.ReadView(path)
                handle.check(final=True)
                if canonical(view.state.manifest) != canonical(manifest):
                    raise Incomplete("screen child manifest differs")
            except (Incomplete, OSError):
                faults[alias] = "unreadable"
                continue
            views[alias], hashes[alias] = view, handle.hash
            if view.torn_tail:
                faults[alias] = "torn_tail"
        states = {a: v.state for a, v in views.items()}
        result["financial"] = execution.cost_report(states, prior_generations=generations)
        claims = Counter(key for state in states.values() for row in state.attempts.values()
                         for key in screen_history.generation_keys(row))
        conflicts = generations | {key for key, count in claims.items() if count > 1}
        decisions, arms = {}, {}
        for alias, view in views.items():
            if not any(row["dispatched"] for row in states[alias].attempts.values()):
                arms[alias] = {"attempts": 0, "eligible_prefix": 0}
                continue
            try:
                measurements, verdict = await _report_arm(
                    alias, view, states[alias], config, params, cohort, baseline, cases, conflicts,
                )
                arms[alias] = {**measurements, "replayed_prefix": verdict}
                if (measurements["attempts"] == measurements["eligible_prefix"]
                        and verdict["outcome"] != "pending"):
                    decisions[alias] = verdict
            except (ValueError, OSError, KeyError, TypeError):
                faults[alias] = "replay_failed"
        _check([*inputs, *child_inputs], final=True)
        result["arms"] = arms
        attachment_failed = False
        if expense_attachments is not None:
            try:
                if expense_attachments is False:
                    raise Incomplete("screen expense attachments unreadable")
                stamps = [expense_attachments]
                detached = screen_history.recovered_expenses(
                    expense_attachments.value, states, hashes, stamps, conflicts=conflicts,
                )
                _check(stamps, final=True)
                result["detached_expense_evidence"] = detached
                attachment_failed = bool(detached["above_allocation"])
            except (ValueError, OSError, KeyError, TypeError):
                attachment_failed = True
                result["detached_expense_evidence"] = {"status": "invalid_or_conflicting"}
        if faults:
            return {**result, "closure": "child_incomplete", "child_evidence_issues": faults,
                    "financial_scope": "known journal prefixes, with unknown liability in affected arms"}
        if attachment_failed:
            return {**result, "closure": "expense_evidence_unverified"}
        terminal = lines[-1].get("terminal")
        if (owner.torn_tail or children != names or len(lines) != 2 or lines[1]["kind"] != "answer"
                or not isinstance(terminal, dict) or terminal.get("children") != hashes):
            return {**result, "closure": "interrupted_or_unsealed"}
        try:
            checked_states(accounting.currency(plan["combined_allowance"]), inherited, views)
            if decisions.keys() != manifests.keys() or decisions != terminal.get("decisions"):
                raise Incomplete("judge screen terminal verdict differs from replay")
            with closing(execution.Input(root / "answers.jsonl", decode=bytes)) as stamp:
                if (stamp.hash != owner_hash
                        or {p.name for p in root.iterdir()} - {"campaign.lock", "answers.jsonl"} != children):
                    raise Incomplete("judge screen study changed during report")
        except (ValueError, OSError, KeyError, TypeError):
            return {**result, "closure": "unverified"}
    outcomes = {v["outcome"] for v in decisions.values()}
    status = "incomplete" if "invalid_grade" in outcomes else "pass" if "survives" in outcomes else "fail"
    return {**result, "status": status, "closure": "verified", "models": decisions}


async def process(command, plan_path, consent_path, cases, temp_root, *, options,
                  input_descriptors=(), transport=None, expense_attachments_path=None):
    with ExitStack() as stack:
        inputs = list(input_descriptors)
        plan_input = execution.Input(plan_path)
        stack.callback(plan_input.close)
        inputs.append(plan_input)
        plan = plan_input.value
        config, params, keys = screen_plan.configuration(plan)
        consent = None
        if command == "screen-run":
            consent = execution.Input(consent_path)
            stack.callback(consent.close)
            inputs.append(consent)
            screen_plan.verify_consent(plan, consent.value)
        missing_receipts = (set(screen_plan.CANDIDATES) - {native_expense.PRO}
                            - set(plan["receipt_evidence"]))
        if consent and missing_receipts:
            raise Incomplete("judge screen gateway receipt evidence missing")
        if plan["probe_authority"] is not None:
            probe_inputs = []
            for kind in ("plan", "decision"):
                ref = plan["probe_authority"][kind]
                frozen = stack.enter_context(lineage.Frozen(ref["path"], ref["sha256"]))
                inputs.append(frozen)
                probe_inputs.append(load_json(frozen.raw))
            ref = probe_inputs[0]["price_evidence"]
            probe_pricing = stack.enter_context(lineage.Frozen(ref["path"], ref["sha256"]))
            inputs.append(probe_pricing)
            screen_plan.verify_probe_authority(*probe_inputs, probe_pricing)
        for alias, evidence in plan["receipt_evidence"].items():
            history = stack.enter_context(lineage.History(evidence))
            inputs.append(history)
            binding = plan["manifests"][alias]["binding"]["transports"][alias]
            screen_plan.verify_gateway_evidence(alias, binding, history, *probe_inputs)
        prices = {}
        for alias, evidence in plan["price_evidence"].items():
            frozen = stack.enter_context(lineage.Frozen(evidence["path"], evidence["sha256"]))
            inputs.append(frozen)
            binding = plan["manifests"][alias]["binding"]["transports"][alias]
            prices[alias] = screen_plan.rates(alias, binding, frozen)
        checked = await preflight.check(
            cases, temp_root, candidates=params, config=config,
            reference_policy=options["reference_policy"], current_policy=options["current_reference_policy"],
            reference_approval=options["reference_approval"], source_files=options["source_files"],
        )
        cohort, manifests = screen_plan.manifests(plan, checked, cases, config, params, prices)
        index = {(name, c["id"]): c for name in screen.CONTRACTS for c in cases[name]}
        baseline, generations, stamps, inherited = await screen_history.read(plan, cohort, index, stack)
        inputs.extend(stamps)
        inputs.extend(continuation.source_inputs(checked, options))
        inputs.append(SourceCensus(plan["source"], checked["production_sources"]))
        package = Path(__file__).resolve().parent
        inputs.extend(continuation.SourceStamp(package / name, sha)
                      for name, sha in plan["source"]["runner_sources"].items())
        allocation = accounting.total(accounting.currency(r["max_charge"])
                                      for m in manifests.values() for r in m["attempts"])
        if command != "screen-report":
            fund(accounting.currency(plan["combined_allowance"]), inherited, allocation)
        _check(inputs, final=True)
        if command == "screen-plan-check":
            root = Path(plan["root"])
            return {"status": "incomplete" if root.exists() or root.is_symlink() else "pass",
                    "scope": "offline judge screen plan admission", "plan_sha256": digest(plan),
                    "max_new_attempts": screen_plan.MAX_NEW_ATTEMPTS,
                    "unverified_gateway_receipts": sorted(missing_receipts),
                    "new_allocation": str(allocation), "history_liability": str(inherited)}
        if consent:
            return await _acquire(plan, cohort, manifests, config, params, index, baseline, generations,
                          inherited, keys, inputs, transport=transport)
        attachments = None
        if expense_attachments_path is not None:
            try:
                attachments = execution.Input(expense_attachments_path)
            except (ValueError, OSError, TypeError):
                attachments = False
            else:
                stack.callback(attachments.close)
        return await report(plan, cohort, manifests, config, params, index, baseline, generations, inherited,
                            inputs, expense_attachments=attachments)
