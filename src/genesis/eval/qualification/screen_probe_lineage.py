"""Bind a continuation to the one verified child of a stopped probe."""

from pathlib import Path

from . import lineage, screen_plan
from .evidence import Campaign, Incomplete, canonical, check_directory, digest, load_json

OWNER_FILES = {"answers.jsonl", "campaign.lock"}
FILE_REFERENCE = {"path", "sha256"}


def probe_root(plan):
    paths = {alias: Path(probe["directory"]) for alias, probe in plan["probes"].items()}
    roots = {path.parent for path in paths.values()}
    if (len(roots) != 1 or any(path.name != digest(alias) or str(path) != plan["probes"][alias]["directory"]
                               for alias, path in paths.items())):
        raise Incomplete("judge screen probe paths are not canonical")
    root = roots.pop()
    if root.resolve() != root:
        raise Incomplete("judge screen probe root is not canonical")
    check_directory(root.parent)
    return root


def _open(stack, ref, inputs):
    if not isinstance(ref, dict) or set(ref) != FILE_REFERENCE:
        raise Incomplete("judge screen probe file reference invalid")
    frozen = stack.enter_context(lineage.Frozen(ref["path"], ref["sha256"]))
    inputs.append(frozen)
    return frozen


def _authority(stack, refs, inputs):
    plan, decision = (load_json(_open(stack, refs[key], inputs).raw) for key in ("plan", "decision"))
    prices = _open(stack, plan["price_evidence"], inputs)
    screen_plan.verify_probe_authority(plan, decision, prices)
    return plan, decision


class ProbeOwner:
    """Check the exact owner journal and its direct child census."""

    def __init__(self, root, journal, authority, children):
        plan, decision = authority
        self.root = root
        self.expected = OWNER_FILES | {digest(alias) for alias in children}
        if journal.path != root / "answers.jsonl":
            raise Incomplete("judge screen probe owner path changed")
        snapshot = Campaign.read(root)
        lines = snapshot.lines
        manifest = {"kind": plan["protocol"], "plan_hash": digest(plan), "decision_hash": digest(decision)}
        if (snapshot.torn_tail or len(lines) != 2 or lines[0]["kind"] != "manifest"
                or lines[0].get("manifest") != manifest):
            raise Incomplete("judge screen probe owner has no verified closure")
        self.terminal = lines[1]
        journal.check(final=True)
        self.check()

    def check(self, *, final=False):
        if self.root.resolve() != self.root:
            raise Incomplete("judge screen probe owner moved")
        check_directory(self.root)
        if {entry.name for entry in self.root.iterdir()} != self.expected:
            raise Incomplete("judge screen probe owner child census changed")


def prior_proof(stack, plan, inputs):
    """Load the v1 proof; derive exactly the three previously unopened requests."""
    refs = plan["prior"]
    if not isinstance(refs, dict) or set(refs) != {"plan", "decision", "owner", "receipt"}:
        raise Incomplete("judge screen prior probe references invalid")
    original, decision = _authority(stack, refs, inputs)
    if original["protocol"] != screen_plan.PROBE_PROTOCOL:
        raise Incomplete("judge screen probe continuation requires an original plan")
    old_root = probe_root(original)
    old_aliases, new_aliases = set(original["probes"]), set(plan["probes"])
    if not new_aliases < old_aliases or len(old_aliases - new_aliases) != 1:
        raise Incomplete("judge screen probe continuation census invalid")
    alias, = old_aliases - new_aliases
    if probe_root(plan) != old_root.with_name(old_root.name + "-continuation"):
        raise Incomplete("judge screen probe continuation root differs")
    original_authority = original, decision
    owner = ProbeOwner(old_root, _open(stack, refs["owner"], inputs), original_authority, {alias})
    inputs.append(owner)
    terminal = owner.terminal
    if terminal["kind"] != "failure" or not isinstance(terminal.get("error"), str) or not terminal["error"].strip():
        raise Incomplete("judge screen original probe did not stop")
    for candidate, probe in plan["probes"].items():
        old = original["probes"][candidate]["manifest"]
        attempt, = old["attempts"]
        transport = old["binding"]["transports"][candidate]
        expected = {**old, "attempts": [{**attempt, "receipt_policy": "wait_404"}],
                    "binding": {**old["binding"], "transports": {
                        candidate: {**transport, "receipt_policy": "wait_404"},
                    }}}
        if canonical(probe["manifest"]) != canonical(expected):
            raise Incomplete("judge screen continuation changed a planned probe")

    history = stack.enter_context(lineage.History(refs["receipt"]))
    inputs.append(history)
    binding = original["probes"][alias]["manifest"]["binding"]["transports"][alias]
    screen_plan.verify_gateway_evidence(alias, binding, history, original, decision)
    if any(probe["manifest"]["attempts"][0]["credential_fingerprint"] != binding["credential_fingerprint"]
           for probe in plan["probes"].values()):
        raise Incomplete("judge screen probe continuation uses a different credential")
    return alias, history, original_authority


def screen_authorities(stack, refs, evidence, inputs):
    """Resolve exact child provenance from a single original or continuation authority."""
    plan, decision = _authority(stack, refs, inputs)
    authorities = dict.fromkeys(plan["probes"], (plan, decision))
    if plan["protocol"] == screen_plan.PROBE_PROTOCOL:
        if "owner" in refs:
            raise Incomplete("judge screen original probe authority has unexpected owner reference")
        return authorities
    if "owner" not in refs:
        raise Incomplete("judge screen continuation owner reference missing")
    alias, _, previous = prior_proof(stack, plan, inputs)
    if evidence.get(alias) != plan["prior"]["receipt"]:
        raise Incomplete("judge screen omitted the carried probe proof")
    authorities[alias] = previous
    owner = ProbeOwner(probe_root(plan), _open(stack, refs["owner"], inputs), (plan, decision), plan["probes"])
    inputs.append(owner)
    terminal = owner.terminal
    children = terminal.get("children")
    if (terminal["kind"] != "answer" or type(terminal.get("verified")) is not int
            or terminal["verified"] != plan["max_new_attempts"] or not isinstance(children, dict)
            or set(children) != set(plan["probes"]) or not all(lineage.is_hash(h) for h in children.values())
            or any(ref["journal_sha256"] != children[a] for a, ref in evidence.items() if a != alias)):
        raise Incomplete("judge screen probe continuation has no verified closure")
    return authorities
