"""Qdrant collection management and vector operations for Genesis v3.

Collections:
  - episodic_memory: Active memory (episodic + semantic + references, filtered by memory_type)
  - knowledge_base: External domain knowledge (ingested docs, web content)

Vector dimensions: 1024 (qwen3-embedding:0.6b-fp16 via Ollama)
Distance metric: Cosine
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from qdrant_client import QdrantClient
from qdrant_client.models import Distance, PointStruct, VectorParams

if TYPE_CHECKING:
    from collections import Counter

logger = logging.getLogger(__name__)

VECTOR_DIM = 1024
COLLECTIONS = ["episodic_memory", "knowledge_base"]
_PROTECTED_COLLECTIONS = frozenset(COLLECTIONS)


def get_client(url: str | None = None, *, timeout: int | None = None) -> QdrantClient:
    """Return a Qdrant client instance. ``timeout`` (seconds) overrides the
    client library's default request timeout when given."""
    if url is None:
        from genesis.env import qdrant_url

        url = qdrant_url()
    if timeout is None:
        return QdrantClient(url=url)
    return QdrantClient(url=url, timeout=timeout)


# Payload fields used in search filters. Without payload indexes,
# filtered HNSW search measurably DROPS valid results (verified
# 2026-07-09: exact-vs-approx same-query comparisons on episodic_memory
# at ~49K points returned different result sets) — and every production
# search is filtered (the unconditional `deprecated` must_not). Indexed
# fields make filtered HNSW use the filterable index instead of
# guessing.
INDEXED_PAYLOAD_FIELDS: dict[str, str] = {
    "deprecated": "bool",
    "tags": "keyword",
    "wing": "keyword",
    "room": "keyword",
    "life_domain": "keyword",
    "project_type": "keyword",
    "source_subsystem": "keyword",
    "source_type": "keyword",
    "source_pipeline": "keyword",
    "memory_class": "keyword",
    # WS-3 provenance taxonomy — B1 immunity gates filter on it.
    "origin_class": "keyword",
}


def ensure_collections(client: QdrantClient) -> None:
    """Create all Genesis collections and their payload indexes."""
    existing = {c.name for c in client.get_collections().collections}
    for name in COLLECTIONS:
        if name not in existing:
            client.create_collection(
                collection_name=name,
                vectors_config=VectorParams(size=VECTOR_DIM, distance=Distance.COSINE),
            )
    ensure_payload_indexes(client)


def ensure_payload_indexes(client: QdrantClient) -> None:
    """Idempotently create payload indexes on all Genesis collections.

    Runs at server init (via ensure_collections). Creating an index that
    already exists is a no-op server-side; each field is still wrapped
    so one failure can't block init or the remaining fields.
    """
    from qdrant_client.models import PayloadSchemaType

    schema_types = {
        "bool": PayloadSchemaType.BOOL,
        "keyword": PayloadSchemaType.KEYWORD,
    }
    for collection in COLLECTIONS:
        for field, kind in INDEXED_PAYLOAD_FIELDS.items():
            try:
                client.create_payload_index(
                    collection_name=collection,
                    field_name=field,
                    field_schema=schema_types[kind],
                )
            except Exception:
                logger.warning(
                    "payload index %s.%s not created", collection, field,
                    exc_info=True,
                )


def upsert_point(
    client: QdrantClient,
    *,
    collection: str,
    point_id: str,
    vector: list[float],
    payload: dict,
) -> None:
    """Insert or update a single point."""
    client.upsert(
        collection_name=collection,
        points=[PointStruct(id=point_id, vector=vector, payload=payload)],
    )


def update_payload(
    client: QdrantClient,
    *,
    collection: str,
    point_id: str,
    payload: dict,
) -> None:
    """Update payload fields on an existing point without re-uploading vectors."""
    client.set_payload(
        collection_name=collection,
        payload=payload,
        points=[point_id],
    )


