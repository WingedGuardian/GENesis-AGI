"""A fixed screen stops before an unnecessary or unfunded request."""

from decimal import Decimal

import pytest

from genesis.eval.qualification import screen, screen_acquisition
from genesis.eval.qualification.evidence import Incomplete


def cohort():
    return tuple(screen.Coordinate(name, f"{label}-{i}", label, "a" * 64)
                 for name in screen.CONTRACTS for label in (False, True) for i in range(5))


def test_early_elimination_and_unusable_output():
    cases = cohort()
    baseline = [c.label for c in cases]
    assert screen_acquisition.grade_prefix(cases, baseline, [True])["outcome"] == "pending"
    assert screen_acquisition.grade_prefix(cases, baseline, [True, True])["outcome"] == "eliminated"
    assert screen_acquisition.grade_prefix(cases, baseline, [None])["outcome"] == "invalid_grade"
    with pytest.raises(Incomplete):
        screen_acquisition.grade_prefix(cases, baseline, [True, True, False])


def test_full_screen_requires_paired_class_gains():
    cases = cohort()
    candidate = [c.label for c in cases]
    baseline = candidate.copy()
    for i in (0, 10, 25):
        baseline[i] = not baseline[i]
    assert screen_acquisition.grade_prefix(cases, baseline, candidate)["outcome"] == "survives"
    assert screen_acquisition.grade_prefix(cases, baseline, baseline)["outcome"] == "eliminated"


def wave_cohort():
    cases = cohort()
    strata = [cases[i:i + 5] for i in range(0, len(cases), 5)]
    return tuple(case for wave in zip(*strata, strict=True) for case in wave)


@pytest.mark.parametrize("first_grade, j9_attempts, j9_outcome", [(True, 3, "eliminated"), (None, 1, "invalid_grade")])
def test_contract_stops_leave_the_other_contracts_running(first_grade, j9_attempts, j9_outcome):
    from genesis.eval.qualification import screen_progress

    cases = wave_cohort()
    baseline = [not c.label if (c.contract, c.label) in screen_progress.TARGETS else c.label for c in cases]
    progress = screen_progress.ArmProgress(cases, baseline, independent=True)
    acquired = []
    for i, case in enumerate(cases):
        if progress.pending(i):
            acquired.append(case)
            answer = first_grade if case.contract == screen.CONTRACTS[0] and not case.label else case.label
            progress.record(i, answer)
    results = progress.result()["contracts"]
    assert len(acquired) == 20 + j9_attempts
    assert results[screen.CONTRACTS[0]]["outcome"] == j9_outcome
    assert all(results[name]["outcome"] == "survives" for name in screen.CONTRACTS[1:])
    if first_grade is not None:
        assert acquired[:6] == list(cases[:6])
        assert [c.label for c in acquired if c.contract == screen.CONTRACTS[0]] == [False, True, False]


def test_contract_screen_rejects_a_ceiling_baseline_before_paid_admission():
    from genesis.eval.qualification import screen_progress

    cases = wave_cohort()
    baseline = [not c.label if (c.contract, c.label) in screen_progress.TARGETS else c.label for c in cases]
    screen_progress.require_improvement_headroom(cases, baseline)
    for i, c in enumerate(cases):
        if (c.contract, c.label) == (screen.CONTRACTS[1], False):
            baseline[i] = c.label
    with pytest.raises(Incomplete, match="no room to improve"):
        screen_progress.require_improvement_headroom(cases, baseline)


