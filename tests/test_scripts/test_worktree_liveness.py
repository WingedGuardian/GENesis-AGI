"""Tests for scripts/worktree_liveness.py — three-signal liveness check.

Each test builds a real git repo, requires every setup command to succeed,
and asserts the exact exit code and signal text — a test that accepts
either outcome cannot catch a broken signal. The script subprocess runs
with HOME pointed at an isolated fake home, so its Genesis DB
(``~/genesis/data/genesis.db``) and session dirs (``~/.genesis/sessions``)
are fixtures, never the developer's real state.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "worktree_liveness.py"


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    """Run git in *cwd*, requiring success (a silently-failed fixture setup
    must fail the test, not degrade it into accepting any outcome)."""
    proc = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, timeout=30
    )
    assert proc.returncode == 0, f"git {args} failed in {cwd}:\n{proc.stderr}"
    return proc


def _dead_pid() -> int:
    """A pid that is (now) not alive: a short-lived child's, already reaped."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=30)
    return proc.pid


def _live_pid() -> subprocess.Popen:
    """A live process that is neither the test process nor the script's
    parent (the script runs as this test process's child, so its parent pid
    is this process's pid -- a lock on that pid is 'own', see the own-lock
    test). The caller must terminate it."""
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])


# ---------------------------------------------------------------------------
# Helper: run the script, optionally under an isolated HOME / extra env
# ---------------------------------------------------------------------------

def _run_script(
    worktree_path: str,
    home: Path | None = None,
    extra_env: dict[str, str] | None = None,
) -> tuple[int, str]:
    """Run the liveness script on *worktree_path*; return (exit_code, stderr)."""
    env = dict(os.environ)
    if home is not None:
        env["HOME"] = str(home)
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        [sys.executable, str(_SCRIPT), worktree_path],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )
    return proc.returncode, proc.stderr


# ---------------------------------------------------------------------------
# Fixtures: a real repo with origin/main set, and an isolated HOME
# ---------------------------------------------------------------------------

@pytest.fixture
def bare_worktree(tmp_path: Path) -> Path:
    """A real repo on branch feature/foo whose origin/main is the initial
    commit, so ``origin/main..HEAD`` is a valid (initially empty) range."""
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    _git(repo_dir, "init", "--initial-branch", "main")
    _git(repo_dir, "config", "user.email", "test@example.com")
    _git(repo_dir, "config", "user.name", "Test User")
    (repo_dir / "tracked.txt").write_text("hello\n")
    _git(repo_dir, "add", "tracked.txt")
    _git(repo_dir, "commit", "-m", "feat: initial")
    _git(repo_dir, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(repo_dir, "checkout", "-b", "feature/foo")
    return repo_dir


@pytest.fixture
def fake_home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    return home


# ---------------------------------------------------------------------------
# Helper: mock sqlite heartbeat responses
# ---------------------------------------------------------------------------

def _mock_db_with_heartbeat(db_path: Path, session_id: str, staleness_minutes: int = -5) -> None:
    """Write a heartbeat row into the Genesis DB so the script's heartbeat check
    finds it 'live' (staleness < 10 min).  A negative staleness means the heartbeat
    is *fresh* relative to 'now'."""
    import sqlite3
    from datetime import datetime, timedelta
    from urllib.request import pathname2url

    db_path.parent.mkdir(parents=True, exist_ok=True)
    if not db_path.exists():
        db_path.write_text("")

    # Open in read-write to create the DB and ensure the table exists
    uri = f"file:{pathname2url(str(db_path))}?mode=rw"
    conn = sqlite3.connect(uri, timeout=10, uri=True)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS session_heartbeats "
            "(cc_session_id TEXT, updated_at TEXT)"
        )
        utc_now = datetime.now(UTC)
        stale = utc_now - timedelta(minutes=staleness_minutes)
        conn.execute(
            "INSERT OR REPLACE INTO session_heartbeats (cc_session_id, updated_at) VALUES (?, ?)",
            (session_id, stale.isoformat()),
        )
        conn.commit()
    finally:
        conn.close()


