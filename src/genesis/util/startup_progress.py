"""Startup progress: tells a slow but advancing server boot from a stalled one (#5988).

The server writes ``~/.genesis/startup_progress.json`` while its startup
integrity check runs (phase ``db_integrity_check``) and in the short stretch
between that check and its first status.json write (phase ``post_check``). The
watchdog and the deploy scripts read it: a record is LIVE only when it belongs
to the unit's current systemd invocation and main pid, and was refreshed within
``FRESH_S`` by the monotonic clock. Anything else (missing, malformed, another invocation,
stale) reads as None, which means each reader's behaviour from before this file
existed.

Standard library only, with no genesis imports, so the shell callers can run it
as ``python3 -I -S startup_progress.py read <invocation_id> <main_pid>``: that prints one
line and exits 0 when a live record exists, 1 otherwise.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

FILENAME = "startup_progress.json"
# A record not refreshed for this long is stale. The writer refreshes at most
# every 10 s while SQLite advances; 300 s covers a cold, contended disk.
FRESH_S = 300.0
PHASES = ("db_integrity_check", "post_check")

_lock = threading.Lock()
_retired = False
_started_at: float | None = None


def path() -> Path:
    """The one location every writer and reader uses (``$GENESIS_HOME`` or ~/.genesis)."""
    home = os.environ.get("GENESIS_HOME")
    return (Path(home).expanduser() if home else Path.home() / ".genesis") / FILENAME


def begin(phase: str) -> bool:
    """Start a new record for this process (re-arms writes after a ``clear()``)."""
    global _retired, _started_at
    with _lock:
        _retired = False
        _started_at = time.time()
    return write(phase, 0)


def write(phase: str, steps: int) -> bool:
    """Atomically publish the record. False once ``clear()`` retired it.

    Raises OSError when the file cannot be written; callers decide how loud.
    """
    with _lock:
        if _retired:
            return False
        now = time.time()
        record = {
            "invocation_id": os.environ.get("INVOCATION_ID", ""),
            "pid": os.getpid(),
            "phase": phase,
            "started_at": _started_at if _started_at is not None else now,
            "updated_at": now,
            "updated_mono": time.monotonic(),
            "steps": int(steps),
        }
        target = path()
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".startup_progress.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as handle:
                json.dump(record, handle)
            os.replace(tmp, target)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
    return True


def clear() -> None:
    """Retire this process's record: no later ``write`` lands, and the file goes.

    Only a record this process wrote is removed, so a caller in another process
    (a test, a CLI) never deletes a booting server's record. Never raises.
    """
    global _retired
    with _lock:
        _retired = True
        target = path()
        try:
            record = json.loads(target.read_text())
            if isinstance(record, dict) and record.get("pid") == os.getpid():
                target.unlink()
        except (OSError, ValueError):
            pass


def read_live(
    invocation_id: str,
    now_mono: float | None = None,
    fresh_s: float = FRESH_S,
    *,
    pid: int | None = None,
) -> dict | None:
    """The record when it belongs to *invocation_id* (and, given, the unit's main
    *pid*) and is fresh, else None. The pid shuts out a child process that
    inherited INVOCATION_ID, and a server systemd no longer runs."""
    if not invocation_id:
        return None
    try:
        record = json.loads(path().read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or record.get("invocation_id") != invocation_id:
        return None
    if pid is not None and record.get("pid") != pid:
        return None
    updated = record.get("updated_mono")
    steps = record.get("steps")
    started = record.get("started_at")
    for value in (updated, steps, started):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
    if record.get("phase") not in PHASES:
        return None
    age = (time.monotonic() if now_mono is None else now_mono) - updated
    if not 0 <= age < fresh_s:
        return None
    return record


def summary(record: dict) -> str:
    return f"{record['phase']} {int(record['steps'])}"


def _main(argv: list[str]) -> int:
    if len(argv) != 3 or argv[0] != "read":
        print("usage: startup_progress.py read <invocation_id> <main_pid>", file=sys.stderr)
        return 2
    try:
        pid = int(argv[2])
    except ValueError:
        return 1
    if pid <= 0:
        return 1
    record = read_live(argv[1], pid=pid)
    if record is None:
        return 1
    print(summary(record))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
