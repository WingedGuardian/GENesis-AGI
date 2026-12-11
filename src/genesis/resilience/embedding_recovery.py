"""EmbeddingRecoveryWorker — drains pending embeddings on provider recovery."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

import aiosqlite
from anyio.lowlevel import checkpoint, checkpoint_if_cancelled

from genesis.db.crud import memory as memory_crud
from genesis.db.crud import pending_embeddings as crud
from genesis.db.request_database import run_resource_thread, settle_resource_task
from genesis.memory._locks import memory_id_lock

logger = logging.getLogger(__name__)


class EmbeddingRecoveryWorker:
    """Drains pending_embeddings at a controlled pace on recovery."""

    def __init__(
        self,
        db: aiosqlite.Connection,
        embedding_provider,
        qdrant_client,
        linker=None,
        pace_per_min: int = 10,
    ) -> None:
        self._db = db
        self._embedder = embedding_provider
        self._qdrant = qdrant_client
        self._linker = linker
        self._pace_delay = 60.0 / pace_per_min if pace_per_min > 0 else 0.0

    async def count_pending(self) -> int:
        """Return count of pending embeddings."""
        return await crud.count_pending(self._db)

    async def drain_pending(self, limit: int | None = None) -> int:
        """Embed and upsert pending items. Returns count of successfully processed items."""
        from genesis.memory.classification import classify_memory

        fetch_limit = limit if limit is not None else 1000
        items = await crud.query_pending(self._db, limit=fetch_limit)

        if not items:
            return 0

        processed = 0
        task = asyncio.current_task()
        for i, item in enumerate(items):
            cancellations = task.cancelling()
            try:
                if not await crud.ready_for_provider(self._db, id=item["id"], memory_id=item["memory_id"]):
                    continue
                # Embed
                vector = await self._embedder.embed(item["content"])

                # Upsert to Qdrant — include full metadata to avoid
                # stripped-payload problem (see reindex_fts_to_qdrant.py fix)
                raw_tags = item.get("tags") or ""
                # pending_embeddings stores tags comma-separated
                tag_list = [t.strip() for t in raw_tags.split(",") if t.strip()] if raw_tags else []
                collection = item.get("collection", "episodic_memory")

                # Restore faceting fields so the recovered point survives
                # wing=/room=/life_domain= filtered recall — Qdrant `must`
                # filters exclude a point that LACKS the key, so a payload
                # missing these silently drops out of scoped recall (the
                # normal write path sets all of them, see memory/store.py).
                # wing/room live in memory_metadata (written by create_metadata
                # in the same store() that enqueued this pending row, so the
                # row is present at drain time); life_domain and project_type
                # are not metadata columns — recover them from the
                # `life_domain:`/`project_type:` tags store.py appends (see the
                # tag-mirror there so these faceting keys survive a re-embed).
                taxo = await memory_crud.get_taxonomy(self._db, item["memory_id"])
                life_domain = next(
                    (t.split(":", 1)[1] for t in tag_list
                     if t.startswith("life_domain:")),
                    None,
                )
                project_type = next(
                    (t.split(":", 1)[1] for t in tag_list
                     if t.startswith("project_type:")),
                    None,
                )

                payload = {
                    "memory_type": item["memory_type"],
                    "content": item["content"],
                    "source": item.get("source") or "embedding_recovery",
                    "source_type": "memory",
                    "tags": tag_list,
                    "confidence": (
                        item.get("confidence")
                        if item.get("confidence") is not None
                        else 0.5
                    ),
                    "created_at": item.get("created_at", datetime.now(UTC).isoformat()),
                    "retrieved_count": 0,
                    "scope": "external" if collection == "knowledge_base" else "user",
                }
                if taxo:
                    if taxo.get("wing"):
                        payload["wing"] = taxo["wing"]
                    if taxo.get("room"):
                        payload["room"] = taxo["room"]
                    # WS-3: restore origin_class from the authoritative
                    # metadata row so an outage-recovered point carries the
                    # indexed provenance key B1 gates filter on. Missing
                    # (legacy row) → key omitted; gates fail closed on it.
                    if taxo.get("origin_class"):
                        payload["origin_class"] = taxo["origin_class"]
                if life_domain:
                    payload["life_domain"] = life_domain
                if project_type:
                    payload["project_type"] = project_type
                # Restore provenance fields if queued with them
                for prov_key in (
                    "source_session_id", "transcript_path",
                    "extraction_timestamp", "source_pipeline",
                    "source_subsystem",
                ):
                    val = item.get(prov_key)
                    if val:
                        payload[prov_key] = val
                # source_line_range stored as "start,end" — restore as list
                slr = item.get("source_line_range")
                if slr and "," in slr:
                    parts = slr.split(",", 1)
                    payload["source_line_range"] = [int(parts[0]), int(parts[1])]
                # Preserve the authoritative store-time memory_class from
                # metadata (honors explicit overrides — e.g. reference-extraction
                # stores URL content as 'fact' to dodge the 0.7x reference
                # activation penalty). classify_memory is a heuristic on content
                # alone and cannot reconstruct an override; recomputing it here
                # silently downgrades an explicitly-set class in the Qdrant
                # payload recall actually reads. Fall back to the heuristic only
                # when there is no metadata row (legacy / no-metadata path).
                stored_class = taxo.get("memory_class") if taxo else None
                payload["memory_class"] = stored_class or classify_memory(
                    item["content"],
                    source=payload.get("source", ""),
                    source_pipeline=payload.get("source_pipeline", ""),
                )

                # Serialize the existence-recheck → upsert → finalize window
                # against a concurrent MemoryStore.delete() of the SAME memory
                # (memory/_locks.py). The slow embed above ran WITHOUT the lock;
                # we take it now so the "is it still here?" check and the point
                # write are atomic vs the delete cascade — a delete can no longer
                # slip between them and leave a resurrected Qdrant-only ghost.
                async with memory_id_lock(item["memory_id"]):
                    # Fail-closed against a concurrent delete. We pulled `item`
                    # from query_pending BEFORE the (slow) embed; MemoryStore
                    # .delete() cascades removal of this memory's pending row
                    # (with metadata + FTS). If it is gone now, the memory was
                    # deleted and upserting would strand a Qdrant-only ghost.
                    # store() writes the pending row and delete() removes it, so a
                    # legitimately in-flight store keeps the row present.
                    if not await crud.exists_for_memory(
                        self._db, memory_id=item["memory_id"]
                    ):
                        continue

                    # A DEFERRED delete (Qdrant was down) leaves metadata + this
                    # queue row intact but records a delete-intent tombstone —
                    # visible cross-process, unlike the id lock. Re-embedding a
                    # memory that is awaiting deletion would rebuild a vector
                    # the reconcile drain is about to remove; skip until the
                    # tombstone resolves (drain deletes it, or a successful
                    # retry closes the tombstone and the row drains normally).
                    from genesis.memory.delete_tombstones import has_open_tombstone

                    if await has_open_tombstone(
                        self._db, memory_id=item["memory_id"]
                    ):
                        logger.info(
                            "skipping re-embed of %s — open delete tombstone",
                            item["memory_id"],
                        )
                        continue

                    # Deprecation is re-read HERE, after the embed and under the
                    # lock — NOT from the pre-embed `taxo` snapshot. A
                    # _mark_superseded landing during the embed sets deprecated=1
                    # in SQLite but skips Qdrant (no point yet); stamping from the
                    # stale snapshot would resurface the superseded memory as a
                    # live vector. Mirrors _mark_superseded's Qdrant payload.
                    fresh_meta = await memory_crud.get_taxonomy(self._db, item["memory_id"])
                    if fresh_meta and fresh_meta.get("deprecated"):
                        payload["deprecated"] = True
                        if fresh_meta.get("superseded_by"):
                            payload["merged_into"] = fresh_meta["superseded_by"]

                    # Once publication starts, let the owned task settle both
                    # the physical upsert and status before releasing the ID.
                    await checkpoint()
                    publication = asyncio.create_task(self._publish_embedding(item, vector, payload))
                    published = await settle_resource_task(publication)
                    processed += int(published)
                    await checkpoint_if_cancelled()

            except Exception as exc:
                if task.cancelling() > cancellations:
                    raise asyncio.CancelledError from exc
                await checkpoint_if_cancelled()
                logger.error(
                    "Failed to embed pending item %s: %s", item["id"], exc,
                )
                # Mirror the failure into memory_metadata first, then the queue
                # row (mark_failed commits, flushing both). No rollback — this is
                # the shared SerializedConnection (connection.py). If only the
                # metadata write lands, the item is re-drained and retried; the
                # embed is idempotent and a later success resets metadata to
                # 'embedded'. reset_failed_to_pending flips both back together on
                # retry; reconcile_orphaned_metadata is the longer-term backstop
                # once a 'failed' queue row is purged.
                try:
                    await memory_crud.set_embedding_status(
                        self._db, item["memory_id"], "failed"
                    )
                    await crud.mark_failed(
                        self._db, item["id"], error_message=str(exc),
                    )
                except Exception:
                    logger.warning(
                        "Failed to record embedding failure for %s",
                        item["memory_id"], exc_info=True,
                    )

            # Pace between items (skip delay after last item)
            if self._pace_delay > 0 and i < len(items) - 1:
                await asyncio.sleep(self._pace_delay)

        logger.info(
            "Embedding recovery: processed %d/%d items", processed, len(items),
        )
        return processed

    async def _publish_embedding(self, item: dict, vector: list[float], payload: dict) -> bool:
        """Publish under the memory ID lock held by the drain owner."""
        from genesis.qdrant.collections import upsert_point

        await run_resource_thread(
            self._db, upsert_point, self._qdrant,
            settle_on_cancel=True,
            collection=item["collection"], point_id=item["memory_id"],
            vector=vector, payload=payload,
        )
        if self._linker is not None:
            try:
                await self._linker.auto_link(
                    item["memory_id"], vector, collection=item["collection"],
                )
            except Exception:
                logger.warning("Auto-link failed for %s, continuing", item["memory_id"])

        # Mark the vector in metadata first; a failed queue update leaves an
        # idempotent pending item to re-drain. Never roll back the shared DB.
        try:
            await memory_crud.set_embedding_status(self._db, item["memory_id"], "embedded")
            await crud.mark_embedded(self._db, item["id"], embedded_at=datetime.now(UTC).isoformat())
        except Exception:
            logger.warning(
                "Failed to finalize embedding status for %s — will re-drain",
                item["memory_id"], exc_info=True,
            )
            return False
        return True

    async def reconcile_orphaned_metadata(self, *, min_age_seconds: int = 3600) -> int:
        """Fix metadata orphans stuck 'pending' with no queue row.

        Such a row is either a failed embed whose 'failed' queue row was reaped
        (no vector -> 'failed') or a successful embed whose metadata update was
        lost (vector present -> 'embedded'). Only Qdrant can tell them apart, so
        check each candidate's point existence and set the truthful status.
        Returns the number of rows reconciled.
        """
        candidates = await crud.query_orphaned_metadata(
            self._db, min_age_seconds=min_age_seconds,
        )
        reconciled = 0
        for memory_id, collection in candidates:
            has_vector = await asyncio.to_thread(
                self._point_exists, memory_id, collection,
            )
            status = "embedded" if has_vector else "failed"
            await memory_crud.set_embedding_status(self._db, memory_id, status)
            reconciled += 1
        return reconciled

    def _point_exists(self, memory_id: str, collection: str | None) -> bool:
        """True if a Qdrant point for *memory_id* exists. Checks the metadata
        collection first, then the other (the collection column can be stale).
        Synchronous — call via ``asyncio.to_thread``.
        """
        collections = ["episodic_memory", "knowledge_base"]
        if collection in collections:
            collections.remove(collection)
            collections.insert(0, collection)
        for coll in collections:
            try:
                if self._qdrant.retrieve(
                    collection_name=coll,
                    ids=[memory_id],
                    with_payload=False,
                    with_vectors=False,
                ):
                    return True
            except Exception:
                continue
        return False
