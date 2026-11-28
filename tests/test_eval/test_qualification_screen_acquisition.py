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


def test_exact_plan_consent_and_cli_require_spending_decision():
    from genesis.eval.qualification import screen_plan
    from genesis.eval.qualification.__main__ import parser
    from genesis.eval.qualification.evidence import digest

    args = ["screen-run", "--corpus", "corpus", "--temp-root", "tmp", "--screen-plan", "plan.json"]
    with pytest.raises(SystemExit):
        parser().parse_args(args)
    assert parser().parse_args([*args, "--spending-approval", "approved.json"]).spending_approval.name == "approved.json"
    plan = {"combined_allowance": "5"}
    approval = {"version": 1, "protocol": screen_plan.PROTOCOL, "plan_hash": digest(plan),
                "author": "owner", "max_new_attempts": 150, "decision_evidence": "synthetic approval"}
    screen_plan.verify_consent(plan, approval)
    for change in ({"max_new_attempts": 151}, {"plan_hash": "a" * 64}, {"author": "grader"}):
        with pytest.raises(Incomplete, match="approval"):
            screen_plan.verify_consent(plan, {**approval, **change})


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
                                             [], set(), Decimal("0"), ())
    assert result["status"] == "incomplete"
    assert result["child_evidence_issues"] == {"missing": "missing"}
    assert result["financial"]["journal_accounting"]["first"]["journal_reserved"] == "0.02"
