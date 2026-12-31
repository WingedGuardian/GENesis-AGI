#!/usr/bin/env python3
"""Translate native Antigravity tools into the shared Genesis guard contract."""

import asyncio
import json
import os
import sys
from pathlib import Path

import antigravity_advisories as notes
from guard_contract import Refused, load_json
from guard_dispatch import evaluate, prepare_event, run_guard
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


def _text(value):
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise ValueError("Invalid tool argument")
    return value


def prepare(payload, primary, post):
    call = payload["toolCall"]
    name = _text(call["name"])
    args = call.get("args", {})
    if not isinstance(args, dict):
        raise ValueError("Invalid tool arguments")
    if name == "call_mcp_tool" or name.startswith("mcp_"):
        return [], None

    unknown = name not in _FILE_TOOLS and name != "run_command"
    shell = name == "run_command" or (unknown and "CommandLine" in args)
    file = name in _FILE_TOOLS or (unknown and "Path" in args)
    if unknown and not post:
        notes.append(payload, f"Genesis used fallback routing for unknown tool {name}.", unknown=name)
    if not shell and (post or not file):
        return [], None

    cwd = Path(_text(payload["cwd"]))
    if not cwd.is_absolute() or (not post and not cwd.is_dir()):
        raise ValueError("Expected absolute working directory")
    if not post:
        cwd = cwd.resolve(strict=True)
        os.chdir(cwd)
    os.environ["CLAUDE_PROJECT_DIR"] = str(primary)
    git = _Git()
    event = dict(hook_event_name=payload["hookEventName"], cwd=str(cwd),
                 session_id=_text(payload["conversationId"]), tool_use_id=_text(call["id"]))
    calls = []
    # Preserve the three synchronous protections even if an ordinary child fails.
    if file and not post:
        target = cwd / Path(_text(args["Path"])).expanduser()
        if _touches_bounded([str(target)], ""):
            raise Refused("Genesis blocks access to secrets.env or a path it cannot safely check.")
        if name != "read_file":
            if is_tracked_checkout_write(git, primary, target):
                raise Refused("This would edit a tracked file in the Genesis primary checkout. Use a linked worktree.")
            calls.extend(prepare_event(dict(event, tool_name="Write", tool_input={"file_path": str(target)})))
    if not shell:
        return calls, None

    command = _text(args["CommandLine"])
    if not post:
        if _shell_starts_in_primary(git, cwd, primary):
            raise Refused("Run terminal commands from a linked worktree instead of the Genesis primary checkout.")
        if _touches_bounded([], command):
            raise Refused("Genesis blocks access to secrets.env or a command it cannot safely check.")
    event.update(tool_name="Bash", tool_input={"command": command})
    key = "antigravity:" + json.dumps([event["session_id"], event["tool_use_id"]])
    calls.extend(prepare_event(event, snapshot_id=key))
    home = Path(os.environ.get("GENESIS_HOME") or Path.home() / ".genesis")
    if (home / "holdout").is_dir():
        fence = str(primary / "scripts/hooks/holdout_fence.py")
        calls.append(([sys.executable, fence, "post" if post else "pre"],
                      dict(event, tool_response=payload.get("result", "")), 10))
    return calls, None if post else event


async def check(calls, budget):
    if budget is None:
        return await evaluate(calls)
    checker = Path(__file__).with_name("codex_review_stop.py")
    # A budget error must stop the call, outside ordinary child-failure policy.
    ordinary, review = await asyncio.gather(
        evaluate(calls), run_guard([sys.executable, str(checker)], budget, 60, budget_check=True),
        return_exceptions=True,
    )
    if isinstance(ordinary, BaseException):
        raise ordinary
    if isinstance(review, BaseException):
        if isinstance(review, Refused):
            raise Refused("\n".join(filter(None, [str(review), ordinary]))) from review
        raise Refused("Review budget unavailable. Stop and raise this with the owner.") from review
    return ordinary


def validate(phase, value):
    if phase == "PreToolUse":
        if value == {"decision": "allow"}:
            return
        if set(value) == {"decision", "reason"} and value["decision"] == "deny" and _text(value["reason"]):
            return
    elif phase == "PostToolUse" and value == {}:
        return
    elif phase in ("SessionStart", "PreInvocation"):
        if value == {}:
            return
        if set(value) == {"injectSteps"} and isinstance(value["injectSteps"], list):
            for step in value["injectSteps"]:
                if set(step) != {"systemMessage"} or set(step["systemMessage"]) != {"systemMessage"}:
                    raise ValueError("Invalid injection")
                _text(step["systemMessage"]["systemMessage"])
            return
    raise ValueError("Invalid hook response")


def reply(phase, *, reason="", messages=()):
    if phase == "PreToolUse":
        result = {"decision": "deny", "reason": reason} if reason else {"decision": "allow"}
    elif phase in ("SessionStart", "PreInvocation") and messages:
        result = {"injectSteps": [{"systemMessage": {"systemMessage": text}} for text in messages if text]}
    else:
        result = {}
    validate(phase, result)
    if phase == "PreToolUse":
        # The launcher strips this envelope. An older primary only returns a bare decision.
        result = {"genesisGuardV1": result}
    print(json.dumps(result), flush=True)


def main():
    primary = Path(sys.argv[1]).resolve(strict=True)
    phase = sys.argv[2] if len(sys.argv) > 2 else "PreToolUse"
    if not (primary / ".git").is_dir():
        raise ValueError("Invalid primary checkout")
    raw = sys.stdin.buffer.read(_MAX_INPUT + 1)
    if len(raw) > _MAX_INPUT:
        raise ValueError("Tool payload exceeds hook limit")
    payload = load_json(raw)
    if payload["hookEventName"] != phase:
        raise ValueError("Unexpected phase")
    if phase == "PreInvocation":
        with notes.drain(payload) as batch:
            reply(phase, messages=batch)
        return
    post = phase == "PostToolUse"
    try:
        calls, budget = prepare(payload, primary, post)
        if calls:
            notes.append(payload, asyncio.run(check(calls, budget)))
    except Exception as exc:
        reason = str(exc) if isinstance(exc, Refused) else "Genesis safety hook could not check this tool call."
        if not post:
            reply(phase, reason=reason or "Genesis refused the action.")
            return
        notes.append(payload, "Genesis could not check the completed command.")
    reply(phase)


if __name__ == "__main__":
    main()