@pytest.fixture
def screen_replay(tmp_path, monkeypatch, probe_packet):
    import json
    import socket
    from dataclasses import replace
    from types import SimpleNamespace

    import httpx

    from genesis.eval.qualification import (
        corpus,
        pinned,
        run,
        screen_plan,
        screen_progress,
    )
    from genesis.eval.qualification.evidence import digest
    from tests.test_eval.qualification_transport_fixtures import Gateway

    tmp_path.chmod(0o700)
    (tmp_path / ".genesis").mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv(pinned.KEY_ENV, "synthetic-only-key")
    for method in ("connect", "connect_ex"):
        monkeypatch.setattr(socket.socket, method, lambda *_: pytest.fail("network forbidden"))
    alias = "qwen/qwen3.8-flash"
    probe = probe_packet[0]["probes"][alias]["manifest"]
    pin = probe["binding"]["transports"][alias]
    settings = pin["params"]
    schedule = wave_cohort()
    baseline = [not c.label if (c.contract, c.label) in screen_progress.TARGETS else c.label for c in schedule]
    prepared = {name: {} for name in screen.CONTRACTS}
    cases, attempts, desired = {}, [], {}
    for i, case in enumerate(schedule):
        text = f"Synthetic case {i}"
        messages = [{"role": "user", "content": text}]
        prepared[case.contract][case.case_id] = {"messages": messages}
        cases[case.contract, case.case_id] = {"messages": messages}
        desired[text] = case.label or case.contract == screen.CONTRACTS[0]
        attempts.append({
            **probe["attempts"][0], "id": str(i), "case_id": case.case_id, "contract": case.contract,
            "version": corpus.versions()[case.contract], "prompt_hash": digest(messages),
            "request_hash": digest(pinned.request_body(alias, settings, case.contract, messages)),
        })
    root = tmp_path / "run"
    plan = {"root": str(root), "combined_allowance": "5", "protocol": screen_plan.CONTRACT_PROTOCOL, "version": 2}
    manifest = {**probe, "budget": "1", "attempts": attempts,
                "binding": {"transports": {alias: pin}, "admission": {"plan": prepared}}}
    base = pinned.routing()
    config = replace(base, providers={alias: replace(base.providers["openrouter-mimo"], name=alias,
                                                     model_id=alias, params=None)})
    gateway = Gateway()

    def respond(request):
        if request.method == "POST":
            message = json.loads(request.content)["messages"][0]["content"]
            gateway.answer = json.dumps({"decision": desired[message]})
        response = gateway(request)
        if request.method == "POST":
            response.headers["x-generation-id"] = response.json()["id"]
        return response

    async def grade(_contract, case, router, _sandbox):
        result = await router.route_call("judge", case["messages"])
        return {"prediction": json.loads(result.content)["decision"], "error": None}

    monkeypatch.setattr(run, "_case", grade)

    async def acquire(plan, *, resume=None):
        result = await screen_acquisition._acquire(
            plan, schedule, {alias: manifest}, config, {alias: settings}, cases, baseline, set(),
            Decimal(0), [pin["credential_fingerprint"]], (), transport=httpx.MockTransport(respond), resume=resume,
        )
        sent = [json.loads(request.content)["messages"][0]["content"] for request in gateway.requests]
        assert len(sent) == gateway.receipt_reads
        assert result["closure"] == "verified"
        return result, sent

    return SimpleNamespace(plan=plan, schedule=schedule, baseline=baseline, attempts=attempts,
                           alias=alias, acquire=acquire, gateway=gateway)


@pytest.mark.asyncio
async def test_contract_screen_dispatches_and_replays_the_same_subsequence(screen_replay):
    output, sent = await screen_replay.acquire(screen_replay.plan)
    schedule = screen_replay.schedule
    assert sent == [f"Synthetic case {i}" for i in range(30)
                    if schedule[i].contract != screen.CONTRACTS[0] or i in (0, 1, 6)]
    assert len(sent) == 23 and output["status"] == "pass"
    scores = output["models"][screen_replay.alias]["contracts"]
    assert [scores[contract]["outcome"] for contract in screen.CONTRACTS] == ["eliminated", "survives", "survives"]


@pytest.mark.asyncio
async def test_continuation_dispatches_only_eligible_remaining_rows_and_never_relaunches(screen_replay):
    from genesis.eval.qualification import screen_plan, screen_progress, screen_resume

    data = screen_replay
    progress = screen_progress.ArmProgress(data.schedule, data.baseline, independent=True)
    progress.record(0, True)
    progress.record(1, True)
    progress.skip_acquired((0, 1, 2))
    progress.quarantine(screen.CONTRACTS[1])
    resumed = [row for index, row in enumerate(data.attempts) if progress.pending(index)]
    resume = screen_resume.Resume({data.alias: progress}, {data.alias: resumed}, {data.alias: 2},
                                  (data.alias, screen.CONTRACTS[1]), Decimal("0.1"))
    plan = {**data.plan, "version": 3, "protocol": screen_plan.RESUME_PROTOCOL, "max_new_attempts": len(resumed)}
    output, sent = await data.acquire(plan, resume=resume)
    assert sent == [f"Synthetic case {i}" for i in range(30)
                    if i == 6 or data.schedule[i].contract == screen.CONTRACTS[2]]
    assert len(sent) == 11 and output["status"] == "incomplete"
    assert output["continuation"]["retained_verified_attempts"] == {data.alias: 2}
    scores = output["models"][data.alias]["contracts"]
    assert [scores[contract]["outcome"] for contract in screen.CONTRACTS] == [
        "eliminated", "incomplete", "survives"]
    with pytest.raises(Incomplete, match="already launched"):
        await data.acquire(plan, resume=resume)
    assert len(data.gateway.requests) == 11


