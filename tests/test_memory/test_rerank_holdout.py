"""Only what may leave the box reaches the cloud reranker or the recall grader.

A credential reference entry is never sent, from any caller, and keeps the rank
it had; a document the credential scrubber cannot process is held out the same
way; every text that is sent has been scrubbed; and a failed check sends
nothing. All values here are invented.
"""

from __future__ import annotations

import asyncio
import json
import threading
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiosqlite
import httpx
import pytest

from genesis.memory import corrective
from genesis.memory.neighbour_labels import (
    carries_value,
    credential_ids_among,
    credential_snapshot,
)
from genesis.memory.reference_ops import SECRET_PLACEHOLDER
from genesis.memory.reranker import merged_order
from genesis.memory.retrieval import HybridRetriever
from genesis.transcript_analytics import scrub

_CRED_TEXT = "[reference.credentials] lab router\nValue: Zq7fakeValue99"
_FAKE_SECRET = "Zq7fakeValue99"  # the stored value of the fixture's credential
_OTHER_SECRET = "Xk4otherFake77"  # a secret no credential stores: only the scrub catches it


# --- merged_order ------------------------------------------------------------


def test_merged_order_with_nothing_held_is_the_reranker_order():
    assert merged_order(["a", "b", "c"], ["c", "a"], set()) == ["c", "a"]


def test_merged_order_keeps_a_held_id_at_its_index():
    assert merged_order(["a", "h", "b", "c"], ["c", "b", "a"], {"h"}) == ["c", "h", "b", "a"]


def test_merged_order_keeps_a_held_id_past_the_reranked_ids():
    # 2 ids came back for 4 sendable slots; the held id at index 4 survives.
    out = merged_order(["a", "b", "c", "d", "h"], ["d", "a"], {"h"})
    assert out == ["d", "a", "h"]


# --- credential_ids_among ----------------------------------------------------


@pytest.fixture
async def ref_db():
    db = await aiosqlite.connect(":memory:")
    await db.execute(
        "CREATE TABLE knowledge_units (id TEXT, qdrant_id TEXT, domain TEXT, project_type TEXT,"
        " body TEXT, secret_ref TEXT)"
    )
    await db.execute(
        "INSERT INTO knowledge_units VALUES ('u-cred', 'q-cred', ' Reference.Credentials ',"
        " 'reference', ?, NULL)",
        (f"[reference.credentials] lab router\n\nValue: {_FAKE_SECRET}",),
    )
    await db.execute(
        "INSERT INTO knowledge_units VALUES ('u-url', 'q-url', 'reference.urls', 'reference',"
        " NULL, NULL)"
    )
    await db.execute(
        "CREATE VIRTUAL TABLE memory_fts USING fts5(memory_id UNINDEXED, tags, tokenize='porter ascii')"
    )
    await db.execute(
        "CREATE VIRTUAL TABLE knowledge_fts USING fts5(unit_id UNINDEXED, tags, tokenize='porter ascii')"
    )
    await db.execute("CREATE TABLE reference_secrets (id TEXT PRIMARY KEY, value TEXT)")
    await db.commit()
    try:
        yield db
    finally:
        await db.close()


async def test_credential_rows_match_by_vector_id_and_unit_id(ref_db):
    found = await credential_ids_among(ref_db, ["q-cred", "u-cred", "q-url", "m-1"])
    assert found == {"q-cred", "u-cred"}


async def test_legacy_unicode_whitespace_uses_reference_store_key_rules(ref_db):
    await ref_db.execute(
        "UPDATE knowledge_units SET project_type = ?, domain = ? WHERE id = 'u-cred'",
        ("\u00a0Reference\u3000", "\u2003REFERENCE.CREDENTIALS\u0085"),
    )
    assert await credential_ids_among(ref_db, ["q-cred", "u-cred"]) == {"q-cred", "u-cred"}
    assert (await credential_snapshot(ref_db, []))[1] == frozenset({_FAKE_SECRET})


async def test_credential_payload_header_or_tag_alone_is_enough(ref_db):
    payloads = {
        "m-head": {"content": _CRED_TEXT},
        "m-tag": {"content": "something", "tags": ["credentials"]},
        "m-plain": {"content": "the router is in the lab"},
    }
    found = await credential_ids_among(ref_db, list(payloads), payloads)
    assert found == {"m-head", "m-tag"}


async def test_credential_lookup_failure_raises():
    db = MagicMock()
    db.execute_fetchall = AsyncMock(side_effect=RuntimeError("db gone"))
    with pytest.raises(RuntimeError):
        await credential_ids_among(db, ["m-1"])


# --- the retriever's rerank step ----------------------------------------------


def _retriever(db, rerank_fn) -> tuple[HybridRetriever, MagicMock]:
    reranker = MagicMock()
    reranker.enabled = True
    reranker.rerank = rerank_fn
    embed = MagicMock()
    embed.embed = AsyncMock(return_value=[0.1] * 1024)
    return (
        HybridRetriever(
            embedding_provider=embed, qdrant_client=MagicMock(), db=db, reranker=reranker
        ),
        reranker,
    )


def _candidates(n: int) -> tuple[dict, dict]:
    fused = {f"m{i}": 1.0 - i / 100 for i in range(n)}
    qbi = {f"m{i}": {"payload": {"content": f"ordinary note {i}"}} for i in range(n)}
    return fused, qbi


async def _rerank(retriever, fused, qbi, *, limit=5, stats=None, timeout_s=None):
    return await retriever._maybe_rerank(
        query="where is the lab router",
        fused=dict(fused),
        qdrant_by_id=qbi,
        fts_by_id={},
        limit=limit,
        rerank=True,
        timeout_s=timeout_s,
        stats=stats if stats is not None else {},
    )


def _reverse_of_sent():
    seen: dict = {}

    async def fn(query, docs, *, top_k):
        seen["query"] = query
        seen["docs"] = docs
        return [{"id": d["id"], "score": 1.0} for d in reversed(docs)][:top_k]

    return fn, seen


async def test_credential_entry_is_not_sent_and_keeps_its_rank(ref_db):
    fused, qbi = _candidates(15)
    qbi["m1"] = {"payload": {"content": _CRED_TEXT}}  # fused rank 1 (0-based)
    fn, seen = _reverse_of_sent()
    retriever, _ = _retriever(ref_db, fn)
    stats: dict = {}

    out = await _rerank(retriever, fused, qbi, stats=stats)

    assert "m1" not in {d["id"] for d in seen["docs"]}
    assert all(_FAKE_SECRET not in d["text"] for d in seen["docs"])
    order = sorted(out, key=out.get, reverse=True)
    assert order[1] == "m1"  # still second, as fused ranked it
    assert order[:5].count("m1") == 1  # survives the cut to `limit`
    assert stats["rerank_held_out"] == 1


