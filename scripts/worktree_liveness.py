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


def _resolve_session_id_from_trailer(trailer_text: str) -> str | None:
    """Extract the 8-hex session id from a Genesis-Session trailer line."""
    m = _GENESIS_SESSION_TRAILER_RE.match(trailer_text.strip())
    if m:
        return m.group(1)
    return None


def _db_connect_ro(db_path: Path):
    """Open a read-only SQLite connection to the Genesis database.

    Returns the connection or None on any failure. A fenced (quarantined)
    database is never opened: the fail-closed degrade is None, which every
    caller already treats as "no heartbeat readable"."""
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


def _heartbeat_within_10min(conn, session_id: str) -> bool:
    """Check whether *session_id* has a heartbeat row with updated_at > now-10m.

    Uses julianday comparison, as the skill already explains, so that heartbeat
    timestamps with 'T' (ISO) and without (sqlite stored) are both parsed correctly.
    """
    try:
        result = conn.execute(
            """SELECT cc_session_id, updated_at
               FROM session_heartbeats
               WHERE cc_session_id LIKE ?
                 AND julianday(updated_at) > julianday('now', '-10 minutes')
               LIMIT 1""",
            (session_id + "%",),
        ).fetchone()
        return result is not None
    except Exception:
        return False


def get_dirty_files(worktree_path: str) -> list[str]:
    """Return a list of tracked dirty/unstaged filenames in *worktree_path*."""
    try:
        result = subprocess.run(
            ["git", "-C", worktree_path, "status", "--short"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode != 0:
            return []
        dirty: list[str] = []
        for line in result.stdout.splitlines():
            if not line:
                continue
            parts = line.split()
            if len(parts) >= 2:
                dirty.append(parts[1])
        return dirty
    except Exception:
        return []


def get_newest_genesis_trailer(worktree_path: str):
    """Return (trailer_text, is_session_live) for the newest Genesis-Session
    trailer on ``origin/main..HEAD``.

    *trailer_text* is the raw ``"Genesis-Session: <id8>"`` string, or ``None``
    when there is no such trailer in the range.
    *is_session_live* is True when that session has a heartbeat within 10 minutes.
    """
    db_path = _GENESIS_DB_DEFAULT
    conn = _db_connect_ro(db_path)
    try:
        result = subprocess.run(
            ["git", "-C", worktree_path, "log",
             "--format=%(trailers:key=Genesis-Session,valueonly)",
             "origin/main..HEAD"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode != 0:
            return None, False

        output = result.stdout.strip()
        if not output:
            return None, False

        # git log outputs one line per commit in the range.
        # Pick the first (newest) non-empty line.
        for line in output.splitlines():
            line = line.strip()
            if not line:
                continue

            session_id = _resolve_session_id_from_trailer(line)
            is_live = False
            if session_id:
                is_live = _heartbeat_within_10min(conn, session_id)

            return line, is_live

        return None, False
    finally:
        with contextlib.suppress(Exception):
            conn.close()


def find_recent_files_for_worktree(worktree_path: str):
    """Return list of ``(file_path, is_live)`` for every ``recent_files.json``
    that names *worktree_path*.

    *file_path* is the exact entry from the json file.
    *is_live* is True when the session that owns that ``recent_files.json`` has a
    recent heartbeat (within 10 min).
    """
    worktree_real = os.path.realpath(worktree_path)
    results: list[tuple[str, bool]] = []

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

        for entry in recent:
            entry_real = os.path.realpath(entry) if os.path.exists(entry) else ""
            if entry_real == worktree_real:
                # Session id is the directory name (UUID-like)
                session_id = session_dir.name
                db_path = _GENESIS_DB_DEFAULT
                conn = _db_connect_ro(db_path)
                try:
                    is_live = False
                    if session_id:
                        is_live = _heartbeat_within_10min(conn, session_id)
                    results.append((entry, is_live))
                finally:
                    with contextlib.suppress(Exception):
                        conn.close()
                break  # one match per session dir is enough

    return results


def read_worktree_lock(worktree_path: str):
    """Return (lock_reason, claim_pid, is_claim_live) for the worktree at
    *worktree_path*.

    *lock_reason* is the raw lock reason string, or ``None`` when the worktree
    is not locked.
    *claim_pid* is the pid from a ``Claimed by`` lock, or ``None``.
    *is_claim_live* is True when *claim_pid* is a running process.
    """
    path = Path(worktree_path).resolve()

    # Strategy 1: read from ``git worktree list --porcelain``
    try:
        result = subprocess.run(
            ["git", "-C", worktree_path, "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode == 0 and result.stdout.strip():
            for line in result.stdout.splitlines():
                if line.startswith("locked "):
                    reason = line[7:].strip()
                    pid = None
                    is_live = False

                    m = re.search(r"\(pid (\d+)\)", reason)
                    if m:
                        pid = int(m.group(1))
                        is_live = _process_is_alive(pid)

                    return reason, pid, is_live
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
    """Check one worktree and return exit code: 0 = all signals say dead,
    1 = any signal says live."""
    any_live = False
    reasons: list[str] = []

    # 1. Tracked dirty files
    dirty = get_dirty_files(worktree_path)
    if dirty:
        reasons.append(f"dirty files: {', '.join(dirty)}")

    # 2. Newest Genesis-Session trailer on origin.main..HEAD + heartbeat
    trailer_text, is_session_live = get_newest_genesis_trailer(worktree_path)
    if trailer_text is not None:
        if is_session_live:
            any_live = True
            reasons.append(
                f"Genesis-Session trailer live: {trailer_text} "
                "(session has recent heartbeat)"
            )
        else:
            reasons.append(
                f"Genesis-Session trailer: {trailer_text} "
                "(session stale, no recent heartbeat)"
            )
    else:
        reasons.append("Genesis-Session trailer: none on origin.main..HEAD")

    # 3. recent_files.json liveness
    rf_results = find_recent_files_for_worktree(worktree_path)
    if any(is_live for _, is_live in rf_results):
        any_live = True
        for path_entry, is_live in rf_results:
            if is_live:
                reasons.append(
                    f"recent_files.json LIVE: {path_entry} "
                    "(session has recent heartbeat)"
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
                    "(pid {claim_pid} not alive)"
                )
        else:
            reasons.append(
                f"Lock: {lock_reason} (no claim pid parsed)"
            )
    else:
        reasons.append("Lock: none")

    if any_live:
        print(f"\nWorktree: {worktree_path}", file=sys.stderr)
        for r in reasons:
            print(f"  {r}", file=sys.stderr)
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
