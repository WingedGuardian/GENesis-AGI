"""A reviewer's finished review read from its check run at the head (#4927).

CodeRabbit posts no review object when it finds nothing; its check run says
``success`` "Finished" either way. These shapes are recorded from real PRs
(#4634, #4848, #4880, #4903 accepted; #4740 path-filtered; rate-limited heads),
with synthetic shas."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

_GUARD = Path(__file__).resolve().parents[2] / "scripts" / "hooks" / "git_push_guard.py"
HEAD = "0cd13afeb51025af5dc7bd24df1ffa57cd2babab"
OTHER = "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"
CODERABBIT = "coderabbitai[bot]"
DEVIN = "devin-ai-integration[bot]"


@pytest.fixture(scope="module")
def guard():
    spec = importlib.util.spec_from_file_location("git_push_guard", _GUARD)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run(
    conclusion="success",
    *,
    head=HEAD,
    app_id=347564,
    slug="coderabbitai",
    name="CodeRabbit",
    status="completed",
    title="Finished",
    url="https://app.coderabbit.ai/change-stack/o/r/pull/1?scope=x",
    api_url="https://api.github.com/repos/o/r/check-runs/1",
):
    return {
        "url": api_url,
        "name": name,
        "head_sha": head,
        "status": status,
        "conclusion": conclusion,
        "app": {"id": app_id, "slug": slug},
        "output": {"title": title},
        "details_url": url,
    }


def _runs(*runs, total=None):
    return json.dumps(
        {"total_count": len(runs) if total is None else total, "check_runs": list(runs)}
    )


@pytest.fixture(autouse=True)
def _seams(monkeypatch):
    monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)
    monkeypatch.setenv("_TEST_GH_CODEX_COMMENTS", "")
    monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", "")


def _check(guard, *, substitute=True):
    out: list = []
    block, msg, verified = guard._check_codex_reviewed_head(
        "1", substitute=substitute, substitute_out=out
    )
    return block, msg, verified, out


@pytest.mark.parametrize(
    "runs",
    [
        pytest.param([_run()], id="finished-clean-4903"),
        # #4880: a finished review at head among later rate-limited attempts.
        pytest.param(
            [_run("neutral", title="Review rate limited"), _run(), _run("neutral")],
            id="among-rate-limited-4880",
        ),
    ],
)
def test_a_finished_check_run_at_head_stands_in(guard, monkeypatch, runs):
    monkeypatch.setenv("_TEST_GH_CHECK_RUNS", _runs(*runs))
    block, msg, verified, out = _check(guard)
    assert not block, msg
    assert verified == HEAD, "the merge must stay bound to the head the check run names"
    assert out and out[0]["reviewers"] == [CODERABBIT]


@pytest.mark.parametrize(
    "runs",
    [
        pytest.param([_run("neutral", title="Review rate limited")], id="rate-limited"),
        pytest.param(
            [_run("skipped", title="Path filters excluded 1 file from this review")],
            id="path-filtered-4740",
        ),
        pytest.param([_run("skipped", title="Review paused")], id="paused"),
        pytest.param([_run(app_id=999)], id="foreign-app-same-name"),
        pytest.param([_run(slug="coderabbit-impostor")], id="right-id-wrong-slug"),
        pytest.param([_run(head=OTHER)], id="another-head"),
        pytest.param([_run(None, status="in_progress")], id="still-running"),
        pytest.param([_run(name="CodeRabbit (beta)")], id="another-check-name"),
        pytest.param([], id="none"),
        # A check run belongs to the commit: one made under another PR with the
        # same head reviewed it against that PR's base, not this one's.
        pytest.param(
            [_run(url="https://app.coderabbit.ai/change-stack/o/r/pull/2?scope=x")],
            id="another-prs-run",
        ),
        pytest.param(
            [_run(url="https://app.coderabbit.ai/change-stack/o/r/pull/12?scope=x")],
            id="pr-number-prefix",
        ),
        pytest.param([_run(url=None)], id="no-details-url"),
    ],
)
def test_anything_but_a_finished_run_at_head_from_the_app_counts_nothing(guard, monkeypatch, runs):
    monkeypatch.setenv("_TEST_GH_CHECK_RUNS", _runs(*runs))
    block, msg, _verified, out = _check(guard)
    assert block and not out
    assert "found no other reviewer's review at head" in msg


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param("null", id="failed-read"),
        pytest.param("not json", id="garbage"),
        pytest.param(_runs(*[_run("neutral")] * 99, _run()), id="full-page"),
        pytest.param(_runs(_run(), total=2), id="more-than-returned"),
        pytest.param(
            json.dumps({"total_count": "1", "check_runs": [_run()]}), id="count-not-an-int"
        ),
    ],
)
def test_an_unreadable_or_possibly_truncated_read_counts_nothing(guard, monkeypatch, raw):
    monkeypatch.setenv("_TEST_GH_CHECK_RUNS", raw)
    assert guard._check_run_reviewers_at_head(HEAD, "1") == []
    assert guard._CHECK_RUN_UNREADABLE == [CODERABBIT]


def test_a_failed_check_run_read_leaves_the_review_object_path_working(guard, monkeypatch):
    monkeypatch.setenv("_TEST_GH_CHECK_RUNS", "null")
    monkeypatch.setenv(
        "_TEST_GH_CODEX_REVIEWS",
        json.dumps({"login": DEVIN, "commit_id": HEAD, "body": "Devin Review found 0 issues"}),
    )
    block, msg, _verified, out = _check(guard)
    assert not block, msg
    assert out[0]["reviewers"] == [DEVIN]


def test_both_paths_unite_without_naming_a_reviewer_twice(guard, monkeypatch):
    monkeypatch.setenv("_TEST_GH_CHECK_RUNS", _runs(_run()))
    monkeypatch.setenv(
        "_TEST_GH_CODEX_REVIEWS",
        "\n".join(
            json.dumps(r)
            for r in (
                {"login": DEVIN, "commit_id": HEAD, "body": "Devin Review found 0 issues"},
                {"login": CODERABBIT, "commit_id": HEAD, "body": "Actionable comments posted: 0"},
            )
        ),
    )
    assert guard._substitute_reviewers_at_head("1", HEAD) == ([DEVIN, CODERABBIT], [])


def test_without_the_sigil_a_check_run_unblocks_nothing(guard, monkeypatch):
    monkeypatch.setenv("_TEST_GH_CHECK_RUNS", _runs(_run()))
    block, msg, _verified, out = _check(guard, substitute=False)
    assert block and not out
    assert "substitute-review approval" in msg


def test_check_pr_offers_the_check_run_reviewer(guard, monkeypatch):
    monkeypatch.setenv("_TEST_GH_CHECK_RUNS", _runs(_run()))
    note = guard._substitute_available_note("1")
    assert CODERABBIT in note and "reviewed this head" in note


def test_the_read_asks_for_that_check_on_that_commit(guard, monkeypatch):
    monkeypatch.delenv("_TEST_GH_CHECK_RUNS")
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"] = argv
        seen["timeout"] = kw.get("timeout")
        return subprocess.CompletedProcess(argv, 0, stdout=_runs(_run()), stderr="")

    monkeypatch.setattr(guard.subprocess, "run", fake_run)
    assert guard._check_run_reviewers_at_head(HEAD, "1", repo="o/r") == [CODERABBIT]
    url = seen["argv"][2]
    assert url.startswith(f"repos/o/r/commits/{HEAD}/check-runs?")
    assert "check_name=CodeRabbit" in url and "filter=all" in url and "per_page=100" in url
    assert seen["timeout"] is not None


def test_the_registry_matches_the_measured_app():
    import sys

    sys.path.insert(0, str(_GUARD.parents[1]))
    from review_findings import CHECK_RUN_REVIEWS, KNOWN_FORMATS

    (cr,) = CHECK_RUN_REVIEWS
    assert (cr.login, cr.check_name, cr.app_id, cr.app_slug) == (
        CODERABBIT,
        "CodeRabbit",
        347564,
        "coderabbitai",
    )
    assert cr.login in {f.login for f in KNOWN_FORMATS}, (
        "its findings must be scored by a known parser"
    )


def test_an_unreadable_read_is_said_as_one_not_as_no_review(guard, monkeypatch):
    """Review: a failed read must not tell the session CodeRabbit did not review,
    which is what pushed these merges to # stale-review-override."""
    monkeypatch.setenv("_TEST_GH_CHECK_RUNS", "null")
    block, msg, _verified, _out = _check(guard)
    assert block
    assert "check-run read for coderabbitai[bot] was unreadable" in msg
    assert "ask the owner rather than override" in msg


