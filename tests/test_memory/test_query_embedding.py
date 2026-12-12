"""Recall query protection with disposable SQLite and a recording HTTP adapter."""

from __future__ import annotations

import asyncio
import json
import threading
from importlib import import_module
from unittest.mock import AsyncMock

import aiosqlite
import httpx
import pytest
from fastmcp import Client
from qdrant_client import QdrantClient

from genesis.db.connection import SerializedConnection
from genesis.db.crud import memory as memory_crud
from genesis.db.crud.knowledge import SECRET_PLACEHOLDER
from genesis.db.request_database import RequestDatabase
from genesis.db.schema import create_all_tables
from genesis.memory import drift, query_embedding, retrieval
from genesis.memory.embeddings import DeepInfraBackend, EmbeddingProvider, OllamaBackend
from genesis.memory.query_embedding import QueryEmbeddingWithheld, embed_recall_query
from genesis.qdrant.collections import ensure_collections

_FIXTURE_VALUE = "fixture clasp indigo"
_PLAIN_QUERY = "where are the garden notes"
_VECTOR = [0.1] * 1024
_STRUCTURED_QUERY = 'find notes about {"password": "fixture-only-field"}'
_SCRUBBED_QUERY = 'find notes about {"password": "[REDACTED]"}'


@pytest.fixture
async def wire_provider():
    bodies = []

    def record(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content)["input"][0])
        return httpx.Response(200, json={"data": [{"embedding": _VECTOR}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(record)) as http:
        provider = EmbeddingProvider(backends=[DeepInfraBackend(api_key="test-only", client=http)], cache_dir=None)
        yield provider, bodies


async def _credential(db, *, value=_FIXTURE_VALUE, held=True, unit_id="fixture"):
    secret = f"held-{unit_id}" if held else None
    if held:
        await db.execute(
            "INSERT INTO reference_secrets (id, value, created_at) VALUES (?, ?, '')",
            (secret, value),
        )
    else:
        # Recreate a row written before the split-value migration.
        await db.execute("DROP TRIGGER knowledge_units_credential_body_insert")
        await db.execute("DROP TRIGGER knowledge_units_secret_ref_insert")
    await db.execute(
        "INSERT INTO knowledge_units (id, project_type, domain, source_doc, concept, body, ingested_at, secret_ref) "
        "VALUES (?, 'reference', 'reference.credentials', '', ?, ?, '', ?)",
        (unit_id, unit_id, f"[reference.credentials] fixture\n\nValue: {SECRET_PLACEHOLDER if held else value}", secret),
    )
    await db.commit()


@pytest.mark.parametrize("held", [True, False])
async def test_withholds_committed_full_value_before_cache(wire_provider, held):
    provider, wire = wire_provider
    query = f"find {_FIXTURE_VALUE} in my notes"
    # Populate the cache before the value is held, so no HTTP alone is not proof.
    await provider.embed(query)
    async with aiosqlite.connect(":memory:") as db:
        await create_all_tables(db)
        await _credential(db, held=held)
        before = provider.cache_stats()["l1_hits"]
        with pytest.raises(QueryEmbeddingWithheld, match="stored_credential"):
            await embed_recall_query(provider, query, db=db)
        assert provider.cache_stats()["l1_hits"] == before
        assert wire == [query]
        with pytest.raises(QueryEmbeddingWithheld, match="stored_credential"):
            await embed_recall_query(provider, f"find {_FIXTURE_VALUE.replace(' ', chr(9))}", db=db)


_A_UMLAUT = "\N{LATIN SMALL LETTER A WITH DIAERESIS}"


@pytest.mark.parametrize(
    "value",
    [
        'fixture "clasp" indigo',
        "fixture\\clasp\\indigo",
        "fixture\nclasp\tindigo-\u00e4",
        # Spellings canonical_text would alter beyond the escape itself.
        "fixture-clasp-\N{GRINNING FACE}-indigo",
        f"fix%41ture-clasp-{_A_UMLAUT}",
        f"fix&amp;ture-clasp-{_A_UMLAUT}",
        "fixture-clas\N{COMBINING ACUTE ACCENT}p",
        "fixture-\N{HALFWIDTH KATAKANA LETTER A}clasp",
        "fixture\N{FULLWIDTH LATIN CAPITAL LETTER A}clasp",
        "fix" + "\\" + f"u0041ture-{_A_UMLAUT}",
        "fixture\x01clasp",
        "fixture-\N{TAG LATIN CAPITAL LETTER A}-clasp",
    ],
)
async def test_value_inside_a_json_string_never_reaches_the_provider(wire_provider, value):
    provider, wire = wire_provider
    async with aiosqlite.connect(":memory:") as db:
        await create_all_tables(db)
        await _credential(db, value=value)
        for query in (
            "find " + json.dumps({"snippet": value}),
            "find " + json.dumps(json.dumps({"snippet": value})),
            "find " + repr(value),
        ):
            with pytest.raises(QueryEmbeddingWithheld, match="stored_credential"):
                await embed_recall_query(provider, query, db=db)
        clean = "find " + json.dumps({"snippet": "garden notes"})
        assert await embed_recall_query(provider, clean, db=db) == _VECTOR
    assert wire == [clean]


async def test_over_length_query_is_withheld_not_truncated(wire_provider):
    provider, wire = wire_provider
    limit = query_embedding._MAX_QUERY_CHARS
    at_limit = ("garden notes " * limit)[:limit]
    async with aiosqlite.connect(":memory:") as db:
        await create_all_tables(db)
        await _credential(db)
        with pytest.raises(QueryEmbeddingWithheld, match="query_too_long"):
            await embed_recall_query(provider, at_limit + "x", db=db)
        assert await embed_recall_query(provider, at_limit, db=db) == _VECTOR
    assert wire == [at_limit]


async def test_short_value_matches_whole_tokens_and_clean_query_supports_cache(wire_provider):
    provider, wire = wire_provider
    async with aiosqlite.connect(":memory:") as db:
        await create_all_tables(db)
        await _credential(db, value="ivy")
        assert await embed_recall_query(provider, _PLAIN_QUERY, db=db) == _VECTOR
        assert await embed_recall_query(provider, _PLAIN_QUERY, db=db) == _VECTOR
        assert await embed_recall_query(provider, "find the private notes", db=db) == _VECTOR
        with pytest.raises(QueryEmbeddingWithheld, match="stored_credential"):
            await embed_recall_query(provider, "find ivy's note", db=db)
    assert wire == [_PLAIN_QUERY, "find the private notes"]


async def test_prepared_text_is_shared_by_primary_and_backend_fallback(monkeypatch):
    wire = []

    def record(request):
        if request.method == "GET":
            return httpx.Response(200)
        body = json.loads(request.content)["input"]
        wire.append(body if isinstance(body, str) else body[0])
        if request.url.host != "ollama.invalid":
            return httpx.Response(503)
        return httpx.Response(200, json={"embeddings": [_VECTOR]})

    monkeypatch.setattr(query_embedding.scrub, "scrub_text", lambda _query: (_PLAIN_QUERY, False))
    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(record)) as http,
        aiosqlite.connect(":memory:") as db,
    ):
        provider = EmbeddingProvider(
            backends=[DeepInfraBackend(api_key="test-only", client=http),
                      OllamaBackend(url="http://ollama.invalid", client=http)],
            cache_dir=None,
        )
        await create_all_tables(db)
        await _credential(db)
        assert await embed_recall_query(provider, "synthetic unprepared text", db=db) == _VECTOR
        with pytest.raises(QueryEmbeddingWithheld, match="stored_credential"):
            await embed_recall_query(provider, _FIXTURE_VALUE, db=db)
        monkeypatch.setattr(query_embedding.scrub, "scrub_text", lambda _query: (_FIXTURE_VALUE, False))
        with pytest.raises(QueryEmbeddingWithheld, match="protected_query"):
            await embed_recall_query(provider, _PLAIN_QUERY, db=db)
    assert wire == [_PLAIN_QUERY, _PLAIN_QUERY]


