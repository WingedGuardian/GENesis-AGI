"""Core memory tools: recall, store, extract, proactive, core_facts, stats, expand."""

from __future__ import annotations

import difflib
import logging
import re
from dataclasses import asdict
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from genesis.memory import graph_expansion
from genesis.memory.activation import compute_activation
from genesis.memory.graph import traverse as graph_traverse
from genesis.memory.graph_telemetry import begin_tally, end_tally
from genesis.memory.neighbour_labels import neighbour_labels
from genesis.memory.provenance import (
    ORIGIN_EXTERNAL_UNTRUSTED,
    RELAY_VOICE_SOURCE,
    is_external,
    is_proactive_noise,
    label_result_dicts,
    provenance_descriptor,
    wrap_external_recall,
)
from genesis.memory.query_embedding import RecallQuery, prepare_recall_query
from genesis.security import immunity_shadow

from ..memory import mcp
from ._scoring import DEFAULT_KB_FLOOR_RATIO, relative_kb_floor

if TYPE_CHECKING:
    from genesis.memory.external_recall import Screen
    from genesis.memory.retrieval import RecallDeadlines


def _memory_mod():
    import genesis.mcp.memory_mcp as memory_mod

    return memory_mod


logger = logging.getLogger(__name__)


def _increment_retrieved(qdrant, results) -> None:
    """Increment retrieved_count for results not tracked by HybridRetriever."""
    from genesis.env import memory_writebacks_off
    from genesis.qdrant import collections as qdrant_ops

    # Eval-harness seam: frozen-snapshot bench recalls must not mutate the
    # shared prod Qdrant's usage payloads. See env.memory_writebacks_off.
    if memory_writebacks_off():
        return

    for r in results:
        for coll in ("episodic_memory", "knowledge_base"):
            try:
                pts = qdrant.retrieve(coll, ids=[r.memory_id], with_payload=True)
                if pts:
                    old = (pts[0].payload or {}).get("retrieved_count", 0)
                    qdrant_ops.update_payload(
                        qdrant,
                        collection=coll,
                        point_id=r.memory_id,
                        payload={"retrieved_count": old + 1},
                    )
                    break
            except Exception:
                pass


