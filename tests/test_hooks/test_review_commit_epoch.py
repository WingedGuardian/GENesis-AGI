"""Review validity across Git commits using disposable repositories."""

import hashlib
import importlib
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def review_repo(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    state = importlib.import_module("review_state")
    monkeypatch.setattr(state, "_MARKER_DIR", tmp_path / "markers")
    monkeypatch.setattr(state, "_LEGACY_STATE_FILE", tmp_path / "legacy.json")
    monkeypatch.setenv("GENESIS_REQUIRE_REVIEW_EPOCH", "1")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-qb", "fixture")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.invalid")
    git(repo, "config", "core.logAllRefUpdates", "true")
    git(repo, "commit", "--allow-empty", "-qm", "fixture base")
    evidence = tmp_path / "review.txt"
    evidence.write_text("Scope Check: CLEAN\n" + "fixture.py:1 reviewed the test data.\n" * 30)
    return state, repo, evidence


def git(repo, *args):
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True, timeout=10,
    ).stdout.rstrip("\n")


def test_surviving_marker_cannot_clear_review_after_commit(review_repo):
    state, repo, evidence = review_repo
    assert state.mark_reviewed(str(evidence), cwd=str(repo))
    marker = state._state_file(str(repo))
    original = marker.read_bytes()
    assert state.has_valid_review_marker(str(repo))
    git(repo, "commit", "--allow-empty", "-qm", "fixture success without a cleanup hook")
    assert marker.read_bytes() == original
    assert not state.has_valid_review_marker(str(repo))
    assert state.get_marker_depth(str(repo)) == (None, False)


def test_same_object_amend_ends_review_even_with_identical_last_record(review_repo, monkeypatch):
    state, repo, evidence = review_repo
    original = git(repo, "rev-parse", "HEAD")
    # Preserve this disposable fixture's commit metadata so the object stays
    # identical. The two new reflog records also have matching timestamps.
    monkeypatch.setenv("GIT_COMMITTER_DATE", git(repo, "show", "-s", "--format=%cI", "HEAD"))
    amend = ("commit", "--amend", "--allow-empty", "--no-edit", "-q")
    git(repo, *amend)
    assert git(repo, "rev-parse", "HEAD") == original
    assert state.mark_reviewed(str(evidence), cwd=str(repo))
    reflog = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-path", "logs/HEAD"))
    last = reflog.read_bytes().splitlines()[-1]
    git(repo, *amend)
    assert git(repo, "rev-parse", "HEAD") == original
    assert reflog.read_bytes().splitlines()[-1] == last
    assert not state.has_valid_review_marker(str(repo))


def test_rejected_commit_preserves_reviews_in_both_worktrees(review_repo, tmp_path):
    state, repo, evidence = review_repo
    linked = tmp_path / "linked"
    git(repo, "worktree", "add", "-qb", "linked", str(linked))
    assert state.mark_reviewed(str(evidence), cwd=str(repo))
    assert state.mark_reviewed(str(evidence), cwd=str(linked))
    hooks = tmp_path / "reject"
    hooks.mkdir()
    hook = hooks / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o700)
    rejected = subprocess.run(
        ["git", "-c", f"core.hooksPath={hooks}", "commit", "--allow-empty", "-qm", "fixture rejected"],
        cwd=linked, capture_output=True, timeout=10,
    )
    assert rejected.returncode == 1
    assert state.has_valid_review_marker(str(linked))
    assert state.has_valid_review_marker(str(repo))
    git(linked, "commit", "--allow-empty", "-qm", "fixture success")
    assert not state.has_valid_review_marker(str(linked))
    assert state.has_valid_review_marker(str(repo))


@pytest.mark.parametrize("layout", ["missing", "empty", "malformed", "fifo"])
def test_unusable_reflog_keeps_legacy_marker_but_never_qualifies_it(review_repo, monkeypatch, layout):
    state, repo, evidence = review_repo
    reflog = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-path", "logs/HEAD"))
    marker = state._state_file(str(repo))
    if layout in {"missing", "fifo"}:
        reflog.unlink()
        if layout == "fifo":
            os.mkfifo(reflog)
    else:
        reflog.write_bytes(b"" if layout == "empty" else b"malformed fixture record\n")
    assert not state.mark_reviewed(str(evidence), cwd=str(repo))
    assert not marker.exists()
    monkeypatch.delenv("GENESIS_REQUIRE_REVIEW_EPOCH")
    assert state.mark_reviewed(str(evidence), cwd=str(repo))
    assert "commit_epoch" not in json.loads(marker.read_text())
    assert state.has_valid_review_marker(str(repo))
    monkeypatch.setenv("GENESIS_REQUIRE_REVIEW_EPOCH", "1")
    assert not state.has_valid_review_marker(str(repo))


