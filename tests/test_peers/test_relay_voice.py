"""From authenticated peer send through scheduled projection and recall."""

import asyncio
from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from qdrant_client import QdrantClient, models

from genesis.db.crud import cc_sessions, memory, pending_embeddings
from genesis.memory.dream_cycle import SynthesisBlockedError, _synthesize_and_deprecate
from genesis.memory.embeddings import EmbeddingProvider
from genesis.memory.provenance import label_result_dicts
from genesis.memory.relay_voice import project_relay_voice
from genesis.memory.retrieval import HybridRetriever
from genesis.memory.store import MemoryStore
from genesis.peers.conversation import ConversationRefusal
from genesis.resilience.embedding_recovery import EmbeddingRecoveryWorker
from genesis.security.immunity import is_trusted_for_privileged_write
from tests.test_peers.test_conversation import (
    _text,
    incoming,
    message,
    sdk_client,
    sdk_send,
    sdk_settle,
    settle,
)
from tests.test_peers.test_conversation import bridge as bridge
from tests.test_peers.test_conversation import http_bridge as http_bridge

_TURN = "The synthetic periwinkle test is ready for tomorrow."


@pytest.mark.parametrize("decision", [None, "ask", "deny", "shared", "revoked"])
async def test_voice_marker_refused_before_execution(bridge, decision):
    if decision in {"shared", "revoked"}:
        await bridge.registry.grant("alpha", "owner_relay", "allow")
        if decision == "revoked":
            await bridge.registry.revoke("alpha")
        else:
            async with bridge.registry.transaction() as db:
                await db.execute("UPDATE peers SET same_owner=0 WHERE peer_id='alpha'")
            await bridge.registry.grant("alpha", "conversation_shared", "allow")
    elif decision:
        await bridge.registry.grant("alpha", "owner_relay", decision)
    with pytest.raises(ConversationRefusal) as denied:
        await bridge.service.send(
            bridge.identities["alpha"], incoming(message(voiceProvenance="owner_live_voice")),
        )
    assert denied.value.status == 403
    assert not await bridge.db.execute_fetchall("SELECT id FROM cc_sessions")
    assert not bridge.service._enriching
    bridge.invoker.run_streaming.assert_not_called()


async def test_voice_marker_grant_is_rechecked_after_preflight(bridge, monkeypatch):
    await bridge.registry.grant("alpha", "owner_relay", "allow")
    admit = bridge.service._admit

    async def revoke_then_admit(*args):
        await bridge.registry.grant("alpha", "owner_relay", "deny")
        return await admit(*args)

    monkeypatch.setattr(bridge.service, "_admit", revoke_then_admit)
    with pytest.raises(ConversationRefusal) as denied:
        await bridge.service.send(
            bridge.identities["alpha"], incoming(message(voiceProvenance="owner_live_voice")),
        )
    assert denied.value.status == 403
    assert not await bridge.db.execute_fetchall("SELECT id FROM cc_sessions")


async def _admitted(bridge, text=_TURN, **options):
    return await settle(bridge, await bridge.service.send(
        bridge.identities["alpha"],
        incoming(_text(message(voiceProvenance="owner_live_voice", **options), text)),
    ))


@pytest.mark.parametrize("reason", ["credential", "grant revoked"])
async def test_ineligible_voice_receipt_settles_without_a_memory(bridge, reason):
    await bridge.registry.grant("alpha", "owner_relay", "allow")
    text = "Synthetic card example 4111 1111 1111 1111" if reason == "credential" else _TURN
    accepted = await _admitted(bridge, text)
    if reason == "grant revoked":
        await bridge.registry.grant("alpha", "owner_relay", "deny")
    assert await project_relay_voice(bridge.db) == {"stored": 0, "skipped": 1, "errors": 0}
    assert await pending_embeddings.count_pending(bridge.db) == 0
    assert not await bridge.db.execute_fetchall("SELECT memory_id FROM memory_fts")
    row = await cc_sessions.get_by_id(bridge.db, accepted["id"])
    assert row["relay_voice_projection_state"] == "skipped"


async def test_voice_projection_transaction_rolls_back_and_retries(bridge, monkeypatch):
    from genesis.memory.extraction_job import _check_claim_duplicate

    await bridge.registry.grant("alpha", "owner_relay", "allow")
    accepted = await _admitted(bridge)
    original = pending_embeddings.create
    monkeypatch.setattr(pending_embeddings, "create", AsyncMock(side_effect=OSError))
    assert await project_relay_voice(bridge.db) == {"stored": 0, "skipped": 0, "errors": 1}
    row = await cc_sessions.get_by_id(bridge.db, accepted["id"])
    assert row["relay_voice_projection_state"] == "pending"
    assert not await bridge.db.execute_fetchall("SELECT memory_id FROM memory_fts")
    assert not await bridge.db.execute_fetchall("SELECT memory_id FROM memory_metadata")
    assert await pending_embeddings.count_pending(bridge.db) == 0

    monkeypatch.setattr(pending_embeddings, "create", original)
    counts = await asyncio.gather(project_relay_voice(bridge.db), project_relay_voice(bridge.db))
    assert sum(c["stored"] for c in counts) == 1
    assert sum(c["errors"] for c in counts) == 0
    assert await pending_embeddings.count_pending(bridge.db) == 1
    assert await memory.find_exact_duplicate(bridge.db, content=_TURN) is None
    assert not await _check_claim_duplicate(bridge.db, _TURN)