@mcp.tool()
async def memory_recall(
    query: str,
    source: str | None = None,
    limit: int = 10,
    min_activation: float = 0.0,
    compact: bool = False,
    wing: str | None = None,
    room: str | None = None,
    life_domain: str | None = None,
    include_graph: bool = True,
    expand_query_terms: bool = True,
    mode: str = "auto",
    time_range: str | None = None,
    include_subsystem: bool | list[str] = False,
    only_subsystem: str | list[str] | None = None,
    rerank: bool = True,
    include_deprecated: bool = False,
    corrective: bool = True,
) -> list[dict]:
    """Hybrid search: Qdrant vectors + FTS5, RRF fusion, optional graph enrichment.

    Routing: ingested docs/APIs -> knowledge_recall; credentials/URLs ->
    reference_lookup; learned procedures -> procedure_recall.

    Args:
        source: 'episodic' | 'knowledge' | 'both' | None. Default 'both'
            (episodic + knowledge_base; low-score knowledge filtered).
        compact: If True, return previews only (memory_id, preview, score,
            wing, room, memory_class, source); fetch full content with
            memory_expand.
        wing: Filter to this structural domain — one of: autonomy, career,
            channels, dev_workflow, employment, general, infrastructure,
            integrations, learning, memory, research, routing. Enumerated
            because an unlisted value is refused.
        room: Filter to this topic within a wing.
        life_domain: "personal", "employment", or "genesis".
        include_graph: If False, skip graph traversal (~500ms faster).
        expand_query_terms: If True (default), broaden the FTS5 query via tag
            co-occurrence.
        mode: "auto" (default) = standard + drift fallback; "standard" =
            hybrid only; "drift" = drift retrieval directly, which ignores
            wing/room filters.
        time_range: Date range as "YYYY-MM-DD/YYYY-MM-DD"; boosts temporally
            matching memories. Temporal language is also auto-detected.
        include_subsystem: False (default) excludes automated-subsystem writes;
            True returns everything; a list (e.g. ["ego"]) adds the named
            subsystems to user content. Mutually exclusive with only_subsystem.
        only_subsystem: Return ONLY rows tagged with the named subsystem(s);
            user content excluded.
        rerank: If True (default), apply cross-encoder reranking (~300ms).
        include_deprecated: If True, include superseded memories (audit /
            history queries) and traverse them for ``graph_neighbors``. A
            superseded neighbour carries ``"hidden": true``; no such key means
            visible. Expired memories stay hidden either way. Default False.
    """
    import time as _time

    # Validate life_domain early to catch typos before expensive search
    if life_domain is not None:
        from genesis.memory.taxonomy import LIFE_DOMAINS

        if life_domain not in LIFE_DOMAINS:
            return [
                {"error": f"life_domain must be one of {sorted(LIFE_DOMAINS)}, got {life_domain!r}"}
            ]

    # Same treatment for `wing`, the sibling filter parameter. Both Qdrant
    # (`collections.py` applies wing as a hard `must` condition) and the FTS5
    # post-filter drop every row on an out-of-vocabulary value, so a typo
    # returns an empty list that reads as "no such memories exist" rather than
    # "no such wing". Validity comes from `_validate_wing` so there is ONE
    # definition of the vocabulary; only the failure SHAPE differs by
    # direction — the write path raises, this read path reports.
    if wing is not None:
        try:
            _validate_wing(wing)
        except ValueError as exc:
            note = ""
            if mode == "drift":
                # Drift mode discovers clusters dynamically and ignores
                # wing/room entirely, so this call would have succeeded before
                # the guard. Erroring is still right — the caller asked for a
                # filter that does not exist — but say why it was ignorable.
                note = " (note: drift mode ignores wing/room filters)"
            return [{"error": f"{exc}{note}"}]
        # Use the value we CHECKED, not the one we were handed. `_validate_wing`
        # tests `wing.strip()`, but every downstream consumer compares the raw
        # string verbatim — Qdrant as a `MatchValue` FieldCondition and the FTS5
        # path as a post-filter. Forwarding the unstripped value would let
        # `wing=" memory "` pass validation and still match zero rows, which is
        # precisely the silent-empty-result this guard exists to eliminate.
        # A blank/whitespace-only wing means "no filter", not "filter on empty".
        wing = wing.strip() or None

    # Same forwarding rule for `room`: downstream consumers (Qdrant
    # `MatchValue`, the FTS5 post-filter in `retrieval.py`) compare the raw
    # string verbatim, so a padded room would pass any check and still match
    # zero rows. A blank room means "no filter", not "filter on empty".
    if room is not None:
        room = room.strip() or None

    _t0 = _time.monotonic()
    memory_mod = _memory_mod()
    memory_mod._require_init()
    assert memory_mod._retriever is not None and memory_mod._db is not None

    # Default to searching both episodic and knowledge collections.
    # This ensures curated KB content surfaces alongside conversational
    # memory without requiring explicit source='both' on every call.
    # Internal callers (ego, reflection, extraction) use _retriever.recall()
    # directly and are unaffected by this MCP-layer default.
    if source is None:
        source = "both"

    pipeline_used = mode  # track which pipeline actually ran
    # One decision about what of the query may leave the box, shared by the
    # embedding, the reranker, the DRIFT fallback and corrective grading.
    recall_query = await prepare_recall_query(query, memory_mod._db)

    # Explicit time_range: query event calendar and merge IDs into results
    event_boost_ids: set[str] = set()
    if time_range:
        try:
            parts = time_range.split("/", 1)
            if len(parts) == 2:
                from genesis.db.crud import memory_events

                event_boost_ids = set(
                    await memory_events.get_memory_ids_in_range(
                        memory_mod._db,
                        parts[0],
                        parts[1],
                        limit=limit * 3,
                    )
                )
        except Exception:
            logger.warning("time_range event query failed", exc_info=True)

    # MEM-003: collect the recall_fired event id the retriever emits (standard /
    # auto_drift paths) so the single event is enriched below instead of a second
    # one being emitted. Drift mode calls drift_recall (no emit) → stays empty.
    recall_event_sink: list[str] = []

    if mode == "drift":
        # Direct DRIFT invocation — skip standard recall entirely
        from genesis.memory.drift import drift_recall

        results = await drift_recall(
            query,
            db=memory_mod._db,
            qdrant_client=memory_mod._qdrant,
            embedding_provider=memory_mod._retriever._embeddings,
            source=source,
            limit=limit,
            min_activation=min_activation,
            include_subsystem=include_subsystem,
            only_subsystem=only_subsystem,
            prepared=recall_query,
        )
        _increment_retrieved(memory_mod._qdrant, results)
    else:
        results = await memory_mod._retriever.recall(
            query,
            source=source,
            limit=limit,
            min_activation=min_activation,
            wing=wing,
            room=room,
            life_domain=life_domain,
            expand_query_terms=expand_query_terms,
            include_subsystem=include_subsystem,
            only_subsystem=only_subsystem,
            # Reranking is gated at this MCP tool boundary (config mode +
            # GENESIS_MEMORY_RERANK_OFF kill) so the switch never reaches the
            # hermetic LongMemEval harness or the internal runtime stack.
            rerank=rerank and graph_expansion.reranker_enabled(),
            include_deprecated=include_deprecated,
            event_id_sink=recall_event_sink,
            prepared=recall_query,
        )
        pipeline_used = "standard"

        # Drift fallback (mode="auto" only): when standard recall returns
        # sparse results, try drift retrieval automatically.
        if mode == "auto" and len(results) < min(3, limit) and limit >= 3 and not wing and not room:
            try:
                from genesis.memory.drift import drift_recall

                drift_results = await drift_recall(
                    query,
                    db=memory_mod._db,
                    qdrant_client=memory_mod._qdrant,
                    embedding_provider=memory_mod._retriever._embeddings,
                    source=source,
                    limit=limit,
                    min_activation=min_activation,
                    include_subsystem=include_subsystem,
                    only_subsystem=only_subsystem,
                    prepared=recall_query,
                )
                if len(drift_results) > len(results):
                    logger.info(
                        "drift_recall fallback: standard=%d → drift=%d results",
                        len(results),
                        len(drift_results),
                    )
                    results = drift_results
                    _increment_retrieved(memory_mod._qdrant, drift_results)
                    pipeline_used = "auto_drift"
            except Exception:
                logger.warning("drift_recall fallback failed", exc_info=True)

    # Boost event-calendar matches from explicit time_range.
    #
    # Ids this loop actually appended, for the enrichment visibility decision far
    # below. Declared outside the `if` so the predicate can read it unconditionally.
    boosted_ids: set[str] = set()
    if event_boost_ids:
        from genesis.db.crud import memory as memory_crud
        from genesis.memory.types import RetrievalResult

        result_ids = {r.memory_id for r in results}
        missing = event_boost_ids - result_ids
        for mid in list(missing)[:limit]:
            try:
                row = await memory_crud.get_by_id(memory_mod._db, mid)
                if row:
                    # Recorded at the PRODUCER, by identity. Enrichment below needs
                    # to know which rows came from this unfiltered read, and the
                    # obvious alternative — reading `source_pipeline == "event_calendar"`
                    # off the row later — keys a visibility decision on a PERSISTABLE
                    # string: `retrieval.py` reads that field straight out of the
                    # Qdrant payload, and "event_calendar" is already a blessed
                    # member of `provenance._FIRST_PARTY_PIPELINES`, so a future
                    # writer could store it on a row this loop never produced.
                    boosted_ids.add(mid)
                    results.append(
                        RetrievalResult(
                            memory_id=mid,
                            content=row.get("content", ""),
                            source=row.get("source_type", ""),
                            memory_type=row.get("collection", ""),
                            score=0.01,
                            vector_rank=None,
                            fts_rank=None,
                            activation_score=0.0,
                            payload=row,
                            source_pipeline="event_calendar",
                            collection=row.get("collection", "episodic_memory"),
                        )
                    )
            except Exception:
                logger.warning(
                    "Failed to fetch event-calendar memory %s",
                    mid,
                    exc_info=True,
                )

    # KB noise control: when searching both collections, apply a score floor
    # to knowledge_base results to suppress low-relevance bulk intelligence.
    # Episodic results are unfiltered. The floor is RELATIVE to the strongest
    # KB hit (audit MEM-004) — scale-invariant across reranker-on (positional)
    # and reranker-off (RRF) score scales, where the old absolute 0.15 floor
    # dropped most/all KB. Keyed on the authoritative ``collection``
    # discriminator (audit D12), not payload["scope"] — the latter is absent on
    # FTS5-only / pre-scope rows, so the old check silently let low-relevance KB
    # through that path.
    if source == "both":
        results = relative_kb_floor(
            results,
            ratio=DEFAULT_KB_FLOOR_RATIO,
            score_of=lambda r: r.score,
            is_kb=lambda r: is_external(r.collection),
        )

    # `room` is open-vocabulary (see `_known_rooms`), so it cannot be refused
    # up front the way `wing`/`life_domain` are: legitimate rooms exist
    # outside the static taxonomy. But passed straight through, a misspelled
    # room is a hard filter that matches nothing and reads as "no memories
    # stored". When the search (and the event boost above) came back empty
    # AND the room is not a known room for this wing, say so and teach the
    # known set, matching the wing/life_domain error shape. A KNOWN room
    # with no query hits falls through to the honest empty list: there the
    # filter matched stored memories, the query simply matched none of them.
    # Drift mode is excluded: it ignores wing/room entirely, so an empty
    # drift result was not caused by the room filter.
    if room is not None and not results and pipeline_used != "drift":
        known_rooms = await _known_rooms(memory_mod._db, wing)
        if room not in known_rooms:
            scope = f"known rooms for wing {wing!r}: " if wing else "known rooms: "
            suggestions = difflib.get_close_matches(room, known_rooms, n=3, cutoff=0.6)
            suggestion_text = f" Did you mean {', '.join(suggestions)}?" if suggestions else ""
            max_listed = 20
            if not known_rooms:
                known_text = "(none stored yet)"
            elif len(known_rooms) > max_listed:
                extra = len(known_rooms) - max_listed
                known_text = f"{', '.join(known_rooms[:max_listed])} (+{extra} more)"
            else:
                known_text = ", ".join(known_rooms)
            return [
                {
                    "error": (
                        f"unknown room {room!r}: no memories matched this room filter"
                        f"{f' in wing {wing!r}' if wing else ''}.{suggestion_text} "
                        f"{scope}{known_text}. "
                        "Check the spelling, or omit `room` to search every room."
                    )
                }
            ]

    # MCP-layer instrumentation: exactly ONE recall_fired per logical recall
    # (MEM-003). The standard / auto_drift paths already emitted one inside
    # recall() (its id is in recall_event_sink) — enrich THAT event in place with
    # the MCP-layer attribution (mode / pipeline_used) and the final post-filter
    # results. Drift mode emitted nothing (empty sink) → emit a fresh event here.
    recall_event_id: str | None = recall_event_sink[0] if recall_event_sink else None
    try:
        # J-9 quality metrics use the PRE-diversity-penalty score
        # (retrieval_score); ``score`` is the final ordering value with the
        # echo-cluster penalty applied — logging it understates penalized
        # results. Fall back to ``score`` for paths that don't populate
        # retrieval_score (0.0 == unset; real fused scores are always > 0).
        _top_scores = [r.retrieval_score or r.score for r in results[:5]]
        _memory_ids = [r.memory_id for r in results[:10]]
        _all_scores = [r.retrieval_score or r.score for r in results]
        _mean_score = round(sum(_all_scores) / len(_all_scores), 4) if _all_scores else None
        _latency_ms = round((_time.monotonic() - _t0) * 1000, 1)
        if recall_event_id is not None:
            from genesis.eval.j9_hooks import update_recall_metrics

            # Realign the retriever's event with the FINAL returned set — the KB
            # floor and any auto_drift fallback change result_count / ids / scores
            # after the inner emit. The MEM-005 entrenchment fields stay as the
            # retriever computed them (they need per-memory retrieved_count not
            # available here); on the rare auto_drift path they describe the
            # sparse standard pool — pipeline_used="auto_drift" flags those events.
            await update_recall_metrics(
                memory_mod._db,
                recall_event_id,
                mode=mode,
                pipeline_used=pipeline_used,
                result_count=len(results),
                top_scores=_top_scores,
                memory_ids=_memory_ids,
                mean_score=_mean_score,
                latency_ms=_latency_ms,
            )
        else:
            from genesis.eval.j9_hooks import emit_recall_fired

            recall_event_id = await emit_recall_fired(
                memory_mod._db,
                query=recall_query.outbound,
                query_withheld=recall_query.withheld,
                result_count=len(results),
                top_scores=_top_scores,
                memory_ids=_memory_ids,
                latency_ms=_latency_ms,
                source=source,
                mode=mode,
                pipeline_used=pipeline_used,
                mean_score=_mean_score,
            )
    except Exception:
        pass  # instrumentation must never break recall

    if compact:
        # Graph expansion (benchmark-proven +12.6pp): merge 1-hop linked
        # neighbors BEFORE the blockable count and preview loop below, so
        # neighbors are counted/recorded/previewed identically to organic
        # results. Shadow mode only emits metrics; live appends.
        results = await graph_expansion.maybe_expand(
            memory_mod._db,
            memory_mod._qdrant,
            results,
            surface="compact",
            recall_event_id=recall_event_id,
        )
        # WS-3 B1 gate 4 (injection): the compact branch returns external
        # previews and RETURNS before the full-path wrap/emit below — record
        # here too so compact recalls are not undercounted (observe-only).
        blockable = sum(
            1
            for r in results
            if immunity_shadow.item_is_blockable(
                collection=r.collection,
                source_pipeline=r.source_pipeline,
                origin_class=r.origin_class,
            )
        )
        await immunity_shadow.record_would_block(
            gate="injection",
            source_kind="recall_inject",
            source_ref="mcp/memory/core.py::memory_recall",
            process="server",
            blockable_count=blockable,
            db=memory_mod._db,
            detail={"path": "compact"},
        )
        return [
            {
                "memory_id": r.memory_id,
                "preview": r.content[:150].replace("\n", " "),
                "score": round(r.score, 3),
                "activation": round(r.activation_score, 3),
                "memory_class": r.memory_class,
                "wing": r.payload.get("wing", ""),
                "room": r.payload.get("room", ""),
                "source": r.source,
                "source_pipeline": r.source_pipeline or "",
                # Provenance (audit D12): first-party memory vs external-world KB,
                # so the model never treats ingested content as its own truth.
                # Honors STORED origin so an external episodic preview is not
                # labeled first-party.
                "provenance": provenance_descriptor(
                    collection=r.collection,
                    source_pipeline=r.source_pipeline,
                    source_doc=r.source,
                    origin_class=r.origin_class,
                    relay_voice_peer=r.relay_voice_peer,
                ),
                # Expanded neighbors are linkage-reached, not query-ranked —
                # flag them so callers can weigh (and memory_expand them).
                **({"via_graph": True} if r.payload.get("graph_expansion") else {}),
            }
            for r in results
        ]

    # Which visibility the ENRICHMENT may use, as opposed to which the caller
    # asked for. The two differ on the drift pipelines, and the rule this whole
    # change serves is that enrichment must agree with the search that actually
    # produced these results — not with the search the standard path would have
    # run. `drift_recall` takes no `include_deprecated` at all and hides
    # deprecated memories in BOTH its lanes (`search_ranked` filters in SQL;
    # `qdrant.search` defaults the flag False and adds `must_not deprecated`),
    # so honouring the caller here would put a deprecated id in
    # `graph_neighbors` that this recall's own `results` could never contain.
    # Same defect as the expired-memory one above, one pipeline over.
    #
    # `pipeline_used` is the RESOLVED pipeline, not the requested `mode`: the
    # auto path can silently swap sparse standard results for drift ones
    # (`pipeline_used = "auto_drift"`), and that swap has to move this flag with
    # it. Keying on `mode` would miss exactly that case.
    #
    # Teaching drift the flag instead would be the wider fix and a real
    # capability gain for audit recalls — filed separately rather than expanding
    # this change into another subsystem.
    #
    # PER RESULT, not per pipeline, because `pipeline_used` does not describe
    # every row in `results`. The event-calendar boost above appends rows through
    # `memory_crud.get_by_id`, whose query is `WHERE f.memory_id = ?` with NO
    # visibility clause at all — so those rows were produced by a read that
    # filtered NOTHING, and the rule this change serves ("enrichment agrees with
    # the search that actually produced this result") therefore says to honour the
    # caller for them even in drift mode. A pipeline-wide flag stripped their
    # neighbours instead, which is the same defect as the drift leak it fixed,
    # pointing the other way: over-hiding rather than over-showing.
    #
    # THE TWO RULES, RECONCILED, because stated loosely they contradict each other
    # and give opposite answers here. "Enrichment must not surface what the search
    # beside it hides" is the PR's rule and it is about the SEARCH THAT PRODUCED THE
    # ROW, never about the call's nominal pipeline. Read that way both cases fall
    # out of one principle rather than needing a precedence order:
    #   * a drift row was produced by a search that filters deprecated, so its
    #     neighbours stay hidden even when the caller asked otherwise;
    #   * a boosted row was produced by a read that filters NOTHING, so there is no
    #     hiding for enrichment to contradict and the caller's choice governs.
    # The drift comment above is the first clause of this, not a competing rule.
    #
    # Keyed on IDENTITY (`boosted_ids`, recorded at the producer) rather than on the
    # row's `source_pipeline`, which is persistable — see the note at the boost.
    def _traversal_allows_deprecated(result) -> bool:
        if not include_deprecated:
            return False
        if pipeline_used == "standard":
            return True
        return result.memory_id in boosted_ids

    enriched = []
    graph_budget_ms = 500.0
    graph_elapsed_ms = 0.0
    # One telemetry row for every traversal this recall makes (FalkorDB cutover
    # counter, memory/graph_telemetry.py). Closed in `finally` so an error or a
    # cancelled request still writes the outcomes it collected: a fallback
    # dropped here would read as a clean day.
    graph_tally = begin_tally("recall")
    try:
        for r in results:
            d = asdict(r)
            if include_graph and graph_elapsed_ms < graph_budget_ms:
                try:
                    traversal = await graph_traverse(
                        memory_mod._db,
                        r.memory_id,
                        max_depth=2,
                        min_strength=0.3,
                        # The caller's choice, honoured rather than overridden
                        # (issue #1896). Without this the search above returns the
                        # deprecated memory the caller explicitly asked for and the
                        # enrichment here silently drops all of its neighbours,
                        # because every backend re-applies the predicate the caller
                        # just opted out of. DEPRECATION ONLY: an expired memory is
                        # not reached AS A NEIGHBOUR at any value of this flag — the
                        # traversal predicate keeps its expiry limb unconditional.
                        # That is narrower than "results never contain an expired
                        # memory", which is FALSE today and is not this change's to
                        # fix: the event-calendar boost above hydrates ids through two
                        # reads that filter neither limb, so a `time_range` recall can
                        # hand back an expired ROOT whose neighbours are then traversed
                        # from here. Issue #2392, which also has to decide whether that
                        # exemption is intended before it can be closed.
                        # `search_ranked`
                        # applies its `invalid_at` clause unconditionally
                        # (db/crud/memory.py:207) and gates only the `deprecated`
                        # one (:212), so widening here would hand the model a
                        # neighbour id its own results array could never contain.
                        # An earlier version of this code did exactly that.
                        #
                        # Not the raw parameter — see `_traversal_allows_deprecated`
                        # above, which withholds it on the drift pipelines except for
                        # rows the calendar boost produced through an unfiltered read.
                        include_deprecated=_traversal_allows_deprecated(r),
                    )
                    graph_elapsed_ms += traversal.query_ms
                    if traversal.nodes:
                        d["graph_neighbors"] = [
                            {
                                "memory_id": n.memory_id,
                                "link_type": n.link_type,
                                "depth": n.depth,
                                "strength": n.strength,
                                "relation": _relation(n.link_type, n.depth),
                                # A `hidden` key may be added below, after the loop —
                                # see `_label_hidden_neighbours`. Labelling is one
                                # scoped query over the ids actually collected, so it
                                # cannot be done from inside this comprehension.
                            }
                            for n in traversal.nodes[:5]
                        ]
                except Exception:
                    logger.warning(
                        "Graph enrichment failed for %s",
                        r.memory_id,
                        exc_info=True,
                    )
            enriched.append(d)
    finally:
        await end_tally(graph_tally, memory_mod._db)

    # Label the hidden neighbours in ONE scoped pass, after the loop. A False
    # return means visibility could not be determined, so the "no `hidden` key
    # means visible" contract does not hold for this response and the caller is
    # told rather than left to assume the safe-sounding reading.
    if not await _label_hidden_neighbours(
        memory_mod._db, enriched, include_deprecated=include_deprecated
    ):
        _mark_visibility_unknown(enriched)
    await _label_neighbours(
        memory_mod._db, memory_mod._qdrant, enriched, include_hidden=include_deprecated
    )

    # Selective corrective retrieval (CRAG) — high-stakes explicit recall path.
    # Default ON; gated + fail-fast so a confident/healthy recall is untouched.
    # NOTE: only the full (non-compact) path runs corrective — the compact branch
    # above returns truncated previews with no gradeable content; those callers
    # expand later via memory_expand. (compact-corrective: deferred follow-up.)
    if corrective:
        from genesis.memory.corrective import maybe_correct_recall

        enriched = await maybe_correct_recall(
            query=query,
            results=enriched,
            retriever=memory_mod._retriever,
            db=memory_mod._db,
            path="memory",
            pipeline_used=pipeline_used,
            recall_event_id=recall_event_id,
            prepared=recall_query,
        )
    # Graph expansion (benchmark-proven +12.6pp): merge 1-hop linked neighbors
    # of the recalled top-K — seeded from the retriever's results exactly like
    # the LongMemEval graph arm. AFTER CRAG (additive: CRAG dedups/trims to
    # limit and would evict neighbors) and BEFORE the label/wrap/count loops
    # below, so neighbors get the identical provenance labeling + injection
    # defenses with zero loop changes. Shadow mode only emits metrics.
    try:
        _expanded = await graph_expansion.maybe_expand(
            memory_mod._db,
            memory_mod._qdrant,
            results,
            surface="full",
            recall_event_id=recall_event_id,
        )
        _existing_ids = {d.get("memory_id") for d in enriched if isinstance(d, dict)}
        enriched.extend(
            asdict(n) | {"via_graph": True}
            for n in _expanded[len(results) :]
            if n.memory_id not in _existing_ids  # CRAG may have re-added one
        )
    except Exception:
        logger.warning("graph expansion merge failed — recall unaffected", exc_info=True)
    # Provenance pass (audit D12): label original + any CRAG-augmented items as
    # first-party vs external-world. Runs regardless of `corrective` so the
    # output contract is uniform.
    label_result_dicts(enriched, default_collection="episodic_memory")
    # Injection defense (PR2): structurally delimit external-world content so
    # the model treats it as data, not first-party instructions. Wrap keys on
    # STORED origin first (an episodic item whose stored origin_class is
    # external_untrusted must be wrapped too — collection alone misses it),
    # falling back to the post-label collection so CRAG web-fallback items
    # stay covered. The wrap is the compensating control on this explicit
    # surface in every mode, enforce included.
    blockable = 0
    for d in enriched:
        if not isinstance(d, dict):
            continue
        _blockable = immunity_shadow.item_is_blockable(
            collection=d.get("collection"),
            source_pipeline=d.get("source_pipeline"),
            origin_class=d.get("origin_class"),
        )
        if _blockable or is_external(d.get("collection")):
            d["content"] = wrap_external_recall(
                d.get("content", ""),
                source_pipeline=d.get("source_pipeline"),
            )
        if _blockable:
            blockable += 1
    # WS-3 B1 gate 4 (injection): shadow-record that external content reached
    # this action-capable prompt (observe-only — the item still reaches the model).
    await immunity_shadow.record_would_block(
        gate="injection",
        source_kind="recall_inject",
        source_ref="mcp/memory/core.py::memory_recall",
        process="server",
        blockable_count=blockable,
        db=memory_mod._db,
    )
    return enriched


