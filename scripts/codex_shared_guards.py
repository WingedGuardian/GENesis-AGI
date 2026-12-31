#!/usr/bin/env python3
"""Translate ordinary Codex tool calls into Genesis hook events."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
POST_TOOL_USE = sys.argv[1:] == ["--post"]
sys.path.insert(0, str(ROOT / "scripts/hooks"))
try:
    from codex_validator_guard import MAX_PAYLOAD_BYTES
    from codex_validator_patch import patch_targets
    from guard_contract import Refused, load_json
    from guard_dispatch import GuardCall, evaluate, prepare_event

    # The opt-in commit-review adapter calls the transport directly.
    from guard_dispatch import run_guard as run_guard
except Exception as exc:
    prefix = "Warning" if POST_TOOL_USE else "BLOCKED"
    print(f"{prefix}: Shared Genesis guard could not load its dependencies ({type(exc).__name__}).", file=sys.stderr)
    raise SystemExit(1 if POST_TOOL_USE else 2) from None

# A native Bash response can contain 1 MiB of output before JSON escaping.
# Allow room for that expansion and the metadata; guards only need the latter.
MAX_POST_PAYLOAD_BYTES = 8 * MAX_PAYLOAD_BYTES


def prepare(payload: object) -> list[GuardCall]:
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
    if payload.get("tool_name") == "Bash":
        session_id, call_id = payload.get("session_id"), payload.get("tool_use_id")
        snapshot_id = None
        if all(isinstance(value, str) and value for value in (session_id, call_id)):
            # A call ID alone can repeat across sessions and clients sharing a Genesis home.
            snapshot_id = "codex:" + json.dumps([session_id, call_id])
        return prepare_event(payload, snapshot_id=snapshot_id)
    if post or payload.get("tool_name") != "apply_patch":
        raise Refused("Unsupported Codex tool for shared guards")
    calls = []
    for name in patch_targets(command):
        # Keep the native path lexical. Each shared guard resolves it according
        # to its own policy, including symlinks and tracked main-checkout files.
        target = Path(cwd) / name
        event = {**payload, "tool_name": "Write", "tool_input": {"file_path": str(target)}}
        calls.extend(prepare_event(event))
    return calls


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
        context = asyncio.run(evaluate(prepare(payload)))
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
