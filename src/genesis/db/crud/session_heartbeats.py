"""CRUD operations for session_heartbeats table.

Provides both async (runtime) and sync (hook) versions for cross-session
awareness. The proactive memory hook uses sync versions for speed (<5ms);
the runtime uses async versions for cleanup and queries.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta

import aiosqlite

logger = logging.getLogger(__name__)


def _sync_timeout(timeout: float, deadline: float | None) -> float:
    """Cap a synchronous SQLite timeout at the remaining run deadline."""
    if deadline is None:
        return timeout
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("session heartbeat deadline expired")
    return min(timeout, remaining)


def _install_deadline_handler(conn: sqlite3.Connection, deadline: float | None) -> None:
    """Interrupt SQLite query work once the optional deadline expires."""
    if deadline is not None:
        conn.set_progress_handler(
            lambda: 1 if time.monotonic() >= deadline else 0,
            1000,
        )


# Sessions not updated within this window are considered stale
_STALE_THRESHOLD = timedelta(minutes=10)

# Why the conflict clause COALESCEs almost everything (both upserts below): this
# row has SEVERAL independent PARTIAL writers, each knowing a different subset --
# the UserPromptSubmit hook knows the prompt and the tool digest, a tool-use
# refresh knows only that the session is still alive, and `model` comes from a
# cache a DIFFERENT hook fills at SessionStart. A writer that omits a column is
# saying "I do not know this", never "clear it", and the model cache is bounded
# at 24 entries with insertion-order eviction -- so an evicted long-lived session
# would otherwise DESTROY its stored model on its next write. `source_tag` is the
# deliberate exception: it has a NOT NULL default, so omitting it is meaningful.
# Pinned by tests/test_db/test_session_heartbeats_upsert.py.

_INSERT = """INSERT INTO session_heartbeats
    (cc_session_id, source_tag, model, topic, user_summary, genesis_summary, updated_at)"""
_UPDATE = """ ON CONFLICT(cc_session_id) DO UPDATE SET
        source_tag = excluded.source_tag,
        model = COALESCE(excluded.model, session_heartbeats.model),
        topic = COALESCE(excluded.topic, session_heartbeats.topic),
        user_summary = COALESCE(excluded.user_summary, session_heartbeats.user_summary),
        genesis_summary = COALESCE(excluded.genesis_summary, session_heartbeats.genesis_summary),
        updated_at = excluded.updated_at"""
_LEGACY_UPSERT = _INSERT + " VALUES (?, ?, ?, ?, ?, ?, ?)" + _UPDATE
_CLAUDE_INSERT = _INSERT + """ SELECT ?, ?, ?, ?, ?, ?, ?
    WHERE NOT EXISTS (SELECT 1 FROM cc_sessions
        WHERE cc_session_id=? AND client IS NOT NULL)
    OR EXISTS (SELECT 1 FROM cc_sessions WHERE cc_session_id=? AND client IS NULL)"""
_CLAUDE_UPSERT = _CLAUDE_INSERT + _UPDATE + " WHERE session_heartbeats.client IS NULL"


# ---------------------------------------------------------------------------
# Async versions (for runtime use)
# ---------------------------------------------------------------------------


async def upsert(
    db: aiosqlite.Connection,
    *,
    cc_session_id: str,
    source_tag: str = "foreground",
    model: str | None = None,
    topic: str | None = None,
    user_summary: str | None = None,
    genesis_summary: str | None = None,
) -> None:
    """Write or update a session heartbeat."""
    now = datetime.now(UTC).isoformat()
    await db.execute(
        _CLAUDE_UPSERT,
        (cc_session_id, source_tag, model, topic, user_summary, genesis_summary, now, cc_session_id, cc_session_id),
    )
    await db.commit()


async def get_active(
    db: aiosqlite.Connection,
    *,
    exclude_session: str | None = None,
) -> list[dict]:
    """Get active heartbeats (updated within _STALE_THRESHOLD), excluding self."""
    cutoff = (datetime.now(UTC) - _STALE_THRESHOLD).isoformat()
    sql = "SELECT * FROM session_heartbeats WHERE updated_at > ?"
    params: list = [cutoff]
    if exclude_session:
        sql += " AND cc_session_id != ?"
        params.append(exclude_session)
    sql += " ORDER BY updated_at DESC"

    cursor = await db.execute(sql, params)
    return [dict(row) for row in await cursor.fetchall()]


async def cleanup_stale(db: aiosqlite.Connection) -> int:
    """Delete heartbeats older than _STALE_THRESHOLD. Returns count deleted."""
    cutoff = (datetime.now(UTC) - _STALE_THRESHOLD).isoformat()
    cursor = await db.execute(
        "DELETE FROM session_heartbeats WHERE updated_at < ?",
        (cutoff,),
    )
    await db.commit()
    return cursor.rowcount


# ---------------------------------------------------------------------------
# Sync versions (for hook use — must be fast, no async overhead)
# ---------------------------------------------------------------------------


def upsert_sync(
    db_path: str,
    *,
    cc_session_id: str,
    source_tag: str = "foreground",
    model: str | None = None,
    topic: str | None = None,
    user_summary: str | None = None,
    genesis_summary: str | None = None,
    timeout: float = 1.0,
    deadline: float | None = None,
) -> None:
    """Sync heartbeat write for hooks. Best-effort, never raises."""
    try:
        from genesis.db.integrity import assert_not_quarantined

        assert_not_quarantined(db_path)
        now = datetime.now(UTC).isoformat()
        from genesis.db.connection import connect_sqlite_rw

        with closing(connect_sqlite_rw(
            db_path,
            timeout=_sync_timeout(timeout, deadline),
        )) as conn, conn:
            _install_deadline_handler(conn, deadline)
            values = (cc_session_id, source_tag, model, topic, user_summary, genesis_summary, now)
            owned_values = (*values, cc_session_id, cc_session_id)
            try:
                conn.execute(_CLAUDE_UPSERT, owned_values)
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode != sqlite3.SQLITE_ERROR:
                    raise
                # A working-tree hook may run before the DB migrates. Check
                # again under the write lock so migration cannot race the upsert.
                conn.execute("BEGIN IMMEDIATE")
                has_labels, has_owners = conn.execute(
                    "SELECT EXISTS(SELECT 1 FROM pragma_table_info('session_heartbeats') WHERE name='client'), "
                    "EXISTS(SELECT 1 FROM pragma_table_info('cc_sessions') WHERE name='client')"
                ).fetchone()
                if has_labels:
                    conn.execute(_CLAUDE_UPSERT, owned_values)
                elif has_owners:
                    conn.execute(_CLAUDE_INSERT + _UPDATE, owned_values)
                else:
                    conn.execute(_LEGACY_UPSERT, values)
    except Exception:
        # Best-effort — never block the hook. But LOG it: every path in this
        # feature swallows, and the only other observable is an elapsed-time
        # metric, which looks healthy whether the write landed or not. Without
        # this line a heartbeat that fails on every call is indistinguishable
        # from one that works. debug-level so it costs nothing in normal runs.
        logger.debug("session heartbeat upsert failed", exc_info=True)


def upsert_external_sync(
    db_path: str, *, cc_session_id: str, client: str, deadline: float | None = None,
) -> None:
    """Publish liveness and the stored model for an already-qualified terminal."""
    if client not in ("antigravity", "codex") or not cc_session_id:
        return
    try:
        from genesis.db.connection import connect_sqlite_rw

        with closing(connect_sqlite_rw(
            db_path, existing_only=True, timeout=_sync_timeout(1.0, deadline),
        )) as conn, conn:
            _install_deadline_handler(conn, deadline)
            conn.execute(
                "INSERT INTO session_heartbeats (cc_session_id, client, model, updated_at) "
                "SELECT s.cc_session_id, s.client, s.model, ? FROM cc_sessions s "
                "WHERE s.id=? AND s.cc_session_id=s.id AND s.client=? AND s.status='active' "
                "AND s.session_type='foreground' AND s.source_tag='foreground' AND s.pid IS NULL "
                "AND EXISTS (SELECT 1 FROM session_charters WHERE session_id=s.id) "
                "AND NOT EXISTS (SELECT 1 FROM cc_sessions x "
                "WHERE x.cc_session_id=s.id AND x.id IS NOT s.id) "
                "ON CONFLICT(cc_session_id) DO UPDATE SET model=excluded.model, updated_at=excluded.updated_at "
                "WHERE session_heartbeats.client IS excluded.client",
                (datetime.now(UTC).isoformat(), cc_session_id, client),
            )
    except Exception:
        logger.debug("external session heartbeat write failed", exc_info=True)


def _active_filter(exclude_session: str | None) -> tuple[str, list]:
    """The "currently active" predicate, in ONE place.

    Shared by the row read and the count so the two cannot drift. A count that
    applies a different cutoff or forgets the self-exclusion does not report a
    smaller number — it reports a WRONG one, while looking like a denominator.
    """
    cutoff = (datetime.now(UTC) - _STALE_THRESHOLD).isoformat()
    sql = " FROM session_heartbeats WHERE updated_at > ?"
    params: list = [cutoff]
    if exclude_session:
        sql += " AND cc_session_id != ?"
        params.append(exclude_session)
    return sql, params


def get_active_sync(
    db_path: str,
    *,
    exclude_session: str | None = None,
    timeout: float = 1.0,
    limit: int | None = None,
    deadline: float | None = None,
) -> list[dict]:
    """Sync read of active heartbeats for hooks. Returns [] on any error.

    ``limit`` bounds the row count AT THE QUERY. The bound belongs here rather
    than at the caller because there is exactly one caller — the proactive
    memory hook's peer-awareness block (verified with Serena
    ``find_referencing_symbols`` 2026-09-10; the two other files mentioning this
    function do so in comments) — so query and consumer have identical blast
    radius, and a row read only to be discarded is work nobody wants.

    A caller that limits MUST report what it dropped, because ``ORDER BY
    updated_at DESC`` keeps the most recent peers and a silently short list reads
    exactly like "few concurrent sessions" — the same invisible failure the
    empty-list comment below is about. Get that number from
    :func:`count_active_sync`, NOT by reading one row past the limit: a read
    whose result count equals its limit is truncated, so "how many more" derived
    from it saturates at one and states a precise, wrong total.
    """
    try:
        # Admission fence. These two sync readers open a RAW sqlite3
        # connection (no ``mode=ro``) on the hook hot path, so before this
        # they consulted nothing at all — MEASURED opening a QUARANTINED
        # database on every prompt during the 2026-09-18 incident class.
        # `database_is_fenced` (predicate, fail-closed) rather than
        # `assert_admitted` (raises): these functions document "returns [] on
        # any error", and a fenced database is exactly that — no peers
        # readable, degrade quietly, self-heal on release.
        from genesis.db.admission import database_is_fenced

        if database_is_fenced(db_path):
            return []
        conn = sqlite3.connect(
            db_path,
            timeout=_sync_timeout(timeout, deadline),
        )
        _install_deadline_handler(conn, deadline)
        conn.row_factory = sqlite3.Row
        try:
            where, params = _active_filter(exclude_session)
            sql = "SELECT *" + where + " ORDER BY updated_at DESC"
            if limit is not None:
                # `max(0, ...)`, never `if limit >= 0` — treating a negative
                # limit as "no limit" is fail-OPEN in the one parameter whose
                # entire purpose is to impose a bound, and it fails silently:
                # the caller asked to be bounded and is handed every row.
                sql += " LIMIT ?"
                params.append(max(0, limit))

            cursor = conn.execute(sql, params)
            return [dict(row) for row in cursor.fetchall()]
        finally:
            conn.close()
    except Exception:
        # Same reasoning as the writer above: an empty peer list reads exactly
        # like "no concurrent sessions", so a broken read is invisible.
        logger.debug("session heartbeat read failed", exc_info=True)
        return []


def count_active_sync(
    db_path: str,
    *,
    exclude_session: str | None = None,
    timeout: float = 1.0,
    deadline: float | None = None,
) -> int | None:
    """How many peers :func:`get_active_sync` would return UNLIMITED.

    Returns ``None`` — not 0 — when the count cannot be taken. A caller uses this
    to say how many rows its limit hid, and 0 there would claim "nothing hidden"
    on a failed read, which is the fail-open direction: it would under-report
    exactly when something is wrong. ``None`` lets the caller say "some" instead
    of a number it does not have.
    """
    try:
        # Admission fence. These two sync readers open a RAW sqlite3
        # connection (no ``mode=ro``) on the hook hot path, so before this
        # they consulted nothing at all — MEASURED opening a QUARANTINED
        # database on every prompt during the 2026-09-18 incident class.
        # `database_is_fenced` (predicate, fail-closed) rather than
        # `assert_admitted` (raises): this function documents "None — not 0 —
        # when the count cannot be taken", and a fenced database is exactly
        # that. Returning 0 here would assert "no peers", which is a precise
        # wrong answer rather than an absent one.
        from genesis.db.admission import database_is_fenced

        if database_is_fenced(db_path):
            return None
        conn = sqlite3.connect(
            db_path,
            timeout=_sync_timeout(timeout, deadline),
        )
        _install_deadline_handler(conn, deadline)
        try:
            where, params = _active_filter(exclude_session)
            row = conn.execute("SELECT COUNT(*)" + where, params).fetchone()
            return int(row[0]) if row else None
        finally:
            conn.close()
    except Exception:
        logger.debug("session heartbeat count failed", exc_info=True)
        return None
