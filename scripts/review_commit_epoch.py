"""Worktree commit identity and read-only post-commit hook verification."""

from __future__ import annotations

import hashlib
import os
import re
import stat
import subprocess
from pathlib import Path

_REFLOG_TAIL_BYTES = 4096
_MAX_HOOK_BYTES = 1024 * 1024
_HEAD = re.compile(rb"(?:[0-9a-f]{40}|[0-9a-f]{64})")


def _metadata(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def read_regular(path: Path, limit: int, *, tail: bool = False) -> tuple[bytes, tuple[int, ...]] | None:
    """Read bounded bytes from one stable regular file."""
    if not path.is_absolute():
        return None
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or (not tail and before.st_size > limit):
            return None
        with os.fdopen(fd, "rb", closefd=False) as stream:
            if tail:
                stream.seek(max(0, before.st_size - limit))
            data = stream.read(limit + 1)
        metadata = _metadata(before)
        if len(data) > limit or _metadata(os.fstat(fd)) != metadata or _metadata(path.stat()) != metadata:
            return None
        return data, metadata
    finally:
        os.close(fd)


def current_epoch(cwd: str | None, *, env: dict[str, str], timeout: float) -> str | None:
    """Fingerprint the readable, file-backed HEAD reflog of the selected worktree."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-path", "logs/HEAD", "--verify", "HEAD"],
            cwd=cwd, env=env, timeout=timeout, capture_output=True,
        )
        if result.returncode or not isinstance(result.stdout, bytes):
            return None
        log, head = result.stdout.removesuffix(b"\n").rsplit(b"\n", 1)
        if not _HEAD.fullmatch(head):
            return None
        sample = read_regular(Path(os.fsdecode(log)), _REFLOG_TAIL_BYTES, tail=True)
    except (OSError, ValueError):
        return None
    if sample is None:
        return None
    data, metadata = sample
    last = data.removesuffix(b"\n").rsplit(b"\n", 1)[-1].split(b" ", 2)
    if not data.endswith(b"\n") or len(last) != 3 or not _HEAD.fullmatch(last[0]) or last[1] != head:
        return None
    # Size and file identity distinguish appends even when two reflog records
    # name the same objects and contain identical text.
    payload = b"\0".join((log, head, repr(metadata).encode(), data))
    return "v1:" + hashlib.sha256(payload).hexdigest()


def verified_post_commit(cwd: str, trusted_sha256: str, *, env: dict[str, str], timeout: float) -> Path | None:
    """Return Git's effective executable hook if it matches a trusted fingerprint."""
    if not re.fullmatch(r"[0-9a-f]{64}", trusted_sha256):
        return None
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-path", "hooks/post-commit"],
            cwd=cwd, env=env, timeout=timeout, capture_output=True,
        )
        if result.returncode or not isinstance(result.stdout, bytes):
            return None
        path = Path(os.fsdecode(result.stdout.removesuffix(b"\n")))
        if not path.is_absolute():
            return None
        sample = read_regular(path, _MAX_HOOK_BYTES)
        if (
            sample is not None
            and hashlib.sha256(sample[0]).hexdigest() == trusted_sha256
            and os.access(path, os.X_OK)
            and _metadata(path.stat()) == sample[1]
        ):
            return path
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return None