def test_exact_combined_budget():
    screen_acquisition.fund(Decimal("5"), Decimal("0.10"), Decimal("3.9"), Decimal("0.99"), Decimal("0.01"))
    with pytest.raises(Incomplete, match="allowance"):
        screen_acquisition.fund(Decimal("5"), Decimal("0.10"), Decimal("3.9"), Decimal("0.99"), Decimal("0.010001"))


def test_durable_reservation_without_dispatch_blocks_whole_study():
    from types import SimpleNamespace

    from genesis.eval.qualification.accounting import State

    states = {"first": SimpleNamespace(state=State(reserved=Decimal("0.01"))),
              "second": SimpleNamespace(state=State())}
    with pytest.raises(Incomplete, match="unresolved"):
        screen_acquisition.checked_states(Decimal("5"), Decimal("0"), states)


def test_cross_arm_generation_collision_is_fatal():
    from genesis.eval.qualification import screen_history

    one = {"spec": {"generation_namespace": "openrouter"}, "receipts": [], "lookups": [],
           "observations": [{"generation_id": "synthetic-generation"}]}
    generations = set()
    screen_history.claim(generations, one)
    with pytest.raises(Incomplete, match="duplicate generation"):
        screen_history.claim(generations, one)
    screen_history.claim(generations, {**one, "spec": {"generation_namespace": "deepseek"}})


def test_prior_generation_collision_keeps_reported_reservation_exposure():
    from genesis.eval.qualification import execution
    from genesis.eval.qualification.accounting import State

    row = {"spec": {"id": "probe", "generation_namespace": "openrouter", "max_charge": "0.02",
                    "request_hash": "a" * 64, "model": "synthetic/model", "upstream": "synthetic"},
           "dispatched": True, "lookups": [], "observations": [{"generation_id": "same"}],
           "receipts": [{"generation_id": "same", "charge": "0.01", "model": "synthetic/model",
                         "upstream": "synthetic"}]}
    states = {"candidate": State(attempts={"probe": row}, settled=Decimal("0.01"))}
    assert execution.cost_report(states)["observed_receipt_cost"] == "0.01"
    report = execution.cost_report(states, prior_generations={("openrouter", "same")})
    assert report["observed_receipt_cost"] == "0"
    assert report["unresolved_attempts"] == report["generation_conflict_attempts"] == 1
    assert report["generation_conflict_reservation_exposure"] == "0.02"


@pytest.fixture
def probe_packet(tmp_path):
    import hashlib

    from genesis.eval.qualification import corpus, pinned, preflight, screen_plan, study_report
    from genesis.eval.qualification.evidence import canonical, digest
    from tests.test_eval.qualification_preflight_fixtures import params

    probes, endpoints = {}, {}
    fingerprint = hashlib.sha256(b"synthetic-only-key").hexdigest()
    messages = [{"role": "user", "content": screen_plan.PROBE_MESSAGE}]
    for alias, upstream in screen_plan.CANDIDATES.items():
        if alias == "deepseek-v4-pro":
            continue
        settings = {**params(), "upstream": upstream}
        charge = str(screen_plan.allocation(alias, messages, 150, (Decimal(1), Decimal(2))))
        attempt = {"id": "synthetic", "alias": alias, "model": alias, "upstream": upstream,
                   "generation_namespace": "openrouter", "endpoint": pinned.ENDPOINT + "/chat/completions",
                   "request_hash": digest(pinned.request_body(alias, settings, corpus.RELEVANCE, messages)),
                   "max_charge": charge, "contract": corpus.RELEVANCE, "case_id": "probe",
                   "version": corpus.versions()[corpus.RELEVANCE], "repetition": 1, "prompt_hash": digest(messages),
                   "credential_mode": "shared_existing", "credential_fingerprint": fingerprint,
                   "receipt_provider": "Synthetic Gateway Display", "provider_identity_evidence": "synthetic"}
        transport = {key: attempt[key] for key in (
            "model", "generation_namespace", "credential_mode", "credential_fingerprint",
            "receipt_provider", "provider_identity_evidence",
        )}
        transport.update(endpoint=pinned.ENDPOINT, params=settings, backend_model=alias, receipt_model=alias)
        attempt.update(backend_model=alias, receipt_model=alias)
        binding = {"transports": {alias: transport}, "admission": {
            "plan": {corpus.RELEVANCE: {"probe": {"messages": messages}}},
        }}
        probes[alias] = {"directory": str(tmp_path / "probe-study" / digest(alias)), "manifest": {
            "version": 2, "budget": charge, "attempts": [attempt], "binding": binding,
        }}
        endpoints[alias] = {"endpoint": {
            "tag": upstream, "model_id": alias, "name": f"Synthetic Gateway Display | {alias}",
            "provider_name": "Synthetic Gateway Display",
            "pricing": {"prompt": "0.000001", "completion": "0.000002"},
        }}
    prices = tmp_path / "prices.json"
    prices.write_bytes(canonical({"models": endpoints}))
    prices.chmod(0o600)
    protocol = screen_plan.PROBE_PROTOCOL
    plan = {"version": 1, "protocol": protocol, "max_new_attempts": 4,
            "combined_allowance": "0.04", "probes": probes, "source": study_report.source_identity(),
            "price_evidence": {"path": str(prices), "sha256": preflight.file_hash(prices)}}
    decision = {"version": 1, "protocol": protocol, "plan_hash": digest(plan),
                "max_new_attempts": 4, "author": "owner", "decision_evidence": "synthetic approval"}
    return plan, decision


