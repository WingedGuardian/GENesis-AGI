#!/usr/bin/env python3
"""Worktree lifecycle manager — archives stale worktrees; can expire merged archives.

A worktree is only ever touched when it is unused, unlocked, has no paused Git
operation, and contains no nested worktree. Past those protections it is
ARCHIVED into the trash as a gzip tarball, together with a tombstone row. The
reaper itself never deletes a worktree. Retention is OFF: nothing schedules
``--expire-trash``, and it deletes nothing unless an operator passes an explicit
window (``TRASH_RETENTION_DAYS`` is None). When run with one it expires clean
MERGED archives — archive first, then its registration anchor; see
``_expire_trash`` for why that order is the safety property. Turning retention
on waits for a predicate that proves redundancy from the archive's own content
(issue #2504): the archive-time metadata this one reads is not a losslessness
proof. UNMERGED archives, and merged ones that held uncommitted changes, are
never expired.

That is a deliberate reversal of an earlier design that deleted merged
worktrees outright. The reason is that a worktree can hold the only surviving
trace of the session that produced it: MEASURED 2026-09-10, the session that
authored PR #1702 has no ``cc_sessions`` row and no transcript in any of 532 CC
project directories, so its commits are the entire record of its existence.
Whether a piece of context will matter later is not a judgement a daily timer
is in a position to make, and the storage does not justify guessing — the 192
worktrees present that day were ~11 GB raw, ~2.9 GB archived, against 265 GB
free.

That reasoning still decides what the REAPER does, and it still holds for every
UNMERGED archive, which is never auto-expired, and for a merged archive that
held uncommitted changes. A clean MERGED archive should duplicate main, and
keeping it for ever also keeps its locked registration alive indefinitely, so
those grow without bound alongside the trash. The owner ruled for retention of
clean merged archives (2026-09-26/27), but it stays off until "clean" and
"merged" are proven from the archive at expiry time (#2504). The tombstone
index is kept.

Two lanes remain. They differ in WHEN, in the label they carry, and in
retention (only clean MERGED archives are eligible, and retention is off, #2504):

  MERGED (7+ days idle)     merged AND clean: content is also in main, so it drains sooner
  UNMERGED (14+ days idle)  may be the only copy, so it is held longer

A merged worktree with uncommitted changes takes the UNMERGED lane: no merge
verdict covers edits that were never committed (see `_classify`).

Between day 7 and day 14 an unmerged worktree reports as ``at_risk``: a
bounded, draining window that surfaces work about to be archived, rather than a
list that grows forever.

A detached-HEAD worktree (no branch) is judged by whether its HEAD commit is
already in main; without this it would default to branch "unknown" and never be
considered at all.

Every fate is decided in one place (``_classify`` / ``classify_all``) and merely
carried out by ``main``. ``--report-json`` renders that same classification, so
a dashboard cannot describe a worktree one way while the reaper treats it
another.

Usage:
    worktree_lifecycle.py                    # Run: archive stale worktrees
    worktree_lifecycle.py --dry-run          # Show what would happen
    worktree_lifecycle.py --report-json      # Classify everything, change nothing
    worktree_lifecycle.py --no-network       # Skip the one gh call (faster, safe)
    worktree_lifecycle.py --list-trash       # Show archives with age, lane, size
    worktree_lifecycle.py --recover <name>   # Restore an archived worktree
    worktree_lifecycle.py --expire-trash --retention-days N  # Expire clean MERGED archives (off by default)
    worktree_lifecycle.py --release-stale-claims  # Drop claims of dead sessions

Run daily by the genesis-disk-hygiene.timer systemd unit (via
scripts/disk_hygiene.sh, alongside disk_reclaim.py). Also runnable by hand.

Stdlib-only (no genesis package imports) — disk_hygiene.sh falls back to the
system python3 when the venv is absent, so an import from the genesis package
would break the reaper on exactly the box that needs it. Uses gh CLI for PR
status.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import threading
import time
import zlib
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

# Two lanes, by whether the work is already in main (owner ruling 2026-09-10).
# MERGED work is a duplicate of main, so it drains fast. UNMERGED work may be the
# only copy, so it is held longer before archiving AND its archive is never
# auto-expired. Retention of clean merged archives is off by default (#2504).
MERGED_STALE_DAYS = 7
UNMERGED_STALE_DAYS = 14
STALE_DAYS = UNMERGED_STALE_DAYS  # back-compat alias (the conservative bound)

# Nothing here is ever deleted, so a reaped worktree is compressed instead.
# gzip, not xz, and the reason is measured rather than habitual: on a 58 MB
# worktree from this install (2026-09-10) xz preset 6 gave 10.6 MB in 46.6s
# while gzip gave 14.9 MB in 6.6s. Across the 192 worktrees present that day
# xz would buy ~0.9 GB for ~2 extra hours of CPU, against 265 GB free. When
# disk is the abundant resource and time is not, the weaker ratio is correct.
COMPRESS_LEVEL = 6

# Append-only, one JSON object per reaped worktree, never rewritten. It exists
# so the trash is GREPPABLE: answering "which branch touched X" from the
# archives alone would mean unpacking every one of them. Kilobytes, and it
# outlives the archive it describes.
TOMBSTONE_INDEX = Path.home() / ".genesis" / "worktree-tombstones.jsonl"

# The classification, cached for readers that cannot afford to compute it.
# MEASURED 2026-09-10: classifying the 191 linked worktrees on this install cost
# 20s without the network check and 48s with — dominated by seven `git rev-parse`
# calls per worktree in the in-progress check. That is not a session-start or a
# web-request budget, so the session-context block and the dashboard board both
# read THIS file instead of re-deriving. One producer, so they cannot disagree.
BOARD_CACHE = Path.home() / ".genesis" / "worktree-board.json"
TRASH_DIR = Path.home() / ".genesis" / "worktree-trash"


# Private modes for everything this module writes into the trash. A reaped
# worktree is a verbatim copy of someone's working tree, which routinely holds a
# 0600 `.env`, an SSH key, or a token. Rolling that into a tarball created under
# a normal 022 umask republishes it at 0644, and the containing directory at
# 0755, so a secret that was private in the worktree becomes readable to every
# local account the moment it is archived. The archive must be no more readable
# than the least readable thing it can contain.
_PRIVATE_DIR_MODE = 0o700
_PRIVATE_FILE_MODE = 0o600


class WorktreeScanError(RuntimeError):
    """Enumeration FAILED, as distinct from finding nothing.

    These two were the same value — an empty list — and that is the whole bug.
    A timed-out or erroring ``git worktree list`` produced exactly what a healthy
    repository with no linked worktrees produces, so the board and the JSON
    report published a valid-looking EMPTY view and exited 0. Every worktree then
    reads as gone: not flagged as unknown, not stale, simply absent, until some
    later run happens to succeed. A monitoring surface that reports "nothing"
    when it means "I could not look" is worse than one that reports an error,
    because nothing downstream can tell the difference.
    """



# Ambient git LOCATION overrides. `git rev-parse --local-env-vars` lists these as
# repository-local and they beat `-C`, so with GIT_DIR or GIT_COMMON_DIR exported
# for another repository every git call answers for THAT repository.
#
# Applied to the BUNDLE path specifically, and the reason is the failure shape
# rather than tidiness: everywhere else a redirected repo makes a command FAIL,
# which is noisy and recoverable. Here it would SUCCEED and write another
# project's history into this archive — a wrong archive that verifies, which is
# the one outcome no later check can catch. The remaining call sites in this file
# are unchanged and unaudited for this; that is tracked separately rather than
# swept into a review round about the archive.
_GIT_LOCATION_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")


def _git_env() -> dict[str, str]:
    """The environment with git's repository-location overrides removed, and
    git's optional locks off.

    The locks matter because this script MEASURES mtimes. `git status` takes an
    `index.lock` to refresh the index opportunistically, which moves the mtime
    of the `.git` directory it runs in. For a repository nested inside a
    worktree that directory is inside the tree, where the activity walk reads
    it, so the reaper's own probe made an idle worktree read as active on every
    later run (MEASURED: 20.0, 0.0, 0.0 days across three probes). Inherited by
    the git processes a status spawns for submodules.
    """
    env = dict(os.environ)
    for var in _GIT_LOCATION_VARS:
        env.pop(var, None)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


def _scratch_dir_for(stored: Path) -> Path:
    """The temporary extraction directory for ``stored``, with a BOUNDED name.

    Prepending a prefix to the full archive filename can exceed the 255-byte
    component limit ext4 and most Linux filesystems enforce, and the asymmetry is
    the worst available: the archive is created SUCCESSFULLY and can then never
    be opened, because `mkdir` raises ENAMETOOLONG on a name derived from a name
    that already fit. A fixed-width digest makes "archivable" and "recoverable"
    the same set. The archive's own name identifies it; this directory is
    transient and only has to be unique.

    A function rather than an inline expression so a test can assert the REAL
    derivation — recomputing the formula in the test would pass against any
    implementation, including the broken one.
    """
    digest = hashlib.sha256(stored.name.encode("utf-8", "surrogateescape")).hexdigest()[:24]
    return TRASH_DIR / f".extract-{digest}"


def _default_branch(repo_root: Path) -> str:
    """The repository's default branch, asked of the remote rather than assumed.

    Hardcoding "main" would silently mis-narrow the merged-PR query on any fork
    or mirror whose default differs, and a mis-narrowed query returns nothing —
    which reads as "not merged" and is the safe direction, but for the wrong
    reason and invisibly. Falls back to "main" only when the question cannot be
    answered at all.
    """
    head = _run_git(repo_root, ["symbolic-ref", "--short", "refs/remotes/origin/HEAD"], timeout=15)
    if head:
        name = head.strip().removeprefix("origin/")
        if name:
            return name
    return "main"


def _run_git(repo_root: Path, args: list[str], *, timeout: int) -> str | None:
    """Run git, returning stdout on success and None on any failure.

    Decoded with ``surrogateescape``: with ``core.quotePath=false`` git prints a
    path as raw bytes, and a strict decode of a non-UTF-8 name RAISED out of this
    helper, which the scan does not catch, so one such filename in any worktree
    ended the whole run. Surrogates round-trip through ``os.fsencode`` to the
    same path.
    """
    try:
        result = subprocess.run(
            ["git", *args], capture_output=True, text=True, errors="surrogateescape",
            cwd=str(repo_root), timeout=timeout, env=_git_env(),
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return None
    return result.stdout if result.returncode == 0 else None


def _run_git_rc(cwd: Path, args: list[str], *, timeout: int) -> tuple[int | None, str]:
    """`_run_git` that keeps the exit status: ``(returncode, stdout)``.

    ``returncode`` is None when git could not be run or did not finish. For the
    probes whose answer has THREE states: `rev-parse --verify -q` exits 1 when the
    ref or object is absent and 128 when the repository itself cannot be read
    (MEASURED, git 2.43), so only a 1 proves absence.
    """
    try:
        result = subprocess.run(
            ["git", *args], capture_output=True, text=True, errors="surrogateescape",
            cwd=str(cwd), timeout=timeout, env=_git_env(),
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return None, ""
    return result.returncode, result.stdout


def _run_git_bytes(repo_root: Path, args: list[str], *, timeout: float) -> bytes | None:
    """`_run_git` without decoding: stdout as bytes on success, None on failure.

    For NUL-delimited output, where text mode is wrong twice over: its newline
    translation rewrites a carriage return INSIDE a path, so the parsed name is
    not the file on disk.
    """
    try:
        result = subprocess.run(
            ["git", *args], capture_output=True,
            cwd=str(repo_root), timeout=timeout, env=_git_env(),
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return None
    return result.stdout if result.returncode == 0 else None


class _ProbeFailed(Exception):
    """A strict activity probe could not get an answer.

    Raised only when the caller asked for ``strict``: at archive time an
    unanswered probe, or a path that exists but cannot be read, must not read
    as "idle", while classification degrades to whatever it could read.
    """


#: Wall-clock seconds the nested-repository probes may spend in one scan, across
#: every worktree. Depth alone does not bound them: each level can report many
#: nested repositories, and each is more git calls.
_NESTED_PROBE_BUDGET_S = 300.0

#: The monotonic instant that budget runs out. `main` sets it once per scan.
#: None means no budget is running, so a caller of these functions alone (a
#: test, a one-off) is never starved by how long ago the module was imported.
_nested_probe_deadline: float | None = None


def _reset_nested_probe_budget() -> None:
    global _nested_probe_deadline
    _nested_probe_deadline = time.monotonic() + _NESTED_PROBE_BUDGET_S


def _nested_probe_timeout(strict: bool) -> float | None:
    """The timeout for the NEXT nested git call, or None when the budget is spent.

    Recomputed before every call from one deadline, so no call can run past it
    and nothing is charged twice: a call's timeout is at most what is left, so
    the calls together cannot exceed the budget, however they nest. With the
    budget spent a ``strict`` probe raises, so the archive step holds the
    worktree instead of reading what it could not check as idle.
    """
    if _nested_probe_deadline is None:
        return 60.0
    left = _nested_probe_deadline - time.monotonic()
    if left <= 0:
        if strict:
            raise _ProbeFailed("the nested-repository probe budget is spent")
        return None
    return min(60.0, left)


def _mtime(path: Path, *, strict: bool) -> float:
    """``path``'s own mtime (lstat), 0.0 if it does not exist.

    Any OTHER failure -- a permission error, an I/O error -- raises
    `_ProbeFailed` when ``strict``: a path that is there but unreadable is not
    evidence of idleness. Classification reads it as 0.0, as before.
    """
    try:
        return path.lstat().st_mtime
    except (FileNotFoundError, NotADirectoryError):
        return 0.0
    except OSError as e:
        if strict:
            raise _ProbeFailed(f"cannot read {path}: {e}") from e
        return 0.0


def _nested_worktrees_under(wt_path: Path, repo_root: Path) -> list[str]:
    """Registered worktrees living INSIDE ``wt_path``, read fresh from git.

    Read at act time rather than reused from the classification snapshot,
    because the hazard is a worktree created DURING the scan — a snapshot taken
    before it existed cannot show it.

    Fails CLOSED in the sense that matters: if git cannot be enumerated, the
    caller is told there may be nested worktrees rather than that there are
    none, so an unanswerable question stops the move instead of permitting it.
    """
    try:
        wts = _list_worktrees(repo_root)
    except WorktreeScanError:
        return [f"<enumeration failed: refusing to move {wt_path.name}>"]
    parent = os.path.realpath(str(wt_path))
    found = []
    for wt in wts:
        other = os.path.realpath(str(wt.get("path", "")))
        if other != parent and other.startswith(parent + os.sep):
            found.append(other)
    return found


def _fsync_path(path: Path) -> None:
    """Flush a file or DIRECTORY to stable storage.

    Directories need this too, and that is the half that is easy to miss: an
    ``os.replace`` makes a name atomically VISIBLE, which is not the same as
    making it DURABLE. Without fsyncing the containing directory a power loss
    can replay the source deletion while losing the rename that published the
    archive.

    Best effort by design — a filesystem that refuses to fsync a directory
    (some network mounts) must not turn archiving into a hard failure, since the
    fallback is merely the durability we had before this existed.
    """
    flags = getattr(os, "O_DIRECTORY", 0) if path.is_dir() else 0
    try:
        fd = os.open(str(path), os.O_RDONLY | flags)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)
LOG_DIR = Path.home() / ".genesis" / "logs"

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _log(msg: str) -> None:
    """Print a timestamped log line to stdout (captured by cron)."""
    ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S")
    print(f"{ts} {msg}", flush=True)


def _repo_root() -> Path:
    """Resolve the repo root from this script's location."""
    here = Path(__file__).resolve()
    # scripts/worktree_lifecycle.py → repo root is ../
    return here.parent.parent


def _find_processes_in_dir(dir_path: str) -> list[int]:
    """Return PIDs whose CWD is inside ``dir_path``.

    THIS PROCESS AND ITS PARENT COUNT. They used to be excluded, which is wrong
    for the documented hand-run: `python scripts/worktree_lifecycle.py` invoked
    from inside a cold unmerged worktree has its own cwd — and its shell's — in
    the very directory being considered, so the one process that certainly IS
    using it was the one process guaranteed not to be seen. Entering a directory
    does not refresh any mtime either, so an otherwise idle 14-day-old worktree
    satisfies the staleness test while somebody is standing in it, and it gets
    renamed and archived out from under their shell.

    The exclusion was there so the reaper would not see itself, but a scheduled
    run has its cwd at the repository root and therefore inside NO linked
    worktree — so counting self and parent costs that run nothing and protects
    the interactive one.
    """
    pids: list[int] = []
    try:
        entries = os.listdir("/proc")
    except OSError:
        return pids
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        try:
            cwd = os.readlink(f"/proc/{pid}/cwd")
            if cwd == dir_path or cwd.startswith(dir_path + "/"):
                pids.append(pid)
        except (OSError, PermissionError, FileNotFoundError):
            continue
    return pids


def _list_worktrees(repo_root: Path) -> list[dict]:
    """Parse git worktree list --porcelain into structured data.

    Returns list of dicts with keys: path, head, branch, detached, locked.
    ``branch`` is absent for a detached HEAD (porcelain emits a bare ``detached``
    line instead), in which case ``detached`` is True. ``locked`` is True when the
    worktree is under ``git worktree lock``.
    Excludes the main worktree (bare=True or first entry).
    """
    # `-z` AND BYTES, for two different failure modes that share a cause: a path
    # is not text and is not line-structured.
    #
    #  * A NEWLINE is legal in a Unix path, and porcelain puts it INSIDE the
    #    `worktree <path>` value, so splitting on lines invents a truncated ghost
    #    path that matches nothing on disk. `-z` terminates records with NUL, so
    #    the value is unambiguous. (`git worktree list -h` documents `-z`.)
    #  * A path containing NON-UTF-8 bytes raised UnicodeDecodeError under
    #    `text=True` — BEFORE the failure normalisation below could turn it into
    #    a WorktreeScanError, so `--report-json` crashed with a traceback instead
    #    of reporting a scan failure. Reading bytes and decoding with
    #    `surrogateescape` round-trips such a path back to the filesystem intact.
    try:
        result = subprocess.run(
            ["git", "worktree", "list", "--porcelain", "-z"],
            capture_output=True, cwd=str(repo_root), timeout=10,
        )
        if result.returncode != 0:
            detail = result.stderr.decode("utf-8", "replace").strip()[:200]
            raise WorktreeScanError(
                f"git worktree list exited {result.returncode}: {detail}"
            )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as e:
        raise WorktreeScanError(f"could not enumerate worktrees: {e}") from e

    worktrees: list[dict] = []
    current: dict = {}
    is_first = True

    # With -z each attribute is its own NUL-terminated field and an EMPTY field
    # ends a record, which is the same shape the old blank-line branch handled.
    fields = result.stdout.decode("utf-8", "surrogateescape").split("\0")
    for line in fields:
        if line.startswith("worktree "):
            if current and "path" in current and not is_first:
                worktrees.append(current)
            current = {"path": line[len("worktree "):]}
        elif line.startswith("HEAD "):
            current["head"] = line[len("HEAD "):]
        elif line.startswith("branch "):
            # refs/heads/branch-name → branch-name
            ref = line[len("branch "):]
            current["branch"] = ref.removeprefix("refs/heads/")
        elif line == "detached":
            # Detached HEAD: porcelain emits a bare "detached" line and NO
            # "branch " line. Mark it so the merge check keys off the HEAD sha.
            current["detached"] = True
        elif line == "locked" or line.startswith("locked "):
            # Explicit `git worktree lock` — an operator "do not touch" signal.
            # (Porcelain emits `locked` since git 2.36; on older git the flag is
            # simply never set and such a worktree falls through to the normal
            # merged/inactive checks — degrades safe, never a hard error.)
            current["locked"] = True
        elif line == "":
            if current and "path" in current and not is_first:
                worktrees.append(current)
            is_first = False
            current = {}

    # Handle last entry (no trailing newline)
    if current and "path" in current and not is_first:
        worktrees.append(current)

    return worktrees


