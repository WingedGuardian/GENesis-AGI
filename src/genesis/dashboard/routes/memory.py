"""Memory browser routes — search, recent, detail, delete, stats."""

from __future__ import annotations

import logging

import aiosqlite
from flask import jsonify, request

from genesis.dashboard._blueprint import _async_route, blueprint
from genesis.memory.provenance import provenance_descriptor

logger = logging.getLogger(__name__)


@blueprint.route("/api/genesis/memory/search")
@_async_route
async def memory_search():
    """Semantic + FTS5 hybrid search.

    Query params:
        q     – search query (required)
        limit – max results (default 20, capped at 100)
    """
    from genesis.runtime import GenesisRuntime

    rt = GenesisRuntime.instance()
    if not rt.is_bootstrapped or rt.db is None:
        return jsonify({"error": "Not bootstrapped"}), 503

    query = request.args.get("q", "").strip()
    if not query:
        return jsonify({"error": "q parameter required"}), 400

    limit = max(1, min(request.args.get("limit", 20, type=int), 100))

    try:
        # Use runtime's pre-built retriever (requires embedding provider + Qdrant)
        if rt.hybrid_retriever is None:
            return jsonify({"error": "Memory retriever not initialized"}), 503

        results = await rt.hybrid_retriever.recall(query=query, limit=limit)

        items = []
        for r in results:
            items.append({
                "memory_id": r.memory_id,
                "content": r.content[:500] if r.content else "",
                "source": r.source,
                "memory_type": r.memory_type,
                "score": round(r.score, 4) if r.score else None,
                "vector_rank": r.vector_rank,
                "fts_rank": r.fts_rank,
                "activation_score": round(r.activation_score, 4) if r.activation_score else None,
                "source_session_id": r.source_session_id,
                "source_pipeline": r.source_pipeline,
                # Provenance (audit D12): let the UI distinguish/badge
                # external-world KB from first-party memory. Honors STORED
                # origin so external episodic rows badge external too.
                "collection": r.collection,
                "origin_class": r.origin_class,
                "provenance": provenance_descriptor(
                    collection=r.collection,
                    source_pipeline=r.source_pipeline,
                    source_doc=r.source,
                    origin_class=r.origin_class,
                    relay_voice_peer=r.relay_voice_peer,
                ),
            })

        return jsonify({"results": items, "query": query, "count": len(items)})
    except Exception:
        logger.error("Memory search failed", exc_info=True)
        return jsonify({"error": "Search failed"}), 500


@blueprint.route("/api/genesis/memory/recent")
@_async_route
async def memory_recent():
    """List recent memories by timestamp.

    Query params:
        limit      – max results (default 50, capped at 200)
        offset     – pagination offset (default 0)
        collection – filter by collection (optional)
    """
    from genesis.db.crud import memory as memory_crud
    from genesis.runtime import GenesisRuntime

    rt = GenesisRuntime.instance()
    if not rt.is_bootstrapped or rt.db is None:
        return jsonify({"error": "Not bootstrapped"}), 503

    limit = max(1, min(request.args.get("limit", 50, type=int), 200))
    offset = max(0, request.args.get("offset", 0, type=int))
    collection = request.args.get("collection")

    try:
        items = await memory_crud.list_recent(
            rt.db, limit=limit, offset=offset, collection=collection,
        )
        total = await memory_crud.count(rt.db, collection=collection)
        return jsonify({"memories": items, "total": total, "offset": offset})
    except Exception:
        logger.error("Memory recent query failed", exc_info=True)
        return jsonify({"error": "Query failed"}), 500


@blueprint.route("/api/genesis/memory/<memory_id>")
@_async_route
async def memory_detail(memory_id: str):
    """Get full detail for a single memory."""
    from genesis.db.crud import memory as memory_crud
    from genesis.runtime import GenesisRuntime

    rt = GenesisRuntime.instance()
    if not rt.is_bootstrapped or rt.db is None:
        return jsonify({"error": "Not bootstrapped"}), 503

    try:
        item = await memory_crud.get_by_id(rt.db, memory_id)
        if not item:
            return jsonify({"error": "Memory not found"}), 404

        # Enrich with link count
        from genesis.db.crud import memory_links

        link_count = await memory_links.count_links(rt.db, memory_id)
        item["link_count"] = link_count

        return jsonify({"memory": item})
    except Exception:
        logger.error("Memory detail failed for %s", memory_id, exc_info=True)
        return jsonify({"error": "Query failed"}), 500


