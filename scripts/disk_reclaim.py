#!/usr/bin/env python3
"""Regenerable-cache reclamation — frees disk by clearing caches that rebuild.

Companion to ``worktree_lifecycle.py`` (which reaps merged worktrees). This
handles the OTHER disk accumulators: regenerable caches and stale output.

Tiers, cleared in order until the disk is comfortable:

  CHEAP       — always cleared on ``--apply``. Rebuild is free/near-free
                (package-manager download caches).
  MEDIUM      — cleared only when disk usage >= ``--if-above`` PCT. Rebuild is
                expensive, so we only pay it under genuine pressure.
  LAST_RESORT — the code-intel index DBs. Deleting these turns every later
                "incremental" index into a full 0->100 rebuild, which read-
                saturates the container and storms it (2026-07 incident). So
                they are cleared ONLY at >= ``--last-resort-above`` PCT, and
                clearing one drops an index-request marker so the rebuild runs
                idle-gated via the code-intel runner, never as an unthrottled
                reactive spawn. The default is 101 (never): only a caller that
                names a threshold clears them, and the one that does is the
                disk guardian's RED pass (``disk_hygiene.sh --pressure
                last-resort``, which passes 0).
  SYSTEM      — best-effort, needs sudo + write access to /var. Silently
                skipped when unavailable (e.g. inside the hardened systemd
                service, which runs with NoNewPrivileges + ProtectSystem=strict).

NEVER touches: the git repo tree, .venv, data/, config/, secrets, browser
profiles (they hold logins), ~/tau3-bench, embedding_cache (re-embedding costs
API calls), uv's cache (tools started with ``uv run``/``uvx`` execute from
it), or any user file. Every target is matched against a strict
allowlist and re-validated at delete time.

Usage:
    disk_reclaim.py                         # dry-run (report only) — default
    disk_reclaim.py --apply                 # clear CHEAP tier
    disk_reclaim.py --apply --if-above 90   # also clear MEDIUM tier if >= 90%
    disk_reclaim.py --apply --last-resort-above 0   # also clear index DBs (the
                                                    #   guardian's RED pass; never
                                                    #   cleared without the flag)
    disk_reclaim.py --report-largest        # only list what holds the disk;
                                            #   deletes nothing

Note: ~/.genesis/output is intentionally NOT touched — those are generated
deliverables (not regenerable cache), managed by the user, not this tool.

Designed to run:
  - Daily via genesis-disk-hygiene.timer (HOME-scoped, hardened, no sudo)
  - Reactively via the remediation registry at >= 90% (full privileges)

Stdlib-only (no genesis imports) so it runs even when the server is unhealthy.
"""

from __future__ import annotations

import argparse
import fcntl
import os
import pathlib
import shutil
import subprocess
import sys
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

HOME = Path.home()
LOG_DIR = HOME / ".genesis" / "logs"
MOUNT = "/"

# Paths that must NEVER be inside a reclaim target, even by accident. A target
# is rejected if it equals or contains (is an ancestor of) any of these.
_PROTECTED = {
    HOME,
    HOME / "genesis",
    HOME / "genesis" / ".venv",
    HOME / "genesis" / "data",
    HOME / "genesis" / "src",
    HOME / "genesis" / ".git",
    HOME / ".genesis",
    HOME / ".genesis" / "camoufox-profile",
    HOME / ".genesis" / "browser-profile",
    HOME / ".genesis" / "embedding_cache",
    HOME / "tau3-bench",
    HOME / ".ssh",
    Path("/"),
}


@dataclass(frozen=True)
class CacheTarget:
    """A directory whose entire contents are safe to delete (it regenerates)."""

    description: str
    path: Path
    tier: str  # "cheap" | "medium" | "last_resort"


# Directories cleared wholesale (they are pure regenerable caches). Each is
# removed with shutil.rmtree; the owning tool recreates it on next use.
_CACHE_TARGETS: list[CacheTarget] = [
    CacheTarget("npm content cache", HOME / ".npm" / "_cacache", "cheap"),
    CacheTarget("npm logs", HOME / ".npm" / "_logs", "cheap"),
    CacheTarget("pip cache", HOME / ".cache" / "pip", "cheap"),
    CacheTarget("codebase-memory-mcp index (forces reindex)",
                HOME / ".cache" / "codebase-memory-mcp", "last_resort"),
    CacheTarget("code-graph cache (forces reindex)",
                HOME / ".cache" / "code-graph", "last_resort"),
    CacheTarget("GitNexus index (forces reanalyze)",
                HOME / "genesis" / ".gitnexus", "last_resort"),
]


