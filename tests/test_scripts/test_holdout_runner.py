"""Tests for scripts/holdout_runner.py.

A real temporary git repository supplies the parent and merge commits, so the
worktree checkout, the diff and the per-arm runs are exercised for real; only
the two read-only ``gh`` queries are replaced. The scenarios are synthetic.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

REPO_DIR = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "holdout_runner_under_test", REPO_DIR / "scripts" / "holdout_runner.py"
)
hr = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = hr  # dataclasses resolve annotations through sys.modules
_spec.loader.exec_module(hr)
_REAL_SCRATCH_BASE = hr._scratch_base

STEP_MARKER = "steps-marker-never-printed"
HIDDEN_EXPECT = "hidden-expectation-never-printed"
ISSUE = 41


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


def _init(root: Path) -> None:
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@example.invalid")
    _git(root, "config", "user.name", "t")


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, str, str]:
    """A repo whose 'merge' commit changes calc.py's answer and src/pkgx."""
    root = tmp_path / "repo"
    _init(root)
    (root / "calc.py").write_text(
        "def f():\n    return 'alpha-one'\n\ndef g():\n    return 'gamma'\n"
    )
    (root / "other.py").write_text("X = 1\n")
    (root / "src" / "pkgx").mkdir(parents=True)
    (root / "src" / "pkgx" / "__init__.py").write_text("VALUE = 'before'\n")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "parent")
    parent = _git(root, "rev-parse", "HEAD")
    (root / "calc.py").write_text(
        "def f():\n    return 'beta-two'\n\ndef g():\n    return 'gamma'\n"
    )
    (root / "src" / "pkgx" / "__init__.py").write_text("VALUE = 'after'\n")
    _git(root, "commit", "-q", "-am", "merge")
    merge = _git(root, "rev-parse", "HEAD")
    return root, parent, merge


def _scenario(sid, *, touches="calc.py", before="PASS", steps, expect, extra=""):
    issue = f"Issue: {ISSUE}\n" if before == "FAIL" and "Issue:" not in extra else ""
    return (
        f"## {sid} title\n"
        f"Protects: protects {sid}\n"
        f"Touches: {touches}\n"
        f"Expect-before: {before}\n"
        f"{issue}{extra}"
        "Steps:\n```sh\n"
        f"# {STEP_MARKER}\n{steps}\n```\n"
        "Expect:\n```\n"
        f"{expect}\n```\n\n"
    )


def _call(name: str) -> str:
    return f"\"$HOLDOUT_PYTHON\" -c 'import calc; print(calc.{name}())'"


@pytest.fixture
def fake_gh(monkeypatch, repo):
    root, _, merge = repo
    state = {
        "state": "MERGED",
        "base": "main",
        "closing": [],
        "body": "",
        "cwds": [],
        "issue": "OPEN",
    }

    def gh_json(args, cwd):
        state["cwds"].append(Path(cwd))
        if args[:2] == ["pr", "view"]:
            return {
                "state": state["state"],
                "mergeCommit": {"oid": merge},
                "baseRefName": state["base"],
                "body": state["body"],
                "closingIssuesReferences": [
                    {"number": n, "repository": {"name": name, "owner": {"login": owner}}}
                    for owner, name, n in (
                        (c if isinstance(c, tuple) else ("acme", "widgets", c))
                        for c in state["closing"]
                    )
                ],
            }
        if args[:2] == ["repo", "view"]:
            return {"defaultBranchRef": {"name": "main"}, "nameWithOwner": "acme/widgets"}
        if args[:2] == ["issue", "view"]:
            return {"state": state["issue"]}
        raise AssertionError(f"unexpected gh call: {args}")

    monkeypatch.setattr(hr, "gh_json", gh_json)
    return state


@pytest.fixture(autouse=True)
def _scratch(monkeypatch, tmp_path):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(hr, "_scratch_base", lambda: str(scratch))
    return scratch


def _run_pr(repo, holdout_text, tmp_path, capsys) -> tuple[int, str]:
    root, _, _ = repo
    holdout = tmp_path / "HOLDOUT.md"
    holdout.write_text(holdout_text)
    rc = hr.main(["--pr", "7", "--root", str(root), "--holdout", str(holdout)])
    return rc, capsys.readouterr().out


def _lines(out: str) -> dict[str, str]:
    return {ln.split()[0]: ln for ln in out.splitlines() if ln.startswith("H-")}


def _at_path(root, text, tmp_path, capsys, *ids) -> tuple[int, str]:
    holdout = tmp_path / "HOLDOUT.md"
    holdout.write_text(text)
    argv = ["--at-path", str(root), "--holdout", str(holdout)]
    for sid in ids:
        argv += ["--scenario", sid]
    rc = hr.main(argv)
    return rc, capsys.readouterr().out


def test_regression_verdicts(repo, fake_gh, tmp_path, capsys):
    text = (
        _scenario("H-01", steps=_call("f"), expect="alpha-one")  # regressed
        + _scenario("H-02", steps=_call("g"), expect="gamma")  # pass
        + _scenario("H-03", touches="other.py", steps=_call("g"), expect="gamma")  # untouched
        + _scenario("H-04", steps=_call("f"), expect="beta-two")  # fixed
        + _scenario("H-05", steps=_call("f"), expect="never")  # broken before
    )
    rc, out = _run_pr(repo, text, tmp_path, capsys)
    lines = _lines(out)
    assert lines["H-01"].startswith("H-01 REGRESSED — protects H-01 — observed exit=0")
    assert '"beta-two"' in lines["H-01"]
    assert lines["H-02"] == "H-02 PASS — protects H-02"
    assert "H-03" not in lines
    assert lines["H-04"] == "H-04 FIXED — protects H-04"
    assert lines["H-05"].startswith("H-05 BROKEN-BEFORE — protects H-05 — observed")
    assert "4 scenario(s) apply to it (2 changed file(s)), 1 do not" in out
    assert rc == 1


def _intent_set() -> str:
    return (
        _scenario("H-01", before="FAIL", steps=_call("f"), expect="beta-two")  # lands here
        + _scenario("H-02", before="FAIL", steps=_call("f"), expect="never")  # never lands
        + _scenario("H-03", before="FAIL", steps=_call("g"), expect="gamma")  # already true
    )


def test_intent_verdicts_when_the_pr_closes_the_issue(repo, fake_gh, tmp_path, capsys):
    fake_gh["closing"] = [ISSUE]
    rc, out = _run_pr(repo, _intent_set(), tmp_path, capsys)
    lines = _lines(out)
    assert lines["H-01"] == "H-01 DELIVERED — protects H-01"
    assert lines["H-02"].startswith("H-02 NOT-DELIVERED — protects H-02 — observed")
    assert lines["H-03"] == "H-03 STALE-INTENT — protects H-03"
    assert rc == 1


def test_a_closing_keyword_in_the_body_links_the_issue(repo, fake_gh, tmp_path, capsys):
    fake_gh["body"] = f"Fixes #{ISSUE}."
    rc, out = _run_pr(repo, _intent_set(), tmp_path, capsys)
    assert _lines(out)["H-02"].startswith("H-02 NOT-DELIVERED")
    assert rc == 1


@pytest.mark.parametrize(
    "body", [f"Part of #{ISSUE}.", f"Implements #{ISSUE}", f"Split: PR 1 of 3 for #{ISSUE}"]
)
def test_a_partial_link_never_charges_the_pr(repo, fake_gh, tmp_path, capsys, body):
    """Under a split every PR but the last is "part of" the issue and cannot
    deliver its intent; charging each would open a false fail-intent per PR."""
    fake_gh["body"] = body
    rc, out = _run_pr(repo, _intent_set(), tmp_path, capsys)
    assert _lines(out)["H-02"] == "H-02 PENDING — protects H-02"
    assert rc == 0


def test_an_unlinked_pr_is_never_charged_with_an_intent_scenario(repo, fake_gh, tmp_path, capsys):
    fake_gh["body"] = (
        f"Unrelated to #{ISSUE}; see owner/other#{ISSUE}, #{ISSUE}0 and Replaces: #{ISSUE}."
    )
    rc, out = _run_pr(repo, _intent_set(), tmp_path, capsys)
    lines = _lines(out)
    assert lines["H-01"] == "H-01 DELIVERED-UNLINKED — protects H-01"
    assert lines["H-02"] == "H-02 PENDING — protects H-02"
    assert lines["H-03"] == "H-03 STALE-INTENT — protects H-03"
    assert rc == 0


def test_no_steps_or_passing_expectation_is_ever_printed(repo, fake_gh, tmp_path, capsys):
    text = _scenario("H-01", steps=f"echo {HIDDEN_EXPECT}; echo leak >&2", expect=HIDDEN_EXPECT)
    rc, out = _run_pr(repo, text, tmp_path, capsys)
    assert "H-01 PASS" in out
    assert HIDDEN_EXPECT not in out
    assert STEP_MARKER not in out
    assert "leak" not in out
    assert rc == 0


def test_matching_stdout_with_wrong_exit_does_not_echo_stdout(repo, fake_gh, tmp_path, capsys):
    text = _scenario("H-01", steps=f"echo {HIDDEN_EXPECT}; exit 3", expect=HIDDEN_EXPECT)
    rc, out = _run_pr(repo, text, tmp_path, capsys)
    assert "BROKEN-BEFORE" in out
    assert "stdout as expected, exit=3 (wrong exit status)" in out
    assert HIDDEN_EXPECT not in out
    assert rc == 0  # broken before this PR: not attributable to it


def test_expect_exit_is_honoured(repo, fake_gh, tmp_path, capsys):
    text = _scenario("H-01", steps="echo out; exit 4", expect="out", extra="Expect-exit: 4\n")
    _, out = _run_pr(repo, text, tmp_path, capsys)
    assert "H-01 PASS" in out


def test_each_arm_imports_its_own_tree(repo, fake_gh, tmp_path, capsys):
    """PYTHONPATH puts the arm's src first, so an editable install elsewhere
    cannot hand both arms the same package."""
    step = "\"$HOLDOUT_PYTHON\" -c 'import pkgx; print(pkgx.VALUE)'"
    text = _scenario("H-01", touches="src/*", steps=step, expect="before")
    _, out = _run_pr(repo, text, tmp_path, capsys)
    assert _lines(out)["H-01"].startswith("H-01 REGRESSED")
    assert '"after"' in out


def test_gh_runs_in_the_root_checkout(repo, fake_gh, tmp_path, capsys):
    root, _, _ = repo
    _run_pr(repo, _scenario("H-01", steps=_call("g"), expect="gamma"), tmp_path, capsys)
    assert fake_gh["cwds"] and all(c == root.resolve() for c in fake_gh["cwds"])


def test_worktrees_and_scratch_are_removed(repo, fake_gh, tmp_path, capsys, _scratch):
    root, _, _ = repo
    _run_pr(repo, _scenario("H-01", steps=_call("g"), expect="gamma"), tmp_path, capsys)
    assert _git(root, "worktree", "list").count("\n") == 0  # only the main tree
    assert list(_scratch.iterdir()) == []


def test_steps_run_isolated_from_live_state(repo, tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "token-value-never-visible")
    monkeypatch.setenv("SOME_API_KEY", "key-value-never-visible")
    root, _, _ = repo
    checks = {
        "home": f'[ "$HOME" != "{Path.home()}" ]',
        "gh": '[ -z "${GH_TOKEN:-}" ]',
        "key": '[ -z "${SOME_API_KEY:-}" ]',
        "root": f'[ "$HOLDOUT_ROOT" = "{root.resolve()}" ] && [ "$GENESIS_REPO_ROOT" = "$HOLDOUT_ROOT" ]',
        "pypath": '[ "$PYTHONPATH" = "$HOLDOUT_ROOT/src" ]',
        "db": '[ "${GENESIS_DB_PATH#$TMPDIR/}" != "$GENESIS_DB_PATH" ]',
        "qdrant": f'[ "$QDRANT_URL" = "{hr.UNROUTABLE_QDRANT}" ]',
        "python": f'[ "$HOLDOUT_PYTHON" = "{sys.executable}" ]',
    }
    step = "; ".join(f"{cmd} && echo {name}-ok || echo {name}-BAD" for name, cmd in checks.items())
    _, out = _at_path(root, _scenario("H-01", steps=step, expect="x"), tmp_path, capsys)
    assert "-BAD" not in out
    for name in checks:
        assert f"{name}-ok" in out


