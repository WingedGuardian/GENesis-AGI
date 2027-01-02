"""CRUD operations for deferred_work_queue table."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence

import aiosqlite

_INSERT = """INSERT INTO deferred_work_queue
    (id, work_type, call_site_id, priority, payload_json, deferred_at,
     deferred_reason, staleness_policy, staleness_ttl_s, status, created_at, completed_at)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""
_DELETE_EXCEPT_STATUS = "DELETE FROM deferred_work_queue WHERE work_type = ? AND status != ?"
# The payload identity (topic, category, signal_type) of a row. _KIND_MATCH binds
# category, signal_type; _IDENTITY_MATCH binds work_type, topic, category,
# signal_type. See count_open_by_identity for the guards.
_TOPIC = "(CASE WHEN json_valid(payload_json) THEN json_extract(payload_json, '$.topic') END)"
_KIND_MATCH = """AND COALESCE(CASE WHEN json_valid(payload_json)
                 THEN json_extract(payload_json, '$.category') END, '') = ?
    AND COALESCE(CASE WHEN json_valid(payload_json)
                 THEN json_extract(payload_json, '$.signal_type') END, '') = COALESCE(?, '')"""
_IDENTITY_MATCH = f"AND work_type = ? AND {_TOPIC} = ? " + _KIND_MATCH


async def create(
    db: aiosqlite.Connection,
    *,
    id: str,
    work_type: str,
    priority: int,
    payload_json: str,
    deferred_at: str,
    deferred_reason: str,
    created_at: str,
    call_site_id: str | None = None,
    staleness_policy: str = "drain",
    staleness_ttl_s: int | None = None,
    status: str = "pending",
    completed_at: str | None = None,
    _commit: bool = True,
) -> str:
    await db.execute(
        _INSERT,
        (
            id,
            work_type,
            call_site_id,
            priority,
            payload_json,
            deferred_at,
            deferred_reason,
            staleness_policy,
            staleness_ttl_s,
            status,
            created_at,
            completed_at,
        ),
    )
    if _commit:
        await db.commit()
    return id


async def replace_worklist(
    db: aiosqlite.Connection,
    *,
    work_type: str,
    priority: int,
    entries: Sequence[tuple[str, str, str]],
    reason: str,
    staleness_policy: str,
) -> tuple[int, Exception | None]:
    """Replace non-processing rows in one transaction on an owned writer.

    Each entry is an ID, a prepared JSON payload, and its queue timestamp.
    An empty replacement still supersedes the old unclaimed batch. Returns the
    superseded count and, separately, a close error raised after the commit:
    the batch is then visible, so it is not reported as a failed write.
    """
    from genesis.db.connection import get_db
    from genesis.db.request_database import settle_resource_task

    rows = [
        (item_id, work_type, None, priority, payload, timestamp, reason,
         staleness_policy, None, "pending", timestamp, None)
        for item_id, payload, timestamp in entries
    ]
    databases = await db.execute_fetchall("PRAGMA database_list")
    path = next((row[2] for row in databases if row[1] == "main"), "")
    if not path:
        raise ValueError("Worklist replacement requires a file-backed database")

    # The shared runtime connection locks individual statements only.
    # Close queues behind all submitted statements, including a COMMIT whose
    # waiter was cancelled. It rolls back any transaction still open.
    writer = await get_db(path, existing_only=True, reconnect=False)
    write_error: BaseException | None = None
    close_error: Exception | None = None
    try:
        async with writer.execute("BEGIN IMMEDIATE"):
            pass
        async with writer.execute(_DELETE_EXCEPT_STATUS, (work_type, "processing")) as deleted:
            superseded = deleted.rowcount
        if rows:
            async with writer.executemany(_INSERT, rows) as inserted:
                if inserted.rowcount != len(rows):
                    raise RuntimeError("SQLite did not insert every worklist row")
        await writer.commit()
    except BaseException as exc:
        write_error = exc
        raise
    finally:
        try:
            await settle_resource_task(asyncio.create_task(writer.close()))
        except Exception as exc:
            if write_error is None:
                close_error = exc
            else:
                write_error.add_note(f"Worklist writer close failed: {exc!r}")
    return superseded, close_error