def test_a_reviewer_the_review_objects_counted_is_not_read_again(guard, monkeypatch):
    calls = []
    real = guard._check_runs_named

    def counting(head, name, repo=None):
        calls.append(name)
        return real(head, name, repo=repo)

    monkeypatch.setattr(guard, "_check_runs_named", counting)
    monkeypatch.setenv(
        "_TEST_GH_CODEX_REVIEWS",
        json.dumps(
            {"login": CODERABBIT, "commit_id": HEAD, "body": "Actionable comments posted: 0"}
        ),
    )
    assert guard._substitute_reviewers_at_head("1", HEAD) == ([CODERABBIT], [])
    assert calls == []


@pytest.mark.parametrize(
    "url",
    [
        pytest.param(
            "https://app.coderabbit.ai/change-stack/o/r/pull/1/files", id="trailing-segment"
        ),
        pytest.param("https://app.coderabbit.ai/review?pr=1", id="number-in-query"),
    ],
)
def test_a_finished_run_whose_link_names_no_readable_pr_is_said_not_counted(
    guard, monkeypatch, url
):
    """If the vendor's link format moves, the refusal must say so instead of
    reading as "CodeRabbit did not review"."""
    monkeypatch.setenv("_TEST_GH_CHECK_RUNS", _runs(_run(url=url)))
    block, msg, _verified, out = _check(guard)
    assert block and not out
    assert "names no pull request this gate can read" in msg