def _head_moved_time(log: Path, *, strict: bool) -> float:
    """When HEAD last MOVED in a repository: the timestamp of the newest entry
    in its HEAD reflog, ``log``. 0.0 if there is none.

    A COMMIT, checkout or reset leaves `git status` clean and changes no
    directory the tree walk reads, so without this a worktree used an hour ago
    read as idle once its work was committed (MEASURED: a deep edit committed
    after a 20-day backdate still read 20.0 days).

    The ENTRY's timestamp, never the file's mtime. `git gc` rewrites every
    worktree's reflog file, and the directory holding it, whether or not the
    worktree was touched: MEASURED, both read 0.0 days after a gc in the shared
    repository, for a worktree idle 20 days, while the entry kept its 20.0. Read
    as an mtime, every gc would make every worktree look active.

    And not the COMMIT timestamp (``%ct``), which says when a commit was made,
    not when this worktree last moved to it: a worktree cut from a fresh
    mainline commit would read as used.

    Only CREATION is skipped: an entry from all zeros and, on a branch, the
    `reset: moving to HEAD` git writes right after it, on the same commit
    (MEASURED); counting either would read a checkout made for nothing as use,
    and the tree walk dates creation anyway, since it writes every directory.
    Every other entry counts, including one that stays on the same commit: a
    `git switch -c` to start new work changes no file and no commit, and this
    is the only place it shows.
    """
    # Read the END of the file, and read further back whenever that end holds
    # no counted entry: one entry can outgrow any fixed tail (a commit message
    # is not bounded), and a cut entry must never be mistaken for "no entry".
    want = _REFLOG_TAIL_BYTES
    while True:
        try:
            with log.open("rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - want))
                tail = f.read()
        except (FileNotFoundError, NotADirectoryError):
            return 0.0  # no reflog: reflogs off for this repository, or never moved
        except OSError as e:
            if strict:
                raise _ProbeFailed(f"cannot read {log}: {e}") from e
            return 0.0
        whole = size <= want
        stamp = _newest_head_move(tail.split(b"\n") if whole else tail.split(b"\n")[1:])
        if stamp or whole:
            return stamp
        want *= 4


def _newest_head_move(lines: list[bytes]) -> float:
    """The timestamp of the newest counted entry in reflog ``lines`` (file
    order), 0.0 if none. See `_head_moved_time` for what counts."""
    entries = []  # (old, new, timestamp), in file order
    for line in lines:
        # `<old> <new> <name> <<email>> <unix-seconds> <tz>\t<message>`
        fields = line.split(b"\t", 1)[0].split(b" ")
        if len(fields) < 4:
            continue  # not a reflog line
        try:
            entries.append((fields[0], fields[1], float(fields[-2])))
        except ValueError:
            continue
    for i in range(len(entries) - 1, -1, -1):
        old, new, stamp = entries[i]
        if old.strip(b"0") == b"":
            continue  # creation
        if old == new and i > 0 and entries[i - 1][0].strip(b"0") == b"":
            continue  # the `reset: moving to HEAD` that follows creation
        return stamp
    return 0.0


#: How much of a reflog's end `_head_moved_time` reads. One entry is ~150 bytes,
#: so this holds hundreds of the newest, and reflogs grow without bound between
#: expiries.
_REFLOG_TAIL_BYTES = 65536


def _git_activity_time(
    worktree_path: str,
    _depth: int = 0,
    *,
    strict: bool = False,
    timeout: float = 60,
) -> float:
    """Activity in one repository that only git can locate. 0.0 if unknown.

    Two signals, each for a kind of change the directory walk in
    `_last_activity_time` cannot see:

    * CONTENT: the paths `git status` reports as changed, and their own mtimes
      (see `_path_activity`). An edit moves a file's mtime and never its
      directory's, and the walk reads directories.
    * HISTORY: when HEAD last moved (`_head_moved_time`), because a commit,
      checkout or reset leaves the status clean. A NESTED repository also counts
      its INDEX file's mtime: a commit rewrites it, which catches a commit on a
      branch whose reflog is off (``core.logAllRefUpdates=false``). The index
      and not the git directory: `git gc` and `git maintenance` in that
      repository move its git directory (MEASURED: 0.0 days after either, for a
      repository idle 20) and leave the index alone (20.0), so the directory
      would keep a stale worktree looking used for as long as maintenance runs.
      Not at the top level, where the index is refreshed by anything that
      looks at the worktree. Optional locks are off for every git call here
      (`_git_env`), so the probe itself never rewrites an index.

    Classification absorbs failures and reads them as 0.0, which can only leave
    another signal's answer standing, never invent idleness; the archive step
    re-checks. That step passes ``strict``: there a git call that fails, or a
    path that exists but cannot be read, raises `_ProbeFailed`, because an
    unanswered probe must hold the worktree, not read as idle.

    Nested repositories are descended to `_SUBMODULE_DEPTH_CAP` levels, within
    the scan-wide budget (`_nested_probe_timeout`).
    """
    newest = 0.0
    root = Path(worktree_path)

    t = timeout if _depth == 0 else _nested_probe_timeout(strict)
    if t is None:
        return newest
    # ONE path, as bytes, with only git's terminating newline removed: a path
    # may itself hold a newline or carriage return, so no line-based parse of
    # several paths can be trusted. HEAD's reflog and the index both live in
    # this repository's own git directory, linked worktrees included.
    where = _run_git_bytes(root, ["rev-parse", "--absolute-git-dir"], timeout=t)
    if where and where.endswith(b"\n") and len(where) > 1:
        git_dir = Path(os.fsdecode(where[:-1]))
        newest = _head_moved_time(git_dir / "logs" / "HEAD", strict=strict)
        if _depth > 0:
            newest = max(newest, _mtime(git_dir / "index", strict=strict))
    elif strict:
        raise _ProbeFailed(f"cannot resolve the git dir of {root}")

    # `-uall` so an untracked file deep in the tree counts; `--porcelain=v1`
    # pins the format, whose first 3 columns are status + a space. `-z` because
    # without it git C-quotes any path holding unusual bytes
    # (`"deep-\377/f.txt"` under the default `core.quotePath`), and a quoted
    # name is not a path on disk. With `-z` paths are raw and NUL-separated, and
    # a rename or copy is TWO fields: destination, then source. Read as BYTES so
    # no newline translation can rewrite a carriage return inside a path.
    t = timeout if _depth == 0 else _nested_probe_timeout(strict)
    if t is None:
        return newest
    dirty = _run_git_bytes(
        root,
        ["status", "--porcelain=v1", "-z", "-uall", "--ignore-submodules=none"],
        timeout=t,
    )
    if dirty is None:
        if strict:
            raise _ProbeFailed(f"git status failed in {root}")
        return newest
    fields = dirty.split(b"\0")
    i = examined = 0
    while i < len(fields) and examined < _DIRTY_SCAN_CAP:
        entry = fields[i]
        i += 1
        if len(entry) < 4:
            continue
        # The source of a rename or copy is the next field; skip it. It no
        # longer exists, and the directory it left is dated by the tree walk.
        if b"R" in entry[:2] or b"C" in entry[:2]:
            i += 1
        examined += 1
        newest = max(newest, _path_activity(root / os.fsdecode(entry[3:]), _depth, strict=strict))
    return newest


def _path_activity(path: Path, depth: int, *, strict: bool = False) -> float:
    """The newest mtime that shows a change to a path git reported as changed.

    Its own mtime shows an EDIT. A NESTED REPOSITORY (a submodule, or an
    untracked clone) is reported only by its top directory, whose mtime does not
    move when a file inside it changes, so its own status and history are read
    too (`_git_activity_time`, one level deeper). Creations, deletions and
    renames are not read here: they change a directory's entries, and the tree
    walk dates every directory.
    """
    newest = _mtime(path, strict=strict)
    if depth >= _SUBMODULE_DEPTH_CAP:
        return newest
    try:
        nested = not path.is_symlink() and (path / ".git").exists()
    except OSError as e:
        if strict:
            raise _ProbeFailed(f"cannot read {path}: {e}") from e
        nested = False
    if nested:
        newest = max(newest, _git_activity_time(str(path), depth + 1, strict=strict))
    return newest


#: Bound on the dirty-path scan, because a first-run worktree can report tens of
#: thousands of untracked paths and this runs per worktree. It is a real limit:
#: git sorts its output by path, so in a worktree with more changed paths than
#: this, a recent EDIT that sorts past the bound is not seen (creations,
#: deletions and renames still are, by the tree walk).
_DIRTY_SCAN_CAP = 2000

#: How many levels of nested repository `_path_activity` descends. Each level is
#: more git calls; the bound keeps a deeply nested tree from multiplying them.
_SUBMODULE_DEPTH_CAP = 3


def _tree_dirs_newest(root: Path, *, strict: bool) -> float:
    """The newest mtime of any directory in the worktree, at any depth.

    Creating, deleting or renaming an entry changes the mtime of the directory
    holding it -- and only that directory: a renamed file or folder keeps its
    own mtime, and a deleted one has none (MEASURED). So reading every directory
    dates every structural change anywhere in the tree, including ones git never
    reports: an untracked folder renamed deep in the tree, or the last untracked
    file in a folder deleted, both read 20.0 days idle before this.

    ``.git`` is skipped (its contents change under `git gc`, which is not use);
    symlinked directories are not followed. Under ``strict``, a directory that
    cannot be listed raises, so a worktree holding one is held at archive time
    on every run, with the reason on the board, until it is made readable:
    the archive itself could not read it either. MEASURED cost on the install that
    prompted this: 21,047 directories across 62 worktrees in under 3 seconds,
    the largest worktree 374.
    """
    newest = 0.0

    def _unreadable(e: OSError) -> None:
        if strict and not isinstance(e, (FileNotFoundError, NotADirectoryError)):
            raise _ProbeFailed(f"cannot list {e.filename}: {e}") from e

    for dirpath, dirnames, _files in os.walk(root, onerror=_unreadable):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        newest = max(newest, _mtime(Path(dirpath), strict=strict))
    return newest


def _last_activity_time(worktree_path: str, *, strict: bool = False) -> float:
    """Most recent evidence of activity in the worktree.

    Three signals, each covering a kind of change the others cannot see, so a
    gap in one is not papered over by hoping another catches it:

    * STRUCTURE -- a file or folder created, deleted or renamed, at any depth:
      every directory's mtime (`_tree_dirs_newest`).
    * CONTENT -- an edit to a file git does not ignore: the mtimes of the paths
      `git status` reports (`_git_activity_time`). A tracked file's edit is
      reported however deep it is. MEASURED before this existed: a worktree
      backdated 19 days with `src/genesis/memory/store.py` edited still read
      19.0 days.
    * HISTORY -- a commit, checkout or reset: when HEAD last moved, from its
      reflog (`_head_moved_time`), since those leave the status clean.

    Plus the original walk of the files in the top two levels, kept so this can
    only ever raise the answer it gave before.

    NOT SEEN, as far as found, stated rather than discovered later (none of
    these is caught by the archive-time fingerprint unless it happens during
    the scan):

    * an edit to an IGNORED file, or to one marked assume-unchanged or
      skip-worktree;
    * STAGING an old edit: the index lives outside the tree, and no file moves;
    * rewriting a file in place with identical content;
    * a commit whose committer date was set in the past (the reflog entry
      carries that date), or any commit at the top level of a repository with
      reflogs off;
    * an edit that sorts past `_DIRTY_SCAN_CAP` changed paths;
    * inside a nested repository more than `_SUBMODULE_DEPTH_CAP` levels down,
      or once the scan's nested-probe budget is spent (classification only).

    Combining by MAX is what makes each addition safe: a reading that fails
    leaves the others standing, never invents idleness. Under ``strict`` (the
    archive step) a failure raises `_ProbeFailed` instead.
    """
    latest = os.path.getmtime(worktree_path)
    root = Path(worktree_path)

    for item in root.iterdir():
        if item.name == ".git":
            continue  # Skip git internals
        try:
            mtime = item.stat().st_mtime
            if mtime > latest:
                latest = mtime
            # One level deeper
            if item.is_dir():
                for sub in item.iterdir():
                    try:
                        mtime = sub.stat().st_mtime
                        if mtime > latest:
                            latest = mtime
                    except (FileNotFoundError, NotADirectoryError):
                        continue
                    except OSError as e:
                        if strict:
                            raise _ProbeFailed(f"cannot read {sub}: {e}") from e
                        continue
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as e:
            if strict:
                raise _ProbeFailed(f"cannot read {item}: {e}") from e
            continue

    latest = max(latest, _tree_dirs_newest(root, strict=strict))
    return max(latest, _git_activity_time(worktree_path, strict=strict))


def _state_fingerprint(worktree_path: str, *, timeout: float = 60) -> str | None:
    """What git says this worktree IS -- its commit, the branch it is on, and
    its full status -- as one digest. None if git could not answer. The branch
    name catches a `git switch -c` that changes neither commit nor files.

    `_classify` reads it right after the age, before the merge verdict (which
    can wait on the network) and before every other worktree is classified;
    `_trash_worktree` reads it again just before archiving. Any difference
    means someone changed the worktree in between, which holds it whether or
    not any activity signal noticed: a backstop that does not depend on the
    signals being complete.
    """
    root = Path(worktree_path)
    head_args = ["rev-parse", "HEAD", "--symbolic-full-name", "HEAD"]
    head = _run_git_bytes(root, head_args, timeout=timeout)
    status = _run_git_bytes(
        root,
        ["status", "--porcelain=v1", "-z", "-uall", "--ignore-submodules=none"],
        timeout=timeout,
    )
    # HEAD again AFTER the status: a commit landing between the two calls would
    # otherwise pair the old HEAD with the new, clean status, which can equal
    # the classification digest. A change in between reads as "no answer",
    # which holds.
    head_after = _run_git_bytes(root, head_args, timeout=timeout)
    if head is None or status is None or head_after != head:
        return None
    return hashlib.sha256(head + b"\0" + status).hexdigest()


class _SkipNetwork(Exception):
    """Internal sentinel: method 2 was skipped because network use was refused."""


def _is_merged(ref: str, repo_root: Path, *, is_branch: bool = True) -> bool:
    """Whether a worktree's work is already in ``main`` (any method).

    Thin bool wrapper over :func:`_merge_verdict`. Kept because callers that only
    need the yes/no answer should not have to know the method names.
    """
    return bool(_merge_verdict(ref, repo_root, is_branch=is_branch))


def _merge_verdict(
    ref: str, repo_root: Path, *, is_branch: bool = True, allow_network: bool = True,
    tip: str | None = None,
) -> str:
    """Return WHICH method proved the work is in ``main`` — or "" if none did.

    One of ``"ancestor"``, ``"pr"``, ``"patch-id"``, or ``""`` (not merged).

    The method matters because only ``"ancestor"`` is safe to act on
    IRREVERSIBLY. It means the ref is genuinely reachable from main's history,
    so the commits survive any GC. The other two are inferences: ``"pr"`` trusts
    GitHub's merged flag, and ``"patch-id"`` trusts ``git cherry``, whose own
    blind spot is documented below (it omits merge commits entirely, so a unique
    merge commit reads as "no unique work"). MEASURED on this repo 2026-09-10:
    it squash-merges, so 20 of 26 merged verdicts came from ``patch-id``.
    Irreversibility must not rest on the method with a known blind spot — see
    the tombstone index, which records what a reaped worktree uniquely held.

    ``allow_network=False`` skips method 2 (the only method that hits the
    network), for callers on a latency budget. It can only ever turn a ``"pr"``
    verdict into ``""`` or ``"patch-id"``; it never invents a merged verdict.

    ``ref`` is a branch name (``is_branch=True``) or, for a detached-HEAD
    worktree, its HEAD commit SHA (``is_branch=False``).

    ``tip`` is the commit to judge instead of what ``ref`` resolves to now: trash
    expiry passes an archive's recorded head, so a branch that has since moved or
    been deleted is judged by what was archived. ``gh`` is still asked by the
    branch NAME, and the PR it returns must have merged exactly ``tip``.

    For a BRANCH, three methods in order:
    1. git merge-base --is-ancestor (fast; branch tip is an ancestor of main)
    2. gh pr list --head <branch> --state merged (handles squash merges)
    3. Zero unique commits vs main (git cherry; patch-id equivalence)

    For a DETACHED HEAD, ONLY Method 1 (true ancestor of main) is trusted; the
    patch-id method (3) and the PR method (2) are skipped. This is deliberate: a
    bare commit referenced only by the worktree HEAD has no branch protecting it,
    so reaping a merely patch-equivalent (non-ancestor) commit would let a GC
    collect it inside the recovery window; and ``git cherry`` omits merge commits
    entirely (no patch id), so a unique merge commit would be mis-read as "no
    unique work" and wrongly reaped. A true ancestor is both genuinely in main's
    history AND reachable (GC-safe). The cost is fail-safe: a detached HEAD whose
    work reached main only by squash/rebase (patch-equal but not an ancestor) is
    kept, never reaped.

    Returns "" on any error (fail-safe: an unproven ref is treated as unmerged,
    which routes it to the slower, recoverable lane).
    """
    # Method 1: git merge-base (branch ref or raw SHA) — the ONLY method for a
    # detached HEAD (see docstring: patch-id/PR methods are unsafe for a bare SHA).
    commit = tip or ref
    try:
        result = subprocess.run(
            ["git", "merge-base", "--is-ancestor", commit, "main"],
            capture_output=True, cwd=str(repo_root), timeout=10, env=_git_env(),
        )
        if result.returncode == 0:
            return "ancestor"
    except (subprocess.TimeoutExpired, FileNotFoundError):
        pass

    if not is_branch:
        return ""  # detached HEAD: ancestor-only, no patch-id/PR fallbacks

    # Method 2: gh pr list (handles squash merges) — branch heads only.
    try:
        if not allow_network:
            raise _SkipNetwork
        # VALIDATED against the base AND the merged head, not merely "a merged PR
        # once used this branch name". Branch names are reused, and a PR merged
        # into a non-default base says nothing about whether this work reached
        # main — so `--head <name>` alone can report "merged" for a branch that
        # still carries unique unmerged commits, and the 7-day merged lane would
        # then archive it a week early.
        #
        # `--base` narrows to the default branch; `mergeCommit`/`headRefOid` let
        # the CURRENT tip be compared with what was actually merged. A PR whose
        # merged head differs from the tip means work landed after the merge.
        result = subprocess.run(
            ["gh", "pr", "list", "--head", ref, "--base", _default_branch(repo_root),
             "--state", "merged", "--limit", "10", "--json", "number,headRefOid"],
            capture_output=True, text=True, errors="surrogateescape",
            # GH_REPO would point gh at another repository than the cwd's.
            cwd=str(repo_root), timeout=30,
            env={k: v for k, v in _git_env().items() if k != "GH_REPO"},
        )
        if result.returncode == 0:
            prs = json.loads(result.stdout)
            sha = tip or (_run_git(repo_root, ["rev-parse", ref], timeout=15) or "").strip()
            for pr in prs:
                # No tip to compare against is NOT a pass: without it this is the
                # name-only check that produced the false positive.
                if sha and pr.get("headRefOid") == sha:
                    return "pr"
    except (subprocess.TimeoutExpired, FileNotFoundError, json.JSONDecodeError,
            _SkipNetwork):
        pass

    # Method 3: zero unique commits (patch-id equivalence) — branch heads only.
    try:
        result = subprocess.run(
            ["git", "cherry", "main", commit],
            capture_output=True, text=True, errors="surrogateescape",
            cwd=str(repo_root), timeout=10, env=_git_env(),
        )
        if result.returncode == 0:
            # Lines starting with '+' are unique commits not in main
            unique = [line for line in result.stdout.strip().splitlines()
                      if line.startswith("+")]
            if not unique:
                return "patch-id"
    except (subprocess.TimeoutExpired, FileNotFoundError):
        pass

    return ""


# Per-worktree admin-dir markers for an in-progress Git operation. Each lives
# under the worktree's OWN git dir (git resolves them per-worktree), so a paused
# rebase/merge/cherry-pick/revert/bisect in one worktree is detectable there.
_IN_PROGRESS_MARKERS = (
    "rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD",
    "REVERT_HEAD", "BISECT_LOG", "sequencer",
)


def _is_locked_now(worktree_path: Path) -> bool:
    """True if this worktree is under ``git worktree lock`` RIGHT NOW.

    `_classify` already reads the lock from `git worktree list --porcelain`, but
    that answer is minutes old by the time a reap acts on it. A lock is the one
    protection a third party takes DURING the scan — `git worktree lock` is how a
    session declares "I am working here" — so the stale answer is wrong in
    exactly the window that matters.

    Reads the admin dir's ``locked`` file directly rather than re-running
    porcelain: one stat on a path already resolved, against a subprocess per
    worktree. Fails CLOSED — an unreadable `.git` pointer reports LOCKED, because
    the alternative is archiving a worktree whose protection we could not read.
    """
    try:
        dot_git = worktree_path / ".git"
        if dot_git.is_dir():  # the main checkout, never reaped anyway
            return False
        text = dot_git.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return True
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("gitdir:"):
            target = line[len("gitdir:") :].strip()
            if not target:
                return True
            admin = Path(target)
            if not admin.is_absolute():
                admin = (worktree_path / admin).resolve()
            return (admin / "locked").exists()
    return True


def _has_in_progress_op(worktree_path: str) -> bool:
    """True if the worktree has a paused Git operation (rebase/merge/…).

    Reaping such a worktree would destroy its sequencer state (it lives in the
    per-worktree admin dir, discarded by ``git worktree prune``), making
    ``git rebase --continue`` etc. impossible. Resolves each marker via
    ``git rev-parse --git-path`` so it hits the worktree's OWN admin dir, not the
    shared one. Fail-CLOSED: if the marker paths can't be resolved (git missing,
    timeout, or the worktree's .git is transiently unreadable/malformed), returns
    True (unknown → assume in-progress and KEEP the worktree) rather than letting a
    possibly-mid-operation worktree be reaped.
    """
    for marker in _IN_PROGRESS_MARKERS:
        try:
            # surrogateescape: the marker path runs through the worktree's admin
            # directory, which carries the worktree's own name byte for byte, and
            # a strict decode of a non-UTF-8 name raised out of the scan.
            result = subprocess.run(
                ["git", "rev-parse", "--git-path", marker],
                capture_output=True, text=True, errors="surrogateescape",
                cwd=worktree_path, timeout=10,
            )
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
            return True  # fail-closed: can't verify state → protect the worktree
        if result.returncode != 0:
            return True  # can't resolve marker path (broken/unreadable .git) → protect
        rel = result.stdout.strip()
        if not rel:
            return True  # unexpected empty path → protect rather than assume clean
        p = rel if os.path.isabs(rel) else os.path.join(worktree_path, rel)
        if os.path.exists(p):
            return True
    return False


def _has_uncommitted_changes(worktree_path: str) -> bool:
    """True if the worktree has ANY uncommitted state (tracked edits or untracked).

    Fail-CLOSED: any error returns True. A "dirty" verdict only ever holds a
    worktree for the longer 14-day window, so being wrong in this direction keeps
    it live a week longer, while being wrong the other way puts uncommitted work
    on the short clock.

    Untracked files count as dirty on purpose: a forced worktree removal deletes
    them, and an untracked file in a merged worktree is exactly the kind of
    unreferenced work that no branch protects.
    """
    # The flags are PINNED because config can hide changes from a bare status:
    # `status.showUntrackedFiles=no` drops every untracked file (MEASURED), and a
    # dirty worktree would then read clean and go back on the short clock.
    out = _run_git(
        Path(worktree_path),
        ["status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=none"],
        timeout=30,
    )
    return True if out is None else bool(out.strip())


def _dirty_patch(worktree_path: str) -> bytes:
    """A patch of tracked uncommitted changes, or b"" if none/unavailable.

    Saved alongside a trashed worktree so ``--recover`` has something to hand a
    human, since the recovery contract deliberately does not reapply dirty state.
    Untracked files are not in the patch — the trash keeps those as real files.

    BYTES, deliberately. A patch must round-trip exactly, so neither decoding nor
    an ``errors="replace"`` substitution is acceptable here: a worktree holding a
    latin-1 file would have its patch silently corrupted. It also removes the
    crash — with ``text=True`` a non-UTF-8 diff raised UnicodeDecodeError, which
    is a ValueError and so was outside every except tuple on the path; it
    propagated out of main() and every worktree after it in the list was never
    processed.
    """
    try:
        result = subprocess.run(
            ["git", "diff", "HEAD", "--binary"],
            capture_output=True, cwd=worktree_path, timeout=60,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError, ValueError):
        return b""
    return result.stdout if result.returncode == 0 else b""


# ---------------------------------------------------------------------------
# Classification — the single source of truth for both reaping and reporting
# ---------------------------------------------------------------------------

# What a worktree is, as one word. Both the reaper and the dashboard board read
# these, so a worktree can never be described one way and reaped another.
STATE_IN_USE = "in_use"            # a live process is sitting in it
STATE_PROTECTED = "protected"      # locked / mid-rebase / contains a nested worktree
STATE_FRESH = "fresh"              # touched within MERGED_STALE_DAYS
STATE_AT_RISK = "at_risk"          # unmerged or dirty, aging, NOT yet reapable  <- the alert set
STATE_REAP_MERGED = "reap_merged"  # merged, clean and old enough — archive now
STATE_REAP_UNMERGED = "reap_unmerged"  # unmerged or dirty, past the long window — trash now


def _classify(
    wt: dict, worktrees: list[dict], repo_root: Path, *,
    allow_network: bool = True, now: float | None = None,
) -> dict:
    """Decide what a worktree IS and what should happen to it. No mutation.

    The ordering matters and is not arbitrary: the cheap local protections come
    first, then the age test, and only then the merge verdict — which is the one
    step that can hit the network. A worktree younger than MERGED_STALE_DAYS is
    not reapable in EITHER lane, so returning before the verdict keeps a routine
    run from making one ``gh`` call per worktree (MEASURED 2026-09-10: 181
    linked worktrees on this install, so that ordering is the difference between
    a fast run and a multi-minute one).
    """
    now = time.time() if now is None else now
    wt_path = wt.get("path", "")
    branch = wt.get("branch")  # None for a detached HEAD
    head = wt.get("head", "")

    out = {
        "path": wt_path,
        "branch": branch or "",
        "detached": bool(wt.get("detached")),
        "head": head,
        "age_days": None,
        "merge_method": "",
        "merged": False,
        "dirty": None,
        "state": "",
        "reason": "",
        "action": "none",  # none | trash
    }

    if not wt_path or not Path(wt_path).exists():
        out["state"] = STATE_PROTECTED
        out["reason"] = "directory does not exist (ghost entry)"
        return out

    if wt.get("locked"):
        out["state"] = STATE_PROTECTED
        out["reason"] = "locked (git worktree lock)"
        return out
    if _has_in_progress_op(wt_path):
        out["state"] = STATE_PROTECTED
        out["reason"] = "in-progress or unresolvable git state (rebase/merge/broken .git)"
        return out

    wt_prefix = wt_path.rstrip("/") + os.sep
    nested = [o["path"] for o in worktrees
              if o.get("path") and o["path"] != wt_path
              and o["path"].rstrip("/").startswith(wt_prefix)]
    if nested:
        out["state"] = STATE_PROTECTED
        out["reason"] = f"contains nested worktree(s): {', '.join(nested[:3])}"
        return out

    pids = _find_processes_in_dir(wt_path)
    if pids:
        out["state"] = STATE_IN_USE
        out["reason"] = f"active processes (PIDs: {', '.join(str(p) for p in pids[:5])})"
        return out

    try:
        age_days = (now - _last_activity_time(wt_path)) / 86400
    except OSError as e:
        out["state"] = STATE_PROTECTED
        out["reason"] = f"cannot read activity time: {e}"
        return out
    out["age_days"] = round(age_days, 1)

    # Younger than the SHORTER of the two thresholds — nothing to decide yet, and
    # deciding would cost a network call per worktree.
    if age_days < MERGED_STALE_DAYS:
        out["state"] = STATE_FRESH
        out["reason"] = f"activity {age_days:.0f}d ago (< {MERGED_STALE_DAYS}d)"
        return out

    # What git says this worktree is, NOW: before the merge verdict, which can
    # wait on the network, and before the rest of the scan. The archive step
    # compares it, so a change made in between holds the worktree.
    out["fingerprint"] = _state_fingerprint(wt_path)

    ref, is_branch = (branch, True) if branch else (head, False)
    verdict = _merge_verdict(
        ref, repo_root, is_branch=is_branch, allow_network=allow_network,
    ) if ref else ""

    # A MERGE VERDICT NEVER COVERS UNCOMMITTED WORK. Every verdict answers a
    # question about COMMITS: is the tip an ancestor of main, was its PR merged,
    # are its patches already in main. None of them sees edits that were never
    # committed, so a dirty worktree's uncommitted changes exist nowhere else
    # whatever the verdict says. The vacuous case makes this concrete: a branch
    # that never got a commit of its own has a main commit as its tip, so the
    # ancestry test passes with nothing merged, and the same holds for a branch
    # stacked on a squash-merged PR head (patch-id). So a dirty worktree always
    # waits the longer unmerged window, and only a CLEAN one drains on the merged
    # clock: one that holds nothing `git status` can see. (Ignored files and
    # assume-unchanged or skip-worktree edits are invisible to it, as before.)
    out["dirty"] = _has_uncommitted_changes(wt_path)
    held = verdict if verdict and out["dirty"] else ""
    if held:
        verdict = ""
    out["merge_method"] = verdict
    out["merged"] = bool(verdict)

    if not verdict:
        what = f"uncommitted changes on work merged via {held}" if held else "unmerged"
        if age_days < UNMERGED_STALE_DAYS:
            out["state"] = STATE_AT_RISK
            out["reason"] = (
                f"{what}, {age_days:.0f}d cold — reaped to trash at "
                f"{UNMERGED_STALE_DAYS}d"
            )
            return out
        out["state"] = STATE_REAP_UNMERGED
        out["action"] = "trash"
        out["reason"] = f"{what} and {age_days:.0f}d cold (>= {UNMERGED_STALE_DAYS}d)"
        return out

    out["state"] = STATE_REAP_MERGED
    out["action"] = "trash"
    out["reason"] = f"merged via {verdict}, {age_days:.0f}d cold"
    return out


def classify_all(
    repo_root: Path, *, allow_network: bool = True,
) -> list[dict]:
    """Classify every linked worktree. The board and the reaper both call this."""
    worktrees = _list_worktrees(repo_root)
    return [
        _classify(wt, worktrees, repo_root, allow_network=allow_network)
        for wt in worktrees
    ]


# ---------------------------------------------------------------------------
# Archiving + the tombstone index
# ---------------------------------------------------------------------------

ARCHIVE_SUFFIX = ".tar.gz"

# The lock reason that marks a registration as an ARCHIVE ANCHOR. Built in one
# place because two readers parse it: expiry here, and the stranded-work sweep
# (`session_awareness/zero_drop_worker.py`, which cannot import this script and
# restates the prefix; a contract test drives this writer into that reader). The
# entry is named WITHOUT its `.tar.gz` extension.
ARCHIVE_LOCK_PREFIX = "archived by the reaper -> "
ARCHIVE_LOCK_SUFFIXES = (
    "; recover with --recover",
    "; recovery did not complete, still recoverable with --recover",
)


def _archive_lock_reason(entry: str, *, recovery_failed: bool = False) -> str:
    return f"{ARCHIVE_LOCK_PREFIX}{entry}{ARCHIVE_LOCK_SUFFIXES[1 if recovery_failed else 0]}"


def _archive_path(trash_path: Path) -> Path:
    """Sibling archive for a trash entry. Built by APPENDING, not by replacing a
    suffix — entry names embed a date and can contain dots, and
    ``Path.with_suffix`` would eat the last segment of one."""
    return Path(str(trash_path) + ARCHIVE_SUFFIX)


def _sidecar_meta_path(trash_path: Path) -> Path:
    """Metadata kept OUTSIDE the archive so listing never has to decompress."""
    return Path(str(trash_path) + ".meta.json")


# A COMPACTED entry: the archive's tarball, sidecar and anchor replaced by this
# stub and a `refs/archived/*` pin of its head (scripts/worktree_compaction.py).
COMPACTED_SUFFIX = ".compacted.json"
COMPACTED_BUNDLE_SUFFIX = ".compacted.bundle"
COMPACTED_FORMAT = "compacted-v1"
# Compaction's claim on the anchor it is removing, kept in that registration's
# admin directory. A recovery that puts the tree back under the registration
# makes it live again, so `_reattach` removes the claim.
COMPACTION_MARK_FILE = "genesis-compaction-mark"


def _compacted_path(trash_path: Path) -> Path:
    return Path(str(trash_path) + COMPACTED_SUFFIX)


def _compress_entry(trash_path: Path, meta: dict, *, keep_source: bool = False) -> Path | None:
    """Replace a trashed directory with a gzip tarball. Returns the archive path.

    The original directory is removed ONLY after the archive is written AND read
    back with at least one member. A failure at any point leaves the uncompressed
    directory exactly where it was and returns None: compression is an
    optimisation, and it must never be the reason a recovery is impossible.
    """
    archive = _archive_path(trash_path)
    # Written to a .part first and renamed only after it verifies. A tar.gz
    # written in place is a valid-looking file for the whole time it is being
    # written, so a timer killed mid-write (or a power loss) would leave a
    # truncated archive sitting beside a source directory that the next run then
    # deletes. os.replace is atomic within a filesystem, so a reader sees either
    # no archive or a complete one.
    partial = Path(str(archive) + ".part")
    try:
        with contextlib.suppress(OSError):
            partial.unlink()
        # O_CREAT with an explicit 0600 rather than open-then-chmod: the latter
        # leaves a window in which the archive exists at the umask's mode while
        # the worktree's secrets are being written into it, and that window
        # lasts for the whole compression of a ~50 MB tree.
        fd = os.open(
            str(partial),
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
            _PRIVATE_FILE_MODE,
        )
        with os.fdopen(fd, "wb") as raw:
            with tarfile.open(fileobj=raw, mode="w:gz", compresslevel=COMPRESS_LEVEL) as tf:
                tf.add(str(trash_path), arcname=trash_path.name)
            # Inside the fdopen block and AFTER the tarfile closed, so gzip's
            # trailer is in the buffer before it is forced to disk. Verifying a
            # file that only exists in the page cache proves the bytes were
            # written, not that they survive a crash.
            raw.flush()
            os.fsync(raw.fileno())
    except (OSError, tarfile.TarError) as e:
        _log(f"WARN compress failed for {trash_path.name}: {e} — kept uncompressed")
        with contextlib.suppress(OSError):
            partial.unlink()
        return None

    # Read the archive back IN FULL before trusting it, and compare the member
    # count against the source.
    #
    # An earlier version checked `tf.next() is not None` — one member HEADER — and
    # that is not a verification. MEASURED: a 61-member archive truncated to 50%
    # passes a first-header read while a full walk raises EOFError, so the check
    # said "clean" and the source directory was then destroyed. Walking every
    # member is what forces gzip's trailing CRC32/ISIZE check, which is the only
    # thing that proves the stream is whole. EOFError is NOT an OSError and must
    # be caught explicitly — leaving it out is how the truncation escaped.
    expected = sum(1 for _ in trash_path.rglob("*")) + 1  # + the root dir member
    try:
        with tarfile.open(partial, "r:gz") as tf:
            got = sum(1 for _ in tf)
        if got < expected:
            raise tarfile.TarError(
                f"archive holds {got} members, source had {expected}"
            )
    except (OSError, tarfile.TarError, EOFError) as e:
        _log(f"WARN archive verify failed for {trash_path.name}: {e} — kept uncompressed")
        with contextlib.suppress(OSError):
            partial.unlink()
        return None

    try:
        os.replace(partial, archive)  # atomic publish, only after verification
    except OSError as e:
        _log(f"WARN could not publish archive for {trash_path.name}: {e} — kept uncompressed")
        with contextlib.suppress(OSError):
            partial.unlink()
        return None

    # Make the RENAME durable before the source is destroyed. os.replace
    # guarantees that no reader sees a half-published name; it guarantees
    # nothing about what survives a power loss. Without this the deletion below
    # can be replayed while the rename that published the archive is not, which
    # is precisely the no-loss guarantee this module exists to make.
    _fsync_path(TRASH_DIR)

    with contextlib.suppress(OSError):
        _atomic_write_text(_sidecar_meta_path(trash_path), json.dumps(meta, indent=2),
                           mode=_PRIVATE_FILE_MODE)

    if keep_source:
        _log(f"RESUME {trash_path.name}: verified archive published; source directory retained")
        return archive
    _remove_archived_source(trash_path, archive)
    return archive


def _remove_archived_source(trash_path: Path, archive: Path) -> None:
    """Normal reaping only: the verified archive precedes source cleanup."""
    try:
        shutil.rmtree(str(trash_path))
    except OSError as e:
        # The directory is now in an UNKNOWN state: rmtree deletes as it walks, so
        # a mid-walk failure leaves some members gone. Discarding the verified
        # archive here — as an earlier version did, to avoid an ambiguous pair —
        # would throw away the only COMPLETE copy in favour of a partially
        # deleted one. Keep the archive; it was read back and member-counted
        # before this point.
        #
        # The ambiguity that motivated discarding it is handled where it actually
        # bites, in `_recover`: an archive and a directory sharing a base name now
        # resolve to the archive rather than being refused as two matches.
        _log(f"WARN could not fully remove {trash_path} after archiving: {e} — "
             f"KEEPING the verified archive at {archive.name}; the leftover "
             f"directory may be incomplete and should be removed by hand")


def _atomic_write_text(
    path: Path, text: str, *, mode: int | None = None, tmp_dir: Path | None = None,
) -> None:
    """Write ``text`` to ``path`` so a reader finds the old file or the new one,
    never a truncated one. Raises OSError; the temp file never outlives the call.

    A plain `write_text` truncates first and writes second, so a failure between
    the two (a full disk is enough) leaves an empty or partial file where a good
    one was. Here the text goes to a temp file and `os.replace` swaps it in.

    * The temp name carries the pid: `replace` is atomic, but a SHARED temp path
      is not, since two writers would interleave inside it.
    * ``mode`` applies from creation (default: the umask's, as `write_text`). A
      stale temp is removed first and the new one is opened O_EXCL | O_NOFOLLOW,
      so nothing already at the temp name (a symlink, a hard link) is written
      through. `os.replace` replaces a symlink at ``path`` itself and never writes
      through it.
    * ``tmp_dir`` puts the temp elsewhere on the same filesystem: the archive's
      own metadata is rewritten from the trash root, so no temp can ever be
      packed into the archive beside it.

    Not fsynced: the guarantee holds when the process dies mid-write, not across
    a power loss.
    """
    tmp = (tmp_dir or path.parent) / f".{path.name}.{os.getpid()}.tmp"
    try:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()
        fd = os.open(
            str(tmp),
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o666 if mode is None else mode,
        )
        with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape") as fh:
            fh.write(text)
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


def _write_board_cache(results: list[dict]) -> None:
    """Publish the classification for readers on a latency budget.

    Written atomically because the readers are a session-start hook and a web
    request: a half-written file would be parsed by whoever looked next, and a
    board that reads as "no worktrees" is indistinguishable from a clean tree.
    The dashboard's refresh endpoint makes concurrent writers ordinary, which is
    why the temp name is per process. Best-effort — failing to publish must never
    abort a reap.
    """
    payload = {
        "generated_at": datetime.now(UTC).isoformat(),
        "worktrees": results,
    }
    try:
        BOARD_CACHE.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(BOARD_CACHE, json.dumps(payload, indent=2))
    except OSError as e:
        # STDERR. This is the THIRD instance of one class on this branch, so it
        # is fixed as a class rather than a spot: under `--report-json` stdout is
        # a MACHINE-READABLE channel, and `_log` writes to stdout, so any
        # diagnostic emitted on the way to producing that document corrupts it.
        # This path fires exactly when something is already wrong (full or
        # read-only home), which is the worst moment to also hand the caller
        # unparseable JSON — the dashboard board shells out to this flag.
        print(f"WARN could not write board cache {BOARD_CACHE}: {e}", file=sys.stderr)


def _append_tombstone(record: dict) -> bool:
    """Append one line to the tombstone index. Best-effort and never fatal.

    Failing to write a tombstone must not abort a reap — the archive is the
    durable artifact and this is the index over it.
    """
    return _append_record(record)


def _unique_commits(ref: str, repo_root: Path, limit: int = 50) -> list[str]:
    """Subjects of commits on ``ref`` that are not in main — what would be lost.

    Recorded in the tombstone because it is the one fact about a reaped worktree
    that cannot be reconstructed once the branch ref is gone.
    """
    if not ref:
        return []
    try:
        result = subprocess.run(
            ["git", "log", "--format=%h %s", f"main..{ref}"],
            capture_output=True, text=True, errors="replace",
            cwd=str(repo_root), timeout=30,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError, ValueError):
        # errors="replace" makes a UnicodeDecodeError unreachable here, but the
        # ValueError stays in the tuple: this is display text on a path whose
        # failure would otherwise abort the whole run mid-list.
        return []
    if result.returncode != 0:
        return []
    lines = result.stdout.strip().splitlines()
    if len(lines) > limit:
        # Bounded by MEANING: keep whole subjects and say how many were omitted,
        # rather than cutting the list at an arbitrary character count.
        return [*lines[:limit], f"<omitted: {len(lines) - limit} more commits>"]
    return lines


# ---------------------------------------------------------------------------
# Trash operations
# ---------------------------------------------------------------------------


# Filenames that would be a credential if they held real content. Checked so a
# reap can SAY it is archiving one; never used to exclude files, because a
# recovery that silently omits members is worse than one that warns.
_SECRET_SHAPED = (".env", "secrets.env", ".pem", ".key", "id_rsa", ".p12", ".pfx")


def _secret_shaped_files(worktree_path: Path) -> list[str]:
    """Real (non-symlink) files whose name says "credential". Names only.

    Symlinks are excluded deliberately: a tarball stores the LINK, not the target,
    so `secrets.env -> /repo/secrets.env` archives a dangling pointer rather than
    a credential. That distinction is the difference between a warning worth
    printing and noise on every single reap.
    """
    found: list[str] = []
    try:
        for child in worktree_path.rglob("*"):
            if ".git" in child.parts or child.is_symlink() or not child.is_file():
                continue
            name = child.name
            if any(name == s or name.endswith(s) for s in _SECRET_SHAPED):
                found.append(str(child.relative_to(worktree_path)))
                if len(found) >= 20:
                    break
    except OSError:
        return found
    return found


_ASIDE_META_PREFIX = ".trash_meta.json.from-worktree-"


def _free_aside_name(directory: Path) -> str | None:
    """The first free ``.trash_meta.json.from-worktree-N`` in ``directory``, or None.

    LEXISTS, not exists(): a dangling symlink is a real entry that `exists()`
    reports as absent, and renaming onto it would replace it.
    """
    for n in range(1, 1000):
        name = f"{_ASIDE_META_PREFIX}{n}"
        if not os.path.lexists(directory / name):
            return name
    return None


def _trash_name_taken_excluding_claim(trash_path: Path) -> bool:
    """Like ``_trash_name_taken`` but ignoring the directory we just claimed.

    After an atomic ``mkdir`` claim, the directory itself exists by construction,
    so the plain check would always report the name as taken. What still matters
    is whether an ARCHIVE or a SIDECAR under that name survives from an earlier
    reap — those are the forms that would be overwritten.
    """
    return (
        _archive_path(trash_path).exists() or _sidecar_meta_path(trash_path).exists()
        or os.path.lexists(_compacted_path(trash_path))
    )


def _trash_name_taken(trash_path: Path) -> bool:
    """Whether a trash name is claimed in ANY of the forms a reap can leave.

    A reaped worktree ends up as a directory, an archive, or (transiently) both,
    plus a metadata sidecar. A guard that knows only one of those shapes stops
    protecting the others the moment a post-processing step is introduced.
    """
    return (
        trash_path.exists()
        or _archive_path(trash_path).exists()
        or _sidecar_meta_path(trash_path).exists()
        # A compacted entry is a stub alone, and its name stays taken for ever:
        # reusing it would put a NEW archive where the stub's resume pass looks.
        or os.path.lexists(_compacted_path(trash_path))
    )


def _trash_worktree(
    wt: dict, repo_root: Path, *, dry_run: bool = False,
    lane: str = "merged", merge_method: str = "",
    min_idle_days: float | None = None,
) -> bool:
    """Serialize a reap with recovery, expiry and interrupted-archive resume."""
    options = dict(dry_run=dry_run, lane=lane, merge_method=merge_method,
                   min_idle_days=min_idle_days)
    if dry_run:
        return _trash_worktree_locked(wt, repo_root, **options)
    with _lifecycle_lock() as held:
        if held:
            return _trash_worktree_locked(wt, repo_root, **options)
        wt["held"] = "another lifecycle operation holds the archive lock"
        _log(f"SKIP {wt['path']}: {wt['held']}")
        return False


def _trash_worktree_locked(
    wt: dict, repo_root: Path, *, dry_run: bool = False,
    lane: str = "merged", merge_method: str = "",
    min_idle_days: float | None = None,
) -> bool:
    """Move a worktree to the trash directory.

    ``lane`` records WHY it was reaped: ``"unmerged"`` content exists nowhere
    else, while ``"merged"`` content is a duplicate of main. It IS the retention
    input: ``--expire-trash`` (off unless given an explicit window, #2504)
    expires only ``"merged"`` archives recorded with no uncommitted changes, and
    keeps every other case (``"unmerged"``, absent, unreadable, or
    ``had_uncommitted_changes`` not False) indefinitely.

    ``min_idle_days`` is the lane's staleness threshold. When given, the age is
    re-read right before archiving and a worktree touched since classification
    is skipped. A row from `_classify` also carries ``fingerprint``; when it
    does, a worktree whose HEAD, branch or status changed since is skipped too.
    Like the process, lock and dirtiness re-checks, these are skipped under
    ``dry_run``, so a dry run can list a worktree a real run would skip.

    A skip WRITES TO ``wt``: ``wt["held"]`` gets the reason (which `main`
    publishes on the board instead of the stale ``action: trash``), and an age
    skip refreshes ``wt["age_days"]``.

    Returns True if trashed (or would be trashed in dry-run).
    """
    wt_path = Path(wt["path"])
    branch = wt.get("branch", "")
    detached = wt.get("detached", False)
    name = wt_path.name
    date_str = datetime.now(UTC).strftime("%Y%m%d")
    trash_name = f"{name}-{date_str}"
    trash_path = TRASH_DIR / trash_name

    # Avoid name collisions — against EVERY form a previous reap may have left.
    #
    # Probing only `trash_path.exists()` was blind to the entire archived
    # population, because `_compress_entry` removes the directory and leaves
    # `<name>.tar.gz`. MEASURED: after one archive cycle the loop re-picked the
    # same name and `tarfile.open(..., "w:gz")` truncated the existing tarball,
    # destroying the earlier worktree's only copy — silently, and with no undo in
    # a module whose contract is that it deletes nothing.
    if dry_run:
        # Report the name the loop below WOULD claim, without claiming it.
        probe = trash_path
        counter = 1
        while _trash_name_taken(probe):
            probe = TRASH_DIR / f"{name}-{date_str}-{counter}"
            counter += 1
        _log(f"WOULD TRASH {wt_path}: → {probe}")
        return True

    # Re-check liveness HERE, not just at classification time. Classification now
    # happens for every worktree up front (MEASURED: 19-41s over 191 worktrees),
    # and the archive step adds seconds more per entry, so the gap between "no
    # process is in this worktree" and the move is minutes rather than
    # milliseconds. A session that opens an old worktree during the scan is
    # exactly what `_find_processes_in_dir` exists to protect.
    def _hold(why: str) -> bool:
        # Logged, and recorded ON THE ROW, so `main`'s republish can show why the
        # board's `action: trash` did not happen instead of advertising it for
        # another day against a worktree that is still there.
        _log(f"SKIP {wt_path}: {why}")
        wt["held"] = why
        return False

    if not wt_path.exists():
        return _hold("disappeared between classification and reap")
    if _find_processes_in_dir(str(wt_path)) or _has_in_progress_op(str(wt_path)):
        return _hold("became active or protected between classification and reap")
    # AND RE-READ THE LOCK, because `_classify` treats it as PROTECTED and this
    # revalidation previously did not repeat it. A lock is the one protection a
    # third party takes DURING the scan: `git worktree lock` is how a session
    # says "I am working here", so the window this whole block exists for is
    # exactly when it gets taken. Re-reading the on-disk `locked` file rather
    # than re-running `git worktree list` keeps it to one stat on the path we
    # already resolved.
    if _is_locked_now(wt_path):
        return _hold("locked between classification and reap")
    # AND RE-READ DIRTINESS for the merged lane, because `_classify` now puts a
    # dirty worktree on the long clock whatever its merge verdict, and a session
    # can write to a clean one during the minutes-long scan (an editor working by
    # absolute path from another directory has no process cwd inside it). The
    # archive is kept either way; this keeps such a worktree off the short clock.
    if lane == "merged" and _has_uncommitted_changes(str(wt_path)):
        return _hold("uncommitted changes appeared between classification and reap")
    # AND RE-READ THE AGE, in both lanes. The classification read it before the
    # merge verdict, which can wait on the network for up to 30 seconds, and the
    # whole scan runs before any archive, so an edit in between reached the
    # unmerged lane with the old age and was archived seconds after it was made.
    # `main` passes its lane's threshold; a caller that names none skips this.
    re_read_idle_days: float | None = None
    if min_idle_days is not None:
        # STRICT: an unanswered git probe, or a path that exists but cannot be
        # read, raises here instead of reading as idle, because this is the last
        # check before the archive.
        try:
            idle_days = (time.time() - _last_activity_time(str(wt_path), strict=True)) / 86400
        except (OSError, _ProbeFailed) as e:  # removed, unreadable, or git could not answer
            return _hold(f"cannot re-read its activity time: {e}")
        if idle_days < min_idle_days:
            wt["age_days"] = round(idle_days, 1)
            return _hold(
                f"activity {idle_days:.1f}d ago, inside the "
                f"{min_idle_days:g}-day window it was classified past"
            )
        re_read_idle_days = idle_days
    # AND COMPARE what git says the worktree is with what `_classify` read. A
    # commit, a rename, any change between the two shows here whether or not an
    # activity signal noticed it, so this does not rest on the signals being
    # complete. A row `_classify` produced always carries the key; when git
    # could not answer then, there is nothing to compare against, which holds
    # too. A row built by hand (no key) skips this.
    if "fingerprint" in wt:
        classified = wt["fingerprint"]
        if classified is None:
            return _hold("its git state could not be read at classification")
        now_fp = _state_fingerprint(str(wt_path))
        if now_fp is None:
            return _hold("cannot re-read its git state")
        if now_fp != classified:
            return _hold("its git state changed between classification and reap")
    # AND refuse to move a worktree that CONTAINS another registered worktree.
    # Moving the parent relocates the nested tree's files out from under git; a
    # later prune then drops the nested worktree's per-worktree HEAD, which for a
    # detached nested tree is the only ref keeping its commits reachable — and
    # the anchor tag we take is for the PARENT's sha, not the nested one's, so
    # the archive would preserve the wrong history.
    #
    # Deliberately NARROW. The finding that prompted this asked for the complete
    # eligibility check and ref snapshot to be re-run immediately before the
    # rename. That was not taken: re-running everything cannot close a
    # time-of-check gap (the re-run has its own gap), it doubles a scan MEASURED
    # at 19-41s over ~191 worktrees, and each re-derived value is another seam
    # where this file's last several rounds of findings have landed. A direct
    # check for the NAMED hazard is what the argument actually supports.
    #
    # MEASURED 2026-09-14 on this install: 0 of 279 linked worktrees sit inside
    # another linked worktree, so this is a guard against a shape that is
    # possible rather than one that is occurring. It costs one enumeration on the
    # path already being reaped.
    nested = _nested_worktrees_under(wt_path, repo_root)
    if nested:
        return _hold(
            f"contains {len(nested)} registered worktree(s) "
            f"(first: {nested[0]}) — moving the parent would strand them"
        )

    try:
        TRASH_DIR.mkdir(parents=True, exist_ok=True)
        # chmod separately rather than relying on mkdir(mode=): mkdir's mode is
        # masked by the umask, so 0700 becomes 0700 only when the umask happens
        # to cooperate — and this must hold for a directory that ALREADY exists
        # from an earlier run under a laxer umask, which mode= cannot fix at all.
        with contextlib.suppress(OSError):
            os.chmod(TRASH_DIR, _PRIVATE_DIR_MODE)

        # Claim the name with mkdir(exist_ok=False), which is ATOMIC. The old
        # check-then-act loop had a real window: two reaper invocations handling
        # different worktrees that share a basename could both pass
        # `_trash_name_taken` before either created the destination, and the
        # second would then archive over the first. `shutil.move` onto an
        # existing empty directory places the source INSIDE it, so the claimed
        # directory is removed immediately before the move and re-created by it —
        # the claim's only job is to win the race, not to survive it.
        claimed = False
        for counter in range(1000):  # bounded; a spin here would hang the timer
            candidate = trash_path if counter == 0 else TRASH_DIR / f"{name}-{date_str}-{counter}"
            try:
                candidate.mkdir(exist_ok=False)
            except FileExistsError:
                continue
            except OSError as e:
                _log(f"ERROR claiming trash name for {wt_path}: {e}")
                return False
            # mkdir only proves no DIRECTORY held the name. A previous reap
            # leaves an ARCHIVE and a SIDECAR and no directory, so those forms
            # must be checked too — and checked HERE, inside the loop, so a
            # collision advances to the next candidate instead of refusing the
            # reap outright.
            if _trash_name_taken_excluding_claim(candidate):
                with contextlib.suppress(OSError):
                    candidate.rmdir()
                continue
            trash_path = candidate
            claimed = True
            break
        if not claimed:
            _log(f"ERROR {wt_path}: could not claim a free trash name after 1000 tries")
            return False
        # THE CLAIM IS HELD, not handed over. Releasing it here — the old
        # `trash_path.rmdir()` — reopened the very race the atomic `mkdir` above
        # closes, because between the rmdir and the move completing the name is
        # free again. A second invocation archiving a same-basename worktree
        # could claim it, and `shutil.move` onto a directory that now EXISTS
        # nests the source inside it: one archive holding two worktrees, from
        # which neither can be independently recovered, with whichever staging
        # metadata landed last.
        #
        # `os.rename` replaces an EMPTY directory atomically on POSIX, so the
        # claim can survive right up to the instant it becomes the moved
        # worktree. VERIFIED on this platform, including that the worktree and
        # trash roots share a device, so that is the path actually taken here.
        # The move itself stays BELOW, after the metadata capture — `git diff`
        # and `git log` stop resolving once the directory leaves its registered
        # path, so nothing may move before those run.

        # Write metadata to staging file BEFORE the move. If the move
        # fails we just have a harmless orphan file. If the process
        # dies after the move but before metadata lands inside the
        # trash dir, we still have it at the staging path.
        # Assembled COMPLETE up front, because it is written three times — the
        # staging file, the copy that ends up inside the archive, and the sidecar
        # beside it. Fields added after the first write produced three copies of
        # "the metadata" and no complete one.
        patch_text = _dirty_patch(str(wt_path))
        # Days cold at archive time, recorded so a session that later finds
        # this worktree gone can be told why it was reaped (#2406). It must be
        # captured here, before the move: afterwards the tree's activity
        # signals are in the trash and the figure cannot be reconstructed
        # from `trashed_at` alone. The fresh re-read wins when `main` supplied
        # a threshold; otherwise the classification row's figure; otherwise a
        # measurement now. None when none of the three can answer, never a
        # guessed number.
        recorded_age_days = re_read_idle_days
        if recorded_age_days is None:
            classified_age = wt.get("age_days")
            if isinstance(classified_age, (int, float)) and not isinstance(classified_age, bool):
                recorded_age_days = float(classified_age)
        if recorded_age_days is None:
            with contextlib.suppress(OSError, _ProbeFailed):
                recorded_age_days = (time.time() - _last_activity_time(str(wt_path))) / 86400
        meta = {
            "original_path": str(wt_path),
            "branch": branch,
            "commit": wt.get("head", ""),
            "detached": detached,
            "trashed_at": datetime.now(UTC).isoformat(),
            "lane": lane,
            "merge_method": merge_method,
            "age_days": round(recorded_age_days, 1) if recorded_age_days is not None else None,
            "name": trash_path.name,
            "unique_commits": _unique_commits(branch or wt.get("head", ""), repo_root),
            # DERIVED FROM STATUS, not from patch presence. `_dirty_patch` runs
            # `git diff HEAD`, which sees TRACKED changes only — so a worktree
            # whose only uncommitted content is an untracked file produced an
            # empty patch and a tombstone saying there was nothing uncommitted.
            # That is the wrong answer for precisely the case archives exist for:
            # an untracked file is the one thing no branch and no commit
            # protects. The tombstone is the greppable durable index, so a wrong
            # value here is a wrong answer for as long as the archive lasts.
            "had_uncommitted_changes": _has_uncommitted_changes(str(wt_path)),
            "had_tracked_patch": bool(patch_text),
            # Where the worktree's OWN `.trash_meta.json` will be set aside, so
            # recovery can give it its name back: None when it has none. Chosen
            # NOW and recorded in the first write, the only metadata write whose
            # failure stops the reap, so the record never depends on a later
            # write that could fail after the tree has moved.
            "preserved_meta": (
                _free_aside_name(wt_path)
                if os.path.lexists(wt_path / ".trash_meta.json") else None
            ),
            "secret_files": _secret_shaped_files(wt_path),
        }
        # Both the patch and the commit list above are captured BEFORE the move:
        # once the directory leaves its registered path, `git diff` and
        # `git log main..<ref>` no longer resolve against it.
        staging_meta = TRASH_DIR / f".{trash_path.name}.meta.staging"
        try:
            _atomic_write_text(staging_meta, json.dumps(meta, indent=2),
                               mode=_PRIVATE_FILE_MODE)
        except OSError:
            # Nothing has moved, so give the claimed name back: left in place, the
            # empty directory would read as a trash entry with no metadata.
            with contextlib.suppress(OSError):
                trash_path.rmdir()
            raise

        if meta["secret_files"]:
            # S9: an archived credential lives as long as the archive does (30
            # days for a clean merged archive, otherwise indefinitely). Say so
            # at reap time rather than discovering it later.
            # MEASURED 2026-09-10: 0 real secret files across the 48 worktrees due
            # for archiving (the `secrets.env` entries are symlinks, so the LINK
            # is stored, never the content) — this warns if that ever changes.
            _log(f"  NOTE {trash_path.name} archives secret-shaped file(s): "
                 f"{', '.join(meta['secret_files'][:5])} — retained as long as the archive")

        # Move worktree to trash, WITHOUT ever releasing the claimed name.
        # `os.rename` atomically replaces the empty claim directory, so the name
        # is never free between the claim and the move. Only EXDEV — a trash root
        # on another filesystem, where rename cannot reach — falls back to the
        # copy, and that path must release the claim first because `shutil.move`
        # onto an existing directory would nest the source inside it. The
        # fallback therefore keeps the original (narrower) race; it is logged
        # rather than hidden, so a cross-filesystem install knows it has it.
        try:
            os.rename(str(wt_path), str(trash_path))
        except OSError as e:
            if e.errno != errno.EXDEV:
                raise
            _log(f"  NOTE {trash_path.name}: trash is on another filesystem — "
                 "copying instead; the claimed name is briefly unheld")
            trash_path.rmdir()
            shutil.move(str(wt_path), str(trash_path))

        # Move staging metadata into the trash entry.
        #
        # COLLISION-CHECKED FIRST, for the same reason `.dirty.patch` is below:
        # `.trash_meta.json` is not a reserved name and a worktree may legitimately
        # contain its own untracked one. `Path.rename` REPLACES the destination
        # silently, so an unconditional move destroyed the user's file in the
        # worktree AND in the archive, since the archive is made from the moved
        # directory. For a module contracted to delete nothing, that is the
        # contract breaking.
        #
        # OURS keeps the canonical name rather than being suffixed, because
        # recovery locates an entry BY that name — including the archives already
        # on disk. So the worktree's own file is the one moved aside, and the log
        # says where it went rather than leaving it to be discovered.
        # LEXISTS, not exists(): a DANGLING symlink named `.trash_meta.json` is
        # a real directory entry that `Path.exists()` reports as absent (it
        # resolves the link), so the collision check missed it entirely and
        # `rename` then replaced the user's entry. `os.path.lexists` asks about
        # the entry, which is the question being asked here.
        # The aside name was chosen and recorded before the move. The worktree can
        # still change in the moments between that check and the move, so the
        # record is corrected (atomically, best-effort) only when what is on disk
        # now differs from it; the ordinary case writes nothing more.
        final_meta = trash_path / ".trash_meta.json"
        recorded = meta["preserved_meta"]

        def _rerecord(aside: str | None) -> None:
            meta["preserved_meta"] = aside
            try:
                _atomic_write_text(staging_meta, json.dumps(meta, indent=2),
                                   mode=_PRIVATE_FILE_MODE)
            except OSError as e:
                _log(f"  WARN {trash_path.name}: could not correct the record of where its "
                     f"own .trash_meta.json went ({e}); recovery may misname it")

        if os.path.lexists(final_meta):
            aside = recorded
            if aside is None or os.path.lexists(trash_path / aside):
                aside = _free_aside_name(trash_path)
            renamed = False
            if aside is not None:
                try:
                    final_meta.rename(trash_path / aside)
                    renamed = True
                except OSError as e:
                    _log(f"  WARN {trash_path.name}: could not move its own "
                         f".trash_meta.json aside ({e})")
            if (aside if renamed else None) != recorded:
                _rerecord(aside if renamed else None)
            if renamed:
                _log(f"  NOTE {trash_path.name} contained its own .trash_meta.json — "
                     f"kept as {aside} so it survives in the archive")
            else:
                # SAY WHAT ACTUALLY HAPPENS. An earlier version of this branch
                # refused to take the name when preservation failed, on the
                # reasoning that a destroyed file is worse than an entry
                # `--recover` cannot find. That reasoning was right and the
                # implementation did not deliver it: the metadata is rewritten
                # at this same path further down, unconditionally and with
                # `write_text`, which FOLLOWS a symlink -- so refusing here
                # destroyed the file anyway, and for a dangling symlink it wrote
                # OUTSIDE the tree, which is the hole the `.dirty.patch` guard
                # above exists to close. Doing it properly means preserving
                # BEFORE the worktree is moved and skipping the reap when that
                # cannot be done, which is a larger change than this one.
                _log(f"  WARN {trash_path.name} contains a .trash_meta.json that could "
                     "not be preserved; it is being REPLACED")
        elif recorded is not None:
            _rerecord(None)  # it went away before the move: nothing was set aside
        staging_meta.rename(final_meta)

        # The name the snapshot was actually written under, or None when none was.
        # Recorded so recovery can name THAT file. Inferring it from the suffix
        # sequence is wrong whenever the worktree's own files leave a gap (only
        # `.dirty.patch.archived-2` present: the reaper takes `.dirty.patch`), and
        # recovery calls the file it names safe to delete. Set in the final
        # rewrite below; the staging copy never carries it, so an archive whose
        # final rewrite failed reads as unrecorded, not as "no snapshot".
        written_patch: str | None = None
        if patch_text:
            # N1: the success log used to sit INSIDE the suppress, so a failed
            # write produced no output at all while the tombstone still recorded
            # had_uncommitted_changes=True — an index claiming a patch that is not
            # there. Report both outcomes.
            # COLLISION-CHECKED, because this name is not reserved. A worktree
            # may legitimately contain an untracked `.dirty.patch` of its own,
            # and an unconditional write would destroy it — in the archive AND in
            # the worktree, since the archive is made from the moved directory.
            # For a module whose contract is that it deletes nothing, silently
            # replacing a user's file is the contract breaking, not a detail.
            # Falling back to a suffixed name keeps both.
            # LEXISTS for the same reason as the metadata above, and with a
            # sharper consequence: a DANGLING `.dirty.patch` symlink read as
            # absent, so no alternative name was chosen, and the `os.open` below
            # FOLLOWED the link -- creating (or truncating) its target, which can
            # sit anywhere on the filesystem. MEASURED: `Path.exists()` False,
            # `os.path.lexists` True, and the open created the outside file.
            target = trash_path / ".dirty.patch"
            if os.path.lexists(target):
                for n in range(1, 1000):
                    alt = trash_path / f".dirty.patch.archived-{n}"
                    if not os.path.lexists(alt):
                        target = alt
                        break
                else:
                    target = None  # pathological; better to warn than to guess
                if target is not None:
                    _log(f"  NOTE {trash_path.name} already contains .dirty.patch — "
                         f"saving recovery patch as {target.name} so the original survives")
            if target is None:
                _log(f"  WARN could not find a free name for the recovery patch in "
                     f"{trash_path.name}; the uncommitted changes are still inside "
                     "the archive, but no patch file was written")
            else:
                try:
                    # 0600 from creation. This patch is a verbatim diff of the
                    # worktree's uncommitted changes, so it can contain anything
                    # the working tree did — including a secret staged but not
                    # yet committed. It also SURVIVES a failed compression, when
                    # it sits in a plain directory rather than inside the
                    # archive, which is exactly when its mode is what protects it.
                    # O_NOFOLLOW is the guard AT THE WRITE, independent of the
                    # collision check above: the check answers "is this name
                    # taken", and this answers "am I about to write through
                    # somebody's symlink". A dangling link raises ELOOP here and
                    # the patch is reported unwritten rather than landing outside
                    # the tree.
                    fd = os.open(
                        str(target),
                        os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
                        _PRIVATE_FILE_MODE,
                    )
                    with os.fdopen(fd, "wb") as fh:
                        fh.write(patch_text)
                    written_patch = target.name
                    _log(f"  saved uncommitted tracked changes → {trash_path}/{target.name}")
                except OSError as e:
                    _log(f"  WARN could not save {target.name} for {trash_path.name}: {e}")
        meta["patch_file"] = written_patch

        # THE REGISTRATION IS LEFT IN PLACE, DELIBERATELY.
        #
        # `git worktree prune` drops the per-worktree HEAD. For a DETACHED
        # worktree that ref is the only thing keeping its commits reachable,
        # and a branch is no safer: autonomy/executor/worktree_mgr.py deletes
        # a reaped worktree branch with `git branch -D`, which git documents
        # as removing even an unmerged one. Either way the tarball would hold
        # checked-out FILES and a pointer to commits a later GC can collect --
        # silent, delayed, and invisible until someone tries to recover.
        #
        # Pruning is therefore only safe once the archive carries its OWN copy
        # of the commit graph. That work ships separately. Until it lands this
        # module takes the tradeoff it states everywhere else: a stale
        # worktree registration is recoverable, lost commits are not. So the
        # archive is written and the registration is left for a later
        # `git worktree prune` to clear, once preservation exists to make it
        # safe.
        #
        # The visible cost is that `git worktree list` keeps naming a
        # directory that is now a tarball. Cosmetic and recoverable, and the
        # correct side of this trade to land on.
        kind = "detached HEAD" if detached else f"branch {branch}"
        # LOCK the registration. Leaving it merely unpruned is NOT an anchor:
        # `autonomy/executor/worktree_mgr.py` prunes on every task-worktree
        # creation, `contribution/pr_opener.py` prunes on every contribution run,
        # this module's own --recover used to prune, and `git gc` prunes such
        # registrations by itself past `gc.worktreePruneExpire` (default 3
        # months). Any one of those would silently de-anchor the archive and let
        # a later gc collect the commits it points at.
        #
        # MEASURED on git 2.43, all three directions:
        #   * a LOCKED registration survives `worktree prune`, `prune --expire
        #     now`, and `gc` with gc.worktreePruneExpire=now;
        #   * an UNLOCKED sibling did not — its commit was collected;
        #   * locking CLEARS the `prunable` porcelain marker. That does NOT keep
        #     the zero-drop sweep from holding an archived worktree (an earlier
        #     version of this comment said it did): with the marker gone the
        #     sweep falls through to `git status`, which fails rc=128, and holds
        #     it as unreadable. The sweep now recognises this lock reason PLUS
        #     the tarball it names as positive evidence of an archive.
        # The anchor is removed only by `--expire-trash` (off by default,
        # #2504), and only AFTER the archive it protects has been deleted.
        # Locking works AFTER the directory has already moved, so there is no
        # window where a failed move leaves a live worktree locked.
        locked_anchor = _run_git(
            repo_root,
            ["worktree", "lock", "--reason", _archive_lock_reason(trash_path.name), str(wt_path)],
            timeout=15,
        )
        if locked_anchor is None:
            _log(f"  WARN could not lock the registration for {trash_path.name} — its "
                 f"history is anchored only until the next `git worktree prune`")
        _log(f"  archived {kind}; registration LOCKED as the history anchor "
             f"(pruning it needs the in-archive commit graph, which ships separately)")

        # RE-READ HEAD and rewrite the metadata. The file was placed from
        # staging BEFORE this point, so it still carries the CLASSIFICATION
        # SNAPSHOT sha -- sampled before the scan and before the archive step,
        # with a session free to commit in between. Recovery reads `commit`,
        # so the snapshot value would send it to a commit this archive never
        # captured. That is the stale-HEAD defect, and it is INDEPENDENT of
        # how history is preserved: it has to survive the bundle leaving this
        # PR, which it would not have while it lived inside the bundling
        # helper. VERIFIED that `rev-parse HEAD` still answers from a worktree
        # that has already been moved, so the fresh read is available here.
        fresh = _run_git(repo_root, ["-C", str(trash_path), "rev-parse", "HEAD"], timeout=15)
        if fresh and fresh.strip():
            meta["head"] = meta["commit"] = fresh.strip()
        # Atomic, so a failed rewrite leaves the staging copy (complete, with the
        # classification-time sha) rather than a truncated file that recovery
        # could not parse. The temp sits in the trash root, never inside the tree
        # about to be archived.
        try:
            _atomic_write_text(final_meta, json.dumps(meta, indent=2),
                               mode=_PRIVATE_FILE_MODE, tmp_dir=TRASH_DIR)
        except OSError as e:
            _log(f"  WARN {trash_path.name}: could not record the fresh HEAD in its "
                 f"metadata ({e}); it keeps the classification-time commit")

        ref_label = f"branch={branch}" if branch else f"detached {wt.get('head', '')[:8]}"

        archive = _compress_entry(trash_path, meta)
        stored = archive if archive is not None else trash_path

        _finish_archive(meta, stored)

        _log(f"TRASH {wt_path}: {ref_label} [{lane}] → {stored}")
        return True
    except subprocess.TimeoutExpired as e:
        # CAUGHT HERE, per worktree, rather than allowed to unwind. The `git tag`
        # anchor and the `git worktree prune` below it both carry timeouts, and
        # an uncaught TimeoutExpired aborts the WHOLE lifecycle run — after this
        # worktree has already been moved. Every remaining stale worktree is then
        # skipped for the day, and the moved one gets no tombstone, so the
        # greppable index silently omits an archive that exists on disk.
        # A slow git call is not a reason to stop archiving everything else.
        _log(f"ERROR trashing {wt_path}: git command timed out ({e.cmd}); "
             "the worktree may already be in the trash — check `--list-trash` "
             "before re-running")
        return False
    except (OSError, shutil.Error) as e:
        _log(f"ERROR trashing {wt_path}: {e}")
        return False


# ---------------------------------------------------------------------------
# Recovery
# ---------------------------------------------------------------------------


def _describe_recovery(stored: Path, repo_root: Path) -> bool:
    """Dry-run preview for a resolved trash entry: what recovery WOULD do.

    Read-only. Reads the entry's ``.trash_meta.json`` — from the directory, or
    from inside the archive in memory, without extracting anything to disk —
    and prints the same facts a real recovery reports, in the conditional
    tense: a dry-run that printed completed-actions prose would leave a reader
    who missed the flag with no second signal that nothing happened (#2188).

    The pre-flight refusals (missing metadata, incomplete metadata, an occupied
    destination, a registration another archive owns or that cannot be read) are
    reported exactly as a real run would report them, so the preview cannot
    promise a recovery the real run would refuse.

    It also says WHICH recovery a real run takes: a REATTACH when the archived
    tree's registration survives (probed with the same read-only checks), and
    otherwise the recreate, which for an archive that held uncommitted changes
    does NOT restore them and exits 2.
    """
    candidates: list[str] = []
    # Every entry at the tree's root, directories included: what a reattach,
    # which places the whole tree, will find there.
    root_entries: set[str] = set()
    if stored.is_dir():
        meta_path = stored / ".trash_meta.json"
        if not meta_path.exists():
            print(f"No .trash_meta.json in {stored}", file=sys.stderr)
            return False
        meta = json.loads(meta_path.read_text())
        pointer = _read_git_pointer(stored / ".git")
        # Same walk `_restore_from_dir` uses: symlinks and files only, `.git`
        # and the ROOT `.trash_meta.json` (the reaper's own) excluded.
        for item in stored.rglob("*"):
            rel = item.relative_to(stored)
            if ".git" in rel.parts or rel.parts == (".trash_meta.json",):
                continue
            if item.is_symlink() or item.is_file():
                candidates.append(rel.as_posix())
        root_entries = {p.name for p in stored.iterdir()}
        consume_note = f"Trash entry would be KEPT at {stored}"
    else:
        try:
            with tarfile.open(stored, "r:gz") as tf:
                members = tf.getmembers()
                # The entry's OWN metadata sits at depth two: `<name>/.trash_meta.json`
                # — real recovery extracts the archive and requires exactly that
                # file at the inner root, so the preview must require it too:
                # accepting a deeper member (a worktree's own nested file of the
                # same name) would preview a recovery the real run refuses.
                meta_member = next(
                    (m for m in members
                     if m.isfile()
                     and len(PurePosixPath(m.name).parts) == 2
                     and PurePosixPath(m.name).name == ".trash_meta.json"),
                    None,
                )
                if meta_member is None:
                    print(f"No .trash_meta.json in {stored}", file=sys.stderr)
                    return False
                meta = json.loads(tf.extractfile(meta_member).read())
                # The archived `.git` pointer, read in memory like the metadata,
                # so the preview can ask whether a real run would REATTACH.
                git_member = next(
                    (m for m in members
                     if len(PurePosixPath(m.name).parts) == 2
                     and PurePosixPath(m.name).name == ".git"),
                    None,
                )
                if git_member is None or not git_member.isfile():
                    pointer = ("absent", None)
                else:
                    pointer = ("ok", tf.extractfile(git_member).read().decode(
                        "utf-8", "surrogateescape"))
                for m in members:
                    parts = PurePosixPath(m.name).parts
                    if len(parts) < 2:
                        continue  # the root dir member itself
                    root_entries.add(parts[1])
                    rel = PurePosixPath(*parts[1:])
                    if ".git" in rel.parts or rel.parts == (".trash_meta.json",):
                        continue
                    if m.isfile() or m.issym() or m.islnk():
                        candidates.append(rel.as_posix())
        except (OSError, tarfile.TarError, EOFError, json.JSONDecodeError) as e:
            print(f"Failed to read {stored}: {e}", file=sys.stderr)
            return False
        consume_note = (
            f"Archive would be KEPT at {stored} "
            "(recovery copies; it does not consume)"
        )

    # The tree's ROOT names, which `_aside_meta_problem` judges the worktree's own
    # `.trash_meta.json` from, as each real run will find them on disk. A reattach
    # places the whole tree, so it is every root entry (`root_entries`): a
    # worktree's own `.trash_meta.json` can be a DIRECTORY, set aside as one. A
    # recreate copies files and symlinks only, so a root directory comes back only
    # when something inside it is copied: the first component of each candidate.
    copied_root_names = {c.split("/", 1)[0] for c in candidates}
    original_path = meta.get("original_path", "")
    branch = meta.get("branch", "")
    commit = meta.get("commit", "")
    detached = meta.get("detached", False)
    if not original_path or (not branch and not commit):
        print(f"Incomplete metadata in {stored}", file=sys.stderr)
        return False
    # LEXISTS: a dangling symlink at the path is a real entry the real run cannot
    # place over, and `exists()` reports it absent.
    if os.path.lexists(original_path):
        print(f"Original path already exists: {original_path}", file=sys.stderr)
        return False

    # WHICH RECOVERY a real run takes, asked with the same read-only checks it
    # makes, in the same order: the registration's owner, then whether the
    # archived tree still has a registration to go back under.
    read, lock = _registration_lock(original_path, repo_root)
    if not read:
        print(f"Could not read the worktree registrations to check who owns "
              f"{original_path}; a real run would stop here with nothing changed.",
              file=sys.stderr)
        return False
    holder = _archive_entry_from_reason(lock.rstrip("\n")) if lock is not None else None
    owned = holder is not None and holder == _entry_name(stored)
    if holder is not None and not owned:
        print(f"{original_path} is registered to another archive, {holder}; a real run "
              f"would refuse to recover {stored} there, with nothing changed.",
              file=sys.stderr)
        return False
    p_state, p_text = pointer
    target, admin = (_registration_for_pointer(p_text, original_path, repo_root)
                     if p_state == "ok" else (p_state, None))
    if target == "unknown":
        print(f"Could not tell whether {original_path} still has the registration it was "
              "archived under; a real run would stop here with nothing changed.",
              file=sys.stderr)
        return False
    lost_edits = meta.get("had_uncommitted_changes") is not False
    if target == "ok" and admin is not None:
        # The SAME read-only step the real reattach takes before it places the tree.
        plan = _reattach_plan(meta, admin, repo_root, original_path, owned=owned)
        if plan["abort"]:
            print(f"Could not check the registration of {original_path}: {plan['abort']}; "
                  "a real run would stop here with nothing changed.", file=sys.stderr)
            return False
        _log(f"WOULD REATTACH {original_path} to its preserved registration")
        problems = list(plan["problems"])
        aside = _aside_meta_problem(meta, root_entries, name_taken=False)
        if aside:
            problems.append(aside)
        for problem in problems:
            _log(f"  a real run would report: {problem}")
        if problems:
            _log("  and exit 2")
        else:
            _log(f"  checked: {plan['checked']} (the index is the registration's own, "
                 "not verified against the archive)")
        if lost_edits and meta.get("had_tracked_patch") is not False:
            # The same rule the real run names it by: a recorded name is named only
            # when that file is in the tree, a recorded None names nothing.
            recorded = meta.get("patch_file", _UNRECORDED)
            if isinstance(recorded, str) and recorded in root_entries:
                _log(f"  the reaper's snapshot {recorded} inside it would be left in place "
                     "and named")
            elif recorded is _UNRECORDED or not (recorded is None or isinstance(recorded, str)):
                _log("  any snapshot the reaper wrote into it (a .dirty.patch file) would be "
                     "left in place and named")
        _log("  failures after the tree is placed (a reaper file that cannot be removed, "
             "an unlock that fails) cannot be previewed")
        _log("WOULD MOVE the trash entry into place (it becomes the worktree)"
             if stored.is_dir() else consume_note)
        return True

    # A stored branch name does not mean the branch still EXISTS — the reaper's
    # callers routinely `git branch -D` right after archiving, and a real run
    # then retries DETACHED at the recorded commit. Preview what recovery would
    # actually do, not what the metadata last recorded.
    # Three states here too: a completed nonzero rev-parse PROVES the branch is
    # absent; an exception (timeout, no git) only says we could not ask.
    branch_state = "absent"
    if branch:
        try:
            bp = subprocess.run(
                ["git", "rev-parse", "--verify", "--quiet",
                 f"refs/heads/{branch}"],
                capture_output=True, cwd=str(repo_root), timeout=10,
                env=_git_env(),
            )
            branch_state = "exists" if bp.returncode == 0 else "absent"
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
            branch_state = "unknown"
    if branch and not detached and branch_state == "exists":
        ref_note = f"branch: {branch}"
        checkout_ref = branch
    elif branch and not detached and branch_state == "unknown":
        ref_note = f"branch: {branch} (existence could not be verified)"
        checkout_ref = branch
    elif branch and not detached:
        ref_note = (
            f"detached at {commit[:8]} — branch {branch!r} no longer exists"
        ) if commit else f"branch {branch!r} no longer exists, no commit recorded"
        checkout_ref = commit
    else:
        ref_note = f"detached at {commit[:8]}"
        checkout_ref = commit

    # Does the ref we would check out still RESOLVE? A trash entry can outlive
    # its commit (registration lock failed, or predates the locking scheme). This
    # is THREE states, not two: only a completed nonzero `cat-file` PROVES the
    # object is gone — a timeout or spawn failure is unknown, and must not be
    # previewed as the plain-directory fallback a real run may not take.
    # `cat-file -e`, not `rev-parse --verify`: the latter echoes a well-formed
    # sha back with rc 0 whether or not the object exists.
    def _ref_state(ref: str) -> str:
        """'resolves' | 'missing' | 'unknown' — only a completed nonzero
        `cat-file` PROVES the object is gone; a timeout or spawn failure is
        unknown and must not be previewed as a fallback a real run may not take.
        `cat-file -e`, not `rev-parse --verify`: the latter echoes a well-formed
        sha back with rc 0 whether or not the object exists."""
        try:
            probe = subprocess.run(
                ["git", "cat-file", "-e", f"{ref}^{{commit}}"],
                capture_output=True, cwd=str(repo_root), timeout=15,
                env=_git_env(),
            )
            return "resolves" if probe.returncode == 0 else "missing"
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
            return "unknown"

    ref_state = "unknown"
    if checkout_ref:
        ref_state = _ref_state(checkout_ref)
        # The real run retries the recorded COMMIT after the branch's worktree
        # add fails — a missing or unverifiable branch does not by itself mean
        # plain-directory fallback. Probe the commit before calling it that.
        if ref_state == "missing" and branch and not detached and commit \
                and checkout_ref != commit:
            commit_state = _ref_state(commit)
            if commit_state == "resolves":
                checkout_ref = commit
                ref_state = "resolves"
                ref_note = (
                    f"detached at {commit[:8]} — branch {branch!r} does not "
                    "resolve, recovery would retry the recorded commit"
                )

    # `git worktree add` recreates TRACKED files; the restore step then fills in
    # only what the checkout left missing (copy-only-missing). Count the files
    # recovery would actually write — everything stored that is not tracked at
    # the recovery ref — rather than everything stored, which labels tracked
    # checkout files and `.git` as "untracked" and overstates the count by the
    # size of the tree.
    #
    # `-z` + bytes, not `--name-only` + splitlines: the text form QUOTES paths
    # containing non-ASCII or control characters (core.quotePath), so a tracked
    # `café.txt` would never equal its archive name and would be counted as a
    # restorable untracked file. surrogateescape decoding matches the
    # filesystem spelling candidates carry.
    tree: tuple[set[str], set[str], set[str]] | None = None
    if checkout_ref:
        try:
            ls = subprocess.run(
                ["git", "ls-tree", "-rz", checkout_ref],
                capture_output=True, cwd=str(repo_root), timeout=30,
                env=_git_env(),
            )
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
            ls = None
        if ls is not None and ls.returncode == 0:
            tracked, link_paths, gitlinks = set(), set(), set()
            for entry in ls.stdout.split(b"\0"):
                info, _, name = entry.partition(b"\t")
                if not name:
                    continue
                p = name.decode("utf-8", "surrogateescape")
                tracked.add(p)
                mode = info.split(b" ", 1)[0]
                if mode == b"120000":
                    link_paths.add(p)
                elif mode == b"160000":
                    # Submodule gitlink: checkout materializes a DIRECTORY
                    # there, not a file — descendants do not collide.
                    gitlinks.add(p)
            tree = (tracked, link_paths, gitlinks)

    link_target_cache: dict[str, str | None] = {}

    def _link_target(link_path: str) -> str | None:
        """The raw target bytes of a tracked link blob, cached. None = the
        target could not be read — say nothing certain about it.

        Verbatim blob content — a symlink target is raw bytes to POSIX:
        newlines and spaces are legal characters in it, so splitting or
        stripping changes which path the link actually names."""
        if link_path not in link_target_cache:
            try:
                out = _run_git(
                    repo_root, ["show", f"{checkout_ref}:{link_path}"], timeout=10
                )
            except (UnicodeDecodeError, ValueError):
                out = None
            link_target_cache[link_path] = out
        return link_target_cache[link_path]

    def _path_escapes(path: str, seen: frozenset[str]) -> bool | None:
        """Whether `path`, resolved through tracked links, lands OUTSIDE the
        worktree. None = cannot say confidently (unreadable target or a link
        cycle).

        Each hop replaces the FIRST link prefix with its target and CARRIES the
        remaining suffix through — `a -> b/sub` with stored `a/file` must keep
        `/file` so the next hop can see `b/sub`'s own traversal (`b -> c` safe
        is not enough; `c/sub` may itself escape). `_restore_from_dir` calls
        `realpath` on the full destination parent, so the preview must resolve
        the same way.
        """
        while True:
            parts = path.split("/")
            hit = None
            for i in range(1, len(parts) + 1):
                if "/".join(parts[:i]) in tree[1]:
                    hit = i
                    break
            if hit is None:
                return False  # fully resolved, lexically inside
            link_path = "/".join(parts[:hit])
            if link_path in seen:
                return None  # cycle — cannot resolve
            seen = seen | {link_path}
            target = _link_target(link_path)
            if not target:
                return None
            if os.path.isabs(target):
                return True
            resolved = os.path.normpath(
                os.path.join(os.path.dirname(link_path), target,
                             *parts[hit:])
            )
            if resolved == ".." or resolved.startswith("../"):
                return True
            path = resolved

    def _classify(c: str) -> str:
        """'restorable' | 'collides' | 'escapes' | 'unknown', from the tree.

        'collides': a tracked NON-directory ancestor (`a` is a regular file
        while the archive holds `a/b`) — recovery does NOT skip it; mkdir on the
        existing file RAISES and aborts the restore partway, so it is reported
        separately rather than silently discounted. 'escapes': a tracked
        symlink ancestor resolves outside the worktree (invariant 2 — skipped).
        'unknown': an ancestor's escape could not be determined."""
        for i in range(1, c.count("/") + 1):
            ancestor = c.rsplit("/", i)[0]
            if ancestor not in tree[0]:
                continue
            if ancestor in tree[1]:
                # Resolve the file's whole PARENT, as recovery's realpath does,
                # not just this link: the part below it can cross another link
                # (`a -> b` inside, `b/x -> outside`, stored `a/x/file`).
                escapes = _path_escapes(c.rsplit("/", 1)[0], frozenset())
                if escapes is not False:
                    return "escapes" if escapes else "unknown"
                continue  # in-tree link — the write still lands inside
            if ancestor in tree[2]:
                continue  # submodule gitlink — checkout creates a directory
            return "collides"  # tracked regular file in the way
        return "restorable"

    _log(f"WOULD RECOVER {original_path} ({ref_note})")
    if ref_state == "missing":
        # An unresolvable ref is more than an uncertain count: BOTH worktree-add
        # attempts in `_restore_from_dir` would fail, and recovery would end by
        # COPYING the whole tree into a plain directory. Preview that, not a
        # checkout that can't happen. That copy carries tracked edits too, so the
        # lost-edits note below does not apply; the run still exits 2.
        _log("  the recorded ref no longer resolves — a real run would COPY the files "
             "into a PLAIN DIRECTORY (no usable worktree checkout) and exit 2")
        _log(f"WOULD COPY {len(candidates)} file(s) from {stored}")
        _log(consume_note)
        return True
    elif ref_state == "unknown":
        _log("  could not verify whether the recorded ref still resolves")
        _log(f"WOULD RESTORE up to {len(candidates)} file(s) from {stored}")
    elif tree is None:
        _log(f"WOULD RESTORE up to {len(candidates)} file(s) from {stored}")
    else:
        restorable = 0
        uncertain = False
        collisions: list[str] = []
        for c in candidates:
            if c in tree[0]:
                continue
            kind = _classify(c)
            if kind == "restorable":
                restorable += 1
            elif kind == "unknown":
                uncertain = True
            elif kind == "collides":
                collisions.append(c)
        if uncertain:
            _log(f"WOULD RESTORE up to {len(candidates)} file(s) from {stored}")
        else:
            _log(f"WOULD RESTORE {restorable} untracked file(s) from {stored}")
        if collisions:
            _log(
                f"  WARNING {len(collisions)} stored file(s) sit under a path "
                f"the checkout recreates as a non-directory (e.g. "
                f"{collisions[0]}) — a real recovery RAISES on mkdir there and "
                "aborts partway"
            )
    if lost_edits:
        _log(f"  {_dirty_clause(meta)} and it has no registration to reattach to, so any "
             "uncommitted edits to tracked files and the staged state would NOT be "
             "restored; the run would exit 2")
    aside = _aside_meta_problem(
        meta, copied_root_names,
        name_taken=tree is not None and ".trash_meta.json" in tree[0])
    if aside:
        _log(f"  a real run would report: {aside}")
        _log("  and exit 2")
    elif isinstance(meta.get("preserved_meta"), str):
        _log(f"  the worktree's own .trash_meta.json, kept as {meta['preserved_meta']}, "
             "would be given its name back")
    _log(consume_note)
    return True


def _recover(
    name: str, repo_root: Path, report: dict | None = None, *, dry_run: bool = False,
) -> bool:
    """Resolve a trash entry by name prefix and restore it.

    A stored entry is either a directory or a ``.tar.gz``. Archives are extracted
    to a scratch directory and then handed to the SAME restore path a directory
    takes — the restore logic carries hard-won symlink-safety invariants, and
    forking it for archives would be the obvious way to lose one of them.

    An ARCHIVE is kept after a recovery — the restore is a copy, and the archive
    stays as the durable record. A plain-directory entry (compression failed when
    it was archived) is kept too, except by a reattach, which moves it into place
    because it becomes the worktree. Recovery deletes no trash entry: whether the
    recovered worktree is complete is a judgement for the reader, and the entry
    is what they would need if it is not.

    Under ``dry_run`` the entry is only resolved and described (see
    `_describe_recovery`): no extraction, no ``git worktree add``, no moves —
    the same "show, don't do" contract the reap path honours (#2188).

    ``report`` collects what the caller cannot read from the return value:
    ``report["incomplete"]`` is set when a worktree came back but not as it was
    archived (uncommitted edits not restored, a moved branch, a registration
    this archive did not hold), and ``main`` exits 2 on it.
    """
    if not TRASH_DIR.exists():
        print(f"No trash directory found at {TRASH_DIR}", file=sys.stderr)
        return False

    # Held for the whole recovery so trash expiry cannot remove this path's
    # registration, or delete the archive, while it is being restored.
    with _lifecycle_lock() as held:
        if not held:
            print("Another lifecycle run (trash expiry or a recovery) is in progress; "
                  "retry in a moment.", file=sys.stderr)
            return False
        return _recover_locked(name, repo_root, report, dry_run=dry_run)


def _recover_locked(
    name: str, repo_root: Path, report: dict | None = None, *, dry_run: bool = False,
) -> bool:
    if report is None:
        report = {}
    matches = [
        stored for stored, _ in _iter_trash_entries() if stored.name.startswith(name)
    ]
    if not matches:
        print(f"No trash entry matching '{name}'", file=sys.stderr)
        return False
    # An exact entry name (as emitted in the archive notice) selects that
    # entry even when a longer entry shares it as a prefix, e.g.
    # `wt-20261201` beside its collision sibling `wt-20261201-1`. Prefix
    # matching above still serves shorter identifiers when nothing matches
    # exactly; the archive-over-leftover-directory preference below then
    # applies within the exact set.
    exact = [m for m in matches if _entry_name(m) == name]
    if exact:
        matches = exact
    if len(matches) > 1:
        # A directory and an archive sharing a base name is not real ambiguity:
        # it is the partial-rmtree state above, where the archive is the verified
        # COMPLETE copy and the directory may be missing members. Prefer the
        # archive rather than refusing both.
        archives = [m for m in matches if m.name.endswith(ARCHIVE_SUFFIX)]
        bases = {m.name[: -len(ARCHIVE_SUFFIX)] for m in archives}
        if len(archives) == 1 and all(
            m in archives or m.name in bases for m in matches
        ):
            matches = archives
    if len(matches) > 1:
        print(f"Multiple matches for '{name}':", file=sys.stderr)
        for m in matches:
            print(f"  {m.name}", file=sys.stderr)
        print("Be more specific.", file=sys.stderr)
        return False

    stored = matches[0]
    if stored.name.endswith(COMPACTED_SUFFIX):
        return _recover_compacted(stored, repo_root, report, dry_run=dry_run)
    if dry_run:
        # Resolution and ambiguity checks above are read-only, so running them
        # in dry-run keeps the preview's error messages identical to a real
        # run's. Everything below this line writes.
        return _describe_recovery(stored, repo_root)
    if stored.is_dir():
        return _restore_from_dir(stored, repo_root, report, stored=stored)

    # BOUNDED scratch name. Prepending `.extract-` to the full archive filename
    # can exceed the 255-byte component limit that ext4 and most Linux
    # filesystems enforce, and the failure is asymmetric in the worst way: the
    # archive is created SUCCESSFULLY and can then never be recovered, because
    # `mkdir` raises ENAMETOOLONG on a name derived from a name that already fit.
    # A digest is fixed-width, so no archive can be archivable and unrecoverable.
    # The archive's own name is what identifies it; this directory is transient
    # and only has to be unique.
    scratch = _scratch_dir_for(stored)
    try:
        shutil.rmtree(scratch, ignore_errors=True)
        scratch.mkdir(parents=True, exist_ok=True)
        # filter="data" refuses absolute paths, ".." escapes, and device nodes.
        # It also refuses OUR OWN worktrees: the standing convention symlinks
        # `secrets.env` to the repo root, and `data` raises AbsoluteLinkError on
        # the first such link, ABORTING the extraction partway — leaving a
        # directory that looks restored and is not. MEASURED 2026-09-10: 3 of the
        # 48 worktrees due for archiving carry exactly that link.
        #
        # So fall back to `tar`, which preserves absolute links instead of
        # refusing them, and rely on the containment invariants `_restore_from_dir`
        # applies per-destination anyway (lexists, realpath-under-root, symlinks
        # recreated as symlinks). Those are the real defense; `data` was a second
        # layer, and a second layer that destroys the first is not worth keeping.
        try:
            try:
                with tarfile.open(stored, "r:gz") as tf:
                    tf.extractall(str(scratch), filter="data")
            except (tarfile.AbsoluteLinkError, tarfile.LinkOutsideDestinationError):
                # BOTH link errors, not just the absolute one. `data_filter`
                # raises AbsoluteLinkError for `/abs/target` and
                # LinkOutsideDestinationError for a RELATIVE escape such as
                # `../../shared/secrets.env` — and this repo's own convention
                # produces both shapes. Catching only the first made the second
                # fall through to the outer handler and fail the whole recovery,
                # even though the fallback below is designed to recreate exactly
                # these links safely without dereferencing them.
                shutil.rmtree(scratch, ignore_errors=True)
                scratch.mkdir(parents=True, exist_ok=True)
                with tarfile.open(stored, "r:gz") as tf:
                    tf.extractall(str(scratch), filter="tar")
        except (OSError, tarfile.TarError, EOFError, TypeError, ValueError) as e:
            print(f"Failed to extract {stored}: {e}", file=sys.stderr)
            return False

        inner = [c for c in scratch.iterdir() if c.is_dir()]
        if len(inner) != 1:
            print(f"Unexpected archive layout in {stored}: {inner}", file=sys.stderr)
            return False

        ok = _restore_from_dir(inner[0], repo_root, report, stored=stored)
        if ok:
            print(f"Archive kept at {stored} (recovery copies; it does not consume)")
        return ok
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _recover_compacted(
    stub: Path, repo_root: Path, report: dict, *, dry_run: bool = False,
) -> bool:
    """Recover a COMPACTED entry: recreate the worktree DETACHED at its pinned head.

    Compaction (scripts/worktree_compaction.py) proved every file of the archive
    equal to that commit, so a checkout of it IS the archived tree. The restore
    goes through `_restore_from_dir` unchanged, from a scratch directory holding
    only the metadata: with no `.git` there, it takes the recreate path, detached
    at the commit, which the pin keeps reachable. Detached and never on the
    branch: the branch may have moved or gone since. Like an archive, the stub
    and the pin are kept.
    """
    entry = _entry_name(stub)
    meta = _read_meta(stub)
    compaction = _load_compaction_module()
    if compaction is None:
        print("The compaction module could not be loaded; nothing was changed.",
              file=sys.stderr)
        return False
    lc = _ThisModule()
    if not compaction.valid_stub(lc, meta, entry):
        print(f"The compacted entry {stub} is unreadable or incomplete; nothing was "
              "changed.", file=sys.stderr)
        return False
    head, pin, original = meta["head"], meta["pin"], meta["original_path"]
    # Recovery recreates with `git worktree add --force`, which REPLACES a
    # registration still at this path, with its index and reflog. One left by
    # an earlier recovery of this stub may hold work the pin does not: keep it.
    later = _registration_beyond(compaction, lc, repo_root, original, head)
    if later is not None:
        print(f"{original} is still registered and {later}, so recovering it would "
              "replace that registration and could lose that work. Nothing was "
              "changed. If the checkout was moved, reconnect it with: git worktree "
              "repair <its new path>; if it is no longer wanted, remove it with git "
              "worktree remove (or prune) first.", file=sys.stderr)
        return False
    pinned = (_run_git(repo_root, ["rev-parse", "--verify", "-q", f"{pin}^{{commit}}"],
                       timeout=15) or "").strip() == head
    branch = meta.get("branch") if isinstance(meta.get("branch"), str) else ""
    if dry_run:
        if os.path.lexists(original):
            print(f"Original path already exists: {original}", file=sys.stderr)
            return False
        read, lock = _registration_lock(original, repo_root)
        holder = _archive_entry_from_reason(lock.rstrip("\n")) if lock is not None else None
        # The real run refuses only a registration ANOTHER archive holds
        # (`_restore_from_dir`, `owned`); this entry's own re-lock is accepted.
        if not read or (holder is not None and holder != entry):
            print(f"{original} is registered to another archive ({holder}) or its "
                  "registration could not be read; a real run would refuse.", file=sys.stderr)
            return False
        repair = "" if pinned else " after restoring its lost pin (from its bundle if needed)"
        print(f"WOULD RECREATE {original} DETACHED at {head[:8]} from the pin {pin}{repair}"
              f"{f' (it was on branch {branch})' if branch else ''}; the compacted entry "
              f"would be KEPT at {stub}")
        return True
    if not pinned:
        outcome = compaction.repair_pin(lc, repo_root, meta)
        if outcome.startswith("error: "):
            print(f"The pin {pin} of {entry} is missing and could not be repaired: "
                  f"{outcome[len('error: '):]}. Nothing else was changed.", file=sys.stderr)
            return False
        print(f"The pin {pin} of {entry} was missing; {outcome} it.", file=sys.stderr)
    compaction_fields = ("format", "pin", "head", "compacted_at", "archive_bytes",
                         "archive_identity", "anchor_admin", "anchor_token", "bundle", "bundle_base",
                         "bundle_sha256", "bundle_bytes")
    restore = {k: v for k, v in meta.items() if k not in compaction_fields}
    restore.update(commit=head, detached=True, branch="")
    scratch = _scratch_dir_for(stub)
    try:
        shutil.rmtree(scratch, ignore_errors=True)
        inner = scratch / entry
        try:
            inner.mkdir(parents=True, mode=_PRIVATE_DIR_MODE)
            _atomic_write_text(inner / ".trash_meta.json", json.dumps(restore),
                               mode=_PRIVATE_FILE_MODE)
        except OSError as e:
            print(f"Could not prepare the recovery of {entry}: {e}", file=sys.stderr)
            return False
        ok = _restore_from_dir(inner, repo_root, report, stored=stub)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    if ok:
        if branch:
            print(f"It was on branch {branch!r} when archived; the worktree is detached at "
                  f"the archived commit. To work on a branch: git -C {_shell_word(original)} "
                  "switch -c <name>")
        print(f"Compacted entry kept at {stub} (recovery does not consume it)")
    return ok


def _registration_beyond(compaction, lc, repo_root: Path, original: str, head: str) -> str | None:
    """Why the registration at ``original`` holds something ``head`` does not
    (in compaction's own terms, `_loses_history`), or None when there is no
    such registration or it holds nothing more. Unknown reads as a reason."""
    admin_root = _admin_worktrees_dir(repo_root)
    if admin_root is None:
        return "its registrations could not be listed"
    try:
        admins = [p for p in admin_root.iterdir() if p.is_dir() and not p.is_symlink()]
    except FileNotFoundError:
        return None
    except OSError as e:
        return f"its registrations could not be listed ({e})"
    red = None
    for admin in admins:
        if _registration_path(admin) != original:
            continue
        reason = _read_lock_file(admin)
        if reason is not None and _archive_entry_from_reason(reason) is not None:
            # Another archive's history anchor: `_restore_from_dir` refuses it
            # and names that archive, so this check must not advise removing it.
            continue
        red = red or _load_redundancy_module()
        if red is None:
            return "its registration could not be checked"
        lost = compaction._loses_history(lc, red, repo_root, admin, head)
        if lost is not None:
            return lost.replace("its registration", "the registration", 1)
    return None


def _restore_from_dir(
    trash_path: Path, repo_root: Path, report: dict | None = None, *,
    stored: Path | None = None,
) -> bool:
    """Put a worktree back from an UNPACKED trash directory.

    Recovery contract, in order of preference:

    1. REATTACH. Archiving keeps the worktree's registration (locked, as the
       history anchor), and with it the worktree's own index. When that
       registration still belongs to this archive, the archived tree is moved
       back under it (`_reattach`): its files as archived, under the index the
       registration kept. What was checked is reported, and any problem found
       (see `_reattach_plan`) makes the recovery INCOMPLETE.

    2. RECREATE, when the registration is gone. The worktree is recreated at its
       recorded ref (the branch, or for a detached HEAD its commit) and the
       untracked files in the trash are copied back (copy-only-missing). This
       does NOT bring back uncommitted changes to tracked files or the staged
       state: overlaying them file by file risks writing through checked-out
       symlinks. The reaper archives dirty worktrees (any dirty worktree waits
       the unmerged window, then is archived), so when the archive recorded
       uncommitted changes the recovery is reported INCOMPLETE (``main`` exits 2)
       and the kept entry is named.

    3. PLAIN DIRECTORY, when neither the branch nor the commit can be checked
       out: the files are COPIED to the path and the run is INCOMPLETE.

    Only a reattach moves the trash entry (it becomes the worktree). Every other
    path leaves it where it is.

    ``stored`` is the entry as it sits in the trash (the ``.tar.gz`` for an
    archive), named in messages instead of the scratch extraction.
    """
    if report is None:
        report = {}
    # Where the archive really lives. For a tarball, `trash_path` is a scratch
    # extraction that `_recover` deletes on the way out, so naming it in a message
    # sent the user to a path that no longer exists.
    where = stored or trash_path
    meta_path = trash_path / ".trash_meta.json"

    if not meta_path.exists():
        print(f"No .trash_meta.json in {trash_path}", file=sys.stderr)
        return False

    meta = json.loads(meta_path.read_text())
    original_path = meta.get("original_path", "")
    branch = meta.get("branch", "")
    commit = meta.get("commit", "")
    detached = meta.get("detached", False)

    # Recoverable if we have a place to put it AND a ref to recreate it from
    # (a branch, or — for a detached HEAD — its commit).
    if not original_path or (not branch and not commit):
        print(f"Incomplete metadata in {meta_path}", file=sys.stderr)
        return False

    # Check if original path is already occupied. LEXISTS: a dangling symlink is a
    # real entry that `exists()` reports absent, and placing over it fails.
    if os.path.lexists(original_path):
        print(f"Original path already exists: {original_path}", file=sys.stderr)
        return False

    # ANOTHER GENERATION OWNS THIS PATH. When a path is archived, recovered and
    # archived again, both archives name the same registration, and its `gitdir`
    # points back at the same path. So the older archive passed every path check
    # and came back under the NEWER archive's index, reported as exact, with the
    # newer archive's history anchor removed. MEASURED. The lock reason names the
    # archive that owns the registration, so read it; and refuse outright rather
    # than recreate, because the recreate's `unlock` + `worktree add --force`
    # would destroy that other archive's registration.
    read, lock = _registration_lock(original_path, repo_root)
    if not read:
        print(f"Could not read the worktree registrations to check who owns "
              f"{original_path}. Nothing was changed; the archive is intact at {where}. "
              "Retry --recover.", file=sys.stderr)
        return False
    # Parsed with the same helper expiry uses, so both agree on what "ours" is.
    holder = _archive_entry_from_reason(lock.rstrip("\n")) if lock is not None else None
    # Held by THIS archive: only then is the registration's index the one archived.
    # A successful recovery unlocks it while the archive is kept, so a second
    # recovery of the same archive finds it unlocked, its index possibly a later
    # session's (MEASURED: a staged file absent from the tree, reported exact).
    owned = holder is not None and holder == trash_path.name
    if holder is not None and not owned:
        print(f"{original_path} is registered to another archive, {holder}; recovering "
              f"{where} here would replace that archive's index and remove its history "
              f"anchor. Nothing was changed. Recover {holder} instead, or recover this "
              "one to a different path by hand.", file=sys.stderr)
        return False

    # REATTACH FIRST. Archiving keeps the worktree's registration (locked, as the
    # history anchor), and with it the worktree's own INDEX. Moving the archived
    # directory back under that registration brings back what no patch can carry —
    # the staged and unstaged split, intent-to-add and skip-worktree bits, modes,
    # untracked files — as far as that index is still the archived one, which
    # `_reattach_plan` checks the evidence for. Recreating with `git worktree add --force`
    # instead REPLACES that registration and its index, destroying the one
    # complete copy of the staged state. The recreate below is kept for archives
    # whose registration is gone.
    state, admin = _reattach_target(trash_path, original_path, repo_root)
    if state == "unknown":
        print(f"Could not tell whether {original_path} still has the registration it was "
              "archived under: its `.git` pointer or the registration's files could not "
              f"be read, or git did not answer. Nothing was changed; the archive is intact "
              f"at {where}. If the cause was transient, retry --recover; otherwise check "
              f"that the archived `.git` file and the registration under the repository's "
              "`worktrees/` directory are readable.", file=sys.stderr)
        return False
    if admin is not None:
        outcome = _reattach(trash_path, meta, repo_root, original_path, admin, report, where,
                            owned=owned)
        if outcome == "done":
            return True
        if outcome in ("stuck", "abort"):
            return False
        # "fallback": the tree is back where it was; recreate it below.

    # RELEASE THIS ONE REGISTRATION, and only this one.
    #
    # Archiving LOCKS the registration (that lock is the history anchor), and
    # `git worktree add` refuses a path that is still registered:
    #     fatal: '<path>' is a missing but already registered worktree;
    #            use 'add -f' to override, or 'prune' or 'remove' to clear
    # `prune` is the wrong tool for that: it clears EVERY registration whose
    # directory is missing, repo-wide — and under this design every OTHER
    # archive's registration is exactly that, and is the only thing keeping its
    # commits reachable. MEASURED: recovering one archive with a repo-wide prune
    # de-anchored a sibling archive and the next `gc --prune=now` COLLECTED its
    # commit. A recovery must not be able to destroy a different archive.
    #
    # So: unlock this path, then override this path with `--force`. Measured
    # rc=0 on a still-registered missing path, with a working checkout after.
    _run_git(repo_root, ["worktree", "unlock", original_path], timeout=10)

    def _relock() -> None:
        """Put the history anchor back after a FAILED recovery.

        THE LOCK IS WHAT KEEPS THE ARCHIVED COMMITS REACHABLE. Unlocking above is
        only safe because `git worktree add --force` is about to take the path
        over; if that does not happen, an unlocked registration is one
        `git worktree prune` or `git gc` away from being removed, and the
        archive's commits become collectable with the tarball still sitting in
        the trash. Every failure path below therefore restores it before
        returning, and the reason says why it is back. The answer is CHECKED: a
        re-lock that failed silently left exactly that exposure with no trace.
        """
        reason = _archive_lock_reason(trash_path.name, recovery_failed=True)
        if _run_git(
            repo_root, ["worktree", "lock", "--reason", reason, original_path], timeout=15,
        ) is None:
            report["incomplete"] = True
            print(f"Could not re-lock the registration of {original_path}: the archive's "
                  "history anchor is UNLOCKED, so a `git worktree prune` or `git gc` can "
                  "remove it and let the archived commits be collected. Lock it again: "
                  f"git worktree lock --reason {_shell_word(reason)} "
                  f"{_shell_word(original_path)}", file=sys.stderr)

    # Recreate the worktree: detached at its commit, or checked out on its branch.
    if detached or not branch:
        add_cmd = ["git", "worktree", "add", "--force", "--detach", original_path, commit]
    else:
        add_cmd = ["git", "worktree", "add", "--force", original_path, branch]
    # Decoded with surrogateescape: git echoes the branch name, which can hold
    # bytes that are not UTF-8, and a strict decode raised here with the worktree
    # recreated but its untracked files not yet copied back.
    result = subprocess.run(
        add_cmd,
        capture_output=True, text=True, errors="surrogateescape",
        cwd=str(repo_root), timeout=30,
    )

    if result.returncode != 0 and commit and not (detached or not branch):
        # THE BRANCH IS GONE, AND THE COMMIT IS NOT. This is the ordinary case
        # rather than an exotic one: `autonomy/executor/worktree_mgr.py` deletes
        # a task worktree's branch with `git branch -D` right after reaping it,
        # so by recovery time the branch named in the metadata routinely does not
        # exist. Falling straight through to the plain-directory move — as this
        # did — restored a tree whose `.git` file points at a pruned admin
        # directory, so `git status` inside it fails while `_recover` has already
        # reported success. A recovery that returns true and leaves an unusable
        # checkout is worse than one that fails loudly.
        #
        # What makes this recoverable is that the commit is still REACHABLE:
        # this module no longer prunes when it archives, so the per-worktree HEAD
        # that keeps the chain alive is still registered right up until the
        # `prune` above — by which point `git worktree add` is about to put the
        # commit back in a real worktree. So retry DETACHED at the recorded
        # commit, which reconstructs a real,
        # working worktree; the branch name is recoverable from there by hand
        # with one `git switch -c`, and that is stated rather than left implicit.
        retry = subprocess.run(
            ["git", "worktree", "add", "--force", "--detach", original_path, commit],
            capture_output=True, text=True, errors="surrogateescape",
            cwd=str(repo_root), timeout=30,
        )
        if retry.returncode == 0:
            print(
                f"Branch {branch!r} no longer exists; recreated as a DETACHED "
                f"worktree at {commit[:8]}. To restore the branch name: "
                f"git -C {_shell_word(original_path)} switch -c {_shell_word(branch)}",
                file=sys.stderr,
            )
            result = retry
        else:
            print(
                f"git worktree add --detach also failed: {retry.stderr.strip()}",
                file=sys.stderr,
            )

    if result.returncode != 0:
        # Neither the branch nor the commit could produce a worktree — fall back
        # to moving the files back. This leaves a PLAIN DIRECTORY with a dangling
        # `.git` pointer, which the message says out loud rather than reporting a
        # clean recovery.
        print(f"git worktree add failed: {result.stderr.strip()}", file=sys.stderr)

        # `git worktree add` can FAIL AFTER creating and registering the
        # destination — a `post-checkout` hook exiting non-zero is the
        # reproducible case. The directory then exists, and `shutil.move` onto an
        # existing directory places the source INSIDE it, so the whole archive
        # lands one level down as `<path>/<name>/...` while this function reports
        # success. Everything is present and nothing is where recovery said it
        # would be, which is worse than a clean failure.
        #
        # So clear the half-made destination first, and only when it is one git
        # itself just made and left EMPTY of real content. Anything else is
        # somebody's data and is refused instead.
        if Path(original_path).exists():
            leftover = [p for p in Path(original_path).iterdir() if p.name != ".git"]
            if leftover:
                print(
                    f"Refusing to move onto {original_path}: it exists and is not "
                    f"empty ({len(leftover)} entries). Recovery ABORTED rather than "
                    "nesting the archive inside it.",
                    file=sys.stderr,
                )
                _relock()
                return False
            try:
                shutil.rmtree(original_path)
                # NO `git worktree prune` HERE. It is repo-wide, and while every
                # OTHER archive's registration survives it (locked registrations
                # are not pruned -- measured), THIS path's registration was
                # unlocked a few lines above precisely so `worktree add` could
                # take it over. Pruning now would remove the one anchor that is
                # currently unprotected, and the fallback move below would then
                # restore a directory whose commits nothing keeps reachable.
                # Leaving the registration in place also means the move below
                # restores a worktree git still knows about, rather than a plain
                # directory with a dangling pointer.
                print(
                    f"cleared the empty directory {original_path} that the failed "
                    "worktree add left behind",
                    file=sys.stderr,
                )
            except OSError as e:
                print(f"Could not clear {original_path}: {e}", file=sys.stderr)
                _relock()
                return False

        # COPIED, never moved. A move consumed a plain trash entry, and its
        # metadata can be wrong about what the tree held (it is sampled before the
        # move), so this copy cannot be trusted to be the only one needed. The
        # entry stays where it is, and the run is INCOMPLETE: a plain directory
        # with no usable checkout is not the worktree that was archived.
        print(f"Copying the trash contents to {original_path}...", file=sys.stderr)
        try:
            shutil.copytree(str(trash_path), original_path, symlinks=True)
        except FileExistsError as e:
            print(f"Failed to copy: {e}", file=sys.stderr)
            _relock()
            return False
        except (OSError, shutil.Error) as e:
            print(f"Failed to copy: {e}", file=sys.stderr)
            # The copy made this directory; the trash entry still holds everything.
            shutil.rmtree(original_path, ignore_errors=True)
            _relock()
            return False
        dest = Path(original_path)
        reaper_meta = dest / ".trash_meta.json"
        with contextlib.suppress(OSError):
            if reaper_meta.is_file() and not reaper_meta.is_symlink():
                reaper_meta.unlink()
        _restore_preserved_meta(dest, meta)
        report["incomplete"] = True
        print(f"Recovered to {original_path} as a PLAIN DIRECTORY, not a git worktree: "
              "neither its branch nor its commit could be checked out, so its `.git` "
              f"pointer leads nowhere. The trash entry is kept at {where}.",
              file=sys.stderr)
        return True

    # Restore UNTRACKED files/symlinks that were in the trash but not recreated by
    # the fresh checkout (copy-only-missing). Reconstructing the full dirty state
    # (uncommitted tracked edits, deletions, mode-only changes, the staged/unstaged
    # split) is not attempted — see the recovery contract in the function docstring;
    # committed content is always safe in main.
    #
    # Two hard safety invariants (a recovery must NEVER write outside the worktree):
    #  1. copy-only-missing keyed on os.path.lexists (does NOT dereference), so an
    #     existing OR dangling destination symlink is left untouched — never written
    #     through to whatever it points at.
    #  2. the resolved parent of every destination must stay INSIDE the worktree
    #     root; a symlinked path component that would redirect the write outside is
    #     refused. Symlinks are recreated AS symlinks (os.symlink), never dereferenced.
    worktree_root = os.path.realpath(original_path)
    trash_files = set()
    for item in trash_path.rglob("*"):
        if ".git" in item.parts:
            continue
        if not (item.is_symlink() or item.is_file()):
            continue  # dirs are created implicitly; skip FIFOs/sockets/etc.
        rel = item.relative_to(trash_path)
        # The reaper's own metadata is the ROOT file of that name only. A
        # worktree's file of the same name in a subdirectory is its own work.
        if rel.parts == (".trash_meta.json",):
            continue
        target = Path(original_path) / rel
        if os.path.lexists(str(target)):
            continue  # invariant 1: never overwrite / never write through a dest symlink
        parent_real = os.path.realpath(str(target.parent))
        if parent_real != worktree_root and not parent_real.startswith(worktree_root + os.sep):
            continue  # invariant 2: a symlinked path component would escape the worktree
        target.parent.mkdir(parents=True, exist_ok=True)
        if item.is_symlink():
            os.symlink(os.readlink(str(item)), str(target))  # restore the link itself
        else:
            shutil.copy2(str(item), str(target))
        trash_files.add(str(rel))

    # The worktree's own `.trash_meta.json`, if archiving set one aside, came back
    # under its aside name with the other untracked files; give it its name back.
    if not _restore_preserved_meta(Path(original_path), meta):
        report["incomplete"] = True

    # Did the archive hold uncommitted changes? Anything but a recorded False
    # counts: an older archive without the field may have held them too.
    lost_edits = meta.get("had_uncommitted_changes") is not False

    # NOTHING IS DELETED. For an archive `trash_path` is a scratch extraction that
    # `_recover` removes, and the tarball is kept. A plain-directory entry used to
    # be removed here whenever the metadata said it held no uncommitted changes,
    # but that flag is sampled BEFORE the move, so an edit made after it went
    # with the entry, and with the entry gone it was gone too. The recreated
    # checkout does not carry such an edit, so the entry is kept.
    ref_label = f"branch: {branch}" if branch else f"detached at {commit[:8]}"
    print(f"Recovered to {original_path} ({ref_label})")
    if trash_files:
        print(f"Restored {len(trash_files)} untracked file(s) from trash")
    if trash_path.parent == TRASH_DIR:
        print(f"The trash entry is kept at {trash_path}; delete it once you have checked "
              "the worktree.")
    if lost_edits:
        # INCOMPLETE, and said so, rather than the exit-0 note this used to print
        # on the premise that the reaper only archives work already in main. The
        # unmerged lane archives dirty work routinely. No recipe: the archive is
        # named, and what to do with the edits is the reader's call.
        report["incomplete"] = True
        clause = _dirty_clause(meta)
        print(
            f"{clause[0].upper()}{clause[1:]}, and its registration is gone, so nothing "
            f"could be reattached: {original_path} was recreated at its recorded ref "
            "with its untracked files, and any uncommitted edits to tracked files, and "
            "the staged state, were NOT restored. Whatever it held is still in the "
            f"archive, kept at {where}.",
            file=sys.stderr,
        )
        copied = sorted(
            (Path(original_path) / rel for rel in trash_files
             if "/" not in rel and _REAPER_PATCH_NAME.match(rel)),
            key=_patch_order,
        )
        if meta.get("had_tracked_patch") is not False:
            _name_reaper_patches(
                copied, "it came back as an untracked file and is NOT applied",
                file=sys.stderr, recorded=meta.get("patch_file", _UNRECORDED))
    return True


def _shell_word(text: str) -> str:
    """``text`` as ONE bash word naming exactly the same bytes.

    A filename that is not valid UTF-8 arrives here with surrogate escapes. Printed
    as-is it raises on a strict UTF-8 stream; printed lossily the command would name
    a different file. Bash's ``$'…'`` form with ``\\xHH`` escapes carries the exact
    bytes in plain ASCII.
    """
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raw = os.fsencode(text)
        body = "".join(
            chr(b) if 32 <= b < 127 and chr(b) not in "'\\" else f"\\x{b:02x}" for b in raw
        )
        return f"$'{body}'"
    return shlex.quote(text)


def _reattach_target(
    trash_path: Path, original_path: str, repo_root: Path,
) -> tuple[str, Path | None]:
    """Whether the archived tree still has a registration to go back under.

    Returns ``("ok", admin)`` when every check holds: the tree's ``.git`` is a regular
    FILE naming an admin directory; that directory sits under this repository's own
    ``worktrees/`` and has a HEAD; and its ``gitdir`` points back at
    ``original_path`` (which makes it THIS tree's registration rather than one a later
    ``git worktree add`` reused). ``("absent", None)`` when a check is answered and
    fails, so recreating is right. ``("unknown", None)`` when a check could not be
    answered at all: an unreadable file, git not answering, an admin directory with
    its HEAD or ``gitdir`` missing. The recreate REPLACES the registration and with it
    the only complete copy of the staged state, so an unanswered question must never
    be read as "absent". Files are decoded with surrogateescape: git writes a path
    byte for byte, and a strict decode of a non-UTF-8 name read as "unreadable".

    Read-only, so `_describe_recovery` asks the same question a real run does.
    """
    state, text = _read_git_pointer(trash_path / ".git")
    if state != "ok":
        return state, None
    return _registration_for_pointer(text, original_path, repo_root)


def _read_git_pointer(dotgit: Path) -> tuple[str, str | None]:
    """``("ok", text)`` for a regular ``.git`` FILE, ``("absent", None)`` when there
    is none (or it is a symlink or a directory), ``("unknown", None)`` when it
    could not be examined.

    The stat calls are inside the ``try`` on purpose: on Python 3.12
    ``Path.is_file()`` swallows only ENOENT-like errors and RAISES PermissionError,
    which escaped as a traceback; read as "no file" it would have sent recovery to
    the recreate.
    """
    try:
        if dotgit.is_symlink() or not dotgit.is_file():
            return "absent", None
        return "ok", dotgit.read_text(encoding="utf-8", errors="surrogateescape")
    except OSError:
        return "unknown", None


def _registration_for_pointer(
    text: str, original_path: str, repo_root: Path,
) -> tuple[str, Path | None]:
    """The rest of `_reattach_target`, given the archived ``.git`` file's text."""
    text = text.strip()
    if not text.startswith("gitdir:"):
        return "absent", None
    raw = text[len("gitdir:"):].strip()
    admin = Path(raw) if os.path.isabs(raw) else Path(original_path) / raw
    common = _run_git(repo_root, ["rev-parse", "--path-format=absolute", "--git-common-dir"],
                      timeout=15)
    if not common or not common.strip():
        return "unknown", None
    admin = Path(os.path.realpath(admin))
    if admin.parent != Path(os.path.realpath(Path(common.strip()) / "worktrees")):
        return "absent", None
    try:
        if not admin.is_dir():
            return "absent", None
        if not (admin / "HEAD").is_file():
            return "unknown", None
        pointed = (admin / "gitdir").read_text(
            encoding="utf-8", errors="surrogateescape").strip()
    except OSError:
        return "unknown", None
    back = Path(pointed) if os.path.isabs(pointed) else admin / pointed
    if os.path.realpath(back) != os.path.realpath(Path(original_path) / ".git"):
        return "absent", None
    return "ok", admin


def _place_tree(src: Path, dest: Path) -> bool:
    """Put the tree at ``src`` at ``dest``; True when it was MOVED, False when COPIED.

    A rename when both sit on one filesystem. Across filesystems a move is a copy
    followed by deleting the source, and `shutil.move` does both: when that delete
    failed part way (a read-only directory is enough), the source was left PARTIAL
    while the only complete copy was the one at ``dest``, which the caller then
    removed as a failed copy. MEASURED: files lost everywhere and the entry left
    unrecoverable. So across filesystems this COPIES and never touches the source.
    A copy that fails is removed before the error propagates, so no caller can
    mistake a partial copy for the tree.
    """
    try:
        os.rename(src, dest)
        return True
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
    # CREATE THE DESTINATION FIRST, so a directory someone else made after the
    # caller's existence check raises here, before anything of theirs could be
    # removed as "our partial copy".
    os.mkdir(dest)
    try:
        shutil.copytree(src, dest, symlinks=True, dirs_exist_ok=True)
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)  # made by this call; the source is intact
        raise
    return False


