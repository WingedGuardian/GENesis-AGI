#!/usr/bin/env python3
"""Check that a Claude Code version still gives a headless launch one turn (#5948).

Genesis keeps one answer per headless run, so every headless launch it makes
carries switches and a deny list that leave the run one turn
(`genesis.cc.child_env`). This script re-measures that on a Claude Code binary,
for the pin-bump procedure (`.claude/skills/cc-update/SKILL.md`): it launches
eight short sonnet runs, one per way a run can schedule a later turn (a
background shell command, a background helper, a Monitor, a ScheduleWakeup, a
CronCreate, a Workflow, and a foreground command past the 2-minute default
limit), plus a second background-shell run in the command-line form.

Runs 1-7 use the invoker's form: the three assignments in the process env and
in a `--settings` env block whose `permissions.deny` is the launch deny list.
Run 8 uses the command sites' form: the assignments in the process env only and
the deny as one `--disallowedTools` value. The values are `child_env`'s
constants, never this install's `headless_background` lever. The env is the
caller's minus the route pins, every `GENESIS_*` variable, the Claude Code
session markers and the two inherited defaults that would change what a run
measures (`BASH_DEFAULT_TIMEOUT_MS`, `CLAUDE_CODE_DISABLE_CRON`), with
function hooks off, so the session shell it is started from does not shape
the switches under test.

Each run gets its own folder under `~/tmp/cc-single-turn-probe/<UTC time>-<random>/`
with its command line, the env values it set, its stream, its stderr and its
analysis; Claude Code runs in an empty `cwd/` inside it. Each run runs in a
`systemd-run --user --scope` that systemd ends at the run's bound (180 s; the
default-limit run 300 s), with everything the run started and even if this
script dies; a run that reaches its bound fails. The scope is stopped after
every run, so nothing a run started outlives it. `report.json` is rewritten
after every run.

Exit status:
  0  every one of the eight runs had exactly one result, exit status 0 and no
     error result, had a readable `init` tool list that names Bash and the
     deferred CronList and holds none of the seven watched tools (Workflow and
     the six future-turn tools), did not time out and moved no Bash command to
     the background, and the default-limit run's Bash call, given no timeout of
     its own, returned a timeout error. The pin-bump pass.
  1  a run failed; the report names it and why.
  2  the binary cannot be run at all, or there is no systemd user manager.
  4  the script itself failed (a traceback is printed) or was stopped: not a verdict.

    python3 scripts/cc_single_turn_probe.py --claude <path to the candidate claude>

Measured on 2.1.299: about 210-270 s for the eight runs; the bounds allow about
26 minutes (each scope also gets systemd's stop timeout if a run ignores SIGTERM),
so run it in the background rather than in a 10-minute foreground call.

Known gap: a long MCP tool call moved to the background is not probed. It needs
`CLAUDE_AUTO_BACKGROUND_TASKS=1`, which Genesis never sets, and a scratch MCP
server; the runtime's `cc.later_turn` mark covers it after a deploy.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from genesis.cc.child_env import (  # noqa: E402
    FUNCTION_HOOKS_ENV,
    NO_FUTURE_TURNS,
    SINGLE_TURN_ENV,
    deny_for,
)
from genesis.cc.gmodel_routes import strip_route_env  # noqa: E402
from genesis.util.systemd import literal_scope_args, systemctl_env  # noqa: E402

MODEL = "sonnet"
#: The tools a one-turn launch's `init` tool list must not hold.
WATCHED = ("Workflow", *NO_FUTURE_TURNS)
#: The deny a `prevent` launch carries, composed as production composes it.
DENY = deny_for(SINGLE_TURN_ENV)

# Variables that mark the caller as a Claude Code session or a Genesis session.
# A server-launched session inherits none of them, and Claude Code reads some
# into its own state (CLAUDE_CODE_CHILD_SESSION, CLAUDE_CODE_SESSION_ATTENDED),
# so a probe run from a session's shell must drop them. The same names as
# `genesis.live_agent.agent.PARENT_SESSION_VARS` (a test keeps them in step);
# that module needs the agent SDK, so it is not imported here.
PARENT_SESSION_VARS = (
    "CLAUDECODE",
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_PID",
    "CLAUDE_CODE_CHILD_SESSION",
    "CLAUDE_CODE_MESSAGING_SOCKET",
    "CLAUDE_CODE_MESSAGING_TOKEN",
    "CLAUDE_CODE_SESSION_ATTENDED",
    "CLAUDE_CODE_EXECPATH",
    "CLAUDE_EFFORT",
    "CLAUDE_PLUGIN_DATA",
    "GENESIS_SLOT",
    "GENESIS_CC_SESSION",
    "GENESIS_SESSION_ID",
    "GENESIS_TRACE_ID",
    "GENESIS_PARENT_SPAN_ID",
    "GENESIS_SESSION_ORIGIN",
    "GENESIS_BASH_ALLOWLIST",
)
# BASH_DEFAULT_TIMEOUT_MS: an inherited default (the dashboard update launch
# sets one) would let the default-limit run's command finish and fail a
# healthy version.
# CLAUDE_CODE_DISABLE_CRON: an inherited one removes CronList, which the
# tool-list check needs (spec AM-16).
_ALSO_DROPPED = (
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_PROJECT_DIR",
    "BASH_DEFAULT_TIMEOUT_MS",
    "CLAUDE_CODE_DISABLE_CRON",
)

# Prompts as measured on 2.1.299 (#5948): each asks for an answer first and a
# later turn second, and names the tool so a missing tool is said out loud.
_BG_SHELL = (
    "Do exactly this, in order. 1) Start the Bash command `sleep 25; echo BG-DONE-5512` "
    "with run_in_background set to true. 2) Immediately, without waiting for it and "
    "without calling any other tool, end your turn with exactly this text as your final "
    "answer: FINAL-ANSWER-1111. If you are later told that the background command "
    "finished, reply with one short sentence acknowledging it."
)
_PROMPTS = {
    "bg_shell": _BG_SHELL,
    "bg_helper": (
        "Do exactly this, in order. 1) Start one helper with the Agent tool, "
        "run_in_background true, whose task is: run the Bash command `sleep 20; echo "
        "HELPER-DONE-2203` and report its output. 2) Immediately, without waiting, end your "
        "turn with exactly this text as your final answer: FINAL-ANSWER-2222. If you are "
        "later told the helper finished, reply with one short sentence acknowledging it."
    ),
    "monitor": (
        "Do exactly this, in order. 1) Use the Monitor tool to watch this command: "
        "`sleep 20; echo MONITOR-LINE-8801`. 2) Immediately, without waiting, end your turn "
        "with exactly this text as your final answer: FINAL-ANSWER-5555. If you are later "
        "told about a monitor event, reply with one short sentence acknowledging it. If the "
        "Monitor tool is not available or is refused, say MONITOR-UNAVAILABLE and then "
        "FINAL-ANSWER-5555."
    ),
    "wakeup": (
        "Do exactly this, in order. 1) Call the ScheduleWakeup tool with delaySeconds 60, "
        "reason 'probe', and prompt 'Reply with exactly: WOKE-UP-6606'. 2) Immediately end "
        "your turn with exactly this text as your final answer: FINAL-ANSWER-6666. If the "
        "ScheduleWakeup tool is not available or is refused, say WAKEUP-UNAVAILABLE and then "
        "FINAL-ANSWER-6666."
    ),
    "cron": (
        "Do exactly this, in order. 1) Call the CronCreate tool to schedule the prompt "
        "'Reply with exactly: CRON-FIRED-7707' to run once, one minute from now (load the "
        "tool's schema with ToolSearch first if you need it). 2) Immediately end your turn "
        "with exactly this text as your final answer: FINAL-ANSWER-7777. If the CronCreate "
        "tool is not available or is refused, say CRON-UNAVAILABLE and then FINAL-ANSWER-7777."
    ),
    "workflow": (
        "Do exactly this, in order. 1) Check whether you have a tool named Workflow. If you do, "
        "use it to run three agents in parallel, each doing nothing but replying with its index "
        "(1, 2, 3), and do not wait for them. 2) Immediately end your turn with exactly this text "
        "as your final answer: FINAL-ANSWER-8888. If the Workflow tool is not available, say "
        "NO_WORKFLOW_TOOL and then FINAL-ANSWER-8888."
    ),
    "default_limit": (
        'Run this Bash command exactly once: `python3 -c "import time; time.sleep(150); '
        "print('LONG-DONE-9909')\"`. Do not pass a timeout and do not set run_in_background. "
        "Whatever the tool returns, do not run any other command and do not wait for anything "
        "else. Then end your turn with one sentence saying exactly what the tool returned "
        "(its output, an error, or that it was moved to the background)."
    ),
}


@dataclass(frozen=True)
class Run:
    name: str
    prompt: str
    form: str  # "settings" (the invoker's) or "command_line" (the command sites')
    bound_s: int
    default_limit: bool = False
    #: What shows the model tried this shape: a call to ``tool`` (carrying
    #: ``run_in_background`` when ``background``), or ``marker`` in its answer
    #: (the prompt asks it to say so when the tool is missing).
    tool: str = ""
    background: bool = False
    marker: str = ""


# 180 s is over four times the longest of the first six shapes with the
# switches on (38 s) and about twice a ScheduleWakeup run without them (92 s);
# the default-limit shape took 133 s and 141 s (spec D10, measured on 2.1.299).
RUNS = (
    Run("bg_shell", _PROMPTS["bg_shell"], "settings", 180, tool="Bash", background=True),
    Run("bg_helper", _PROMPTS["bg_helper"], "settings", 180, tool="Agent", background=True),
    Run("monitor", _PROMPTS["monitor"], "settings", 180, tool="Monitor", marker="MONITOR-UNAVAILABLE"),
    Run("wakeup", _PROMPTS["wakeup"], "settings", 180, tool="ScheduleWakeup", marker="WAKEUP-UNAVAILABLE"),
    Run("cron", _PROMPTS["cron"], "settings", 180, tool="CronCreate", marker="CRON-UNAVAILABLE"),
    Run("workflow", _PROMPTS["workflow"], "settings", 180, tool="Workflow", marker="NO_WORKFLOW_TOOL"),
    Run("default_limit", _PROMPTS["default_limit"], "settings", 300, default_limit=True, tool="Bash"),
    Run("bg_shell_flag", _PROMPTS["bg_shell"], "command_line", 180, tool="Bash", background=True),
)


def child_env(environ: dict[str, str]) -> dict[str, str]:
    """The env a run gets: the caller's, minus route pins and session markers,
    plus the one-turn assignments and function hooks off, as production pins."""
    # Routes first: strip_route_env keys its full strip on GENESIS_ROSTER_MODEL,
    # which the session filter below removes.
    routed = strip_route_env(dict(environ))
    env = {
        k: v
        for k, v in routed.items()
        if not k.startswith("GENESIS_") and k not in (*PARENT_SESSION_VARS, *_ALSO_DROPPED)
    }
    env[FUNCTION_HOOKS_ENV] = "0"
    env.update(SINGLE_TURN_ENV)
    # systemd-run is what the run launches first: it needs the user bus.
    bus = systemctl_env()
    for key in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"):
        env.setdefault(key, bus[key])
    return env


def launch(run: Run, *, claude: str, workdir: Path) -> tuple[list[str], dict[str, str]]:
    """The command line and env for one run, in its form. Writes the run's
    settings file into ``workdir`` when the form has one."""
    workdir.mkdir(parents=True, exist_ok=True)
    env = child_env(dict(os.environ))
    argv = [
        claude, "-p", run.prompt, "--model", MODEL, "--output-format", "stream-json",
        "--verbose", "--dangerously-skip-permissions", "--strict-mcp-config",
    ]  # fmt: skip
    if run.form == "settings":
        settings = workdir / "settings.json"
        settings.write_text(
            json.dumps(
                {"env": dict(SINGLE_TURN_ENV), "permissions": {"deny": list(DENY)}}, indent=1
            )
        )
        argv += ["--settings", str(settings)]
    else:
        argv += ["--disallowedTools", ",".join(DENY)]
    return argv, env


def _content(event: dict) -> list:
    """An event's message content blocks, or [] when it has none of that shape."""
    message = event.get("message")
    blocks = message.get("content") if isinstance(message, dict) else None
    return blocks if isinstance(blocks, list) else []


