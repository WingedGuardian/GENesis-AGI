"""Tests for scripts/pr_stage_artifacts.py: detectors and denominators (no gh)."""

import importlib.util
import sys
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[2] / "scripts" / "pr_stage_artifacts.py"
_spec = importlib.util.spec_from_file_location("pr_stage_artifacts", _PATH)
mod = importlib.util.module_from_spec(_spec)
sys.modules["pr_stage_artifacts"] = mod
_spec.loader.exec_module(mod)


def _pr(body="", *, number=1, author="Owner", comments=None, reviews=None, files=None, title="change"):
    return {
        "number": number, "title": title, "body": body, "mergedAt": "2026-01-01T00:00:00Z",
        "author": {"login": author},
        "comments": comments or [], "reviews": reviews or [],
        "files": [{"path": p} for p in (files if files is not None else ["src/a.py"])],
    }


def _review(login, state="COMMENTED"):
    return {"author": {"login": login}, "state": state}


# --- spec_or_plan_reference ---------------------------------------------------

@pytest.mark.parametrize("body", ["Fixes #12\nwork", "Closes #3", "see (#45) for context",
                                  "## Premise checks\n1. Observed: ...", "Plan: docs/superpowers/plans/x.md"])
def test_spec_reference_variants(body):
    assert mod.detect(_pr(body))["artifacts"]["spec_or_plan_reference"] is True


def test_spec_reference_absent_and_comment_by_stranger_does_not_count():
    pr = _pr("just a change", comments=[{"author": {"login": "stranger"}, "body": "Fixes #9"}])
    assert mod.detect(_pr("just a change"))["artifacts"]["spec_or_plan_reference"] is False
    assert mod.detect(pr)["artifacts"]["spec_or_plan_reference"] is False


def test_author_comment_text_counts():
    pr = _pr("work", comments=[{"author": {"login": "OWNER"}, "body": "Fixes #9"}])
    assert mod.detect(pr)["artifacts"]["spec_or_plan_reference"] is True


# --- failing_then_passing_test ------------------------------------------------

def test_assert_changed_needs_both_sides_or_explicit_phrase():
    fail_only = mod.detect(_pr("3 tests failed before the fix"))
    pass_only = mod.detect(_pr("all tests pass after the change"))
    both = mod.detect(_pr("tests failed before the fix; 40 passed after the change"))
    explicit = mod.detect(_pr("assert-changed: red on base, green here"))
    assert fail_only["artifacts"]["failing_then_passing_test"] is False
    assert pass_only["artifacts"]["failing_then_passing_test"] is False
    assert both["artifacts"]["failing_then_passing_test"] is True
    assert explicit["artifacts"]["failing_then_passing_test"] is True


def test_assert_changed_count_line_counts_both_sides():
    pr = _pr("base run: 13 failed. this branch: 338 passed")
    assert mod.detect(pr)["artifacts"]["failing_then_passing_test"] is True
    # Repo bodies also write the base count as "13 fail" (observed on #5540).
    bare = _pr("Evidence: base run (13 fail); this branch: 338 passed across the files")
    assert mod.detect(bare)["artifacts"]["failing_then_passing_test"] is True


def test_single_run_summary_is_not_failing_then_passing():
    # One run's summary must not set both sides, and 0 failed is no failure.
    for body in ["1 failed, 42 passed in 0.9s", "0 failed, 42 passed",
                 "before: 1 failed, 42 passed", "after the fix: 1 failed, 42 passed"]:
        row = mod.detect(_pr(body))
        assert row["artifacts"]["failing_then_passing_test"] is False, body
    row = mod.detect(_pr("1 failed, 42 passed in 0.9s"))
    assert row["evidence"]["failing_then_passing_test"]["fail_before"] is False
    assert row["evidence"]["failing_then_passing_test"]["pass_after"] is False


# --- red_cause ----------------------------------------------------------------

def test_red_cause_strict_but_root_cause_is_evidence_only():
    strict = mod.detect(_pr("red_cause: fixture"))
    broad = mod.detect(_pr("the root cause was a stale fixture, test failed"))
    assert strict["artifacts"]["red_cause"] is True
    assert broad["artifacts"]["red_cause"] is False
    assert broad["evidence"]["red_cause"]["root_cause_broad"] is True