async def delete_by_work_type(
    db: aiosqlite.Connection,
    *,
    work_type: str,
    exclude_status: str | None = "processing",
) -> int:
    """Delete all rows for a work_type, optionally preserving one status.

    Used to supersede an ephemeral batch worklist (e.g. dream-cycle re-clustering
    replaces last week's synthesis worklist and its completed/discarded residue).
    ``exclude_status`` defaults to ``'processing'`` so an in-flight drain item is
    never yanked out from under the worker. Returns the count deleted. This is an
    explicit synchronous supersede — NOT a staleness policy — so it never races
    the recovery ``expire_by_policy`` cadence (which only touches refresh/discard).
    """
    if exclude_status is not None:
        cursor = await db.execute(
            _DELETE_EXCEPT_STATUS,
            (work_type, exclude_status),
        )
    else:
        cursor = await db.execute(
            "DELETE FROM deferred_work_queue WHERE work_type = ?",
            (work_type,),
        )
    await db.commit()
    return cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0


async def query_pending(
    db: aiosqlite.Connection,
    *,
    work_type: str | None = None,
    max_priority: int = 100,
    limit: int = 50,
) -> list[dict]:
    sql = "SELECT * FROM deferred_work_queue WHERE status = 'pending' AND priority <= ?"
    params: list = [max_priority]
    if work_type is not None:
        sql += " AND work_type = ?"
        params.append(work_type)
    sql += " ORDER BY priority ASC, deferred_at ASC LIMIT ?"
    params.append(limit)
    cursor = await db.execute(sql, params)
    return [dict(r) for r in await cursor.fetchall()]


async def update_status(
    db: aiosqlite.Connection,
    id: str,
    *,
    status: str,
    error_message: str | None = None,
    completed_at: str | None = None,
    last_attempt_at: str | None = None,
) -> bool:
    parts = ["status = ?"]
    params: list = [status]
    if error_message is not None:
        parts.append("error_message = ?")
        params.append(error_message)
    if completed_at is not None:
        parts.append("completed_at = ?")
        params.append(completed_at)
    if last_attempt_at is not None:
        parts.append("last_attempt_at = ?")
        params.append(last_attempt_at)
        parts.append("attempts = attempts + 1")
    params.append(id)
    cursor = await db.execute(
        f"UPDATE deferred_work_queue SET {', '.join(parts)} WHERE id = ?",
        params,
    )
    await db.commit()
    return cursor.rowcount > 0


async def claim_pending(db: aiosqlite.Connection, id: str, *, last_attempt_at: str) -> bool:
    """Move a PENDING item to processing and count the attempt, atomically.

    False when the item was not pending any more: another process (a backfill run
    beside the server) claimed it first, so the caller must skip it.
    ``update_status`` has no such check, which is why two processes could both
    take one item.
    """
    cursor = await db.execute(
        "UPDATE deferred_work_queue SET status = 'processing', last_attempt_at = ?,"
        " attempts = attempts + 1 WHERE id = ? AND status = 'pending'",
        (last_attempt_at, id),
    )
    await db.commit()
    return cursor.rowcount > 0


async def get_payload(db: aiosqlite.Connection, id: str) -> str | None:
    """The item's current ``payload_json``, or None when there is no such item.

    For a caller that just claimed an item from an earlier listing: the payload
    may have changed between the listing and the claim.
    """
    cursor = await db.execute("SELECT payload_json FROM deferred_work_queue WHERE id = ?", (id,))
    row = await cursor.fetchone()
    return row[0] if row else None


async def count_pending(
    db: aiosqlite.Connection,
    *,
    work_type: str | None = None,
) -> int:
    sql = "SELECT COUNT(*) FROM deferred_work_queue WHERE status = 'pending'"
    params: list = []
    if work_type is not None:
        sql += " AND work_type = ?"
        params.append(work_type)
    cursor = await db.execute(sql, params)
    row = await cursor.fetchone()
    return int(row[0])