async def test_live_hybrid_and_both_drift_stages_guard_embedding(wire_provider, monkeypatch, caplog):
    provider, wire = wire_provider
    monkeypatch.setattr(retrieval, "spawn_database_task", lambda _db, task, **_options: task.close())
    candidates = [{"memory_id": "fixture-hit", "rank": -1}]
    monkeypatch.setattr(drift.memory_crud, "search_ranked", AsyncMock(return_value=candidates))
    monkeypatch.setattr(drift, "_identify_clusters", AsyncMock(return_value=(None, None)))
    drilldown = AsyncMock(wraps=drift._local_drilldown)
    monkeypatch.setattr(drift, "_local_drilldown", drilldown)

    async with aiosqlite.connect(":memory:") as db:
        db.row_factory = aiosqlite.Row
        await create_all_tables(db)
        await _credential(db)
        retriever = retrieval.HybridRetriever(embedding_provider=provider, qdrant_client=None, db=db)
        assert await retriever._embed_query(_PLAIN_QUERY) == (_VECTOR, True)
        with caplog.at_level("DEBUG"):
            assert await retriever._embed_query(_FIXTURE_VALUE) == (None, False)
            await drift.drift_recall(_FIXTURE_VALUE, db=db, qdrant_client=None, embedding_provider=provider)
        drilldown.assert_awaited_once()
        assert wire == [_PLAIN_QUERY]
        refusals = [r.getMessage() for r in caplog.records if r.name in {retrieval.__name__, drift.__name__}]
        assert sum("stored_credential" in message for message in refusals) == 3
        assert all(_FIXTURE_VALUE not in message for message in refusals)