def _db_path(home: Path) -> Path:
    return home / "genesis" / "data" / "genesis.db"


def _commit_with_trailer(repo: Path, session_id: str = "aaaaaaaa") -> None:
    _git(
        repo, "commit", "--allow-empty",
        "-m", "feat: with trailer",
        "-m", f"Genesis-Session: {session_id}",
    )


def _add_locked_worktree(repo: Path, dest: Path, branch: str, pid: int) -> Path:
    """Create a real linked worktree and lock it with a claim for *pid*."""
    _git(repo, "worktree", "add", str(dest), "-b", branch)
    gitdir_out = _git(dest, "rev-parse", "--git-dir").stdout.strip()
    gitdir = Path(gitdir_out)
    if not gitdir.is_absolute():
        gitdir = dest / gitdir
    locked_file = gitdir / "locked"
    locked_file.write_text(f"Claimed by a live Claude Code session (pid {pid})\n")
    assert locked_file.is_file()
    return dest


# ---------------------------------------------------------------------------
# Test: all signals dead -> exit 0, with the evidence printed
# ---------------------------------------------------------------------------

def test_all_signals_dead_exit_zero(bare_worktree: Path, fake_home: Path) -> None:
    exit_code, stderr = _run_script(str(bare_worktree), home=fake_home)
    assert exit_code == 0, f"expected exit 0, got {exit_code}\nstderr={stderr!r}"
    assert "Genesis-Session trailer: none" in stderr
    assert "Lock: none" in stderr
    assert "safe to write" in stderr


# ---------------------------------------------------------------------------
# Test: Genesis-Session trailer + fresh heartbeat -> exit 1
# ---------------------------------------------------------------------------

def test_genesis_trailer_live_heartbeat_exit_nonzero(
    bare_worktree: Path, fake_home: Path
) -> None:
    _commit_with_trailer(bare_worktree, "aaaaaaaa")
    _mock_db_with_heartbeat(_db_path(fake_home), "aaaaaaaa", staleness_minutes=-5)

    exit_code, stderr = _run_script(str(bare_worktree), home=fake_home)
    assert exit_code == 1, f"expected exit 1, got {exit_code}\nstderr={stderr!r}"
    assert "Genesis-Session trailer live: Genesis-Session: aaaaaaaa" in stderr
    assert "safe to write" not in stderr


def test_trailer_unreadable_heartbeat_unknown_not_safe(
    bare_worktree: Path, fake_home: Path
) -> None:
    """A trailer whose heartbeat cannot be read (DB present but unreadable
    schema) is unknown — non-zero, named, and never 'safe to write'."""
    _commit_with_trailer(bare_worktree, "aaaaaaaa")
    db_path = _db_path(fake_home)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.write_text("")  # readable file, but no session_heartbeats table

    exit_code, stderr = _run_script(str(bare_worktree), home=fake_home)
    assert exit_code == 1, f"expected exit 1, got {exit_code}\nstderr={stderr!r}"
    assert "UNKNOWN" in stderr
    assert "aaaaaaaa" in stderr
    assert "safe to write" not in stderr


def test_git_location_env_overrides_ignored(
    bare_worktree: Path, fake_home: Path, tmp_path: Path
) -> None:
    """GIT_DIR/GIT_WORK_TREE inherited from the caller must not redirect the
    script's git calls to another repository."""
    other = tmp_path / "other-repo"
    other.mkdir()
    _git(other, "init", "--initial-branch", "main")
    _git(other, "config", "user.email", "test@example.com")
    _git(other, "config", "user.name", "Test User")
    (other / "tracked.txt").write_text("other\n")
    _git(other, "add", "tracked.txt")
    _git(other, "commit", "-m", "feat: other initial")
    _git(other, "update-ref", "refs/remotes/origin/main", "HEAD")
    _commit_with_trailer(other, "bbbbbbbb")
    _mock_db_with_heartbeat(_db_path(fake_home), "bbbbbbbb", staleness_minutes=-5)

    exit_code, stderr = _run_script(
        str(bare_worktree),
        home=fake_home,
        extra_env={
            "GIT_DIR": str(other / ".git"),
            "GIT_WORK_TREE": str(other),
            "GIT_INDEX_FILE": str(other / ".git" / "index"),
        },
    )
    assert exit_code == 0, f"expected exit 0, got {exit_code}\nstderr={stderr!r}"
    assert "Genesis-Session trailer: none" in stderr
    assert "bbbbbbbb" not in stderr