async def test_scratch_recall_keeps_credential_and_copy_local_with_recorded_voyage_request():
    from genesis.eval.longmemeval.store import ephemeral_store
    from genesis.memory.knowledge_ingest import ingest_knowledge_unit
    from genesis.memory.reranker import VoyageReranker
    from genesis.qdrant.collections import VECTOR_DIM

    requests = []

    def record(request):
        body = json.loads(request.content)
        requests.append(body)
        return httpx.Response(
            200, json={"data": [
                {"index": i, "relevance_score": 0.9} for i, _ in enumerate(body["documents"])
            ]},
        )

    embed = MagicMock(embed=AsyncMock(return_value=[0.1] * VECTOR_DIM), model_name="fixture-model")
    async with httpx.AsyncClient(transport=httpx.MockTransport(record)) as client:
        reranker = VoyageReranker(api_key="fake_fixture", client=client)
        async with ephemeral_store(embedding_provider=embed, reranker=reranker) as env:
            unit = await ingest_knowledge_unit(
                store=env.store, db=env.db,
                content=f"[reference.credentials] lab router\n\nValue: {_FAKE_SECRET}",
                project="reference", domain="reference.credentials", concept="lab router",
                collection="episodic_memory", memory_type="episodic",
            )
            [(typed,)] = [tuple(row) for row in await env.db.execute_fetchall(
                "SELECT qdrant_id FROM knowledge_units WHERE id = ?", (unit,),
            )]
            copy = await env.store.store(f"router ordinary note {_FAKE_SECRET}", "fixture")
            public = await env.store.store("router ports are numbered", "fixture")
            hits = await env.retriever.recall("router setup", source="episodic", rerank=True, limit=5)
            assert {typed, copy, public} <= {hit.memory_id for hit in hits}
    request, = requests
    assert request["documents"] == ["router ports are numbered"]
    assert _FAKE_SECRET not in json.dumps(request)


async def test_credential_row_entry_is_held_out_by_its_vector_id(ref_db):
    fused, qbi = _candidates(4)
    fused["q-cred"] = 0.995  # fused rank 1, ordinary-looking text
    qbi["q-cred"] = {"payload": {"content": "lab router notes"}}
    fn, seen = _reverse_of_sent()
    retriever, _ = _retriever(ref_db, fn)

    out = await _rerank(retriever, fused, qbi)

    assert "q-cred" not in {d["id"] for d in seen["docs"]}
    assert sorted(out, key=out.get, reverse=True)[1] == "q-cred"


async def test_a_held_entry_past_the_reranked_ids_is_kept(ref_db):
    # limit 2 -> 6 candidates, 4 come back; the held entry at index 5 survives.
    fused, qbi = _candidates(6)
    qbi["m5"] = {"payload": {"content": _CRED_TEXT}}
    fn, _ = _reverse_of_sent()
    retriever, _ = _retriever(ref_db, fn)

    out = await _rerank(retriever, fused, qbi, limit=2)

    assert "m5" in out


async def test_sent_text_and_query_are_scrubbed(ref_db):
    fused, qbi = _candidates(3)
    qbi["m2"] = {"payload": {"content": f"router login password: {_OTHER_SECRET} for the lab"}}
    fn, seen = _reverse_of_sent()
    retriever, _ = _retriever(ref_db, fn)

    await retriever._maybe_rerank(
        query=f"what is password: {_OTHER_SECRET}",
        fused=dict(fused),
        qdrant_by_id=qbi,
        fts_by_id={},
        limit=5,
        rerank=True,
        stats={},
    )

    sent = {d["id"]: d["text"] for d in seen["docs"]}
    assert "m2" in sent and _OTHER_SECRET not in sent["m2"]
    assert _OTHER_SECRET not in seen["query"]


async def test_an_unscrubbable_document_is_held_out_alone(ref_db, monkeypatch):
    fused, qbi = _candidates(4)
    qbi["m2"] = {"payload": {"content": "BAD-TEXT"}}
    real = scrub.scrub_text
    monkeypatch.setattr(scrub, "scrub_text", lambda t: (None, True) if t == "BAD-TEXT" else real(t))
    fn, seen = _reverse_of_sent()
    retriever, _ = _retriever(ref_db, fn)
    stats: dict = {}

    out = await _rerank(retriever, fused, qbi, stats=stats)

    assert "m2" not in {d["id"] for d in seen["docs"]}
    assert len(seen["docs"]) == 3  # the rest was still reranked
    assert sorted(out, key=out.get, reverse=True)[2] == "m2"
    assert stats["rerank_held_out_unscrubbable"] == 1


async def test_failed_credential_lookup_sends_nothing():
    db = MagicMock()
    db.execute_fetchall = AsyncMock(side_effect=RuntimeError("db gone"))
    fused, qbi = _candidates(3)
    rerank_fn = AsyncMock(return_value=[])
    retriever, _ = _retriever(db, rerank_fn)
    stats: dict = {}

    out = await _rerank(retriever, fused, qbi, stats=stats)

    rerank_fn.assert_not_called()
    assert out == fused
    assert stats["rerank_skipped_holdout_error"] is True


async def test_unloaded_scrubber_sends_nothing(ref_db, monkeypatch):
    monkeypatch.setattr(scrub, "available", lambda: False)
    fused, qbi = _candidates(3)
    rerank_fn = AsyncMock(return_value=[])
    retriever, _ = _retriever(ref_db, rerank_fn)
    stats: dict = {}

    out = await _rerank(retriever, fused, qbi, stats=stats)

    rerank_fn.assert_not_called()
    assert out == fused
    assert stats["rerank_skipped_scrubber_unavailable"] is True


async def test_nothing_held_leaves_scores_as_before(ref_db):
    fused, qbi = _candidates(4)
    fn, _ = _reverse_of_sent()
    retriever, _ = _retriever(ref_db, fn)

    out = await _rerank(retriever, fused, qbi)

    assert out == {"m3": 1.0, "m2": 0.5, "m1": 1 / 3, "m0": 0.25}


# --- a default-argument recall() holds out too (A-2) -------------------------


@pytest.mark.asyncio
@patch("genesis.memory.retrieval.expand_query", new_callable=AsyncMock, return_value="q")
@patch("genesis.memory.retrieval.memory_links")
@patch("genesis.memory.retrieval.memory_crud")
@patch("genesis.memory.retrieval.qdrant_ops")
async def test_default_recall_holds_a_credential_entry_out(
    mock_qdrant, mock_crud, mock_links, _expand, ref_db
):
    def hit(mid, score, content):
        return {
            "id": mid,
            "score": score,
            "payload": {
                "content": content,
                "source_type": "memory",
                "memory_type": "episodic",
                "tags": [],
                "confidence": 0.8,
                "created_at": "2026-01-01T00:00:00+00:00",
                "retrieved_count": 0,
            },
        }

    mock_qdrant.search.return_value = [
        hit("m0", 0.95, "ordinary note"),
        hit("m1", 0.90, _CRED_TEXT),
        hit("m2", 0.85, "another note"),
    ]
    mock_crud.search_ranked = AsyncMock(return_value=[])
    mock_crud.batch_created_at = AsyncMock(return_value={})
    mock_links.count_links = AsyncMock(return_value=0)
    mock_links.batch_link_counts = AsyncMock(return_value={})
    mock_links.inter_candidate_links = AsyncMock(return_value=[])
    fn, seen = _reverse_of_sent()
    retriever, _ = _retriever(MagicMock(spec_set=["execute", "commit"]), fn)

    async def _snapshot(_db, entries):
        return await credential_snapshot(ref_db, entries)

    with patch("genesis.memory.neighbour_labels.credential_snapshot", _snapshot):
        results = await retriever.recall("q", limit=5)  # rerank not passed

    assert "m1" not in {d["id"] for d in seen["docs"]}
    assert "m1" in [r.memory_id for r in results]