def test_red_cause_label_needs_a_failure_nearby():
    labelled = mod.detect(_pr("cause: the test failed on a missing fixture"))
    plain = mod.detect(_pr("cause: documentation is stale"))
    assert labelled["artifacts"]["red_cause"] is True
    assert plain["artifacts"]["red_cause"] is False


# --- independent_review -------------------------------------------------------

def test_independent_review_excludes_author_and_dismissed():
    pr = _pr(reviews=[_review("owner"), _review("other", "DISMISSED")])
    row = mod.detect(pr)
    assert row["artifacts"]["independent_review"] is False
    assert row["evidence"]["independent_review"] == {"any": False, "human": False, "bot": False}


@pytest.mark.parametrize("login,human,bot", [
    ("alice", True, False), ("Alice2", True, False),
    ("coderabbitai", False, True), ("dependabot[bot]", False, True), ("some-bot", False, True),
])
def test_independent_review_human_and_bot(login, human, bot):
    row = mod.detect(_pr(reviews=[_review(login)]))
    assert row["artifacts"]["independent_review"] is True
    assert (row["evidence"]["independent_review"]["human"],
            row["evidence"]["independent_review"]["bot"]) == (human, bot)


def test_independent_review_is_case_insensitive_on_author():
    assert mod.detect(_pr(author="Owner", reviews=[_review("OWNER")]))["artifacts"]["independent_review"] is False


def test_missing_review_author_never_counts():
    pr = _pr(reviews=[{"author": None, "state": "APPROVED"}, {"state": "APPROVED"}])
    assert mod.detect(pr)["artifacts"]["independent_review"] is False


# --- verification_line --------------------------------------------------------

def test_verification_line_variants():
    assert mod.detect(_pr("## Testing\n- 42 passed"))["artifacts"]["verification_line"] is True
    assert mod.detect(_pr("verification: pytest 42 passed"))["artifacts"]["verification_line"] is True
    assert mod.detect(_pr("## Testing\ncovered"))["artifacts"]["verification_line"] is False
    assert mod.detect(_pr("touched the test helper"))["artifacts"]["verification_line"] is False


def test_verification_matching_stops_at_testing_section_boundary():
    body = "## Testing\nNot run.\n## Changes\nClean up unused imports."
    assert mod.detect(_pr(body))["artifacts"]["verification_line"] is False
    assert mod.detect(_pr("## Testing\n- clean\n## Changes\nnothing"))["artifacts"]["verification_line"] is True


def test_standalone_checkmarks_are_verification_results():
    assert mod.detect(_pr("## Testing\n- pytest: ✓"))["artifacts"]["verification_line"] is True
    assert mod.detect(_pr("## Testing\n- pytest: ✗"))["artifacts"]["verification_line"] is True
    assert mod.detect(_pr("## Testing\n- pytest:"))["artifacts"]["verification_line"] is False


# --- eligibility / paths -----------------------------------------------------

@pytest.mark.parametrize("path,code,test", [
    ("src/a.py", True, False), ("scripts/x.sh", True, False),
    ("tests/test_a.py", False, True), ("src/test_a.py", False, True),
    ("docs/guide.md", False, False), ("changelog.d/x.md", False, False),
    # Documentation living under src/ or scripts/ is not a code change.
    ("src/genesis/guardian/DEPLOYMENT.md", False, False),
    ("scripts/notes.md", False, False), ("src/README.rst", False, False),
])
def test_path_classification(path, code, test):
    assert (mod._is_code_path(path), mod._is_test_path(path)) == (code, test)


def test_empty_pr_is_all_false_and_no_crash():
    row = mod.detect({"number": 7, "author": None, "body": None, "comments": None,
                      "reviews": None, "files": None})
    assert row["artifacts"] == {name: False for name in mod.ARTIFACTS}
    assert row["number"] == 7


# --- summarize ----------------------------------------------------------------

