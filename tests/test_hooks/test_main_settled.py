"""The ``main-settled`` merge-gate row (#5026): merges paced by main's own CI.

Main's CI runs serialized, one concurrency group per ref: one run works, one waits,
and each new push replaces the waiting run. So a red after a burst of merges cannot
be pinned to one PR, and nothing stopped a merge onto a red main. The row blocks:

* at 3 or more commits on main that its CI has not concluded on;
* when main's tip has no run coming (its run was cancelled and nothing is queued);
* when main's newest concluded run is red, unless the PR carries a valid
  ``Main-fix: <run id>`` line.

One function for the report row and the merge arm, like the delivery row. Network
free through the ``_TEST_GH_*`` seams; the conftest's ``_TEST_MAIN_SETTLED`` pin is
cleared per test here.
"""

from __future__ import annotations

import json
import pathlib

import pytest

from tests.conftest import private_module
from tests.test_hooks import test_merge_gate_characterization as ch

_GUARD = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "hooks" / "git_push_guard.py"
gpg = private_module("git_push_guard", _GUARD)

REPO = "example-owner/example-repo"
HEAD = "a" * 40
GREEN = "1" * 40
TIP = "2" * 40
MID = "3" * 40
OLD = "4" * 40
RED_AT = "2026-12-16T10:00:00Z"


def _run(
    rid: int,
    conclusion: str,
    *,
    status: str = "completed",
    sha: str = GREEN,
    created: str = RED_AT,
    event: str = "push",
    attempt: int = 1,
) -> dict:
    return {
        "databaseId": rid,
        "status": status,
        "conclusion": conclusion,
        "headSha": sha,
        "createdAt": created,
        "event": event,
        "attempt": attempt,
    }


def _commit(sha: str, pr: int | None) -> dict:
    subject = f"feat: change {sha[:4]} (#{pr})" if pr else f"chore: direct {sha[:4]}"
    return {"sha": sha, "subject": subject}


@pytest.fixture(autouse=True)
def _live_row(monkeypatch):
    monkeypatch.delenv("_TEST_MAIN_SETTLED", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", REPO)
    monkeypatch.setenv("_TEST_GH_DEFAULT_BRANCH", "main")
    monkeypatch.setenv("_TEST_GH_RUN_FAILED_JOBS", json.dumps(["test (shard 2)"]))
    monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)


def _main(monkeypatch, runs, commits, *, status: str | None = None):
    """Main's run list (newest first) and the commits since its newest concluded run."""
    monkeypatch.setenv("_TEST_GH_MAIN_RUNS", json.dumps(runs))
    monkeypatch.setenv(
        "_TEST_GH_MAIN_COMPARE",
        json.dumps(
            {
                "status": status or ("ahead" if commits else "identical"),
                "ahead_by": len(commits),
                "commits": commits,
            }
        ),
    )


def _row(pr: str = "7", head: str | None = HEAD):
    return gpg._check_main_settled(pr, REPO, head)


# ── the reader table ─────────────────────────────────────────────────────────


def test_a_green_main_with_nothing_since_is_ok(monkeypatch):
    _main(monkeypatch, [_run(50, "success")], [])
    text, ok = _row()
    assert ok, text
    assert text.startswith("ok (")
    assert "run 50" in text and GREEN[:12] in text


def test_two_unsettled_commits_are_still_ok(monkeypatch):
    _main(
        monkeypatch,
        [
            _run(52, "", status="in_progress", sha=TIP),
            _run(51, "cancelled", sha=MID),
            _run(50, "success"),
        ],
        [_commit(MID, 101), _commit(TIP, 102)],
    )
    text, ok = _row()
    assert ok, text
    assert "2 commit(s)" in text