# --- the recall grader and the corrective rerank (AM-3) ----------------------


def _routing_result(score: float) -> MagicMock:
    r = MagicMock()
    r.success = True
    r.content = f'{{"score": {score}, "rationale": "x"}}'
    return r


async def test_grader_never_sees_a_credential_entry(ref_db):
    results = [
        {"memory_id": "m0", "content": "ordinary note", "score": 0.2, "payload": {}},
        {"memory_id": "m1", "content": _CRED_TEXT, "score": 0.2, "payload": {}},
    ]
    router = MagicMock()
    router.route_call = AsyncMock(return_value=_routing_result(0.9))
    retriever = MagicMock()
    retriever.recall = AsyncMock(return_value=[])

    with patch.object(corrective, "_log", new=AsyncMock()):
        out = await corrective.maybe_correct_recall(
            query="q",
            results=results,
            retriever=retriever,
            db=ref_db,
            path="memory",
            router=router,
        )

    prompts = [c.kwargs["messages"][0]["content"] for c in router.route_call.await_args_list]
    assert len(prompts) == 1
    assert all(_FAKE_SECRET not in p for p in prompts)
    assert [r["memory_id"] for r in out] == ["m0", "m1"]  # ungraded is kept


async def test_grader_lookup_failure_grades_nothing():
    db = MagicMock()
    db.execute_fetchall = AsyncMock(side_effect=RuntimeError("db gone"))
    results = [{"memory_id": "m0", "content": "note", "score": 0.2, "payload": {}}]
    router = MagicMock()
    router.route_call = AsyncMock(return_value=_routing_result(0.9))

    with patch.object(corrective, "_log", new=AsyncMock()):
        out = await corrective.maybe_correct_recall(
            query="q",
            results=results,
            retriever=MagicMock(),
            db=db,
            path="memory",
            router=router,
        )

    router.route_call.assert_not_called()
    assert out is results


async def test_corrective_rerank_holds_a_credential_entry_in_place(ref_db, monkeypatch):
    monkeypatch.setattr("genesis.memory.graph_expansion.reranker_enabled", lambda: True)
    seen: dict = {}

    class _Reranker:
        async def rerank(self, query, docs, *, top_k):
            seen["docs"] = docs
            return [{"id": d["id"], "score": 1.0} for d in reversed(docs)]

        async def close(self):
            pass

    monkeypatch.setattr("genesis.memory.reranker.VoyageReranker", _Reranker)
    kept = [
        {"memory_id": "m0", "content": "note zero", "score": 0.5, "payload": {}},
        {"memory_id": "m1", "content": _CRED_TEXT, "score": 0.4, "payload": {}},
        {"memory_id": "m2", "content": "note two", "score": 0.3, "payload": {}},
    ]
    retriever = MagicMock()
    retriever.recall = AsyncMock(return_value=[])

    out = await corrective._augment(
        query="q", kept=kept, retriever=retriever, path="memory", db=ref_db
    )

    assert all(_FAKE_SECRET not in d["text"] for d in seen["docs"])
    assert [r["memory_id"] for r in out] == ["m2", "m1", "m0"]


# --- review fixes: FTS tag shape, empty payloads, the poor-match path ----------


@pytest.fixture
async def fts_db(ref_db):
    await ref_db.execute(
        "INSERT INTO memory_fts VALUES ('m-tagged', 'reference.credentials extraction_job wing:memory')"
    )
    await ref_db.execute("INSERT INTO memory_fts VALUES ('m-plain', 'router wing:memory')")
    await ref_db.commit()
    return ref_db


async def test_fts_tag_string_is_read_as_separate_tags(ref_db):
    payloads = {"m1": {"content": "lab notes", "tags": "credentials wing:memory"}}
    assert await credential_ids_among(ref_db, ["m1"], payloads) == {"m1"}


async def test_an_id_with_no_payload_tags_is_checked_against_stored_tags(fts_db):
    payloads = {"m-tagged": {"content": "lab notes"}, "m-plain": {"content": "router"}}
    assert await credential_ids_among(fts_db, list(payloads), payloads) == {"m-tagged"}
    payloads["m-tagged"]["tags"] = "[ ]"
    assert await credential_ids_among(fts_db, list(payloads), payloads) == {"m-tagged"}


async def test_stored_tag_lookup_uses_fts_search_and_requires_an_exact_tag(fts_db):
    statements = []
    await fts_db.set_trace_callback(statements.append)
    await fts_db.execute(
        "INSERT INTO memory_fts VALUES ('broad', 'archived:credentials credentialstore'),"
        " ('structured', '{\"credentials\":false}')"
    )
    assert await credential_ids_among(fts_db, ["m-tagged", "broad", "structured"]) == {"m-tagged"}
    tag_reads = [sql for sql in statements if "MATCH 'tags:credentials'" in sql]
    assert len(tag_reads) == 1
    assert "WHERE memory_fts MATCH 'tags:credentials'" in tag_reads[0]
    assert "WHERE knowledge_fts MATCH 'tags:credentials'" in tag_reads[0]


async def test_fts_only_candidate_tagged_as_credential_is_held_out(ref_db):
    fn, seen = _reverse_of_sent()
    retriever, _ = _retriever(ref_db, fn)
    fts = {
        "m0": {"content": "ordinary note", "tags": "wing:memory"},
        "m1": {"content": "lab login notes", "tags": "credentials wing:memory"},
        "m2": {"content": "another note", "tags": "wing:memory"},
    }
    out = await retriever._maybe_rerank(
        query="q",
        fused={"m0": 0.9, "m1": 0.8, "m2": 0.7},
        qdrant_by_id={},
        fts_by_id=fts,
        limit=5,
        rerank=True,
        stats={},
    )
    assert "m1" not in {d["id"] for d in seen["docs"]}
    assert sorted(out, key=out.get, reverse=True)[1] == "m1"


async def test_poor_match_path_keeps_a_held_entry(ref_db):
    results = [
        {"memory_id": "m0", "content": "off topic", "score": 0.2, "payload": {}},
        {"memory_id": "m1", "content": _CRED_TEXT, "score": 0.2, "payload": {}},
    ]
    router = MagicMock()
    router.route_call = AsyncMock(return_value=_routing_result(0.05))  # Incorrect
    aug = MagicMock(memory_id="m9", content="augmented", score=0.8, payload={})
    retriever = MagicMock()
    retriever.recall = AsyncMock(return_value=[aug])  # augmentation finds something

    with (
        patch.object(corrective, "_log", new=AsyncMock()),
        patch("genesis.memory.graph_expansion.reranker_enabled", lambda: False),
    ):
        out = await corrective.maybe_correct_recall(
            query="q",
            results=results,
            retriever=retriever,
            db=ref_db,
            path="memory",
            router=router,
        )

    ids = [r["memory_id"] for r in out]
    assert "m9" in ids  # the augmented result replaced the originals
    assert "m1" in ids  # and the ungraded held entry was kept with it
