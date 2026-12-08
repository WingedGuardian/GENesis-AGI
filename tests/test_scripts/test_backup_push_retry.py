"""scripts/lib/backup_push.sh: a transient push failure is retried, bounded.

Driven against a real local bare remote; a `git` shim on PATH fails the first
N pushes the way a TLS timeout does, then hands every call to the real git.
"""

from __future__ import annotations

import shutil
import subprocess
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
LIB = REPO / "scripts" / "lib" / "backup_push.sh"
REAL_GIT = shutil.which("git")


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        [REAL_GIT, *args], cwd=str(cwd), check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    remote = tmp_path / "remote.git"
    _git("init", "--bare", "-q", str(remote), cwd=tmp_path)
    work = tmp_path / "work"
    _git("clone", "-q", str(remote), str(work), cwd=tmp_path)
    _git("config", "user.email", "backup@example.invalid", cwd=work)
    _git("config", "user.name", "backup", cwd=work)
    (work / "a.txt").write_text("one\n")
    _git("add", "a.txt", cwd=work)
    _git("commit", "-q", "-m", "first", cwd=work)
    _git("push", "-q", "-u", "origin", "HEAD", cwd=work)
    (work / "a.txt").write_text("two\n")
    _git("commit", "-q", "-am", "second", cwd=work)
    return work


def _shim(tmp_path: Path, fail_pushes: int, stall: bool = False) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    counter = tmp_path / "push_count"
    counter.write_text("0")
    shim = bin_dir / "git"
    shim.write_text(
        "#!/bin/bash\n"
        'if [ "$1" = push ]; then\n'
        f'  n=$(cat "{counter}"); n=$((n + 1)); echo "$n" > "{counter}"\n'
        + ("  exec sleep 300\n" if stall else "")
        + f'  if [ "$n" -le {fail_pushes} ]; then\n'
        "    echo \"fatal: unable to access 'https://example.invalid/r.git/': SSL connection timeout\" >&2\n"
        "    exit 128\n"
        "  fi\n"
        "fi\n"
        f'exec "{REAL_GIT}" "$@"\n'
    )
    shim.chmod(0o755)
    return bin_dir


def _run(repo: Path, bin_dir: Path, snippet: str, **env: str) -> subprocess.CompletedProcess:
    script = f'set -u\nsource "{LIB}"\nlog() {{ echo "LOG: $*"; }}\n{snippet}\n'
    full_env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": str(repo.parent),
        "GENESIS_BACKUP_PUSH_BACKOFF_S": "0",
        **env,
    }
    return subprocess.run(
        ["bash", "-c", script], cwd=str(repo), env=full_env, capture_output=True, text=True
    )


def _pushes(tmp_path: Path) -> int:
    return int((tmp_path / "push_count").read_text())


def test_a_push_that_works_is_tried_once(repo, tmp_path):
    bin_dir = _shim(tmp_path, fail_pushes=0)
    res = _run(repo, bin_dir, "backup_push_with_retry log; echo rc=$?")
    assert "rc=0" in res.stdout and "LOG:" not in res.stdout
    assert _pushes(tmp_path) == 1
    assert _git("rev-list", "--count", "@{u}..HEAD", cwd=repo) == "0"


def test_a_transient_failure_is_retried_until_the_push_lands(repo, tmp_path):
    bin_dir = _shim(tmp_path, fail_pushes=2)
    res = _run(repo, bin_dir, "backup_push_with_retry log; echo rc=$?")
    assert "rc=0" in res.stdout, res.stdout + res.stderr
    assert _pushes(tmp_path) == 3
    assert res.stdout.count("LOG: WARNING: git push attempt") == 2
    assert _git("rev-list", "--count", "@{u}..HEAD", cwd=repo) == "0"


def test_attempts_are_bounded_and_failure_is_reported(repo, tmp_path):
    bin_dir = _shim(tmp_path, fail_pushes=99)
    res = _run(repo, bin_dir, "backup_push_with_retry log; echo rc=$?")
    assert "rc=1" in res.stdout
    assert _pushes(tmp_path) == 3  # the default
    assert _git("rev-list", "--count", "@{u}..HEAD", cwd=repo) == "1"


def test_the_attempt_count_is_configurable(repo, tmp_path):
    bin_dir = _shim(tmp_path, fail_pushes=99)
    res = _run(
        repo, bin_dir, "backup_push_with_retry log; echo rc=$?", GENESIS_BACKUP_PUSH_ATTEMPTS="5"
    )
    assert "rc=1" in res.stdout
    assert _pushes(tmp_path) == 5


