"""CRUD operations for pending_embeddings table."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import aiosqlite

from genesis.db.crud.knowledge import (
    INLINE_CREDENTIAL,
    INLINE_CREDENTIAL_PARAMETERS,
    LEGACY_RETIREMENT_WORK_TYPE,
)

_LEGACY_PROVIDER_GUARD = f"""
    NOT EXISTS (
        SELECT 1 FROM knowledge_units
        WHERE qdrant_id = pending_embeddings.memory_id AND {INLINE_CREDENTIAL}
    )
    AND NOT EXISTS (
        SELECT 1 FROM deferred_work_queue WHERE work_type = '{LEGACY_RETIREMENT_WORK_TYPE}'
          AND status IN ('pending', 'processing')
          AND (CASE WHEN json_valid(payload_json)
                    THEN json_extract(payload_json, '$.memory_id') END) = pending_embeddings.memory_id
    )
"""

async def create(
    db: aiosqlite.Connection,
    *,
    id: str,
    memory_id: str,
    content: str,
    memory_type: str,
    collection: str,
    created_at: str,
    tags: str | None = None,
    status: str = "pending",
    source: str | None = None,
    confidence: float | None = None,
    source_session_id: str | None = None,
    transcript_path: str | None = None,
    source_line_range: str | None = None,
    extraction_timestamp: str | None = None,
    source_pipeline: str | None = None,
    source_subsystem: str | None = None,
    commit: bool = True,
) -> str:
    await db.execute(
        """INSERT INTO pending_embeddings
           (id, memory_id, content, memory_type, tags, collection, created_at, status,
            source, confidence, source_session_id, transcript_path,
            source_line_range, extraction_timestamp, source_pipeline,
            source_subsystem)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            id,
            memory_id,
            content,
            memory_type,
            tags,
            collection,
            created_at,
            status,
            source,
            confidence,
            source_session_id,
            transcript_path,
            source_line_range,
            extraction_timestamp,
            source_pipeline,
            source_subsystem,
        ),
    )
    if commit:
        await db.commit()
    return id


async def query_pending(
    db: aiosqlite.Connection,
    *,
    limit: int = 50,
) -> list[dict]:
    cursor = await db.execute(
        f"""SELECT * FROM pending_embeddings
           WHERE status = 'pending' AND {_LEGACY_PROVIDER_GUARD}
           ORDER BY created_at ASC
           LIMIT ?""",  # noqa: S608 - static legacy filter
        (*INLINE_CREDENTIAL_PARAMETERS, limit),
    )
    return [dict(r) for r in await cursor.fetchall()]


async def mark_embedded(
    db: aiosqlite.Connection,
    id: str,
    *,
    embedded_at: str,
) -> bool:
    cursor = await db.execute(
        """UPDATE pending_embeddings
           SET status = 'embedded', embedded_at = ?
           WHERE id = ?""",
        (embedded_at, id),
    )
    await db.commit()
    return cursor.rowcount > 0


async def mark_failed(
    db: aiosqlite.Connection,
    id: str,
    *,
    error_message: str,
) -> bool:
    cursor = await db.execute(
        """UPDATE pending_embeddings
           SET status = 'failed', error_message = ?
           WHERE id = ?""",
        (error_message, id),
    )
    await db.commit()
    return cursor.rowcount > 0


_REQUEUE_GUARD = """
       EXISTS (SELECT 1 FROM memory_metadata mm WHERE mm.memory_id = ?)
       AND NOT EXISTS (
           SELECT 1 FROM deferred_work_queue dw
           WHERE dw.work_type = 'memory_deferred_delete'
             AND dw.status IN ('pending', 'processing')
             AND (CASE WHEN json_valid(dw.payload_json)
                       THEN json_extract(dw.payload_json, '$.memory_id') END) = ?
       )"""


