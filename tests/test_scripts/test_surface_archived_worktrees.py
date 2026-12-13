"""E2E: the surface_archived_worktrees SessionStart hook (#2406).

A session that resumes after the reaper archived its worktree sees one notice
per recent archive at SessionStart, once per session id; a second start with
the same id is silent, and a different session is told again.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "surface_archived_worktrees.py"


def _record(original: Path, *, name: str = "wt-old-20261201", days_ago: float = 3) -> dict:
    when = datetime.now(UTC) - timedelta(days=days_ago)
    return {
        "original_path": str(original),
        "branch": "feat/x",
        "commit": "a" * 40,
        "detached": False,
        "trashed_at": when.isoformat(),
        "lane": "unmerged",
        "merge_method": "",
        "age_days": 21.4,
        "name": name,
        "stored_at": f"/trash/{name}.tar.gz",
        "archive": f"/trash/{name}.tar.gz",
    }


def _run(home: Path, sid: str, extra_env: dict | None = None) -> subprocess.CompletedProcess:
    payload = json.dumps({
        "session_id": sid,
        "cwd": str(home),
        "source": "resume",
        "hook_event_name": "SessionStart",
    })
    env = {**os.environ, "HOME": str(home)}
    env.pop("GENESIS_CC_SESSION", None)
    env.pop("GENESIS_ARCHIVED_WORKTREES_DISABLED", None)
    env.update(extra_env or {})
    return subprocess.run(
        [sys.executable, str(_SCRIPT)],
        input=payload, capture_output=True, text=True, timeout=30,
        cwd=str(home), env=env,
    )


@pytest.fixture
def home_with_archive(tmp_path):
    home = tmp_path / "home"
    genesis = home / ".genesis"
    genesis.mkdir(parents=True)
    original = tmp_path / "wt-old"
    (genesis / "worktree-tombstones.jsonl").write_text(
        json.dumps(_record(original)) + "\n", encoding="utf-8")
    return home, original


def test_resumed_session_is_told_once(home_with_archive):
    home, original = home_with_archive
    first = _run(home, "session-a")
    assert first.returncode == 0, first.stderr
    assert str(original) in first.stdout
    assert "unmerged lane" in first.stdout
    assert "21d cold" in first.stdout
    assert "--recover wt-old-20261201" in first.stdout

    second = _run(home, "session-a")
    assert second.returncode == 0, second.stderr
    assert second.stdout == "", second.stdout

    other = _run(home, "session-b")
    assert "--recover wt-old-20261201" in other.stdout


def test_old_archive_is_not_surfaced(tmp_path):
    home = tmp_path / "home"
    genesis = home / ".genesis"
    genesis.mkdir(parents=True)
    (genesis / "worktree-tombstones.jsonl").write_text(
        json.dumps(_record(tmp_path / "wt-old", days_ago=90)) + "\n", encoding="utf-8")
    result = _run(home, "session-a")
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""


def test_no_tombstone_is_silent(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    result = _run(home, "session-a")
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""


def test_background_session_is_not_told(home_with_archive):
    home, _original = home_with_archive
    result = _run(home, "session-a", {"GENESIS_CC_SESSION": "1"})
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""


def test_kill_switch_and_unsafe_session_id_are_silent(home_with_archive):
    home, _original = home_with_archive
    assert _run(home, "session-a", {"GENESIS_ARCHIVED_WORKTREES_DISABLED": "1"}).stdout == ""
    assert _run(home, "../evil").stdout == ""
