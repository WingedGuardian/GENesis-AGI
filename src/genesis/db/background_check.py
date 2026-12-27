"""Start the out-of-process database check after a boot that skipped it.

A boot after a clean stop (``genesis.db.clean_stop``) serves without waiting on
the whole-database check. Once bootstrap is done, this starts that check as
its own transient systemd service, ``genesis-db-integrity-check``, running
``scripts/db_integrity_check.sh``: the integrity CLI with
``--quarantine-on-failure``, then the shared contain step (stop the server and
the bridge) when it quarantined, as backup.sh does every 6 h.

Out of process, so the check survives a server restart and the contain step's
``systemctl stop genesis-server`` cannot kill it. The fixed unit name means one
check at a time: when one is still running (started by an earlier boot), none
is started. A failed launch is logged and alerted; the server keeps serving.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

UNIT = "genesis-db-integrity-check"
_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "db_integrity_check.sh"
_TIMEOUT_S = 30


def _env() -> dict[str, str]:
    env = os.environ.copy()
    uid = os.getuid()
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")
    return env


def _running(env: dict[str, str]) -> bool:
    r = subprocess.run(
        ["systemctl", "--user", "is-active", f"{UNIT}.service"],
        capture_output=True,
        text=True,
        timeout=_TIMEOUT_S,
        env=env,
    )
    return r.stdout.strip() in ("active", "activating", "reloading")


def argv(db_path: str | Path) -> list[str]:
    """The systemd-run command line. GENESIS_HOME and SQLITE_TMPDIR go over
    when set (the unit gets the user manager's environment, not this process's;
    the server unit sets SQLITE_TMPDIR so SQLite's spill files avoid TMPDIR)."""
    cmd = ["systemd-run", "--user", f"--unit={UNIT}", "--collect", "--quiet"]
    for name in ("GENESIS_HOME", "SQLITE_TMPDIR"):
        value = os.environ.get(name)
        if value:
            cmd.append(f"--setenv={name}={value}")
    cmd += ["--", "/bin/bash", str(_SCRIPT), sys.executable, str(db_path)]
    return cmd


def start(db_path: str | Path) -> bool:
    """Start the check unit unless one runs. True when one runs now. Never raises."""
    env = _env()
    try:
        if _running(env):
            logger.info("The database check from an earlier boot is still running (%s)", UNIT)
            return True
        r = subprocess.run(
            argv(db_path), capture_output=True, text=True, timeout=_TIMEOUT_S, env=env
        )
        if r.returncode == 0:
            logger.info("Started the background database check (%s)", UNIT)
            return True
        why = (r.stderr or r.stdout).strip()[:300] or f"exit {r.returncode}"
    except (OSError, subprocess.SubprocessError) as exc:
        why = str(exc)[:300]
    logger.warning("Could not start the background database check: %s", why)
    _alert(why)
    return False


def _alert(why: str) -> None:
    try:
        from genesis.env import alert_queue_root
        from genesis.guardian.alert import queue as alert_queue

        alert_queue.enqueue_alert(
            alert_queue_root(),
            severity="warning",
            source="genesis-server",
            title="Background database check did not start",
            body=(
                "genesis-server restarted after a clean stop and skipped its startup "
                f"database check, but the background check could not be started: {why}. "
                "The server keeps serving; backup.sh's check (every 6 h, when its timer "
                "is on) still covers the database."
            ),
            dedupe_key="genesis-server:db-background-check-launch",
        )
    except Exception:
        logger.debug("Could not queue the launch-failure alert", exc_info=True)
