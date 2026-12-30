"""Is codebase-memory-mcp registered but not set up? — ONE answer, two readers.

``codebase-memory-mcp`` is registered on every install (the checkout's
``.mcp.json`` and the user-scope ``~/.claude.json``), and its launcher
(``.claude/mcp/run-codebase-memory``) refuses until an operator has run the
managed ``configure`` and ``enable`` steps by hand
(docs/reference/codebase-managed.md). Nothing automates that on purpose:
configure needs an already obtained, digest-pinned binary and never downloads.
So an install that never did it shows the server as "failed to connect" in
every session, with nothing saying why.

Two readers ask the same question and must not drift:

* the infrastructure-profile collector (``collectors/codebase_mcp_facts.py``),
  whose facts feed the ``codebase_mcp_registered_unconfigured`` posture rule in
  ``awareness/loop.py``;
* ``scripts/lib/cbm_setup_notice.sh``, which bootstrap.sh, install.sh and
  update.sh call to print one actionable line (``python -m`` this module).

Both read the facts through :func:`read_facts` and judge them with
:func:`needs_setup`. Stdlib only, so the scripts can run it from a checkout
without the runtime's dependency graph.

Nothing the managed tool already decides is re-derived here. Once a settings
file exists, its validity, its configured kill-switch path and the query unit's
state all come from ``scripts/codebase_managed.py status`` — the tool's own
validation, and its own normalized user-manager environment. Only when no
settings file exists is the kill switch resolved by the default resolver
(``scripts/lib/cbm_disable_file.sh``), the one the installers and indexer use.

The verdict is tri-state on purpose. ``True`` = registered, not opted out, and
not working (the managed settings file is missing or invalid, or the query unit
is not persistently enabled). ``False`` = nothing to say (not registered, opted
out with the kill-switch file, or configured and enabled). ``None`` = the
question could not be answered, which must read neither as fine nor as an alert.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

from genesis.util.systemd import systemctl_env

SERVER = "codebase-memory-mcp"
UNIT = "genesis-cbm-query.service"
RUNNER_UNIT = "genesis-code-intel.service"
SLUG = "codebase_mcp_registered_unconfigured"
DOC = "docs/reference/codebase-managed.md"
DOC_SECTION = "If you see the 'registered but unconfigured' alert"
_TIMEOUT = 10.0
# `status` bounds each of its own systemctl calls at 30s; this is the outer bound.
_STATUS_TIMEOUT = 90.0
_MAX_JSON_BYTES = 16 * 1024 * 1024


class Unanswerable(RuntimeError):
    """A probe that exists could not be completed — not an answer to record."""


def managed_config_path(home: Path) -> Path:
    """The settings path the managed launcher reads (codebase_managed.py main)."""
    return home / ".genesis" / "config" / "codebase-managed.json"


def _reject_constant(name: str) -> None:
    raise ValueError(f"non-standard JSON constant {name}")


def _servers(path: Path) -> dict:
    """The mcpServers mapping of one registration file; {} when it is absent.

    Opened non-blocking and checked with fstat before any read, so a FIFO (or
    any non-regular file) at the path is refused instead of hanging the refresh
    — the same "not a regular file" rule setup_claude_config.py applies to
    .mcp.json. Unreadable or unparseable means "could not check", never "not
    registered".
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise Unanswerable(f"cannot open {path.name}: {exc}") from exc
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Unanswerable(f"{path.name} is not a regular file")
        payload = stream.read(_MAX_JSON_BYTES + 1)
    if len(payload) > _MAX_JSON_BYTES:
        raise Unanswerable(f"{path.name} is too large to check")
    try:
        # Read as scripts/setup_claude_config.py reads these files: strict UTF-8
        # (no BOM or UTF-16 sniffing) and JSON.parse's rejection of NaN/Infinity.
        text = payload.decode("utf-8")
        servers = json.loads(text, parse_constant=_reject_constant).get("mcpServers")
    except (ValueError, AttributeError, RecursionError) as exc:
        raise Unanswerable(f"{path.name} is not a JSON object: {exc}") from exc
    return servers if isinstance(servers, dict) else {}


def registrations(repo_root: Path, home: Path) -> dict[str, bool | None]:
    """Where the server is registered: the checkout (.mcp.json) and user scope
    (~/.claude.json, written by scripts/lib/mcp_register.sh).

    Only a truthy entry counts, as mcp_register.sh treats it: ``null`` is not a
    registration. When one scope registers the server, an unreadable other
    scope cannot change the answer, so it is recorded as unknown (None); only
    when no readable scope registers it is the question unanswerable.
    """
    where: dict[str, bool | None] = {}
    unreadable: Unanswerable | None = None
    for scope, path in (("project", repo_root / ".mcp.json"), ("user", home / ".claude.json")):
        try:
            where[scope] = bool(_servers(path).get(SERVER))
        except Unanswerable as exc:
            where[scope], unreadable = None, exc
    if unreadable is not None and not any(where.values()):
        raise unreadable
    return where


