"""#2489: a scheduled scan that found something never reads as clean.

The owner's scan writes ONE comment per run, carrying its structural pass and its
leaks pass, and the leaks pass ends `PII/Secrets/Wording: clean`. That line is in
`_CLEAN_PATTERNS`, and "clean wins" read it as a verdict on the whole scan, so it
cleared the same body's `### ERROR` (MEASURED 2026-12-14: 16 of 587 scan markers on
448 PRs read clean while carrying a finding the scan itself raised).

The rule now: a scan is clean only with an OVERALL verdict (`VERDICT: PASS`); a
finding, an explicit `VERDICT: CHANGES REQUESTED`, or a review the owner submitted as
CHANGES_REQUESTED refuses it; a scan with neither verdict nor finding does not count,
and stops the leaks relief and the outside-contribution exemption the same way a
refusal does. The bot finding scanner keeps the full clean list.

Bodies below keep the SHAPE of the measured scans (headings, sub-verdict lines), never
their text. Network-free via the _TEST_GH_* seams.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

_WORKTREE = Path(__file__).resolve().parent.parent.parent
_HOOKS_DIR = _WORKTREE / "scripts" / "hooks"
_spec = importlib.util.spec_from_file_location("git_push_guard", _HOOKS_DIR / "git_push_guard.py")
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)

HEAD = "0cd13afeb51025af5dc7bd24df1ffa57cd2babab"
EARLIER = "1111111111111111111111111111111111111111"
WHO = "outsider"

#: The measured shape: a structural ERROR beside the leaks pass's own clean line.
STRUCTURAL_ERROR = (
    "Structural review found one ERROR. PII/Secrets/Wording: clean.\n\n"
    "### ERROR\n- src/x.py: raw SQL outside the crud layer.\n"
)
#: The other measured shape: a wording finding marked HARD BLOCK.
WORDING_BLOCK = (
    "HARD BLOCK: wording (CRITICAL) in the PR description.\n"
    "Structural: no pattern violations found. PII/Secrets/Wording: clean.\n"
)
#: The leaks line alone, no finding, no overall verdict.
LEAKS_LINE_ONLY = "Structural: no pattern violations found.\nPII/Secrets/Wording: clean.\n"


def _marker(head=HEAD, kind="leaks"):
    return f"<!-- genesis-scheduled-review: head={head} kind={kind} -->"


def _row(body, *, state=None, stamp=None, login="owner"):
    row = {"login": login, "author_association": "OWNER", "body": body}
    if state is not None:
        row["state"] = state
    if stamp is not None:
        row["stamp"] = stamp
    return json.dumps(row)


@pytest.fixture(autouse=True)
def _base(monkeypatch):
    monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", "acme/pub")
    monkeypatch.setenv("_TEST_REQUIRED_SCHEDULED_REVIEWS", "leaks")
    # No relief and no exemption unless a test arms them.
    monkeypatch.setenv("_TEST_GH_ROLLUP_WITH_HEAD", "")
    monkeypatch.setenv("_TEST_GH_COMPARE_STATUS", "diverged")
    # A PR in this repository with a readable file list: relief is never carried
    # forward on a fork PR, and the exemption needs the file list (_fork_ci_edit).
    monkeypatch.setenv("_TEST_GH_OUTSIDE_PR", json.dumps({"isCrossRepository": False}))
    monkeypatch.setenv(
        "_TEST_GH_PR_FILES", json.dumps({"filename": "src/x.py", "previous_filename": None})
    )


def _gate(monkeypatch, *rows, **kw):
    monkeypatch.setenv("_TEST_GH_SCHEDULED_COMMENTS", "\n".join(rows))
    return _mod._check_scheduled_claude_reviewed_head("1", head_sha=HEAD, repo="acme/pub", **kw)


class TestTheLeaksLineIsNotAWholeScanVerdict:
    def test_a_structural_error_beside_the_leaks_line_refuses(self, monkeypatch):
        msg = _gate(monkeypatch, _row(STRUCTURAL_ERROR + _marker()))
        assert msg and "REFUSED: the scan found something" in msg, msg

    def test_a_hard_block_beside_the_leaks_line_refuses(self, monkeypatch):
        msg = _gate(monkeypatch, _row(WORDING_BLOCK + _marker()))
        assert msg and "REFUSED: the scan found something" in msg, msg

    def test_an_overall_verdict_still_overrides_a_negated_pattern(self, monkeypatch):
        """CONTROL: prose like "no hard blocks found" trips the plain-substring
        patterns; the overall verdict is what clears it, as before."""
        body = "No hard blocks found.\nVERDICT: PASS\n" + _marker()
        assert _gate(monkeypatch, _row(body)) is None

    def test_the_leaks_line_alone_does_not_count(self, monkeypatch):
        msg = _gate(monkeypatch, _row(LEAKS_LINE_ONLY + _marker()))
        assert msg, "a scan with no overall verdict was counted"
        assert f"a marker at {HEAD[:12]} with no clean-verdict line" in msg, msg
        assert "VERDICT: PASS" not in msg, "the gate must not print the verdict string"

    def test_a_later_leaks_line_does_not_clear_an_earlier_finding(self, monkeypatch):
        """S1: the mask must not come back from a SECOND row at the same head."""
        msg = _gate(
            monkeypatch,
            _row(STRUCTURAL_ERROR + _marker(), stamp="2026-12-01T10:00:00Z"),
            _row(LEAKS_LINE_ONLY + _marker(), stamp="2026-12-01T11:00:00Z"),
        )
        assert msg and "REFUSED: the scan found something" in msg, msg

    def test_a_later_overall_verdict_clears_an_earlier_finding(self, monkeypatch):
        """CONTROL: the documented remedy, a re-run that states it passed."""
        msg = _gate(
            monkeypatch,
            _row(STRUCTURAL_ERROR + _marker(), stamp="2026-12-01T10:00:00Z"),
            _row(
                "Re-run after the fix.\nVERDICT: PASS\n" + _marker(), stamp="2026-12-01T11:00:00Z"
            ),
        )
        assert msg is None, msg


class TestAnExplicitRefusal:
    def test_changes_requested_verdict_refuses(self, monkeypatch):
        msg = _gate(monkeypatch, _row("VERDICT: CHANGES REQUESTED\n" + _marker()))
        assert msg and "REFUSED: the scan found something" in msg, msg

    def test_both_verdicts_in_one_body_refuse(self, monkeypatch):
        body = "VERDICT: PASS\nVERDICT: CHANGES REQUESTED\n" + _marker()
        msg = _gate(monkeypatch, _row(body))
        assert msg and "REFUSED: the scan found something" in msg, msg


class TestAChangesRequestedReview:
    """Reachable only on a PR the owner did not author: GitHub refuses a
    request-changes review by the PR's author."""

    def test_it_refuses_the_markers_it_carries_whatever_the_body_says(self, monkeypatch):
        body = "Looked fine.\nVERDICT: PASS\n" + _marker()
        msg = _gate(monkeypatch, _row(body, state="CHANGES_REQUESTED"))
        assert msg and "REFUSED: the scan found something" in msg, msg

    def test_a_later_clean_scan_supersedes_it(self, monkeypatch):
        msg = _gate(
            monkeypatch,
            _row(
                STRUCTURAL_ERROR + _marker(),
                state="CHANGES_REQUESTED",
                stamp="2026-12-01T10:00:00Z",
            ),
            _row("Re-run.\nVERDICT: PASS\n" + _marker(), stamp="2026-12-01T11:00:00Z"),
        )
        assert msg is None, msg

    def test_one_without_a_marker_refuses_nothing(self, monkeypatch):
        """Scope: a request-changes review the owner wrote by hand is not a scan."""
        msg = _gate(
            monkeypatch,
            _row("Please rename this.", state="CHANGES_REQUESTED", stamp="2026-12-01T10:00:00Z"),
            _row("Scan.\nVERDICT: PASS\n" + _marker(), stamp="2026-12-01T09:00:00Z"),
        )
        assert msg is None, msg

    def test_a_commented_review_is_read_by_its_body(self, monkeypatch):
        """CONTROL: only the CHANGES_REQUESTED state refuses by itself."""
        body = "Scan.\nVERDICT: PASS\n" + _marker()
        assert _gate(monkeypatch, _row(body, state="COMMENTED")) is None