def test_summarize_reports_counts_with_denominators():
    rows = [
        mod.detect(_pr("Fixes #1\nfailed before; passed after\nred_cause: x\n## Testing\n3 passed",
                       number=2, reviews=[_review("alice")], files=["src/a.py", "tests/test_a.py"])),
        mod.detect(_pr("nothing recorded", number=1, files=["docs/guide.md"])),
        mod.detect(_pr("## Premise checks\nok", number=3, files=["src/b.py"])),
    ]
    report = mod.summarize(rows, repo="o/r", base="main", limit=3)
    assert report["window"] == {"prs_fetched": 3, "merged_from": "2026-01-01T00:00:00Z",
                                "merged_to": "2026-01-01T00:00:00Z", "pr_numbers": [1, 2, 3]}
    assert (report["artifacts"]["spec_or_plan_reference"]["count"],
            report["artifacts"]["spec_or_plan_reference"]["denominator"]) == (2, 3)
    ftp = report["artifacts"]["failing_then_passing_test"]
    assert ftp["count"] == 1 and ftp["code_changing"] == {"count": 1, "denominator": 2, "rate": 0.5}
    assert report["artifacts"]["independent_review"]["evidence"]["human"] == 1
    assert "| independent_review | 1 | 3 | 33.3% |" in mod.render_markdown(report)


def test_summarize_empty_window_has_none_rates_not_division_errors():
    report = mod.summarize([], repo="o/r", base="main", limit=0)
    assert report["window"]["prs_fetched"] == 0
    assert report["artifacts"]["red_cause"]["rate"] is None
    assert report["artifacts"]["failing_then_passing_test"]["code_changing"]["rate"] is None


# --- fetch_prs: selection by merge time, stable pagination --------------------

def _fake_gh(pool):
    """Stand-in for mod._sh over `gh search prs` + `gh pr view`."""
    import json as _json
    from datetime import datetime as _dt

    def fake(*args):
        if args[1] == "search":
            assert args[args.index("--sort") + 1] == "created"
            assert args[args.index("--order") + 1] == "desc"
            limit = int(args[args.index("--limit") + 1])
            ranged = next(a for a in args if a.startswith("merged:"))
            start_s, end_s = ranged[len("merged:"):].split("..")
            start = _dt.fromisoformat(start_s.replace("Z", "+00:00"))
            end = _dt.fromisoformat(end_s.replace("Z", "+00:00"))
            cursor = next((a[len("created:<"):] for a in args if a.startswith("created:<")), None)
            rows = [p for p in pool
                    if start <= _dt.fromisoformat(p["closedAt"].replace("Z", "+00:00")) <= end
                    and (cursor is None or p["createdAt"] < cursor)]
            rows.sort(key=lambda p: p["createdAt"], reverse=True)
            return _json.dumps(rows[:limit])
        if args[1] == "pr":  # gh pr view <n> ...
            num = int(args[3])
            src = next(p for p in pool if p["number"] == num)
            return _json.dumps({**src, "mergedAt": src["closedAt"],
                                "files": [{"path": "src/a.py"}], "comments": [], "reviews": []})
        raise AssertionError(args)

    return fake


def test_fetch_selects_by_merge_time_not_creation_time(monkeypatch):
    from datetime import datetime, timedelta, timezone
    today = datetime.now(timezone.utc)
    def iso(dt):
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    pool = [
        # Created long ago, merged today: must win a limit-1 sample.
        {"number": 1, "title": "old", "body": "", "author": {"login": "o"},
         "createdAt": iso(today - timedelta(days=300)), "closedAt": iso(today)},
        # Created yesterday, merged yesterday: newer creation, older merge.
        {"number": 2, "title": "new", "body": "", "author": {"login": "o"},
         "createdAt": iso(today - timedelta(days=1)), "closedAt": iso(today - timedelta(days=1))},
    ]
    monkeypatch.setattr(mod, "_sh", _fake_gh(pool))
    got = mod.fetch_prs("o/r", "main", 1)
    assert [p["number"] for p in got] == [1]


def test_fetch_paginates_window_without_discarding(monkeypatch):
    from datetime import datetime, timedelta, timezone
    today = datetime.now(timezone.utc)
    def iso(dt):
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    # 60 PRs merged this week with distinct creation seconds > one batch.
    pool = [{"number": i, "title": "t", "body": "", "author": {"login": "o"},
             "createdAt": iso(today - timedelta(hours=i)),
             "closedAt": iso(today - timedelta(minutes=i))}
            for i in range(1, 61)]
    monkeypatch.setattr(mod, "_sh", _fake_gh(pool))
    got = mod.fetch_prs("o/r", "main", 60)
    assert sorted(p["number"] for p in got) == list(range(1, 61))
