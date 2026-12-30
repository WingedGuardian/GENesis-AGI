"""Fork PRs and their own CI run: two rules on the canonical public repo.

A fork PR's ``pull_request`` run uses the PR's own copy of the workflows and of
what their steps run.

  1. A fork PR whose diff touches a CI-defining path (anything under .github/, a
     check script, a scanner's config or an ignore file) gets no outside-contribution
     leaks exemption, and its ``ci`` row blocks in every state until the owner's CI
     override. The path list is a FLOOR: a path on it adds a block, a path missing
     from it leaves the PR judged as before.
  2. No leaks review is carried forward from an earlier head on ANY fork PR. That
     test is closed (is it a fork) and has no list behind it.

Every row below fails or passes exactly one condition; the controls prove a PR in
this repository, and a fork PR that touches none of those paths, keep what they had.
Network-free via the _TEST_GH_* seams.
"""

from __future__ import annotations

import importlib.util
import json
import re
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
REPO = "acme/pub"

CI_PATHS = [
    ".github/workflows/ci.yml",
    ".github/actions/setup/action.yml",
    ".github/test-tools/requirements.txt",
    ".github/CODEOWNERS",
    "scripts/ci/leak_scan.sh",
    "scripts/check_portability.sh",
    "scripts/check_review_depth.py",
    "scripts/assemble_changelog.py",
    "config/mutation_gate.json",
    ".gitleaks.toml",
    ".gitleaksignore",
    ".gitignore",
    "src/genesis/.ignore",
    "docs/guide/.rgignore",
]
#: Near misses: each shares a prefix or a basename with a CI-defining path.
OTHER_PATHS = [
    "src/x.py",
    "docs/.github/workflows/ci.yml",
    "scripts/ci.py",
    "scripts/cix/a.py",
    "scripts/checkpoint.py",
    "scripts/bootstrap.sh",
    "docs/.gitleaks.toml",
    "docs/scripts/ci/leak_scan.sh",
    "config/mutation_gate.json.bak",
    "src/x.gitignore",
    "src/gitignore",
]


def _files(*names, renamed_from=None):
    rows = [{"filename": n, "previous_filename": None} for n in names]
    if renamed_from:
        rows.append({"filename": "docs/moved.yml", "previous_filename": renamed_from})
    return "\n".join(json.dumps(r) for r in rows)


def _facts(**over):
    facts = {
        "headRefOid": HEAD,
        "baseRefName": "main",
        "isCrossRepository": True,
        "authorAssociation": "CONTRIBUTOR",
        "author": {"__typename": "User", "login": WHO},
        "userContentEdits": {"totalCount": 0, "nodes": []},
        "timelineItems": {"filteredCount": 0, "nodes": []},
        # The history facts the outside-contribution exemption reads: a pull
        # request that was never force-pushed, deleted, restored or reopened.
        "forcePushes": {"filteredCount": 0, "nodes": []},
        "headMoves": {"filteredCount": 0},
        "reopens": {"filteredCount": 0},
    }
    facts.update(over)
    return json.dumps(facts)


def _commits():
    return json.dumps(
        {"sha": HEAD, "parents": 1, "author": WHO, "committer": WHO, "message": "fix the thing"}
    )


def _rollup():
    return json.dumps(
        {
            "headRefOid": HEAD,
            "statusCheckRollup": [
                {"name": "leak-detector", "workflowName": "CI", "conclusion": "SUCCESS"}
            ],
        }
    )


def _marker(head):
    return json.dumps(
        {
            "login": "owner",
            "author_association": "OWNER",
            "body": "scheduled review done. VERDICT: PASS\n"
            f"<!-- genesis-scheduled-review: head={head} kind=leaks -->",
        }
    )