def _unplace_tree(dest: Path, src: Path, moved: bool) -> bool:
    """Undo `_place_tree`; True when ``src`` holds the tree again and ``dest`` is gone."""
    if moved:
        try:
            os.rename(dest, src)
        except OSError:
            return False
        return True
    # A copy the source still duplicates, so removing it loses nothing.
    shutil.rmtree(dest, ignore_errors=True)
    return not os.path.lexists(dest)


def _registration_lock(original_path: str, repo_root: Path) -> tuple[bool, str | None]:
    """``(read, reason)`` for the registration of ``original_path``.

    Read from the admin directories themselves, the way `_reattach_target` finds
    them: the registration is the one whose ``gitdir`` points back at
    ``original_path/.git``. ``reason`` is None when there is no such registration
    or it is not locked; ``read`` is False when the question could not be
    answered.

    AN UNREADABLE ``gitdir`` MAKES THE WHOLE ANSWER UNKNOWN. It may be the very
    registration being asked about, so skipping it answered "no registration, no
    lock", and the caller then went ahead against what could be another archive's
    anchor. Only an admin entry with NO ``gitdir`` at all (a stray file, or a
    directory git itself would prune) is skipped; if it is this tree's own
    registration, `_reattach_target` finds that file missing and answers unknown.

    Deliberately not `_read_lock_file`, which returns None on ANY read error: an
    unreadable ``locked`` file must not read as "not locked".
    """
    common = _run_git(repo_root, ["rev-parse", "--path-format=absolute", "--git-common-dir"],
                      timeout=15)
    if not common or not common.strip():
        return False, None
    want = os.path.realpath(Path(original_path) / ".git")
    try:
        admins = list((Path(common.strip()) / "worktrees").iterdir())
    except FileNotFoundError:
        return True, None
    except OSError:
        return False, None
    for admin in admins:
        try:
            pointed = (admin / "gitdir").read_text(
                encoding="utf-8", errors="surrogateescape").strip()
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            return False, None
        back = pointed if os.path.isabs(pointed) else str(admin / pointed)
        if os.path.realpath(back) != want:
            continue
        try:
            return True, (admin / "locked").read_text(
                encoding="utf-8", errors="surrogateescape")
        except FileNotFoundError:
            return True, None
        except OSError:
            return False, None
    return True, None