async def count_pending_in(
    db: aiosqlite.Connection,
    *,
    work_types: frozenset[str],
) -> int:
    """Count pending items whose work_type is in ``work_types`` (empty → 0)."""
    if not work_types:
        return 0
    placeholders = ",".join("?" * len(work_types))
    cursor = await db.execute(
        f"SELECT COUNT(*) FROM deferred_work_queue "
        f"WHERE status = 'pending' AND work_type IN ({placeholders})",
        list(work_types),
    )
    row = await cursor.fetchone()
    return int(row[0])


async def open_memory_ids(db: aiosqlite.Connection, *, work_type: str) -> list[str]:
    """List the distinct memory IDs associated with unfinished work of this type."""
    rows = await db.execute_fetchall(
        "SELECT DISTINCT json_extract(payload_json, '$.memory_id') FROM deferred_work_queue "
        "WHERE work_type = ? AND status IN ('pending', 'processing') ORDER BY 1",
        (work_type,),
    )
    return [row[0] for row in rows]


async def count_open_by_identity(
    db: aiosqlite.Connection,
    *,
    work_type: str,
    topic: str,
    category: str,
    signal_type: str | None,
) -> int:
    """Count OPEN (pending or processing) rows for a work_type matching the FULL
    outreach dedup identity ``(topic, category, signal_type)`` stored in
    ``payload_json``.

    Dedup-at-defer: repeated delivery failures of the SAME message must not each
    enqueue a fresh row. Both the recovery worker's retry (which moves the
    original to 'processing' before re-attempting, then re-defers on failure)
    and the alert-drain re-submit loop go through ``_defer`` — counting
    'processing' as well as 'pending' closes both amplification paths (2026-07
    outage: 690 duplicate rows for one backup-alert topic).

    Keys on the SAME ``(signal_type, topic, category)`` identity governance uses
    (``outreach/governance.py``), NOT topic alone. A topic is reused across
    message TYPES (e.g. ``autonomy/executor/engine.py`` emits progress, success,
    alert, and blocker under one ``Task <id>`` topic); a topic-only guard would
    suppress a later blocker behind an open progress row and permanently drop it.
    (The alert-drain dupes share one identity so they still collapse to a single
    row; the recovery worker rewrites signal_type to ``deferred_retry`` on its
    retries, so that path stabilises at ~2 rows/message — still vs 690 — while
    distinct message types stay independently deliverable.)

    ``json_valid`` + ``CASE`` guard each extraction so a corrupt ``payload_json``
    row (external corruption — ``_defer`` always writes valid JSON) is skipped
    rather than raising ``OperationalError``, which would propagate through
    ``has_open`` into ``_defer``'s broad handler and silently drop EVERY new
    delivery until the bad row is cleared. ``COALESCE(..., '')`` makes a
    missing/NULL signal_type or category match cleanly (SQL ``NULL = ?`` is never
    true). The read-then-insert dedup was designed single-writer; one
    work_type is now multi-process (``memory_deferred_delete`` — both
    genesis-server and the genesis-memory MCP process enqueue) but explicitly
    DUP-TOLERANT: duplicate open tombstones are all closed together and a
    double-drained delete is idempotent (memory/delete_tombstones.py). For any
    future work_type that is NOT dup-tolerant, the ``idx_rlp_open_dedup``
    partial-unique-index pattern (``cc_rate_limit_parks``) is the upgrade path.
    """
    cursor = await db.execute(
        "SELECT COUNT(*) FROM deferred_work_queue WHERE status IN ('pending', 'processing') "
        + _IDENTITY_MATCH,
        (work_type, topic, category, signal_type),
    )
    row = await cursor.fetchone()
    return int(row[0])


async def count_completed_by_identity(
    db: aiosqlite.Connection,
    *,
    work_type: str,
    topic: str,
    category: str,
    signal_type: str | None,
) -> int:
    """Count COMPLETED rows with the identity :func:`count_open_by_identity` matches."""
    cursor = await db.execute(
        "SELECT COUNT(*) FROM deferred_work_queue WHERE status = 'completed' " + _IDENTITY_MATCH,
        (work_type, topic, category, signal_type),
    )
    row = await cursor.fetchone()
    return int(row[0])


