"""A closed screen can contribute verified expenses to a disjoint study."""

import hashlib
from contextlib import ExitStack
from decimal import Decimal

import pytest

from genesis.eval.qualification import accounting, pinned, screen_plan, screen_prior
from genesis.eval.qualification.evidence import Campaign, Incomplete, canonical, digest
from genesis.util.atomic import atomic_write_text
from tests.test_eval.qualification_transport_fixtures import delegate_campaign, routing_metadata


def freeze(path, value):
    atomic_write_text(path, canonical(value).decode(), overwrite=False)
    return ref(path)


def ref(path):
    return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


@pytest.mark.parametrize("contradiction", [False, True])
def test_closed_v1_expenses_require_consistent_physical_evidence(tmp_path, monkeypatch, contradiction):
    tmp_path.chmod(0o700)
    template, alias, _, contract, messages = delegate_campaign(tmp_path)
    manifest = template.expected_manifest
    spec, = manifest["attempts"]
    case, generation = spec["case_id"], "synthetic-original-generation"
    provider, upstream, model = spec["receipt_provider"], spec["upstream"], spec["model"]
    manifest["binding"]["transports"][alias].update(
        receipt_provider=provider, provider_identity_evidence=spec["provider_identity_evidence"],
    )
    spec["request_hash"] = digest(pinned.request_body(model, manifest["binding"]["transports"][alias]["params"],
                                                       contract, messages))
    root = tmp_path / "closed-screen"
    root.mkdir(mode=0o700)
    monkeypatch.setattr(screen_plan, "CANDIDATES", {alias: upstream})
    protocol = screen_plan.PROTOCOL
    prior = {**dict.fromkeys(screen_plan.KEYS), "version": 1, "protocol": protocol, "root": str(root),
             "max_new_attempts": screen_plan.MAX_NEW_ATTEMPTS, "manifests": {alias: manifest},
             "histories": [{"synthetic": "parent"}], "expense_evidence": [{"synthetic": "receipt"}]}
    approval = {"version": 1, "protocol": protocol, "plan_hash": digest(prior),
                "max_new_attempts": prior["max_new_attempts"], "author": "owner",
                "decision_evidence": "synthetic approval"}
    materialized = {**manifest, "binding": {
        **manifest["binding"], "admission": {"plan": {contract: {case: {"messages": messages}}}},
        "study": {"kind": protocol, "plan_hash": digest(prior), "alias": alias},
    }}
    charge, content = "0.0001", '{"score": 1}'
    raw = {"id": generation, "model": model, "openrouter_metadata": routing_metadata(model, provider),
           "choices": [{"message": {"content": content}}], "usage": {"cost": 0.0001}}
    identity = {"generation_id": generation, "model": model, "upstream": upstream, "http_status": 200,
                "response_model": model, "response_provider": provider}
    child = root / digest(alias)
    with accounting.Journal(child, materialized) as journal:
        journal.reserve(spec["id"])
        journal.dispatch(spec["id"])
        journal.observe(spec["id"], {**identity, "raw_body": canonical(raw).decode(),
                                     "content": content, "usage": {"cost": charge}})
        receipt = {"data": {"id": generation, "model": model, "total_cost": 0.0001,
                            "provider_name": "Contrary Provider" if contradiction else provider}}
        journal.settle(spec["id"], {**identity, "raw_body": canonical(receipt).decode(), "charge": charge,
                                   "response_generation_id": generation})
        assert journal.state.settled == Decimal("0.0001")
    terminal = {"children": {alias: ref(child / "answers.jsonl")["sha256"]},
                "decisions": {alias: {"outcome": "invalid_grade", "classes": [{"observed": 1}]}}}
    with Campaign(root) as owner:
        owner.append("manifest", manifest={"kind": protocol, "plan_hash": digest(prior)})
        owner.append("answer", terminal=terminal)
    plan = {**prior, "prior_screen": {"plan": freeze(tmp_path / "plan.json", prior),
                                      "decision": freeze(tmp_path / "decision.json", approval),
                                      "owner": ref(root / "answers.jsonl")}}
    generations = set()
    with ExitStack() as stack:
        if contradiction:
            with pytest.raises(Incomplete, match="physical evidence"):
                screen_prior.read(plan, [], generations, stack, [])
        else:
            assert screen_prior.read(plan, [], generations, stack, []) == Decimal("0.0001")
            assert generations == {("openrouter", generation)}
