"""Best-effort handoff between tools and the next model call in one conversation."""

import fcntl
import json
import os
import re
import stat
import sys
from contextlib import contextmanager
from pathlib import Path

QUEUE = ".genesis-notes.jsonl"
_LIMIT = 45_000  # one native message, below the measured truncation point
_LOST = "Genesis could not deliver all guard advisories."


@contextmanager
def _folder(event):
    cid = event.get("conversationId")
    if not isinstance(cid, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", cid):
        raise ValueError("Invalid conversation id")
    base = Path.home() / ".gemini/antigravity-cli/brain"
    if event.get("artifactDirectoryPath") != str(base / cid):
        raise ValueError("Unexpected artifact directory")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(Path.home(), flags)
    try:
        for component in (".gemini", "antigravity-cli", "brain", cid):
            child = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        if os.fstat(fd).st_uid != os.getuid():
            raise ValueError("Foreign artifact directory")
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _local(folder, filename):
    flags = os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(filename, flags, 0o600, dir_fd=folder)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            raise ValueError("Unsafe advisory file")
        yield fd
    finally:
        os.close(fd)


def _record(fd, text):
    data = json.dumps(text, ensure_ascii=False).encode() + b"\n"
    size = os.fstat(fd).st_size
    if size >= _LIMIT:
        return False
    if size and os.pread(fd, 1, size - 1) != b"\n":
        data = b"\n" + data
    if size + len(data) > _LIMIT:
        data = b"\n" + json.dumps(_LOST).encode() + b"\n"
    return os.write(fd, data) == len(data)


def append(event, note, *, unknown=None):
    if not note:
        return
    try:
        with _folder(event) as folder, _local(folder, QUEUE) as queue:
            if unknown is None:
                _record(queue, note)
                return
            with _local(folder, ".genesis-seen.jsonl") as seen:
                if json.dumps(unknown, ensure_ascii=False).encode() in os.read(seen, _LIMIT).splitlines():
                    return
                if _record(queue, note):
                    _record(seen, unknown)
    except (OSError, ValueError):
        print(_LOST, file=sys.stderr)


@contextmanager
def drain(event):
    """Hold the lock through stdout flush. A failed flush leaves the batch intact."""
    started = False
    try:
        with _folder(event) as folder, _local(folder, QUEUE) as queue:
            notes = []
            raw = os.read(queue, _LIMIT + 256)
            for line in raw.split(b"\n"):
                if not line:
                    continue
                try:
                    text = json.loads(line)
                    if not isinstance(text, str) or not text.strip() or "\0" in text or len(text.encode()) >= _LIMIT:
                        raise ValueError
                    notes.append(text)
                except (ValueError, RecursionError):
                    notes.append(_LOST)
            if len(raw) >= _LIMIT and _LOST not in notes:
                notes.append(_LOST)
            started = True
            yield notes
            os.ftruncate(queue, 0)
    except (OSError, ValueError):
        if started:
            raise
        yield [_LOST]