async def test_mcp_and_proactive_recall_at_the_embedding_wire(tmp_path, wire_provider, monkeypatch):
    from genesis.mcp import memory
    from genesis.memory.proactive import proactive_context

    provider, wire = wire_provider
    path = tmp_path / "mcp-recall ?#.sqlite"
    async with aiosqlite.connect(path) as db:
        await db.execute("PRAGMA journal_mode=WAL")
        await create_all_tables(db)
        await _credential(db)
        await memory_crud.create(db, memory_id="keyword-hit", content=f"Notes about {_FIXTURE_VALUE}")

    for name in ("_db", "_qdrant", "_store", "_retriever", "_user_model_evolver",
                 "_bookmark_mgr", "_process_pending_bookmarks"):
        monkeypatch.setattr(memory, name, getattr(memory, name))
    monkeypatch.setattr(memory.mcp, "middleware", list(memory.mcp.middleware))
    facade = RequestDatabase(path, max_units=2, max_background_units=1, max_background_jobs=4)
    qdrant = QdrantClient(":memory:")
    try:
        ensure_collections(qdrant)
        memory.init(db=facade, qdrant_client=qdrant, embedding_provider=provider, process_pending_bookmarks=False)
        expected = []
        async with Client(memory.mcp) as client:
            for mode in ("standard", "drift"):
                options = {"source": "episodic", "include_graph": False, "rerank": False,
                           "expand_query_terms": False, "corrective": False, "mode": mode}
                clean = f"{_PLAIN_QUERY} {mode}"
                await client.call_tool("memory_recall", {"query": clean, **options})
                await client.call_tool("memory_recall", {"query": f"{_STRUCTURED_QUERY} {mode}", **options})
                expected.extend((clean, f"{_SCRUBBED_QUERY} {mode}"))
                reply = await client.call_tool("memory_recall", {"query": _FIXTURE_VALUE, **options})
                assert any(hit["memory_id"] == "keyword-hit" for hit in reply.data)
                assert wire == expected
        clean_prompt = "what did we decide about growing dahlias"
        for prompt, expected_vector in (
            (clean_prompt, _VECTOR), (_STRUCTURED_QUERY, _VECTOR), (_FIXTURE_VALUE, None),
        ):
            async with facade.unit_of_work():
                proactive = await proactive_context(prompt=prompt)
            assert proactive["embedding"] == expected_vector
            if expected_vector is None:
                assert any(hit["memory_id"] == "keyword-hit" for hit in proactive["results"])
        assert wire == [*expected, clean_prompt, _SCRUBBED_QUERY]
        await facade.drain(grace_s=2)
        async with aiosqlite.connect(path) as db:
            heartbeats = await db.execute_fetchall(
                "SELECT response_text FROM call_site_last_run WHERE call_site_id = '21b_query_embedding'",
            )
        assert heartbeats == [("Query embedding completed",)]
    finally:
        await facade.close()
        qdrant.close()