class TestTheShortcutsStandDown:
    """A scan that ran and did not pass stops leaks relief and the outside-contribution
    exemption, the same as a refusal (owner, 2026-12-14)."""

    def _relief_armed(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_COMPARE_STATUS", "ahead")
        monkeypatch.setenv(
            "_TEST_GH_ROLLUP_WITH_HEAD",
            json.dumps(
                {
                    "headRefOid": HEAD,
                    "statusCheckRollup": [
                        {"name": "leak-detector", "workflowName": "CI", "conclusion": "SUCCESS"}
                    ],
                }
            ),
        )

    def test_relief_carries_an_earlier_clean_scan_when_nothing_ran_since(self, monkeypatch):
        """CONTROL: the relief itself still works."""
        self._relief_armed(monkeypatch)
        assert _gate(monkeypatch, _row("Scan.\nVERDICT: PASS\n" + _marker(EARLIER))) is None

    def test_a_verdictless_scan_at_head_stops_relief(self, monkeypatch):
        self._relief_armed(monkeypatch)
        msg = _gate(
            monkeypatch,
            _row("Scan.\nVERDICT: PASS\n" + _marker(EARLIER)),
            _row(LEAKS_LINE_ONLY + _marker()),
        )
        assert msg and "relief for 'leaks' was attempted and declined" in msg, msg

    def test_a_malformed_marker_with_a_refused_verdict_stops_relief(self, monkeypatch):
        """S5: the residue path reads the same verdict as the main path."""
        self._relief_armed(monkeypatch)
        msg = _gate(
            monkeypatch,
            _row("Scan.\nVERDICT: PASS\n" + _marker(EARLIER)),
            _row("VERDICT: CHANGES REQUESTED\n" + _marker(HEAD[:8])),
        )
        assert msg and "relief for 'leaks' was attempted and declined" in msg, msg

    def test_a_malformed_marker_under_a_changes_requested_review_stops_relief(self, monkeypatch):
        self._relief_armed(monkeypatch)
        msg = _gate(
            monkeypatch,
            _row("Scan.\nVERDICT: PASS\n" + _marker(EARLIER)),
            _row("Looked fine.\n" + _marker(HEAD[:8]), state="CHANGES_REQUESTED"),
        )
        assert msg and "relief for 'leaks' was attempted and declined" in msg, msg

    def _exemption_armed(self, monkeypatch):
        self._relief_armed(monkeypatch)
        monkeypatch.setenv("_TEST_GH_COMPARE_STATUS", "diverged")
        monkeypatch.setenv(
            "_TEST_GH_OUTSIDE_PR",
            json.dumps(
                {
                    "headRefOid": HEAD,
                    "baseRefName": "main",
                    "isCrossRepository": True,
                    "authorAssociation": "CONTRIBUTOR",
                    "author": {"__typename": "User", "login": WHO},
                    "userContentEdits": {"totalCount": 0, "nodes": []},
                    "timelineItems": {"filteredCount": 0, "nodes": []},
                    "forcePushes": {"filteredCount": 0, "nodes": []},
                    "headMoves": {"filteredCount": 0},
                    "reopens": {"filteredCount": 0},
                }
            ),
        )
        monkeypatch.setenv(
            "_TEST_GH_PR_COMMITS",
            json.dumps(
                {"sha": HEAD, "parents": 1, "author": WHO, "committer": WHO, "message": "fix"}
            ),
        )

    def test_the_exemption_applies_when_no_scan_ran(self, monkeypatch):
        """CONTROL: an outside contribution with no scan at all needs none."""
        self._exemption_armed(monkeypatch)
        assert _gate(monkeypatch) is None

    def test_a_verdictless_scan_stops_the_exemption(self, monkeypatch):
        self._exemption_armed(monkeypatch)
        msg = _gate(monkeypatch, _row(LEAKS_LINE_ONLY + _marker()))
        assert msg, "an outside contribution skipped a scan that ran and did not pass"
        assert f"a marker at {HEAD[:12]} with no clean-verdict line" in msg, msg

    def test_a_verdictless_scan_under_a_short_head_stops_relief(self, monkeypatch):
        """Audit S1: a malformed field must not turn a scan that did not pass back
        into silence."""
        self._relief_armed(monkeypatch)
        msg = _gate(
            monkeypatch,
            _row("Scan.\nVERDICT: PASS\n" + _marker(EARLIER)),
            _row(LEAKS_LINE_ONLY + _marker(HEAD[:8])),
        )
        assert msg and "relief for 'leaks' was attempted and declined" in msg, msg
        assert "states no overall verdict" in msg, msg

    def test_a_verdictless_scan_under_an_unknown_kind_stops_relief(self, monkeypatch):
        self._relief_armed(monkeypatch)
        msg = _gate(
            monkeypatch,
            _row("Scan.\nVERDICT: PASS\n" + _marker(EARLIER)),
            _row(LEAKS_LINE_ONLY + _marker(kind="leak")),
        )
        assert msg and "relief for 'leaks' was attempted and declined" in msg, msg

    def test_a_malformed_clean_repost_does_not_stop_relief(self, monkeypatch):
        """CONTROL: a malformed marker on a body that PASSED is only a typo."""
        self._relief_armed(monkeypatch)
        msg = _gate(
            monkeypatch,
            _row("Scan.\nVERDICT: PASS\n" + _marker(EARLIER)),
            _row("Scan.\nVERDICT: PASS\n" + _marker(HEAD[:8])),
        )
        assert msg is None, msg


class TestTheBotScannerIsUnchanged:
    def test_the_shared_clean_list_keeps_the_leaks_line(self):
        assert any(p.search("PII/Secrets/Wording: CLEAN") for p in _mod._CLEAN_PATTERNS)

    def test_the_scan_list_is_the_overall_subset_of_the_shared_list(self):
        overall = _mod._SCHEDULED_OVERALL_CLEAN
        assert overall and all(p in _mod._CLEAN_PATTERNS for p in overall)
        assert not any(p.search("PII/Secrets/Wording: CLEAN") for p in overall)
        assert all(
            any(p.search(s) for p in overall)
            for s in ("VERDICT: PASS", "Pre-Landing Review: No issues found")
        )

    def test_every_clean_pattern_is_classified_on_purpose(self):
        """Review P3: membership is picked by pattern prefix, so a new overall verdict
        written another way would silently drop out of the scan's list. Every shared
        clean pattern is either an overall verdict or the leaks line, nothing else."""
        overall = _mod._SCHEDULED_OVERALL_CLEAN
        for pat in _mod._CLEAN_PATTERNS:
            if pat in overall:
                continue
            assert pat.search("PII/Secrets/Wording: CLEAN"), (
                f"{pat.pattern!r} is neither an overall verdict nor the leaks line: "
                "decide which list it belongs to"
            )