@blueprint.route("/api/genesis/memory/<memory_id>", methods=["DELETE"])
@_async_route
async def memory_delete(memory_id: str):
    """Coordinated delete from all memory layers."""
    from genesis.runtime import GenesisRuntime

    rt = GenesisRuntime.instance()
    if not rt.is_bootstrapped or rt.db is None:
        return jsonify({"error": "Not bootstrapped"}), 503

    try:
        if rt.memory_store is None:
            # Degraded boot (no MemoryStore/Qdrant client): SQLite is all we can
            # touch. Refuse to delete an EMBEDDED memory — we can't remove its
            # point, and dropping only FTS+metadata would orphan it as a ghost.
            # fts5_only/pending/failed rows have no durable point, so FTS +
            # metadata is a complete, safe delete.
            from genesis.db.crud import memory as memory_crud

            meta = await memory_crud.get_metadata(rt.db, memory_id)
            if meta and meta["embedding_status"] == "embedded":
                return (
                    jsonify(
                        {
                            "status": "unavailable",
                            "detail": "vector store unavailable; cannot safely delete an embedded memory",
                        }
                    ),
                    503,
                )
            if meta is None and not await rt.db.execute_fetchall(
                "SELECT 1 FROM memory_fts WHERE memory_id = ? LIMIT 1", (memory_id,)
            ):
                # Nothing to delete: a record here would license the reconcile
                # to remove a later point with this id.
                return jsonify({"error": "Memory not found"}), 404
            # One commit: the completed delete record and every row keyed by
            # the id. The record is written first, so a failed record write
            # leaves nothing half-done; a later statement failing leaves
            # uncommitted work on the shared connection, which is never rolled
            # back here. A queued embedding left behind would be published later.
            from genesis.memory.delete_tombstones import record_completed_delete

            await record_completed_delete(rt.db, memory_id=memory_id, reason="dashboard_degraded_delete")
            cursor = await rt.db.execute("DELETE FROM memory_fts WHERE memory_id = ?", (memory_id,))
            deleted = cursor.rowcount > 0
            for table in ("memory_metadata", "pending_embeddings", "entity_mentions"):
                await rt.db.execute(f"DELETE FROM {table} WHERE memory_id = ?", (memory_id,))  # noqa: S608 - fixed table names
            links = await rt.db.execute(
                "DELETE FROM memory_links WHERE source_id = ? OR target_id = ?", (memory_id, memory_id)
            )
            await rt.db.commit()
            if links.rowcount:
                from genesis.memory.graph import invalidate_graph_cache

                invalidate_graph_cache()
            return jsonify({"status": "partial", "fts5": deleted})

        results = await rt.memory_store.delete(memory_id)
        if results.get("deferred"):
            # Vector store unavailable → delete not applied (memory retained).
            # Report honestly rather than a misleading "ok".
            return (
                jsonify(
                    {
                        "status": "deferred",
                        "detail": (
                            "the delete record could not be written"
                            if results.get("intent_failed") else "vector store unavailable"
                        ) + "; delete not applied, retry later",
                        "details": results,
                    }
                ),
                503,
            )
        return jsonify({"status": "ok", "details": results})
    except Exception:
        logger.error("Memory delete failed for %s", memory_id, exc_info=True)
        return jsonify({"error": "Delete failed"}), 500