async def requeue_for_reembed(
    db: aiosqlite.Connection,
    *,
    memory_id: str,
    content: str,
    tags: str | None,
    memory_type: str,
    collection: str,
    created_at: str,
    confidence: float | None,
    source: str = "memory_reconcile",
) -> bool:
    """Re-queue one memory for re-embedding, regardless of prior queue state.

    The lying-mirror repair primitive (d0008 semantics, shared by the periodic
    reconcile lane): a metadata row claims ``embedded`` but its Qdrant point is
    gone, so the vector must be rebuilt by the recovery worker. In ONE commit:

    - a retained queue row (any status — a reaped 'failed' or stale 'embedded'
      item) is RESET to a drainable ``status='pending'`` with content/tags/
      confidence refreshed — the worker only drains 'pending', so merely
      flipping the metadata mirror would never rebuild the vector;
    - no queue row → INSERT one (tags comma-separated — the worker rebuilds the
      ``life_domain:``/``project_type:`` facet payload keys from that list;
      ``confidence`` carries the memory's real activation weight, never NULL
      unless genuinely unknown);
    - the ``memory_metadata.embedding_status`` mirror flips to ``'pending'`` so
      the row stops lying 'embedded' and the pair reads consistent while queued.

    **Atomic against cross-process deletes**: both write branches carry, in the
    SAME SQL statement, a guard that the metadata row still exists AND no open
    delete-intent tombstone (``memory/delete_tombstones.py``) targets this id.
    SQLite's cross-process write lock makes each statement atomic vs a
    ``MemoryStore.delete()`` running in ANY process (e.g. the genesis-memory
    MCP server) — a caller's earlier re-read can go stale, the statement
    cannot. A requeue racing the window between a delete's point-removal and
    its metadata cascade may still insert, but the cascade's
    ``delete_by_memory`` (which runs after the metadata delete) removes that
    row in the same delete. Returns True iff the queue row was actually
    written/reset (False = lost the race or tombstoned; the memory is being
    deleted, nothing to rebuild).

    Callers must pre-check content exists — a mirror with no recoverable FTS
    content cannot be re-embedded (mark it 'failed' instead; see the reconcile
    lane).
    """
    import uuid as _uuid

    cursor = await db.execute(
        "SELECT 1 FROM pending_embeddings WHERE memory_id = ? LIMIT 1",
        (memory_id,),
    )
    exists = await cursor.fetchone()
    if exists:
        cursor = await db.execute(
            f"""UPDATE pending_embeddings
               SET status = 'pending', error_message = NULL, content = ?,
                   tags = ?, memory_type = ?, collection = ?, confidence = ?
               WHERE memory_id = ? AND {_REQUEUE_GUARD}""",  # noqa: S608
            (content, tags, memory_type, collection, confidence, memory_id, memory_id, memory_id),
        )
    else:
        cursor = await db.execute(
            f"""INSERT INTO pending_embeddings
               (id, memory_id, content, memory_type, tags, collection,
                created_at, status, source, confidence)
               SELECT ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?
               WHERE {_REQUEUE_GUARD}""",  # noqa: S608
            (
                _uuid.uuid4().hex,
                memory_id,
                content,
                memory_type,
                tags,
                collection,
                created_at,
                source,
                confidence,
                memory_id,
                memory_id,
            ),
        )
    requeued = bool(cursor.rowcount and cursor.rowcount > 0)
    if requeued:
        # Mirror flip only when the queue row actually landed — flipping the
        # mirror for a refused requeue would un-lie nothing and could revive a
        # row the delete cascade is about to remove.
        await db.execute(
            "UPDATE memory_metadata SET embedding_status = 'pending' WHERE memory_id = ?",
            (memory_id,),
        )
    await db.commit()
    return requeued


async def reset_failed_to_pending(
    db: aiosqlite.Connection,
    *,
    error_filter: str | None = None,
) -> int:
    """Reset failed embeddings back to pending for retry.

    If error_filter is provided, only reset items whose error_message
    contains the filter string.  Returns count of items reset.

    Also flips the ``memory_metadata.embedding_status`` mirror back to
    'pending' for the same memories, in the SAME transaction. The recovery
    worker marks BOTH stores 'failed' on embed failure; re-queueing here
    without resetting the mirror would leave metadata stuck 'failed' while
    the queue row is 'pending' — a lie that _mark_superseded's Qdrant-write
    guard reads (see store.py). Orphans with no queue row are untouched
    (correctly stay 'failed' — nothing will retry them).
    """
    # Capture the memory_ids being reset BEFORE the UPDATE, to mirror them.
    if error_filter:
        id_cursor = await db.execute(
            "SELECT memory_id FROM pending_embeddings "
            "WHERE status = 'failed' AND error_message LIKE ?",
            (f"%{error_filter}%",),
        )
    else:
        id_cursor = await db.execute(
            "SELECT memory_id FROM pending_embeddings WHERE status = 'failed'"
        )
    memory_ids = [row[0] for row in await id_cursor.fetchall()]

    if error_filter:
        cursor = await db.execute(
            """UPDATE pending_embeddings
               SET status = 'pending', error_message = NULL
               WHERE status = 'failed' AND error_message LIKE ?""",
            (f"%{error_filter}%",),
        )
    else:
        cursor = await db.execute(
            """UPDATE pending_embeddings
               SET status = 'pending', error_message = NULL
               WHERE status = 'failed'"""
        )
    if memory_ids:
        placeholders = ",".join("?" for _ in memory_ids)
        await db.execute(
            "UPDATE memory_metadata SET embedding_status = 'pending' "  # noqa: S608
            f"WHERE embedding_status = 'failed' AND memory_id IN ({placeholders})",
            memory_ids,
        )
    await db.commit()
    return cursor.rowcount


