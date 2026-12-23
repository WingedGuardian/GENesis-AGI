"""Shared input and output contract for existing Genesis guard subprocesses."""

from __future__ import annotations

import sys
from pathlib import Path

from codex_validator_guard import Refused as Refused

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from genesis.eval.qualification.evidence import load_json as load_json

# Exact settings.json inline command, held equal by a parity test.
INLINE_BASH_SAFETY = "bash -c 'IN=$(cat); CMD=$(printf %s \"$IN\" | jq -r .tool_input.command 2>/dev/null); if echo \"$CMD\" | grep -qE \"genesis[[:space:]]+serve\" && echo \"$CMD\" | grep -qi \"worktree\"; then echo \"BLOCKED: never boot the full Genesis runtime from/against a worktree.\" >&2; echo \"Children inherit PYTHONPATH and path-keyed subsystems reindex the worktree as a new project — OOM-crashed the container 2026-07-03.\" >&2; echo \"PYTHONPATH to a worktree is for pytest only. Use merge-then-verify or a blueprint-only harness.\" >&2; exit 2; fi; if echo \"$CMD\" | grep -qE \"pip install.*((-e|--ed[a-z]*|[[:space:]]-[a-zA-Z]*e)[=[:space:]]*[^ ]*worktree)\"; then echo \"BLOCKED: pip install -e to a worktree redirects the ENTIRE system genesis imports.\" >&2; echo \"This crashes the live bridge. Use PYTHONPATH instead:\" >&2; echo \"  PYTHONPATH=/path/to/worktree/src pytest tests/\" >&2; exit 2; fi; case \"$CMD\" in *\"git reset --hard\"*) echo \"BLOCKED: git reset --hard destroys uncommitted work. Use git stash or ask the user.\" >&2; exit 2;; *\"nohup\"*\"run_ui\"*|*\"nohup\"*\"bridge\"*|*\"nohup\"*\"genesis\"*) echo \"BLOCKED: AZ and bridge must run via systemd, not nohup.\" >&2; echo \"Use: systemctl --user restart genesis-az\" >&2; echo \"  or: systemctl --user restart genesis-bridge\" >&2; exit 2;; esac; if echo \"$CMD\" | grep -qE \"sqlite3.*genesis\\.db\"; then echo \"WARNING: Direct sqlite3 access to genesis.db detected. Use MCP tools (db_schema, health_status) or genesis.db.crud modules instead. Raw SQL risks write contention and bypasses WAL safety. Proceed only if read-only query.\" >&2; fi'"


class ApprovalRequired(Refused):
    """A completed guard asked for the owner's approval."""


def child_result(
    code: int, stdout: bytes, stderr: bytes, event_name: str = "PreToolUse", *, require_allow: bool = False,
) -> str:
    if code == 2:
        raise Refused(stderr.decode(errors="replace").strip() or "Guard denied the action")
    if code:
        raise Refused("Validator guard failed; stop and raise this with the owner")
    notes = [stderr.decode(errors="replace").strip()]
    decision = None
    if stdout.strip():
        result = load_json(stdout)
        if not isinstance(result, dict) or set(result) - {"hookSpecificOutput", "decision", "reason"}:
            raise ValueError("Unexpected guard output")
        if result.get("decision") == "block":
            raise Refused(str(result.get("reason") or "Guard denied the action"))
        if "decision" in result:
            raise ValueError("Unknown guard decision")
        specific = result.get("hookSpecificOutput")
        if (not isinstance(specific, dict) or not specific
                or set(specific) - {"hookEventName", "permissionDecision", "permissionDecisionReason", "additionalContext"}
                or specific.get("hookEventName", "PreToolUse") != event_name):
            raise ValueError("Unexpected guard output")
        decision = specific.get("permissionDecision")
        reason = specific.get("permissionDecisionReason", "")
        context = specific.get("additionalContext", "")
        if not isinstance(reason, str) or not isinstance(context, str):
            raise ValueError("Malformed guard explanation")
        if decision in {"ask", "deny"}:
            refusal = ApprovalRequired if decision == "ask" else Refused
            raise refusal((reason or "Guard requires approval") + "; stop and raise this with the owner")
        if "permissionDecision" in specific and decision != "allow":
            raise ValueError("Unknown guard decision")
        notes.extend((reason, context))
    if require_allow and decision != "allow":
        raise Refused("Guard did not confirm the action. Stop and raise this with the owner.")
    return "\n".join(note for note in notes if note)
