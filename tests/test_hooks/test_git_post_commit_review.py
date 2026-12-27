"""Exercise review retirement through Git and the managed hook installer."""

import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def installed_repo(tmp_path, request):
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    repo.mkdir()
    home.mkdir()
    env = {
        "HOME": str(home),
        "GENESIS_HOME": str(tmp_path / "genesis-state"),
        "PATH": os.defpath,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Fixture",
        "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
        "GIT_COMMITTER_NAME": "Fixture",
        "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
        "GIT_AUTHOR_DATE": "2025-01-01T00:00:00Z",
        "GIT_COMMITTER_DATE": "2025-01-01T00:00:00Z",
    }
    for name in (
        "scripts/hooks/post-commit",
        "scripts/hooks/sync-hooks.sh",
        "scripts/hooks/review_marker_storage.py",
        "scripts/review_state.py",
        "scripts/review_deadline.py",
        ".genesis-hook-versions",
    ):
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, target)
    evidence = tmp_path / "evidence.txt"
    evidence.write_text("Scope Check: CLEAN\n" + "fixture.py:1 reviewed fixture.\n" * 20)
    git_dir = ("--separate-git-dir", str(tmp_path / "metadata")) if getattr(request, "param", False) else ()
    git(repo, env, "init", "-qb", "fixture", *git_dir)
    git(repo, env, "commit", "--allow-empty", "-qm", "fixture base")
    return repo, env, evidence


def run(repo, env, *argv, check=True):
    return subprocess.run(
        argv, cwd=repo, env=env, timeout=15, text=True, capture_output=True, check=check,
    )


def git(repo, env, *args, check=True):
    return run(repo, env, "git", *args, check=check)


def sync(repo, env, *, check=True):
    return run(repo, env, "bash", str(repo / "scripts/hooks/sync-hooks.sh"), check=check)


def mark(repo, home_repo, env, evidence):
    state = str(home_repo / "scripts/review_state.py")
    run(repo, env, sys.executable, state, "mark", "--agent-output", str(evidence))
    key = Path(run(repo, env, sys.executable, state, "evidence-path").stdout.strip()).stem
    return Path(env["HOME"]) / ".genesis/review_markers" / (key + ".json")


@pytest.mark.parametrize("legacy", [False, True], ids=["worktree-only", "legacy-fallback"])
def test_installed_hook_retires_review_after_same_object_amend(installed_repo, tmp_path, legacy):
    repo, env, evidence = installed_repo
    sync(repo, env)
    linked = tmp_path / "linked when committing"
    git(repo, env, "worktree", "add", "-qb", "linked", str(linked))
    (linked / "fixture.py").write_text("VALUE = 1\n")
    git(linked, env, "add", "fixture.py")
    primary = mark(repo, repo, env, evidence)
    selected = mark(linked, repo, env, evidence)
    assert selected != primary
    primary_bytes = primary.read_bytes()
    global_marker = Path(env["HOME"]) / ".genesis/review_state.json"
    if legacy:
        global_marker.write_bytes(selected.read_bytes())
    global_bytes = global_marker.read_bytes() if legacy else None
    head = git(linked, env, "rev-parse", "HEAD").stdout
    result = git(linked, env, "commit", "--amend", "--only", "--allow-empty", "--no-edit", "-q")
    assert "review marker" not in result.stderr
    assert git(linked, env, "rev-parse", "HEAD").stdout == head
    assert primary.read_bytes() == primary_bytes
    assert not (Path(env["GENESIS_HOME"]) / "review_markers").exists()

    if legacy:
        assert json.loads(selected.read_text()) == {}
        assert global_marker.read_bytes() == global_bytes
        status = run(linked, env, sys.executable, str(repo / "scripts/review_state.py"), "status")
        assert "has_changes: True" in status.stdout
        assert "review_current: False" in status.stdout
        assert json.loads(mark(linked, repo, env, evidence).read_text())["diff_hash"]
    else:
        assert not selected.exists()
        assert not global_marker.exists()