def test_no_holdout_file_is_a_clean_no_op(repo, tmp_path, capsys):
    root, _, _ = repo
    rc = hr.main(["--pr", "7", "--root", str(root), "--holdout", str(tmp_path / "absent.md")])
    assert rc == 0
    assert capsys.readouterr().out.strip() == "no holdout on this install"


def test_unreadable_holdout_is_exit_3_not_1(repo, tmp_path, capsys):
    root, _, _ = repo
    holdout = tmp_path / "HOLDOUT.md"
    holdout.write_bytes(b"## H-01 \xff\xfe broken\n")
    rc = hr.main(["--at-path", str(root), "--holdout", str(holdout)])
    assert rc == 3
    assert "cannot run: UnicodeDecodeError" in capsys.readouterr().out


def test_unmerged_pr_cannot_run(repo, fake_gh, tmp_path, capsys):
    fake_gh["state"] = "OPEN"
    rc, out = _run_pr(repo, _scenario("H-01", steps="true", expect=""), tmp_path, capsys)
    assert rc == 3
    assert "cannot run: PR #7 is not merged" in out


def test_pr_merged_into_another_branch_cannot_run(repo, fake_gh, tmp_path, capsys):
    fake_gh["base"] = "feature-x"
    rc, out = _run_pr(repo, _scenario("H-01", steps="true", expect=""), tmp_path, capsys)
    assert rc == 3
    assert "not the default branch" in out


def test_a_moved_file_still_triggers_scenarios_on_its_old_path(tmp_path, monkeypatch, capsys):
    root = tmp_path / "mv"
    _init(root)
    (root / "old").mkdir()
    (root / "old" / "mod.py").write_text("X = 1\n")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "parent")
    _git(root, "mv", "old/mod.py", "new_mod.py")
    _git(root, "commit", "-q", "-m", "move")
    merge = _git(root, "rev-parse", "HEAD")
    monkeypatch.setattr(
        hr,
        "gh_json",
        lambda args, cwd: (
            {"state": "MERGED", "mergeCommit": {"oid": merge}, "baseRefName": "main"}
            if args[0] == "pr"
            else {"defaultBranchRef": {"name": "main"}}
        ),
    )
    holdout = tmp_path / "HOLDOUT.md"
    holdout.write_text(
        _scenario("H-01", touches="old/mod.py", steps="test -f old/mod.py && echo y", expect="y")
    )
    rc = hr.main(["--pr", "7", "--root", str(root), "--holdout", str(holdout)])
    out = capsys.readouterr().out
    assert out.splitlines()[-1].startswith("H-01 REGRESSED")
    assert rc == 1


def test_malformed_scenarios_are_named_and_skipped(repo, fake_gh, tmp_path, capsys):
    text = (
        "## H-01 no expect\nProtects: p\nTouches: calc.py\nExpect-before: PASS\n"
        "Steps:\n```sh\ntrue\n```\n\n"
        "## H-02 bad before\nProtects: p\nTouches: calc.py\nExpect-before: MAYBE\n"
        "Steps:\n```sh\ntrue\n```\nExpect:\n```\n\n```\n\n"
        "## H-03 no before\nProtects: p\nTouches: calc.py\n"
        "Steps:\n```sh\ntrue\n```\nExpect:\n```\n\n```\n\n"
        "## H-04 intent without issue\nProtects: p\nTouches: calc.py\nExpect-before: FAIL\n"
        "Steps:\n```sh\ntrue\n```\nExpect:\n```\n\n```\n\n"
        + _scenario("H-05", steps=_call("g"), expect="gamma")
        + _scenario("H-05", steps=_call("g"), expect="gamma")
        + _scenario("H-06", steps=_call("g"), expect="gamma")
    )
    rc, out = _run_pr(repo, text, tmp_path, capsys)
    assert "H-01 MALFORMED — no Expect block" in out
    assert "H-02 MALFORMED — Expect-before must be PASS or FAIL" in out
    assert "H-03 MALFORMED — Expect-before must be PASS or FAIL" in out
    assert "H-04 MALFORMED — an intent scenario needs an Issue: line" in out
    assert out.count("H-05 MALFORMED — duplicate id") == 2
    assert "H-06 PASS" in out


def test_another_heading_ends_a_scenario():
    text = (
        _scenario("H-01", steps="echo a", expect="a")
        + "## Retired: H-00\nExpect-before: FAIL\nTouches: elsewhere.py\n"
        + "Steps:\n```sh\necho b\n```\n"
    )
    (sc,) = hr.parse_holdout(text)
    assert sc.problem is None
    assert sc.expect_before == "PASS" and sc.touches == ["calc.py"]
    assert sc.steps.endswith("echo a")


def test_fences_outside_a_scenario_are_not_parsed():
    text = "Notes:\n```\nTouches: x\nExpect-before: FAIL\n```\n\n" + _scenario(
        "H-01", steps="echo a", expect="a"
    )
    scs = hr.parse_holdout(text)
    assert [sc.sid for sc in scs] == ["H-01"]
    assert scs[0].problem is None and scs[0].expect_before == "PASS"


def test_a_scenario_heading_inside_a_notes_block_still_starts_a_scenario():
    """Failing toward a noisy MALFORMED line, never toward a lost scenario."""
    text = "Notes:\n```\n## H-09 fake\n```\n\n" + _scenario("H-01", steps="echo a", expect="a")
    scs = {sc.sid: sc for sc in hr.parse_holdout(text)}
    assert scs["H-09"].problem is not None
    assert scs["H-01"].problem is None and scs["H-01"].expect == "a"


def test_unclosed_block_is_malformed():
    scs = hr.parse_holdout(
        "## H-01 t\nProtects: p\nTouches: a\nExpect-before: PASS\nSteps:\n```sh\ntrue\n"
    )
    assert scs[0].problem == "unclosed code block"


def test_step_timeout_kills_everything_the_step_started(repo, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(hr, "STEP_TIMEOUT_S", 1)
    root, _, _ = repo
    pidfile = tmp_path / "child.pid"
    started = time.monotonic()
    _, out = _at_path(
        root,
        _scenario("H-01", steps=f"sleep 30 & echo $! > {pidfile}; wait", expect=""),
        tmp_path,
        capsys,
    )
    assert "H-01 FAIL — observed timed out after 1s" in out
    # A surviving child holds stdout open, so the run itself would stall for 30s.
    assert time.monotonic() - started < 15
    pid = int(pidfile.read_text())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        pytest.fail(f"step child {pid} survived the timeout")


def test_at_path_reports_pass_fail_and_unknown(repo, tmp_path, capsys):
    root, _, _ = repo
    text = _scenario("H-01", steps=_call("f"), expect="beta-two") + _scenario(
        "H-02", steps=_call("f"), expect="alpha-one"
    )
    rc, out = _at_path(root, text, tmp_path, capsys, "H-01", "H-02", "H-09")
    assert "H-01 PASS" in out
    assert 'H-02 FAIL — observed exit=0, stdout="beta-two"' in out
    assert "H-09 UNKNOWN" in out
    assert rc == 2


def test_long_observed_output_states_the_omission(repo, tmp_path, capsys):
    root, _, _ = repo
    _, out = _at_path(
        root, _scenario("H-01", steps="printf 'y%.0s' $(seq 1 1000)", expect="n"), tmp_path, capsys
    )
    assert "[600 more chars omitted]" in out


@pytest.mark.parametrize(
    "body", [f"Closes #{ISSUE}", f"fixes #{ISSUE}.", f"Resolves: #{ISSUE}", f"closed #{ISSUE}"]
)
def test_closing_keywords_link_the_issue(repo, fake_gh, tmp_path, capsys, body):
    fake_gh["body"] = body
    rc, out = _run_pr(repo, _intent_set(), tmp_path, capsys)
    assert _lines(out)["H-02"].startswith("H-02 NOT-DELIVERED")
    assert rc == 1


def test_a_linked_intent_scenario_runs_whatever_files_the_pr_touched(
    repo, fake_gh, tmp_path, capsys
):
    fake_gh["closing"] = [ISSUE]
    text = _scenario(
        "H-01", before="FAIL", touches="somewhere/else.py", steps=_call("f"), expect="never"
    )
    rc, out = _run_pr(repo, text, tmp_path, capsys)
    assert _lines(out)["H-01"].startswith("H-01 NOT-DELIVERED")
    assert rc == 1


def test_an_unlinked_intent_scenario_still_needs_a_touch(repo, fake_gh, tmp_path, capsys):
    text = _scenario(
        "H-01", before="FAIL", touches="somewhere/else.py", steps=_call("f"), expect="never"
    )
    rc, out = _run_pr(repo, text, tmp_path, capsys)
    assert "H-01" not in _lines(out)
    assert rc == 0


def test_a_stray_fence_cannot_swallow_the_next_scenario():
    text = (
        _scenario("H-01", steps="echo a", expect="a")
        + "```\n\n"
        + _scenario("H-02", steps="echo b", expect="b")
    )
    scs = {sc.sid: sc for sc in hr.parse_holdout(text)}
    assert set(scs) == {"H-01", "H-02"}
    assert scs["H-02"].problem is None and scs["H-02"].expect == "b"
    assert scs["H-01"].expect == "a"


def test_a_stray_fence_inside_a_scenario_marks_it():
    text = "## H-01 t\nProtects: p\nTouches: a\nExpect-before: PASS\n```\nnotes\n\n" + _scenario(
        "H-02", steps="echo b", expect="b"
    )
    scs = {sc.sid: sc for sc in hr.parse_holdout(text)}
    assert scs["H-01"].problem == "code block not closed"
    assert scs["H-02"].problem is None


def test_an_unclosed_stray_fence_at_the_end_marks_the_scenario():
    scs = hr.parse_holdout(_scenario("H-01", steps="echo a", expect="a") + "```\ntrailing\n")
    assert scs[0].problem == "unclosed code block"


@pytest.mark.parametrize("heading", ["## H-02a title", "## H-01-retired", "## H-"])
def test_headings_that_are_not_ids_are_reported(heading):
    text = _scenario("H-01", steps="echo a", expect="a") + f"{heading}\nTouches: x\n"
    scs = hr.parse_holdout(text)
    assert scs[0].problem is None
    assert scs[1].problem == "heading is not '## H-<digits> title'"


def test_children_left_by_a_finished_step_are_killed(repo, tmp_path, capsys):
    root, _, _ = repo
    pidfile = tmp_path / "left.pid"
    started = time.monotonic()
    _, out = _at_path(
        root,
        _scenario(
            "H-01",
            steps=f"sleep 30 >/dev/null 2>&1 & echo $! > {pidfile}; echo done",
            expect="done",
        ),
        tmp_path,
        capsys,
    )
    assert "H-01 PASS" in out
    assert time.monotonic() - started < 15
    pid = int(pidfile.read_text())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.1)
    pytest.fail(f"step child {pid} survived its step")