async def _label_hidden_neighbours(db, results: list[dict], *, include_deprecated: bool) -> bool:
    """Mark neighbours that normal recall hides. Returns whether it could check.

    Annotates in place: a neighbour the predicate hides gains ``"hidden": True``,
    and the key is ABSENT on a visible one — so its absence is information, which
    is why the return value matters. ``False`` means the check could not run, and
    the caller must not let absence be read as "visible" for that response.

    Exists because un-hiding neighbours without LABELLING them hands a caller
    superseded ids indistinguishable from live ones, and the documented next step
    is to expand them. MEASURED on the live graph at these tools' parameters:
    11,032 of 73,823 visible memories with out-edges (14.9%) gain at least one
    hidden neighbour at depth 1 ALONE — a common case, not an edge one.

    SCOPED to the ids actually present, and run ONCE after the results are built
    rather than per neighbour or per call. MEASURED on a live install: the
    unscoped predicate is a full `SCAN memory_metadata` over 97,971 rows at
    33.8ms, while the scoped `IN (…)` uses the autoindex at 0.100ms — 338x
    cheaper for the same answer. Running it after the loop also means a call that
    returns no results performs no query at all, which matters because
    ``memory_expand`` defaults this flag ON and would otherwise pay a full scan
    on every id that resolves to nothing.

    No query when ``include_deprecated`` is False: the traversal applied the
    predicate, so no hidden neighbour can be present. Skipping is correctness as
    well as thrift — the query would be guaranteed-empty on the hot path.

    The predicate here stays the WIDE one (``invalid_memory_ids_among``, both
    hiding reasons) even though traversal now only ever surfaces a DEPRECATED
    neighbour. Deliberate: the two reads are not in one transaction, so a
    neighbour can expire between the traversal and this label, and marking that
    one hidden is right. A narrow label predicate would instead report it as
    visible — the one direction a fail must not go.

    FAIL-OPEN, but LOUDLY. A label is an enrichment and must not cost the caller
    their neighbours; returning "nothing is hidden" on a call that could not look
    would instead assert the opposite of the truth, which on this install would
    mislabel 4,276 ids as live in a payload whose next step is to trust them.
    """
    if not include_deprecated:
        return True
    candidates = {
        n["memory_id"]
        for r in results
        for n in r.get("graph_neighbors") or ()
        if n.get("memory_id")
    }
    if not candidates:
        return True
    try:
        from genesis.memory.graphstore import invalid_memory_ids_among

        hidden = await invalid_memory_ids_among(db, candidates)
    except Exception:
        # WARNING, not debug: the caller explicitly asked to see hidden
        # memories, so failing to tell them apart is a failure of the thing they
        # asked for — not a background detail, and not something to hide behind
        # a log level that is off in production.
        logger.warning(
            "hidden-neighbour labelling failed — neighbours are returned "
            "UNLABELLED and their visibility is unknown",
            exc_info=True,
        )
        return False
    for r in results:
        for n in r.get("graph_neighbors") or ():
            if n.get("memory_id") in hidden:
                n["hidden"] = True
    return True


