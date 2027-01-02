"""CCInvoker — async subprocess wrapper for claude -p CLI."""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from functools import wraps
from pathlib import Path

from genesis.cc import final_status, oom, roster, turn_deadline
from genesis.cc.checkout_lock import CheckoutAdmission, admit_launch
from genesis.cc.child_env import (
    FORK_DENY_ENTRY,
    deny_for,
    headless_deny,
    pin_dispatched_env,
    single_turn_env,
)
from genesis.cc.exceptions import (
    CCError,
    CCMCPError,
    CCMemoryPressureError,
    CCNetworkOfflineError,
    CCOverloadedError,
    CCProcessError,
    CCQuotaExhaustedError,
    CCRateLimitError,
    CCReplayUnsafeError,
    CCSessionError,
    CCStreamTruncatedError,
    CCTimeoutError,
)
from genesis.cc.later_turn import lists_a_task, mark_for, report_later_turn
from genesis.cc.provider_readiness import (
    contained_provider,
    isolated_provider,
    probing_provider,
    provider_status_isolated,
    rate_limit_rejected,
)
from genesis.cc.turn_deadline import MANAGED_TURN_PINS
from genesis.cc.types import (
    PROBE_CALLER_TAG,
    CCInvocation,
    CCModel,
    CCOutput,
    EffortLevel,
    StreamEvent,
    clamp_effort,
    model_supports_effort,
)
from genesis.memory.provenance import ORIGIN_EXTERNAL_UNTRUSTED
from genesis.observability.spans import SpanKind, start_span
from genesis.util.execution_privacy import private_execution
from genesis.util.inflight import inflight
from genesis.util.proc_kill import (
    ProcessCleanupUncertain,
    confirm_process_exit,
    kill_process_group,
    process_group_alive,
    reap_bounded,
    spawn_owned,
)
from genesis.util.systemd import literal_scope_args

logger = logging.getLogger(__name__)


def _contained_call(method):
    @wraps(method)
    async def run(self, invocation, *args, **kwargs):
        policy = invocation.peer_segment
        if policy is None:
            return await method(self, invocation, *args, **kwargs)
        policy.validate(invocation)
        invocation = replace(invocation, confirm_cleanup=True)
        with private_execution(), isolated_provider(contained=True):
            async with policy.invocation():
                return await method(self, invocation, *args, **kwargs)
    return run

# Free-text status matching in ``_classify_error``. A bare substring match on
# "429" also hit identifiers that merely contain the digits (UUIDs, request
# ids), so the code is matched as a whole token. The overload pattern is
# narrower still, because it drives a RE-RUN: "529" counts only beside the
# word "overloaded" or after "API Error:", and the word "overloaded" alone does
# not count at all (a model's own text can say a queue "looks overloaded").
# The CLI's JSON result is classified from its structured fields instead (see
# ``_cli_result_payload``), so this only sees stderr and error prose.
_OVERLOADED_RE = re.compile(r"overloaded_error|\b529\b\W{0,3}overloaded\b|\bapi error:?\s*529\b")
_STATUS_429_RE = re.compile(r"\b429\b")


def _cli_result_payload(stdout_text: str) -> dict | None:
    """Select the last raw CLI result, allowing trailing cleanup diagnostics.

    Never call on decoded model prose. Physical LF framing keeps Unicode line
    separators inside JSON strings from forging protocol records.
    """
    for line in reversed(stdout_text.split("\n")):
        if not line.lstrip().startswith("{"):
            continue
        try:
            data = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(data, dict) and data.get("type") == "result":
            return data
    return None


def _result_error_texts(payload: dict) -> list[str]:
    """The human-readable error strings a CLI result object carries."""
    texts: list[str] = []
    for key in ("result", "error"):
        value = payload.get(key)
        if isinstance(value, str):
            texts.append(value)
    errors = payload.get("errors")
    if isinstance(errors, list):
        texts.extend(e for e in errors if isinstance(e, str))
    return texts


def _clean_stop_reason(value: object) -> str | None:
    """One provider stop reason, or None: only a short non-empty string counts.

    The values are a closed provider vocabulary ("end_turn", "refusal", ...);
    anything else (a null fragment, a number, a swallowed dict) is no
    observation, and a pathological string is cut rather than carried whole
    into session rows and reports.
    """
    if not isinstance(value, str):
        return None
    cleaned = value.strip()[:64]
    return cleaned or None


def _event_stop_reason(event_raw: dict) -> str | None:
    """The stop reason one wire event asserts, across the shapes that carry one.

    A CLI assistant line nests it under ``message``; an Anthropic-style
    ``message_delta`` nests it under ``delta``; a result event may carry it at
    the top level. A synthetic assistant line (CC's own usage-limit notice,
    ``message.model == "<synthetic>"``) is not the model's answer, so its
    stop reason never counts as the session's.
    """
    etype = event_raw.get("type")
    if etype == "assistant":
        message = event_raw.get("message")
        if not isinstance(message, dict) or message.get("model") == "<synthetic>":
            return None
        if event_raw.get("isApiErrorMessage") is True:
            return None
        return _clean_stop_reason(message.get("stop_reason"))
    if etype == "message_delta":
        delta = event_raw.get("delta")
        return _clean_stop_reason(delta.get("stop_reason")) if isinstance(delta, dict) else None
    if etype == "result":
        return _clean_stop_reason(event_raw.get("stop_reason"))
    return None


def _observed_stop_reason(stdout_text: str) -> str | None:
    """The last stop reason in a captured stdout, for the non-streaming path.

    Scans physical lines newest-first (the same LF framing
    ``_cli_result_payload`` uses, so a separator inside a JSON string cannot
    forge a record) and stops at the first event that asserts one. A plain
    text result asserts none and reads as no observation.
    """
    for line in reversed(stdout_text.split("\n")):
        if not line.lstrip().startswith("{"):
            continue
        try:
            data = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(data, dict):
            reason = _event_stop_reason(data)
            if reason is not None:
                return reason
    return None