async def test_request_database_privacy_read_ignores_uncommitted_delete(tmp_path, wire_provider):
    provider, wire = wire_provider
    path = tmp_path / "recall.sqlite"
    async with aiosqlite.connect(path) as db:
        await db.execute("PRAGMA journal_mode=WAL")
        await create_all_tables(db)
        await _credential(db)
    facade = RequestDatabase(path, max_units=1)
    try:
        async with facade.unit_of_work():
            await facade.execute("DELETE FROM knowledge_units WHERE id = 'fixture'")
            assert not await facade.execute_fetchall("SELECT id FROM knowledge_units")
            with pytest.raises(QueryEmbeddingWithheld, match="stored_credential"):
                await embed_recall_query(provider, _FIXTURE_VALUE, db=facade)
            await facade.commit()
            assert await embed_recall_query(provider, _FIXTURE_VALUE, db=facade) == _VECTOR
    finally:
        await facade.close()
    assert wire == [_FIXTURE_VALUE]


async def test_busy_named_database_does_not_hold_the_fallback_past_budget(tmp_path, wire_provider):
    provider, wire = wire_provider
    path = tmp_path / "busy-recall.sqlite"
    async with aiosqlite.connect(path) as writer:
        await create_all_tables(writer)
        await writer.commit()
        await writer.execute("BEGIN EXCLUSIVE")
        db = SerializedConnection(writer, db_path=path)

        async def unlock():
            await asyncio.sleep(1)
            await writer.rollback()

        release = asyncio.create_task(unlock())
        loop = asyncio.get_running_loop()
        start = loop.time()
        try:
            with pytest.raises(QueryEmbeddingWithheld):
                await embed_recall_query(provider, _PLAIN_QUERY, db=db)
            assert loop.time() - start < 0.75
            assert not release.done()
            assert wire == []
        finally:
            await release
        assert await embed_recall_query(provider, _PLAIN_QUERY, db=db) == _VECTOR


async def test_next_recall_uses_the_rotated_credential_even_with_a_warm_cache(wire_provider):
    provider, wire = wire_provider
    rotated = "fixture clasp saffron"
    async with aiosqlite.connect(":memory:") as db:
        await create_all_tables(db)
        await _credential(db)
        assert await embed_recall_query(provider, rotated, db=db) == _VECTOR
        await db.execute("UPDATE reference_secrets SET value = ?", (rotated,))
        await db.commit()
        before = provider.cache_stats()["l1_hits"]
        with pytest.raises(QueryEmbeddingWithheld, match="stored_credential"):
            await embed_recall_query(provider, rotated, db=db)
        assert provider.cache_stats()["l1_hits"] == before
        assert await embed_recall_query(provider, _FIXTURE_VALUE, db=db) == _VECTOR
    assert wire == [rotated, _FIXTURE_VALUE]


@pytest.mark.parametrize("mode", ["timeout", "cancel"])
async def test_interrupted_preparation_cannot_send_later(wire_provider, monkeypatch, mode):
    provider, wire = wire_provider
    started = asyncio.Event()
    release = asyncio.Event()

    async def read_rows(*_args):
        started.set()
        await release.wait()
        return []

    monkeypatch.setattr(query_embedding, "_read_rows", read_rows)
    monkeypatch.setattr(query_embedding, "_PREPARE_TIMEOUT_S", 0.05 if mode == "timeout" else 2)
    task = asyncio.create_task(embed_recall_query(provider, _PLAIN_QUERY, db=None))
    await asyncio.wait_for(started.wait(), timeout=2)
    if mode == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(QueryEmbeddingWithheld, match="timed_out"):
            await task
    release.set()
    await asyncio.sleep(0)
    assert wire == []