@pytest.fixture(autouse=True)
def _base(monkeypatch):
    monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", REPO)
    monkeypatch.setenv("_TEST_REQUIRED_SCHEDULED_REVIEWS", "leaks")
    monkeypatch.setenv("_TEST_GH_SCHEDULED_COMMENTS", "")
    monkeypatch.setenv("_TEST_GH_ROLLUP_WITH_HEAD", _rollup())
    monkeypatch.setenv("_TEST_GH_OUTSIDE_PR", _facts())
    monkeypatch.setenv("_TEST_GH_PR_COMMITS", _commits())
    monkeypatch.setenv("_TEST_GH_PR_FILES", _files("src/x.py"))
    monkeypatch.setenv("_TEST_GH_COMPARE_STATUS", "ahead")
    _mod._reset_pr_files_cache()
    yield
    _mod._reset_pr_files_cache()


def _state():
    return _mod._fork_ci_edit("7", REPO)


def _gate(exempt_out=None, relief_out=None):
    return _mod._check_scheduled_claude_reviewed_head(
        "7", head_sha=HEAD, repo=REPO, exempt_out=exempt_out, relief_out=relief_out
    )


class TestState:
    """``_fork_ci_edit``: ``no`` | ``yes`` | ``unknown``, one cell per row."""

    @pytest.mark.parametrize("path", CI_PATHS)
    def test_a_fork_pr_touching_a_ci_defining_path_is_yes(self, monkeypatch, path):
        monkeypatch.setenv("_TEST_GH_PR_FILES", _files("src/x.py", path))
        state, files, why = _state()
        assert (state, files, why) == ("yes", [path], "")

    @pytest.mark.parametrize("path", OTHER_PATHS)
    def test_a_near_miss_path_is_no(self, monkeypatch, path):
        monkeypatch.setenv("_TEST_GH_PR_FILES", _files(path))
        assert _state() == ("no", [], "")

    def test_no_ci_path_means_no_without_reading_the_fork_flag(self, monkeypatch):
        """The common PR pays no extra read: an unreadable fork flag changes nothing."""
        monkeypatch.setenv("_TEST_GH_OUTSIDE_PR", "__error__")
        assert _state() == ("no", [], "")

    def test_a_rename_out_of_a_ci_path_counts(self, monkeypatch):
        monkeypatch.setenv(
            "_TEST_GH_PR_FILES", _files("src/x.py", renamed_from=".github/workflows/ci.yml")
        )
        state, files, _ = _state()
        assert state == "yes"
        assert files == [".github/workflows/ci.yml"]

    def test_every_touched_ci_path_is_listed_sorted(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_PR_FILES", _files(*reversed(CI_PATHS), "src/x.py"))
        assert _state() == ("yes", sorted(CI_PATHS), "")

    def test_a_pr_in_this_repository_is_no(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_PR_FILES", _files(".github/workflows/ci.yml"))
        monkeypatch.setenv("_TEST_GH_OUTSIDE_PR", _facts(isCrossRepository=False))
        assert _state() == ("no", [], "")

    @pytest.mark.parametrize(
        "facts",
        ["__error__", _facts(isCrossRepository=None), json.dumps({"headRefOid": HEAD})],
        ids=["unreadable", "null-flag", "missing-flag"],
    )
    def test_an_unreadable_fork_flag_is_unknown(self, monkeypatch, facts):
        monkeypatch.setenv("_TEST_GH_PR_FILES", _files(".github/workflows/ci.yml"))
        monkeypatch.setenv("_TEST_GH_OUTSIDE_PR", facts)
        state, files, why = _state()
        assert state == "unknown"
        assert files == [".github/workflows/ci.yml"]
        assert "fork" in why

    def test_an_unreadable_file_list_on_a_fork_is_unknown(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_PR_FILES", "__error__")
        state, files, why = _state()
        assert (state, files) == ("unknown", [])
        assert "file list" in why

    def test_an_unreadable_file_list_off_a_fork_is_no(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_PR_FILES", "__error__")
        monkeypatch.setenv("_TEST_GH_OUTSIDE_PR", _facts(isCrossRepository=False))
        assert _state() == ("no", [], "")

    def test_nothing_readable_is_unknown(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_PR_FILES", "__error__")
        monkeypatch.setenv("_TEST_GH_OUTSIDE_PR", "__error__")
        assert _state()[0] == "unknown"


class TestLeaksExemption:
    def test_control_a_fork_pr_with_no_ci_path_is_exempt(self):
        exempt: list = []
        assert _gate(exempt_out=exempt) is None
        assert exempt == [("leaks", WHO)]

    @pytest.mark.parametrize("path", CI_PATHS)
    def test_a_fork_pr_touching_a_ci_path_is_not_exempt(self, monkeypatch, path):
        monkeypatch.setenv("_TEST_GH_PR_FILES", _files("src/x.py", path))
        exempt: list = []
        msg = _gate(exempt_out=exempt)
        assert msg and "leaks" in msg
        assert exempt == []
        assert "define CI" in msg and path in msg

    def test_an_unknown_state_is_not_exempt_and_says_so(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_PR_FILES", "__error__")
        exempt: list = []
        msg = _gate(exempt_out=exempt)
        assert msg and exempt == []
        assert "could not check" in msg

    def test_a_leaks_marker_at_head_still_passes(self, monkeypatch):
        """The rule removes a shortcut; a real review at this head is still a pass."""
        monkeypatch.setenv("_TEST_GH_PR_FILES", _files(".github/workflows/ci.yml"))
        monkeypatch.setenv("_TEST_GH_SCHEDULED_COMMENTS", _marker(HEAD))
        assert _gate() is None


class TestLeaksRelief:
    """An accepted leaks review at an EARLIER head, green leak-detector at this one.
    On a fork PR it is never carried forward, whatever the PR touches."""

    @pytest.fixture(autouse=True)
    def _carried(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_SCHEDULED_COMMENTS", _marker(EARLIER))
        # A maintainer's fork PR: never exempt, so only the relief could pass it.
        monkeypatch.setenv("_TEST_GH_OUTSIDE_PR", _facts(authorAssociation="COLLABORATOR"))

    def test_control_a_pr_in_this_repository_keeps_its_relief(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_OUTSIDE_PR", _facts(isCrossRepository=False))
        relief: list = []
        assert _gate(relief_out=relief) is None
        assert relief == [("leaks", EARLIER[:12], "leak-detector")]

    def test_control_it_keeps_it_even_when_it_touches_a_ci_path(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_PR_FILES", _files(".github/workflows/ci.yml"))
        monkeypatch.setenv("_TEST_GH_OUTSIDE_PR", _facts(isCrossRepository=False))
        relief: list = []
        assert _gate(relief_out=relief) is None
        assert relief == [("leaks", EARLIER[:12], "leak-detector")]

    def test_a_fork_pr_gets_no_relief_whatever_it_touches(self):
        relief: list = []
        msg = _gate(relief_out=relief)
        assert msg and relief == []
        assert "no earlier review is carried forward on a fork PR" in msg

    def test_an_unreadable_fork_flag_gets_no_relief(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_OUTSIDE_PR", "__error__")
        relief: list = []
        msg = _gate(relief_out=relief)
        assert msg and relief == []
        assert "could not read whether this is a fork PR" in msg

    def test_a_fork_pr_touching_a_ci_path_says_both(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_PR_FILES", _files("scripts/ci/leak_scan.sh"))
        msg = _gate() or ""
        assert "define CI" in msg and "scripts/ci/leak_scan.sh" in msg
        assert "no earlier review is carried forward on a fork PR" in msg

    def test_with_nothing_to_carry_the_message_does_not_mention_relief(self, monkeypatch):
        """A fork PR with no review at any head: there is nothing to carry forward,
        so the refusal line would describe a decision that was not made."""
        monkeypatch.setenv("_TEST_GH_SCHEDULED_COMMENTS", "")
        msg = _gate() or ""
        assert "leaks" in msg and "carried forward" not in msg


class TestCiRowInTheReport:
    def _report(self, monkeypatch, capsys, *, ci=("green", [])):
        monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)
        monkeypatch.setenv("_TEST_GH_SCHEDULED_COMMENTS", _marker(HEAD))
        monkeypatch.setattr(_mod, "_pr_ci_status", lambda n, repo=None: ci)
        monkeypatch.setattr(_mod, "_check_mergeable", lambda n, repo=None: "MERGEABLE")
        _mod.check_pr_report("7", repo=REPO)
        out = capsys.readouterr().out
        lines = out.splitlines()
        start = next(i for i, ln in enumerate(lines) if ln.startswith("ci "))
        end = next(i for i, ln in enumerate(lines) if ln.startswith("main-settled"))
        return "\n".join(lines[start:end])

    def test_control_a_green_fork_pr_with_no_ci_path_has_a_plain_row(self, monkeypatch, capsys):
        row = self._report(monkeypatch, capsys)
        assert row.strip() == "ci             : green"

    def test_a_green_fork_pr_touching_a_workflow_blocks_and_names_it(self, monkeypatch, capsys):
        monkeypatch.setenv("_TEST_GH_PR_FILES", _files(".github/workflows/ci.yml"))
        row = self._report(monkeypatch, capsys)
        assert "BLOCK" in row
        assert ".github/workflows/ci.yml" in row
        assert "CI override" in row

    def test_a_red_fork_pr_touching_a_workflow_names_both(self, monkeypatch, capsys):
        monkeypatch.setenv("_TEST_GH_PR_FILES", _files(".github/workflows/ci.yml"))
        row = self._report(monkeypatch, capsys, ci=("red", ["test"]))
        assert row.startswith("ci             : red (test)")
        assert "BLOCK" in row and ".github/workflows/ci.yml" in row

    def test_an_unknown_state_blocks_as_could_not_check(self, monkeypatch, capsys):
        monkeypatch.setenv("_TEST_GH_PR_FILES", "__error__")
        row = self._report(monkeypatch, capsys)
        assert "BLOCK" in row and "could not check" in row
        # A failed read is retried; there are no changes to read yet.
        assert "Retry first" in row and "after reading those changes" not in row

    def test_a_file_name_cannot_forge_a_report_row(self, monkeypatch, capsys):
        """A file name is the PR author's text. One holding line breaks and a
        terminal escape must stay inside the one line that quotes it."""
        hostile = ".github/a\nci             : green\r\nverdict        : MERGEABLE\x1b[2K"
        monkeypatch.setenv("_TEST_GH_PR_FILES", _files(hostile))
        assert _state()[0] == "yes"
        text = _mod._fork_ci_edit_text(*_state())
        assert "\n" not in text and "\r" not in text and "\x1b" not in text
        row = self._report(monkeypatch, capsys)
        assert [ln for ln in row.splitlines() if ln.startswith(("ci ", "verdict"))] == [
            "ci             : green"
        ]

    def test_off_the_canonical_repo_the_row_is_unchanged(self, monkeypatch, capsys):
        monkeypatch.setenv("_TEST_GH_PR_FILES", _files(".github/workflows/ci.yml"))
        monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", "acme/other")
        row = self._report(monkeypatch, capsys)
        assert row.strip() == "ci             : green"

    def test_a_pr_in_this_repository_is_unchanged(self, monkeypatch, capsys):
        monkeypatch.setenv("_TEST_GH_PR_FILES", _files(".github/workflows/ci.yml"))
        monkeypatch.setenv("_TEST_GH_OUTSIDE_PR", _facts(isCrossRepository=False))
        row = self._report(monkeypatch, capsys)
        assert row.strip() == "ci             : green"

    def test_a_long_file_list_states_its_count(self, monkeypatch, capsys):
        names = [f".github/workflows/w{i:02d}.yml" for i in range(9)]
        monkeypatch.setenv("_TEST_GH_PR_FILES", _files(*names))
        row = self._report(monkeypatch, capsys)
        assert "9 file(s)" in row
        assert "+3 more" in row
        assert names[0] in row and names[8] not in row


class TestReceiptOutcome:
    @pytest.mark.parametrize("state", ["green", "unknown"])
    def test_an_overridden_fork_ci_edit_is_waived(self, state):
        assert _mod._ci_receipt_outcome(state, True, True, fork_edit=True) == "waived"

    def test_without_a_fork_ci_edit_green_is_still_ok(self):
        assert _mod._ci_receipt_outcome("green", True, True) == "ok"
        assert _mod._ci_receipt_outcome("green", True, False, fork_edit=False) == "ok"


#: Repo scripts a ``pull_request`` workflow step runs AS THE CODE UNDER TEST, not as a
#: check of the PR. They stay off the list on purpose; a new script a workflow starts
#: running must be put either on the list or here, with the reason.
_RUN_AS_THE_CODE_UNDER_TEST = {
    "scripts/bootstrap.sh": "the install the fresh-install and audit jobs exercise",
    "scripts/genesis_mcp_server.py": "the server whose tool list the audit job reads",
    "scripts/hooks/git_push_guard.py": "the gate; merge-gate runs the BASE branch's copy",
    "scripts/lib/cc_version.sh": "install code sourced by the fresh-install job",
    "scripts/lib/managed_units.sh": "install code sourced by the fresh-install job",
    "scripts/lib/venv_setup.sh": "install code sourced by the fresh-install job",
}


class TestThePathListFollowsTheWorkflows:
    """The list is a floor, and this keeps the floor where the workflows are: a
    script a ``pull_request`` workflow starts running has to be classified."""

    #: A repo script path at the start of a word: `tests/test_scripts/x.py` is not one.
    _SCRIPT = r"(?<![\w/.-])scripts/[\w./-]+\.(?:sh|py)"

    def _run_step_scripts(self):
        import yaml

        found: set[str] = set()
        for wf in sorted((_WORKTREE / ".github" / "workflows").glob("*.yml")):
            doc = yaml.safe_load(wf.read_text())
            # PyYAML reads the bare key `on` as the boolean True.
            on = doc.get(True, doc.get("on"))
            events = on if isinstance(on, (list, str)) else list(on or {})
            if "pull_request" not in events:
                continue
            for job in (doc.get("jobs") or {}).values():
                for step in job.get("steps") or []:
                    found.update(re.findall(self._SCRIPT, step.get("run") or ""))
        return found

    def _scan_code(self):
        """leak_scan.sh without its comment lines (they name files it never runs)."""
        text = (_WORKTREE / "scripts" / "ci" / "leak_scan.sh").read_text()
        return "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))

    def test_every_script_a_pull_request_workflow_runs_is_classified(self):
        scripts = self._run_step_scripts()
        assert len(scripts) > 20, "few scripts parsed out of the workflows: this test reads little"
        unclassified = sorted(
            s for s in scripts if not _mod._defines_ci(s) and s not in _RUN_AS_THE_CODE_UNDER_TEST
        )
        assert unclassified == []

    def test_the_under_test_set_names_only_scripts_still_run_and_not_listed(self):
        scripts = self._run_step_scripts()
        assert sorted(s for s in _RUN_AS_THE_CODE_UNDER_TEST if s not in scripts) == []
        assert sorted(s for s in _RUN_AS_THE_CODE_UNDER_TEST if _mod._defines_ci(s)) == []

    def test_the_scan_script_and_what_it_calls_are_covered(self):
        text = self._scan_code()
        called = sorted(set(re.findall(self._SCRIPT, text)))
        configs = sorted(set(re.findall(r"-c\s+(\.[\w.-]+\.toml)", text)))
        assert called and configs, "nothing parsed out of leak_scan.sh: this test reads nothing"
        assert [p for p in called + configs if not _mod._defines_ci(p)] == []

    def test_inline_python_in_the_scan_script_does_not_import_from_the_checkout(self):
        """``python3 -c`` puts the working directory first on the import path; the
        scan runs in the scanned checkout, so each call must carry -P or -I."""
        text = self._scan_code()
        calls = re.findall(r"python3\b[^\n|;&]*", text)
        inline = [c for c in calls if re.search(r"\s-c\b", c)]
        assert inline, "no inline python call found: this test reads nothing"
        assert [c for c in inline if not re.search(r"\s-(?:P|I)\b", c)] == []