def _int_or_none(value: object) -> int | None:
    """An int from a JSON field: a real int, or a string of digits. Never a bool."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _overload_error(message: str, raw_text: str, payload: dict | None) -> CCError:
    """Keep replay eligibility separate from the original overload diagnosis."""
    from genesis.cc.transient_retry import replay_unsafe

    overload = CCOverloadedError(
        message,
        raw_text=raw_text,
        raw_event=payload,
        num_turns=_int_or_none(payload.get("num_turns")) if payload else None,
    )
    if replay_unsafe(overload):
        return CCReplayUnsafeError(message, cause=overload)
    return overload


# From CC 2.1.277 a headless resume RESTORES the CC session's saved totals — its
# changelog: a resume no longer starts "the session's cost and usage totals at
# zero; headless sessions now save their totals at exit". So a resumed `-p` call
# reports `total_cost_usd` (and `modelUsage`) as running totals for the whole CC
# session, while `usage` tokens stay per call. MEASURED on 2.1.280 across a
# resumed haiku -> haiku -> sonnet session: totals 0.0383 -> 0.0421 -> 0.1475,
# the earlier model's entry carried over, the session id unchanged. Nothing in the
# result itself marks the change: `num_turns` is 1 every call, there is no version
# field, and the switched-to model's own entry starts at this call's tokens — so
# the VERSION, which is what defines the behaviour, is the signal.
_CC_CUMULATIVE_COST_SINCE = (2, 1, 277)
_CC_VERSION_RE = re.compile(r"\s*(\d+)\.(\d+)\.(\d+)")
# After a failed `claude --version` read, how long before the same binary is
# asked again. The read sits on the turn path (CCInvoker._cc_version), so a CLI
# that HANGS on --version would otherwise hold every reply for the full 15 s
# timeout; with this, at most one reply per 10 minutes pays it. A transient
# failure recovers within the same window, and a replaced binary is a new key
# and is read at once.
_CC_VERSION_RETRY_S = 600.0


def parse_cc_version(text: str) -> tuple[int, int, int] | None:
    """Parse the leading ``X.Y.Z`` of ``claude --version`` output, else None."""
    m = _CC_VERSION_RE.match(text or "")
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


#: Prefix on a reason reported by a session that reads outside content.
EXTERNAL_REASON_LABEL = "the session says: "


def _split_final_status(invocation: CCInvocation, output: CCOutput) -> CCOutput:
    """Move a trailing ``final_status`` block off ``output.text`` (see cc/final_status.py).

    Both run paths return through here, so a caller that set ``report_status``
    reads the same text its parser read before the contract existed. An
    invocation that did not ask is never parsed. Accepted residual: the
    ``expect_output`` silent-cap check runs before this, so an answer that was
    ONLY the block reaches the caller as empty text without that alert; the
    caller's own empty-output handling then fails it mechanically.
    """
    if not invocation.report_status:
        return output
    text, report = final_status.split(output.text)
    if report is not None and report.reason and invocation.origin == ORIGIN_EXTERNAL_UNTRUSTED:
        # A session reading outside content can be steered into writing its
        # reason, and the reason reaches the owner's alert pages. Owner ruling:
        # show it, labeled as the session's words, never as Genesis's own.
        report = replace(report, reason=EXTERNAL_REASON_LABEL + report.reason)
    return replace(output, text=text, final_status=report)


def cost_is_cumulative_for(version: tuple[int, int, int] | None) -> bool:
    """Whether a CC of this version reports a resumed session's running totals.

    True on a FRESH session too, which is harmless: its first running total is
    its own cost, and ``cc_sessions.record_turn_cost`` keys its cursor by CC
    session, so a new session is never diffed against an old one. An unknown
    version reads as False — the additive reading CC used before 2.1.277.
    """
    return version is not None and version >= _CC_CUMULATIVE_COST_SINCE


def set_oom_score_adj(pid: int, score: int = 500) -> None:
    """Set OOM score adjustment for a process.

    Higher scores make the process more likely to be OOM-killed. CC subprocesses
    get +500 so the kernel kills them before genesis-server or qdrant. This is
    the container-side complement to the host VM's cgroup OOM scoring.

    This docstring used to say genesis-server sits at ``-500``. It never did.
    MEASURED 2026-09-08: the unit declared ``-500`` while the live process ran at
    ``100``, because a user manager cannot lower oom_score_adj below the inherited
    ``oom_score_adj_min`` of 0 without CAP_SYS_RESOURCE — the write fails silently.
    The unit now declares an achievable ``100``. RAISING needs no privilege.
    LOWERING is allowed down to the inherited ``oom_score_adj_min`` and is
    refused only below that floor without CAP_SYS_RESOURCE (measured on an
    owned CapEff-zero child on Linux 6.8: 0 -> 500 -> 100 -> 0 accepted, then
    -1 refused with EACCES and the value left unchanged). What an unprivileged
    manager cannot do is protect a process DOWN below its inherited floor, so
    every rung of the kill order below that floor has to be built by pushing
    sacrificial processes UP.
    """
    try:
        Path(f"/proc/{pid}/oom_score_adj").write_text(str(score))
        logger.debug("Set oom_score_adj=%d for PID %d", score, pid)
    except OSError as exc:
        logger.warning("Could not set oom_score_adj for PID %d: %s", pid, exc)


# The unit properties the scope actually carries. ONE tuple, consumed by BOTH
# the probe and the real invocation, because a probe that omits them answers a
# weaker question than the one that matters. systemd-run exits non-zero on a
# property it cannot accept — MEASURED on systemd 255: an unknown assignment
# ("Unknown assignment: BogusProperty=1") and an unparseable value ("Failed to
# parse MemoryMax=...") both exit 1 — and older systemd predates the ``N%``
# syntax these use. A property-free probe therefore SUCCEEDS on such a box, its
# verdict is cached for the process lifetime, and every real dispatch then dies
# inside systemd-run before Claude starts: the exact fail-closed-to-dead outcome
# the probe was added to prevent, converted from "no isolation" to "no CC".
# The sibling probe-then-commit sites (.claude/mcp/run-codebase-memory,
# scripts/lib/code_intel_index.sh) already set their own properties at probe
# time for this reason; this was the one that did not.
# IOWeight takes effect only where the user manager has the io controller; it
# is kept for hosts that delegate io, and the infrastructure posture check
# (infra_profile/cgroup_io.py) names it on hosts where it is inert.
# TasksMax: one runaway session cannot take the whole user budget. Background
# sessions still run beside the server in app.slice; moving them under the
# sessions' shared cap (genesis.slice) waits until a launch waits for room
# instead of failing, so a full cap cannot fail an unattended job.
_SCOPE_PROPERTIES = ("IOWeight=100", "MemoryHigh=62%", "MemoryMax=75%", "TasksMax=15%")
_SCOPE_DESCRIPTION = "Genesis CC session"


def _scope_argv(*trailing: str) -> list[str]:
    """`systemd-run` argv carrying `_SCOPE_PROPERTIES`, then `trailing` after `--`.

    With no `trailing` this is the prefix a caller prepends to its own command;
    with `/bin/true` it is the probe. Sharing the builder is what keeps the two
    from drifting apart again.
    """
    argv = ["systemd-run", "--user", "--scope", "--quiet", *literal_scope_args()]
    argv.append(f"--description={_SCOPE_DESCRIPTION}")
    for prop in _SCOPE_PROPERTIES:
        argv += ["-p", prop]
    argv.append("--")
    argv.extend(trailing)
    return argv


def _build_scope_args(announce: bool = True) -> list[str]:
    """Build systemd-run prefix for CC subprocess I/O isolation.

    Wraps the CC subprocess in a transient systemd scope with resource
    limits.  Each session gets its own cgroup under app.slice/run-XXXX.scope,
    separate from genesis-server.service.

    Memory limits are PERCENTAGES so they scale with the host: systemd
    resolves ``N%`` against the container's memory cgroup (verified: on a
    16 GiB container ``62%``→9.9 GiB soft, ``75%``→12 GiB hard). This keeps
    a heavy CC build from OOM-ing the box while auto-scaling up on larger
    installs and down on the 8 GiB floor — no hardcoded ceiling to re-tune.

    Returns an empty list if systemd-run is unavailable (graceful degradation)
    OR has no reachable user manager. The probe matters: ``which`` alone is not
    enough — an env-scrubbed spawner (some agent CLIs' shell tooling, CI
    runners, a stripped systemd context) has the binary but no
    DBUS_SESSION_BUS_ADDRESS/XDG_RUNTIME_DIR, and ``systemd-run --user`` then
    dies instantly with "Failed to connect to bus", taking the CC subprocess
    down with it at 0.0s. Measured on a live install.
    Same probe-then-commit pattern as .claude/mcp/run-codebase-memory, and the
    probe sets the SAME properties as the real invocation (`_SCOPE_PROPERTIES`)
    so a property the manager rejects fails at probe time rather than on every
    dispatch afterwards.

    Caching is asymmetric and lives in `_get_scope_args`: a SUCCESS is cached
    for the process lifetime, a FAILURE only until a backoff elapses. Set
    ``announce`` False on a retry so a permanently-unscoped box logs the
    warning once rather than on every re-probe forever.
    """
    if not shutil.which("systemd-run"):
        return []
    try:
        probe = subprocess.run(
            _scope_argv("/bin/true"),
            capture_output=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        # Same announced degradation as the non-zero-exit branch below. Without
        # it a timeout or a systemd-run that vanished between `shutil.which` and
        # exec drops MemoryHigh/MemoryMax silently, and the operator has no way
        # to tell an unscoped box from a scoped one.
        _log = logger.warning if announce else logger.debug
        _log(
            "systemd-run --user probe raised (%s: %s) — CC subprocesses will run "
            "WITHOUT the cgroup scope (no MemoryHigh/MemoryMax isolation)",
            type(exc).__name__,
            exc,
        )
        return []
    if probe.returncode != 0:
        _log = logger.warning if announce else logger.debug
        _log(
            "systemd-run --user probe failed (no user manager?) — CC subprocesses "
            "will run WITHOUT the cgroup scope (no MemoryHigh/MemoryMax isolation): %s",
            probe.stderr.decode(errors="replace").strip()[:200],
        )
        return []
    return _scope_argv()


# Cache the scope args. SUCCESS is cached for the process lifetime — a working
# user manager does not stop working, and the probe costs a subprocess.
#
# FAILURE is not, and the difference is the whole point. The old comment here
# ("they don't change during a process's lifetime") was written when this
# guarded a deterministic `shutil.which` result. It now guards a PROBE, which
# can fail transiently: a timeout under load, or `systemd --user` restarting
# during an update. genesis-server is long-lived, so caching one such failure
# forever silently drops MemoryHigh=62%/MemoryMax=75% from EVERY subsequent CC
# subprocess, for days — on a swapless box, which is the exact scenario the
# scope exists to prevent (see _build_scope_args). The degradation is announced
# once in a log line and then never re-evaluated, so the fail-open outlives its
# cause.
#
# The retry schedule ESCALATES rather than repeating at a fixed interval,
# because the two documented failure causes have opposite lifetimes. A user
# manager bouncing during a deploy resolves in seconds to minutes — worth
# re-probing soon. An env-scrubbed spawner with no reachable bus
# (_build_scope_args's docstring) is a PERMANENT property of that box, and a
# fixed 300s retry would probe it forever and log a warning 288x/day, turning
# a once-per-process announcement into noise. Escalating recovers fast from the
# transient case and decays to hourly on the permanent one.
_SCOPE_RETRY_SCHEDULE_S = (300.0, 900.0, 3600.0)

_SCOPE_ARGS: list[str] | None = None
_SCOPE_PROBE_FAILED_AT: float | None = None
_SCOPE_PROBE_FAILURES = 0
_SCOPE_PROBE_LOCK: asyncio.Lock | None = None


def _now() -> float:
    """Monotonic clock seam.

    Tests patch THIS, not `time.monotonic`. `invoker.time` is the stdlib module
    object, so monkeypatching its attribute replaces the clock for the whole
    interpreter for the duration of the test — including anything else pytest
    or a plugin is timing.
    """
    return time.monotonic()


def reset_scope_cache() -> None:
    """Test hook: clear the cached probe verdict and its backoff state."""
    global _SCOPE_ARGS, _SCOPE_PROBE_FAILED_AT, _SCOPE_PROBE_FAILURES  # noqa: PLW0603
    _SCOPE_ARGS = None
    _SCOPE_PROBE_FAILED_AT = None
    _SCOPE_PROBE_FAILURES = 0


def _scope_probe_lock() -> asyncio.Lock:
    """Single-flight guard: concurrent dispatches share one probe, not N."""
    global _SCOPE_PROBE_LOCK  # noqa: PLW0603
    if _SCOPE_PROBE_LOCK is None:
        _SCOPE_PROBE_LOCK = asyncio.Lock()
    return _SCOPE_PROBE_LOCK


def _scope_cooldown_active() -> bool:
    if _SCOPE_PROBE_FAILED_AT is None:
        return False
    idx = min(max(_SCOPE_PROBE_FAILURES - 1, 0), len(_SCOPE_RETRY_SCHEDULE_S) - 1)
    return _now() - _SCOPE_PROBE_FAILED_AT < _SCOPE_RETRY_SCHEDULE_S[idx]


async def _get_scope_args() -> list[str]:
    """Cached scope args. Success is permanent; failure retries on a backoff.

    ASYNC because the probe is a blocking `subprocess.run` with a 15s ceiling
    and both callers sit on the event loop. Retrying a failed probe on a timer
    — which is the whole point of the backoff — would otherwise reintroduce
    that stall periodically instead of once per process, on exactly the path
    (a probe that already failed, possibly by timing out) where it is most
    likely to be slow.
    """
    global _SCOPE_ARGS, _SCOPE_PROBE_FAILED_AT, _SCOPE_PROBE_FAILURES  # noqa: PLW0603
    if _SCOPE_ARGS:
        return _SCOPE_ARGS
    if _scope_cooldown_active():
        return []
    async with _scope_probe_lock():
        # Re-check under the lock: a concurrent dispatch may have probed while
        # this one waited, and its verdict is the one to honour.
        if _SCOPE_ARGS:
            return _SCOPE_ARGS
        if _scope_cooldown_active():
            return []
        first_failure = _SCOPE_PROBE_FAILURES == 0
        args = await asyncio.to_thread(_build_scope_args, first_failure)
        if args:
            _SCOPE_ARGS = args
            _SCOPE_PROBE_FAILED_AT = None
            _SCOPE_PROBE_FAILURES = 0
        else:
            _SCOPE_PROBE_FAILED_AT = _now()
            _SCOPE_PROBE_FAILURES += 1
        return _SCOPE_ARGS or []


# A minimal, runtime-generated CC settings file that registers the hooks a
# dispatched session cannot otherwise receive. Lives outside the repo so it is
# install-local and never committed; regenerated idempotently (see
# cc_span_settings_path).
_CC_SPAN_SETTINGS_PATH = Path.home() / ".genesis" / "cc-span-settings.json"

# The hook that enforces GENESIS_BASH_ALLOWLIST, named once so the registration
# and the pre-launch checks that verify it cannot drift apart.
_ALLOWLIST_GUARD_SCRIPT = "hooks/bash_allowlist_guard.sh"

# The guard that keeps hand edits out of the install's primary checkout (it blocks
# the file tools and reports Bash changes after the fact); registered for
# dispatched sessions by cc_span_settings_path.
_MAIN_CHECKOUT_GUARD_SCRIPT = "hooks/main_checkout_guard.py"


def _main_checkout_guard_entry(genesis_hook: Path, matcher: str) -> dict[str, object]:
    """One hook entry running the main-checkout guard on ``matcher``. 30s: a killed
    PreToolUse hook lets the call proceed, and the guard stops its own git queries
    at 20s so it can say so; the same bound serves its after-the-fact Bash check."""
    return {
        "matcher": matcher,
        "hooks": [
            {
                "type": "command",
                "command": shlex.join([str(genesis_hook), _MAIN_CHECKOUT_GUARD_SCRIPT]),
                "timeout": 30,
            },
        ],
    }


def _turn_deadline_hooks(env_pins: dict[str, str] | None) -> dict[str, list[dict[str, object]]]:
    """The wrap-up hook's registrations (#5933, D3), exactly when ``env_pins`` are
    the managed-turn variant's, so the hook is present wherever its limits are.
    Empty when the launcher is absent: the hook could not run."""
    if not turn_deadline.carries_managed_pins(env_pins):
        return {}
    from genesis import env

    genesis_hook = env.repo_root() / ".claude" / "hooks" / "genesis-hook"
    return turn_deadline.hook_registrations(genesis_hook) if genesis_hook.exists() else {}


def _launch_pins(inv: CCInvocation, settings_pins: dict[str, str] | None) -> dict[str, str]:
    """The settings ``env`` a launch pins: the credential and confinement pins
    (computed by the async spawn paths, or here), plus the per-session helper caps
    of a same-owner managed turn. One function for the launch and for the
    allowlist check, so both name the same hash-named settings file."""
    pins = (
        settings_pins
        if settings_pins is not None
        else _settings_env_pins(tuple(inv.bash_allowlist))
    )
    # The confinement pins win any future key clash with the per-turn limits.
    return {**MANAGED_TURN_PINS, **pins} if inv.managed_turn else pins


# A sealed `gh` configuration for allowlisted sessions. Shared rather than
# per-dispatch because its content is derived from the operator's own gh config
# and is identical for every dispatch, so one idempotently-maintained directory
# has no cleanup surface and no concurrent-writer problem.
_SEALED_GH_CONFIG_DIR = Path.home() / ".genesis" / "gh-sealed"

# EVERY environment variable gh reads as a CREDENTIAL. Enumerated from
# `gh help environment` (gh 2.100.0, consulted 2026-09-26), NOT from recall:
#
#   "`GH_TOKEN`, `GITHUB_TOKEN` (in order of precedence): an authentication
#    token that will be used when ..."
#   "`GH_ENTERPRISE_TOKEN`, `GITHUB_ENTERPRISE_TOKEN` (in order of precedence):
#    an authentication token that will be used when a command targets a GitHub
#    Enterprise Server host."
#
# The first version of this pinned `GH_TOKEN` ALONE, which was a denylist of one
# wearing the grammar of a fix. MEASURED: with `GH_TOKEN=""` and
# `GITHUB_TOKEN=<value>`, `gh auth token` returns the fallback — so the pin was
# bypassed by the variable one line below it in gh's own documentation.
#
# ENFORCEMENT IS NOT HERE. `_assert_no_gh_credentials` checks these at the launch
# gate, for every invocation. Do not move the check into a per-binary hardening:
# that is where it started, and it made an every-session claim depend on an
# invocation shape almost nothing uses.
#
# The lesson is narrow and worth keeping: `_gh_hardening` already enumerates gh's
# PROGRAM routes from this same document, and says so proudly. The token half was
# then hand-picked from memory. Read the doc for BOTH halves, or the discipline is
# decoration. If a future gh release adds a credential variable, add it here and
# cite the release — a name recalled without a citation is how this broke.
#
# EMPTY, NOT POPPED, and the tradeoff is stated because the reasons cut both
# ways. Empty is what gh reads as unset (MEASURED), and a present-and-empty key
# is something the launch gate can VERIFY — a popped key is indistinguishable
# from one that was never set, so `_assert_no_gh_credentials` would have nothing
# to assert. The cost: for a NON-gh reader of these names, empty is still SET,
# which yields an empty-credential 401 rather than a clean unauthenticated path.
# No in-repo consumer exists today — MEASURED 2026-09-26, every reference in
# `src/` and `scripts/` is in this file, and the only other uses are CI
# workflows, which do not run in a dispatched session's environment. Revisit if
# a library reading `GITHUB_TOKEN` is ever added to a dispatch path.
_GH_CREDENTIAL_ENV = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
)

# gh reads `config.yml` for aliases, pager and editor. Synthesised rather than
# copied: the session needs a file to exist (gh writes one on migration
# otherwise, which a read-only directory would turn into a hard failure), and
# the values we want are exactly "no aliases, no shell-spawning pager".
_SEALED_GH_CONFIG_YML = 'version: "1"\npager: cat\naliases: {}\n'


#: How deep the purge will recurse before refusing. The seal is a FLAT set of
#: files by construction, so any nesting at all is planted; 32 is far past
#: anything legitimate and far short of Python's frame limit. Unbounded recursion
#: raised RecursionError out of ``_sealed_gh_config_dir``'s documented
#: "returns None" contract — MEASURED on a 1200-deep planted tree, it escaped into
#: the caller AND left the seal at 0700, which is its only write protection.
_MAX_SEAL_PURGE_DEPTH = 32


def _purge_dir_entries(dir_fd: int, label: Path, depth: int = 0) -> None:
    """Empty a directory through its DESCRIPTOR, never through its path.

    Every removal is relative to ``dir_fd``, so nothing here can be redirected by
    replacing a component of the path after the caller opened it. Subdirectories
    recurse the same way: opened with ``O_DIRECTORY | O_NOFOLLOW`` relative to
    their parent's descriptor, so a symlinked subdirectory raises rather than
    being followed, and is then unlinked as the link it is.

    ``shutil.rmtree`` is deliberately not used. It walks by PATH, which is the
    property that made the previous version write through planted links, and its
    ``dir_fd``-based hardening is not available on every platform this runs on.

    ``label`` is for logging only — it is the path the descriptor was opened
    from, which may no longer resolve there, and it is never used to address
    anything.

    DEPTH IS BOUNDED. A deep planted tree previously raised RecursionError, which
    is not an OSError, so it escaped ``_sealed_gh_config_dir``'s except clause and
    its documented "answers None" contract — and left the seal at 0700 on the way
    out. Refusing with OSError keeps the failure inside the contract.
    """
    # NOT SELF-HEALING, and that is deliberate rather than overlooked. Refusing
    # leaves the planted tree in place, so every later call refuses too and the
    # seal stays unusable until somebody removes it by hand. The alternative is
    # recursing without limit through a structure an attacker chose the depth of.
    # The message therefore says what to do, because an operator reading a log is
    # the recovery path.
    if depth > _MAX_SEAL_PURGE_DEPTH:
        raise OSError(
            f"gh seal at {label} nests deeper than {_MAX_SEAL_PURGE_DEPTH} levels; "
            f"refusing to recurse further. A seal is a flat set of files, so this "
            f"was planted, and dispatches needing it will keep failing until the "
            f"directory is removed by hand."
        )
    for entry in os.scandir(dir_fd):
        st = os.lstat(entry.name, dir_fd=dir_fd)
        if stat.S_ISDIR(st.st_mode):
            # A real subdirectory. The seal is a flat set of files by
            # construction, so its whole purpose since the extension finding is
            # that `<seal>/gh/extensions` does not exist.
            sub_fd = os.open(
                entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd
            )
            try:
                os.fchmod(sub_fd, 0o700)
                _purge_dir_entries(sub_fd, label / entry.name, depth + 1)
            finally:
                os.close(sub_fd)
            os.rmdir(entry.name, dir_fd=dir_fd)
            continue
        if stat.S_ISLNK(st.st_mode):
            logger.warning(
                "removing a symlink named %r from the gh seal at %s; a seal entry "
                "is a real file by construction, so this was planted",
                entry.name,
                label,
            )
        elif st.st_nlink != 1:
            # Not fatal — we are deleting it — but the only way this arises is a
            # deliberately planted second name, so it is worth one line.
            logger.warning(
                "removing %r from the gh seal at %s: st_nlink=%d, so a name "
                "outside the seal shares this inode",
                entry.name,
                label,
                st.st_nlink,
            )
        os.unlink(entry.name, dir_fd=dir_fd)


def _sealed_gh_config_dir(*, wait_for_lock: bool = True) -> str | None:
    """A read-only ``GH_CONFIG_DIR`` that keeps ``gh`` from spawning a shell.

    THE PROBLEM. ``gh`` can be told to run arbitrary commands through its own
    configuration — a shell alias, a pager, an editor, an extension. Every one
    of those is reached with ``gh`` as the first token, so a first-token
    allowlist permits the command that installs the escape AND the command that
    triggers it. VERIFIED executing: two permitted ``gh`` invocations were
    enough to run an arbitrary program. That matters most on the one profile
    that has an allowlist, which is also the one that reads external pull
    request threads, i.e. attacker-authored text.

    THE FIX. Point the session at a directory gh cannot write: an unwritable
    ``config.yml`` means ``gh alias set`` and ``gh config set`` fail, and the
    synthesised contents pin the pager to ``cat`` so the pager route is closed
    even before that. MEASURED: both write paths (``gh alias set``,
    ``gh config set``) return non-zero.

    DO NOT expect gh to be otherwise transparent under this seal. An earlier
    version of this paragraph said "auth still resolves, ordinary ``gh`` commands
    including live API calls still work" — MEASURED in the era when the seal
    copied a credential, and falsified by removing it. gh cannot authenticate
    from this seal at all, which is deliberate rather than a side effect: a
    public read exits 4 ("please run gh auth login"), so the capability is
    non-functional and not merely write-limited.

    NO CREDENTIAL IS COPIED, and that is deliberate. The seal is synthesised
    end to end, so ``gh`` reading it holds no credential — MEASURED:
    ``gh auth status`` against this seal reports "not logged into any GitHub
    hosts", against a control that authenticates. That is a claim about ``gh``
    and NOT about the session: what a session can reach is decided by its tool
    scope, and the operator's own gh config stays on disk. See
    ``_assert_no_gh_credentials`` for the environment half.

    Until 2026-09-25 this copied ``hosts.yml``, because that is where gh finds
    the token. The argument was that the copy moves a secret rather than widening
    who can read it, which is true and was the wrong question: it handed a
    session that can be talked into running one ``gh`` command a credential with
    MEASURED scopes ``delete_repo``, ``gist``, ``read:org``, ``repo``,
    ``workflow`` ON THE INSTALL WHERE THAT WAS MEASURED — the scope list is a
    property of one operator's ``gh auth login``, not of this code; what is
    general is that whatever the operator holds, the session held too. A profile
    whose whole point is that it reads EXTERNAL pull requests should not hold a
    token that can delete repositories.

    THERE IS NO ARMING PATH YET, and this comment deliberately does not pretend
    otherwise. Removing the credential removes a capability the ``steward``
    profile's own prompt still asks for (comment / reopen / close), which is
    survivable only because that profile has never run — MEASURED: 0 rows in
    ``cc_sessions`` for it. A deliberate operator grant is the follow-up work,
    not something this change quietly provides.

    Returns the directory, or ``None`` when it cannot be prepared. The caller
    REFUSES TO LAUNCH on that; it is not a degraded mode, because the fallback
    is the operator's own writable config.

    THIS DIRECTORY DOES NOT COVER EXTENSIONS. MEASURED: they resolve from the
    data dir, not from here, so sealing the config dir alone leaves
    ``gh extension`` wide open. ``_gh_hardening`` closes that by pointing
    ``XDG_DATA_HOME`` at this same directory; the measurement lives there.

    NOT a complete confinement of ``gh``. Subcommands that write files to
    caller-chosen paths remain available. The allowlist bounds the binary; this
    bounds one binary's self-reconfiguration. Both limits are documented in
    ``.claude/docs/background-sessions.md``.
    """
    target = _SEALED_GH_CONFIG_DIR
    try:
        # ONE synthesised file, and nothing read from the operator's own gh
        # config. There is therefore no source directory to resolve: the
        # GH_CONFIG_DIR / $XDG_CONFIG_HOME/gh / ~/.config/gh precedence chain
        # that used to live here existed only to locate `hosts.yml`, and went
        # with the copy.
        #
        # `hosts.yml` is no longer in `desired`, so `_seal_matches` reports a
        # mismatch on a seal that still holds one and the stale sweep below
        # unlinks the copied token. DO NOT read that as the migration.
        #
        # THIS FUNCTION HAS TWO CALLERS, and the difference decides how urgently
        # everything below matters. `_gh_hardening` reaches it only for an
        # invocation declaring a Bash allowlist, and no such dispatch has ever run
        # on this install (MEASURED: 0 rows) — that is the DORMANT caller.
        # `reconcile_gh_seal()` reaches it at EVERY server start, which is what
        # actually heals an install that ran the copying version, and what makes
        # the link and race routes below live rather than theoretical. An earlier
        # draft of this comment called `_gh_hardening` the only caller while
        # naming the second one three lines later; that reading is what made a
        # boot-time destructive path look like dead code.
        desired = {"config.yml": _SEALED_GH_CONFIG_YML}
        if _seal_matches(target, desired):
            return str(target)
        # REWRITES ARE SERIALISED. The seal is one shared directory, and the
        # rewrite is not atomic — it chmods the directory writable, unlinks,
        # writes, then chmods back. Two dispatches arriving together (first run,
        # or just after the operator's token changes) would otherwise interleave,
        # and the loser gets PermissionError mid-write, returns None, and the
        # caller refuses a launch that should have succeeded.
        target.parent.mkdir(parents=True, exist_ok=True)
        lock_path = target.parent / f"{target.name}.lock"
        # O_NOFOLLOW, AND NOT TRUNCATING. The lock lives in the seal's PARENT and
        # was opened `"w"` — which both follows a symlink and truncates what it
        # lands on, BEFORE any check on the seal itself. MEASURED: with
        # `<seal>.lock` symlinked at an unrelated file, that file was truncated
        # to zero bytes while the seal reconciled normally, so nothing reported a
        # problem. This is the same class as the symlinked-seal routes below and
        # a DIFFERENT spelling: the three checks added for those all run later
        # than this line, so none of them covered it.
        #
        # O_NOFOLLOW raises ELOOP when the final component is a link, which is
        # the refusal we want; O_CREAT|O_RDWR without O_TRUNC means an existing
        # real lock file is reused rather than emptied, and flock needs no
        # content. LIMIT, stated because O_NOFOLLOW does not imply it: only the
        # FINAL component is guarded. A symlinked ANCESTOR still resolves — that
        # is a broader compromise than this function can bound, and closing it
        # needs openat2/RESOLVE_NO_SYMLINKS rather than a flag here.
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            lock_file = os.fdopen(lock_fd, "r+", encoding="utf-8")
        except Exception:
            # `fdopen` TAKES OWNERSHIP of the descriptor only once it succeeds.
            # Without this the fd leaks on failure, and this function runs at
            # every server start, so a repeating failure would exhaust the
            # process table's descriptors rather than just failing.
            os.close(lock_fd)
            raise
        with lock_file as lock:
            # `wait_for_lock=False` is the boot path (`reconcile_gh_seal`): a
            # lock held by a stuck process must not hang server startup before
            # secrets and the database initialise. LOCK_NB raises
            # BlockingIOError, an OSError, which the handler below turns into a
            # logged None, and the next boot retries.
            fcntl.flock(lock, fcntl.LOCK_EX if wait_for_lock else fcntl.LOCK_EX | fcntl.LOCK_NB)
            # Re-check under the lock: the writer we queued behind may have
            # already produced exactly what we want.
            if _seal_matches(target, desired):
                return str(target)
            # EVERY OPERATION BELOW GOES THROUGH A PINNED DIRECTORY
            # DESCRIPTOR, never through the path again. Four path-level checks
            # used to stand here — one per link trick somebody had thought of —
            # and each round of review found the next spelling they missed:
            #
            #   * a SYMLINKED seal directory: `chmod`/`iterdir`/`rmtree` follow
            #     it, so the rewrite emptied somebody else's directory and left
            #     it at 0500 (MEASURED).
            #   * a SYMLINK named `config.yml`: `is_file()` follows it and the
            #     name is in `desired`, so the sweep KEPT it and the write landed
            #     on its target (MEASURED).
            #   * the LOCK FILE, one directory up, opened in a truncating mode
            #     before any of those checks ran (MEASURED, fixed above).
            #   * a HARDLINK named `config.yml`: `is_symlink()` is False,
            #     `is_file()` is True, the name is in `desired` — so the sweep
            #     kept it and the write landed on the other name's inode. Worse,
            #     `_seal_matches` had no `st_nlink` check, so a hardlink holding
            #     the right bytes at 0400 reported the seal CLEAN while a
            #     writable name outside it owned gh's `config.yml`. MEASURED: an
            #     alias was written through that name and read back from inside
            #     the seal, which is the escape this whole mechanism exists to
            #     close. The 0500 directory mode is the seal's only write
            #     protection, and a second link is a way around it.
            #
            # Enumerating link tricks was the wrong shape. `O_DIRECTORY |
            # O_NOFOLLOW` refuses a symlinked directory by CONSTRUCTION (ELOOP,
            # caught below), and the descriptor then pins that inode for the rest
            # of the rewrite — so a swap between the check and the write has
            # nothing to act on, which also closes the time-of-check window the
            # path-level version had. `O_EXCL | O_NOFOLLOW` on each created file
            # guarantees a brand-new inode at `st_nlink == 1`, so no pre-planted
            # link of either kind can be written through.
            #
            # The seal may not exist yet, and `os.open(..., O_DIRECTORY)` cannot
            # create it. `os.mkdir` rather than `Path.mkdir(exist_ok=True)`: on
            # an existing entry mkdir raises EEXIST whatever that entry IS, and
            # the O_NOFOLLOW open below then refuses a symlinked one. `exist_ok`
            # would have accepted it silently, which is the shape of the first
            # bug in this list.
            with contextlib.suppress(FileExistsError):
                os.mkdir(target, 0o700)
            dir_fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                # THE MODE IS RESTORED WHATEVER HAPPENS. The rewrite opens the
                # seal at 0700 to work inside it, and 0500 is the only write
                # protection it has. Without this `finally`, any failure in
                # between — a refused purge, a planted name, a write error —
                # returned None while LEAVING THE SEAL WRITABLE. MEASURED on a
                # 1200-deep planted tree: the seal was left at 0700. Wrong
                # CONTENTS after a failure are self-correcting, because
                # `_seal_matches` refuses them and the next call rewrites; being
                # WRITABLE is not.
                try:
                    os.fchmod(dir_fd, 0o700)
                    # EVERYTHING GOES, including a file whose name is in
                    # `desired`. The old code kept a matching entry to avoid
                    # churn, and that `continue` is what two of the earlier
                    # defects were made of: it is the branch that preserves a
                    # planted link. Nothing is kept now, so there is nothing to
                    # vouch for — and it costs nothing, because `_seal_matches`
                    # already returned early when the whole seal was correct, so
                    # reaching here means something was wrong.
                    _purge_dir_entries(dir_fd, target)
                    for name, body in desired.items():
                        # O_EXCL: the purge above removed every name, so a name
                        # that exists NOW was created between the two, and
                        # refusing is right. O_NOFOLLOW is belt-and-braces with
                        # O_EXCL.
                        fd = os.open(
                            name,
                            os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                            0o600,
                            dir_fd=dir_fd,
                        )
                        try:
                            # WRITE IN A LOOP. `os.write` may write FEWER bytes
                            # than it was given and reports that only in its
                            # return value, which the first version of this
                            # discarded — the `write_text` it replaced looped
                            # internally, so the rewrite INTRODUCED this gap
                            # rather than inheriting it. Unlikely at 36 bytes on a
                            # regular file, and silent when it happens: a
                            # truncated `config.yml` can lose the `pager: cat`
                            # line, re-opening the pager route.
                            payload = body.encode("utf-8")
                            written = 0
                            while written < len(payload):
                                n = os.write(fd, payload[written:])
                                if n <= 0:  # pragma: no cover - defensive
                                    raise OSError(
                                        f"short write to the gh seal's {name!r}: "
                                        f"{written} of {len(payload)} bytes"
                                    )
                                written += n
                            os.fchmod(fd, 0o400)
                        finally:
                            os.close(fd)
                finally:
                    # Best effort, and deliberately swallowing: on the failure
                    # path we are already carrying the real error, and failing to
                    # re-seal must not replace it with a less informative one. On
                    # the success path this IS the chmod that seals it.
                    with contextlib.suppress(OSError):
                        os.fchmod(dir_fd, 0o500)
                # VERIFY WHAT WAS PRODUCED, under the lock, before reporting
                # success. The rewrite was previously write-only: an entry planted
                # between the last create and the final chmod ended up INSIDE the
                # finished 0500 seal and this function returned the path as though
                # it were clean (MEASURED with an extension subtree).
                # `_seal_matches` would catch it — one dispatch later, i.e. after
                # the session it should have stopped had already run. Checking here
                # costs one lstat per entry and makes a success return mean what
                # every caller already reads it as.
                if not _seal_matches(target, desired):
                    logger.error(
                        "gh seal at %s does not match its intended contents "
                        "immediately after being written; refusing the launch "
                        "rather than reporting a seal that was not achieved",
                        target,
                    )
                    return None
            finally:
                os.close(dir_fd)
        return str(target)
    except (OSError, UnicodeError):
        logger.warning("Could not prepare the sealed gh config at %s", target, exc_info=True)
        return None


def reconcile_gh_seal() -> None:
    """Bring an EXISTING sealed gh config back to its credential-free shape.

    WHY THIS EXISTS, and why it is not merely tidy. Removing the credential copy
    relies on the stale sweep inside ``_sealed_gh_config_dir``, which runs only
    when that function is called — and its OTHER caller is ``_gh_hardening``,
    reachable only for an invocation that declares a Bash allowlist. Exactly one
    shipped profile declares one, it has never been dispatched, and a companion
    change removes it; so without this, an install that already ran the copying
    version would keep the operator's token in the seal INDEFINITELY, while the
    change that removed the copy claims installs "heal themselves with no
    migration step". That claim is only true with a sweep keyed on nothing but its
    own existence, which is this.

    AND THIS FUNCTION IS WHY THAT SWEEP IS A BOOT-TIME PATH. Calling it here turns
    machinery that had effectively never executed into something that runs on
    every start, which is the whole reason the link, hardlink, file-type and race
    routes in ``_sealed_gh_config_dir`` were worth closing rather than noting.

    Deliberately a NO-OP when no seal directory exists. This must not CREATE one:
    the seal is machinery for a capability most installs never use, and building
    it unprompted would put a directory on every box to solve a problem only some
    have.

    NEVER RAISES, and that is now enforced by an outer guard rather than argued
    from which calls can fail. The earlier version reasoned that
    ``_sealed_gh_config_dir`` catches OSError/UnicodeError itself — true, and it
    missed that this function does its OWN filesystem work first: ``is_dir``,
    ``is_symlink`` and an eager ``os.readlink`` in a log argument, the last of
    which raises if the link is removed between the check and the read. It held
    only because the startup caller wraps it in ``except Exception``, which is not
    the reason the docstring gave. A blanket try here means the guarantee does not
    depend on anyone re-deriving that list after the next edit.

    The caller is a startup path where a failure must not block boot — an
    unhealed seal is the status quo, not a regression.
    """
    try:
        if not _SEALED_GH_CONFIG_DIR.is_dir():
            # A non-directory HERE is not always "no seal yet". `is_dir()` is also
            # False for a symlink pointing at a FILE, and for a file or FIFO left
            # under that name — all of which are planted, not absent. Saying
            # nothing would make a deliberate obstruction indistinguishable from
            # the ordinary case of an install that has never dispatched.
            if _SEALED_GH_CONFIG_DIR.exists() or _SEALED_GH_CONFIG_DIR.is_symlink():
                logger.error(
                    "gh seal path %s exists but is NOT a directory; not "
                    "reconciling. A seal is a directory by construction, so this "
                    "was planted. Nothing was modified.",
                    _SEALED_GH_CONFIG_DIR,
                )
            return
        # A SYMLINKED SEAL IS NOT RECONCILED, IT IS REPORTED. `is_dir()` follows
        # the link, so without this the startup path would hand
        # `_sealed_gh_config_dir` a directory belonging to something else. That
        # function refuses too (its `O_NOFOLLOW` open cannot do otherwise), but
        # this check keeps the refusal cheap and the log specific: this runs on
        # EVERY boot, and converting a dormant sweep into a boot-time one is
        # exactly what made these routes worth closing.
        if _SEALED_GH_CONFIG_DIR.is_symlink():
            # Read the target defensively: it is only for the log, and the link
            # can be gone by now. Losing the target must not lose the WARNING.
            try:
                points_at: object = os.readlink(_SEALED_GH_CONFIG_DIR)
            except OSError:
                points_at = "<unreadable>"
            logger.error(
                "gh seal at %s is a SYMLINK (-> %s) — not reconciling. A seal is "
                "a real directory by construction, so this was planted; nothing "
                "was modified.",
                _SEALED_GH_CONFIG_DIR,
                points_at,
            )
            return
        if _sealed_gh_config_dir(wait_for_lock=False) is None:
            logger.warning(
                "gh seal at %s could not be reconciled; if it holds a copied "
                "credential from an older version, that copy is still present",
                _SEALED_GH_CONFIG_DIR,
            )
    except Exception:
        logger.warning(
            "gh seal reconciliation at %s failed; an existing seal may still "
            "hold a credential copied by an older version",
            _SEALED_GH_CONFIG_DIR,
            exc_info=True,
        )


def _seal_matches(target: Path, desired: dict[str, str]) -> bool:
    """Is the sealed directory already exactly ``desired``?

    Compares CONTENT and MODES both, because a seal whose files are writable is
    not a seal — a rewrite interrupted between its chmod-writable and its
    chmod-back leaves the right bytes at the wrong permissions, and a
    content-only check would call that good.

    ANY DIRECTORY ENTRY MEANS NO. Enumerating only ``is_file()`` was blind to
    the one thing the seal exists to prevent: ``XDG_DATA_HOME`` points here, so
    a planted ``gh/extensions/gh-x`` re-opens the extension route while this
    function reports the seal CLEAN and the stale sweep — also file-only —
    leaves it in place, permanently, at 0500. MEASURED before the fix: a
    planted extension survived a reseal and ``_seal_matches`` returned True.
    The seal is a flat set of files by construction, so a directory is never
    legitimate here and needs no name check.

    ANSWERS "NO" RATHER THAN RAISING when the directory moves under it. The
    first caller runs this OUTSIDE the rewrite lock, so a concurrent writer
    unlinking a stale file between the listing and the read is expected, not
    exceptional. Letting that escape would reach the caller's fallback and
    REFUSE a launch that should have succeeded — the queue-behind-the-lock path
    exists precisely to handle it, and it is only reached by returning False.
    Fail-closed is preserved: an unconfirmable seal is never reported as
    matching.
    """
    try:
        # EVERY ANSWER COMES FROM AN OPEN DESCRIPTOR, never from a path restated
        # between the check and the read. Two defects drove this shape, and the
        # second is why the first fix was not enough.
        #
        # FILE TYPE IS AN ALLOWLIST. This began as a denylist — reject symlinks,
        # then also directories — and each review round found the next type
        # nobody had listed. The fifth was a FIFO: not a symlink, not a
        # directory, and `is_file()` is ALSO False for it, so it was dropped from
        # the comparison set entirely, `set(present)` still equalled
        # `set(desired)`, and this reported the seal CLEAN. MEASURED: it survived
        # both the boot reconciliation and the dispatch rewrite unlogged, and gh
        # then read the planted name THROUGH the pipe and adopted the account in
        # it. So an entry must be a REGULAR FILE and every other type is a
        # non-match by construction — the same correction made to the binary
        # hardening in this change.
        #
        # AND THE CHECK MUST NOT BE ANSWERED FROM A CACHED STAT. The first
        # version of the allowlist took one `lstat` per path and then read the
        # CONTENT with a fresh `read_text()` by path — so the type gate described
        # one inode and the read reached whatever the name pointed at by then.
        # MEASURED with a racing writer: 1 false-CLEAN verdict in 509,533 trials,
        # where a clean verdict was only reachable by following a link the type
        # gate had rejected. One hit is one escape, because a True here returns
        # without rewriting and gh then reads through the planted link.
        #
        # `O_NOFOLLOW` makes the type gate part of the OPEN — a symlink raises
        # rather than resolving — and `fstat` on the resulting descriptor
        # describes exactly the inode the bytes come from. `O_NONBLOCK` is what
        # keeps a FIFO from hanging: `read_text` on one with no writer blocks
        # INDEFINITELY (MEASURED), which would wedge this function on every
        # dispatch and, since the reconciliation calls it, every boot.
        #
        # ORDER IS DELIBERATE: type, then link count, then mode, then bytes. An
        # earlier test of this believed it was exercising the type gate while the
        # MODE gate was rejecting its fixture first — three of its four arms were
        # vacuous. Cheapest-and-most-fundamental first also means a planted entry
        # is rejected before anything reads it.
        #
        # WHICH GATE CATCHES WHAT, measured rather than argued — this comment has
        # been wrong in BOTH directions, and each time the error was reasoning
        # where a five-line probe was available.
        #
        # It first claimed the type test was redundant: "a FIFO reads as b'' under
        # O_NONBLOCK so the content compare rejects it anyway". True of an EMPTY
        # pipe, generalised without testing a full one. A pipe holds data with no
        # writer attached — hold a reader open, write the seal constant, close the
        # write end, and a descriptor read returns those 36 bytes. In the code as
        # it stood then, only the type test refused that.
        #
        # It then claimed the type test was therefore the SOLE gate. Also wrong,
        # because the size gate further down landed in the same round: MEASURED, a
        # loaded FIFO reports st_size == 0, and so do a socket and a directory. In
        # the shipped ORDER this test runs FIRST, so it is what actually refuses a
        # pipe — but REMOVE it and the size gate refuses the same fixture, so
        # deleting this line alone changes no outcome. (An earlier version of this
        # comment said the size gate fires "before" the type test. It does not; it
        # is below. The shadowing conclusion was right and the ordering word was
        # wrong, which is its own small lesson about writing down a sequence
        # without reading it.)
        #
        # So the two SHADOW each other, and neither can be shown load-bearing by
        # deleting it alone — which is why their sweep arms are deliberately
        # COMBINED. Both stay: this one refuses before any read, and it is what
        # still holds if `desired` ever carries an entry whose length is not
        # fixed, which would make the size gate stop discriminating.
        #
        # The neighbouring judgement about this function's own `O_NOFOLLOW` on the
        # DIRECTORY does stand: following a link to a VALID seal yields a correct
        # answer, and gh reaches the same place by following the same link. The
        # refusal that carries weight is in the REWRITE's open.
        dir_fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if os.fstat(dir_fd).st_mode & 0o777 != 0o500:
                return False
            names = os.listdir(dir_fd)
            if set(names) != set(desired):
                return False
            for name in names:
                fd = os.open(
                    name,
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                    dir_fd=dir_fd,
                )
                try:
                    fst = os.fstat(fd)
                    if not stat.S_ISREG(fst.st_mode):
                        return False
                    # st_nlink == 1: NO SECOND NAME FOR THIS INODE. A HARDLINK
                    # holding the right bytes at 0400 otherwise reported this
                    # seal CLEAN while a WRITABLE name outside it owned gh's
                    # `config.yml` — MEASURED, an alias was written through that
                    # outside name and read back from inside the seal, which is
                    # the escape this whole mechanism exists to close. The 0500
                    # directory mode is the seal's only write protection and a
                    # second link goes around it, invisibly to any content or
                    # mode check.
                    if fst.st_nlink != 1:
                        return False
                    if fst.st_mode & 0o777 != 0o400:
                        return False
                    # SIZE GATE, and it is a denial-of-service fix rather than an
                    # optimisation. The read had no bound, so a planted
                    # `config.yml` of arbitrary size was read into memory in full
                    # before the comparison rejected it. MEASURED: 64 MiB sparse
                    # cost 0.33s and +192 MiB RSS — about 3x the file, linear, and
                    # a multi-GiB plant is free to create with `truncate`. This
                    # function runs from `reconcile_gh_seal` at bootstrap step
                    # ONE, synchronously, before secrets and DB init, and the read
                    # happens before the purge — so it is not self-healing either.
                    #
                    # It is also strictly MORE correct than reading first: a size
                    # that differs from the expected bytes is a content mismatch by
                    # definition, so there is nothing to learn from the contents.
                    #
                    # THE READ CEILING IS THE LOAD-BEARING HALF, though, and calling
                    # it belt-and-braces was wrong. MEASURED by mutation: removing
                    # this size gate ALONE does not restore the denial, because
                    # `remaining` still caps the read at `len(expected) + 1`. Only
                    # removing both reinstates it. What the size gate adds is
                    # avoiding the read entirely, and rejecting every non-regular
                    # type — all of which report st_size 0.
                    expected = desired[name].encode("utf-8")
                    if fst.st_size != len(expected):
                        return False
                    chunks: list[bytes] = []
                    remaining = len(expected) + 1
                    while remaining > 0:
                        chunk = os.read(fd, remaining)
                        if not chunk:
                            break
                        chunks.append(chunk)
                        remaining -= len(chunk)
                    if b"".join(chunks) != expected:
                        return False
                finally:
                    os.close(fd)
            return True
        finally:
            os.close(dir_fd)
    except (OSError, UnicodeError):
        # `UnicodeError` is unreachable for the `desired` this module ships, since
        # the only encode here is of its own constant and the comparison is on
        # BYTES (it used to decode what it read, which is where the clause came
        # from). Kept because `desired` is a PARAMETER: a future caller passing
        # text that cannot encode would otherwise raise out of a function whose
        # contract is to answer False. Retained deliberately, not inherited.
        return False


def _gh_hardening() -> dict[str, str] | None:
    """Environment that keeps an allowlisted ``gh`` from spawning a shell.

    ``gh`` runs a program of its own accord in a set its own documentation
    closes: an alias, the pager, the editor, the browser — and an extension,
    which is a program outright. Every one is reached with ``gh`` as the first
    token, so a first-token allowlist permits both the command that installs an
    escape and the command that fires it. This set is enumerated from
    ``gh help environment``, not from whatever a reviewer thought of next,
    which is the difference between closing the question and adding another
    round to a denylist.

    THE EXTENSION ROUTE IS NOT CLOSED BY THE CONFIG SEAL, and that is the trap
    worth stating loudly. MEASURED: extensions resolve from
    ``$XDG_DATA_HOME/gh/extensions``, NOT from ``GH_CONFIG_DIR``. An extension
    planted under the config dir was not found; one planted under the data dir
    RAN. So an install followed by an exec was arbitrary execution with every
    first token allowed. Pointing ``XDG_DATA_HOME`` at the same read-only seal
    closes both halves: the install cannot create ``<seal>/gh``, and the exec
    finds nothing. MEASURED alongside it, so the cure is known not to be worse
    than the disease: auth, live API calls and pull-request reads all still
    work under that pin.

    Editor and browser are pinned to ``true``. gh runs them through a shell, so
    a bare name suffices. Neither is reachable from inside a guarded session —
    the guard refuses a command whose first token is an environment assignment
    — but gh executes them from INHERITED environment, so they are pinned
    rather than argued about.

    CREDENTIALS ARE NOT PINNED HERE, and that is deliberate — the absence is
    asserted by a test. They were briefly in this dict, which scoped an
    every-session claim to the one invocation shape that declares a Bash
    allowlist; they now live in ``_assert_no_gh_credentials``, called
    unconditionally at the launch gate. What follows is about PROGRAM routes
    only. ``_build_env`` starts from an unfiltered ``dict(os.environ)``, and
    gh resolves ``GH_TOKEN`` AHEAD of ``hosts.yml`` — MEASURED: a bogus
    ``GH_TOKEN`` returns 401 against a perfectly good ``hosts.yml``. So an
    operator who exports ``GH_TOKEN`` in their own shell would have it inherited
    by the child and beat the credential-free seal entirely. MEASURED: gh reads
    an EMPTY value as UNSET. The set and its citation live at
    ``_GH_CREDENTIAL_ENV``; the enforcement lives at
    ``_assert_no_gh_credentials``. Neither belongs in this function.

    MEASURED inert, and therefore deliberately NOT pinned: ``GH_PATH``. It
    tells gh where its own binary is, for extension callbacks. With a planted
    value an ordinary read still ran the real gh, and with extensions
    unreachable it redirects nothing. Pinning it would be a speculative change.

    Returns ``None`` when the seal could not be prepared. That is a REFUSAL
    signal, not a degraded mode: without the sealed directory the session falls
    back to the operator's own writable config, which is precisely where an
    alias escape is installed — and where any alias the operator already has is
    waiting. Pinning the pager alone would close one route of five and read as
    hardening.
    """
    sealed = _sealed_gh_config_dir()
    if sealed is None:
        return None
    return {
        "GH_CONFIG_DIR": sealed,
        # Extensions live under the DATA dir, not the config dir. Same seal.
        "XDG_DATA_HOME": sealed,
        "GH_PAGER": "cat",
        "PAGER": "cat",
        "GH_EDITOR": "true",
        "GIT_EDITOR": "true",
        "VISUAL": "true",
        "EDITOR": "true",
        "GH_BROWSER": "true",
        "BROWSER": "true",
    }


def _unconfinable_binary_message(binary: str) -> str:
    """Refusal text for a binary whose hardening could not be prepared."""
    return (
        f"Refusing to launch: this invocation allows {binary!r}, which can be "
        f"reconfigured to run commands, and its confinement could not be "
        f"prepared. Launching would give the session {binary!r} against a "
        f"writable configuration, which is an escape from the allowlist rather "
        f"than a weaker form of it."
    )


def _assert_no_gh_credentials(env: dict[str, str]) -> None:
    """Raise unless every documented gh credential variable is empty.

    UNCONDITIONAL, and that is the whole point. This used to live inside
    ``_gh_hardening``'s returned dict, which meant it was only ever checked for an
    invocation whose ``bash_allowlist`` was non-empty — ``_launch_env`` gates the
    binary check on exactly that. ON THIS BRANCH exactly one shipped profile
    declares an allowlist — ``steward``, for ``gh`` — and it has never been
    dispatched (MEASURED: 0 rows). A companion change removes it, after which the
    gated branch can never be taken at all. Either way the pin was SET by the
    builder and ENFORCED only for a dispatch shape that has never occurred, so an
    ``env_overrides`` credential won silently on every session that has ever run.
    Stated in that order deliberately: an earlier draft of this paragraph wrote
    the post-companion state in the PRESENT tense, which told a reader that a live
    code path was dead.

    Separated rather than left in the hardening dict because the two are different
    claims with different scopes. "This binary cannot be reconfigured to run a
    program" is about one allowlisted binary. "No dispatched session carries a
    GitHub credential" is about every session, allowlisted or not, and gh is not
    the only thing that would read these variables.

    It also removes a live hazard: the credential keys were splatted LAST into
    ``_gh_hardening``'s literal, so adding a name to ``_GH_CREDENTIAL_ENV`` that
    collided with a hardening key — ``GH_CONFIG_DIR`` is the obvious one — would
    have silently overwritten the seal pin with ``""`` and passed every check,
    because ``_assert_hardening_present`` recomputes the same wrong dict.
    """
    # ABSENT and NON-EMPTY are both violations, and both must stay violations:
    # a key deleted between the builder and the gate is exactly as unverified as
    # one restored. They are reported SEPARATELY because the remedies differ and
    # the old single message sent a reader looking for a value that is not there.
    missing = sorted(v for v in _GH_CREDENTIAL_ENV if v not in env)
    nonempty = sorted(v for v in _GH_CREDENTIAL_ENV if v in env and env[v] != "")
    wrong = missing + nonempty
    if wrong:
        detail = []
        if nonempty:
            detail.append(f"arrived NON-EMPTY: {', '.join(nonempty)}")
        if missing:
            detail.append(f"ABSENT from the environment: {', '.join(missing)}")
        raise RuntimeError(
            f"Refusing to launch: {'; '.join(detail)}. Every one of "
            f"{', '.join(_GH_CREDENTIAL_ENV)} must be present and empty in a "
            f"dispatched session's environment — gh resolves these as credentials "
            f"ahead of its config file, so a value here is the operator's GitHub "
            f"identity, and an absent key is one this gate cannot vouch for. If a "
            f"value came from `env_overrides`, that is not a supported way to arm "
            f"a session."
        )


def _assert_hardening_present(env: dict[str, str], bash_allowlist: tuple[str, ...]) -> None:
    """Raise unless every allowlisted binary's confinement is in ``env``.

    Called on EVERY dict that is about to be launched, not once per build. The
    builder was described as "the only thing every launch path shares" and that
    was WRONG: both spawn paths merge ``_apply_login_fallback`` on top of the
    built env and launch the merged result, so a check that ended at the
    builder inspected a dict that was then added to. Same class as the
    ``env_overrides`` hole this branch closed, one call later.

    Recomputes the hardening rather than comparing against a remembered copy:
    an enumeration of variable names goes stale the moment a hardening grows a
    key, and a recompute also notices a seal that changed underneath us.
    """
    for binary in bash_allowlist:
        # ONE decision point, shared with the loop that applies it — see
        # `_required_hardening`. It raises for an unreviewed or unpreparable
        # binary, and returns None only for one deliberately classified as
        # needing no pins.
        required = _required_hardening(binary)
        if required is None:
            continue
        wrong = sorted(k for k, v in required.items() if env.get(k) != v)
        if wrong:
            raise RuntimeError(_unhardened_env_message(binary, wrong))


def _unhardened_env_message(binary: str, wrong: list[str]) -> str:
    """Refusal text for hardening that is absent from the env being launched."""
    return (
        f"Refusing to launch: this invocation allows {binary!r}, but its "
        f"confinement is not in the environment the session would receive — "
        f"{', '.join(wrong)} {'differs' if len(wrong) == 1 else 'differ'} from "
        f"the hardened value. env_overrides is applied last and wins; drop the "
        f"override or drop the allowlist."
    )


#: Per-allowlisted-binary environment hardening. Keyed by the binary as it
#: appears in a profile's ``bash_allowlist``. A callable returning ``None``
#: means "this binary cannot be confined right now", and the invoker refuses to
#: launch rather than launching it unconfined.
_BINARY_HARDENING: dict[str, Callable[[], dict[str, str] | None]] = {"gh": _gh_hardening}


# Binaries deliberately judged to need NO hardening. An allowlist entry whose
# canonical name is in neither this set nor `_BINARY_HARDENING` is REFUSED.
#
# The polarity is the point. A bare `dict.get(...)` + skip is a DENYLIST wearing
# allowlist grammar: it silently permits every binary nobody has thought about.
# `git` is the concrete case, and the next entry anyone adds for PR work:
# `git -c core.pager=…`, `-c alias.x='!sh'`, `core.sshCommand`, or a writable
# `~/.gitconfig` all make it run a program of its own accord, exactly like gh —
# so skipping it would hand out an unsealed escape with no warning. It refuses
# until someone writes its hardening.
#
# Each entry here is a JUDGEMENT, made once, in writing. Add one only after
# checking BOTH halves:
#
#   (a) it cannot be told to run another program — through config, an alias, a
#       pager, an editor, a plugin, or an environment variable; and
#   (b) it cannot read a caller-chosen FILE or dump this process's environment.
#
# (b) is the half that was missing when this set was introduced, and it is the
# one that matters for a credential: `_build_env` hands every child a copy of
# this process's environment, which by then carries the secrets loaded at
# startup. A binary that spawns nothing can still print all of them. An entry
# satisfying (a) but not (b) is not wrong to allowlist — it is a TOOL-SCOPE
# decision for the profile that allowlists it, which no environment pin can
# make — but it must be recorded here rather than implied to be harmless.
_NEEDS_NO_HARDENING: frozenset[str] = frozenset(
    {
        # (a) HOLDS: pure stdin/stdout JSON filter — no config file, no plugin
        # mechanism, nothing in `jq --help` that execs.
        #
        # (b) DOES NOT HOLD, stated rather than implied. MEASURED on jq-1.7:
        # `jq -n '$ENV.X'` prints an environment variable, and
        # `jq -Rn --rawfile x <path> '$x'` prints any readable file (`--slurpfile`
        # and `-f` likewise). So a profile allowlisting jq is NOT
        # credential-confined, and nothing in this module can make it so. It
        # stays here because the set answers "must the invoker refuse to launch
        # this?", and for a binary that spawns nothing the answer is no.
        "jq",
    }
)


def _canonical_binary(entry: str) -> str:
    """An allowlist entry reduced to the name the hardening map is keyed on.

    ``basename`` earns its place and ``strip`` does not, and the difference is
    worth recording because an earlier version of this comment claimed both.
    MEASURED against the shipped predicate, varying the ALLOWLIST ENTRY:

    * entry ``/usr/bin/gh`` + command ``/usr/bin/gh …`` -> rc=0, PERMITTED, while
      a bare ``dict.get`` on that entry misses. That is a real unsealed launch,
      and ``basename`` is what closes it.
    * entry ``"gh "`` or ``" gh"`` -> rc=2 for EVERY command. The guard takes the
      first token with ``awk '{print $1}'``, which can never yield a token
      containing whitespace, so such an entry permits nothing at all. ``strip``
      therefore closes no hole; it is normalisation so that a typo'd config and a
      corrected one agree, and it is not load-bearing.

    CASE IS NOT FOLDED. On a case-sensitive filesystem ``GH`` is a different
    binary, and folding would apply gh's seal to whatever ``GH`` actually is.

    IT ALSO WIDENS, and that is the cost of the hole it closes. Any entry whose
    base name is ``gh`` resolves to gh's hardening — including
    ``/tmp/anything/gh``, which is not gh. The guard permits only the literal
    entry as the first token, so allowlisting such a path is already a decision to
    run THAT binary; what this function adds is that the binary then launches with
    gh's seal applied and ``_assert_hardening_present`` satisfied, i.e. stamped
    confined when nothing about it was reviewed. Narrowing to absolute paths was
    considered and rejected: it would re-open the measured ``/usr/bin/gh`` hole,
    which is a real spelling an operator uses, against a case that requires
    someone to allowlist an attacker-chosen path deliberately. A subcommand-level
    allowlist is what would make either claim precise.
    """
    return os.path.basename(entry.strip())


def _required_hardening(entry: str) -> dict[str, str] | None:
    """The env an allowlisted binary must launch with, or ``None`` if it needs none.

    ONE decision point for both call sites — the loop that APPLIES the hardening
    and ``_assert_hardening_present`` which VERIFIES it. If they disagreed, a
    session would launch with pins nobody checked, or be refused over pins that
    were applied.

    Raises rather than returning for the two failure modes, because both are
    refusals and neither is a degraded mode:

    * an UNREVIEWED binary (in neither table) — see ``_NEEDS_NO_HARDENING``;
    * a binary whose hardening exists but could not be PREPARED, where the
      fallback is the operator's own writable config.
    """
    canonical = _canonical_binary(entry)
    if canonical in _NEEDS_NO_HARDENING:
        return None
    hardening = _BINARY_HARDENING.get(canonical)
    if hardening is None:
        raise RuntimeError(_unreviewed_binary_message(entry, canonical))
    required = hardening()
    if required is None:
        raise RuntimeError(_unconfinable_binary_message(entry))
    return required


def _settings_env_pins(bash_allowlist: tuple[str, ...]) -> dict[str, str]:
    """The env a dispatched session's ``--settings`` layer pins.

    The same values the launch env carries: every credential variable in
    ``_GH_CREDENTIAL_ENV`` empty, for every session, plus the confinement env of
    each allowlisted binary from ``_required_hardening``. Pinned a second time
    because Claude Code applies settings ``env`` after launch: without this a
    user or project settings file could restore a credential, or point
    ``GH_CONFIG_DIR`` back at the operator's own config, after
    ``_assert_no_gh_credentials`` and ``_assert_hardening_present`` passed.
    Managed (administrator) settings still outrank ``--settings``; they are the
    operator's own policy and out of scope here.

    A binary whose hardening cannot be prepared RAISES here, refusing the
    launch. Swallowing it would write a settings file without the seal pins,
    and a transient failure that clears before ``_build_env`` runs would then
    pass every launch check while user or project settings reopen the
    operator's gh config.

    ``GENESIS_BASH_ALLOWLIST`` is pinned too, with exactly the value
    ``_build_env`` exports: the PreToolUse guard reads it, so a settings file
    that emptied or widened it would switch the guard off after every launch
    check had passed.

    Does filesystem work and may block on the seal lock when an allowlisted
    binary needs hardening, so async callers run it in a worker thread.
    """
    pins = {var: "" for var in _GH_CREDENTIAL_ENV}
    # One turn per run (#5948, genesis.cc.child_env): empty in the lever's
    # ``allow`` mode. Pinned here too so a user or project settings file cannot
    # turn background tasks back on after launch.
    pins.update(single_turn_env())
    if bash_allowlist:
        pins["GENESIS_BASH_ALLOWLIST"] = ",".join(bash_allowlist)
    for entry in bash_allowlist:
        required = _required_hardening(entry)
        if required:
            pins.update(required)
    return pins


def _unreviewed_binary_message(entry: str, canonical: str) -> str:
    """Refusal text for an allowlist entry nobody has classified."""
    return (
        f"Refusing to launch: this invocation allows {entry!r} (canonical name "
        f"{canonical!r}), which appears in neither _BINARY_HARDENING nor "
        f"_NEEDS_NO_HARDENING — so nothing is recorded about whether it can be "
        f"told to run other programs. Many binaries can: `git` alone does it "
        f"through `-c core.pager`, `-c alias.*`, `core.sshCommand` and a writable "
        f"~/.gitconfig. Classify {canonical!r} in one of those two tables — which "
        f"means deciding, in writing, rather than defaulting."
    )


def _allowlist_guard_argv() -> list[str] | None:
    """The argv that runs the allowlist guard, computed LOCALLY.

    Single source of truth for two callers that must not disagree: the settings
    writer, which registers this command for Claude Code to run, and the
    pre-launch binding check, which runs it here to confirm it refuses.

    The binding check deliberately does NOT execute the command it parses out
    of the settings file. That file lives outside the repo and is writable by
    any same-uid process, so executing its contents would run an attacker-
    chosen argv inside the parent — which inherits the server's full
    environment, credentials included. The parsed value is COMPARED to this,
    and this is what runs.
    """
    from genesis import env

    genesis_hook = env.repo_root() / ".claude" / "hooks" / "genesis-hook"
    if not genesis_hook.exists():
        return None
    return [str(genesis_hook), _ALLOWLIST_GUARD_SCRIPT]


# Keep an owned background-wait ceiling strictly below the hard timeout_s SIGKILL
# so the CLI ends bg-wait + flushes a partial result (and prints its "terminating"
# marker) BEFORE our asyncio watchdog kills the process group. One source of truth
# for the "graceful truncation beats hard kill" invariant.
_BG_WAIT_HARD_MARGIN_MS = 60_000
# CC's general MCP operation timeout (env MCP_TIMEOUT, CC default 30_000ms), as a
# string because it goes straight into the child's environment.
#
# NOT named after CONNECT, deliberately. It DOES bound the server connect — the
# failure this ships for — but MEASURED in the shipped CC binary (2.1.246), the
# same getter also bounds tools/list, resource reads, generic MCP requests, the
# mcp_tool hook cap and the subscriptions listen stream. And CC has a SEPARATE
# MCP_CONNECT_TIMEOUT_MS (default 5_000ms) sitting next to it in the same env
# registry, so a constant called _MCP_CONNECT_TIMEOUT_MS would send the next
# maintainer grepping for the wrong variable.
#
# The widened ceiling therefore has a mid-session cost as well as a startup one: a
# server that wedges on tools/list now stalls 120s per operation rather than 30s.
# The shortest MCP-carrying dispatch budget is 600s (reflection LIGHT), so that is
# 20% of the smallest budget it is paid out of.
#
# MUST stay in step with the MCP_TIMEOUT in the repo's .claude/settings.json — the
# two cannot share a constant (one is JSON read by CC, one is Python read by us),
# so tests/test_cc/test_invoker_mcp_timeout.py compares them instead.
#
# 120s is ~11x the measured typical connect and ~4.7x the worst SUCCESSFUL one
# (25,395ms against CC's 30,000ms default, which is what made a drop possible).
_MCP_TIMEOUT_MS = "120000"
# Grace granted to surviving DESCENDANTS after the leader exits post-terminate,
# before the group-kill escalation (reap_bounded waits only on the leader, so
# without this a still-flushing MCP child gets zero grace of its own).
_ESCALATION_GRACE_S = 2.0

# Max bytes in ONE stream-json line. CC lines routinely exceed asyncio's
# 64 KiB default (a tool result is one line), so the reader is given a
# generous ceiling; a line ABOVE it is dropped rather than allowed to abort
# the stream — see the read loop in run_streaming.
_STREAM_LINE_LIMIT = 1_048_576  # 1 MiB

# Stable prefix of the CLI's headless bg-ceiling message (the numeric duration
# varies): "Background tasks still running after 600s; terminating." Matching the
# prefix is version-drift-tolerant — a miss degrades to no truncation notice
# (never a crash). See CCOutput.bg_truncated.
_BG_TRUNCATION_MARKER = "Background tasks still running after"


def _stderr_bg_truncated(stderr_text: str | None) -> bool:
    """True if CC's stderr shows it SIGKILLed background tasks at the wait ceiling."""
    return bool(stderr_text) and _BG_TRUNCATION_MARKER in stderr_text