def disable_file(repo_root: Path) -> str | None:
    """The DEFAULT kill-switch path, resolved by the ONE shell resolver the
    installers and indexer use (scripts/lib/cbm_disable_file.sh). None = the
    resolver reports no absolute path can be produced (or is missing), which is
    a standing property of this environment, not a transient failure.

    Returned as the raw string the shell consumers see: the output is read as
    bytes (no newline translation, so a CR survives) and only trailing newlines
    are removed, exactly what their ``$(...)`` removes."""
    lib = repo_root / "scripts" / "lib" / "cbm_disable_file.sh"
    bash = shutil.which("bash")
    if bash is None or not lib.is_file():
        return None
    try:
        proc = subprocess.run(
            [bash, "-c", '. "$1" && genesis_cbm_disable_file', "_", str(lib)],
            capture_output=True,
            timeout=_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise Unanswerable(f"kill-switch resolver failed: {exc}") from exc
    value = os.fsdecode(proc.stdout.rstrip(b"\n"))
    if proc.returncode != 0 or not value.startswith("/"):
        return None
    return value


def managed_status(repo_root: Path, config: Path) -> dict:
    """``codebase_managed.py status`` for the launcher's settings path, run
    isolated with this interpreter (the checkout's venv: the bash helper passes
    it, and the server runs under it). Its failure is "could not check"."""
    script = repo_root / "scripts" / "codebase_managed.py"
    try:
        proc = subprocess.run(
            [sys.executable, "-I", str(script), "--config", str(config), "status"],
            capture_output=True,
            text=True,
            timeout=_STATUS_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise Unanswerable(f"managed status failed: {exc}") from exc
    if proc.returncode != 0:
        raise Unanswerable(f"managed status exited {proc.returncode}")
    try:
        value = json.loads(proc.stdout)
    except ValueError as exc:
        raise Unanswerable(f"managed status printed no JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise Unanswerable("managed status printed no JSON object")
    # The contract of codebase_managed.py `status` (it always prints these four).
    # A renamed or retyped key must read as "could not check", never as a valid,
    # configured install.
    missing = {"settings", "settings_error", "service", "manager_error"} - value.keys()
    if missing:
        raise Unanswerable(f"managed status lacks {', '.join(sorted(missing))}")
    if not isinstance(value["settings_error"], (str, type(None))):
        raise Unanswerable("managed status settings_error is not a string or null")
    for key in ("settings", "service"):
        if not isinstance(value[key], (dict, type(None))):
            raise Unanswerable(f"managed status {key} is not an object or null")
    return value


def sentinel_armed(raw: str) -> bool:
    """The launcher's predicate, verbatim (scripts/lib/codebase_managed_unit.py
    ``sentinel_armed``; a test holds the two equal). Anything at the path, a
    dangling parent link, or an unprobeable path all count as opted out."""
    try:
        os.lstat(raw)
    except FileNotFoundError:
        return any(os.path.lexists(p) and not os.path.exists(p) for p in Path(raw).parents)
    except OSError:
        return True
    return True


def _opt_out(facts: dict, sentinel: str | None) -> None:
    # The raw string, never a Path: Path() folds a trailing slash or "//", and
    # the launcher judges the string it was given.
    facts["disable_file"] = sentinel
    try:
        facts["disabled"] = sentinel_armed(sentinel) if sentinel is not None else None
    except ValueError as exc:  # an embedded NUL: no such path can be probed
        raise Unanswerable(f"kill-switch path cannot be probed: {exc}") from exc


def read_facts(repo_root: Path, home: Path, *, strict_manager: bool = False) -> dict:
    """The facts both readers judge. Raises Unanswerable when one cannot be read.

    Ordered so each answer is reached with the fewest probes: unregistered stops
    first; a missing settings file needs only the default kill switch; an armed
    kill switch stops before any unit state is consulted. ``strict_manager``:
    raise when status could not reach the user manager (the collector, which
    must not hash a guess) instead of recording the unit state as unknown.
    """
    where = registrations(repo_root, home)
    config = managed_config_path(home)
    facts: dict = {
        "registered": bool(where["project"] or where["user"]),
        "registered_project": where["project"],
        "registered_user": where["user"],
        "config_path": str(config),
        "unit": UNIT,
    }
    if not facts["registered"]:
        return facts
    facts["config_present"] = os.path.lexists(config)
    if not facts["config_present"]:
        _opt_out(facts, disable_file(repo_root))
        return facts

    status = managed_status(repo_root, config)
    settings = status["settings"] or {}
    configured = settings.get("sentinel")
    if isinstance(configured, str) and configured.startswith("/"):
        _opt_out(facts, configured)  # what the launcher enforces, as it reads it
    else:
        _opt_out(facts, disable_file(repo_root))
    if facts["disabled"] is True:
        return facts
    facts["settings_error"] = status["settings_error"]
    facts["config_valid"] = facts["settings_error"] is None
    if not facts["config_valid"]:
        return facts

    service = status["service"]
    if service is None:
        if strict_manager:
            raise Unanswerable(f"managed status: {status.get('manager_error')}")
        facts["unit_file_state"] = None
        return facts
    load, unit_file = service.get("LoadState"), service.get("UnitFileState")
    if load == "not-found":
        facts["unit_file_state"] = "not-found"
    elif isinstance(load, str) and isinstance(unit_file, str) and unit_file:
        facts["unit_file_state"] = unit_file
    else:
        # The manager answered, but not with a unit state: not "unknown".
        raise Unanswerable("managed status reported no unit state")
    return facts


def needs_setup(facts: dict) -> bool | None:
    """True = alert; False = nothing to say; None = could not tell."""
    if facts.get("registered") is not True:
        return False
    disabled = facts.get("disabled")
    if disabled is True:
        return False
    if disabled is not False:
        return None  # cannot tell whether the owner opted out
    config = facts.get("config_present")
    if config is False:
        return True
    if config is not True:
        return None
    valid = facts.get("config_valid")
    if valid is False:
        return True
    if valid is not True:
        return None
    state = facts.get("unit_file_state")
    if not isinstance(state, str):
        return None  # no unit manager to ask
    return state != "enabled"


def missing_parts(facts: dict) -> list[str]:
    """What exactly is not set up, in words."""
    parts = []
    if facts.get("config_present") is False:
        parts.append(f"the managed settings file {facts.get('config_path')} is missing")
    elif facts.get("config_valid") is False:
        parts.append(
            f"the managed settings file {facts.get('config_path')} is invalid "
            f"({facts.get('settings_error')})"
        )
    state = facts.get("unit_file_state")
    if isinstance(state, str) and state != "enabled":
        parts.append(f"{facts.get('unit', UNIT)} is not enabled (state: {state})")
    return parts


def notice(facts: dict) -> str:
    """The one line the installers print. Empty when there is nothing to say."""
    verdict = needs_setup(facts)
    if verdict is True:
        return (
            f"Codebase: NOT SET UP — {SERVER} is registered but "
            f"{' and '.join(missing_parts(facts))}, so every session shows it as "
            f'failed to connect. Fix: {DOC}, section "{DOC_SECTION}" '
            f"(configure, then enable). Not wanted? Create {facts.get('disable_file')}"
        )
    if verdict is None and facts.get("registered") is True:
        return (
            "Codebase: setup state could not be checked; run "
            ".venv/bin/python -I scripts/codebase_managed.py status"
        )
    if facts.get("registered") is True and facts.get("disabled") is False:
        return "Codebase: OK (configured and enabled)"
    return ""


def runner_sandbox_notice() -> str:
    """Report an observed namespace failure or a missing invocation to check."""
    env = systemctl_env()
    try:
        unit = subprocess.run(
            ["/usr/bin/systemctl", "--user", "show", RUNNER_UNIT, "--no-ask-password",
             "--property=LoadState,ProtectSystem,InvocationID"],
            capture_output=True, text=True, env=env, timeout=3, check=True,
        )
        properties = dict(line.split("=", 1) for line in unit.stdout.splitlines() if "=" in line)
        invocation = properties.get("InvocationID", "")
        if properties.get("LoadState") != "loaded" or properties.get("ProtectSystem") != "strict":
            return ""
        if not re.fullmatch(r"[0-9a-f]{32}", invocation) or invocation == "0" * 32:
            return "Indexing runner: filesystem sandbox unverified (no usable invocation ID)"
        # systemd 255 journalctl uses exit 1 for a grep with no matches. Filter
        # by the observed invocation and executor so ordinary runner output or
        # a warning from an earlier tick cannot trigger this diagnostic. The
        # user-unit filter also works with volatile journals the caller can read.
        pattern = rf"^{re.escape(RUNNER_UNIT)}: Failed to set up user namespacing for unprivileged user, ignoring:"
        journal = subprocess.run(
            ["/usr/bin/journalctl", "--boot", "--no-pager", "--quiet",
             "--output=cat", "--lines=1", f"--user-unit={RUNNER_UNIT}", f"--grep={pattern}",
             "CODE_FUNC=exec_invoke", f"_SYSTEMD_INVOCATION_ID={invocation}"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env, timeout=5, check=False,
        )
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return ""
    if journal.returncode == 0:
        return (
            "Indexing runner: filesystem sandbox may be ineffective "
            "(systemd user namespace setup failed for the observed run)"
        )
    return ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m genesis.infra_profile.codebase_mcp")
    parser.add_argument("--repo", required=True, help="the checkout whose .mcp.json to read")
    args = parser.parse_args(argv)
    try:
        # Not strict: a printed line hashes nothing, so an unreachable manager is
        # simply "unknown" — a missing or invalid settings file still decides it.
        facts = read_facts(Path(args.repo), Path.home())
    except Unanswerable as exc:
        line = (
            f"Codebase: setup state could not be checked ({exc}); run "
            ".venv/bin/python -I scripts/codebase_managed.py status"
        )
    else:
        line = notice(facts)
    if line:
        print(line)
    sandbox = runner_sandbox_notice()
    if sandbox:
        print(sandbox)
    return 0


if __name__ == "__main__":
    sys.exit(main())