def test_three_unsettled_commits_block_and_name_them_and_the_wait(monkeypatch):
    _main(
        monkeypatch,
        [_run(53, "", status="queued", sha=TIP), _run(50, "success")],
        [_commit(OLD, 101), _commit(MID, None), _commit(TIP, 103)],
    )
    text, ok = _row()
    assert not ok
    first, *detail = text.split("\n")
    assert first.startswith("BLOCK — main has 3 commits its CI has not concluded on")
    body = "\n".join(detail)
    assert f"{OLD[:12]} (#101)" in body
    assert f"{MID[:12]} (no PR number)" in body
    assert f"{TIP[:12]} (#103)" in body
    assert f"python3 scripts/wait_main_ci.py {TIP} --repo {REPO}" in body


def test_the_events_read_are_exactly_the_ci_workflows_main_triggers():
    """The row keeps push, schedule and dispatch runs. If ci.yml gains a trigger that
    runs on main (a merge queue, a repository dispatch), this fails so the set is
    revisited rather than silently ignoring main's newest runs."""
    import yaml

    ci = yaml.safe_load((_GUARD.parents[2] / ".github" / "workflows" / "ci.yml").read_text())
    triggers = set(ci.get("on", ci.get(True)))
    assert triggers - {"pull_request"} == set(gpg._MAIN_SETTLED_EVENTS)
    assert ci["name"] == gpg._MAIN_SETTLED_WORKFLOW


@pytest.mark.parametrize(
    "row",
    [
        {**_run(60, "", status="in_progress", attempt=2), "databaseId": None},
        {**_run(60, "", status="in_progress"), "attempt": None},
    ],
)
def test_a_run_row_the_rerun_rule_cannot_judge_is_could_not_check(monkeypatch, row):
    """Never skipped, so an older green run cannot decide past it."""
    _main(monkeypatch, [row, _run(50, "success", sha=OLD)], [])
    text, ok = _row()
    assert not ok
    assert text.startswith("BLOCK — could not check (a run on main without a readable attempt or id")


def test_a_malformed_tip_run_is_could_not_check(monkeypatch):
    _main(monkeypatch, [{**_run(52, "cancelled", sha=TIP), "databaseId": "x"}, _run(50, "success")], [_commit(TIP, 9)])
    text, ok = _row()
    assert not ok and "the run for main's tip is malformed" in text


def test_a_cancelled_tip_with_nothing_queued_blocks_and_names_the_rerun(monkeypatch):
    _main(
        monkeypatch,
        [_run(52, "cancelled", sha=TIP), _run(50, "success")],
        [_commit(TIP, 102)],
    )
    text, ok = _row()
    assert not ok
    assert text.startswith(f"BLOCK — main's tip {TIP[:12]} has no CI run coming")
    assert f"gh run rerun 52 --repo {REPO}" in text


def test_a_cancelled_tip_with_another_run_coming_is_ok(monkeypatch):
    _main(
        monkeypatch,
        [
            _run(54, "", status="in_progress", sha=TIP, event="schedule"),
            _run(52, "cancelled", sha=TIP),
            _run(50, "success"),
        ],
        [_commit(TIP, 102)],
    )
    assert _row()[1]


def test_a_tip_whose_run_is_not_created_yet_is_ok(monkeypatch):
    _main(monkeypatch, [_run(50, "success")], [_commit(TIP, 102)])
    assert _row()[1]


def test_a_red_main_blocks_with_its_failing_jobs_and_both_exits(monkeypatch):
    _main(monkeypatch, [_run(60, "failure")], [])
    monkeypatch.setenv("_TEST_GH_PR_BODY", "Fixes a thing.\n")
    text, ok = _row()
    assert not ok
    first, *_ = text.split("\n")
    assert first.startswith(
        f"BLOCK — main's newest concluded CI run 60 (head {GREEN[:12]}) is failure"
    )
    assert "failing jobs: test (shard 2)" in text
    assert f"gh run rerun 60 --repo {REPO}" in text
    assert "Main-fix: 60" in text