async def test_timed_out_worker_cannot_submit_embedding(wire_provider, monkeypatch):
    provider, wire = wire_provider
    started = asyncio.Event()
    release = threading.Event()
    finished = asyncio.Event()
    loop = asyncio.get_running_loop()
    submissions = []
    submit = query_embedding.PhysicalWork.submit

    def record_submit(work):
        submissions.append(work)
        submit(work)

    def prepare(query, _rows):
        loop.call_soon_threadsafe(started.set)
        try:
            release.wait(timeout=5)
            return query
        finally:
            loop.call_soon_threadsafe(finished.set)

    monkeypatch.setattr(query_embedding, "_read_rows", AsyncMock(return_value=[]))
    monkeypatch.setattr(query_embedding.PhysicalWork, "submit", record_submit)
    monkeypatch.setattr(query_embedding, "_prepare_query", prepare)
    monkeypatch.setattr(query_embedding, "_PREPARE_TIMEOUT_S", 0.1)
    monkeypatch.setattr(query_embedding, "_PREPARATION_SLOTS", threading.BoundedSemaphore(1))
    task = asyncio.create_task(embed_recall_query(provider, _PLAIN_QUERY, db=None))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        with pytest.raises(QueryEmbeddingWithheld, match="timed_out"):
            await asyncio.wait_for(task, timeout=2)
        assert not finished.is_set()
        with pytest.raises(QueryEmbeddingWithheld, match="privacy_check_busy"):
            await embed_recall_query(provider, _PLAIN_QUERY, db=None)
        assert len(submissions) == 1
    finally:
        release.set()
        await asyncio.wait_for(finished.wait(), timeout=2)
    assert wire == []


async def test_reference_read_error_and_inconsistent_body_withhold_embedding(wire_provider):
    provider, wire = wire_provider
    async with aiosqlite.connect(":memory:") as db:
        with pytest.raises(QueryEmbeddingWithheld, match="privacy_check_unavailable"):
            await embed_recall_query(provider, _PLAIN_QUERY, db=db)
        await create_all_tables(db)
        await _credential(db)
        await db.execute("DROP TRIGGER knowledge_units_credential_body_update")
        await db.execute("UPDATE knowledge_units SET body = 'unresolved legacy fixture'")
        await db.commit()
        with pytest.raises(QueryEmbeddingWithheld, match="credential_snapshot_unavailable"):
            await embed_recall_query(provider, _PLAIN_QUERY, db=db)
    assert wire == []


async def test_normalized_credential_snapshot_uses_lookup_index():
    async with aiosqlite.connect(":memory:") as db:
        await create_all_tables(db)
        rows = await db.execute_fetchall(
            "EXPLAIN QUERY PLAN " + query_embedding._CREDENTIAL_ROWS, ("reference.credentials",),
        )
    assert any("SEARCH k USING INDEX idx_knowledge_units_credential_key" in row[3] for row in rows)


async def test_index_migration_matches_base_schema_and_replays():
    migration = import_module("genesis.db.migrations.20261211032700_recall_credential_keys")
    index_ddl = "SELECT sql FROM sqlite_master WHERE name = 'idx_knowledge_units_credential_key'"
    async with aiosqlite.connect(":memory:") as db:
        # A migration-only replay may start without the base schema.
        await migration.up(db)
        assert not await db.execute_fetchall(index_ddl)
        await create_all_tables(db)
        expected = await db.execute_fetchall(index_ddl)
        assert len(expected) == 1
        await db.execute("DROP INDEX idx_knowledge_units_credential_key")
        await migration.up(db)
        await migration.up(db)
        assert await db.execute_fetchall(index_ddl) == expected
