"""Tests for scripts/hooks/holdout_fence.py (advisory fence around a holdout).

The hook runs as a real subprocess (the hook contract) with HOME and
GENESIS_HOME pointed at a temporary directory holding a synthetic holdout.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / "scripts" / "hooks" / "holdout_fence.py"
STEP_LINE = "from genesis.autonomy.approval_gate import AutonomousCliApprovalGate"
EXPECT_LINE = "the exact expected output line that is well over forty characters"

HOLDOUT_MD = f"""# Holdout

## H-01 first
Protects: something
Touches: scripts/hooks/x.py
Expect-before: PASS
Steps:
```sh
{STEP_LINE}
```
Expect:
```
{EXPECT_LINE}
```
"""


@pytest.fixture
def home(tmp_path: Path) -> Path:
    gh = tmp_path / ".genesis"
    (gh / "holdout").mkdir(parents=True)
    (gh / "holdout" / "HOLDOUT.md").write_text(HOLDOUT_MD)
    return tmp_path


def _env(home: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "GENESIS_HOME"}
    env["HOME"] = str(home)
    env["GENESIS_HOME"] = str(home / ".genesis")
    return env


def _log_rows(log: Path) -> list[dict]:
    return [json.loads(ln) for ln in log.read_text().splitlines()] if log.exists() else []


def _rows(home: Path) -> list[dict]:
    logs = home / ".genesis" / "logs"
    return _log_rows(logs / "holdout-exposures.jsonl") + _log_rows(
        logs / "holdout-fence-activity.jsonl"
    )


def _run(home: Path, event: str, payload: dict) -> tuple[str, list[dict]]:
    proc = subprocess.run(
        [sys.executable, str(HOOK), event],
        input=json.dumps(payload),
        env=_env(home),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout, _rows(home)


def _note(stdout: str) -> str:
    if not stdout.strip():
        return ""
    return json.loads(stdout)["hookSpecificOutput"]["additionalContext"]


def _pre(tool: str, tool_input: dict, **extra) -> dict:
    return {"session_id": "s1", "tool_name": tool, "tool_input": tool_input, "cwd": "/", **extra}


def _post(tool: str, response, tool_input=None, **extra) -> dict:
    return {
        "session_id": "s1",
        "tool_name": tool,
        "tool_input": tool_input or {},
        "tool_response": response,
        **extra,
    }


GH = "~/.genesis"


# _is_transcript_tree_grep test commands
# (a) blocked: actual recursive grep over transcript trees
_TRANSCRIPT_TREE_GREP_BLOCKED = [
    "grep -r PATTERN ~/.claude/projects/",
    "grep -rn x ~/.genesis/sessions/",
    'cd ~/.claude/projects && grep -r x .',
    'grep -r "/*" ~/.claude/projects/',  # globbed grep
]

# (a) allowed: heredoc or python3 -c whose text contains grep and a path
_TRANSCRIPT_TREE_GREP_ALLOWED = [
    # Heredoc with grep text
    "grep -r x ~/.claude/projects passed via heredoc body",
    # python3 -c with grep text in the string
    'python3 -c "import os; print(os.path.expanduser(\'~/.claude/projects\'))"',
    # echo with grep text
    "echo 'grep -r x ~/.claude/projects'",
    # Single file grep (not recursive)
    "grep x ~/.claude/projects/single.jsonl",
]


def _is_transcript_tree_grep(command: str) -> bool:
    """Imported from holdout_fence for testing."""
    from holdout_fence import _is_transcript_tree_grep as _itc

    return _itc(command)


@pytest.mark.parametrize("command", _TRANSCRIPT_TREE_GREP_BLOCKED)
def test__is_transcript_tree_grep_blocks_recursive_grep_over_transcript_trees(home, command):
    """Actual recursive grep over transcript trees should be blocked."""
    assert _is_transcript_tree_grep(command) is True


@pytest.mark.parametrize("command", _TRANSCRIPT_TREE_GREP_ALLOWED)
def test__is_transcript_tree_grep_allows_heredoc_and_python3_c(home, command):
    """Heredoc bodies and python3 -c strings with grep mentions should be allowed."""
    assert _is_transcript_tree_grep(command) is False