# --- AM-7: a stored credential value copied into an ordinary memory -----------


def test_carries_value_matches_long_values_anywhere_and_short_ones_as_tokens():
    values = frozenset({_FAKE_SECRET, "4821"})
    assert carries_value(f"note: x{_FAKE_SECRET}y", values)
    assert carries_value("door code 4821.", values)
    assert not carries_value("serial 948217", values)
    assert not carries_value("nothing here", values)
    assert not carries_value("door code 4821", frozenset())
    assert not carries_value("α4821", values)
    assert not carries_value("4821_β", values)
    assert carries_value("use red\n\t fox", frozenset({"red  fox"}))


async def test_stored_values_are_read_and_refreshed_when_a_credential_changes(ref_db):
    assert (await credential_snapshot(ref_db, []))[1] == frozenset({_FAKE_SECRET})
    await ref_db.execute(
        "UPDATE knowledge_units SET body = ? WHERE id = 'u-cred'",
        ("[reference.credentials] lab router\n\nValue: Pp9rotatedFake",),
    )
    await ref_db.commit()
    assert (await credential_snapshot(ref_db, []))[1] == frozenset({"Pp9rotatedFake"})


async def test_values_refresh_when_the_same_held_secret_changes_or_disappears(ref_db):
    await ref_db.execute(
        "UPDATE knowledge_units SET body = ?, secret_ref = 'held' WHERE id = 'u-cred'",
        (f"[reference.credentials] lab router\n\nValue: {SECRET_PLACEHOLDER}",),
    )
    assert (await credential_snapshot(ref_db, []))[1] == frozenset()
    await ref_db.execute("INSERT INTO reference_secrets VALUES ('held', 'red   maple')")
    assert (await credential_snapshot(ref_db, []))[1] == frozenset({"red maple"})
    await ref_db.execute("UPDATE reference_secrets SET value = 'blue fern' WHERE id = 'held'")
    assert (await credential_snapshot(ref_db, []))[1] == frozenset({"blue fern"})
    await ref_db.execute("DELETE FROM reference_secrets WHERE id = 'held'")
    assert (await credential_snapshot(ref_db, []))[1] == frozenset()


async def test_an_ordinary_memory_carrying_a_stored_value_is_held_in_place(ref_db):
    fused, qbi = _candidates(5)
    qbi["m2"] = {"payload": {"content": f"copied while debugging: {_FAKE_SECRET} works"}}
    fn, seen = _reverse_of_sent()
    retriever, _ = _retriever(ref_db, fn)
    stats: dict = {}

    out = await _rerank(retriever, fused, qbi, stats=stats)

    assert "m2" not in {d["id"] for d in seen["docs"]}
    assert all(_FAKE_SECRET not in d["text"] for d in seen["docs"])
    assert sorted(out, key=out.get, reverse=True)[2] == "m2"
    assert stats["rerank_held_out_value"] == 1


async def test_scrubbed_representation_is_checked_for_values_revealed_by_reserialization(ref_db):
    await ref_db.execute(
        "UPDATE knowledge_units SET body = ? WHERE id = 'u-cred'",
        ("[reference.credentials] note\n\nValue: maple orchard",),
    )
    escaped = r'{"note":"maple \u006frchard","password":"synthetic-password"}'
    values = (await credential_snapshot(ref_db, []))[1]
    assert not carries_value(escaped, values)
    scrubbed, failed = scrub.scrub_text(escaped)
    assert not failed and carries_value(scrubbed, values)

    fused, qbi = _candidates(2)
    qbi["m1"]["payload"]["content"] = escaped
    fn, sent = _reverse_of_sent()
    retriever, _ = _retriever(ref_db, fn)
    stats = {}
    assert "m1" in await _rerank(retriever, fused, qbi, stats=stats)
    assert [d["id"] for d in sent["docs"]] == ["m0"]
    assert stats["rerank_held_out_value"] == 1
    sent.clear()
    await retriever._maybe_rerank(
        query=escaped, fused=fused, qdrant_by_id=qbi, fts_by_id={}, limit=5, rerank=True, stats=stats,
    )
    assert not sent
    assert stats["rerank_skipped_query_holds_value"]
    assert await corrective.prepare_outbound(ref_db, "q", [{"content": escaped}]) == ("q", [None])
    assert await corrective.prepare_outbound(ref_db, escaped, [{"content": "eligible"}]) is None


async def test_a_query_carrying_a_stored_value_sends_nothing(ref_db):
    fused, qbi = _candidates(3)
    rerank_fn = AsyncMock(return_value=[])
    retriever, _ = _retriever(ref_db, rerank_fn)
    stats: dict = {}

    out = await retriever._maybe_rerank(
        query=f"is {_FAKE_SECRET} still the router password",
        fused=dict(fused),
        qdrant_by_id=qbi,
        fts_by_id={},
        limit=5,
        rerank=True,
        stats=stats,
    )

    rerank_fn.assert_not_called()
    assert out == fused
    assert stats["rerank_skipped_query_holds_value"] is True


async def test_a_failing_scrub_keeps_the_recall_and_sends_nothing(ref_db, monkeypatch):
    def boom(_text):
        raise ValueError("scrubber bug")

    monkeypatch.setattr(scrub, "scrub_text", boom)
    fused, qbi = _candidates(3)
    rerank_fn = AsyncMock(return_value=[])
    retriever, _ = _retriever(ref_db, rerank_fn)
    stats: dict = {}

    out = await _rerank(retriever, fused, qbi, stats=stats)

    rerank_fn.assert_not_called()
    assert out == fused
    assert stats["rerank_skipped_holdout_error"] is True


async def test_grader_never_sees_a_copied_stored_value(ref_db):
    results = [
        {"memory_id": "m0", "content": "ordinary note", "score": 0.2, "payload": {}},
        {"memory_id": "m1", "content": f"copy: {_FAKE_SECRET}", "score": 0.2, "payload": {}},
    ]
    router = MagicMock()
    router.route_call = AsyncMock(return_value=_routing_result(0.9))

    with patch.object(corrective, "_log", new=AsyncMock()):
        out = await corrective.maybe_correct_recall(
            query="q",
            results=results,
            retriever=MagicMock(),
            db=ref_db,
            path="memory",
            router=router,
        )

    prompts = [c.kwargs["messages"][0]["content"] for c in router.route_call.await_args_list]
    assert len(prompts) == 1
    assert _FAKE_SECRET not in prompts[0]
    assert [r["memory_id"] for r in out] == ["m0", "m1"]


