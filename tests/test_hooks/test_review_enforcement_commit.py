"""Tests for scripts/review_enforcement_commit.py — the commit review gate.

Focus (post-#1227 hardening):
- The gate is *satisfiable without gstack*: ``review_state.py mark`` writes a
  marker on agent-output evidence alone (gstack skill-usage telemetry is
  advisory, not required — it is absent on most hosts).
- The ``# review-override`` token bypasses ONLY the review rule, must be a
  genuine trailing shell comment (outside quotes), and denies-with-explanation
  when buried in the commit message (where it would leak into public history).

Install-agnostic: builds a throwaway git repo under ``tmp_path`` and points
``HOME`` at another temp dir, so the real per-worktree markers under ``~/.genesis/review_markers/`` and
any concurrent session's markers are never touched. No network, no live server.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_HOOK = _REPO_ROOT / "scripts" / "review_enforcement_commit.py"
_REVIEW_STATE = _REPO_ROOT / "scripts" / "review_state.py"
_INVALIDATE = _REPO_ROOT / "scripts" / "review_invalidate_on_commit.py"

sys.path.insert(0, str(_REPO_ROOT / "scripts" / "hooks"))
sys.path.insert(0, str(_REPO_ROOT / "scripts"))
import review_invalidate_on_commit as _invalidator  # noqa: E402
import shell_parse  # noqa: E402

#: The invalidator's no-parser fallback, IMPORTED rather than re-typed so a fixture
#: can prove it is a form that fallback misses. A copied regex would drift and leave
#: these tests asserting against a pattern nobody ships.
_STRICT_COMMIT_PAT = _invalidator._STRICT_COMMIT


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A git repo on a feature branch with a staged (unreviewed) change."""
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "-c", "init.defaultBranch=main", "init", "-q")
    _git(r, "config", "user.email", "t@e.st")
    _git(r, "config", "user.name", "tester")
    (r / "f.py").write_text("base = 1\n")
    _git(r, "add", "-A")
    _git(r, "commit", "-qm", "base")
    _git(r, "checkout", "-q", "-b", "feature/x")
    # A .py change: real code that Rule 2 must gate (a docs/config extension like
    # .txt is now legitimately exempt by the Change-4 skip, so it cannot stand in
    # for "unreviewed code" here).
    (r / "f.py").write_text("base = 2\n")  # staged below → has_code_changes
    _git(r, "add", "-A")
    return r


@pytest.fixture
def home(tmp_path: Path) -> Path:
    h = tmp_path / "home"
    (h / ".genesis").mkdir(parents=True)
    return h


def _run_hook(
    command: str,
    repo: Path,
    home: Path,
    payload_cwd: str | None = None,
    extra_env: dict[str, str] | None = None,
    hook: Path = _HOOK,
) -> subprocess.CompletedProcess:
    body = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "session_id": "test",
    }
    if payload_cwd is not None:
        body["cwd"] = payload_cwd
    payload = json.dumps(body)
    env = {**os.environ, "HOME": str(home)}
    env.setdefault("_TEST_REVIEW_BUDGET_PR", "none")
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, str(hook)],
        input=payload,
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_in_flight_branch_probe_timeout_blocks_before_hook_kill(
    repo: Path, home: Path, tmp_path: Path
) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_git = fake_bin / "git"
    fake_git.write_text("#!/bin/sh\nexec sleep 30\n")
    fake_git.chmod(0o755)

    started = time.monotonic()
    res = _run_hook(
        'git commit -m "timed probe"',
        repo,
        home,
        extra_env={"PATH": f"{fake_bin}:{os.environ['PATH']}"},
    )
    elapsed = time.monotonic() - started

    assert res.returncode == 2, res.stdout + res.stderr
    assert "deadline expired during subprocess" in res.stderr
    assert elapsed < 9.5


