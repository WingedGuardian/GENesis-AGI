"""Tool allow-list for the inbox second opinion's Antigravity CLI run (#2802).

The CLI runs this module as a ``PreToolUse`` hook on every tool call, with the
call as JSON on stdin, and reads one JSON decision from stdout. It allows a
call only when it is one of the two fetch tools of the run's own MCP server,
or the CLI's own ``finish`` call, and denies everything else by name: search, scheduling, sub-agents, messaging,
files, shell, resource listing and every other server's tools.

It is not a Claude Code hook (it lives outside ``scripts/hooks`` on purpose)
and it imports the standard library only, so nothing a run fetches can make it
fail to load. The CLI treats a hook that crashes as an allow, which is why the
launcher runs ``--self-test`` before every run and why every path here ends in
a printed decision and exit 0.
"""

from __future__ import annotations

import json
import sys

#: The MCP server the run's workspace starts, and the only tools it offers.
SERVER = "genesisweb"
TOOLS = frozenset({"web_fetch", "web_search"})
#: With a JSON schema the CLI returns its answer by calling this built-in tool,
#: whose arguments are the answer object; it reads, runs and fetches nothing.
#: Denied, a run has no structured answer at all (measured on 1.6.2).
ANSWER_TOOL = "finish"
#: The argument keys of an MCP call, as the CLI sends them.
_MCP_KEYS = frozenset({"ServerName", "ToolName", "Arguments"})

_ALLOWED = '{"toolCall": {"name": "call_mcp_tool", "args": {"ServerName": "genesisweb", "ToolName": "web_fetch", "Arguments": {"url": "https://example.com"}}}}'
_DENIED = '{"toolCall": {"name": "run_command", "args": {"CommandLine": "true"}}}'


def decide(payload: object) -> dict[str, str]:
    """The decision for one hook payload. Anything not understood is denied."""
    call = payload.get("toolCall") if isinstance(payload, dict) else None
    name = call.get("name") if isinstance(call, dict) else None
    args = call.get("args") if isinstance(call, dict) else None
    if name == ANSWER_TOOL:
        return {"decision": "allow"}
    # Exactly the keys the CLI sends (measured on 1.6.2): a second spelling of a
    # key could be what a looser decoder reads, so any other key is denied.
    if name == "call_mcp_tool" and isinstance(args, dict) and set(args) <= _MCP_KEYS:
        tool = args.get("ToolName")
        if args.get("ServerName") == SERVER and isinstance(tool, str) and tool in TOOLS:
            return {"decision": "allow"}
    # The reason goes back to the model: name the tool only when it is a plain word.
    shown = name if isinstance(name, str) and name.isidentifier() else "this call"
    return {
        "decision": "deny",
        "reason": f"second-opinion allow-list: {shown} is not permitted here; "
        f"only {SERVER}/web_fetch and {SERVER}/web_search are",
    }


def answer(raw: str) -> str:
    """The line printed for one stdin payload; unreadable input is a deny."""
    try:
        return json.dumps(decide(json.loads(raw)))
    except Exception:
        return json.dumps(
            {"decision": "deny", "reason": "second-opinion allow-list: unreadable call"}
        )


def self_test() -> bool:
    """One allowed and one denied payload through the path a real call takes."""
    allowed, denied = json.loads(answer(_ALLOWED)), json.loads(answer(_DENIED))
    return allowed == {"decision": "allow"} and denied.get("decision") == "deny"


def main(argv: list[str]) -> int:
    if argv[1:] == ["--self-test"]:
        ok = self_test()
        print("ok" if ok else "failed")
        return 0 if ok else 1
    try:
        raw = sys.stdin.read()
    except Exception:
        raw = ""
    print(answer(raw))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