async def test_queued_grade_keeps_memory_whose_value_became_a_credential(ref_db):
    value = "invented rotating marker"
    results = [
        {"memory_id": f"m{i}", "content": text, "score": 0.2}
        for i, text in enumerate(["first", "second", "third", value])
    ]
    started = asyncio.Event()
    resume = asyncio.Event()
    sent = []

    async def route_call(**kwargs):
        if authorize := kwargs.get("before_attempt"):
            await authorize()
        sent.append(kwargs["messages"][0]["content"])
        if len(sent) == 3:
            started.set()
        await resume.wait()
        return _routing_result(0.05)

    router = MagicMock(route_call=AsyncMock(side_effect=route_call))
    augment = AsyncMock(side_effect=lambda **kwargs: kwargs["kept"])
    with patch.object(corrective, "_log", AsyncMock()), patch.object(corrective, "_augment", augment):
        task = asyncio.create_task(corrective.maybe_correct_recall(
            query="sample question", results=results, retriever=MagicMock(), db=ref_db, router=router, path="memory",
        ))
        try:
            await asyncio.wait_for(started.wait(), 3)
            await ref_db.execute(
                "UPDATE knowledge_units SET body = ? WHERE id = 'u-cred'",
                (f"[reference.credentials] fixture\n\nValue: {value}",),
            )
        finally:
            resume.set()
            out = await asyncio.wait_for(task, 5)

    assert len(sent) == 3
    assert out == [results[-1]]
    assert augment.await_args.kwargs["kept"] == [results[-1]]


async def test_corrective_replacement_keeps_an_original_tagged_during_augmentation(ref_db):
    results = [{"memory_id": f"m{i}", "content": f"fixture {i}", "score": 0.2} for i in range(5)]
    await ref_db.execute(
        "INSERT INTO knowledge_units VALUES ('late-unit', 'm4', 'general', 'fixture', 'doc', NULL)"
    )
    router = MagicMock(route_call=AsyncMock(return_value=_routing_result(0.05)))

    async def augment(**kwargs):
        await ref_db.execute("INSERT INTO knowledge_fts VALUES ('late-unit', 'credentials')")
        return [{"memory_id": "replacement", "content": "ordinary fixture"}]

    with patch.object(corrective, "_log", AsyncMock()), patch.object(corrective, "_augment", augment):
        out = await corrective.maybe_correct_recall(
            query="fixture question", results=results, retriever=MagicMock(),
            db=ref_db, router=router, path="memory",
        )
    assert out is results


async def test_corrective_keeps_low_grade_item_tagged_before_high_grade_returns(ref_db):
    results = [
        {"memory_id": "m0", "content": "low grade fixture", "score": 0.2},
        {"memory_id": "m1", "content": "high grade fixture", "score": 0.2},
    ]
    await ref_db.execute(
        "INSERT INTO knowledge_units VALUES ('late-unit', 'm0', 'general', 'fixture', 'doc', NULL)"
    )
    low_graded = asyncio.Event()

    async def route_call(**kwargs):
        await kwargs["before_attempt"]()
        if "low grade fixture" in kwargs["messages"][0]["content"]:
            low_graded.set()
            return _routing_result(0.05)
        await low_graded.wait()
        await ref_db.execute("INSERT INTO knowledge_fts VALUES ('late-unit', 'credentials')")
        return _routing_result(0.9)

    router = MagicMock(route_call=AsyncMock(side_effect=route_call))
    calibration = AsyncMock()
    with patch.object(corrective, "_log", calibration):
        out = await corrective.maybe_correct_recall(
            query="fixture question", results=results, retriever=MagicMock(),
            db=ref_db, router=router, path="memory",
        )

    assert out is results
    assert calibration.await_args.kwargs["bucket"] == "Correct"
    assert calibration.await_args.kwargs["action_taken"] == "skipped_held_occurrence_lost"


@pytest.mark.parametrize(("value", "held"), [("prefix Memory content: suffix", True), ("Memory content", False)])
async def test_whole_prompt_matching_accounts_for_public_scaffold(ref_db, value, held):
    await ref_db.execute(
        "UPDATE knowledge_units SET body = ? WHERE id = 'u-cred'",
        (f"[reference.credentials] fixture\n\nValue: {value}",),
    )
    prepared = await corrective.prepare_outbound(
        ref_db, "prefix", [{"content": "suffix"}],
        wire_prompt=("Query: prefix\n\nMemory content: suffix", "Query: \n\nMemory content: "),
    )
    assert (prepared is None) is held


async def test_corrective_preparation_deadline_returns_without_calibration_db_wait(ref_db, monkeypatch, caplog):
    release = asyncio.Event()
    settled = asyncio.Event()
    monkeypatch.setattr(corrective, "_OUTBOUND_PREPARATION_S", 0.01)

    async def blocked(*args, **kwargs):
        await release.wait()
        settled.set()
        return "query", ["ordinary note"]

    results = [{"memory_id": "m1", "content": "ordinary note", "score": 0.2}]
    router = MagicMock(route_call=AsyncMock())
    with (
        caplog.at_level("INFO", logger=corrective.__name__),
        patch.object(corrective, "_prepare_outbound", side_effect=blocked),
        patch.object(corrective, "_log", AsyncMock()) as calibration,
    ):
        try:
            out = await asyncio.wait_for(corrective.maybe_correct_recall(
                query="query", results=results, retriever=MagicMock(), db=ref_db, router=router, path="memory",
            ), 2)
            assert out is results
            assert not settled.is_set()
            calibration.assert_not_awaited()
            assert "Recall send skipped_holdout_timeout" in caplog.messages
        finally:
            release.set()
            await asyncio.wait_for(settled.wait(), 2)
    router.route_call.assert_not_awaited()


async def test_duplicate_ids_each_get_their_own_credential_test(ref_db):
    # Same id twice: the first is a credential by its header only, the second is
    # ordinary. The second payload must not vouch for the first.
    header_only = _CRED_TEXT.replace(_FAKE_SECRET, _OTHER_SECRET)
    items = [
        {"memory_id": "dup", "content": header_only, "payload": {}},
        {"memory_id": "dup", "content": "ordinary note", "payload": {}},
    ]
    out = await corrective.prepare_outbound(ref_db, "q", items)
    assert out is not None
    assert out[1][0] is None
    assert out[1][1] == "ordinary note"


async def test_duplicate_uses_missing_tag_fallback_only_on_the_untagged_occurrence(fts_db):
    items = [
        {"memory_id": "m-tagged", "content": "ordinary text"},
        {"memory_id": "m-tagged", "content": "has tags", "payload": {"tags": ["wing:memory"]}},
    ]
    assert await corrective.prepare_outbound(fts_db, "q", items) == ("q", [None, "has tags"])


@pytest.mark.parametrize("identity", ["unit", "vector"])
async def test_knowledge_fts_credential_tag_holds_a_copy_with_default_tags(ref_db, identity):
    await ref_db.execute(
        "INSERT INTO knowledge_units VALUES ('unit', 'vector', 'general', 'fixture', 'doc', NULL)"
    )
    await ref_db.execute("INSERT INTO knowledge_fts VALUES ('unit', 'credentials')")
    item = {"memory_id": identity, "content": "fictional fact", "payload": {"tags": ["general"]}}

    assert await corrective.prepare_outbound(ref_db, "sample question", [item]) == (
        "sample question", [None],
    )


