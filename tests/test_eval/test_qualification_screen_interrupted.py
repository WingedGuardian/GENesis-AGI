"""Interrupted screen custody cannot settle or reuse the conflicting answer."""

from contextlib import ExitStack
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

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
            journal.append("failure", error="TimeoutError" if change == "other stop" else "LocalFailure")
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
    ("other stop", "eligible stop"),
])
def test_unexplained_evidence_cannot_pass_quarantine(interrupted, change, reason):
    refs, rendered, _, _ = interrupted(change=change)
    with ExitStack() as stack, pytest.raises(Incomplete, match=reason):
        screen_interrupted.read(refs, rendered, set(), stack)


def _record_through_cli(tmp_path, monkeypatch, plan_path, report, *, during=None):
    from pathlib import Path

    from genesis.eval.qualification import __main__ as cli

    async def fake_run(args):
        if during:
            during()
        return report

    monkeypatch.setattr(cli, "run", fake_run)
    out = tmp_path / "screen-report.json"
    code = cli.main(["screen-report", "--corpus", str(tmp_path), "--temp-root", str(tmp_path),
                     "--screen-plan", str(Path(plan_path)), "--record", str(out)])
    return code, out


def test_screen_report_record_is_the_reader_input(interrupted, tmp_path, monkeypatch, capsys):
    from pathlib import Path

    refs, rendered, _, _ = interrupted()
    fixture = Path(refs["report"]["path"]).read_bytes()
    code, out = _record_through_cli(tmp_path, monkeypatch, refs["plan"]["path"], load_json(fixture)["report"])
    assert code == 2
    assert load_json(capsys.readouterr().out)["record"] == "written"
    assert out.read_bytes() == fixture
    refs["report"] = ref(out)
    with ExitStack() as stack:
        assert screen_interrupted.read(refs, rendered, set(), stack).quarantine[1] == "disputed"


def test_screen_report_record_refuses_a_plan_changed_during_the_report(interrupted, tmp_path, monkeypatch, capsys):
    from pathlib import Path

    refs, _, _, _ = interrupted()
    plan = tmp_path / "plan-copy.json"
    plan.write_bytes(Path(refs["plan"]["path"]).read_bytes())
    report = load_json(Path(refs["report"]["path"]).read_bytes())["report"]
    _, out = _record_through_cli(tmp_path, monkeypatch, plan, report,
                                 during=lambda: atomic_write_text(plan, "{}"))
    assert load_json(capsys.readouterr().out)["record"] == "plan_changed"
    assert not out.exists()


def test_screen_report_record_never_replaces_an_existing_file(interrupted, tmp_path, monkeypatch, capsys):
    from pathlib import Path

    refs, _, _, _ = interrupted()
    report = load_json(Path(refs["report"]["path"]).read_bytes())["report"]
    out = tmp_path / "screen-report.json"
    out.write_bytes(b"pinned")
    _record_through_cli(tmp_path, monkeypatch, refs["plan"]["path"], report)
    assert load_json(capsys.readouterr().out)["record"] == "not_written"
    assert out.read_bytes() == b"pinned"


def test_screen_report_record_skips_a_failed_run(interrupted, tmp_path, monkeypatch, capsys):

    refs, _, _, _ = interrupted()

    def fail():
        raise RuntimeError("boom")

    _, out = _record_through_cli(tmp_path, monkeypatch, refs["plan"]["path"], None, during=fail)
    assert load_json(capsys.readouterr().out)["record"] == "not_a_screen_report"
    assert not out.exists()


def test_screen_report_record_keeps_the_real_exit_code(interrupted, tmp_path, monkeypatch):

    refs, rendered, _, alias = interrupted()
    report = {"status": "pass", "closure": "verified", "arms": {alias: {"attempts": 2, "eligible_prefix": 1}}}
    code, out = _record_through_cli(tmp_path, monkeypatch, refs["plan"]["path"], report)
    assert code == 0 and load_json(out.read_bytes())["exit_code"] == 0
    refs["report"] = ref(out)
    with ExitStack() as stack, pytest.raises(Incomplete, match="report authority changed"):
        screen_interrupted.read(refs, rendered, set(), stack)


def test_interrupted_reader_checks_frozen_children(interrupted):
    refs, rendered, _, alias = interrupted()
    refs["children"][alias]["sha256"] = "0" * 64
    with ExitStack() as stack, pytest.raises(Incomplete, match="frozen evidence changed"):
        screen_interrupted.read(refs, rendered, set(), stack)


