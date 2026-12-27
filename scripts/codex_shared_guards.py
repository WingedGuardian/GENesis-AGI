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
POST_TOOL_USE = sys.argv[1:] == ["--post"]
sys.path.insert(0, str(ROOT / "scripts/hooks"))
try:
    from codex_validator_adapter import (
        INLINE_BASH_SAFETY,
        ApprovalRequired,
        child_result,
        load_json,
    )
    from codex_validator_guard import MAX_PAYLOAD_BYTES, Refused
    from codex_validator_patch import patch_targets
    from review_state import GIT_ENV_UNSET
    from shell_parse import mentions
except Exception as exc:
    prefix = "Warning" if POST_TOOL_USE else "BLOCKED"
    print(f"{prefix}: Shared Genesis guard could not load its dependencies ({type(exc).__name__}).", file=sys.stderr)
    raise SystemExit(1 if POST_TOOL_USE else 2) from None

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
    "builder_guard": 60,
    "pre_push_privacy_review": 30,
    "issue_premise_gate": 10,
    "capped_read_advisory": 10,
    "rm_trash_advisory": 10,
    "pr_close_advisory": 10,
    "worktree_archive_advisory": 10,
}
MAIN_CHECKOUT_TIMEOUT = 30
FILE_GUARDS = {"main_checkout_guard": MAIN_CHECKOUT_TIMEOUT, "secrets_env_access_guard": 15}
OVERALL_TIMEOUT = 65
# A native Bash response can contain 1 MiB of output before JSON escaping.
# Allow room for that expansion and the metadata; guards only need the latter.
MAX_POST_PAYLOAD_BYTES = 8 * MAX_PAYLOAD_BYTES
_GIT_COMMANDS = re.compile(r"(?<![\w.-])(?:git(?:-[\w-]+)?|gh)(?![\w.-])")


def prepare(payload: object) -> list[tuple[list[str], dict, int]]:
    if not isinstance(payload, dict) or payload.get("hook_event_name") not in ("PreToolUse", "PostToolUse"):
        raise Refused("Unreadable Codex tool event")
    post = payload["hook_event_name"] == "PostToolUse"
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    cwd = payload.get("cwd")
    if not isinstance(cwd, str) or not Path(cwd).is_absolute() or (not post and not Path(cwd).is_dir()):
        raise Refused("Could not establish the Codex tool's working directory")
    if not isinstance(command, str) or not command.strip():
        raise Refused("Could not read the Codex tool action")

    def call(name: str, event: dict, timeout: int) -> tuple[list[str], dict, int]:
        return [sys.executable, str(ROOT / "scripts/hooks" / f"{name}.py")], event, timeout

    if payload.get("tool_name") == "Bash":
        session_id, call_id = payload.get("session_id"), payload.get("tool_use_id")
        checkout_checks = []
        if all(isinstance(value, str) and value for value in (session_id, call_id)):
            # A call ID alone can repeat across sessions and clients sharing a Genesis home.
            snapshot = {**payload, "tool_use_id": "codex:" + json.dumps([session_id, call_id])}
            snapshot.pop("tool_response", None)
            checkout_checks.append(call("main_checkout_guard", snapshot, MAIN_CHECKOUT_TIMEOUT))
        if post:
            return checkout_checks
        if any(os.environ.get(key) for key in GIT_ENV_UNSET) and mentions(command, _GIT_COMMANDS):
            raise Refused("Run Git or GitHub CLI without inherited Git selection overrides.")
        return checkout_checks + [call(name, payload, timeout) for name, timeout in SHELL_GUARDS.items()] + [
            (shlex.split(INLINE_BASH_SAFETY), payload, 10),
        ]
    if post or payload.get("tool_name") != "apply_patch":
        raise Refused("Unsupported Codex tool for shared guards")
    calls = []
    for name in patch_targets(command):
        # Keep the native path lexical. Each shared guard resolves it according
        # to its own policy, including symlinks and tracked main-checkout files.
        target = Path(cwd) / name
        event = {**payload, "tool_name": "Write", "tool_input": {"file_path": str(target)}}
        calls.extend(call(guard, event, timeout) for guard, timeout in FILE_GUARDS.items())
    return calls