def _mark(repo: Path, home: Path) -> subprocess.CompletedProcess:
    """Run `review_state.py mark` with fresh agent-output evidence, no gstack.

    `mark` now requires an explicit review outcome; a defect-bearing `--defects` is the
    neutral choice for these Rule-0/1/2 tests (they don't exercise the escalation streak).
    """
    (home / ".genesis" / "last_code_review.txt").write_text("adversarial review: OK\n")
    env = {**os.environ, "HOME": str(home)}
    return subprocess.run(
        [
            sys.executable,
            str(_REVIEW_STATE),
            "mark",
            "--agent-output",
            str(home / ".genesis" / "last_code_review.txt"),
            "--defects",
        ],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


# ── Rule 2: review required ──────────────────────────────────────────────


def test_plain_commit_blocked_without_review(repo: Path, home: Path) -> None:
    res = _run_hook('git commit -m "wip"', repo, home)
    assert res.returncode == 2
    assert "BLOCKED" in res.stderr
    assert "without review" in res.stderr


def test_git_commit_only_mentioned_in_string_not_gated(repo: Path, home: Path) -> None:
    """A command that merely MENTIONS 'git commit' (no executed commit) must
    not be gated — the cheap regex early-out is confirmed against real segments."""
    res = _run_hook("echo 'reminder: run git commit later'", repo, home)
    assert res.returncode == 0, res.stderr


def test_trailing_override_allows(repo: Path, home: Path) -> None:
    res = _run_hook('git commit -m "wip"  # review-override', repo, home)
    assert res.returncode == 0, res.stderr
    assert "review-override honored" in res.stderr


def test_override_inside_message_denied(repo: Path, home: Path) -> None:
    """Token buried in the -m string would leak into history → deny + explain."""
    res = _run_hook('git commit -m "wip # review-override"', repo, home)
    assert res.returncode == 2
    assert "not a clean trailing shell" in res.stderr


def test_override_jammed_into_unquoted_word_denied(repo: Path, home: Path) -> None:
    """`-m x#review-override` (no space) → the # is literal in the message."""
    res = _run_hook("git commit -m x#review-override", repo, home)
    assert res.returncode == 2
    assert "not a clean trailing shell" in res.stderr


def test_override_with_single_quoted_message(repo: Path, home: Path) -> None:
    """Trailing override after a single-quoted message is honored."""
    res = _run_hook("git commit -m 'wip work'  # review-override", repo, home)
    assert res.returncode == 0, res.stderr
    assert "review-override honored" in res.stderr


# ── Unresolvable cwd: accurate teach message, never the branch lie ────────
#
# The recurring worktree false-block (root-caused 2026-08-10): `cd "$WT" && git
# commit` / `git -C "$WT" commit` drove the effective cwd to UNKNOWN and Rule 1
# printed the MISLEADING "Direct commits to main". The gate still fails closed on
# an unresolvable cwd — deliberately WITHOUT trying to resolve `$VAR` (four
# adversarial-review rounds proved static resolution unbounded: source/eval/read,
# export, functions, $PWD/CDPATH, printf -v, multi -C) — but now says what is
# actually wrong and teaches the literal-path form.


def test_variable_cd_blocks_with_teach_message_not_branch_lie(repo: Path, home: Path) -> None:
    _mark(repo, home)
    res = _run_hook(f'WT={repo}; cd "$WT" && git commit -m wip', repo, home)
    assert res.returncode == 2, res.stdout + res.stderr
    assert "cannot verify which branch" in res.stderr
    assert "LITERAL absolute path" in res.stderr
    assert "Direct commits to main" not in res.stderr


def test_variable_dash_C_blocks_with_teach_message(repo: Path, home: Path) -> None:
    # `git -C "$WT" commit` — same unresolvable class as `cd "$WT"`. (Pre-fix this
    # joined a bogus literal `<cwd>/$WT` dir instead of classifying UNKNOWN.)
    _mark(repo, home)
    res = _run_hook(f'WT={repo}; git -C "$WT" commit -m wip', repo, home)
    assert res.returncode == 2, res.stdout + res.stderr
    assert "cannot verify which branch" in res.stderr
    assert "Direct commits to main" not in res.stderr


def test_variable_never_resolved_even_from_literal_assignment(repo: Path, home: Path) -> None:
    # Pins the TEACH-ONLY decision: even `WT=<literal>; cd "$WT"` is NOT resolved
    # (bash can mutate WT between binding and use — source/printf -v/functions —
    # so any static resolution is a false-ALLOW-to-main surface). Must block with
    # the teach message, never silently allow.
    _mark(repo, home)
    res = _run_hook(f'WT={repo}\ncd "$WT" && git commit -m wip', repo, home)
    assert res.returncode == 2, res.stdout + res.stderr
    assert "cannot verify which branch" in res.stderr


def test_literal_absolute_cd_still_allows(repo: Path, home: Path) -> None:
    _mark(repo, home)
    res = _run_hook(f"cd {repo} && git commit -m wip", repo, home)
    assert res.returncode == 0, res.stdout + res.stderr


def test_literal_dash_C_still_allows(repo: Path, home: Path) -> None:
    _mark(repo, home)
    res = _run_hook(f"git -C {repo} commit -m wip", repo, home)
    assert res.returncode == 0, res.stdout + res.stderr


def _hook_inside(repo: Path) -> Path:
    """A copy of the gate that lives inside ``repo``'s own ``.git``.

    The live-branch refusal applies only when the commit is in the repository
    the gate ships in. The shipped gate belongs to THIS repository, so against a
    scratch repo it correctly stands aside. A copy under the scratch repo's
    ``.git`` (untracked, so it never enters the staged diff) resolves to the
    scratch repo's git dir, the same one a commit there uses."""
    dest = repo / ".git" / "genesis-scripts"
    shutil.copytree(
        _REPO_ROOT / "scripts", dest, ignore=shutil.ignore_patterns("__pycache__")
    )
    return dest / "review_enforcement_commit.py"


def _live_with_manifest(repo: Path, home: Path) -> None:
    _git(repo, "checkout", "-q", "-b", "live")
    (repo / "f.py").write_text("base = 4\n")
    _git(repo, "add", "-A")
    _mark(repo, home)
    (home / ".genesis").mkdir(exist_ok=True)
    (home / ".genesis" / "deploy_manifest.json").write_text("{}\n")


def test_commit_on_live_integration_branch_is_blocked(repo: Path, home: Path) -> None:
    # `live` is rebuilt by `git commit-tree` from origin/main plus the manifest's
    # candidates, so a hand commit there is refused like one on main — even with
    # a valid review marker, which would otherwise allow it.
    hook = _hook_inside(repo)
    _live_with_manifest(repo, home)
    res = _run_hook(f"cd {repo} && git commit -m wip", repo, home, hook=hook)
    assert res.returncode == 2, res.stdout + res.stderr
    assert "Commit on 'live'" in res.stderr


def test_commit_on_another_repositorys_live_branch_is_ordinary(repo: Path, home: Path) -> None:
    # The manifest describes THIS install's repository. A session also commits in
    # unrelated checkouts, and their own `live` branches are not its business:
    # the shipped gate (this repository's) stands aside for the scratch repo.
    _live_with_manifest(repo, home)
    res = _run_hook(f"cd {repo} && git commit -m wip", repo, home)
    assert res.returncode == 0, res.stdout + res.stderr


def test_live_repo_identity_unreadable_fails_closed(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # With the manifest present, a commit whose repository cannot be identified
    # is treated as one in this repository, as the gate treats an unreadable
    # branch: refuse rather than guess.
    import importlib.util

    (home / ".genesis" / "deploy_manifest.json").write_text("{}\n")
    monkeypatch.setenv("HOME", str(home))
    spec = importlib.util.spec_from_file_location("rec_live_probe", str(_HOOK))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod._live_integration_repo(str(tmp_path / "missing")) is True
    # An existing directory that is no repository at all is unreadable too.
    not_a_repo = tmp_path / "plain"
    not_a_repo.mkdir()
    assert mod._live_integration_repo(str(not_a_repo)) is True


def _stall_common_dir_probe(tmp_path: Path) -> dict[str, str]:
    """PATH with a `git` that hangs ONLY on `rev-parse --git-common-dir`.

    That flag is read by nothing else on the commit path, so the stall lands on
    the live-branch repository-identity probes and nowhere else; every other git
    call reaches the real binary."""
    real_git = shutil.which("git")
    assert real_git
    fake_bin = tmp_path / "stallbin"
    fake_bin.mkdir()
    fake_git = fake_bin / "git"
    fake_git.write_text(
        "#!/bin/sh\n"
        'for a in "$@"; do\n'
        '  [ "$a" = "--git-common-dir" ] && exec sleep 30\n'
        "done\n"
        f'exec {real_git} "$@"\n'
    )
    fake_git.chmod(0o755)
    return {"PATH": f"{fake_bin}:{os.environ['PATH']}"}


def test_live_identity_probes_are_bounded_by_the_hook_deadline(
    repo: Path, home: Path, tmp_path: Path
) -> None:
    # The hook is registered with a 10-second timeout and a harness kill lets the
    # commit through. Two identity probes with their own 5-second caps could spend
    # the whole window; drawn from the hook's one deadline, a stalled probe ends
    # as a refusal inside it.
    hook = _hook_inside(repo)
    _live_with_manifest(repo, home)
    started = time.monotonic()
    res = _run_hook(
        f"cd {repo} && git commit -m wip",
        repo,
        home,
        hook=hook,
        extra_env=_stall_common_dir_probe(tmp_path),
    )
    elapsed = time.monotonic() - started
    # Time first: that is the defect. Unbounded, the gate still refuses, but only
    # after both probes time out, past the harness's 10-second kill.
    assert elapsed < 9.5, f"hook took {elapsed:.1f}s"
    assert res.returncode == 2, res.stdout + res.stderr
    assert "deadline expired during subprocess" in res.stderr


@pytest.mark.parametrize("left", [1.0, -1.0])
def test_an_identity_probe_gets_only_the_budget_that_is_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, left: float
) -> None:
    # The end-to-end test above cannot tell this apart from a fixed 5-second cap:
    # its FIRST probe starts with ~9 seconds left, so a timeout at 5 seconds still
    # ends inside the window. What the deadline adds is the probe that starts
    # LATE, with less than 5 seconds left (or none), which must get only that.
    from tests.conftest import private_module

    mod = private_module("rec_probe_budget", _HOOK)
    monkeypatch.setenv("PATH", _stall_common_dir_probe(tmp_path)["PATH"])
    started = time.monotonic()
    with pytest.raises(mod.DeadlineExpired):
        mod._git_common_dir(str(tmp_path), deadline=started + left)
    assert time.monotonic() - started < 3.0


def test_the_stalling_git_leaves_an_ordinary_commit_alone(
    repo: Path, home: Path, tmp_path: Path
) -> None:
    # Control for the test above: with no manifest the identity probes never run,
    # so the same stalling git costs nothing and the reviewed commit is allowed.
    # The stall is therefore in the probes, not anywhere else on the path.
    hook = _hook_inside(repo)
    _mark(repo, home)
    started = time.monotonic()
    res = _run_hook(
        f"cd {repo} && git commit -m wip",
        repo,
        home,
        hook=hook,
        extra_env=_stall_common_dir_probe(tmp_path),
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert time.monotonic() - started < 9.5


def test_commit_on_a_live_branch_without_a_manifest_is_ordinary(repo: Path, home: Path) -> None:
    # No deploy manifest = no integration branch: a branch that merely happens
    # to be named `live` is an ordinary branch.
    _git(repo, "checkout", "-q", "-b", "live")
    (repo / "f.py").write_text("base = 4\n")
    _git(repo, "add", "-A")
    _mark(repo, home)
    assert not (home / ".genesis" / "deploy_manifest.json").exists()
    res = _run_hook(f"cd {repo} && git commit -m wip", repo, home)
    assert res.returncode == 0, res.stdout + res.stderr


def test_genuine_main_commit_still_says_direct_commits_to_main(repo: Path, home: Path) -> None:
    _git(repo, "checkout", "-q", "main")
    (repo / "f.py").write_text("base = 3\n")
    _git(repo, "add", "-A")
    res = _run_hook(f"cd {repo} && git commit -m wip", repo, home)
    assert res.returncode == 2, res.stdout + res.stderr
    assert "Direct commits to main" in res.stderr


# ── Audit findings (2026-08-11, execution-confirmed at base): unexpanded
# tokens and chained commit segments must not slip past Rule 1 ────────────
#
# Positive validation closes the whole unexpanded-token class: a resolved cwd
# that is not an EXISTING directory is UNKNOWN (a glob/tilde/backslash token we
# didn't expand joins to a nonexistent literal path; the old branch read against
# it returned "unknown"/OSError and slipped PAST Rule 1 — and Rule 2's staged
# check read empty, so the commit went entirely ungated).


def _mainrepo(tmp_path: Path) -> Path:
    """A second repo left ON MAIN with a staged change (the smuggle target)."""
    r = tmp_path / "mainrepo"
    r.mkdir()
    _git(r, "-c", "init.defaultBranch=main", "init", "-q")
    _git(r, "config", "user.email", "t@e.st")
    _git(r, "config", "user.name", "tester")
    (r / "m.py").write_text("m = 1\n")
    _git(r, "add", "-A")
    return r


def test_glob_dash_C_target_blocks(repo: Path, home: Path, tmp_path: Path) -> None:
    # `git -C <prefix>*` — bash would glob-expand to the main repo; the guard's
    # unexpanded join is a nonexistent dir → UNKNOWN → deny (was: ungated ALLOW).
    main_repo = _mainrepo(tmp_path)
    prefix = str(main_repo)[:-1]  # strip last char so `<prefix>*` globs to it
    _mark(repo, home)
    res = _run_hook(f"git -C {prefix}* commit -m smuggle", repo, home)
    assert res.returncode == 2, res.stdout + res.stderr
    assert "cannot verify which branch" in res.stderr


def test_backslash_cd_target_blocks(repo: Path, home: Path, tmp_path: Path) -> None:
    # `cd /path/mainrep\o` — bash strips the backslash and enters the main repo;
    # the guard's literal join (with backslash) is nonexistent → UNKNOWN → deny.
    main_repo = _mainrepo(tmp_path)
    escaped = str(main_repo)[:-1] + "\\" + str(main_repo)[-1]
    _mark(repo, home)
    res = _run_hook(f"cd {escaped} && git commit -m smuggle", repo, home)
    assert res.returncode == 2, res.stdout + res.stderr
    assert "cannot verify which branch" in res.stderr


def test_second_commit_segment_on_main_blocks(repo: Path, home: Path, tmp_path: Path) -> None:
    # `git commit … && git -C <mainrepo> commit …` — the SECOND segment lands on
    # main and must be checked too (was: only the first segment was resolved).
    main_repo = _mainrepo(tmp_path)
    _mark(repo, home)
    res = _run_hook(f"git commit -m ok && git -C {main_repo} commit -m smuggle", repo, home)
    assert res.returncode == 2, res.stdout + res.stderr
    assert "Direct commits to main" in res.stderr


def test_nonexistent_literal_cd_blocks_with_teach_message(repo: Path, home: Path) -> None:
    # Positive validation: even a clean literal path that doesn't EXIST is
    # UNKNOWN (we cannot read a branch from a dir that isn't there).
    _mark(repo, home)
    res = _run_hook("cd /nonexistent/dir/xyz && git commit -m wip", repo, home)
    assert res.returncode == 2, res.stdout + res.stderr
    assert "cannot verify which branch" in res.stderr


def test_tilde_dash_C_blocks_even_with_shadow_dir(repo: Path, home: Path) -> None:
    # Codex round-2 "shadow path": a literal dir named `~` under cwd would pass the
    # isdir validation while bash expands `~` to $HOME — so a `~` (or glob) `-C`
    # target is categorically UNKNOWN, existence notwithstanding.
    shadow = repo / "~" / "mainrepo"
    shadow.mkdir(parents=True)
    _mark(repo, home)
    res = _run_hook("git -C ~/mainrepo commit -m smuggle", repo, home)
    assert res.returncode == 2, res.stdout + res.stderr
    assert "cannot verify which branch" in res.stderr


def test_backslash_cd_blocks_even_with_shadow_dir(repo: Path, home: Path, tmp_path: Path) -> None:
    # Same shadow-path class for cd: plant the literal `mainrep\o` dir — the
    # backslash metachar rule must deny WITHOUT consulting existence.
    main_repo = _mainrepo(tmp_path)
    escaped = str(main_repo)[:-1] + "\\" + str(main_repo)[-1]
    (tmp_path / "mainrep\\o").mkdir()  # the literal shadow dir (backslash in name)
    _mark(repo, home)
    res = _run_hook(f"cd {escaped} && git commit -m smuggle", repo, home)
    assert res.returncode == 2, res.stdout + res.stderr
    assert "cannot verify which branch" in res.stderr


def test_chained_commits_to_different_dirs_block(repo: Path, home: Path, tmp_path: Path) -> None:
    # Two commits into DIFFERENT (both non-main) dirs share one gate — the review
    # marker covers only the first worktree. Structural deny, mirroring the push
    # guard's multiple-publish rule.
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "-c", "init.defaultBranch=main", "init", "-q")
    _git(other, "config", "user.email", "t@e.st")
    _git(other, "config", "user.name", "tester")
    (other / "o.py").write_text("o = 1\n")
    _git(other, "add", "-A")
    _git(other, "commit", "-qm", "base")
    _git(other, "checkout", "-q", "-b", "feature/y")
    (other / "o.py").write_text("o = 2\n")
    _git(other, "add", "-A")
    _mark(repo, home)
    res = _run_hook(f"git commit -m ok && git -C {other} commit -m ride", repo, home)
    assert res.returncode == 2, res.stdout + res.stderr
    assert "DIFFERENT worktrees" in res.stderr


def test_brace_expansion_targets_block(repo: Path, home: Path, tmp_path: Path) -> None:
    # Codex round-3: `{x..x}` brace expansion transforms the word before cd/-C —
    # the metachar set is derived from the bash manual's expansion list, and `{`
    # completes it. Shadow dir planted to prove existence is not consulted.
    main_repo = _mainrepo(tmp_path)
    braced = str(main_repo).replace("mainrepo", "mainrep{o..o}")
    (tmp_path / "mainrep{o..o}").mkdir()  # literal shadow matching the unexpanded word
    _mark(repo, home)
    for cmd in (f"cd {braced} && git commit -m smuggle", f"git -C {braced} commit -m smuggle"):
        res = _run_hook(cmd, repo, home)
        assert res.returncode == 2, cmd + res.stdout + res.stderr
        assert "cannot verify which branch" in res.stderr, cmd


def test_process_substitution_cd_blocks_even_with_shadow_dir(repo: Path, home: Path) -> None:
    # Codex round-4: `cd <(x)` — bash treats `<(…)` as process substitution (cd
    # fails; a `;` chain then commits in the ORIGINAL cwd), while a planted
    # literal dir named `<(x)` would pass the isdir check. `()<>` metacharacters
    # deny outright, existence never consulted.
    (repo / "<(x)").mkdir()
    _mark(repo, home)
    res = _run_hook(f"cd {repo}/<(x); git commit -m smuggle", repo, home)
    assert res.returncode == 2, res.stdout + res.stderr
    assert "cannot verify which branch" in res.stderr


def test_relative_cd_with_cdpath_env_blocks(repo: Path, home: Path, tmp_path: Path) -> None:
    # With CDPATH in the environment, bash's `cd rel` may enter a dir OUTSIDE the
    # payload-cwd join — unverifiable → UNKNOWN.
    sub = repo / "sub"
    sub.mkdir()
    _mark(repo, home)
    body = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "cd sub && git commit -m wip"},
        "session_id": "test",
        "cwd": str(repo),
    }
    env = {**os.environ, "HOME": str(home), "CDPATH": str(tmp_path)}
    res = subprocess.run(
        [sys.executable, str(_HOOK)],
        input=json.dumps(body),
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode == 2, res.stdout + res.stderr
    assert "cannot verify which branch" in res.stderr


def test_double_quoted_backslash_cd_blocks(repo: Path, home: Path) -> None:
    # `cd "main\\repo"` — double quotes collapse the escape (bash sees main\repo);
    # a literal read is unfaithful → UNKNOWN. Single quotes remain fully literal.
    _mark(repo, home)
    res = _run_hook('cd "/tmp/main\\\\repo" && git commit -m x', repo, home)
    assert res.returncode == 2, res.stdout + res.stderr
    assert "cannot verify which branch" in res.stderr


def test_chained_commits_same_dir_still_pass(repo: Path, home: Path) -> None:
    # A same-dir chain (commit then amend) is one worktree, one review — allowed.
    _mark(repo, home)
    res = _run_hook(f"cd {repo} && git commit -m wip && git commit --amend -m better", repo, home)
    assert res.returncode == 0, res.stdout + res.stderr


def test_override_with_trailing_text(repo: Path, home: Path) -> None:
    """A trailing comment may carry text after the sigil (it's commented out)."""
    res = _run_hook('git commit -m "wip"  # review-override: accepted P2s', repo, home)
    assert res.returncode == 0, res.stderr
    assert "review-override honored" in res.stderr


def test_override_on_add_commit_chain(repo: Path, home: Path) -> None:
    """The git-add-&&-commit path (marker-based Rule 2) also honors override."""
    _git(repo, "reset", "-q")  # unstage so nothing is staged yet
    (repo / "g.txt").write_text("new\n")
    res = _run_hook('git add -A && git commit -m "wip"  # review-override', repo, home)
    assert res.returncode == 0, res.stderr
    assert "review-override honored" in res.stderr


# ── Override never defeats Rule 0 (--no-verify) or Rule 1 (main) ─────────


def test_no_verify_long_not_overridable(repo: Path, home: Path) -> None:
    res = _run_hook('git commit --no-verify -m "wip"  # review-override', repo, home)
    assert res.returncode == 2
    assert "no-verify" in res.stderr


def test_no_verify_short_bundled_not_overridable(repo: Path, home: Path) -> None:
    """The real hole: -nm is --no-verify + -m. Override must not slip it through."""
    res = _run_hook('git commit -nm "wip"  # review-override', repo, home)
    assert res.returncode == 2
    assert "no-verify" in res.stderr


def test_no_verify_short_standalone(repo: Path, home: Path) -> None:
    res = _run_hook('git commit -n -m "wip"', repo, home)
    assert res.returncode == 2
    assert "no-verify" in res.stderr


def test_no_verify_mentioned_in_message_not_blocked(repo: Path, home: Path) -> None:
    """A '--no-verify' inside the commit message must NOT trip Rule 0."""
    assert _mark(repo, home).returncode == 0
    res = _run_hook('git commit -m "document --no-verify behavior"', repo, home)
    assert res.returncode == 0, res.stderr


# ── shell_parse retrofit: the Codex-flagged parsing cases ────────────────


def test_no_verify_glued_to_operator_not_overridable(repo: Path, home: Path) -> None:
    """-n glued to a shell operator is still a real flag → Rule 0 blocks."""
    res = _run_hook("git commit -m wip -n&&echo done  # review-override", repo, home)
    assert res.returncode == 2
    assert "no-verify" in res.stderr


def test_no_verify_in_bash_c_not_overridable(repo: Path, home: Path) -> None:
    """The commit inside bash -c is executed → its -n must be seen and blocked."""
    res = _run_hook("bash -c 'git commit -n -m wip'  # review-override", repo, home)
    assert res.returncode == 2
    assert "no-verify" in res.stderr


def test_attached_message_not_treated_as_no_verify(repo: Path, home: Path) -> None:
    """git commit -minitial is `-m initial`, not -n: allowed once reviewed."""
    assert _mark(repo, home).returncode == 0
    res = _run_hook("git commit -minitial", repo, home)
    assert res.returncode == 0, res.stderr


def test_override_on_other_segment_does_not_authorize(repo: Path, home: Path) -> None:
    """An override token that isn't a trailing comment on the commit segment
    (here it's inside an echo) must not clear Rule 2 — the commit stays blocked."""
    res = _run_hook("echo '# review-override' && git commit -m wip", repo, home)
    assert res.returncode == 2
    assert "honored" not in res.stderr  # not authorized


def test_main_branch_not_overridable(repo: Path, home: Path) -> None:
    _git(repo, "checkout", "-q", "main")
    (repo / "f.py").write_text("main_change = 1\n")
    _git(repo, "add", "-A")
    res = _run_hook('git commit -m "wip"  # review-override', repo, home)
    assert res.returncode == 2
    assert "main" in res.stderr.lower()


# ── B1: the gate is satisfiable without gstack ──────────────────────────


def test_mark_succeeds_without_gstack(repo: Path, home: Path) -> None:
    assert not (home / ".gstack").exists()  # gstack genuinely absent
    res = _mark(repo, home)
    assert res.returncode == 0, res.stderr
    assert "Review marker written" in res.stdout
    # Marker is per-worktree under review_markers/<key>.json (exactly one here).
    markers = list((home / ".genesis" / "review_markers").glob("*.json"))
    assert len(markers) == 1
    marker = json.loads(markers[0].read_text())
    assert "authoritative" in marker["review_evidence"]  # advisory annotation


def test_mark_refuses_without_agent_output(repo: Path, home: Path) -> None:
    """Authoritative evidence (agent output) is still mandatory.

    Passes a valid outcome flag (--defects) so this exercises the AGENT-OUTPUT refusal
    specifically, not the separate required-outcome refusal.
    """
    env = {**os.environ, "HOME": str(home)}
    res = subprocess.run(
        [
            sys.executable,
            str(_REVIEW_STATE),
            "mark",
            "--agent-output",
            str(home / ".genesis" / "does_not_exist.txt"),
            "--defects",
        ],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode == 1
    assert "REFUSED" in res.stderr
    assert "not found" in res.stderr.lower()  # the agent-output refusal, not the outcome one


def test_commit_allowed_after_marking(repo: Path, home: Path) -> None:
    """End-to-end: mark (no gstack) → the same staged commit is allowed."""
    assert _mark(repo, home).returncode == 0
    res = _run_hook('git commit -m "wip"', repo, home)
    assert res.returncode == 0, res.stderr


# ── Per-worktree marker isolation (concurrent-session clobber fix) ────────


def _second_repo(tmp_path: Path, name: str) -> Path:
    """A distinct git worktree root on its own feature branch, staged."""
    r = tmp_path / name
    r.mkdir()
    _git(r, "-c", "init.defaultBranch=main", "init", "-q")
    _git(r, "config", "user.email", "t@e.st")
    _git(r, "config", "user.name", "tester")
    (r / "g.py").write_text("base = 1\n")
    _git(r, "add", "-A")
    _git(r, "commit", "-qm", "base")
    _git(r, "checkout", "-q", "-b", "feature/y")
    (r / "g.py").write_text("base = 2\n")
    _git(r, "add", "-A")
    return r


def test_reviewed_commit_allowed(repo: Path, home: Path) -> None:
    """Baseline: after marking, the commit passes the gate (no override)."""
    assert _mark(repo, home).returncode == 0
    res = _run_hook('git commit -m "reviewed"', repo, home)
    assert res.returncode == 0, res.stderr


def test_marker_not_clobbered_by_concurrent_worktree(
    repo: Path, home: Path, tmp_path: Path
) -> None:
    """A concurrent session marking a DIFFERENT worktree (same shared HOME)
    must not reset this worktree's marker — the global-file clobber bug."""
    repo_b = _second_repo(tmp_path, "repo_b")
    assert _mark(repo, home).returncode == 0  # our worktree reviewed
    assert _mark(repo_b, home).returncode == 0  # concurrent session marks its own
    # Our commit must STILL be allowed — B's mark did not touch A's marker.
    res = _run_hook('git commit -m "reviewed"', repo, home)
    assert res.returncode == 0, res.stderr


def test_distinct_worktrees_get_distinct_markers(repo: Path, home: Path, tmp_path: Path) -> None:
    repo_b = _second_repo(tmp_path, "repo_b2")
    assert _mark(repo, home).returncode == 0
    assert _mark(repo_b, home).returncode == 0
    markers = list((home / ".genesis" / "review_markers").glob("*.json"))
    assert len(markers) == 2, [m.name for m in markers]


def _run_invalidate(
    command: str, repo: Path, home: Path, *, failed: bool = False
) -> subprocess.CompletedProcess:
    """Run the PostToolUse invalidation hook for a successful commit."""
    payload = json.dumps(
        {
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": command},
            "tool_response": {
                "stdout": "" if failed else "[feature/x abc1234] msg",
                "stderr": "fatal: commit failed" if failed else "",
                **({"error": "fatal: commit failed"} if failed else {}),
            },
            "session_id": "test",
        }
    )
    env = {**os.environ, "HOME": str(home)}
    return subprocess.run(
        [sys.executable, str(_INVALIDATE)],
        input=payload,
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def _markers(home: Path) -> list[Path]:
    return list((home / ".genesis" / "review_markers").glob("*.json"))


def test_commit_invalidates_per_worktree_marker(repo: Path, home: Path) -> None:
    """After a commit, the per-worktree marker is cleared so the NEXT commit
    needs a fresh review. Regression for the BLOCKER: the invalidation hook must
    delete the per-worktree marker, not the retired global file (else one review
    silently authorizes every subsequent git-add+commit for the marker's TTL)."""
    assert _mark(repo, home).returncode == 0
    assert len(_markers(home)) == 1  # marker written

    # Simulate CC firing the PostToolUse invalidation hook after the commit.
    _run_invalidate("git commit -m done", repo, home)
    assert _markers(home) == [], "per-worktree marker was not cleared after commit"

    # The next commit must be blocked again (no valid marker).
    res = _run_hook('git commit -m "again"', repo, home)
    assert res.returncode == 2
    assert "without review" in res.stderr


def test_invalidate_ignores_non_commit(repo: Path, home: Path) -> None:
    """A non-commit command must NOT clear the marker."""
    assert _mark(repo, home).returncode == 0
    _run_invalidate("echo not a commit", repo, home)
    assert len(_markers(home)) == 1  # marker survives


@pytest.mark.parametrize("failed", [False, True])
def test_invalidate_nested_blind_commit_respects_failure(
    repo: Path, home: Path, failed: bool
) -> None:
    assert _mark(repo, home).returncode == 0
    command = "bash -c " + shlex.quote("echo ok # don't\ngit commit -m done")
    _run_invalidate(command, repo, home, failed=failed)
    assert len(_markers(home)) == int(failed)


def test_invalidate_clears_when_the_parse_went_blind(repo: Path, home: Path) -> None:
    """A commit the parser could not reach must still clear the marker.

    `analyze` stops descending past a depth bound, so for a commit buried deeper
    than that the segment list comes back WITHOUT it. Treating that as "no commit
    happened" is this module's documented bypass in its worst form: the marker is
    never cleared, and the next commit reuses a review that no longer applies —
    silently, and for the marker's whole TTL.

    Over-clearing costs one redundant re-review, which is the direction this module
    already chose everywhere else it cannot be sure. The parse reports that it went
    blind, so the choice is available rather than guessed at.
    """
    assert _mark(repo, home).returncode == 0
    assert len(_markers(home)) == 1

    buried = "$(" * 40 + "git commit -m done" + ")" * 40
    _run_invalidate(buried, repo, home)
    assert _markers(home) == [], (
        "a commit buried past the parser's depth bound left the review marker in "
        "place — the next commit would reuse a review that no longer applies"
    )


@pytest.mark.parametrize(
    "form",
    [
        "git commit -m done",
        "git -C {repo} commit -m done",
        "git -c user.name=x commit -m done",
    ],
    ids=["plain", "dash_C", "dash_c_config"],
)
def test_invalidate_clears_for_every_commit_form_the_checker_gates(
    repo: Path, home: Path, form: str
) -> None:
    """The forms matter, and the first version of this test only covered one of them.

    A blind parse used to fall back to `_STRICT_COMMIT` (`\\bgit\\s+commit\\b`), which
    requires ADJACENCY. MEASURED: it matches `git commit` but NOT `git -C <dir> commit`
    nor `git -c k=v commit` — precisely the forms the PreToolUse checker still gates.
    So for those, the marker survived a real commit and the next one rode a stale
    review, which is the bypass this module's own header warns about.

    The original regression test used the plain form, the one shape the regex does
    match, so it passed while the other two stayed broken. Parametrising over the
    checker's whole accepted set is what makes it non-vacuous.
    """
    assert _mark(repo, home).returncode == 0
    assert len(_markers(home)) == 1

    buried = "$(" * 40 + form.format(repo=repo) + ")" * 40
    _run_invalidate(buried, repo, home)
    assert _markers(home) == [], (
        f"a buried {form!r} left the review marker in place — the checker gates this "
        "form, so the invalidator must clear for it too or the two disagree"
    )


@pytest.mark.parametrize(
    "command",
    [
        "git com\\\nmit -m done",  # a line continuation inside the verb
        "git \\\n  commit -m done",  # a continuation before the verb
        "git co''mmit -m done",  # a quote inside the verb, which the shell removes
    ],
    ids=["continuation-inside-verb", "continuation-before-verb", "quote-inside-verb"],
)
def test_invalidate_clears_for_a_commit_the_raw_text_does_not_spell(
    repo: Path, home: Path, command: str
) -> None:
    """The invalidator's early exit tests for the word `commit` before parsing, and
    must test the text the shell assembles: otherwise a review marker could stay
    valid past the commit it was for. It reads the same `mentions` the checker's
    early exit reads, so the two cannot disagree about which commands are commits."""
    assert _mark(repo, home).returncode == 0
    assert len(_markers(home)) == 1
    _run_invalidate(command, repo, home)
    assert _markers(home) == [], f"{command!r} ran a commit and left the marker in place"


# ── Invalidator/checker cwd symmetry (the #1254 follow-up, ab42b04f) ──────
# #1254 made the PreToolUse checker resolve the commit's real worktree via
# `git -C` / the last `cd` / the payload cwd. The PostToolUse invalidator was
# left on the leading-`cd` regex (→ process cwd), so for a `git -C W commit` or
# a decoy multi-`cd` the CHECKED marker (W) and the CLEARED marker (the shell's
# worktree) diverged: W's marker survived its TTL and a later unreviewed
# `git add && git commit` chain sailed through the existence-only gate. These
# tests pin the invalidator to the same worktree the checker validates.
#
# Live-faithful setup: a 2026-07-30 probe confirmed CC spawns the hook with
# process_cwd == payload `cwd`, and the PostToolUse `cwd` is POST-execution (it
# already reflects the command's `cd`s). So `run_from` and `payload_cwd` are set
# EQUAL here (matching reality), and divergence is produced the real way — via
# `git -C` or a decoy `cd` in the command — not by forcing process≠payload.


def _run_invalidate_at(
    command: str, *, run_from: Path, payload_cwd: Path, home: Path
) -> subprocess.CompletedProcess:
    """PostToolUse invalidator with the process cwd and payload `cwd` set apart.

    Real CC keeps them equal; callers pass them equal for live-faithful cases and
    unequal only for the defensive mechanism test that pins which field is read.
    """
    payload = json.dumps(
        {
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": command},
            "tool_response": {"stdout": "[feature/x abc1234] msg", "stderr": ""},
            "session_id": "test",
            "cwd": str(payload_cwd),
        }
    )
    env = {**os.environ, "HOME": str(home)}
    return subprocess.run(
        [sys.executable, str(_INVALIDATE)],
        input=payload,
        cwd=str(run_from),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_git_dash_C_commit_clears_target_worktree_not_shell(
    repo: Path, home: Path, tmp_path: Path
) -> None:
    """`git -C W commit` from a shell sitting in a DIFFERENT worktree: the
    checker validates W's marker via `-C`, so the invalidator MUST clear W's
    marker. The old invalidator (leading-`cd` regex → None → process cwd) cleared
    the shell's worktree and left W's marker alive — the stale-review bypass.
    Live-faithful: process cwd == payload cwd == the shell worktree (repo_b)."""
    repo_b = _second_repo(tmp_path, "repo_b_gitC")  # the shell's worktree
    assert _mark(repo, home).returncode == 0  # review recorded for repo (= W)
    assert len(_markers(home)) == 1
    _run_invalidate_at(
        f"git -C {repo} commit -m done", run_from=repo_b, payload_cwd=repo_b, home=home
    )
    assert _markers(home) == [], "`git -C W commit` did not clear W's marker"


def test_clear_all_markers_reports_an_unreadable_dir_instead_of_claiming_success(
    tmp_path: Path, monkeypatch
) -> None:
    """An unreadable marker dir must be a REPORTED failure, never a clean success.

    `Path.glob` does not raise on a directory it cannot read — it swallows the
    PermissionError and yields nothing. VERIFIED on 3.12: a marker dir at mode 000
    holding one marker globs to `[]`. So an `except OSError` around the glob is dead
    code, and "0 markers found" is indistinguishable between "none exist" and "every
    marker survived and I could not see them".

    The second is precisely the bypass this function exists to close — a review marker
    outliving its commit — and it was being reported as success, which is worse than
    an error because nothing downstream looks again.
    """
    import review_state as rs

    markers = tmp_path / "markers"
    markers.mkdir()
    (markers / "a.json").write_text("{}")
    monkeypatch.setattr(rs, "_MARKER_DIR", markers)
    monkeypatch.setattr(rs, "_LEGACY_STATE_FILE", tmp_path / "legacy.json")

    os.chmod(markers, 0o000)
    try:
        cleared, failures = rs.clear_all_markers()
    finally:
        os.chmod(markers, 0o700)  # always restore, or tmp_path cleanup fails
    assert cleared == 0
    assert failures, "an unreadable marker dir must be REPORTED, not silently empty"
    assert (markers / "a.json").exists(), "fixture sanity: the marker did survive"

    # And the ordinary path still works, so the probe is not simply always-failing.
    cleared, failures = rs.clear_all_markers()
    assert cleared == 1 and not failures
    assert not list(markers.glob("*.json"))


def test_clear_all_markers_does_not_count_an_absent_legacy_file(
    tmp_path: Path, monkeypatch
) -> None:
    """`missing_ok=True` succeeds on an absent file, so counting it unconditionally
    reported "cleared 1" against an empty marker directory — a number the
    operator-facing message repeats verbatim."""
    import review_state as rs

    markers = tmp_path / "markers_empty"
    markers.mkdir()
    monkeypatch.setattr(rs, "_MARKER_DIR", markers)
    monkeypatch.setattr(rs, "_LEGACY_STATE_FILE", tmp_path / "nope.json")
    assert rs.clear_all_markers() == (0, [])


def test_clear_all_markers_clears_legacy_when_the_marker_dir_was_never_created(
    tmp_path: Path, monkeypatch
) -> None:
    """The legacy marker authorizes a commit ON ITS OWN, so an early return past it
    is the bypass this function exists to close — reported as a clean success.

    `_load_marker` reads `(_state_file(cwd), _LEGACY_STATE_FILE)` in that order, so
    the legacy file needs no per-worktree directory to be honoured. This is the
    upgraded-install shape: only `~/.genesis/review_state.json` exists and
    `review_markers/` was never created. The `os.access` probe returned `(0, [])`
    BEFORE the legacy unlink further down, so the caller was told the bypass was
    closed while a time-valid marker sat there ready to authorize the next commit.

    The two probe branches are separate clauses and get separate tests; this is the
    one that reported no failure at all.
    """
    import review_state as rs

    legacy = tmp_path / "legacy.json"
    legacy.write_text('{"diff_hash": "abc"}')
    monkeypatch.setattr(rs, "_MARKER_DIR", tmp_path / "never_created")
    monkeypatch.setattr(rs, "_LEGACY_STATE_FILE", legacy)

    cleared, failures = rs.clear_all_markers()
    assert not legacy.exists(), "the legacy marker survived a clear_all_markers()"
    assert cleared == 1, "the legacy marker it removed must be counted"
    assert failures == [], "an absent marker dir is not a failure, just nothing to do"


def test_clear_all_markers_clears_legacy_even_when_the_marker_dir_is_unreadable(
    tmp_path: Path, monkeypatch
) -> None:
    """The other early-return clause: the legacy marker is reachable even when the
    per-worktree directory is not, so an unreadable directory must not shield it.

    The unreadable-directory failure is still REPORTED — the point is that the two
    are independent, not that one replaces the other. A directory this cannot read
    is a real failure AND the legacy file is a real marker it can still remove.
    """
    import review_state as rs

    legacy = tmp_path / "legacy.json"
    legacy.write_text('{"diff_hash": "abc"}')
    markers = tmp_path / "markers_unreadable"
    markers.mkdir()
    (markers / "a.json").write_text("{}")
    monkeypatch.setattr(rs, "_MARKER_DIR", markers)
    monkeypatch.setattr(rs, "_LEGACY_STATE_FILE", legacy)

    os.chmod(markers, 0o000)
    try:
        cleared, failures = rs.clear_all_markers()
    finally:
        os.chmod(markers, 0o700)  # always restore, or tmp_path cleanup fails

    assert not legacy.exists(), "an unreadable marker dir must not shield the legacy one"
    assert cleared == 1, "the legacy marker it removed must be counted"
    assert any("unreadable" in f for f in failures), (
        "the unreadable directory is still a REPORTED failure — clearing the legacy "
        "marker does not make the markers it could not see go away"
    )
    assert (markers / "a.json").exists(), "fixture sanity: the unseen marker did survive"


def test_clear_all_markers_reports_a_legacy_unlink_that_did_not_take(
    tmp_path: Path, monkeypatch
) -> None:
    """A legacy `unlink()` that returns success against a file still on disk must be
    REPORTED, not counted — the same re-read the per-worktree markers already get.

    Clearing the legacy marker happens before the `_MARKER_DIR` probe (it has to, or
    an early return skips it), which puts it OUTSIDE the survivors re-glob at the end
    of the function — and that glob scans `_MARKER_DIR` only. This file is the one
    deletion here that authorizes a commit on its own, so counting it on trust is the
    same silent under-clear the survivors check exists to catch, one file over.

    The lying `unlink` stands in for the real cases: a racing writer, or an overlay
    filesystem that reports a delete it did not perform.
    """
    import review_state as rs

    legacy = tmp_path / "legacy.json"
    legacy.write_text('{"diff_hash": "abc"}')
    markers = tmp_path / "markers"
    markers.mkdir()
    monkeypatch.setattr(rs, "_MARKER_DIR", markers)
    monkeypatch.setattr(rs, "_LEGACY_STATE_FILE", legacy)

    real_unlink = Path.unlink

    def lying_unlink(self, *args, **kwargs):
        if self == legacy:
            return None  # "succeeds", removes nothing
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", lying_unlink)

    cleared, failures = rs.clear_all_markers()
    assert cleared == 0, "a deletion that did not happen must not be counted as one"
    assert any("still present after unlink" in f for f in failures), (
        f"a surviving legacy marker must be reported, got {failures}"
    )


def test_an_over_length_dash_C_commit_clears_the_marker_it_cannot_identify(
    repo: Path, home: Path, tmp_path: Path
) -> None:
    """Over the SIZE limit, the `-C` target is unrecoverable — so clear everything.

    `git -C W commit -m '<payload over the cap>'` yields no segments at all (a
    bounded parse returns nothing, because a truncated one is a wrong answer rather
    than a weak one). The candidate-set over-clear covers the payload cwd, a leading
    `cd`, and the process cwd — every SHELL-side candidate — but W is named only
    inside the command, so W's marker survived a real commit and could authorize an
    unreviewed one for its TTL.

    Recovering `-C` from the raw string would mean a second, hand-rolled shell
    parser, which is the trap these guards exist to avoid. The fail-safe is breadth:
    this module's own cost model says an extra clear costs one redundant re-review
    while a survivor costs an unreviewed commit.
    """
    repo_b = _second_repo(tmp_path, "repo_b_overlong")  # the shell's worktree
    assert _mark(repo, home).returncode == 0  # review recorded for repo (= W)
    assert len(_markers(home)) == 1
    over_cap = "x" * (shell_parse.MAX_COMMAND_CHARS + 1024)
    _run_invalidate_at(
        f"git -C {repo} commit -m '{over_cap}'",
        run_from=repo_b,
        payload_cwd=repo_b,
        home=home,
    )
    assert _markers(home) == [], (
        "an over-length `git -C W commit` left a marker alive. The target is not "
        "recoverable from a bounded parse, so blind invalidation must clear broadly "
        "rather than clear only the shell-side candidates"
    )


def test_an_untokenizable_dash_C_commit_still_uses_its_recovered_segments(
    repo: Path, home: Path, tmp_path: Path
) -> None:
    """`untokenizable` does NOT truncate, so its segments must still be used.

    An apostrophe inside a trailing comment is valid shell that shlex cannot
    tokenize. The parse still resolves the complete `git -C W commit` argv — but an
    earlier version discarded the segments for ANY blind spot and fell back to
    `_STRICT_COMMIT` (`\\bgit\\s+commit\\b`), which requires adjacency and so misses
    the `-C` form entirely. Invalidation then exited and W's marker survived.

    This is the counterpart to the over-length test above: there the parse yields
    nothing and the answer is to clear broadly; here it yields an EXACT answer and
    the answer is to use it.
    """
    repo_b = _second_repo(tmp_path, "repo_b_untok")
    assert _mark(repo, home).returncode == 0
    assert len(_markers(home)) == 1
    cmd = f"git -C {repo} commit -m done # don" + chr(39) + "t"
    assert shell_parse.untokenizable(cmd), "fixture must genuinely defeat the tokenizer"
    assert not _STRICT_COMMIT_PAT.search(cmd), (
        "fixture must be a form the strict-adjacency fallback MISSES, or it proves nothing"
    )
    _run_invalidate_at(cmd, run_from=repo_b, payload_cwd=repo_b, home=home)
    assert _markers(home) == [], (
        "an untokenizable `git -C W commit` left W's marker alive — its recovered "
        "segments name the target exactly and were thrown away"
    )


def test_git_dash_C_no_stale_bypass_e2e(repo: Path, home: Path, tmp_path: Path) -> None:
    """End-to-end (both hooks): a reviewed `git -C W commit` is ALLOWED by the
    checker (resolves W via `-C`), the invalidator clears W's marker, and a NEW
    unreviewed `git -C W add && git -C W commit` chain must then BLOCK. Guards the
    exact bypass the invalidator asymmetry opened."""
    repo_b = _second_repo(tmp_path, "repo_b_e2e_gitC")  # shell worktree
    assert _mark(repo, home).returncode == 0
    # Checker allows the reviewed commit (resolves repo via -C).
    assert (
        _run_hook(
            f"git -C {repo} commit -m reviewed", repo_b, home, payload_cwd=str(repo_b)
        ).returncode
        == 0
    )
    # Invalidator clears repo's marker (same -C target).
    _run_invalidate_at(
        f"git -C {repo} commit -m reviewed", run_from=repo_b, payload_cwd=repo_b, home=home
    )
    assert _markers(home) == []
    # A new UNREVIEWED add+commit chain targeting repo must now BLOCK.
    res = _run_hook(
        f"git -C {repo} add -A && git -C {repo} commit -m unreviewed",
        repo_b,
        home,
        payload_cwd=str(repo_b),
    )
    assert res.returncode == 2, res.stderr


def test_decoy_multi_cd_clears_last_cd_worktree(repo: Path, home: Path, tmp_path: Path) -> None:
    """A decoy `cd A && … ; cd W && git commit` runs in W (bash applies cds in
    order; the shell ends in W, so the POST-execution payload cwd is W). The
    invalidator must clear W's marker — not A's (which the old leading-`cd` regex
    picked). Live-faithful: payload cwd == the post-execution dir (repo = W)."""
    repo_b = _second_repo(tmp_path, "repo_b_decoy")  # the decoy A
    assert _mark(repo, home).returncode == 0  # review for repo (= W)
    _run_invalidate_at(
        f"cd {repo_b} && true ; cd {repo} && git commit -m done",
        run_from=repo,
        payload_cwd=repo,
        home=home,
    )
    assert _markers(home) == [], "decoy multi-cd cleared the wrong (first-cd) worktree"


def test_cd_after_commit_over_clears_real_worktree(repo: Path, home: Path, tmp_path: Path) -> None:
    """`cd W && git commit && cd Z`: the commit ran in W but the POST-execution
    payload cwd is Z. The invalidator detects the `cd` AFTER the commit segment,
    treats the cwd as ambiguous, and over-clears the candidate set — so W's
    marker (recovered from the leading `cd W`) is still cleared."""
    repo_z = _second_repo(tmp_path, "repo_z_after")  # Z, where the shell ends
    assert _mark(repo, home).returncode == 0  # review for repo (= W)
    _run_invalidate_at(
        f"cd {repo} && git commit -m done && cd {repo_z}",
        run_from=repo_z,
        payload_cwd=repo_z,
        home=home,
    )
    assert _markers(home) == [], "cd-after-commit did not over-clear W's marker"


def test_decoy_plus_trailing_cd_over_clears_real_worktree(
    repo: Path, home: Path, tmp_path: Path
) -> None:
    """`cd A && … ; cd W && git commit && cd Z`: the trailing `cd Z` makes the
    post cwd (Z) miss the real commit dir W, AND the leading-`cd` regex picks A
    (also not W). The over-clear set must still reach W via the checker's own
    walk-based resolution — else W's marker survives and a later unreviewed
    add+commit chain there reuses the stale review (a bypass Codex flagged)."""
    repo_a = _second_repo(tmp_path, "repo_a_decoytrail")  # decoy A (leading cd)
    repo_z = _second_repo(tmp_path, "repo_z_decoytrail")  # Z (post cwd)
    assert _mark(repo, home).returncode == 0  # review for repo (= W, the real dir)
    _run_invalidate_at(
        f"cd {repo_a} && true ; cd {repo} && git commit -m done && cd {repo_z}",
        run_from=repo_z,
        payload_cwd=repo_z,
        home=home,
    )
    assert _markers(home) == [], "decoy+trailing-cd left W's marker uncleared (bypass)"


def test_leading_space_cd_plus_trailing_cd_over_clears(
    repo: Path, home: Path, tmp_path: Path
) -> None:
    """A LEADING SPACE before `cd W` defeats `_extract_working_dir`'s `^cd` anchor,
    and the trailing `cd Z` moves the post cwd off W — so only the checker's own
    walk (which strips segments) still lands on W. Regression for the reviewer's
    Blocker 3 leading-whitespace variant."""
    repo_z = _second_repo(tmp_path, "repo_z_lead")
    assert _mark(repo, home).returncode == 0  # review for repo (= W)
    _run_invalidate_at(
        f" cd {repo} && git commit -m done && cd {repo_z}",  # note leading space
        run_from=repo_z,
        payload_cwd=repo_z,
        home=home,
    )
    assert _markers(home) == [], "leading-space cd + trailing cd left W uncleared"


def test_compound_decoy_no_stale_bypass_e2e(repo: Path, home: Path, tmp_path: Path) -> None:
    """Full Blocker-3 E2E: a reviewed compound-decoy commit is ALLOWED by the
    checker against W, the invalidator clears W (via the walk candidate), and a
    later UNREVIEWED add+commit chain in W must then BLOCK — proving the stale
    marker no longer survives to authorize it."""
    repo_a = _second_repo(tmp_path, "repo_a_e2e")
    repo_z = _second_repo(tmp_path, "repo_z_e2e")
    assert _mark(repo, home).returncode == 0
    reviewed = f"cd {repo_a} && true ; cd {repo} && git commit -m ok && cd {repo_z}"
    # Checker (Pre) resolves W and allows the reviewed commit.
    assert _run_hook(reviewed, repo_a, home, payload_cwd=str(repo_a)).returncode == 0
    # Invalidator (Post, shell ended in Z) must still clear W.
    _run_invalidate_at(reviewed, run_from=repo_z, payload_cwd=repo_z, home=home)
    assert _markers(home) == []
    # A new unreviewed add+commit chain in W must BLOCK (no stale marker).
    res = _run_hook(
        f"cd {repo} && git add -A && git commit -m sneaky",
        repo_z,
        home,
        payload_cwd=str(repo_z),
    )
    assert res.returncode == 2, res.stderr


def test_invalidator_reads_payload_cwd_field_not_process_cwd(
    repo: Path, home: Path, tmp_path: Path
) -> None:
    """DEFENSIVE (not live-faithful): with process cwd and payload `cwd` forced
    apart, a bare `git commit` clears the PAYLOAD-cwd worktree. Pins the resolver
    to the documented payload field so a future refactor to process cwd (or a CC
    release that breaks the process==payload equality) is caught."""
    repo_b = _second_repo(tmp_path, "repo_b_field")  # process cwd (wrong worktree)
    assert _mark(repo, home).returncode == 0  # review for repo (payload cwd)
    _run_invalidate_at("git commit -m done", run_from=repo_b, payload_cwd=repo, home=home)
    assert _markers(home) == [], "invalidator keyed on process cwd, not payload cwd"


# ── Docs/config-only skip (Change 4) ─────────────────────────────────────
# A commit whose ENTIRE staged set is docs/config carries no code to review
# (adaptive-review "review level: None") → Rule 2 is skipped. Conservative
# fail-toward-review default: any code/unknown extension, an empty staged set, or
# an unreadable diff falls through to normal enforcement (never skipped). Rule 0
# (--no-verify) and Rule 1 (main) are checked BEFORE the skip and stay hard.


def _restage(repo: Path, paths_contents: dict[str, str]) -> None:
    """Clean the tree, then write the given files and stage EXACTLY them.

    A hard reset drops the fixture's staged (code) change so the staged set is
    only the files under test — a soft reset would leave that change in the
    working tree, and `git add -A` would re-stage it, polluting the set.
    """
    _git(repo, "reset", "--hard", "HEAD", "-q")
    for rel, content in paths_contents.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    _git(repo, "add", "-A")


def test_docs_only_commit_skips_enforcement(repo: Path, home: Path) -> None:
    """README.md + config/x.yaml with NO review marker → skipped (exit 0)."""
    _restage(repo, {"README.md": "# docs\n", "config/x.yaml": "a: 1\n"})
    res = _run_hook('git commit -m "docs"', repo, home)
    assert res.returncode == 0, res.stderr


def test_single_readme_skips(repo: Path, home: Path) -> None:
    _restage(repo, {"README.md": "# docs\n"})
    res = _run_hook('git commit -m "docs"', repo, home)
    assert res.returncode == 0, res.stderr


def test_extensionless_docs_basenames_skip(repo: Path, home: Path) -> None:
    """CHANGELOG / LICENSE / .gitignore basenames are on the allowlist."""
    _restage(repo, {"CHANGELOG": "v1\n", "LICENSE": "MIT\n", ".gitignore": "*.pyc\n"})
    res = _run_hook('git commit -m "chores"', repo, home)
    assert res.returncode == 0, res.stderr


def test_code_file_still_enforced(repo: Path, home: Path) -> None:
    """A .py in the staged set → NOT docs-only → Rule 2 still blocks."""
    _restage(repo, {"foo.py": "print(1)\n"})
    res = _run_hook('git commit -m "code"', repo, home)
    assert res.returncode == 2
    assert "without review" in res.stderr


def test_prompt_surface_only_commit_not_skipped(repo: Path, home: Path) -> None:
    """A prompt/agent surface (.claude/agents/*.md) is NOT docs-config, so a prompt-only
    commit does NOT take the pure-docs skip — it is substantial (behavior risk) and hits
    the depth gate."""
    _restage(repo, {".claude/agents/reviewer.md": "You are a reviewer.\n"})
    res = _run_hook('git commit -m "prompt"', repo, home)
    assert res.returncode == 2
    assert "review depth" in res.stderr.lower()


def test_user_caps_behavior_doc_only_commit_skips(repo: Path, home: Path) -> None:
    """User-sovereign CAPS docs (SOUL.md/USER.md) stay docs-config → a commit touching
    only them still takes the docs skip (the user editing their own behavior files is not
    gated)."""
    _restage(repo, {"SOUL.md": "# Who you are\nBe helpful.\n", "USER.md": "# User\nBrief.\n"})
    res = _run_hook('git commit -m "soul"', repo, home)
    assert res.returncode == 0, res.stderr


def test_commit_dash_am_of_unstaged_edit_is_gated(repo: Path, home: Path) -> None:
    """`git commit -am` stages tracked edits AT COMMIT TIME, so the hook-time index is
    empty. It must be treated as content-adding (require a valid marker) — not slip through
    as 'no staged changes'. Regression for the -a/-am (and pathspec/-i/-o/-p) bypass class
    that the old bare-`git add` check missed (Codex round-2 P2-A)."""
    _git(repo, "reset", "-q")  # unstage the fixture change → clean index, unstaged f.py edit
    res = _run_hook('git commit -am "x"', repo, home)
    assert res.returncode == 2
    assert "without review" in res.stderr


def test_mixed_docs_and_code_enforced(repo: Path, home: Path) -> None:
    """One code file among docs → the whole set is NOT docs-only → enforced."""
    _restage(repo, {"README.md": "# docs\n", "foo.py": "print(1)\n"})
    res = _run_hook('git commit -m "mixed"', repo, home)
    assert res.returncode == 2
    assert "without review" in res.stderr


def test_unknown_extension_enforced(repo: Path, home: Path) -> None:
    """An unrecognized extension is treated as code (fail toward review)."""
    _restage(repo, {"data.json": "{}\n"})
    res = _run_hook('git commit -m "json"', repo, home)
    assert res.returncode == 2
    assert "without review" in res.stderr


def test_empty_staged_set_falls_back_to_enforcement(repo: Path, home: Path) -> None:
    """A git-add-&&-commit chain stages nothing at hook time → NOT skipped →
    marker-based Rule 2 blocks when unreviewed (fallback, not a docs skip)."""
    _git(repo, "reset", "-q")  # nothing staged now
    (repo / "g.txt").write_text("new\n")  # a docs-ext file, but not yet staged
    res = _run_hook('git add -A && git commit -m "wip"', repo, home)
    assert res.returncode == 2
    assert "without review" in res.stderr


def test_docs_only_no_verify_still_blocked(repo: Path, home: Path) -> None:
    """Rule 0 precedes the docs skip — --no-verify on a docs-only commit blocks."""
    _restage(repo, {"README.md": "# docs\n"})
    res = _run_hook('git commit --no-verify -m "docs"', repo, home)
    assert res.returncode == 2
    assert "no-verify" in res.stderr


def test_docs_only_on_main_still_blocked(repo: Path, home: Path) -> None:
    """Rule 1 precedes the docs skip — a docs-only commit on main still blocks."""
    _git(repo, "checkout", "-q", "main")
    _restage(repo, {"README.md": "# docs\n"})
    res = _run_hook('git commit -m "docs"', repo, home)
    assert res.returncode == 2
    assert "main" in res.stderr.lower()


# ── SHOULD-FIX 4: .github/workflows/*.yml is executable CI config ─────────


def test_github_workflow_yaml_still_enforced(repo: Path, home: Path) -> None:
    """A workflow-only commit is NOT docs/config (arbitrary `run:` with repo
    secrets) → Rule 2 still fires even though the file is .yml."""
    _restage(repo, {".github/workflows/ci.yml": "on: push\njobs: {}\n"})
    res = _run_hook('git commit -m "ci"', repo, home)
    assert res.returncode == 2
    assert "without review" in res.stderr


def test_workflow_plus_docs_still_enforced(repo: Path, home: Path) -> None:
    """One workflow file among docs → the set is not all-docs → enforced."""
    _restage(repo, {"README.md": "# d\n", ".github/workflows/ci.yml": "on: push\n"})
    res = _run_hook('git commit -m "mix"', repo, home)
    assert res.returncode == 2


def test_nonworkflow_yaml_still_skips(repo: Path, home: Path) -> None:
    """A legit config .yaml (not under .github/) still skips review."""
    _restage(repo, {"config/recon_watchlist.yaml": "watch: []\n"})
    res = _run_hook('git commit -m "cfg"', repo, home)
    assert res.returncode == 0, res.stderr


# ── BLOCKER 2: decoy-cd cannot point the docs skip at the wrong repo ───────


def _docs_only_repo(tmp_path: Path, name: str) -> Path:
    """A throwaway repo on a feature branch whose ENTIRE staged set is docs."""
    r = tmp_path / name
    r.mkdir()
    _git(r, "-c", "init.defaultBranch=main", "init", "-q")
    _git(r, "config", "user.email", "t@e.st")
    _git(r, "config", "user.name", "tester")
    (r / "seed.py").write_text("x = 1\n")
    _git(r, "add", "-A")
    _git(r, "commit", "-qm", "base")
    _git(r, "checkout", "-q", "-b", "feature/docs")
    (r / "README.md").write_text("# only docs staged\n")
    _git(r, "add", "-A")
    return r


def test_decoy_cd_docs_skip_uses_real_wt(repo: Path, home: Path, tmp_path: Path) -> None:
    """`cd <docs-repo> && true; cd <real-wt> && git commit` must inspect the REAL
    wt (code staged, no marker) → enforced. The old first-cd resolver would have
    read the decoy docs repo's staged set and skipped review for real code."""
    decoy = _docs_only_repo(tmp_path, "decoy_docs")
    cmd = f"cd {decoy} && true; cd {repo} && git commit -m x"
    res = _run_hook(cmd, repo, home)
    assert res.returncode == 2
    assert "without review" in res.stderr


def test_ambiguous_cd_before_commit_enforced(repo: Path, home: Path) -> None:
    """A cd into a variable before the commit ⇒ UNKNOWN cwd ⇒ fail closed (Rule 1
    blocks; the docs skip is never reached)."""
    res = _run_hook("cd $WT && git commit -m x", repo, home)
    assert res.returncode == 2


# ── P1-D: staged index at hook time ≠ what the command commits ────────────


def test_commit_dash_a_with_docs_staged_enforced(repo: Path, home: Path) -> None:
    """`git commit -a` stages tracked code the --cached snapshot doesn't show yet
    → NOT a pure commit → the docs-only skip must NOT fire."""
    _restage(repo, {"README.md": "# docs\n"})
    (repo / "f.py").write_text("changed = 3\n")  # tracked, unstaged code change
    res = _run_hook('git commit -a -m "x"', repo, home)
    assert res.returncode == 2
    assert "without review" in res.stderr


def test_commit_pathspec_with_docs_staged_enforced(repo: Path, home: Path) -> None:
    """`git commit -m x app.py` selects a pathspec → not pure → not skipped."""
    _restage(repo, {"README.md": "# docs\n"})
    res = _run_hook('git commit -m "x" app.py', repo, home)
    assert res.returncode == 2
    assert "without review" in res.stderr


def test_add_then_commit_chain_with_docs_staged_enforced(repo: Path, home: Path) -> None:
    """`git add app.py && git commit` stages code in a prior segment → not pure."""
    _restage(repo, {"README.md": "# docs\n"})
    (repo / "app.py").write_text("y = 2\n")
    res = _run_hook('git add app.py && git commit -m "x"', repo, home)
    assert res.returncode == 2
    assert "without review" in res.stderr


def test_bare_docs_commit_still_skips_after_p1d(repo: Path, home: Path) -> None:
    """Control: a genuinely pure bare docs commit still skips."""
    _restage(repo, {"README.md": "# docs\n"})
    res = _run_hook('git commit -m "docs"', repo, home)
    assert res.returncode == 0, res.stderr


# ── P2-E: renames surface both source and destination ────────────────────


def test_rename_from_code_to_docs_enforced(repo: Path, home: Path) -> None:
    """A staged rename `foo.py → README.md` shows only README under --name-only,
    but the SOURCE is code → must enforce (uses --name-status -M, both sides)."""
    _git(repo, "reset", "--hard", "HEAD", "-q")
    (repo / "foo.py").write_text("x = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "add foo")
    _git(repo, "mv", "foo.py", "README.md")  # staged rename foo.py → README.md
    res = _run_hook('git commit -m "rename"', repo, home)
    assert res.returncode == 2
    assert "without review" in res.stderr


def test_rename_docs_to_docs_still_skips(repo: Path, home: Path) -> None:
    """A docs→docs rename (both sides docs) still skips."""
    _git(repo, "reset", "--hard", "HEAD", "-q")
    (repo / "NOTES.md").write_text("# notes\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "add notes")
    _git(repo, "mv", "NOTES.md", "README.md")
    res = _run_hook('git commit -m "rename docs"', repo, home)
    assert res.returncode == 0, res.stderr


# ── P1-A: relative cd resolved against the payload cwd (commit) ────────────


def test_relative_cd_commit_to_sibling_main_blocked(repo: Path, home: Path, tmp_path: Path) -> None:
    """`cd ../main && git commit` from a feature-wt payload cwd resolves to the
    sibling main tree → Rule 1 blocks (relative path resolved against the cwd)."""
    trees = tmp_path / "trees"
    feature = trees / "feature"
    main = trees / "main"
    for d, br in ((feature, "feature/x"), (main, "main")):
        d.mkdir(parents=True)
        _git(d, "-c", "init.defaultBranch=main", "init", "-q")
        _git(d, "config", "user.email", "t@e.st")
        _git(d, "config", "user.name", "tester")
        (d / "seed.py").write_text("x = 1\n")
        _git(d, "add", "-A")
        _git(d, "commit", "-qm", "base")
        if br != "main":
            _git(d, "checkout", "-q", "-b", br)
    res = _run_hook("cd ../main && git commit -m x", feature, home, payload_cwd=str(feature))
    assert res.returncode == 2
    assert "main" in res.stderr.lower()


# ── `git -C` / `git -c` commit forms reach the gate (d21db5ea, honest-use half) ──
# The cheap early-out used to key on a rigid `\bgit\s+commit\b`, which does NOT
# match `git -C <dir> commit` or `git -c k=v commit` (global options sit between
# "git" and "commit"), so BOTH hooks exited early and those commit forms skipped
# the ENTIRE gate — review (Rule 2), --no-verify (Rule 0), and direct-to-main
# (Rule 1). Broadened to the "commit" token; `analyze()` remains the precise
# filter. These pin every rule for the `git -C`/`git -c` forms.


def _main_repo(tmp_path: Path, name: str) -> Path:
    """A git repo left ON `main` with a staged change (for Rule 1 via `-C`)."""
    r = tmp_path / name
    r.mkdir()
    _git(r, "-c", "init.defaultBranch=main", "init", "-q")
    _git(r, "config", "user.email", "t@e.st")
    _git(r, "config", "user.name", "tester")
    (r / "h.py").write_text("base = 1\n")
    _git(r, "add", "-A")
    _git(r, "commit", "-qm", "base")
    (r / "h.py").write_text("base = 2\n")
    _git(r, "add", "-A")
    return r


def test_git_dash_C_commit_blocked_without_review(repo: Path, home: Path) -> None:
    """`git -C W commit` on unreviewed code is BLOCKED (Rule 2) — previously it
    slipped past the early-out and was allowed unconditionally."""
    res = _run_hook(f"git -C {repo} commit -m x", repo, home, payload_cwd=str(repo))
    assert res.returncode == 2, res.stderr
    assert "without review" in res.stderr


def test_git_dash_c_config_commit_blocked_without_review(repo: Path, home: Path) -> None:
    """`git -c k=v commit` on unreviewed code is BLOCKED (Rule 2)."""
    res = _run_hook("git -c commit.gpgsign=false commit -m x", repo, home, payload_cwd=str(repo))
    assert res.returncode == 2, res.stderr
    assert "without review" in res.stderr


def test_git_dash_C_commit_allowed_after_marking(repo: Path, home: Path) -> None:
    """A reviewed `git -C W commit` passes the gate."""
    assert _mark(repo, home).returncode == 0
    res = _run_hook(f"git -C {repo} commit -m ok", repo, home, payload_cwd=str(repo))
    assert res.returncode == 0, res.stderr


def test_git_dash_C_override_allows(repo: Path, home: Path) -> None:
    """A trailing `# review-override` bypasses Rule 2 on a `git -C` commit."""
    res = _run_hook(
        f"git -C {repo} commit -m x  # review-override", repo, home, payload_cwd=str(repo)
    )
    assert res.returncode == 0, res.stderr


def test_git_dash_C_no_verify_still_blocked(repo: Path, home: Path) -> None:
    """`git -C W commit --no-verify` is BLOCKED by Rule 0 (which previously the
    early-out let slip). Reviewed or not, --no-verify is never allowed."""
    assert _mark(repo, home).returncode == 0  # even reviewed, --no-verify is denied
    res = _run_hook(f"git -C {repo} commit -m x --no-verify", repo, home, payload_cwd=str(repo))
    assert res.returncode == 2, res.stderr
    assert "no-verify" in res.stderr.lower()


def test_git_dash_C_to_main_blocked(repo: Path, home: Path, tmp_path: Path) -> None:
    """`git -C <main-tree> commit` is BLOCKED by Rule 1 even when the shell sits
    in a feature worktree — the `-C` target's branch decides."""
    main = _main_repo(tmp_path, "maintree")
    assert _mark(main, home).returncode == 0  # reviewed, to isolate Rule 1 from Rule 2
    res = _run_hook(f"git -C {main} commit -m x", repo, home, payload_cwd=str(repo))
    assert res.returncode == 2, res.stderr
    assert "main" in res.stderr.lower()


def test_commit_dash_C_reuse_message_is_not_a_worktree(repo: Path, home: Path) -> None:
    """`git commit -C HEAD` reuses HEAD's message — the `-C` is the commit's own
    flag, NOT a `git -C <dir>` redirect. It must resolve the SHELL's worktree
    (here `repo`), so an unreviewed one still BLOCKS (Rule 2) and a reviewed one
    passes — not resolve a bogus `<cwd>/HEAD` dir. Regression for the Codex P1."""
    res = _run_hook("git commit -C HEAD", repo, home, payload_cwd=str(repo))
    assert res.returncode == 2, res.stderr  # unreviewed → still gated in `repo`
    assert "without review" in res.stderr
    assert _mark(repo, home).returncode == 0
    res_ok = _run_hook("git commit -C HEAD", repo, home, payload_cwd=str(repo))
    assert res_ok.returncode == 0, res_ok.stderr  # reviewed `repo` → allowed


def test_invalidate_commit_dash_C_reuse_clears_shell_worktree(repo: Path, home: Path) -> None:
    """The invalidator must clear the SHELL's worktree marker for
    `git commit -C HEAD`, not a bogus `<cwd>/HEAD` (which would leave the real
    marker stale). Pairs with the checker regression above."""
    assert _mark(repo, home).returncode == 0
    _run_invalidate_at("git commit -C HEAD", run_from=repo, payload_cwd=repo, home=home)
    assert _markers(home) == [], "`git commit -C HEAD` did not clear the real marker"


def test_commit_pattern_matches_git_dash_c_and_dash_C() -> None:
    """Drift guard: BOTH hooks' `_COMMIT_PATTERN` must detect `git -C`/`git -c`
    commit forms (and not regress to the rigid `git commit` adjacency), and the
    two patterns must stay identical so the pair detects the same commit set."""
    import importlib.util

    def _pattern(mod_name: str):
        spec = importlib.util.spec_from_file_location(
            mod_name, str(_REPO_ROOT / "scripts" / f"{mod_name}.py")
        )
        mod = importlib.util.module_from_spec(spec)
        # scripts/ and scripts/hooks/ on path for the modules' own imports
        sys.path.insert(0, str(_REPO_ROOT / "scripts"))
        sys.path.insert(0, str(_REPO_ROOT / "scripts" / "hooks"))
        spec.loader.exec_module(mod)
        return mod._COMMIT_PATTERN

    checker_pat = _pattern("review_enforcement_commit")
    invalidate_pat = _pattern("review_invalidate_on_commit")
    forms = [
        "git commit -m x",
        "git -C /some/wt commit -m x",
        "git -c commit.gpgsign=false commit -m x",
        "cd /wt && git commit -m x",
    ]
    for f in forms:
        assert checker_pat.search(f), f"checker pattern missed: {f}"
        assert invalidate_pat.search(f), f"invalidator pattern missed: {f}"
    assert checker_pat.pattern == invalidate_pat.pattern, "hook patterns drifted apart"


# ── Codex PR-#1371 findings (P1 + three P2s) ─────────────────────────────────


def test_identical_raw_chained_commit_on_main_blocks(
    repo: Path, home: Path, tmp_path: Path
) -> None:
    # Codex P1: two commit segments with IDENTICAL raw text — a raw-equality
    # break resolved BOTH to the first segment's cwd, so the second commit (on
    # main) inherited the feature worktree's cwd and bypassed Rule 1 AND the
    # different-dirs check. Occurrence-index matching must catch it.
    main_repo = _mainrepo(tmp_path)
    _mark(repo, home)
    res = _run_hook(
        f"cd {repo} && git commit -m same; cd {main_repo} && git commit -m same",
        repo,
        home,
    )
    assert res.returncode == 2, res.stdout + res.stderr
    assert "Direct commits to main" in res.stderr


def test_identical_raw_chained_different_dirs_block(repo: Path, home: Path, tmp_path: Path) -> None:
    # Same P1 class, both dirs non-main: identical raws must not blind the
    # structural different-dirs deny either.
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "-c", "init.defaultBranch=main", "init", "-q")
    _git(other, "config", "user.email", "t@e.st")
    _git(other, "config", "user.name", "tester")
    (other / "f.py").write_text("base = 1\n")
    _git(other, "add", "-A")
    _git(other, "commit", "-qm", "base")
    _git(other, "checkout", "-q", "-b", "feature/y")
    (other / "f.py").write_text("base = 2\n")
    _git(other, "add", "-A")
    _mark(repo, home)
    res = _run_hook(
        f"cd {repo} && git commit -m same; cd {other} && git commit -m same",
        repo,
        home,
    )
    assert res.returncode == 2, res.stdout + res.stderr
    assert "DIFFERENT worktrees" in res.stderr


def test_cdpath_dot_prefixed_relative_cd_allows(repo: Path, home: Path, tmp_path: Path) -> None:
    # Codex P2: POSIX cd (verified vs bash 5.2) skips the CDPATH search when the
    # first pathname component is dot or dot-dot — `cd ./sub` is deterministic
    # even under CDPATH and must not be denied.
    sub = repo / "sub"
    sub.mkdir()
    _mark(repo, home)
    body = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "cd ./sub && git commit -m wip"},
        "session_id": "test",
        "cwd": str(repo),
    }
    env = {**os.environ, "HOME": str(home), "CDPATH": str(tmp_path)}
    res = subprocess.run(
        [sys.executable, str(_HOOK)],
        input=json.dumps(body),
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode == 0, res.stdout + res.stderr


def test_double_quoted_backslash_before_ordinary_char_allows(home: Path, tmp_path: Path) -> None:
    # Codex P2: bash consumes a backslash in double quotes ONLY before $ ` " \
    # or newline (verified vs bash 5.2) — a quoted literal pathname containing a
    # backslash before an ordinary char must not be denied.
    weird = tmp_path / "repo\\q"  # a real dir whose name contains a backslash
    weird.mkdir()
    _git(weird, "-c", "init.defaultBranch=main", "init", "-q")
    _git(weird, "config", "user.email", "t@e.st")
    _git(weird, "config", "user.name", "tester")
    (weird / "f.py").write_text("base = 1\n")
    _git(weird, "add", "-A")
    _git(weird, "commit", "-qm", "base")
    _git(weird, "checkout", "-q", "-b", "feature/bs")
    (weird / "f.py").write_text("base = 2\n")
    _git(weird, "add", "-A")
    _mark(weird, home)
    res = _run_hook(f'cd "{weird}" && git commit -m wip', weird, home)
    assert res.returncode == 0, res.stdout + res.stderr


def test_diff_hash_stable_across_terminal_widths(repo: Path, tmp_path: Path) -> None:
    # get_current_diff_hash hashes `git diff --cached --stat`, whose path
    # truncation follows COLUMNS (honored even without a tty). The mark is
    # written from one process and checked from the hook process — with
    # different terminal widths, a LONG staged path hashed differently and the
    # gate intermittently denied a freshly-marked commit (measured 2026-08-11).
    # The subprocess env pins COLUMNS, so the hash must be width-independent.
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "review_state_widths", _REPO_ROOT / "scripts" / "review_state.py"
    )
    rs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rs)

    long_name = "a_deliberately_long_test_module_name_that_git_stat_truncates_at_80_cols.py"
    (repo / long_name).write_text("x = 1\n")
    _git(repo, "add", long_name)

    hashes = set()
    for cols in (None, "80", "120", "200"):
        env_patch = dict(os.environ)
        if cols is None:
            env_patch.pop("COLUMNS", None)
        else:
            env_patch["COLUMNS"] = cols
        old = os.environ.copy()
        os.environ.clear()
        os.environ.update(env_patch)
        try:
            hashes.add(rs.get_current_diff_hash(cwd=str(repo)))
        finally:
            os.environ.clear()
            os.environ.update(old)
    assert len(hashes) == 1, f"diff hash varies with terminal width: {hashes}"


def test_symlink_alias_same_dir_chain_passes(repo: Path, home: Path, tmp_path: Path) -> None:
    # Codex P2: the same worktree addressed via its real path and a symlink
    # alias is ONE dir (one marker, one index) — filesystem identity, not
    # string equality, decides the different-dirs deny.
    alias = tmp_path / "alias"
    alias.symlink_to(repo, target_is_directory=True)
    _mark(repo, home)
    res = _run_hook(
        f"cd {repo} && git commit -m a && git -C {alias} commit --amend -m b",
        repo,
        home,
    )
    assert res.returncode == 0, res.stdout + res.stderr


# ── Codex PR-#1371 re-review (2 P1s + P2): branch/content-binding + worktree id ──


def test_switch_to_main_before_commit_blocks(repo: Path, home: Path) -> None:
    # P1: a `git switch main` before a commit lands it on main, but the hook reads
    # the branch once (pre-switch). A switch-to-main before a commit → block.
    _mark(repo, home)
    res = _run_hook(
        f"cd {repo} && git commit -m ok && git switch main && git commit --allow-empty -m x",
        repo,
        home,
    )
    assert res.returncode == 2, res.stdout + res.stderr
    assert "switches branches" in res.stderr


def test_single_switch_to_main_then_commit_blocks(repo: Path, home: Path) -> None:
    _mark(repo, home)
    res = _run_hook(f"cd {repo} && git switch main && git commit -m x", repo, home)
    assert res.returncode == 2, res.stdout + res.stderr
    assert "switches branches" in res.stderr


def test_switch_to_variable_branch_before_commit_blocks(repo: Path, home: Path) -> None:
    _mark(repo, home)
    res = _run_hook(f'cd {repo} && git switch "$BR" && git commit -m x', repo, home)
    assert res.returncode == 2, res.stdout + res.stderr
    assert "switches branches" in res.stderr


def test_attached_short_branch_create_to_main_blocks(repo: Path, home: Path) -> None:
    # Codex P1 (round 3): the branch-create value ATTACHED to the short flag
    # (`git checkout -Bmain` / `git switch -Cmain`) — a bare-token check skipped it,
    # letting HEAD reach main. Verified vs real git: `checkout -Bmain` lands on main.
    _mark(repo, home)
    res = _run_hook(
        f"cd {repo} && git checkout -Bmain && git commit --allow-empty -m bypass",
        repo,
        home,
    )
    assert res.returncode == 2, res.stdout + res.stderr
    assert "switches branches" in res.stderr


def test_clustered_short_branch_create_to_main_blocks(repo: Path, home: Path) -> None:
    # A boolean short flag clustered before the create flag: `-qB main` → -q + -B main.
    _mark(repo, home)
    res = _run_hook(
        f"cd {repo} && git checkout -qB main && git commit --allow-empty -m x", repo, home
    )
    assert res.returncode == 2, res.stdout + res.stderr
    assert "switches branches" in res.stderr


def test_long_force_create_to_main_blocks(repo: Path, home: Path) -> None:
    _mark(repo, home)
    res = _run_hook(
        f"cd {repo} && git switch --force-create=main && git commit --allow-empty -m x",
        repo,
        home,
    )
    assert res.returncode == 2, res.stdout + res.stderr
    assert "switches branches" in res.stderr


@pytest.mark.parametrize(
    "switch",
    [
        "git switch -- feature/other",
        "git switch --detach HEAD",
        "git switch",
    ],
)
def test_every_switch_form_before_commit_requires_separate_command(
    repo: Path, home: Path, switch: str
) -> None:
    _mark(repo, home)
    res = _run_hook(f"cd {repo} && {switch} && git commit --amend --no-edit", repo, home)
    assert res.returncode == 2, res.stdout + res.stderr
    assert "separate commands" in res.stderr.lower()


def test_attached_short_branch_create_before_commit_blocks(repo: Path, home: Path) -> None:
    # The review budget belongs to the branch the commit lands on. The hook sees
    # only pre-command state, so even a literal feature target must be separate.
    _mark(repo, home)
    res = _run_hook(
        f"cd {repo} && git switch -cfeature/x && git commit --amend --no-edit", repo, home
    )
    assert res.returncode == 2, res.stdout + res.stderr
    assert "separate commands" in res.stderr.lower()


def test_create_branch_then_commit_requires_separate_commands(repo: Path, home: Path) -> None:
    _mark(repo, home)
    res = _run_hook(
        f"cd {repo} && git checkout -b feature/new && git commit --amend --no-edit",
        repo,
        home,
    )
    assert res.returncode == 2, res.stdout + res.stderr
    assert "separate commands" in res.stderr.lower()


def test_checkout_file_restore_then_commit_allowed(repo: Path, home: Path) -> None:
    # `git checkout HEAD -- <file>` restores a file; HEAD is not moved, so it must
    # not trip the branch-mutation guard (the checkout branch-vs-path ambiguity).
    (repo / "other.txt").write_text("v1\n")
    _git(repo, "add", "other.txt")
    _git(repo, "commit", "-qm", "add other")
    (repo / "other.txt").write_text("v2-uncommitted\n")
    _mark(repo, home)
    res = _run_hook(f"cd {repo} && git checkout HEAD -- other.txt && git commit -m wip", repo, home)
    assert res.returncode == 0, res.stdout + res.stderr


def test_staging_between_commits_blocks(repo: Path, home: Path) -> None:
    # P1: a chain that stages new content between commits records unreviewed content
    # in the 2nd commit under the 1st's marker (git add between → git-between-commits).
    _mark(repo, home)
    res = _run_hook(
        f"cd {repo} && git commit -m reviewed && echo x > n.py && git add n.py && "
        f"git commit -m unseen",
        repo,
        home,
    )
    assert res.returncode == 2, res.stdout + res.stderr
    assert "cannot bind to the reviewed diff" in res.stderr


def test_dash_am_second_commit_blocks(repo: Path, home: Path) -> None:
    # BLOCKER-1 (architect): the 2nd commit stages its OWN content with -a. No `git
    # add` segment exists to catch, but the impure-later-commit allowlist check does.
    (repo / "tracked.py").write_text("v = 1\n")
    _git(repo, "add", "tracked.py")
    _git(repo, "commit", "-qm", "add tracked")
    (repo / "f.py").write_text("base = 9\n")
    _git(repo, "add", "-A")
    _mark(repo, home)
    res = _run_hook(
        f"cd {repo} && git commit -m reviewed && echo x >> tracked.py && git commit -am quick",
        repo,
        home,
    )
    assert res.returncode == 2, res.stdout + res.stderr
    assert "pure" in res.stderr


def test_stash_pop_between_commits_blocks(repo: Path, home: Path) -> None:
    # SHOULD-FIX-2 (architect): `git stash pop` re-stages the index and would bypass a
    # staging BLOCKLIST — the allowlist blocks it as a non-commit git segment between.
    _mark(repo, home)
    res = _run_hook(
        f"cd {repo} && git commit -m a && git stash pop && git commit --amend --no-edit",
        repo,
        home,
    )
    assert res.returncode == 2, res.stdout + res.stderr
    assert "another git command runs between" in res.stderr


def test_non_git_command_between_amends_allowed(repo: Path, home: Path) -> None:
    # A non-git command (a build/echo step) between a commit and a pure --amend is
    # safe — a pure --amend never stages unstaged working-tree edits.
    _mark(repo, home)
    res = _run_hook(
        f"cd {repo} && git commit -m wip && echo built && git commit --amend --no-edit",
        repo,
        home,
    )
    assert res.returncode == 0, res.stdout + res.stderr


def test_amend_with_no_intervening_staging_allowed(repo: Path, home: Path) -> None:
    # `git commit && git commit --amend` (nothing staged between) is content-
    # preserving and must stay allowed.
    _mark(repo, home)
    res = _run_hook(f"cd {repo} && git commit -m wip && git commit --amend -m better", repo, home)
    assert res.returncode == 0, res.stdout + res.stderr


def test_add_before_single_commit_still_allowed(repo: Path, home: Path) -> None:
    # A staging op BEFORE the (single) commit is the normal add-then-commit path.
    _git(repo, "reset", "-q")
    (repo / "g.py").write_text("g = 1\n")
    _mark(repo, home)
    res = _run_hook(f"cd {repo} && git add -A && git commit -m wip", repo, home)
    assert res.returncode == 0, res.stdout + res.stderr


def test_same_worktree_different_subdir_chain_allowed(repo: Path, home: Path) -> None:
    # P2: two commits addressed from DIFFERENT SUBDIRECTORIES of the SAME worktree
    # share one index+marker — worktree-identity compare must not false-block them.
    sub = repo / "pkg"
    sub.mkdir()
    (sub / "keep.txt").write_text("k\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "seed subdir")
    (repo / "f.py").write_text("base = 3\n")
    _git(repo, "add", "-A")
    _mark(repo, home)
    res = _run_hook(
        f"cd {repo} && git commit -m a && cd {sub} && git commit --amend --no-edit",
        repo,
        home,
    )
    assert res.returncode == 0, res.stdout + res.stderr


# ─── merge hint on the DEPTH denial ──────────────────────────────────────────
#
# _merge_note was appended to the cap / mode-switch / escalation-ack / audit-ack
# denials but NOT to the depth denial, so a commit that was only a merge hit the
# depth gate with no indication a merge was in flight and no route through it.
# Observed live: a session pulling main into a PR branch aborted the merge rather
# than use an ack whose stated purpose (a format mismatch) did not fit.


def _begin_merge(repo: Path) -> None:
    """Simulate a merge in flight the way git does — a sentinel in .git."""
    (repo / ".git" / "MERGE_HEAD").write_text("0" * 40 + "\n")


def test_depth_denial_carries_the_merge_hint(repo: Path, home: Path) -> None:
    _restage(repo, {".claude/agents/reviewer.md": "You are a reviewer.\n"})
    _begin_merge(repo)
    res = _run_hook('git commit -m "merge main"', repo, home)
    assert res.returncode == 2
    assert "review depth" in res.stderr.lower()
    assert "git integration sentinel is present" in res.stderr


def test_depth_hint_describes_the_DEPTH_failure_not_the_round_counter(
    repo: Path, home: Path
) -> None:
    """The two gates are misled by a merge differently — the counter sees another
    round, the depth gate sees a large authored change. A reader handed the wrong
    explanation goes looking for the wrong thing."""
    _restage(repo, {".claude/agents/reviewer.md": "You are a reviewer.\n"})
    _begin_merge(repo)
    res = _run_hook('git commit -m "merge main"', repo, home)
    assert "counts toward substantiality" in res.stderr
    assert "round counter" not in res.stderr, "that is the OTHER gate's explanation"


def test_depth_hint_names_both_classification_sources(repo: Path, home: Path) -> None:
    """Rule 2.5 does NOT always classify the staged diff: when the commit may add
    content beyond the index (`-am`, a pathspec) it uses the RECORDED marker level
    instead (review_enforcement_commit.py, the `if commit_may_add_content:` branch).
    A merge committed that way would read a note claiming a source the gate did not
    use, and go looking at the wrong artifact."""
    _restage(repo, {".claude/agents/reviewer.md": "You are a reviewer.\n"})
    _begin_merge(repo)
    res = _run_hook('git commit -m "merge main"', repo, home)
    assert "staged diff" in res.stderr
    assert "recorded marker level" in res.stderr


def test_depth_hint_does_not_call_a_local_delta_somebody_elses_work(repo: Path, home: Path) -> None:
    """The detector fires on FIVE sequencer states, only one of which implies an
    already-reviewed upstream merge. A cherry-pick, a revert, and any conflict
    resolution stage code the author wrote or chose. The note must not tell that
    reader the audit belongs to somebody else — that would launder unreviewed
    code through an ack the gate logs as honest."""
    _restage(repo, {".claude/agents/reviewer.md": "You are a reviewer.\n"})
    (repo / ".git" / "CHERRY_PICK_HEAD").write_text("0" * 40 + "\n")
    res = _run_hook('git commit -m "cherry-pick"', repo, home)
    assert res.returncode == 2
    assert "git integration sentinel is present" in res.stderr
    assert "cherry-pick" in res.stderr
    assert "conflict resolution" in res.stderr
    assert "NOT an exemption" in res.stderr


def test_depth_hint_names_every_sigil_the_advertised_route_needs(repo: Path, home: Path) -> None:
    """MEASURED before the fix: `# depth-ack` alone cleared Rule 2.5 and was then
    blocked by the review-current gate (rc=2), so the note advertised a route that
    dead-ends one step later. The note must name the whole route, and the route it
    names must actually complete."""
    _restage(repo, {".claude/agents/reviewer.md": "You are a reviewer.\n"})
    _begin_merge(repo)
    res = _run_hook('git commit -m "merge main"', repo, home)
    assert "# depth-ack review-override" in res.stderr

    # The advertised route completes end-to-end.
    _restage(repo, {".claude/agents/reviewer.md": "You are a reviewer.\n"})
    _begin_merge(repo)
    done = _run_hook('git commit -m "merge main"  # depth-ack review-override', repo, home)
    assert done.returncode == 0, done.stdout + done.stderr


def test_no_merge_hint_when_no_merge_in_flight(repo: Path, home: Path) -> None:
    _restage(repo, {".claude/agents/reviewer.md": "You are a reviewer.\n"})
    res = _run_hook('git commit -m "prompt"', repo, home)
    assert res.returncode == 2
    assert "git integration sentinel is present" not in res.stderr


def test_merge_sentinel_does_not_become_an_exemption(repo: Path, home: Path) -> None:
    """THE SECURITY PROPERTY. .git/MERGE_HEAD is unauthenticated — anyone with
    shell access can `echo x > .git/MERGE_HEAD`. The hint tells the author what
    the gate can see; it must never decide the verdict. A forged sentinel already
    froze the round counter across three defect rounds once, which is why this is
    advisory text only and why adding a second caller must not change that."""
    _restage(repo, {".claude/agents/reviewer.md": "You are a reviewer.\n"})
    _begin_merge(repo)
    res = _run_hook('git commit -m "merge main"', repo, home)
    assert res.returncode == 2, "a forged merge sentinel must NOT allow the commit"
    assert "BLOCKED" in res.stderr


# ─── round-2: the note's own claims about the route ──────────────────────────


def test_depth_hint_does_not_prescribe_the_second_sigil_unconditionally(
    repo: Path, home: Path
) -> None:
    """`review-override` is needed only when the review-current gate ACTUALLY
    fires. A merge usually leaves the marker stale, but not if the author
    re-marked afterwards: with a CURRENT-but-non-adversarial marker, Rule 2.5
    still denies while Rule 2 is satisfied, so `# depth-ack` alone succeeds.

    MEASURED in that state before this wording: rc=0 for depth-ack alone, while
    the note said BOTH sigils were required. Prescribing `review-override` there
    is not merely redundant — it records findings as accepted when there were
    none, in a log that is meant to be evidence.
    """
    _restage(repo, {".claude/agents/reviewer.md": "You are a reviewer.\n"})
    _begin_merge(repo)
    _mark(repo, home)  # current marker, but not an adversarial audit

    denied = _run_hook('git commit -m "merge main"', repo, home)
    assert denied.returncode == 2
    assert "review depth" in denied.stderr.lower()
    assert "ONLY once that gate actually fires" in denied.stderr

    # ...and in this state the single sigil really is enough.
    allowed = _run_hook('git commit -m "merge main"  # depth-ack', repo, home)
    assert allowed.returncode == 0, allowed.stdout + allowed.stderr


def test_depth_hint_says_sigils_bind_per_commit_segment(
    repo: Path, home: Path
) -> None:
    """`has_trailing_override` binds a comment to the segment it terminates, and
    the depth check requires the sigil on EVERY commit segment
    (`all(... for s in commit_segs)`). So "one trailing comment" is right for a
    single commit and wrong for the supported chained shape
    (`git commit … && git commit --amend …`), where it binds only the last.

    MEASURED: chained with one trailing comment -> rc=2.  A comment ends at the
    physical line, so ``&&`` cannot follow one, which means the only way to put
    a sigil on every segment of a chain is a NEWLINE between them — and a
    newline is not ``&&``.  The note therefore prescribes separate commands
    rather than that multi-line shape, and this test holds it to that: the
    multi-line form is exercised here only to show what it costs, never as the
    advertised route.
    """
    _restage(repo, {".claude/agents/reviewer.md": "You are a reviewer.\n"})
    _begin_merge(repo)
    res = _run_hook('git commit -m "merge main"', repo, home)
    assert "PER COMMIT SEGMENT" in res.stderr
    assert "binds only the" in res.stderr

    chained = (
        'git commit -m "merge main" && '
        "git commit --amend --no-edit  # depth-ack review-override"
    )
    assert _run_hook(chained, repo, home).returncode == 2, (
        "one trailing comment on a chain must NOT clear the gate"
    )

    # SEPARATE COMMANDS are the route the note prescribes, and each clears the
    # gate on its own.  Nothing about one invocation can leave the other
    # half-done, which is the whole reason this is what gets advertised.
    assert (
        _run_hook('git commit -m "merge main"  # depth-ack review-override', repo, home).returncode
        == 0
    ), "a single commit carrying the sigil must clear the gate"
    assert (
        _run_hook("git commit --amend --no-edit  # depth-ack review-override", repo, home).returncode
        == 0
    ), "the amend, run as its own command, must clear the gate too"

    # And the note must NOT send anyone down the multi-line road.  The parser
    # accepts that shape — the hazard is in bash, not in the hook — so the
    # guard here is on what the message ADVERTISES.
    # POSITIVE assertions, because a denylist cannot tell PRESCRIBING a shape
    # from WARNING about it — the note has to name the multi-line form in order
    # to steer the reader off it, and a bare "multi-line" ban fired on exactly
    # that sentence.
    assert "OWN command" in res.stderr, (
        "the note no longer tells the reader to run each commit separately"
    )
    assert "Do not reach for a multi-line command" in res.stderr, (
        "the note no longer steers the reader away from the multi-line form"
    )
    assert "a newline is not `&&`" in res.stderr, (
        "the note names the shape but not the reason it is unsafe — without the "
        "short-circuit point a reader has no cause to prefer separate commands"
    )
    # This one IS prescription-only wording, so banning it is sound: it survives
    # in no warning, only in the advice this finding removed.
    assert "repeated on each segment" not in res.stderr, (
        "the note still prescribes running the sigil on each segment of a chain"
    )

    # The hazard itself, demonstrated in a real shell rather than asserted in
    # prose: with a newline the second command runs even though the first
    # FAILED, and `--amend` then rewrites the PREVIOUS commit while the whole
    # thing exits 0.  This is why the shape is not advertised.
    (repo / ".git" / "MERGE_HEAD").unlink()
    before = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()
    newline_form = "false\ngit commit --amend --no-edit"
    actual = subprocess.run(
        ["bash", "-c", newline_form], cwd=repo, capture_output=True, text=True, timeout=30
    )
    assert actual.returncode == 0, (
        "the newline form should have swallowed the failure and exited 0 — if this "
        "assertion fails the hazard has changed and the note can be revisited"
    )
    after = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()
    assert after != before, "the amend did not rewrite the previous commit"
    reflog = subprocess.run(
        ["git", "reflog", "-1", "--format=%gs"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert reflog.startswith("commit (amend):"), reflog


def test_depth_hint_names_every_form_the_gate_itself_accepts(repo: Path, home: Path) -> None:
    """The class fix. Three separate review findings were the same defect: the
    NOTE was narrower than the PREDICATE, so the gate permitted a form the advice
    never warned about — and the reader who followed the advice carefully was the
    one who acked over content they were never told to look at.

    Adding the missing form each round is predicate #4. This asserts the
    relationship instead: EVERY selector the gate decides on must appear in the
    text it prints. DERIVED from the module's own constants, so a form added to
    `_COMMIT_SELECT_LONG` / `_COMMIT_SELECT_SHORT` / `_STAGING_SUBCOMMANDS` next
    year fails here until the note carries it. The note builds its sentence from
    the same constants, so this passes by construction today — which is the
    point: it is now impossible to widen the gate and leave the advice behind.
    """
    import review_enforcement_commit as mod

    _restage(repo, {".claude/agents/reviewer.md": "You are a reviewer.\n"})
    _mark(repo, home)
    (repo / "f.py").write_text("local tracked edit\n")
    _begin_merge(repo)
    res = _run_hook('git commit -m "merge main"', repo, home)
    assert res.returncode == 2

    missing = [flag for flag in sorted(mod._COMMIT_SELECT_LONG) if flag not in res.stderr]
    assert not missing, (
        f"the gate accepts {missing} but the depth note never names them — an author "
        "following the note would ack over content those forms bring in"
    )
    missing_short = [
        f"-{ch}" for ch in sorted(mod._COMMIT_SELECT_SHORT) if f"-{ch}" not in res.stderr
    ]
    assert not missing_short, (
        f"the gate accepts {missing_short} but the depth note never names them"
    )
    missing_staging = [
        f"git {verb}" for verb in mod._STAGING_SUBCOMMANDS if f"git {verb}" not in res.stderr
    ]
    assert not missing_staging, (
        f"the gate treats {missing_staging} as content-adding but the note omits them"
    )
    assert "git restore --staged" in res.stderr, (
        "restore --staged is handled by the predicate but absent from the note"
    )
    # Guard-the-guard: a note that printed nothing, or constants that were empty,
    # would satisfy every assertion above vacuously.
    assert len(mod._COMMIT_SELECT_LONG) >= 5 and len(mod._COMMIT_SELECT_SHORT) >= 4, (
        "the selector constants look empty — this test would pass against a note "
        "that named nothing at all"
    )


def test_the_newline_hazard_is_attributed_to_the_newline_not_to_and_and(
    repo: Path, home: Path
) -> None:
    """`&&` short-circuits correctly. MEASURED: `false && echo X` runs nothing and
    exits 1; `false` NEWLINE `echo X` runs X and exits 0. An earlier version of
    this note blamed the `&&` form, which is a false technical claim in the one
    place an author is being told how to be careful."""
    _restage(repo, {".claude/agents/reviewer.md": "You are a reviewer.\n"})
    _begin_merge(repo)
    res = _run_hook('git commit -m "merge main"', repo, home)
    assert res.returncode == 2
    assert "`&&` short-circuits correctly" in res.stderr, (
        "the note no longer states that && is the SAFE form — without it the "
        "reader cannot tell which construct actually carries the hazard"
    )

    # Ground truth for both halves of that claim, in a real shell.
    amp = subprocess.run(
        ["bash", "-c", "false && echo RAN"], capture_output=True, text=True, timeout=30
    )
    assert amp.returncode == 1 and "RAN" not in amp.stdout, (
        f"&& no longer short-circuits; the note's claim needs revisiting: {amp!r}"
    )
    nl = subprocess.run(
        ["bash", "-c", "false\necho RAN"], capture_output=True, text=True, timeout=30
    )
    assert nl.returncode == 0 and "RAN" in nl.stdout, (
        f"the newline form no longer swallows the failure: {nl!r}"
    )


def test_depth_hint_covers_content_staged_after_the_hook_runs(repo: Path, home: Path) -> None:
    """The hook runs BEFORE any staging segment of the command, so `git add -A &&
    git commit` commits content the index did not hold when this note was
    written. `_commit_may_add_content` already recognises that whole family; the
    guidance has to name it too, or an author inspects the index, sees nothing
    local, and acks honestly over an edit `git add` is about to bring in."""
    _restage(repo, {".claude/agents/reviewer.md": "You are a reviewer.\n"})
    _mark(repo, home)
    (repo / "f.py").write_text("local tracked edit\n")
    _begin_merge(repo)
    res = _run_hook('git add -A && git commit -m "merge main"', repo, home)
    assert res.returncode == 2
    for form in ("add", "reset", "restore --staged"):
        assert form in res.stderr, (
            f"the inspection guidance does not name {form!r}, a deferred-staging form "
            "the gate's own predicate recognises"
        )
    assert "BEFORE" in res.stderr, (
        "the guidance does not say the hook runs before the staging segment, which "
        "is the reason the index is not the thing to inspect"
    )


def test_depth_hint_covers_the_prospective_content_of_dash_a(repo: Path, home: Path) -> None:
    """The note must not license depth-ack after inspecting only the index: -a
    adds tracked working-tree edits at commit time, beyond that snapshot."""
    _restage(repo, {".claude/agents/reviewer.md": "You are a reviewer.\n"})
    _mark(repo, home)  # records substantial, non-adversarial marker depth
    (repo / "f.py").write_text("local tracked edit\n")
    _begin_merge(repo)
    res = _run_hook('git commit -a -m "merge main"', repo, home)
    assert res.returncode == 2
    # Case-insensitive: the note SHOUTS "PROSPECTIVE" deliberately, and this
    # assertion is about the concept being present, not about its casing.
    assert "prospective commit" in res.stderr.lower()
    # The -a form specifically must still be named, which is now derived rather
    # than hand-written -- see test_depth_hint_names_every_form_the_gate_accepts.
    assert "-a" in res.stderr
    # The old hand-written prose ("tracked working-tree changes selected by -a")
    # is gone on purpose: the note now DERIVES its form list from the gate's own
    # constants, so `-a` and `--all` both appear because the predicate accepts
    # them, not because someone remembered to type them.
    assert "--all" in res.stderr and "-a" in res.stderr


def test_depth_hint_covers_a_squash_merge(repo: Path, home: Path) -> None:
    """`git merge --squash` leaves reviewed content staged and SQUASH_MSG present,
    but does not create MERGE_HEAD; it needs the same advisory explanation."""
    _restage(repo, {".claude/agents/reviewer.md": "You are a reviewer.\n"})
    (repo / ".git" / "SQUASH_MSG").write_text("Squashed commit\n")
    res = _run_hook('git commit -m "squash merge"', repo, home)
    assert res.returncode == 2
    assert "git integration sentinel is present" in res.stderr
    assert "squash merge" in res.stderr


# ─── Rule 1 and more than one `git -C` (#5830) ────────────────────────────────
#
# git applies `-C` options one after another, so `git -C / -C <repo> commit`
# commits in <repo>. Rule 1 read only the first `-C` and checked `/`, so the
# direct-to-main block never fired. More than one global `-C` now makes the
# commit's directory unknown, which Rule 1 refuses.


@pytest.mark.parametrize(
    "command",
    [
        "git -C / -C {repo} commit -m wip",
        "git -C {repo} -C . commit -m wip",
        "git -C {parent} -C repo commit -m wip",
    ],
)
def test_more_than_one_dash_c_cannot_slip_a_commit_onto_main(
    repo: Path, home: Path, command: str
) -> None:
    _git(repo, "checkout", "-q", "main")
    (repo / "f.py").write_text("base = 5\n")
    _git(repo, "add", "-A")
    _mark(repo, home)
    res = _run_hook(command.format(repo=repo, parent=repo.parent), repo, home)
    assert res.returncode == 2, res.stdout + res.stderr
    assert "cannot verify which branch this commit lands on" in res.stderr
    assert "more than one `git -C`" in res.stderr


def test_one_dash_c_on_a_feature_branch_still_commits(repo: Path, home: Path) -> None:
    """NEGATIVE CONTROL: a single `-C` keeps resolving as before."""
    _mark(repo, home)
    res = _run_hook(f"git -C {repo} commit -m wip", repo, home)
    assert res.returncode == 0, res.stdout + res.stderr


@pytest.mark.parametrize(
    ("argv", "values"),
    [
        (["git", "-C", "/", "-c", "k=v", "-C", "/r", "commit"], ["/", "/r"]),
        (["git", "--no-pager", "-C", "/a", "commit", "-C", "HEAD"], ["/a"]),
        (["git", "commit", "-C", "HEAD"], []),
        (["git", "-C", "", "-C", "/r", "commit"], ["", "/r"]),
    ],
)
def test_every_global_dash_c_is_collected(argv: list[str], values: list[str]) -> None:
    """Only the global `-C`s before the subcommand count; `commit -C <commit>` is the
    subcommand's own flag. An interleaved `-c <value>` is skipped, not read."""
    assert _invalidator._seg_dash_C_values(argv) == values


@pytest.mark.parametrize(
    "command",
    [
        "git --git-dir={other}/.git --work-tree={other} commit -m wip",
        "git --git-dir={other}/.git commit -m wip",
        "GIT_DIR={other}/.git git commit -m wip",
        "env GIT_DIR={other}/.git git commit -m wip",
        "git --git-dir {other}/.git commit -m wip",
        "export GIT_DIR={other}/.git; git commit -m wip",
        "export GIT_DIR={other}/.git; cd {repo} && git commit -m wip",
        # bash runs these bodies in the commit's own shell (#5836 round 1 audit).
        "case a in a) export GIT_DIR={other}/.git;; esac; git commit -m wip",
        "case a in a) export GIT_DIR=$(echo {other}/.git);; esac; git commit -m wip",
        "function f {{ export GIT_DIR={other}/.git; }}; f; git commit -m wip",
        "f(){{ export GIT_DIR={other}/.git; }}; f && git commit -m wip",
        "f () {{ export GIT_DIR={other}/.git; }}; f && git commit -m wip",
        "source <(echo 'export GIT_DIR={other}/.git'); git commit -m wip",
        "f ( ) {{ export GIT_DIR={other}/.git; }}; f; git commit -m wip",
        "source <(echo export GIT_D\"\"IR={other}/.git); git commit -m wip",
    ],
)
def test_a_repository_redirect_cannot_slip_a_commit_onto_main(
    repo: Path, home: Path, tmp_path: Path, command: str
) -> None:
    """`--git-dir`/`GIT_DIR` make git commit in a repository the cwd does not
    name; Rule 1 read the cwd's branch (feature/x here) and let a commit onto
    the other repository's main through (measured on main, #5830 review)."""
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "-c", "init.defaultBranch=main", "init", "-q")
    (other / "f.py").write_text("x = 1\n")
    _git(other, "add", "-A")
    _mark(repo, home)
    res = _run_hook(command.format(other=other, repo=repo), repo, home, payload_cwd=str(repo))
    assert res.returncode == 2, res.stdout + res.stderr
    assert "cannot verify which branch this commit lands on" in res.stderr
    # The refusal names the redirect, not only cwd causes, so the session drops it.
    assert "GIT_DIR" in res.stderr


@pytest.mark.parametrize(
    "child",
    [
        "bash -c 'export GIT_DIR={other}/.git; git log -1'",
        "echo $(export GIT_DIR={other}/.git)",
        "echo `export GIT_DIR={other}/.git`",
        "/bin/bash -c 'export GIT_DIR={other}/.git'",
    ],
)
def test_a_child_shell_export_does_not_redirect_the_commit(
    repo: Path, home: Path, tmp_path: Path, child: str
) -> None:
    """An assignment in a child shell (`bash -c`, `$(…)`) never reaches the shell
    that runs the commit, so a reviewed commit after it is judged as usual, not
    refused as redirected (Codex, #5836 round 1)."""
    other = tmp_path / "other"
    other.mkdir()
    _mark(repo, home)
    command = child.format(other=other) + " && git commit -m wip"
    res = _run_hook(command, repo, home, payload_cwd=str(repo))
    assert "cannot verify which branch this commit lands on" not in res.stderr, res.stderr
    assert res.returncode == 0, res.stdout + res.stderr


# `source`/`.` runs a file's text in the commit's own shell. It counts as a redirect
# when that text is generated (a substitution in the piece, or an operand under
# /dev or /proc that an fd, here-string or heredoc feeds), and not when a plain
# expansion only names the file (Codex, #5836 round 2).


@pytest.mark.parametrize(
    "command",
    [
        "source <(echo export GIT_DIR=/x) && git commit -m x",
        ". <(cat f) && git commit -m x",
        "source `cmd` && git commit -m x",
        ". $(cmd) && git commit -m x",
        "{ source <(cmd); } && git commit -m x",
        "if true; then source <(cmd); fi && git commit -m x",
        'source /dev/stdin <<< "export GIT_DIR=/x" && git commit -m x',
        'exec 3<<<"export GIT_DIR=/x"; source /dev/fd/3 && git commit -m x',
        "exec 3< <(printf x); source /dev/fd/3 && git commit -m x",
        "f(){ source <(cmd); }; f && git commit -m x",
        'eval "$(printf x)" && git commit -m x',
        # A variable or loop word carries the /dev path or `<(…)` (#5836 round 2 audit).
        "for f in <(cmd); do source $f; done && git commit -m x",
        "for f in /dev/stdin; do source $f; done <<< x && git commit -m x",
        "f=/dev/stdin; source $f <<< x && git commit -m x",
        "source ${f:-/dev/stdin} <<< x && git commit -m x",
        'source "/de""v/stdin" <<< x && git commit -m x',
        "source ../../../dev/stdin <<< x && git commit -m x",
        "case a in a) source <(cmd);; esac && git commit -m x",
        "f=/dev; source $f/stdin <<< x && git commit -m x",
        "printf -v f '%s/stdin' /dev; source $f <<< x && git commit -m x",
    ],
)
def test_sourcing_generated_text_counts_as_a_redirect(repo: Path, home: Path, command: str) -> None:
    _mark(repo, home)
    res = _run_hook(command, repo, home, payload_cwd=str(repo))
    assert res.returncode == 2, res.stdout + res.stderr
    assert "cannot verify which branch this commit lands on" in res.stderr


@pytest.mark.parametrize(
    "command",
    [
        'source "$HOME/genesis/.venv/bin/activate" && git commit -m x',
        "source ~/genesis/.venv/bin/activate && git commit -m x",
        'source "${HOME}/x/activate" && git commit -m x',
        'source "$VIRTUAL_ENV/bin/activate" && git commit -m x',
        "source $'/abs/activate' && git commit -m x",
        'source f "$1" && git commit -m x',
        'source "dir (copy)/activate" && git commit -m x',
        "source .venv/bin/activate 2>$LOG && git commit -m x",
        'source .venv/bin/activate && git commit -m "$(printf wip)"',
        "source .venv/bin/activate; echo $PATH; git commit -m x",
        # A literal redirect target is not a word, so it does not mark the command.
        'source "$HOME/genesis/.venv/bin/activate" 2>/dev/null && git commit -m x',
        'for f in a b; do source "$f"; done && git commit -m x',
    ],
)
def test_sourcing_a_named_file_is_not_a_redirect(repo: Path, home: Path, command: str) -> None:
    _mark(repo, home)
    res = _run_hook(command, repo, home, payload_cwd=str(repo))
    assert "cannot verify which branch this commit lands on" not in res.stderr, res.stderr
    assert res.returncode == 0, res.stdout + res.stderr


@pytest.mark.parametrize(
    "prefix",
    [
        'case ready in ready) source "$HOME/activate";; esac && ',
        'case ready in ready) . "$HOME/activate";; esac && ',
        "bash -c 'source /ordinary/activate; true' && ",
        "bash -lc 'source /ordinary/activate; echo GIT_DIR' && ",
        'f(){ printf "%s" "$(date)"; }; ',
        'f(){ find . -name "$(date +%F)"; }; ',
        'f(){ printf "%s" source "$(date)"; }; ',
    ],
    ids=[
        "case-arm", "case-arm-dot", "child-shell", "child-shell-bundle",
        "function", "dot-argument", "source-argument",
    ],
)
@pytest.mark.parametrize("on_main", [False, True], ids=["feature", "main"])
def test_ordinary_shell_context_preserves_commit_policy(
    repo: Path, home: Path, prefix: str, on_main: bool
) -> None:
    if on_main:
        _git(repo, "checkout", "-q", "main")
    _mark(repo, home)
    result = _run_hook(prefix + "git commit -m fixture", repo, home, payload_cwd=str(repo))
    assert result.returncode == (2 if on_main else 0), result.stdout + result.stderr
    assert ("Direct commits to main" in result.stderr) == on_main, result.stderr


@pytest.mark.parametrize(
    ("piece", "expected"),
    [
        ("source  (cmd) \\", True),
        ("source $(cmd) \\", True),
        ("source .venv/bin/activate \\", False),
    ],
)
def test_an_unreadable_source_piece_counts_any_substitution(piece: str, expected: bool) -> None:
    """A piece ending in a line continuation is unreadable to the parser; there a
    `source` beside a substitution or a process substitution's `(` counts."""
    import review_enforcement_commit as gate

    assert shell_parse.analyze_checked(piece)[1] is not None  # the blind branch
    assert gate._sets_repo_env_for_commit(piece) is expected


def test_sourcing_a_named_file_still_cannot_commit_onto_main(repo: Path, home: Path) -> None:
    """CONTROL: the allowed spelling keeps Rule 1's direct-to-main block."""
    _git(repo, "checkout", "-q", "main")
    (repo / "f.py").write_text("base = 5\n")
    _git(repo, "add", "-A")
    _mark(repo, home)
    res = _run_hook('source "$HOME/genesis/.venv/bin/activate" && git commit -m x', repo, home)
    assert res.returncode == 2, res.stdout + res.stderr
    assert "Direct commits to main" in res.stderr


# ─── Rule 1 on a repository that is not Genesis's (#2500, spec A-2) ──────────
#
# `repo_scope` classifies the commit's repository from its remotes and the
# declared list in genesis.yaml (here: the two test seams). On a positively
# proven `other` repository a commit on main is refused once, naming the sigil,
# and the same commit with `# other-repo-main` lands. The review and depth rules
# still apply. Anything not proven `other` keeps Rule 1 a hard block.

_SCOPE_ENV = {
    "_TEST_CANONICAL_PUBLIC_REPO": "Owner/Project",
    "_TEST_COMPANION_REPOS": "Owner/Voice",
}
_SIGIL = "  # other-repo-main"


def _on_main(repo: Path) -> None:
    _git(repo, "checkout", "-q", "main")
    (repo / "f.py").write_text("base = 4\n")
    _git(repo, "add", "-A")


def _scoped(repo: Path, home: Path, command: str, **extra: str) -> subprocess.CompletedProcess:
    log_dir = home / "override-log"
    env = {**_SCOPE_ENV, "GENESIS_MERGE_OVERRIDE_DIR": str(log_dir), **extra}
    return _run_hook(command, repo, home, extra_env=env)


def _override_rows(home: Path) -> list[dict]:
    log_dir = home / "override-log"
    rows = []
    for f in sorted(log_dir.glob("*.jsonl")) if log_dir.exists() else []:
        rows += [json.loads(line) for line in f.read_text().splitlines() if line.strip()]
    return rows


def test_other_repo_main_commit_is_refused_naming_the_sigil(repo: Path, home: Path) -> None:
    _on_main(repo)
    _mark(repo, home)
    res = _scoped(repo, home, f"git -C {repo} commit -m wip")
    assert res.returncode == 2, res.stdout + res.stderr
    assert "Direct commits to main are not allowed" in res.stderr
    assert "not a Genesis repository" in res.stderr
    assert "# other-repo-main" in res.stderr
    assert _override_rows(home) == []


def test_other_repo_main_commit_with_the_sigil_lands_and_is_recorded(
    repo: Path, home: Path
) -> None:
    _on_main(repo)
    _mark(repo, home)
    res = _scoped(repo, home, f"git -C {repo} commit -m wip{_SIGIL}")
    assert res.returncode == 0, res.stdout + res.stderr
    assert "other-repo-main` honored" in res.stdout  # the advisory reaches the session
    rows = _override_rows(home)
    assert [(r["sigil"], r["outcome"], r["waived"]) for r in rows] == [
        ("other-repo-main", "allowed", "commit:main")
    ]


def test_other_repo_main_sigil_does_not_waive_review(repo: Path, home: Path) -> None:
    _on_main(repo)
    res = _scoped(repo, home, f"git -C {repo} commit -m wip{_SIGIL}")
    assert res.returncode == 2
    assert "Code changes exist without review" in res.stderr
    assert [(r["sigil"], r["outcome"]) for r in _override_rows(home)] == [
        ("other-repo-main", "blocked")
    ]


def test_other_repo_main_sigil_does_not_waive_depth(repo: Path, home: Path) -> None:
    _git(repo, "checkout", "-q", "main")
    _restage(repo, {".claude/agents/reviewer.md": "You are a reviewer.\n"})
    _mark(repo, home)
    res = _scoped(repo, home, f"git -C {repo} commit -m wip{_SIGIL}")
    assert res.returncode == 2
    assert "review depth" in res.stderr.lower()


@pytest.mark.parametrize(
    "command",
    [
        # Two segments: the hook-time remote read proves nothing about the commit.
        "cd {repo} && git commit -m wip  # other-repo-main",
        # Inside the message: not a trailing comment.
        'git -C {repo} commit -m "wip # other-repo-main"',
        # A wrapper: a nested segment, not one plain commit.
        "bash -c 'git -C {repo} commit -m wip  # other-repo-main'",
    ],
)
def test_other_repo_main_sigil_needs_one_plain_commit(repo: Path, home: Path, command: str) -> None:
    _on_main(repo)
    _mark(repo, home)
    res = _scoped(repo, home, command.format(repo=repo))
    # Refused (by Rule 1, or earlier where a nested cwd is unknown) and never let
    # through by the sigil: it is not a trailing comment on one plain commit.
    assert res.returncode == 2, res.stdout + res.stderr
    assert "honored" not in res.stdout + res.stderr
    assert _override_rows(home) == []


def test_other_repo_switch_then_commit_is_still_refused(repo: Path, home: Path) -> None:
    """AM-2: a branch switch before a commit is never provably `other`."""
    _on_main(repo)
    _mark(repo, home)
    res = _scoped(
        repo, home, f"git -C {repo} switch -q main && git -C {repo} commit -m wip{_SIGIL}"
    )
    assert res.returncode == 2
    assert "switches branches before a commit" in res.stderr


def test_other_repo_main_sigil_is_inert_on_the_public_repo(repo: Path, home: Path) -> None:
    _on_main(repo)
    _git(repo, "config", "remote.origin.url", "git@github.com:Someone/Project.git")
    _mark(repo, home)
    res = _scoped(repo, home, f"git -C {repo} commit -m wip{_SIGIL}")
    assert res.returncode == 2
    assert "Direct commits to main are not allowed" in res.stderr
    assert "not a Genesis repository" not in res.stderr
    assert _override_rows(home) == []


def test_other_repo_main_sigil_is_inert_on_a_companion_repo(repo: Path, home: Path) -> None:
    _on_main(repo)
    _git(repo, "config", "remote.origin.url", "https://github.com/Owner/Voice.git")
    _mark(repo, home)
    res = _scoped(repo, home, f"git -C {repo} commit -m wip{_SIGIL}")
    assert res.returncode == 2
    assert "not a Genesis repository" not in res.stderr


def test_other_repo_main_sigil_is_inert_when_the_config_is_undeterminable(
    repo: Path, home: Path
) -> None:
    _on_main(repo)
    _mark(repo, home)
    res = _run_hook(f"git -C {repo} commit -m wip{_SIGIL}", repo, home)  # no seam, no genesis.yaml
    assert res.returncode == 2
    assert "not a Genesis repository" not in res.stderr


def test_other_repo_main_sigil_is_inert_with_a_retargeting_environment(
    repo: Path, home: Path
) -> None:
    _on_main(repo)
    _mark(repo, home)
    res = _scoped(repo, home, f"git -C {repo} commit -m wip{_SIGIL}", GH_REPO="Owner/Project")
    assert res.returncode == 2
    assert "not a Genesis repository" not in res.stderr


def test_other_repo_main_sigil_works_in_a_dispatched_session(repo: Path, home: Path) -> None:
    """An agent acknowledgment like `# depth-ack`, not an owner approval."""
    _on_main(repo)
    _mark(repo, home)
    res = _scoped(repo, home, f"git -C {repo} commit -m wip{_SIGIL}", GENESIS_CC_SESSION="1")
    assert res.returncode == 0, res.stdout + res.stderr