def _dirty_clause(meta: dict) -> str:
    """What the archive's own metadata says about uncommitted changes, for a run that
    treats it as possibly dirty (anything but a recorded False).

    A recorded True is stated as a fact. Anything else is NOT: archives made before
    the flag was recorded carry metadata without it, and their sidecars may hold a
    value filled in later by a method the archive does not record, which recovery
    does not read. Saying "held" there claims what nobody checked.
    """
    if meta.get("had_uncommitted_changes") is True:
        return "the archive held uncommitted changes"
    return ("the archive does not record whether it held uncommitted changes (it was "
            "made before that was recorded)")


def _aside_meta_problem(meta: dict, root_names: set[str], *, name_taken: bool) -> str | None:
    """What giving the worktree's own ``.trash_meta.json`` its name back will hit.

    Judged from the names at the tree's ROOT alone, so the dry run can ask it of
    the archive's file list and the real run of the placed tree. None means
    nothing to report: either nothing was set aside, or the recorded file is there
    and its real name is free. ``name_taken``: something already holds
    ``.trash_meta.json`` (in a recreate, a tracked file the checkout wrote).
    """
    if "preserved_meta" not in meta:
        aside = sorted(n for n in root_names if n.startswith(_ASIDE_META_PREFIX))
        if aside:
            return (f"{', '.join(aside)}: set aside at archive time under a name the "
                    "archive did not record. One of them is probably this worktree's own "
                    ".trash_meta.json; rename it back once checked.")
        return None
    preserved = meta["preserved_meta"]
    if preserved is None:
        return None
    if (not isinstance(preserved, str) or not preserved.startswith(_ASIDE_META_PREFIX)
            or "/" in preserved):
        return (f"The archive's record of where this worktree's own .trash_meta.json went "
                f"is not a name it could have written ({preserved!r}); nothing is renamed.")
    if preserved not in root_names:
        return (f"The archive records that this worktree's own .trash_meta.json was kept "
                f"as {preserved}, but there is no such file.")
    if name_taken:
        return (f"{preserved} is this worktree's own .trash_meta.json, set aside at archive "
                "time; it is not renamed back because something already holds that name.")
    return None