_SIMILAR_LINKS = frozenset({"supports", "extends"})


def _relation(link_type: str | None, depth: int) -> str:
    """A plain word for how a neighbour relates to the memory it hangs off.

    ``supports`` and ``extends`` are both written from one similarity score
    (``linker.py``), so they read as ``similar``; an untyped edge (the FalkorDB
    projection carries none) reads as ``linked``; a typed edge keeps its type.
    At depth 2 the type is that of the path's last edge (the one into the
    neighbour), not of an edge at the root, so it is shown as ``via <relation>``.
    """
    if link_type in _SIMILAR_LINKS:
        relation = "similar"
    elif link_type:
        relation = link_type.replace("_", " ")
    else:
        relation = "linked"
    return f"via {relation}" if depth >= 2 else relation


def _expanding_identity() -> tuple[str | None, int | None, str | None]:
    """(launch-time Claude Code session id, nearest ``claude`` ancestor pid, its start).

    The id alone cannot name the conversation: a stdio child's
    ``CLAUDE_CODE_SESSION_ID`` is a launch-time snapshot that a conversation
    reset leaves stale, and the newest ``cc_sessions`` row for the process can
    belong to a background agent of the same process rather than the
    conversation the hook traces. ``cc_sessions`` maps each traced conversation
    to its pid, so the followed-link read can join on the process; the start
    time tells a reused pid apart. Attribution is then per process: every
    conversation and agent of one Claude Code process counts together. Never
    raises.
    """
    from genesis.caller_context import caller_context

    snapshot = caller_context().transcript_id or None
    try:
        import os

        from genesis.util.proc_io import claude_ancestor, read_proc_start_iso

        pid = claude_ancestor(os.getpid())
        return snapshot, pid, (read_proc_start_iso(pid) if pid else None)
    except Exception:
        return snapshot, None, None


async def _label_neighbours(db, qdrant, results: list[dict], *, include_hidden: bool) -> None:
    """Give each neighbour a short ``label`` of its own text, in ONE pass.

    Runs after the loop, like ``_label_hidden_neighbours``. ``include_hidden``
    is the caller's visibility choice: without it a hidden neighbour gets no
    label. A neighbour that may not be shown (credential entry, external or
    unknown origin, garbage, missing) simply has no ``label`` key; if a read that
    keeps text out fails, no neighbour in the response gets one
    (``memory.neighbour_labels``). Never raises: labels are an enrichment.
    """
    ids = [n.get("memory_id") for r in results for n in r.get("graph_neighbors") or ()]
    if not ids or qdrant is None:
        return
    try:
        labels = await neighbour_labels(
            db, qdrant, ids, include_hidden=include_hidden, max_words=12
        )
    except Exception:
        logger.warning("neighbour labelling failed; neighbours returned unlabelled", exc_info=True)
        return
    for r in results:
        for n in r.get("graph_neighbors") or ():
            label = (labels or {}).get(n.get("memory_id"))
            if label:
                n["label"] = label


def _mark_visibility_unknown(results: list[dict]) -> None:
    """Withdraw the absence-means-visible contract for this response.

    Only reached when labelling could not run. Without it the caller cannot
    distinguish "these neighbours are all live" from "nobody checked", and the
    first reading is the dangerous one.
    """
    for d in results:
        if d.get("graph_neighbors"):
            d["graph_neighbors_visibility"] = "unknown"


_UUID_LEN = 36
# Hex (with optional dashes) 4–35 chars — a partial memory UUID. Anything
# else (full UUIDs, non-hex ids) bypasses prefix resolution untouched.
_ID_PREFIX_RE = re.compile(r"^[0-9a-f][0-9a-f-]{3,34}$")


async def _resolve_id_prefixes(
    db,
    memory_ids: list[str],
) -> tuple[list[str], list[str]]:
    """Resolve short hex handles to full memory UUIDs via memory_metadata.

    The proactive memory hook surfaces memories as ``id:<8-char-prefix>``
    handles and documents memory_expand as the expansion path, so those
    handles must resolve here. Unknown prefixes pass through unchanged (they
    surface in ``not_found``); ambiguous prefixes are never guessed; DB
    errors fail open (identical behavior to no resolver).

    Returns ``(resolved_ids, ambiguous_handles)``.
    """
    resolved: list[str] = []
    ambiguous: list[str] = []
    for raw in memory_ids:
        mid = raw.strip().lower().removeprefix("id:")
        if len(mid) >= _UUID_LEN or not _ID_PREFIX_RE.match(mid):
            resolved.append(mid)
            continue
        try:
            from genesis.db.crud.memory import match_id_prefix

            matches = await match_id_prefix(db, mid, limit=2)
        except Exception:
            logger.debug("prefix resolution failed for %r", raw, exc_info=True)
            resolved.append(mid)
            continue
        if len(matches) == 1:
            resolved.append(matches[0])
        elif matches:
            ambiguous.append(raw)
        else:
            resolved.append(mid)
    return resolved, ambiguous


