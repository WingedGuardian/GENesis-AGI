"""Clean-stop record: lets a restart after a clean server stop skip the boot DB check.

The server's startup integrity check reads the whole database before it serves
(7 s to 44 min on one install, depending on cache and disk load). After a
clean stop the database was last written by a process that closed it cleanly,
so the check moves off the boot path into a background unit
(``scripts/db_integrity_check.sh``). Any other stop still blocks on it.

``record`` runs once, in ``genesis serve``'s process, after its event loop has
finished and the runtime closed the database, inside the server's process lock,
so the record exists before any next server can start. ``consume`` runs at the
next boot: it reads the record, removes it, and accepts it only when every
binding holds:

- the same database file (path, device and inode),
- the same machine boot and the same container (kernel boot id, and the start
  time of the container's pid 1): a power loss or a reboot never skips,
- written from the genesis-server unit (its cgroup), never from the bridge, a
  terminal host or a bare ``genesis serve`` started outside systemd,
- at most ``MAX_AGE_S`` old, so a record left behind by older code that never
  consumed it cannot let a later boot skip,
- no contain step holding the quarantine lock (``QUARANTINE_LOCK``), in either
  ``record`` or ``consume``.

Anything else, including an unreadable record or a failed removal, means the
boot checks as before. Standard library only.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import time
from pathlib import Path

logger = logging.getLogger(__name__)

FILENAME = "db_clean_stop.json"
SERVER_UNIT = "genesis-server.service"
# Covers a stop, an update.sh run and a start; longer and the next boot checks.
MAX_AGE_S = 2 * 3600
# What the bindings are read from (module constants, so tests can point them
# at synthetic files).
_BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")
_INIT_STAT_PATH = Path("/proc/1/stat")
_CGROUP_PATH = Path("/proc/self/cgroup")


def path() -> Path:
    home = os.environ.get("GENESIS_HOME")
    return (Path(home).expanduser() if home else Path.home() / ".genesis") / FILENAME


def _boot_id() -> str:
    try:
        return _BOOT_ID_PATH.read_text().strip()
    except (OSError, ValueError):
        return ""


def _init_start() -> str:
    """Start time of pid 1 (field 22 of /proc/1/stat): changes when the container restarts."""
    try:
        stat = _INIT_STAT_PATH.read_text()
    except (OSError, ValueError):
        return ""
    # The process name (field 2) is parenthesised and may hold spaces.
    fields = stat.rsplit(")", 1)[-1].split()
    return fields[19] if len(fields) > 19 else ""


def own_unit() -> str:
    """The systemd unit this process runs in, from its cgroup, or ""."""
    try:
        lines = _CGROUP_PATH.read_text().splitlines()
    except (OSError, ValueError):
        return ""
    for line in lines:
        name = line.rsplit("/", 1)[-1]
        if name.endswith((".service", ".scope")):
            return name
    return ""


def _identity(db_path: Path) -> dict[str, object]:
    st = db_path.stat()
    return {
        "db_path": str(db_path.resolve()),
        "st_dev": st.st_dev,
        "st_ino": st.st_ino,
        "boot_id": _boot_id(),
        "init_start": _init_start(),
    }


# genesis.db.integrity's quarantine mutation lock. The contain step for
# corruption it could not mark (scripts/lib/db_contain.sh) holds it exclusively
# across the server stop and this record's removal, so while it is held no
# record is written or accepted: a restart racing that step checks first.
QUARANTINE_LOCK = "db_quarantine.lock"


def _quarantine_lock_held() -> str:
    """Empty when nothing holds the quarantine lock, else why. A lock that exists
    but cannot be opened or tested counts as held (no skip on doubt)."""
    lock = path().parent / QUARANTINE_LOCK
    try:
        fd = os.open(lock, os.O_RDONLY)
    except FileNotFoundError:
        return ""
    except OSError as exc:
        return f"the quarantine lock could not be opened ({exc})"
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return "a database contain step or quarantine change holds the quarantine lock"
    except OSError as exc:
        return f"the quarantine lock could not be tested ({exc})"
    finally:
        os.close(fd)
    return ""


def record(db_path: str | Path) -> bool:
    """Write the record for *db_path*. Only from the genesis-server unit; never raises."""
    unit = own_unit()
    if unit != SERVER_UNIT:
        logger.info("No clean-stop record: this process runs in %r, not %s", unit, SERVER_UNIT)
        return False
    held = _quarantine_lock_held()
    if held:
        logger.warning("No clean-stop record: %s; the next boot checks", held)
        return False
    try:
        body = {
            **_identity(Path(db_path)),
            "unit": unit,
            "invocation_id": os.environ.get("INVOCATION_ID", ""),
            "pid": os.getpid(),
            "closed_at": time.time(),
        }
        from genesis.util.atomic import atomic_write_text

        atomic_write_text(path(), json.dumps(body))
    except Exception:
        logger.warning("Could not write the clean-stop record; the next boot checks", exc_info=True)
        return False
    logger.info("Clean-stop record written: the next boot may skip its database check")
    return True


def consume(db_path: str | Path) -> tuple[bool, str]:
    """(valid, why) for the record at boot. The record is removed either way."""
    target = path()
    held = _quarantine_lock_held()
    if held:
        with contextlib.suppress(OSError):
            target.unlink(missing_ok=True)
        return False, held
    try:
        # Bytes: an undecodable record is unusable, and still removed below.
        raw = target.read_bytes()
    except FileNotFoundError:
        return False, "no clean-stop record (the last stop was not a clean server exit)"
    except OSError as exc:
        return False, f"the clean-stop record could not be read ({exc})"
    try:
        target.unlink()
    except OSError as exc:
        return False, f"the clean-stop record could not be removed ({exc})"
    try:
        rec = json.loads(raw.decode("utf-8"))
        if not isinstance(rec, dict):
            raise ValueError("not an object")
        now = _identity(Path(db_path))
    except (ValueError, OSError) as exc:
        return False, f"the clean-stop record is unusable ({exc})"
    for key in ("db_path", "st_dev", "st_ino"):
        if rec.get(key) != now[key]:
            return False, f"the clean-stop record is for another database file ({key} differs)"
    if not now["boot_id"] or rec.get("boot_id") != now["boot_id"]:
        return False, "the machine restarted since the clean stop"
    if not now["init_start"] or rec.get("init_start") != now["init_start"]:
        return False, "the container restarted since the clean stop"
    if rec.get("unit") != SERVER_UNIT or not rec.get("invocation_id"):
        return False, "the clean-stop record was not written by the genesis-server unit"
    closed_at = rec.get("closed_at")
    if not isinstance(closed_at, (int, float)) or isinstance(closed_at, bool):
        return False, "the clean-stop record has no stop time"
    age = time.time() - closed_at
    if not 0 <= age <= MAX_AGE_S:
        return False, f"the clean stop was {age / 60:.0f} min ago (limit {MAX_AGE_S // 60} min)"
    return True, f"clean stop {age:.0f} s ago"
