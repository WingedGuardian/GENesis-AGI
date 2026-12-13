"""Reaper-archive recognition for the zero-drop sweep.

A worktree the reaper has archived (tree saved as a tarball under the trash
directory, registration locked with the reaper's archive marker) is not
stranded work left at that path, and not an unreadable worktree to hold
forever: it is provably archived, so its finding resolves. Every other
unreadable registration keeps the hold. Extracted from
``zero_drop_worker`` next to the observer that consumes it; the worker
re-exports the names.
"""

from __future__ import annotations

import os
from pathlib import Path

# The reaper's ARCHIVE ANCHOR, as written by `scripts/worktree_lifecycle.py`
# (`_trash_worktree` and the failed-recovery relock in `_restore_from_dir`):
#     archived by the reaper -> <entry>; recover with --recover
# The writer is a stdlib-only script that cannot import this package, so the
# prefix is restated here and a contract test drives the REAL writer into this
# reader rather than trusting the two spellings to stay aligned.
REAPER_ARCHIVE_LOCK_PREFIX = "archived by the reaper -> "
REAPER_ARCHIVE_LOCK_SUFFIXES = (
    "; recover with --recover",
    "; recovery did not complete, still recoverable with --recover",
)
REAPER_ARCHIVE_SUFFIX = ".tar.gz"


def _default_trash_dir() -> Path:
    """The reaper's trash directory, resolved EXACTLY as the writer resolves it
    (`Path.home()`, not `genesis_home()`). Two resolutions could disagree under
    GENESIS_HOME, and a reader looking in the wrong place would hold every
    archived worktree again — safe, but the defect this exists to fix."""
    return Path.home() / ".genesis" / "worktree-trash"


def _is_reaper_archive(wt: dict, trash_dir: Path) -> bool:
    """True ONLY on positive evidence that this registration is a reaper archive.

    The sweep HOLDS a worktree it cannot read, deliberately: `prunable`, and a
    failing `status`, are byte-identical between a DELETED directory and an
    UNREACHABLE one (a moved-aside directory, an unmounted volume), and resolving
    would destroy the acknowledgement of work that still exists. None of that
    changes here. What changes is that ONE kind of missing directory can now be
    told apart by evidence an unreachable volume cannot produce: the reaper's
    own lock AND the verified tarball it names, together.

    All four must hold, and every failure answers False — which keeps HOLDING:
      * the lock reason is EXACTLY the reaper's archive marker: its prefix and
        one of its known suffixes (a prefix-only match, cut at the first
        ``;``, would read an entry named ``a;b`` as ``a``);
      * the named entry is a single plain path component (the reason is text
        anybody can write, so it may not steer the lookup outside the trash);
      * ``<trash>/<entry>.tar.gz`` is a regular file (the reason names the entry
        WITHOUT the extension — comparing verbatim reports every archive missing);
      * the worktree path itself is ABSENT. A present directory is observed
        normally: a lock does not make live, readable work disappear.

    Legacy UNCOMPRESSED trash directories are not accepted: the spec names the
    tarball, and a directory is also exactly what a moved-aside tree looks like.
    """
    reason = wt.get("locked")
    if not isinstance(reason, str) or not reason.startswith(REAPER_ARCHIVE_LOCK_PREFIX):
        return False
    rest = reason[len(REAPER_ARCHIVE_LOCK_PREFIX) :]
    entry = next(
        (rest[: -len(sfx)] for sfx in REAPER_ARCHIVE_LOCK_SUFFIXES if rest.endswith(sfx)),
        "",
    )
    if not entry or entry in (".", "..") or "/" in entry or "\0" in entry:
        return False
    path = wt.get("path")
    if not path:
        return False
    try:
        archive = trash_dir / f"{entry}{REAPER_ARCHIVE_SUFFIX}"
        if not archive.is_file():
            return False
        if not _path_absent(path):
            return False
    except (OSError, ValueError):
        return False
    return True


def _path_absent(path: str) -> bool:
    """True ONLY when ``lstat`` says the path does not exist.

    ``os.path.lexists`` answers False for EVERY ``OSError``, so an EACCES or EIO
    on a present tree would read as "gone" and resolve a finding the sweep must
    hold. Here any error other than ENOENT/ENOTDIR means "could not tell", which
    keeps holding.
    """
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return False