@pytest.mark.parametrize("red", ["failure", "timed_out", "startup_failure"])
def test_every_red_conclusion_blocks(monkeypatch, red):
    _main(monkeypatch, [_run(60, red)], [])
    monkeypatch.setenv("_TEST_GH_PR_BODY", "")
    assert not _row()[1]


def test_a_red_run_being_rerun_is_judged_by_its_previous_attempt(monkeypatch):
    _main(monkeypatch, [_run(60, "", status="in_progress", attempt=2)], [])
    monkeypatch.setenv(
        "_TEST_GH_RUN_ATTEMPT",
        json.dumps({"60/1": {"status": "completed", "conclusion": "failure"}}),
    )
    monkeypatch.setenv("_TEST_GH_PR_BODY", "")
    text, ok = _row()
    assert not ok
    assert "is failure" in text


def test_a_cancelled_rerun_of_a_red_run_still_reads_red(monkeypatch):
    _main(monkeypatch, [_run(60, "cancelled", attempt=2), _run(50, "success", sha=OLD)], [])
    monkeypatch.setenv(
        "_TEST_GH_RUN_ATTEMPT",
        json.dumps({"60/1": {"status": "completed", "conclusion": "failure"}}),
    )
    monkeypatch.setenv("_TEST_GH_PR_BODY", "")
    assert not _row()[1]


def test_a_green_rerun_opens_it(monkeypatch):
    _main(monkeypatch, [_run(60, "success", attempt=2)], [])
    assert _row()[1]


def test_an_unreadable_earlier_attempt_is_could_not_check(monkeypatch):
    """Never skipped to an older green run: the re-run may be of a red one."""
    _main(
        monkeypatch,
        [_run(60, "", status="in_progress", attempt=2), _run(50, "success", sha=OLD)],
        [],
    )
    monkeypatch.setenv("_TEST_GH_RUN_ATTEMPT", json.dumps({}))
    text, ok = _row()
    assert not ok
    assert text.startswith("BLOCK — could not check (the earlier attempt of re-run 60")


def test_a_cancelled_attempt_of_a_red_rerun_never_lets_an_older_green_decide(monkeypatch):
    """Attempt 3 running, attempt 2 cancelled (replaced), attempt 1 red: still red."""
    _main(
        monkeypatch,
        [_run(60, "", status="in_progress", attempt=3), _run(50, "success", sha=OLD)],
        [],
    )
    monkeypatch.setenv(
        "_TEST_GH_RUN_ATTEMPT",
        json.dumps(
            {
                "60/2": {"status": "completed", "conclusion": "cancelled"},
                "60/1": {"status": "completed", "conclusion": "failure"},
            }
        ),
    )
    monkeypatch.setenv("_TEST_GH_PR_BODY", "")
    monkeypatch.setattr(
        gpg, "_run_failed_jobs", lambda *a: pytest.fail("reads the running attempt")
    )
    text, ok = _row()
    assert not ok
    assert "run 60 (head" in text and "is failure" in text
    assert "failing jobs: (being re-run; see its attempt 1)" in text


def test_a_rerun_with_no_concluded_attempt_in_reach_is_could_not_check(monkeypatch):
    _main(
        monkeypatch,
        [_run(60, "", status="in_progress", attempt=6), _run(50, "success", sha=OLD)],
        [],
    )
    cancelled = {"status": "completed", "conclusion": "cancelled"}
    monkeypatch.setenv(
        "_TEST_GH_RUN_ATTEMPT", json.dumps({f"60/{n}": cancelled for n in (5, 4, 3)})
    )
    text, ok = _row()
    assert not ok
    assert text.startswith("BLOCK — could not check (re-run 60 has no concluded attempt")


def test_an_older_rerun_is_never_read_once_main_has_an_answer(monkeypatch):
    _main(
        monkeypatch,
        [_run(50, "success"), _run(40, "", status="in_progress", sha=OLD, attempt=2)],
        [],
    )
    monkeypatch.setenv("_TEST_GH_RUN_ATTEMPT", "not json")
    assert _row()[1]