async def delete_by_memory(db: aiosqlite.Connection, *, memory_id: str, _commit: bool = True) -> int:
    """Delete all pending embeddings for a memory. Returns count deleted."""
    cursor = await db.execute(
        "DELETE FROM pending_embeddings WHERE memory_id = ?",
        (memory_id,),
    )
    if _commit:
        await db.commit()
    return cursor.rowcount


async def exists_for_memory(db: aiosqlite.Connection, *, memory_id: str) -> bool:
    """True if any pending_embeddings row exists for *memory_id*.

    Used by the recovery worker as a fail-closed re-check immediately before an
    upsert: MemoryStore.delete() cascades this row away, so its absence means the
    memory was deleted mid-embed and the point must NOT be written (it would be a
    Qdrant-only ghost).
    """
    rows = await db.execute_fetchall(
        "SELECT 1 FROM pending_embeddings WHERE memory_id = ? LIMIT 1",
        (memory_id,),
    )
    return bool(rows)


async def ready_for_provider(db: aiosqlite.Connection, *, id: str, memory_id: str) -> bool:
    """Recheck a prefetched item before sending content to the embedder."""
    rows = await db.execute_fetchall(
        f"""SELECT 1 FROM pending_embeddings
           WHERE id = ? AND memory_id = ? AND status = 'pending'
             AND {_LEGACY_PROVIDER_GUARD}""",  # noqa: S608 - static legacy filter
        (id, memory_id, *INLINE_CREDENTIAL_PARAMETERS),
    )
    return bool(rows)


async def purge_completed(
    db: aiosqlite.Connection,
    *,
    older_than_days: int = 30,
) -> int:
    """Delete embedded/failed rows older than *older_than_days*. Returns count deleted."""
    cutoff = (datetime.now(UTC) - timedelta(days=older_than_days)).isoformat()
    cursor = await db.execute(
        "DELETE FROM pending_embeddings WHERE status IN ('embedded', 'failed') AND created_at < ?",
        (cutoff,),
    )
    await db.commit()
    return cursor.rowcount


async def query_orphaned_metadata(
    db: aiosqlite.Connection,
    *,
    min_age_seconds: int = 3600,
) -> list[tuple[str, str]]:
    """Return ``(memory_id, collection)`` for metadata orphans to reconcile.

    An orphan is a ``memory_metadata`` row stuck at 'pending' with no
    ``pending_embeddings`` queue row. That happens two ways and they need
    OPPOSITE fixes: the embed genuinely failed and its 'failed' queue row was
    later reaped (no vector -> 'failed'), OR the embed SUCCEEDED but its
    metadata update was lost and the queue row was reaped (vector present ->
    'embedded'). Only Qdrant can tell them apart, so this query just surfaces
    the candidates; the caller (EmbeddingRecoveryWorker) checks the vector and
    sets the truthful status.

    ``min_age_seconds`` (default 1h) spares the brief mid-``store()`` window
    between the create_metadata write and the pending_embeddings.create write.
    """
    cutoff = (datetime.now(UTC) - timedelta(seconds=min_age_seconds)).isoformat()
    rows = await db.execute_fetchall(
        "SELECT memory_id, collection FROM memory_metadata "
        "WHERE embedding_status = 'pending' AND created_at < ? "
        "AND NOT EXISTS ("
        "SELECT 1 FROM pending_embeddings pe "
        "WHERE pe.memory_id = memory_metadata.memory_id)",
        (cutoff,),
    )
    return [(r[0], r[1]) for r in rows]


async def count_pending(
    db: aiosqlite.Connection,
) -> int:
    cursor = await db.execute("SELECT COUNT(*) FROM pending_embeddings WHERE status = 'pending'")
    row = await cursor.fetchone()
    return int(row[0])