def _restore_preserved_meta(dest: Path, meta: dict) -> bool:
    """Give the worktree its own ``.trash_meta.json`` back under its real name.

    Archiving renames a worktree's own file of that name aside, so the reaper's can
    take the name; this is the reverse, for the reattach and the recreate alike.
    The record has three states, and each means one thing:

    * key ABSENT — an archive from before the name was recorded. A file under an
      aside name is probably the worktree's own, but which one cannot be told, so
      it is named, not renamed, and the recovery is incomplete;
    * ``None`` — the worktree had no such file, so nothing was set aside and no
      file is looked at (a worktree's own file that merely LOOKS like an aside
      name is its own, and is left alone);
    * a name — that file is renamed back. It being absent, or the real name being
      taken, is reported and makes the recovery incomplete.

    False when the recovery should be reported incomplete. The verdict comes from
    `_aside_meta_problem`, which the dry run asks of the archive's file list, so
    the preview and the real run cannot disagree about it.
    """
    meta_file = dest / ".trash_meta.json"
    try:
        names = set(os.listdir(dest))
    except OSError:
        names = set()
    problem = _aside_meta_problem(meta, names, name_taken=os.path.lexists(meta_file))
    if problem:
        print(f"NOTE: {problem} (in {dest})", file=sys.stderr)
        return False
    preserved = meta.get("preserved_meta")
    if not isinstance(preserved, str):
        return True
    try:
        (dest / preserved).rename(meta_file)
    except OSError as e:
        print(f"Could not give {dest / preserved} back its name .trash_meta.json ({e}); "
              "it is the worktree's own file, set aside at archive time.", file=sys.stderr)
        return False
    return True


