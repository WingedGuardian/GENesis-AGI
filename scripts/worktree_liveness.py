#!/usr/bin/env python3
"""Read-only worktree liveness check — three-signal gate for closing-session.

Checks: (1) Genesis-Session trailer + heartbeat, (2) recent_files.json liveness,
(3) worktree lock + claim pid. Exits non-zero when any signal says live.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

_GENESIS_SESSION_TRAILER_RE = re.compile(r"^Genesis-Session:\s*([0-9a-fA-F]{8})$")
_GENESIS_DB_DEFAULT = Path.home() / "genesis" / "data" / "genesis.db"
_GIT_LOCATION_ENV_VARS = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE",
    "GIT_PREFIX", "GIT_CEILING_DIRECTORIES", "GIT_DISCOVERY_ACROSS_FILESYSTEM",
)

def _sanitized_git_env() -> dict[str, str]:
    env = dict(os.environ)
    for var in _GIT_LOCATION_ENV_VARS:
        env.pop(var, None)
    return env

def _is_hex8(s: str) -> bool:
    return bool(re.match(r"^[0-9a-fA-F]{8}$", s))

def _resolve_session_id_from_trailer(trailer_text: str) -> str | None:
    m = _GENESIS_SESSION_TRAILER_RE.match(trailer_text.strip())
    return m.group(1) if m else None

def _db_connect_ro(db_path: Path):
    _hooks = str(Path(__file__).resolve().parent / "hooks")
    if _hooks not in sys.path:
        sys.path.insert(0, _hooks)
    try:
        from db_admission_check import database_is_fenced
    except Exception:
        database_is_fenced = None
    if database_is_fenced is None or database_is_fenced(db_path):
        return None
    import sqlite3
    from urllib.request import pathname2url
    db_uri = f"file:{pathname2url(str(db_path))}?mode=ro"
    return sqlite3.connect(db_uri, uri=True, timeout=10)

def _heartbeat_state(conn, session_id: str) -> str:
    """Three-state heartbeat: "live", "dead", or "unknown".

    Uses julianday comparison so timestamps with 'T' (ISO) and without (sqlite
    stored) are both parsed correctly. An unreadable heartbeat is 'unknown',
    never silently 'dead' — failing closed protects writes."""
    if conn is None or not session_id:
        return "unknown"
    try:
        result = conn.execute(
            "SELECT cc_session_id, updated_at FROM session_heartbeats "
            "WHERE cc_session_id LIKE ? AND julianday(updated_at) > "
            "julianday('now', '-10 minutes') LIMIT 1",
            (session_id + "%",),
        ).fetchone()
        return "live" if result is not None else "dead"
    except Exception:
        return "unknown"

def _heartbeat_within_10min(conn, session_id: str) -> bool:
    return _heartbeat_state(conn, session_id) == "live"

def get_dirty_files(worktree_path: str) -> list[str]:
    try:
        result = subprocess.run(
            ["git", "-C", worktree_path, "status", "--porcelain=v1", "-z",
             "--untracked-files=no"],
            capture_output=True, timeout=30, env=_sanitized_git_env(),
        )
        if result.returncode != 0:
            return []
        tokens = os.fsdecode(result.stdout).split("\0")
        dirty, i = [], 0
        while i < len(tokens):
            entry = tokens[i]; i += 1
            if len(entry) < 4:
                continue
            status, path = entry[:2], entry[3:]
            if status == "??":
                continue
            if "R" in status or "C" in status:
                i += 1
            dirty.append(path)
        return dirty
    except Exception:
        return []

def _get_newest_genesis_trailer_detailed(worktree_path: str):
    db_path = _GENESIS_DB_DEFAULT
    conn = _db_connect_ro(db_path)
    try:
        result = subprocess.run(
            ["git", "-C", worktree_path, "log",
             "--format=%(trailers:key=Genesis-Session)", "origin/main..HEAD"],
            capture_output=True, text=True, timeout=30, env=_sanitized_git_env(),
        )
        if result.returncode != 0:
            # Fail closed: a failed git log must not read as "no trailer" and
            # exit 0; treat it as live to withhold write clearance.
            return "GENESIS-SESSION-ERROR", "live"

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
    trailer_text, state = _get_newest_genesis_trailer_detailed(worktree_path)
    return trailer_text, state == "live"

def _path_is_at_or_beneath(entry: str, worktree_path: str) -> bool:
    wt = os.path.normpath(os.path.realpath(os.path.expanduser(worktree_path)))
    candidate = os.path.normpath(os.path.realpath(os.path.expanduser(entry)))
    return candidate == wt or candidate.startswith(wt + os.sep)

def _find_recent_files_detailed(worktree_path: str):
    results = []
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
        matching = [e for e in recent if isinstance(e, str)
                    and _path_is_at_or_beneath(e, worktree_path)]
        if not matching:
            continue
        conn = _db_connect_ro(_GENESIS_DB_DEFAULT)
        try:
            state = _heartbeat_state(conn, session_dir.name)
        finally:
            with contextlib.suppress(Exception):
                if conn is not None:
                    conn.close()
        results.extend((e, state) for e in matching)
    return results

def find_recent_files_for_worktree(worktree_path: str):
    return [(e, s == "live") for e, s in _find_recent_files_detailed(worktree_path)]

def read_worktree_lock(worktree_path: str):
    path = Path(worktree_path).resolve()
    try:
        result = subprocess.run(
            ["git", "-C", worktree_path, "worktree", "list", "--porcelain"],
            capture_output=True, text=True, timeout=30, env=_sanitized_git_env(),
        )
        if result.returncode == 0 and result.stdout.strip():
            target = os.path.normpath(os.path.realpath(str(path)))
            matched_path, matched_reason = None, None
            def _parse_lock(reason: str):
                pid = None; is_live = False
                m = re.search(r"\(pid (\d+)\)", reason)
                if m:
                    pid = int(m.group(1))
                    is_live = _process_is_alive(pid)
                    me = os.getpid(); parent = os.getppid()
                    if pid == me or pid == parent:
                        is_live = False
                return reason, pid, is_live
            for line in result.stdout.splitlines():
                if line.startswith("worktree "):
                    if matched_reason is not None and matched_path is not None:
                        if os.path.normpath(os.path.realpath(matched_path)) == target:
                            return _parse_lock(matched_reason)
                    matched_path = line[len("worktree "):].strip()
                    matched_reason = None
                elif line.startswith("locked") and matched_path is not None:
                    if os.path.normpath(os.path.realpath(matched_path)) == target:
                        matched_reason = line[len("locked"):].strip()
            if matched_reason is not None and matched_path is not None:
                if os.path.normpath(os.path.realpath(matched_path)) == target:
                    return _parse_lock(matched_reason)
    except Exception:
        pass
    try:
        gitfile = path / ".git"
        if gitfile.is_file():
            raw = gitfile.read_bytes()
            if raw.startswith(b"gitdir: "):
                target = os.fsdecode(raw[8:].rstrip(b"\r\n"))
                gitdir = Path(target) if Path(target).is_absolute() else path / Path(target)
                if gitdir.is_dir():
                    lf = gitdir / "locked"
                    if lf.exists():
                        raw_lock = lf.read_text(encoding="utf-8", errors="replace").strip()
                        pid = None; is_live = False
                        m = re.search(r"\(pid (\d+)\)", raw_lock)
                        if m:
                            pid = int(m.group(1)); is_live = _process_is_alive(pid)
                        return raw_lock, pid, is_live
    except Exception:
        pass
    return None, None, False

def _process_is_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0); return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False

def _check_one(worktree_path: str) -> int:
    any_live = False; any_unknown = False; reasons = []
    dirty = get_dirty_files(worktree_path)
    if dirty:
        reasons.append(f"dirty files: {', '.join(dirty)}")

    trailer_text, hb_state = _get_newest_genesis_trailer_detailed(worktree_path)
    if trailer_text is not None:
        if hb_state == "live":
            any_live = True; reasons.append(
                f"Genesis-Session trailer live: {trailer_text} "
                "(session has recent heartbeat)")
        elif hb_state == "unknown":
            any_unknown = True; reasons.append(
                f"Genesis-Session trailer heartbeat UNKNOWN (unreadable): "
                f"{trailer_text} (heartbeat could not be read)")
        else:
            reasons.append(
                f"Genesis-Session trailer: {trailer_text} "
                "(session stale, no recent heartbeat)")
    else:
        reasons.append("Genesis-Session trailer: none on origin.main..HEAD")

    for path_entry, state in _find_recent_files_detailed(worktree_path):
        if state == "live":
            any_live = True; reasons.append(
                f"recent_files.json LIVE: {path_entry} "
                "(session has recent heartbeat)")
        elif state == "unknown":
            any_unknown = True; reasons.append(
                f"recent_files.json heartbeat UNKNOWN (unreadable): "
                f"{path_entry} (heartbeat could not be read)")
        else:
            reasons.append(
                f"recent_files.json stale: {path_entry} "
                "(session has no recent heartbeat)")

    lock_reason, claim_pid, is_claim_live = read_worktree_lock(worktree_path)
    if lock_reason is not None:
        if claim_pid is not None:
            if is_claim_live:
                any_live = True; reasons.append(f"Claim lock LIVE: {lock_reason}")
            else:
                reasons.append(
                    f"Claim lock: {lock_reason} (pid {claim_pid} not alive)")
        else:
            reasons.append(f"Lock: {lock_reason} (no claim pid parsed)")
    else:
        reasons.append("Lock: none")

    print(f"Worktree: {worktree_path}", file=sys.stderr)
    for r in reasons:
        print(f"  {r}", file=sys.stderr)

    if any_live or any_unknown:
        if any_unknown and not any_live:
            print("Worktree: heartbeat unreadable (unknown) -- write clearance "
                   "withheld", file=sys.stderr)
        return 1

    if dirty:
        print(f"Worktree: {worktree_path} -- "
              f"uncommitted changes present (write clearance withheld)",
              file=sys.stderr)
        return 1

    print(f"Worktree: {worktree_path} -- all signals indicate dead "
          "(safe to write)", file=sys.stderr)
    return 0

def main() -> int:
    if len(sys.argv) < 2:
        print("Usage: python3 scripts/worktree_liveness.py "
              "<worktree-path> [...]", file=sys.stderr)
        return 1
    exit_code = 0
    for path in sys.argv[1:]:
        rc = _check_one(path)
        exit_code = max(exit_code, rc)
        print()
    return exit_code

if __name__ == "__main__":
    sys.exit(main())
