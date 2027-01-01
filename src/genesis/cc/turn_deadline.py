"""A managed peer turn knows its deadline (#5933, spec D1-D5).

At launch the managed runner passes the stored ``deadline_at`` here. The turn's
system prompt gains the deadline line (D1) and, when it has tools, the research
budget (D5). A same-owner turn (no contained peer segment) also gets the
wrap-up hook's env and the ``managed_turn`` marker, which selects the span
settings variant carrying the hook and the helper caps (D3, D4). A contained
turn launches with neither: its segment refuses env overrides and it runs
without a span settings file.

Nothing here touches the request, so the receipt fingerprint (computed from the
request when it was prepared) is unchanged and a retried message still matches.
"""

from __future__ import annotations

import shlex
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from genesis.cc.types import CCInvocation

DEADLINE_ENV = "GENESIS_TURN_DEADLINE_AT"
WRAPUP_ENV = "GENESIS_TURN_WRAPUP_AT"

# Per-session limits, pinned in the managed-turn span settings ``env`` (D4, D4b,
# D4c). All MEASURED 2026-12-20 on CC 2.1.299. The settings file's env outranks
# user settings and the inherited environment: with a user-level depth of 2 and
# concurrency of 10 also exported in the process env, a settings file pinning
# depth 1 left a helper with no Agent tool and a cap of 2 refused a third helper.
# The Workflow tool draws on a separate pool the helper cap does not bind (three
# workflow agents ran past a cap of 2) and runs in the background (#5948), so it
# is switched off. Every launch also switches workflows and background tasks off
# in the headless_background lever's prevent mode (genesis.cc.child_env); this
# pin keeps a managed turn's workflows off in allow too, for the helper cap.
# The web-search budget is per turn and shared by every agent;
# past it WebSearch refuses with a "continue with what you have" message. It does
# not cover WebFetch or MCP web tools.
MANAGED_TURN_PINS: dict[str, str] = {
    "CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS": "8",
    "CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH": "1",
    "CLAUDE_CODE_DISABLE_WORKFLOWS": "1",
    "CLAUDE_CODE_MAX_WEB_SEARCHES_PER_SESSION": "120",
}

# The wrap-up hook, run through the genesis-hook launcher (path under scripts/).
HOOK_SCRIPT = "hooks/turn_deadline_hook.py"

# D5 as amended (AM-5). Foreground helpers started in one message run together
# (MEASURED: two 20 s helpers took 28 s), and a turn that ends while a background
# helper runs has its interim note recorded as the answer (#5948). Background
# helpers are switched off at launch by default (genesis.cc.child_env); the
# wording stays for the lever's allow mode.
BUDGET_PARAGRAPH = (
    "If this request needs research: run at most 8 helpers at once, each about 15 web "
    "calls, and no more than needed; start helpers in the foreground, several in one "
    "message so they run together, and do not end your turn while a helper is still "
    "running; answer the question asked at the depth the time allows; if it is wider "
    "than the time allows, answer the most important parts and list what you left out."
)


def wrapup_at(deadline: datetime, timeout_s: int) -> datetime:
    """D2 (AM-8): 25% of the time, at least 10 minutes, before the deadline; when
    that would reach the receipt time (a turn of 10 minutes or less), half the
    turn instead."""
    before = max(timeout_s / 4, 600)
    if before >= timeout_s:
        before = timeout_s / 2
    return deadline - timedelta(seconds=before)


# A time nearer than this is shown and counted in seconds: in whole minutes a time
# inside the current minute reads as already past, and the time left as 0 minutes.
_NEAR_S = 120


def _clock(when: datetime, now: datetime) -> str:
    near = (when - now).total_seconds() < _NEAR_S
    return f"{when:%H:%M:%S}" if near else f"{when:%H:%M}"


def deadline_line(deadline: datetime, timeout_s: int, now: datetime) -> str:
    """D1: the deadline, the time from launch to it, the wrap-up time, and what a
    stopped turn returns."""
    deadline = deadline.astimezone(UTC)
    left = max(0, int((deadline - now).total_seconds()))
    span = f"{left} seconds" if left < _NEAR_S else f"{left // 60} minutes"
    wrap = wrapup_at(deadline, timeout_s)
    if wrap <= now:
        when = "Stop gathering early: write your answer as soon as you have it."
    else:
        when = f"From {_clock(wrap, now)} UTC, stop gathering and write your answer."
    return (
        f"This turn must finish by {deadline:%Y-%m-%d} {_clock(deadline, now)} UTC "
        f"({span} from now). {when} A turn stopped at the deadline returns only what "
        "it has already written."
    )


def carries_managed_pins(env_pins: dict[str, str] | None) -> bool:
    """Whether a settings ``env`` block is the managed-turn variant's."""
    return bool(env_pins) and MANAGED_TURN_PINS.items() <= env_pins.items()


def hook_registrations(genesis_hook: Path) -> dict[str, list[dict[str, object]]]:
    """The wrap-up hook's settings registrations (D3).

    On PostToolUse and PostToolUseFailure: a call that errors fires only the
    latter (MEASURED for a helper's failing Bash call and a refused Agent call),
    and an agent whose calls keep failing must still be told. 5 s per the spec:
    the hook reads env vars and creates small files, so a timeout only means a
    hung filesystem, and on a Post event that costs one missing line, never a
    block.
    """
    entry = {
        "matcher": ".*",
        "hooks": [
            {
                "type": "command",
                "command": shlex.join([str(genesis_hook), HOOK_SCRIPT]),
                "timeout": 5,
            },
        ],
    }
    return {"PostToolUse": [entry], "PostToolUseFailure": [entry]}


def for_launch(
    invocation: CCInvocation, deadline: datetime, timeout_s: int, now: datetime
) -> CCInvocation:
    """The managed launch invocation, carrying D1, D5 and, for same-owner, D3/D4."""
    parts = [invocation.system_prompt or "", deadline_line(deadline, timeout_s, now)]
    if not invocation.disable_tools:
        parts.append(BUDGET_PARAGRAPH)
    changes: dict[str, object] = {"system_prompt": "\n\n".join(p for p in parts if p)}
    if invocation.peer_segment is None:
        changes["managed_turn"] = True
        changes["env_overrides"] = {
            **(invocation.env_overrides or {}),
            DEADLINE_ENV: deadline.isoformat(),
            WRAPUP_ENV: wrapup_at(deadline, timeout_s).isoformat(),
        }
    return replace(invocation, **changes)