# ---------------------------------------------------------------------------
# Tests: recent_files.json — live, stale, and sibling exclusion
# ---------------------------------------------------------------------------

def _recent_files_home(fake_home: Path, session_id: str, entries: list[str]) -> None:
    session_dir = fake_home / ".genesis" / "sessions" / session_id
    session_dir.mkdir(parents=True, exist_ok=True)
    (session_dir / "recent_files.json").write_text(json.dumps(entries))


def test_recent_files_live_exit_nonzero(bare_worktree: Path, fake_home: Path) -> None:
    """A recent_files entry *beneath* the worktree (a file path, as the
    producer writes) with a fresh heartbeat exits non-zero."""
    session_id = "11111111-2222-3333-4444-555555555555"
    nested = bare_worktree / "src" / "a.py"
    nested.parent.mkdir()
    nested.write_text("x = 1\n")
    _recent_files_home(fake_home, session_id, [str(nested)])
    _mock_db_with_heartbeat(_db_path(fake_home), session_id, staleness_minutes=-5)

    exit_code, stderr = _run_script(str(bare_worktree), home=fake_home)
    assert exit_code == 1, f"expected exit 1, got {exit_code}\nstderr={stderr!r}"
    assert "recent_files.json LIVE" in stderr
    assert str(nested) in stderr
    assert "safe to write" not in stderr


def test_recent_files_stale_reported_but_dead(bare_worktree: Path, fake_home: Path) -> None:
    """A stale recent_files match is still reported (entry + status) while
    the overall verdict stays dead/exit 0."""
    session_id = "11111111-2222-3333-4444-555555555555"
    nested = bare_worktree / "src" / "a.py"
    nested.parent.mkdir()
    nested.write_text("x = 1\n")
    _recent_files_home(fake_home, session_id, [str(nested)])
    _mock_db_with_heartbeat(_db_path(fake_home), session_id, staleness_minutes=60)

    exit_code, stderr = _run_script(str(bare_worktree), home=fake_home)
    assert exit_code == 0, f"expected exit 0, got {exit_code}\nstderr={stderr!r}"
    assert "recent_files.json stale" in stderr
    assert str(nested) in stderr
    assert "safe to write" in stderr


def test_recent_files_sibling_not_matched(
    bare_worktree: Path, fake_home: Path, tmp_path: Path
) -> None:
    """task-other/... is not beneath task, even with a fresh heartbeat."""
    session_id = "11111111-2222-3333-4444-555555555555"
    sibling_file = tmp_path / "repo-other" / "src" / "a.py"
    sibling_file.parent.mkdir(parents=True)
    sibling_file.write_text("x = 1\n")
    _recent_files_home(fake_home, session_id, [str(sibling_file)])
    _mock_db_with_heartbeat(_db_path(fake_home), session_id, staleness_minutes=-5)

    exit_code, stderr = _run_script(str(bare_worktree), home=fake_home)
    assert exit_code == 0, f"expected exit 0, got {exit_code}\nstderr={stderr!r}"
    assert "recent_files.json" not in stderr


# ---------------------------------------------------------------------------
# Tests: worktree lock — live claim, dead claim, per-worktree selection
# ---------------------------------------------------------------------------