@blueprint.route("/api/genesis/memory/integrity")
@_async_route
async def memory_integrity_status():
    """Phase 0 memory-integrity tile: latest consistency report + recall probe.

    A static route — registered ahead of the ``/<memory_id>`` converter in
    Werkzeug's specificity ordering, so ``integrity`` is never read as an id.
    """
    import json as _json

    from genesis.db.crud import memory_integrity as mi_crud
    from genesis.memory import integrity_config
    from genesis.memory.recall_probe import load_golden_set
    from genesis.runtime import GenesisRuntime

    rt = GenesisRuntime.instance()
    if not rt.is_bootstrapped or rt.db is None:
        return jsonify({"error": "Not bootstrapped"}), 503

    report = await mi_crud.latest_consistency_report(rt.db)
    probe = await mi_crud.latest_recall_probe_run(rt.db)
    try:
        golden_count = len(load_golden_set())
    except Exception:
        golden_count = 0

    result: dict = {
        # configured=False means no run has produced a row yet (pre-migration or
        # awaiting the first nightly run) — the tile shows an explicit
        # needs-setup state, never a fake "healthy".
        "configured": report is not None or probe is not None,
        "mode": integrity_config.effective_mode(),
        "golden_count": golden_count,
        "consistency": None,
        "recall": None,
    }
    if report is not None:
        try:
            counts = _json.loads(report.get("counts_json") or "{}")
        except (_json.JSONDecodeError, TypeError):
            counts = {}
        result["consistency"] = {
            "status": report["status"],
            "counts": counts,
            "total_rows": report["total_rows"],
            "truncated": bool(report["truncated"]),
            "unknown_reason": report["unknown_reason"],
            "created_at": report["created_at"],
        }
    if probe is not None:
        result["recall"] = {
            "status": probe["status"],
            "probes_hit": probe["probes_hit"],
            "probes_measured": probe["probes_total"] if probe["hit_rate"] is not None else 0,
            "hit_rate": probe["hit_rate"],
            "mean_rr": probe["mean_rr"],
            "baseline_hit_rate": probe["baseline_hit_rate"],
            "drift": probe["drift"],
            "unknown_reason": probe["unknown_reason"],
            "created_at": probe["created_at"],
        }
    return jsonify(result)


@blueprint.route("/api/genesis/memory/stats")
@_async_route
async def memory_stats():
    """Memory system statistics — counts by layer, embedding health."""
    from genesis.db.crud import memory as memory_crud
    from genesis.runtime import GenesisRuntime

    rt = GenesisRuntime.instance()
    if not rt.is_bootstrapped or rt.db is None:
        return jsonify({"error": "Not bootstrapped"}), 503

    stats = {}

    try:
        stats["total"] = await memory_crud.count(rt.db)
        stats["episodic"] = await memory_crud.count(rt.db, collection="episodic_memory")
        stats["knowledge"] = await memory_crud.count(rt.db, collection="knowledge_base")
    except Exception:
        logger.error("Memory count failed", exc_info=True)
        stats["total"] = None

    # Qdrant collection stats
    try:
        from genesis.qdrant.collections import get_client, get_collection_info

        client = get_client()
        for coll in ("episodic_memory", "knowledge_base"):
            try:
                info = get_collection_info(client, coll)
                stats[f"qdrant_{coll}"] = info.get("points_count", 0)
            except Exception:
                logger.error("Qdrant stats failed for %s", coll, exc_info=True)
                stats[f"qdrant_{coll}"] = None
    except Exception:
        stats["qdrant_episodic_memory"] = None
        stats["qdrant_knowledge_base"] = None

    # Pending embeddings count
    try:
        from genesis.db.crud import pending_embeddings

        stats["pending_embeddings"] = await pending_embeddings.count_pending(rt.db)
    except Exception:
        stats["pending_embeddings"] = None

    # Daily growth — last 30 days
    try:
        rt.db.row_factory = aiosqlite.Row
        rows = await rt.db.execute_fetchall(
            """SELECT date(created_at) as day, count(*) as count
               FROM memory_metadata
               WHERE created_at > datetime('now', '-30 days')
               GROUP BY day ORDER BY day"""
        )
        stats["daily_growth"] = [{"day": r["day"], "count": r["count"]} for r in rows]
    except Exception:
        logger.error("Memory growth query failed", exc_info=True)
        stats["daily_growth"] = []

    # Wing distribution
    try:
        rt.db.row_factory = aiosqlite.Row
        rows = await rt.db.execute_fetchall(
            """SELECT wing, count(*) as count
               FROM memory_metadata
               WHERE wing IS NOT NULL AND wing != ''
               GROUP BY wing ORDER BY count DESC"""
        )
        stats["wings"] = [{"wing": r["wing"], "count": r["count"]} for r in rows]
    except Exception:
        logger.error("Wing distribution query failed", exc_info=True)
        stats["wings"] = []

    return jsonify(stats)