async def topics_by_identity(
    db: aiosqlite.Connection,
    *,
    work_type: str,
    statuses: tuple[str, ...],
    category: str,
    signal_type: str | None,
) -> set[str]:
    """Topics of every row in *statuses* with the identity :func:`count_open_by_identity`
    matches, in one read (for a caller that would otherwise ask once per topic)."""
    marks = ",".join("?" * len(statuses))
    rows = await db.execute_fetchall(
        f"SELECT DISTINCT {_TOPIC} FROM deferred_work_queue "  # noqa: S608 - static fragments
        f"WHERE work_type = ? AND status IN ({marks}) " + _KIND_MATCH,
        (work_type, *statuses, category, signal_type),
    )
    return {str(r[0]) for r in rows if r[0] is not None}


async def complete_open_by_identity(
    db: aiosqlite.Connection,
    *,
    work_type: str,
    topic: str,
    category: str,
    signal_type: str | None,
    completed_at: str,
) -> int:
    """Mark every OPEN (pending/processing) row matching the payload dedup
    identity ``(topic, category, signal_type)`` as completed. Returns the count.

    The inverse of :func:`count_open_by_identity` — used when the deferred
    work's outcome was achieved out-of-band (e.g. a memory delete succeeded on
    retry through the normal path, so its delete-intent tombstone is obsolete).
    Same ``json_valid`` guards: a corrupt row is skipped, never raises.
    """
    cursor = await db.execute(
        "UPDATE deferred_work_queue SET status = 'completed', completed_at = ? "
        "WHERE status IN ('pending', 'processing') " + _IDENTITY_MATCH,
        (completed_at, work_type, topic, category, signal_type),
    )
    await db.commit()
    return cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0


async def count_pending_split(
    db: aiosqlite.Connection,
    *,
    work_types: frozenset[str],
    stale_cutoff_iso: str,
) -> dict[str, int]:
    """Measure related pending populations in one statement with one cutoff."""
    placeholders = ",".join("?" * len(work_types))
    batch = f"work_type IN ({placeholders})" if work_types else "0"
    async with db.execute(
        f"WITH pending AS (SELECT {batch} AS batch, deferred_at < ? AS stale "
        "FROM deferred_work_queue WHERE status = 'pending') "
        "SELECT COUNT(*), COUNT(CASE WHEN NOT batch OR stale THEN 1 END), "
        "COUNT(CASE WHEN batch THEN 1 END), "
        "COUNT(CASE WHEN batch AND stale THEN 1 END) FROM pending",
        [*work_types, stale_cutoff_iso],
    ) as cursor:
        row = await cursor.fetchone()
    return dict(zip(("total", "recovery", "worklist", "stalled"), map(int, row), strict=True))


async def count_recovery_pending(
    db: aiosqlite.Connection,
    *,
    batch_work_types: frozenset[str],
    stale_cutoff_iso: str,
) -> int:
    """Count pending items that should trip the recovery-backlog depth alarm.

    Genuine resilience-recovery deferred work always counts. Batch worklist
    items (e.g. the dream-synthesis worklist, which legitimately parks hundreds
    of slices and drains over a cadence) are EXCLUDED — unless they have been
    pending past a full drain cycle (``deferred_at < stale_cutoff_iso``), which
    means the drain has actually stalled and the backlog is real again.

    With no batch types the count is simply all pending (identical to
    ``count_pending``), so callers can pass an empty set to opt out.
    """
    if not batch_work_types:
        cursor = await db.execute(
            "SELECT COUNT(*) FROM deferred_work_queue WHERE status = 'pending'"
        )
        row = await cursor.fetchone()
        return int(row[0])
    placeholders = ",".join("?" * len(batch_work_types))
    cursor = await db.execute(
        f"SELECT COUNT(*) FROM deferred_work_queue WHERE status = 'pending' "
        f"AND (work_type NOT IN ({placeholders}) OR deferred_at < ?)",
        [*batch_work_types, stale_cutoff_iso],
    )
    row = await cursor.fetchone()
    return int(row[0])


async def drain_by_priority(
    db: aiosqlite.Connection,
    *,
    limit: int = 10,
) -> list[dict]:
    cursor = await db.execute(
        """SELECT * FROM deferred_work_queue
           WHERE status = 'pending'
           ORDER BY priority ASC, deferred_at ASC
           LIMIT ?""",
        (limit,),
    )
    return [dict(r) for r in await cursor.fetchall()]


