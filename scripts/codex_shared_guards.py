#!/usr/bin/env python3
"""Apply Genesis shell and file guard decisions to ordinary Codex tool calls."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shlex
import signal
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/hooks"))
try:
    from codex_validator_adapter import INLINE_BASH_SAFETY, child_result, load_json
    from codex_validator_guard import MAX_PAYLOAD_BYTES, Refused
    from codex_validator_patch import patch_targets
    from review_state import GIT_ENV_UNSET
    from shell_parse import mentions
except Exception as exc:
    print(f"BLOCKED: Shared Genesis guard could not load its dependencies ({type(exc).__name__}).", file=sys.stderr)
    raise SystemExit(2) from None

# Use the shared Claude hook budgets with additional startup time for the
# secrets guard's unattended observation write. Leave time for cleanup before
# the ordinary Codex hook's outer deadline.
SHELL_GUARDS = {
    "destructive_command_guard": 10,
    "git_discard_guard": 10,
    "protected_paths_guard": 10,
    "worktree_cwd_guard": 10,
    "secrets_env_access_guard": 15,
    "credential_surface_hook": 10,
    "repo_routing_guard": 10,
    "git_push_guard": 60,
    "full_suite_guard": 10,
    "tmux_kill_server_guard": 10,
    "pipe_status_guard": 10,
}
FILE_GUARDS = {"main_checkout_guard": 30, "secrets_env_access_guard": 15}
OVERALL_TIMEOUT = 65
_GIT_COMMANDS = re.compile(r"(?<![\w.-])(?:git(?:-[\w-]+)?|gh)(?![\w.-])")


def prepare(payload: object) -> list[tuple[list[str], dict, int]]:
    if not isinstance(payload, dict) or payload.get("hook_event_name") != "PreToolUse":
        raise Refused("Unreadable Codex PreToolUse event")
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    cwd = payload.get("cwd")
    if not isinstance(cwd, str) or not Path(cwd).is_absolute() or not Path(cwd).is_dir():
        raise Refused("Could not establish the Codex tool's working directory")
    if not isinstance(command, str) or not command.strip():
        raise Refused("Could not read the Codex tool action")

    def call(name: str, event: dict, timeout: int) -> tuple[list[str], dict, int]:
        return [sys.executable, str(ROOT / "scripts/hooks" / f"{name}.py")], event, timeout

    if payload.get("tool_name") == "Bash":
        if any(os.environ.get(key) for key in GIT_ENV_UNSET) and mentions(command, _GIT_COMMANDS):
            raise Refused("Run Git or GitHub CLI without inherited Git selection overrides.")
        return [call(name, payload, timeout) for name, timeout in SHELL_GUARDS.items()] + [
            (shlex.split(INLINE_BASH_SAFETY), payload, 10),
        ]
    if payload.get("tool_name") != "apply_patch":
        raise Refused("Unsupported Codex tool for shared guards")
    calls = []
    for name in patch_targets(command):
        # Keep the native path lexical. Each shared guard resolves it according
        # to its own policy, including symlinks and tracked main-checkout files.
        target = Path(cwd) / name
        event = {**payload, "tool_name": "Write", "tool_input": {"file_path": str(target)}}
        calls.extend(call(guard, event, timeout) for guard, timeout in FILE_GUARDS.items())
    return calls


async def run_guard(argv: list[str], payload: dict, timeout: int) -> str:
    env = {**os.environ, "CLAUDE_PROJECT_DIR": str(ROOT)}
    # The project hook already chose the primary root and interpreter. Invoke
    # children there without having the launcher reinterpret a separate gitdir.
    for key in GIT_ENV_UNSET:
        env.pop(key, None)
    # Keep the caller's dispatch marker. The validator runner intentionally
    # clears it for its separate owner-supervised profile.
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, cwd=payload["cwd"], env=env, start_new_session=True,
    ))
    child = communication = None
    try:
        try:
            child = await asyncio.shield(spawn)
        except asyncio.CancelledError:
            child = await spawn
            raise
        communication = asyncio.create_task(child.communicate(json.dumps(payload).encode()))
        out, err = await asyncio.wait_for(asyncio.shield(communication), timeout)
        if child.returncode not in (0, 2):
            raise Refused("A shared Genesis guard failed. Stop and raise this with the owner.")
        return child_result(child.returncode, out, err)
    except TimeoutError:
        name = Path(argv[1]).stem if argv[0] == sys.executable else "inline shell safety"
        raise Refused(f"Shared Genesis guard {name} timed out. Stop and raise this with the owner.") from None
    finally:
        if child is not None:
            pgid = child.pid
            if pgid > 1:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(pgid, signal.SIGKILL)
            if communication is None:
                await child.wait()
            else:
                await communication


async def evaluate(payload: object) -> str:
    # Fork and import contention consumed the per-guard budget in capped
    # native sessions when all shell children started at once.
    slots = asyncio.Semaphore(4)

    async def invoke(call):
        async with slots:
            return await run_guard(*call)

    tasks = [asyncio.create_task(invoke(call)) for call in prepare(payload)]
    try:
        notes = await asyncio.wait_for(asyncio.gather(*tasks), OVERALL_TIMEOUT)
        return "\n".join(note for note in notes if note)
    finally:
        for task in tasks:
            if not task.done() and not task.cancelling():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def main() -> int:
    try:
        raw = sys.stdin.buffer.read(MAX_PAYLOAD_BYTES + 1)
        if len(raw) > MAX_PAYLOAD_BYTES:
            raise Refused("Codex hook input exceeds its size limit")
        context = asyncio.run(evaluate(load_json(raw)))
    except Refused as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # A broken guard cannot clear a tool action.
        print(f"BLOCKED: Shared Genesis guard could not check the action ({type(exc).__name__}).", file=sys.stderr)
        return 2
    if context:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": context}}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