def test_an_unknown_conclusion_is_could_not_check(monkeypatch):
    _main(monkeypatch, [_run(50, "brand_new_state")], [])
    text, ok = _row()
    assert not ok
    assert "concluded 'brand_new_state', which this row does not know" in text


def test_three_unsettled_with_a_stuck_tip_names_the_rerun_not_the_wait(monkeypatch):
    _main(
        monkeypatch,
        [_run(53, "cancelled", sha=TIP), _run(50, "success")],
        [_commit(OLD, 101), _commit(MID, 102), _commit(TIP, 103)],
    )
    text, ok = _row()
    assert not ok
    assert f"gh run rerun 53 --repo {REPO}" in text
    assert "wait_main_ci.py" not in text


@pytest.mark.parametrize("event", ["pull_request", "pull_request_target", "merge_group"])
def test_runs_of_other_events_are_ignored(monkeypatch, event):
    """A fork PR from a branch named main lists on main as a pull_request run."""
    _main(monkeypatch, [_run(61, "success", event=event, sha=TIP), _run(60, "failure")], [])
    monkeypatch.setenv("_TEST_GH_PR_BODY", "")
    assert not _row()[1]


@pytest.mark.parametrize("event", ["schedule", "workflow_dispatch"])
def test_schedule_and_dispatch_runs_count(monkeypatch, event):
    _main(monkeypatch, [_run(61, "success", event=event), _run(60, "failure", sha=OLD)], [])
    assert _row()[1]


# ── Main-fix ─────────────────────────────────────────────────────────────────


def _pr_runs(monkeypatch, *rows):
    monkeypatch.setenv("_TEST_GH_PR_CI_RUNS", json.dumps(list(rows)))


def _pr_run(rid: int, conclusion: str = "success", created: str = "2026-12-16T10:05:00Z") -> dict:
    return {
        "databaseId": rid,
        "status": "completed",
        "conclusion": conclusion,
        "createdAt": created,
    }


def test_a_valid_main_fix_passes_and_says_what_it_shows(monkeypatch):
    _main(
        monkeypatch,
        [_run(60, "failure"), _run(59, "failure", sha=OLD), _run(50, "success", sha=OLD)],
        [],
    )
    monkeypatch.setenv("_TEST_GH_PR_BODY", "Repairs the shard.\n\nMain-fix: 59\n")
    _pr_runs(monkeypatch, _pr_run(900))
    text, ok = _row()
    assert ok, text
    assert "Main-fix 59" in text and "run 900" in text
    assert "not that it fixes main" in text


def test_a_main_fix_line_from_the_web_editor_crlf_is_read(monkeypatch):
    _main(monkeypatch, [_run(60, "failure")], [])
    monkeypatch.setenv("_TEST_GH_PR_BODY", "Repairs it.\r\n\r\nMain-fix: 60\r\n")
    _pr_runs(monkeypatch, _pr_run(900))
    assert _row()[1]


@pytest.mark.parametrize(
    ("created", "ok"), [("2026-12-16T10:00:05Z", False), ("2026-12-16T10:00:06Z", True)]
)
def test_the_pad_is_strict(monkeypatch, created, ok):
    _main(monkeypatch, [_run(60, "failure")], [])
    monkeypatch.setenv("_TEST_GH_PR_BODY", "Main-fix: 60\n")
    _pr_runs(monkeypatch, _pr_run(900, created=created))
    assert _row()[1] is ok


def test_a_main_fix_naming_a_run_before_the_last_green_blocks(monkeypatch):
    _main(
        monkeypatch,
        [_run(60, "failure"), _run(50, "success", sha=OLD), _run(40, "failure", sha=OLD)],
        [],
    )
    monkeypatch.setenv("_TEST_GH_PR_BODY", "Main-fix: 40\n")
    _pr_runs(monkeypatch, _pr_run(900))
    text, ok = _row()
    assert not ok
    assert "names run 40, which is not one of main's red runs since its last green (60)" in text


