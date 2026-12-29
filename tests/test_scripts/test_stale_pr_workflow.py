"""Contract for `.github/workflows/stale-prs.yml`, the inactive-PR marker.

Owner rulings (2026-12-11/12): the workflow only MARKS a pull request that has had
no activity for 30 days, with a label and one comment. It never closes anything,
never touches issues, and closing an old PR stays the owner's decision. It ships in
debug mode: it writes nothing until the repository variable `STALE_PR_MODE` is
`live`, and any other value, or none, keeps it in debug.

These tests load the YAML with PyYAML (no network) and pin each of those
properties. The last one checks the comment text against the merge gate's own
verdict patterns: the stale comment is posted by github-actions[bot], which the
merge gate's review-body scan reads, so a comment that matched a blocking pattern
would block merges and one that matched a clean pattern would settle that login.
"""

from __future__ import annotations

from pathlib import Path

import yaml

from tests.conftest import private_module

_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOW = _ROOT / ".github" / "workflows" / "stale-prs.yml"
_GUARD = _ROOT / "scripts" / "hooks" / "git_push_guard.py"

# actions/stale v11.0.0 (tag object read 2026-12-12 from the GitHub API).
_STALE_PIN = "actions/stale@4391f3da665fdf50b6810c1a66712fb9ba21aa93"


def _doc() -> dict:
    return yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))


def _on(doc: dict) -> dict:
    # YAML 1.1 resolves a bare `on:` key to boolean True.
    return doc.get("on") or doc.get(True)


def _stale_step() -> dict:
    steps = [
        s
        for job in _doc()["jobs"].values()
        for s in job.get("steps", [])
        if str(s.get("uses", "")).startswith("actions/stale@")
    ]
    assert len(steps) == 1, f"expected exactly one actions/stale step, found {len(steps)}"
    return steps[0]


def test_triggers_are_schedule_and_dispatch_only():
    assert set(_on(_doc())) == {"schedule", "workflow_dispatch"}


def test_stale_action_is_pinned_to_v11_commit():
    assert _stale_step()["uses"] == _STALE_PIN


def test_never_closes_anything():
    w = _stale_step()["with"]
    assert str(w["days-before-close"]) == "-1"
    assert str(w["days-before-pr-close"]) == "-1"
    assert str(w["days-before-issue-close"]) == "-1"
    for key in ("close-pr-message", "close-issue-message", "close-pr-label", "close-issue-label"):
        assert key not in w, f"{key} set on a workflow that must never close"
    assert str(w.get("delete-branch", "false")).lower() == "false"


def test_never_marks_issues():
    w = _stale_step()["with"]
    assert str(w["days-before-issue-stale"]) == "-1"
    assert "stale-issue-message" not in w
    # Labels match case-insensitively, so without this an issue someone labelled
    # `stale` by hand would lose the label on its next update.
    assert str(w["remove-issue-stale-when-updated"]).lower() == "false"


def test_parked_prs_are_never_marked():
    exempt = {s.strip() for s in _stale_step()["with"]["exempt-pr-labels"].split(",")}
    assert {"parked", "needs-architecture-session"} <= exempt


def test_marks_prs_after_30_days_with_a_label_and_comment():
    w = _stale_step()["with"]
    assert str(w["days-before-pr-stale"]) == "30"
    assert w["stale-pr-label"]
    assert w["stale-pr-message"].strip()


def test_debug_unless_the_variable_says_live():
    # Any value other than exactly `live`, or no variable at all, must mean debug,
    # so a typo degrades toward writing nothing.
    assert _stale_step()["with"]["debug-only"] == "${{ vars.STALE_PR_MODE != 'live' }}"


def test_job_has_timeout_and_concurrency():
    doc = _doc()
    assert doc.get("concurrency"), "a workflow-level concurrency group is required"
    for job in doc["jobs"].values():
        assert job.get("timeout-minutes"), "every job needs timeout-minutes"


def test_repo_pulse_reads_the_same_label_and_threshold():
    # repo_pulse ages a PR carrying this label as idle for at least the marking
    # threshold; both values must match what the workflow actually does.
    from genesis.session_awareness import repo_pulse

    w = _stale_step()["with"]
    assert w["stale-pr-label"] == repo_pulse.STALE_PR_LABEL
    assert int(w["days-before-pr-stale"]) == repo_pulse.STALE_PR_MARK_DAYS


def test_comment_is_not_a_merge_gate_verdict():
    guard = private_module("git_push_guard_stale_contract", _GUARD)
    message = _stale_step()["with"]["stale-pr-message"]
    hits = [
        p.pattern for p in guard._BLOCKING_PATTERNS + guard._CLEAN_PATTERNS if p.search(message)
    ]
    assert hits == [], f"stale comment matches merge-gate verdict patterns: {hits}"
