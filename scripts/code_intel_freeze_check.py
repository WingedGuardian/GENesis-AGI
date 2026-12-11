#!/usr/bin/env python3
"""Observe the managed indexing freeze before and after queue cutover."""

import argparse
import errno
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

if __package__:
    from .codebase_managed import require_no_batch, require_quiescent, show
else:
    from codebase_managed import require_no_batch, require_quiescent, show

FREEZE = "genesis-code-intel-freeze.service"
RUNNER = "genesis-code-intel.service"
TIMER = "genesis-code-intel.timer"
INVOCATION = re.compile(r"[0-9a-f]{32}")
LOCK = re.compile(r"lock:\s+\d+: FLOCK\s+ADVISORY\s+WRITE\s+-?\d+\s+"
                  r"[0-9a-fA-F]+:[0-9a-fA-F]+:(\d+)\s+0\s+EOF")


def require_busy(fd):
    """A separate open file description must be excluded by the held lock."""
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        if error.errno != errno.EWOULDBLOCK:
            raise
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        raise ValueError("independent lock contender acquired the lock")


def inode(info):
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("freeze lock must be a regular file")
    return os.major(info.st_dev), os.minor(info.st_dev), info.st_ino


def require_lock(proc, descriptor, path):
    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        expected = inode(os.fstat(fd))
        held = proc / "fd" / str(descriptor)
        if inode(held.stat()) != expected:
            raise ValueError(f"freeze fd {descriptor} has the wrong lock inode")
        # fdinfo is specific to this open file description. Its lock record
        # uses the superblock device, which can differ from stat on Btrfs.
        # Compare devices through stat above and match the inode here.
        lines = (proc / "fdinfo" / str(descriptor)).read_text().splitlines()
        records = [int(match[1]) for line in lines if (match := LOCK.fullmatch(line))]
        if expected[2] not in records:
            raise ValueError(f"freeze fd {descriptor} does not own its exclusive FLOCK")
        require_busy(fd)
        if inode(path.lstat()) != expected or inode(held.stat()) != expected:
            raise ValueError(f"freeze fd {descriptor} lock identity changed during observation")
    finally:
        os.close(fd)


def observation():
    if show(TIMER, "LoadState", "ActiveState") != {"LoadState": "loaded", "ActiveState": "inactive"}:
        raise ValueError("indexing timer must be loaded and stopped")
    require_quiescent(RUNNER)
    require_no_batch()
    state = show(FREEZE, "LoadState", "ActiveState", "SubState", "MainPID", "InvocationID", "ControlGroup")
    invocation = state["InvocationID"]
    pid = int(state["MainPID"])
    if (not INVOCATION.fullmatch(invocation) or invocation == "0" * 32 or pid <= 0
            or not state["ControlGroup"].startswith("/")
            or (state["LoadState"], state["ActiveState"], state["SubState"]) != ("loaded", "active", "running")):
        raise ValueError("managed indexing freeze has no active invocation")
    proc = Path("/proc") / str(pid)
    start = (proc / "stat").read_bytes().rsplit(b")", 1)[1].split()[19]
    environment = (proc / "environ").read_bytes().split(b"\0")
    if [item for item in environment if item.startswith(b"INVOCATION_ID=")] != [
        b"INVOCATION_ID=" + invocation.encode("ascii"),
    ]:
        raise ValueError("freeze process does not belong to the reported invocation")
    if "0::" + state["ControlGroup"] not in (proc / "cgroup").read_text().splitlines():
        raise ValueError("freeze process does not belong to the reported unit cgroup")
    return proc, invocation, start


def verify(repo, expected_invocation=None):
    base = Path(os.environ.get("GENESIS_HOME") or Path.home() / ".genesis")
    if not base.is_absolute():
        raise ValueError("GENESIS_HOME must name the absolute lock namespace")
    digest = hashlib.sha1(os.fsencode(repo.resolve(strict=True)), usedforsecurity=False).hexdigest()[:16]
    locks = base / "locks"
    first = observation()
    proc, invocation, start = first
    if expected_invocation is not None and expected_invocation != invocation:
        raise ValueError("freeze invocation differs from the pre-cutover check")
    for _ in range(2):
        require_lock(proc, 8, locks / "code-intel-runner.lock")
        require_lock(proc, 9, locks / f"code-intel-{digest}.lock")
        if observation() != first:
            raise ValueError("freeze identity changed during observation")
    return {"invocation_id": invocation, "main_pid": int(proc.name), "start_ticks": int(start),
            "lock_directory": str(locks)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expect-invocation", help="invocation recorded before cutover")
    args = parser.parse_args()
    try:
        result = verify(Path(__file__).resolve().parents[1], args.expect_invocation)
    except (OSError, subprocess.SubprocessError, IndexError, RuntimeError, ValueError) as error:
        print(f"freeze check refused: {error}", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