@mcp.tool()
async def memory_expand(
    memory_ids: list[str],
    include_deprecated: bool = True,
) -> list[dict]:
    """Fetch full content + graph neighbors for specific memory IDs.

    Use after a compact memory_recall to selectively expand interesting results.
    Accepts full UUIDs or the proactive hook's short handles (``id:xxxxxxxx``
    or bare 8-char hex prefixes). Returns full RetrievalResult data with graph
    enrichment for each ID found; unresolved or ambiguous handles are reported
    in a trailing ``{"not_found": [...], "ambiguous": [...]}`` entry instead
    of being silently dropped. Each neighbour has a plain ``relation`` and, when
    its text may be shown, a short ``label``.

    Args:
        memory_ids: Full UUIDs or short ``id:`` handles to expand.
        include_deprecated: Include graph neighbours that normal recall hides as
            SUPERSEDED. Defaults to **True** here, unlike ``memory_recall``,
            because this tool already returns the named memory whatever its
            state. Each such neighbour is flagged ``"hidden": true``; the key is
            absent on visible ones. Expired memories stay hidden either way, so
            an expired id expands with no ``graph_neighbors``.
    """
    # WHY the default differs from `memory_recall` (issue #1896, owner decision
    # 2026-09-24) — kept as a COMMENT, not in the docstring: FastMCP publishes a
    # tool's docstring as its model-facing description, billed on every session's
    # handshake, so reviewer-facing rationale there is a permanent token cost.
    #
    # This function retrieves by id straight from Qdrant and applies no
    # visibility predicate to the memory ITSELF, so it already returns a
    # deprecated memory when one is named. Defaulting the neighbours to hidden
    # made the tool asymmetric with itself — handing back the memory while
    # suppressing its edges is the #1896 symptom left in place as a default.
    #
    # Who it bites decided it: the proactive hook emits `→ id:xxx` hint
    # handles and this tool is the documented expansion path, so a caller
    # following that hint has no signal the handle is deprecated, no reason to
    # set a flag, and no way to tell "hidden neighbours" from "no neighbours".
    #
    # The flag is per-CALL, not per-root, so it also un-hides neighbours of
    # VISIBLE memories — MEASURED: 11,032 of 73,823 visible memories with
    # out-edges (14.9%) gain one at depth 1 alone. That is why each hidden
    # neighbour carries a `hidden` label rather than arriving unmarked.
    memory_mod = _memory_mod()
    memory_mod._require_init()
    assert memory_mod._qdrant is not None and memory_mod._db is not None

    memory_ids, ambiguous = await _resolve_id_prefixes(memory_mod._db, memory_ids)

    # Batch retrieve from all collections (episodic_memory + knowledge_base).
    # Track which collection each point came from — it's the authoritative
    # first-party/external discriminator (audit D12) and is otherwise lost once
    # the per-collection results are flattened into one list.
    points: list = []
    point_collection: dict[str, str] = {}
    for coll in ("episodic_memory", "knowledge_base"):
        try:
            got = memory_mod._qdrant.retrieve(
                collection_name=coll,
                ids=memory_ids,
                with_payload=True,
            )
            for p in got:
                point_collection[str(p.id)] = coll
            points.extend(got)
        except Exception:
            logger.warning("Qdrant retrieve from %s failed", coll, exc_info=True)

    if not points:
        trailer: dict = {"not_found": memory_ids}
        if ambiguous:
            trailer["ambiguous"] = ambiguous
        return [trailer]

    found_ids = {str(p.id) for p in points}
    not_found = [mid for mid in memory_ids if mid not in found_ids]

    # J-9 eval: implicit relevance signal — expanded memories are "used"
    if found_ids:
        try:
            from genesis.eval.j9_hooks import emit_recall_used

            # Who expanded, so the expand joins the hook hints that same Claude
            # Code process was shown (see `_expanding_identity`). None outside
            # Claude Code.
            session_id, claude_pid, claude_started = _expanding_identity()
            await emit_recall_used(
                memory_mod._db,
                memory_ids=list(found_ids),
                source="memory_expand",
                session_id=session_id,
                claude_pid=claude_pid,
                claude_started=claude_started,
            )
        except Exception:
            logger.debug("eval: recall_used emit failed", exc_info=True)

    # Stored-origin enrichment (same stale-payload case as memory_core_facts):
    # expand bypasses HybridRetriever, so a point whose Qdrant payload predates
    # the origin_class backfill would wrap/label/count from None — recover the
    # SQLite value first. Best-effort (fail-open, gate posture).
    _no_origin = [str(p.id) for p in points if (p.payload or {}).get("origin_class") is None]
    _origin_fill: dict[str, str | None] = {}
    attribution: dict[str, tuple[str, str]] = {}
    from genesis.db.crud import memory as memory_crud

    try:
        attribution = await memory_crud.relay_voice_by_ids(
            memory_mod._db, [str(p.id) for p in points]
        )
    except Exception:
        logger.debug("memory_expand relay voice attribution failed", exc_info=True)
    if _no_origin:
        try:
            _origin_fill = await memory_crud.origin_class_by_ids(memory_mod._db, _no_origin)
        except Exception:
            logger.debug("memory_expand origin enrichment failed", exc_info=True)

    results = []
    blockable = 0
    graph_tally = begin_tally("expand")  # one telemetry row; see memory_recall
    try:
        for point in points:
            mid = str(point.id)
            payload = dict(point.payload or {})
            relay_voice_peer = None
            if mid in attribution:
                receipt_id, relay_voice_peer = attribution[mid]
                payload.update(
                    origin_class=ORIGIN_EXTERNAL_UNTRUSTED,
                    source_pipeline=RELAY_VOICE_SOURCE,
                    source_session_id=receipt_id,
                )
            if payload.get("origin_class") is None and _origin_fill.get(mid):
                payload["origin_class"] = _origin_fill[mid]
            _collection = point_collection.get(mid, "episodic_memory")

            d = {
                "memory_id": mid,
                "content": payload.get("content", ""),
                "source": payload.get("source", ""),
                "memory_type": payload.get("memory_type", "episodic"),
                "memory_class": payload.get("memory_class", "fact"),
                "wing": payload.get("wing", ""),
                "room": payload.get("room", ""),
                "confidence": payload.get("confidence"),
                "tags": payload.get("tags", []),
                "source_pipeline": payload.get("source_pipeline", ""),
                "source_session_id": payload.get("source_session_id"),
                "created_at": payload.get("created_at"),
                # Provenance (audit D12): first-party memory vs external-world KB,
                # honoring STORED origin so external episodic rows don't read as
                # first-party.
                "collection": _collection,
                "origin_class": payload.get("origin_class"),
                "provenance": provenance_descriptor(
                    collection=_collection,
                    source_pipeline=payload.get("source_pipeline"),
                    source_doc=payload.get("source"),
                    origin_class=payload.get("origin_class"),
                    relay_voice_peer=relay_voice_peer,
                ),
            }

            # Injection defense (PR2): wrap full external-world content pulled into
            # context after a compact recall (the real full-payload surface). Keys
            # on STORED origin first — collection alone misses external episodic.
            _blockable = immunity_shadow.item_is_blockable(
                collection=_collection,
                source_pipeline=payload.get("source_pipeline"),
                origin_class=payload.get("origin_class"),
            )
            if _blockable or is_external(_collection):
                d["content"] = wrap_external_recall(
                    d["content"],
                    source_pipeline=payload.get("source_pipeline"),
                )
            if _blockable:
                blockable += 1

            # Graph enrichment
            try:
                traversal = await graph_traverse(
                    memory_mod._db,
                    mid,
                    max_depth=2,
                    min_strength=0.3,
                    include_deprecated=include_deprecated,
                )
                if traversal.nodes:
                    d["graph_neighbors"] = [
                        {
                            "memory_id": n.memory_id,
                            "link_type": n.link_type,
                            "depth": n.depth,
                            "strength": n.strength,
                            "relation": _relation(n.link_type, n.depth),
                            # A `hidden` key may be added after the loop — see
                            # `_label_hidden_neighbours`. This tool defaults the flag
                            # ON, so the label is the ordinary case here rather than
                            # the exception.
                        }
                        for n in traversal.nodes[:5]
                    ]
            except Exception:
                logger.warning("Graph enrichment failed for %s", mid, exc_info=True)

            results.append(d)
    finally:
        await end_tally(graph_tally, memory_mod._db)

    # After the loop AND strictly after the not-found early return above, so an
    # expand whose ids resolve to nothing performs no visibility query at all.
    # This tool defaults the flag ON, so the previous hoisted placement paid a
    # full table scan on every miss.
    if not await _label_hidden_neighbours(
        memory_mod._db, results, include_deprecated=include_deprecated
    ):
        _mark_visibility_unknown(results)
    await _label_neighbours(
        memory_mod._db, memory_mod._qdrant, results, include_hidden=include_deprecated
    )

    # WS-3 B1 gate 4 (injection): shadow-record external content reaching this
    # expand prompt (observe-only). memory_mod._db is asserted non-None above.
    await immunity_shadow.record_would_block(
        gate="injection",
        source_kind="recall_inject",
        source_ref="mcp/memory/core.py::memory_expand",
        process="server",
        blockable_count=blockable,
        db=memory_mod._db,
    )

    if not_found or ambiguous:
        trailer = {"not_found": not_found}
        if ambiguous:
            trailer["ambiguous"] = ambiguous
        results.append(trailer)

    return results


async def _known_rooms(db, wing: str | None) -> list[str]:
    """Rooms that exist for `wing` (or overall when `wing` is None).

    The union of two sources, data first:

    * DISTINCT ``room`` values in ``memory_metadata`` for the wing. Rooms
      are open-vocabulary (for example, ego prompts use ``room="ego"``
      outside the static taxonomy), so the stored set, not the taxonomy
      alone, is what a caller can actually match. This is also what makes
      the lookup the arbiter in ``memory_recall``: a room present here is
      known however it got there.
    * The static ``ROOMS`` taxonomy for the wing. A freshly classified room
      is always in it, and on an install whose metadata query fails the
      caller still gets a teachable list instead of no answer. Best-effort
      throughout: any DB error degrades to the taxonomy alone.
    """
    from genesis.memory.taxonomy import ROOMS

    known: list[str] = []
    seen: set[str] = set()

    def _add(value: object) -> None:
        if isinstance(value, str) and value and value not in seen:
            seen.add(value)
            known.append(value)

    try:
        if wing:
            rows = await db.execute_fetchall(
                "SELECT DISTINCT room FROM memory_metadata "
                "WHERE wing = ? AND room IS NOT NULL AND room != '' ORDER BY room",
                (wing,),
            )
        else:
            rows = await db.execute_fetchall(
                "SELECT DISTINCT room FROM memory_metadata "
                "WHERE room IS NOT NULL AND room != '' ORDER BY room",
                (),
            )
        for row in rows or []:
            _add(row[0])
    except Exception:
        logger.debug("known-rooms lookup failed; falling back to the taxonomy", exc_info=True)

    if wing:
        for taxonomy_room in ROOMS.get(wing, []):
            _add(taxonomy_room)
    else:
        for wing_rooms in ROOMS.values():
            for taxonomy_room in wing_rooms:
                _add(taxonomy_room)
    return known


def _validate_wing(wing: str | None) -> None:
    """Reject an out-of-vocabulary wing at the AGENT-FACING boundary.

    Every MCP tool that accepts a `wing` must call this — all three of
    `memory_recall`, `memory_store` and `memory_synthesize` do. A caller that
    can be told the valid set should be told it: a silent coercion here teaches
    nothing, and this parameter has been reported as "not exposed" by an agent
    that never tried it. `MemoryStore.store()` coerces instead — see the
    comment there for why the two tiers differ.

    One definition of validity, two failure SHAPES, chosen by direction. The
    WRITE tools let this ValueError propagate: a rejected write must not look
    like a completed one. The READ tool (`memory_recall`) catches it and
    returns `[{"error": ...}]`, matching how its sibling `life_domain` filter
    already reports a bad value in the same function. Raising there would be
    the louder choice but not the better one — recall returns a list, and an
    exception is a harsher failure mode than the empty-looking list it exists
    to explain.

    Guarding one tool and not its sibling just moves the door: all three
    agent-facing tools write or filter on the same `memory_metadata.wing`
    column, and `classify_life_domain()` returns "personal" for an unknown
    wing, so one bad value corrupts a DERIVED field too. That holds regardless
    of how many bad rows exist at any moment.

    An earlier revision justified this with a row count ("18 of ~81k rows …,
    17 of those 18 have `dream_cycle_run_id IS NULL`, so they came through
    THIS boundary"). Retracted, not merely restated: re-measured 2026-09-03,
    no wing-bearing table holds ANY out-of-vocabulary row, no store is ~81k,
    and `dream_cycle_run_id` is NULL for every row in `memory_metadata` — so
    that column discriminates nothing and the provenance inference never
    followed from it, whatever the counts had been. The mechanism argument
    above needs no corpus, which is why it replaces rather than supplements
    the number.
    """
    if wing is None or not wing.strip():
        return
    from genesis.memory.taxonomy import WINGS

    if wing.strip() not in WINGS:
        raise ValueError(
            f"invalid wing {wing!r}; expected one of {sorted(WINGS)}. "
            "Omit `wing` to let it be classified automatically."
        )


@mcp.tool(task=False)
async def memory_store(
    content: str,
    source: str,
    memory_type: str = "episodic",
    tags: list[str] | None = None,
    confidence: float = 0.5,
    memory_class: str | None = None,
    wing: str | None = None,
    room: str | None = None,
    collection: str | None = None,
    supersedes: str | None = None,
) -> str | dict:
    """Store memory; return an id, or a supersession report when requested.

    Args:
        memory_class: Optional classification — "rule", "fact", or "reference".
            Auto-classified from content if not provided.
        wing: Structural domain (auto-classified if not provided).
        room: Topic within the wing (auto-classified if not provided).
        collection: Explicit Qdrant collection override. Bypasses the default
            collection routing when provided (e.g. "knowledge_base").
        supersedes: Memory ID that this new memory replaces. The old memory
            is deprecated and linked to the correction. Returns memory_id,
            superseded, and full old_id/new_id; incomplete supersession includes
            the exact memory_supersede repair call. Blank input is no request.
    """
    memory_mod = _memory_mod()
    memory_mod._require_init()
    assert memory_mod._store is not None
    _validate_wing(wing)
    # WS-3: dispatched sessions carry a session-level origin via env
    # (GENESIS_SESSION_ORIGIN, stamped by CCInvoker). Forward it so an
    # external-influenced session's writes stop landing first_party via the
    # "conversation" pipeline. None (foreground/unset) → pipeline-derived.
    from genesis.memory.provenance import session_origin_from_env

    outcome = {"superseded": False} if supersedes and supersedes.strip() else None
    memory_id = await memory_mod._store.store(
        content,
        source,
        memory_type=memory_type,
        tags=tags,
        confidence=confidence,
        memory_class=memory_class,
        source_pipeline="conversation",
        origin_class=session_origin_from_env(),
        wing=wing,
        room=room,
        collection=collection,
        supersedes=supersedes,
        **({"supersede_outcome": outcome} if outcome is not None else {}),
    )
    if outcome is None:
        return memory_id
    report = {"memory_id": memory_id, **outcome}
    if not outcome["superseded"]:
        report["repair"] = (
            f"memory_supersede(old_id={outcome['old_id']!r}, new_id={outcome['new_id']!r})"
        )
    return report


