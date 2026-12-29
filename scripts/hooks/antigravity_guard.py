#!/usr/bin/env python3
"""Translate native Antigravity PreToolUse events into Genesis guard checks."""

import json
import os
import sys
from pathlib import Path

from main_checkout_guard import _Git, is_tracked_checkout_write
from secrets_env_access_guard import _touches_bounded

_MAX_INPUT = 4 * 1024 * 1024
_FILE_TOOLS = {"read_file", "write_file", "edit_file"}


def _shell_starts_in_primary(git: _Git, cwd: Path, primary: Path) -> bool:
    if not cwd.is_relative_to(primary):
        return False
    # A linked worktree can be physically nested under the primary checkout.
    result = git.run(str(cwd), "rev-parse", "--absolute-git-dir", "--is-inside-work-tree")
    if result.returncode:
        raise ValueError("Could not classify shell working directory")
    git_dir, inside = os.fsdecode(result.stdout).rstrip("\n").rsplit("\n", 1)
    return inside != "true" or not Path(git_dir).resolve().is_relative_to(
        primary / ".git" / "worktrees"
    )


def _denial(payload: dict, primary: Path) -> str | None:
    if payload["hookEventName"] != "PreToolUse":
        raise ValueError("Unexpected hook event")
    call = payload["toolCall"]
    name = call["name"]
    if name != "run_command" and name not in _FILE_TOOLS:
        raise ValueError("Unexpected tool name")
    argument = call["args"]["CommandLine" if name == "run_command" else "Path"]
    if not isinstance(argument, str) or not argument.strip() or "\0" in argument:
        raise ValueError("Invalid tool argument")
    cwd = Path(payload["cwd"])
    if not cwd.is_absolute():
        raise ValueError("Expected an absolute tool working directory")
    cwd = cwd.resolve(strict=True)
    os.chdir(cwd)
    os.environ["CLAUDE_PROJECT_DIR"] = str(primary)

    git = _Git()
    if name == "run_command":
        if _shell_starts_in_primary(git, cwd, primary):
            return "Run terminal commands from a linked worktree instead of the Genesis primary checkout."
        if _touches_bounded([], argument):
            return "Genesis blocks access to secrets.env or a command it cannot safely check."
        return None

    target = cwd / Path(argument).expanduser()
    if _touches_bounded([str(target)], ""):
        return "Genesis blocks access to secrets.env or a path it cannot safely check."
    if name != "read_file" and is_tracked_checkout_write(git, primary, target):
        return "This would edit a tracked file in the Genesis primary checkout. Use a linked worktree."
    return None


def main() -> None:
    try:
        primary = Path(sys.argv[1]).resolve(strict=True)
        if not (primary / ".git").is_dir():
            raise ValueError("Invalid primary checkout")
        raw = sys.stdin.buffer.read(_MAX_INPUT + 1)
        if len(raw) > _MAX_INPUT:
            raise ValueError("Tool payload exceeds hook limit")
        reason = _denial(json.loads(raw), primary)
    except Exception:  # noqa: BLE001 — Antigravity requires exit 0 and an explicit denial.
        reason = "Genesis safety hook could not check this tool call."

    reply = {"decision": "deny", "reason": reason} if reason else {"decision": "allow"}
    print(json.dumps(reply))


if __name__ == "__main__":
    main()