def _unreplayable_after_drop(
    dropped: int,
    outcome: str,
    *,
    cc_session_id: str | None = None,
    over_limit: int | None = None,
    depth_dropped: int | None = None,
) -> CCStreamTruncatedError:
    """The no-retry error for a run whose stream we could not fully read.

    A drop is not only a lost-ANSWER problem; it is a lost-EVIDENCE problem. The
    dropped line is typically a tool result, so the tool call behind it may
    already have run — an MCP write, an outreach send — and nothing downstream
    dedupes a second one. Whatever the result event then says about the run, a
    retry of it is unsafe, so every raise on a dropped stream carries the type
    the retry sites know to leave alone.

    ``outcome`` names what the run reported, so the message says which shape hit
    it rather than inviting a guess. ``over_limit`` and ``depth_dropped`` name
    the cause of each loss; callers that only have the total omit both.
    """
    if over_limit is None and depth_dropped is None:
        detail = f"{dropped} over-limit line(s) (limit={_STREAM_LINE_LIMIT} bytes)"
    else:
        reasons = []
        if over_limit:
            reasons.append(f"{over_limit} over-limit line(s) (limit={_STREAM_LINE_LIMIT} bytes)")
        if depth_dropped:
            reasons.append(f"{depth_dropped} JSON line(s) beyond the decoder recursion limit")
        detail = " and ".join(reasons) or f"{dropped} line(s)"
    error = CCStreamTruncatedError(
        f"CC stream dropped {detail} and {outcome}. The run must not be "
        "replayed: the tool calls behind the dropped line may already have run."
    )
    error.cc_session_id = cc_session_id
    return error


def _reported_cli_id(value: object) -> str | None:
    """Keep an opaque reported identity; blanks and nonstrings are unknown."""
    return value if isinstance(value, str) and value.strip() else None


def _record_cc_identity(span, observed: CCOutput | CCError | None, returned: bool) -> None:
    """Advisory metadata only; never mask execution or expose private IDs."""
    with contextlib.suppress(Exception):
        from genesis.util.execution_privacy import private_execution_active

        if private_execution_active():
            return
        if isinstance(observed, CCOutput):
            sid, source = _reported_cli_id(observed.session_id), "cc_output"
        elif isinstance(observed, CCError):
            sid, source = _reported_cli_id(observed.cc_session_id), "classified_result"
        else:
            sid, source = None, "unknown"
        span.set_attr("cc_session_id", sid)
        span.set_attr("cc_identity_source", source if sid is not None else "unknown")
        span.set_attr("cc_outcome", "returned" if returned else "not_returned")