def test_oversized_stdout_fails_without_being_read(repo, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(hr, "STDOUT_LIMIT_BYTES", 100)
    root, _, _ = repo
    _, out = _at_path(
        root,
        _scenario("H-01", steps="head -c 500 /dev/zero | tr '\\0' y", expect="y"),
        tmp_path,
        capsys,
    )
    assert "H-01 FAIL — observed stdout over 100 bytes" in out


def test_the_ssh_agent_and_unlisted_variables_are_not_inherited(
    repo, tmp_path, capsys, monkeypatch
):
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/agent.sock")
    monkeypatch.setenv("DATABASE_URL", "postgres://example.invalid/db")
    monkeypatch.setenv("GITHUB_PAT", "pat-value")
    root, _, _ = repo
    step = 'env | cut -d= -f1 | grep -E "^(SSH_AUTH_SOCK|DATABASE_URL|GITHUB_PAT)$" || echo clean'
    _, out = _at_path(root, _scenario("H-01", steps=step, expect="clean"), tmp_path, capsys)
    assert "H-01 PASS" in out


def test_a_closing_reference_to_another_repository_does_not_link(repo, fake_gh, tmp_path, capsys):
    fake_gh["closing"] = [("other", "project", ISSUE)]
    rc, out = _run_pr(repo, _intent_set(), tmp_path, capsys)
    assert _lines(out)["H-02"] == "H-02 PENDING — protects H-02"
    assert rc == 0


def test_a_closing_reference_matches_the_repository_case_insensitively(
    repo, fake_gh, tmp_path, capsys
):
    fake_gh["closing"] = [("ACME", "Widgets", ISSUE)]
    _, out = _run_pr(repo, _intent_set(), tmp_path, capsys)
    assert _lines(out)["H-02"].startswith("H-02 NOT-DELIVERED")


def test_a_non_ascii_file_name_still_triggers_its_scenario(tmp_path, monkeypatch, capsys):
    root = tmp_path / "uni"
    _init(root)
    (root / "café.py").write_text("X = 1\n")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "parent")
    (root / "café.py").write_text("X = 2\n")
    _git(root, "commit", "-q", "-am", "merge")
    merge = _git(root, "rev-parse", "HEAD")
    monkeypatch.setattr(
        hr,
        "gh_json",
        lambda args, cwd: (
            {"state": "MERGED", "mergeCommit": {"oid": merge}, "baseRefName": "main"}
            if args[0] == "pr"
            else {"defaultBranchRef": {"name": "main"}, "nameWithOwner": "acme/widgets"}
        ),
    )
    holdout = tmp_path / "HOLDOUT.md"
    holdout.write_text(_scenario("H-01", touches="café.py", steps="echo y", expect="y"))
    hr.main(["--pr", "7", "--root", str(root), "--holdout", str(holdout)])
    assert "H-01 PASS" in capsys.readouterr().out


def test_control_characters_in_a_block_are_kept_literally(repo, tmp_path, capsys):
    root, _, _ = repo
    text = _scenario("H-01", steps="printf 'a\\fb\\n'", expect="a\fb")
    (sc,) = hr.parse_holdout(text)
    assert sc.expect == "a\fb"
    _, out = _at_path(root, text, tmp_path, capsys)
    assert "H-01 PASS" in out


def test_crlf_files_parse_like_lf_files():
    text = _scenario("H-01", steps="echo a", expect="a").replace("\n", "\r\n")
    (sc,) = hr.parse_holdout(text)
    assert sc.problem is None and sc.expect == "a" and sc.steps.endswith("echo a")


def test_a_descendant_that_starts_its_own_session_is_killed(repo, tmp_path, capsys):
    root, _, _ = repo
    pidfile = tmp_path / "escaped.pid"
    child = tmp_path / "spawn.py"
    child.write_text(
        "import subprocess\n"
        "p = subprocess.Popen(['sleep', '30'], start_new_session=True,\n"
        "                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        f"open({str(pidfile)!r}, 'w').write(str(p.pid))\n"
    )
    step = f'"$HOLDOUT_PYTHON" {child}; echo done'
    _, out = _at_path(root, _scenario("H-01", steps=step, expect="done"), tmp_path, capsys)
    assert "H-01 PASS" in out
    pid = int(pidfile.read_text())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.1)
    pytest.fail(f"descendant {pid} in its own session survived its step")


def test_the_scratch_root_is_created_never_replaced_by_the_default_temp(tmp_path, monkeypatch):
    monkeypatch.delenv("GENESIS_BIG_TMP", raising=False)
    fresh = tmp_path / "fresh-home"
    fresh.mkdir()
    monkeypatch.setenv("HOME", str(fresh))
    assert _REAL_SCRATCH_BASE() == str(fresh / "tmp")
    assert (fresh / "tmp").is_dir()


def test_an_uncreatable_scratch_root_stops_the_run(tmp_path, monkeypatch):
    monkeypatch.delenv("GENESIS_BIG_TMP", raising=False)
    blocker = tmp_path / "home-file"
    blocker.write_text("not a directory")
    monkeypatch.setenv("HOME", str(blocker))
    with pytest.raises(hr.RunnerError, match="cannot create the scratch directory"):
        _REAL_SCRATCH_BASE()


@pytest.mark.parametrize(
    "fn,args", [("gh_json", (["pr", "view"], Path("/"))), ("_git", (Path("/"), "status"))]
)
def test_a_hung_gh_or_git_becomes_a_runner_error(monkeypatch, fn, args):
    def hang(*a, **kw):
        # A call with no timeout would hang for real: that is the defect.
        assert kw.get("timeout"), f"{fn} ran its command with no timeout"
        raise subprocess.TimeoutExpired(cmd=a[0], timeout=kw["timeout"])

    monkeypatch.setattr(hr.subprocess, "run", hang)
    with pytest.raises(hr.RunnerError, match="timed out"):
        getattr(hr, fn)(*args)


def test_an_unlinked_intent_scenario_whose_issue_closed_is_flagged(repo, fake_gh, tmp_path, capsys):
    fake_gh["issue"] = "CLOSED"
    rc, out = _run_pr(repo, _intent_set(), tmp_path, capsys)
    assert _lines(out)["H-02"] == "H-02 CLOSED-NOT-DELIVERED — protects H-02"
    assert rc == 0  # not attributable to this PR


def test_an_unreadable_issue_state_stays_pending(repo, fake_gh, tmp_path, capsys, monkeypatch):
    real = hr.gh_json

    def flaky(args, cwd):
        if args[:2] == ["issue", "view"]:
            raise hr.RunnerError("network down")
        return real(args, cwd)

    monkeypatch.setattr(hr, "gh_json", flaky)
    _, out = _run_pr(repo, _intent_set(), tmp_path, capsys)
    assert _lines(out)["H-02"] == "H-02 PENDING — protects H-02"


@pytest.fixture
def install_holdout(tmp_path, monkeypatch):
    """Point the runner's install-level paths at a temporary Genesis home."""
    home = tmp_path / "ghome"
    (home / "holdout").mkdir(parents=True)
    monkeypatch.setattr(hr, "DEFAULT_HOLDOUT", home / "holdout" / "HOLDOUT.md")
    monkeypatch.setattr(hr, "EXPOSURE_LOG", home / "logs" / "holdout-exposures.jsonl")
    fence = tmp_path / "fence" / "holdout_fence.py"
    fence.parent.mkdir()
    fence.write_text("# stand-in: the fence is installed\n")
    monkeypatch.setattr(hr, "FENCE_HOOK", fence)
    return home


def _run_install(repo, home, text, capsys):
    root, _, _ = repo
    holdout = home / "holdout" / "HOLDOUT.md"
    holdout.write_text(text)
    rc = hr.main(["--pr", "7", "--root", str(root), "--holdout", str(holdout)])
    return rc, capsys.readouterr().out


def test_the_install_holdout_gets_a_ripgrep_ignore_once(repo, fake_gh, install_holdout, capsys):
    ignore = install_holdout / ".ignore"
    ignore.write_text("other/")
    text = _scenario("H-01", steps=_call("g"), expect="gamma")
    _run_install(repo, install_holdout, text, capsys)
    _run_install(repo, install_holdout, text, capsys)
    assert ignore.read_text() == "other/\nholdout/\n"


def test_a_test_holdout_file_never_writes_an_ignore(repo, fake_gh, tmp_path, capsys):
    _run_pr(repo, _scenario("H-01", steps=_call("g"), expect="gamma"), tmp_path, capsys)
    assert not (tmp_path / ".ignore").exists() and not (tmp_path.parent / ".ignore").exists()


def test_exposures_are_counted_from_the_fence_log(repo, fake_gh, install_holdout, capsys):
    log = install_holdout / "logs" / "holdout-exposures.jsonl"
    log.parent.mkdir()
    rows = [
        {"at": "2026-11-02T00:00:00Z", "kind": "read"},
        {"at": "2026-11-01T00:00:00Z", "kind": "content"},
    ]
    log.write_text("".join(json.dumps(r) + "\n" for r in rows))
    _, out = _run_install(
        repo, install_holdout, _scenario("H-01", steps=_call("g"), expect="gamma"), capsys
    )
    assert (
        "holdout fence: 2 exposure(s), first 2026-11-01T00:00:00Z, latest 2026-11-02T00:00:00Z"
        in out
    )


def _exposure_log(home, *ats):
    log = home / "logs" / "holdout-exposures.jsonl"
    log.parent.mkdir()
    log.write_text("".join(json.dumps({"at": a, "kind": "read"}) + "\n" for a in ats))


def _authored(sid, date):
    extra = f"Author: holdout-writer, {date}\n" if date else ""
    return _scenario(sid, steps=_call("g"), expect="gamma", extra=extra)


def test_only_scenarios_written_by_the_day_after_an_exposure_are_spoiled(
    repo, fake_gh, install_holdout, capsys
):
    _exposure_log(install_holdout, "2026-11-01T09:00:00Z", "2026-11-05T23:00:00Z")
    text = (
        _authored("H-01", "2026-11-01")
        + _authored("H-02", "2026-11-06")
        + _authored("H-03", "2026-11-07")
        + _authored("H-04", None)
    )
    _, out = _run_install(repo, install_holdout, text, capsys)
    line = next(ln for ln in out.splitlines() if ln.startswith("holdout fence:"))
    assert line.endswith("possibly spoiled: H-01, H-02, H-04: tell the owner")


def test_scenarios_written_after_every_exposure_are_not_flagged(
    repo, fake_gh, install_holdout, capsys
):
    _exposure_log(install_holdout, "2026-11-01T09:00:00Z")
    _, out = _run_install(repo, install_holdout, _authored("H-01", "2026-11-03"), capsys)
    assert (
        "holdout fence: 1 exposure(s), first 2026-11-01T09:00:00Z, latest "
        "2026-11-01T09:00:00Z; every scenario was written after the latest exposure"
    ) in out


def _raw_log(home, *lines):
    log = home / "logs" / "holdout-exposures.jsonl"
    log.parent.mkdir()
    log.write_text("".join(ln + "\n" for ln in lines))


def _fence_line(out):
    return next(ln for ln in out.splitlines() if ln.startswith("holdout fence:"))


def _read_row(at, kind="read"):
    return json.dumps({"at": at, "kind": kind})


@pytest.mark.parametrize(
    "lines",
    [
        [_read_row("2026-11-01T09:00:00Z"), _read_row("")],
        [_read_row("2026-11-01T09:00:00Z"), '{"at": "2026-11-09T10:00:00Z", "kind": "re'],
        [_read_row("2026-11-01T09:00:00Z"), "[1]"],
        [_read_row("2026-11-01T09:00:00Z"), json.dumps({"at": 5, "kind": "read"})],
    ],
    ids=["empty-time", "torn-line", "not-an-object", "not-a-string"],
)
def test_a_last_row_of_unknown_time_spoils_every_scenario(
    repo, fake_gh, install_holdout, capsys, lines
):
    _raw_log(install_holdout, *lines)
    _, out = _run_install(repo, install_holdout, _authored("H-01", "2026-11-08"), capsys)
    assert _fence_line(out).endswith("possibly spoiled: H-01: tell the owner")


def test_a_row_of_unknown_time_is_bounded_by_the_next_dated_row(
    repo, fake_gh, install_holdout, capsys
):
    _raw_log(
        install_holdout,
        _read_row(""),
        "garbled",
        _read_row("2026-11-01T09:00:00Z", kind="allowed"),
    )
    text = _authored("H-01", "2026-11-02") + _authored("H-02", "2026-11-03")
    _, out = _run_install(repo, install_holdout, text, capsys)
    assert _fence_line(out).endswith("possibly spoiled: H-01: tell the owner")