def test_unpushed_count_sees_a_commit_left_by_an_earlier_failed_push(repo, tmp_path):
    bin_dir = _shim(tmp_path, fail_pushes=0)
    assert _run(repo, bin_dir, "backup_unpushed_count").stdout.strip() == "1"
    _run(repo, bin_dir, "backup_push_with_retry log")
    assert _run(repo, bin_dir, "backup_unpushed_count").stdout.strip() == "0"


def test_backup_sh_pushes_only_through_the_helper():
    """Both push paths (a run with changes, and a run left with an earlier
    run's unpushed commits) go through the retrying helper."""
    text = (REPO / "scripts" / "backup.sh").read_text()
    assert "git push" not in text.replace("git push failed", "")
    assert text.count("backup_push_with_retry log") == 2


def test_no_upstream_never_ends_a_set_e_run(tmp_path):
    """backup.sh runs under `set -euo pipefail`: with no upstream the count must
    come back empty and the run must carry on."""
    work = tmp_path / "solo"
    _git("init", "-q", str(work), cwd=tmp_path)
    _git("config", "user.email", "backup@example.invalid", cwd=work)
    _git("config", "user.name", "backup", cwd=work)
    (work / "a.txt").write_text("x\n")
    _git("add", "a.txt", cwd=work)
    _git("commit", "-q", "-m", "only", cwd=work)
    script = (
        f'set -euo pipefail\nsource "{LIB}"\n'
        'n="$(backup_unpushed_count)"\necho "count=[$n]"\necho survived\n'
    )
    res = subprocess.run(["bash", "-c", script], cwd=str(work), capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert "count=[]" in res.stdout and "survived" in res.stdout


def test_a_leading_zero_backoff_is_not_read_as_octal(repo, tmp_path):
    bin_dir = _shim(tmp_path, fail_pushes=99)
    res = _run(
        repo,
        bin_dir,
        "sleep() { :; }; set -e; backup_push_with_retry log || echo rc=$?",
        GENESIS_BACKUP_PUSH_BACKOFF_S="08",
        GENESIS_BACKUP_PUSH_ATTEMPTS="2",
    )
    assert "rc=1" in res.stdout, res.stdout + res.stderr
    assert "retrying in 30s" in res.stdout  # an invalid value falls back to the default


def test_attempts_and_waits_are_capped_whatever_is_configured(repo, tmp_path):
    """The run holds the backup-restore lock: no configured value may stretch
    the retry past 5 tries or a single wait past 120 s."""
    bin_dir = _shim(tmp_path, fail_pushes=99)
    res = _run(
        repo,
        bin_dir,
        'sleep() { echo "SLEPT $1"; }; backup_push_with_retry log; echo rc=$?',
        GENESIS_BACKUP_PUSH_ATTEMPTS="10",
        GENESIS_BACKUP_PUSH_BACKOFF_S="100",
    )
    assert "rc=1" in res.stdout
    assert _pushes(tmp_path) == 3  # 10 is out of range: back to the default
    res = _run(
        repo,
        bin_dir,
        'sleep() { echo "SLEPT $1"; }; backup_push_with_retry log; echo rc=$?',
        GENESIS_BACKUP_PUSH_ATTEMPTS="5",
        GENESIS_BACKUP_PUSH_BACKOFF_S="100",
    )
    sleeps = [int(line.split()[1]) for line in res.stdout.splitlines() if line.startswith("SLEPT")]
    assert sleeps == [100, 120, 120, 120]


def test_a_push_that_hangs_is_stopped_and_still_bounded(repo, tmp_path):
    """The lock-release bound: each try ends at GENESIS_BACKUP_GIT_TIMEOUT, so a
    remote that accepts the connection and never answers cannot hold the run."""
    bin_dir = _shim(tmp_path, fail_pushes=0, stall=True)
    script = f'set -u\nsource "{LIB}"\nlog() {{ echo "LOG: $*"; }}\nbackup_push_with_retry log; echo rc=$?\n'
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": str(repo.parent),
        "GENESIS_BACKUP_PUSH_BACKOFF_S": "0",
        "GENESIS_BACKUP_PUSH_ATTEMPTS": "2",
        "GENESIS_BACKUP_GIT_TIMEOUT": "2",
    }
    start = time.monotonic()
    res = subprocess.run(
        ["bash", "-c", script], cwd=str(repo), env=env, capture_output=True, text=True, timeout=60
    )
    assert "rc=1" in res.stdout, res.stdout + res.stderr
    assert _pushes(tmp_path) == 2
    assert time.monotonic() - start < 30
    assert _git("rev-list", "--count", "@{u}..HEAD", cwd=repo) == "1"