async def _emit_bg_truncation_event(cc_session_id: str) -> None:
    """Fire a ``cc.bg_truncated`` observability event via the runtime singleton.

    Central awareness signal that a dispatched Workflow/subagent was SIGKILLed at
    the background-wait ceiling with only a partial result. Reaches the bus through
    the runtime singleton (the invoker holds no bus ref); no-ops cleanly when the
    runtime/bus is absent (tests, early startup) and never raises.
    """
    try:
        from genesis.runtime import GenesisRuntime

        # peek(), never instance(): observability must not construct a blank
        # runtime singleton that later bootstrap/health code would mistake for
        # a started one.
        bus = getattr(GenesisRuntime.peek(), "_event_bus", None)
        if bus is None:
            return
        from genesis.observability.types import Severity, Subsystem

        await bus.emit(
            Subsystem.PROVIDERS,
            Severity.WARNING,
            "cc.bg_truncated",
            "CC background tasks truncated at the wait ceiling — dispatched work "
            "was killed mid-run with a partial result",
            cc_session_id=cc_session_id,
        )
    except Exception:
        logger.debug("cc.bg_truncated event emit failed", exc_info=True)


# ``cc.invocation_failed`` coalescing. A burst of identical failures (a rate
# limit hitting every caller of one lane, a network outage parking every
# dispatch) would otherwise emit one event per call. One event per
# (error_class, caller_tag, routed model, session) per window keeps the signal
# while bounding the volume; the count swallowed in between rides on the NEXT
# emitted event for the same key (``coalesced``), so the omission is declared,
# never silent. Untagged calls (caller_tag None) are never coalesced: they share
# no identity to key on.
# The active session (session_context) is part of the key (#4342): one caller
# tag is shared by every inbox batch, each batch runs under its own manager
# session, and without the session two batches failing the same way inside the
# window merged into one event, with the swallowed count landing on whichever
# session failed next. Calls outside a session scope key on None, as before.
# 60s: short enough that a recurring failure re-surfaces within a minute, long
# enough to collapse one incident's fan-out burst into one row.
_FAILURE_EVENT_COALESCE_S = 60.0
# (error_class, caller_tag, roster_model, session_id) -> [monotonic time of last
# emit, suppressed since, monotonic time of the last failure (emitted or
# suppressed), monotonic time of the first suppressed failure]. Session ids are
# an open set and most sessions are one-shot (an inbox batch, an ego cycle), so
# a session's swallowed count usually has no "next event" of its own to ride on.
# Its owner therefore flushes it when the session ends (#5141): an awaited
# flush_session_failure_counts, or the flushing_session_failure_counts scope,
# declares every count the session still owes in an event of its own
# (_declare_retired_counts). Every declaration is stamped when it is written,
# never back-dated, so forward-paging readers (the dashboard's live stream pages
# with ``since=<newest timestamp>``) see it; when the swallowed failures
# happened rides in the payload (first_failure_at, last_failure_at, coalesced).
# A count is never dropped:
# - unscoped entries (session None, a tagged call outside any session scope)
#   never end, so a runtime-owned timer (run_failure_count_sweeper) retires
#   those alone once their window has passed;
# - each claim also retires every expired entry, which reports the count of a
#   session that crashed or never closed;
# - runtime shutdown flushes everything still owed (flush_all_failure_counts).
_FailureKey = tuple[str, str | None, str, str | None]
_failure_event_state: dict[_FailureKey, list[float]] = {}


def _sweep_failure_event_state(
    now: float, *, unscoped_only: bool = False
) -> list[tuple[_FailureKey, list[float]]]:
    """Retire expired coalescing entries; return the retired ones that owe a count.

    ``unscoped_only`` limits the sweep to entries with no session (the timer's
    share: a session-scoped entry is flushed by its owner).
    """
    owed: list[tuple[_FailureKey, list[float]]] = []
    for key, state in list(_failure_event_state.items()):
        if unscoped_only and key[3] is not None:
            continue
        if now - state[0] < _FAILURE_EVENT_COALESCE_S:
            continue
        del _failure_event_state[key]
        if state[1]:
            owed.append((key, state))
    return owed


def _take_failure_event_state(
    session_id: str | None, *, every_session: bool = False
) -> list[tuple[_FailureKey, list[float]]]:
    """Remove a session's entries (or all of them), open window or not, and
    return the ones that owe a count."""
    owed: list[tuple[_FailureKey, list[float]]] = []
    for key, state in list(_failure_event_state.items()):
        if not every_session and key[3] != session_id:
            continue
        del _failure_event_state[key]
        if state[1]:
            owed.append((key, state))
    return owed


def _put_back_owed(key: _FailureKey, state: list[float]) -> None:
    """Return an undeclared owed count to the coalescing state.

    If the key has been re-claimed meanwhile, the count is added to that live
    entry (it rides on the key's next event) instead of being dropped.
    """
    current = _failure_event_state.get(key)
    if current is None:
        _failure_event_state[key] = state
    else:
        # A live entry owing nothing has no first suppressed failure of its own.
        current[3] = state[3] if not current[1] else min(current[3], state[3])
        current[1] += state[1]
        current[2] = max(current[2], state[2])


async def _declare_retired_counts(bus, owed: list[tuple[_FailureKey, list[float]]]) -> None:
    """Emit the count each retired entry still owed, attributed to its session.

    The event stands for ``coalesced`` failures that were swallowed and never
    re-reported (``retired=True``), not for a new failure. Never raises an
    ordinary error: a failed emit puts the entry back so a later claim retries
    the declaration. A cancellation puts back every count after the one being
    declared (which the bus had already accepted), then propagates. That relies
    on ``GenesisEventBus.emit`` accepting an event before its first await; a bus
    that awaits first would lose the current count on cancellation instead.
    """
    for index, (key, state) in enumerate(owed):
        try:
            await _declare_retired_count(bus, key, state)
        except Exception:
            _put_back_owed(key, state)
            logger.debug("cc.invocation_failed retired-count emit failed", exc_info=True)
        except BaseException:
            # The bus accepts an event (ring + write queue) before its first
            # await, so a cancellation can only land after the current entry was
            # accepted, while a listener runs. Put back only the entries after it;
            # restoring this one too would declare its count twice.
            for undeclared_key, undeclared_state in owed[index + 1 :]:
                _put_back_owed(undeclared_key, undeclared_state)
            raise


async def _declare_retired_count(bus, key: _FailureKey, state: list[float]) -> None:
    """Emit one retired entry's owed count (see ``_declare_retired_counts``).

    Stamped when it is written (#5141): a back-dated event lands behind the live
    stream's cursor and is never shown. When the swallowed failures happened is
    carried instead as ``first_failure_at`` / ``last_failure_at`` (UTC ISO).
    """
    from genesis.cc import exceptions as cc_exceptions
    from genesis.observability.session_context import session_scope
    from genesis.observability.types import Severity, Subsystem

    error_class, caller_tag, roster_model, session_id = key
    count = int(state[1])
    exc_type = getattr(cc_exceptions, error_class, None)
    is_limit = isinstance(exc_type, type) and issubclass(
        exc_type, (CCRateLimitError, CCQuotaExhaustedError)
    )
    message = f"CC invocation failed ({error_class}) for {caller_tag}"
    if roster_model and roster_model != roster.CLAUDE:
        message += f" via {roster_model}"
    message += f" ({count} similar failure(s) coalesced; no later failure was reported)"
    # Emitted under the entry's own session, not whichever one triggered the
    # sweep: the bus fills a None session_id from the ambient session, so an
    # unscoped count retired inside another session's claim would be stored
    # against that unrelated session.
    with session_scope(session_id):
        await bus.emit(
            Subsystem.PROVIDERS,
            Severity.WARNING if is_limit else Severity.ERROR,
            "cc.invocation_failed",
            message,
            error_class=error_class,
            roster_model=roster_model,
            session_id=session_id,
            caller_tag=caller_tag,
            coalesced=count,
            first_failure_at=_monotonic_to_utc_iso(state[3]),
            last_failure_at=_monotonic_to_utc_iso(state[2]),
            retired=True,
        )


def _monotonic_to_utc_iso(mono: float) -> str:
    """Wall-clock UTC ISO time of a ``time.monotonic()`` reading taken earlier."""
    from datetime import UTC, datetime, timedelta

    elapsed = max(0.0, time.monotonic() - mono)
    return (datetime.now(UTC) - timedelta(seconds=elapsed)).isoformat()


async def _declare_taken(owed: list[tuple[_FailureKey, list[float]]], bus) -> int:
    if owed:
        await _declare_retired_counts(bus, owed)
    return len(owed)


async def flush_session_failure_counts(session_id: str | None, *, bus=None) -> int:
    """Declare every count ``session_id`` still owes, now: its session has ended.

    Called by the session's owner when it ends (#5141), whether its windows
    have closed or not. Returns how many entries were declared (or put back on a
    failed emit). A None session never ends, so it is not flushed here (the
    timer covers it). No-ops without a bus, so nothing is taken that could not
    be declared. Never raises an ordinary error.
    """
    if session_id is None:
        return 0
    bus = bus if bus is not None else _runtime_event_bus()
    if bus is None:
        return 0
    return await _declare_taken(_take_failure_event_state(session_id), bus)


async def flush_all_failure_counts(*, bus=None) -> int:
    """Declare every count still owed, by any session or none (runtime shutdown)."""
    bus = bus if bus is not None else _runtime_event_bus()
    if bus is None:
        return 0
    return await _declare_taken(_take_failure_event_state(None, every_session=True), bus)


@contextlib.asynccontextmanager
async def flushing_session_failure_counts():
    """Give a session-setting block an end that flushes its failure counts.

    For owners that set the session with ``set_session_id`` rather than a
    ``session_scope`` (an ego cycle, a conversation turn). On exit, normal,
    raised or cancelled, it flushes whatever the session set inside the block
    still owes, then restores the session that was current on entry. A block
    that sets no new session flushes nothing, so an enclosing owner's session
    is never flushed early.
    """
    from genesis.observability.session_context import get_session_id, session_scope

    entered = get_session_id()
    with session_scope(entered):
        try:
            yield
        finally:
            ended = get_session_id()
            if ended is not None and ended != entered:
                try:
                    await flush_session_failure_counts(ended)
                except Exception:
                    logger.debug("cc.invocation_failed session flush failed", exc_info=True)


async def declare_settled_failure_counts() -> int:
    """Retire expired UNSCOPED coalescing entries now and declare what they owe.

    A tagged call outside any session scope has no owner to flush it, and a
    caller that goes quiet makes no further claim, so the timer retires those
    entries. Session-scoped entries are left to their owner's flush (and to the
    claim sweep and the shutdown flush). Returns how many entries were declared
    (or put back on a failed emit). No-ops without a bus.
    """
    bus = _runtime_event_bus()
    if bus is None:
        return 0
    return await _declare_taken(
        _sweep_failure_event_state(time.monotonic(), unscoped_only=True), bus
    )


async def run_failure_count_sweeper(interval_s: float = _FAILURE_EVENT_COALESCE_S) -> None:
    """Runtime-owned loop: every ``interval_s``, declare settled unscoped counts.

    Started at bootstrap and cancelled at shutdown (GenesisRuntime). An
    unscoped count is declared at most one window plus one interval after its
    caller's last emitted event. Never exits on an ordinary error.
    """
    while True:
        await asyncio.sleep(interval_s)
        try:
            await declare_settled_failure_counts()
        except Exception:
            logger.debug("cc.invocation_failed failure-count sweep failed", exc_info=True)


def _runtime_event_bus():
    """The runtime singleton's event bus, or None (tests, early startup).

    Uses ``peek()`` so a failure before the runtime exists never constructs a
    blank singleton as a side effect of reporting it.
    """
    from genesis.runtime import GenesisRuntime

    return getattr(GenesisRuntime.peek(), "_event_bus", None)


def _reset_failure_event_state() -> None:
    """Clear the coalescing window (tests)."""
    _failure_event_state.clear()


def _inflight_label(invocation: CCInvocation) -> str:
    """How an in-flight invocation is shown to whoever decides on a restart: the
    model and the resumed session, never the prompt."""
    model = getattr(invocation.model, "value", invocation.model)
    if invocation.resume_session_id:
        return f"{model}, resumes {invocation.resume_session_id}"
    return str(model)


async def _emit_invocation_failed_event(
    exc: CCError,
    invocation: CCInvocation,
    *,
    streaming: bool,
    roster_model: str = "",
) -> None:
    """Fire a ``cc.invocation_failed`` observability event for a raised CCError.

    Called from ``CCInvoker.run`` / ``run_streaming`` on the way out of a failed
    invocation, immediately before the error is re-raised — so every CC call
    site gets one central failure signal without each caller emitting its own.
    Rate-limit / quota errors — including a provider overload, which is a
    ``CCRateLimitError`` subclass — are WARNING (expected, self-recovering);
    every other CCError is ERROR. A liveness probe's EXPECTED answer (a rate-limit /
    quota error while the home model is still limited) is skipped; any other
    probe failure is a malfunction and is emitted. Coalescing applies only to
    TAGGED callers — an untagged call has no identity to key on, and pooling
    unrelated subsystems under ``(class, None)`` would hide one behind another.
    The routed roster model is part of the key and the payload: one caller tag
    can reach native Claude and a peer endpoint, and those are separate outages.
    So is the active session (#4342): one caller tag is shared by many sessions,
    and each session's failures are coalesced and attributed separately.
    Same bus resolution as ``_emit_bg_truncation_event``: no-ops when the
    runtime/bus is absent and never raises — observability must not mask the
    real error the caller is about to receive.
    """
    from genesis.observability.session_context import get_session_id
    from genesis.util.execution_privacy import private_execution_active

    if private_execution_active():
        return  # Managed receipts expose classified failures, not raw provider data.
    is_limit = isinstance(exc, (CCRateLimitError, CCQuotaExhaustedError))
    key: _FailureKey | None = None
    prev_state: list[float] | None = None
    owed: list[tuple[_FailureKey, list[float]]] = []
    declaring = False
    try:
        if invocation.caller_tag == PROBE_CALLER_TAG and is_limit:
            return
        bus = _runtime_event_bus()
        if bus is None:
            return
        error_class = type(exc).__name__
        # A call pre-stamped with peer overrides but roster_eligible=False (e.g.
        # the fallback probe of a peer) is reported native by apply_active, yet
        # the subprocess targets the peer: attribute and key it to the peer.
        if roster_model in ("", roster.CLAUDE) and (
            invocation.model_id_override or invocation.anthropic_base_url
        ):
            roster_model = invocation.model_id_override or "routed"
        coalesced = 0
        session_id = get_session_id()
        if invocation.caller_tag is not None:
            key = (error_class, invocation.caller_tag, roster_model, session_id)
            now = time.monotonic()
            prev_state = _failure_event_state.get(key)
            if prev_state is not None and now - prev_state[0] < _FAILURE_EVENT_COALESCE_S:
                if not prev_state[1]:
                    prev_state[3] = now  # first swallowed failure of this window
                prev_state[1] += 1
                prev_state[2] = now
                key = None  # suppressed: nothing to roll back
                return
            coalesced = int(prev_state[1]) if prev_state is not None else 0
            owed = _sweep_failure_event_state(now)
            # This key's own expired entry is carried by `coalesced` above, not
            # declared separately.
            owed = [(k, st) for k, st in owed if k != key]
            # Claimed BEFORE the await so concurrent failures coalesce instead of
            # racing to emit; rolled back below if the emit itself fails.
            _failure_event_state[key] = [now, 0, now, now]

        from genesis.observability.types import Severity, Subsystem

        severity = Severity.WARNING if is_limit else Severity.ERROR
        # The exception TEXT is deliberately not carried: CC errors are built
        # from raw CLI stderr/stdout (see _classify_error), which is unbounded
        # and can echo arbitrary tool output, and this event is persisted to
        # the events table. Metadata only; the length marks the omission, and
        # the caller receives the full error via the re-raise.
        # The coalesced count is ALSO in the message, because health_errors
        # returns the message but not the details.
        message = (
            f"CC invocation failed ({error_class}) for {invocation.caller_tag or 'untagged caller'}"
        )
        if roster_model and roster_model != roster.CLAUDE:
            message += f" via {roster_model}"
        if coalesced:
            message += f" (+{coalesced} similar failure(s) coalesced in the prior window)"
        await bus.emit(
            Subsystem.PROVIDERS,
            severity,
            "cc.invocation_failed",
            message,
            error_class=error_class,
            error_text_omitted_chars=len(str(exc)),
            streaming=streaming,
            model=str(invocation.model),
            roster_model=roster_model,
            session_id=session_id,
            caller_tag=invocation.caller_tag,
            coalesced=coalesced,
        )
        declaring = True  # from here _declare_retired_counts owns every put-back
        if owed:
            await _declare_retired_counts(bus, owed)
    except Exception:
        # The emit failed: do not leave a window open for an event that never
        # landed. Restore the prior state (keeping its suppressed count) so the
        # next failure retries the bus instead of being coalesced away, and put
        # back the retired entries whose counts were never declared.
        if key is not None:
            if prev_state is None:
                _failure_event_state.pop(key, None)
            else:
                _failure_event_state[key] = prev_state
        for owed_key, owed_state in owed:
            _put_back_owed(owed_key, owed_state)
        logger.debug("cc.invocation_failed event emit failed", exc_info=True)
    except BaseException:
        # Cancelled before the declarations began: the retired counts were taken
        # out of the state and never declared, so put them back.
        if not declaring:
            for owed_key, owed_state in owed:
                _put_back_owed(owed_key, owed_state)
        raise


#: Fork subagents are denied in every session Genesis launches (owner ruling
#: 2026-12-16): a fork inherits the parent's whole context and has acted as the
#: parent before (committed and nearly pushed), and no owner is present to stop it.
#: A permission deny holds in every permission mode, ``--dangerously-skip-
#: permissions`` included, and matches only the fork type: named subagents run.
#: Terminal sessions the owner starts are not launched here and keep forks.
#: This is the settings deny in the ``headless_background`` lever's ``allow``
#: mode; in ``prevent`` it also lists ``child_env.NO_FUTURE_TURNS``
#: (``_settings_permissions``).
FORK_DENY: dict[str, list[str]] = {"deny": [FORK_DENY_ENTRY]}


def _settings_permissions(env_pins: dict[str, str] | None) -> dict[str, list[str]]:
    """The settings ``permissions`` for a launch, derived from its env pins (#5948,
    AM-7): the pins and the deny come from one read of the lever, so the file the
    allowlist check verifies is the file that launches. The variant with no pins
    (no production caller) reads the lever itself."""
    deny = deny_for(env_pins) if env_pins is not None else headless_deny()
    return {"deny": list(deny)}