@pytest.mark.parametrize(
    "at", ["9999-12-31T23:00:00-05:00", "0001-01-01T00:00:00+05:00", "9999-12-31T00:00:00Z"]
)
def test_a_time_at_the_edge_of_the_calendar_does_not_stop_the_run(
    repo, fake_gh, install_holdout, capsys, at
):
    _raw_log(install_holdout, _read_row(at))
    rc, out = _run_install(repo, install_holdout, _authored("H-01", "2026-11-08"), capsys)
    assert rc != 3 and _fence_line(out).endswith("possibly spoiled: H-01: tell the owner")


def test_an_older_row_after_an_unknown_one_does_not_bound_it(
    repo, fake_gh, install_holdout, capsys
):
    _raw_log(
        install_holdout,
        _read_row("2026-11-01T09:00:00Z"),
        _read_row(""),
        _read_row("2026-10-01T09:00:00Z", kind="allowed"),
    )
    _, out = _run_install(repo, install_holdout, _authored("H-01", "2026-11-08"), capsys)
    assert _fence_line(out).endswith("possibly spoiled: H-01: tell the owner")


def test_an_offset_time_is_judged_on_its_utc_day(repo, fake_gh, install_holdout, capsys):
    _raw_log(install_holdout, _read_row("2026-11-05T23:30:00-05:00"))
    text = _authored("H-01", "2026-11-07") + _authored("H-02", "2026-11-08")
    _, out = _run_install(repo, install_holdout, text, capsys)
    assert _fence_line(out).endswith("possibly spoiled: H-01: tell the owner")


@pytest.mark.parametrize(
    "author",
    ["holdout-writer, 2026-11-01, rechecked 2026-11-09", "holdout-writer, 2026-11-09, 2026-13-45"],
    ids=["earliest-date-counts", "a-bad-date-counts-as-none"],
)
def test_the_author_line_is_read_in_the_spoiling_direction(
    repo, fake_gh, install_holdout, capsys, author
):
    _exposure_log(install_holdout, "2026-11-05T09:00:00Z")
    text = _scenario("H-01", steps=_call("g"), expect="gamma", extra=f"Author: {author}\n")
    _, out = _run_install(repo, install_holdout, text, capsys)
    assert _fence_line(out).endswith("possibly spoiled: H-01: tell the owner")


def test_an_author_date_past_tomorrow_counts_as_none(repo, fake_gh, install_holdout, capsys):
    _exposure_log(install_holdout, "2026-11-05T09:00:00Z")
    _, out = _run_install(repo, install_holdout, _authored("H-01", "2099-01-01"), capsys)
    assert _fence_line(out).endswith("possibly spoiled: H-01: tell the owner")


def test_an_empty_holdout_is_not_reported_as_clear(repo, fake_gh, install_holdout, capsys):
    _exposure_log(install_holdout, "2026-11-05T09:00:00Z")
    _, out = _run_install(repo, install_holdout, "# no scenarios yet\n", capsys)
    assert _fence_line(out).endswith("; no scenarios to judge")


def test_unreadable_lines_are_counted_not_fatal(repo, fake_gh, install_holdout, capsys):
    log = install_holdout / "logs" / "holdout-exposures.jsonl"
    log.parent.mkdir()
    log.write_text(
        json.dumps({"at": "2026-11-02T00:00:00Z", "kind": "read"}) + '\n{"at": "cut off\n[1]\n'
    )
    _, out = _run_install(
        repo, install_holdout, _scenario("H-01", steps=_call("g"), expect="gamma"), capsys
    )
    assert "1 exposure(s)" in out and "2 unreadable line(s)" in out


def test_an_empty_log_says_none(repo, fake_gh, install_holdout, capsys):
    log = install_holdout / "logs" / "holdout-exposures.jsonl"
    log.parent.mkdir()
    log.write_text("")
    _, out = _run_install(
        repo, install_holdout, _scenario("H-01", steps=_call("g"), expect="gamma"), capsys
    )
    assert "holdout fence: no exposures logged" in out


def test_a_missing_log_says_so(repo, fake_gh, install_holdout, capsys):
    _, out = _run_install(
        repo, install_holdout, _scenario("H-01", steps=_call("g"), expect="gamma"), capsys
    )
    assert "holdout fence: no exposures logged (no exposure log yet)" in out


def test_a_non_utf8_ignore_file_does_not_stop_the_run(repo, fake_gh, install_holdout, capsys):
    (install_holdout / ".ignore").write_bytes(b"\xff\xfe\n")
    rc, out = _run_install(
        repo, install_holdout, _scenario("H-01", steps=_call("g"), expect="gamma"), capsys
    )
    assert rc == 0 and "H-01 PASS" in out


def test_an_unexpected_error_exits_3_never_1(repo, monkeypatch, tmp_path, capsys):
    def broken(args, cwd):
        raise AttributeError("gh returned something odd")

    monkeypatch.setattr(hr, "gh_json", broken)
    rc, out = _run_pr(repo, _scenario("H-01", steps="true", expect=""), tmp_path, capsys)
    assert rc == 3 and "AttributeError" in out


def test_genesis_home_moves_the_default_holdout(monkeypatch, tmp_path):
    monkeypatch.setenv("GENESIS_HOME", str(tmp_path / "gh"))
    assert hr.genesis_home() == tmp_path / "gh"
    monkeypatch.delenv("GENESIS_HOME")
    assert hr.genesis_home() == Path.home() / ".genesis"


def test_genesis_home_expands_a_tilde(monkeypatch):
    monkeypatch.setenv("GENESIS_HOME", "~/elsewhere")
    assert hr.genesis_home() == Path.home() / "elsewhere"


def test_a_checkout_without_the_fence_says_exposures_are_not_recorded(
    repo, fake_gh, install_holdout, capsys, monkeypatch, tmp_path
):
    monkeypatch.setattr(hr, "FENCE_HOOK", tmp_path / "absent" / "holdout_fence.py")
    _, out = _run_install(
        repo, install_holdout, _scenario("H-01", steps=_call("g"), expect="gamma"), capsys
    )
    assert "holdout fence: not installed in this checkout; exposures are not recorded" in out


def test_has_holdout_reports_presence_without_reading_it(tmp_path, capsys):
    holdout = tmp_path / "HOLDOUT.md"
    assert hr.main(["--has-holdout", "--holdout", str(holdout)]) == 0
    assert capsys.readouterr().out == "holdout: none\n"
    holdout.write_text(f"## H-01 t\n{HIDDEN_EXPECT}\n")
    assert hr.main(["--has-holdout", "--holdout", str(holdout)]) == 0
    out = capsys.readouterr().out
    assert out == "holdout: present\n"
    assert HIDDEN_EXPECT not in out and str(tmp_path) not in out


def test_holdout_path_prints_only_the_path(tmp_path, capsys):
    holdout = tmp_path / "HOLDOUT.md"
    holdout.write_text(f"## H-01 t\n{HIDDEN_EXPECT}\n")
    assert hr.main(["--holdout-path", "--holdout", str(holdout)]) == 0
    assert capsys.readouterr().out == f"{holdout.resolve()}\n"