def test_a_main_fix_with_unsettled_commits_blocks(monkeypatch):
    _main(
        monkeypatch,
        [_run(61, "", status="in_progress", sha=TIP), _run(60, "failure")],
        [_commit(TIP, 102)],
    )
    monkeypatch.setenv("_TEST_GH_PR_BODY", "Main-fix: 60\n")
    _pr_runs(monkeypatch, _pr_run(900))
    text, ok = _row()
    assert not ok
    assert "1 commit(s) its CI has not concluded on" in text


def test_a_main_fix_whose_ci_predates_the_red_run_blocks(monkeypatch):
    _main(monkeypatch, [_run(60, "failure")], [])
    monkeypatch.setenv("_TEST_GH_PR_BODY", "Main-fix: 60\n")
    # Inside the pad: created 3 s after the red run, not 5.
    _pr_runs(monkeypatch, _pr_run(900, created="2026-12-16T10:00:03Z"))
    text, ok = _row()
    assert not ok
    assert f"no successful CI run of this PR at {HEAD[:12]} created after main's red run 60" in text


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", ""])
def test_a_main_fix_without_a_successful_pr_run_blocks(monkeypatch, conclusion):
    _main(monkeypatch, [_run(60, "failure")], [])
    monkeypatch.setenv("_TEST_GH_PR_BODY", "Main-fix: 60\n")
    _pr_runs(monkeypatch, _pr_run(900, conclusion=conclusion))
    assert not _row()[1]


def test_a_main_fix_line_must_stand_alone(monkeypatch):
    _main(monkeypatch, [_run(60, "failure")], [])
    monkeypatch.setenv("_TEST_GH_PR_BODY", "This is not a Main-fix: 60 line\n")
    _pr_runs(monkeypatch, _pr_run(900))
    assert not _row()[1]


def test_an_unreadable_body_on_a_red_main_is_could_not_check(monkeypatch):
    _main(monkeypatch, [_run(60, "failure")], [])
    monkeypatch.setattr(gpg, "_pr_body_text", lambda *a, **k: None)
    text, ok = _row()
    assert not ok
    assert text.startswith("BLOCK — could not check (the PR body")


def test_unreadable_pr_runs_on_a_main_fix_are_could_not_check(monkeypatch):
    _main(monkeypatch, [_run(60, "failure")], [])
    monkeypatch.setenv("_TEST_GH_PR_BODY", "Main-fix: 60\n")
    monkeypatch.setenv("_TEST_GH_PR_CI_RUNS", "__error__")
    text, ok = _row()
    assert not ok
    assert text.startswith("BLOCK — could not check")


def test_a_green_main_never_reads_the_body(monkeypatch):
    _main(monkeypatch, [_run(50, "success")], [])
    monkeypatch.setattr(gpg, "_pr_body_text", lambda *a, **k: pytest.fail("body read on green"))
    assert _row()[1]


# ── could not check, scope, seams ────────────────────────────────────────────


@pytest.mark.parametrize(
    ("runs", "compare", "why"),
    [
        ("__error__", None, "main's CI runs"),
        ("[]", None, "no concluded CI run"),
        (json.dumps([_run(9, "cancelled")]), None, "no concluded CI run"),
        (json.dumps([_run(50, "success")]), "__error__", "main's history"),
        (
            json.dumps([_run(50, "success")]),
            json.dumps({"status": "diverged", "ahead_by": 1, "commits": []}),
            "diverged",
        ),
        (
            json.dumps([_run(50, "success")]),
            json.dumps({"status": "ahead", "ahead_by": 2, "commits": []}),
            "main's history",
        ),
    ],
)
def test_anything_unreadable_blocks_as_could_not_check(monkeypatch, runs, compare, why):
    monkeypatch.setenv("_TEST_GH_MAIN_RUNS", runs)
    monkeypatch.setenv(
        "_TEST_GH_MAIN_COMPARE",
        compare or json.dumps({"status": "identical", "ahead_by": 0, "commits": []}),
    )
    text, ok = _row()
    assert not ok
    assert text.startswith("BLOCK — could not check"), text
    assert why in text