def cc_span_settings_path(env_pins: dict[str, str] | None = None) -> str | None:
    """Generate (idempotently) the minimal CC settings file injected into every
    dispatched session, and return its absolute path — or ``None`` if the
    launcher is unavailable.

    ``env_pins`` adds a settings ``env`` block (see ``_settings_env_pins``) and
    writes it to a sibling file named for its WHOLE content; without it the
    legacy file is written.

    It also carries ``permissions`` from ``_settings_permissions``: the fork deny,
    plus ``child_env.NO_FUTURE_TURNS`` when the pins carry the one-turn
    assignments (#5948). CC merges it with every other settings level (a deny
    at any level wins).

    (The name is historical: the span hook was this file's first tenant. It now
    carries the small set of hooks a dispatch cannot otherwise receive.)

    Why this exists: dispatched CC sessions run with a working directory outside
    any git repo (``~/.genesis/background-sessions``), and Claude Code discovers
    project ``.claude/settings.json`` via git-root detection — so the repo-level
    hook registration never loads there and ``cc_span_hook`` never fires. Passing
    this file via ``--settings`` injects JUST these hooks; CC merges them with
    the user's settings, leaving every other hook untouched.

    Three hooks are registered in every variant, which is what lets each variant
    stay one path written idempotently, with no per-invocation content for two
    concurrent dispatches to race over. The first two are documented no-ops
    unless an environment variable is set; the third is not a no-op — it is
    always on, and is here precisely so dispatched sessions get it too. A fourth,
    ``turn_deadline_hook``, belongs only to the variant whose pins carry
    ``MANAGED_TURN_PINS`` (a same-owner managed peer turn, #5933); its content is
    still fixed for that pin set (see ``_turn_deadline_hooks``):

    * ``cc_span_hook`` (PostToolUse) no-ops unless ``GENESIS_TRACE_ID`` is set.
      This is the *single* registration — the repo-level one was removed to
      avoid a double-fire when a dispatch runs in a worktree cwd, which *does*
      load repo settings.
    * ``bash_allowlist_guard`` (PreToolUse/Bash) no-ops unless
      ``GENESIS_BASH_ALLOWLIST`` is set, returning before it reads stdin. It is
      what actually enforces a scoped profile's Bash restriction; without it the
      restriction is declared by ``_build_env`` and read by nobody. See
      ``scripts/hooks/bash_allowlist_lib.sh`` for the predicate and the reason
      an install may safely have both this and the user-level chokepoint wired.
      The no-op is cheap but not free: MEASURED ~30ms per Bash call on a live
      install, spent in the launcher rather than the guard, and paid by EVERY
      dispatched session rather than only scoped ones.
    * ``main_checkout_guard`` keeps hand edits out of the install's primary
      checkout — the deploy root. PreToolUse on Write/Edit/MultiEdit/NotebookEdit
      REFUSES a change to a tracked file there. On Bash it never refuses:
      PreToolUse records a snapshot of the deploy root's tracked state keyed by
      the call's ``tool_use_id``, and PostToolUse plus PostToolUseFailure (an
      erroring call ends in the latter) compare against it and
      tell the session what changed and how to restore it. A dispatched
      session's cwd is outside any repo, so the repo-level registration never
      loads there; without these entries a background session could hand-edit
      the deployed install unseen. Its off-switches are
      ``GENESIS_MAIN_CHECKOUT_GUARD=0`` and the ``main_checkout_guard`` settings
      domain, read by the guard itself, so the registration stays
      unconditional. A dispatch whose cwd IS a checkout also loads the repo
      registration, so the guard can run twice there: the file-tool check only
      reads, the pre snapshot is rewritten atomically, and the post check claims
      the snapshot by rename, so only one of two post runs reports.

    MEASURED 2026-09-23 on CC 2.1.246, from a dispatch-shaped invocation (cwd
    outside any repo, ``--dangerously-skip-permissions``): a PreToolUse Bash
    hook supplied via ``--settings`` fires, and its exit 2 refuses the call —
    the command demonstrably does not run. Controls: the same invocation without
    ``--settings`` ran the command and left no hook marker.

    The hook commands use an ABSOLUTE path to the ``genesis-hook`` launcher,
    which self-locates the install root from its own filesystem position — NOT
    ``${CLAUDE_PROJECT_DIR}``, which CC leaves unset in dispatched sessions.
    Written atomically and only when stale, so it tracks the install root across
    updates with no bootstrap-ordering dependency and no per-dispatch churn.
    """
    from genesis import env

    genesis_hook = env.repo_root() / ".claude" / "hooks" / "genesis-hook"
    if not genesis_hook.exists():
        return None
    guard_argv = _allowlist_guard_argv()
    if guard_argv is None:  # pragma: no cover - same existence test as above
        return None

    payload: dict[str, object] = {
        "permissions": _settings_permissions(env_pins),
        "hooks": {
            "PreToolUse": [
                {
                    # ANCHORED, and measured rather than assumed: a matcher
                    # is a REGEX (probed on CC 2.1.246 — a hook registered
                    # as "^Bash$" fires on a Bash call), so a bare "Bash"
                    # also matches "BashOutput". That tool carries no
                    # .tool_input.command, so under an allowlist it would
                    # hit this guard's fail-closed leg and be refused with a
                    # message about a command it never had. The ~15 hooks in
                    # .claude/settings.json using a bare "Bash" do not show
                    # this because they all fail OPEN on an unreadable
                    # payload.
                    "matcher": "^Bash$",
                    "hooks": [
                        {
                            "type": "command",
                            # Built from the same helper the pre-launch
                            # binding check uses, so the command that is
                            # registered and the command that is verified
                            # cannot drift. shlex.join quotes it: an install
                            # root containing a space would otherwise
                            # produce a command CC's shell cannot resolve —
                            # exit 127, which is non-blocking, i.e. a
                            # permit.
                            "command": shlex.join(guard_argv),
                            # Generous by ~300x against the guard's real cost
                            # (an env test, one jq, one awk — well under a
                            # tenth of a second), because the failure
                            # direction is asymmetric: a PreToolUse hook that
                            # exceeds its declared timeout is killed and the
                            # call PROCEEDS, so a tight bound on a
                            # containment hook converts it into a silent
                            # permit. Bounded rather than omitted so a hook
                            # that somehow hangs cannot stall the session
                            # indefinitely.
                            "timeout": 30,
                        },
                    ],
                },
                # After the allowlist entry, never ahead of it: the pre-launch
                # binding check matches that entry by content, and the tests pin
                # it at index 0. Anchored matchers for the reason given above.
                *(
                    _main_checkout_guard_entry(genesis_hook, matcher)
                    for matcher in ("^Bash$", "^(Write|Edit|MultiEdit|NotebookEdit)$")
                ),
            ],
            "PostToolUse": [
                {
                    "matcher": ".*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": f"{genesis_hook} hooks/cc_span_hook.py",
                            "timeout": 500,
                        },
                    ],
                },
                _main_checkout_guard_entry(genesis_hook, "^Bash$"),
            ],
            # A tool call that errors ends in PostToolUseFailure, not PostToolUse
            # (READ from the CC 2.1.280 bundle, which defines both events with a
            # tool_use_id). Which one a non-zero Bash exit reaches was not
            # measured, so the guard's after-the-fact check is wired on both;
            # whichever fires claims the snapshot.
            "PostToolUseFailure": [_main_checkout_guard_entry(genesis_hook, "^Bash$")],
        },
    }
    # Appended after the entries above (the tests pin cc_span_hook at index 0).
    for event, entries in _turn_deadline_hooks(env_pins).items():
        payload["hooks"][event].extend(entries)  # type: ignore[index]
    path = _CC_SPAN_SETTINGS_PATH
    if env_pins:
        # Settings `env` is applied AFTER launch and outranks every lower
        # settings level and the inherited environment, so this is the layer
        # that decides what the session's tools see. MEASURED on CC 2.1.280: a
        # project `.claude/settings.local.json` that plants GH_TOKEN reaches
        # Bash (length 18) when the launcher only cleared the launch env; with
        # the same key pinned to "" here, Bash sees length 0, also when the
        # variable is exported in the inherited environment. Per-content file
        # name: the content is constant for a given pin set, so concurrent
        # writers agree. The name hashes the WHOLE payload, not just the pins:
        # a process still on older code writes its own payload (without the
        # fork deny, say) under its own name, never over this file.
        payload["env"] = dict(sorted(env_pins.items()))
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:12]
        path = path.with_name(f"{path.stem}-{digest}{path.suffix}")
    desired = json.dumps(payload, indent=2)

    try:
        if path.exists() and path.read_text(encoding="utf-8") == desired:
            return str(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Unique temp name (pid-suffixed) so concurrent processes can't clobber
        # each other mid-write; os.replace is atomic.
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(desired, encoding="utf-8")
        os.replace(tmp, path)
        return str(path)
    except OSError:
        logger.warning(
            "Could not write CC span settings file at %s",
            path,
            exc_info=True,
        )
        return None


class CCInvoker:
    """Invokes claude CLI as async subprocess."""

    _TIER_RANK = {CCModel.HAIKU: 0, CCModel.SONNET: 1, CCModel.OPUS: 2, CCModel.FABLE: 3}

    def __init__(
        self,
        *,
        claude_path: str = "claude",
        working_dir: str | None = None,
        on_cc_status_change: (Callable[[str], Awaitable[None]] | None) = None,
        on_model_downgrade: (Callable[[str, str, str], Awaitable[None]] | None) = None,
        on_cc_empty_output: (Callable[[CCInvocation, CCOutput], Awaitable[None]] | None) = None,
        protected_paths: object | None = None,
    ):
        self._claude_path = claude_path
        self._working_dir = working_dir
        # cc-loop-01: per-session subprocess registry (keyed by CCInvocation.
        # session_key, else "pid:<pid>"). Replaces a single _active_proc slot
        # so concurrent sessions don't clobber each other and `/stop` can
        # interrupt the RIGHT proc. Single-threaded asyncio → no lock needed.
        self._active_procs: dict[str, asyncio.subprocess.Process] = {}
        self._cleanup_owned_procs: set[str] = set()
        self._on_cc_status_change = on_cc_status_change
        self._on_model_downgrade = on_model_downgrade
        self._on_cc_empty_output = on_cc_empty_output
        self._last_was_error = False
        self._status_lock = asyncio.Lock()
        self._protected_paths = protected_paths
        # `claude --version` per binary FILE identity — see _cc_version. Per
        # instance, never module-global: a module cache would let one invoker's
        # answer (or a test's) stand in for another's binary.
        self._cc_versions: dict[tuple[str, int, int], tuple[int, int, int]] = {}
        self._cc_version_failed_at: dict[tuple[str, int, int], float] = {}
        self._cc_version_warned: set[tuple[str, int, int] | str] = set()
        self._cc_version_in_flight: dict[tuple[str, int, int], asyncio.Task[tuple[int, int, int] | None]] = {}
        self._clock: Callable[[], float] = time.monotonic  # injectable for tests

        # Advisory check — warn early if the CLI binary is not findable.
        resolved = shutil.which(claude_path)
        if resolved:
            logger.info("Claude CLI resolved to: %s", resolved)
        else:
            logger.warning(
                "Claude CLI %r not found on PATH. CC invocations will fail. "
                "Ensure @anthropic-ai/claude-code is installed via npm and "
                "~/.npm-global/bin is on PATH.",
                claude_path,
            )

    async def _cc_version(self, invocation=None, *, binary_path: str | None = None) -> tuple[int, int, int] | None:
        """The version of the CC binary this invoker runs, or None if unreadable.

        Keyed by the resolved file's (path, inode, mtime), so an update that
        replaces the binary under a running server is read afresh, and read once
        per file otherwise. A failed read is not cached for good — one bad moment
        must not pin a long-lived server to the additive path — but it is not
        retried for ``_CC_VERSION_RETRY_S`` either, and it warns once per file.

        Runs via ``subprocess.run`` in a thread rather than the asyncio spawner,
        which tests patch to impersonate a CC run. The 15 s bound: this runs on
        the turn path after the answer is in hand, so a CLI that hangs on
        ``--version`` holds that reply until the bound (``claude --version``
        measured 25 ms on 2.1.280). The retry cooldown limits that to one reply
        per window; the answer itself is never lost, only its cost reading
        degrades to additive.
        """
        if invocation is not None and invocation.peer_segment is not None:
            from genesis.cc.peer_helpers import version

            return await version(self, invocation)
        resolved = binary_path or shutil.which(self._claude_path)
        if not resolved:
            self._warn_version_once(self._claude_path, "binary not found")
            return None
        real = os.path.realpath(resolved)
        try:
            st = os.stat(real)
        except OSError as exc:
            self._warn_version_once(real, f"stat failed: {exc}")
            return None
        key = (real, st.st_ino, st.st_mtime_ns)
        # Single-flight per file identity: one shared task runs the probe and
        # stays registered until it completes. Callers await asyncio.shield(task)
        # so cancelling one caller does not cancel the shared probe or let a
        # second caller spawn a duplicate subprocess while the first is running.
        cached = self._cc_versions.get(key)
        if cached is not None:
            return cached
        task = self._cc_version_in_flight.get(key)
        if task is None:
            failed_at = self._cc_version_failed_at.get(key)
            if failed_at is not None and self._clock() - failed_at < _CC_VERSION_RETRY_S:
                return None
            task = asyncio.create_task(self._probe_cc_version(resolved, key))
            self._cc_version_in_flight[key] = task

            def _clear(done: asyncio.Task[tuple[int, int, int] | None], _key=key) -> None:
                if self._cc_version_in_flight.get(_key) is done:
                    self._cc_version_in_flight.pop(_key, None)

            task.add_done_callback(_clear)
        return await asyncio.shield(task)

    async def _probe_cc_version(
        self, resolved: str, key: tuple[str, int, int]
    ) -> tuple[int, int, int] | None:
        try:
            proc = await asyncio.to_thread(
                subprocess.run,
                [resolved, "--version"],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            self._cc_version_failed_at[key] = self._clock()
            self._warn_version_once(key, f"{type(exc).__name__}: {exc}")
            return None
        version = parse_cc_version(proc.stdout) if proc.returncode == 0 else None
        if version is None:
            self._cc_version_failed_at[key] = self._clock()
            self._warn_version_once(
                key, f"exit {proc.returncode}, stdout {proc.stdout.strip()[:80]!r}"
            )
            return None
        self._cc_versions[key] = version
        return version

    def _warn_version_once(self, key: tuple[str, int, int] | str, why: str) -> None:
        if key in self._cc_version_warned:
            return
        self._cc_version_warned.add(key)
        logger.warning(
            "Could not read the CC version (%s) — recording resumed-turn cost "
            "ADDITIVELY, which over-counts on CC 2.1.277+ (cost is display-only)",
            why,
        )

    async def _with_cost_semantics(self, output: CCOutput, invocation=None) -> CCOutput:
        """Stamp whether ``output.cost_usd`` is a running total (see
        ``cost_is_cumulative_for``). The one place the flag is set."""
        version = await self._cc_version() if invocation is None else await self._cc_version(invocation)
        return replace(output, cost_is_cumulative=cost_is_cumulative_for(version))

    @property
    def working_dir(self) -> str | None:
        """Working directory for CC subprocess (project root for CLAUDE.md context)."""
        return self._working_dir

    def set_protected_paths(self, registry: object) -> None:
        """Late-bind ProtectedPathRegistry (initialized after CCInvoker)."""
        self._protected_paths = registry

    async def _fire_downgrade_callback(self, output: CCOutput) -> None:
        """Invoke model downgrade callback if applicable. Never raises."""
        if probing_provider() or contained_provider():
            return
        if not output.downgraded or not self._on_model_downgrade:
            return
        try:
            await self._on_model_downgrade(
                output.model_requested,
                output.model_used,
                output.session_id,
            )
        except Exception:
            logger.warning("Model downgrade callback failed", exc_info=True)

    async def _fire_empty_output_callback(
        self,
        invocation: CCInvocation,
        output: CCOutput,
    ) -> None:
        """Notify the runtime when an output-EXPECTING invocation returns empty.

        The silent-cap signature: an Anthropic-subscription cap makes ``claude -p``
        return 0-token, no-text output with ``is_error=False`` and no
        effective quota refusal — which success paths read as a completed run.
        Only invocations that opt in via ``expect_output`` (output-producing
        cognitive call sites) are considered; the caller has already confirmed the
        output is genuinely empty and non-error before calling this. This is
        DETECTION only — it never raises and never alters control flow (the empty
        output is still returned to the caller exactly as before). Never raises;
        mirrors ``_fire_downgrade_callback``.
        """
        if provider_status_isolated() or self._on_cc_empty_output is None:
            return
        try:
            await self._on_cc_empty_output(invocation, output)
        except Exception:
            logger.warning("CC empty-output callback failed", exc_info=True)

    async def _observe_stream_limit(
        self,
        output: CCOutput,
        raw_event: dict | None,
        *,
        over_limit: int | None = None,
        depth_dropped: int | None = None,
    ) -> bool:
        """Classify the final quota state without discarding a usable answer."""
        if not rate_limit_rejected(raw_event):
            return False
        err = CCRateLimitError("CC rate limited (stream event)", raw_event=raw_event)
        await self._notify_status_change(err)
        if output.text.strip():
            return True
        if output.stream_lines_dropped:
            raise _unreplayable_after_drop(
                output.stream_lines_dropped,
                "the result carried no text under a rate-limit event",
                over_limit=over_limit,
                depth_dropped=depth_dropped,
            ) from err
        raise err

    def _refuse_unenforceable_allowlist(self, inv: CCInvocation, span_settings: str | None) -> None:
        """Refuse to launch a Bash-restricted profile whose restriction will not
        be enforced.

        ``_build_env`` exports ``GENESIS_BASH_ALLOWLIST`` for a scoped profile,
        but the export is only a DECLARATION — a hook has to read it. If the
        hook is not going to run, the profile launches with unrestricted Bash
        while every declaration in the codebase says it is confined, which is
        strictly worse than having no allowlist at all: the safety argument in
        ``autonomy/audit.py`` rests on it.

        Checked here rather than by parsing the user's settings — that would be
        the wrong instrument, since it would also have to find a USER-level
        registration, which an install may legitimately have, and refusing there
        would strand a correctly-protected box. What the invoker can answer
        exactly is whether IT armed the hook, and whether the hook BINDS.

        Called from ``_build_args``, which is the chokepoint both spawn paths
        share (``run`` and ``run_streaming``), so one check covers both.
        """
        if not inv.bash_allowlist:
            return

        allowlist = ",".join(inv.bash_allowlist)
        if span_settings is None:
            raise RuntimeError(
                f"Refusing to launch: this invocation restricts Bash to "
                f"[{allowlist}], but the settings file that registers the "
                f"enforcing hook could not be written, so the restriction "
                f"would not be applied. Check that "
                f".claude/hooks/genesis-hook exists and that ~/.genesis is "
                f"writable."
            )
        # ORDER MATTERS, and not only for speed. The checks below are grouped
        # cheapest-and-most-specific first: the three that read only fields of
        # this invocation, then the file read, then the subprocess probes. A
        # caller that trips one of the cheap conditions gets the message about
        # THAT condition rather than a generic one from a later check it would
        # also have failed — which is what stops a test asserting "it refuses"
        # from passing for the wrong reason.
        #
        # env_overrides is applied LAST in _build_env and wins over everything,
        # so it can blank the variable the guard reads after every other check
        # has passed. Nothing does this today; this keeps it that way.
        override = (inv.env_overrides or {}).get("GENESIS_BASH_ALLOWLIST")
        if override is not None and override != allowlist:
            raise RuntimeError(
                f"Refusing to launch: this invocation restricts Bash to "
                f"[{allowlist}], but env_overrides sets "
                f"GENESIS_BASH_ALLOWLIST={override!r}, and env_overrides wins — "
                f"the guard would read that instead. Set one or the other."
            )
        if inv.bare:
            raise RuntimeError(
                f"Refusing to launch: this invocation restricts Bash to "
                f"[{allowlist}], but --bare skips hooks entirely, so the "
                f"restriction would not be applied. Drop bare=True, or drop "
                f"the bash_allowlist and confine the profile another way."
            )
        if inv.safe_mode:
            raise RuntimeError(
                f"Refusing to launch: this invocation restricts Bash to "
                f"[{allowlist}], but --safe-mode disables all hooks, so the "
                f"restriction would not be applied. Drop safe_mode=True, or "
                f"drop the bash_allowlist and confine the profile another way."
            )

    async def verify_allowlist_enforceable(
        self, inv: CCInvocation, *, settings_pins: dict[str, str] | None = None
    ) -> None:
        """The EXPENSIVE half of the allowlist check, kept off the event loop.

        ``_build_args`` stays synchronous — the tests call it directly, and the
        cheap checks there answer from fields of the invocation alone. What
        cannot stay there is this: a settings read, a seal write, and two
        subprocess probes with a 30s ceiling each. ``_build_args`` is called
        from inside coroutines, so running those inline would stall the whole
        server loop — channels, other sessions, cancellations — for up to a
        minute on a hanging guard.

        ``_get_scope_args`` in this module was made async for exactly this
        reason and says so; this follows it rather than inventing a second
        shape.

        MUST be awaited by every spawn path before the child is started. Both
        of them do, immediately after ``_build_args``, and a test asserts it —
        a path that skipped this would launch a profile whose confinement was
        never demonstrated, which is the defect this whole change exists to
        remove.
        """
        if not inv.bash_allowlist:
            return
        await asyncio.to_thread(self._verify_allowlist_enforceable_blocking, inv, settings_pins)

    def _verify_allowlist_enforceable_blocking(
        self, inv: CCInvocation, settings_pins: dict[str, str] | None = None
    ) -> None:
        """Body of :meth:`verify_allowlist_enforceable`; runs in a worker thread.

        ``settings_pins`` are the pins the spawn path already handed to
        ``_build_args``. Reusing them makes the settings file checked here the
        file that launches: recomputing could land on a different, hash-named
        file if seal preparation failed on one of the two calls.
        """
        allowlist = ",".join(inv.bash_allowlist)
        span_settings = cc_span_settings_path(_launch_pins(inv, settings_pins))
        if span_settings is None:
            raise RuntimeError(
                f"Refusing to launch: this invocation restricts Bash to "
                f"[{allowlist}], but the settings file that registers the "
                f"enforcing hook could not be written."
            )
        # The settings file is ONE shared path, so a concurrently-running
        # Genesis process on OLDER code recomputes the span-only payload, sees
        # this content as stale, and rewrites it — after we wrote it. Re-read
        # immediately before launch rather than trusting the write.
        try:
            registered = Path(span_settings).read_text(encoding="utf-8")
        except OSError as exc:
            raise RuntimeError(
                f"Refusing to launch: this invocation restricts Bash to "
                f"[{allowlist}], but the settings file could not be re-read to "
                f"confirm the enforcing hook is registered ({exc.strerror})."
            ) from exc
        # The child's REAL environment, not this process's. env_overrides is
        # applied last and wins, so a probe run under os.environ would test a
        # different PATH (where `jq`/`awk` resolve from) and a different
        # GENESIS_HOOK_DEV_LOCAL (which root the guard is loaded from) than
        # the session actually gets. Defending one variable by name was the
        # narrower version of this; building the same env makes the check
        # faithful by construction.
        # _build_env is the chokepoint for the hardening itself: it refuses
        # there, on the env it returns, so the environment that was checked IS
        # the environment that gets launched. Checking a second copy here would
        # re-open the gap it closes — both spawn paths rebuild the env after
        # this runs, and only a check inside the builder covers that rebuild.
        child_env = self._build_env(inv)
        self._verify_allowlist_guard_binds(registered, inv.bash_allowlist, child_env)

    @staticmethod
    def _verify_allowlist_guard_binds(
        registered: str, bash_allowlist: tuple[str, ...], child_env: dict[str, str]
    ) -> None:
        """Prove the registered guard REFUSES and PERMITS — by running it.

        Every check above establishes that the guard is REGISTERED. None of them
        establishes that it BINDS, and the gap between those is where this
        failed once already: the launcher resolves a hook against the MAIN
        worktree, while the registrar checks the INVOKING tree, so a guard
        present to the registrar can be absent to the launcher. The launcher
        then exits non-blocking and every command runs.

        Rather than re-implement the launcher's root resolution here — which
        would be a second copy of shell logic, free to drift from the first —
        run the guard and read the verdicts. BOTH directions: a refusal alone
        would also be produced by a launcher refusing everything because it
        cannot find the guard at all, which is a contained session but not a
        working one.

        WHAT RUNS IS THE LOCALLY-COMPUTED ARGV, never the string parsed out of
        the settings file. That file sits outside the repo and is writable by
        any same-uid process, and this subprocess runs in the PARENT, which
        carries the server's whole environment — every API key in secrets.env
        among it. Executing a value read from a mutable file there would hand
        an attacker who can win one write a credential-bearing shell. So the
        registered command is parsed only to be COMPARED, and a mismatch is a
        refusal rather than a thing to run.

        The comparison is also why the entry is matched by CONTENT rather than
        taken from index 0: a second PreToolUse hook registered ahead of this
        one would otherwise be executed and its exit code read as the allowlist
        verdict.

        Costs two short subprocesses, paid only by an invocation that declares
        an allowlist. Those are rare, and the alternative is launching a profile
        whose confinement has never been demonstrated.
        """
        expected = _allowlist_guard_argv()
        if expected is None:
            raise RuntimeError(
                "Refusing to launch: the genesis-hook launcher is not present, "
                "so the Bash allowlist cannot be enforced."
            )
        try:
            commands = [
                hook.get("command", "")
                for block in json.loads(registered)["hooks"].get("PreToolUse", [])
                for hook in block.get("hooks", [])
            ]
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise RuntimeError(
                f"Refusing to launch: the registered Bash-allowlist hook could "
                f"not be read out of the settings file to verify it ({exc})."
            ) from exc
        # Matched by CONTENT, which covers both ways this can be wrong with one
        # test: the file was rewritten by another Genesis process on older code
        # (so the guard is simply absent), or it was modified to name something
        # else. Selecting by index would additionally have run a second hook
        # registered ahead of this one and read ITS exit code as the verdict.
        if not any(shlex.split(command) == expected for command in commands):
            raise RuntimeError(
                "Refusing to launch: the settings file does not register the "
                "Bash-allowlist hook this process computed — it has been "
                "rewritten since, most likely by another Genesis process "
                "running older code. Refusing rather than running what it now "
                "names."
            )
        argv = expected

        allowlist = ",".join(bash_allowlist)
        env = {**child_env, "GENESIS_BASH_ALLOWLIST": allowlist}

        def _probe(cmd: str) -> int:
            payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}})
            try:
                return subprocess.run(
                    argv,
                    input=payload,
                    capture_output=True,
                    text=True,
                    env=env,
                    # Matches the timeout the hook is registered with, so a
                    # guard slow enough to fail there fails here too rather
                    # than passing this check and being killed in the session.
                    timeout=30,
                ).returncode
            except (OSError, subprocess.SubprocessError) as exc:
                raise RuntimeError(
                    f"Refusing to launch: this invocation restricts Bash to "
                    f"[{allowlist}], but the enforcing hook could not be run to "
                    f"verify it ({exc})."
                ) from exc

        # A token that cannot be on any allowlist, so a working guard refuses it.
        refused = _probe("__genesis_allowlist_verification_probe__")
        if refused != 2:
            raise RuntimeError(
                f"Refusing to launch: this invocation restricts Bash to "
                f"[{allowlist}], but the registered hook returned {refused} for "
                f"a command outside that list instead of refusing it, so the "
                f"restriction is not in force. Check that "
                f"scripts/hooks/bash_allowlist_guard.sh is present in the hook "
                f"root the launcher resolves (the MAIN worktree, which can lag "
                f"the tree this process is running from)."
            )

        permitted = _probe(bash_allowlist[0])
        if permitted != 0:
            raise RuntimeError(
                f"Refusing to launch: this invocation restricts Bash to "
                f"[{allowlist}], and the registered hook refuses even "
                f"{bash_allowlist[0]!r} (returned {permitted}), so the session "
                f"could do nothing at all. This usually means the guard is "
                f"missing from the launcher's hook root and the launcher is "
                f"refusing on its behalf."
            )

    def _build_args(
        self, inv: CCInvocation, *, settings_pins: dict[str, str] | None = None
    ) -> list[str]:
        if inv.peer_segment is not None:
            inv.peer_segment.validate(inv)
        args = [self._claude_path, "-p"]
        # Roster routing: when model_id_override is set, model selection comes
        # entirely from ANTHROPIC_MODEL (set in _build_env). A --model flag here
        # would override that env var (CLI wins) and force the Anthropic tier
        # instead of the roster model — so omit it in that case.
        if inv.model_id_override is None:
            args += ["--model", str(inv.model)]
        args += ["--output-format", inv.output_format]
        # Haiku does not use an effort setting — omit --effort entirely rather
        # than pass a no-op. All other tiers accept the full low..max range.
        if model_supports_effort(inv.model):
            effort = clamp_effort(inv.model, inv.effort)
            if effort != inv.effort:
                logger.warning(
                    "Effort %r exceeds max for model %r — clamping to %r",
                    str(inv.effort),
                    str(inv.model),
                    str(effort),
                )
            args += ["--effort", str(effort)]
        elif inv.effort != EffortLevel.MEDIUM:
            # Only note when the caller explicitly asked for a non-default effort
            # that we're dropping, so intent stays visible without log spam.
            logger.debug(
                "Model %r does not use an effort setting — dropping requested effort %r",
                str(inv.model),
                str(inv.effort),
            )
        system_prompt, append = self._invocation_system_prompt(inv)
        if system_prompt:
            flag = "--append-system-prompt" if append else "--system-prompt"
            args += [flag, system_prompt]
        if inv.resume_session_id:
            args += ["--resume", inv.resume_session_id]
        if inv.mcp_config:
            args += ["--mcp-config", inv.mcp_config]
        # --bare already disables ALL MCP discovery; combining it with
        # --strict-mcp-config makes CC exit non-zero (probe-verified, CC 2.1.x),
        # so skip strict under bare. strict is safe with any other config state:
        # with a --mcp-config it pins to those servers; with none it yields zero
        # servers cleanly (probe-verified) — the secure-by-default posture.
        if inv.strict_mcp_config and not inv.bare and inv.peer_segment is None:
            args.append("--strict-mcp-config")
        if inv.peer_segment is not None:
            args += inv.peer_segment.cli_flags()
            if inv.peer_segment.tools:
                args += ["--allowedTools", ",".join(inv.peer_segment.tools)]
            return args  # Never prepare owner hooks/settings or protected context.
        args += ["--settings", self._invocation_settings(inv, settings_pins)]
        if inv.skip_permissions:
            args.append("--dangerously-skip-permissions")
        if inv.allowed_tools:
            args += ["--allowedTools", ",".join(inv.allowed_tools)]
        if inv.disallowed_tools:
            args += ["--disallowedTools", ",".join(inv.disallowed_tools)]
        if inv.disable_tools:
            args += ["--tools", ""]
        if inv.bare:
            args.append("--bare")
        if inv.safe_mode:
            args.append("--safe-mode")
        if inv.no_session_persistence:
            args.append("--no-session-persistence")
        # Prompt is passed via stdin (see run/run_streaming), not as a CLI
        # argument.  This avoids argument-parsing edge cases (the "--"
        # separator broke -p prompt detection) and handles arbitrarily long
        # prompts safely.
        return args

    # CC's Bash sandbox root — persistent disk; tmp_watchgod sweeps what ended
    # sessions leave behind.
    _CC_SANDBOX_TMPDIR = Path.home() / ".genesis" / "cc-tmp"

    def _invocation_system_prompt(self, inv: CCInvocation) -> tuple[str | None, bool]:
        system_prompt = inv.system_prompt
        if system_prompt and inv.skip_permissions and self._protected_paths:
            protection_context = self._protected_paths.format_for_prompt()
            if protection_context:
                system_prompt = system_prompt + "\n\n" + protection_context
        append = inv.append_system_prompt
        if inv.report_status:
            # After the protected-paths block, so which sessions get that block
            # is unchanged. With no caller prompt the contract is APPENDED:
            # --system-prompt would replace Claude Code's default prompt.
            if system_prompt:
                system_prompt = system_prompt + "\n\n" + final_status.CONTRACT
            else:
                system_prompt, append = final_status.CONTRACT, True
        return system_prompt, append

    def _invocation_settings(self, inv: CCInvocation, settings_pins: dict[str, str] | None) -> str:
        # Register the dispatch hooks (span capture, Bash allowlist enforcement,
        # the main-checkout guard) for this session. Dispatched sessions run with
        # a cwd outside any git repo, so CC never loads the repo's
        # .claude/settings.json; --settings injects just these hooks and CC merges
        # them with the user's settings. The first two no-op unless their env var
        # is set; the guard is always on. See cc_span_settings_path.
        # The same file pins the session's credential and confinement env at the
        # settings level, which outranks user and project settings: see
        # _settings_env_pins.
        # The async run paths compute the pins in a worker thread (the seal
        # preparation behind them can block on a lock) and pass them in.
        pins = _launch_pins(inv, settings_pins)
        span_settings = None if probing_provider() else cc_span_settings_path(pins)
        self._refuse_unenforceable_allowlist(inv, span_settings)
        if span_settings:
            return span_settings
        # Preserve the environment pins, the fork deny and a managed turn's
        # wrap-up hook when the hook file is unavailable.
        inline: dict[str, object] = {
            "env": dict(sorted(pins.items())),
            "permissions": _settings_permissions(pins),
        }
        if hooks := _turn_deadline_hooks(pins):
            inline["hooks"] = hooks
        return json.dumps(inline)

    def _build_env(self, inv: CCInvocation | None = None) -> dict[str, str]:
        if inv is not None and inv.peer_segment is not None:
            env = inv.peer_segment.environment(inv)
            env.update({name: "" for name in _GH_CREDENTIAL_ENV})
            if inv.claude_code_tmpdir:
                # Both, as the ordinary path keeps them: the CLI's own temp files
                # follow TMPDIR, which would otherwise fall back to /tmp.
                env["CLAUDE_CODE_TMPDIR"] = inv.claude_code_tmpdir
                env["TMPDIR"] = inv.claude_code_tmpdir
            return env
        env = dict(os.environ)
        env.pop("CLAUDECODE", None)
        env.pop("CLAUDE_CODE_ENTRYPOINT", None)
        # NO DISPATCHED SESSION INHERITS A GITHUB CREDENTIAL FROM OUR OWN
        # ENVIRONMENT. Pinned for EVERY invocation, not only gh-allowlisted
        # ones: `bash_allowlist=` is set at exactly one call site in the tree,
        # so every other dispatch takes the `()` default and skips the whole
        # hardening block below — while `dict(os.environ)` above copies
        # everything this process holds. MEASURED: gh reads an empty GH_TOKEN as
        # UNSET, so this neutralises an inherited token without inventing one.
        # ENFORCED by `_assert_no_gh_credentials` at the launch gate, which runs for
        # EVERY invocation — not by the per-binary hardening, which only runs for
        # one that declares a Bash allowlist. An earlier draft put the pin in
        # `_gh_hardening`'s dict and this comment told the next author to "teach
        # `_gh_hardening` the value" to arm a session; that is now exactly wrong,
        # because the unconditional check would refuse any non-empty value it
        # produced. There is no arming path, and adding one means changing the
        # check, deliberately, not feeding it a value from elsewhere.
        #
        # ALL FOUR, from the enumeration at `_GH_CREDENTIAL_ENV`. Pinning
        # `GH_TOKEN` alone was the first version and was bypassed by
        # `GITHUB_TOKEN`, which gh documents on the very same line.
        for _cred_var in _GH_CREDENTIAL_ENV:
            env[_cred_var] = ""
        #
        # AND THE PINS ABOVE CLOSE THE ENV ROUTE ONLY — read this before adding a
        # stronger claim on top of it. MEASURED: with no GH_CONFIG_DIR pin, a
        # session with every credential variable empty is STILL FULLY
        # AUTHENTICATED, because gh falls back to `hosts.yml` on disk. The
        # deciding variable for de-authenticating gh is GH_CONFIG_DIR, and this
        # function does NOT pin it outside the allowlisted path.
        #
        # THE CLAIM THIS SUPPORTS IS ABOUT gh, NOT ABOUT THE SESSION, and the
        # difference is the whole finding. Even where gh cannot authenticate, the
        # session may still hold the operator's token: tool scope decides that,
        # not the environment. The `steward` profile denies `Write` but permitted
        # `Read`/`Glob`/`Grep` and runs with `skip_permissions=True`, so
        # attacker-authored PR content could read `~/.config/gh/hosts.yml`
        # directly and exfiltrate through its allowed `outreach_send` — a path no
        # env pin touches. That is closed in the profile's own tool scope, not
        # here. Say "gh holds no credential", never "the session is
        # unauthenticated".
        #
        # That was deliberately NOT done here, and the reasons are worth keeping
        # so the next attempt starts further along. Keying it on
        # `origin == external_untrusted` looks tight and is not: MEASURED, that
        # origin is produced for SIX dispatch profiles via `_PROFILE_ORIGIN`
        # (campaign, community-responder, interact, mail, research, steward) and
        # for every non-owner-attended CONVERSATION channel via
        # `session_origin_for_channel` — dashboard, web, WhatsApp, voice, agent,
        # OpenClaw, mail, and any unknown channel, which fails closed to it. A
        # pin there would also have pointed `XDG_DATA_HOME`, a process-global
        # base directory, at a read-only tree for ordinary dashboard sessions.
        #
        # And pinning the SEAL specifically is a fail-OPEN on exactly the
        # installs that need it. REPRODUCED: with a pre-heal seal still holding
        # a copied `hosts.yml`, a rewrite that fails before the stale sweep
        # (unwritable parent, so the lock file cannot be opened) returns None —
        # and a fallback that pins the seal path anyway points the session AT
        # the credential rather than away from it.
        #
        # So the remaining exposure is the ON-DISK route for sessions that have
        # Bash and no allowlist, and the honest fix is denying Bash on the one
        # path that processes external content, not an env pin: unrestricted
        # Bash can read the operator's config file whatever GH_CONFIG_DIR says,
        # so a pin would remove AMBIENT authentication and never confinement.
        # Signal to SessionStart hooks that this is a Genesis-dispatched session.
        # The genesis_session_context.py hook skips identity injection when set,
        # preventing double injection (identity is in the system prompt arg).
        env["GENESIS_CC_SESSION"] = "1"
        # Shared dispatched-session pins (function hooks off, beating the
        # server-side default a rollout would flip).
        pin_dispatched_env(env)
        # Propagate Genesis session_id to child CC + MCP server processes
        # so eval hooks can attribute recall events to specific sessions.
        from genesis.observability.session_context import get_session_id

        _sid = get_session_id()
        if _sid:
            env["GENESIS_SESSION_ID"] = _sid
        else:
            env.pop("GENESIS_SESSION_ID", None)
        # WS-3 session-level provenance: stamp the dispatched session's origin so
        # its memory MCP writes classify accordingly (read fail-safe by
        # memory.provenance.session_origin_from_env in the MCP children).
        # Validated loudly at CCInvocation construction; POP when unset so a
        # stale value can never leak from this process's own environment.
        if inv and inv.origin:
            env["GENESIS_SESSION_ORIGIN"] = inv.origin
        else:
            env.pop("GENESIS_SESSION_ORIGIN", None)
        # WS-3 B4 gate-4: supervision marker. GENESIS_SESSION_ID above is pure
        # attribution (foreground conversations carry one too), so the enforce
        # drop needs this SEPARATE signal to spare owner-attended surfaces.
        # POP when unset so a stale value can never leak from this process.
        if inv and inv.supervised:
            env["GENESIS_SESSION_SUPERVISED"] = "1"
        else:
            env.pop("GENESIS_SESSION_SUPERVISED", None)
        # Propagate the active trace context so the CC PostToolUse span hook can
        # stitch this session's tool spans under the dispatching operation's
        # trace (cross-process). Absent when no span is active → hook no-ops.
        from genesis.observability.spans import current_trace_context
        from genesis.util.execution_privacy import private_execution_active

        _tc = None if private_execution_active() else current_trace_context()
        if _tc:
            env["GENESIS_TRACE_ID"], env["GENESIS_PARENT_SPAN_ID"] = _tc
        else:
            env.pop("GENESIS_TRACE_ID", None)
            env.pop("GENESIS_PARENT_SPAN_ID", None)
        if inv and inv.stream_idle_timeout_ms is not None:
            env["CLAUDE_STREAM_IDLE_TIMEOUT_MS"] = str(inv.stream_idle_timeout_ms)
        # The repo's .claude/settings.json carries the same value, but MOST
        # dispatched sessions cannot read it: they run with a cwd outside any git
        # repo (background_session_dir), so CC never loads the repo settings.
        # Without this line the background fleet — reflection, research, sentinel,
        # direct sessions — keeps CC's 30s default.
        #
        # The exception is a worktree-cwd dispatch (autonomy/executor/review.py
        # passes working_dir=<worktree>), where CC DOES load repo settings — see
        # the --settings comment in _build_args, which says so explicitly. Both
        # halves carry the same number, so those two paths agree either way.
        #
        # This is the half that matters most. A server dropped on connect is gone
        # for the life of the process and nothing announces it, so a foreground
        # session at least has someone present to notice the tools are missing. An
        # unattended one does not: it runs to completion believing it had memory.
        #
        # setdefault, matching the ceiling below: WITHIN THE ENV WE BUILD, an
        # operator's inherited MCP_TIMEOUT wins and env_overrides (applied last)
        # wins over both. Scoped deliberately — on a worktree-cwd dispatch CC then
        # applies .claude/settings.json over the inherited environment
        # (Object.assign, MEASURED in CC 2.1.246), so the repo value wins there
        # regardless of what we set. Harmless while both carry the same number.
        env.setdefault("MCP_TIMEOUT", _MCP_TIMEOUT_MS)
        # Own the headless background-task wait ceiling for lanes that run long
        # dispatched work. Clamp strictly below the hard timeout_s so the CLI's
        # graceful truncation + partial flush always precedes our SIGKILL. An
        # operator's value inherited from os.environ wins (setdefault); so does an
        # explicit env_overrides entry (applied last, below).
        if inv and inv.bg_wait_ceiling_ms is not None:
            hard_ms = inv.timeout_s * 1000
            # Only set the ceiling when there's room to sit a full margin below the
            # hard timeout. For a very short timeout_s the margin would drive it to
            # <=0, and 0 means "wait indefinitely" to the CLI — the opposite of intent;
            # leave the CLI default (600s) in that degenerate case.
            if hard_ms > _BG_WAIT_HARD_MARGIN_MS:
                ceil_ms = min(inv.bg_wait_ceiling_ms, hard_ms - _BG_WAIT_HARD_MARGIN_MS)
                env.setdefault("CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS", str(ceil_ms))
        # Roster routing (base_url / auth_token / model slots) + credential
        # isolation. Shared with the foreground `gmodel` launcher via
        # roster.apply_routing_env so the contract lives in ONE place. Native
        # Claude (no override fields) → all routing vars popped, ANTHROPIC_API_KEY
        # kept (Max subscription) — identical to the prior inline behavior.
        roster.apply_routing_env(
            env,
            base_url=inv.anthropic_base_url if inv else None,
            auth_token=inv.anthropic_auth_token if inv else None,
            model_id=inv.model_id_override if inv else None,
        )
        # Move CC's Bash sandbox off /tmp (512MB tmpfs) onto persistent disk.
        # CC reads CLAUDE_CODE_TMPDIR to choose where it creates
        # /claude-<uid>/<cwd>/<session-id>/ for each Bash invocation.
        # Without this, the sandbox lives on /tmp where intermittent ENOENT
        # failures break the Bash tool for entire sessions.
        # A per-invocation override isolates blast radius: e.g. the model-roster
        # gauntlet points its throwaway CC sessions at a separate sandbox so a
        # fixture that fills it can't exhaust the quota-capped default cc-tmp that
        # every LIVE foreground/background session's temp shares.
        env["CLAUDE_CODE_TMPDIR"] = str(
            (inv.claude_code_tmpdir if inv and inv.claude_code_tmpdir else None)
            or self._CC_SANDBOX_TMPDIR
        )
        # Keep TMPDIR consistent with CLAUDE_CODE_TMPDIR (never inconsistent — the
        # invariant util/tmp.py protects). This also completes the per-invocation
        # sandbox isolation above: without it a headless session's *subprocess*
        # temp (e.g. the gauntlet agent running the fixture's pytest, whose
        # tmp_path defaults under $TMPDIR) still lands in the inherited cc-tmp and
        # can fill the shared volume. For the default sandbox both resolve to
        # cc-tmp (unchanged); for an override (gauntlet) TMPDIR follows it off
        # cc-tmp.
        env["TMPDIR"] = env["CLAUDE_CODE_TMPDIR"]
        # Prevent CC's alt-screen renderer from corrupting terminal scrollback
        # in Linux/tmux.  No-op on CC <2.1.132; required post-migration.
        env["CLAUDE_CODE_DISABLE_ALTERNATE_SCREEN"] = "1"
        # Restrict Bash to an allowlist of command binaries for scoped profiles
        # (a profile scoped to one binary). scripts/bash_safety_hook.sh reads this and
        # blocks any non-allowlisted command. Absent → no restriction (the var
        # must not leak from the parent, so pop when the field is empty).
        required_hardening: dict[str, dict[str, str]] = {}
        if inv and inv.bash_allowlist:
            env["GENESIS_BASH_ALLOWLIST"] = ",".join(inv.bash_allowlist)
            # PER-BINARY HARDENING. A first-token allowlist bounds WHICH binary
            # runs; it cannot bound what that binary can be told to do, and an
            # allowlisted binary with a shell escape hands the session an
            # unrestricted shell while every token is still the allowed one.
            # Each entry that needs it gets its hardening applied here.
            for binary in inv.bash_allowlist:
                # ONE decision point, shared with `_assert_hardening_present`, so
                # the env we APPLY and the env it VERIFIES cannot diverge. It
                # raises for an unreviewed binary and for one whose hardening
                # could not be prepared — the latter FAILS CLOSED because
                # launching anyway would put the session against the operator's
                # writable configuration, the exact escape the hardening removes.
                applied = _required_hardening(binary)
                if applied is None:
                    continue
                required_hardening[binary] = applied
                env.update(applied)
        else:
            env.pop("GENESIS_BASH_ALLOWLIST", None)
        # Per-invocation overrides win over EVERYTHING above (inherited environ,
        # roster routing, sandbox tmpdir) — the deliberate escape hatch for env
        # the invoker doesn't model (e.g. the eval bench's CLAUDE_CONFIG_DIR
        # cleanroom). Applied last by contract; see CCInvocation.env_overrides.
        if inv and inv.env_overrides:
            env.update(inv.env_overrides)
            # Preserve the TMPDIR ≡ CLAUDE_CODE_TMPDIR invariant even if an
            # override changed CLAUDE_CODE_TMPDIR but not TMPDIR (else the two
            # silently desync). An explicit TMPDIR override still wins.
            if "CLAUDE_CODE_TMPDIR" in inv.env_overrides and "TMPDIR" not in inv.env_overrides:
                env["TMPDIR"] = env["CLAUDE_CODE_TMPDIR"]
        # LAST WORD, deliberately after env_overrides. Overrides are applied
        # last and win over everything, so they can replace a confinement that
        # was correctly applied above. Re-read the env being returned rather
        # than trusting that the update stuck: this function is the only thing
        # every launch path shares, so a check here is a check on what actually
        # runs. Comparing against the freshly computed hardening, not a list of
        # variable names, keeps it honest when a hardening grows a key.
        for binary, required in required_hardening.items():
            wrong = sorted(k for k, v in required.items() if env.get(k) != v)
            if wrong:
                raise RuntimeError(_unhardened_env_message(binary, wrong))
        return env

    @staticmethod
    def _launch_env(env: dict[str, str], inv: CCInvocation) -> dict[str, str]:
        """Last gate between a built env and the process that receives it.

        Exists because ``_build_env`` is NOT the final word: both spawn paths
        merge the login fallback on top of it. Anything that mutates the env
        after the builder goes through here, so the dict that was checked is
        the dict that launches.
        """
        # UNCONDITIONAL: every dispatched session, allowlisted or not. See
        # `_assert_no_gh_credentials` — gating this on the allowlist is what made
        # the pin decorative once no profile declared one.
        if inv.peer_segment is not None:
            inv.peer_segment.pin_environment(env, inv.working_dir)
        _assert_no_gh_credentials(env)
        if inv.bash_allowlist:
            _assert_hardening_present(env, tuple(inv.bash_allowlist))
        # Re-applied here, after every merge (env_overrides, the login fallback),
        # so no later layer can turn function hooks back on (review).
        pin_dispatched_env(env)
        return env

    async def _launch_args(self, invocation, args, env):
        if invocation.peer_segment is not None:
            invocation.peer_segment.validate(invocation)
            return invocation.peer_segment.launch_args(
                args, env, invocation.working_dir, _SCOPE_PROPERTIES,
            )
        return [*await _get_scope_args(), *args]

    def _register_proc(
        self, key: str, proc: asyncio.subprocess.Process, *, confirm_cleanup: bool = False
    ) -> str:
        """Register a live subprocess under a session key.

        Prunes dead entries first — a safety net so the registry only ever
        holds live procs even if a path fails to unregister. Assumes at most one
        live proc per key at a time: foreground keys (``tg:user:chat``) are
        serialized by the Telegram chat lock + the per-session conversation lock,
        and background keys (``pid:<pid>``) are unique. A live-proc clobber under
        the same key would orphan the prior proc — keep that invariant if the
        locking model changes.
        """
        for dead in [
            k
            for k, p in self._active_procs.items()
            if p.returncode is not None and k not in self._cleanup_owned_procs
        ]:
            self._active_procs.pop(dead, None)
        if key in self._cleanup_owned_procs:
            key = f"pid:{proc.pid}:{id(proc)}"
        self._active_procs[key] = proc
        if confirm_cleanup:
            self._cleanup_owned_procs.add(key)
        return key

    def _unregister_proc(self, key: str) -> None:
        self._active_procs.pop(key, None)
        self._cleanup_owned_procs.discard(key)

    async def _confirm_registered_exit(self, proc, key: str, **kwargs) -> None:
        """Uncertain groups retain ownership even after their leader exits."""
        try:
            await confirm_process_exit(proc, **kwargs)
        except ProcessCleanupUncertain as exc:
            exc.process = proc
            raise
        except asyncio.CancelledError:
            # confirm_process_exit delivers cancellation only after proving exit.
            self._unregister_proc(key)
            raise
        else:
            self._unregister_proc(key)

    async def interrupt(self, key: str | None = None) -> None:
        """Send SIGINT to a session's subprocess. No-op if none match.

        With ``key``, targets that session's proc; without it, targets the
        most-recently-registered LIVE proc (back-compat). Concurrent sessions
        each register under their own key, so a Telegram `/stop` interrupts the
        user's session — not a background task that started later (cc-loop-01).
        """
        if key is not None:
            proc = self._active_procs.get(key)
        else:
            live = [p for p in self._active_procs.values() if p.returncode is None]
            proc = live[-1] if live else None
        if proc is not None and proc.returncode is None:
            proc.send_signal(signal.SIGINT)

    @staticmethod
    def _classify_error(
        stderr_text: str,
        stdout_text: str = "",
        *,
        result: dict | None = None,
    ) -> CCError:
        """Classify once, retaining only a reported structured-result CLI ID."""
        parsed_stdout = _cli_result_payload(stdout_text)
        err = CCInvoker._classify_error_kind(
            stderr_text, stdout_text, parsed_stdout=parsed_stdout, result=result,
        )
        with contextlib.suppress(Exception):
            payload = result if isinstance(result, dict) else parsed_stdout
            if isinstance(payload, dict) and payload.get("type") == "result":
                err.cc_session_id = _reported_cli_id(payload.get("session_id"))
        return err

    @staticmethod
    def _classify_error_kind(
        stderr_text: str,
        stdout_text: str = "",
        *,
        parsed_stdout: dict | None,
        result: dict | None = None,
    ) -> CCError:
        """Classify CC output into a typed CC exception.

        Checks both stderr and stdout — when CC runs in streaming-JSON
        mode the rate-limit / quota signal often appears in stdout
        (inside the JSON stream's error event) while stderr is empty.
        Limiting classification to stderr would mis-categorize those as
        generic CCProcessError and skip downstream retry branches that
        key off the typed exception.

        ``stdout_text`` must be the subprocess's RAW stdout (or empty).
        ``result`` is the CLI's already-parsed result object, for callers that
        parsed it themselves; it wins over one parsed from ``stdout_text``.
        """
        combined = f"{stderr_text}\n{stdout_text}"
        # When stdout ends with the CLI's JSON result object, classify from its
        # structured fields and its error TEXT, never from the serialized blob:
        # the blob carries dozens of numbers (durations, token counts, costs)
        # and UUIDs, so a text match over it can read "output_tokens":529 as an
        # overload or a UUID's "429" as a rate limit.
        payload = result if isinstance(result, dict) else parsed_stdout
        pattern_parts = [stderr_text]
        if parsed_stdout is None:
            pattern_parts.append(stdout_text)
        if payload is not None:
            pattern_parts.extend(_result_error_texts(payload))
        lower = "\n".join(pattern_parts).lower()
        status = _int_or_none(payload.get("api_error_status")) if payload is not None else None
        if status == 529:
            return _overload_error(stderr_text or stdout_text, combined, payload)
        # Session expiry
        if "session" in lower and ("not found" in lower or "expired" in lower):
            return CCSessionError(stderr_text or stdout_text)
        # Hard quota exhaustion (usage limit hit for hours — distinct from 429).
        # "session limit" / "weekly limit" are the Max-plan rolling-window and
        # weekly ceilings: real multi-minute-to-hours lockouts that reset at a
        # defined time, NOT transient 429s. The CLI wording varies ("You've hit
        # your session limit · resets 4:10am", "weekly limit reached", "usage
        # limit reached") — cover the family, not one instance. Before this,
        # "hit your session limit" matched NO pattern (the RATE list has "hit
        # your limit" but "session" splits the substring) and fell through to
        # generic CCProcessError, so the rate-limit park/resume layer never
        # engaged and background sessions died instead of parking (reflex signal
        # CCProcessError×cc, 2026-07/08).
        _QUOTA_PATTERNS = (
            "usage limit",
            "quota exceeded",
            "limit reached",
            "usage cap",
            "spending limit",
            "token limit exceeded",
            "session limit",
            "weekly limit",
        )
        # A server-side throttle whose own text says it is NOT the usage limit
        # ("Server is temporarily limiting requests (not your usage limit)")
        # must not match the "usage limit" quota pattern below: that parks on
        # the hours-long quota horizon for a transient capacity condition.
        if "not your usage limit" in lower or "temporarily limiting requests" in lower:
            return CCRateLimitError(stderr_text or stdout_text, raw_text=combined)
        if any(p in lower for p in _QUOTA_PATTERNS):
            return CCQuotaExhaustedError(stderr_text or stdout_text, raw_text=combined)
        # Provider overload (HTTP 529) in free text: "API Error: 529 Overloaded.
        # This is a server-side issue, usually temporary", "Repeated 529
        # Overloaded errors", or the API body type ``overloaded_error``. The
        # structured ``api_error_status`` is handled above. Checked before the
        # rate-limit family because it is the more specific signal, and typed as
        # retry-eligible overloads retain rate-limit behavior; known-work or
        # MCP-backed overloads leave through the non-replayable boundary.
        if _OVERLOADED_RE.search(lower):
            return _overload_error(stderr_text or stdout_text, combined, payload)
        # Transient rate limit (429, recovers in minutes)
        # CC CLI says "You've hit your limit · resets Xpm" — not "rate limit"
        _RATE_LIMIT_PATTERNS = (
            "rate limit",
            "rate_limit",
            "hit your limit",
            "hit the limit",
        )
        if (
            status == 429
            or any(p in lower for p in _RATE_LIMIT_PATTERNS)
            or _STATUS_429_RE.search(lower)
        ):
            return CCRateLimitError(stderr_text or stdout_text, raw_text=combined)
        # MCP server error
        source = stderr_text or stdout_text
        if "mcp" in lower or "mcp server" in lower:
            # Try to extract server name
            server_name = None
            for marker in ("server '", 'server "', "server: "):
                idx = source.lower().find(marker)
                if idx >= 0:
                    start = idx + len(marker)
                    end = source.find(
                        "'" if marker.endswith("'") else ('"' if marker.endswith('"') else " "),
                        start,
                    )
                    if end > start:
                        server_name = source[start:end]
                    break
            return CCMCPError(source, server_name=server_name)
        # Thinking block corruption (stale resume with extended thinking).
        # Semantically a session error — the session's thinking state is
        # incompatible with modification.  conversation.py already catches
        # CCError on resumes, so this only improves classification fidelity.
        if "thinking" in lower and "cannot be modified" in lower:
            return CCSessionError(source)
        # Generic process error
        return CCProcessError(source)

    async def _notify_status_change(self, error: CCError | None) -> None:
        """Notify callback about CC status changes.

        Protected by _status_lock to prevent concurrent invocations from
        producing spurious NORMAL signals during actual quota exhaustion.

        Args:
            error: The CC error, or None on recovery (success after failure).
        """
        if provider_status_isolated() or self._on_cc_status_change is None:
            return

        async with self._status_lock:
            if error is None:
                # Recovery
                self._last_was_error = False
                try:
                    await self._on_cc_status_change("NORMAL")
                except Exception:
                    logger.warning("CC status callback failed on recovery", exc_info=True)
                return

            self._last_was_error = True
            if isinstance(error, CCQuotaExhaustedError):
                status = "UNAVAILABLE"
            elif isinstance(error, CCRateLimitError):
                status = "RATE_LIMITED"
            else:
                # Other errors don't change CC status
                return

            try:
                await self._on_cc_status_change(status)
            except Exception:
                logger.warning("CC status callback failed for %s", status, exc_info=True)

    async def _network_preflight(self, invocation: CCInvocation) -> None:
        """Fail fast pre-spawn when the network is hard-OFFLINE and WAN-bound.

        PR-3 outage resilience. When the connectivity sentinel reports a fresh
        OFFLINE state and the parking lever is ``live``, a CC dispatch whose
        endpoint needs the internet raises :class:`CCNetworkOfflineError` here —
        *before* the subprocess is spawned — so it fails in well under a second
        instead of hanging up to ``timeout_s`` (7200s default; 45-55min hangs
        were observed in the 2026-07-28 outage).

        Fail-safe by construction: the lever off, an absent/stale/NORMAL/DEGRADED
        snapshot, a LAN endpoint, or any error in the check itself all fall
        through to a normal dispatch — identical to pre-sentinel behavior. Only
        the precise (fresh-OFFLINE + live + WAN endpoint) case parks.
        """
        # Function-scope imports: cc.invoker is imported very early in runtime
        # bootstrap; keep the resilience/util deps out of its module-load graph
        # (cycle-proof, same rationale as surplus/dispatch.py's scoped imports).
        try:
            from genesis.resilience import network_config
            from genesis.util import netclass

            decision = network_config.parking_decision()
            if decision in ("off", "normal"):
                return
            # Fresh OFFLINE (shadow or park). Only WAN endpoints are affected — a
            # LAN CC peer (native mesh) stays reachable through a WAN outage. The
            # native ``claude`` endpoint carries no base URL → WAN by rule, so a
            # true outage correctly parks all CC here (api.anthropic.com is down).
            endpoint_class = await netclass.default_classifier().classify_url_async(
                invocation.anthropic_base_url
            )
            if endpoint_class != netclass.WAN:
                return
            if decision == "shadow":
                logger.info(
                    "network preflight: WOULD park WAN CC dispatch "
                    "(network OFFLINE, shadow mode) — proceeding",
                )
                return
            # decision == "park" (live mode)
            raise CCNetworkOfflineError(
                "network is OFFLINE — skipping WAN CC dispatch before subprocess spawn",
            )
        except CCNetworkOfflineError:
            raise
        except Exception:
            logger.debug("network preflight check errored — proceeding", exc_info=True)

    @_contained_call
    async def run(self, invocation: CCInvocation) -> CCOutput:
        """Run a dispatched CC session (traced; see ``_run_traced``).

        Any ``CCError`` — the pre-spawn network preflight's included — emits a
        ``cc.invocation_failed`` event and is then re-raised unchanged.
        ``CancelledError`` is a BaseException, not a CCError, so it propagates
        untouched and emits nothing. Roster routing is resolved HERE (it never
        raises) so the failure event names the routed model, not only the
        requested tier.

        Checkout admission is taken before the roster read: that read and the
        network preflight read checkout files too, so a checkout mutation must
        not start between them and the spawn. The launch is registered in flight
        before it waits, so a deploy's session scan sees it (the label does not
        depend on roster routing, which never changes ``model``). The spawn path
        releases admission once the subprocess exists; the ``finally`` covers
        every path that never spawns.
        """
        # Registered for the whole call: a restart now would cancel it
        # (genesis.util.inflight; a no-op inside a caller's open unit).
        with inflight("claude", _inflight_label(invocation)):
            admission = await admit_launch()
            try:
                invocation, roster_model = roster.apply_active(invocation)
                try:
                    return await self._run_traced(invocation, roster_model, admission)
                except CCError as exc:
                    await _emit_invocation_failed_event(
                        exc,
                        invocation,
                        streaming=False,
                        roster_model=roster_model,
                    )
                    raise
            finally:
                admission.release()

    async def _run_traced(
        self,
        invocation: CCInvocation,
        roster_model: str,
        admission: CheckoutAdmission | None = None,
    ) -> CCOutput:
        """Run an already-roster-routed CC session (traced).

        Opens a ``cc.session`` span spanning the whole subprocess lifetime so
        (a) the active trace context is injected into the child env (see
        ``_build_env``) and the CC PostToolUse hook nests tool spans under it,
        and (b) any LLM/operation spans share one trace. Best-effort — a no-op
        when capture is disabled.
        """
        await self._network_preflight(invocation)
        with start_span(
            "cc.session",
            SpanKind.CC_SESSION,
            attributes={
                "model": invocation.model,
                "roster_model": roster_model,
                "effort": invocation.effort,
                "streaming": False,
            },
        ) as span:
            observed = None
            returned = False
            try:
                observed = await self._run_inner(invocation, admission)
                output = replace(observed, roster_model=roster_model)
                output = _split_final_status(invocation, output)
                with contextlib.suppress(Exception):
                    span.set_attr("cost_usd", output.cost_usd)
                    span.set_attr("input_tokens", output.input_tokens)
                    span.set_attr("output_tokens", output.output_tokens)
                    span.set_attr("model_used", output.model_used)
                    if output.is_error:
                        span.set_status_error(output.error_message or "CC session error")
                returned = True
                return output
            except CCError as exc:
                if observed is None:
                    observed = exc
                raise
            finally:
                _record_cc_identity(span, observed, returned)

    async def _apply_login_fallback(
        self,
        env: dict[str, str],
        inv: CCInvocation | None,
    ) -> dict[str, str]:
        """Inject the stored 1-year setup-token ONLY when the interactive
        login is hard-expired AND a live probe confirms logged-out
        (login_health gates — never over a working login, never on
        ambiguity). Skipped entirely for cleanroom/bare invocations whose
        env_overrides manage their own auth (overrides win by contract).
        """
        if inv is not None and getattr(inv, "bare", False):
            return env
        # Peer-routed invocations (third-party ANTHROPIC_BASE_URL/AUTH_TOKEN)
        # never use the claude.ai login — injecting the Anthropic OAuth
        # setup-token there is useless at best and violates the roster's
        # credential-isolation contract (the Anthropic credential must never
        # travel toward a third-party endpoint).
        if inv and (
            getattr(inv, "anthropic_base_url", None) or getattr(inv, "anthropic_auth_token", None)
        ):
            return env
        if (
            inv
            and inv.env_overrides
            and (
                "CLAUDE_CODE_OAUTH_TOKEN" in inv.env_overrides
                or "CLAUDE_CONFIG_DIR" in inv.env_overrides
                or "ANTHROPIC_API_KEY" in inv.env_overrides
            )
        ):
            return env
        try:
            from genesis.cc.login_health import fallback_env_if_login_dead

            if inv is not None and inv.peer_segment is not None:
                from genesis.cc.peer_helpers import logged_out

                fb = await fallback_env_if_login_dead(
                    cc_path=self._claude_path, probe=lambda: logged_out(self, inv), use_cache=False,
                )
            else:
                fb = await fallback_env_if_login_dead(cc_path=self._claude_path)
            if fb:
                return {**env, **fb}
        except ProcessCleanupUncertain:
            raise
        except Exception:
            logger.debug("login fallback check failed", exc_info=True)
        return env

    async def _run_inner(
        self, invocation: CCInvocation, admission: CheckoutAdmission | None = None
    ) -> CCOutput:
        if admission is None:
            admission = await admit_launch()
        try:
            return await self._run_inner_with_admission(invocation, admission)
        finally:
            admission.release()

    async def _run_inner_with_admission(
        self, invocation: CCInvocation, admission: CheckoutAdmission
    ) -> CCOutput:
        # Off the event loop: the pins may prepare the gh seal (filesystem
        # work behind a blocking lock) for a Bash-restricted profile.
        pins = await asyncio.to_thread(_settings_env_pins, tuple(invocation.bash_allowlist))
        args = self._build_args(invocation, settings_pins=pins)
        # Off the event loop: settings read, seal write, two probes.
        await self.verify_allowlist_enforceable(invocation, settings_pins=pins)
        env = self._build_env(invocation)
        env = await self._apply_login_fallback(env, invocation)
        env = self._launch_env(env, invocation)
        start = time.monotonic()

        # Extract dispatched effort from args — may differ from invocation.effort
        # if clamp_effort() clamped it, and is absent entirely for models that
        # don't use an effort setting (Haiku).
        dispatched_effort = args[args.index("--effort") + 1] if "--effort" in args else "n/a"

        prompt_preview = invocation.prompt[:80].replace("\n", " ")
        logger.info(
            "CC session starting: model=%s effort=%s timeout=%ds prompt=%r...",
            invocation.model,
            dispatched_effort,
            invocation.timeout_s,
            prompt_preview,
        )

        proc = None
        reg_key: str | None = None
        evidence = None
        try:
            launch = await self._launch_args(invocation, args, env)
            # Managed when a scope prefix wraps the CLI (always, for a peer).
            baseline = await asyncio.to_thread(
                oom.capture_baseline, managed=len(launch) > len(args)
            )
            create = spawn_owned if invocation.confirm_cleanup else asyncio.create_subprocess_exec
            proc = await create(
                *launch,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                cwd=invocation.working_dir or self._working_dir,
                # Own session/group (setsid in the C helper — never preexec_fn:
                # post-fork Python can deadlock in the threaded server) so the
                # kill paths can killpg the whole claude tree.
                start_new_session=True,
            )
            admission.release()
            reg_key = invocation.session_key or f"pid:{proc.pid}"
            reg_key = self._register_proc(reg_key, proc, confirm_cleanup=invocation.confirm_cleanup)
            logger.info("CC subprocess spawned (PID %s)", proc.pid)
            set_oom_score_adj(proc.pid, 500)
            if invocation.on_spawn is not None:
                try:
                    await invocation.on_spawn(proc.pid)
                except Exception:
                    logger.warning(
                        "on_spawn callback failed for PID %s",
                        proc.pid,
                        exc_info=True,
                    )
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(input=invocation.prompt.encode()),
                timeout=invocation.timeout_s,
            )
            evidence = await asyncio.to_thread(oom.capture_finish, baseline, proc.returncode)
        except ProcessCleanupUncertain as exc:
            if exc.process is not None:
                self._register_proc(f"pid:{exc.process.pid}", exc.process, confirm_cleanup=True)
            raise
        except FileNotFoundError:
            logger.error(
                "Claude CLI not found at %r. Ensure @anthropic-ai/claude-code "
                "is installed via npm and ~/.npm-global/bin is on PATH.",
                self._claude_path,
            )
            raise CCProcessError(
                f"Claude CLI not found at '{self._claude_path}'. "
                f"Ensure @anthropic-ai/claude-code is installed via npm "
                f"and ~/.npm-global/bin is on PATH."
            ) from None
        except TimeoutError:
            elapsed_s = time.monotonic() - start
            if proc is None:
                # Spawn-time TimeoutError (ETIMEDOUT is an OSError subclass —
                # PEP 3151) misroutes here with nothing to kill.
                raise CCTimeoutError(
                    f"Timeout after {invocation.timeout_s}s (during spawn)"
                ) from None
            # Shared guarded group-kill: signals proc.pid AS the pgid (never
            # os.getpgid — it raises once the leader is reaped, leaking the
            # tree), pgid<=1 guard, direct-kill fallback; then a BOUNDED reap.
            kill_process_group(proc)
            await reap_bounded(proc)

            # Capture stderr for diagnostics (mirrors run_streaming pattern)
            stderr_text = ""
            if proc.stderr:
                try:
                    # Bounded: a setsid-escaping descendant holding stderr
                    # could otherwise stall this read past the bounded reap.
                    stderr_data = await asyncio.wait_for(proc.stderr.read(), 5.0)
                    if isinstance(stderr_data, bytes):
                        stderr_text = stderr_data.decode(errors="replace")[:1000]
                except Exception:
                    pass

            logger.error(
                "CC session TIMEOUT after %.0fs (PID %s, limit=%ds)%s",
                elapsed_s,
                proc.pid,
                invocation.timeout_s,
                f" stderr: {stderr_text}" if stderr_text else "",
            )
            raise CCTimeoutError(f"Timeout after {invocation.timeout_s}s") from None
        finally:
            if reg_key is not None:
                if invocation.confirm_cleanup:
                    await self._confirm_registered_exit(proc, reg_key)
                else:
                    self._unregister_proc(reg_key)
                    # Ordinary calls retain their existing reap behavior.
                    if proc is not None and proc.returncode is None:
                        kill_process_group(proc)

        elapsed = int((time.monotonic() - start) * 1000)
        logger.info(
            "CC subprocess finished (PID %s, exit=%s, %.1fs)",
            proc.pid,
            proc.returncode,
            elapsed / 1000,
        )
        if proc.returncode != 0:
            stderr_text = stderr.decode(errors="replace").strip()
            stdout_text = stdout.decode(errors="replace").strip()
            logger.error(
                "CC subprocess failed (exit=%s): stderr=%s stdout=%s",
                proc.returncode,
                stderr_text[:500] or "(no stderr)",
                stdout_text[:500] or "(no stdout)",
            )
            err = oom.attribute_error(evidence, self._classify_error(stderr_text, stdout_text))
            if isinstance(err, CCMemoryPressureError):
                raise err
            await self._notify_status_change(err)
            raise err

        output = self._parse_output(stdout.decode(errors="replace"), invocation, elapsed)
        output = await self._with_cost_semantics(output, invocation) if invocation.peer_segment else await self._with_cost_semantics(output)
        if _stderr_bg_truncated(stderr.decode(errors="replace")):
            output = replace(output, bg_truncated=True)
            logger.warning(
                "CC background tasks truncated at wait ceiling (PID %s) — "
                "dispatched work SIGKILLed mid-run; result is partial",
                proc.pid,
            )
            await _emit_bg_truncation_event(output.session_id)
        await report_later_turn(output.later_turn, output.session_id)
        if output.is_error:
            error_text = output.error_message or output.text or "CC error"
            # The structured result (status code, turn count) comes from the
            # raw stdout; error_text is prose and is never parsed as JSON.
            err = self._classify_error(
                error_text + "\n" + stderr.decode(errors="replace"),
                result=_cli_result_payload(stdout.decode(errors="replace")),
            )
            await self._notify_status_change(err)
            raise err

        # Success — notify recovery if we were previously in error state
        if self._last_was_error:
            await self._notify_status_change(None)
        await self._fire_downgrade_callback(output)
        # Silent-cap detection: a non-error, non-rate-limited return that reached
        # here with empty text (returncode==0 above rules out rate-limit text).
        if invocation.expect_output and not output.is_error and not output.text.strip():
            await self._fire_empty_output_callback(invocation, output)
        return output

    @_contained_call
    async def run_streaming(
        self,
        invocation: CCInvocation,
        on_event: Callable[[StreamEvent], Awaitable[None]] | None = None,
    ) -> CCOutput:
        """Run CC with stream-json output; emit-then-reraise on CCError (see run()).

        In flight first, then checkout admission, then the roster read, as in run().
        """
        with inflight("claude", _inflight_label(invocation)):
            admission = await admit_launch()
            try:
                invocation, roster_model = roster.apply_active(invocation)
                try:
                    return await self._run_streaming_traced(
                        invocation, roster_model, on_event, admission
                    )
                except CCError as exc:
                    await _emit_invocation_failed_event(
                        exc,
                        invocation,
                        streaming=True,
                        roster_model=roster_model,
                    )
                    raise
            finally:
                admission.release()

    async def _run_streaming_traced(
        self,
        invocation: CCInvocation,
        roster_model: str,
        on_event: Callable[[StreamEvent], Awaitable[None]] | None = None,
        admission: CheckoutAdmission | None = None,
    ) -> CCOutput:
        """Run an already-roster-routed stream-json session (traced — see _run_traced)."""
        await self._network_preflight(invocation)
        with start_span(
            "cc.session",
            SpanKind.CC_SESSION,
            attributes={
                "model": invocation.model,
                "roster_model": roster_model,
                "effort": invocation.effort,
                "streaming": True,
            },
        ) as span:
            observed = None
            returned = False
            try:
                observed = await self._run_streaming_inner(invocation, on_event, admission)
                output = replace(observed, roster_model=roster_model)
                output = _split_final_status(invocation, output)
                with contextlib.suppress(Exception):
                    span.set_attr("cost_usd", output.cost_usd)
                    span.set_attr("input_tokens", output.input_tokens)
                    span.set_attr("output_tokens", output.output_tokens)
                    span.set_attr("model_used", output.model_used)
                    if output.is_error:
                        span.set_status_error(output.error_message or "CC session error")
                returned = True
                return output
            except CCError as exc:
                if observed is None:
                    observed = exc
                raise
            finally:
                _record_cc_identity(span, observed, returned)

    async def _run_streaming_inner(
        self,
        invocation: CCInvocation,
        on_event: Callable[[StreamEvent], Awaitable[None]] | None = None,
        admission: CheckoutAdmission | None = None,
    ) -> CCOutput:
        """Run CC with stream-json output, calling on_event for each line."""
        if admission is None:
            admission = await admit_launch()
        try:
            return await self._run_streaming_inner_with_admission(invocation, on_event, admission)
        finally:
            admission.release()

    async def _run_streaming_inner_with_admission(
        self,
        invocation: CCInvocation,
        on_event: Callable[[StreamEvent], Awaitable[None]] | None,
        admission: CheckoutAdmission,
    ) -> CCOutput:
        # Off the event loop: the pins may prepare the gh seal (filesystem
        # work behind a blocking lock) for a Bash-restricted profile.
        pins = await asyncio.to_thread(_settings_env_pins, tuple(invocation.bash_allowlist))
        args = self._build_args(invocation, settings_pins=pins)
        # Off the event loop: settings read, seal write, two probes.
        await self.verify_allowlist_enforceable(invocation, settings_pins=pins)
        # Override output format to stream-json (requires --verbose with -p).
        # Target the --output-format value by its flag, not a bare args.index("json")
        # scan — other args (e.g. --settings .../cc-span-settings.json) can contain
        # the substring "json", and keying off the flag is unambiguous.
        fmt_idx = args.index("--output-format") + 1
        args[fmt_idx] = "stream-json"
        args.insert(1, "--verbose")

        env = self._build_env(invocation)
        env = await self._apply_login_fallback(env, invocation)
        env = self._launch_env(env, invocation)
        start = time.monotonic()

        # Extract dispatched effort from args — may differ from invocation.effort
        # if clamp_effort() clamped it, and is absent entirely for models that
        # don't use an effort setting (Haiku).
        dispatched_effort = args[args.index("--effort") + 1] if "--effort" in args else "n/a"

        prompt_preview = invocation.prompt[:80].replace("\n", " ")
        logger.info(
            "CC streaming session starting: model=%s effort=%s timeout=%ds prompt=%r...",
            invocation.model,
            dispatched_effort,
            invocation.timeout_s,
            prompt_preview,
        )

        try:
            launch = await self._launch_args(invocation, args, env)
            # Managed when a scope prefix wraps the CLI (always, for a peer).
            baseline = await asyncio.to_thread(
                oom.capture_baseline, managed=len(launch) > len(args)
            )
            create = spawn_owned if invocation.confirm_cleanup else asyncio.create_subprocess_exec
            proc = await create(
                *launch,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=_STREAM_LINE_LIMIT,
                env=env,
                cwd=invocation.working_dir or self._working_dir,
                # Own session/group (setsid in the C helper — never preexec_fn:
                # post-fork Python can deadlock in the threaded server) so the
                # kill paths can killpg the whole claude tree.
                start_new_session=True,
            )
            admission.release()
        except ProcessCleanupUncertain as exc:
            if exc.process is not None:
                self._register_proc(f"pid:{exc.process.pid}", exc.process, confirm_cleanup=True)
            raise
        except FileNotFoundError:
            logger.error(
                "Claude CLI not found at %r. Ensure @anthropic-ai/claude-code "
                "is installed via npm and ~/.npm-global/bin is on PATH.",
                self._claude_path,
            )
            raise CCProcessError(
                f"Claude CLI not found at '{self._claude_path}'. "
                f"Ensure @anthropic-ai/claude-code is installed via npm "
                f"and ~/.npm-global/bin is on PATH."
            ) from None
        logger.info("CC streaming subprocess spawned (PID %s)", proc.pid)
        set_oom_score_adj(proc.pid, 500)
        # cc-loop-01: register immediately (before the stdin feed) so the proc is
        # interruptible from spawn. If on_spawn or the stdin feed fails (broken
        # pipe, task cancellation), reap the proc and drop the registry entry —
        # don't leak either. The streaming `try` below unregisters on its paths.
        reg_key = invocation.session_key or f"pid:{proc.pid}"
        reg_key = self._register_proc(reg_key, proc, confirm_cleanup=invocation.confirm_cleanup)
        try:
            if invocation.on_spawn is not None:
                try:
                    await invocation.on_spawn(proc.pid)
                except Exception:
                    logger.warning(
                        "on_spawn callback failed for PID %s",
                        proc.pid,
                        exc_info=True,
                    )
            # Feed prompt via stdin, then close to signal EOF
            if proc.stdin is not None:
                proc.stdin.write(invocation.prompt.encode())
                await proc.stdin.drain()
                proc.stdin.close()
        except BaseException:
            if not invocation.confirm_cleanup:
                self._unregister_proc(reg_key)
                kill_process_group(proc)
            else:
                await self._confirm_registered_exit(proc, reg_key)
            raise

        result_data: dict | None = None
        collected_text: list[str] = []
        event_types: list[str] = []
        tools_seen: list[str] = []
        # Last provider stop reason observed on the wire (see CCOutput). A
        # streamed message's fragments carry null until the last one, so only
        # a non-empty value replaces what an earlier turn asserted.
        last_stop_reason: str | None = None
        rate_limit_raw: dict | None = None
        timed_out = False
        terminated_after_result = False
        evidence = None
        line_count = 0
        oversized_dropped = 0
        depth_dropped = 0
        # Non-JSON lines on a clean stream: skipped, so a tool call could hide in
        # one. Only the error-result flag reads it (#5197).
        undecodable_lines = 0
        # Buffer overruns, which is NOT the same number. A physical line much
        # larger than the limit makes `readline()` raise once per buffer fill:
        # MEASURED on Python 3.12, one 20,000,000-byte line raised 18 times
        # before its newline arrived. `oversized_dropped` is the public
        # counter and must mean LINES — it reaches the caller as
        # `stream_lines_dropped` and drives the MCP projections and the
        # operator diagnostics, all of which would otherwise report 18 missing
        # events for one (Codex P2, PR #1625).
        oversized_overruns = 0
        # True while the reader is still discarding one over-limit physical
        # line: every raise after the first belongs to the SAME line.
        mid_oversized_line = False
        multi_block_seen = False
        # A background task listed before the result taken: a sign the run has
        # a later turn this reader will not see (#5948, genesis.cc.later_turn).
        saw_task = False

        try:
            async with asyncio.timeout(invocation.timeout_s):
                # Deliberately NOT `async for raw_line in proc.stdout`. That
                # protocol lets a single over-limit line abort the whole stream:
                # StreamReader.__anext__ -> readline() raises ValueError when one
                # line exceeds `limit` (1 MiB, set at spawn), and it propagated
                # out of the loop and killed the session. MEASURED 2026-09-02:
                # a browser session lost 104.4s of completed work to one
                # oversized MCP tool result.
                #
                # Recovery is safe by construction, not by hope: CPython's
                # StreamReader.readline() DELETES the consumed span (or clears
                # the buffer outright) BEFORE it raises, so re-entering the loop
                # cannot re-raise on the same bytes and cannot spin. Verified
                # against the stdlib source on Python 3.12. Progress is
                # guaranteed — each raising call consumes at least `limit`
                # bytes. The enclosing asyncio.timeout is a backstop ONLY
                # because the drop branch yields — see the sleep(0) below.
                while True:
                    try:
                        raw_line = await proc.stdout.readline()
                    except ValueError:
                        # Over-limit line. It is unusable either way (no JSON
                        # can be parsed from a truncated span), so the only
                        # question is whether losing it costs the LINE or the
                        # SESSION. Drop the line.
                        oversized_overruns += 1
                        if not mid_oversized_line:
                            # FIRST overrun of this physical line — the only
                            # one that represents a lost event.
                            oversized_dropped += 1
                            mid_oversized_line = True
                        # Yield explicitly: this branch has no other await, so
                        # without it a readline() that raises WITHOUT consuming
                        # would spin with the event loop locked out and
                        # asyncio.timeout could never fire. Progress against a
                        # real StreamReader is guaranteed by consumption, not by
                        # this — but the timeout is only a backstop if we yield.
                        await asyncio.sleep(0)
                        if oversized_overruns <= 3 or oversized_overruns % 25 == 0:
                            logger.warning(
                                "CC stream line exceeded the %d-byte limit and was "
                                "DROPPED (PID %s, lines=%d, buffer overruns=%d) — a "
                                "tool result was almost certainly too large; the "
                                "session continues",
                                _STREAM_LINE_LIMIT,
                                proc.pid,
                                oversized_dropped,
                                oversized_overruns,
                            )
                        continue
                    if not raw_line:
                        break  # EOF
                    # A successful read means the over-limit line finally
                    # ended (this is its unusable tail, which fails to parse
                    # below like any other garbage). The NEXT raise starts a
                    # new line and counts again.
                    mid_oversized_line = False
                    line = raw_line.decode(errors="replace").strip()
                    if not line:
                        continue
                    line_count += 1
                    try:
                        event_raw = json.loads(line)
                    except RecursionError:
                        # A valid JSON record too deep for the decoder is a
                        # lost event for the same reason an over-limit line is:
                        # whatever tool call it carried may already have run.
                        # Count it as a dropped line so the incomplete-stream
                        # and no-replay guards cover it, and never log its
                        # bytes — they are still tool output and may be private.
                        depth_dropped += 1
                        logger.warning(
                            "CC stream JSON line exceeded the decoder recursion "
                            "limit and was DROPPED (PID %s, depth drops=%d, "
                            "<%d chars) — content withheld",
                            proc.pid,
                            depth_dropped,
                            len(line),
                        )
                        continue
                    except json.JSONDecodeError:
                        if oversized_dropped:
                            # This is almost certainly the TAIL of the line we
                            # just dropped, not a new record. MEASURED against
                            # CPython 3.12 `StreamReader.readline`: on a limit
                            # overrun it deletes through the separator only when
                            # the separator is ALREADY BUFFERED
                            # (`asyncio/streams.py`, the LimitOverrunError arm);
                            # when the newline has not arrived yet it clears the
                            # buffer and the REMAINDER of that physical line
                            # comes back from the next call. A 64-byte-limit
                            # probe returned the tail verbatim as the following
                            # "line".
                            #
                            # So its bytes are raw tool output — which may carry
                            # a credential or personal data, and which this
                            # repo's logs feed into health snapshots and LLM
                            # prompts elsewhere. It has no diagnostic value as
                            # content (a mid-JSON span never parses), so state
                            # the SIZE and withhold the bytes rather than
                            # printing 200 characters of somebody's tool result.
                            # Withheld rather than dropped silently: the count
                            # is what tells you the stream is resynchronising.
                            #
                            # Gated on the drop, not applied unconditionally: an
                            # ordinary non-JSON line on a clean stream is a CLI
                            # protocol fault, and there its text is the whole
                            # diagnostic.
                            logger.warning(
                                "CC stream non-JSON line after %d dropped "
                                "over-limit line(s) — content withheld "
                                "<%d chars, presumed tail of a dropped line>",
                                oversized_dropped,
                                len(line),
                            )
                            continue
                        logger.warning("CC stream non-JSON line: %s", line[:200])
                        undecodable_lines += 1
                        continue

                    etype = event_raw.get("type", "?")
                    event_types.append(etype)
                    observed_stop = _event_stop_reason(event_raw)
                    if observed_stop is not None:
                        last_stop_reason = observed_stop
                    if etype == "rate_limit_event":
                        # Retain the raw payload (otherwise discarded) so the
                        # durability layer can parse a reset time off it.
                        rate_limit_raw = event_raw
                    logger.debug("CC stream event #%d: type=%s", line_count, etype)

                    # `StreamEvent.from_raw` keeps only the FIRST recognized
                    # content block, which is lossless only while CC emits one
                    # block per line. MEASURED 2026-09-04 against CC 2.1.246 on
                    # this exact surface (`claude -p --output-format stream-json
                    # --verbose`, two probes): 8/8 assistant lines carried
                    # exactly one block, 0 multi-block — including a
                    # thinking→text→tool_use turn and three PARALLEL tool calls,
                    # which the API packs into a single message and the CLI split
                    # across three lines. The version matters: this is a property
                    # of a CLI build, not of the protocol.
                    #
                    # So this RECORDS the assumption rather than defending
                    # against it — it is a log line, and nothing polls it. It
                    # earns its keep by making a future batching CC diagnosable
                    # in one grep instead of a week of missing tool calls.
                    # Invocation-scoped on purpose: cross-invocation de-dup
                    # belongs to the log aggregator, and one line per affected
                    # turn is what tells you WHICH turns were lossy.
                    if etype == "assistant" and not multi_block_seen:
                        n_blocks = StreamEvent.recognized_blocks(event_raw)
                        if n_blocks > 1:
                            multi_block_seen = True
                            logger.warning(
                                "CC assistant line carried %d recognized content "
                                "blocks — StreamEvent.from_raw keeps only the "
                                "first; tool calls and answer text may be dropped",
                                n_blocks,
                            )

                    event = StreamEvent.from_raw(event_raw)

                    if event.event_type == "init":
                        # The init event names the model that actually runs; it
                        # must name the effort that was actually DISPATCHED too
                        # (#5151). ``dispatched_effort`` is read off the CLI
                        # args above: "n/a" when --effort was omitted for a
                        # model that takes none, so the header's stored effort
                        # must not ride along to that run. The relay reads it
                        # back in ``set_running_model``.
                        event = replace(
                            event,
                            raw={
                                **(event.raw or {}),
                                "effort": (
                                    "" if dispatched_effort == "n/a"
                                    else dispatched_effort
                                ),
                            },
                        )

                    if lists_a_task(event_raw):
                        saw_task = True

                    # Log CC version from init event (pure observability)
                    if etype == "system" and event_raw.get("subtype") == "init":
                        cc_version = event_raw.get("version", "unknown")
                        logger.info("CC version: %s", cc_version)

                    # Not CC's own synthetic line (a usage-limit notice): it is
                    # not an answer, and collected as one it made an empty
                    # rate-limited result read as served instead of raising.
                    if event.event_type == "text" and event.text and not event.is_synthetic:
                        collected_text.append(event.text)
                    if etype == "assistant":
                        # Read off the RAW content array, not the parsed
                        # StreamEvent: `from_raw` returns ONE event per message
                        # and stops at the first recognised block, so a message
                        # shaped `thinking + text + tool_use` parses as "text"
                        # and drops the tool name entirely. MEASURED on this
                        # install's own transcripts: 13 of 8655 assistant
                        # messages carrying a tool_use (0.15%) have it in a
                        # non-first position. Rare, but the failure is
                        # asymmetric — if OTHER tools were captured the list is
                        # marked runtime-sourced and rendered as authoritative
                        # while silently incomplete, which is the exact grammar
                        # this change exists to remove.
                        for block in event_raw.get("message", {}).get("content", []) or []:
                            if not isinstance(block, dict) or block.get("type") != "tool_use":
                                continue
                            name = block.get("name")
                            # First-seen order, deduplicated — the same shape
                            # the text-scraping fallback produces.
                            if name and name not in tools_seen:
                                tools_seen.append(name)
                    if event.event_type == "result":
                        result_data = event_raw
                        result_text = event_raw.get("result", "")
                        logger.info(
                            "CC stream result: is_error=%s, result_len=%d, result_preview=%r",
                            event_raw.get("is_error"),
                            len(result_text or ""),
                            (result_text or "")[:200],
                        )
                        # First result is authoritative.  Terminate the
                        # subprocess to prevent stale task_notification events
                        # from triggering a second CC turn (which would
                        # overwrite the real answer with a throwaway response).
                        # A later turn is prevented at launch by default
                        # (genesis.cc.child_env, #5948): a run carries no
                        # background tasks and no tool that schedules one, so
                        # its first result is its only one.
                        proc.terminate()
                        terminated_after_result = True
                        if on_event:
                            await on_event(event)
                        break

                    if on_event:
                        await on_event(event)
            if not terminated_after_result:
                # EOF can precede the child watcher's returncode update. Wait
                # passively, then freeze evidence BEFORE confirmed/survivor cleanup.
                await reap_bounded(proc)
                evidence = await asyncio.to_thread(oom.capture_finish, baseline, proc.returncode)
        except TimeoutError:
            timed_out = True
            logger.error(
                "CC streaming TIMEOUT after %.0fs (PID %s)",
                time.monotonic() - start,
                proc.pid,
            )
            kill_process_group(proc)
        except asyncio.CancelledError:
            # Task cancellation (runtime shutdown cancelling an in-flight
            # session) must not leak the CC child: without this handler the
            # finally below only unregistered the proc, leaving the subprocess
            # running — spending tokens and editing files — after the session
            # row was already finalized. Same guarded group-kill as the
            # timeout path; the non-streaming run() already kills in its
            # finally for exactly this case.
            logger.warning(
                "CC streaming cancelled (PID %s) — killing subprocess",
                proc.pid,
            )
            kill_process_group(proc)
            raise
        except BaseException:
            # Any other failure mid-stream (an on_event callback raising, an
            # over-limit stream-json line) must not leak the live, now-
            # unregistered tree — it would run detached where even /stop
            # can't reach it, then wedge when its unread stdout pipe fills.
            kill_process_group(proc)
            raise
        finally:
            if invocation.confirm_cleanup:
                # A result asks the child to stop; ownership ends only when
                # the complete group, rather than just its leader, is gone.
                await self._confirm_registered_exit(
                    proc,
                    reg_key,
                    graceful=terminated_after_result,
                    escalation_grace_s=_ESCALATION_GRACE_S,
                )
            else:
                self._unregister_proc(reg_key)

        # Bounded reap: proc.terminate() on the result path is a GRACEFUL stop
        # the child can ignore (wedged node flush / MCP teardown) — an
        # unbounded wait here would hang the dispatch AFTER the result was
        # already obtained. Bound it; on expiry escalate to the group kill.
        await reap_bounded(proc)
        # Escalate on GROUP liveness, not the leader's returncode: after the
        # graceful terminate the leader can exit (returncode set) while an
        # MCP/helper child survives in the group — gating on returncode alone
        # would leak that descendant while we report completion.
        if process_group_alive(proc):
            # The leader-only reap gives descendants no grace of their own —
            # an MCP child mid-flush would be SIGKILLed instantly. Grant a
            # short beat (stdio children normally exit sub-second on parent
            # death); costs latency only when a survivor actually exists.
            await asyncio.sleep(_ESCALATION_GRACE_S)
        if proc.returncode is None or process_group_alive(proc):
            logger.warning(
                "CC streaming group survived graceful stop/kill (PID %s, rc=%s) — group-killing",
                proc.pid,
                proc.returncode,
            )
            kill_process_group(proc)
            await reap_bounded(proc)
        elapsed = int((time.monotonic() - start) * 1000)

        # Read stderr for diagnostics
        stderr_data = b""
        if proc.stderr:
            with contextlib.suppress(TimeoutError):
                # Bounded for the same reason as the reap above.
                stderr_data = await asyncio.wait_for(proc.stderr.read(), 5.0)
        stderr_str = stderr_data.decode(errors="replace") if stderr_data else ""
        if stderr_str:
            logger.warning("CC stderr: %s", stderr_str[:500])
        bg_truncated = _stderr_bg_truncated(stderr_str)
        if bg_truncated:
            logger.warning(
                "CC background tasks truncated at wait ceiling (PID %s) — "
                "dispatched work SIGKILLed mid-run; result is partial",
                proc.pid,
            )

        logger.info(
            "CC streaming finished (PID %s, exit=%s, lines=%d, dropped_oversized=%d, "
            "has_result=%s, terminated=%s, %.1fs)",
            proc.pid,
            proc.returncode,
            line_count,
            oversized_dropped,
            result_data is not None,
            terminated_after_result,
            elapsed / 1000,
        )
        dropped_lines = oversized_dropped + depth_dropped
        if dropped_lines:
            # Loud at the boundary: a dropped line is invisible degradation, and
            # a session that dropped lines AND produced no result deserves the
            # cause named rather than a bare "empty output".
            logger.warning(
                "CC stream dropped %d line(s) (PID %s: over-limit=%d limit=%d "
                "bytes, decoder-depth=%d)%s",
                dropped_lines,
                proc.pid,
                oversized_dropped,
                _STREAM_LINE_LIMIT,
                depth_dropped,
                "" if result_data is not None else " — and NO result event arrived",
            )
        if event_types:
            logger.info("CC stream events: %s", " → ".join(event_types))

        if evidence is not None and evidence.correlated:
            cause = (
                CCRateLimitError("CC rate limited (stream event)", raw_event=rate_limit_raw)
                if rate_limit_rejected(rate_limit_raw)
                else self._classify_error(stderr_str, "".join(collected_text))
            )
            raise oom.attribute_error(evidence, cause)

        if timed_out:
            partial = "".join(collected_text)
            # A drop OUTRANKS the timeout, for the same reason it outranks the
            # two error branches below: the question a caller asks of the type
            # is "may I re-run this?", and once a line was dropped the answer is
            # no, whatever else also went wrong.
            #
            # An earlier revision of this comment claimed the opposite — that no
            # catch site replays a timeout, "both re-raise tuples in
            # cc/conversation.py carry CCTimeoutError". That was FALSE, and
            # false in the specific way this file keeps having to relearn: there
            # are THREE re-raise sites, not two. `_try_invoke` and
            # `_try_invoke_streaming` do carry CCTimeoutError;
            # `_run_failover_peer` (conversation.py:1114-1119) does NOT, so a
            # timeout there falls to the generic `except CCError` in
            # `_try_roster_failover` and advances to the next peer — replaying
            # the prompt with full tools after the first peer already ran its
            # own. Enumerating two of three members of a set and writing "both"
            # is how a safety claim gets shipped without being checked.
            if dropped_lines:
                raise _unreplayable_after_drop(
                    dropped_lines,
                    f"the stream then timed out after {invocation.timeout_s}s"
                    + (f" (partial: {len(partial)} chars)" if partial else ""),
                    over_limit=oversized_dropped,
                    depth_dropped=depth_dropped,
                )
            raise CCTimeoutError(
                f"Timeout after {invocation.timeout_s}s"
                + (f" (partial: {len(partial)} chars)" if partial else ""),
            )

        if result_data is not None:
            output = self._parse_result_dict(result_data, invocation, elapsed)
            output = await self._with_cost_semantics(output, invocation) if invocation.peer_segment else await self._with_cost_semantics(output)
            # () is a real report ("the runtime watched and saw no tool_use"),
            # distinct from None ("nothing watched"). A `if tools_seen:` guard
            # here would silently downgrade the former to the latter on every
            # tool-free streaming turn.
            #
            # But a DROPPED event means the watching was incomplete, and a
            # partial inventory presented as a complete one is worse than no
            # inventory: triage reads a non-None tuple as authoritative
            # (`learning/triage/summarizer.py:203` sets
            # `tool_calls_from_runtime`), so if the dropped event was the only
            # tool request, graders are told the runtime observed NO tools —
            # a false fact entering permanent learning. None is the honest
            # value, and it already means exactly this; triage then falls back
            # to extracting from the text, as it does for every non-streaming
            # turn (Codex P2, PR #1625).
            output = replace(
                output,
                tools_used=None if dropped_lines else tuple(tools_seen),
                # The last assistant stop reason on the wire outranks one the
                # result line asserted; with neither, output.stop_reason
                # (from the result) already stands.
                stop_reason=last_stop_reason or output.stop_reason,
            )
            # When CC uses extended thinking, the result field can be empty
            # but the actual response was emitted as text events during streaming
            if not output.text and collected_text:
                output = replace(output, text="".join(collected_text))
            if dropped_lines:
                # Stamp it BEFORE the branches below, so every exit of this
                # block carries it — including the rate-limit-with-text branch,
                # which RETURNS a perfectly good answer off an event stream we
                # nonetheless read incompletely. A consumer that derives an
                # inventory from the events it saw (direct_session's tool
                # telemetry, and through it the protected-path auditor) has no
                # other way to know its inventory has a hole in it.
                output = replace(output, stream_lines_dropped=dropped_lines)
            if bg_truncated:
                output = replace(output, bg_truncated=True)
                await _emit_bg_truncation_event(output.session_id)
            output = replace(output, later_turn=mark_for(result_data, saw_task))
            await report_later_turn(output.later_turn, output.session_id)
            # The two branches below both raise a RETRYABLE error, and on a
            # dropped stream neither may. `_recover_stale_resume`
            # (cc/conversation.py) reruns the prompt from scratch on an ordinary
            # CCError, and a rate-limit error additionally sends the turn to
            # roster failover — a second full-tools invocation. Either replays
            # the side effects behind the dropped line, which is exactly what
            # CCStreamTruncatedError exists to stop; before drop-and-continue an
            # over-limit line aborted the read with a bare ValueError, so these
            # shapes never reached a retry path at all. So the classification
            # still happens — the provider's own status signal is real evidence
            # and drives scheduling back-off — but the exception that LEAVES here
            # is the no-retry type, chained so the diagnosis survives.
            #
            # Only these two. The rate-limit-WITH-text branch RETURNS rather than
            # raising, so it permits no replay, and a drop that cost nothing but
            # a trace line is still an honest success.
            if output.is_error:
                stderr_hint = stderr_data.decode(errors="replace") if stderr_data else ""
                error_text = output.error_message or output.text or stderr_hint or "CC error"
                # result_data is the CLI's own result event (structured status
                # and turn count); error_text is prose, never parsed as JSON.
                err = self._classify_error(error_text + "\n" + stderr_hint, result=result_data)
                await self._notify_status_change(err)
                if dropped_lines:
                    raise _unreplayable_after_drop(
                        dropped_lines,
                        "CC reported an error result",
                        cc_session_id=err.cc_session_id,
                        over_limit=oversized_dropped,
                        depth_dropped=depth_dropped,
                    ) from err
                # Read through the result event with no line dropped or skipped:
                # every tool call the run made was seen, unless the background
                # output was cut.
                err.stream_complete = not bg_truncated and not undecodable_lines
                raise err

            # A later allowed state supersedes a rejection. A real final
            # refusal still updates health, while any valid answer is delivered.
            if await self._observe_stream_limit(
                output, rate_limit_raw, over_limit=oversized_dropped, depth_dropped=depth_dropped
            ):
                await self._fire_downgrade_callback(output)
                return output

            # A result arrived, but a dropped line left it with NO text — so the
            # dropped line WAS the answer. `_parse_result_dict` already recovers
            # an extended-thinking response from the collected text events just
            # above, which is the only benign reason a result is textless; past
            # that, empty-after-a-drop means the answer is gone.
            #
            # Both other options are wrong here. Returning it as success records
            # a phantom completion (`success = not output.is_error` in
            # cc/direct_session.py), and on the home model that calls
            # note_home_recovery() — clearing an account-wide fallback on a run
            # that produced nothing. Firing the empty-output callback instead
            # forges the silent-subscription-cap signature that cc_relay.py
            # escalates, naming a cause that is not the cause. Raise.
            # NOT gated on `expect_output`. That flag defaults False and is set
            # by 13 cognitive callers; `cc/direct_session.py` and
            # `cc/conversation.py` — the two this comment names, and the path the
            # motivating incident came from — never set it. Gating here made the
            # guard inert on exactly the callers it was written for. The harm is
            # not "the caller wanted output and got none", it is "an answer was
            # produced and we lost it", which is a failure either way.
            if dropped_lines and not output.text.strip():
                raise _unreplayable_after_drop(
                    dropped_lines,
                    "the result carried no text — the answer was almost certainly one of them",
                    over_limit=oversized_dropped,
                    depth_dropped=depth_dropped,
                )

            # Success — notify recovery if previously errored
            if self._last_was_error:
                await self._notify_status_change(None)
            await self._fire_downgrade_callback(output)
            # Silent-cap detection: reaching here means is_error=False AND no
            # effective quota refusal (both handled above) — empty text is the signal.
            if (
                invocation.expect_output
                and not output.is_error
                and not output.text.strip()
                # A dropped over-limit line is a KNOWN cause of thin output.
                # Reporting it as the unexplained-empty signature would forge a
                # silent-subscription-cap alert naming a cause that is not the
                # cause (runtime/init/cc_relay.py aggregates these).
                and not dropped_lines
            ):
                await self._fire_empty_output_callback(invocation, output)
            return output

        # A dropped line cost us the RESULT, not just a trace line. This must
        # NEVER return as success: `success = not output.is_error`
        # (cc/direct_session.py) would record a phantom completion, and on the
        # home model that path calls note_home_recovery(), CLEARING an
        # account-wide rate-limit fallback on the strength of a run that
        # produced nothing. The empty-text shape also forges the silent
        # subscription-cap signature that runtime/init/cc_relay.py turns into a
        # CRITICAL infrastructure alert — an alert naming a cause that is not
        # the cause. Before the drop-and-continue loop this case raised; keep it
        # raising, because a loud wrong answer beats a quiet false one.
        # ...UNLESS the missing result is already explained. A background run
        # SIGKILLed at the CLI's wait ceiling legitimately produces no result
        # event, and the no-result fallback below returns what it collected with
        # bg_truncated=True — a supported shape with its own truncation notice.
        # Inferring "the result line was dropped" when bg_truncated and real
        # text both say otherwise throws away a usable partial deliverable.
        # Only claim the drop ate the result when nothing else accounts for it.
        # `collected_text` is a list of raw text blocks and a whitespace-only
        # block is truthy, so testing the LIST would exempt a run whose only
        # "deliverable" is blank — which then reaches the empty-text cap
        # detector below and forges the very alert this PR is careful not to
        # forge. Join and strip: the question is whether real text survived.
        partial_text = "".join(collected_text).strip()
        if dropped_lines and result_data is None and not (bg_truncated and partial_text):
            raise _unreplayable_after_drop(
                dropped_lines,
                "NO result event arrived — the result line was almost certainly one of them",
                over_limit=oversized_dropped,
                depth_dropped=depth_dropped,
            )

        if invocation.peer_segment is not None and proc.returncode != 0:
            raise CCProcessError("Contained peer exited without a result")

        # No result event — treat collected text as response (success path)
        output = CCOutput(
            session_id="",
            result_received=False,
            text="".join(collected_text),
            model_used=str(invocation.model),
            cost_usd=0.0,
            input_tokens=0,
            output_tokens=0,
            duration_ms=elapsed,
            exit_code=proc.returncode or 0,
            model_requested=str(invocation.model),
            via_proxy=bool(invocation.anthropic_base_url),
            bg_truncated=bg_truncated,
            tools_used=None if dropped_lines else tuple(tools_seen),
            stream_lines_dropped=dropped_lines,
            stop_reason=last_stop_reason,
        )
        if bg_truncated:
            await _emit_bg_truncation_event(output.session_id)
        if await self._observe_stream_limit(
                output, rate_limit_raw, over_limit=oversized_dropped, depth_dropped=depth_dropped
            ):
            await self._fire_downgrade_callback(output)
            return output
        if self._last_was_error:
            await self._notify_status_change(None)
        await self._fire_downgrade_callback(output)
        # As with a result event, informational quota events do not explain
        # empty output. Effective refusals were already handled above.
        if (
            invocation.expect_output
            and not output.is_error
            and not output.text.strip()
            # A drop CAN reach here now: the bg-truncation exemption above lets a
            # dropped run through when real partial text survived. That is why
            # the exemption strips before testing — text that survives is text
            # this branch will find, so it cannot be empty AND dropped. An
            # earlier revision of this comment claimed drops were impossible
            # here, which the exemption had just made false.
            and not dropped_lines
        ):
            await self._fire_empty_output_callback(invocation, output)
        return output

    @staticmethod
    def _detect_downgrade(requested: CCModel, actual_model_name: str) -> bool:
        """Return True if the actual model is a lower tier than requested.

        Tier ordering: OPUS > SONNET > HAIKU.
        Unknown model name → False (fail open, never block).
        """
        actual_tier = CCModel.from_full_name(actual_model_name)
        if actual_tier is None:
            return False
        return CCInvoker._TIER_RANK.get(actual_tier, 0) < CCInvoker._TIER_RANK.get(requested, 0)

    def _parse_result_dict(
        self,
        result_data: dict,
        inv: CCInvocation,
        elapsed_ms: int,
    ) -> CCOutput:
        """Build CCOutput from a parsed result dict."""
        usage = result_data.get("usage", {})
        model_usage = result_data.get("modelUsage", {})
        # modelUsage lists EVERY model the session touched, and dict order is
        # not tier order. Taking the first key false-positived downgrade
        # detection whenever another model was listed before the main one
        # (observed 2026-07-09: {haiku, sonnet-5} on a sonnet session, where the
        # haiku row was CC's auxiliary title/topic call). CC 2.1.277 dropped
        # that auxiliary row from `-p` output (measured 2026-09-22), but the
        # dict still carries SUBAGENT models — a sonnet session that spawns a
        # haiku subagent lists both. Taking the highest tier is right for a
        # FRESH call. It is NOT right for a RESUMED one on 2.1.277+: resume
        # restores every earlier model's entry (measured 2026-09-26 across a
        # haiku -> sonnet switch), so a higher tier used earlier in the session
        # wins over this call's own model — issue #2391.
        model_name = (
            max(
                model_usage,
                key=lambda name: self._TIER_RANK.get(
                    CCModel.from_full_name(name),
                    -1,
                ),
            )
            if model_usage
            else str(inv.model)
        )
        # `cost_is_cumulative` is NOT decided here: the result carries no signal
        # for it (see _CC_CUMULATIVE_COST_SINCE), so the run paths stamp it from
        # the CC version via _with_cost_semantics.
        downgraded = self._detect_downgrade(inv.model, model_name)
        if downgraded:
            logger.warning(
                "MODEL DOWNGRADE DETECTED: requested=%s actual=%s",
                inv.model,
                model_name,
            )
        return CCOutput(
            session_id=result_data.get("session_id", ""),
            text=result_data.get("result", ""),
            model_used=model_name,
            cost_usd=result_data.get("total_cost_usd", 0.0),
            input_tokens=usage.get("input_tokens", 0),
            output_tokens=usage.get("output_tokens", 0),
            duration_ms=result_data.get("duration_ms", elapsed_ms),
            exit_code=0,
            is_error=result_data.get("is_error", False),
            model_requested=str(inv.model),
            downgraded=downgraded,
            via_proxy=bool(inv.anthropic_base_url),
            # Non-streaming prints one result line, the run's last; the
            # streaming path adds the background-task sign it alone can see.
            later_turn=mark_for(result_data, saw_task=False),
            stop_reason=_clean_stop_reason(result_data.get("stop_reason")),
        )

    def _parse_output(self, raw: str, inv: CCInvocation, elapsed_ms: int) -> CCOutput:
        """Parse JSON output from claude -p CLI.

        Looks for the last JSON line with type=result. Falls back to treating
        entire stdout as plain text if no JSON found.

        Real CLI JSON shape (verified 2026-03-08):
        {
            "type": "result", "subtype": "success", "is_error": false,
            "result": "response text",
            "session_id": "uuid",
            "total_cost_usd": 0.186,
            "duration_ms": 2426,
            "usage": {"input_tokens": 3, "output_tokens": 5, ...},
            "modelUsage": {"claude-opus-4-6": {...}},
            ...
        }
        """
        result_data = _cli_result_payload(raw)

        if result_data is not None:
            output = self._parse_result_dict(result_data, inv, elapsed_ms)
            if output.stop_reason is None:
                # The result line itself need not carry one; an assistant line
                # in the same capture may. Last observed wins (see CCOutput).
                observed = _observed_stop_reason(raw)
                if observed is not None:
                    output = replace(output, stop_reason=observed)
            return output

        # Fallback: no structured output found, treat as plain text.
        # This likely means CC's output schema changed — log for diagnosis.
        first_line = raw.strip().split("\n", 1)[0][:200] if raw.strip() else "(empty)"
        logger.warning(
            "CC output has no JSON result line — falling back to plain text. "
            "First line: %s (total %d chars)",
            first_line,
            len(raw),
        )
        return CCOutput(
            session_id="",
            text=raw.strip(),
            model_used=str(inv.model),
            cost_usd=0.0,
            input_tokens=0,
            output_tokens=0,
            duration_ms=elapsed_ms,
            exit_code=0,
            model_requested=str(inv.model),
            via_proxy=bool(inv.anthropic_base_url),
            stop_reason=_observed_stop_reason(raw),
        )