@mcp.tool()
async def memory_supersede(old_id: str, new_id: str) -> dict:
    """Deprecate a memory, recording another memory as its correction.

    The supersede on its own, when the correction is ALREADY stored. Use it
    when you are linking two memories that both already exist, or whenever you
    know both ids up front — it is the direct way to say "this one replaces
    that one".

    Also use the full ids reported when ``memory_store(supersedes=...)`` saves
    the correction but reports superseded=False. This repairs the remaining
    supersession work without storing another memory.

    Both arguments accept the same short ``id:<8-char>`` handles the proactive
    hook prints and ``memory_expand`` accepts; an ambiguous handle is never
    guessed.

    Nothing is written unless every check passes, so a REJECTION costs
    nothing and is safe to retry once you have corrected the ids. It raises
    rather than returning a verdict, because there is no stored content whose
    fate you would have to interpret alongside the error — that asymmetry is
    exactly why this exists as its own tool.

    Rejected, with nothing changed:
      * either id naming no memory, or a prefix naming several
      * ``old_id == new_id`` — a memory cannot replace itself
      * a ``new_id`` that is itself deprecated OR already temporally invalid
        (past ``invalid_at``) — normal recall filters both out, so the
        correction would be unreachable while the target went away

    One failure is NOT a rejection: ``SupersedeIncomplete`` means the SQLite
    deprecation committed but a mirror (the Qdrant payload or the
    ``succeeded_by`` link) did not. Retry with the FULL ids the error carries
    (a short handle may re-resolve elsewhere): every step is idempotent, and
    the retry finishes the vector/graph half. It is not "nothing happened":
    the old memory is already deprecated for keyword recall.

    Args:
        old_id: The memory being corrected. Marked deprecated.
        new_id: The memory that replaces it. Must exist and be live.
    """
    memory_mod = _memory_mod()
    memory_mod._require_init()
    assert memory_mod._store is not None

    await memory_mod._store.supersede(old_id, new_id)
    return {"superseded": True, "old_id": old_id, "new_id": new_id}


@mcp.tool()
async def memory_extract(
    extractions: list[dict],
) -> list[str]:
    """Store fact/decision/entity extractions. Returns list of IDs."""
    memory_mod = _memory_mod()
    memory_mod._require_init()
    assert memory_mod._store is not None
    # WS-3: same session-origin forwarding as memory_store (see there).
    from genesis.memory.provenance import session_origin_from_env

    _origin = session_origin_from_env()
    ids: list[str] = []
    for item in extractions:
        mid = await memory_mod._store.store(
            content=item["content"],
            source=item.get("source", "extraction"),
            memory_type=item.get("type", "fact"),
            tags=item.get("tags"),
            confidence=item.get("confidence", 0.7),
            source_pipeline="harvest",
            origin_class=_origin,
        )
        ids.append(mid)
    return ids


async def _proactive_impl(
    current_message: str,
    limit: int = 5,
    *,
    rerank: bool = False,
    extra_fts_terms: list[str] | None = None,
    filter_noise: bool = False,
    kb_slots: int | None = None,
    rerank_timeout_s: float | None = None,
    stats: dict | None = None,
    defer_side_effects: bool = False,
    trace: dict | None = None,
    prepared: RecallQuery | None = None,
    deadlines: RecallDeadlines | None = None,
    screen: Screen | None = None,
) -> list[dict]:
    """Cross-session context injection for prompts — shared engine.

    ``deadlines``: the prompt-time budget, from the proactive endpoint only
    (``proactive.partial_results`` on). Forwarded to ``recall`` (its lanes run
    side by side; rerank runs only if its timebox fits) and to graph expansion (the
    neighbour lookup is cut at ``deadlines.final``). None is today's behaviour.

    ``prepared``: the request's decision about ``current_message`` when the
    caller already made it (the proactive endpoint embeds first); ``recall()``
    makes it otherwise.

    ``limit`` bounds the ORGANIC (query-ranked) results. When graph expansion
    is live, up to ``proactive_max_neighbors`` (default 2, settings-capped)
    linked neighbors may be appended beyond it, flagged ``via_graph`` — a
    deliberate contract: the benchmark-proven lift comes from adding linked
    context the ranked top-K missed, so trimming the total to ``limit`` would
    displace the organic results expansion is meant to supplement.

    Backs both the ``memory_proactive`` MCP tool (rerank off, no extra terms,
    no noise filter, no KB cap) and the genesis-server proactive recall endpoint
    (rerank + file-context terms + ``filter_noise`` + ``kb_slots`` per config,
    plus ``rerank_timeout_s``/``stats`` — the per-prompt latency timebox and
    stage-telemetry sink; both ``None`` on the MCP path, byte-for-byte no-op).
    The shared security stages (memory_operation filter, injection-defense wrap,
    gate-4 enforce-drop, graph expansion, immunity emit) run for both callers.
    The endpoint is DELIBERATELY stricter on injection QUALITY: ``filter_noise``
    drops garbage + non-intentional knowledge_base and ``kb_slots`` caps KB — so
    the two callers do NOT get identical injected results; the MCP tool is
    intentionally left unfiltered. No duplicated orchestration.

    ``defer_side_effects``: proactive-endpoint only (the MCP tool leaves it
    False → byte-for-byte unchanged). Moves recall's write-backs/emits AND this
    function's ``record_would_block`` immunity emit off the request's latency
    path into background tasks, so the per-prompt path returns without waiting
    on those DB writes (follow-up ac27b693). All best-effort.

    ``trace``: proactive-endpoint only — the per-recall retrieval-trace sink
    (``genesis.memory.recall_trace``). Handed to ``recall()``; this function adds
    the per-candidate DROP reason (``memory_operation`` / ``noise`` / ``kb_cap`` /
    ``enforce``) and the graph neighbors, and passes ``trace["trace_id"]`` to
    graph expansion so its event joins the trace. ``None`` = no-op.
    """
    memory_mod = _memory_mod()
    memory_mod._require_init()
    assert memory_mod._retriever is not None
    # min_activation=0.0: use activation as a ranking signal, not a filter gate.
    # With confidence=0.5 (96% of memories) and retrieved_count=0 (80%),
    # even day-old memories fail a 0.3 threshold. Let RRF fusion rank instead.
    _unsupervised = immunity_shadow.is_dispatched_session_env()

    def _is_noise(r) -> bool:
        """Proactive noise (garbage / non-intentional KB), endpoint-gated."""
        return filter_noise and is_proactive_noise(r.collection, r.source_pipeline, r.content)

    # skip_writeback: an item the loop below DROPS for a content reason must not
    # gain retrieved_count/activation credit — otherwise blocked external content
    # (enforce-drop) or filtered noise (garbage / non-intentional KB) farms
    # ranking energy from every session that matches it while never being
    # delivered (Codex #1048 P2 + Codex #1169). Mirrors the enforce-drop + noise
    # predicates ONLY: a KB-slot-CAP drop below deliberately KEEPS its write-back
    # credit (it was legitimately retrieved, merely over the display budget —
    # unlike blocked/garbage content). fail-open (predicate error -> normal
    # write-backs).
    results = await memory_mod._retriever.recall(
        current_message,
        limit=limit * 2,
        min_activation=0.0,
        rerank=rerank,
        rerank_timeout_s=rerank_timeout_s,
        stats=stats,
        extra_fts_terms=extra_fts_terms,
        defer_side_effects=defer_side_effects,
        trace=trace,
        prepared=prepared,
        **({"deadlines": deadlines} if deadlines is not None else {}),
        skip_writeback=lambda r: (
            immunity_shadow.should_enforce_drop(
                gate="injection",
                collection=r.collection,
                source_pipeline=r.source_pipeline,
                origin_class=r.origin_class,
                pushed_surface=True,
                unsupervised=_unsupervised,
            )
            or _is_noise(r)
        ),
    )
    # External hooks need the original text before provenance wrapping.
    async def safe_source(content: str) -> bool:
        import asyncio

        from genesis.memory.external_recall import safe

        return screen is None or await asyncio.to_thread(safe, screen, content)

    # Keep the full candidate pool (recall fetched limit*2) UNSLICED — the
    # enforce drop below removes items, and slicing to `limit` first would
    # leave the result underfilled when the top slice is blockable-external
    # while safe candidates sit just past it (Codex #1048 P2). We take the
    # final `limit` AFTER dropping, backfilling from the deeper pool.
    _drops: dict[str, str] = trace.setdefault("drops", {}) if trace is not None else {}
    filtered = [r for r in results if "memory_operation" not in (r.payload.get("tags") or [])]
    if trace is not None and len(filtered) != len(results):
        _kept_ids = {r.memory_id for r in filtered}
        for r in results:
            if r.memory_id not in _kept_ids:
                _drops[r.memory_id] = "memory_operation"
    # Injection defense (PR2): recall defaults to source="both", so KB content
    # can appear here and flow straight into prompt context — wrap external-world
    # items so the model treats them as data, not first-party instructions.
    out: list[dict] = []
    kept: list = []  # RetrievalResults behind `out` — graph-expansion seeds
    blockable = 0
    dropped = 0
    kb_count = 0  # knowledge_base hits delivered so far (for the in-loop KB cap)
    for r in filtered:
        if len(out) >= limit:
            break
        d = asdict(r)
        # Proactive-injection noise guard (endpoint only; memory_proactive passes
        # filter_noise=False → unchanged). Drops garbage-shaped content + non-
        # intentional knowledge_base hits BEFORE wrapping (so the garbage check
        # sees RAW content) and inside THIS backfill loop (so a dropped noisy
        # top-K item is replaced by the next safe candidate, not left as a hole).
        # Restores the pre-flip hook's guards; fixes Codex P2 on #1169.
        # NOTE: this guard + the KB-slot cap below sit UPSTREAM of the gate-4
        # enforce accounting, so items they drop are intentionally NOT counted in
        # the immunity block-ledger — a dedicated quality filter already removed
        # them before they could reach the prompt; the ledger measures enforce-
        # gate activity (delivered-blockable + enforce-dropped), not quality drops.
        if _is_noise(r):
            _drops[r.memory_id] = "noise"
            continue
        # KB slot cap IN the backfill loop (endpoint sets kb_slots; the MCP tool
        # leaves it None = uncapped). Capping here, not post-selection, means an
        # over-cap KB hit is replaced by the next safe candidate instead of
        # leaving the prompt under-filled below its intent budget (Codex #1169).
        if kb_slots is not None and r.collection == "knowledge_base" and kb_count >= kb_slots:
            _drops[r.memory_id] = "kb_cap"
            continue
        # WS-3 B4 gate-4 ENFORCE (pushed-surfaces cut): memory_proactive is a
        # query-less ambient feed — in a DISPATCHED session under enforce,
        # blockable stored-external items are DROPPED (not returned at all).
        # The emit below still records them: the enforce-mode row IS the
        # block ledger. Foreground and shadow mode keep wrap-and-return.
        if immunity_shadow.should_enforce_drop(
            gate="injection",
            collection=r.collection,
            source_pipeline=r.source_pipeline,
            origin_class=r.origin_class,
            pushed_surface=True,
            unsupervised=_unsupervised,
        ):
            dropped += 1
            _drops[r.memory_id] = "enforce"
            continue
        # Kept items (shadow mode / foreground): wrap keys on STORED origin
        # first — a kept external episodic row must stay delimited + counted,
        # not just knowledge_base hits (Codex P1).
        _blockable = immunity_shadow.item_is_blockable(
            collection=r.collection,
            source_pipeline=r.source_pipeline,
            origin_class=r.origin_class,
        )
        if screen is not None and not await safe_source(r.content):
            _drops[r.memory_id] = "screening"
            continue
        if _blockable or is_external(r.collection):
            d["content"] = wrap_external_recall(
                d.get("content", ""),
                source_pipeline=r.source_pipeline,
            )
        if _blockable:
            blockable += 1
        out.append(d)
        kept.append(r)
        if r.collection == "knowledge_base":
            kb_count += 1
    # Graph expansion (benchmark-proven; tiny proactive cap): 1-hop neighbors
    # of the DELIVERED set, run through the SAME memory_operation filter,
    # enforce-drop, and blockable+wrap pipeline as organic items — expansion
    # must never be a bypass around the gate-4 pushed-surface defenses. Merged
    # BEFORE the emit below so neighbors are counted. Shadow only emits.
    _graph_seen: list | None = [] if trace is not None else None
    _expanded = await graph_expansion.maybe_expand(
        memory_mod._db,
        memory_mod._qdrant,
        kept,
        surface="proactive",
        # Joins the graph_expansion_* event to this recall's trace row.
        recall_event_id=trace.get("trace_id") if trace is not None else None,
        # Every COMPUTED neighbor, including shadow mode's (not injected).
        neighbor_sink=_graph_seen,
        # The budgeted path never waits on the expansion's metric row; the MCP
        # tool (defer_side_effects=False) keeps the inline write.
        defer_metric=defer_side_effects,
        stats=stats,
        **({"deadline": deadlines.final} if deadlines is not None else {}),
    )
    if trace is not None:
        trace["graph_mode"] = graph_expansion.expansion_mode()
        trace["graph_neighbors"] = [(nr.memory_id, nr.score) for nr in _graph_seen or []]
    for nr in _expanded[len(kept) :]:
        # Neighbor tags arrive as one space-separated STRING — substring check
        # mirrors the organic list-membership filter above.
        if "memory_operation" in (nr.payload.get("tags") or ""):
            _drops[nr.memory_id] = "memory_operation"
            continue
        # Same proactive noise + KB-cap guards as the organic loop — a graph
        # neighbor must not bypass the garbage/non-intentional-KB filter or the
        # KB slot budget.
        if _is_noise(nr):
            _drops[nr.memory_id] = "noise"
            continue
        if kb_slots is not None and nr.collection == "knowledge_base" and kb_count >= kb_slots:
            _drops[nr.memory_id] = "kb_cap"
            continue
        if immunity_shadow.should_enforce_drop(
            gate="injection",
            collection=nr.collection,
            source_pipeline=nr.source_pipeline,
            origin_class=nr.origin_class,
            pushed_surface=True,
            unsupervised=_unsupervised,
        ):
            dropped += 1
            _drops[nr.memory_id] = "enforce"
            continue
        nd = asdict(nr) | {"via_graph": True}
        _nb = immunity_shadow.item_is_blockable(
            collection=nr.collection,
            source_pipeline=nr.source_pipeline,
            origin_class=nr.origin_class,
        )
        if screen is not None and not await safe_source(nr.content):
            _drops[nr.memory_id] = "screening"
            continue
        if _nb or is_external(nr.collection):
            nd["content"] = wrap_external_recall(
                nd.get("content", ""),
                source_pipeline=nr.source_pipeline,
            )
        if _nb:
            blockable += 1
        out.append(nd)
        if nr.collection == "knowledge_base":
            kb_count += 1

    # Count passage through the injection gate. A later presentation
    # check can still suppress a row after metadata enrichment. Only
    # the final delivery trace counts those screened results as shown.
    # WS-3 B1 gate 4 (injection): shadow-record external content reaching this
    # proactive-recall prompt (observe-only). db=memory_mod._db when set, else
    # the emit self-resolves a short-lived connection. `enforced_drops` in the
    # detail is the auto-demote signal — wrap-only observations must never
    # count toward demotion (Codex round-6: a normal explicit-recall session
    # would otherwise flip the gate back to shadow).
    # Build the emit coroutine HERE (call stays lexically in _proactive_impl so
    # the injection-gate coverage guard still sees this function emit gate 4).
    _would_block = immunity_shadow.record_would_block(
        gate="injection",
        source_kind="recall_inject",
        source_ref="mcp/memory/core.py::_proactive_impl",
        process="server",
        blockable_count=blockable + dropped,
        db=memory_mod._db,
        detail={"enforced_drops": dropped} if dropped else None,
    )
    # Latency-budgeted proactive path defers this DB write off the hot path
    # (follow-up ac27b693); the MCP tool (defer_side_effects=False) keeps it
    # inline — byte-for-byte unchanged. Best-effort either way.
    if defer_side_effects:
        from genesis.db.request_database import DatabaseScopeError, spawn_database_task

        try:
            spawn_database_task(memory_mod._db, _would_block, name="proactive_would_block")
        except DatabaseScopeError:
            logger.debug("Proactive observation refused by database admission")
    else:
        await _would_block
    return out


