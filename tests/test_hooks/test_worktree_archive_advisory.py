"""worktree_archive_advisory: a note when a command names an archived worktree.

Every case runs the real hook as a subprocess with HOME pointed at a synthetic
tree, so the index location, the existence checks and the JSON output are the ones
production runs. No case reads or writes the real index.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
HOOK = REPO / "scripts" / "hooks" / "worktree_archive_advisory.py"
_GIT = REPO / ".git"
# Run from a linked worktree, the command names the MAIN checkout's script.
MAIN = (
    Path(_GIT.read_text().split("gitdir:", 1)[1].strip()).parent.parent.parent
    if _GIT.is_file()
    else REPO
)
RECOVER = MAIN / "scripts" / "worktree_lifecycle.py"


def _row(
    home: Path,
    name: str,
    wt: str,
    *,
    lane="unmerged",
    when="2026-12-01T10:00:00+00:00",
    alive=True,
    **extra,
) -> dict:
    stored = home / ".genesis" / "worktree-trash" / f"{name}.tar.gz"
    if alive:
        stored.parent.mkdir(parents=True, exist_ok=True)
        stored.write_text("archive")
    row = {
        "name": name,
        "original_path": str(home / wt),
        "branch": f"fix/{name}",
        "commit": "5ec8c46d52519ecb9744e227d9c07c6fcd268d66",
        "lane": lane,
        "trashed_at": when,
        "stored_at": str(stored),
        **extra,
    }
    return row


def _write_index(home: Path, rows: list[dict]) -> Path:
    index = home / ".genesis" / "worktree-tombstones.jsonl"
    index.parent.mkdir(parents=True, exist_ok=True)
    # The writer's own encoding (worktree_lifecycle._publish_record).
    index.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows))
    return index


@pytest.fixture
def home(tmp_path: Path) -> Path:
    h = tmp_path / "home"
    (h / "repo/.claude/worktrees").mkdir(parents=True)
    (h / "repo/.claude/worktrees/live/src").mkdir(parents=True)
    return h


def _run(home: Path, command: str, cwd: Path | str | None = None, *, stdin: str | None = None):
    env = {k: v for k, v in os.environ.items() if k != "GENESIS_HOME"}
    env["HOME"] = str(home)
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "cwd": str(cwd or home / "repo"),
    }
    return subprocess.run(
        [sys.executable, str(HOOK)],
        input=stdin if stdin is not None else json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )


def _note(res) -> str | None:
    assert res.returncode == 0, res.stderr
    if not res.stdout.strip():
        return None
    out = json.loads(res.stdout)
    assert out["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
    assert "permissionDecision" not in out["hookSpecificOutput"]
    return out["hookSpecificOutput"]["additionalContext"]


WT = "repo/.claude/worktrees/old"


def test_archived_path_gets_the_exact_recover_command(home):
    _write_index(home, [_row(home, "old-20261201", WT)])
    note = _note(_run(home, f"cd {home / WT} && git status"))
    assert note is not None
    assert "archived on 2026-12-01" in note and "unmerged" in note and "14 days" in note
    assert f"python3 {RECOVER} --recover=old-20261201" in note


@pytest.mark.parametrize(
    "command",
    [
        "git -C {wt}/src status",
        "cat {wt}/src/x.py:12:4",
        "pytest --rootdir={wt} tests",
        "ls .claude/worktrees/old/src",
    ],
)
def test_path_spellings_inside_an_archived_tree(home, command):
    _write_index(home, [_row(home, "old-20261201", WT)])
    assert "--recover=old-20261201" in (_note(_run(home, command.format(wt=home / WT))) or "")


def test_a_deleted_cwd_is_itself_a_candidate(home):
    _write_index(home, [_row(home, "old-20261201", WT, lane="merged")])
    note = _note(_run(home, "git status", cwd=home / WT))
    assert note and "merged" in note and "7 days" in note


def test_expired_archive_names_branch_and_commit_not_a_recover_command(home):
    _write_index(home, [_row(home, "old-20261201", WT, alive=False)])
    note = _note(_run(home, f"ls {home / WT}"))
    assert "expired" in note and "fix/old-20261201" in note and "5ec8c46d5251" in note
    assert "--recover" not in note


def test_a_compacted_entry_is_still_recoverable(home):
    _write_index(home, [_row(home, "old-20261201", WT, alive=False)])
    stub = home / ".genesis" / "worktree-trash" / "old-20261201.compacted.json"
    stub.parent.mkdir(parents=True, exist_ok=True)
    stub.write_text("{}")
    note = _note(_run(home, f"ls {home / WT}"))
    assert "--recover=old-20261201" in note and "compacted" in note and "expired" not in note


def _hook_module():
    sys.path.insert(0, str(REPO / "scripts" / "hooks"))
    import worktree_archive_advisory as hook

    return hook


def _layout(tmp_path: Path) -> tuple[Path, Path]:
    main = tmp_path / "main"
    (main / "scripts").mkdir(parents=True)
    (main / ".git" / "worktrees" / "wt").mkdir(parents=True)
    linked = tmp_path / "linked"
    linked.mkdir()
    return main, linked


def test_recover_script_from_the_main_checkout(tmp_path):
    main, _ = _layout(tmp_path)
    assert _hook_module()._recover_script(main) == main / "scripts" / "worktree_lifecycle.py"


def test_recover_script_from_a_linked_worktree_absolute_gitdir(tmp_path):
    main, linked = _layout(tmp_path)
    (linked / ".git").write_text(f"gitdir: {main / '.git' / 'worktrees' / 'wt'}\n")
    assert _hook_module()._recover_script(linked) == main / "scripts" / "worktree_lifecycle.py"


def test_recover_script_from_a_linked_worktree_relative_gitdir(tmp_path):
    main, linked = _layout(tmp_path)
    (linked / ".git").write_text("gitdir: ../main/.git/worktrees/wt\n")
    assert _hook_module()._recover_script(linked) == main / "scripts" / "worktree_lifecycle.py"


@pytest.mark.parametrize("content", ["garbage", "gitdir: /nowhere/x/worktrees/wt", ""])
def test_recover_script_falls_back_to_its_own_checkout(tmp_path, content):
    _, linked = _layout(tmp_path)
    (linked / ".git").write_text(content)
    assert _hook_module()._recover_script(linked) == linked / "scripts" / "worktree_lifecycle.py"


def test_newest_surviving_archive_wins(home):
    _write_index(
        home,
        [
            _row(home, "old-a", WT, when="2026-11-01T00:00:00+00:00"),
            _row(home, "old-b", WT, when="2026-12-01T00:00:00+00:00", alive=False),
        ],
    )
    note = _note(_run(home, f"ls {home / WT}"))
    assert "--recover=old-a" in note and "2026-11-01" in note


def test_newest_row_wins_among_survivors(home):
    _write_index(
        home,
        [
            _row(home, "old-a", WT, when="2026-11-01T00:00:00+00:00"),
            _row(home, "old-b", WT, when="2026-12-01T00:00:00+00:00"),
        ],
    )
    assert "--recover=old-b" in _note(_run(home, f"ls {home / WT}"))


def test_leading_dash_and_long_names_are_bound_and_whole(home):
    long_name = "x" * 200
    _write_index(
        home, [_row(home, "-odd", WT), _row(home, long_name, "repo/.claude/worktrees/long")]
    )
    assert "--recover=-odd" in _note(_run(home, f"ls {home / WT}"))
    assert f"--recover={long_name}" in _note(_run(home, f"ls {home}/repo/.claude/worktrees/long"))


@pytest.mark.parametrize(
    "command",
    [
        "ls {home}/repo/.claude/worktrees/live/src",  # exists
        "ls {home}/repo/.claude/worktrees/never-was",  # missing, not in the index
        "git log origin/main",
        "curl https://example.com/a/b",
        "cd {home}/repo && ls .claude/worktrees/old",  # relative after a cd
        "cat <<EOF\n{home}/repo/.claude/worktrees/old\nEOF",
        "ls $X/.claude/worktrees/old",
        "bash -c 'ls {home}/repo/.claude/worktrees/old'",
        "ls {home}/repo/.claude/worktrees/old 'unterminated",  # blind parse
    ],
)
def test_silent_cases(home, command):
    _write_index(home, [_row(home, "old-20261201", WT)])
    assert _note(_run(home, command.format(home=home))) is None


def test_recovered_path_is_silent(home):
    _write_index(home, [_row(home, "old-20261201", WT)])
    (home / WT).mkdir(parents=True)
    assert _note(_run(home, f"ls {home / WT}")) is None


def test_event_rows_never_match(home):
    _write_index(
        home,
        [
            {"event": "expired", "name": "old-20261201", "at": "2026-12-02"},
            {
                "event": "expiring",
                "name": "old-20261201",
                "stored_at": "/x",
                "lane": "unmerged",
                "branch": "b",
            },
            # an event row that carried the path would still not be an archive
            {**_row(home, "old-20261201", WT), "event": "expiring"},
        ],
    )
    assert _note(_run(home, f"ls {home / WT}")) is None


def test_legacy_row_without_lane(home):
    row = _row(home, "old-20261201", WT)
    del row["lane"]
    _write_index(home, [row])
    assert "idle past the reaper" in _note(_run(home, f"ls {home / WT}"))


@pytest.mark.parametrize("shape", ["missing", "symlink", "malformed"])
def test_bad_index_is_silent(home, tmp_path, shape):
    index = home / ".genesis" / "worktree-tombstones.jsonl"
    index.parent.mkdir(parents=True, exist_ok=True)
    if shape == "symlink":
        real = tmp_path / "real.jsonl"
        real.write_text(json.dumps(_row(home, "old-20261201", WT), sort_keys=True) + "\n")
        index.symlink_to(real)
    elif shape == "malformed":
        index.write_text('{"original_path": ' + json.dumps(str(home / WT)) + ", broken\n")
    assert _note(_run(home, f"ls {home / WT}")) is None


@pytest.mark.parametrize("stdin", ["", "not json", "[]", '{"tool_input": {"command": 7}}'])
def test_bad_payloads_exit_zero_silently(home, stdin):
    res = _run(home, "", stdin=stdin)
    assert res.returncode == 0 and not res.stdout.strip()


def test_day_floors_match_the_reaper():
    sys.path.insert(0, str(REPO / "scripts"))
    sys.path.insert(0, str(REPO / "scripts" / "hooks"))
    import worktree_archive_advisory as hook
    import worktree_lifecycle as wl

    assert (hook.MERGED_STALE_DAYS, hook.UNMERGED_STALE_DAYS) == (
        wl.MERGED_STALE_DAYS,
        wl.UNMERGED_STALE_DAYS,
    )