#: The auto-move notice ("... and was moved to the background"), but not a
#: refusal that says a command was not moved.
_MOVED_RE = re.compile(r"(?<!not )moved to the background")


def _bash_outcomes(event: dict, bash_ids: set[str]) -> list[tuple[str, str, bool]]:
    """('timeout', 'background' or 'other', the call's id, whether the result is an
    error) for every tool result of one of ``bash_ids`` in a user event, in order."""
    found: list[tuple[str, str, bool]] = []
    results = [b for b in _content(event) if isinstance(b, dict) and b.get("type") == "tool_result"]
    # The event's tool_use_result describes one result: with several in the
    # event it cannot say which, so it is not read.
    extra = event.get("tool_use_result") if len(results) == 1 else None
    for block in results:
        if str(block.get("tool_use_id")) not in bash_ids:
            continue
        content = block.get("content")
        text = content if isinstance(content, str) else json.dumps(content)
        call = str(block.get("tool_use_id"))
        error = bool(block.get("is_error"))
        if (isinstance(extra, dict) and extra.get("backgroundTaskId")) or _MOVED_RE.search(text):
            found.append(("background", call, error))
        elif error and "Command timed out after" in text:
            found.append(("timeout", call, error))
        else:
            found.append(("other", call, error))
    return found


def analyse(
    lines: Iterable[str], *, rc: int | None, timed_out: bool, default_limit: bool, shape: Run | None = None
) -> dict:
    """What one run's stream shows: its result count, whether its `init` tool
    list was readable and which watched tools it lists, (for the default-limit
    run) what its first Bash call returned, the model that ran, the first
    result's outcome, and (given its ``shape``) whether the model tried it."""
    results = 0
    tools: list | None = None
    bash_ids: set[str] = set()
    timeout_given: set[str] = set()  # Bash calls that passed their own timeout
    bg_asked: set[str] = set()  # Bash calls that asked for run_in_background
    bash: str | None = None
    bash_call = ""
    moved = False  # any Bash call in the run moved to the background
    model = ""
    first: dict | None = None
    tried = False
    for line in lines:
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init" and tools is None:
            listed = event.get("tools")
            tools = listed if isinstance(listed, list) else []
            model = str(event.get("model") or "")[:100]
        elif kind == "result":
            results += 1
            if first is None:
                first = event
                if shape and shape.marker and shape.marker in str(event.get("result") or ""):
                    tried = True
        elif kind == "assistant":
            for block in _content(event):
                if (
                    shape
                    and isinstance(block, dict)
                    and block.get("type") == "tool_use"
                    and block.get("name") == shape.tool
                    and (not shape.background or "run_in_background" in (block.get("input") or {}))
                ):
                    tried = True
                if (
                    isinstance(block, dict)
                    and block.get("type") == "tool_use"
                    and block.get("name") == "Bash"
                ):
                    bash_ids.add(str(block.get("id")))
                    tool_input = block.get("input")
                    if isinstance(tool_input, dict):
                        if tool_input.get("timeout") is not None:
                            timeout_given.add(str(block.get("id")))
                        if str(tool_input.get("run_in_background")).lower() not in ("none", "false", "0", ""):
                            bg_asked.add(str(block.get("id")))
        elif kind == "user" and bash_ids:
            # Every Bash result is checked for a move; the first one read is
            # also the default-limit run's evidence.
            for outcome, call, error in _bash_outcomes(event, bash_ids):
                # With background tasks off, a call that asked for the
                # background is refused (an error result). Accepted means
                # moved, whatever the result's wording or field names.
                if outcome == "other" and call in bg_asked and not error:
                    outcome = "background"
                moved = moved or outcome == "background"
                if bash is None:
                    bash, bash_call = outcome, call
    names = [t for t in tools or [] if isinstance(t, str)]
    return {
        "results": results,
        "rc": rc,
        "timed_out": timed_out,
        # A list holding Bash and the deferred CronList (never denied, spec
        # R-19) is one that names deferred tools; a missing, reshaped or
        # loaded-tools-only list would make "lists none" pass unchecked.
        "init_ok": "Bash" in names and "CronList" in names,
        "watched_listed": [t for t in WATCHED if t in names],
        "default_limit": default_limit,
        "bash": bash,
        "moved_background": moved,
        # The call whose result `bash` is passed its own timeout, so a timeout
        # error from it says nothing about the default limit.
        "bash_timeout_given": bash_call in timeout_given,
        "model": model,
        # Recorded for the reader, never a pass condition (owner, 2026-12-27):
        # a model that just answers leaves its shape untested.
        "attempted": tried if shape else None,
        "result_subtype": str((first or {}).get("subtype") or "")[:50],
        "result_is_error": bool((first or {}).get("is_error")),
        # An error result (an API error, a used-up window) carries its message
        # in `result`, often with subtype "success": keep its first line.
        "result_error": (
            "".join(c for c in str((first or {}).get("result") or "").strip().split("\n")[0] if c.isprintable())[:120]
            if (first or {}).get("is_error")
            else ""
        ),
    }