def test_gateway_probe_checks_owner_decision_and_exact_plan(probe_packet):
    from genesis.eval.qualification import lineage, screen_plan

    plan, decision = probe_packet
    ref = plan["price_evidence"]
    with lineage.Frozen(ref["path"], ref["sha256"]) as prices:
        screen_plan.verify_probe_authority(plan, decision, prices)
        for change in ({"max_new_attempts": 3}, {"plan_hash": "a" * 64}, {"author": "grader"}):
            with pytest.raises(Incomplete, match="approval"):
                screen_plan.verify_probe_authority(plan, {**decision, **change}, prices)
        with pytest.raises(Incomplete, match="allowance"):
            screen_plan.verify_probe_plan({**plan, "combined_allowance": "0"}, prices)
        manifest = next(iter(plan["probes"].values()))["manifest"]
        manifest["budget"] = manifest["attempts"][0]["max_charge"] = "0.000001"
        with pytest.raises(Incomplete, match="allocation"):
            screen_plan.verify_probe_plan(plan, prices)


@pytest.mark.asyncio
@pytest.mark.parametrize("generation_header", [True, False])
async def test_gateway_probe_uses_actual_wire_and_never_relaunches(tmp_path, monkeypatch, probe_packet, generation_header):
    import json
    import socket

    import httpx

    from genesis.eval.qualification import pinned, screen_probe
    from genesis.eval.qualification.evidence import canonical
    from tests.test_eval.qualification_transport_fixtures import Gateway

    tmp_path.chmod(0o700)
    home = tmp_path / "home"
    (home / ".genesis").mkdir(parents=True, mode=0o700)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv(pinned.KEY_ENV, raising=False)
    for method in ("connect", "connect_ex"):
        monkeypatch.setattr(socket.socket, method, lambda *_: pytest.fail("network forbidden"))
    plan, decision = probe_packet
    plan_path, decision_path = tmp_path / "plan.json", tmp_path / "decision.json"
    for path, item in ((plan_path, plan), (decision_path, decision)):
        path.write_bytes(canonical(item))
        path.chmod(0o600)
    gateway = Gateway(answer='{"relevance":0.75}')

    def respond(request):
        result = gateway(request)
        if request.method == "POST" and generation_header:
            result.headers["x-generation-id"] = result.json()["id"]
        return result

    transport = httpx.MockTransport(respond)
    assert (await screen_probe.process(plan_path, transport=transport))["max_new_attempts"] == 4
    assert not gateway.requests
    monkeypatch.setenv(pinned.KEY_ENV, "synthetic-only-key")
    if generation_header:
        assert (await screen_probe.process(plan_path, decision_path, transport=transport))["verified"] == 4
        assert len(gateway.requests) == gateway.receipt_reads == 4
        assert all(json.loads(request.content)["provider"]["allow_fallbacks"] is False for request in gateway.requests)
    else:
        with pytest.raises(Incomplete, match="receipt pin"):
            await screen_probe.process(plan_path, decision_path, transport=transport)
        assert len(gateway.requests) == gateway.receipt_reads == 1
    with pytest.raises(Incomplete, match="already launched"):
        await screen_probe.process(plan_path, decision_path, transport=transport)


