"""Tests for the archived-worktree notice (#2406).

Covers the shared reader/formatter (`worktree_archive_notice`) and its
PreToolUse surface in `worktree_cwd_guard`: a command naming a path inside a
worktree the reaper archived is ALLOWED (exit 0) with an advisory naming when
the tree was archived, on which lane, how many days cold it was, and the exact
`--recover` command. Exit codes and the removal verdicts are unchanged.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_NOTICE_SCRIPT = _ROOT / "scripts" / "hooks" / "worktree_archive_notice.py"
_GUARD_SCRIPT = _ROOT / "scripts" / "hooks" / "worktree_cwd_guard.py"

_spec = importlib.util.spec_from_file_location("worktree_archive_notice_t", _NOTICE_SCRIPT)
notice = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = notice
_spec.loader.exec_module(notice)


def _record(original: Path, *, name: str = "wt-old-20261201", days_ago: float = 3,
            lane: str = "unmerged", age_days: float | None = 21.4) -> dict:
    when = datetime.now(UTC) - timedelta(days=days_ago)
    record = {
        "original_path": str(original),
        "branch": "feat/x",
        "commit": "a" * 40,
        "detached": False,
        "trashed_at": when.isoformat(),
        "lane": lane,
        "merge_method": "",
        "name": name,
        "stored_at": f"/trash/{name}.tar.gz",
        "archive": f"/trash/{name}.tar.gz",
    }
    if age_days is not None:
        record["age_days"] = age_days
    return record


def _index(tmp_path: Path, rows: list[dict]) -> Path:
    path = tmp_path / "worktree-tombstones.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


# --- format_notice -----------------------------------------------------------


def test_format_notice_carries_when_lane_days_cold_and_recovery():
    text = notice.format_notice(_record(Path("/some/wt-old")))
    assert "/some/wt-old" in text
    assert "archived by the worktree reaper" in text
    assert "unmerged lane" in text
    assert "21d cold" in text
    assert "--recover wt-old-20261201" in text
    assert "not deleted" in text


def test_format_notice_omits_days_cold_for_a_legacy_record():
    """Archives recorded before `age_days` existed must not be given a number
    the tombstone does not hold."""
    text = notice.format_notice(_record(Path("/some/wt-old"), age_days=None))
    assert "cold" not in text
    assert "unmerged lane" in text
    assert "--recover wt-old-20261201" in text


def test_format_notice_does_not_let_fields_forge_lines():
    record = _record(Path("/some/wt-old\nFORGED"), lane="x\nFORGED LANE")
    text = notice.format_notice(record)
    assert "FORGED\n" not in text
    assert "lane" not in text.split("FORGED")[-1] or "FORGED LANE" not in text


def test_format_notice_quotes_an_entry_name_with_a_space():
    text = notice.format_notice(_record(Path("/some/wt"), name="wt old-20261201"))
    assert "--recover 'wt old-20261201'" in text


# --- archived_worktrees: the log semantics -----------------------------------


def test_deleted_archive_is_not_offered_for_recovery(tmp_path):
    original = tmp_path / "wt-old"
    rows = [
        _record(original),
        {"event": "deleted", "name": "wt-old-20261201", "at": "2026-12-02T00:00:00+00:00"},
    ]
    assert notice.archived_worktrees(_index(tmp_path, rows)) == {}


def test_expiring_alone_does_not_remove_the_archive(tmp_path):
    """`expiring` is written BEFORE the deletion, which can fail; only the
    positive `deleted` record is terminal (mirrors the reaper's retry path)."""
    original = tmp_path / "wt-old"
    rows = [
        _record(original),
        {"event": "expiring", "name": "wt-old-20261201", "at": "2026-12-02T00:00:00+00:00"},
    ]
    assert list(notice.archived_worktrees(_index(tmp_path, rows))) == [notice._norm(str(original))]


def test_recovered_path_is_no_longer_archived(tmp_path):
    original = tmp_path / "wt-old"
    original.mkdir()
    assert notice.archived_worktrees(_index(tmp_path, [_record(original)])) == {}


def test_later_record_for_the_same_path_wins(tmp_path):
    original = tmp_path / "wt-old"
    rows = [_record(original, name="wt-old-20260101"), _record(original, name="wt-old-20261201")]
    got = notice.archived_worktrees(_index(tmp_path, rows))
    assert got[notice._norm(str(original))]["name"] == "wt-old-20261201"


def test_missing_index_reads_as_nothing_archived(tmp_path):
    assert notice.archived_worktrees(tmp_path / "absent.jsonl") == {}
    assert notice.notice_for_command("ls /somewhere", tmp_path, tmp_path / "absent.jsonl") is None


# --- archives_for_command ----------------------------------------------------


@pytest.fixture
def archived(tmp_path):
    original = tmp_path / "wt-old"
    return tmp_path, original, _index(tmp_path, [_record(original)])


@pytest.mark.parametrize("cmd", [
    "git -C {p} status",
    "cd {p} && git status",
    "ls {p}/src/genesis",
    "python3 -m pytest {p}/tests/test_x.py -q",
    "git -C {p} log --oneline -3",
])
def test_command_naming_the_tree_or_inside_it_matches(archived, cmd):
    tmp_path, original, index = archived
    got = notice.archives_for_command(cmd.format(p=original), tmp_path, index)
    assert [r["name"] for r in got] == ["wt-old-20261201"]


def test_relative_referral_matches_from_the_parent_cwd(archived):
    tmp_path, original, index = archived
    got = notice.archives_for_command("cd wt-old && git status", tmp_path, index)
    assert [r["name"] for r in got] == ["wt-old-20261201"]
    got = notice.archives_for_command("ls wt-old/src", tmp_path, index)
    assert [r["name"] for r in got] == ["wt-old-20261201"]


def test_unrelated_command_matches_nothing(archived):
    tmp_path, original, index = archived
    assert notice.archives_for_command("git status", tmp_path, index) == []
    assert notice.archives_for_command(f"ls {tmp_path}/other-tree", tmp_path, index) == []
    assert notice.archives_for_command("", tmp_path, index) == []


def test_notice_for_command_none_without_a_match(archived):
    tmp_path, original, index = archived
    assert notice.notice_for_command("echo hello", tmp_path, index) is None
    text = notice.notice_for_command(f"cd {original}", tmp_path, index)
    assert text is not None and "--recover wt-old-20261201" in text


# --- recent_archives ---------------------------------------------------------


def test_recent_archives_window_and_order(tmp_path):
    a = _record(tmp_path / "wt-a", name="wt-a-1", days_ago=2)
    b = _record(tmp_path / "wt-b", name="wt-b-1", days_ago=40)
    c = _record(tmp_path / "wt-c", name="wt-c-1", days_ago=1)
    got = notice.recent_archives(days=30, index_path=_index(tmp_path, [a, b, c]))
    assert [r["name"] for r in got] == ["wt-c-1", "wt-a-1"]


# --- the guard surface (subprocess, real hook contract) ----------------------


def _run_guard(home: Path, command: str, cwd: Path) -> subprocess.CompletedProcess:
    payload = json.dumps({
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "cwd": str(cwd),
        "tool_input": {"command": command},
    })
    env = {**os.environ, "HOME": str(home)}
    env.pop("CLAUDE_TOOL_INPUT", None)
    return subprocess.run(
        [sys.executable, str(_GUARD_SCRIPT)],
        input=payload, capture_output=True, text=True, timeout=30, cwd=str(cwd), env=env,
    )


@pytest.fixture
def guard_home(tmp_path):
    home = tmp_path / "home"
    genesis = home / ".genesis"
    genesis.mkdir(parents=True)
    original = tmp_path / "wt-old"
    record = _record(original)
    (genesis / "worktree-tombstones.jsonl").write_text(
        json.dumps(record) + "\n", encoding="utf-8")
    return home, tmp_path, original


def test_guard_advises_on_an_archived_path_and_allows(guard_home):
    home, cwd, original = guard_home
    result = _run_guard(home, f"git -C {original} status", cwd)
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    context = payload["hookSpecificOutput"]["additionalContext"]
    assert str(original) in context
    assert "unmerged lane" in context
    assert "21d cold" in context
    assert "--recover wt-old-20261201" in context
    assert "permissionDecision" not in payload["hookSpecificOutput"]


def test_guard_advises_without_the_word_worktree(guard_home):
    """The referral that strands a session is usually `cd <path>`; nothing in
    it need contain the substring the removal gate keys on."""
    home, cwd, original = guard_home
    result = _run_guard(home, f"cd {original}", cwd)
    assert result.returncode == 0, result.stderr
    assert "--recover wt-old-20261201" in result.stdout


def test_guard_silent_for_existing_and_unrelated_paths(guard_home):
    home, cwd, original = guard_home
    existing = cwd / "repo"
    existing.mkdir()
    for command in (f"git -C {existing} status", "ls -la", f"ls {cwd}/nope"):
        result = _run_guard(home, command, cwd)
        assert result.returncode == 0, result.stderr
        assert result.stdout == "", (command, result.stdout)


def test_guard_still_blocks_a_removal_of_an_archived_tree(guard_home):
    home, cwd, original = guard_home
    result = _run_guard(home, f"git worktree remove {original}", cwd)
    assert result.returncode == 2
    assert "BLOCKED" in result.stderr