async def run_guard(argv: list[str], payload: dict, timeout: int, *, require_allow: bool = False) -> str:
    env = {**os.environ, "CLAUDE_PROJECT_DIR": str(ROOT)}
    # The project hook already chose the primary root and interpreter. Invoke
    # children there without having the launcher reinterpret a separate gitdir.
    for key in GIT_ENV_UNSET:
        env.pop(key, None)
    # Keep the caller's dispatch marker. The validator runner intentionally
    # clears it for its separate owner-supervised profile.
    event = payload.get("hook_event_name", "PreToolUse")
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, cwd=ROOT if event == "PostToolUse" else payload["cwd"],
        env=env, start_new_session=True,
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
            raise RuntimeError(f"Guard exited with status {child.returncode}")
        return child_result(child.returncode, out, err, event, require_allow=require_allow)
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
        try:
            async with slots:
                return await run_guard(*call)
        except ApprovalRequired as exc:
            # Wait for the privacy advisory and any hard denial before handing over.
            return exc
        except Refused:
            raise
        except TimeoutError:
            return f"Warning: shared Genesis guard {guard_name(call[0])} timed out."
        except Exception as exc:
            return f"Warning: shared Genesis guard {guard_name(call[0])} failed ({type(exc).__name__})."

    tasks = [asyncio.create_task(invoke(call)) for call in prepare(payload)]
    if not tasks:
        return ""
    try:
        done, pending = await asyncio.wait(tasks, timeout=OVERALL_TIMEOUT, return_when=asyncio.FIRST_EXCEPTION)
        outcomes = [task.exception() or task.result() for task in tasks if task in done]
        notes = "\n".join(result for result in outcomes if isinstance(result, str) and result)
        denial = next((result for result in outcomes
                       if isinstance(result, Refused) and not isinstance(result, ApprovalRequired)), None)
        if denial is None and pending:
            denial = Refused("Shared Genesis guard checks did not finish before the dispatcher deadline.")
        reasons = ([str(denial)] if denial is not None else
                   [str(result) for result in outcomes if isinstance(result, ApprovalRequired)])
        if reasons:
            raise Refused("\n\n".join(reasons + ([notes] if notes else [])))
        return notes
    finally:
        for task in tasks:
            if not task.done() and not task.cancelling():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def guard_name(argv: list[str]) -> str:
    if argv[0] == sys.executable:
        return Path(argv[1]).stem
    if argv[0] == "bash":
        return "inline shell safety"
    return Path(argv[0]).name


def main() -> int:
    event = "PostToolUse" if POST_TOOL_USE else "PreToolUse"
    max_payload = MAX_POST_PAYLOAD_BYTES if POST_TOOL_USE else MAX_PAYLOAD_BYTES
    try:
        raw = sys.stdin.buffer.read(max_payload + 1)
        if len(raw) > max_payload:
            raise Refused("Codex hook input exceeds its size limit")
        payload = load_json(raw)
        if not isinstance(payload, dict) or payload.get("hook_event_name") != event:
            raise Refused(f"Unreadable Codex {event} event")
        context = asyncio.run(evaluate(payload))
    except Refused as exc:
        if not POST_TOOL_USE:
            print(f"BLOCKED: {exc}", file=sys.stderr)
            return 2
        context = f"Warning: main-checkout advisory could not check the action. {exc}"
    except Exception as exc:
        if not POST_TOOL_USE:
            print(f"BLOCKED: Shared Genesis guard could not check the action ({type(exc).__name__}).", file=sys.stderr)
            return 2
        context = f"Warning: main-checkout advisory could not check the action ({type(exc).__name__})."
    if context:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": context}}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