def test_rejected_commit_preserves_marker_and_cleanup_failure_is_visible(installed_repo):
    repo, env, evidence = installed_repo
    sync(repo, env)
    marker = mark(repo, repo, env, evidence)
    prior = marker.read_bytes()
    hook = repo / ".git/hooks/pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o700)
    result = git(repo, env, "commit", "--allow-empty", "-qm", "fixture rejection", check=False)
    assert result.returncode != 0
    assert marker.read_bytes() == prior
    hook.unlink()

    # A directory at the marker path makes unlink fail even if pytest runs as root.
    marker.unlink()
    marker.mkdir()
    result = git(repo, env, "commit", "--allow-empty", "-qm", "fix: fixture cleanup failure")
    assert "could not retire the worktree review marker" in result.stderr
    assert marker.is_dir()
    assert list((Path(env["GENESIS_HOME"]) / "pending-offers").glob("*.json"))


def test_pending_cleanup_failure_still_retires_published_marker(installed_repo):
    repo, env, evidence = installed_repo
    sync(repo, env)
    marker = mark(repo, repo, env, evidence)
    marker.with_suffix(".pending").mkdir()
    result = git(repo, env, "commit", "--allow-empty", "-qm", "fixture cancellation failure")
    assert "could not retire the worktree review marker" in result.stderr
    assert not marker.exists()


def test_custom_hook_survives_sync_and_can_forward_to_managed_hook(installed_repo, tmp_path):
    repo, env, evidence = installed_repo
    custom = tmp_path / "custom hooks"
    custom.mkdir()
    post = custom / "post-commit"
    post.write_text("#!/bin/sh\nexit 0\n")
    post.chmod(0o700)
    git(repo, env, "config", "core.hooksPath", str(custom))
    sync(repo, env)
    assert post.read_text() == "#!/bin/sh\nexit 0\n"
    marker = mark(repo, repo, env, evidence)
    git(repo, env, "commit", "--allow-empty", "-qm", "fixture custom without forwarding")
    assert marker.is_file()
    managed = shlex.quote(str(repo / ".git/hooks/post-commit"))
    forward = f"#!/bin/sh\nexec {managed}\n"
    post.write_text(forward)
    sync(repo, env)
    assert post.read_text() == forward
    git(repo, env, "commit", "--allow-empty", "-qm", "fixture custom forwards")
    assert not marker.exists()


def test_sync_upgrades_a_known_post_commit_and_leaves_an_edited_hook(installed_repo):
    repo, env, evidence = installed_repo
    hook = repo / ".git/hooks/post-commit"
    version_file = repo / ".genesis-hook-versions"
    known_prior = b"#!/bin/sh\n# fixture known prior\nexit 0\n"
    hook.write_bytes(known_prior)
    hook.chmod(0o700)
    with version_file.open("a") as versions:
        versions.write(f"post-commit:{hashlib.sha256(known_prior).hexdigest()}\n")

    assert "updated: post-commit" in sync(repo, env).stdout
    assert hook.read_bytes() == (repo / "scripts/hooks/post-commit").read_bytes()
    assert sync(repo, env).stdout == ""
    marker = mark(repo, repo, env, evidence)
    git(repo, env, "commit", "--allow-empty", "-qm", "fixture upgraded hook")
    assert not marker.exists()

    edited = b"#!/bin/sh\n# fixture local hook\nexit 0\n"
    hook.write_bytes(edited)
    assert sync(repo, env, check=False).returncode == 2
    assert hook.read_bytes() == edited


@pytest.mark.skipif(os.geteuid() == 0, reason="root can unlink in a read-only directory")
def test_no_write_permission_reports_a_surviving_review(installed_repo):
    repo, env, evidence = installed_repo
    sync(repo, env)
    marker = mark(repo, repo, env, evidence)
    prior = marker.read_bytes()
    marker.parent.chmod(0o500)
    try:
        result = git(repo, env, "commit", "--allow-empty", "-qm", "fixture read-only marker store")
    finally:
        marker.parent.chmod(0o700)
    assert "could not retire the worktree review marker" in result.stderr
    assert marker.read_bytes() == prior


