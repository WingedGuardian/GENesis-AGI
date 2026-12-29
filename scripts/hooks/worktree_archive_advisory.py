#!/usr/bin/env python3
"""Advisory: a command names a worktree the reaper archived; say where it went.

ADVISORY ONLY. It never blocks and never asks: it adds one note to the session's
context and always exits 0.

WHAT IT IS FOR (#2406)
======================
``scripts/worktree_lifecycle.py`` archives a worktree that sat idle past its lane's
floor (merged: 7 days, unmerged: 14) into ``~/.genesis/worktree-trash/`` and appends
a row to ``~/.genesis/worktree-tombstones.jsonl``. A session resumed after that runs
its next command against a path that no longer exists and gets "No such file or
directory", with nothing saying the tree was archived on purpose and can be
restored. This hook reads that index when a command names a missing path (or the
session's own working directory is gone) and adds a note: when it was archived, why
(the lane's idle floor), where the archive is, and the exact restore command. When
the archive itself has since expired, it says so and names the branch and commit
that remain instead.

A PreToolUse note reaches the session together with the command's result, so it
arrives beside the failure it explains and shapes the next step, not this one.

HOW IT DECIDES
==============
A path is a candidate when it is absent on disk: every word of every top-level
command segment that holds a ``/`` (an ``--opt=VALUE`` word gives its value; a
trailing ``:line[:col]`` is dropped), plus the payload's ``cwd``. For each, the
FIRST missing ancestor is looked up as an ``original_path`` in the index (byte
prefilter on the writer's own JSON encoding, then a parse of only the matching
rows). Among a path's archive rows the newest whose archive still exists wins; if
none survives, the newest row is reported as expired. ``event`` rows (expiring,
deleted, expired) carry no ``original_path`` and never match.

WHAT IT CANNOT SEE (it stays silent, never guesses)
===================================================
- a command the parser reports blind (``shell_parse.analyze_checked``), or any
  command holding a heredoc;
- a relative word when the command changes directory anywhere (``cd``, ``pushd``):
  only absolute and ``~`` words count then;
- ``$VAR`` or backtick words (only ``~`` is expanded);
- a path inside a nested ``bash -c`` or subshell (top-level segments only);
- a path the writer stored under another spelling (through a symlink, say): the
  index is matched exactly;
- an index that is missing, a symlink, or unreadable.
Dispatched sessions do not load the repository's settings, so they never run this;
the sessions that meet an archived worktree are foreground sessions resumed after
days idle.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Wrapped: an advisory must never turn a broken helper into a refused command.
try:
    from hook_input import read_payload, tool_input
    from hook_output import print_json_bounded
    from shell_parse import analyze_checked

    _IMPORT_ERROR: Exception | None = None
except Exception as _exc:  # noqa: BLE001 - advisory: degrade to silence
    _IMPORT_ERROR = _exc

# Copied, and pinned equal to worktree_lifecycle's by a test: importing that
# 5,000-line script into every Bash call is not worth two integers.
MERGED_STALE_DAYS = 7
UNMERGED_STALE_DAYS = 14

_HEREDOC = re.compile(r"(?<!<)<<(?!<)")
_CD_VERBS = frozenset({"cd", "pushd", "popd"})
_LINE_SUFFIX = re.compile(r":\d+(?::\d+)?$")
_MAX_CANDIDATES = 20
_MAX_NOTES = 3


def _recover_script(root: Path | None = None) -> Path:
    """The MAIN checkout's lifecycle script: recovery takes its repository root from
    the script's own location, so a linked worktree's copy is the wrong one to run.
    ``root`` is this hook's checkout (a test passes a synthetic one)."""
    root = root or Path(__file__).resolve().parents[2]
    dot_git = root / ".git"
    if dot_git.is_file():
        try:
            text = dot_git.read_text(encoding="utf-8").strip()
            if text.startswith("gitdir:"):
                gitdir = Path(text.removeprefix("gitdir:").strip())
                if not gitdir.is_absolute():
                    gitdir = (root / gitdir).resolve()
                common = gitdir.parent.parent  # <common>/worktrees/<name>
                if common.name == ".git" and (common.parent / "scripts").is_dir():
                    root = common.parent
        except OSError:
            pass
    return root / "scripts" / "worktree_lifecycle.py"


def _index_path() -> Path:
    # The writer's own resolution (worktree_lifecycle.TOMBSTONE_INDEX).
    return Path.home() / ".genesis" / "worktree-tombstones.jsonl"