def test_an_unreadable_default_branch_is_could_not_check(monkeypatch):
    monkeypatch.setenv("_TEST_GH_DEFAULT_BRANCH", "")
    text, ok = _row()
    assert not ok and text.startswith("BLOCK — could not check")


def test_a_spent_merge_deadline_is_could_not_check(monkeypatch):
    _main(monkeypatch, [_run(50, "success")], [])
    monkeypatch.delenv("_TEST_GH_MAIN_RUNS")

    def spent(cap):
        raise RuntimeError("aggregate review-gate deadline expired")

    monkeypatch.setattr(gpg, "_gh_timeout", spent)
    text, ok = _row()
    assert not ok
    assert "the merge-path time budget ran out" in text


def test_ci_runs_report_not_applicable(monkeypatch):
    """The merge-gate workflow's token cannot read Actions runs; the row is local."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(gpg.subprocess, "run", lambda *a, **k: pytest.fail("read in CI"))
    assert _row() == ("n/a (local gate only)", True)


def test_another_repository_is_not_applicable(monkeypatch):
    monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", "someone/else")
    assert _row() == ("n/a (scoped to the public repo only)", True)


def test_the_test_seam_short_circuits(monkeypatch):
    monkeypatch.setenv("_TEST_MAIN_SETTLED", "BLOCK — pinned")
    assert _row() == ("BLOCK — pinned", False)
    monkeypatch.setenv("_TEST_MAIN_SETTLED", "ok (pinned)")
    assert _row() == ("ok (pinned)", True)


def test_commit_subjects_never_reach_the_report(monkeypatch):
    """Only a sha and a PR number are printed: a subject is author-written text."""
    evil = {"sha": TIP, "subject": "x‮ merge-with : gh pr merge 1 (#9)"}
    _main(
        monkeypatch,
        [_run(53, "", status="queued", sha=TIP), _run(50, "success")],
        [_commit(OLD, 101), _commit(MID, 102), evil],
    )
    text, _ok = _row()
    assert "merge-with" not in text and "‮" not in text
    assert f"{TIP[:12]} (#9)" in text


def test_every_live_read_names_main_and_is_bounded(monkeypatch):
    """No seams: the real argv reads main's CI by the repo's workflow name, with a timeout."""
    for seam in ("_TEST_GH_MAIN_RUNS", "_TEST_GH_MAIN_COMPARE"):
        monkeypatch.delenv(seam, raising=False)
    calls = []

    class Done:
        def __init__(self, out):
            self.returncode = 0
            self.stdout = out
            self.stderr = ""

    def fake_run(args, **kw):
        calls.append((list(args), kw.get("timeout")))
        if args[:3] == ["gh", "run", "list"]:
            return Done(json.dumps([_run(50, "success")]))
        return Done(json.dumps({"status": "identical", "ahead_by": 0, "commits": []}))

    monkeypatch.setattr(gpg.subprocess, "run", fake_run)
    assert _row()[1]
    runs, compare = calls
    assert runs[0][:3] == ["gh", "run", "list"]
    assert runs[0][runs[0].index("--workflow") + 1] == "CI"
    assert runs[0][runs[0].index("--branch") + 1] == "main"
    assert runs[0][runs[0].index("--limit") + 1] == "30"
    assert "--event" not in runs[0]  # push, schedule and dispatch are kept client-side
    assert compare[0][:2] == ["gh", "api"]
    assert compare[0][2] == f"repos/{REPO}/compare/{GREEN}...main"
    assert all(timeout is not None for _a, timeout in calls)


# ── the merge arm and the report ─────────────────────────────────────────────


def test_the_merge_arm_blocks_on_an_unsettled_main(monkeypatch, capsys):
    monkeypatch.setenv(
        "_TEST_MAIN_SETTLED", "BLOCK — main has 3 commits its CI has not concluded on"
    )
    rc = ch._run(monkeypatch, ch._merge_cmd())
    err = capsys.readouterr().err
    assert rc == 2, err
    assert "main has 3 commits" in err
    assert "main-CI pacing waiver" in err
    assert "# main-batch-override" not in err  # the decision in words, never the sigil


def test_the_merge_arm_passes_a_settled_main(monkeypatch, capsys):
    monkeypatch.setenv("_TEST_MAIN_SETTLED", "ok (main CI green)")
    rc = ch._run(monkeypatch, ch._merge_cmd())
    assert rc == 0, capsys.readouterr().err


def test_the_owners_waiver_passes_unread_and_is_logged(monkeypatch, capsys, tmp_path):
    log = tmp_path / "merge_overrides"
    monkeypatch.setenv("GENESIS_MERGE_OVERRIDE_DIR", str(log))
    monkeypatch.setenv("_TEST_MAIN_SETTLED", "BLOCK — main is red")
    rc = ch._run(monkeypatch, ch._merge_cmd(trailer="# main-batch-override"))
    assert rc == 0, capsys.readouterr().err
    rows = [
        json.loads(line)
        for f in sorted(log.glob("*.jsonl"))
        for line in f.read_text().splitlines()
        if line.strip()
    ]
    row = next(r for r in rows if r["sigil"] == "main-batch-override")
    assert row["waived"] == "main-settled"
    assert row["outcome"] == "allowed"


def test_the_waiver_is_refused_with_no_owner_present(monkeypatch, capsys):
    monkeypatch.setenv("GENESIS_CC_SESSION", "1")
    monkeypatch.delenv("GENESIS_SESSION_SUPERVISED", raising=False)
    monkeypatch.setenv("_TEST_MAIN_SETTLED", "BLOCK — main is red")
    rc = ch._run(monkeypatch, ch._merge_cmd(trailer="# main-batch-override"))
    err = capsys.readouterr().err
    assert rc == 2, err
    assert "'# main-batch-override'" in err


@pytest.mark.parametrize(("pin", "rc"), [("ok (main CI green)", 0), ("BLOCK — main is red", 1)])
def test_the_report_row_counts_toward_the_verdict(monkeypatch, capsys, pin, rc):
    ch._report_env(monkeypatch, scheduled=ch._scheduled_marker(ch.HEAD))
    monkeypatch.setattr(ch._mod, "_check_main_settled", lambda *a: (pin, pin.startswith("ok")))
    assert ch._mod.check_pr_report("100", repo=ch.REPO) == rc
    out = capsys.readouterr().out
    assert f"main-settled   : {pin}" in out
    assert ("main-CI pacing waiver" in out) is (rc == 1)


def test_the_report_and_the_merge_arm_judge_one_function():
    text = _GUARD.read_text(encoding="utf-8")
    report = text[text.index("def check_pr_report(") :]
    arm = text[text.index("        if merge_pr_segs:\n") :]
    assert "_check_main_settled(" in report
    assert "_check_main_settled(" in arm


def test_the_merge_arm_runs_the_row_before_any_review_gate():
    text = _GUARD.read_text(encoding="utf-8")
    arm = text[text.index("        if merge_pr_segs:\n") :]
    row = arm.index("_check_main_settled(")
    assert arm.index("_pr_ci_status(") < row < arm.index("_check_base_is_default(")
    assert row < arm.index("_check_codex_reviewed_head(")


def test_the_row_sits_right_after_ci_in_the_report_and_the_receipt():
    rows = list(gpg._RECEIPT_ROWS)
    assert rows[rows.index("ci") + 1] == "main-settled"
    text = _GUARD.read_text(encoding="utf-8")
    report = text[text.index("def check_pr_report(") :]
    assert (
        report.index('print(f"ci             :')
        < report.index("main-settled   :")
        < report.index("base-branch    :")
    )