@pytest.mark.parametrize("source", ["vector-payload", "vector-index", "knowledge-index", "knowledge-fts"])
async def test_knowledge_recall_preserves_credential_evidence_through_projection(ref_db, source):
    tool = import_module("genesis.mcp.memory.knowledge")

    held_text = "synthetic notes with credential evidence only in tags"
    await ref_db.execute(
        "INSERT INTO knowledge_units VALUES ('unit', 'vector', 'general', 'fixture', 'doc', NULL)"
    )
    if source == "vector-index":
        await ref_db.execute("INSERT INTO memory_fts VALUES ('vector', 'credentials')")
    if source == "knowledge-index":
        await ref_db.execute("INSERT INTO knowledge_fts VALUES ('unit', 'credentials')")
    await ref_db.commit()

    def hit(mid, body, tags=None):
        return SimpleNamespace(
            memory_id=mid, content=body, score=0.2, retrieval_score=0.2,
            source="fixture", source_pipeline=None, origin_class=None,
            payload={"tags": tags},
        )

    vector_hits = [hit("ordinary", "sendable note")]
    if source == "knowledge-fts":
        fts = [{"unit_id": "unit", "body": held_text, "tags": "credentials", "source_pipeline": "surplus"}]
    else:
        fts = []
        vector_hits.append(hit("vector", held_text, ["credentials"] if source == "vector-payload" else None))
    retriever = SimpleNamespace(recall=AsyncMock(return_value=vector_hits))
    runtime = SimpleNamespace(
        _db=ref_db, _require_init=lambda: None, _retriever=retriever,
        knowledge=SimpleNamespace(
            get_by_qdrant_ids=AsyncMock(return_value={"vector": [{"id": "unit"}]}),
            search_fts=AsyncMock(return_value=fts),
        ),
    )
    router = MagicMock(route_call=AsyncMock(return_value=_routing_result(0.9)))
    with (
        patch.object(tool, "_memory_mod", return_value=runtime),
        patch.object(tool.immunity_shadow, "record_would_block", new=AsyncMock()),
        patch.object(corrective, "_resolve_router", return_value=router),
        patch.object(corrective, "_log", new=AsyncMock()),
    ):
        results = await tool.knowledge_recall("q", min_score=0)
    assert {r["unit_id"] for r in results} == {"unit", "ordinary"}
    assert all("_ranking_tags" not in r for r in results)
    router.route_call.assert_awaited_once()
    prompt = router.route_call.await_args.kwargs["messages"][0]["content"]
    assert "sendable note" in prompt
    assert held_text not in prompt


async def test_rate_denial_precedes_outbound_preparation(ref_db):
    retriever, reranker = _retriever(ref_db, AsyncMock())
    retriever._rerank_gate = MagicMock(try_acquire=AsyncMock(return_value=False))
    retriever._outbound_rerank_docs = AsyncMock(side_effect=AssertionError("unexpected hold-out work"))
    fused, qbi = _candidates(3)
    stats = {}
    assert await _rerank(retriever, fused, qbi, stats=stats) == fused
    retriever._outbound_rerank_docs.assert_not_awaited()
    reranker.rerank.assert_not_awaited()
    assert stats["rerank_skipped_ratelimited"]


async def test_holdout_deadline_returns_while_worker_remains_busy_and_never_sends(ref_db, monkeypatch):
    entered, done = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    real = scrub.scrub_text

    def blocked(text):
        if text == "where is the lab router":
            loop.call_soon_threadsafe(entered.set)
            try:
                assert release.wait(5)
            finally:
                loop.call_soon_threadsafe(done.set)
        return real(text)

    monkeypatch.setattr(scrub, "scrub_text", blocked)
    retriever, reranker = _retriever(ref_db, AsyncMock())
    retriever._rerank_breaker = MagicMock()
    fused, qbi = _candidates(3)
    stats = {}
    recall = asyncio.create_task(_rerank(retriever, fused, qbi, stats=stats, timeout_s=0.3))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        await asyncio.sleep(0)
        assert not done.is_set()
        assert await asyncio.wait_for(recall, 2) == fused
        assert stats["rerank_skipped_holdout_timeout"]
        retriever._rerank_breaker.record_failure.assert_not_called()
        assert not done.is_set()
    finally:
        release.set()
    await asyncio.wait_for(done.wait(), 2)
    for _ in range(4):
        await asyncio.wait_for(retriever._rerank_preparations.acquire(), 2)
    for _ in range(4):
        retriever._rerank_preparations.release()
    reranker.rerank.assert_not_awaited()


async def test_holdout_deadline_retains_the_busy_sqlite_checkout(file_db, monkeypatch):
    from genesis.db.connection import ReadConnectionPool, ReadPoolClosed
    from genesis.memory import neighbour_labels

    paths = await file_db.execute_fetchall("PRAGMA database_list")
    path = next(row[2] for row in paths if row[1] == "main")
    pool = ReadConnectionPool(path, size=1, checkout_timeout_s=0.05)
    await pool.open()
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()

    def blocked_read():
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return 1

    async def read_snapshot(db, entries):
        await db.execute_fetchall("SELECT pause_holdout()")
        return [False] * len(entries), frozenset()

    monkeypatch.setattr(neighbour_labels, "credential_snapshot", read_snapshot)
    retriever, reranker = _retriever(file_db, AsyncMock())
    retriever._read_pool = pool
    fused, qbi = _candidates(3)
    stats = {}
    try:
        async with pool.acquire() as ro:
            await ro.create_function("pause_holdout", 0, blocked_read)
        recall = asyncio.create_task(_rerank(retriever, fused, qbi, stats=stats, timeout_s=0.3))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            assert await asyncio.wait_for(recall, 2) == fused
            assert stats["rerank_skipped_holdout_timeout"]
            with pytest.raises(ReadPoolClosed):
                async with pool.acquire():
                    pytest.fail("a physical read still owns the only checkout")
        finally:
            release.set()
        for _ in range(4):
            await asyncio.wait_for(retriever._rerank_preparations.acquire(), 2)
        reranker.rerank.assert_not_awaited()
        async with pool.acquire() as ro:
            assert (await ro.execute_fetchall("SELECT 1"))[0][0] == 1
    finally:
        release.set()
        await pool.close()


async def test_rerank_distinguishes_all_held_from_a_query_skip(ref_db):
    retriever, reranker = _retriever(ref_db, AsyncMock())
    fused, qbi = _candidates(2)
    for hit in qbi.values():
        hit["payload"]["content"] = _CRED_TEXT
    stats = {}
    assert await _rerank(retriever, fused, qbi, stats=stats) == fused
    reranker.rerank.assert_not_awaited()
    assert stats["rerank_skipped_all_held_out"]
    assert stats["rerank_held_out"] == 2