def test_strict_reader_bounds_local_marker_without_legacy_fallback(review_repo, monkeypatch):
    state, repo, evidence = review_repo
    assert state.mark_reviewed(str(evidence), cwd=str(repo))
    marker = state._state_file(str(repo))
    original = marker.read_bytes()
    state._LEGACY_STATE_FILE.write_bytes(original)
    limit = 1024 * 1024
    at_limit = original.ljust(limit, b" ")
    marker.write_bytes(at_limit)
    assert state.has_valid_review_marker(str(repo))
    marker.write_bytes(at_limit + b" ")
    assert not state.has_valid_review_marker(str(repo))
    marker.unlink()
    assert not state.has_valid_review_marker(str(repo))
    monkeypatch.delenv("GENESIS_REQUIRE_REVIEW_EPOCH")
    assert state.has_valid_review_marker(str(repo))


def test_default_writer_supplies_binding_for_strict_reader(review_repo, monkeypatch):
    state, repo, evidence = review_repo
    monkeypatch.delenv("GENESIS_REQUIRE_REVIEW_EPOCH")
    assert state.mark_reviewed(str(evidence), cwd=str(repo))
    monkeypatch.setenv("GENESIS_REQUIRE_REVIEW_EPOCH", "1")
    assert state.has_valid_review_marker(str(repo))


@pytest.mark.parametrize(
    ("record_size", "accepted"),
    [(4096, True), (4097, True), (5000, True), (1024 * 1024, True), (1024 * 1024 + 1, False)],
)
def test_strict_review_handles_reflog_records_at_and_beyond_sample(review_repo, record_size, accepted):
    state, repo, evidence = review_repo
    reflog = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-path", "logs/HEAD"))
    git(repo, "commit", "--allow-empty", "-qm", "x")
    header_size = len(reflog.read_bytes().splitlines(keepends=True)[-1]) - 1
    message = evidence.with_name("commit-message")
    message.write_text("x" * (record_size - header_size))
    git(repo, "commit", "--allow-empty", "-qF", str(message))
    assert len(reflog.read_bytes().splitlines(keepends=True)[-1]) == record_size

    assert state.mark_reviewed(str(evidence), cwd=str(repo)) is accepted
    assert state.has_valid_review_marker(str(repo)) is accepted
    assert state._state_file(str(repo)).exists() is accepted
    git(repo, "commit", "--allow-empty", "-qm", "fixture next epoch")
    assert not state.has_valid_review_marker(str(repo))


def test_moving_head_during_mark_leaves_previous_evidence_untouched(review_repo, monkeypatch):
    state, repo, evidence = review_repo
    assert state.mark_reviewed(str(evidence), cwd=str(repo))
    marker = state._state_file(str(repo))
    original = marker.read_bytes()
    diff_hash = state.get_current_diff_hash

    def read_diff(*args, **kwargs):
        git(repo, "commit", "--allow-empty", "-qm", "fixture concurrent commit")
        return diff_hash(*args, **kwargs)

    monkeypatch.setattr(state, "get_current_diff_hash", read_diff)
    assert not state.mark_reviewed(str(evidence), cwd=str(repo))
    assert marker.read_bytes() == original
    assert not state.has_valid_review_marker(str(repo))


def test_strict_reader_treats_parser_recursion_failure_as_invalid(review_repo, monkeypatch):
    state, repo, evidence = review_repo
    assert state.mark_reviewed(str(evidence), cwd=str(repo))

    def reject_record(*args, **kwargs):
        raise RecursionError("fixture parser recursion limit")

    with monkeypatch.context() as patch:
        patch.setattr(state.json, "loads", reject_record)
        assert not state.has_valid_review_marker(str(repo))


def test_strict_mark_cli_reports_unusable_reflog(review_repo, tmp_path):
    _, repo, evidence = review_repo
    home = tmp_path / "strict-cli-home"
    home.mkdir()
    reflog = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-path", "logs/HEAD"))
    reflog.unlink()
    env = {
        "HOME": str(home), "PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1",
        "GENESIS_REQUIRE_REVIEW_EPOCH": "1",
    }
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/review_state.py"), "mark", "--agent-output", str(evidence)],
        cwd=repo, env=env, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 1, result
    assert "stable, usable worktree HEAD reflog" in result.stderr
    assert "Review marker written" not in result.stdout
    assert not list((home / ".genesis" / "review_markers").glob("*.json"))