@mcp.tool()
async def memory_proactive(
    current_message: str,
    limit: int = 5,
) -> list[dict]:
    """Cross-session context injection for prompts.

    Thin MCP-tool wrapper over :func:`_proactive_impl` (the shared engine that
    also backs the genesis-server proactive recall endpoint). Behavior-
    preserving: the MCP path keeps rerank off and passes no file-context terms.
    """
    return await _proactive_impl(current_message, limit)


@mcp.tool()
async def memory_core_facts(
    limit: int = 10,
) -> list[dict]:
    """Retrieve individual high-confidence memories ranked by activation score.

    Returns full memory content — different from essential knowledge
    auto-injection which provides aggregate system state briefing.
    Use when you need specific high-confidence facts, not the system overview.

    Queries Qdrant for memories with confidence >= 0.7, re-ranked by
    multi-factor activation score (recency, access frequency, connectivity).
    """
    memory_mod = _memory_mod()
    memory_mod._require_init()
    assert memory_mod._qdrant is not None and memory_mod._db is not None

    # Query high-confidence memories across all wings
    # Use a broad query to get candidates, then re-rank by activation
    try:
        from qdrant_client.models import FieldCondition, Filter, Range

        points = memory_mod._qdrant.scroll(
            collection_name="episodic_memory",
            scroll_filter=Filter(
                must=[
                    FieldCondition(key="confidence", range=Range(gte=0.7)),
                ]
            ),
            limit=limit * 3,
            with_payload=True,
        )[0]  # scroll returns (points, next_offset)
    except Exception:
        logger.warning("Qdrant scroll for core_facts failed", exc_info=True)
        return []

    # Ghost filter: core_facts scrolls Qdrant payloads directly (bypasses
    # HybridRetriever and its stage-4b filter), so a deleted memory's leftover
    # point would inject deleted content into this ambient surface until the
    # nightly reconcile sweep. Metadata is the authority: a scrolled point with
    # no memory_metadata row is a ghost — drop it. Fail-open on DB error (same
    # posture as the origin enrichment below).
    _ghost_ids: set[str] = set()
    try:
        _pids = {str(p.id) for p in points}
        if _pids:
            from genesis.memory.retrieval import metadata_missing_ids

            _ghost_ids = await metadata_missing_ids(memory_mod._db, _pids)
            if _ghost_ids:
                logger.info(
                    "core_facts: dropped %d ghost point(s) (vector without metadata row)",
                    len(_ghost_ids),
                )
    except Exception:
        # Fail-open is right; INVISIBLE fail-open is not — this is the ambient
        # always-injected surface, so a persistently broken filter must be loud.
        logger.warning("core_facts ghost filter failed — returning unfiltered", exc_info=True)

    now_str = datetime.now(UTC).isoformat()
    scored: list[tuple[dict, float]] = []
    for point in points:
        payload = point.payload or {}
        mid = str(point.id)
        if mid in _ghost_ids:
            continue
        link_count = await memory_mod.memory_links.count_links(memory_mod._db, mid)
        act = compute_activation(
            confidence=payload.get("confidence", 0.7),
            created_at=payload.get("created_at", now_str),
            retrieved_count=payload.get("retrieved_count", 0),
            link_count=link_count,
            source=payload.get("source", ""),
            now=now_str,
        )
        scored.append(
            (
                {
                    "memory_id": mid,
                    "content": payload.get("content", ""),
                    "source": payload.get("source", ""),
                    "memory_class": payload.get("memory_class", "fact"),
                    "wing": payload.get("wing", ""),
                    "room": payload.get("room", ""),
                    "confidence": payload.get("confidence"),
                    "activation_score": round(act.final_score, 3),
                    # WS-3 provenance — consumed by the injection-gate check
                    # below and honest output metadata for callers.
                    "source_pipeline": payload.get("source_pipeline"),
                    "origin_class": payload.get("origin_class"),
                },
                act.final_score,
            )
        )

    scored.sort(key=lambda x: x[1], reverse=True)
    # Keep the full scored pool (scroll fetched limit*3) — the enforce drop
    # below can remove top-ranked blockable-external facts, and slicing to
    # `limit` first would underfill the result when safe facts sit just past
    # the top slice (Codex #1048 P2). We take the final `limit` AFTER dropping.

    # Stored-origin enrichment: a point whose Qdrant payload predates the
    # origin_class payload backfill carries None here, but SQLite
    # memory_metadata has the backfilled value — without this, a stale payload
    # would bypass both the enforce drop and the wrap below (the episodic
    # collection can never flag via the fallback derivation). Best-effort: on
    # any error items keep their payload values (fail-open, gate posture).
    _missing = [item["memory_id"] for item, _ in scored if item.get("origin_class") is None]
    if _missing:
        try:
            from genesis.db.crud import memory as memory_crud

            _by_id = await memory_crud.origin_class_by_ids(memory_mod._db, _missing)
            for item, _ in scored:
                if item.get("origin_class") is None:
                    item["origin_class"] = _by_id.get(item["memory_id"])
        except Exception:
            logger.debug("core_facts origin enrichment failed", exc_info=True)

    # WS-3 B4 gate 4 (injection): core_facts is a query-less AMBIENT surface
    # that scrolls episodic directly — it bypasses HybridRetriever, so the
    # .recall()-AST enumeration lock never saw it (gap caught during the B4
    # planning pass). Wrap external-origin items and shadow-record the
    # would-block (observe-only — the item still reaches the prompt; the
    # enforce drop for dispatched sessions is PR-3). Blockability keys on the
    # STORED origin_class: episodic content is only external when its stored
    # class says so — the collection fallback alone can never flag it here.
    blockable = 0
    dropped = 0
    _unsupervised = immunity_shadow.is_dispatched_session_env()
    _kept: list[tuple[dict, float]] = []
    for item, score in scored:
        if len(_kept) >= limit:
            break
        # WS-3 B4 gate-4 ENFORCE (pushed-surfaces cut): core_facts is a
        # query-less ambient feed — dispatched session + enforce -> DROP the
        # blockable item (still recorded below). Otherwise wrap-and-return.
        if immunity_shadow.should_enforce_drop(
            gate="injection",
            collection="episodic_memory",
            source_pipeline=item.get("source_pipeline"),
            origin_class=item.get("origin_class"),
            pushed_surface=True,
            unsupervised=_unsupervised,
        ):
            dropped += 1
            continue
        if immunity_shadow.item_is_blockable(
            collection="episodic_memory",
            source_pipeline=item.get("source_pipeline"),
            origin_class=item.get("origin_class"),
        ):
            item["content"] = wrap_external_recall(
                item["content"],
                source_pipeline=item.get("source_pipeline"),
            )
            blockable += 1
        _kept.append((item, score))
    top = _kept
    # `enforced_drops` is the auto-demote signal — wrap-only observations
    # never count toward demotion (Codex round-6).
    await immunity_shadow.record_would_block(
        gate="injection",
        source_kind="recall_inject",
        source_ref="mcp/memory/core.py::memory_core_facts",
        process="server",
        blockable_count=blockable + dropped,
        db=memory_mod._db,
        detail={"enforced_drops": dropped} if dropped else None,
    )

    # Track retrieval so activation scores reflect actual usage.
    # (Suppressed under the eval bench's frozen-snapshot mode — see
    # env.memory_writebacks_off; shared prod Qdrant must stay unmutated.)
    from genesis.env import memory_writebacks_off

    if top and not memory_writebacks_off():
        try:
            for item, _ in top:
                mid = item["memory_id"]
                pts = memory_mod._qdrant.retrieve(
                    collection_name="episodic_memory",
                    ids=[mid],
                    with_payload=True,
                )
                if pts:
                    old_count = (pts[0].payload or {}).get("retrieved_count", 0)
                    memory_mod._qdrant.set_payload(
                        collection_name="episodic_memory",
                        payload={"retrieved_count": old_count + 1},
                        points=[mid],
                    )
        except Exception:
            logger.debug("Failed to update retrieved_count for core_facts", exc_info=True)

    return [item for item, _ in top]