def test_final_source_census_rechecks_checkout_membership(monkeypatch):
    from genesis.eval.qualification import preflight, study_report

    source = {"source_commit": "original"}
    production = {"original.py": "a" * 64}
    census = screen_acquisition.SourceCensus(source, production)
    monkeypatch.setattr(study_report, "source_identity", lambda: source)
    monkeypatch.setattr(preflight, "production_modules", lambda: ())
    monkeypatch.setattr(preflight, "production_source_inventory", lambda _: production)
    census.check(final=True)
    monkeypatch.setattr(preflight, "production_source_inventory", lambda _: {**production, "new.py": "b" * 64})
    census.check()
    with pytest.raises(Incomplete, match="source population changed"):
        census.check(final=True)


def test_exact_plan_consent_and_cli_require_spending_decision():
    from genesis.eval.qualification import screen_plan
    from genesis.eval.qualification.__main__ import parser
    from genesis.eval.qualification.evidence import digest

    args = ["screen-run", "--corpus", "corpus", "--temp-root", "tmp", "--screen-plan", "plan.json"]
    with pytest.raises(SystemExit):
        parser().parse_args(args)
    assert parser().parse_args([*args, "--spending-approval", "approved.json"]).spending_approval.name == "approved.json"
    plan = {"combined_allowance": "5", "protocol": screen_plan.PROTOCOL}
    approval = {"version": 1, "protocol": screen_plan.PROTOCOL, "plan_hash": digest(plan),
                "author": "owner", "max_new_attempts": 150, "decision_evidence": "synthetic approval"}
    screen_plan.verify_consent(plan, approval)
    for change in ({"max_new_attempts": 151}, {"plan_hash": "a" * 64}, {"author": "grader"}):
        with pytest.raises(Incomplete, match="approval"):
            screen_plan.verify_consent(plan, {**approval, **change})
    plan.update(protocol=screen_plan.RESUME_PROTOCOL, max_new_attempts=78)
    approval.update(protocol=plan["protocol"], max_new_attempts=78, plan_hash=digest(plan))
    screen_plan.verify_consent(plan, approval)
    with pytest.raises(Incomplete, match="approval"):
        screen_plan.verify_consent(plan, {**approval, "max_new_attempts": 150})


def test_native_rates_bind_the_pro_column_even_when_flash_is_cheaper():
    from genesis.eval.qualification import screen_plan

    table = b"""<table>
    <tr><td>MODEL</td><td>deepseek-flash</td><td>deepseek-v4-pro</td></tr>
    <tr><td>PRICING</td><td>1M INPUT TOKENS (CACHE HIT)</td><td>OFF-PEAK</td><td>$0.01</td><td>$0.02</td></tr>
    <tr><td>PEAK</td><td>$0.02</td><td>$0.04</td></tr>
    <tr><td>1M INPUT TOKENS (CACHE MISS)</td><td>OFF-PEAK</td><td>$0.1</td><td>$0.5</td></tr>
    <tr><td>PEAK</td><td>$0.2</td><td>$1</td></tr>
    <tr><td>1M OUTPUT TOKENS</td><td>OFF-PEAK</td><td>$0.2</td><td>$1.5</td></tr>
    <tr><td>PEAK</td><td>$0.4</td><td>$3</td></tr></table>"""
    expected = {"off_peak": {"prompt_cache_hit": Decimal("0.02"), "prompt_cache_miss": Decimal("0.5"),
                             "completion": Decimal("1.5")},
                "peak": {"prompt_cache_hit": Decimal("0.04"), "prompt_cache_miss": Decimal("1"),
                         "completion": Decimal("3")}}
    assert screen_plan.native_rates(table) == expected
    with pytest.raises(Incomplete, match="structure"):
        screen_plan.native_rates(table.replace(b"OFF-PEAK", b"changed"))
    messages = [{"role": "user", "content": "A"}]
    assert screen_plan.allocation("deepseek-v4-pro", messages, 150, (Decimal("1"), Decimal("3"))) == Decimal("0.000633")


def test_gateway_refusal_with_grade_stops_the_arm():
    observation = {"finish_reason": "stop", "raw_body": """
        {"choices":[{"finish_reason":"stop","message":{"refusal":"synthetic","content":"grade"}}],
         "usage":{"completion_tokens":1,"completion_tokens_details":null}}"""}
    assert not screen_acquisition.usable_answer(observation, {"max_tokens": 150})
    observation["raw_body"] = observation["raw_body"].replace('"refusal":"synthetic",', "")
    assert screen_acquisition.usable_answer(observation, {"max_tokens": 150})