def test_shared_checker_rejects_the_same_staged_diff_after_a_successful_commit(review_repo, tmp_path):
    _, repo, evidence = review_repo
    home = tmp_path / "hook-home"
    home.mkdir()
    env = {
        "HOME": str(home), "PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1",
        "GENESIS_REQUIRE_REVIEW_EPOCH": "1", "_TEST_REVIEW_BUDGET_PR": "none",
    }
    (repo / "fixture.py").write_text("VALUE = 1\n")
    git(repo, "add", "fixture.py")
    subprocess.run(
        [sys.executable, str(ROOT / "scripts/review_state.py"), "mark", "--agent-output", str(evidence)],
        cwd=repo, env=env, capture_output=True, check=True, timeout=15,
    )
    payload = {
        "hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": str(repo),
        "tool_input": {"command": "git commit -m fixture"},
    }

    def check():
        return subprocess.run(
            [sys.executable, str(ROOT / "scripts/review_enforcement_commit.py")],
            cwd=repo, env=env, input=json.dumps(payload), capture_output=True, text=True, timeout=15,
        )

    accepted = check()
    assert accepted.returncode == 0, accepted
    staged = git(repo, "diff", "--cached", "--raw")
    git(repo, "commit", "--amend", "--only", "--allow-empty", "--no-edit", "-q")
    assert git(repo, "diff", "--cached", "--raw") == staged
    rejected = check()
    assert rejected.returncode == 2 and "without review" in rejected.stderr, rejected


@pytest.mark.parametrize("layout", ["default", "absolute", "relative", "linked-config"])
def test_selected_hook_fingerprint_matches_the_hook_git_runs(review_repo, tmp_path, layout):
    state, repo, _evidence = review_repo
    from review_commit_epoch import verified_post_commit

    linked = tmp_path / "linked"
    git(repo, "worktree", "add", "-qb", "linked", str(linked))
    expected_dir = repo / ".git/hooks"
    if layout == "relative":
        git(repo, "config", "core.hooksPath", "custom")
        expected_dir = linked / "custom"
    elif layout in {"absolute", "linked-config"}:
        expected_dir = tmp_path / "custom"
        if layout == "linked-config":
            git(repo, "config", "extensions.worktreeConfig", "true")
            git(linked, "config", "--worktree", "core.hooksPath", str(expected_dir))
        else:
            git(repo, "config", "core.hooksPath", str(expected_dir))
    expected_dir.mkdir(exist_ok=True)
    witness = tmp_path / "selected-hook.txt"
    source = f"#!/bin/sh\npwd > {shlex.quote(str(witness))}\n"
    hook = expected_dir / "post-commit"
    hook.write_text(source)
    digest = hashlib.sha256(source.encode()).hexdigest()
    hook.chmod(0o600)
    assert verified_post_commit(str(linked), digest, env=state.git_env(), timeout=3) is None
    hook.chmod(0o700)
    assert verified_post_commit(str(linked), "0" * 64, env=state.git_env(), timeout=3) is None
    nested = linked / "nested"
    nested.mkdir()
    assert verified_post_commit(str(nested), digest, env=state.git_env(), timeout=3) == hook
    git(nested, "commit", "--allow-empty", "-qm", "fixture")
    assert witness.read_text().rstrip("\n") == str(linked)


def test_hook_replaced_during_executable_check_is_not_verified(review_repo, monkeypatch):
    state, repo, _evidence = review_repo
    import review_commit_epoch

    hook = repo / ".git/hooks/post-commit"
    script = b"#!/bin/sh\nexit 0\n"
    hook.write_bytes(script)
    hook.chmod(0o700)
    replacement = hook.with_name("replacement")
    replacement.write_bytes(script)
    replacement.chmod(0o600)
    access = os.access

    def replace_after_access(path, mode):
        executable = access(path, mode)
        replacement.replace(path)
        return executable

    monkeypatch.setattr(review_commit_epoch.os, "access", replace_after_access)
    assert review_commit_epoch.verified_post_commit(
        str(repo), hashlib.sha256(script).hexdigest(), env=state.git_env(), timeout=3,
    ) is None
