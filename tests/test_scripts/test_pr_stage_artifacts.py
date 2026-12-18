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


def _review(login, state="COMMENTED", **extra):
    return {"author": {"login": login}, "state": state, **extra}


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


def test_zero_count_runs_are_not_red_green_evidence():
    for body in ["Before: 0 failed\nAfter: 10 passed",
                 "Before: 1 failed\nAfter: 0 passed, 1 failed",
                 "0 failed before the fix; 10 passed after the fix",
                 # Variable whitespace between count and word is still a count.
                 "Before: 0  failed\nAfter: 10 passed",
                 "Before: 1 failed\nAfter: 0  passed",
                 "Before: 0\tfailed\nAfter: 10 passed",
                 "0   failed before the fix; 10 passed after the fix"]:
        row = mod.detect(_pr(body))
        assert row["artifacts"]["failing_then_passing_test"] is False, body
    zero = mod.detect(_pr("Before: 0 failed; After: 10 passed"))
    assert zero["evidence"]["failing_then_passing_test"]["fail_before"] is False
    # The valid counted case still counts on both sides.
    valid = mod.detect(_pr("Before: 1 failed\nAfter: 10 passed"))
    assert valid["artifacts"]["failing_then_passing_test"] is True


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


def test_reply_only_blank_commented_review_does_not_count():
    # A blank COMMENTED record with no top-level comment is a thread reply.
    reply = _pr(reviews=[_review("alice", body="", top_level=[])])
    assert mod.detect(reply)["artifacts"]["independent_review"] is False
    # Dismissed review followed by that reviewer's reply still does not count.
    dismissed_then_reply = _pr(reviews=[_review("alice", "DISMISSED", body="no"),
                                        _review("alice", body="", top_level=[])])
    assert mod.detect(dismissed_then_reply)["artifacts"]["independent_review"] is False
    # A blank body present with no top-level information is treated the same.
    blank = _pr(reviews=[_review("alice", body="")])
    assert mod.detect(blank)["artifacts"]["independent_review"] is False


def test_inline_only_and_empty_approval_still_count():
    inline = _pr(reviews=[_review("alice", body="", top_level=["inline"])])
    assert mod.detect(inline)["artifacts"]["independent_review"] is True
    approved = _pr(reviews=[_review("alice", "APPROVED", body="", top_level=[])])
    assert mod.detect(approved)["artifacts"]["independent_review"] is True
    with_body = _pr(reviews=[_review("alice", body="looks good")])
    assert mod.detect(with_body)["artifacts"]["independent_review"] is True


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

def _fake_gh(pool, *, created_at=None, calls=None, batches=None):
    """Stand-in for mod._sh over `gh search prs` + `gh pr view` + repo view."""
    import json as _json
    from datetime import datetime as _dt

    def fake(*args):
        if args[1] == "repo":
            return _json.dumps({"createdAt": created_at or "2020-01-01T00:00:00Z"})
        if args[1] == "search":
            if calls is not None:
                calls.append(args)
            assert args[args.index("--sort") + 1] == "created"
            assert args[args.index("--order") + 1] == "desc"
            limit = int(args[args.index("--limit") + 1])
            ranged = next(a for a in args if a.startswith("merged:"))
            start_s, end_s = ranged[len("merged:"):].split("..")
            start = _dt.fromisoformat(start_s.replace("Z", "+00:00"))
            end = _dt.fromisoformat(end_s.replace("Z", "+00:00"))
            cursor, inclusive = None, False
            for a in args:
                if a.startswith("created:<="):
                    cursor, inclusive = a[len("created:<="):], True
                elif a.startswith("created:<"):
                    cursor = a[len("created:<"):]
            rows = [p for p in pool
                    if start <= _dt.fromisoformat(p["closedAt"].replace("Z", "+00:00")) <= end
                    and (cursor is None or p["createdAt"] < cursor
                         or (inclusive and p["createdAt"] == cursor))]
            rows.sort(key=lambda p: p["createdAt"], reverse=True)
            if batches is not None:
                batches.append([p["number"] for p in rows[:limit]])
            return _json.dumps(rows[:limit])
        if args[1] == "pr":  # gh pr view <n> ...
            num = int(args[3])
            src = next(p for p in pool if p["number"] == num)
            return _json.dumps({**src, "mergedAt": src["closedAt"],
                                "files": [{"path": "src/a.py"}], "comments": [], "reviews": []})
        raise AssertionError(args)

    return fake


