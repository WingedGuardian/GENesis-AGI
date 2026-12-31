#!/usr/bin/env python3
"""Genesis status line for Claude Code's native ``statusLine`` setting.

Renders one line of session state that otherwise lives a command away:

    <branch> · ledger:<open rows> · PR#<n>:<review state>

Wire it in user settings (``~/.claude/settings.json``), pointing at the MAIN
checkout — run from a linked worktree the database resolves to that worktree's
absent ``data/`` and the ledger field reads ``—``::

    "statusLine": {"type": "command",
                   "command": "python3 <repo>/scripts/genesis_statusline.py"}

The status-line slot is SINGULAR. To keep another status line you already use,
compose them IN THE SETTINGS COMMAND, giving each the same stdin::

    sh -c 'in=$(cat); printf %s "$in" | python3 <repo>/scripts/genesis_statusline.py;
           printf %s "$in" | <your existing status-line command>; true'

The trailing ``; true`` is load-bearing: Claude Code blanks the WHOLE status line
when the command exits non-zero, and without it the other command's exit status
becomes the recipe's — so its failure would hide this line too.

Composition deliberately lives there rather than in this script: running
another program from here means owning its timeouts, its process group and its
cancellation, and every one of those proved to be its own source of defects.

Sources — each read through the module that owns it, never re-implemented here:

- branch: ``review_state.get_current_branch``.
- ledger: the canonical ``session_ledger`` table, read-only (WAL-aware URI,
  admission fence honoured). Deliberately NOT the ``charter.md`` mirror: writers
  outside the ledger MCP tools change the DB without refreshing it, and a
  measured mirror disagreed with the DB.
- PR: Claude Code's own stdin payload (``pr.number`` / ``pr.review_state``) —
  no GitHub call from this script.

Advisory by construction: any field it cannot read renders as ``—``, and the
script exits 0 with a line, because Claude Code blanks the status line on a
non-zero exit or empty output. Nothing enforces anything from it.
"""

from __future__ import annotations

import contextlib
import json
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
for _p in (_REPO / "src", _REPO / "scripts", _REPO / "scripts" / "hooks"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

_SEP = " · "
_ABSENT = "—"


def _db_path() -> Path:
    from genesis.env import genesis_db_path

    return genesis_db_path()


def _branch(cwd: str | None) -> str:
    """The current branch — ``"unknown"`` outside a git checkout."""
    import review_state

    return review_state.get_current_branch(cwd=cwd)


def _open_ledger_rows(session_id: object) -> int | None:
    """Open + in-progress ledger rows for the session, or None when unknown.

    None covers: no session id, a missing/fenced/locked DB, an un-migrated
    install, and a session with no charter row yet (no ledger exists, which is
    not the same as an empty one).
    """
    import sqlite3

    from db_admission_check import database_is_fenced, external_owner
    from session_heartbeat import ro_uri

    if not isinstance(session_id, str) or not session_id:
        return None
    db = _db_path()
    if not db.exists() or database_is_fenced(db):
        return None
    conn = sqlite3.connect(ro_uri(db), uri=True, timeout=0.5)
    try:
        conn.execute("PRAGMA busy_timeout=300")
        conn.execute("BEGIN")
        if external_owner(conn, session_id):
            return None
        if (
            conn.execute(
                "SELECT 1 FROM session_charters WHERE session_id = ?", (session_id,)
            ).fetchone()
            is None
        ):
            return None
        (n,) = conn.execute(
            "SELECT COUNT(*) FROM session_ledger WHERE session_id = ?"
            " AND status IN ('open','in_progress')",
            (session_id,),
        ).fetchone()
        return int(n)
    finally:
        conn.close()


def _pr_field(data: dict) -> str:
    pr = data.get("pr")
    number = pr.get("number") if isinstance(pr, dict) else None
    if not isinstance(number, int) or isinstance(number, bool):
        return f"PR:{_ABSENT}"
    state = pr.get("review_state")
    return f"PR#{number}" + (f":{state}" if isinstance(state, str) and state else "")


def render(data: dict) -> str:
    cwd = data.get("cwd")
    if not isinstance(cwd, str):
        ws = data.get("workspace")
        cwd = ws.get("current_dir") if isinstance(ws, dict) else None

    branch = _ABSENT
    try:
        current = _branch(cwd)
        if current and current != "unknown":
            branch = current
    except Exception:  # noqa: BLE001 — advisory display; a field degrades, the line survives
        pass

    try:
        n = _open_ledger_rows(data.get("session_id"))
    except Exception:  # noqa: BLE001 — same contract
        n = None
    ledger = f"ledger:{_ABSENT if n is None else n}"

    return _SEP.join((branch, ledger, _pr_field(data)))


def main(argv: list[str] | None = None) -> int:
    """Read CC's JSON payload from stdin, print one status line, exit 0.

    ``argv`` is accepted for call-compatibility and ignored: the script takes
    no options.
    """
    with contextlib.suppress(AttributeError, ValueError):
        sys.stdout.reconfigure(errors="replace")

    try:
        data = json.loads(sys.stdin.read())
    except (ValueError, RecursionError):
        data = {}
    if not isinstance(data, dict):
        data = {}

    try:
        line = render(data)
    except Exception:  # noqa: BLE001 — last resort: an empty line blanks the whole status line
        line = _SEP.join((_ABSENT, f"ledger:{_ABSENT}", f"PR:{_ABSENT}"))
    print(line, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