async def _memory_quality_block(db) -> dict | None:
    """Latest J-9 memory-quality headline + subsystem grade, or None.

    Joins the capacity surface (memory_stats) to the quality surface (weekly J-9
    snapshots) so "recall efficacy at the current pool size" is one read.
    Fully guarded — a missing table or an un-aggregated install returns None,
    never breaking the capacity stats.
    """
    try:
        from genesis.db.crud import j9_eval

        snap = await j9_eval.get_latest_snapshot(db, dimension="memory")
        if not snap:
            return None
        metrics = snap.get("metrics", {}) or {}
        grades = await j9_eval.get_latest_subsystem_grades(db)
        mem_grade = next((g for g in grades if g.get("subsystem") == "memory"), None)
        return {
            "period_end": snap.get("period_end"),
            "precision_at_5": metrics.get("precision_at_5"),
            "precision_at_3": metrics.get("precision_at_3"),
            "hit_rate": metrics.get("hit_rate"),
            "mrr": metrics.get("mrr"),
            "usage_rate": metrics.get("usage_rate"),
            "total_recalls": metrics.get("total_recalls"),
            "pool_episodic_total": metrics.get("pool_episodic_total"),
            "pool_episodic_retrievable": metrics.get("pool_episodic_retrievable"),
            "pool_knowledge_units_total": metrics.get("pool_knowledge_units_total"),
            "grade": mem_grade.get("grade") if mem_grade else None,
            "grade_score": mem_grade.get("score") if mem_grade else None,
        }
    except Exception:
        logger.debug("Memory quality block unavailable", exc_info=True)
        return None


@mcp.tool()
async def memory_stats() -> dict:
    """Health, capacity, and structural metrics for the memory system."""
    memory_mod = _memory_mod()
    memory_mod._require_init()
    assert memory_mod._db is not None
    assert memory_mod._qdrant is not None

    episodic_info: dict | None = None
    knowledge_info: dict | None = None
    try:
        episodic_info = memory_mod.get_collection_info(memory_mod._qdrant, "episodic_memory")
    except Exception:
        logger.warning("Failed to query episodic_memory collection", exc_info=True)
    try:
        knowledge_info = memory_mod.get_collection_info(memory_mod._qdrant, "knowledge_base")
    except Exception:
        logger.warning("Failed to query knowledge_base collection", exc_info=True)

    pending_deltas = await memory_mod.observations.query(
        memory_mod._db, type="user_model_delta", resolved=False, limit=100000
    )

    total_links_rows = await memory_mod._db.execute_fetchall("SELECT COUNT(*) FROM memory_links")
    total_links_row = total_links_rows[0] if total_links_rows else None
    total_links = total_links_row[0] if total_links_row else 0

    # Structural data from memory_health snapshot queries
    wings = []
    classes = []
    extraction = {}
    code_index = {}
    ek_info = {}
    try:
        from genesis.observability.snapshots.memory_health import (
            _class_distribution,
            _code_index_stats,
            _essential_knowledge_stats,
            _extraction_coverage,
            _wing_distribution,
        )

        wings = await _wing_distribution(memory_mod._db)
        classes = await _class_distribution(memory_mod._db)
        extraction = await _extraction_coverage(memory_mod._db)
        code_index = await _code_index_stats(memory_mod._db)
        ek_info = _essential_knowledge_stats()
    except Exception:
        logger.debug("Structural stats unavailable", exc_info=True)

    return {
        "episodic_count": episodic_info.get("points_count", 0) if episodic_info else None,
        "knowledge_count": knowledge_info.get("points_count", 0) if knowledge_info else None,
        "pending_deltas": len(pending_deltas),
        "total_links": total_links,
        "wings": wings,
        "classes": classes,
        "extraction": extraction,
        "code_index": code_index,
        "essential_knowledge": ek_info,
        "quality": await _memory_quality_block(memory_mod._db),
    }


@mcp.tool()
async def memory_synthesize(
    content: str,
    source_memory_ids: list[str] | None = None,
    tags: list[str] | None = None,
    wing: str | None = None,
    room: str | None = None,
) -> str:
    """Store a synthesis — a conclusion derived from multiple recalled memories.

    Use this when you've combined information from multiple memories into a new
    insight worth preserving. The synthesis is stored with higher confidence
    (validated by use) and linked back to source memories.

    Args:
        content: The synthesized knowledge.
        source_memory_ids: IDs of memories that contributed to this synthesis.
        tags: Additional tags for the synthesis.
        wing: Structural domain (auto-classified if not provided).
        room: Topic within the wing (auto-classified if not provided).

    Returns:
        The memory_id of the stored synthesis.
    """
    memory_mod = _memory_mod()
    memory_mod._require_init()
    assert memory_mod._store is not None
    _validate_wing(wing)

    resolved_tags = list(tags or [])
    if "synthesis" not in resolved_tags:
        resolved_tags.append("synthesis")

    # WS-3: same session-origin forwarding as memory_store — a synthesis made
    # INSIDE an external-influenced session inherits that session's origin.
    from genesis.memory.provenance import session_origin_from_env

    memory_id = await memory_mod._store.store(
        content,
        source="synthesis",
        memory_type="episodic",
        tags=resolved_tags,
        confidence=0.8,  # Higher confidence — validated by cross-memory derivation
        source_pipeline="synthesis",
        origin_class=session_origin_from_env(),
        wing=wing,
        room=room,
    )

    # Create links back to source memories
    if source_memory_ids and memory_mod._store.linker:
        for source_id in source_memory_ids:
            try:
                await memory_mod._store.linker.create_typed_links(
                    memory_id,
                    [{"target": source_id, "type": "extends"}],
                )
            except Exception:
                logger.warning(
                    "Failed to link synthesis %s to source %s",
                    memory_id,
                    source_id,
                    exc_info=True,
                )

    return memory_id
