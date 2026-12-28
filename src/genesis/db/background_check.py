"""Start the out-of-process database check after a boot that skipped it.

A boot after a clean stop (``genesis.db.clean_stop``) serves without waiting on
the whole-database check. Once bootstrap is done, this starts that check as
its own transient systemd service, ``genesis-db-integrity-check``, running
``scripts/db_integrity_check.sh``: the integrity CLI with
``--quarantine-on-failure``, then the shared contain step (stop the server and
the bridge) when it quarantined, as backup.sh does every 6 h.

Out of process, so the check survives a server restart and the contain step's
``systemctl stop genesis-server`` cannot kill it. The fixed unit name means one
check at a time. The unit's description names the database it checks (an
absolute path): when a check of the same database is still running (started
by an earlier boot), none is started; when the running one checks another
database, none is started and that is alerted. A failed launch is logged and
alerted; the server keeps serving.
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


def _description(db_path: Path) -> str:
    return f"Genesis database integrity check: {db_path}"


def _unit_status(env: dict[str, str]) -> tuple[bool, str]:
    """(running, description) of the check unit. The description names the
    database a running check covers (``argv`` sets it)."""
    r = subprocess.run(
        [
            "systemctl",
            "--user",
            "show",
            f"{UNIT}.service",
            "-p",
            "ActiveState",
            "-p",
            "Description",
        ],
        capture_output=True,
        text=True,
        timeout=_TIMEOUT_S,
        env=env,
    )
    props = dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)
    running = props.get("ActiveState", "").strip() in ("active", "activating", "reloading")
    return running, props.get("Description", "").strip()


def _absolute(value: str) -> str:
    """Absolute, but not normalised: ``os.path.abspath`` would drop ``x/..``
    lexically, while the server's own lookups let the kernel resolve it through
    a symlinked ``x``, which can name another directory."""
    return os.path.join(os.getcwd(), os.path.expanduser(value))


def _server_locations() -> list[tuple[str, str]]:
    """What the unit must resolve exactly as this server does, as absolute
    values: the unit gets the user manager's environment, not this process's.
    GENESIS_HOME and SQLITE_TMPDIR when set (the server unit sets
    SQLITE_TMPDIR so SQLite's spill files avoid TMPDIR); the alert queue this
    server drains (scripts/lib/alert_queue.sh otherwise uses $HOME/.genesis);
    and the secrets file this server's resolver picks (the critical alert's bot)."""
    out = [
        (name, _absolute(value))
        for name in ("GENESIS_HOME", "SQLITE_TMPDIR")
        if (value := os.environ.get(name))
    ]
    try:
        from genesis.env import alert_queue_root, secrets_path

        out.append(("GENESIS_ALERT_QUEUE_ROOT", _absolute(str(alert_queue_root()))))
        out.append(("SECRETS_PATH", _absolute(str(secrets_path()))))
    except Exception:
        logger.warning(
            "Could not resolve the alert queue or secrets file for the check unit", exc_info=True
        )
    return out


def _escaped(value: str) -> str:
    """The service manager expands ``${VAR}`` and ``$$`` in a service's command
    arguments (systemd-run --expand-environment, on by default; that option
    exists only from systemd 254), so a literal ``$`` goes over as ``$$``
    (man systemd-run). --setenv values and the description are not expanded."""
    return value.replace("$", "$$")


def argv(db_path: str | Path) -> list[str]:
    """The systemd-run command line. The unit runs in this process's working
    directory (``--same-dir``) and gets the server's locations as absolute
    values (``_server_locations``), so nothing it reads resolves differently.
    Its last argument is the database's ``<st_dev>:<st_ino>``: the check
    reports a verdict only on that file, whatever the path names by then.
    Raises OSError when the database cannot be stat'd."""
    db = Path(db_path).resolve()
    st = os.stat(db)
    cmd = [
        "systemd-run",
        "--user",
        f"--unit={UNIT}",
        "--collect",
        "--quiet",
        "--same-dir",
        f"--description={_description(db)}",
    ]
    cmd += [f"--setenv={name}={value}" for name, value in _server_locations()]
    unit_argv = ["/bin/bash", str(_SCRIPT), sys.executable, str(db), f"{st.st_dev}:{st.st_ino}"]
    cmd += ["--", *(_escaped(a) for a in unit_argv)]
    return cmd


def start(db_path: str | Path) -> bool:
    """Start the check unit unless one runs. True when a check of *db_path*
    runs now; False when none could be started, or when the running one checks
    another database (alerted). Never raises."""
    env = _env()
    try:
        running, description = _unit_status(env)
        if running:
            if description == _description(Path(db_path).resolve()):
                logger.info(
                    "The database check from an earlier boot is still running (%s)",
                    UNIT,
                )
                return True
            why = f"a check of another database is still running ({description})"
            logger.warning("Not starting the background database check: %s", why)
            _alert(why)
            return False
        cmd = argv(db_path)
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=_TIMEOUT_S, env=env)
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