def test_another_repos_link_does_not_bind_when_the_repo_is_known(guard, monkeypatch):
    monkeypatch.setenv("_TEST_GH_CHECK_RUNS", _runs(_run()))
    assert guard._check_run_reviewers_at_head(HEAD, "1", repo="o/r") == [CODERABBIT]
    assert guard._check_run_reviewers_at_head(HEAD, "1", repo="other/repo") == []
    assert guard._CHECK_RUN_UNBOUND == []
    assert [CODERABBIT] == guard._CHECK_RUN_OTHER_REPO
    assert "belongs to another repository" in guard._check_run_trouble()
    assert "format changed" not in guard._check_run_trouble()


def test_check_pr_says_when_the_read_failed(guard, monkeypatch):
    """--check-pr is what a session reads first: a silent row there reads as
    "nobody reviewed", the road to an override."""
    monkeypatch.setenv("_TEST_GH_CHECK_RUNS", "null")
    note = guard._substitute_available_note("1")
    assert "substitute not ruled out" in note and "unreadable" in note


def test_check_pr_stays_silent_when_nothing_was_missed(guard, monkeypatch):
    monkeypatch.setenv("_TEST_GH_CHECK_RUNS", _runs(_run("neutral")))
    assert guard._substitute_available_note("1") == ""


def test_the_repo_in_the_link_matches_case_blind(guard, monkeypatch):
    """Links carry the display case (`OwnerName/RepoName`); `-R owner/repo` is valid."""
    monkeypatch.setenv(
        "_TEST_GH_CHECK_RUNS",
        _runs(_run(url="https://app.coderabbit.ai/change-stack/O/R/pull/1?scope=x")),
    )
    assert guard._check_run_reviewers_at_head(HEAD, "1", repo="o/r") == [CODERABBIT]


def test_a_run_bound_to_another_pr_is_not_called_a_format_change(guard, monkeypatch):
    monkeypatch.setenv(
        "_TEST_GH_CHECK_RUNS",
        _runs(_run(url="https://app.coderabbit.ai/change-stack/o/r/pull/2?scope=x")),
    )
    block, msg, _verified, out = _check(guard)
    assert block and not out
    assert "names no pull request" not in msg and "another repository" not in msg


def test_a_dismissed_review_at_head_is_not_revived_by_its_check_run(guard, monkeypatch):
    """A dismissal is about the review; the check run is the same review (round 1)."""
    monkeypatch.setenv("_TEST_GH_CHECK_RUNS", _runs(_run()))
    monkeypatch.setenv(
        "_TEST_GH_CODEX_REVIEWS",
        json.dumps(
            {
                "login": CODERABBIT,
                "commit_id": HEAD,
                "state": "DISMISSED",
                "body": "Actionable comments posted: 1",
            }
        ),
    )
    assert guard._substitute_reviewers_at_head("1", HEAD) == ([], [])
    # A dismissal on an earlier head says nothing about this one.
    monkeypatch.setenv(
        "_TEST_GH_CODEX_REVIEWS",
        json.dumps(
            {
                "login": CODERABBIT,
                "commit_id": OTHER,
                "state": "DISMISSED",
                "body": "Actionable comments posted: 1",
            }
        ),
    )
    assert guard._substitute_reviewers_at_head("1", HEAD) == ([CODERABBIT], [])


def test_a_malformed_link_is_said_as_unbound_not_a_crash(guard, monkeypatch):
    monkeypatch.setenv("_TEST_GH_CHECK_RUNS", _runs(_run(url="https://[invalid/o/r/pull/1")))
    assert guard._check_run_reviewers_at_head(HEAD, "1") == []
    assert guard._CHECK_RUN_UNBOUND == [CODERABBIT]


def test_a_bare_merge_compares_the_link_with_the_runs_own_repo(guard, monkeypatch):
    """No --repo: the link must name the repository GitHub says the run lives in,
    the same comparison an explicit repo gets (round 1)."""
    monkeypatch.setenv("_TEST_GH_CHECK_RUNS", _runs(_run()))
    assert guard._check_run_reviewers_at_head(HEAD, "1") == [CODERABBIT]
    monkeypatch.setenv(
        "_TEST_GH_CHECK_RUNS",
        _runs(_run(url="https://app.coderabbit.ai/change-stack/other/repo/pull/1?scope=x")),
    )
    assert guard._check_run_reviewers_at_head(HEAD, "1") == []
    assert [CODERABBIT] == guard._CHECK_RUN_OTHER_REPO
    # A run whose own url names no repository is not counted.
    monkeypatch.setenv("_TEST_GH_CHECK_RUNS", _runs(_run(api_url="")))
    assert guard._check_run_reviewers_at_head(HEAD, "1") == []
    assert guard._CHECK_RUN_UNBOUND == [CODERABBIT]
