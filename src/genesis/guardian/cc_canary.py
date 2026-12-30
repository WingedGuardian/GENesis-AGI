"""Daily auth canary for the Guardian's recovery brain.

The recovery brain (``diagnosis.DiagnosisEngine``) only runs when Genesis is
down, so a brain that cannot authenticate used to be discovered mid-outage, as
"all automated recovery failed". The Guardian's other auth check reads only
whether a token exists and how old it is, never whether it works.

Once per ``cc.canary_interval_h``, on a tick whose probe found Genesis healthy,
this makes one minimal real ``claude -p`` call through the diagnosis's OWN
credential path (``DiagnosisEngine._resolve_cc_env``) and error reader
(``diagnosis._cc_error_reason``). A failure pages once per episode with Claude
Code's own reason; the first success after that pages an all-clear. A run
that exits 0 without a recognized successful result (empty, not JSON, or some
other shape) proves nothing: it is recorded as ``unconfirmed`` with a short
fixed reason, pages like a failure and never clears one.

It also runs early, still at most once per ``_ATTEMPT_SPACING``, when something
it tests changed after its last run: the guardian's own deploy
(``deploy_state.json`` ``deployed_at``), the CC binary its last run recorded
(any symlink hop or the file it reaches, as canary-status measures it), the
synced token file, or guardian.yaml (the model). Those are the moments auth breaks, so
a post-deploy read does not wait a day for a fresh result. A time that cannot
be read, or lies in the future, counts as no change. Not watched: a host Node
upgrade, and a model or CC path set through a systemd drop-in environment
(``GUARDIAN_CC_*``) outside a guardian deploy; those wait for the interval.

State lives in ``<state_dir>/cc_canary.json``. Before a run it records the
attempt, and after the run its result. A run that never finishes (the tick was
killed) or whose result could not be saved is retried, at most once per
``_ATTEMPT_SPACING``. A page counts as delivered when it was sent or queued for
the host queue drain to replay. Never raises into the tick.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

from genesis.cc.child_env import deny_for, pin_dispatched_env
from genesis.guardian.alert.base import Alert, AlertSeverity
from genesis.guardian.config import GuardianConfig, config_file_path
from genesis.guardian.diagnosis import (
    DiagnosisEngine,
    _cc_error_reason,
    _ensure_no_mcp_config,
    _ensure_work_dir,
)
from genesis.util.atomic import atomic_write_text
from genesis.util.proc_kill import kill_process_group, reap_bounded

logger = logging.getLogger(__name__)

_STATE_FILE = "cc_canary.json"
# The synced CC token, relative to the state dir (credential_bridge writes it).
_TOKEN_FILE = Path("shared") / "guardian" / "cc_oauth_token.env"  # noqa: S105 - a path, not a token
# One tiny turn: node startup plus a single round-trip. Generous for a slow
# host, far below the tick's own timer, and bounded so a wedged CLI is reaped.
_CANARY_TIMEOUT_S = 180
_PROMPT = "Reply with the single word ok."
# Least time between two attempts whatever the interval, so a run that keeps
# being killed, or a result that keeps failing to save, cannot start a real
# call on every 30 s tick.
_ATTEMPT_SPACING = timedelta(hours=1)


def _load(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _age(state: dict, key: str, now: datetime) -> timedelta | None:
    value = state.get(key)
    if not isinstance(value, str):
        return None
    try:
        return now - datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return None


def _binary_ctimes(binary: str) -> list[float]:
    """ctimes of every symlink hop of ``binary`` and of the file it reaches.

    The same walk canary-status makes in the gateway, so a relink to an
    already-installed version counts as a change here too. Empty when the path
    cannot be read or the chain does not end within 40 hops.
    """
    try:
        times = [os.stat(binary).st_ctime]
        path = binary
        for _ in range(40):
            st = os.lstat(path)
            times.append(st.st_ctime)
            if not os.path.islink(path):
                return times
            path = os.path.join(os.path.dirname(path), os.readlink(path))
    except (OSError, ValueError):
        pass
    return []


def _changed_at(config: GuardianConfig, now: datetime, state: dict | None = None) -> datetime | None:
    """The newest time something the canary tests changed, or None.

    Reads timestamps that already exist; nothing is stored. Each source is
    skipped when unreadable (a deploy_state.json torn by a deploy in progress
    included) or in the future, so a bad read never starts a paid run.

    The binary is the one the last run recorded running (``cc_binary``), so the
    re-run and canary-status measure the same file: every symlink hop and its
    target, and a recorded identity that no longer matches counts as a change
    now. A result from before the canary recorded its binary falls back to
    resolving ``cc.path`` on this process's PATH.
    """
    times: list[datetime] = []
    try:
        data = json.loads((config.state_path / "deploy_state.json").read_text())
        deployed = datetime.fromisoformat(data["deployed_at"])
        if deployed.tzinfo is not None:
            times.append(deployed)
    except (OSError, ValueError, TypeError, KeyError):
        pass
    paths = [config.state_path / _TOKEN_FILE, config_file_path()]
    recorded = (state or {}).get("cc_binary")
    if isinstance(recorded, str) and os.path.isabs(recorded):
        for ctime in _binary_ctimes(recorded):
            with contextlib.suppress(ValueError, OverflowError, OSError):
                times.append(datetime.fromtimestamp(ctime, UTC))
        ran = (state or {}).get("cc_binary_id")
        if isinstance(ran, list) and _binary_id(recorded) != ran:
            times.append(now)  # the path now reaches another file
    else:
        # No recorded binary (an older result, or a run whose binary did not
        # resolve): the lookup the exec does, walked hop by hop like a recorded
        # one, so repairing it with a link to an installed version counts too.
        binary = shutil.which(os.path.expanduser(config.cc.path))
        if binary:
            for ctime in _binary_ctimes(os.path.abspath(binary)):
                with contextlib.suppress(ValueError, OverflowError, OSError):
                    times.append(datetime.fromtimestamp(ctime, UTC))
    # A removed file leaves no ctime to compare, so a token present at the last
    # run and gone now is a change now, as canary-status already reads it.
    if (state or {}).get("cc_token_present") is True and not (config.state_path / _TOKEN_FILE).is_file():
        times.append(now)
    for path in paths:
        with contextlib.suppress(OSError, ValueError, OverflowError):
            times.append(datetime.fromtimestamp(path.stat().st_ctime, UTC))
    return max((t for t in times if t <= now), default=None)


def _due(state: dict, interval_h: int, now: datetime, changed_at: datetime | None = None) -> bool:
    # A time "in the future" means the clock went backwards: treat it as old
    # rather than stay silent until the clock catches up.
    attempt = _age(state, "attempt_at", now)
    if attempt is not None and timedelta(0) <= attempt < _ATTEMPT_SPACING:
        return False
    age = _age(state, "last_run_at", now)
    if age is None or age < timedelta(0) or age >= timedelta(hours=max(1, interval_h)):
        return True
    # Early only when something changed after the last run, and never sooner than
    # _ATTEMPT_SPACING after it: a completed run leaves no attempt_at behind, so
    # this bound is what keeps a run of changes to one paid call an hour.
    return changed_at is not None and age >= _ATTEMPT_SPACING and changed_at > now - age


def _unconfirmed_reason(out: str, envelope: object) -> str | None:
    """Why a zero-exit run's stdout does not confirm success, or None when it does.

    A fixed phrase, never the output itself, so a page cannot carry whatever
    the CLI printed.
    """
    if not out.strip():
        return "empty output"
    if envelope is None:
        return "invalid JSON"
    if (
        not isinstance(envelope, dict)
        or envelope.get("type") != "result"
        or envelope.get("is_error") is not False
    ):
        return "unrecognized result"
    return None


def _binary_id(binary: str | None) -> list | None:
    """[resolved path, device, inode] of the file a path runs, or None.

    canary-status compares it with the same path's identity now: a symlinked
    directory anywhere in the path, or a version directory swapped by rename,
    changes the file the path reaches without moving any ctime the gateway walks.
    """
    if not binary:
        return None
    try:
        st = os.stat(binary)
        return [os.path.realpath(binary), st.st_dev, st.st_ino]
    except OSError:
        return None


async def _run_once(config: GuardianConfig, engine: DiagnosisEngine) -> tuple[str, str, str | None]:
    """(status, reason, binary) for one minimal real call through the diagnosis's credentials.

    status is "ok", "failed" or "unconfirmed". binary is the executable the call
    resolved to, through the same PATH the subprocess gets, or None when it does
    not resolve: canary-status measures this file, not whatever `claude` the
    gateway's own PATH finds.
    """
    cc_path = str(Path(config.cc.path).expanduser())
    work_dir = _ensure_work_dir(Path(config.cc.work_dir).expanduser())
    # The configured model, as the diagnosis runs: an entitlement that covers the
    # default model but not this one must fail here, not mid-outage.
    cmd = [cc_path, "-p", "--model", config.cc.model, "--output-format", "json", "--max-turns", "1"]
    env = await engine._resolve_cc_env(cc_path)
    child_env = pin_dispatched_env(dict(env or os.environ))
    # The diagnosis's own deny (no fork subagents, no tool that schedules a
    # later turn), derived from the pins above so the command line and the env
    # come from one read of the lever (#5948), as one comma-joined value. The
    # flag is variadic, so an option must follow it, never the prompt.
    cmd += ["--disallowedTools", ",".join(deny_for(child_env))]
    # The diagnosis's own empty MCP config, created here when no diagnosis has
    # run yet, so the canary never starts the host's configured MCP servers.
    cmd += ["--mcp-config", _ensure_no_mcp_config(work_dir), "--strict-mcp-config"]
    cmd.append(_PROMPT)
    binary = shutil.which(cc_path, path=child_env.get("PATH", os.defpath))
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=str(work_dir),
        env=child_env,
        start_new_session=True,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=_CANARY_TIMEOUT_S)
    except TimeoutError:
        kill_process_group(proc)
        await reap_bounded(proc)
        return "failed", f"timed out after {_CANARY_TIMEOUT_S}s", binary
    except asyncio.CancelledError:
        kill_process_group(proc)
        await reap_bounded(proc)
        raise
    out = stdout.decode("utf-8", errors="replace")
    try:
        envelope = json.loads(out)
    except (json.JSONDecodeError, ValueError):
        envelope = None
    failed = proc.returncode != 0 or (isinstance(envelope, dict) and envelope.get("is_error"))
    if failed:
        return "failed", f"exit {proc.returncode}: " + _cc_error_reason(
            out,
            stderr.decode("utf-8", errors="replace"),
        ), binary
    unconfirmed = _unconfirmed_reason(out, envelope)
    if unconfirmed:
        return "unconfirmed", f"exit 0 with {unconfirmed}", binary
    return "ok", "ok", binary


async def maybe_run_cc_canary(
    config: GuardianConfig,
    engine: DiagnosisEngine,
    dispatcher,
    *,
    now: datetime | None = None,
) -> None:
    """Run the canary when it is due; page on a failure episode and its end."""
    if not (config.cc.enabled and config.cc.canary_enabled):
        return
    now = now or datetime.now(UTC)
    path = config.state_path / _STATE_FILE
    state = _load(path)
    if not _due(state, config.cc.canary_interval_h, now, _changed_at(config, now, state)):
        return
    # The state file is what rate-limits the canary. If it cannot be written,
    # every 30 s tick would be "due" and run (and page) again, so do not run.
    try:
        atomic_write_text(path, json.dumps({**state, "attempt_at": now.isoformat()}, indent=2))
    except OSError:
        logger.warning("cannot write %s; skipping the auth canary this tick", path, exc_info=True)
        return
    # Whether the synced token existed when this run was made: canary-status reads
    # a token removed since a passing run as a change, so the pass stops counting.
    token_present = (config.state_path / _TOKEN_FILE).is_file()
    try:
        status, reason, binary = await _run_once(config, engine)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # spawn failure, missing binary, unwritable work dir
        status, reason, binary = "failed", f"{type(exc).__name__}: {exc}"[:300], None

    ok = status == "ok"
    was_alerted = bool(state.get("alerted"))
    new_state = {
        "last_run_at": now.isoformat(),
        "ok": ok,
        "status": status,
        "reason": reason,
        "alerted": was_alerted,
        # What this run used, so canary-status measures these and not whatever the
        # gateway's own PATH finds (#5278).
        "cc_binary": binary,
        "cc_binary_id": _binary_id(binary),
        "cc_token_present": token_present,
    }
    if ok:
        logger.info("Guardian recovery-brain auth canary: ok")
        if was_alerted:
            sent = await dispatcher.send_or_queue(
                Alert(
                    severity=AlertSeverity.INFO,
                    title="Guardian recovery brain can authenticate again",
                    body="The daily auth canary succeeded; the Guardian can diagnose an outage again.",
                )
            )
            new_state["alerted"] = not sent
    else:
        logger.error("Guardian recovery-brain auth canary %s: %s", status.upper(), reason)
        if status == "unconfirmed":
            detail = (
                "The daily auth canary could not confirm that the Guardian can diagnose "
                "or repair Genesis if it goes down.\n"
                f"No usable result from Claude Code: {reason}"
            )
        else:
            detail = (
                "The daily auth canary failed, so if Genesis goes down the Guardian "
                "cannot diagnose or repair it, only page.\n"
                f"Claude Code said: {reason}"
            )
        if not was_alerted:
            sent = await dispatcher.send_or_queue(
                Alert(
                    severity=AlertSeverity.WARNING,
                    title="Guardian recovery brain cannot authenticate",
                    body=detail,
                )
            )
            new_state["alerted"] = bool(sent)
    try:
        atomic_write_text(path, json.dumps(new_state, indent=2))
    except OSError:
        logger.warning("could not write %s", path, exc_info=True)