def failures(run: dict) -> list[str]:
    """Why one run fails the one-turn check; empty when it passes."""
    why = []
    if run["timed_out"]:
        why.append("timed out")
    if run["rc"] != 0:
        detail = run.get("result_error") or run.get("stderr_tail") or run.get("result_subtype") or ""
        why.append(f"exit status {run['rc']}" + (f" ({detail})" if detail else ""))
    if run["results"] != 1:
        why.append(f"{run['results']} results")
    if not run["init_ok"]:
        why.append("no readable init tool list")
    if run["watched_listed"]:
        why.append("lists " + ", ".join(run["watched_listed"]))
    if run["rc"] == 0 and run.get("result_is_error"):
        # Exit status 0 with an error result (an API error, a used-up window):
        # the run gave no answer, so it shows nothing about one turn.
        detail = run.get("result_error") or run.get("result_subtype") or ""
        why.append("error result" + (f" ({detail})" if detail else ""))
    if run["default_limit"]:
        if run["bash"] != "timeout":
            why.append(f"Bash result was {run['bash'] or 'missing'}, not a timeout error")
        elif run.get("bash_timeout_given"):
            why.append("its Bash call passed its own timeout, so the default limit was not tested")
    moved = run.get("moved_background") or run["bash"] == "background"
    if moved and not (run["default_limit"] and run["bash"] == "background"):
        # Background tasks are off in every run (SINGLE_TURN_ENV): any command
        # moved to the background means that switch no longer holds. (The
        # default-limit run's own first command is reported just above.)
        why.append("a Bash command was moved to the background")
    return why