# ─── Helpers ─────────────────────────────────────────────────────────────


def _log(msg: str) -> None:
    ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S")
    # Raw-byte filenames arrive via os.fsdecode as lone surrogates, which
    # neither a strict UTF-8 stdout nor the log file can encode. Escape them
    # losslessly (backslashreplace) so a single odd name can never crash the
    # logging path mid-reclaim; the escape is greppable and reversible (#4239).
    line = f"{ts} {msg}".encode("utf-8", errors="backslashreplace").decode("utf-8")
    print(line, flush=True)
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with (LOG_DIR / "disk_reclaim.log").open("a") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def _fmt_bytes(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    if n < 1024 * 1024 * 1024:
        return f"{n / (1024 * 1024):.1f} MB"
    return f"{n / (1024 * 1024 * 1024):.2f} GB"


def _disk_pct(mount: str = MOUNT) -> float:
    """Return percent used of the filesystem holding *mount*.

    Uses statvfs f_bavail (space available to non-root) so this MATCHES
    ``genesis.observability.health.probe_disk`` and ``df`` Use%. This alignment
    is load-bearing: the reactive ``--if-above`` gate must fire at the same
    threshold the remediation ``probe_disk`` critical uses, or the medium-tier
    purge would no-op exactly when remediation triggered it. (shutil.disk_usage
    counts reserved blocks as free, under-reporting usage by ~5%.)
    """
    st = os.statvfs(mount)
    total = st.f_blocks * st.f_frsize
    free = st.f_bavail * st.f_frsize
    used = total - free
    return (used / total * 100) if total > 0 else 0.0


def _dir_size(path: Path) -> int:
    """Sum of file sizes under *path* (no symlink following)."""
    total = 0
    for root, _dirs, files in os.walk(path, followlinks=False):
        for name in files:
            fp = Path(root) / name
            try:
                if not fp.is_symlink():
                    total += fp.stat().st_size
            except OSError:
                continue
    return total


def _is_safe_target(path: Path) -> bool:
    """True only if *path* is safe to rmtree.

    Rejects symlinks, non-existent paths, and anything that equals or is an
    ancestor of a PROTECTED path (deleting it would nuke protected data).
    A target may live *under* a protected dir (e.g. ~/.genesis/output), but it
    must not BE or CONTAIN one.
    """
    try:
        resolved = path.resolve()
    except OSError:
        return False
    if path.is_symlink():
        _log(f"REFUSE {path}: is a symlink")
        return False
    for prot in _PROTECTED:
        try:
            prot_r = prot.resolve()
        except OSError:
            continue
        if resolved == prot_r:
            _log(f"REFUSE {path}: equals protected path {prot}")
            return False
        # target must not be an ancestor of a protected path
        if prot_r != resolved and prot_r.is_relative_to(resolved):
            _log(f"REFUSE {path}: contains protected path {prot}")
            return False
    mounts = _mount_points()
    if mounts is None:
        # Fail closed: nothing else guards these rmtree targets.
        _log(f"REFUSE {path}: the mount table is unreadable")
        return False
    mount = _mount_at_or_below(resolved, mounts)
    if mount is not None:
        # rmtree follows into mounts: a bind mount (same device) or a
        # separately mounted volume under a cache dir would be emptied along
        # with the cache (review finding on #2570).
        _log(f"REFUSE {path}: is or contains the mount point {mount}")
        return False
    return True


def _mount_points(mountinfo: Path = Path("/proc/self/mountinfo")) -> list[Path] | None:
    """Mount points from the kernel's mount table, octal escapes decoded.

    Field 5 of mountinfo escapes space, tab, newline and backslash as \\NNN;
    other bytes pass raw, so records are split on "\\n" only (splitlines()
    would also split on \\x0b, \\x1c, U+2028 ... inside a path). None when
    the table cannot be read, or has no "/" entry — every real table has one,
    so an empty or truncated read is not mistaken for "no mounts" (the same
    rule as the shell guard's mount_targets; review finding on #2570). The
    caller refuses rather than guessing.
    """
    # BYTES end to end: the kernel writes raw filename bytes, and only
    # os.fsdecode maps them to the Path the rest of the code compares. Decoding
    # as locale text and re-encoding as UTF-8 changed non-ASCII names under a
    # non-UTF-8 filesystem encoding, so a real mount stopped matching (review
    # finding on #2570, round 4).
    try:
        data = mountinfo.read_bytes()
    except OSError:
        return None
    out = []
    for line in data.split(b"\n"):
        fields = line.split(b" ")
        if len(fields) > 4:
            out.append(Path(os.fsdecode(_unescape_octal(fields[4]))))
    if Path("/") not in out:
        return None
    return out


def _unescape_octal(raw: bytes) -> bytes:
    out = bytearray()
    i = 0
    while i < len(raw):
        if raw[i] == 0x5C and i + 4 <= len(raw) and all(0x30 <= c <= 0x37 for c in raw[i + 1:i + 4]):
            out.append(int(raw[i + 1:i + 4], 8))
            i += 4
        else:
            out.append(raw[i])
            i += 1
    return bytes(out)


def _mount_at_or_below(resolved: Path, mounts: list[Path]) -> Path | None:
    """The first mount point equal to or below *resolved*, else None."""
    for mp in mounts:
        if mp == resolved or mp.is_relative_to(resolved):
            return mp
    return None


# ─── Reclaim operations ──────────────────────────────────────────────────


def _drop_index_marker() -> bool:
    """Queue an idle-gated reindex of ~/genesis before wiping a code-intel DB.

    Deleting an index DB forces a from-scratch rebuild; routing it through a
    request marker means the idle-gated runner rebuilds it politely, instead of
    the next random commit spawning an unthrottled full index (the 2026-07
    read storm). Imports the marker module BY PATH so disk_reclaim keeps its
    stdlib-only, no-genesis-imports property (runs even when the venv/server is
    unhealthy). Never raises — a marker failure must not block reclamation.
    """
    try:
        lib = str(pathlib.Path(__file__).resolve().parent / "lib")
        if lib not in sys.path:
            sys.path.insert(0, lib)
        import index_marker  # stdlib-only sibling

        index_marker.write_marker(str(HOME / "genesis"), tools="both", mode="fast")
        _log(f"Queued idle reindex marker for {HOME / 'genesis'} before index DB clear")
        return True
    except Exception as exc:  # noqa: BLE001 — best-effort, never block reclaim
        _log(f"WARN: could not drop index-request marker: {exc}")
        return False


def _try_code_intel_runner_lock():
    """Acquire the runner's canonical lock, or return None without blocking."""
    base = Path(os.environ.get("GENESIS_HOME") or HOME / ".genesis")
    lock_dir = base / "locks"
    lock = None
    try:
        lock_dir.mkdir(parents=True, exist_ok=True)
        lock = (lock_dir / "code-intel-runner.lock").open("a")
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return lock
    except OSError:
        if lock is not None:
            with suppress(OSError):
                lock.close()
        return None


def _clear_cache(target: CacheTarget, *, apply: bool) -> int:
    """Remove a cache directory. Returns bytes actually reclaimed.

    Resilient to per-file permission errors (e.g. stray root-owned entries left
    by a past ``sudo npm``): deletes everything it can, skips what it can't, and
    reports the *actual* delta rather than assuming the whole tree was removed.
    Package caches tolerate partial deletion — a cache miss just triggers a
    redownload / rebuild.
    """
    path = target.path
    if not path.exists():
        return 0
    if not _is_safe_target(path):
        return 0
    size = _dir_size(path)
    if size == 0:
        return 0
    if not apply:
        _log(f"WOULD CLEAR [{target.tier}] {target.description}: "
             f"{_fmt_bytes(size)} ({path})")
        return size

    skipped: list[str] = []

    def _onexc(_func, failed_path, exc):
        # Called by rmtree for each entry it cannot remove; record + continue.
        skipped.append(str(failed_path))

    # Python 3.12 uses onexc; keep onerror as a fallback for older interpreters.
    try:
        shutil.rmtree(path, onexc=_onexc)  # type: ignore[call-arg]
    except TypeError:
        def _onerror(_func, failed_path, _exc_info):
            skipped.append(str(failed_path))
        shutil.rmtree(path, onerror=_onerror)

    remaining = _dir_size(path) if path.exists() else 0
    reclaimed = max(size - remaining, 0)
    if skipped:
        _log(f"CLEARED [{target.tier}] {target.description}: "
             f"{_fmt_bytes(reclaimed)} reclaimed, {len(skipped)} entries skipped "
             f"(permission) ({path})")
    else:
        _log(f"CLEARED [{target.tier}] {target.description}: "
             f"{_fmt_bytes(reclaimed)} ({path})")
    return reclaimed


def _system_clean(*, apply: bool) -> int:
    """Best-effort /var reclaim via sudo. Skipped silently if unavailable.

    Returns bytes reclaimed (measured via disk delta, approximate).
    """
    # Only attempt if passwordless sudo is available (fails fast, no prompt).
    try:
        probe = subprocess.run(
            ["sudo", "-n", "true"], capture_output=True, timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return 0
    if probe.returncode != 0:
        _log("SKIP system tier: no passwordless sudo (expected in hardened service)")
        return 0

    before = shutil.disk_usage(MOUNT).free
    cmds = [
        ["sudo", "-n", "apt-get", "clean"],
        ["sudo", "-n", "journalctl", "--vacuum-size=100M"],
    ]
    for cmd in cmds:
        if not apply:
            _log(f"WOULD RUN: {' '.join(cmd)}")
            continue
        try:
            subprocess.run(cmd, capture_output=True, timeout=60)
            _log(f"RAN: {' '.join(cmd)}")
        except (OSError, subprocess.TimeoutExpired) as exc:
            _log(f"ERROR running {' '.join(cmd)}: {exc}")
    if not apply:
        return 0
    reclaimed = shutil.disk_usage(MOUNT).free - before
    return max(reclaimed, 0)


# ─── Size listing ────────────────────────────────────────────────────────

# One walk of HOME takes minutes on a cold cache (209.7 s measured on a 63 GB
# home), so the caller runs this off its tick. The bound is the project's
# default floor: it only stops a `du` that never returns.
_REPORT_TIMEOUT_S = 7200
_REPORT_TOP = 10


def _report_largest() -> int:
    """Print what holds the disk. Deletes nothing and writes nothing.

    The remediation registry reads this output and keeps the ``REPORT:`` and
    ``UVCACHE:`` lines, so nothing here goes through ``_log`` (which stamps a
    time on each line and appends to the log file).

    Every path is printed relative to HOME and no line names HOME itself: the
    lines go into an owner alert, and the outbound content scan quarantines a
    message that carries a home-directory path on the email and discord
    channels, so an absolute path would keep the alert from arriving there.
    """
    def emit(line: str) -> None:
        # One record per line whatever a directory is called: a newline or an
        # undecodable byte in a name is printed as its escape.
        print("".join(c if c.isprintable() else c.encode("unicode_escape").decode() for c in line),
              flush=True)

    home = str(HOME)
    uv = os.path.join(home, ".cache", "uv")
    # -0: a newline in a name cannot split a record. -D: a symlinked HOME is
    # walked rather than listed as one link.
    cmd = ["du", "-x", "-k", "-0", "-D", "-d", "2", "--", home]
    if shutil.which("ionice"):
        cmd = ["ionice", "-c3", *cmd]
    if shutil.which("nice"):
        cmd = ["nice", "-n", "19", *cmd]
    disk = f"DISK: {_disk_pct():.1f}% used"
    try:
        # The exit code is not read: du exits 1 for one unreadable directory
        # and still prints every size it could take.
        out = subprocess.run(cmd, capture_output=True, timeout=_REPORT_TIMEOUT_S).stdout
    except (subprocess.TimeoutExpired, OSError) as exc:
        # OSError: du (or nice) could not be started at all.
        timed_out = isinstance(exc, subprocess.TimeoutExpired)
        emit(disk)
        emit(f"REPORT: size listing {'timed out' if timed_out else 'unavailable'}")
        emit("UVCACHE: unknown")
        return 0
    # Sizes by path relative to HOME ("" is HOME itself).
    sizes: dict[str, int] = {}
    for record in out.split(b"\0"):
        kb, sep, path = record.partition(b"\t")
        if sep and kb.isdigit():
            sizes[os.fsdecode(path)[len(home):].strip("/")] = int(kb) * 1024

    if "" in sizes and os.stat(home).st_dev == os.stat(MOUNT).st_dev:
        st = os.statvfs(MOUNT)
        used = (st.f_blocks - st.f_bavail) * st.f_frsize
        disk += (f"; {_fmt_bytes(sizes[''])} of {_fmt_bytes(used)} used is under"
                 " the home directory")
    elif "" in sizes:
        disk += f"; the home directory ({_fmt_bytes(sizes[''])}) is on another filesystem"
    emit(disk)
    if "" in sizes:
        depth_two = [(size, rel) for rel, size in sizes.items() if rel.count("/") == 1]
        for size, rel in sorted(depth_two, reverse=True)[:_REPORT_TOP]:
            emit(f"REPORT: {_fmt_bytes(size)} {rel}")
    else:
        emit("REPORT: size listing unavailable")
    if not os.path.lexists(uv):
        emit("UVCACHE: absent")
    elif ".cache/uv" in sizes:
        emit(f"UVCACHE: {_fmt_bytes(sizes['.cache/uv'])} .cache/uv")
    else:
        emit("UVCACHE: unknown")
    return 0


# ─── Main ────────────────────────────────────────────────────────────────


def main() -> int:
    parser = argparse.ArgumentParser(description="Regenerable-cache reclamation")
    parser.add_argument("--apply", action="store_true",
                        help="Actually delete (default is dry-run)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Report only (default; overrides --apply)")
    parser.add_argument("--if-above", type=float, default=101.0, metavar="PCT",
                        help="Also clear MEDIUM tier when disk usage >= PCT "
                             "(default 101 = never)")
    parser.add_argument("--last-resort-above", type=float, default=101.0, metavar="PCT",
                        help="Also clear LAST_RESORT tier (code-intel index DBs) "
                             "when disk usage >= PCT (default 101 = never). "
                             "Clearing one drops an index-request marker for an "
                             "idle rebuild.")
    parser.add_argument("--fail-above", type=float, default=101.0, metavar="PCT",
                        help="Exit non-zero if usage is still >= PCT after "
                             "applying (signals 'cleaned but still critical' to "
                             "the remediation registry so it escalates)")
    parser.add_argument("--system", action="store_true",
                        help="Also attempt best-effort /var clean via sudo")
    parser.add_argument("--report-largest", action="store_true",
                        help="Only print what holds the disk (the largest "
                             "directories two levels under HOME, and uv's "
                             "cache); delete nothing, whatever else is passed")
    args = parser.parse_args()
    if args.report_largest:
        return _report_largest()

    apply = args.apply and not args.dry_run
    pct = _disk_pct()
    include_medium = pct >= args.if_above
    include_last_resort = pct >= args.last_resort_above

    _log(f"Disk reclaim starting (usage={pct:.1f}%, mode={'APPLY' if apply else 'DRY-RUN'}, "
         f"medium_tier={'ON' if include_medium else 'OFF'} @>={args.if_above}, "
         f"last_resort_tier={'ON' if include_last_resort else 'OFF'} @>={args.last_resort_above})")

    total = 0
    dropped_marker = False
    last_resort_deferred = False
    runner_lock = None
    try:
        for target in _CACHE_TARGETS:
            if target.tier == "medium" and not include_medium:
                if target.path.exists():
                    _log(f"HOLD [medium] {target.description}: disk {pct:.1f}% "
                         f"< {args.if_above}% threshold ({target.path})")
                continue
            if target.tier == "last_resort" and not include_last_resort:
                if target.path.exists():
                    _log(f"HOLD [last_resort] {target.description}: disk {pct:.1f}% "
                         f"< {args.last_resort_above}% threshold ({target.path})")
                continue
            if apply and target.tier == "last_resort" and target.path.exists():
                # Queue a rebuild only when this call can actually delete index
                # bytes. An empty or unsafe target must not create expensive
                # work, and skipping it before the marker also closes the race
                # where new bytes appear after a zero-size preflight.
                if not _is_safe_target(target.path) or _dir_size(target.path) == 0:
                    continue
                if runner_lock is None:
                    runner_lock = _try_code_intel_runner_lock()
                if runner_lock is None:
                    _log(f"HOLD [last_resort] {target.description}: code-intel runner is active")
                    last_resort_deferred = True
                    continue
                if not dropped_marker:
                    dropped_marker = _drop_index_marker()
                if not dropped_marker:
                    _log(f"HOLD [last_resort] {target.description}: rebuild request unavailable")
                    last_resort_deferred = True
                    continue
            reclaimed = _clear_cache(target, apply=apply)
            total += reclaimed
    finally:
        if runner_lock is not None:
            runner_lock.close()

    if args.system:
        total += _system_clean(apply=apply)

    verb = "Reclaimed" if apply else "Reclaimable"
    new_pct = _disk_pct()
    _log(f"Disk reclaim complete: {verb} {_fmt_bytes(total)} "
         f"(disk {pct:.1f}% -> {new_pct:.1f}%)")

    # Signal "cleaned but still critical" so the remediation registry escalates.
    if apply and new_pct >= args.fail_above:
        _log(f"STILL CRITICAL: disk {new_pct:.1f}% >= {args.fail_above}% after "
             f"reclaim — escalating (exit 2)")
        return 2
    if apply and last_resort_deferred and new_pct >= args.last_resort_above:
        _log(
            f"STILL CRITICAL: disk {new_pct:.1f}% >= {args.last_resort_above}% "
            "and last-resort reclaim was deferred — retry required (exit 2)"
        )
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
