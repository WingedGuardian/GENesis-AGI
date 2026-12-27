"""Opt-in Claude routing using the hook payload only for code evidence."""

from __future__ import annotations

import ast
import fcntl
import hashlib
import json
import os
import re
import time
from contextlib import suppress
from pathlib import Path

from hook_input import field, read_payload, session_id, tool_response
from hook_output import print_json_bounded

ROUTES = {
    "references": (
        "serena__find_referencing_symbols",
        "Use the Python definition's relative_path and name_path. Check aliases and dynamic tests.",
    ),
    "trace": (
        "ripwire__find_symbol",
        "Check outgoing calls in the definition. For deep paths consider managed CBM on verified main.",
    ),
    "impact": (
        "ripwire__impact",
        "Scope the symbol to the relevant directory. Check aliases and callers outside that scope.",
    ),
    "orientation": (
        "ripwire__explore",
        "Use the smallest relevant directory. Verify partial results in source.",
    ),
    "tests": (
        "ripwire__situational_awareness",
        "Check affected tests for the current diff. Confirm coverage in source.",
    ),
}
PATTERNS = {
    "references": r"\b(?:who calls|callers of|references to)\b",
    "trace": r"\b(?:call chain|trace (?:the )?(?:calls|dependencies))\b",
    "impact": r"\b(?:blast radius|what breaks if|impact of (?:changing|renaming))\b",
    "orientation": r"\b(?:map|explore|understand) (?:the )?(?:architecture|subsystem|codebase)\b",
    "tests": r"\b(?:affected tests|which tests (?:should I run|are affected))\b",
}
NAME = r"[a-zA-Z_]\w*"
# Deliberately recognize only a plain, single-symbol search. Never execute,
# expand or interpret shell code, flags with arguments, or compound commands.
SEARCH = re.compile(
    rf"""(?:rg|grep)(?:\s+-[nwilFr]+)*\s+(['"]?)({NAME})\1"""
    r"(?:\s+((?:src|tests|scripts)(?:/[\w./-]*)?))?\s*"
)
PROVIDERS = ("serena", "ripwire")
ROLES = {"Explore", "genesis-codebase-mapper"}


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def choose(data: dict) -> tuple[str, str] | None:
    event = data["hook_event_name"]
    if event == "SubagentStart" and data.get("agent_type") in ROLES:
        return "orientation", ""
    if event == "UserPromptSubmit":
        prompt = data.get("prompt", "")
        if prompt.lstrip().startswith("<task-notification>"):
            return None
        for route, pattern in PATTERNS.items():
            if match := re.search(pattern, prompt, re.I):
                target = re.match(rf"\s+[\x60'\"]?({NAME}(?:\.{NAME})*)", prompt[match.end() :])
                return route, target[1] if target and route == "references" else ""
    if event == "PreToolUse":
        if data.get("tool_name") == "Bash":
            match = SEARCH.fullmatch(field(data, "command").strip())
            if not match:
                return None
            symbol, path = match[2], match[3] or ""
        elif data.get("tool_name") == "Grep":
            symbol = field(data, "pattern")
            path = field(data, "path")
        else:
            return None
        if not path.endswith("/") and Path(path).suffix not in ("", ".py", ".pyi"):
            return None
        if re.fullmatch(NAME, symbol) and ("_" in symbol or re.search("[a-z][A-Z]", symbol)):
            return "references", symbol
    return None


def evidence(data: dict, target: str) -> str:
    """Compute leads on already delivered Python text only. Never infer a binding."""
    file = tool_response(data).get("file") or {}
    if not target or not str(file.get("filePath", "")).endswith(".py"):
        return ""
    source = file.get("content")
    first = file.get("startLine")
    if (
        not isinstance(source, str)
        or len(source) > 65_536
        or not isinstance(first, int)
        or first < 1
    ):
        return ""
    nodes = list(ast.walk(ast.parse(source)))
    aliases = {
        a.asname
        for n in nodes
        if isinstance(n, ast.ImportFrom)
        for a in n.names
        if a.asname and digest(a.name) == target
    }
    for node in nodes:
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and (node.func.id in aliases or digest(node.func.id) == target)
        ):
            kind = "import alias" if node.func.id in aliases else "name"
            return (
                f"Possible {kind} call for the last caller search at line "
                f"{first + node.lineno - 1} in this Read. Verify the binding and other sites."
            )
    return ""