def test_fetch_selects_by_merge_time_not_creation_time(monkeypatch):
    from datetime import UTC, datetime, timedelta
    today = datetime.now(UTC)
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
    from datetime import UTC, datetime, timedelta
    today = datetime.now(UTC)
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


def test_fetch_preserves_prs_sharing_pagination_cursor_timestamp(monkeypatch):
    from datetime import UTC, datetime, timedelta
    today = datetime.now(UTC)
    def iso(dt):
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    tied_created = iso(today - timedelta(days=2))
    # 49 PRs created within the last hour (all newer than the tied pair) fill
    # the first batch with only one tied PR; number 51 is omitted from batch 1
    # and merged most recently, so it must win the limit-1 sample.
    pool = [{"number": i, "title": "t", "body": "", "author": {"login": "o"},
             "createdAt": iso(today - timedelta(minutes=i)),
             "closedAt": iso(today - timedelta(minutes=i, hours=1))}
            for i in range(1, 50)]
    pool += [
        {"number": 50, "title": "tied-a", "body": "", "author": {"login": "o"},
         "createdAt": tied_created, "closedAt": iso(today - timedelta(days=1))},
        {"number": 51, "title": "tied-b", "body": "", "author": {"login": "o"},
         "createdAt": tied_created, "closedAt": iso(today)},
    ]
    batches = []
    monkeypatch.setattr(mod, "_sh", _fake_gh(pool, batches=batches))
    got = mod.fetch_prs("o/r", "main", 1)
    assert 50 in batches[0] and 51 not in batches[0]
    assert [p["number"] for p in got] == [51]


def test_fetch_preserves_full_batch_sharing_one_created_timestamp(monkeypatch):
    from datetime import UTC, datetime, timedelta
    today = datetime.now(UTC)
    def iso(dt):
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    tied = iso(today - timedelta(days=2))
    # 60 PRs share one createdAt (> one 50-row batch), merged over ~2.5 days.
    pool = [{"number": i, "title": "t", "body": "", "author": {"login": "o"},
             "createdAt": tied, "closedAt": iso(today - timedelta(hours=i))}
            for i in range(60)]
    monkeypatch.setattr(mod, "_sh", _fake_gh(pool))
    got = mod.fetch_prs("o/r", "main", 60)
    assert sorted(p["number"] for p in got) == list(range(60))


def test_fetch_walks_past_520_windows_when_repo_older_than_10_years(monkeypatch):
    from datetime import UTC, datetime, timedelta
    today = datetime.now(UTC)
    def iso(dt):
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    merged_long_ago = today - timedelta(days=4015)  # ~11 years: beyond 520 weeks
    pool = [{"number": 1, "title": "t", "body": "", "author": {"login": "o"},
             "createdAt": iso(merged_long_ago - timedelta(days=10)),
             "closedAt": iso(merged_long_ago)}]
    calls = []
    monkeypatch.setattr(mod, "_sh", _fake_gh(pool, created_at=iso(today - timedelta(days=4030)), calls=calls))
    got = mod.fetch_prs("o/r", "main", 10)
    assert [p["number"] for p in got] == [1]
    assert len(calls) > 520


def test_fetch_stops_at_repository_creation(monkeypatch):
    from datetime import UTC, datetime, timedelta
    today = datetime.now(UTC)
    def iso(dt):
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    pool = [{"number": i + 1, "title": "t", "body": "", "author": {"login": "o"},
             "createdAt": iso(today - timedelta(days=i)),
             "closedAt": iso(today - timedelta(days=i))}
            for i in (0, 1)]
    calls = []
    monkeypatch.setattr(mod, "_sh", _fake_gh(pool, created_at=iso(today - timedelta(days=21)), calls=calls))
    got = mod.fetch_prs("o/r", "main", 10)
    assert sorted(p["number"] for p in got) == [1, 2]
    # Weekly windows back to the repo creation date (~4), not hundreds.
    assert len(calls) <= 5