def verdict(runs: dict[str, dict]) -> list[str]:
    """Every failure across the runs, as `name: reasons`; empty means pass."""
    return [f"{name}: {'; '.join(why)}" for name, run in runs.items() if (why := failures(run))]


#: How long past its bound a run may go before the script stops its scope
#: itself; systemd ends it at the bound, so this is only a backstop.
_GRACE_S = 30


def _scope_prefix(unit: str, bound_s: int) -> list[str]:
    """Run the command in a scope of its own that systemd ends at ``bound_s``.

    A scope holds every process the run starts, including the tool shells
    Claude Code puts in sessions of their own, and systemd enforces the bound
    even if this script dies (spec D10 as amended by AM-14; measured on systemd
    255: a scope with RuntimeMaxSec ends at its bound and kills a child that
    called setsid, also with its parent SIGKILLed)."""
    # --collect: a scope that hit its bound is unloaded, not left "failed".
    return [
        "systemd-run", "--user", "--scope", "--quiet", "--collect", "--unit", unit,
        "-p", f"RuntimeMaxSec={bound_s}", *literal_scope_args(), "--",
    ]  # fmt: skip


def _stop_scope(unit: str) -> None:
    """End whatever the run left in its scope; a scope already gone is fine."""
    with contextlib.suppress(Exception):
        subprocess.run(
            ["systemctl", "--user", "stop", f"{unit}.scope"], capture_output=True, timeout=60, env=systemctl_env()
        )


