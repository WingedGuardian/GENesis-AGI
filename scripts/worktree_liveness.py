#!/usr/bin/env python3
"""Read-only worktree liveness check script.

Performs the three-liveness-signal check that the closing-session skill requires:
  1. Genesis-Session trailer on origin.main..HEAD + heartbeat within 10 min
  2. recent_files.json liveness per path
  3. Worktree lock reason + claim lock pid aliveness

Exits non-zero when any signal says the worktree is live (i.e., another session
is working it).  Meant to gate ANY write in a worktree this session did not
create (merge, commit, push, bulk updates included).
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_GENESIS_SESSION_TRAILER_RE = re.compile(r"^Genesis-Session:\s*([0-9a-fA-F]{8})$")

_GENESIS_DB_DEFAULT = Path.home() / "genesis" / "data" / "genesis.db"

_STALE_THRESHOLD_MIN = 10


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _is_hex8(s: str) -> bool:
    """Return True if *s* is a strict 8-hex-id prefix."""
    return bool(re.match(r"^[0-9a-fA-F]{8}$", s))


# Repository-location overrides that must never be inherited: if the caller
# set GIT_DIR/GIT_WORK_TREE/etc, Git would inspect that repository instead
# of the ``-C <worktree>`` target (verified with a Git 2.56 probe).
_GIT_LOCATION_ENV_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
    "GIT_PREFIX",
    "GIT_CEILING_DIRECTORIES",
    "GIT_DISCOVERY_ACROSS_FILESYSTEM",
)


def _sanitized_git_env() -> dict[str, str]:
    """Environment for Git subprocesses with repo-location overrides removed."""
    env = dict(os.environ)
    for var in _GIT_LOCATION_ENV_VARS:
        env.pop(var, None)
    return env


def _resolve_session_id_from_trailer(trailer_text: str) -> str | None:
    """Extract the 8-hex session id from a Genesis-Session trailer line."""
    m = _GENESIS_SESSION_TRAILER_RE.match(trailer_text.strip())
    if m:
        return m.group(1)
    return None


def _db_connect_ro(db_path: Path):
    """Open a read-only SQLite connection to the Genesis database.

    Returns the connection or None on any failure. A fenced (quarantined)
    database is never opened: None is the fail-closed degrade, and callers
    treat it as an *unreadable* heartbeat ("unknown"), never as "dead"."""
    # Admission fence (lazy, fail-closed — this script stays stdlib-only at
    # import time): a fenced database cannot be read.
    _hooks = str(Path(__file__).resolve().parent / "hooks")
    if _hooks not in sys.path:
        sys.path.insert(0, _hooks)
    try:
        from db_admission_check import database_is_fenced
    except Exception:
        database_is_fenced = None  # type: ignore[assignment]
    if database_is_fenced is None or database_is_fenced(db_path):
        return None
    try:
        import sqlite3
        from urllib.request import pathname2url

        db_uri = f"file:{pathname2url(str(db_path))}?mode=ro"
        conn = sqlite3.connect(db_uri, uri=True, timeout=10)
        return conn
    except Exception:
        return None


def _heartbeat_state(conn, session_id: str) -> str:
    """Three-state heartbeat read: "live", "dead", or "unknown".

    "dead" means the query ran and found no fresh row. "unknown" means the
    heartbeat could not be read at all (no connection — fenced/unopenable DB —
    or the query raised). Collapsing unknown into dead is a fail-open: the
    write gate would report "safe to write" for a session it cannot read.

    Uses julianday comparison, as the skill already explains, so that heartbeat
    timestamps with 'T' (ISO) and without (sqlite stored) are both parsed correctly.
    """
    if conn is None or not session_id:
        return "unknown"
    try:
        result = conn.execute(
            """SELECT cc_session_id, updated_at
               FROM session_heartbeats
               WHERE cc_session_id LIKE ?
                 AND julianday(updated_at) > julianday('now', '-10 minutes')
               LIMIT 1""",
            (session_id + "%",),
        ).fetchone()
        return "live" if result is not None else "dead"
    except Exception:
        return "unknown"


def _heartbeat_within_10min(conn, session_id: str) -> bool:
    """True only when the heartbeat is positively read as fresh.

    Kept for callers that only need a boolean; the gate itself uses
    :func:`_heartbeat_state` so an unreadable heartbeat is "unknown",
    never silently "dead".
    """
    return _heartbeat_state(conn, session_id) == "live"


def get_dirty_files(worktree_path: str) -> list[str]:
    """Return tracked dirty filenames in *worktree_path*, complete and unquoted.

    Uses NUL-delimited porcelain v1 (``-z``): filenames with spaces/newlines
    survive intact, a rename/copy reports its destination in the entry and
    the source as the following NUL token (skipped here), and untracked
    files are excluded both by ``--untracked-files=no`` and an explicit
    ``??`` check.
    """
    try:
        result = subprocess.run(
            ["git", "-C", worktree_path, "status", "--porcelain=v1", "-z",
             "--untracked-files=no"],
            capture_output=True,
            timeout=30,
            env=_sanitized_git_env(),
        )
        if result.returncode != 0:
            return []
        tokens = os.fsdecode(result.stdout).split("\0")
        dirty: list[str] = []
        i = 0
        while i < len(tokens):
            entry = tokens[i]
            i += 1
            if len(entry) < 4:  # "XY " + at least one path char
                continue
            status, path = entry[:2], entry[3:]
            if status == "??":
                continue
            if "R" in status or "C" in status:
                i += 1  # skip the source-path token that follows in -z mode
            dirty.append(path)
        return dirty
    except Exception:
        return []


def _get_newest_genesis_trailer_detailed(worktree_path: str):
    """Return (trailer_text, heartbeat_state) for the newest Genesis-Session
    trailer on ``origin/main..HEAD``.

    *trailer_text* is the raw ``"Genesis-Session: <id8>"`` string, or ``None``
    when there is no such trailer in the range.
    *heartbeat_state* is "live"/"dead" from :func:`_heartbeat_state`, or
    "dead" when there is no trailer to check (nothing unread was required).
    An unreadable heartbeat for a discovered trailer is "unknown".
    """
    db_path = _GENESIS_DB_DEFAULT
    conn = _db_connect_ro(db_path)
    try:
        # No ``valueonly``: the parser requires the ``Genesis-Session:``
        # prefix, which valueonly strips — that made session_id always None.
        result = subprocess.run(
            ["git", "-C", worktree_path, "log",
             "--format=%(trailers:key=Genesis-Session)",
             "origin/main..HEAD"],
            capture_output=True,
            text=True,
            timeout=30,
            env=_sanitized_git_env(),
        )
        if result.returncode != 0:
            return None, "dead"

        # git log outputs one line per commit in the range (blank when a
        # commit has no such trailer). Pick the first non-empty line.
        for raw_line in result.stdout.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            session_id = _resolve_session_id_from_trailer(line)
            if session_id is None and _is_hex8(line):
                session_id = line
            if session_id is None:
                return line, "dead"
            return line, _heartbeat_state(conn, session_id)

        return None, "dead"
    finally:
        with contextlib.suppress(Exception):
            if conn is not None:
                conn.close()


def get_newest_genesis_trailer(worktree_path: str):
    """Return (trailer_text, is_session_live) for the newest Genesis-Session
    trailer on ``origin/main..HEAD`` (boolean wrapper over the detailed
    three-state read)."""
    trailer_text, state = _get_newest_genesis_trailer_detailed(worktree_path)
    return trailer_text, state == "live"


def _path_is_at_or_beneath(entry: str, worktree_path: str) -> bool:
    """True when *entry* is *worktree_path* or a path beneath it.

    The recent-files producer stores individual file paths (e.g.
    ``.../worktrees/task/src/a.py``), never the worktree root, so exact
    equality never matches. Component-aware containment keeps a sibling
    such as ``task-other/...`` excluded.
    """
    wt = os.path.normpath(os.path.realpath(os.path.expanduser(worktree_path)))
    candidate = os.path.normpath(os.path.realpath(os.path.expanduser(entry)))
    return candidate == wt or candidate.startswith(wt + os.sep)


def _find_recent_files_detailed(worktree_path: str):
    """Return ``(file_path, heartbeat_state)`` for every recent_files entry
    at or beneath *worktree_path* (state from :func:`_heartbeat_state`)."""
    results: list[tuple[str, str]] = []

    sessions_dir = Path.home() / ".genesis" / "sessions"
    if not sessions_dir.is_dir():
        return results

    for session_dir in sessions_dir.iterdir():
        if not session_dir.is_dir():
            continue
        rf_file = session_dir / "recent_files.json"
        if not rf_file.is_file():
            continue

        try:
            recent = json.loads(rf_file.read_text())
            if not isinstance(recent, list):
                continue
        except Exception:
            continue

        matching = [
            entry for entry in recent
            if isinstance(entry, str) and _path_is_at_or_beneath(entry, worktree_path)
        ]
        if not matching:
            continue

        # Session id is the directory name (UUID-like); one heartbeat read
        # per owning session serves every matching entry in its file.
        conn = _db_connect_ro(_GENESIS_DB_DEFAULT)
        try:
            state = _heartbeat_state(conn, session_dir.name)
        finally:
            with contextlib.suppress(Exception):
                if conn is not None:
                    conn.close()
        results.extend((entry, state) for entry in matching)

    return results


def find_recent_files_for_worktree(worktree_path: str):
    """Return list of ``(file_path, is_live)`` for every ``recent_files.json``
    entry at or beneath *worktree_path* (boolean wrapper over the detailed
    three-state read)."""
    return [
        (entry, state == "live")
        for entry, state in _find_recent_files_detailed(worktree_path)
    ]


def read_worktree_lock(worktree_path: str):
    """Return (lock_reason, claim_pid, is_claim_live) for the worktree at
    *worktree_path*.

    *lock_reason* is the raw lock reason string, or ``None`` when the worktree
    is not locked.
    *claim_pid* is the pid from a ``Claimed by`` lock, or ``None``.
    *is_claim_live* is True when *claim_pid* is a running process.
    """
    path = Path(worktree_path).resolve()

    # Strategy 1: read from ``git worktree list --porcelain``.
    # The listing covers every worktree: only the record whose ``worktree``
    # path matches the requested one (normalized) may contribute its lock —
    # returning the first lock seen would hand back another worktree's claim.
    try:
        result = subprocess.run(
            ["git", "-C", worktree_path, "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=30,
            env=_sanitized_git_env(),
        )
        if result.returncode == 0 and result.stdout.strip():
            target = os.path.normpath(os.path.realpath(str(path)))
            matched_path: str | None = None
            matched_reason: str | None = None

            def _parse_lock(reason: str):
                pid = None
                is_live = False
                m = re.search(r"\(pid (\d+)\)", reason)
                if m:
                    pid = int(m.group(1))
                    is_live = _process_is_alive(pid)
                return reason, pid, is_live

            for line in result.stdout.splitlines():
                if line.startswith("worktree "):
                    if (
                        matched_reason is not None
                        and matched_path is not None
                        and os.path.normpath(os.path.realpath(matched_path)) == target
                    ):
                        return _parse_lock(matched_reason)
                    matched_path = line[len("worktree "):].strip()
                    matched_reason = None
                elif (
                    line.startswith("locked")
                    and matched_path is not None
                    and os.path.normpath(os.path.realpath(matched_path)) == target
                ):
                    matched_reason = line[len("locked"):].strip()
            if (
                matched_reason is not None
                and matched_path is not None
                and os.path.normpath(os.path.realpath(matched_path)) == target
            ):
                return _parse_lock(matched_reason)
            # Requested worktree's own record (unlocked, or absent from the
            # listing): fall through to the direct-file fallback below.
    except Exception:
        pass

    # Strategy 2: read the ``locked`` file directly from the gitdir
    try:
        gitfile = path / ".git"
        if gitfile.is_file():
            raw = gitfile.read_bytes()
            if raw.startswith(b"gitdir: "):
                target = os.fsdecode(raw[8:].rstrip(b"\r\n"))
                gitdir = Path(target) if Path(target).is_absolute() else path / Path(target)
                if gitdir.is_dir():
                    locked_file = gitdir / "locked"
                    if locked_file.exists():
                        raw_lock = locked_file.read_text(
                            encoding="utf-8", errors="replace"
                        ).strip()
                        pid = None
                        is_live = False

                        m = re.search(r"\(pid (\d+)\)", raw_lock)
                        if m:
                            pid = int(m.group(1))
                            is_live = _process_is_alive(pid)

                        return raw_lock, pid, is_live
    except Exception:
        pass

    return None, None, False


def _process_is_alive(pid: int) -> bool:
    """Return True when a process with *pid* is alive.

    Uses ``os.kill(pid, 0)`` — signal 0 does not deliver a signal, it only
    checks that the process exists.
    """
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        # Process exists but we lack permission to signal it.
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def _check_one(worktree_path: str) -> int:
    """Check one worktree and return exit code: 0 = every required signal
    was read and says dead, 1 = any signal says live or was unreadable
    (unknown). Collected observations print for both outcomes."""
    any_live = False
    any_unknown = False
    reasons: list[str] = []

    # 1. Tracked dirty files
    dirty = get_dirty_files(worktree_path)
    if dirty:
        reasons.append(f"dirty files: {', '.join(dirty)}")

    # 2. Newest Genesis-Session trailer on origin.main..HEAD + heartbeat
    trailer_text, hb_state = _get_newest_genesis_trailer_detailed(worktree_path)
    if trailer_text is not None:
        if hb_state == "live":
            any_live = True
            reasons.append(
                f"Genesis-Session trailer live: {trailer_text} "
                "(session has recent heartbeat)"
            )
        elif hb_state == "unknown":
            any_unknown = True
            reasons.append(
                f"Genesis-Session trailer heartbeat UNKNOWN (unreadable): "
                f"{trailer_text} (heartbeat could not be read)"
            )
        else:
            reasons.append(
                f"Genesis-Session trailer: {trailer_text} "
                "(session stale, no recent heartbeat)"
            )
    else:
        reasons.append("Genesis-Session trailer: none on origin.main..HEAD")

    # 3. recent_files.json liveness — report every match, stale included;
    # the liveness state only decides the exit code.
    for path_entry, state in _find_recent_files_detailed(worktree_path):
        if state == "live":
            any_live = True
            reasons.append(
                f"recent_files.json LIVE: {path_entry} "
                "(session has recent heartbeat)"
            )
        elif state == "unknown":
            any_unknown = True
            reasons.append(
                f"recent_files.json heartbeat UNKNOWN (unreadable): "
                f"{path_entry} (heartbeat could not be read)"
            )
        else:
            reasons.append(
                f"recent_files.json stale: {path_entry} "
                "(session has no recent heartbeat)"
            )

    # 4. Worktree lock + claim pid liveness
    lock_reason, claim_pid, is_claim_live = read_worktree_lock(worktree_path)
    if lock_reason is not None:
        if claim_pid is not None:
            if is_claim_live:
                any_live = True
                reasons.append(
                    f"Claim lock LIVE: {lock_reason}"
                )
            else:
                reasons.append(
                    f"Claim lock: {lock_reason} "
                    f"(pid {claim_pid} not alive)"
                )
        else:
            reasons.append(
                f"Lock: {lock_reason} (no claim pid parsed)"
            )
    else:
        reasons.append("Lock: none")

    print(f"Worktree: {worktree_path}", file=sys.stderr)
    for r in reasons:
        print(f"  {r}", file=sys.stderr)

    if any_live or any_unknown:
        if any_unknown and not any_live:
            print(
                "Worktree: heartbeat unreadable (unknown) -- write clearance withheld",
                file=sys.stderr,
            )
        return 1

    print(f"Worktree: {worktree_path} -- all signals indicate dead (safe to write)", file=sys.stderr)
    return 0


def main() -> int:
    """Entry point. Accepts one or more worktree paths."""
    if len(sys.argv) < 2:
        print(
            "Usage: python3 scripts/worktree_liveness.py <worktree-path> [...]",
            file=sys.stderr,
        )
        return 1

    worktree_paths = sys.argv[1:]
    exit_code = 0

    for path in worktree_paths:
        rc = _check_one(path)
        exit_code = max(exit_code, rc)
        print()  # blank line between worktrees

    return exit_code


if __name__ == "__main__":
    sys.exit(main())