def set_payload_batch(
    client: QdrantClient,
    *,
    collection: str,
    point_ids: list[str],
    payload: dict,
) -> None:
    """MERGE ``payload`` onto many points in one call (vectors untouched).

    Batched form of ``update_payload`` for backfills. ``set_payload`` merges
    (does not replace) the point's existing payload."""
    if not point_ids:
        return
    client.set_payload(
        collection_name=collection,
        payload=payload,
        points=point_ids,
    )


def search(
    client: QdrantClient,
    *,
    collection: str,
    query_vector: list[float],
    limit: int = 10,
    source_type: str | None = None,
    wing: str | None = None,
    room: str | None = None,
    life_domain: str | None = None,
    project_type: str | None = None,
    exclude_subsystems: list[str] | None = None,
    include_only_subsystems: list[str] | None = None,
    include_deprecated: bool = False,
    tags_any: list[str] | None = None,
    exact: bool = False,
    created_before: str | None = None,
) -> list[dict]:
    """Search by vector similarity with optional payload filters.

    ``exclude_subsystems`` and ``include_only_subsystems`` operate on
    the ``source_subsystem`` payload key. Excludes use ``must_not`` —
    points missing the key (legacy data without the tag) are preserved.
    Includes use ``must`` — only points whose key matches are returned.

    ``tags_any`` matches points whose ``tags`` array contains any of the
    given values. ``created_before`` keeps only points whose RFC3339
    ``created_at`` payload is <= the given instant (as-of replays). ``exact=True`` forces brute-force scoring instead of
    HNSW — use for offline/latency-tolerant lanes: filtered HNSW without
    payload indexes measurably drops valid results (found 2026-07-09;
    ~90-220ms exact at ~49K points).
    """
    from qdrant_client.models import FieldCondition, Filter, MatchAny, MatchValue

    conditions: list = []
    must_not_conditions: list = []

    # Exclude deprecated memories (dream cycle soft-delete) by default.
    # Points without the field (legacy data) are preserved — Qdrant's
    # must_not only excludes points where the field exists AND matches.
    # Pass include_deprecated=True for audit/history queries.
    if not include_deprecated:
        must_not_conditions.append(
            FieldCondition(key="deprecated", match=MatchValue(value=True))
        )

    if source_type:
        conditions.append(
            FieldCondition(key="source_type", match=MatchValue(value=source_type))
        )
    if wing:
        conditions.append(
            FieldCondition(key="wing", match=MatchValue(value=wing))
        )
    if room:
        conditions.append(
            FieldCondition(key="room", match=MatchValue(value=room))
        )
    if life_domain:
        conditions.append(
            FieldCondition(key="life_domain", match=MatchValue(value=life_domain))
        )
    if project_type:
        conditions.append(
            FieldCondition(key="project_type", match=MatchValue(value=project_type))
        )
    if include_only_subsystems:
        conditions.append(
            FieldCondition(
                key="source_subsystem",
                match=MatchAny(any=list(include_only_subsystems)),
            )
        )
    if exclude_subsystems:
        must_not_conditions.append(
            FieldCondition(
                key="source_subsystem",
                match=MatchAny(any=list(exclude_subsystems)),
            )
        )
    if tags_any:
        conditions.append(
            FieldCondition(key="tags", match=MatchAny(any=list(tags_any)))
        )
    if created_before:
        from qdrant_client.models import DatetimeRange

        conditions.append(
            FieldCondition(
                key="created_at", range=DatetimeRange(lte=created_before),
            )
        )
    query_filter = Filter(
        must=conditions or None,
        must_not=must_not_conditions or None,
    )
    search_params = None
    if exact:
        from qdrant_client.models import SearchParams

        search_params = SearchParams(exact=True)
    results = client.query_points(
        collection_name=collection,
        query=query_vector,
        limit=limit,
        query_filter=query_filter,
        search_params=search_params,
    )
    return [
        {"id": str(hit.id), "score": hit.score, "payload": hit.payload}
        for hit in results.points
    ]