def _reattach_plan(
    meta: dict, admin: Path, repo_root: Path, original_path: str, *, owned: bool,
) -> dict:
    """What a reattach under ``admin`` would find, asked WITHOUT placing the tree.

    One read-only step shared by `_describe_recovery` and `_reattach`, so the
    preview and the real run report the same verdicts from the same checks. A
    reattach never claims the result is "exact": it reports what it checked.

    Returns ``{"abort": str | None, "problems": [str], "checked": str}``.
    ``abort`` is set when a check could not be ANSWERED (git did not answer about
    HEAD, or the index could not be examined); a real run then stops with nothing
    changed. Each entry in ``problems`` is a fact a real run reports and exits 2
    on. ``checked`` says what was verified when there are no problems.

    * HEAD is asked of the registration itself (``git --git-dir=<admin>``) as
      ``HEAD^{commit}``. MEASURED, git 2.43: `rev-parse --verify -q` exits 0 when
      it resolves, 1 when the ref or the commit is absent, 128 when the directory
      cannot be read as a repository; only 1 is read as absent. The ``^{commit}``
      is load-bearing: a detached HEAD naming a MISSING object passes a bare
      ``HEAD`` with exit 0 and echoes the sha back.
    * The index is the registration's own file, ``<admin>/index`` (what
      `rev-parse --git-path index` names for a linked worktree, MEASURED). It is
      checked for PRESENCE only. A missing index is reported, never rewritten:
      the files are as archived, but `git status` will compare them against an
      empty index. Its CONTENT is not verified against the archive, and the
      success line says so.

    Every problem is complete sentences ending in a full stop; a command the
    reader may run follows on its own indented line, so nothing is ever glued to
    it when it is printed.
    """
    problems: list[str] = []
    rc, out = _run_git_rc(repo_root, [f"--git-dir={admin}", "rev-parse", "--verify", "-q",
                                      "HEAD^{commit}"], timeout=15)
    if rc is None or rc not in (0, 1):
        return {"abort": "git could not say what the registration's HEAD names",
                "problems": [], "checked": ""}
    try:
        st = os.lstat(admin / "index")
        index = "present" if stat.S_ISREG(st.st_mode) else "unknown"
    except FileNotFoundError:
        index = "missing"
    except OSError:
        index = "unknown"
    if index == "unknown":
        return {"abort": "the registration's index could not be examined",
                "problems": [], "checked": ""}

    commit = meta.get("commit", "")
    if not owned:
        problems.append(
            f"The registration of {original_path} is not held by this archive (it is "
            "unlocked, or locked by someone else), so its index may be a later "
            "session's rather than the archived one; check `git status` before relying "
            "on the staged changes.")
    if index == "missing":
        problems.append(
            "The registration's index is missing, so `git status` will show every "
            "tracked file as deleted and the files as untracked; the files themselves "
            "are as archived. It was not rewritten.")
    if rc == 0:
        head = out.strip()
        if not commit:
            problems.append(
                f"The archive recorded no commit, so HEAD ({head[:8]}) could not be "
                "compared with it.")
        elif head != commit:
            problems.append(
                f"The branch has MOVED since archiving (was {commit[:8]}, now "
                f"{head[:8]}): `git status` shows the difference between the two as "
                "changes here, and a commit now would record it as this tree's own "
                "work, undoing the branch's move. Rebase or merge the archived work first.")
    else:
        problems.append(_absent_head_problem(meta, admin, repo_root, original_path))
    return {"abort": None, "problems": problems,
            "checked": "this archive holds the lock, HEAD is the recorded commit, the "
                       "index is present"}


def _absent_head_problem(
    meta: dict, admin: Path, repo_root: Path, original_path: str,
) -> str:
    """Name an unresolvable HEAD, and the commit it should point at.

    Nothing is changed: HEAD is left naming what it names, and when the commit
    still exists the command that recreates the branch is printed, on its own
    line, for the reader to run, not run here. Whether the commit exists has three
    answers, and only an exit 1 from `rev-parse --verify -q` proves it gone.
    """
    commit = meta.get("commit", "")
    try:
        head_text = (admin / "HEAD").read_text(encoding="utf-8", errors="surrogateescape")
    except OSError:
        head_text = ""
    ref = head_text.strip()
    branch = ref[len("ref: refs/heads/"):] if ref.startswith("ref: refs/heads/") else ""
    what = (f"HEAD names branch {branch!r}, which no longer exists" if branch
            else "HEAD does not resolve to a commit")
    if not commit:
        return f"{what}, and the archive recorded no commit to point it at."
    rc, _ = _run_git_rc(repo_root, ["rev-parse", "--verify", "-q", f"{commit}^{{commit}}"],
                        timeout=15)
    if rc == 1:
        return (f"{what}, and its commit {commit[:8]} no longer exists in this repository "
                "(gc has collected it). The files and the index are back with no commit "
                f"under them; recover {commit[:8]} from a clone or a remote that still has "
                "it before committing here.")
    if rc != 0:
        return (f"{what}; whether its commit {commit[:8]} still exists could not be "
                "checked.")
    if branch:
        return (f"{what}. Its commit {commit[:8]} still exists; this recreates the branch "
                "at it:\n"
                f"    git -C {_shell_word(original_path)} branch {_shell_word(branch)} {commit}")
    # `update-ref`, never `checkout`: this moves HEAD alone, leaving the archived
    # files and index exactly as they came back.
    return (f"{what}. The recorded commit {commit[:8]} still exists; this points HEAD at "
            "it:\n"
            f"    git -C {_shell_word(original_path)} update-ref --no-deref HEAD {commit}")


def _reattach(
    trash_path: Path, meta: dict, repo_root: Path, original_path: str, admin: Path,
    report: dict, where: Path, *, owned: bool,
) -> str:
    """Move the archived tree back under its registration.

    Returns ``done``; ``fallback`` when git answered that the registration is NOT
    this tree's, so recreating is right; ``abort`` when the tree could not be placed
    or git could not be asked, so nothing is recreated (the recreate replaces the
    registration, and with it the only complete copy of the staged state, so it is
    reserved for a registration PROVEN unusable); ``stuck`` when the tree could be
    moved neither in nor back. Only ``done`` removes anything, and only the
    reaper's own metadata file. The reaper's ``.dirty.patch`` snapshot, which
    archiving wrote INTO the tree, is left where it is and named.

    It NEVER CLAIMS THE RESULT IS EXACT. `_reattach_plan` runs first, before the
    tree is placed, and is the same step the dry run takes: an unanswered check
    stops here with nothing changed, and every problem it names is reported and
    makes the run exit 2. With none, the run says what it checked. Nothing here
    changes HEAD or the index: a branch deleted since archiving is reported with
    the command that recreates it, not recreated.

    THE LOCK IS RELEASED ONLY AFTER THE BINDING VERIFIES, and only when this
    archive owns it. The lock is what keeps the archived commits reachable, and
    `_archive_entry_from_reason` is how expiry and the zero-drop sweep recognise
    it, so every failure path returns with the archive-time lock untouched rather
    than re-locking under wording those readers might not parse.
    """
    plan = _reattach_plan(meta, admin, repo_root, original_path, owned=owned)
    if plan["abort"]:
        print(f"Could not check the registration of {original_path}: {plan['abort']}. "
              f"Nothing was changed; the archive is intact at {where}. Retry --recover.",
              file=sys.stderr)
        return "abort"
    # Compaction's mark goes FIRST, before the tree is placed, while the
    # registration is still locked and directory-less. A kill at any later
    # point leaves an UNMARKED registration, which compaction never takes for
    # the anchor it was removing; a kill before it leaves a marked one with no
    # tree placed, which is still that anchor. If the mark cannot be removed,
    # nothing is placed and the registration stays locked.
    try:
        (admin / COMPACTION_MARK_FILE).unlink()
        _fsync_path(admin)
    except FileNotFoundError:
        pass
    except OSError as e:
        report["incomplete"] = True
        print(f"Could not remove compaction's mark from the registration of "
              f"{original_path} ({e}). Nothing was placed and the registration "
              f"is still locked; the archive is intact at {where}. Remove "
              f"{admin / COMPACTION_MARK_FILE} and retry --recover.", file=sys.stderr)
        return "abort"
    dest = Path(original_path)
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        moved = _place_tree(trash_path, dest)
    except (OSError, shutil.Error) as e:
        # Raised before anything is written: a rename onto an occupied path, or onto
        # a non-directory there (ENOTDIR, e.g. a symlink that appeared meanwhile).
        if isinstance(e, OSError) and e.errno in (errno.EEXIST, errno.ENOTEMPTY,
                                                  errno.ENOTDIR):
            print(f"Something else now occupies {dest}, so the archived tree was not "
                  f"placed. Nothing was changed; the archive is intact at {where}.",
                  file=sys.stderr)
            return "abort"
        if os.path.lexists(dest):
            print(f"Could not place the archived tree ({e}), and part of a copy remains at "
                  f"{dest}. The archive is intact at {where}; remove {dest} and retry.",
                  file=sys.stderr)
            report["incomplete"] = True
            return "stuck"
        print(f"Could not place the archived tree ({e}). Nothing was changed; the archive "
              f"is intact at {where}. Retry --recover once the cause is fixed.",
              file=sys.stderr)
        return "abort"

    # VERIFY THE BINDING, and nothing else. `git status` was the check once: it walks
    # the whole tree, so on a slow disk it timed out and a healthy reattach went to
    # the recreate, destroying the index (MEASURED); and it decoded names strictly,
    # so a raw non-UTF-8 name raised after the move (MEASURED). What proves the
    # tree is back under its own registration is that git resolves it to that
    # admin directory. Timeout: this reads two small files; 15 s is generous.
    git_dir = _run_git(dest, ["rev-parse", "--absolute-git-dir"], timeout=15)
    if git_dir is None or os.path.realpath(git_dir.strip()) != os.path.realpath(admin):
        # Nothing was unlocked yet, so the archive-time anchor is still in place.
        if not _unplace_tree(dest, trash_path, moved):
            print(f"THE PLACED TREE AT {dest} DID NOT VERIFY and could not be taken back "
                  f"out. The archive is intact at {where}; remove or inspect {dest} by hand "
                  "before retrying.", file=sys.stderr)
            report["incomplete"] = True
            return "stuck"
        if git_dir is None:
            print("git could not be asked whether the archived tree belongs to its "
                  f"registration. Nothing was changed; the archive is intact at {where}. "
                  "Retry --recover.", file=sys.stderr)
            return "abort"
        print("The archived tree does not belong to its registration any more; recreating "
              "the worktree at its recorded ref instead.", file=sys.stderr)
        return "fallback"

    # The tree is bound to its registration, so the archive's anchor can go —
    # but only a lock THIS archive holds. A lock someone else took is theirs, and
    # an unlocked registration has nothing to release. The answer is checked: a
    # worktree left locked under the reaper's reason reads as an archive anchor to
    # expiry and to the zero-drop sweep, which is not what a recovered tree is.
    # (Compaction's mark was already retired before the tree was placed.)
    unlock_failed = owned and _run_git(
        repo_root, ["worktree", "unlock", original_path], timeout=10) is None

    # The reaper's metadata goes; the worktree's own files stay.
    leftovers = []
    meta_file = dest / ".trash_meta.json"
    if meta_file.is_file() and not meta_file.is_symlink():
        try:
            meta_file.unlink()
        except OSError:
            leftovers.append(meta_file)
    if not _restore_preserved_meta(dest, meta):
        report["incomplete"] = True
    if not moved and trash_path.parent == TRASH_DIR:
        print(f"The trash entry was COPIED, not moved (it is on another filesystem), and "
              f"is kept at {trash_path}. Delete it once you have checked the worktree.",
              file=sys.stderr)

    report["mode"] = "reattached"
    print(f"Reattached {original_path} to its preserved registration.")
    if leftovers:
        # The tree is not as archived while the reaper's own files remain in it.
        report["incomplete"] = True
        print("Could not remove the reaper's own file(s) from the tree: "
              + ", ".join(str(x) for x in leftovers), file=sys.stderr)
    if unlock_failed:
        report["incomplete"] = True
        print(f"Could not unlock the registration of {original_path}: it is still locked "
              "as this archive's history anchor, so trash expiry and the stranded-work "
              "sweep still treat it as an archive. Unlock it once checked: git worktree "
              f"unlock {_shell_word(original_path)}", file=sys.stderr)
    if meta.get("had_tracked_patch") is not False:
        _name_reaper_patches(
            _untracked_reaper_patches(dest),
            "the tree already holds those edits, so it is safe to delete once checked",
            file=sys.stdout, recorded=meta.get("patch_file", _UNRECORDED),
        )
    for problem in plan["problems"]:
        report["incomplete"] = True
        print(f"NOTE: {problem}", file=sys.stderr)
    # Said LAST, and only when nothing above found a problem. It states what was
    # checked and what was not; it never says "exact".
    if not report.get("incomplete"):
        print(f"Checked: {plan['checked']}. The index is the registration's own and was "
              "not verified against the archive.")
    return "done"


# The names `_trash_worktree` gives its snapshot of the tracked edits: the first
# free one of `.dirty.patch`, `.dirty.patch.archived-1`, `-2`, … at the tree's root.
_REAPER_PATCH_NAME = re.compile(r"\.dirty\.patch(?:\.archived-([0-9]+))?\Z")


def _patch_order(path: Path) -> int:
    m = _REAPER_PATCH_NAME.match(path.name)
    return int(m.group(1)) if m and m.group(1) else 0


def _untracked_reaper_patches(tree: Path) -> list[Path]:
    """Root files named like the reaper's snapshot and UNTRACKED in ``tree``.

    Identified by name and untrackedness only — nothing records which name the
    reaper used, and this never deletes anything, so the result only has to be
    honest about what it cannot tell apart (see `_name_reaper_patches`). When git
    cannot say what is tracked, nothing is claimed.
    """
    try:
        found = sorted(
            (p for p in tree.iterdir()
             if _REAPER_PATCH_NAME.match(p.name) and not p.is_symlink() and p.is_file()),
            key=_patch_order,
        )
    except OSError:
        return []
    if not found:
        return []
    tracked = _run_git(
        tree, ["--literal-pathspecs", "ls-files", "-z", "--", *(p.name for p in found)],
        timeout=30,
    )
    if tracked is None:
        return []
    listed = set(tracked.split("\0"))
    return [p for p in found if p.name not in listed]