@pytest.mark.parametrize("installed_repo", [True], indirect=True)
def test_installed_helper_runs_in_linked_worktree_with_separate_metadata(installed_repo, tmp_path):
    repo, env, evidence = installed_repo
    sync(repo, env)
    linked = tmp_path / "linked"
    git(repo, env, "worktree", "add", "-qb", "linked", str(linked))
    assert not (linked / "scripts/hooks/review_marker_storage.py").exists()
    marker = mark(linked, repo, env, evidence)
    git(linked, env, "commit", "--allow-empty", "-qm", "fixture separate metadata")
    assert not marker.exists()


def test_sync_restores_a_missing_helper_after_a_commit_warning(installed_repo):
    repo, env, evidence = installed_repo
    sync(repo, env)
    installed_helper = repo / ".git/hooks/review_marker_storage.py"
    installed_helper.unlink()
    marker = mark(repo, repo, env, evidence)
    result = git(repo, env, "commit", "--allow-empty", "-qm", "fixture helper missing")
    assert "could not retire the worktree review marker" in result.stderr
    assert marker.is_file()
    sync(repo, env)
    assert installed_helper.read_bytes() == (repo / "scripts/hooks/review_marker_storage.py").read_bytes()
    git(repo, env, "commit", "--allow-empty", "-qm", "fixture helper restored")
    assert not marker.exists()


@pytest.mark.parametrize(
    "blocked_name", ["review_marker_storage.py", "emit_bugfix_audit.py", "post-commit", "pre-commit"],
)
def test_sync_reports_failure_and_installs_independent_hooks(installed_repo, blocked_name):
    repo, env, _evidence = installed_repo
    installed = repo / ".git/hooks"
    sources = repo / "scripts/hooks"
    for name in ("emit_bugfix_audit.py", "pre-commit", "pre-push"):
        shutil.copy2(ROOT / "scripts/hooks" / name, sources / name)
    blocked = installed / blocked_name
    blocked.mkdir()
    result = sync(repo, env, check=False)
    assert result.returncode == 1
    assert blocked_name in result.stderr
    assert not list(blocked.iterdir())
    assert (installed / "post-commit").is_file() == (blocked_name in {"emit_bugfix_audit.py", "pre-commit"})
    assert (installed / "pre-commit").is_file() == (blocked_name != "pre-commit")
    assert (installed / "pre-push").read_bytes() == (sources / "pre-push").read_bytes()
    assert os.access(installed / "pre-push", os.X_OK)


@pytest.mark.parametrize("existing_hook", ["fresh-install", "known-prior", "custom-hook"])
def test_sync_with_missing_post_commit_helper_keeps_independent_hooks(installed_repo, existing_hook):
    repo, env, _evidence = installed_repo
    sources = repo / "scripts/hooks"
    installed = repo / ".git/hooks"
    post_commit = installed / "post-commit"
    prior = f"#!/bin/sh\n# fixture {existing_hook}\nexit 0\n".encode()
    shutil.copy2(ROOT / "scripts/hooks/pre-push", sources / "pre-push")
    (sources / "review_marker_storage.py").unlink()
    if existing_hook != "fresh-install":
        post_commit.write_bytes(prior)
        post_commit.chmod(0o700)
    if existing_hook == "known-prior":
        with (repo / ".genesis-hook-versions").open("a") as versions:
            versions.write(f"post-commit:{hashlib.sha256(prior).hexdigest()}\n")
    if existing_hook == "custom-hook":
        shutil.copy2(ROOT / "scripts/hooks/pre-commit", sources / "pre-commit")
        (installed / "pre-commit").write_bytes(prior)

    result = sync(repo, env, check=False)
    assert result.returncode == 1
    assert "missing helper: review_marker_storage.py" in result.stderr
    assert (installed / "pre-push").read_bytes() == (sources / "pre-push").read_bytes()
    assert os.access(installed / "pre-push", os.X_OK)
    if existing_hook != "fresh-install":
        assert post_commit.read_bytes() == prior
    else:
        assert not post_commit.exists()

    helper = "review_marker_storage.py"
    shutil.copy2(ROOT / "scripts/hooks" / helper, sources / helper)
    repaired = sync(repo, env, check=False)
    assert (installed / helper).read_bytes() == (sources / helper).read_bytes()
    if existing_hook == "custom-hook":
        assert repaired.returncode == 2
        assert post_commit.read_bytes() == prior
        assert (installed / "pre-commit").read_bytes() == prior
    else:
        assert repaired.returncode == 0
        assert post_commit.read_bytes() == (sources / "post-commit").read_bytes()


