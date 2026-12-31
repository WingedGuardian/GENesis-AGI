"""Select and run existing guards for a Genesis hook event."""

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

from guard_contract import INLINE_BASH_SAFETY, ApprovalRequired, Refused, child_result
from shell_parse import mentions

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from review_state import GIT_ENV_UNSET  # noqa: E402

GuardCall = tuple[list[str], dict, int]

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
_GIT_COMMANDS = re.compile(r"(?<![\w.-])(?:git(?:-[\w-]+)?|gh)(?![\w.-])")


def prepare_event(event: dict, *, snapshot_id: str | None = None) -> list[GuardCall]:
    """Plan guards for a normalized Bash or Write event."""
    phase = event["hook_event_name"]
    if phase not in ("PreToolUse", "PostToolUse"):
        raise Refused("Unsupported Genesis guard phase")
    post = phase == "PostToolUse"

    def call(name: str, data: dict, timeout: int) -> GuardCall:
        return [sys.executable, str(ROOT / "scripts/hooks" / f"{name}.py")], data, timeout

    if event["tool_name"] == "Bash":
        checkout_checks = []
        if snapshot_id is not None:
            snapshot = {**event, "tool_use_id": snapshot_id}
            snapshot.pop("tool_response", None)
            checkout_checks.append(call("main_checkout_guard", snapshot, MAIN_CHECKOUT_TIMEOUT))
        if post:
            return checkout_checks
        if any(os.environ.get(key) for key in GIT_ENV_UNSET) and mentions(event["tool_input"]["command"], _GIT_COMMANDS):
            raise Refused("Run Git or GitHub CLI without inherited Git selection overrides.")
        return checkout_checks + [call(name, event, timeout) for name, timeout in SHELL_GUARDS.items()] + [
            (shlex.split(INLINE_BASH_SAFETY), event, 10),
        ]
    if not post and event["tool_name"] == "Write":
        return [call(guard, event, timeout) for guard, timeout in FILE_GUARDS.items()]
    raise Refused("Unsupported Genesis guard event")


async def run_guard(argv: list[str], payload: dict, timeout: int, *, require_allow: bool = False,
                    budget_check: bool = False) -> str:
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
        if budget_check:
            # The ordinary budget launcher emits a plain token, not hook JSON.
            if child.returncode == 0 and out.strip() == b"allow":
                return ""
            if child.returncode == 2 and out.strip() == b"deny":
                raise Refused(err.decode(errors="replace").strip() or "Review budget denied the action.")
            raise Refused("Review budget did not confirm the action. Stop and raise this with the owner.")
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


async def evaluate(calls: list[GuardCall]) -> str:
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

    tasks = [asyncio.create_task(invoke(call)) for call in calls]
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