@pytest.mark.parametrize("loss", [None, "dedup", "cap"])
async def test_poor_grades_preserve_held_occurrences_beyond_grading_slots(ref_db, loss):
    originals = [{"memory_id": f"poor-{i}", "content": "off topic", "score": 0.2} for i in range(4)]
    held = {"memory_id": "held", "content": _CRED_TEXT, "score": 0.2}
    if loss == "dedup":
        originals += [held, held]
    elif loss == "cap":
        originals += [dict(held, memory_id=f"held-{i}") for i in range(11)]
    else:
        originals.append(held)
    new = MagicMock(memory_id="replacement", content="better", score=0.8, payload={})
    retriever = MagicMock(recall=AsyncMock(return_value=[new]))
    router = MagicMock(route_call=AsyncMock(return_value=_routing_result(0.05)))
    with (
        patch.object(corrective, "_log", new_callable=AsyncMock) as log,
        patch("genesis.memory.graph_expansion.reranker_enabled", lambda: False),
    ):
        out = await corrective.maybe_correct_recall(
            query="q", results=originals, retriever=retriever, db=ref_db, path="memory", router=router,
        )
    assert router.route_call.await_count == 4
    if loss:
        assert out is originals
        assert log.await_args.kwargs["action_taken"] == "skipped_held_occurrence_lost"
    else:
        assert out[0] is held
        assert out[1]["memory_id"] == "replacement"


async def test_corrective_records_all_grading_slots_held(ref_db):
    originals = [{"memory_id": "held", "content": _CRED_TEXT, "score": 0.2}]
    router = MagicMock(route_call=AsyncMock())
    with patch.object(corrective, "_log", new_callable=AsyncMock) as log:
        out = await corrective.maybe_correct_recall(
            query="q", results=originals, retriever=MagicMock(), db=ref_db, path="memory", router=router,
        )
    assert out is originals
    router.route_call.assert_not_awaited()
    assert log.await_args.kwargs["action_taken"] == "skipped_all_held_out"


async def test_corrective_records_no_results_separately_from_grader_failure(ref_db):
    router = MagicMock(route_call=AsyncMock())
    with patch.object(corrective, "_log", new_callable=AsyncMock) as log:
        assert await corrective.maybe_correct_recall(
            query="q", results=[], retriever=MagicMock(), db=ref_db, path="memory", router=router,
        ) == []
    router.route_call.assert_not_awaited()
    assert log.await_args.kwargs["action_taken"] == "skipped_no_results"


# --- AM-6: the web fallback sends the scrubbed query ---------------------------


async def test_web_fallback_gets_the_scrubbed_query(ref_db):
    from genesis.mcp.health import web_tools

    results = [{"memory_id": "m0", "content": "off topic", "score": 0.2, "payload": {}}]
    router = MagicMock()
    router.route_call = AsyncMock(return_value=_routing_result(0.05))  # Incorrect
    retriever = MagicMock()
    retriever.recall = AsyncMock(return_value=[])
    search = AsyncMock(return_value={"results": [{"url": "https://fixture.example/router"}]})
    fetch = AsyncMock(return_value={"content": "Public router manual."})
    reranker = MagicMock(rerank=AsyncMock(return_value=[]), close=AsyncMock())

    with (
        patch.object(corrective, "_log", new=AsyncMock()),
        patch.object(web_tools, "_impl_web_search", search),
        patch.object(web_tools, "_impl_web_fetch", fetch),
        patch("genesis.memory.reranker.VoyageReranker", return_value=reranker),
        patch("genesis.memory.graph_expansion.reranker_enabled", lambda: True),
    ):
        await corrective.maybe_correct_recall(
            query=f"what is password: {_OTHER_SECRET}",
            results=results,
            retriever=retriever,
            db=ref_db,
            path="knowledge",
            router=router,
        )

    search.assert_awaited_once()
    sent_query = search.await_args.args[0]
    assert _OTHER_SECRET not in sent_query
    assert "password" in sent_query  # the rest of the question still goes
    chunk_call = reranker.rerank.await_args_list[0]
    assert chunk_call.args == (sent_query, [{"id": "0", "text": "Public router manual."}])


async def test_web_fallback_rechecks_authorization_after_lookup_changes(ref_db):
    from genesis.mcp.health import web_tools

    query = "maple orchard"
    assert await corrective.prepare_outbound(ref_db, query, []) is not None
    await ref_db.execute(
        "UPDATE knowledge_units SET body = ? WHERE id = 'u-cred'",
        (f"[reference.credentials] fixture\n\nValue: {query}",),
    )
    with patch.object(web_tools, "_impl_web_search", new_callable=AsyncMock) as search:
        assert await corrective._web_augment(query, db=ref_db) == []
    search.assert_not_awaited()


@pytest.mark.parametrize("after", ["tinyfish", "searxng"])
async def test_web_search_stops_fallback_after_a_reference_change(ref_db, monkeypatch, after):
    from genesis.mcp.health import web_tools
    from genesis.web.search import WebSearcher

    query = "fictional rotating label"
    searcher = WebSearcher()
    monkeypatch.setenv("API_KEY_BRAVE", "synthetic-key")
    brave = AsyncMock()

    async def rotate():
        await ref_db.execute(
            "UPDATE knowledge_units SET body = ? WHERE id = 'u-cred'",
            (f"[reference.credentials] fixture\n\nValue: {query}",),
        )

    async def tinyfish(*args, **kwargs):
        if after == "tinyfish":
            await rotate()
        return None, "fixture miss"

    async def searxng(*args):
        await rotate()
        raise ValueError("fixture miss")

    try:
        with (
            patch.object(web_tools, "_tinyfish_search_with_reason", side_effect=tinyfish) as primary,
            patch.object(web_tools, "_get_searcher", return_value=searcher),
            patch.object(searcher, "_search_searxng", side_effect=searxng) as fallback,
            patch.object(searcher, "_search_brave", brave),
        ):
            assert await corrective._web_augment(query, db=ref_db) == []
    finally:
        await searcher._client.aclose()

    primary.assert_awaited_once()
    assert fallback.await_count == int(after == "searxng")
    brave.assert_not_awaited()


@pytest.mark.parametrize(
    ("checked", "skip_reason", "held_count"),
    [
        (None, "skipped_holdout_check_failed", 0),
        (("authorized query", [None, None]), "skipped_all_held_out", 2),
        (("authorized query", [None, "Scrubbed paragraph."]), None, 1),
    ],
)
async def test_web_chunk_rerank_uses_latest_authorization_and_reports_holds(
    ref_db, caplog, checked, skip_reason, held_count,
):
    from genesis.mcp.health import web_tools

    query = "example query"
    fetch_text = "First paragraph.\n\nSecond paragraph."
    search = AsyncMock(return_value={"results": [{"url": "https://fixture.example/chunks"}]})
    fetch = AsyncMock(return_value={"content": fetch_text})
    prepare = AsyncMock(side_effect=[(query, []), checked])
    reranker = MagicMock(rerank=AsyncMock(return_value=[]), close=AsyncMock())

    with (
        caplog.at_level("INFO", logger=corrective.__name__),
        patch.object(web_tools, "_impl_web_search", search),
        patch.object(web_tools, "_impl_web_fetch", fetch),
        patch.object(corrective, "prepare_outbound", prepare),
        patch("genesis.memory.reranker.VoyageReranker", return_value=reranker),
    ):
        out = await corrective._web_augment(query, db=ref_db)

    assert out[0]["content"] == fetch_text
    reranker.close.assert_awaited_once()
    if skip_reason:
        reranker.rerank.assert_not_awaited()
        assert f"CRAG: web chunk rerank {skip_reason}" in caplog.messages
    else:
        reranker.rerank.assert_awaited_once()
        assert reranker.rerank.await_args.args == (
            "authorized query", [{"id": "1", "text": "Scrubbed paragraph."}],
        )
    if held_count:
        assert f"CRAG: web chunk rerank held {held_count} of 2 items" in caplog.messages