@pytest.mark.asyncio
async def test_relevance_billing_stop_can_be_quarantined(tmp_path, monkeypatch):
    import socket
    from dataclasses import replace

    import httpx

    from genesis.eval.j9_batch import _RELEVANCE_PROMPT
    from genesis.eval.qualification import corpus, screen, screen_acquisition
    from tests.test_eval.qualification_transport_fixtures import Gateway

    tmp_path.chmod(0o700)
    (tmp_path / ".genesis").mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv(pinned.KEY_ENV, "synthetic-only-key")
    for name in ("connect", "connect_ex"):
        monkeypatch.setattr(socket.socket, name, lambda *_: pytest.fail("network forbidden"))
    campaign, alias, _, _, _ = delegate_campaign(tmp_path)
    manifest = campaign.expected_manifest
    params = manifest["binding"]["transports"][alias]["params"]
    spec, = manifest["attempts"]
    contract, case_id = corpus.RELEVANCE, spec["case_id"]
    case = {"id": case_id, "query": "Synthetic query", "memory_content": "Synthetic memory"}
    messages = [{"role": "user", "content": _RELEVANCE_PROMPT.format(**case)}]
    params["relevance"]["max_tokens"] = 150
    spec.update(contract=contract, version=corpus.versions()[contract], prompt_hash=digest(messages),
                credential_mode="shared_existing",
                request_hash=digest(pinned.request_body(spec["model"], params, contract, messages)))
    manifest["binding"]["transports"][alias].update(
        credential_mode=spec["credential_mode"], receipt_provider=spec["receipt_provider"],
        provider_identity_evidence=spec["provider_identity_evidence"],
    )
    root = tmp_path / "relevance-stop"
    protocol = screen_plan.CONTRACT_PROTOCOL
    plan = {**dict.fromkeys(screen_plan.KEYS), "version": 2, "protocol": protocol, "root": str(root),
            "combined_allowance": "5", "source": {"source_commit": "synthetic"},
            "max_new_attempts": screen_plan.MAX_NEW_ATTEMPTS, "manifests": {alias: manifest},
            "holdout_offset": 15, "prior_screen": {}}
    approval = {"version": 1, "protocol": protocol, "plan_hash": digest(plan),
                "max_new_attempts": plan["max_new_attempts"], "author": "owner",
                "decision_evidence": "synthetic approval"}
    rendered = {contract: {case_id: {"messages": messages}}}
    admitted = {**manifest, "binding": {**manifest["binding"], "admission": {"plan": rendered},
                "study": {"kind": protocol, "plan_hash": digest(plan), "alias": alias}}}
    monkeypatch.setattr(screen_plan, "CANDIDATES", {alias: params["upstream"]})
    config = pinned.routing()
    config = replace(config, providers={alias: replace(config.providers[alias], params=None)})
    gateway = Gateway(answer='{"relevance":1}')

    def respond(request):
        response = gateway(request)
        if request.method == "POST":
            body = response.json()
            body["usage"]["cost"] = 0.0001000006
            return httpx.Response(200, json=body, headers={"x-generation-id": body["id"]})
        return response

    coordinate = screen.Coordinate(contract, case_id, True, spec["prompt_hash"])
    result = await screen_acquisition._acquire(
        plan, (coordinate,), {alias: admitted}, config, {alias: params}, {(contract, case_id): case}, [True],
        set(), Decimal(0), [spec["credential_fingerprint"]], (), transport=httpx.MockTransport(respond),
    )
    assert len(gateway.requests) == gateway.receipt_reads == 1
    assert result["closure"] == "interrupted_or_unsealed"
    owner = Campaign.read(root).lines
    assert owner[-1]["error"] == "Incomplete"
    child = root / digest(alias) / "answers.jsonl"
    refs = {"plan": freeze(tmp_path / "relevance-plan", plan),
            "decision": freeze(tmp_path / "relevance-approval", approval),
            "report": freeze(tmp_path / "relevance-report", {"plan_sha256": digest(plan),
                             "source_commit": "synthetic", "exit_code": 2, "report": result}),
            "owner": ref(root / "answers.jsonl"), "children": {alias: ref(child)},
            "quarantine": {"alias": alias, "attempt": spec["id"]}}
    with ExitStack() as stack:
        archive = screen_interrupted.read(refs, rendered, set(), stack)
        assert archive.charges_and_reserves == Decimal(spec["max_charge"])
        assert not archive.states[alias].answers


@pytest.mark.parametrize(("dispatched", "reason"), [
    (["b"], "skipped an attempt within a contract"),
    (["a", "d"], "skipped an attempt within a contract"),
    (["a", "c"], "dispatch credential"),
])
def test_dispatches_are_a_prefix_of_each_contract(monkeypatch, dispatched, reason):
    """A later attempt in a contract never runs without the earlier ones; contracts stop independently."""
    expected = {"attempts": [{"id": "a", "contract": "one"}, {"id": "b", "contract": "one"},
                             {"id": "c", "contract": "two"}, {"id": "d", "contract": "two"}],
                "binding": {"transports": {}}}
    at = datetime(2026, 1, 1, tzinfo=UTC).isoformat()
    lines = [{"kind": "manifest", "at": at}, *({"kind": "dispatch", "attempt": i, "at": at} for i in dispatched)]
    attempts = {i: {"spec": {"alias": "x"}, "reserved_at": None, "dispatched": True} for i in "abcd"}
    monkeypatch.setattr(screen_interrupted, "_events", lambda root, evidence: lines)
    monkeypatch.setattr(screen_interrupted.accounting, "reconstruct",
                        lambda _lines: SimpleNamespace(manifest=expected, attempts=attempts))
    monkeypatch.setitem(expected["binding"]["transports"], "x", {})
    with pytest.raises(Incomplete, match=reason):
        screen_interrupted._child(None, None, expected, (datetime(2026, 1, 1, tzinfo=UTC),) * 2)