def test_history_requires_the_baseline_owners_full_liability_census():
    from types import SimpleNamespace

    from genesis.eval.qualification import screen_history
    from genesis.eval.qualification.evidence import canonical

    prior = {"journal_sha256": "a" * 64}
    expense = {"sha256": "b" * 64}
    envelope = {"histories": [prior], "expense_evidence": [expense]}
    history = SimpleNamespace(owner=SimpleNamespace(hash="c" * 64),
                              semantic_manifest={"binding": {"session_financial_envelope": envelope}})
    census = SimpleNamespace(reference_set={canonical(prior)}, expense_set={canonical(expense)})
    screen_history._verify_baseline_ancestry(history, census, set())
    for missing in ("reference_set", "expense_set"):
        with pytest.raises(Incomplete, match="historical liabilities"):
            screen_history._verify_baseline_ancestry(history, SimpleNamespace(**{**vars(census), missing: set()}), set())


@pytest.mark.asyncio
async def test_missing_sibling_does_not_hide_the_known_reservation(tmp_path):
    from types import SimpleNamespace

    from genesis.eval.qualification import accounting, screen_plan
    from genesis.eval.qualification.evidence import Campaign, digest

    root = tmp_path / "study"
    plan = {"root": str(root), "combined_allowance": "5"}
    with Campaign(root) as owner:
        owner.append("manifest", manifest={"kind": screen_plan.PROTOCOL, "plan_hash": digest(plan)})
    attempt = {"id": "synthetic", "alias": "first", "model": "synthetic/model", "upstream": "synthetic",
               "generation_namespace": "openrouter", "endpoint": "https://example.invalid",
               "request_hash": "a" * 64, "max_charge": "0.02"}
    manifest = {"version": 2, "budget": "0.02", "attempts": [attempt], "binding": {"study": "test"}}
    with accounting.Journal(screen_acquisition.path_for(root, "first"), manifest) as journal:
        journal.reserve("synthetic")
    result = await screen_acquisition.report(plan, (), {"first": manifest, "missing": {}}, None, {}, {},
                                             [], set(), Decimal("0"), (),
                                             expense_attachments=SimpleNamespace(value=None))
    assert result["status"] == "incomplete"
    assert result["child_evidence_issues"] == {"missing": "missing"}
    assert result["financial"]["journal_accounting"]["first"]["journal_reserved"] == "0.02"
    assert result["detached_expense_evidence"] == {"status": "invalid_or_conflicting"}
    with Campaign(root) as owner:
        owner.append("answer", terminal=None)
    result = await screen_acquisition.report(plan, (), {"first": manifest}, None, {}, {},
                                             [], set(), Decimal("0"), ())
    assert result["closure"] == "interrupted_or_unsealed"
    assert result["financial"]["journal_accounting"]["first"]["journal_reserved"] == "0.02"


async def test_report_rejects_nonregular_owner_before_reading(tmp_path, monkeypatch):
    import os

    from genesis.eval.qualification import preflight

    root = tmp_path / "study"
    root.mkdir(mode=0o700)
    os.mkfifo(root / "answers.jsonl", 0o600)
    monkeypatch.setattr(preflight, "file_hash", lambda _: pytest.fail("owner must use a private descriptor"))
    report = await screen_acquisition.report(
        {"root": str(root)}, (), {}, None, {}, {}, [], set(), Decimal(0), (),
    )
    assert report["closure"] == "unreadable"