async def test_relay_voice_http_to_scheduled_keyword_and_vector_recall(http_bridge, monkeypatch):
    from genesis.mcp import memory as memory_mcp
    from genesis.mcp.memory.core import memory_expand, memory_recall
    from genesis.memory.extraction_job import run_extraction_cycle
    from genesis.surplus.jobs.runners import run_memory_extraction

    bridge, _, base, _ = http_bridge
    await bridge.registry.grant("alpha", "owner_relay", "allow")
    async with sdk_client(base) as (_, transport):
        original = _text(message(voiceProvenance="owner_live_voice"), _TURN)
        task = await sdk_send(transport, original)
        await sdk_settle(transport, task.id)
        assert (await sdk_send(transport, original)).id == task.id
        plain = await sdk_send(transport, _text(message(context=task.context_id), _TURN))
        await sdk_settle(transport, plain.id)

    # Same text and a spoofed tag under an ordinary store must not earn that ancestry.
    await memory.upsert(bridge.db, memory_id="ordinary", content=_TURN, tags="via:alpha")
    assert await pending_embeddings.count_pending(bridge.db) == 0
    db = bridge.db
    # The transcript-only path is the one history backfill and reference mining call.
    await run_extraction_cycle(
        db=db, store=AsyncMock(), router=AsyncMock(), transcript_dir=bridge.home,
        session_filter={task.id},
    )
    assert await pending_embeddings.count_pending(db) == 0

    bridge.runtime.paused = False
    sched = SimpleNamespace(
        _db=db, _event_bus=None, _extraction_router=AsyncMock(),
        _extraction_store=SimpleNamespace(linker=None),
    )
    await run_memory_extraction(sched)
    pending, = await pending_embeddings.query_pending(db)
    mid = pending["memory_id"]
    assert pending["source_session_id"] == task.id and pending["content"] == _TURN
    assert pending["tags"] == "via:alpha"
    assert not await db.execute_fetchall("SELECT id FROM learned_rules")

    qdrant = QdrantClient(location=":memory:", force_disable_check_same_thread=True)
    try:
        for collection in ("episodic_memory", "knowledge_base"):
            qdrant.create_collection(
                collection, vectors_config=models.VectorParams(size=2, distance=models.Distance.COSINE),
            )
        embedder = EmbeddingProvider(backends=[], cache_dir=None)
        embedder.embed = AsyncMock(return_value=[0.1, 0.2])
        retriever = HybridRetriever(embedding_provider=embedder, qdrant_client=qdrant, db=db)
        monkeypatch.setattr(memory_mcp, "_require_init", lambda: None)
        monkeypatch.setattr(memory_mcp, "_db", db)
        monkeypatch.setattr(memory_mcp, "_qdrant", qdrant)
        monkeypatch.setattr(memory_mcp, "_retriever", retriever)
        for expected_vector in (False, True):
            results = await retriever.recall(
                "periwinkle", source="episodic", rerank=False, expand_query_terms=False,
            )
            voice = next(r for r in results if r.memory_id == mid)
            assert voice.origin_class == "external_untrusted"
            assert not is_trusted_for_privileged_write(voice.origin_class)
            assert voice.source_session_id == task.id
            assert (voice.vector_rank is not None) is expected_vector
            outputs = label_result_dicts([asdict(r) for r in results])
            assert "owner via peer, via:alpha" in next(
                r["provenance"] for r in outputs if r["memory_id"] == mid
            )
            assert "owner via peer" not in next(
                r["provenance"] for r in outputs if r["memory_id"] == "ordinary"
            )
            recalled = await memory_recall(
                "periwinkle", source="episodic", mode="standard",
                include_graph=False, rerank=False, corrective=False,
            )
            actual = next(r for r in recalled if r["memory_id"] == mid)
            assert "owner via peer, via:alpha" in actual["provenance"]
            assert "<external-content" in actual["content"]
            if not expected_vector:
                worker = EmbeddingRecoveryWorker(db, embedder, qdrant, pace_per_min=0)
                assert await worker.drain_pending() == 1

        expanded = await memory_expand([mid], include_deprecated=False)
        assert "owner via peer, via:alpha" in expanded[0]["provenance"]

        store = MemoryStore(embedding_provider=embedder, qdrant_client=qdrant, db=db)
        router = SimpleNamespace(route_call=AsyncMock())
        with pytest.raises(SynthesisBlockedError, match="original attribution"):
            await _synthesize_and_deprecate(
                cluster=[
                    {"id": mid, "wing": "general", "room": "uncategorized", "payload": {}},
                    {"id": "ordinary", "wing": "general", "room": "uncategorized", "payload": {}},
                ],
                run_id="fixture", qdrant=qdrant, db=db, router=router, store=store,
            )
        router.route_call.assert_not_awaited()
        await store.delete(mid)
        assert await project_relay_voice(db) == {"stored": 0, "skipped": 0, "errors": 0}
        assert not await memory.get_by_id(db, mid)
        assert not await pending_embeddings.exists_for_memory(db, memory_id=mid)
        assert not qdrant.retrieve("episodic_memory", [mid])
    finally:
        qdrant.close()
