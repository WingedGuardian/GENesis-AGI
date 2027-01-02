"""Regression tests for scripts/pr_rounds_measurement.py round/floor semantics.

Each case replays a review finding from PR #5579's Codex review:

- a ROUND is a distinct finding-bearing head (three P2s on one head = 1,
  a P3-only head = 0), counted by the shared evaluator, not by comments;
- the always-fix floor is reviewer-specific (Codex P2 is below it,
  CodeRabbit Major / Devin severe are at it);
- Devin's severity emoji follows its metadata tag (no ``marker`` key);
- REST comments carry ``created_at``, and last-fix evidence is pre-merge
  commits/replies, never an accumulator seeded at merge time;
- maintainer-answered requires an actual maintainer reply to the finding;
- a listing capped below the population count reports its truncation.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
_SCRIPT = REPO / "scripts" / "pr_rounds_measurement.py"
_spec = importlib.util.spec_from_file_location("pr_rounds_measurement", _SCRIPT)
assert _spec is not None and _spec.loader is not None
m = importlib.util.module_from_spec(_spec)
sys.modules["pr_rounds_measurement"] = m
_spec.loader.exec_module(m)

CODEX = "chatgpt-codex-connector[bot]"
DEVIN = "devin-ai-integration[bot]"
RABBIT = "coderabbitai[bot]"
H1, H2 = "1" * 40, "2" * 40
OPEN = "2026-12-01T00:00:00Z"
MERGED = "2026-12-01T02:00:00Z"

P1 = "**<sub><sub>![P1 Badge](https://img.shields.io/badge/P1-orange)</sub></sub>  Broken**"
P2 = "**<sub><sub>![P2 Badge](https://img.shields.io/badge/P2-yellow)</sub></sub>  Off**"
P3 = "**<sub><sub>![P3 Badge](https://img.shields.io/badge/P3-grey)</sub></sub>  Style**"
CR_MAJOR = "_🎯 Functional Correctness_ | _🟠 Major_ | _⚡ Quick win_\n\n**Wrong.**"
DEVIN_RED = '<!-- devin-review-comment {"id": "B1", "kind": "bug"} -->\n\n🔴 **Bug**'


def _comment(cid, body, *, author=CODEX, at="2026-12-01T00:10:00Z", commit=H1,
             review_id=1, in_reply=None, assoc=None):
    row = {
        "id": cid,
        "body": body,
        "user": {"login": author},
        "path": "src/x.py",
        "commit_id": commit,
        "pull_request_review_id": review_id,
        "created_at": at,
    }
    if in_reply is not None:
        row["in_reply_to_id"] = in_reply
    if assoc is not None:
        row["author_association"] = assoc
    return row


def _review(rid, login, *, commit=H1, at="2026-12-01T00:10:00Z"):
    return {
        "id": rid,
        "user": {"login": login},
        "commit_id": commit,
        "state": "COMMENTED",
        "submitted_at": at,
        "body": "",
    }


def _commit(sha, date, parents=()):
    return {
        "sha": sha,
        "parents": [{"sha": p} for p in parents],
        "commit": {"committer": {"date": date}, "author": {"date": date}},
    }


def _measure(monkeypatch, *, comments, reviews, commits, head=H1):
    def fake_gh(args):
        joined = " ".join(args)
        if "/comments" in joined:
            return 0, json.dumps(comments), ""
        if "/reviews" in joined:
            return 0, json.dumps(reviews), ""
        if "/commits" in joined:
            return 0, json.dumps(commits), ""
        raise AssertionError(f"unexpected gh args: {args}")

    monkeypatch.setattr(m, "_gh", fake_gh)
    pr = {
        "number": 42,
        "title": "t",
        "createdAt": OPEN,
        "mergedAt": MERGED,
        "headRefOid": head,
    }
    return m._measure_one_pr("acme/widget", pr, datetime.now(UTC))


def test_parse_severity_shared_readers():
    assert m.parse_severity("[P1] broken\n\n**Example**\n\nx") == "blocker"
    assert m.parse_severity("_⚠️ Potential issue_ | _🟡 Minor_\n\nb") == "note"
    assert m.parse_severity(DEVIN_RED) == "blocker"


def test_three_p2_on_one_head_is_one_round_and_no_floor(monkeypatch):
    result = _measure(
        monkeypatch,
        comments=[_comment(i, P2) for i in (1, 2, 3)],
        reviews=[_review(1, CODEX)],
        commits=[_commit(H1, OPEN)],
    )
    assert result["rounds_to_merge"] == 1
    # P2 is below the always-fix floor: no floor stop may be reported.
    assert result["floor_stop_classification"] is None
    # REST created_at is honoured: first finding ten minutes after open.
    assert result["latencies"]["open_to_first_review_seconds"] == 600.0


def test_p3_only_head_is_zero_rounds(monkeypatch):
    result = _measure(
        monkeypatch,
        comments=[_comment(1, P3)],
        reviews=[_review(1, CODEX)],
        commits=[_commit(H1, OPEN)],
    )
    assert result["rounds_to_merge"] == 0
    assert result["floor_stop_classification"] is None


def test_last_fix_from_post_review_commit(monkeypatch):
    result = _measure(
        monkeypatch,
        comments=[_comment(1, P2)],
        reviews=[_review(1, CODEX)],
        commits=[_commit(H1, OPEN), _commit(H2, "2026-12-01T01:00:00Z", (H1,))],
        head=H2,
    )
    assert result["latencies"]["open_to_last_fix_seconds"] == 3600.0
    assert result["open_to_last_fix_display"] == 3600.0


def test_last_fix_none_without_fix_evidence(monkeypatch):
    result = _measure(
        monkeypatch,
        comments=[_comment(1, P2)],
        reviews=[_review(1, CODEX)],
        commits=[_commit(H1, OPEN)],  # only the opening commit, pre-review
    )
    assert result["latencies"]["open_to_last_fix_seconds"] is None


def test_coderabbit_major_is_a_floor_stop(monkeypatch):
    result = _measure(
        monkeypatch,
        comments=[_comment(1, CR_MAJOR, author=RABBIT)],
        reviews=[_review(1, RABBIT)],
        commits=[_commit(H1, OPEN)],
    )
    assert result["floor_stop_classification"] == "real_defect_fixed"
    assert result["rounds_to_merge"] == 1


def test_devin_severe_is_a_floor_stop(monkeypatch):
    result = _measure(
        monkeypatch,
        comments=[_comment(1, DEVIN_RED, author=DEVIN)],
        reviews=[_review(1, DEVIN)],
        commits=[_commit(H1, OPEN)],
    )
    assert result["floor_stop_classification"] == "real_defect_fixed"


def test_unrelated_second_reviewer_is_not_maintainer_answered(monkeypatch):
    result = _measure(
        monkeypatch,
        comments=[
            _comment(10, P1),
            _comment(11, CR_MAJOR, author=RABBIT, review_id=2),
        ],
        reviews=[_review(1, CODEX), _review(2, RABBIT)],
        commits=[_commit(H1, OPEN)],
    )
    assert result["floor_stop_classification"] == "real_defect_fixed"


def test_maintainer_reply_to_floor_finding_is_maintainer_answered(monkeypatch):
    result = _measure(
        monkeypatch,
        comments=[
            _comment(10, P1),
            _comment(12, "Fixed in abc1234", author="owner",
                     in_reply=10, assoc="OWNER", review_id=None),
        ],
        reviews=[_review(1, CODEX)],
        commits=[_commit(H1, OPEN)],
    )
    assert result["floor_stop_classification"] == "maintainer_answered"


def test_refuting_reply_to_floor_finding_is_refuted(monkeypatch):
    result = _measure(
        monkeypatch,
        comments=[
            _comment(10, P1),
            _comment(12, "not a defect — works as intended", author="author",
                     in_reply=10, assoc="CONTRIBUTOR", review_id=None),
        ],
        reviews=[_review(1, CODEX)],
        commits=[_commit(H1, OPEN)],
    )
    assert result["floor_stop_classification"] == "refuted"


def test_coverage_reports_truncation(monkeypatch):
    monkeypatch.setattr(m, "_count", lambda repo, q: 150)
    cov = m._coverage("acme/widget", "2026-11-01", 100)
    assert cov["population_total"] == 150
    assert cov["truncated"] is True
    assert cov["coverage"] == round(100 / 150, 4)

    monkeypatch.setattr(m, "_count", lambda repo, q: 100)
    cov = m._coverage("acme/widget", "2026-11-01", 100)
    assert cov["truncated"] is False
    assert cov["coverage"] == 1.0
