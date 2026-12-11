"""Synthetic judge-screen strata, fixed selection and early-stop policy."""

from copy import deepcopy

import pytest

from genesis.eval.qualification import screen
from genesis.eval.qualification.__main__ import parser
from genesis.eval.qualification.evidence import Incomplete, digest
from tests.test_eval.qualification_fixtures import small_corpus

FROZEN_FIXTURE_DIGEST = "ecc0426ed92f33a4efa84180bb0cab694ff44bd6ddfbd0e96987464b5584976c"


@pytest.fixture
def checked_corpus():
    cases = small_corpus(per_class=6)
    plan = {
        name: {case["id"]: {"prompt_hash": digest(case["id"])} for case in rows}
        for name, rows in cases.items()
    }
    return cases, {"complete": True, "corpus_hash": digest(cases), "plan": plan}


def test_selection_reproduces_frozen_rank(checked_corpus):
    cases, checked = checked_corpus
    picked = screen.select(cases, checked)
    assert len(picked) == len({(c.contract, c.case_id) for c in picked}) == 30
    assert picked[0].contract == "j9_relevance"
    assert picked[0].case_id == "relevance-False2"
    for name in screen.CONTRACTS:
        for label in (False, True):
            assert sum((c.contract, c.label) == (name, label) for c in picked) == 5
    report = screen.check(cases, checked, FROZEN_FIXTURE_DIGEST)
    assert report["status"] == "pass" and report["selected_cases"] == 30
    assert all(c.case_id not in str(report) for c in picked)


def test_holdout_is_disjoint_and_visits_each_class_in_every_wave():
    cases = small_corpus(per_class=20)
    checked = {"complete": True, "corpus_hash": digest(cases), "plan": {
        name: {case["id"]: {"prompt_hash": digest(case["id"])} for case in rows}
        for name, rows in cases.items()
    }}
    original = screen.select(cases, checked)
    holdout = screen.select(cases, checked, holdout_offset=15)
    assert len(holdout) == 30 and set(holdout).isdisjoint(original)
    expected = [(name, label) for name in screen.CONTRACTS for label in (False, True)]
    assert [(c.contract, c.label) for c in holdout] == expected * 5


def test_check_rejects_reordered_contracts(checked_corpus, monkeypatch):
    cases, checked = checked_corpus
    first, second, third = screen.CONTRACTS
    monkeypatch.setattr(screen, "CONTRACTS", (first, third, second))
    with pytest.raises(Incomplete, match="sample changed"):
        screen.check(cases, checked, FROZEN_FIXTURE_DIGEST)


def test_check_rejects_changed_render_or_reference(checked_corpus):
    cases, checked = checked_corpus
    picked = screen.select(cases, checked)
    original = screen.sample_digest(picked)
    changed = deepcopy(checked)
    changed["plan"][picked[0].contract][picked[0].case_id]["prompt_hash"] = "a" * 64
    with pytest.raises(Incomplete, match="sample changed"):
        screen.check(cases, changed, original)
    cases[picked[0].contract].pop()
    with pytest.raises(Incomplete, match="complete admission"):
        screen.check(cases, checked, original)


def test_parser_requires_frozen_selection():
    args = ["screen-check", "--corpus", "corpus", "--temp-root", "tmp"]
    with pytest.raises(SystemExit):
        parser().parse_args(args)
    assert parser().parse_args([*args, "--sample-sha256", "a" * 64]).sample_sha256 == "a" * 64