@pytest.mark.parametrize("suffix", [" ", "\t", "\n", "\r"], ids=["space", "tab", "lf", "cr"])
def test_trailing_whitespace_worktree_has_its_own_marker(installed_repo, tmp_path, suffix):
    repo, env, evidence = installed_repo
    sync(repo, env)
    normal = tmp_path / "linked"
    trailing_space = tmp_path / ("linked" + suffix)
    git(repo, env, "worktree", "add", "-qb", "normal", str(normal))
    git(repo, env, "worktree", "add", "-qb", "trailing-space", str(trailing_space))
    marker = mark(normal, repo, env, evidence)
    selected = mark(trailing_space, repo, env, evidence)
    assert selected != marker
    original = marker.read_bytes()
    result = git(trailing_space, env, "commit", "--allow-empty", "-qm", "fixture path with trailing space")
    assert "could not retire the worktree review marker" not in result.stderr
    assert not selected.exists()
    assert marker.read_bytes() == original


def test_installed_hook_does_not_require_a_system_timeout(installed_repo, tmp_path):
    repo, env, evidence = installed_repo
    sync(repo, env)
    shims = tmp_path / "shims"
    shims.mkdir()
    broken_timeout = shims / "timeout"
    broken_timeout.write_text("#!/bin/sh\nexit 125\n")
    broken_timeout.chmod(0o700)
    env["PATH"] = str(shims) + os.pathsep + env["PATH"]
    marker = mark(repo, repo, env, evidence)
    result = git(repo, env, "commit", "--allow-empty", "-qm", "fixture no system timeout")
    assert "could not retire the worktree review marker" not in result.stderr
    assert not marker.exists()


def test_installed_helper_reaps_git_on_discovery_timeout(installed_repo, tmp_path):
    repo, env, evidence = installed_repo
    sync(repo, env)
    marker = mark(repo, repo, env, evidence)
    original = marker.read_bytes()
    shims = tmp_path / "slow-git"
    shims.mkdir()
    witness = tmp_path / "child.pid"
    fake_git = shims / "git"
    fake_git.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$$\" > {shlex.quote(str(witness))}\nexec sleep 30\n")
    fake_git.chmod(0o700)
    env["PATH"] = str(shims) + os.pathsep + env["PATH"]

    helper = repo / ".git/hooks/review_marker_storage.py"
    result = run(repo, env, sys.executable, "-I", str(helper), check=False)
    assert result.returncode == 1
    assert marker.read_bytes() == original
    child = int(witness.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(child, 0)


def test_sync_inventory_accepts_the_regular_installed_helper(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    from deploy_candidates_gate import sync_hook_names

    inventory = (ROOT / "scripts/hooks/sync-hooks.sh").read_text()
    assert "review_marker_storage.py" in sync_hook_names(inventory)
    assert (ROOT / "scripts/hooks/review_marker_storage.py").is_file()
    assert not (ROOT / "scripts/hooks/review_marker_storage.py").is_symlink()