def _words(command: str, cwd: str | None) -> list[str]:
    if "/" not in command or _HEREDOC.search(command):
        return []
    segments, blind = analyze_checked(command)
    if blind is not None:
        return []
    moved = any(seg.exe in _CD_VERBS for seg in segments)
    out: list[str] = []
    for seg in segments:
        if seg.depth:
            continue
        for word in list(seg.argv or [])[1:]:
            if word.startswith("-") and "=" in word:
                word = word.split("=", 1)[1]
            if "/" not in word or "$" in word or "`" in word or "://" in word:
                continue
            word = _LINE_SUFFIX.sub("", word)
            if word.startswith("~"):
                word = os.path.expanduser(word)
            if not os.path.isabs(word):
                if moved or not cwd:
                    continue
                word = os.path.join(cwd, word)
            out.append(os.path.normpath(word))
    return out


def _first_missing(path: str) -> str | None:
    """The highest ancestor of ``path`` that is missing while its parent exists."""
    if os.path.lexists(path):
        return None
    current = path
    while True:
        parent = os.path.dirname(current)
        if parent == current:
            return None
        if os.path.lexists(parent):
            return current
        current = parent


def _archives(lines: list[bytes], path: str) -> list[dict]:
    needle = b'"original_path": ' + json.dumps(path).encode()
    rows = []
    for line in lines:
        if needle not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and not row.get("event") and row.get("original_path") == path:
            rows.append(row)
    return rows


def _alive(row: dict) -> bool:
    """Whether ``--recover`` can still find this entry: its archive, or the stub
    ``--compact-trash`` leaves in its place (worktree_lifecycle ``COMPACTED_SUFFIX``),
    which restores the tree at its pinned commit."""
    stored = row.get("stored_at")
    if isinstance(stored, str) and stored and os.path.lexists(stored):
        return True
    name = row.get("name")
    trash = Path.home() / ".genesis" / "worktree-trash"
    return (
        isinstance(name, str) and bool(name) and os.path.lexists(trash / f"{name}.compacted.json")
    )


def _pick(rows: list[dict]) -> tuple[dict, bool]:
    """(row, still recoverable): the newest recoverable entry, else the newest."""
    rows = sorted(rows, key=lambda r: str(r.get("trashed_at") or ""), reverse=True)
    for row in rows:
        if _alive(row):
            return row, True
    return rows[0], False


def _note_for(path: str, row: dict, alive: bool) -> str:
    when = str(row.get("trashed_at") or "")[:10] or "an unknown date"
    lane = row.get("lane")
    if lane == "merged":
        why = f"its branch was merged and it sat idle at least {MERGED_STALE_DAYS} days"
    elif lane == "unmerged":
        why = f"its branch was unmerged and it sat idle at least {UNMERGED_STALE_DAYS} days"
    else:
        why = "it sat idle past the reaper's floor"
    head = f"`{path}` is a worktree the reaper archived on {when}: {why}."
    if alive:
        name = str(row.get("name") or "")
        command = f"python3 {shlex.quote(str(_recover_script()))} --recover={shlex.quote(name)}"
        stored = row.get("stored_at")
        if isinstance(stored, str) and stored and os.path.lexists(stored):
            where = f"The archive is at `{stored}`."
        else:
            where = "The archive was compacted; it comes back detached at its pinned commit."
        return (
            f"{head} {where} Restore it with `{command}`. If you meant to start a new "
            "worktree at this path, ignore this."
        )
    branch = row.get("branch") or "(detached)"
    commit = str(row.get("commit") or "")[:12] or "unknown"
    return (
        f"{head} The archive has since expired, so it cannot be restored; what remains is "
        f"branch `{branch}` at commit `{commit}`, if either still exists in the repository."
    )


def _advisory(command: str, cwd: str | None) -> str | None:
    candidates = _words(command, cwd)
    if isinstance(cwd, str) and cwd:
        candidates.append(os.path.normpath(cwd))
    missing: list[str] = []
    for path in candidates[:_MAX_CANDIDATES]:
        top = _first_missing(path)
        if top and top not in missing:
            missing.append(top)
    if not missing:
        return None
    index_path = _index_path()
    if index_path.is_symlink():
        return None
    try:
        lines = index_path.read_bytes().splitlines()
    except OSError:
        return None
    notes = []
    for path in missing:
        rows = _archives(lines, path)
        if rows:
            notes.append(_note_for(path, *_pick(rows)))
        if len(notes) >= _MAX_NOTES:
            break
    return "\n".join(notes) or None


def main() -> int:
    if _IMPORT_ERROR is not None:
        print(f"worktree_archive_advisory: import failed: {_IMPORT_ERROR!r}", file=sys.stderr)
        return 0
    try:
        payload = read_payload()
        command = (tool_input(payload) or {}).get("command")
        if not isinstance(command, str):
            return 0
        cwd = payload.get("cwd")
        note = _advisory(command, cwd if isinstance(cwd, str) else None)
        if note:
            print_json_bounded(
                {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": note}},
                text_keys=("hookSpecificOutput.additionalContext",),
            )
    except Exception as exc:  # noqa: BLE001 - advisory: never interfere with a command
        print(f"worktree_archive_advisory: {type(exc).__name__}: {exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