# `patch_file` missing from the metadata: an archive from before the name was
# recorded, or one whose final metadata rewrite failed. Distinct from None, which
# is a RECORD that no snapshot was written.
_UNRECORDED = object()


def _name_reaper_patches(paths: list[Path], tail: str, *, file,
                         recorded: object = _UNRECORDED) -> bool:
    """Say which file is the reaper's snapshot of the edits. True when one was named.

    ``recorded`` is the archive's ``patch_file``: the name the snapshot was written
    under, or None when none was. When the archive records it, exactly that file
    is named and nothing else. When it does not, the reaper's file cannot be told
    from the worktree's own by name: it takes the first FREE name in the sequence,
    so a gap in the worktree's own names puts it below them, not last. Several
    candidates are therefore listed without saying which one it is.
    """
    if recorded is None or isinstance(recorded, str):
        match = [p for p in paths if p.name == recorded]
        if not match:
            return False
        print(f"{match[0]} is the reaper's snapshot of the uncommitted edits, written at "
              f"archive time; {tail}.", file=file)
        return True
    if not paths:
        return False
    if len(paths) == 1:
        # Hedged, not asserted: the archive records that a snapshot was MADE, not
        # that its write succeeded, so a lone candidate can be a file the worktree
        # already had under that name.
        print(f"{paths[0]} is the reaper's snapshot of the uncommitted edits, written at "
              f"archive time, unless this worktree already had a file by that name; "
              f"{tail}.", file=file)
        return True
    print("One of these is the reaper's snapshot of the uncommitted edits, written at "
          "archive time: " + ", ".join(str(p) for p in paths) + f"; whichever it is, "
          f"{tail}. This archive does not record which one it wrote, and the others are "
          "the worktree's own files, so check each one before deleting any.", file=file)
    return True


# ---------------------------------------------------------------------------
# List trash
# ---------------------------------------------------------------------------


def _iter_trash_entries() -> list[tuple[Path, Path]]:
    """Every trash entry as ``(stored_path, meta_path)``.

    An entry is either a plain directory (metadata inside it) or a ``.tar.gz``
    archive (metadata in a sidecar next to it, so a listing never has to
    decompress). Sidecar files are not themselves entries.
    """
    out: list[tuple[Path, Path]] = []
    if not TRASH_DIR.exists():
        return out
    for e in sorted(TRASH_DIR.iterdir()):
        # Skip OUR OWN scratch and sidecar artifacts by name, not every
        # dot-prefixed entry. A worktree whose basename legitimately starts with
        # a dot is archived under a dot-prefixed name, and a blanket filter hid
        # both it and its `.tar.gz` — `--list-trash` omitted it and `_recover`
        # reported no match, while the archive sat there the whole time. A
        # protection that silently hides a recoverable archive is the same class
        # of failure as deleting it.
        if e.name.endswith(".meta.json") or e.name.endswith(".meta.staging"):
            continue
        if e.is_dir():
            out.append((e, e / ".trash_meta.json"))
        elif e.name.endswith(ARCHIVE_SUFFIX):
            base = Path(str(e)[: -len(ARCHIVE_SUFFIX)])
            out.append((e, _sidecar_meta_path(base)))
        elif e.name.endswith(COMPACTED_SUFFIX):
            # A compacted entry (scripts/worktree_compaction.py) is its own
            # metadata. While its tarball or a directory of the same name is
            # still there, THAT is the entry, exactly as before compaction.
            base = Path(str(e)[: -len(COMPACTED_SUFFIX)])
            if not os.path.lexists(_archive_path(base)) and not os.path.lexists(base):
                out.append((e, e))
    return out


def _list_trash(repo_root: Path | None = None) -> None:
    """Show trash contents with age, lane, and size.

    Age is what an explicitly-run ``--expire-trash`` window is compared with
    (retention is off by default, #2504). The other
    columns are the ones a reader actually needs: which LANE an
    entry came from (merged content is a duplicate of main; unmerged content is
    not, and is the only copy) and how much space it occupies.
    """
    entries = _iter_trash_entries()
    if not entries:
        print("Trash is empty." if TRASH_DIR.exists() else "No trash directory found.")
        return

    now = time.time()
    total_mb = 0.0
    compacted = pin_missing = 0
    print(f"{'Name':<44} {'Age':>5} {'Lane':<9} {'Size':>8}  {'Branch':<28} Original Path")
    print("-" * 130)

    for stored, meta_path in entries:
        branch = original = ""
        lane = "?"
        age_days = 0.0
        if meta_path.exists():
            try:
                meta = json.loads(meta_path.read_text())
                branch = meta.get("branch", "") or ("detached " + meta.get("commit", "")[:8])
                original = meta.get("original_path", "")
                # No recorded lane reads "?", matching expiry, which keeps it.
                lane = meta.get("lane") or "?"
                ts = meta.get("trashed_at", "")
                if ts:
                    age_days = (now - datetime.fromisoformat(ts).timestamp()) / 86400
            except (json.JSONDecodeError, ValueError, OSError):
                pass

        if age_days == 0:
            with contextlib.suppress(OSError):
                age_days = (now - stored.stat().st_mtime) / 86400

        # DIRECTORIES ARE MEASURED TOO. An entry that stayed uncompressed —
        # because compression failed, or because it predates archiving — was
        # assigned zero bytes and shown as "dir", so the footer could report
        # "0 MB archived" while gigabytes sat in the trash. That is most
        # misleading in the case that produces it most often: compression
        # failing under storage pressure, exactly when the number is being read
        # to decide whether there is a problem.
        size_mb = 0.0
        if stored.name.endswith(COMPACTED_SUFFIX):
            # Nothing but metadata is left; the tree is the pinned commit.
            compacted += 1
            stub = _read_meta(stored)
            head, pin = stub.get("head"), stub.get("pin")
            # Checked, not assumed: the pin is the only ref holding the commit.
            pinned = (isinstance(head, str) and isinstance(pin, str) and (_run_git(
                repo_root or _repo_root(), ["rev-parse", "--verify", "-q", f"{pin}^{{commit}}"],
                timeout=15,
            ) or "").strip() == head)
            if not pinned:
                pin_missing += 1
            state = "pinned" if pinned else "PIN MISSING"
            print(f"{stored.name:<44} {age_days:>4.0f}d {lane:<9} {state:>8}  "
                  f"{branch:<28} {original} ({state} {str(head)[:8]})")
            continue
        if stored.is_file():
            with contextlib.suppress(OSError):
                size_mb = stored.stat().st_size / 1048576
        elif stored.is_dir():
            with contextlib.suppress(OSError):
                size_mb = sum(
                    f.stat().st_size for f in stored.rglob("*") if f.is_file()
                ) / 1048576
        total_mb += size_mb
        size_str = f"{size_mb:.1f}M" if stored.is_file() else f"{size_mb:.1f}M*"

        print(f"{stored.name:<44} {age_days:>4.0f}d {lane:<9} {size_str:>8}  "
              f"{branch:<28} {original}")

    print(f"\n{len(entries)} entr{'y' if len(entries) == 1 else 'ies'}, "
          f"{total_mb:.0f} MB archived. Retention is off: nothing expires "
          f"automatically, and --expire-trash deletes nothing without an explicit "
          f"--retention-days or {RETENTION_ENV}.")
    if compacted:
        print(f"{compacted} of them compacted: the tree is the commit pinned under "
              "refs/archived/, and --recover recreates it detached there.")
    if pin_missing:
        print(f"{pin_missing} compacted entr{'y has' if pin_missing == 1 else 'ies have'} "
              "lost their pin: run --compact-trash, which re-pins them (from their bundle "
              "when the commit is gone).")
# ---------------------------------------------------------------------------
# Retention: expiring old archives, and the anchors that pointed at them
# ---------------------------------------------------------------------------

# Owner decisions 2026-09-26/27: a MERGED archive with no uncommitted changes may
# be expired after a retention window; UNMERGED archives, and merged ones that
# held uncommitted changes, are never expired. Without retention two things
# grow without bound: the archives, and their locked registrations (one per
# archive, each an anchor that `git worktree list` reports for ever); nothing
# else ever releases those anchors.
#
# RETENTION IS OFF BY DEFAULT (owner ruling 2026-09-27, split out of #2458).
# `lane` and `had_uncommitted_changes` are metadata the reaper recorded at
# ARCHIVE time for a REVERSIBLE action, and they are not a proof that deleting
# the archive loses nothing: `lane: merged` includes patch-id verdicts, which
# cannot see an evil merge; the dirty-state sample ignores gitignored files the
# tarball does capture; and it is taken before the tree is archived. A read-only
# pass over one install (2026-09-27, method in #2504) found 15 of 131 eligible
# archives holding files their recorded head does not.
#
# So those checks are only a pre-filter. An archive expires only when
# `scripts/worktree_redundancy.py` (#2504) also proves it redundant NOW: its
# recorded head resolves, a fresh `_merge_verdict` of that head is `ancestor` or
# `pr` (never `patch-id`), and every file in the tarball matches the head's tree
# byte for byte or is on a short allowlist of regenerable paths. Any failure
# keeps the archive. Nothing schedules expiry yet, and `--expire-trash` deletes
# nothing unless an operator names a window explicitly. The delete -> unpin ->
# unlock -> prune machinery below is unchanged.
#
# The tombstone index is NOT pruned: it is kilobytes, it is the greppable record
# of every reaped worktree, and it also records each expiry.
TRASH_RETENTION_DAYS: int | None = None

# The only lane that expires. Written by `main` from the classification's
# `merged` flag (`lane="merged" if r["merged"] else "unmerged"`).
MERGED_LANE = "merged"

# The operator lever. `0`/`off` disables expiry; a value that is not a whole
# number ALSO disables it — an unreadable lever grants less authority, not more.
# It wins over `--retention-days`, so it works as a kill switch for any caller.
RETENTION_ENV = "GENESIS_WORKTREE_TRASH_RETENTION_DAYS"
# Kill switch for releasing stale session-claim locks (`0`/`off` disables).
STALE_CLAIM_ENV = "GENESIS_WORKTREE_STALE_CLAIM_RELEASE"
_OFF_VALUES = ("0", "off", "false", "no", "disabled")

# Serialises expiry against `--recover`. Without it a recovery can re-register a
# path in the window between expiry's "is the path absent?" check and its removal
# of that path's registration, and expiry would then remove the RECOVERED
# worktree's registration while having already deleted the archive being
# recovered. Neither operation is long, so both take it non-blocking and say so.
LIFECYCLE_LOCK_NAME = ".lifecycle.lock"

# The shape `_scratch_dir_for` produces (fixed-width digest), so a worktree whose
# own name merely starts with `.extract-` is still treated as an archive.
_SCRATCH_NAME = re.compile(r"\.extract-[0-9a-f]{24}\Z")
_ON_VALUES = ("1", "on", "true", "yes", "enabled")


def _archive_entry_from_reason(reason: str) -> str | None:
    """The trash entry an archive-anchor lock reason names, or None.

    Matched against the FULL reason — prefix and one of the known suffixes —
    rather than cut at the first ``;``: an entry name may itself contain a
    ``;``, and a prefix match on ``-> a;`` would also match a different archive
    named ``a;b``. Anything that is not exactly our shape is not ours.
    """
    if not reason.startswith(ARCHIVE_LOCK_PREFIX):
        return None
    rest = reason[len(ARCHIVE_LOCK_PREFIX) :]
    for suffix in ARCHIVE_LOCK_SUFFIXES:
        if rest.endswith(suffix):
            entry = rest[: -len(suffix)]
            if entry and entry not in (".", "..") and "/" not in entry and "\0" not in entry:
                return entry
    return None


def _env_disabled(var: str) -> bool:
    """Unset or empty means enabled; anything but a clear "on" disables, so a
    typo in a kill switch grants less authority rather than more."""
    raw = os.environ.get(var)
    if raw is None or not raw.strip():
        return False
    return raw.strip().lower() not in _ON_VALUES


def _resolve_retention_days(cli_days: int | None) -> tuple[int | None, str]:
    """``(days, source)``; ``days`` is None when expiry must not run."""
    raw = os.environ.get(RETENTION_ENV)
    if raw is not None and raw.strip():
        value = raw.strip().lower()
        if value in _OFF_VALUES:
            return None, f"disabled by {RETENTION_ENV}={raw.strip()}"
        try:
            days = int(value)
        except ValueError:
            return None, (
                f"{RETENTION_ENV}={raw.strip()!r} is not a whole number of "
                "days — expiry DISABLED rather than guessed"
            )
        if days <= 0:
            return None, f"disabled by {RETENTION_ENV}={days}"
        return days, f"{days}d from {RETENTION_ENV}"
    if cli_days is not None:
        if cli_days <= 0:
            return None, "disabled by --retention-days"
        return cli_days, f"{cli_days}d from --retention-days"
    if TRASH_RETENTION_DAYS is None:
        return None, (
            "retention is off by default; pass --retention-days or set "
            f"{RETENTION_ENV} to run it (see #2504)"
        )
    return TRASH_RETENTION_DAYS, f"{TRASH_RETENTION_DAYS}d default"


_LIFECYCLE_OWNER: tuple[int, int] | None = None


@contextlib.contextmanager
def _lifecycle_lock():
    """Exclusive, NON-blocking lock over the trash. Yields False when busy."""
    global _LIFECYCLE_OWNER
    owner = (os.getpid(), threading.get_ident())
    if owner == _LIFECYCLE_OWNER:
        yield True
        return
    try:
        TRASH_DIR.mkdir(parents=True, exist_ok=True)
        fd = os.open(
            str(TRASH_DIR / LIFECYCLE_LOCK_NAME), os.O_RDWR | os.O_CREAT, _PRIVATE_FILE_MODE
        )
    except OSError as e:
        _log(f"WARN could not open the lifecycle lock: {e}")
        yield False
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        _LIFECYCLE_OWNER = owner
        try:
            yield True
        finally:
            _LIFECYCLE_OWNER = None
    finally:
        os.close(fd)


def _admin_worktrees_dir(repo_root: Path) -> Path | None:
    out = _run_git(repo_root, ["rev-parse", "--git-common-dir"], timeout=15)
    if not out or not out.strip():
        return None
    common = Path(out.strip())
    if not common.is_absolute():
        common = repo_root / common
    return common / "worktrees"


def _registration_path(admin: Path) -> str | None:
    """The worktree path an admin dir registers, from its ``gitdir`` file
    (``<path>/.git``; documented in gitrepository-layout)."""
    try:
        raw = (admin / "gitdir").read_text(encoding="utf-8", errors="surrogateescape")
    except OSError:
        return None
    target = raw.rstrip("\n")
    if not target.endswith("/.git"):
        return None
    if not os.path.isabs(target):
        target = os.path.normpath(os.path.join(str(admin), target))
    return target[: -len("/.git")]


def _read_lock_file(admin: Path) -> str | None:
    """The lock reason exactly as git stored it, or None when unlocked/unreadable."""
    try:
        raw = (admin / "locked").read_text(encoding="utf-8", errors="surrogateescape")
    except OSError:
        return None
    return raw[:-1] if raw.endswith("\n") else raw


def _archive_anchors(repo_root: Path) -> list[dict] | None:
    """Every registration locked as a reaper archive anchor, or None when the
    registrations could not be enumerated (the caller then does nothing).

    Read from the ADMIN DIRECTORIES rather than by path, because removal must act
    on the registration itself: `git worktree unlock/remove <path>` resolve the
    path at call time, and a path can be re-registered in between — by a
    recovery, or any `worktree add --force` of the same basename. Each anchor is
    cross-checked against `git worktree list`, so a layout this code misreads is
    skipped rather than acted on.
    """
    admin_root = _admin_worktrees_dir(repo_root)
    if admin_root is None:
        return None
    try:
        listed = {wt["path"]: wt for wt in _list_worktrees(repo_root)}
    except WorktreeScanError as e:
        _log(f"WARN could not enumerate worktrees: {e}")
        return None
    if not admin_root.exists():
        return []
    try:
        admins = sorted(admin_root.iterdir())
    except OSError as e:
        _log(f"WARN could not list {admin_root}: {e}")
        return None
    anchors: list[dict] = []
    for admin in admins:
        if admin.is_symlink() or not admin.is_dir():
            continue
        reason = _read_lock_file(admin)
        entry = _archive_entry_from_reason(reason) if reason is not None else None
        if entry is None:
            continue
        path = _registration_path(admin)
        if path is None or path not in listed:
            _log(f"WARN archive anchor {admin.name} names a path git does not list — skipped")
            continue
        anchors.append({"admin": admin, "path": path, "reason": reason, "entry": entry})
    return anchors


def _entry_name(stored: Path) -> str:
    name = stored.name
    for suffix in (ARCHIVE_SUFFIX, COMPACTED_SUFFIX):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _entry_age_days(stored: Path, meta: dict, now: float) -> float | None:
    ts = meta.get("trashed_at")
    if isinstance(ts, str) and ts:
        with contextlib.suppress(ValueError, TypeError, OverflowError):
            return (now - datetime.fromisoformat(ts).timestamp()) / 86400
    try:
        return (now - stored.lstat().st_mtime) / 86400
    except OSError:
        return None