async def expire_by_policy(
    db: aiosqlite.Connection,
    *,
    now_iso: str,
) -> int:
    """Expire items based on staleness policy. Returns count of expired items."""
    # refresh and discard policies always expire
    cursor = await db.execute(
        """UPDATE deferred_work_queue
           SET status = 'expired', completed_at = ?
           WHERE status = 'pending'
           AND staleness_policy IN ('refresh', 'discard')""",
        (now_iso,),
    )
    expired = cursor.rowcount

    # ttl policy: expire if older than staleness_ttl_s
    cursor = await db.execute(
        """UPDATE deferred_work_queue
           SET status = 'expired', completed_at = ?
           WHERE status = 'pending'
           AND staleness_policy = 'ttl'
           AND staleness_ttl_s IS NOT NULL
           AND datetime(deferred_at, '+' || staleness_ttl_s || ' seconds') <= datetime(?)""",
        (now_iso, now_iso),
    )
    expired += cursor.rowcount

    await db.commit()
    return expired


async def expire_stuck_processing(
    db: aiosqlite.Connection,
    *,
    max_age_hours: int = 2,
) -> int:
    """Reset items stuck in 'processing' for too long back to 'pending'.

    Items get orphaned in 'processing' when the process is killed (e.g.,
    bridge restart) mid-execution.  The work didn't fail — the process
    was killed — so resetting to 'pending' allows retry on next cycle.

    Returns count of items reset.
    """
    from datetime import UTC, datetime, timedelta

    cutoff = (datetime.now(UTC) - timedelta(hours=max_age_hours)).isoformat()
    cursor = await db.execute(
        """UPDATE deferred_work_queue
           SET status = 'pending'
           WHERE status = 'processing'
           AND last_attempt_at < ?""",
        (cutoff,),
    )
    await db.commit()
    return cursor.rowcount


async def query_failed(
    db: aiosqlite.Connection,
    *,
    since: str | None = None,
    work_type: str | None = None,
    limit: int = 50,
) -> list[dict]:
    """Return items that failed: have error_message or status expired/discarded."""
    sql = """SELECT * FROM deferred_work_queue
             WHERE (error_message IS NOT NULL
                    OR status IN ('expired', 'discarded'))"""
    params: list = []
    if since:
        sql += " AND created_at >= ?"
        params.append(since)
    if work_type:
        sql += " AND work_type = ?"
        params.append(work_type)
    sql += " ORDER BY created_at DESC LIMIT ?"
    params.append(limit)
    db.row_factory = aiosqlite.Row
    cursor = await db.execute(sql, params)
    return [dict(r) for r in await cursor.fetchall()]


async def prune_terminal(
    db: aiosqlite.Connection, *, cutoff_iso: str, cutoff_by_type: dict[str, str] | None = None
) -> int:
    """Delete terminal rows (completed/discarded/expired) finished before *cutoff_iso*,
    or before ``cutoff_by_type[work_type]`` for a work type named there.

    Terminal-row retention across ALL work types — the queue had no prune, so
    finished rows accumulated forever (the leak class the entity_adjudication
    orphans were a symptom of). Prunes on ``completed_at`` (when the row actually
    finished), NOT ``created_at`` — a long-pending row that just completed must
    not be swept by an age test against its birth. Rows with a NULL completed_at
    are never pruned here (they are not truly terminal from a timing standpoint).
    Returns the number of rows deleted.
    """
    by_type = cutoff_by_type or {}
    cutoff = "CASE work_type" + " WHEN ? THEN ?" * len(by_type) + " ELSE ? END" if by_type else "?"
    cursor = await db.execute(
        f"""DELETE FROM deferred_work_queue
           WHERE status IN ('completed', 'discarded', 'expired')
             AND completed_at IS NOT NULL
             AND completed_at < {cutoff}""",  # noqa: S608 - placeholders only
        [*(v for item in by_type.items() for v in item), cutoff_iso],
    )
    await db.commit()
    return cursor.rowcount