def test_holdout_path_prints_an_absolute_path(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert hr.main(["--holdout-path", "--holdout", "HOLDOUT.md"]) == 0
    assert capsys.readouterr().out == f"{(tmp_path / 'HOLDOUT.md').resolve()}\n"


def test_the_runner_uses_the_repository_resolvers():
    import genesis.env
    import genesis.util.tmp

    assert hr.genesis_home is genesis.env.genesis_home
    assert hr.big_tmp_dir is genesis.util.tmp.big_tmp_dir


def test_the_runner_imports_without_the_venv(tmp_path):
    """Under an interpreter with no genesis installed, the runner still imports
    its own checkout's helpers, so it never dies with exit 1 (an attributable
    failure) on an import error."""
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "PYTHONNOUSERSITE": "1"}
    script = REPO_DIR / "scripts" / "holdout_runner.py"
    proc = subprocess.run(
        [
            "/usr/bin/python3",
            "-I",
            str(script),
            "--has-holdout",
            "--holdout",
            str(tmp_path / "H.md"),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.startswith("holdout: none")


def _allowed(at):
    return _read_row(at, kind="allowed")


def test_writer_accesses_with_no_dated_scenario_go_to_the_owner(
    repo, fake_gh, install_holdout, capsys
):
    _raw_log(install_holdout, _allowed("2026-11-03T00:00:00Z"), _allowed("2026-11-04T00:00:00Z"))
    _, out = _run_install(
        repo, install_holdout, _scenario("H-01", steps=_call("g"), expect="gamma"), capsys
    )
    assert "holdout fence: no exposures logged" in out
    assert (
        "2 of 2 access(es) declaring the holdout-writer agent and no dated scenario, "
        "latest 2026-11-04T00:00:00Z: confirm each was a writer run you ordered"
    ) in out


def test_writer_accesses_up_to_the_newest_scenario_are_only_counted(
    repo, fake_gh, install_holdout, capsys
):
    _raw_log(
        install_holdout,
        _allowed("2026-10-01T09:00:00Z"),
        _allowed("2026-11-05T09:00:00Z"),
        _allowed("2026-11-06T23:00:00Z"),
    )
    _, out = _run_install(repo, install_holdout, _authored("H-01", "2026-11-05"), capsys)
    line = _fence_line(out)
    assert line == (
        "holdout fence: no exposures logged; 3 holdout-writer access(es), none later than "
        "the newest scenario"
    )


def test_only_writer_accesses_after_the_newest_scenario_are_reported(
    repo, fake_gh, install_holdout, capsys
):
    _raw_log(
        install_holdout,
        _allowed("2026-11-03T12:00:00Z"),
        _allowed("2026-11-11T09:00:00Z"),
        _allowed("2026-11-12T00:00:00Z"),
        _allowed(""),
    )
    text = _authored("H-01", "2026-11-10") + _authored("H-02", "2026-11-05")
    _, out = _run_install(repo, install_holdout, text, capsys)
    assert (
        "2 of 4 access(es) declaring the holdout-writer agent since the newest scenario "
        "was written, latest 2026-11-12T00:00:00Z: confirm each was a writer run you ordered"
    ) in _fence_line(out)


def test_a_writer_access_with_no_readable_time_is_reported(repo, fake_gh, install_holdout, capsys):
    _raw_log(install_holdout, _allowed("2026-11-05T09:00:00Z"), _allowed(""))
    _, out = _run_install(repo, install_holdout, _authored("H-01", "2026-11-05"), capsys)
    assert (
        "1 of 2 access(es) declaring the holdout-writer agent since the newest scenario "
        "was written, time unreadable: confirm"
    ) in _fence_line(out)


@pytest.mark.parametrize(
    "author",
    ["holdout-writer, 2026-11-01, rechecked 2026-11-09", "holdout-writer, 2026-11-09, 2026-13-45"],
    ids=["latest-date-on-the-line", "valid-dates-beside-a-bad-one"],
)
def test_the_newest_date_is_taken_over_every_date_on_every_author_line(
    repo, fake_gh, install_holdout, capsys, author
):
    _raw_log(install_holdout, _allowed("2026-11-10T09:00:00Z"))
    text = _scenario("H-01", steps=_call("g"), expect="gamma", extra=f"Author: {author}\n")
    _, out = _run_install(repo, install_holdout, text, capsys)
    assert "1 holdout-writer access(es), none later than the newest scenario" in _fence_line(out)


def test_an_author_date_past_tomorrow_does_not_silence_writer_accesses(
    repo, fake_gh, install_holdout, capsys
):
    _raw_log(install_holdout, _allowed("2026-11-05T09:00:00Z"))
    _, out = _run_install(repo, install_holdout, _authored("H-01", "2099-01-01"), capsys)
    assert "1 of 1 access(es) declaring the holdout-writer agent and no dated scenario" in out


def test_a_scenario_dated_tomorrow_still_counts_as_the_newest(
    repo, fake_gh, install_holdout, capsys
):
    """The writer's UTC date can be a day ahead of the fence's timestamp."""
    today = dt.datetime.now(dt.UTC).date()
    _raw_log(install_holdout, _allowed(f"{today.isoformat()}T09:00:00Z"))
    text = _authored("H-01", (today + dt.timedelta(days=1)).isoformat())
    _, out = _run_install(repo, install_holdout, text, capsys)
    assert "1 holdout-writer access(es), none later than the newest scenario" in out


def test_a_malformed_scenario_still_dates_the_writer(repo, fake_gh, install_holdout, capsys):
    _raw_log(install_holdout, _allowed("2026-11-05T09:00:00Z"))
    text = "## H-01 no steps\nProtects: x\nTouches: calc.py\nAuthor: holdout-writer, 2026-11-05\n"
    _, out = _run_install(repo, install_holdout, text, capsys)
    assert "1 holdout-writer access(es), none later than the newest scenario" in out


def _at_ref(repo, text, tmp_path, capsys, *extra, ref="HEAD") -> tuple[int, str]:
    root, _, _ = repo
    holdout = tmp_path / "HOLDOUT.md"
    holdout.write_text(text)
    rc = hr.main(["--at-ref", ref, "--root", str(root), "--holdout", str(holdout), *extra])
    return rc, capsys.readouterr().out


def _worktrees(root) -> list[str]:
    return [
        ln
        for ln in _git(root, "worktree", "list", "--porcelain").splitlines()
        if ln[:9] == "worktree "
    ]


def test_at_ref_runs_on_a_worktree_it_makes_and_removes(repo, tmp_path, capsys, _scratch):
    root, _, merge = repo
    before = _worktrees(root)
    text = _scenario("H-01", steps=_call("f"), expect="beta-two") + _scenario(
        "H-02", steps=_call("f"), expect="alpha-one"
    )
    rc, out = _at_ref(repo, text, tmp_path, capsys)
    assert rc == 0 and out.splitlines()[0] == f"holdout: HEAD at {merge[:12]}"
    assert _lines(out)["H-01"] == "H-01 PASS" and _lines(out)["H-02"].startswith("H-02 FAIL")
    assert _worktrees(root) == before
    assert _git(root, "status", "--porcelain") == ""
    assert list(_scratch.iterdir()) == []


def test_at_ref_checks_out_the_commit_it_is_given(repo, tmp_path, capsys):
    _, parent, _ = repo
    text = _scenario("H-01", steps=_call("f"), expect="beta-two") + _scenario(
        "H-02", steps=_call("f"), expect="alpha-one"
    )
    rc, out = _at_ref(repo, text, tmp_path, capsys, ref=parent)
    assert rc == 0 and out.splitlines()[0] == f"holdout: {parent} at {parent[:12]}"
    assert _lines(out)["H-01"].startswith("H-01 FAIL") and _lines(out)["H-02"] == "H-02 PASS"


def test_at_ref_runs_only_the_scenarios_named(repo, tmp_path, capsys):
    text = _scenario("H-01", steps=_call("f"), expect="beta-two") + _scenario(
        "H-02", steps=_call("f"), expect="alpha-one"
    )
    rc, out = _at_ref(repo, text, tmp_path, capsys, "--scenario", "H-02")
    assert rc == 0 and set(_lines(out)) == {"H-02"}


def test_at_ref_without_a_holdout_makes_no_worktree(repo, tmp_path, capsys, monkeypatch):
    root, _, _ = repo

    def no_worktree(self):
        raise AssertionError("a worktree was made with no holdout to run")

    monkeypatch.setattr(hr._Worktree, "__enter__", no_worktree)
    rc = hr.main(["--at-ref", "HEAD", "--root", str(root), "--holdout", str(tmp_path / "none.md")])
    assert rc == 0 and capsys.readouterr().out.strip() == "no holdout on this install"


def test_an_overlay_reaches_nested_paths_and_adds_files_with_their_mode(repo, tmp_path, capsys):
    overlay = tmp_path / "overlay"
    (overlay / "src" / "pkgx").mkdir(parents=True)
    (overlay / "src" / "pkgx" / "__init__.py").write_text("VALUE = 'overlaid'\n")
    (overlay / "tools").mkdir()
    (overlay / "tools" / "run.sh").write_text("#!/bin/sh\necho ran\n")
    (overlay / "tools" / "run.sh").chmod(0o755)
    steps = '"$HOLDOUT_PYTHON" -c \'import pkgx; print(pkgx.VALUE)\'\n"$HOLDOUT_ROOT/tools/run.sh"'
    text = _scenario("H-01", steps=steps, expect="overlaid\nran")
    rc, out = _at_ref(repo, text, tmp_path, capsys, "--overlay", str(overlay))
    assert rc == 0 and "2 file(s) overlaid" in out.splitlines()[0]
    assert _lines(out)["H-01"] == "H-01 PASS"


@pytest.mark.parametrize(
    "rel", ["link.py", "ldir/planted.txt"], ids=["file-link", "directory-link"]
)
def test_an_overlay_never_writes_through_a_link_in_the_tree(repo, tmp_path, capsys, rel):
    root, _, _ = repo
    victim = tmp_path / "victim.txt"
    victim.write_text("untouched\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "link.py").symlink_to(victim)
    (root / "ldir").symlink_to(outside)
    _git(root, "add", "link.py", "ldir")
    _git(root, "commit", "-q", "-m", "links")
    before = _worktrees(root)
    overlay = tmp_path / "overlay"
    (overlay / rel).parent.mkdir(parents=True)
    (overlay / rel).write_text("planted\n")
    rc, out = _at_ref(
        repo,
        _scenario("H-01", steps=_call("g"), expect="gamma"),
        tmp_path,
        capsys,
        "--overlay",
        str(overlay),
    )
    assert rc == 3 and f"overlay path crosses a link in the tree: {rel}" in out
    assert victim.read_text() == "untouched\n" and list(outside.iterdir()) == []
    assert _worktrees(root) == before


def test_a_failed_removal_still_leaves_no_registration(repo, tmp_path, capsys, monkeypatch):
    root, _, _ = repo
    before = _worktrees(root)
    monkeypatch.setattr(hr._Worktree, "__exit__", lambda self, *exc: None)
    rc, out = _at_ref(repo, _scenario("H-01", steps=_call("g"), expect="gamma"), tmp_path, capsys)
    assert rc == 0 and _lines(out)["H-01"] == "H-01 PASS"
    assert _worktrees(root) == before


def test_a_tree_that_cannot_be_removed_is_reported(repo, tmp_path, capsys, _scratch):
    steps = (
        'mkdir "$HOLDOUT_ROOT/locked" && touch "$HOLDOUT_ROOT/locked/x" '
        '&& chmod 000 "$HOLDOUT_ROOT/locked"\necho done'
    )
    rc, out = _at_ref(repo, _scenario("H-01", steps=steps, expect="done"), tmp_path, capsys)
    left = [p for p in _scratch.iterdir() if p.name.startswith("holdout-ref-")]
    try:
        assert rc == 0 and _lines(out)["H-01"] == "H-01 PASS"
        assert len(left) == 1 and f"holdout: could not remove {left[0]}" in out
    finally:
        for holder in left:
            (holder / "tree" / "locked").chmod(0o700)


def test_a_terminated_run_leaves_no_worktree_and_no_scratch(repo, tmp_path):
    """SIGTERM (a caller's timeout) must still run the cleanup: the caller may
    be a session that cannot remove a worktree afterwards."""
    root, _, _ = repo
    home = tmp_path / "home"
    home.mkdir()
    scratch = home / "tmp"
    holdout = tmp_path / "HOLDOUT.md"
    holdout.write_text(_scenario("H-01", steps="sleep 60", expect="never"))
    before = _worktrees(root)
    env = {k: v for k, v in os.environ.items() if k != "GENESIS_BIG_TMP"}
    env["HOME"] = str(home)
    proc = subprocess.Popen(
        [
            sys.executable,
            str(REPO_DIR / "scripts" / "holdout_runner.py"),
            "--at-ref",
            "HEAD",
            "--root",
            str(root),
            "--holdout",
            str(holdout),
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if scratch.is_dir() and any(
                p.name.startswith("holdout-step-") for p in scratch.iterdir()
            ):
                break
            time.sleep(0.1)
        else:
            pytest.fail("the step never started")
        assert len(_worktrees(root)) == len(before) + 1
        proc.send_signal(signal.SIGTERM)
        rc = proc.wait(timeout=60)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert rc == 128 + signal.SIGTERM
    assert _worktrees(root) == before
    assert list(scratch.iterdir()) == []


def test_an_overlay_changes_the_tree_under_test_only(repo, tmp_path, capsys):
    root, _, _ = repo
    overlay = tmp_path / "overlay"
    overlay.mkdir()
    (overlay / "calc.py").write_text(
        "def f():\n    return 'changed'\n\ndef g():\n    return 'gamma'\n"
    )
    text = _scenario("H-01", steps=_call("f"), expect="beta-two")
    rc, out = _at_ref(repo, text, tmp_path, capsys, "--overlay", str(overlay), "--scenario", "H-01")
    assert rc == 0 and "1 file(s) overlaid" in out.splitlines()[0]
    assert _lines(out)["H-01"].startswith("H-01 FAIL")
    assert "beta-two" in (root / "calc.py").read_text()
    assert _worktrees(root) == [ln for ln in _worktrees(root) if "holdout-ref-" not in ln]


def test_the_worktree_is_removed_when_the_overlay_is_refused(repo, tmp_path, capsys):
    root, _, _ = repo
    before = _worktrees(root)
    overlay = tmp_path / "overlay"
    overlay.mkdir()
    (overlay / "calc.py").symlink_to(root / "other.py")
    rc, out = _at_ref(
        repo,
        _scenario("H-01", steps=_call("g"), expect="gamma"),
        tmp_path,
        capsys,
        "--overlay",
        str(overlay),
    )
    assert rc == 3 and "overlay holds a link: calc.py" in out
    assert _worktrees(root) == before


@pytest.mark.parametrize(
    ("make", "message"),
    [
        (lambda o: (o / ".git").mkdir() or (o / ".git" / "config").write_text("x"), "under .git"),
        (lambda o: None, "overlay holds no files"),
    ],
    ids=["git-directory", "empty"],
)
def test_an_overlay_that_cannot_be_a_code_change_is_refused(repo, tmp_path, capsys, make, message):
    overlay = tmp_path / "overlay"
    overlay.mkdir()
    make(overlay)
    rc, out = _at_ref(
        repo,
        _scenario("H-01", steps=_call("g"), expect="gamma"),
        tmp_path,
        capsys,
        "--overlay",
        str(overlay),
    )
    assert rc == 3 and message in out


def test_at_ref_with_an_unknown_commit_cannot_run(repo, tmp_path, capsys):
    root, _, _ = repo
    holdout = tmp_path / "HOLDOUT.md"
    holdout.write_text(_scenario("H-01", steps=_call("g"), expect="gamma"))
    rc = hr.main(["--at-ref", "no-such-ref", "--root", str(root), "--holdout", str(holdout)])
    assert rc == 3 and "cannot run" in capsys.readouterr().out


def test_overlay_without_at_ref_is_a_usage_error(repo, tmp_path):
    root, _, _ = repo
    with pytest.raises(SystemExit) as exc:
        hr.main(["--at-path", str(root), "--overlay", str(tmp_path)])
    assert exc.value.code == 2


REASON = "the owner ruled it a harmless path listing"


def _dismissal(target, at="2026-11-09T00:00:00Z", reason=REASON):
    return json.dumps({"at": at, "kind": "dismissed", "dismisses": target, "reason": reason})


def _log_lines(home):
    return (home / "logs" / "holdout-exposures.jsonl").read_text().splitlines()


def test_a_dismissed_exposure_leaves_the_count_and_the_spoiled_list(
    repo, fake_gh, install_holdout, capsys
):
    _raw_log(
        install_holdout,
        _read_row("2026-11-01T09:00:00Z"),
        _read_row("2026-11-05T09:00:00Z"),
        _dismissal("2026-11-05T09:00:00Z"),
    )
    text = _authored("H-01", "2026-11-01") + _authored("H-02", "2026-11-04")
    _, out = _run_install(repo, install_holdout, text, capsys)
    assert _fence_line(out) == (
        "holdout fence: 1 exposure(s), first 2026-11-01T09:00:00Z, latest 2026-11-01T09:00:00Z; "
        "1 dismissed (latest dismissal 2026-11-09T00:00:00Z; reasons in the log) (see "
        f"{install_holdout / 'logs' / 'holdout-exposures.jsonl'}); possibly spoiled: H-01: "
        "tell the owner"
    )


def test_every_exposure_dismissed_says_none_outstanding(repo, fake_gh, install_holdout, capsys):
    _raw_log(install_holdout, _read_row("2026-11-05T09:00:00Z"), _dismissal("2026-11-05T09:00:00Z"))
    _, out = _run_install(repo, install_holdout, _authored("H-01", "2026-11-01"), capsys)
    assert _fence_line(out) == (
        "holdout fence: no exposures outstanding; 1 dismissed "
        "(latest dismissal 2026-11-09T00:00:00Z; reasons in the log)"
    )


def test_a_dismissal_never_reaches_a_row_written_after_it(repo, fake_gh, install_holdout, capsys):
    _raw_log(install_holdout, _dismissal("2026-11-05T09:00:00Z"), _read_row("2026-11-05T09:00:00Z"))
    _, out = _run_install(repo, install_holdout, _authored("H-01", "2026-11-01"), capsys)
    assert _fence_line(out).startswith("holdout fence: 1 exposure(s)")
    assert "dismissed" not in _fence_line(out)


def test_a_dismissal_never_reaches_a_writer_row(repo, fake_gh, install_holdout, capsys):
    _raw_log(install_holdout, _allowed("2026-11-05T09:00:00Z"), _dismissal("2026-11-05T09:00:00Z"))
    _, out = _run_install(repo, install_holdout, _authored("H-01", "2026-11-01"), capsys)
    assert "dismissed" not in _fence_line(out)
    assert "confirm each was a writer run you ordered" in _fence_line(out)


def test_a_dismissed_row_of_unknown_time_cannot_exist_so_it_still_spoils(
    repo, fake_gh, install_holdout, capsys
):
    _raw_log(install_holdout, json.dumps({"kind": "read"}), _dismissal(""))
    _, out = _run_install(repo, install_holdout, _authored("H-01", "2026-11-01"), capsys)
    assert _fence_line(out).endswith("possibly spoiled: H-01: tell the owner")


def test_a_dismissal_still_bounds_an_earlier_row_of_unknown_time(
    repo, fake_gh, install_holdout, capsys
):
    """The log is append-only, so the dismissal row's own time bounds an
    undated row before it, just as any dated row does."""
    _raw_log(
        install_holdout,
        _read_row("2026-11-01T09:00:00Z"),
        "not json",
        _dismissal("2026-11-01T09:00:00Z", at="2026-11-02T00:00:00Z"),
    )
    text = _authored("H-01", "2026-11-03") + _authored("H-02", "2026-11-05")
    _, out = _run_install(repo, install_holdout, text, capsys)
    assert _fence_line(out).endswith("possibly spoiled: H-01: tell the owner")


def test_dismiss_appends_one_row_for_every_match_and_says_so(install_holdout, capsys):
    _raw_log(
        install_holdout,
        _read_row("2026-11-05T09:00:00Z"),
        _read_row("2026-11-05T09:00:00Z", kind="content"),
        _read_row("2026-11-06T09:00:00Z"),
    )
    rc = hr.main(
        ["--dismiss", "2026-11-05T09:00:00Z", "--reason", "  the owner  ruled it\tharmless  "]
    )
    assert rc == 0
    assert (
        capsys.readouterr().out
        == "holdout: dismissed 2 exposure(s) recorded at 2026-11-05T09:00:00Z\n"
    )
    lines = _log_lines(install_holdout)
    assert len(lines) == 4 and lines[:3] == [
        _read_row("2026-11-05T09:00:00Z"),
        _read_row("2026-11-05T09:00:00Z", kind="content"),
        _read_row("2026-11-06T09:00:00Z"),
    ]
    row = json.loads(lines[3])
    assert row["kind"] == "dismissed" and row["dismisses"] == "2026-11-05T09:00:00Z"
    assert row["rows"] == 2 and row["reason"] == "the owner ruled it harmless"
    assert hr._utc_day(row["at"]) is not None


@pytest.mark.parametrize(
    ("lines", "target", "message"),
    [
        ([_read_row("2026-11-05T09:00:00Z")], "2026-11-05T09:00:01Z", "no undismissed exposure"),
        ([_allowed("2026-11-05T09:00:00Z")], "2026-11-05T09:00:00Z", "no undismissed exposure"),
        (
            [_read_row("2026-11-05T09:00:00Z"), _dismissal("2026-11-05T09:00:00Z")],
            "2026-11-05T09:00:00Z",
            "no undismissed exposure",
        ),
        (None, "2026-11-05T09:00:00Z", "no exposure log"),
    ],
    ids=["no-such-time", "writer-row", "already-dismissed", "no-log"],
)
def test_dismiss_refuses_what_it_cannot_dismiss(install_holdout, capsys, lines, target, message):
    if lines is not None:
        _raw_log(install_holdout, *lines)
    before = _log_lines(install_holdout) if lines is not None else None
    rc = hr.main(["--dismiss", target, "--reason", REASON])
    assert rc == 3 and message in capsys.readouterr().out
    if before is not None:
        assert _log_lines(install_holdout) == before


@pytest.mark.parametrize(
    "argv",
    [
        ["--dismiss", "2026-11-05T09:00:00Z"],
        ["--reason", REASON, "--pr", "7"],
        ["--dismiss", "yesterday", "--reason", REASON],
        ["--dismiss", "2026-11-05T09:00:00Z", "--reason", "too short"],
        ["--dismiss", "2026-11-05T09:00:00Z", "--reason", "x" * 301],
        ["--dismiss", "2026-11-05T09:00:00Z", "--reason", "\u00e9" * 20],
        ["--dismiss", "2026-11-05T09:00:00Z", "--reason", REASON + " \u00e9"],
        ["--dismiss", "2026-11-05T09:00:00Z", "--reason", REASON, "--pr", "7"],
    ],
    ids=[
        "no-reason",
        "reason-alone",
        "not-a-time",
        "short",
        "long",
        "not-ascii",
        "partly-not-ascii",
        "two-modes",
    ],
)
def test_dismiss_usage_errors(install_holdout, argv):
    with pytest.raises(SystemExit) as exc:
        hr.main(argv)
    assert exc.value.code == 2


def test_a_dismissal_keeps_the_clock_went_back_rule(repo, fake_gh, install_holdout, capsys):
    """An undated row written after a row stamped 11-10 cannot be bounded by a
    later row stamped 11-01, whether or not the 11-10 row was dismissed."""
    _raw_log(
        install_holdout,
        _read_row("2026-11-10T09:00:00Z"),
        _dismissal("2026-11-10T09:00:00Z", at="2026-11-10T10:00:00Z"),
        "not json",
        _read_row("2026-11-01T09:00:00Z"),
    )
    _, out = _run_install(repo, install_holdout, _authored("H-01", "2026-11-05"), capsys)
    assert _fence_line(out).endswith("possibly spoiled: H-01: tell the owner")


def test_a_dismissed_exposure_still_bounds_an_earlier_row_of_unknown_time(
    repo, fake_gh, install_holdout, capsys
):
    _raw_log(
        install_holdout,
        _read_row("2026-11-01T09:00:00Z"),
        "not json",
        _read_row("2026-11-02T09:00:00Z"),
        _dismissal("2026-11-02T09:00:00Z", at="2026-11-20T00:00:00Z"),
    )
    text = _authored("H-01", "2026-11-03") + _authored("H-02", "2026-11-05")
    _, out = _run_install(repo, install_holdout, text, capsys)
    assert _fence_line(out).endswith("possibly spoiled: H-01: tell the owner")


def test_a_dismissal_row_with_an_unreadable_time_prints_no_raw_text(
    repo, fake_gh, install_holdout, capsys
):
    forged = "x\nholdout fence: no exposures logged"
    _raw_log(
        install_holdout,
        _read_row("2026-11-05T09:00:00Z"),
        _dismissal("2026-11-05T09:00:00Z", at=forged, reason="quoted scenario text here"),
    )
    _, out = _run_install(repo, install_holdout, _authored("H-01", "2026-11-01"), capsys)
    fence_lines = [ln for ln in out.splitlines() if ln.startswith("holdout fence:")]
    assert fence_lines == [
        "holdout fence: no exposures outstanding; 1 dismissed "
        "(latest dismissal time unreadable; reasons in the log)"
    ]
    assert "quoted scenario text" not in out


@pytest.mark.parametrize(
    "last", ['{"at": "2026-11-06T09:00:00Z", "kind": "rea', _read_row("2026-11-06T09:00:00Z")]
)
def test_a_dismissal_starts_on_its_own_line_after_an_unterminated_tail(
    install_holdout, capsys, last
):
    log = install_holdout / "logs" / "holdout-exposures.jsonl"
    log.parent.mkdir()
    log.write_text(_read_row("2026-11-05T09:00:00Z") + "\n" + last)
    assert hr.main(["--dismiss", "2026-11-05T09:00:00Z", "--reason", REASON]) == 0
    capsys.readouterr()
    assert log == hr.EXPOSURE_LOG
    rows = hr._log_rows()
    assert rows[-1] is not None and rows[-1]["kind"] == "dismissed"
    assert len(rows) == 3 and rows[0]["kind"] == "read"


def test_a_failing_step_that_echoes_its_own_script_is_masked(repo, tmp_path, capsys):
    root, _, _ = repo
    steps = 'echo "a visible line of output"\ncat "$TMPDIR/../steps.sh"\nexit 1'
    rc, out = _at_path(root, _scenario("H-01", steps=steps, expect="never"), tmp_path, capsys)
    line = _lines(out)["H-01"]
    assert line.startswith("H-01 FAIL — observed exit=1")
    assert "a visible line of output" in line and hr.MASKED_STEP_LINE in line
    assert "steps.sh" not in line and STEP_MARKER not in line and "echo " not in line


@pytest.mark.parametrize(
    ("stdout", "shown"),
    [
        ("import   calc;\tprint(calc.f())", hr.MASKED_STEP_LINE),
        ("prefix: import calc; print(calc.f()) :suffix", hr.MASKED_STEP_LINE),
        ("calc.f", "calc.f"),
        ("it falls back", "it falls back"),
    ],
    ids=["whitespace", "holds-a-step-line", "a-fragment-is-shown", "short-step-lines-ignored"],
)
def test_the_step_mask_masks_output_holding_a_whole_step_line(stdout, shown):
    arm = hr.Arm(False, 1, stdout + "\n", False)
    steps = "import calc; print(calc.f())\nls\necho  done  here"
    assert hr.describe_failed_arm(arm, steps) == f"exit=1, stdout={json.dumps(shown)}"


def test_a_pr_verdict_masks_a_step_script_echo_too(repo, fake_gh, tmp_path, capsys):
    """The merge arm's code echoes the step script only after the change."""
    steps = (
        "\"$HOLDOUT_PYTHON\" -c 'import calc; print(calc.f())' | grep -q beta-two "
        '&& cat "$TMPDIR/../steps.sh"; echo done-marker'
    )
    _, out = _run_pr(repo, _scenario("H-01", steps=steps, expect="done-marker"), tmp_path, capsys)
    line = _lines(out)["H-01"]
    assert line.startswith("H-01 REGRESSED") and hr.MASKED_STEP_LINE in line
    assert "steps.sh" not in line and STEP_MARKER not in line


def test_at_ref_masks_a_step_script_echo_too(repo, tmp_path, capsys):
    steps = 'cat "$TMPDIR/../steps.sh"\nexit 1'
    rc, out = _at_ref(repo, _scenario("H-01", steps=steps, expect="never"), tmp_path, capsys)
    line = _lines(out)["H-01"]
    assert line.startswith("H-01 FAIL") and hr.MASKED_STEP_LINE in line
    assert "steps.sh" not in line and STEP_MARKER not in line


def test_an_escaped_copy_of_a_step_line_is_masked():
    """A JSON-escaped copy (``\\"x\\"``) of a step line must not reach ``observed``."""
    steps = 'import calc; print(calc.f("x"))'
    arm = hr.Arm(False, 1, 'import calc; print(calc.f(\\"x\\"))\n', False)
    described = hr.describe_failed_arm(arm, steps)
    assert described == f"exit=1, stdout={json.dumps(hr.MASKED_STEP_LINE)}"
    assert "import calc" not in described


def test_a_json_encoded_copy_of_a_step_line_is_masked():
    """``json.dumps`` of a record holding a step line holds its exact escaped form."""
    steps = '"$HOLDOUT_PYTHON" -c "import calc"'
    arm = hr.Arm(False, 1, json.dumps({"f": steps}) + "\n", False)
    described = hr.describe_failed_arm(arm, steps)
    assert described == f"exit=1, stdout={json.dumps(hr.MASKED_STEP_LINE)}"
    assert "import calc" not in described


def test_json_output_without_a_step_line_is_not_masked():
    """Exact escaped matching, not quote-stripping: ordinary JSON stays visible.

    The dequoted record below is what the reverted strip-quotes-and-backslashes
    normalisation would have masked; it holds no whole step line verbatim or
    in exact escaped form, so it is shown as ordinary JSON output is.
    """
    steps = '"$HOLDOUT_PYTHON" -c "import calc; print(calc.f())"'
    for stdout in (
        json.dumps({"result": "beta-two"}),
        json.dumps({"cmd": "$HOLDOUT_PYTHON -c import calc; print(calc.f())"}),
    ):
        arm = hr.Arm(False, 1, stdout + "\n", False)
        assert hr.describe_failed_arm(arm, steps) == f"exit=1, stdout={json.dumps(stdout)}"


def test_a_step_line_wrapped_across_output_lines_is_masked():
    """Neither wrapped line holds the whole step line; both are masked."""
    steps = "import calc; print(calc.f())"
    arm = hr.Arm(False, 1, "import calc;\nprint(calc.f())\n", False)
    shown = f"{hr.MASKED_STEP_LINE}\n{hr.MASKED_STEP_LINE}"
    assert hr.describe_failed_arm(arm, steps) == f"exit=1, stdout={json.dumps(shown)}"


def test_an_escaped_step_line_wrapped_across_output_lines_is_masked():
    steps = 'import calc; print(calc.f("x"))'
    arm = hr.Arm(False, 1, 'import calc;\nprint(calc.f("x"))\n', False)
    described = hr.describe_failed_arm(arm, steps)
    assert "import calc" not in described and "calc.f" not in described
    assert described.count(hr.MASKED_STEP_LINE) == 2


def test_an_escaped_copy_wrapped_at_both_space_and_midword_boundary():
    """A copy wrapped at both a space and a mid-word boundary must be masked."""
    steps = 'import calc; print(calc.f("x"))'
    arm = hr.Arm(False, 1, 'import calc;\nprint(ca\nlc.f(\\"x\\"))\n', False)
    described = hr.describe_failed_arm(arm, steps)
    assert "import calc" not in described and "print(ca" not in described and "lc.f" not in described
    assert described.count(hr.MASKED_STEP_LINE) == 3


def test_short_step_line_exit_1_does_not_blank_ordinary_output():
    """STEP_LINE_MIN = 7 prevents short lines like `exit 1` from blanking ordinary output."""
    steps = "exit 1\nimport calc; print(calc.f())"
    arm = hr.Arm(False, 1, "command failed with exit 1 on retry\n", False)
    described = hr.describe_failed_arm(arm, steps)
    assert "command failed with exit 1 on retry" in described
    assert hr.MASKED_STEP_LINE not in described


def _locked_worktrees(root) -> int:
    return sum(
        1 for ln in _git(root, "worktree", "list", "--porcelain").splitlines() if ln[:6] == "locked"
    )


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP], ids=["SIGTERM", "SIGHUP"])
def test_a_signal_during_worktree_creation_leaves_nothing_behind(repo, tmp_path, sig):
    """A signal that lands while `git worktree add` is still running must not
    leave a locked registration or a partial tree. A git wrapper on PATH holds
    the add for two seconds so the signal lands inside it every time."""
    root, _, _ = repo
    home = tmp_path / "home"
    home.mkdir()
    scratch = home / "tmp"
    real_git = shutil.which("git")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    marker = tmp_path / "add-started"
    wrapper = bindir / "git"
    # For `worktree add`, run the real add, then hold the state git itself is in
    # while it checks out: registered and locked "initializing". Unlock at the
    # end, as git does when the checkout finishes.
    wrapper.write_text(
        "#!/bin/sh\n"
        'case " $* " in *" worktree add "*)\n'
        "  for a; do path=$prev; prev=$a; done\n"
        '  "' + str(real_git) + '" "$@" || exit $?\n'
        '  "'
        + str(real_git)
        + '" -C "'
        + str(root)
        + '" worktree lock --reason initializing "$path"\n'
        # A child that outlives git, as git's own checkout process does: it
        # writes into the tree a moment later unless its group is killed.
        '  (sleep 1; mkdir -p "$path" && echo late > "$path/late-file") &\n'
        '  : > "' + str(marker) + '"; sleep 2\n'
        '  exec "' + str(real_git) + '" -C "' + str(root) + '" worktree unlock "$path";;\n'
        "esac\n"
        'exec "' + str(real_git) + '" "$@"\n'
    )
    wrapper.chmod(0o755)
    holdout = tmp_path / "HOLDOUT.md"
    holdout.write_text(_scenario("H-01", steps="sleep 60", expect="never"))
    before = _worktrees(root)
    env = {k: v for k, v in os.environ.items() if k != "GENESIS_BIG_TMP"}
    env["HOME"] = str(home)
    env["PATH"] = f"{bindir}{os.pathsep}{env.get('PATH', '')}"
    proc = subprocess.Popen(
        [
            sys.executable,
            str(REPO_DIR / "scripts" / "holdout_runner.py"),
            "--at-ref",
            "HEAD",
            "--root",
            str(root),
            "--holdout",
            str(holdout),
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 60
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert marker.exists(), "git worktree add never started"
        assert _locked_worktrees(root) == 1  # the signal lands inside the locked window
        proc.send_signal(sig)
        rc = proc.wait(timeout=60)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert rc == 128 + sig
    time.sleep(2)  # past the moment the outliving child would write
    assert _worktrees(root) == before
    assert _locked_worktrees(root) == 0
    assert list(scratch.iterdir()) == []


@pytest.mark.parametrize("delivery", ["process", "other thread"])
def test_a_signal_while_git_is_being_started_is_acted_on_after(
    repo, tmp_path, monkeypatch, _scratch, delivery
):
    """A SIGTERM that lands inside Popen, before the runner holds a handle to
    git, must not leave git running: the runner holds it until the handle
    exists, then stops git's group and discards the half-made worktree.

    "other thread" sends it to a second thread, as the kernel may do with a
    process-wide signal when the process has threads (pytest's timeout watcher
    is one): a signal mask on the main thread does not hold it there."""
    root, _, _ = repo
    real_git = shutil.which("git")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    wrapper = bindir / "git"
    wrapper.write_text(
        "#!/bin/sh\n"
        'case " $* " in *" worktree add "*)\n'
        "  for a; do path=$prev; prev=$a; done\n"
        '  "' + str(real_git) + '" "$@" || exit $?\n'
        '  "'
        + str(real_git)
        + '" -C "'
        + str(root)
        + '" worktree lock --reason initializing "$path"\n'
        '  (sleep 1; mkdir -p "$path" && echo late > "$path/late-file") &\n'
        "  sleep 2\n"
        '  exec "' + str(real_git) + '" -C "' + str(root) + '" worktree unlock "$path";;\n'
        "esac\n"
        'exec "' + str(real_git) + '" "$@"\n'
    )
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")
    real_popen = subprocess.Popen

    idle = threading.Event()
    other = threading.Thread(target=idle.wait, daemon=True)
    other.start()

    def popen_then_signal(cmd, *a, **kw):
        proc = real_popen(cmd, *a, **kw)
        if "worktree" in cmd and "add" in cmd:  # inside Popen, as far as the caller can tell
            if delivery == "process":
                os.kill(os.getpid(), signal.SIGTERM)
            else:
                signal.pthread_kill(other.ident, signal.SIGTERM)
                time.sleep(0.2)  # the handler runs on this thread before Popen returns
        return proc

    monkeypatch.setattr(hr.subprocess, "Popen", popen_then_signal)
    # On failure, say what the cleanup's remove reported and what git still
    # holds, so one failing run is enough to diagnose it (#4703).
    removes = []
    real_run = hr.subprocess.run

    def run(argv, *a, **kw):
        r = real_run(argv, *a, **kw)
        if "worktree" in argv and "remove" in argv:
            err = r.stderr.decode(errors="replace") if isinstance(r.stderr, bytes) else r.stderr
            removes.append(f"rc={r.returncode} stderr={(err or '').strip()!r}")
        return r

    monkeypatch.setattr(hr.subprocess, "run", run)
    holdout = tmp_path / "HOLDOUT.md"
    holdout.write_text(_scenario("H-01", steps="sleep 60", expect="never"))
    before = _worktrees(root)
    try:
        with pytest.raises(SystemExit) as exc:
            hr.main(["--at-ref", "HEAD", "--root", str(root), "--holdout", str(holdout)])
    finally:
        idle.set()
    assert exc.value.code == 128 + signal.SIGTERM
    time.sleep(3.5)  # past the wrapper's late write and its unlock

    def diag():
        admin = root / ".git" / "worktrees"
        try:
            held = (
                {d.name: sorted(x.name for x in d.iterdir()) for d in admin.iterdir()}
                if admin.exists()
                else {}
            )
        except OSError as e:
            held = f"<{e!r}>"
        return f"\nremove: {removes}\nadmin entries: {held}"

    assert _worktrees(root) == before, diag()
    assert _locked_worktrees(root) == 0, diag()
    assert list(_scratch.iterdir()) == [], diag()


def test_stopping_git_lets_it_clean_up_before_any_kill(tmp_path):
    """git removes its own half-made worktree on SIGTERM. The group is asked to stop
    and waited for, so a member that cleans up on SIGTERM finishes doing so (#4703):
    SIGKILL alone can leave a registration that git's own removal cannot clean."""
    marker, ready = tmp_path / "cleaned", tmp_path / "ready"
    script = (
        f"trap 'sleep 0.3; touch {marker}; exit 143' TERM; touch {ready}; sh -c 'sleep 30' & wait"
    )
    proc = subprocess.Popen(["sh", "-c", script], start_new_session=True)
    _wait_for(ready)  # the trap is installed
    start = time.monotonic()
    hr._stop_git_group(proc)
    assert marker.exists(), "the group was killed before it finished its cleanup"
    assert time.monotonic() - start < hr.GIT_STOP_GRACE_S
    assert not hr._group_alive(proc.pid)


def test_the_discard_clears_a_locked_entry_whose_tree_has_no_git_file(repo, tmp_path):
    """The state a SIGKILL'd add can leave (#4703): the admin entry is written and
    locked, the tree's .git file is not. `git worktree remove` refuses it and
    prune never drops a locked entry, so the discard unlocks first."""
    root, _, _ = repo
    before = _worktrees(root)
    holder = tmp_path / "holder"
    holder.mkdir()
    tree = holder / "tree"
    _git(root, "worktree", "add", "--detach", "--quiet", str(tree), "HEAD")
    _git(root, "worktree", "lock", "--reason", "initializing", str(tree))
    (tree / ".git").unlink()
    refused = subprocess.run(
        ["git", "-C", str(root), "worktree", "remove", "--force", "--force", str(tree)],
        capture_output=True,
    )
    assert refused.returncode != 0  # the state this test is about
    hr._Worktree(root, _git(root, "rev-parse", "HEAD"), holder, "tree")._discard()
    shutil.rmtree(holder)  # what the runner's holder cleanup does next
    _git(root, "worktree", "prune")
    assert _locked_worktrees(root) == 0
    assert _worktrees(root) == before


def _signal_when(path, sig, limit=30.0):
    """Send ``sig`` to this process once ``path`` exists, so a signal meant for
    the cleanup never lands before the setup it depends on. ``.set()`` cancels."""
    cancel = threading.Event()

    def wait():
        end = time.monotonic() + limit
        while not path.exists():
            if cancel.is_set() or time.monotonic() > end:
                return
            time.sleep(0.01)
        if not cancel.is_set():
            os.kill(os.getpid(), sig)

    threading.Thread(target=wait, daemon=True).start()
    return cancel


@pytest.mark.parametrize("second", [signal.SIGHUP, signal.SIGINT], ids=["SIGHUP", "SIGINT"])
def test_a_second_signal_during_the_cleanup_still_discards_the_worktree(
    repo, tmp_path, monkeypatch, _scratch, second
):
    """A SIGHUP or a Ctrl-C that lands while git's group is being stopped is held
    until the discard has run, then ignored in favour of the first signal's exit
    code."""
    root, _, _ = repo
    real_git = shutil.which("git")
    ready = tmp_path / "ready"  # the wrapper's add has registered and locked
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "git").write_text(
        "#!/bin/sh\n"
        'case " $* " in *" worktree add "*)\n'
        "  for a; do path=$prev; prev=$a; done\n"
        '  "' + str(real_git) + '" "$@" || exit $?\n'
        "  trap '' TERM\n"  # before ready: it holds the lock and outlives SIGTERM
        '  "'
        + str(real_git)
        + '" -C "'
        + str(root)
        + '" worktree lock --reason initializing "$path"\n'
        + '  touch "'
        + str(ready)
        + '"\n'
        "  sleep 3;;\n"  # the discard must force the locked tree
        "esac\n"
        'exec "' + str(real_git) + '" "$@"\n'
    )
    (bindir / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setattr(hr, "GIT_STOP_GRACE_S", 1.0)
    real_stop = hr._stop_git_group

    def stop_with_a_second_signal(proc):
        os.kill(os.getpid(), second)
        real_stop(proc)

    monkeypatch.setattr(hr, "_stop_git_group", stop_with_a_second_signal)
    holdout = tmp_path / "HOLDOUT.md"
    holdout.write_text(_scenario("H-01", steps="sleep 60", expect="never"))
    before = _worktrees(root)
    sender = _signal_when(ready, signal.SIGTERM)
    try:
        with pytest.raises(SystemExit) as exc:
            hr.main(["--at-ref", "HEAD", "--root", str(root), "--holdout", str(holdout)])
    finally:
        sender.set()
    assert exc.value.code == 128 + signal.SIGTERM
    assert _worktrees(root) == before
    assert _locked_worktrees(root) == 0
    assert list(_scratch.iterdir()) == []


def test_an_error_while_stopping_git_still_discards_the_worktree(
    repo, tmp_path, monkeypatch, _scratch, capsys
):
    """If stopping git's group raises (a bug, or a Ctrl-C during the grace), the
    half-made worktree is still discarded before the error propagates."""
    root, _, _ = repo
    real_git = shutil.which("git")
    ready = tmp_path / "ready"  # the wrapper's add has registered and locked
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "git").write_text(
        "#!/bin/sh\n"
        'case " $* " in *" worktree add "*)\n'
        "  for a; do path=$prev; prev=$a; done\n"
        '  "' + str(real_git) + '" "$@" || exit $?\n'
        '  "'
        + str(real_git)
        + '" -C "'
        + str(root)
        + '" worktree lock --reason initializing "$path"\n'
        + '  touch "'
        + str(ready)
        + '"\n'
        "  sleep 3;;\n"
        "esac\n"
        'exec "' + str(real_git) + '" "$@"\n'
    )
    (bindir / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")

    def stop_then_fail(proc):
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        raise RuntimeError("the stop failed")

    monkeypatch.setattr(hr, "_stop_git_group", stop_then_fail)
    holdout = tmp_path / "HOLDOUT.md"
    holdout.write_text(_scenario("H-01", steps="sleep 60", expect="never"))
    before = _worktrees(root)
    sender = _signal_when(ready, signal.SIGTERM)
    try:
        rc = hr.main(["--at-ref", "HEAD", "--root", str(root), "--holdout", str(holdout)])
    finally:
        sender.set()
    assert rc == 3
    assert "the stop failed" in capsys.readouterr().out
    assert _worktrees(root) == before
    assert _locked_worktrees(root) == 0
    assert list(_scratch.iterdir()) == []


def _wait_for(path, limit=30.0):
    """Poll for a readiness file, so a slow runner never races the setup."""
    end = time.monotonic() + limit
    while not path.exists():
        assert time.monotonic() < end, f"{path.name} never appeared"
        time.sleep(0.01)


def test_stopping_waits_for_the_whole_group_not_only_its_leader(tmp_path):
    """The leader may be a wrapper that exits at once: the member that is git still
    gets to finish its SIGTERM cleanup before the stop returns."""
    marker, ready = tmp_path / "cleaned", tmp_path / "ready"
    member = f"trap 'sleep 0.3; touch {marker}; exit 143' TERM; touch {ready}; sleep 30 & wait"
    proc = subprocess.Popen(["sh", "-c", f'sh -c "{member}" & wait'], start_new_session=True)
    _wait_for(ready)
    hr._stop_git_group(proc)
    assert marker.exists(), "the stop returned while a group member was still cleaning up"
    assert not hr._group_alive(proc.pid)


def test_a_process_name_that_is_not_utf8_does_not_break_the_group_check(tmp_path):
    """The group check reads every process's /proc stat, and a command name is
    bytes: one that is not valid UTF-8 must not raise and skip the cleanup."""
    ready = tmp_path / "ready"
    code = (
        "import pathlib, time; open('/proc/self/comm', 'wb').write(b'g\\xff\\xfeit'); "
        f"pathlib.Path({str(ready)!r}).touch(); time.sleep(30)"
    )
    proc = subprocess.Popen([sys.executable, "-c", code], start_new_session=True)
    try:
        _wait_for(ready)
        assert hr._group_alive(proc.pid)
    finally:
        proc.kill()
        proc.wait()


def test_an_interrupt_while_stopping_kills_the_group_before_it_returns(tmp_path, monkeypatch):
    """Cut short during its grace wait, the stop kills what is left of the group
    before the interrupt propagates, so no member outlives it to write into a
    tree the caller then discards."""
    late, ready = tmp_path / "late", tmp_path / "ready"
    # The leader exits at once; the member that outlives it ignores SIGTERM.
    member = f"trap '' TERM; touch {ready}; sleep 1.5; touch {late}"
    proc = subprocess.Popen(["sh", "-c", f'sh -c "{member}" &'], start_new_session=True)
    _wait_for(ready)

    def interrupted(_pgid):
        raise KeyboardInterrupt

    monkeypatch.setattr(hr, "_group_alive", interrupted)
    with pytest.raises(KeyboardInterrupt):
        hr._stop_git_group(proc)
    time.sleep(2)  # past the moment the member would have written
    assert not late.exists(), "a group member outlived the interrupted stop"


def test_an_interrupted_stop_returns_only_once_the_whole_group_is_gone(tmp_path, monkeypatch):
    """The leader exits at once while a member that ignores SIGTERM keeps running.
    Interrupted during the grace wait, the stop sends SIGKILL and must not
    re-raise until that member is gone too, not only the leader."""
    ready = tmp_path / "ready"
    member = f"trap '' TERM; touch {ready}; sleep 30"
    proc = subprocess.Popen(["sh", "-c", f'sh -c "{member}" &'], start_new_session=True)
    _wait_for(ready)
    real_alive = hr._group_alive
    calls = []

    def interrupted_once(pgid):
        calls.append(pgid)
        if len(calls) == 1:
            raise KeyboardInterrupt
        return real_alive(pgid)

    monkeypatch.setattr(hr, "_group_alive", interrupted_once)
    try:
        with pytest.raises(KeyboardInterrupt):
            hr._stop_git_group(proc)
        assert not real_alive(proc.pid), "the stop re-raised while a group member was still running"
    finally:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)


def test_a_git_that_ignores_sigterm_is_killed_after_the_grace(tmp_path, monkeypatch):
    monkeypatch.setattr(hr, "GIT_STOP_GRACE_S", 0.5)
    ready = tmp_path / "ready"
    proc = subprocess.Popen(
        ["sh", "-c", f"trap '' TERM; touch {ready}; sleep 30"], start_new_session=True
    )
    _wait_for(ready)
    start = time.monotonic()
    hr._stop_git_group(proc)
    assert 0.4 < time.monotonic() - start < 10
    # SIGKILL'd members die asynchronously; the group empties within a bound.
    end = time.monotonic() + 10
    while hr._group_alive(proc.pid):
        assert time.monotonic() < end, "a SIGKILL'd member is still running"
        time.sleep(0.02)


def test_mask_steps_masks_mixed_boundary_wrapped_copy():
    steps = "import calc; print(calc.f())"
    wrapped = "prefix\nimport calc;\nprint(calc.\nf())\nsuffix"
    masked = hr._mask_steps(wrapped, steps)
    assert masked.splitlines() == [
        "prefix",
        hr.MASKED_STEP_LINE,
        hr.MASKED_STEP_LINE,
        hr.MASKED_STEP_LINE,
        "suffix",
    ]


def test_mask_steps_preserves_unwrapped_diagnostic_differing_in_whitespace():
    """An unwrapped diagnostic like count=10 must not be masked by a step line
    containing count = 10."""
    steps = "count = 10\nprint(f'count={count}')"
    out = hr._mask_steps("count=10", steps)
    assert out == "count=10"


def test_mask_steps_handles_many_repeated_echoes_in_linear_time():
    """Repeated step-line echoes plus one diagnostic must finish quickly without
    quadratic segment rescans."""
    import time

    steps = "echo hello world"
    noisy = "\n".join(["echo hello world"] * 4000 + ["diagnostic=42"])
    t0 = time.perf_counter()
    out = hr._mask_steps(noisy, steps)
    elapsed = time.perf_counter() - t0
    assert out.endswith("diagnostic=42")
    assert elapsed < 2.0, f"_mask_steps took {elapsed:.2f}s on 4000 echoes"


def test_unescape_output_preserves_unknown_escapes_and_decodes_json_control_chars():
    """Unknown escapes like \\= keep their backslash; \\b/\\f decode to control chars."""
    steps = "count=10\nprint(f'count={count}')"
    assert hr._mask_steps(r"count\=10", steps) == r"count\=10"
    assert hr._unescape_output(r"count\=10") == r"count\=10"
    assert hr._unescape_output(r"\bfoo\fbar") == "\x08foo bar"
    assert hr._unescape_output(r"\u123g") == r"\u123g"
    assert hr._unescape_output(r"\u003d") == "="


def test_mask_steps_long_non_matching_output_stays_fast():
    """A 257-char step line against ~1 MiB of non-matching 'a's finishes quickly."""
    import time

    step_single = "a" * 256 + "b"
    step_multi = "a" * 255 + " b"
    noisy = "a" * (1024 * 1024) + "\ndiagnostic=42"
    t0 = time.perf_counter()
    out = hr._mask_steps(noisy, f"{step_single}\n{step_multi}")
    elapsed = time.perf_counter() - t0
    assert out.endswith("\ndiagnostic=42")
    assert hr.MASKED_STEP_LINE not in out
    assert elapsed < 5.0, f"_mask_steps took {elapsed:.2f}s on 1 MiB non-matching output"