def test_lock_live_claim_pid_exit_nonzero(
    bare_worktree: Path, fake_home: Path, tmp_path: Path
) -> None:
    sleeper = _live_pid()
    try:
        wt = _add_locked_worktree(bare_worktree, tmp_path / "wt-live", "feature/live", sleeper.pid)

        exit_code, stderr = _run_script(str(wt), home=fake_home)
        assert exit_code == 1, f"expected exit 1, got {exit_code}\nstderr={stderr!r}"
        assert "Claim lock LIVE" in stderr
        assert f"(pid {sleeper.pid})" in stderr
        assert "safe to write" not in stderr
    finally:
        sleeper.terminate()
        sleeper.wait(timeout=30)


def test_lock_own_parent_pid_treated_as_own(
    bare_worktree: Path, fake_home: Path, tmp_path: Path
) -> None:
    """A claim lock naming the calling session's parent process is its own
    lock, not another session's (issue #4389 correction). The script runs as
    this test process's child, so its parent pid is this process's pid."""
    wt = _add_locked_worktree(bare_worktree, tmp_path / "wt-own", "feature/own", os.getpid())

    exit_code, stderr = _run_script(str(wt), home=fake_home)
    assert exit_code == 0, f"expected exit 0, got {exit_code}\nstderr={stderr!r}"
    assert "treated as own" in stderr
    assert "Claim lock LIVE" not in stderr
    assert "safe to write" in stderr


def test_lock_selection_matches_requested_worktree(
    bare_worktree: Path, fake_home: Path, tmp_path: Path
) -> None:
    """With an earlier dead claim and a later live one, each worktree must
    be judged by its own lock — not the first lock in the listing."""
    dead = _dead_pid()
    sleeper = _live_pid()
    try:
        wt_dead = _add_locked_worktree(
            bare_worktree, tmp_path / "wt-dead", "feature/dead", dead
        )
        wt_live = _add_locked_worktree(
            bare_worktree, tmp_path / "wt-live2", "feature/live2", sleeper.pid
        )

        exit_code, stderr = _run_script(str(wt_live), home=fake_home)
        assert exit_code == 1, f"expected exit 1 for live wt, got {exit_code}\nstderr={stderr!r}"
        assert "Claim lock LIVE" in stderr

        exit_code, stderr = _run_script(str(wt_dead), home=fake_home)
        assert exit_code == 0, f"expected exit 0 for dead wt, got {exit_code}\nstderr={stderr!r}"
        assert f"(pid {dead} not alive)" in stderr
        assert f"(pid {{{dead}}} not alive)" not in stderr  # no literal placeholder
        assert "safe to write" in stderr
    finally:
        sleeper.terminate()
        sleeper.wait(timeout=30)


# ---------------------------------------------------------------------------
# Test: dirty reporting — spaced filenames whole, renames to destination,
# untracked files excluded, tracked-dirty alone exits 1 (uncommitted work)
# ---------------------------------------------------------------------------

def test_dirty_spaced_tracked_file_and_untracked_excluded(
    bare_worktree: Path, fake_home: Path
) -> None:
    spaced = bare_worktree / "my file.txt"
    spaced.write_text("hello\n")
    _git(bare_worktree, "add", "my file.txt")
    _git(bare_worktree, "commit", "-m", "feat: spaced file")
    spaced.write_text("hello\ndirty\n")
    (bare_worktree / "untracked.txt").write_text("new\n")

    exit_code, stderr = _run_script(str(bare_worktree), home=fake_home)
    # Tracked-dirty alone is uncommitted work: exit non-zero, say so clearly,
    # and never call it safe to write.
    assert exit_code == 1, f"expected exit 1, got {exit_code}\nstderr={stderr!r}"
    assert "dirty files:" in stderr
    assert "my file.txt" in stderr
    assert "untracked.txt" not in stderr
    assert "uncommitted changes present" in stderr
    assert "safe to write" not in stderr


def test_dirty_rename_reports_destination(
    bare_worktree: Path, fake_home: Path
) -> None:
    (bare_worktree / "old name.txt").write_text("hello\n")
    _git(bare_worktree, "add", "old name.txt")
    _git(bare_worktree, "commit", "-m", "feat: old name")
    _git(bare_worktree, "mv", "old name.txt", "new name.txt")

    exit_code, stderr = _run_script(str(bare_worktree), home=fake_home)
    assert exit_code == 1, f"expected exit 1, got {exit_code}\nstderr={stderr!r}"
    assert "new name.txt" in stderr
    assert "old name.txt" not in stderr
    assert "uncommitted changes present" in stderr
    assert "safe to write" not in stderr


