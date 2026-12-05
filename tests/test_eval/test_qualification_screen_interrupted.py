"""Interrupted screen custody cannot settle or reuse the conflicting answer."""

from contextlib import ExitStack
from decimal import Decimal

import pytest

from genesis.eval.qualification import accounting, lineage, pinned, screen_interrupted, screen_plan
from genesis.eval.qualification.evidence import Campaign, Incomplete, canonical, digest, load_json
from genesis.util.atomic import atomic_write_text
from tests.test_eval.qualification_transport_fixtures import delegate_campaign, routing_metadata
from tests.test_eval.test_qualification_screen_prior import freeze, ref


@pytest.fixture
def interrupted(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)

    def make(*, change=None):
        template, alias, params, contract, messages = delegate_campaign(tmp_path)
        manifest = template.expected_manifest
        first, = manifest["attempts"]
        provider, model, upstream = first["receipt_provider"], first["model"], first["upstream"]
        manifest["binding"]["transports"][alias].update(
            receipt_provider=provider, provider_identity_evidence=first["provider_identity_evidence"],
        )
        first["request_hash"] = digest(pinned.request_body(model, params, contract, messages))
        second = {**first, "id": "disputed", "case_id": "second"}
        third = {**first, "id": "unopened", "case_id": "third"}
        manifest.update(attempts=[first, second, third], budget="0.3")
        rendered = {contract: {row["case_id"]: {"messages": messages} for row in manifest["attempts"]}}
        root = tmp_path / "interrupted"
        root.mkdir(mode=0o700)
        monkeypatch.setattr(screen_plan, "CANDIDATES", {alias: upstream})
        kind = screen_plan.CONTRACT_PROTOCOL
        plan = {**dict.fromkeys(screen_plan.KEYS), "version": 2, "protocol": kind,
                "root": str(root), "source": {"source_commit": "synthetic"},
                "max_new_attempts": screen_plan.MAX_NEW_ATTEMPTS, "manifests": {alias: manifest},
                "holdout_offset": 15, "prior_screen": {}}
        owner_manifest = {"kind": kind, "plan_hash": digest(plan)}
        approval = {"version": 1, "protocol": kind, "plan_hash": digest(plan),
                    "max_new_attempts": plan["max_new_attempts"], "author": "owner",
                    "decision_evidence": "synthetic approval"}
        materialized = {**manifest, "binding": {
            **manifest["binding"], "admission": {"plan": rendered},
            "study": {**owner_manifest, "alias": alias},
        }}
        child = root / digest(alias)
        with Campaign(root) as journal:
            journal.append("manifest", manifest=owner_manifest)
        with accounting.Journal(child, materialized) as journal:
            for index, spec in enumerate((first, second)):
                identity = spec["id"]
                generation = "shared" if change == "duplicate" else f"gen-{index}"
                cost = "0.001" if not index else "0.0010000006"
                if index and change == "large":
                    cost = "0.002"
                reported = "0.001"
                receipt_provider = "unexpected" if index and change == "identity" else provider
                facts = {"generation_id": generation, "model": model, "upstream": upstream, "http_status": 200,
                         "response_model": model, "response_provider": provider}
                content = '{"score": 1}'
                raw = {"id": generation, "model": model, "openrouter_metadata": routing_metadata(model, provider),
                       "choices": [{"message": {"content": content}}], "usage": {"cost": float(cost)}}
                receipt = {"data": {"id": generation, "model": model, "total_cost": float(reported),
                                    "provider_name": receipt_provider}}
                journal.reserve(identity)
                credential = {"credential_fingerprint": spec["credential_fingerprint"]}
                if index and change == "credential":
                    credential["credential_fingerprint"] = "f" * 64
                if index and change == "missing credential":
                    credential.clear()
                journal.append("dispatch", attempt=identity, request_hash=spec["request_hash"], **credential)
                journal.observe(identity, {**facts, "content": content, "raw_body": canonical(raw).decode(),
                                           "usage": {"cost": cost}})
                journal.settle(identity, {**facts, "raw_body": canonical(receipt).decode(), "charge": reported,
                                          "response_generation_id": generation, "attempt": identity,
                                          "request_hash": spec["request_hash"]})
        with Campaign(root) as journal:
            journal.append("failure", error="LocalFailure")
        if change == "late receipt":
            path = child / "answers.jsonl"
            lines = [load_json(line) for line in path.read_bytes().splitlines()]
            lines[-1]["at"] = "2099-01-01T00:00:00+00:00"
            atomic_write_text(path, "".join(canonical(line).decode() + "\n" for line in lines))
        result = {"plan_sha256": digest(plan), "source_commit": "synthetic", "exit_code": 2,
                  "report": {"status": "incomplete", "closure": "interrupted_or_unsealed",
                             "arms": {alias: {"attempts": 2, "eligible_prefix": 1}}}}
        refs = {"plan": freeze(tmp_path / "plan", plan), "decision": freeze(tmp_path / "decision", approval),
                "report": freeze(tmp_path / "report", result), "owner": ref(root / "answers.jsonl"),
                "children": {alias: ref(child / "answers.jsonl")},
                "quarantine": {"alias": alias, "attempt": second["id"]}}
        return refs, rendered, root, alias

    return make


def test_interrupted_reader_retains_the_full_reservation(interrupted):
    refs, rendered, root, alias = interrupted()
    with ExitStack() as stack:
        archive = screen_interrupted.read(refs, rendered, set(), stack)
        assert archive.quarantine == (alias, "disputed")
        assert archive.dispatched == {alias: ("case-0", "disputed")}
        assert archive.charges_and_reserves == Decimal("0.101")
        assert lineage.eligible_row(archive.states[alias], "disputed", archive.states[alias].manifest) is None
        assert archive.generations == {("openrouter", "gen-0"), ("openrouter", "gen-1")}
        assert archive.successor_root == root.with_name("interrupted-continuation")
        assert not archive.successor_root.exists()


@pytest.mark.parametrize(("change", "reason"), [
    ("large", "incompatible charge"),
    ("identity", "raw generation receipt"),
    ("duplicate", "duplicate generation|ineligible dispatch"),
    ("credential", "dispatch credential"),
    ("missing credential", "dispatch credential"),
    ("late receipt", "owner timeline"),
])
def test_unexplained_evidence_cannot_pass_quarantine(interrupted, change, reason):
    refs, rendered, _, _ = interrupted(change=change)
    with ExitStack() as stack, pytest.raises(Incomplete, match=reason):
        screen_interrupted.read(refs, rendered, set(), stack)


def test_interrupted_reader_checks_frozen_children(interrupted):
    refs, rendered, _, alias = interrupted()
    refs["children"][alias]["sha256"] = "0" * 64
    with ExitStack() as stack, pytest.raises(Incomplete, match="frozen evidence changed"):
        screen_interrupted.read(refs, rendered, set(), stack)
