"""Financial lineage of a closed first-generation judge screen."""

from pathlib import Path

from . import accounting, execution, lineage, screen_history, screen_plan
from .evidence import Campaign, Incomplete, canonical, check_directory, digest, load_json


class ClosedRoot:
    """Recheck the original owner census while its bound journals are inputs."""

    def __init__(self, root, aliases):
        self.path = root
        self.children = {digest(a) for a in aliases}
        self.names = {"campaign.lock", "answers.jsonl"} | self.children
        self.check()

    def check(self, *, final=False):
        check_directory(self.path)
        if self.path.resolve() != self.path or {item.name for item in self.path.iterdir()} != self.names:
            raise Incomplete("prior judge screen root census changed")
        for child in self.children:
            check_directory(self.path / child)


def _authority(stack, refs, inputs):
    frozen = {}
    for kind, ref in refs.items():
        item = stack.enter_context(lineage.Frozen(ref["path"], ref["sha256"]))
        frozen[kind] = item
        inputs.append(item)
    prior, decision = (load_json(frozen[k].raw) for k in ("plan", "decision"))
    if (not isinstance(prior, dict) or set(prior) != screen_plan.KEYS
            or type(prior["version"]) is not int or prior["version"] != 1
            or prior["protocol"] != screen_plan.PROTOCOL or type(prior["max_new_attempts"]) is not int
            or prior["max_new_attempts"] != screen_plan.MAX_NEW_ATTEMPTS
            or set(prior["manifests"]) != set(screen_plan.CANDIDATES)):
        raise Incomplete("prior judge screen must be the original protocol")
    screen_plan.verify_consent(prior, decision)
    return prior, frozen["owner"]


def _terminal(root, prior, owner_input):
    if owner_input.path != root / "answers.jsonl":
        raise Incomplete("prior judge screen owner path changed")
    snapshot = Campaign.read(root)
    owner_input.check(final=True)
    lines = snapshot.lines
    expected = {"kind": screen_plan.PROTOCOL, "plan_hash": digest(prior)}
    if (snapshot.torn_tail or [event["kind"] for event in lines] != ["manifest", "answer"]
            or lines[0].get("manifest") != expected):
        raise Incomplete("prior judge screen is not closed")
    terminal = lines[1].get("terminal")
    if (not isinstance(terminal, dict) or set(terminal) != {"children", "decisions"}
            or not isinstance(terminal["children"], dict) or not isinstance(terminal["decisions"], dict)
            or set(terminal["children"]) != set(prior["manifests"])
            or set(terminal["decisions"]) != set(prior["manifests"])):
        raise Incomplete("prior judge screen closure is incomplete")
    return terminal


def _child(stack, root, terminal, prior, alias, inputs):
    directory = root / digest(alias)
    evidence = stack.enter_context(lineage.Frozen(directory / "answers.jsonl", terminal["children"][alias]))
    snapshot = Campaign.read(directory)
    evidence.check(final=True)
    inputs.append(evidence)
    if snapshot.torn_tail:
        raise Incomplete("prior judge screen has a torn child")
    state = accounting.reconstruct(snapshot.lines)
    prior_manifest = prior["manifests"][alias]
    binding = state.manifest["binding"] if state.manifest else {}
    expected = {**prior_manifest, "binding": {
        **prior_manifest["binding"], "admission": binding.get("admission"),
        "study": {"kind": screen_plan.PROTOCOL, "plan_hash": digest(prior), "alias": alias},
    }}
    if canonical(state.manifest) != canonical(expected):
        raise Incomplete("prior judge screen child manifest changed")
    verdict = terminal["decisions"][alias]
    dispatched = [event["attempt"] for event in snapshot.lines if event["kind"] == "dispatch"]
    if (verdict["outcome"] not in ("eliminated", "invalid_grade", "survives") or not dispatched
            or sum(group["observed"] for group in verdict["classes"]) != len(dispatched)
            or dispatched != [row["id"] for row in prior_manifest["attempts"][:len(dispatched)]]):
        raise Incomplete("prior judge screen child dispatch differs from closure")
    prepared = binding["admission"]["plan"]
    for attempt in state.attempts.values():
        spec = attempt["spec"]
        if digest(prepared[spec["contract"]][spec["case_id"]]["messages"]) != spec["prompt_hash"]:
            raise Incomplete("prior judge screen prompt evidence changed")
    for identity in dispatched:
        if lineage.eligible_row(state, identity, state.manifest) is None:
            raise Incomplete("prior judge screen lacks consistent physical evidence")
    return state


def read(plan, cohort, generations, stack, inputs):
    """Carry costs and generation claims without replaying old candidate grades."""
    prior, owner_input = _authority(stack, plan["prior_screen"], inputs)
    for key in ("histories", "expense_evidence"):
        retained = {canonical(item) for item in plan[key]}
        if any(canonical(item) not in retained for item in prior[key]):
            raise Incomplete("prior judge screen ancestry or expense omitted")
    prior_rows = [row for manifest in prior["manifests"].values() for row in manifest["attempts"]]
    coordinates = {(row["contract"], row["case_id"]) for row in prior_rows}
    prompts = {row["prompt_hash"] for row in prior_rows}
    if any((c.contract, c.case_id) in coordinates or c.prompt_hash in prompts for c in cohort):
        raise Incomplete("judge screen holdout overlaps the original sample")
    root = Path(prior["root"])
    inputs.append(ClosedRoot(root, prior["manifests"]))
    terminal = _terminal(root, prior, owner_input)
    states = {alias: _child(stack, root, terminal, prior, alias, inputs) for alias in prior["manifests"]}
    report = execution.cost_report(states, prior_generations=generations)
    if (report["over_allocation_attempts"] or report["unresolved_attempts"]
            or any(state.blockers or state.reserved for state in states.values())):
        raise Incomplete("prior judge screen has unresolved financial evidence")
    for state in states.values():
        for attempt in state.attempts.values():
            screen_history.claim(generations, attempt)
    return accounting.total(state.settled for state in states.values())
