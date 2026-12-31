"""Hook-side registration of external terminals. No Claude process inference."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from genesis.db.connection import connect_sqlite_rw
from genesis.db.crud.session_charters import is_full_session_id

Registration = Literal["created", "active", "client_mismatch", "unavailable"]


def ensure_terminal_session_and_charter_sync(
    db_path: Path, session_id: str, *, client: str, model: str | None
) -> Registration:
    """Confirm both records in one short write transaction, including on resume."""
    if (client != "antigravity" or not isinstance(session_id, str)
            or session_id.strip() != session_id or not is_full_session_id(session_id)):
        return "client_mismatch"
    slug = model.strip() if isinstance(model, str) else ""
    if len(slug) > 128 or not slug.isprintable():
        slug = ""
    try:
        with closing(connect_sqlite_rw(db_path, existing_only=True, timeout=1.0)) as conn, conn:
            # Serialize ownership checks with both inserts. A rejected transaction
            # has made no changes. Any later exception rolls both records back.
            conn.execute("BEGIN IMMEDIATE")
            owners = conn.execute(
                "SELECT 1 FROM cc_sessions WHERE id = ? OR cc_session_id = ? LIMIT 2",
                (session_id, session_id),
            ).fetchall()
            now = datetime.now(UTC).isoformat()
            if not owners:
                # Charters have no client of their own. Never claim detached data.
                if conn.execute(
                    "SELECT 1 FROM session_charters WHERE session_id = ? UNION ALL "
                    "SELECT 1 FROM session_ledger WHERE session_id = ? LIMIT 1",
                    (session_id, session_id),
                ).fetchone():
                    return "client_mismatch"
                conn.execute(
                    "INSERT INTO cc_sessions "
                    "(id, cc_session_id, client, session_type, source_tag, status, pid, model, "
                    " started_at, last_activity_at) VALUES (?,?,?,'foreground','foreground',"
                    "'active',NULL,?,?,?)",
                    (session_id, session_id, client, slug or "unknown", now, now),
                )
            else:
                if len(owners) != 1:
                    return "client_mismatch"
                updated = conn.execute(
                    "UPDATE cc_sessions SET status='active', completed_at=NULL, "
                    "checkpointed_at=NULL, last_activity_at=?, model=COALESCE(?,model) "
                    "WHERE id=? AND cc_session_id=id AND client=? AND pid IS NULL "
                    "AND source_tag='foreground' AND session_type='foreground' "
                    "AND status IN ('active','checkpointed','completed','expired')",
                    (now, slug or None, session_id, client),
                )
                if updated.rowcount != 1:
                    return "client_mismatch"
            conn.execute(
                "INSERT INTO session_charters (session_id, pointers, compaction_count, created_at) "
                "VALUES (?, '[]', 0, ?) ON CONFLICT(session_id) DO NOTHING",
                (session_id, now),
            )
        return "active" if owners else "created"
    except (sqlite3.Error, OSError, ValueError, RuntimeError):
        return "unavailable"
