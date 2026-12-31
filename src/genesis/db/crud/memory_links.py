"""CRUD operations for memory_links table."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

import aiosqlite

logger = logging.getLogger(__name__)

_INSERT_LINK = (
    "INSERT INTO memory_links (source_id, target_id, link_type, strength, created_at, "
    "proposed_type, confidence, classifier, review_state, safe_for_boost) "
)
_VECTOR_LINK_GUARD = (
    "SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ? "
    "WHERE NOT EXISTS (SELECT 1 FROM memory_metadata WHERE memory_id IN (?, ?) AND deprecated = 1) "
    "AND NOT EXISTS (SELECT 1 FROM deferred_work_queue "
    "WHERE work_type = 'memory_deferred_delete' "
    "AND status IN ('pending', 'processing', 'completed') "
    "AND (status != 'completed' OR completed_at >= ?) "
    "AND CASE WHEN json_valid(payload_json) THEN "
    "COALESCE(NULLIF(json_extract(payload_json, '$.memory_id'), ''), json_extract(payload_json, '$.topic')) "
    "END IN (?, ?))"
)


async def create(
    db: aiosqlite.Connection,
    *,
    source_id: str,
    target_id: str,
    link_type: str,
    strength: float = 0.5,
    created_at: str,
    proposed_type: str | None = None,
    confidence: float | None = None,
    classifier: str | None = None,
    review_state: str | None = None,
    safe_for_boost: int | None = None,
    vector_search_started_at: str | None = None,
) -> tuple[str, str] | None:
    """Insert a memory link. Returns (source_id, target_id).

    The five trailing kwargs are the MW-2 (0082) edge-metadata columns — the
    classifier-verdict stamping location (GROUNDWORK(mw-5-merge-gate)). All
    default ``None``, which preserves legacy semantics exactly: NULL
    ``safe_for_boost`` = boost-eligible, NULL ``review_state`` = the
    ``link_type`` stands as written. No production caller passes them yet.

    Vector search callers can skip retired endpoints and endpoints covered by
    an open delete intent or one completed since the search started. The check
    is atomic with insertion and accepts legacy vector-only IDs.
    """
    params = (
        source_id, target_id, link_type, strength, created_at,
        proposed_type, confidence, classifier, review_state, safe_for_boost,
    )
    if vector_search_started_at is None:
        cursor = await db.execute(_INSERT_LINK + "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", params)
    else:
        cursor = await db.execute(
            _INSERT_LINK + _VECTOR_LINK_GUARD,
            (*params, source_id, target_id, vector_search_started_at, source_id, target_id),
        )
    await db.commit()
    return (source_id, target_id) if cursor.rowcount else None


async def get_links_for(db: aiosqlite.Connection, memory_id: str) -> list[dict]:
    """Get all links where memory_id is source or target."""
    rows = await db.execute_fetchall(
        "SELECT * FROM memory_links WHERE source_id = ? OR target_id = ?",
        (memory_id, memory_id),
    )
    return [dict(r) for r in rows]


async def count_links(db: aiosqlite.Connection, memory_id: str) -> int:
    """Count links where memory_id is source or target."""
    rows = await db.execute_fetchall(
        "SELECT COUNT(*) FROM memory_links WHERE source_id = ? OR target_id = ?",
        (memory_id, memory_id),
    )
    row = rows[0] if rows else None
    return row[0] if row else 0


async def batch_link_counts(
    db: aiosqlite.Connection,
    memory_ids: list[str],
) -> dict[str, tuple[int, int]]:
    """Batch-count links for multiple memory IDs.

    Returns ``{memory_id: (total_links, inbound_links)}`` where:

    * *total_links*: bidirectional count (source OR target) — same
      semantics as :func:`count_links`.
    * *inbound_links*: count of links where the memory is the **target**
      only (a measure of importance/reference frequency).

    Uses two batch queries instead of N individual ``count_links`` calls.
    Chunks at 400 IDs per batch to stay within SQLite's 999-placeholder
    limit (the bidirectional query doubles the placeholder count).
    """
    if not memory_ids:
        return {}

    _CHUNK = 400
    total_map: dict[str, int] = {}
    inbound_map: dict[str, int] = {}

    for offset in range(0, len(memory_ids), _CHUNK):
        chunk = memory_ids[offset : offset + _CHUNK]
        ph = ",".join("?" * len(chunk))

        # Bidirectional counts (replaces per-ID count_links loop)
        total_rows = await db.execute_fetchall(
            f"SELECT id, COUNT(*) FROM ("
            f"  SELECT source_id AS id FROM memory_links WHERE source_id IN ({ph})"
            f"  UNION ALL"
            f"  SELECT target_id AS id FROM memory_links WHERE target_id IN ({ph})"
            f") GROUP BY id",
            chunk + chunk,
        )
        for row in total_rows:
            total_map[row[0]] = total_map.get(row[0], 0) + row[1]

        # Inbound-only counts (for graph-boosted retrieval)
        inbound_rows = await db.execute_fetchall(
            f"SELECT target_id, COUNT(*) FROM memory_links"
            f" WHERE target_id IN ({ph}) GROUP BY target_id",
            chunk,
        )
        for row in inbound_rows:
            inbound_map[row[0]] = inbound_map.get(row[0], 0) + row[1]

    return {mid: (total_map.get(mid, 0), inbound_map.get(mid, 0)) for mid in memory_ids}


async def all_link_counts(db: aiosqlite.Connection) -> dict[str, int]:
    """Total (bidirectional) link count for EVERY id in ``memory_links``.

    One aggregate query over the whole table — no IN-lists. Intended for
    full-collection passes (the dream-cycle importance shield scores every
    memory), where the per-id-set :func:`batch_link_counts` would issue ~N/400
    chunked queries. Callers that only need a specific id-set should keep using
    :func:`batch_link_counts`.

    Returns ``{memory_id: total_links}`` for every id that appears as a source
    or target; ids with no links are simply absent (treat as 0). ``total_links``
    matches the ``total`` element of :func:`batch_link_counts`.
    """
    rows = await db.execute_fetchall(
        "SELECT id, COUNT(*) FROM ("
        "  SELECT source_id AS id FROM memory_links"
        "  UNION ALL"
        "  SELECT target_id AS id FROM memory_links"
        ") GROUP BY id",
    )
    return {row[0]: row[1] for row in rows}


async def copy_external_links(
    db: aiosqlite.Connection,
    *,
    from_ids: list[str],
    to_id: str,
    now: str | None = None,
) -> int:
    """Copy every edge touching ``from_ids`` onto ``to_id``, preserving edge
    direction, ``link_type`` and ``strength``.

    Used when the dream cycle merges ``from_ids`` (the originals) into a synthesis
    ``to_id``: without this, deprecating the originals leaves their external
    neighbours' edges dangling on soft-deleted nodes (graph expansion drops them
    at read time but they still waste traversal budget and inflate link counts).

    Rules:
      * **COPY, not MOVE** — the originals' own edges are left in place, so this
        is reversible: the dream ``rollback`` hard-deletes all of ``to_id``'s
        links, which includes these copies. (The originals' edges are pruned
        later, aged, by ``dream_link_repair``.)
      * Skip **intra-set** edges (both endpoints in ``from_ids ∪ {to_id}``) — they
        would become self-loops or internal duplicates.
      * Skip an external endpoint that is **absent from ``memory_metadata`` or
        deprecated** — never recreate an edge to a dead node.
      * **Collision** (``to_id`` already linked to that neighbour with that type/
        direction, or several originals share a neighbour) keeps the MAX strength.

    Returns the number of distinct external edges written onto ``to_id``.
    """
    if not from_ids:
        return 0
    now_iso = now or datetime.now(UTC).isoformat()
    internal = set(from_ids) | {to_id}

    # 1. All edges touching any original.
    _CHUNK = 400
    edges: list[tuple[str, str, str, float]] = []
    for off in range(0, len(from_ids), _CHUNK):
        chunk = from_ids[off : off + _CHUNK]
        ph = ",".join("?" * len(chunk))
        rows = await db.execute_fetchall(
            f"SELECT source_id, target_id, link_type, strength FROM memory_links "  # noqa: S608 - placeholders bound
            f"WHERE source_id IN ({ph}) OR target_id IN ({ph})",
            chunk + chunk,
        )
        edges.extend((r[0], r[1], r[2], r[3]) for r in rows)

    # 2. Re-point each edge's original endpoint to to_id; keep the external end.
    #    Dedup to the strongest edge per (source, target, link_type).
    candidates: dict[tuple[str, str, str], float] = {}
    external_ids: set[str] = set()
    for src, tgt, ltype, strength in edges:
        if src in from_ids and tgt not in internal:
            new_src, new_tgt, ext = to_id, tgt, tgt
        elif tgt in from_ids and src not in internal:
            new_src, new_tgt, ext = src, to_id, src
        else:
            continue  # intra-set / self-loop
        external_ids.add(ext)
        key = (new_src, new_tgt, ltype)
        candidates[key] = max(candidates.get(key, 0.0), strength)

    if not candidates:
        return 0

    # 3. Drop edges whose external endpoint is absent or deprecated.
    live_external: set[str] = set()
    ext_list = list(external_ids)
    for off in range(0, len(ext_list), _CHUNK):
        chunk = ext_list[off : off + _CHUNK]
        ph = ",".join("?" * len(chunk))
        rows = await db.execute_fetchall(
            f"SELECT memory_id FROM memory_metadata "  # noqa: S608 - placeholders bound
            f"WHERE memory_id IN ({ph}) AND deprecated = 0",
            chunk,
        )
        live_external.update(r[0] for r in rows)

    def _ext_of(src: str, tgt: str) -> str:
        return tgt if src == to_id else src

    written = 0
    for (new_src, new_tgt, ltype), strength in candidates.items():
        if _ext_of(new_src, new_tgt) not in live_external:
            continue
        await db.execute(
            "INSERT INTO memory_links (source_id, target_id, link_type, strength, created_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(source_id, target_id, link_type) "
            "DO UPDATE SET strength = MAX(strength, excluded.strength)",
            (new_src, new_tgt, ltype, strength, now_iso),
        )
        written += 1

    if written:
        await db.commit()
        try:
            from genesis.memory.graph import invalidate_graph_cache

            invalidate_graph_cache()
        except Exception:
            pass
    return written


async def inter_candidate_links(
    db: aiosqlite.Connection,
    memory_ids: list[str],
) -> list[tuple[str, str]]:
    """Return all directed edges ``(source, target)`` between *memory_ids*.

    Used for adjacency boost: finding which candidates in a top-K set
    link to each other. The query uses ``2 * len(memory_ids)``
    placeholders, so callers must keep the list under ~499 IDs.
    """
    if not memory_ids:
        return []
    if len(memory_ids) > 499:
        memory_ids = memory_ids[:499]
    ph = ",".join("?" * len(memory_ids))
    # DISTINCT: adjacency is a binary "are these two linked" signal. Since
    # link_type joined the PK (DLI-04), a pair with multiple types yields
    # multiple rows — collapse them so the adjacency boost isn't inflated.
    rows = await db.execute_fetchall(
        f"SELECT DISTINCT source_id, target_id FROM memory_links"
        f" WHERE source_id IN ({ph}) AND target_id IN ({ph})",
        memory_ids + memory_ids,
    )
    return [(row[0], row[1]) for row in rows]


# Seed cap for neighbors_of: the query binds 2*len(seeds) (+ optional
# include/exclude link types, a handful each) + 1 placeholders, so 450 keeps
# the worst case ~901 — under the 999
# SQLITE_MAX_VARIABLE_NUMBER floor this file's IN-list convention targets.
# (inter_candidate_links' 499 assumes its own 2n shape; don't borrow caps.)
_NEIGHBOR_SEED_CAP = 450


async def neighbors_of(
    db: aiosqlite.Connection,
    memory_ids: list[str],
    *,
    exclude: list[str] | tuple[str, ...] = (),
    limit: int = 10,
    link_types: tuple[str, ...] | None = None,
    exclude_link_types: tuple[str, ...] | list[str] = (),
) -> list[dict]:
    """1-hop neighbors of *memory_ids* via ``memory_links``, strongest first.

    Both directions are followed and collapsed to ONE row per neighbor with
    ``MAX(strength)`` — the PK is ``(source_id, target_id, link_type)`` (DLI-04),
    so a pair with multiple link types yields multiple rows, and several seeds
    can reach the same neighbor; a naive UNION would burn ``limit`` slots on
    duplicates. Ties break on neighbor id (deterministic across runs). Seeds
    and ``exclude`` ids are never returned: exclusion happens in PYTHON, not
    SQL, so (a) the placeholder count stays bounded regardless of exclude
    size, and (b) capping an oversized seed list can never re-admit a
    truncated seed as a "neighbor".

    ``link_types`` optionally restricts which edge types are followed —
    callers expanding into LLM-visible context should exclude adversarial
    types like ``contradicts`` (the LongMemEval graph arm only ever stores
    supports/extends, so it passes None). ``exclude_link_types`` is the
    deny-list complement (prod recall expansion excludes ``contradicts`` via
    config); both compose — followed = ``link_types`` minus
    ``exclude_link_types``. Both filter IN SQL, inside both UNION branches,
    so an excluded edge never consumes the ``LIMIT`` budget.

    Returns ``[{"memory_id": ..., "strength": ...}]``. Used by recall-time
    graph expansion (LongMemEval graph arm; intended canonical home for the
    committed prod graph/entity recall wiring).
    """
    if not memory_ids or limit <= 0:
        return []
    seeds = memory_ids
    if len(seeds) > _NEIGHBOR_SEED_CAP:
        logger.warning(
            "neighbors_of: %d seed ids truncated to %d (placeholder budget)",
            len(seeds),
            _NEIGHBOR_SEED_CAP,
        )
        seeds = seeds[:_NEIGHBOR_SEED_CAP]
    # Drop the FULL original seed list (not just the capped slice) + exclude.
    dropped = {*memory_ids, *exclude}
    ph = ",".join("?" * len(seeds))
    type_clause = ""
    type_params: list[str] = []
    if link_types:
        type_ph = ",".join("?" * len(link_types))
        type_clause = f" AND link_type IN ({type_ph})"
        type_params = list(link_types)
    if exclude_link_types:
        # link_type is a PK member (NOT NULL) — NOT IN has no NULL trap here.
        excl_ph = ",".join("?" * len(exclude_link_types))
        type_clause += f" AND link_type NOT IN ({excl_ph})"
        type_params = [*type_params, *exclude_link_types]
    rows = await db.execute_fetchall(
        f"SELECT neighbor, MAX(strength) AS s FROM ("
        f"  SELECT target_id AS neighbor, strength FROM memory_links"
        f"    WHERE source_id IN ({ph}){type_clause}"
        f"  UNION ALL"
        f"  SELECT source_id AS neighbor, strength FROM memory_links"
        f"    WHERE target_id IN ({ph}){type_clause}"
        f") GROUP BY neighbor ORDER BY s DESC, neighbor LIMIT ?",
        [*seeds, *type_params, *seeds, *type_params, limit + len(dropped)],
    )
    out = [{"memory_id": row[0], "strength": row[1]} for row in rows if row[0] not in dropped]
    return out[:limit]


async def get_bidirectional(db: aiosqlite.Connection, memory_id: str) -> list[dict]:
    """Get all links where memory_id is source or target (undirected query)."""
    return await get_links_for(db, memory_id)


async def delete(
    db: aiosqlite.Connection,
    *,
    source_id: str,
    target_id: str,
    link_type: str | None = None,
) -> bool:
    """Delete memory link(s) between a pair. Returns True if any row deleted.

    With ``link_type`` set, deletes only that typed link. Without it, deletes
    ALL link types between the pair — be deliberate, since ``link_type`` joined
    the PK (DLI-04) a pair can now hold several edges and the untyped form
    removes every one of them.
    """
    if link_type is not None:
        cursor = await db.execute(
            "DELETE FROM memory_links WHERE source_id = ? AND target_id = ? AND link_type = ?",
            (source_id, target_id, link_type),
        )
    else:
        cursor = await db.execute(
            "DELETE FROM memory_links WHERE source_id = ? AND target_id = ?",
            (source_id, target_id),
        )
    await db.commit()
    return cursor.rowcount > 0


async def delete_by_memory(db: aiosqlite.Connection, *, memory_id: str) -> int:
    """Delete ALL links where memory_id is source or target. Returns count deleted."""
    cursor = await db.execute(
        "DELETE FROM memory_links WHERE source_id = ? OR target_id = ?",
        (memory_id, memory_id),
    )
    await db.commit()
    return cursor.rowcount


# A link end is an orphan only when neither its metadata nor its full-text row
# remains: a save that lost only its metadata keeps its links. The orphan set is
# built once per statement (memory_fts is read in one scan, not per link row);
# EXCEPT compares NULLs as equal, so a NULL full-text id removes nothing else.
# Binds :cutoff, the link-age grace.
_ORPHANS = (
    "WITH orphan(id) AS MATERIALIZED ("
    "SELECT source_id FROM memory_links WHERE created_at < :cutoff "
    "UNION SELECT target_id FROM memory_links WHERE created_at < :cutoff "
    "EXCEPT SELECT memory_id FROM memory_metadata "
    "EXCEPT SELECT memory_id FROM memory_fts) "
)
# A subquery, so the DELETE statement itself starts with DELETE: sqlite3
# reports rowcount -1 for a statement that starts with WITH.
_ORPHAN_LINK_ROWIDS = (
    _ORPHANS + "SELECT rowid FROM memory_links WHERE created_at < :cutoff "
    "AND (source_id IN orphan OR target_id IN orphan)"
)


async def orphan_ends(db: aiosqlite.Connection, *, min_age_minutes: int = 60, limit: int = 100) -> list[str]:
    """Ids of orphaned link ends (the :func:`purge_orphans` rule), at most *limit*."""
    cutoff = (datetime.now(UTC) - timedelta(minutes=min_age_minutes)).isoformat()
    rows = await db.execute_fetchall(
        _ORPHANS + "SELECT id FROM orphan LIMIT :limit", {"cutoff": cutoff, "limit": limit}
    )
    return [r[0] for r in rows]


async def purge_orphans(
    db: aiosqlite.Connection, *, min_age_minutes: int = 60, dry_run: bool = False
) -> int:
    """Delete links whose source or target memory no longer exists. Returns count
    (with *dry_run*, the count it would delete, deleting nothing).

    ``delete_by_memory`` cascades a single delete, but some delete paths still
    leave links behind (5 found on one live install in the week to 2026-12-28).
    Run by the maintenance cleanup; it used to run in the boot schema pass.

    Links younger than *min_age_minutes* are kept: ``store()`` publishes a
    memory before writing its metadata row, and another memory's linking pass
    can link to it in that gap. The gap is one store call; an hour is ample,
    and a real orphan is swept at the next run.
    """
    cutoff = (datetime.now(UTC) - timedelta(minutes=min_age_minutes)).isoformat()
    if dry_run:
        rows = await db.execute_fetchall(
            f"SELECT COUNT(*) FROM ({_ORPHAN_LINK_ROWIDS})", {"cutoff": cutoff}
        )
        return int(rows[0][0])
    cursor = await db.execute(
        f"DELETE FROM memory_links WHERE rowid IN ({_ORPHAN_LINK_ROWIDS})", {"cutoff": cutoff}
    )
    await db.commit()
    purged = cursor.rowcount
    if purged:
        try:
            from genesis.memory.graph import invalidate_graph_cache

            invalidate_graph_cache()
        except ImportError:
            pass
    return purged


async def prune_weak(
    db: aiosqlite.Connection,
    *,
    max_strength: float = 0.3,
    min_age_days: int = 30,
) -> int:
    """Delete weak, old links that were never reinforced.

    Criteria: strength <= *max_strength* AND created_at older than
    *min_age_days*. Returns count deleted.
    """
    cutoff = (datetime.now(UTC) - timedelta(days=min_age_days)).isoformat()
    cursor = await db.execute(
        "DELETE FROM memory_links WHERE strength <= ? AND created_at < ?",
        (max_strength, cutoff),
    )
    await db.commit()
    pruned = cursor.rowcount
    if pruned:
        try:
            from genesis.memory.graph import invalidate_graph_cache

            invalidate_graph_cache()
        except ImportError:
            pass
    return pruned