@pytest.mark.parametrize("top,expected", [([], False), (["c1"], True)])
def test_fetch_attaches_top_level_to_blank_commented_review(monkeypatch, top, expected):
    import json as _json
    from datetime import UTC, datetime, timedelta
    today = datetime.now(UTC)
    def iso(dt):
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    pool = [{"number": 1, "title": "t", "body": "", "author": {"login": "o"},
             "createdAt": iso(today - timedelta(days=1)), "closedAt": iso(today)}]

    def fake(*args):
        if args[1] == "repo":
            return _json.dumps({"createdAt": iso(today - timedelta(days=30))})
        if args[1] == "search":
            return _json.dumps([] if any(a.startswith("created:<=") for a in args) else pool)
        if args[1] == "api":  # gh api graphql: review top-level comments
            nodes = [{"id": "PRR_1", "comments": {"nodes": [{"id": c, "replyTo": None} for c in top]}}]
            return _json.dumps({"data": {"repository": {"pullRequest": {"reviews": {"nodes": nodes}}}}})
        if args[1] == "pr":
            return _json.dumps({**pool[0], "mergedAt": pool[0]["closedAt"], "files": [{"path": "src/a.py"}],
                                "comments": [], "reviews": [{"id": "PRR_1", "author": {"login": "alice"},
                                                             "state": "COMMENTED", "body": ""}]})
        raise AssertionError(args)

    monkeypatch.setattr(mod, "_sh", fake)
    got = mod.fetch_prs("o/r", "main", 1)
    assert mod.detect(got[0])["artifacts"]["independent_review"] is expected


def _fetch_with_reviews(monkeypatch, reviews, *, api_raises=False):
    import json as _json
    from datetime import UTC, datetime, timedelta
    today = datetime.now(UTC)
    def iso(dt):
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    pool = [{"number": 1, "title": "t", "body": "", "author": {"login": "o"},
             "createdAt": iso(today - timedelta(days=1)), "closedAt": iso(today)}]

    def fake(*args):
        if args[1] == "repo":
            return _json.dumps({"createdAt": iso(today - timedelta(days=30))})
        if args[1] == "search":
            return _json.dumps([] if any(a.startswith("created:<=") for a in args) else pool)
        if args[1] == "api":
            if api_raises:
                raise RuntimeError("gh graphql failed")
            nodes = [{"id": "PRR_human", "comments": {"nodes": []}},
                     {"id": "PRR_bot", "comments": {"nodes": [{"id": "c9", "replyTo": None}]}}]
            return _json.dumps({"data": {"repository": {"pullRequest": {"reviews": {"nodes": nodes}}}}})
        if args[1] == "pr":
            return _json.dumps({**pool[0], "mergedAt": pool[0]["closedAt"], "files": [{"path": "src/a.py"}],
                                "comments": [], "reviews": reviews})
        raise AssertionError(args)

    monkeypatch.setattr(mod, "_sh", fake)
    return mod.fetch_prs("o/r", "main", 1)[0]


def test_fetch_attaches_top_level_despite_definite_review(monkeypatch):
    # A definite human approval must not skip the lookup other reviews need:
    # the bot's blank inline-only review still needs its own classification.
    reviews = [{"id": "PRR_human", "author": {"login": "alice"}, "state": "APPROVED", "body": "ok"},
               {"id": "PRR_bot", "author": {"login": "coderabbitai"}, "state": "COMMENTED", "body": ""}]
    got = _fetch_with_reviews(monkeypatch, reviews)
    assert mod.detect(got)["evidence"]["independent_review"] == {"any": True, "human": True, "bot": True}


def test_failed_top_level_lookup_does_not_classify_blank_review_as_reply(monkeypatch):
    reviews = [{"id": "PRR_bot", "author": {"login": "alice"}, "state": "COMMENTED", "body": ""}]
    got = _fetch_with_reviews(monkeypatch, reviews, api_raises=True)
    assert mod.detect(got)["artifacts"]["independent_review"] is True
