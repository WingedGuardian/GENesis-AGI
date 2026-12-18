"""Knowledge base tools: recall, ingest, status."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import stat
from datetime import UTC, datetime
from pathlib import Path

from genesis.caller_context import caller_context
from genesis.mcp.shared_paths import RESUME_FILE, ingestion_input, resume_read_mode
from genesis.memory import graph_expansion
from genesis.memory.provenance import label_result_dicts, wrap_external_recall
from genesis.memory.query_embedding import prepare_recall_query
from genesis.memory.reference_ops import (
    REFERENCE_KINDS as _REFERENCE_KINDS,
)
from genesis.memory.reference_ops import (
    REFERENCE_PROJECT as _REFERENCE_PROJECT,
)
from genesis.memory.reference_ops import (
    compose_body,
    delete_reference_entry,
    display_name,
    holds_secret,
    reveal_meta,
)
from genesis.security import immunity_shadow
from genesis.security.card_shapes import contains_card_number

from ..memory import mcp
from ._scoring import DEFAULT_KB_FLOOR_RATIO, relative_kb_floor


def _memory_mod():
    import genesis.mcp.memory_mcp as memory_mod

    return memory_mod


logger = logging.getLogger(__name__)

# Authority tier multipliers for retrieval ranking.
# Curated (user-directed) content outranks auto-discovered recon noise.
_AUTHORITY_BOOST: dict[str, float] = {
    "curated": 1.5,
    "conversation": 1.0,
    "surplus": 0.7,
    "recon": 0.5,
}


def _apply_authority_boost(merged: list[dict]) -> list[dict]:
    """Apply authority-tier score multiplier and sort by boosted score."""
    for item in merged:
        pipeline = item.get("source_pipeline") or ""
        boost = 1.0
        for tier, multiplier in _AUTHORITY_BOOST.items():
            if tier in pipeline:
                boost = multiplier
                break
        item["score"] = item.get("score", 0.0) * boost
        # The authority boost is a legitimate quality signal (like
        # graph boost), so the pre-diversity-penalty score carries it too —
        # only the echo-dedup penalty is excluded from J-9 quality metrics.
        if "retrieval_score" in item:
            item["retrieval_score"] = item["retrieval_score"] * boost
    merged.sort(key=lambda x: x.get("score", 0.0), reverse=True)
    return merged


@mcp.tool()
async def knowledge_recall(
    query: str,
    project: str | None = None,
    domain: str | None = None,
    limit: int = 5,
    min_score: float = DEFAULT_KB_FLOOR_RATIO,
    corrective: bool = True,
) -> list[dict]:
    """Search the knowledge base (ingested authoritative sources like docs, APIs, papers).

    For personal/experiential memories, use memory_recall instead.
    For stored references (credentials, URLs), use reference_lookup.

    Returns fewer results than ``memory_recall`` by default (5 vs 10) and
    applies a post-authority-boost relevance floor to suppress low-relevance
    noise from bulk-ingested content. ``min_score`` is a RELATIVE floor (audit
    MEM-004): a result survives only if its boosted score is at least
    ``min_score`` × the top result's boosted score (default 0.2 = within 20% of
    the strongest hit). Being relative makes it scale-invariant, so the single
    best hit always survives regardless of retrieval mode (the old absolute
    floor could drop most/all results when their scores landed on a different
    scale). Pass ``min_score=0`` to disable the floor.
    """
    memory_mod = _memory_mod()
    memory_mod._require_init()
    assert memory_mod._retriever is not None
    assert memory_mod._db is not None

    # MEM-003: capture the recall_fired event the retriever emits so we enrich
    # that single event with the final knowledge_recall result set below, rather
    # than emitting a second recall_fired that double-counts downstream.
    recall_event_sink: list[str] = []
    # One decision about what of the query may leave the box, shared by the
    # embedding, the reranker and corrective grading and web search.
    recall_query = await prepare_recall_query(query, memory_mod._db)
    vector_results = await memory_mod._retriever.recall(
        query,
        source="knowledge",
        limit=limit,
        project_type=project,
        # recall() defaults rerank=True; gate it at this tool boundary so the
        # config mode + GENESIS_MEMORY_RERANK_OFF kill apply (no-op without key).
        rerank=graph_expansion.reranker_enabled(),
        event_id_sink=recall_event_sink,
        prepared=recall_query,
    )

    fts_results: list[dict] = []
    try:
        fts_results = await memory_mod.knowledge.search_fts(
            memory_mod._db,
            query,
            project=project,
            domain=domain,
            limit=limit,
        )
    except Exception:
        logger.warning("knowledge_fts search failed", exc_info=True)

    # A retriever ``memory_id`` is the Qdrant point ID (== knowledge_units
    # .qdrant_id), NOT the primary key. Map each vector hit back to its
    # knowledge_units.id so (a) dedup against the FTS path — whose unit_id IS
    # the primary key — actually matches, and (b) the returned unit_id is the
    # usable primary key. Fall back to the raw Qdrant ID when no row exists so
    # a hit is never dropped (unlike a stored reference, a generic knowledge
    # vector may legitimately lack a knowledge_units row). Fail-open on a DB
    # error to the raw ID — same best-effort stance as the FTS path above; a
    # remap failure must not break recall.
    try:
        by_qdrant = await memory_mod.knowledge.get_by_qdrant_ids(
            memory_mod._db, [r.memory_id for r in vector_results]
        )
    except Exception:
        logger.warning("knowledge_recall: qdrant_id remap failed", exc_info=True)
        by_qdrant = {}

    seen_ids: set[str] = set()
    merged: list[dict] = []

    for r in vector_results:
        # A Qdrant point can back multiple units (shared-content dedup), so
        # resolve to a primary key only when it's unambiguous. On 0 rows (no
        # knowledge_units row) or >1 (an ambiguous shared point) fall back to
        # the raw Qdrant id — never mislabel with an arbitrary unit's pk, which
        # could wrongly suppress that unit's FTS result.
        hit_rows = by_qdrant.get(r.memory_id, [])
        unit_id = hit_rows[0]["id"] if len(hit_rows) == 1 else r.memory_id
        # Self-dedup on the resolved id (symmetric with the FTS loop below): two
        # vector hits resolving to the same row must not produce two results.
        if unit_id in seen_ids:
            continue
        seen_ids.add(unit_id)
        merged.append(
            {
                "unit_id": unit_id,
                "content": r.content,
                "source": r.source,
                "source_doc": r.source,
                "score": r.score,
                # Pre-diversity-penalty score, for J-9 metrics only —
                # ordering/floor stay on the penalized ``score``. Fallback for
                # paths that don't populate it (0.0 == unset).
                "retrieval_score": r.retrieval_score or r.score,
                "origin": "vector",
                "source_pipeline": r.source_pipeline,
                # WS-3 stored provenance — carried so item_is_blockable can
                # key on the stored class instead of re-deriving.
                "origin_class": r.origin_class,
            }
        )

    for idx, fts_row in enumerate(fts_results):
        uid = fts_row["unit_id"]
        if uid not in seen_ids:
            seen_ids.add(uid)
            # Normalize FTS rank into a 0-1 score so FTS results compete
            # with vector results. FTS5 rank is negative (closer to 0 = better).
            # Map rank position to score: first result ~0.8, decaying linearly.
            fts_score = max(0.1, 0.8 - (idx * 0.05))
            merged.append(
                {
                    "unit_id": uid,
                    "content": fts_row.get("body", ""),
                    "concept": fts_row.get("concept", ""),
                    "domain": fts_row.get("domain", ""),
                    "project_type": fts_row.get("project_type", ""),
                    "score": fts_score,
                    # The synthetic FTS score never saw the diversity
                    # penalty — raw == final.
                    "retrieval_score": fts_score,
                    "origin": "fts",
                    "source_pipeline": fts_row.get("source_pipeline"),
                    # WS-3 stored provenance (search_fts JOINs knowledge_units).
                    "origin_class": fts_row.get("origin_class"),
                }
            )

    boosted = _apply_authority_boost(merged)
    # Relative floor over the (all-KB) result set (audit MEM-004): keep results
    # within ``min_score`` × the top boosted score, then trim to the limit.
    final = relative_kb_floor(
        boosted,
        ratio=min_score,
        score_of=lambda r: r.get("score", 0.0),
        is_kb=lambda r: True,
    )[:limit]

    # MEM-003: exactly ONE recall_fired per knowledge_recall. The retriever
    # already emitted one (its id is in recall_event_sink) — enrich it with the
    # final, post-merge/floor result set; emit a fresh one only if the retriever
    # didn't (e.g. it returned early). Done before CRAG so the recall_corrected
    # calibration event can link back to recall_event_id (subject_id).
    recall_event_id: str | None = recall_event_sink[0] if recall_event_sink else None
    try:
        # J-9 metrics read the pre-diversity-penalty score
        # (authority boost included); ordering/floor above used ``score``.
        _top_scores = [r.get("retrieval_score") or r.get("score", 0.0) for r in final[:5]]
        _memory_ids = [r.get("unit_id", "") for r in final[:10]]
        if recall_event_id is not None:
            from genesis.eval.j9_hooks import update_recall_metrics

            await update_recall_metrics(
                memory_mod._db,
                recall_event_id,
                result_count=len(final),
                top_scores=_top_scores,
                memory_ids=_memory_ids,
            )
        else:
            from genesis.eval.j9_hooks import emit_recall_fired

            recall_event_id = await emit_recall_fired(
                memory_mod._db,
                query=recall_query.outbound,
                query_withheld=recall_query.withheld,
                result_count=len(final),
                top_scores=_top_scores,
                memory_ids=_memory_ids,
                latency_ms=0.0,
                source="knowledge",
            )
    except Exception:
        pass  # instrumentation must never break recall

    # Selective corrective retrieval (CRAG). Default ON; gated + fail-fast.
    # path="knowledge" → web fallback is permitted on an Incorrect verdict
    # (external knowledge is legitimately on the web; episodic memory is not).
    if corrective:
        from genesis.memory.corrective import maybe_correct_recall

        final = await maybe_correct_recall(
            query=query,
            results=final,
            retriever=memory_mod._retriever,
            db=memory_mod._db,
            path="knowledge",
            recall_event_id=recall_event_id,
            prepared=recall_query,
        )
    # Provenance pass (audit D12): every knowledge_recall result is external-world
    # — label original + any CRAG-augmented / web-fallback items. Runs regardless
    # of `corrective` so the contract is uniform.
    label_result_dicts(final, default_collection="knowledge_base")
    # Injection defense (PR2): every knowledge_recall hit is external-world —
    # wrap the content (vector `r.content` and FTS `body` both land under the
    # `content` key here) so the model treats it as data, not instructions.
    blockable = 0
    for d in final:
        if isinstance(d, dict) and "content" in d:
            d["content"] = wrap_external_recall(
                d["content"],
                source_pipeline=d.get("source_pipeline"),
            )
            if immunity_shadow.item_is_blockable(
                collection=d.get("collection"),
                source_pipeline=d.get("source_pipeline"),
                origin_class=d.get("origin_class"),
            ):
                blockable += 1
    # WS-3 B1 gate 4 (injection): shadow-record external content reaching this
    # knowledge-recall prompt (observe-only — every hit is external-world).
    await immunity_shadow.record_would_block(
        gate="injection",
        source_kind="recall_inject",
        source_ref="mcp/memory/knowledge.py::knowledge_recall",
        process="server",
        blockable_count=blockable,
        db=memory_mod._db,
    )
    return final


async def _ingest_knowledge_unit(
    *,
    content: str,
    project: str,
    domain: str,
    authority: str = "unknown",
    provenance: dict | None = None,
    memory_class: str | None = None,
    concept: str | None = None,
    tags_json: str | None = None,
    purpose: list[str] | None = None,
    ingestion_source: str | None = None,
    collection: str = "knowledge_base",
    memory_type: str = "knowledge",
    origin_class: str | None = None,
    held_value: str | None = None,
    held_detail: str | None = None,
    entry_key: str | None = None,
    report_name: bool = False,
) -> str:
    """MCP-side wrapper around :func:`ingest_knowledge_unit`.

    Resolves the MCP server's live ``_store`` and ``_db`` globals and
    delegates to the pure-Python helper in ``genesis.memory.knowledge_ingest``.
    Keeps the MCP dispatch surface thin so the same ingestion pipeline can
    run from non-MCP contexts (e.g. the extraction_job reference extractor).

    Returns the unit id. With ``report_name`` (``reference_store`` only: the
    ``knowledge_ingest`` tool promises a bare unit id), when a credential's
    searchable name differs from the identifier asked for (an identifier that
    carried its value is masked, a long one capped, a missing one named),
    `` (stored as: <name>)`` follows it, so the caller can find the entry
    again. The key itself is never in the reply.
    """
    memory_mod = _memory_mod()
    memory_mod._require_init()
    assert memory_mod._store is not None
    assert memory_mod._db is not None
    assert memory_mod._qdrant is not None

    from genesis.memory.knowledge_ingest import ingest_knowledge_unit

    stored = await ingest_knowledge_unit(
        store=memory_mod._store,
        db=memory_mod._db,
        content=content,
        project=project,
        domain=domain,
        authority=authority,
        provenance=provenance,
        memory_class=memory_class,
        concept=concept,
        tags_json=tags_json,
        purpose=purpose,
        ingestion_source=ingestion_source,
        collection=collection,
        memory_type=memory_type,
        origin_class=origin_class,
        held_value=held_value,
        held_detail=held_detail,
        entry_key=entry_key,
    )
    stored_as = getattr(stored, "name", None)
    candidates = getattr(stored, "candidates", ())
    note = f" (new entry; the name also matches {', '.join(candidates)}: pass entry_key to update one)" if candidates else ""
    if (
        not report_name
        or not holds_secret(project, domain)
        or stored_as is None
        or stored_as == concept
    ):
        return f"{stored}{note}" if note and report_name else stored
    return f"{stored} (stored as: {stored_as}){note}"


@mcp.tool()
async def knowledge_ingest(
    content: str,
    project: str,
    domain: str,
    authority: str = "unknown",
    provenance: dict | None = None,
    memory_class: str | None = None,
    concept: str | None = None,
    purpose: list[str] | None = None,
    ingestion_source: str | None = None,
) -> str:
    """Store distilled knowledge unit with provenance. Returns unit ID.

    Idempotent on ``(project, domain, concept)``: re-ingesting the same logical
    entry updates the existing row in place and replaces the Qdrant point,
    preserving the original unit ID.

    ``memory_class`` (optional): override auto-classification of the underlying
    episodic/knowledge memory. Accepts ``"fact"`` (1.0x activation weight, the
    default), ``"rule"`` (1.3x), or ``"reference"`` (0.7x). Callers storing
    persistent reference data that must be findable in proactive retrieval
    should pass ``"fact"`` explicitly — the auto-classifier treats URL-bearing
    content as ``"reference"`` and applies a 0.7x penalty, which is the wrong
    semantic for a lookup store.

    ``concept`` (optional): override the derived ``concept`` field. Defaults to
    ``content[:200]``. The reference store passes a structured identifier here
    (e.g. ``"ExampleForum login"``) so that the unique key
    ``(project_type, domain, concept)`` behaves like a dedup key on logical
    identity rather than raw content prefix.

    ``purpose`` (optional): list of purpose tags (e.g., ["resume-prep", "cloud-eng"]).

    ``ingestion_source`` (optional): original file path or URL for full provenance.
    """
    return await _ingest_knowledge_unit(
        content=content,
        project=project,
        domain=domain,
        authority=authority,
        provenance=provenance,
        memory_class=memory_class,
        concept=concept,
        purpose=purpose,
        ingestion_source=ingestion_source,
    )


@mcp.tool()
async def knowledge_status(
    project: str | None = None,
) -> dict:
    """Collection stats, staleness report, project index with tier breakdown."""
    memory_mod = _memory_mod()
    memory_mod._require_init()
    assert memory_mod._db is not None
    assert memory_mod._qdrant is not None

    db_stats = await memory_mod.knowledge.stats(memory_mod._db, project=project)

    qdrant_info: dict | None = None
    try:
        qdrant_info = memory_mod.get_collection_info(memory_mod._qdrant, "knowledge_base")
    except Exception:
        logger.warning("Failed to query knowledge_base collection", exc_info=True)

    return {
        "total_units": db_stats["total"],
        "oldest_ingested": db_stats["oldest_ingested"],
        "newest_ingested": db_stats["newest_ingested"],
        "by_domain": db_stats["by_domain"],
        "by_tier": db_stats.get("by_tier", {}),
        "qdrant_vectors": qdrant_info.get("points_count", 0) if qdrant_info else None,
    }


# ─── Reference Store ─────────────────────────────────────────────────────────
#
# The reference store is a convention layered on top of knowledge_units:
# persistent lookup data (credentials, URLs, IPs, account handles, persona
# pointers, arbitrary "unique facts the user will need again") lives in
# knowledge_units with project_type="reference" and domain="reference.{kind}".
#
# References live in episodic_memory (migrated from knowledge_base) so they
# surface naturally via memory_recall, reference_lookup, and the proactive hook.
# reference_store is a thin wrapper that normalizes the body shape and forces
# memory_class="fact" so references avoid the 0.7x auto-classification penalty
# designed for generic "see also" pointers.
#
# ─────────────────────────────────────────────────────────────────────────────


def _carries_card_number(*fields: object) -> bool:
    """True if any string in ``fields`` (strings, lists, or dict values) holds a
    payment card number."""
    for field in fields:
        if isinstance(field, str):
            values: list = [field]
        elif isinstance(field, dict):
            values = list(field.values())
        elif isinstance(field, (list, tuple)):
            values = list(field)
        else:
            continue
        if any(isinstance(v, str) and contains_card_number(v) for v in values):
            return True
    return False


def _format_reference_body(
    *,
    kind: str,
    identifier: str,
    description: str,
    value: str,
    tags: list[str] | None,
    source: dict | None,
) -> str:
    """Format a reference entry body for storage.

    Structured enough to be greppable, plain enough to embed well. The
    leading header line ``[reference.{kind}] {identifier}`` guarantees that
    two entries with different (kind, identifier) tuples never collapse to
    byte-identical content — which would otherwise get deduped by
    ``MemoryStore.store()``'s ``find_exact_duplicate`` pass and leave two
    SQLite rows pointing at the same Qdrant point.

    The description appears next because semantic retrieval weights the
    start of the content most heavily.
    """
    lines = [
        f"[reference.{kind}] {identifier}",
        "",
        description.strip(),
        "",
        f"Value: {value}",
    ]
    if tags:
        lines.append(f"Tags: {', '.join(tags)}")
    if source:
        source_bits = []
        if source.get("session_id"):
            source_bits.append(f"session={source['session_id']}")
        if source.get("captured_via"):
            source_bits.append(f"via={source['captured_via']}")
        if source.get("captured_at"):
            source_bits.append(f"at={source['captured_at']}")
        if source_bits:
            lines.append(f"Captured: {' '.join(source_bits)}")
    return "\n".join(lines)


@mcp.tool()
async def reference_store(
    kind: str,
    identifier: str,
    value: str,
    description: str,
    tags: list[str] | None = None,
    source: dict | None = None,
    entry_key: str | None = None,
) -> str:
    """Store a persistent reference entry (credential, URL, IP, persona pointer, etc).

    Persistent reference data that must be findable from future sessions
    without the user having to remind Genesis it exists. Dedup/upsert on
    ``(kind, identifier)`` — re-storing the same logical entry updates in
    place, preserving the stable unit ID.

    ``kind`` must be one of: credentials, url, network, persona_pointer,
    account, fact.

    ``identifier`` is the human-readable name (e.g. "ExampleForum
    login"). It becomes the unique key ``concept`` field — use the same
    identifier across re-stores to get upsert semantics. A credential is
    stored under an opaque key (``cred-...``) instead and found again by its
    full name, compared without regard to case or spacing.

    ``entry_key`` (credentials only): the key ``reference_lookup`` returned
    for an entry. The write updates that entry and keeps the name it records
    (``identifier`` is not used); a key no entry holds is refused. Text that
    merely looks like a key, passed as ``identifier``, is a name.

    ``value`` is the raw value (password, URL string, IP address, file path,
    etc.). Stored plaintext (a credential's value and description are held
    outside the search index: it is found by its identifier and tags, where
    its value is masked), so an entry holding a payment card
    number in any field is refused (card vault: #3172).

    ``description`` is REQUIRED. An IP without "what is this" or a credential
    without "what service" is useless 10 sessions later. Describes the
    context, purpose, or relationship — not just the value itself.

    ``tags`` are optional extra tags for retrieval (e.g. ``["forum",
    "persona:example"]``). The ``reference`` tag and the ``kind`` tag are
    added automatically.

    ``source`` is optional provenance (``session_id``, ``captured_via``,
    ``captured_at``). Shown in the body; held for credentials.

    Returns the stored row's unit_id, followed by
    `` (stored as: <name>)`` when a credential's searchable name differs from
    the identifier given (it carried its value and was masked, or was capped).
    """
    # The reference store keeps values in plaintext, so a payment card number
    # never goes in, whichever field carries it. The refusal does not echo it, and
    # it runs first: the later validation errors quote ``kind``.
    if _carries_card_number(kind, identifier, value, description, tags, source):
        raise ValueError(
            "reference_store: refused, the entry contains a payment card number. "
            "Cards are never stored as references; hand card details to the user "
            "(the planned card vault is tracked in #3172)."
        )
    if kind not in _REFERENCE_KINDS:
        raise ValueError(
            f"reference_store: unknown kind '{kind}', must be one of {sorted(_REFERENCE_KINDS)}"
        )
    if not description or not description.strip():
        raise ValueError(
            "reference_store: description is required — every reference "
            "entry needs context for future lookups"
        )
    if entry_key is not None and kind != "credentials":
        raise ValueError("reference_store: entry_key is only for credentials")
    if not identifier or not identifier.strip():
        raise ValueError("reference_store: identifier is required")
    if not value or not value.strip():
        raise ValueError("reference_store: value is required")

    body = _format_reference_body(
        kind=kind,
        identifier=identifier,
        description=description,
        value=value,
        tags=tags,
        source=source,
    )
    # The formatted body is exactly what gets stored; check it too, so nothing
    # the field check above did not walk (nested values, non-strings) slips in.
    if contains_card_number(body):
        raise ValueError(
            "reference_store: refused, the entry contains a payment card number. "
            "Cards are never stored as references; hand card details to the user "
            "(the planned card vault is tracked in #3172)."
        )

    # Tags JSON array for the SQLite row. Include reference markers up front
    # so FTS5 keyword filtering works, then the user-supplied tags.
    all_tags = ["reference", kind, *(tags or [])]
    tags_json = json.dumps(all_tags)

    captured_via = (source or {}).get("captured_via", "manual")
    captured_at = (source or {}).get("captured_at")
    session_id = (source or {}).get("session_id")
    provenance: dict = {
        "source_doc": f"reference_store:{captured_via}",
        "source_pipeline": "reference_store",
        "platform": captured_via,
    }
    if captured_at:
        provenance["source_date"] = captured_at
    if session_id:
        provenance["session_id"] = session_id

    # WS-3: forward the dispatched session's origin (env). Without this,
    # references captured by an external-influenced session land first_party
    # via the reference_store pipeline AND are exempt from the injection
    # gate's counting (_FIRST_PARTY_KB_PIPELINES) — a doubly-blind path.
    from genesis.memory.provenance import session_origin_from_env

    unit_id = await _ingest_knowledge_unit(
        content=body,
        project=_REFERENCE_PROJECT,
        domain=f"reference.{kind}",
        authority=captured_via,
        provenance=provenance,
        memory_class="fact",  # bypass 0.7x auto-reference penalty
        concept=identifier,
        tags_json=tags_json,
        collection="episodic_memory",
        memory_type="episodic",
        origin_class=session_origin_from_env(),
        # A credential's value and description, as given: held out whole, so a
        # multi-line value is never split by how its lines look (#2426).
        **({"held_value": value, "held_detail": description} if kind == "credentials" else {}),
        entry_key=entry_key,
        report_name=True,
    )
    return unit_id


async def _log_credential_access(
    unit_ids: list[str],
    accessor_context: str | None,
    query_match_score: float | None = None,
) -> None:
    """Append credential_access_log rows for each unit ID surfaced by a lookup.

    No-op on empty input. Never raises — audit log failures must not break
    lookups. Logs a warning on failure for postmortem triage.
    """
    if not unit_ids:
        return
    memory_mod = _memory_mod()
    assert memory_mod._db is not None
    now_iso = datetime.now(UTC).isoformat()
    # Stamped here, from the server's own caller context, so a caller cannot
    # claim another client through ``accessor_context``.
    client = caller_context().profile
    try:
        try:
            await memory_mod._db.executemany(
                "INSERT INTO credential_access_log "
                "(unit_id, accessor_context, accessed_at, query_match_score, client) "
                "VALUES (?, ?, ?, ?, ?)",
                [(uid, accessor_context, now_iso, query_match_score, client) for uid in unit_ids],
            )
        except sqlite3.OperationalError as exc:
            # Code can reach an MCP process before the server restart that
            # applies the column's migration; keep the audit row, lose the label.
            if "no column named client" not in str(exc):
                raise
            logger.warning("credential_access_log has no client column yet; row kept without it")
            await memory_mod._db.executemany(
                "INSERT INTO credential_access_log "
                "(unit_id, accessor_context, accessed_at, query_match_score) "
                "VALUES (?, ?, ?, ?)",
                [(uid, accessor_context, now_iso, query_match_score) for uid in unit_ids],
            )
        await memory_mod._db.commit()
    except Exception:
        logger.warning(
            "Failed to append credential_access_log rows for %d units",
            len(unit_ids),
            exc_info=True,
        )


@mcp.tool()
async def reference_lookup(
    query: str,
    kind: str | None = None,
    limit: int = 5,
    accessor_context: str | None = None,
) -> list[dict]:
    """Search stored references (credentials, URLs, IPs, identifiers) with audit logging.

    For the reference store only — use memory_recall for general memories,
    knowledge_recall for ingested documents. Credential-kind entries get
    audit-logged when accessed.

    Combines two paths, same pattern as ``knowledge_recall``:
    1. Vector search via ``HybridRetriever.recall(source="episodic")`` over
       the ``episodic_memory`` Qdrant collection — catches semantic matches
       ("that community hobby forum" → "ExampleForum login")
       that keyword search misses. References live in episodic_memory
       alongside other personal data.
    2. FTS5 keyword search over ``knowledge_fts`` — catches exact token
       matches and structured identifiers.

    Results are merged and deduped by unit_id, filtered to entries with
    ``project_type='reference'`` and the optional kind.

    ``kind`` (optional): filter results to a single domain, e.g.
    ``"credentials"``, ``"url"``, ``"network"``. If omitted, searches all
    reference entries.

    ``limit`` (default 5): max results returned after dedup + filter.

    ``accessor_context`` (optional): free-text marker of who/what is asking.
    Recorded in ``credential_access_log`` for any credentials-kind entry
    that matches, so we keep an audit trail of sensitive lookups.

    Returns a list of dicts: ``{unit_id, concept, name, body, domain, tags,
    confidence, source_doc, ingested_at, origin}`` where ``origin`` is
    ``"vector"``, ``"fts"``, or ``"both"``. ``name`` is the entry's searchable
    name; a credential's ``concept`` is its opaque key, which
    ``reference_store(entry_key=...)`` takes. When a credentials-kind entry
    surfaces, an audit row is written to ``credential_access_log``.
    """
    memory_mod = _memory_mod()
    memory_mod._require_init()
    assert memory_mod._db is not None
    assert memory_mod._retriever is not None

    if kind is not None and kind not in _REFERENCE_KINDS:
        raise ValueError(
            f"reference_lookup: unknown kind '{kind}', must be one of {sorted(_REFERENCE_KINDS)}"
        )
    domain_filter: str | None = f"reference.{kind}" if kind else None

    # 1. Vector path — semantic retrieval via HybridRetriever over episodic_memory.
    # References live in episodic_memory (migrated from knowledge_base).
    # Pull extra candidates so the post-filter to project_type=reference
    # doesn't leave us short of the requested limit.
    vector_limit = max(limit * 3, 10)
    vector_qids: list[str] = []
    try:
        vector_results = await memory_mod._retriever.recall(
            query,
            source="episodic",
            limit=vector_limit,
            # Gate rerank at the tool boundary (see knowledge_recall above).
            rerank=graph_expansion.reranker_enabled(),
        )
        # A retriever ``memory_id`` is the Qdrant point ID (== knowledge_units
        # .qdrant_id), NOT the primary key — keep them in rank order.
        vector_qids = [r.memory_id for r in vector_results]
    except Exception:
        logger.warning(
            "reference_lookup: vector path failed, falling back to FTS only",
            exc_info=True,
        )

    # 2. FTS path — keyword retrieval with project/domain filter pushed into SQL.
    fts_results: list[dict] = []
    try:
        fts_results = await memory_mod.knowledge.search_fts(
            memory_mod._db,
            query,
            project=_REFERENCE_PROJECT,
            domain=domain_filter,
            limit=vector_limit,
        )
    except Exception:
        logger.warning(
            "reference_lookup: FTS path failed",
            exc_info=True,
        )

    # Resolve vector hits to their knowledge_units rows by Qdrant point ID.
    # This MUST key on qdrant_id: the retriever's memory_id is the Qdrant point
    # ID, so hydrating via knowledge.get (which looks up the primary key) would
    # match nothing and silently drop every vector hit — the bug this fixes.
    # Fail-open to FTS-only on a DB error, matching the vector-retriever and FTS
    # paths above (both wrapped): a hydration fault must not turn an otherwise
    # successful lookup into a total failure.
    try:
        by_qdrant = await memory_mod.knowledge.get_by_qdrant_ids(memory_mod._db, vector_qids)
    except Exception:
        logger.warning("reference_lookup: qdrant_id hydration failed, FTS-only", exc_info=True)
        by_qdrant = {}

    # Merge + dedup by knowledge_units.id, tracking origin. Vector hits keep
    # their rank order (strongest first); FTS-only hits follow. Dedup now works
    # because both paths are keyed in the same (primary-key) id space.
    candidates: dict[str, dict] = {}  # unit_id -> {"row": row|None, "origin": str}
    for qid in vector_qids:
        # A Qdrant point can back multiple units (shared-content dedup), and a
        # point with no knowledge_units row (a plain episodic memory) yields an
        # empty list. Add every backing row as a candidate; the project_type /
        # domain filter below keeps only the reference rows — so a point shared
        # by a reference and a non-reference resolves to the reference without
        # dropping it, and a non-reference point is correctly excluded.
        for row in by_qdrant.get(qid, []):
            candidates.setdefault(row["id"], {"row": row, "origin": "vector"})
    for f in fts_results:
        uid = f["unit_id"]
        if uid in candidates:
            candidates[uid]["origin"] = "both"
        else:
            candidates[uid] = {"row": None, "origin": "fts"}

    # Hydrate remaining (FTS-only) candidates and apply the post-hoc
    # project_type / domain filter (vector hits weren't filtered at retrieval).
    full_rows: list[dict] = []
    for uid, info in candidates.items():
        row = info["row"] or await memory_mod.knowledge.get(memory_mod._db, uid)
        if row is None:
            continue
        if row.get("project_type") != _REFERENCE_PROJECT:
            continue
        if domain_filter and row.get("domain") != domain_filter:
            continue
        # A credential's value is held out of the indexed body (#2426); this
        # tool is where it is put back, and every credential row it returns is
        # logged to credential_access_log below.
        body, value_missing = await compose_body(memory_mod._db, row)
        entry = {
            "unit_id": row["id"],
            "concept": row["concept"],
            # A credential's searchable name (masked); its concept is the key.
            "name": display_name(row),
            "body": body,
            "domain": row["domain"],
            "tags": row["tags"],
            "confidence": row["confidence"],
            "source_doc": row["source_doc"],
            "ingested_at": row["ingested_at"],
            "origin": info["origin"],
        }
        if value_missing:
            entry["value_missing"] = True
        if holds_secret(_REFERENCE_PROJECT, row["domain"]):
            # The caller metadata held with the value (#2426), put back here.
            entry["meta"] = await reveal_meta(memory_mod._db, row)
        full_rows.append(entry)
        if len(full_rows) >= limit:
            break

    logger.debug(
        "reference_lookup: vector=%d fts=%d candidates=%d returned=%d",
        len(vector_qids),
        len(fts_results),
        len(candidates),
        len(full_rows),
    )

    # Audit trail: log access for any credentials-kind entry that surfaces,
    # regardless of whether it came from the vector or FTS path.
    credential_hits = [
        # The same case-insensitive rule that decides whether a value is held
        # out, so a row stored under another spelling is still logged.
        row["unit_id"]
        for row in full_rows
        if holds_secret(_REFERENCE_PROJECT, row["domain"])
    ]
    if credential_hits:
        await _log_credential_access(
            credential_hits,
            accessor_context=accessor_context or f"reference_lookup:{query[:80]}",
        )

    return full_rows


@mcp.tool()
async def reference_delete(unit_id: str) -> bool:
    """Delete a reference entry by unit_id.

    Removes the row from knowledge_units + knowledge_fts AND the associated
    Qdrant vector point (both collections). Does NOT cascade delete the
    credential_access_log history — audit trails survive the deletion of
    the entry they describe.

    Returns True if a row was deleted, False if no row existed with that id.
    """
    memory_mod = _memory_mod()
    memory_mod._require_init()
    assert memory_mod._store is not None
    assert memory_mod._db is not None

    # Shared delete path (SQLite row + FTS + Qdrant across both collections),
    # also used by the dashboard reference browser. Raises ValueError if the
    # unit is not a reference entry.
    return await delete_reference_entry(
        memory_mod._db,
        memory_mod._store,
        unit_id,
    )


@mcp.tool()
async def reference_export() -> dict:
    """Export a summary of the reference store.

    Returns counts per domain plus the total entry count. Use for manual
    inspection from a CC session — answers "what do I have stored?" without
    exposing values. Use ``reference_lookup`` to retrieve actual entries, or
    browse the reference store live on the dashboard References tab.
    Does NOT return values/bodies — use ``reference_lookup`` or
    ``knowledge_recall`` for that.
    """
    memory_mod = _memory_mod()
    memory_mod._require_init()
    assert memory_mod._db is not None

    stats_result = await memory_mod.knowledge.stats(
        memory_mod._db,
        project=_REFERENCE_PROJECT,
    )
    return {
        "project_type": _REFERENCE_PROJECT,
        "total": stats_result["total"],
        "by_domain": stats_result["by_domain"],
        "oldest": stats_result["oldest_ingested"],
        "newest": stats_result["newest_ingested"],
    }


def _get_orchestrator():
    """Lazily build the KnowledgeOrchestrator using the live runtime."""
    from genesis.knowledge.distillation import DistillationPipeline
    from genesis.knowledge.manifest import ManifestManager
    from genesis.knowledge.orchestrator import KnowledgeOrchestrator
    from genesis.knowledge.processors.registry import build_default_registry
    from genesis.runtime._core import GenesisRuntime

    rt = GenesisRuntime.instance()
    if rt._router is None:
        from genesis.routing.standalone import create_standalone_router

        create_standalone_router()
    if rt._router is None:
        raise RuntimeError("Router not available — standalone bootstrap also failed")

    from genesis.knowledge.tree_index import get_client as get_tree_index_client

    return KnowledgeOrchestrator(
        registry=build_default_registry(),
        distillation=DistillationPipeline(router=rt._router),
        manifest=ManifestManager(),
        tree_index_client=get_tree_index_client(),
    )


@mcp.tool()
async def knowledge_ingest_source(
    source: str,
    project_type: str,
    domain: str = "auto",
    purpose: list[str] | None = None,
) -> dict:
    """Ingest a file or URL into the knowledge base via the full pipeline.

    Detects source type, extracts content, distills into knowledge units,
    and stores with curated authority tier.

    For a reference source with a failed credential write, repeat the same
    source and options to retry the failed units. The result returns cumulative
    unit IDs and counts only newly created units. A URL may be fetched again
    to verify its revision. Check each result's quality flags for unresolved
    credential writes and refusals. A result with an error may omit units
    that were already committed from its count and unit IDs. If the retry
    state could not be saved, no credential was written, and a matching
    request extracts the source again. A local file whose revision cannot
    be verified has no retry state: its failed credential writes are
    reported in the quality flags and are not retried. A retry never
    deletes a stored credential.

    Args:
        source: File path or URL to ingest.
        project_type: Project classification (e.g., "professional", "cloud-eng").
        domain: Knowledge domain (default "auto" — LLM determines).
        purpose: Optional purpose tags (e.g., ["resume-prep"]).
    """
    source, read_options = ingestion_input("knowledge_ingest_source", "source", source)
    orchestrator = _get_orchestrator()
    result = await orchestrator.ingest_source(
        source,
        project_type=project_type,
        domain=domain,
        purpose=purpose,
        **read_options,
    )
    response = {
        "source": result.source,
        "source_type": result.source_type,
        "units_created": result.units_created,
        "unit_ids": result.unit_ids,
        "quality_flags": result.quality_flags,
        "error": result.error,
    }
    if result.tree_index_doc_id:
        response["tree_index_doc_id"] = result.tree_index_doc_id
    return response


@mcp.tool()
async def knowledge_ingest_batch(
    directory: str,
    project_type: str,
    domain: str = "auto",
    purpose: list[str] | None = None,
    extensions: list[str] | None = None,
) -> dict:
    """Batch-ingest all supported files from a directory.

    Repeating a reference batch with the same options can retry failed
    credential writes for its unchanged files. Check each source's quality
    flags for unresolved credential writes and refusals. A source result with
    an error may omit units that were already committed from its count and
    unit IDs. If a file's retry state could not be saved, no credential was
    written, and a repeat extracts the file again. A file whose revision
    cannot be verified reports failed credential writes without retrying.

    Args:
        directory: Path to directory containing files to ingest.
        project_type: Project classification for all ingested content.
        domain: Knowledge domain (default "auto").
        purpose: Optional purpose tags applied to all units.
        extensions: Optional filter — only process files with these extensions.
    """
    directory, read_options = ingestion_input("knowledge_ingest_batch", "directory", directory)
    orchestrator = _get_orchestrator()
    results = await orchestrator.ingest_batch(
        directory,
        project_type=project_type,
        domain=domain,
        purpose=purpose,
        extensions=extensions,
        **read_options,
    )
    return {
        "total_sources": len(results),
        "total_units": sum(r.units_created for r in results),
        "results": [
            {
                "source": r.source,
                "source_type": r.source_type,
                "units_created": r.units_created,
                "unit_ids": r.unit_ids,
                "quality_flags": r.quality_flags,
                "error": r.error,
            }
            for r in results
        ],
    }


def _open_regular_resume(path, flags):
    # Check the opened descriptor so a lookup/open race cannot block on a pipe.
    fd = os.open(path, flags | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("Resume input is not a regular file")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read_shared_resume_text(path):
    if not path.is_file():
        raise OSError("Resume input is not a regular file")
    with open(path, encoding="utf-8", errors="replace", opener=_open_regular_resume) as stream:
        return stream.read()


async def _resume_file_text(path, *, shared):
    if path.suffix.lower() == ".pdf":
        # PDF parsing is isolated in the existing time-limited worker pool.
        from genesis.knowledge.pdf_extract import extract_pdf_text

        if shared and not await asyncio.to_thread(path.is_file):
            raise OSError("Resume input is not a regular file")
        text, _sections, _pages = await extract_pdf_text(str(path))
        return text
    if shared:
        return await asyncio.to_thread(_read_shared_resume_text, path)
    return path.read_text(encoding="utf-8", errors="replace")


@mcp.tool()
async def resume_review(
    resume_source: str,
    job_description: str | None = None,
    knowledge_domains: list[str] | None = None,
) -> dict:
    """Two-pass resume review: native LLM analysis + knowledge-augmented critique.

    Pass 1 evaluates structure, clarity, impact, ATS compatibility.
    Pass 2 queries the knowledge base for professional context and
    domain knowledge to provide grounded, non-generic feedback.

    Args:
        resume_source: Path to resume file (PDF or text) or raw resume text.
        job_description: Optional job description text or URL for alignment scoring.
        knowledge_domains: Optional list of KB domains to query (default: all).
    """
    mode = resume_read_mode(resume_source)

    from genesis.knowledge.applications.resume_review import ResumeReviewer
    from genesis.knowledge.pdf_extract import PDFExtractionError
    from genesis.runtime._core import GenesisRuntime

    resume_text = resume_source
    source_path = Path(resume_source)
    try:
        if mode == RESUME_FILE or (mode == "shared-auto" and await asyncio.to_thread(source_path.exists)):
            resume_text = await _resume_file_text(source_path, shared=True)
    except PDFExtractionError as exc:
        return {"error": f"Resume PDF could not be parsed: {exc}"}
    except (OSError, RuntimeError, ValueError):
        return {"error": "Resume file could not be read"}

    rt = GenesisRuntime.instance()
    if rt._router is None:
        from genesis.routing.standalone import create_standalone_router

        create_standalone_router()
    if rt._router is None:
        return {"error": "Router not available — standalone bootstrap failed"}

    if mode == "ordinary" and source_path.exists():
        try:
            resume_text = await _resume_file_text(source_path, shared=False)
        except PDFExtractionError as exc:
            return {"error": f"Resume PDF could not be parsed: {exc}"}

    reviewer = ResumeReviewer(router=rt._router)
    result = await reviewer.review(
        resume_text,
        job_description=job_description,
        knowledge_domains=knowledge_domains,
    )

    return {
        "pass1_analysis": result.pass1_analysis,
        "pass2_augmented": result.pass2_augmented,
        "combined_output": result.combined_output,
        "knowledge_citations": result.knowledge_citations,
        "error": result.error,
    }
