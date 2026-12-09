# GROUNDWORK(guardian-cgroup): Emergency I/O relief infrastructure for host-side
# recovery when the container is frozen and incus exec is unresponsive. Wire into
# recovery.py when I/O stall detection triggers automated relief.
"""Cgroup operations — HOST-SIDE. Direct cgroup v2 access for I/O relief and process management.

Provides host-side escape valves when the container is frozen and incus exec
is unresponsive:
  - I/O pressure reading from PSI files
  - Dynamic io.max relief to unblock D-state processes
  - Container PID enumeration via cgroup
  - Top I/O consumer identification via /proc/PID/io
  - Host-side process kill

All paths use the cgroup v2 layout: /sys/fs/cgroup/lxc.payload.{container}/
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import signal
from pathlib import Path

from genesis.guardian._subprocess import run_subprocess as _run_subprocess
from genesis.guardian.health_signals import parse_psi_content
from genesis.util.proc_io import rank_by_io_rate, read_proc_io, read_starttime

logger = logging.getLogger(__name__)

CGROUP_BASE = "/sys/fs/cgroup/lxc.payload.{container}"


def _cgroup_path(container: str) -> Path:
    """Return the cgroup v2 base path for a container."""
    return Path(CGROUP_BASE.format(container=container))


def read_io_pressure(container: str) -> dict[str, float] | None:
    """Read io.pressure from the container's cgroup filesystem.

    Returns a dict with keys like 'some_avg10', 'some_avg60', 'full_avg10',
    'full_avg60', etc. Returns None on any error.
    """
    psi_path = _cgroup_path(container) / "io.pressure"
    try:
        content = psi_path.read_text()
        result = parse_psi_content(content)
        return result if result else None
    except (OSError, ValueError) as exc:
        logger.warning("Failed to read io.pressure for %s: %s", container, exc)
        return None


async def relieve_io_max(container: str) -> bool:
    """Write 'max' to io.max to remove any residual hard I/O limits.

    This is the D-state escape valve. When io.max throttling causes all
    processes to enter D-state (unkillable even with SIGKILL), the only
    recovery is to modify io.max. Writing 'max' removes all limits.

    Requires sudo because the cgroup is owned by root.
    Returns True on success.
    """
    io_max_path = _cgroup_path(container) / "io.max"
    try:
        # Read current io.max to log what we're relieving
        if io_max_path.exists():
            current = io_max_path.read_text().strip()
            logger.info("Current io.max for %s: %s", container, current)

        # Write via sudo sh -c with quoted path (prevents shell injection)
        import shlex
        rc, stdout, stderr = await _run_subprocess(
            "sudo", "sh", "-c", f'echo max > {shlex.quote(str(io_max_path))}',
            timeout=10.0,
        )
        if rc != 0:
            logger.error(
                "Failed to relieve io.max for %s: %s", container, stderr,
            )
            return False

        logger.info("Relieved io.max for %s — all I/O limits removed", container)
        return True
    except Exception as exc:
        logger.error("Failed to relieve io.max for %s: %s", container, exc)
        return False


async def read_swap_max(container: str) -> str | None:
    """Read memory.swap.max from the container's cgroup via sudo.

    Read through sudo rather than directly: cgroup-delegation ownership of the
    lxc.payload subtree varies, and a perm-denied plain read would be
    indistinguishable from "knob absent" (the same reason
    scripts/lib/container_swap.sh reads with ``sudo cat``). Returns the trimmed
    value ("0", "max", or a byte count) or None when unreadable/absent
    (container stopped, cgroup v1, non-standard layout) — None means
    "no signal", never "healthy".
    """
    swap_path = _cgroup_path(container) / "memory.swap.max"
    try:
        rc, stdout, _stderr = await _run_subprocess(
            "sudo", "cat", str(swap_path), timeout=10.0,
        )
        if rc != 0:
            return None
        return stdout.strip() or None
    except Exception as exc:
        logger.warning("Failed to read memory.swap.max for %s: %s", container, exc)
        return None


async def read_io_max(container: str) -> tuple[str, list[str]]:
    """Read io.max for the container's cgroup: is any IO limit held by the kernel?

    Returns ``(state, entries)``:

    - ``("entries", lines)``: at least one line carries a real limit;
    - ``("empty", [])``: read fine and no line limits anything. A line whose
      every value is ``max`` counts as empty: it is what ``relieve_io_max``
      leaves behind;
    - ``("unreadable", [])``: a non-zero exit or an exception (container
      stopped, cgroup v1, a non-standard layout, no passwordless sudo).

    Not ``read_swap_max``'s ``strip() or None``: that folds an empty file into
    "unreadable", and empty is the answer here. Read through ``sudo -n`` for
    the same ownership reason as ``read_swap_max``; ``-n`` never waits for a
    password, so a missing sudo rule fails at once instead of on the timeout.
    """
    io_max_path = _cgroup_path(container) / "io.max"
    try:
        rc, stdout, _stderr = await _run_subprocess(
            "sudo",
            "-n",
            "cat",
            str(io_max_path),
            timeout=10.0,
        )
    except Exception as exc:
        logger.warning("Failed to read io.max for %s: %s", container, exc)
        return ("unreadable", [])
    if rc != 0:
        return ("unreadable", [])
    entries = []
    for line in stdout.splitlines():
        fields = line.split()
        if len(fields) < 2:
            continue
        values = [part.partition("=")[2] for part in fields[1:]]
        if any(value and value != "max" for value in values):
            entries.append(line.strip())
    return ("entries", entries) if entries else ("empty", [])


async def activate_swap_max(container: str) -> bool:
    """Write 'max' to memory.swap.max — live-activate swap on a RUNNING container.

    Thin wrapper over ``write_swap_max(container, "max")`` — see that
    function's docstring for the full Incus-behavior rationale. Kept as its
    own name because it is the common case (the other is the opt-in
    swap-ceiling fallback)."""
    return await write_swap_max(container, "max")


# Closed-set validation: "max" (unbounded) or a plain non-negative decimal
# integer (a byte-count ceiling), with NO leading zero other than a bare
# "0" itself. Enforced BEFORE the value ever reaches a shell command, not
# merely implied by its callers — this function is otherwise only ever
# called with "max" or `str(int)` (which Python never renders with a
# leading zero), but a value this close to a shell command (even
# `shlex.quote`d) deserves its own independent check rather than trusting
# every present and future caller. The no-leading-zero rule specifically
# guards against a base-0 numeric parser downstream reading "010" as
# octal 8 rather than decimal 10 — a silently wrong byte value with no
# error (genesis-architect finding on the stacked PR).
_SWAP_MAX_VALUE_RE = re.compile(r"^(?:max|0|[1-9][0-9]*)$")


async def write_swap_max(container: str, value: str) -> bool:
    """Write ``value`` to memory.swap.max — live-write the swap cgroup on a
    RUNNING container. ``value`` must be ``"max"`` (unbounded) or a plain
    decimal byte count (a ceiling); anything else is refused without
    running any subprocess.

    ``limits.memory.swap=true`` (or unset/false) makes Incus write
    ``memory.swap.max=0`` to the cgroup, at container start AND on every
    live update to a ``limits.memory*`` key (driver_lxc.go, v6.0.0 and
    main, read 2026-10-07: ``SetMemorySwapLimit(0)`` for ``IsTrueOrEmpty``
    or ``IsFalse``, both at start and at live-update) — this is Incus's own
    defined behavior, not a bug, and swap_watch's step 1 (re-asserting the
    persistent knob) re-triggers it every time it runs. A ``limits.memory.swap``
    byte value is the one case Incus does NOT reset: it parses as a native
    swap ceiling and is applied as-is, at start and on live update, with no
    0-window at all. Until this cgroup is live-reactivated, every memory
    spike becomes the load-100 D-state OOM-thrash wedge instead of degrading
    into swap. Writing ``max`` is GENESIS'S OWN uncapped-swap default, not a
    value Incus itself would ever write here — with a hard ``limits.memory``
    set, Incus's own branches write either ``0`` (``IsTrueOrEmpty``/``IsFalse``)
    or the parsed finite byte value (a ceiling), never ``"max"`` (driver_lxc.go,
    confirmed on v6.0.0 and main). ``max`` is the guardian's choice for
    "swap-on with no explicit ceiling" (scripts/lib/container_swap.sh makes
    the same choice from host-setup); a specific byte count is swap_watch's
    cgroup-level fallback for an opt-in swap ceiling on a container with no
    ``limits.memory`` cap, where Incus's native swap-ceiling path never runs
    at all.

    Requires sudo because the cgroup is owned by root. Returns True on success.
    """
    if not _SWAP_MAX_VALUE_RE.fullmatch(value):
        logger.error(
            "Refusing to write invalid memory.swap.max value %r for %s "
            "(must be 'max' or a plain decimal byte count)", value, container,
        )
        return False
    swap_path = _cgroup_path(container) / "memory.swap.max"
    try:
        import shlex
        rc, _stdout, stderr = await _run_subprocess(
            "sudo", "sh", "-c", f"echo {shlex.quote(value)} > {shlex.quote(str(swap_path))}",
            timeout=10.0,
        )
        if rc != 0:
            logger.error(
                "Failed to write memory.swap.max=%s for %s: %s", value, container, stderr,
            )
            return False
        logger.info("Wrote memory.swap.max=%s for %s", value, container)
        return True
    except Exception as exc:
        logger.error("Failed to write memory.swap.max=%s for %s: %s", value, container, exc)
        return False


def list_container_pids(container: str) -> list[int]:
    """List all PIDs in the container's cgroup.

    Reads cgroup.procs from the container's cgroup hierarchy. Returns an
    empty list on any error.
    """
    procs_path = _cgroup_path(container) / "cgroup.procs"
    try:
        content = procs_path.read_text()
        return [int(line.strip()) for line in content.splitlines() if line.strip().isdigit()]
    except (OSError, ValueError) as exc:
        logger.warning("Failed to list PIDs for %s: %s", container, exc)
        return []


#: Read by lock_holders; a module value so a test can point it at a fake tree.
_PROC = Path("/proc")
#: Without update.lock's inode (a guest that cannot answer), processes whose
#: command line names one of these are the hint.
_DEPLOY_NAMES = ("update.sh", "deploy_code_only", "deploy_candidates", "update.lock")


def lock_holders(container: str, inode: str = "") -> list[tuple[int, str]]:
    """(pid, process name) of the container's processes the host sees holding
    update.lock: the FLOCK rows of /proc/locks whose inode is ``inode`` and
    whose pid is a live process in the container's cgroup SUBTREE (its top
    level lists none); else (no inode, or no live row: a deploy's `flock FD`
    helper exits and the kernel then hides its row) the processes whose open
    fds point at update.lock, where the host can read them; else the
    processes whose command line names a deploy script. Only the name (comm,
    or "name unknown" where it cannot be read) is returned, never argv, which
    can carry anything a holder was given. Measured readable by the Guardian's
    host user (B2). A hint for alert text, never a rule; raises OSError when
    the host cannot read."""
    pids: set[int] = set()
    for procs in _cgroup_path(container).rglob("cgroup.procs"):
        with contextlib.suppress(OSError):
            pids.update(int(p) for p in procs.read_text().split() if p.isdigit())
    if not pids:  # nothing read: the host could not look ("cannot tell", not "none seen")
        raise OSError(f"no process of {container} could be read from the host")
    # Inode only, not maj:min too: the measurement (B2) showed the holder's row
    # and pid from the host, not that the container's stat reports the same
    # device number (storage drivers and overlays can differ), and a device
    # mismatch would hide the real holder. Pids outside the subtree are dropped.
    by_lock: set[int] = set()
    if inode:
        rows = [ln.split() for ln in (_PROC / "locks").read_text().splitlines()]
        by_lock = {
            int(r[4]) for r in rows
            if len(r) > 5 and r[1] == "FLOCK" and r[4].isdigit() and r[5].split(":")[-1] == inode
        } & pids
        by_lock = {pid for pid in by_lock if (_PROC / str(pid)).exists()}
    by_fd = set()
    for pid in () if by_lock else pids:
        with contextlib.suppress(OSError):
            fds = (_PROC / str(pid) / "fd").iterdir()
            if any(_target(fd).endswith("/locks/update.lock") for fd in fds):
                by_fd.add(pid)
    by_lock = by_lock or by_fd
    out = []
    for pid in sorted(by_lock or pids):
        # A pid the lock row or an fd confirmed is kept whatever else cannot be
        # read; argv is read only for the name match.
        try:
            name = (_PROC / str(pid) / "comm").read_text().strip() or "name unknown"
        except OSError:
            name = "name unknown"
        if not by_lock:
            try:
                argv = (_PROC / str(pid) / "cmdline").read_bytes().decode(errors="replace")
            except OSError:
                continue
            if not any(d in argv for d in _DEPLOY_NAMES):
                continue
        out.append((pid, name))
    return out


def _target(fd: Path) -> str:
    try:
        return os.readlink(fd)
    except OSError:
        return ""


# Shared with the container watchdog; one sampler for both callers.
_read_proc_io = read_proc_io


def find_top_io_pids(container: str, top_n: int = 5) -> list[dict]:
    """Find top I/O consumers among container PIDs (cumulative).

    Reads /proc/PID/io for each container PID and returns the top N by
    total bytes (read + write). These are CUMULATIVE lifetime counts —
    long-running processes dominate. For current-rate ranking, use
    find_top_io_pids_rate().

    Each entry is a dict with keys:
    pid, read_bytes, write_bytes, total_bytes, comm.

    Returns an empty list on any error. Individual PID read failures are
    silently skipped (process may have exited).
    """
    pids = list_container_pids(container)
    if not pids:
        return []

    io_data = [d for pid in pids if (d := _read_proc_io(pid)) is not None]
    io_data.sort(key=lambda x: x["total_bytes"], reverse=True)
    return io_data[:top_n]


def find_top_io_pids_rate(
    container: str, top_n: int = 5, sample_interval_s: float = 0.5,
) -> list[dict]:
    """Find top I/O consumers by current rate (delta sampling).

    Takes two /proc/PID/io snapshots separated by sample_interval_s and
    computes the byte delta. Identifies the process actively writing NOW,
    not just the one with the highest cumulative total.

    Each entry is a dict with keys:
      pid, comm, read_rate, write_rate, total_rate (bytes/sec),
      read_bytes_cumulative, write_bytes_cumulative, starttime.

    PIDs that disappear between samples are silently skipped.
    Returns an empty list on any error.
    """
    pids = list_container_pids(container)
    if not pids:
        return []
    rates, _readable, _total, _churn = rank_by_io_rate(pids, top_n, sample_interval_s)
    return rates


async def kill_pid(
    pid: int, sig: int = signal.SIGKILL, *, container: str = "", expect_start: int | None = None,
) -> bool:
    """Kill a process via sudo kill.

    Uses sudo because container processes are owned by the container's
    uid mapping. Safety checks:
      - pid > 1 (prevents init kill)
      - If container is specified, verifies the PID belongs to that
        container's cgroup before killing (prevents host process kill)
      - With ``expect_start``, the pid's /proc starttime must still be it,
        read right before the kill (a reused pid is another process)
    Returns True on success.
    """
    if pid <= 1:
        logger.error("Refusing to kill pid %d — too dangerous", pid)
        return False

    if container:
        cgroup_pids = list_container_pids(container)
        if pid not in cgroup_pids:
            logger.error(
                "Refusing to kill pid %d — not in container %s cgroup (%d pids listed)",
                pid, container, len(cgroup_pids),
            )
            return False

    if expect_start is not None and read_starttime(pid) != expect_start:
        logger.error("Refusing to kill pid %d — it changed identity since it was sampled", pid)
        return False

    try:
        rc, stdout, stderr = await _run_subprocess(
            "sudo", "kill", f"-{sig}", str(pid),
            timeout=10.0,
        )
        if rc != 0:
            logger.warning("Failed to kill pid %d: %s", pid, stderr)
            return False

        logger.info("Killed pid %d with signal %d", pid, sig)
        return True
    except Exception as exc:
        logger.error("Failed to kill pid %d: %s", pid, exc)
        return False
