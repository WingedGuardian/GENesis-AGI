"""Run-scoped DuckDB spill folders, owned by the process that launches a run.

Stdlib only: the launcher runs outside the capped scope and must not import
``query`` (which imports duckdb at module top).

Each capped run gets ``<root>/ta-runs/run-<token>``, created already locked: the
lock is taken on ``.new-<token>`` before the rename gives it its ``run-`` name, so
a ``run-*`` folder is never visible unlocked. The launcher passes the lock fd to
the run's scope (one open file description, so the lock holds while any holder
lives) and removes the folder after the run is reaped, however it ended. A
folder whose launcher was itself killed is removed by a later ingest's sweep once
its lock is free. Nothing outside ``ta-runs`` is ever inspected, except the
one-time legacy pass at the default root (see ``_legacy``).
"""

from __future__ import annotations

import fcntl
import os
import shutil
import stat
import time
from pathlib import Path

#: The run folder the launcher hands its scope child (an absolute path).
SPILL_ENV = "GENESIS_TRANSCRIPT_SPILL_DIR"
_OVERRIDE = "TA_DUCKDB_TMP"
NAMESPACE = "ta-runs"
_LOCK = ".lock"
# Folders removed per sweep, with a pause between: one burst of large deletes
# stalls a btrfs host's filesystem commit; the rest go on later sweeps.
_SWEEP_MAX = 25
_SWEEP_PAUSE_S = 0.2
# Legacy folders from before run folders existed are removed only once they are
# older than any run can live (the capped scope's RuntimeMaxSec is 1 h).
_LEGACY_MIN_AGE_S = 2 * 3600


def _default_root() -> Path:
    return Path.home() / "tmp/transcript-analytics/duckdb"


def root() -> Path:
    """The spill root (``TA_DUCKDB_TMP`` or the default), created and validated."""
    path = Path(os.environ.get(_OVERRIDE, _default_root())).absolute()
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, os.getuid()):
        raise ValueError("DuckDB temporary root is not an owned directory")
    if info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX:
        raise ValueError("DuckDB temporary root is writable without the sticky bit")
    return path


def _private_dir(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077


def namespace(base: Path) -> Path:
    """``<root>/ta-runs``: the only directory a sweep enumerates."""
    ns = base / NAMESPACE
    ns.mkdir(mode=0o700, exist_ok=True)
    if not _private_dir(ns):
        raise ValueError("spill namespace is not a private, owned directory")
    return ns


def new_run(ns: Path, token: str) -> tuple[Path, int]:
    """Create ``run-<token>`` with its lock already held; returns (folder, lock fd)."""
    staging = ns / f".new-{token}"
    staging.mkdir(mode=0o700)
    fd = -1
    try:
        fd = os.open(staging / _LOCK, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        folder = ns / f"run-{token}"
        os.rename(staging, folder)
    except BaseException:
        if fd != -1:
            os.close(fd)
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return folder, fd


def handed_run(base: Path, value: str) -> Path:
    """Validate the run folder a launcher handed this process; never creates one."""
    path = Path(value)
    try:
        if not path.is_absolute() or path.parent != base / NAMESPACE:
            raise ValueError("spill folder is not a run under the spill namespace")
        if not _private_dir(path.parent) or not _private_dir(path):
            raise ValueError("spill folder is not a private, owned directory")
    except OSError as exc:
        raise ValueError(f"spill folder is unreadable: {exc}") from None
    return path


def remove_held(path: Path) -> None:
    """Remove a run folder whose lock the caller holds, the lock file last.

    ``rmtree`` deletes in directory order, so an interrupted removal could leave
    a folder without its lock, which no sweep would ever take. Here an
    interruption leaves at worst the lock file, still free for the next sweep."""
    with os.scandir(path) as entries:
        for entry in entries:
            if entry.name == _LOCK:
                continue
            if entry.is_dir(follow_symlinks=False):
                shutil.rmtree(entry.path)
            else:
                os.unlink(entry.path)
    os.unlink(path / _LOCK)
    os.rmdir(path)


def remove_run(path: Path) -> bool:
    """Remove a run folder whose lock no process holds. The one ownership test.

    True only after the folder is gone; a held or missing lock, or any error,
    leaves it and returns False."""
    try:
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            return False
        fd = os.open(path / _LOCK, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        remove_held(path)
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def sweep() -> int:
    """Remove run folders whose lock is free, then legacy folders; returns how many.

    Bounded at ``_SWEEP_MAX`` successful removals, paced. A failed removal is
    skipped and not counted."""
    base = root()
    ns = namespace(base)
    removed = 0
    for entry in sorted(ns.glob("run-*")):
        if removed >= _SWEEP_MAX:
            break
        if remove_run(entry):
            removed += 1
            time.sleep(_SWEEP_PAUSE_S)
    if _OVERRIDE not in os.environ:
        removed += _legacy(base, _SWEEP_MAX - removed)
    return removed


def _legacy(base: Path, budget: int) -> int:
    """Folders older versions left directly under the default root.

    Runs only when the root is the module's own default, a directory only
    transcript analytics creates; never under an override, which may be shared.
    Nothing creates ``private-*`` there any more, so the pass empties out."""
    removed = 0
    now = time.time()
    for entry in sorted(base.glob("private-*")):
        if removed >= budget:
            break
        try:
            info = entry.lstat()
            if (
                not stat.S_ISDIR(info.st_mode)
                or info.st_uid != os.getuid()
                or now - info.st_mtime < _LEGACY_MIN_AGE_S
            ):
                continue
            shutil.rmtree(entry)
        except OSError:
            continue
        removed += 1
        time.sleep(_SWEEP_PAUSE_S)
    return removed