def _read_meta(meta_path: Path) -> dict:
    try:
        data = json.loads(meta_path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _append_record(record: dict) -> bool:
    """Durably append one logical event; interrupted publication is retryable.

    Archive completion is idempotent; expiry's distinct event types retain
    their existing semantics. Every writer shares the lifecycle lock.
    """
    with _lifecycle_lock() as held:
        if not held:
            _log("WARN index write deferred: another lifecycle operation is active")
            return False
        return _publish_record(record)


def _read_index() -> tuple[str, list[dict]]:
    if TOMBSTONE_INDEX.is_symlink():
        raise ValueError("index is a symlink")
    try:
        with TOMBSTONE_INDEX.open(encoding="utf-8", newline="") as stream:
            text = stream.read()
    except FileNotFoundError:
        return "", []
    rows = [json.loads(line) for line in text.splitlines() if line.strip()]
    if any(not isinstance(row, dict) for row in rows):
        raise ValueError("index contains a non-object record")
    for row in rows:
        for key in ("name", "original_path", "commit", "stored_at", "archive", "event"):
            if key in row and row[key] is not None and not isinstance(row[key], str):
                raise ValueError(f"index {key} must be a string")
    return text, rows


def _publish_record(record: dict) -> bool:
    try:
        text, rows = _read_index()
        if not record.get("event") and any(
            not row.get("event") and all(row.get(k) == record.get(k)
                                        for k in ("name", "original_path", "commit", "stored_at"))
            for row in rows
        ):
            return True
        TOMBSTONE_INDEX.parent.mkdir(parents=True, exist_ok=True)
        # Preserve every existing logical record and byte; rename means a kill
        # cannot leave half a JSONL record that prevents the next retry.
        temporary = TOMBSTONE_INDEX.with_name(f".{TOMBSTONE_INDEX.name}.{os.getpid()}.publish")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, _PRIVATE_FILE_MODE)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
                fh.write(text + ("\n" if text and not text.endswith("\n") else ""))
                fh.write(json.dumps(record, sort_keys=True) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(temporary, TOMBSTONE_INDEX)
            _fsync_path(TOMBSTONE_INDEX.parent)
        finally:
            with contextlib.suppress(FileNotFoundError):
                temporary.unlink()
    except (OSError, ValueError) as e:
        _log(f"WARN could not append to the tombstone index: {e}")
        return False
    return True


def _finish_archive(meta: dict, stored: Path) -> bool:
    record = {**meta, "stored_at": str(stored),
              "archive": str(stored) if stored.name.endswith(ARCHIVE_SUFFIX) else ""}
    return _append_tombstone(record)


def _published_identity(archive: Path, entry: str) -> tuple[dict, str]:
    """Read identity without extraction; force gzip to EOF before trusting it."""
    if archive.is_symlink():
        raise ValueError("published archive is a symlink")
    found = {}
    with tarfile.open(archive, "r:gz") as tf:
        for member in tf:
            if member.name in (f"{entry}/.trash_meta.json", f"{entry}/.git"):
                if not member.isfile() or member.name in found or member.size > 1024 * 1024:
                    raise ValueError("ambiguous or oversized archive identity")
                found[member.name] = tf.extractfile(member).read()
        while tf.fileobj.read(1024 * 1024):
            pass
    return (json.loads(found[f"{entry}/.trash_meta.json"]),
            found[f"{entry}/.git"].decode("utf-8", "surrogateescape"))


def _resume_has_holders(directory: Path) -> bool:
    """Hold visible same-uid cwd/fd users. Retry ALWAYS retains the source.

    Some same-uid descriptors (including the user systemd manager) are opaque.
    They are not evidence of a holder. Keeping the complete source after retry
    avoids making data preservation depend on perfect /proc visibility.
    """
    if _find_processes_in_dir(str(directory)):
        return True
    prefix = str(directory.resolve()).rstrip(os.sep) + os.sep
    for process in Path("/proc").iterdir():
        if not process.name.isdigit():
            continue
        try:
            if process.stat().st_uid != os.getuid():
                continue
            for fd in (process / "fd").iterdir():
                try:
                    target = os.readlink(fd)
                except (FileNotFoundError, PermissionError):
                    continue
                if target.startswith(prefix) or target == prefix[:-1]:
                    return True
        except (FileNotFoundError, PermissionError):
            continue
    return False


def _resume_entry(repo_root: Path, anchor: dict, *, dry_run: bool) -> dict:
    entry = anchor["entry"]
    directory = TRASH_DIR / entry
    archive = _archive_path(directory)
    if not _path_absent(anchor["path"]):
        raise ValueError("original worktree path is present or unreadable")
    if _resume_has_holders(directory):
        raise ValueError("retained directory has a live holder")
    if archive.exists() or archive.is_symlink():
        meta, pointer = _published_identity(archive, entry)
        sidecar = _sidecar_meta_path(directory)
        if sidecar.is_symlink():
            raise ValueError("archive sidecar is a symlink")
        if sidecar.exists() and _read_meta(sidecar) != meta:
            raise ValueError("embedded archive metadata and sidecar disagree")
        stored = archive
    else:
        if directory.is_symlink() or not directory.is_dir():
            raise ValueError("neither a published archive nor a retained source exists")
        metadata = directory / ".trash_meta.json"
        if metadata.is_symlink():
            raise ValueError("source metadata is a symlink")
        meta = _read_meta(metadata)
        status, pointer = _read_git_pointer(directory / ".git")
        if status != "ok":
            raise ValueError("retained source has no readable Git identity")
        stored = directory
    if (not isinstance(meta, dict) or meta.get("name") != entry
            or meta.get("original_path") != anchor["path"]
            or not isinstance(meta.get("commit"), str)
            or not re.fullmatch(r"[a-f0-9]{40,64}", meta["commit"])):
        raise ValueError("archive metadata does not identify this registration")
    status, admin = _registration_for_pointer(pointer, anchor["path"], repo_root)
    if status != "ok" or admin != anchor["admin"] or _read_lock_file(admin) != anchor["reason"]:
        raise ValueError("Git registration no longer owns this archive")
    head = _run_git(repo_root, ["--git-dir", str(admin), "rev-parse", "HEAD"], timeout=15)
    if not head or head.strip() != meta["commit"]:
        raise ValueError("archive commit differs from its retained registration")
    if dry_run:
        _log(f"WOULD RESUME {entry}: source and history identity verified")
        return meta
    if stored == directory:
        stored = _compress_entry(directory, meta, keep_source=True)
        if stored is None:
            raise ValueError("compression did not finish; source retained")
    elif directory.exists():
        _log(f"RESUME {entry}: keeping leftover directory; published archive is authoritative")
    # Listing and trash expiry read only the sidecar, and a completed entry is
    # never resumed again: restore a missing one from the verified metadata
    # before completion, or the archive stays unlabelled for good. A failed
    # write keeps the entry incomplete so the next run retries it.
    sidecar = _sidecar_meta_path(directory)
    if stored != directory and not sidecar.exists() and not sidecar.is_symlink():
        try:
            _atomic_write_text(sidecar, json.dumps(meta, indent=2), mode=_PRIVATE_FILE_MODE)
        except OSError as e:
            raise ValueError(f"archive sidecar could not be restored: {e}") from e
        _log(f"RESUME {entry}: restored missing archive sidecar")
    if not _finish_archive(meta, stored):
        raise ValueError("archive retained; index completion could not be published")
    _log(f"RESUMED {entry}: {stored}")
    return meta


def _resume_archives(repo_root: Path, *, dry_run: bool = False) -> tuple[dict, int]:
    """Reconcile owned incomplete entries, without auditing indexed history."""
    updates = {}
    if not TRASH_DIR.exists():
        return updates, 0
    try:
        _, records = _read_index()
        completed = {(r.get("name"), r.get("original_path")) for r in records
                     if not r.get("event") and r.get("archive")}
        anchors = _archive_anchors(repo_root)
        if anchors is None:
            raise ValueError("could not enumerate archive registrations")
        names = {p.name for p in TRASH_DIR.iterdir()}
    except (OSError, ValueError) as e:
        _log(f"RESUME HELD: {e}")
        return updates, 1
    failures = 0
    for anchor in anchors:
        entry, original = anchor["entry"], anchor["path"]
        if entry + ARCHIVE_SUFFIX in names and (entry, original) in completed:
            continue
        if not any(n in names for n in (entry, entry + ARCHIVE_SUFFIX, entry + ARCHIVE_SUFFIX + ".part")):
            continue
        try:
            if dry_run:
                _resume_entry(repo_root, anchor, dry_run=True)
            else:
                with _lifecycle_lock() as held:
                    if not held:
                        raise ValueError("another lifecycle operation is active")
                    _resume_entry(repo_root, anchor, dry_run=False)
            updates[original] = {"state": "archived", "action": "none", "reason": "archive reconciled"}
        except (OSError, ValueError, KeyError, tarfile.TarError, EOFError, zlib.error) as e:
            failures += 1
            updates[original] = {"state": STATE_PROTECTED, "action": "none", "reason": f"archive held: {e}"}
            _log(f"RESUME HELD {entry}: {e}")
    return updates, failures


def _deleted_names() -> set[str]:
    """Entries a previous run recorded as DELETED by expiry (written only after
    the deletion was verified). The retry path requires this POSITIVE record: an
    archive that is merely missing — an unmounted trash, a hand deletion — or
    one whose deletion was attempted and failed, is never read as expired."""
    names: set[str] = set()
    try:
        with TOMBSTONE_INDEX.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                with contextlib.suppress(ValueError):
                    row = json.loads(line)
                    if isinstance(row, dict) and row.get("event") == "deleted":
                        name = row.get("name")
                        if isinstance(name, str):
                            names.add(name)
    except OSError:
        pass
    return names


def _delete_stored(stored: Path, meta_path: Path) -> bool:
    """Delete an archive (or a legacy uncompressed entry) and its sidecar.
    True only when the stored form is verifiably gone."""
    try:
        if stored.is_dir() and not stored.is_symlink():
            shutil.rmtree(stored)
        else:
            stored.unlink()
    except FileNotFoundError:
        pass
    except OSError as e:
        _log(f"ERROR could not delete {stored.name}: {e} — its anchor is left in place")
        return False
    if meta_path.parent == TRASH_DIR:  # a sidecar; a directory entry's meta went with it
        with contextlib.suppress(OSError):
            meta_path.unlink()
    _fsync_path(TRASH_DIR)
    if not _path_absent(stored):
        _log(f"ERROR {stored.name} still exists after deletion — its anchor is left in place")
        return False
    return True


def _path_absent(path) -> bool:
    """True ONLY when ``lstat`` says the path does not exist.

    Every de-anchoring decision below asks "is this path gone?". ``os.path.lexists``
    answers False for EVERY ``OSError``, so an EACCES or EIO on a present tree
    would read as absent and let its registration be released. Here any error
    other than ENOENT/ENOTDIR means "could not tell", which keeps the anchor.
    """
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return False


def _delete_archive_refs(repo_root: Path, entry: str) -> list[str]:
    """Delete the ``refs/archived/*`` pin for ``entry`` if one exists.

    Coupled to the scheme that pins archived commits under
    ``refs/archived/<sanitised entry>-<sha256(entry)[:10]>``: the readable part
    is a lossy sanitisation, so the digest suffix is what identifies an entry.
    A no-op when no such ref exists. Called only AFTER the archive is gone —
    while it exists, the pin is what keeps its commits collectable-proof. A
    failure leaves the ref, which keeps commits alive: the safe direction.
    """
    if os.path.lexists(_compacted_path(TRASH_DIR / entry)):
        # A compacted entry's pin is the only ref holding its commit, and the
        # stub owns it for ever. A same-named archive expiring beside the stub
        # (a hand copy, a restore) must not take it.
        _log(f"KEEP the pin of {entry}: a compacted stub owns it")
        return []
    digest = hashlib.sha256(entry.encode("utf-8", "surrogateescape")).hexdigest()[:10]
    out = _run_git(repo_root, ["for-each-ref", "--format=%(refname)", "refs/archived/"], timeout=15)
    if out is None:
        _log(f"WARN could not list refs/archived for {entry}; any pin is left in place")
        return []
    deleted = []
    for ref in out.splitlines():
        if ref.endswith(f"-{digest}"):
            if _run_git(repo_root, ["update-ref", "-d", ref], timeout=15) is not None:
                deleted.append(ref)
            else:
                _log(f"WARN could not delete {ref}")
    return deleted


def _unlock_anchor(anchor: dict) -> bool:
    """Release the archive lock on ONE registration, verified by identity.

    Re-checks at the moment of acting that the path is still absent, that the
    admin dir still registers that path, and that the lock is still exactly the
    reason we matched — so a registration re-created or re-locked since the scan
    is never touched. Removing the ``locked`` file is what `git worktree unlock`
    does; doing it on the admin dir rather than by path is the point.
    """
    admin, path = anchor["admin"], anchor["path"]
    if not _path_absent(path):
        _log(f"SKIP anchor {admin.name}: {path} exists again (or cannot be read)")
        return False
    if _registration_path(admin) != path or _read_lock_file(admin) != anchor["reason"]:
        _log(f"SKIP anchor {admin.name}: registration changed since the scan")
        return False
    try:
        (admin / "locked").unlink()
    except OSError as e:
        _log(f"WARN could not unlock {admin.name}: {e}")
        return False
    return True


def _prune_anchor(anchor: dict) -> bool:
    """Remove ONE unlocked, directoryless registration — never `git worktree
    prune`, which is repo-wide and would also drop every moved-aside sibling and
    any other unlocked archive anchor (the recovery path measured that hazard).
    Deleting the admin dir is what prune does for a single entry, and it cannot
    touch a working tree."""
    admin, path = anchor["admin"], anchor["path"]
    if not _path_absent(path) or (admin / "locked").exists() or _registration_path(admin) != path:
        _log(f"SKIP pruning {admin.name}: it changed after unlocking")
        return False
    try:
        shutil.rmtree(admin)
    except OSError as e:
        _log(f"WARN could not prune {admin.name}: {e}")
        return False
    return True


def _remove_anchors(repo_root: Path, entry: str, anchors: list[dict]) -> int:
    """Refs, then unlock, then prune — only ever AFTER the archive is gone."""
    for ref in _delete_archive_refs(repo_root, entry):
        _log(f"  deleted {ref}")
    removed = 0
    for anchor in anchors:
        if _unlock_anchor(anchor) and _prune_anchor(anchor):
            removed += 1
            _log(f"  removed anchor for {anchor['path']}")
    return removed


def _expire_trash(
    repo_root: Path, *, days: int, now: float | None = None, dry_run: bool = False,
    allow_network: bool = True,
) -> dict:
    """Expire clean MERGED archives older than ``days``: DELETE THE ARCHIVE, then
    its commit pin, then UNLOCK its anchor, then PRUNE that registration. Unmerged
    archives, merged ones that held uncommitted changes, any whose metadata
    cannot be read, and any the redundancy check does not prove lossless
    (`_archive_redundant`), are never expired.

    The order IS the safety property. The lock keeps an archive's registration
    — and with it the commits the archive points at — alive; once the archive
    is gone there is nothing left for it to protect, so removing it is lossless
    by construction. The reverse order would let `gc` collect the commits of an
    archive that still exists. Nothing is unlocked unless the archive was
    verifiably deleted first, in this run or (retry) in a recorded earlier one.
    """
    now = time.time() if now is None else now
    counts = {"expired": 0, "anchors_removed": 0, "skipped": 0, "retried": 0,
              "kept": 0, "would_expire": 0}
    # The content-verified predicate (#2504). If it cannot load, nothing
    # expires: there is no fallback to the metadata-only checks below.
    redundancy = _load_redundancy_module()
    with _lifecycle_lock() as held:
        if not held:
            _log("SKIP expiry: another lifecycle run (expiry or --recover) holds the lock")
            return counts
        anchors = _archive_anchors(repo_root)
        if anchors is None:
            _log("SKIP expiry: registrations could not be enumerated, so nothing is deleted")
            return counts
        by_entry: dict[str, list[dict]] = {}
        for a in anchors:
            by_entry.setdefault(a["entry"], []).append(a)

        entries = _iter_trash_entries()
        present = {_entry_name(stored) for stored, _ in entries}
        handled: set[str] = set()
        for stored, meta_path in entries:
            name = _entry_name(stored)
            if _SCRATCH_NAME.match(stored.name):
                # A recovery's extraction directory, not an archive. It lives in
                # the trash, so the listing includes it — and expiring it would
                # also disarm the guard just below for the archive it belongs to.
                continue
            if _scratch_dir_for(stored).exists():
                _log(f"SKIP {name}: a recovery left its extraction directory behind")
                counts["skipped"] += 1
                continue
            meta = _read_meta(meta_path)
            age = _entry_age_days(stored, meta, now)
            if age is None or age <= days:
                continue
            if meta.get("lane") != MERGED_LANE or meta.get("had_uncommitted_changes") is not False:
                # UNMERGED ARCHIVES ARE KEPT FOR EVER (owner ruling 2026-09-26),
                # and so are MERGED archives that held uncommitted changes: those
                # changes exist nowhere but the archive (owner ruling 2026-09-27).
                # `had_uncommitted_changes` is recorded at archive time; only an
                # explicit False expires — absent or non-boolean is kept.
                # `lane` is the reaper's own merged/unmerged verdict, recorded at
                # archive time from `_classify`'s `merged` — the same predicate
                # that picked the lane, not a new one. Anything other than an
                # explicit "merged" — "unmerged", absent (entries archived before
                # lanes were recorded), unreadable metadata — is KEPT: an
                # undecidable status fails toward keeping.
                counts["kept"] += 1
                continue
            mine = by_entry.get(name, [])
            live = [a["path"] for a in mine if not _path_absent(a["path"])]
            if live:
                # The anchor's directory is back (a recovery that stopped part
                # way re-locks a PRESENT tree). Deleting the archive would leave
                # a lock nothing could ever clear; hold the whole entry.
                _log(f"SKIP {name}: its registration's directory exists ({live[0]})")
                counts["skipped"] += 1
                continue
            redundant, why = _archive_redundant(
                redundancy, stored, meta, repo_root, allow_network=allow_network,
                reflog_dirs=[a["admin"] for a in mine],
            )
            if not redundant:
                _log(f"KEEP {name}: {why}")
                counts["kept"] += 1
                continue
            summary = {
                "lane": meta.get("lane") or "?",
                "branch": meta.get("branch", ""),
                "unique_commits": (len(meta["unique_commits"])
                                   if isinstance(meta.get("unique_commits"), list) else 0),
                "had_uncommitted_changes": bool(meta.get("had_uncommitted_changes")),
            }
            if dry_run:
                counts["would_expire"] += 1
                _log(f"WOULD EXPIRE {name} ({age:.0f}d, {summary}; {why}) "
                     f"and {len(mine)} anchor(s)")
                continue
            if not _append_record(
                {
                    "event": "expiring",
                    "name": name,
                    "stored_at": str(stored),
                    "anchors": [a["path"] for a in mine],
                    "age_days": round(age, 1),
                    "retention_days": days,
                    "at": datetime.now(UTC).isoformat(),
                    **summary,
                }
            ):
                counts["skipped"] += 1
                continue
            if not _delete_stored(stored, meta_path):
                counts["skipped"] += 1
                continue
            counts["expired"] += 1
            # The POSITIVE record the retry path requires. "expiring" alone is
            # not enough: it is written before the deletion, which can fail.
            _append_record({"event": "deleted", "name": name,
                            "at": datetime.now(UTC).isoformat()})
            _log(f"EXPIRED {name} ({age:.0f}d > {days}d; {summary}; {why})")
            # An archive and a leftover directory can share a base name (a
            # partial cleanup after compressing). The anchor protects whichever
            # form is left, so it goes only once NO stored form of this entry
            # remains; that other form's own turn in this loop removes it.
            if any(_entry_name(s) == name and not _path_absent(s) for s, _m in entries):
                continue
            present.discard(name)
            handled.add(name)
            removed = _remove_anchors(repo_root, name, mine)
            counts["anchors_removed"] += removed
            _append_record(
                {
                    "event": "expired",
                    "name": name,
                    "anchors_removed": removed,
                    "at": datetime.now(UTC).isoformat(),
                }
            )

        # RETRY: an earlier run deleted the archive, then died before removing
        # the anchor. Requires that run's "deleted" record AND the archive absent
        # from a trash directory we just listed successfully.
        if not dry_run and TRASH_DIR.is_dir():
            deleted = _deleted_names()
            for name, mine in by_entry.items():
                if name in present or name in handled or name not in deleted:
                    continue
                if any(not _path_absent(a["path"]) for a in mine):
                    continue
                removed = _remove_anchors(repo_root, name, mine)
                if removed:
                    counts["retried"] += 1
                    counts["anchors_removed"] += removed
                    _log(f"FINISHED expiry of {name}: removed {removed} leftover anchor(s)")
    dry = f"{counts['would_expire']} would expire (dry run), " if dry_run else ""
    _log(
        f"Expiry: {dry}{counts['expired']} archive(s) expired, {counts['anchors_removed']} "
        f"anchor(s) removed, {counts['retried']} earlier expiry finished, "
        f"{counts['skipped']} skipped, {counts['kept']} kept (unmerged, held uncommitted "
        f"changes or files not in its merged head, or undetermined)"
    )
    return counts


def _load_redundancy_module():
    """``scripts/worktree_redundancy.py`` under a private name, or None."""
    import importlib.util

    path = Path(__file__).resolve().parent / "worktree_redundancy.py"
    try:
        spec = importlib.util.spec_from_file_location("_worktree_lifecycle_redundancy", path)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    except Exception as e:  # noqa: BLE001 — any load failure means "expire nothing"
        _log(f"WARN could not load {path.name}: {e}; no archive will expire")
        return None
    return module


def _archive_redundant(
    module, stored: Path, meta: dict, repo_root: Path, *, reflog_dirs: list[Path],
    allow_network: bool = True,
) -> tuple[bool, str]:
    """The predicate's verdict for one archive. Fails CLOSED on any error.

    ``reflog_dirs`` (required) are the admin dirs of the registrations expiry
    would prune.
    """
    if module is None:
        return False, "redundancy check unavailable"
    branch = meta.get("branch") if isinstance(meta.get("branch"), str) else ""

    def verdict(head: str) -> str:  # the head the predicate validated
        return _merge_verdict(branch or head, repo_root, is_branch=bool(branch), tip=head,
                              allow_network=allow_network)

    try:
        redundant, why = module.archive_redundancy(
            stored, meta, repo_root, verdict=verdict, reflog_dirs=reflog_dirs,
        )
    except Exception as e:  # noqa: BLE001
        return False, f"redundancy check failed ({type(e).__name__})"
    return redundant is True, str(why)


# ---------------------------------------------------------------------------
# Compaction: a clean unmerged archive becomes a pinned commit and a stub
# ---------------------------------------------------------------------------

# Owner ruling 2026-11-09/10: an UNMERGED archive older than this, whose every
# file matches its recorded head, is compacted (scripts/worktree_compaction.py).
# Lossless only; anything else keeps its full tarball. Manual for now.
COMPACT_AFTER_DAYS = 30
# Kill switch (`0`/`off` disables), read like STALE_CLAIM_ENV.
COMPACTION_ENV = "GENESIS_WORKTREE_TRASH_COMPACTION"


class _ThisModule:
    """This module's globals, read at call time, as the compaction module's ``lc``:
    late binding, so a test's monkeypatch of TRASH_DIR or a helper is what it
    sees. A private test copy of this script is not in ``sys.modules`` by name."""

    def __getattr__(self, name: str):
        try:
            return globals()[name]
        except KeyError:
            raise AttributeError(name) from None


def _load_compaction_module():
    """``scripts/worktree_compaction.py`` under a private name, or None."""
    import importlib.util

    path = Path(__file__).resolve().parent / "worktree_compaction.py"
    try:
        spec = importlib.util.spec_from_file_location("_worktree_lifecycle_compaction", path)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    except Exception as e:  # noqa: BLE001 — any load failure means "compact nothing"
        _log(f"WARN could not load {path.name}: {e}; nothing is compacted")
        return None
    return module


def _compact_trash(
    repo_root: Path, *, days: int = COMPACT_AFTER_DAYS, dry_run: bool = False,
    now: float | None = None,
) -> dict:
    """Compact eligible archives; every failure keeps them whole."""
    empty = {"compacted": 0, "would_compact": 0, "resumed": 0, "repinned": 0, "skipped": 0,
             "held": 0, "errors": 0, "kept": {}}
    if _env_disabled(COMPACTION_ENV):
        _log(f"Compaction not run: disabled by {COMPACTION_ENV}")
        return empty
    compaction, redundancy = _load_compaction_module(), _load_redundancy_module()
    if compaction is None or redundancy is None:
        return {**empty, "errors": 1}
    return compaction.compact_trash(_ThisModule(), redundancy, repo_root, days=days,
                                    dry_run=dry_run, now=now)


# ---------------------------------------------------------------------------
# Stale session-claim locks
# ---------------------------------------------------------------------------


def _load_claim_module():
    """``scripts/hooks/worktree_claim.py`` under a private name (never
    registered in ``sys.modules``). Stdlib-only, like this file."""
    import importlib.util

    path = Path(__file__).resolve().parent / "hooks" / "worktree_claim.py"
    try:
        spec = importlib.util.spec_from_file_location("_worktree_lifecycle_claim", path)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    except Exception as e:  # noqa: BLE001 — any load failure means "do not release"
        _log(f"WARN could not load {path.name}: {e}")
        return None
    return module


def _release_stale_claims(repo_root: Path, *, dry_run: bool = False) -> int:
    """Release session-claim locks whose claiming process is gone.

    Every judgement is the claim module's own: `read_lock` decides whether the
    lock is OURS (namespaced JSON — a human's lock, a Claude Code agent's lock
    and an archive anchor are all FOREIGN and never touched), `is_releasable`
    decides staleness (pid gone, start time checked, an unreadable /proc is
    "unknown", not "gone"), and `unlock_worktree` re-checks both before acting.
    Staleness is established first and the unlock follows; a claim whose
    directory is missing is left alone, since there is nothing to verify it by.
    """
    claim = _load_claim_module()
    if claim is None:
        return 0
    try:
        worktrees = _list_worktrees(repo_root)
    except WorktreeScanError as e:
        _log(f"SKIP stale-claim release: {e}")
        return 0
    released = 0
    for wt in worktrees:
        if not wt.get("locked"):
            continue
        root = Path(wt["path"])
        if not root.is_dir():
            continue
        lock = claim.read_lock(root)
        if lock is None or lock.foreign:
            continue
        releasable, why = claim.is_releasable(lock)
        if not releasable:
            continue
        # The lock read above came through `<root>/.git`; confirm that admin
        # dir really is THIS registration before acting on it by path.
        admin = claim.gitdir_for(root)
        if admin is None or _registration_path(Path(admin)) != str(root):
            _log(f"SKIP claim on {root}: its .git does not point at its own registration")
            continue
        if dry_run:
            _log(f"WOULD RELEASE claim on {root}: {why}")
            continue
        if claim.unlock_worktree(root):
            released += 1
            _log(f"RELEASED stale claim on {root}: {why}")
    _log(f"Stale-claim release: {released} released")
    return released


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def _refresh_resumed_board(repo_root: Path, resumed: dict, *, no_network: bool) -> None:
    results = classify_all(repo_root, allow_network=not no_network)
    for row in results:
        row.update(resumed.get(row["path"], {}))
    if not no_network:
        _write_board_cache(results)


def _reap_results(results: list[dict], repo_root: Path, *, dry_run: bool, publish: bool) -> None:
    for row in results:
        if row["action"] == "none":
            _log(f"SKIP {row['path']}: {row['reason']}")
            continue
        done = _trash_worktree(
            row, repo_root, dry_run=dry_run,
            lane="merged" if row["merged"] else "unmerged", merge_method=row["merge_method"],
            min_idle_days=MERGED_STALE_DAYS if row["merged"] else UNMERGED_STALE_DAYS,
        )
        if dry_run:
            continue
        row["action"] = "none"
        row["state"] = "archived" if done else STATE_PROTECTED
        row["reason"] = ("archived by this run; recover with --recover" if done
                         else f"archive held this run: {row.pop('held', 'archive interrupted')}")
        if publish:
            _write_board_cache(results)


def main() -> int:
    parser = argparse.ArgumentParser(description="Worktree lifecycle manager")
    parser.add_argument("--dry-run", action="store_true",
                        help="Show what would happen without doing it")
    parser.add_argument("--list-trash", action="store_true",
                        help="Show trash contents")
    parser.add_argument("--recover", metavar="NAME",
                        help="Recover a trashed worktree")
    parser.add_argument("--report-json", action="store_true",
                        help="Print the classification of every worktree as JSON "
                             "and exit, changing nothing")
    parser.add_argument("--resume-archives", action="store_true",
                        help="Finish owned interrupted archives and missing completion records")
    parser.add_argument("--expire-trash", action="store_true",
                        help="Expire clean MERGED archives older than the retention window: "
                             "delete the archive, then unlock and prune its registration. "
                             "OFF by default: deletes nothing unless --retention-days or "
                             f"{RETENTION_ENV} names a window. WARNING: the predicate is "
                             "NOT a losslessness proof (#2504) and can delete content "
                             "found nowhere else")
    parser.add_argument("--retention-days", type=int, default=None, metavar="N",
                        help=f"Retention for --expire-trash; {RETENTION_ENV} "
                             "overrides it (0/off disables)")
    parser.add_argument("--compact-trash", action="store_true",
                        help="Replace each clean UNMERGED archive older than "
                             "--compact-after-days, whose every file matches its "
                             "recorded head, with a refs/archived pin of that head "
                             "and a metadata stub (lossless; --recover recreates "
                             f"it detached). {COMPACTION_ENV}=0 disables")
    parser.add_argument("--compact-after-days", type=int, default=COMPACT_AFTER_DAYS,
                        metavar="N", help="Age for --compact-trash (default "
                                          f"{COMPACT_AFTER_DAYS})")
    parser.add_argument("--release-stale-claims", action="store_true",
                        help="Release session-claim locks whose claiming process "
                             f"is gone ({STALE_CLAIM_ENV}=0 disables)")
    parser.add_argument("--no-network", action="store_true",
                        help="Skip the one merge check that hits the network "
                             "(gh pr list). Faster, and can only ever under-report "
                             "a branch as unmerged — never the reverse")
    args = parser.parse_args()
    _reset_nested_probe_budget()  # one budget per scan, however the script is driven
    # A path is decoded with surrogateescape (see `_run_git`), so a worktree name
    # that is not UTF-8 carries a surrogate into every log line naming it, and a
    # strict stream — which a pipe or the systemd journal is under a UTF-8
    # locale, as the timer runs — RAISED on the first such line and ended the run
    # (MEASURED, run as the timer runs it). Escape what cannot be encoded. The
    # metadata this script writes goes through `json.dumps`, which escapes it
    # already. `--recover` needs it as much as the scan: a raise there landed
    # AFTER the tree had moved and before the checks that report an incomplete
    # result. Commands meant to be pasted are quoted separately.
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(AttributeError, ValueError):
            stream.reconfigure(errors="backslashreplace")

    if args.list_trash:
        _list_trash()
        return 0

    repo_root = _repo_root()

    if args.expire_trash:
        days, source = _resolve_retention_days(args.retention_days)
        if days is None:
            _log(f"Trash expiry not run: {source}")
            return 0
        _log(f"Trash expiry starting ({source}). An archive expires only when its head "
             "is in main and its files match that head (#2504); nothing schedules this run")
        _expire_trash(repo_root, days=days, dry_run=args.dry_run,
                      allow_network=not args.no_network)
        return 0

    if args.compact_trash:
        if args.compact_after_days <= 0:
            _log("Compaction not run: --compact-after-days must be positive")
            return 2
        counts = _compact_trash(repo_root, days=args.compact_after_days, dry_run=args.dry_run)
        # Non-zero for anything a scheduler must not read as success: an entry
        # held part way, a lost pin, an unreadable stub, an unlistable trash.
        return 2 if counts["held"] or counts["errors"] else 0

    if args.release_stale_claims:
        if _env_disabled(STALE_CLAIM_ENV):
            _log(f"Stale-claim release not run: disabled by {STALE_CLAIM_ENV}")
            return 0
        _release_stale_claims(repo_root, dry_run=args.dry_run)
        return 0

    if args.recover:
        # --dry-run must reach the recover path too (#2188): the flag's contract
        # ("Show what would happen without doing it") is taught by the reap path
        # ("WOULD TRASH ..."), so silently dropping it here would perform a full
        # real recovery — thousands of files — under a no-op flag.
        #
        # 2 when the worktree came back but not as it was archived (uncommitted
        # edits not restored, a moved branch, a registration this archive did not
        # hold), so a script or a dispatched session cannot read a partial
        # recovery as success. A dry run only SAYS it would exit 2; the preview
        # itself succeeded, so it exits 0.
        report: dict = {}
        if not _recover(args.recover, repo_root, report, dry_run=args.dry_run):
            return 1
        return 2 if report.get("incomplete") else 0

    if args.report_json:
        try:
            results = classify_all(repo_root, allow_network=not args.no_network)
        except WorktreeScanError as e:
            # Exit non-zero and publish NOTHING. Printing an empty board here
            # would be indistinguishable from a healthy repo with no worktrees,
            # and the caller pipes this into surfaces that cannot tell the two
            # apart. The diagnostic goes to stderr so it cannot be mistaken for
            # the JSON document on stdout.
            print(f"ERROR: could not enumerate worktrees: {e}", file=sys.stderr)
            return 2
        # `--dry-run` means "change nothing", and publishing the board cache is a
        # change — to state the dashboard and the session-start block both read.
        # The two flags are independently accepted, so the combination was
        # reachable and silently mutating shared state during what the caller
        # asked to be a non-mutating inspection.
        publish = not args.no_network and not args.dry_run
        # Publish ONLY a network-complete classification. --no-network skips the
        # gh PR check, which can only ever demote a merged branch to "unmerged" —
        # harmless for the caller who asked for it, corrosive as SHARED state.
        # MEASURED on this install: the degraded run reported 42 at-risk where
        # the complete one reported 11, so publishing it would have put 31
        # false alarms into the session-start block and the dashboard, which
        # cannot tell a degraded board from a current one.
        if args.no_network:
            # STDERR, not _log. `_log` writes to stdout, and under --report-json
            # stdout is a MACHINE-READABLE channel: a prose line ahead of the
            # document makes the whole thing unparseable, which is not a cosmetic
            # problem when the dashboard board shells out to this exact flag and
            # feeds the result to a JSON parser. Verified by running it —
            # `--report-json --no-network | json.load` raised "Extra data: line 1
            # column 5" until this moved. The note still needs saying, so it goes
            # to the stream a human reads and a parser does not.
            print(
                "NOTE --no-network: printing only; the shared board cache is "
                "left as it was (a degraded classification must not become the "
                "board other surfaces read).",
                file=sys.stderr,
            )
        elif args.dry_run:
            print(
                "NOTE --dry-run: printing only; the shared board cache is left "
                "as it was.",
                file=sys.stderr,
            )
        if publish:
            _write_board_cache(results)
        print(json.dumps(results, indent=2))
        return 0

    resumed, resume_failures = _resume_archives(repo_root, dry_run=args.dry_run)
    if args.resume_archives:
        if not args.dry_run:
            try:
                _refresh_resumed_board(repo_root, resumed, no_network=args.no_network)
            except WorktreeScanError as e:
                _log(f"ERROR could not refresh board after resume: {e}")
                return 2
        return 2 if resume_failures else 0

    # Normal run: archive stale worktrees into the trash. Nothing is deleted.
    _log("Worktree lifecycle check starting")

    try:
        results = classify_all(repo_root, allow_network=not args.no_network)
    except WorktreeScanError as e:
        # Do not publish, and do not reap. An empty result here would mean the
        # loop below simply does nothing, which is safe — but _write_board_cache
        # would still overwrite a good board with an empty one, telling every
        # reader that no worktrees exist.
        _log(f"ERROR could not enumerate worktrees: {e} — board NOT updated, nothing reaped")
        return 2
    _log(f"Found {len(results)} linked worktree(s)")
    for row in results:
        row.update(resumed.get(row["path"], {}))
    # Publish BEFORE acting: if a reap below fails partway, the board still
    # describes the tree the run actually saw. NOT under --dry-run, whose whole
    # contract is that it changes nothing on disk.
    if not args.dry_run and not args.no_network:
        _write_board_cache(results)

    # The classification above is the ONLY place a fate is decided; this loop
    # just carries it out. That is deliberate — `--report-json` renders the very
    # same list, so the board cannot describe a worktree one way while the reaper
    # treats it another.
    #
    # There is exactly one destructive action available here, and it is
    # reversible: archive into the trash. The reaper does not delete. A worktree
    # can hold the only surviving trace of the session that produced it —
    # MEASURED 2026-09-10, session 59b971ca authored PR #1702 and has no
    # cc_sessions row and no transcript in any of 532 CC project directories, so
    # its commits are the whole record. A timer must not be what ends that.
    _reap_results(results, repo_root, dry_run=args.dry_run,
                  publish=not args.dry_run and not args.no_network)

    tally: dict[str, int] = {}
    for r in results:
        tally[r["state"]] = tally.get(r["state"], 0) + 1
    _log("States: " + ", ".join(f"{k}={v}" for k, v in sorted(tally.items())))

    _log("Worktree lifecycle check complete")
    return 2 if resume_failures else 0


if __name__ == "__main__":
    sys.exit(main())