def delete_point(
    client: QdrantClient, *, collection: str, point_id: str
) -> None:
    """Delete a point by ID.

    ``wait=True`` is explicit (it is also the client default) so a returned
    call means the delete is durably applied, not merely acknowledged — callers
    that gate cross-store consistency on "delete_point did not raise" (e.g.
    ``MemoryStore.delete`` point-first ordering) depend on that guarantee.
    """
    from qdrant_client.models import PointIdsList

    client.delete(
        collection_name=collection,
        points_selector=PointIdsList(points=[point_id]),
        wait=True,
    )


def get_point(
    client: QdrantClient,
    *,
    collection: str,
    point_id: str,
) -> dict | None:
    """Retrieve a single point by ID. Returns payload dict or None."""
    try:
        points = client.retrieve(
            collection_name=collection,
            ids=[point_id],
            with_payload=True,
            with_vectors=False,
        )
        if points:
            return {"id": str(points[0].id), "payload": points[0].payload}
        return None
    except Exception:
        return None


def batch_retrieve_vectors(
    client: QdrantClient,
    point_ids: list[str],
    *,
    collection: str = "episodic_memory",
    batch_size: int = 100,
    failures: Counter[str] | None = None,
    count_missing: bool = False,
) -> dict[str, list[float]]:
    """Batch-retrieve vectors for multiple points.

    Returns ``{point_id: vector}``. Missing points are silently omitted.
    Batches in chunks of *batch_size* to avoid oversized requests. The optional
    counter records failed batches and, with ``count_missing``, missing vectors
    in successful responses.
    """
    vector_map: dict[str, list[float]] = {}
    for i in range(0, len(point_ids), batch_size):
        batch = point_ids[i : i + batch_size]
        try:
            results = client.retrieve(
                collection_name=collection,
                ids=batch,
                with_vectors=True,
            )
            for r in results:
                vector_map[str(r.id)] = r.vector
        except Exception as exc:
            if failures is not None:
                failures[f"retrieve/{type(exc).__name__}"] += 1
            logger.warning(
                "Failed to retrieve vectors for batch %d-%d",
                i,
                i + len(batch),
                exc_info=True,
            )
        else:
            if count_missing and failures is not None:
                missing = sum(not vector_map.get(point_id) for point_id in batch)
                if missing:
                    failures["retrieve/missing_vector"] += missing
    return vector_map


def scroll_points(
    client: QdrantClient,
    *,
    collection: str,
    limit: int = 1000,
    offset: str | None = None,
    payload_filter: dict | None = None,
) -> tuple[list[dict], str | None]:
    """Paginated listing of points. Returns (points, next_page_offset).

    next_page_offset is None when no more pages remain.
    """
    scroll_filter = None
    if payload_filter:
        from qdrant_client.models import FieldCondition, Filter, MatchValue

        conditions = [
            FieldCondition(key=k, match=MatchValue(value=v))
            for k, v in payload_filter.items()
        ]
        scroll_filter = Filter(must=conditions)

    results, next_offset = client.scroll(
        collection_name=collection,
        limit=limit,
        offset=offset,
        scroll_filter=scroll_filter,
        with_payload=True,
        with_vectors=False,
    )
    points = [
        {"id": str(point.id), "payload": point.payload}
        for point in results
    ]
    return points, str(next_offset) if next_offset else None


def delete_collection(
    client: QdrantClient, collection: str, *, force: bool = False
) -> bool:
    """Delete a Qdrant collection.

    Refuses to delete production collections (episodic_memory, knowledge_base)
    unless force=True. This guard exists because automated tests previously
    deleted production data silently for weeks.
    """
    if collection in _PROTECTED_COLLECTIONS and not force:
        raise ValueError(
            f"Refusing to delete protected collection '{collection}'. "
            f"Pass force=True to override."
        )
    return client.delete_collection(collection)


def get_collection_info(client: QdrantClient, collection: str) -> dict:
    """Get collection stats."""
    info = client.get_collection(collection_name=collection)
    return {
        "name": collection,
        "points_count": info.points_count,
        "status": info.status.value,
    }
