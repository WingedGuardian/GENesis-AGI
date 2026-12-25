#!/usr/bin/env python3
# Read-only worktree liveness check for closing-session (stdlib only).
# Per worktree: tracked-dirty files; newest Genesis-Session trailer on
# origin/main..HEAD + heartbeat; recent_files.json matches + heartbeats;
# worktree lock (claim pid liveness). Exit non-zero when any signal is
# live/unknown, the trailer lookup fails, or tracked files are dirty.
import contextlib
import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path
from urllib.request import pathname2url

_DB = Path.home() / "genesis" / "data" / "genesis.db"
_SESSIONS = Path.home() / ".genesis" / "sessions"
_TRAILER = re.compile(r"^(?:Genesis-Session:\s*)?([0-9a-fA-F]{8})$")

def _run(wt, *args):
    # A caller-set GIT_DIR/GIT_WORK_TREE must not redirect these reads.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        return subprocess.run(["git", "-C", wt, *args], capture_output=True, timeout=30, env=env)
    except Exception:
        return None

def _db_connect_ro(path=None):
    path = path or _DB
    hooks = str(Path(__file__).resolve().parent / "hooks")
    if hooks not in sys.path:
        sys.path.insert(0, hooks)
    try:
        from db_admission_check import database_is_fenced
        return None if database_is_fenced(path) else sqlite3.connect(f"file:{pathname2url(str(path))}?mode=ro", uri=True, timeout=10)  # fenced DB never opened
    except Exception:
        return None

def _heartbeat(sid):
    # Empty-trailer guard: never query with an empty prefix. `LIKE '%'` would
    # match every live session including the caller's own and report an idle
    # worktree as owned; callers do not query at all without a trailer.
    # julianday(): updated_at is '2026-09-15T15:17:36+00:00' (T) while
    # datetime('now', ...) is '2026-09-15 15:08:09' (space). As text 'T' > ' ',
    # so a two-hour-stale heartbeat passes a ten-minute window; julianday()
    # parses both spellings and compares numerically. Unreadable != dead.
    conn = _db_connect_ro() if sid else None
    if conn is None:
        return "unknown"
    try:
        row = conn.execute("SELECT 1 FROM session_heartbeats WHERE cc_session_id LIKE ? AND julianday(updated_at) > julianday('now', '-10 minutes') LIMIT 1", (sid + "%",)).fetchone()
        return "live" if row else "dead"
    except Exception:
        return "unknown"
    finally:
        with contextlib.suppress(Exception):
            conn.close()

def _dirty(wt):
    r = _run(wt, "status", "--porcelain=v1", "-z", "--untracked-files=no")
    if r is None or r.returncode != 0:
        return None
    dirty, it = [], iter(os.fsdecode(r.stdout).split("\0"))
    for entry in it:
        if len(entry) < 4 or entry[:2] == "??":
            continue
        if entry[0] in "RC" or entry[1] in "RC":  # rename/copy: next token is the source
            next(it, None)
        dirty.append(entry[3:])
    return dirty

def _trailer(wt):
    # (None, 'dead') = no trailer. (None, 'error') = git log failed: a failed
    # lookup is not 'no trailer' and the caller must fail closed on it.
    r = _run(wt, "log", "--format=%(trailers:key=Genesis-Session)", "origin/main..HEAD")
    if r is None or r.returncode != 0:
        return None, "error"
    for raw in os.fsdecode(r.stdout).splitlines():
        if line := raw.strip():
            m = _TRAILER.match(line)
            return (line, _heartbeat(m.group(1))) if m else (line, "dead")
    return None, "dead"

def _recent(wt):
    out, target = [], os.path.realpath(wt)
    if not _SESSIONS.is_dir():
        return out
    for d in sorted(_SESSIONS.iterdir()):
        try:
            entries = json.loads((d / "recent_files.json").read_text())
        except Exception:
            continue
        hits = [e for e in entries if isinstance(e, str) and (lambda p: p == target or p.startswith(target + os.sep))(os.path.realpath(e))] if isinstance(entries, list) else []
        if hits:
            out.extend((e, _heartbeat(d.name)) for e in hits)
    return out

def _alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:  # PermissionError included: the process exists
        return True

def _lock(wt):
    r = _run(wt, "worktree", "list", "--porcelain")
    if r is None or r.returncode != 0:
        return None, None
    target, cur = os.path.realpath(wt), None
    for line in os.fsdecode(r.stdout).splitlines():
        if line.startswith("worktree "):
            cur = line[len("worktree "):].strip()
        elif line.startswith("locked") and cur and os.path.realpath(cur) == target:
            reason = line[len("locked"):].strip()
            m = re.search(r"\(pid (\d+)\)", reason)
            return reason, int(m.group(1)) if m else None
    return None, None

def _check_one(wt):
    reasons, blocked = [], False
    dirty = _dirty(wt)
    if dirty is None:
        blocked = True
        reasons.append("dirty check: git status failed (unreadable -- write clearance withheld)")
    elif dirty:
        reasons.append(f"dirty files: {', '.join(dirty)}")
    raw, state = _trailer(wt)
    if state == "error":
        blocked = True
        reasons.append("Genesis-Session trailer lookup FAILED (git log error) -- failing closed")
    elif raw is None:
        reasons.append("Genesis-Session trailer: none on origin/main..HEAD")
    else:
        blocked |= state != "dead"
        reasons.append({"live": f"Genesis-Session trailer live: {raw} (session has recent heartbeat)", "unknown": f"Genesis-Session trailer heartbeat UNKNOWN (unreadable): {raw}", "dead": f"Genesis-Session trailer: {raw} (session stale, no recent heartbeat)"}[state])
    for entry, st in _recent(wt):
        blocked |= st != "dead"
        reasons.append({"live": f"recent_files.json LIVE: {entry}", "unknown": f"recent_files.json heartbeat UNKNOWN (unreadable): {entry}", "dead": f"recent_files.json stale: {entry} (session has no recent heartbeat)"}[st])
    reason, pid = _lock(wt)
    # A pid naming this session's own process or its parent is own lock, not
    # another session's: never block on it.
    if reason is None:
        reasons.append("Lock: none")
    elif pid is None:
        reasons.append(f"Lock: {reason} (no claim pid parsed)")
    elif pid in (os.getpid(), os.getppid()):
        reasons.append(f"Claim lock: {reason} (pid {pid} is this session's own process or its parent -- treated as own)")
    elif _alive(pid):
        blocked = True
        reasons.append(f"Claim lock LIVE: {reason}")
    else:
        reasons.append(f"Claim lock: {reason} (pid {pid} not alive)")
    print("\n".join([f"Worktree: {wt}", *[f"  {r}" for r in reasons]]), file=sys.stderr)
    if blocked:
        return 1
    if dirty:
        # Tracked-dirty alone is not 'live' but is uncommitted work: say so
        # and withhold clearance -- never report it as safe to write.
        print(f"Worktree: {wt} -- uncommitted changes present (write clearance withheld)", file=sys.stderr)
        return 1
    print(f"Worktree: {wt} -- all signals indicate dead (safe to write)", file=sys.stderr)
    return 0

def main():
    if len(sys.argv) < 2:
        print("Usage: python3 scripts/worktree_liveness.py <worktree-path> [...]", file=sys.stderr)
        return 1
    code = 0
    for wt in sys.argv[1:]:
        code = max(code, _check_one(wt))
        print()
    return code

if __name__ == "__main__":
    sys.exit(main())