# ---------------------------------------------------------------------------
# Test: no Genesis-Session trailer on origin.main..HEAD -> exit 0
# ---------------------------------------------------------------------------

def test_no_trailer_exit_zero(bare_worktree: Path, fake_home: Path) -> None:
    exit_code, stderr = _run_script(str(bare_worktree), home=fake_home)
    assert exit_code == 0, f"expected exit 0 when no trailer, got {exit_code}\nstderr={stderr!r}"
    assert "Genesis-Session trailer: none" in stderr
    assert "safe to write" in stderr


# ---------------------------------------------------------------------------
# Test: script works with multiple worktrees
# ---------------------------------------------------------------------------

def test_multiple_worktrees(bare_worktree: Path, fake_home: Path, tmp_path: Path) -> None:
    other = tmp_path / "other_worktree"
    _git(bare_worktree, "worktree", "add", str(other), "-b", "feature/other")
    exit_code_1, _ = _run_script(str(bare_worktree), home=fake_home)
    exit_code_2, _ = _run_script(str(other), home=fake_home)
    assert exit_code_1 == 0, f"expected exit 0 for first worktree, got {exit_code_1}"
    assert exit_code_2 == 0, f"expected exit 0 for second worktree, got {exit_code_2}"


def test_git_log_failure_fails_closed(bare_worktree: Path, fake_home: Path) -> None:
    """A failed trailer lookup (no origin/main ref, so `git log` errors) must
    fail closed: exit non-zero, never read as 'no trailer' / safe to write."""
    _git(bare_worktree, "update-ref", "-d", "refs/remotes/origin/main")

    exit_code, stderr = _run_script(str(bare_worktree), home=fake_home)
    assert exit_code == 1, f"expected exit 1, got {exit_code}\nstderr={stderr!r}"
    assert "trailer lookup FAILED" in stderr
    assert "safe to write" not in stderr


# ---------------------------------------------------------------------------
# Test: origin.main..HEAD range does not see a main-only trailer commit
# ---------------------------------------------------------------------------

def test_origin_main_range_avoids_merge(bare_worktree: Path, fake_home: Path) -> None:
    """A trailer commit that exists only on main (origin/main .. not on the
    feature branch) must not make the feature worktree look live."""
    _git(bare_worktree, "checkout", "main")
    _commit_with_trailer(bare_worktree, "aaaaaaaa")
    _git(bare_worktree, "update-ref", "refs/remotes/origin/main", "main")
    _git(bare_worktree, "checkout", "feature/foo")
    _git(bare_worktree, "commit", "--allow-empty", "-m", "feat: feature only")
    _mock_db_with_heartbeat(_db_path(fake_home), "aaaaaaaa", staleness_minutes=-5)

    exit_code, stderr = _run_script(str(bare_worktree), home=fake_home)
    assert exit_code == 0, f"expected exit 0, got {exit_code}\nstderr={stderr!r}"
    assert "Genesis-Session trailer: none" in stderr
    assert "safe to write" in stderr


# ---------------------------------------------------------------------------
# Test: fenced (quarantined) Genesis DB is never opened
# ---------------------------------------------------------------------------

def test_db_connect_ro_refuses_fenced_database(monkeypatch: pytest.MonkeyPatch) -> None:
    """A fenced (quarantined) Genesis DB is never opened (fail-closed)."""
    import importlib.util
    import types

    spec = importlib.util.spec_from_file_location("worktree_liveness_under_test", _SCRIPT)
    wl = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(wl)

    fake = types.ModuleType("db_admission_check")
    fake.database_is_fenced = lambda path: True
    monkeypatch.setitem(sys.modules, "db_admission_check", fake)

    assert wl._db_connect_ro(Path("/nonexistent/genesis.db")) is None