def test_detached_expense_is_bound_to_the_current_attempt(tmp_path):
    from genesis.eval.qualification import preflight, screen_history
    from genesis.eval.qualification.accounting import State

    raw = tmp_path / "receipt.json"
    raw.write_text('{"data":{"id":"gen","model":"mock/model","provider_name":"Mock","total_cost":0.01}}')
    raw.chmod(0o600)
    attempt = {"spec": {"id": "attempt", "generation_namespace": "openrouter", "request_hash": "a" * 64,
                        "model": "mock/model", "receipt_provider": "Mock", "upstream": "mock", "max_charge": "0.02"},
               "dispatched": True, "observations": [{"generation_id": "gen"}], "receipts": [], "lookups": []}
    state = State(attempts={"attempt": attempt}, reserved=Decimal("0.02"))
    entry = {"journal_sha256": "b" * 64, "attempt": "attempt", "path": str(raw),
             "sha256": preflight.file_hash(raw), "request_hash": "a" * 64,
             "generation_id": "gen", "model": "mock/model", "provider": "Mock"}
    states, hashes, stamps = {"arm": state}, {"arm": entry["journal_sha256"]}, []
    assert screen_history.recovered_expenses([entry], states, hashes, stamps) == {
        "verified_attachments": 1, "recorded_charges": "0.01", "above_allocation": 0,
    }
    assert state.reserved == Decimal("0.02") and not attempt["receipts"]
    attempt["spec"]["max_charge"] = "0.009"
    assert screen_history.recovered_expenses([entry], states, hashes, stamps)["above_allocation"] == 1
    with pytest.raises(Incomplete, match="unique current attempt"):
        screen_history.recovered_expenses([entry, entry], states, hashes, stamps)
    with pytest.raises(Incomplete, match="conflicting generation ownership"):
        screen_history.recovered_expenses([entry], states, hashes, stamps, conflicts={("openrouter", "gen")})
    attempt["receipts"].append({"generation_id": "gen", "model": "mock/model", "upstream": "mock", "charge": "0.011"})
    with pytest.raises(Incomplete, match="expenses disagree"):
        screen_history.recovered_expenses([entry], states, hashes, stamps)


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", [
    None, "stale-sibling", "wrong-consent", "duplicate-generation", "changed-wire", "unresolved-receipt",
])
async def test_gateway_probe_continues_only_unopened_arms(probe_packet, tmp_path, monkeypatch, problem):
    import copy
    import json
    import socket
    from contextlib import ExitStack
    from pathlib import Path

    import httpx

    from genesis.eval.qualification import (
        accounting,
        pinned,
        preflight,
        screen_plan,
        screen_probe,
        screen_probe_lineage,
    )
    from genesis.eval.qualification.evidence import Campaign, canonical, digest
    from tests.test_eval.qualification_transport_fixtures import Gateway

    tmp_path.chmod(0o700)
    home = tmp_path / "home"
    (home / ".genesis").mkdir(parents=True, mode=0o700)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv(pinned.KEY_ENV, "synthetic-only-key")
    monkeypatch.setattr(pinned, "RECEIPT_WAIT_INTERVAL", 0)
    monkeypatch.setattr(pinned, "RECEIPT_WAIT_READS", 3)
    for name in ("connect", "connect_ex"):
        monkeypatch.setattr(socket.socket, name, lambda *_: pytest.fail("network forbidden"))
    original, original_decision = probe_packet

    def write(name, data):
        path = tmp_path / name
        path.write_bytes(canonical(data))
        path.chmod(0o600)
        return path

    def frozen(path):
        return {"path": str(path), "sha256": preflight.file_hash(path)}

    def evidence(alias, plan, decision):
        directory = Path(plan["probes"][alias]["directory"])
        manifest = screen_plan.authorized_probe_manifest(alias, plan, decision)
        return {"directory": str(directory), "closure": None, "manifest_hash": digest(manifest),
                "journal_sha256": preflight.file_hash(directory / "answers.jsonl")}

    original_path = write("original.json", original)
    original_decision_path = write("original-decision.json", original_decision)
    first = min(original["probes"])
    manifest = screen_plan.authorized_probe_manifest(first, original, original_decision)
    first_dir = Path(original["probes"][first]["directory"])
    original_root = first_dir.parent
    new_root = original_root.with_name(original_root.name + "-continuation")
    gateway = Gateway(answer='{"relevance":0.75}')
    reads = {}
    phase = "original"

    def respond(request):
        if request.method == "GET":
            generation = request.url.params["id"]
            reads[generation] = reads.get(generation, 0) + 1
            if reads[generation] == 1 or (phase == "continuation" and problem == "unresolved-receipt"):
                return httpx.Response(404, json={"error": {"message": "synthetic delayed receipt"}})
            return gateway(request)
        response = gateway(request)
        raw = response.json()
        if phase == "continuation" and problem == "duplicate-generation":
            generated = raw["id"]
            raw["id"] = "gen-1"
            gateway.generations["gen-1"] = {**gateway.generations[generated], "id": "gen-1"}
            response = httpx.Response(200, json=raw)
        response.headers["x-generation-id"] = raw["id"]
        return response

    transport = httpx.MockTransport(respond)
    with pytest.raises(pinned.LocalFailure, match="billing GET failed"):
        await screen_probe.process(original_path, original_decision_path, transport=transport)
    assert len(gateway.requests) == 1 and reads == {"gen-1": 1}
    attempt = manifest["attempts"][0]["id"]
    with accounting.Journal(first_dir, manifest) as journal:
        await pinned.reconcile(journal, attempt, credential_mode="shared_existing", transport=transport)
        journal.acknowledge(f"failure:{attempt}", "synthetic verified receipt")
    first_proof = evidence(first, original, original_decision)
    prior = {"plan": frozen(original_path), "decision": frozen(original_decision_path),
             "owner": frozen(original_root / "answers.jsonl"), "receipt": first_proof}
    probes = copy.deepcopy({alias: probe for alias, probe in original["probes"].items() if alias != first})
    for alias, probe in probes.items():
        probe["directory"] = str(new_root / digest(alias))
        probe["manifest"]["attempts"][0]["receipt_policy"] = "wait_404"
        probe["manifest"]["binding"]["transports"][alias]["receipt_policy"] = "wait_404"
    protocol = screen_plan.PROBE_CONTINUATION
    continued = {**original, "version": 2, "protocol": protocol, "max_new_attempts": 3,
                 "probes": probes, "prior": prior}
    if problem == "changed-wire":
        # An otherwise admissible attempt coordinate cannot be swapped into a continuation.
        next(iter(probes.values()))["manifest"]["attempts"][0]["id"] = "different-attempt"
    continued_path = write("continued.json", continued)
    continued_path.write_text(json.dumps({**continued, "probes": dict(reversed(sorted(probes.items())))}))
    continued_decision = {**original_decision, "protocol": protocol, "plan_hash": digest(continued),
                          "max_new_attempts": 3}
    continued_decision_path = write("continued-decision.json", continued_decision)
    phase = "continuation"
    if problem in ("stale-sibling", "wrong-consent", "changed-wire"):
        expected = {"stale-sibling": "child census", "wrong-consent": "approval",
                    "changed-wire": "changed a planned probe"}[problem]
        if problem == "stale-sibling":
            missing = next(iter(probes))
            Path(original["probes"][missing]["directory"]).mkdir(mode=0o700)
        bad_consent = original_decision_path if problem == "wrong-consent" else continued_decision_path
        with pytest.raises(Incomplete, match=expected):
            await screen_probe.process(continued_path, bad_consent, transport=transport)
        assert len(gateway.requests) == 1 and not new_root.exists()
        return
    admission = await screen_probe.process(continued_path, transport=transport)
    assert admission["max_new_attempts"] == 3 and admission["carried_proofs"] == 1
    assert len(gateway.requests) == 1
    if problem in ("duplicate-generation", "unresolved-receipt"):
        expected = "duplicate generation" if problem == "duplicate-generation" else "billing GET failed"
        with pytest.raises(Incomplete, match=expected):
            await screen_probe.process(continued_path, continued_decision_path, transport=transport)
        assert len(gateway.requests) == 2
        assert Campaign.read(new_root).lines[-1]["kind"] == "failure"
        if problem == "unresolved-receipt":
            posted_alias = json.loads(gateway.requests[-1].content)["model"]
            directory = new_root / digest(posted_alias)
            state = accounting.reconstruct(Campaign.read(directory).lines)
            assert reads == {"gen-1": 2, "gen-2": 3}
            assert state.settled == 0 and state.reserved == Decimal(probes[posted_alias]["manifest"]["budget"])
        with pytest.raises(Incomplete, match="already launched"):
            await screen_probe.process(continued_path, continued_decision_path, transport=transport)
        return
    result = await screen_probe.process(continued_path, continued_decision_path, transport=transport)
    assert result["verified"] == 3
    post_models = [json.loads(r.content)["model"] for r in gateway.requests]
    assert post_models == sorted(original["probes"])
    assert reads == {f"gen-{i}": 2 for i in range(1, 5)}
    assert evidence(first, original, original_decision) == first_proof
    refs = {"plan": frozen(continued_path), "decision": frozen(continued_decision_path),
            "owner": frozen(new_root / "answers.jsonl")}
    proofs = {first: first_proof, **{alias: evidence(alias, continued, continued_decision) for alias in probes}}
    with ExitStack() as stack:
        retained = screen_probe_lineage.screen_authorities(stack, refs, proofs, [])
        assert retained[first] == (original, original_decision)
        assert all(retained[a] == (continued, continued_decision) for a in probes)
    changed_alias = next(iter(probes))
    changed_proof = {**proofs, changed_alias: {**proofs[changed_alias], "journal_sha256": "0" * 64}}
    with ExitStack() as stack, pytest.raises(Incomplete, match="verified closure"):
        screen_probe_lineage.screen_authorities(stack, refs, changed_proof, [])
    with pytest.raises(Incomplete, match="already launched"):
        await screen_probe.process(continued_path, continued_decision_path, transport=transport)
    owner_file = new_root / "answers.jsonl"
    owner_file.write_bytes(owner_file.read_bytes().splitlines(keepends=True)[0])
    refs["owner"] = frozen(owner_file)
    with ExitStack() as stack, pytest.raises(Incomplete, match="verified closure"):
        screen_probe_lineage.screen_authorities(stack, refs, proofs, [])