def observe(data: dict, state: dict, now: float) -> str:
    event, tool = data["hook_event_name"], data.get("tool_name", "")
    counts = state.setdefault("counts", {})

    def count(key):
        counts[key] = counts.get(key, 0) + 1

    provider = next((p for p in PROVIDERS if tool.startswith(f"mcp__{p}__")), None)
    if provider:
        key = digest(data["tool_use_id"])
        inflight = state.setdefault("calls", {})
        if event == "PreToolUse":
            count(provider + ".attempt")
            for old in list(inflight):
                if now - inflight[old] > 3600:
                    del inflight[old]
            inflight[key] = now
        elif event in {"PostToolUse", "PostToolUseFailure"}:
            count(provider + (".returned" if event == "PostToolUse" else ".failed"))
            if (start := inflight.pop(key, None)) is not None:
                elapsed = max(0, round((now - start) * 1000))
                count(
                    provider
                    + (".le250ms" if elapsed <= 250 else ".le2s" if elapsed <= 2000 else ".over2s")
                )
        return ""

    if event == "PostToolUse" and tool == "Read":
        if not 0 <= now - state.get("target_at", 0) < 300:
            return ""
        context = evidence(data, state.get("target", ""))
        if context:
            count("local_lead")
            state.pop("target", None)
        return context
    if event == "UserPromptSubmit":
        state.pop("target", None)
    selected = choose(data)
    if not selected:
        return ""
    route, symbol = selected
    count("candidate." + route)
    key = digest(route + ":" + (symbol or " ".join(data.get("prompt", "").split())))
    if symbol:
        state["target"] = digest(symbol.rsplit(".", 1)[-1])
        state["target_at"] = now
    sent = state.setdefault("sent", {})
    if key in sent and 0 <= now - sent[key] < 300:
        return ""
    state["sent"] = {k: v for k, v in sent.items() if 0 <= now - v < 300}
    state["sent"][key] = now
    count("suggested." + route)
    method, hint = ROUTES[route]
    return (
        f"For this {route} question, use ToolSearch select:mcp__{method} if deferred, "
        f"then query it within your existing permissions. {hint} "
        "Check the provider serves your checkout. Use local search as an immediate fallback "
        "if unavailable, mismatched or slow. Never start an index."
    )


def main():
    if (
        os.getenv("GENESIS_CODE_INTEL_PILOT") != "1"
        or os.getenv("GENESIS_CC_SESSION") == "1"
        or os.getenv("GENESIS_BUILDER_KEY")
    ):
        return
    data = read_payload()
    sid = session_id(data, default="")
    if not sid or not data.get("cwd"):
        return
    role = data.get("agent_type")
    if role and role not in ROLES:
        return
    if data.get("hook_event_name") == "SubagentStart" and not data.get("agent_id"):
        return
    tool = data.get("tool_name", "")
    if tool in ("Bash", "Grep") and not choose(data):
        return
    directory = Path.home() / ".genesis" / "sessions" / sid
    scope = digest(json.dumps([data["cwd"], data.get("agent_id")]))
    path = directory / f"code-intel-{scope}.json"
    # A tool event may omit the role. Only inherit eligibility from a
    # previously identified agent in this session and directory.
    unidentified = data.get("agent_id") and not role
    if unidentified and not path.exists():
        return
    if not path.exists() and not (choose(data) or tool.startswith("mcp__")):
        return
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    # A lost hint is preferable to blocking another tool behind a writer.
    with os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+") as f:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            state = json.loads(f.read() or "{}")
        except (ValueError, UnicodeError):
            # A previous hook may have been interrupted mid-write. Counters
            # are best effort. Never infer a missing agent's role from them.
            state = {}
        if unidentified and not state.get("eligible"):
            return
        if data.get("agent_id") and role in ROLES:
            state["eligible"] = True
        context = observe(data, state, time.time())
        f.seek(0)
        json.dump(state, f)
        f.truncate()
    if context:
        print_json_bounded(
            {
                "hookSpecificOutput": {
                    "hookEventName": data["hook_event_name"],
                    "additionalContext": context,
                }
            },
            text_keys=("hookSpecificOutput.additionalContext",),
        )


if __name__ == "__main__":
    # This advice never gates a tool or a prompt.
    with suppress(
        OSError, ValueError, TypeError, AttributeError, KeyError, SyntaxError, RecursionError
    ):
        main()