async def test_augment_without_a_web_query_skips_the_web():
    retriever = MagicMock()
    retriever.recall = AsyncMock(return_value=[])
    web = AsyncMock(return_value=[])
    with (
        patch.object(corrective, "_web_augment", web),
        patch("genesis.memory.graph_expansion.reranker_enabled", lambda: False),
    ):
        await corrective._augment(query="q", kept=[], retriever=retriever, path="knowledge")
    web.assert_not_awaited()


async def test_held_web_paragraph_remains_local_after_merged_rerank(ref_db):
    from genesis.mcp.health import web_tools

    query = "fictional manual"
    leading = "Ordinary background context for preparing a completely fictional routing manual. " * 2
    hidden = "[reference.credentials] fictional opaque paragraph datum"
    search = AsyncMock(return_value={"results": [{"url": "https://fixture.example/manual"}]})
    fetch = AsyncMock(return_value={"content": leading + "\n\n" + hidden})
    reranker = MagicMock(rerank=AsyncMock(return_value=[]), close=AsyncMock())
    retriever = MagicMock(recall=AsyncMock(return_value=[]))

    with (
        patch.object(web_tools, "_impl_web_search", search),
        patch.object(web_tools, "_impl_web_fetch", fetch),
        patch("genesis.memory.reranker.VoyageReranker", return_value=reranker),
        patch("genesis.memory.graph_expansion.reranker_enabled", lambda: True),
    ):
        out = await corrective._augment(
            query=query, kept=[], retriever=retriever, path="knowledge", db=ref_db, web_query=query,
        )

    assert hidden in out[0]["content"]
    reranker.rerank.assert_awaited_once_with(query, [{"id": "0", "text": leading.strip()}], top_k=3)


async def test_corrective_authorization_reads_committed_credentials_on_shared_writer(ref_db, tmp_path):
    from genesis.db.connection import get_db

    path = tmp_path / "authorization.db"
    async with aiosqlite.connect(path) as file_db:
        await ref_db.backup(file_db)
    shared = await get_db(path)
    items = [{"content": _FAKE_SECRET}, {"content": "ordinary fixture"}]
    try:
        await shared.execute("DELETE FROM knowledge_units WHERE id = 'u-cred'")
        assert shared.in_transaction
        prepared = await corrective.prepare_outbound(shared, "fixture query", items)
        assert prepared == ("fixture query", [None, "ordinary fixture"])
        await shared.rollback()
    finally:
        await shared.close()


async def test_pathless_shared_writer_cannot_authorize_from_a_transaction(ref_db):
    from genesis.db.connection import SerializedConnection

    shared = SerializedConnection(ref_db)
    items = [{"content": "ordinary fixture"}]
    assert await corrective.prepare_outbound(shared, "fixture query", items) == (
        "fixture query", ["ordinary fixture"],
    )
    await shared.execute("DELETE FROM knowledge_units WHERE id = 'u-cred'")
    assert await corrective.prepare_outbound(shared, "fixture query", items) is None
    await shared.rollback()


async def test_corrective_scrub_owns_database_preparation_until_shutdown_settles(tmp_path, monkeypatch):
    import threading

    from genesis.db.request_database import RequestDatabase
    from genesis.memory import neighbour_labels, reranker

    path = tmp_path / "recall.db"
    path.touch()
    db = RequestDatabase(path, max_units=1, max_background_units=1, max_background_jobs=1)
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()

    def scrub_text(text, *_args, **_kwargs):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5), "test did not release the scrub worker"
        return text, False

    monkeypatch.setattr(neighbour_labels, "credential_snapshot", AsyncMock(return_value=([False], frozenset())))
    monkeypatch.setattr(reranker, "outbound_text", scrub_text)
    caller = asyncio.create_task(corrective.prepare_outbound(db, "fixture query", [{"content": "fixture memory"}]))
    draining = None
    try:
        await asyncio.wait_for(started.wait(), 3)
        draining = asyncio.create_task(db.drain(grace_s=0))
        done, _ = await asyncio.wait({draining}, timeout=0.25)
        assert not done, "database shutdown returned while the scrub was physically in flight"
    finally:
        release.set()
        await asyncio.gather(caller, return_exceptions=True)
        if draining is not None:
            await asyncio.wait_for(draining, 5)
        else:
            await db.close()


async def test_rerank_cancels_send_if_credential_snapshot_changes_during_scrub(ref_db, monkeypatch):
    from genesis.memory import retrieval

    value = "invented rotated label"
    fused, qbi = _candidates(2)
    qbi["m0"]["payload"]["content"] = value
    original = retrieval.run_outbound_scrub

    async def rotate(db, fn):
        await ref_db.execute(
            "UPDATE knowledge_units SET body = ? WHERE id = 'u-cred'",
            (f"[reference.credentials] fixture\n\nValue: {value}",),
        )
        return await original(db, fn)

    monkeypatch.setattr(retrieval, "run_outbound_scrub", rotate)
    rerank = AsyncMock(return_value=[])
    retriever, _ = _retriever(ref_db, rerank)
    stats = {}

    assert await _rerank(retriever, fused, qbi, stats=stats) == fused
    assert stats["rerank_skipped_holdout_snapshot_changed"] is True
    rerank.assert_not_awaited()


async def test_default_rerank_has_a_local_capacity_skip(ref_db):
    fused, qbi = _candidates(2)
    rerank = AsyncMock(return_value=[])
    retriever, _ = _retriever(ref_db, rerank)
    retriever._rerank_preparations = asyncio.Semaphore(0)
    stats = {}

    assert await asyncio.wait_for(_rerank(retriever, fused, qbi, stats=stats), 0.5) == fused
    assert stats["rerank_skipped_holdout_capacity"] is True
    rerank.assert_not_awaited()
async def test_grader_gets_nothing_when_the_query_carries_a_stored_value(ref_db):
    results = [{"memory_id": "m0", "content": "ordinary note", "score": 0.2, "payload": {}}]
    router = MagicMock()
    router.route_call = AsyncMock(return_value=_routing_result(0.9))

    with patch.object(corrective, "_log", new=AsyncMock()):
        out = await corrective.maybe_correct_recall(
            query=f"is {_FAKE_SECRET} still the router password",
            results=results,
            retriever=MagicMock(),
            db=ref_db,
            path="memory",
            router=router,
        )

    router.route_call.assert_not_called()
    assert out is results
