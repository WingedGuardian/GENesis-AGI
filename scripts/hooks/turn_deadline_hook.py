#!/usr/bin/env python3
"""Tell a peer turn's agents to wrap up before its deadline (#5933, spec D3).

Registered on PostToolUse and PostToolUseFailure, only in the span settings
variant of a same-owner managed turn (``genesis.cc.turn_deadline``,
``cc_span_settings_path``), which also launches the session with
``GENESIS_TURN_DEADLINE_AT`` and ``GENESIS_TURN_WRAPUP_AT`` (ISO UTC) in its env.

- Before the wrap-up time: no output.
- After it, one line of ``additionalContext``: "M minutes left before this session
  is stopped. Stop gathering; write your final answer now." for the main agent,
  "...; return your findings now." for a helper (the payload carries
  ``agent_id`` on a helper's calls; MEASURED on CC 2.1.299, which also showed the
  line reaching foreground and background helpers). ``M`` is whole minutes left,
  rounded down, never below 0.
- At most three times per agent: the first tool call after the wrap-up time,
  after <=10 minutes left, after <=5 minutes left. A call crossing several marks
  emits once and records all of them.

Each (session, agent, mark) is recorded by creating its own marker file with an
exclusive create under the session's TMPDIR (per session for every dispatched
session), so concurrent helpers never race on shared state. No TMPDIR means no
output: falling back to a shared /tmp would let one turn's markers silence the
next.

Never blocks and reads no network: exit 0 always, any error means no output.
Output goes through ``print_json_bounded``, as for every context hook.
"""

from __future__ import annotations

import os
import re
import sys
from datetime import UTC, datetime

DEADLINE_ENV = "GENESIS_TURN_DEADLINE_AT"
WRAPUP_ENV = "GENESIS_TURN_WRAPUP_AT"
# Mark name and the seconds-left bound that reaches it; "wrapup" is reached by time.
_MARKS = (("m10", 600), ("m5", 300))
_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_MAIN = (
    "{m} minutes left before this session is stopped. Stop gathering; write your final answer now."
)
_HELPER = (
    "{m} minutes left before this session is stopped. Stop gathering; return your findings now."
)


def _instant(value: str) -> datetime:
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        raise ValueError("naive timestamp")
    return moment


def decide(payload: dict, env: dict, now: datetime) -> str | None:
    """The line to emit for this tool call, or None. Records the marks it reaches."""
    try:
        deadline = _instant(env[DEADLINE_ENV])
        wrapup = _instant(env[WRAPUP_ENV])
        tmpdir = env["TMPDIR"]
        session = payload.get("session_id")
        agent = payload.get("agent_id") or "main"
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    if now < wrapup or not tmpdir:
        return None
    if not isinstance(session, str) or not _SAFE_ID.match(session):
        return None
    if not isinstance(agent, str) or not _SAFE_ID.match(agent):
        return None
    left = (deadline - now).total_seconds()
    reached = ["wrapup", *(name for name, bound in _MARKS if left <= bound)]
    root = os.path.join(tmpdir, "turn-deadline", session)
    try:
        os.makedirs(root, exist_ok=True)
    except OSError:
        return None
    new = False
    for mark in reached:
        try:
            fd = os.open(
                os.path.join(root, f"{agent}-{mark}"), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600
            )
        except FileExistsError:
            continue
        except OSError:
            # Keep any mark already recorded on this call: its line still goes out.
            continue
        os.close(fd)
        new = True
    if not new:
        return None
    minutes = max(0, int(left // 60))
    return (_MAIN if agent == "main" else _HELPER).format(m=minutes)


def main() -> int:
    try:
        # Imported inside the guard: a broken helper module means no line, exit 0.
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from hook_input import read_payload
        from hook_output import print_json_bounded

        payload = read_payload()
        line = decide(payload, os.environ, datetime.now(UTC))
        if line:
            print_json_bounded(
                {
                    "hookSpecificOutput": {
                        "hookEventName": payload.get("hook_event_name") or "PostToolUse",
                        "additionalContext": line,
                    }
                },
                text_keys=("hookSpecificOutput.additionalContext",),
            )
    except Exception as exc:  # noqa: BLE001 - a wrap-up nudge must never fail a tool call
        # No line on stdout; the type goes to stderr for whoever reads hook logs.
        print(f"turn_deadline_hook: {type(exc).__name__}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