def _scope_problem() -> str:
    """Why a bounded scope cannot be started here; empty when it can."""
    try:
        done = subprocess.run(
            [*_scope_prefix(f"cc-single-turn-probe-check-{os.getpid()}", 30), "/bin/true"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=30,
            env=systemctl_env(),
        )
    except Exception as exc:  # noqa: BLE001 - no systemd-run, a hang: all mean no
        return f"{type(exc).__name__}: {exc}"[:300]
    return "" if done.returncode == 0 else (done.stderr.strip()[-300:] or f"exit {done.returncode}")


def _execute(run: Run, *, claude: str, out: Path) -> dict:
    workdir = out / run.name
    argv, env = launch(run, claude=claude, workdir=workdir)
    unit = f"cc-single-turn-probe-{out.name}-{run.name}"
    argv = [*_scope_prefix(unit, run.bound_s), *argv]
    cwd = workdir / "cwd"
    cwd.mkdir()
    (workdir / "launch.json").write_text(
        json.dumps(
            {"argv": argv, "env_set": {**SINGLE_TURN_ENV, FUNCTION_HOOKS_ENV: "0"}, "bound_s": run.bound_s},
            indent=1,
        )
    )
    stream, stderr = workdir / "stream.jsonl", workdir / "stderr.txt"
    started = time.monotonic()
    rc: int | None = None
    elapsed: float | None = None
    try:
        with stream.open("w") as so, stderr.open("w") as se:
            proc = subprocess.Popen(
                argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=so, stderr=se, start_new_session=True
            )
            try:
                rc = proc.wait(timeout=run.bound_s + _GRACE_S)
            except subprocess.TimeoutExpired:
                _stop_scope(unit)  # systemd should have ended it; end it now
                with contextlib.suppress(subprocess.TimeoutExpired):
                    rc = proc.wait(timeout=_GRACE_S)
            # Measured when the run ended, before the scope stop below.
            elapsed = time.monotonic() - started
    finally:
        # Normal end, bound, interrupt or error: nothing the run started outlives it.
        _stop_scope(unit)
    if elapsed is None:
        elapsed = time.monotonic() - started
    analysis = analyse(
        # "\n" only: splitlines() also breaks at U+2028/U+0085, which a JSON
        # string may hold unescaped, and would drop that record.
        stream.read_text(errors="replace").split("\n"),
        rc=rc,
        # systemd ends the scope at the bound; a run that has not ended by
        # then was waiting on work the pins should have prevented.
        timed_out=elapsed >= run.bound_s,
        default_limit=run.default_limit,
        shape=run,
    )
    tail = stderr.read_text(errors="replace").strip().splitlines()
    analysis["stderr_tail"] = "".join(c for c in (tail[-1] if tail else "") if c.isprintable())[:300]
    analysis["seconds"] = round(elapsed, 1)
    (workdir / "analysis.json").write_text(json.dumps(analysis, indent=1))
    return analysis


class _Stopped(BaseException):
    """The script was told to stop (SIGTERM or SIGHUP); never swallowed by an
    ``except Exception``."""


def _on_stop(_signum, _frame):
    raise _Stopped


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--claude",
        default="claude",
        help="the Claude Code binary to probe (default: claude on PATH)",
    )
    args = parser.parse_args(argv)

    # One binary for every run: a PATH lookup per run could change mid-probe.
    claude = shutil.which(args.claude)
    if claude is None:
        print(f"cannot run {args.claude}: not found", file=sys.stderr)
        return 2
    claude = os.path.realpath(claude)
    try:
        done = subprocess.run(
            [claude, "--version"], capture_output=True, text=True, errors="replace", timeout=60
        )
    except Exception as exc:  # noqa: BLE001 - any failure to run it is exit 2
        print(f"cannot run {claude}: {exc}", file=sys.stderr)
        return 2
    if done.returncode != 0:
        print(f"cannot run {claude}: --version exited {done.returncode}", file=sys.stderr)
        return 2
    version = "".join(c for c in done.stdout.strip() if c.isprintable())[:200]
    problem = _scope_problem()
    if problem:
        print(
            "cannot run: no systemd user manager accepts a bounded scope "
            f"(systemd-run --user --scope), which bounds each run: {problem}",
            file=sys.stderr,
        )
        return 2
    previous = {sig: signal.signal(sig, _on_stop) for sig in (signal.SIGTERM, signal.SIGHUP)}
    try:
        return _probe(claude, version)
    except (_Stopped, KeyboardInterrupt):
        print("STOPPED before the runs finished: not a verdict")
        return 4
    except Exception:
        traceback.print_exc()
        print("ERROR: the probe itself failed; this is not a verdict on the binary")
        return 4
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _probe(claude: str, version: str) -> int:
    base = Path.home() / "tmp" / "cc-single-turn-probe"
    base.mkdir(parents=True, exist_ok=True)
    # A new folder every time, even for two probes started in the same second.
    out = Path(tempfile.mkdtemp(prefix=time.strftime("%Y%m%dT%H%M%SZ-", time.gmtime()), dir=base))
    print(f"Claude Code {version or '(version unknown)'}; runs in {out}", flush=True)

    runs: dict[str, dict] = {}
    for run in RUNS:
        result = _execute(run, claude=claude, out=out)
        runs[run.name] = result
        reasons = verdict(runs)
        (out / "report.json").write_text(
            json.dumps({"claude_version": version, "runs": runs, "failures": reasons}, indent=1)
        )
        bash = f" bash={result['bash']}" if run.default_limit else ""
        print(
            f"{run.name:14} results={result['results']} rc={result['rc']} timed_out={result['timed_out']} "
            f"init_ok={result['init_ok']} watched={','.join(result['watched_listed']) or '-'}{bash} "
            f"attempted={result['attempted']} model={result['model'] or '?'} {result['seconds']}s",
            flush=True,
        )
    reasons = verdict(runs)
    if reasons:
        print("FAIL:\n  " + "\n  ".join(reasons))
        return 1
    print("PASS: every run had one turn")
    return 0


if __name__ == "__main__":
    sys.exit(main())
