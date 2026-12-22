"""Recall query protection with disposable SQLite and a recording HTTP adapter."""

from __future__ import annotations

import asyncio
import json
import threading
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiosqlite
import httpx
import pytest
from fastmcp import Client
from qdrant_client import QdrantClient

from genesis.db.connection import SerializedConnection
from genesis.db.crud import knowledge as knowledge_crud
from genesis.db.crud import memory as memory_crud
from genesis.db.crud.knowledge import SECRET_PLACEHOLDER
from genesis.db.request_database import RequestDatabase
from genesis.db.schema import create_all_tables
from genesis.memory import drift, query_embedding, retrieval
from genesis.memory.embeddings import DeepInfraBackend, EmbeddingProvider, OllamaBackend
from genesis.memory.query_embedding import (
    QueryEmbeddingWithheld,
    embed_prepared,
    prepare_recall_query,
)
from genesis.qdrant.collections import ensure_collections


async def embed_recall_query(provider, query, *, db):
    """Decide once and embed, the way a recall request's embedding does."""
    return await embed_prepared(provider, await prepare_recall_query(query, db))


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


async def _credential(db, *, value=_FIXTURE_VALUE, held=True, unit_id="fixture", body=None):
    secret = f"held-{unit_id}" if held else None
    if body is None:
        body = f"[reference.credentials] fixture\n\nValue: {SECRET_PLACEHOLDER if held else value}"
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
        (unit_id, unit_id, body, secret),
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


_BS = "\\"


@pytest.mark.parametrize(
    ("value", "query"),
    [
        # A triple-quoted literal spans a line break and may hold its own quote.
        ("owner's garden notes", "find '''owner" + _BS + "'s garden\nnotes'''"),
        # Both quote kinds inside, so no single-quoted reading spans the value.
        ("it's \"fixture\" clasp", "find '''it's \"fixture\"" + _BS + "tclasp'''"),
        ("say \"it's\" clasp", 'find """say "it' + "'" + 's"' + _BS + 'tclasp"""'),
        # An escape Python does not define, beside ones it does.
        (_FIXTURE_VALUE, "find 'fixture" + _BS + "tclasp" + _BS + "tindigo" + _BS + "logs'"),
        # A malformed escape leaves the rest of the literal readable.
        (_FIXTURE_VALUE, "find 'fixture" + _BS + "tclasp" + _BS + "tindigo" + _BS + "x'"),
        (_FIXTURE_VALUE, "find 'fixture" + _BS + "tclasp" + _BS + "tindigo" + _BS + "N'"),
        (_FIXTURE_VALUE, "find 'fixture" + _BS + "tclasp" + _BS + "tindigo" + _BS + "U0011ffff'"),
        # A JSON-only escape beside an escape JSON rejects.
        ("fix/ture clasp", 'find "fix' + _BS + "/ture" + _BS + "tclasp" + _BS + 'l"'),
    ],
)
async def test_value_in_a_literal_a_strict_parser_rejects_never_reaches_the_provider(wire_provider, value, query):
    provider, wire = wire_provider
    async with aiosqlite.connect(":memory:") as db:
        await create_all_tables(db)
        await _credential(db, value=value)
        with pytest.raises(QueryEmbeddingWithheld, match="stored_credential"):
            await embed_recall_query(provider, query, db=db)
        assert await embed_recall_query(provider, _PLAIN_QUERY, db=db) == _VECTOR
    assert wire == [_PLAIN_QUERY]


_CLEAN_QUERY = "what did we decide about dahlias"


@pytest.mark.parametrize(
    ("value", "query"),
    [
        # Spellings that change only what lies between letter-and-digit runs.
        ("owner's garden notes", "find 'owner''s garden notes'"),
        ("owner's garden notes", "find 'owner' \"'s garden notes\""),
        # A partial value: one key-like run of it.
        ("violet clasp 4f7k2q indigo", "find 4f7k2q"),
        # A long run split across joined literals, and a partial long run.
        ("violetclaspindigo42", "find 'violetclasp' + 'indigo42'"),
        ("violetclaspindigo42saffron", "the key starts violetclaspindi"),
        # A held value whose own last line looks like a body trailer.
        ("violet clasp\nTags: saffron42indigo", "find saffron42indigo"),
        ("violet clasp\nCaptured: tangerine7", "find tangerine7"),
        # A triple-quote opener after a backslash, and a malformed \N escape.
        (_FIXTURE_VALUE, "find " + _BS + "'''fixture" + _BS + "tclasp" + _BS + "tindigo'''"),
        (_FIXTURE_VALUE, "find '" + _BS + "N{fixture" + _BS + "tclasp" + _BS + "tindigo}'"),
        # A non-ASCII run spelled with JSON escapes.
        ("glückskläfer", "find " + json.dumps({"key": "glückskläfer"})),
    ],
)
async def test_distinctive_token_of_a_held_value_never_reaches_the_provider(wire_provider, value, query):
    provider, wire = wire_provider
    async with aiosqlite.connect(":memory:") as db:
        await create_all_tables(db)
        await _credential(db, value=value)
        with pytest.raises(QueryEmbeddingWithheld, match="stored_credential"):
            await embed_recall_query(provider, query, db=db)
        assert await embed_recall_query(provider, _CLEAN_QUERY, db=db) == _VECTOR
    assert wire == [_CLEAN_QUERY]


@pytest.mark.parametrize(
    ("value", "query"),
    [
        # Plain words are not distinctive on their own: a value made only of
        # words is matched whole, so part of it is not withheld (PR #5527
        # measured plain-word matching withholding most real queries).
        ("owner's garden notes", "find owner's garden"),
        ("violet clasp 4f7k2q indigo", "find the violet indigo notes"),
        # A short value is matched only as whole runs.
        ("ivy", "find my activity log"),
        # A group ends at a dot between runs: a key spanning one is caught
        # only as a whole chunk or written whole (PR #5527).
        ("ab1 c2.d3 e4", "find ab1c2d3e4"),
    ],
)
async def test_query_sharing_no_distinctive_token_is_embedded(wire_provider, value, query):
    provider, wire = wire_provider
    async with aiosqlite.connect(":memory:") as db:
        await create_all_tables(db)
        await _credential(db, value=value)
        assert await embed_recall_query(provider, query, db=db) == _VECTOR
    assert wire == [query]


_RUNLESS_VALUES = [
    "!!!@@@###",  # symbols
    "\U0001f511\U0001f512\U0001f5dd",  # emoji
    "________",  # underscores
    "\u0301\u0302\u0303",  # combining marks only
    "--- ---",  # punctuation with a space
    "\u3164\u3164\u2800\u2800",  # fillers only
]


@pytest.mark.parametrize("value", _RUNLESS_VALUES)
async def test_value_with_no_letter_or_digit_run_is_still_withheld(wire_provider, value):
    """The matcher is total: a stored value with no letter or digit run is
    matched as a whole, normalised the way runs are."""
    provider, wire = wire_provider
    async with aiosqlite.connect(":memory:") as db:
        await create_all_tables(db)
        await _credential(db, value=value)
        for query in (value, f"find notes about {value} in the vault"):
            with pytest.raises(QueryEmbeddingWithheld, match="stored_credential"):
                await embed_recall_query(provider, query, db=db)
        assert await embed_recall_query(provider, _CLEAN_QUERY, db=db) == _VECTOR
    assert wire == [_CLEAN_QUERY]


@pytest.mark.parametrize(
    ("value", "query"),
    [
        # Whitespace inserted between the characters.
        ("#$%^&*!@", "find # $ % ^ & * ! @ now"),
        # JSON escaping: a surrogate pair for each emoji, and \" and \\.
        ("\U0001f511\U0001f512", "find " + json.dumps({"key": "\U0001f511\U0001f512"})),
        ('!"@\\#', "find " + json.dumps({"key": '!"@\\#'})),
        # Percent-encoded UTF-8.
        ("\U0001f511\U0001f512", "find %F0%9F%94%91%F0%9F%94%92 now"),
        # A mark-only value right after a letter it would compose with.
        ("\u0301\u0302", "find e\u0301\u0302 now"),
        ("\u0301\u0302", "find cafe\u0301\u0302 now"),
        # Fillers fold to one character on both sides.
        ("\u3164\u3164", "find \uffa0\uffa0 now"),
    ],
)
async def test_runless_value_spelled_differently_is_still_withheld(wire_provider, value, query):
    provider, wire = wire_provider
    async with aiosqlite.connect(":memory:") as db:
        await create_all_tables(db)
        await _credential(db, value=value)
        with pytest.raises(QueryEmbeddingWithheld, match="stored_credential"):
            await embed_recall_query(provider, query, db=db)
    assert wire == []


def test_exact_form_collapses_whitespace():
    collapsed, _spaceless = query_embedding._exact_forms("!!  @@\t##")[0]
    assert collapsed == "!! @@ ##"


@pytest.mark.parametrize("value", [*_RUNLESS_VALUES, _FIXTURE_VALUE, "ivy", "x", " - "])
def test_every_value_with_content_yields_a_needle(value):
    needles = query_embedding._needles({value})
    assert needles.tokens or needles.windows or needles.sequences or needles.exact


_KEY = "hq7mWk3pLz"


@pytest.mark.parametrize(
    ("value", "query"),
    [
        # A key-like value written with separators on either side.
        (_KEY, "find hq7m Wk3pLz"),
        (_KEY, "find hq7m-Wk3pLz"),
        (_KEY, 'find "hq7mW" + "k3pLz"'),
        ("48213907", "find 4821 3907"),
        ("555-867-5309", "find 5558675309"),
        ("5558675309", "find 555-867-5309"),
        ("4929 1234 5678 9012", "find 4929123456789012"),
        ("AB12-CD34-EF56-GH78", "find AB12CD34EF56GH78"),
        ("GB82 WEST 1234 5698 7654 32", "find GB82WEST12345698765432"),
        # Combining marks and invisible fillers inside a run.
        (_KEY, "find hq7m\u0353Wk3pLz"),
        (_KEY, "find hq7m\u20ddWk3pLz"),
        (_KEY, "find hq7m\u3164Wk3pLz"),
        (_KEY, "find hq7m\u115fWk3pLz"),
        (_KEY, "find hq7m\u1160Wk3pLz"),
        (_KEY, "find hq7m\u2800Wk3pLz"),
        ("violet clasp indigo", "find vi\u0353olet clasp in\u3164digo"),
    ],
)
async def test_key_like_value_split_by_separators_or_fillers_is_withheld(wire_provider, value, query):
    provider, wire = wire_provider
    async with aiosqlite.connect(":memory:") as db:
        await create_all_tables(db)
        await _credential(db, value=value)
        with pytest.raises(QueryEmbeddingWithheld, match="stored_credential"):
            await embed_recall_query(provider, query, db=db)
    assert wire == []


async def test_recall_event_records_only_the_outbound_text(wire_provider, monkeypatch):
    provider, _wire = wire_provider
    monkeypatch.setattr(retrieval, "spawn_database_task", lambda _db, task, **_options: task.close())
    qdrant = QdrantClient(":memory:")
    try:
        ensure_collections(qdrant)
        async with aiosqlite.connect(":memory:") as db:
            await create_all_tables(db)
            await _credential(db)
            await memory_crud.create(
                db, memory_id="keyword-hit", content=f"{_FIXTURE_VALUE} notes about password fixture-only-field",
            )
            retriever = retrieval.HybridRetriever(embedding_provider=provider, qdrant_client=qdrant, db=db)
            for query in (_FIXTURE_VALUE, _STRUCTURED_QUERY):
                assert await retriever.recall(query, source="episodic", rerank=False, expand_query_terms=False)
            rows = await db.execute_fetchall(
                "SELECT metrics_json FROM eval_events WHERE event_type = 'recall_fired' ORDER BY rowid",
            )
    finally:
        qdrant.close()
    withheld, structured = (json.loads(row[0]) for row in rows)
    assert "query" not in withheld and withheld["query_withheld"] is True
    assert _FIXTURE_VALUE not in rows[0][0]
    assert structured["query"] == _SCRUBBED_QUERY


class _RecordingJudge:
    """Matches ``Router.route_call``; answers like the judge model."""

    def __init__(self):
        self.prompts = []

    async def route_call(self, call_site_id, messages, *, budget_override=False,
                         suppress_dead_letter=False, chain_offset=0, **kwargs):
        self.prompts.append(messages[0]["content"])
        return SimpleNamespace(success=True, content='{"relevance": 0.5, "rationale": "fixture"}',
                               model_id="fixture", provider_used="fixture", served_model=None, error=None)


async def test_relevance_judge_never_receives_a_withheld_recall_query():
    from genesis.db.crud import j9_eval
    from genesis.eval.j9_batch import J9EvalBatchExecutor

    judge = _RecordingJudge()
    async with aiosqlite.connect(":memory:") as db:
        db.row_factory = aiosqlite.Row
        await create_all_tables(db)
        await _credential(db)
        await memory_crud.create(db, memory_id="judged", content="dahlia planting notes")
        for metrics in (
            {"query": f"find {_FIXTURE_VALUE}", "memory_ids": ["judged"]},  # written before this change
            {"query_withheld": True, "memory_ids": ["judged"]},
            {"query": _CLEAN_QUERY, "memory_ids": ["judged"]},
        ):
            await j9_eval.insert_event(db, dimension="memory", event_type="recall_fired", metrics=metrics)
        await J9EvalBatchExecutor(db=db, router=judge).execute(SimpleNamespace(task_type="j9_eval_batch"))
    assert len(judge.prompts) == 1 and _CLEAN_QUERY in judge.prompts[0]


@pytest.mark.parametrize(
    ("value", "query"),
    [
        # A label beside grouped digits never joins the key.
        ("PIN 1234 5678", "the code is 1234 5678"),
        ("PIN 1234 5678", "the code is 12345678"),
        ("pin 4821 3907", "code 48213907"),
        ("4821 3907 pin", "x 4821 3907"),
        ("pw 12ab 34cd", "find 12ab34cd"),
        ("user bob pass 1234 5678", "find 1234 5678"),
        # Digit groups split by a lone separator, or the whole value written
        # out (its runs in order, even though it has keys).
        ("PIN 1234 and 5678", "find PIN 1234 and 5678"),
        ("Zq7m / Wk3p", "find Zq7mWk3p"),
        # A label attached to the first group by punctuation.
        ("pin:4821 3907", "find 4821 3907"),
        ("PIN:1234 5678", "find 12345678"),
        ("PIN#1234 5678", "find 1234 5678"),
        ("pin=4821 3907", "find 48213907"),
        ("code=Zq7m Wk3p", "find Zq7mWk3p"),
        # A dotted key written whole, or its dotted chunk.
        ("ab1 c2.d3 e4", "find ab1 c2.d3 e4"),
        ("ab12.cd34", "find ab12cd34"),
        # The dot break applies only to a dot between two runs: a dot beside
        # whitespace stays inside the digit group.
        ("4821. 3907", "find 48213907"),
        ("4821 .3907", "find 48213907"),
        ("4821 . 3907", "find 48213907"),
        # An enclosing mark inside a word of a plain-word value.
        ("violet clasp indigo", "find vi\u20ddolet clasp indigo"),
        # Short mixed groups, written glued together.
        ("Zq7m Wk3p", "find Zq7mWk3p"),
        ("Ab1 Cd2 Ef3 Gh4", "find Ab1Cd2Ef3Gh4"),
        # A combining mark that would compose with its letter, and a modifier letter.
        (_KEY, "find hq7mWk\u0301" + "3pLz"),
        (_KEY, "find hq7m\u02b0Wk3pLz"),
        # The same mark already composed with its letter.
        (_KEY, "find hq7mW\u1e31" + "3pLz"),
    ],
)
async def test_labelled_grouped_or_marked_value_is_withheld(wire_provider, value, query):
    provider, wire = wire_provider
    async with aiosqlite.connect(":memory:") as db:
        await create_all_tables(db)
        await _credential(db, value=value)
        with pytest.raises(QueryEmbeddingWithheld, match="stored_credential"):
            await embed_recall_query(provider, query, db=db)
    assert wire == []


async def test_recall_event_hook_stores_no_text_for_a_withheld_query():
    from genesis.eval.j9_hooks import emit_recall_fired

    async with aiosqlite.connect(":memory:") as db:
        await create_all_tables(db)
        await emit_recall_fired(db, query=_FIXTURE_VALUE, query_withheld=True, result_count=0,
                                top_scores=[], memory_ids=[], latency_ms=0.0, source="episodic")
        rows = await db.execute_fetchall("SELECT metrics_json FROM eval_events WHERE event_type = 'recall_fired'")
    assert len(rows) == 1 and _FIXTURE_VALUE not in rows[0][0]
    assert json.loads(rows[0][0])["query_withheld"] is True


@pytest.mark.parametrize(
    ("metrics", "expected"),
    [
        # A withheld row is skipped even if it carries text.
        ({"query": _CLEAN_QUERY, "query_withheld": True}, None),
        # The judge gets the re-decided (scrubbed) text, not the stored text.
        ({"query": "find notes about ghp_" + "a1B2" * 9}, "find notes about [REDACTED]"),
    ],
)
async def test_relevance_judge_uses_only_the_redecided_text(metrics, expected):
    from genesis.db.crud import j9_eval
    from genesis.eval.j9_batch import J9EvalBatchExecutor

    judge = _RecordingJudge()
    async with aiosqlite.connect(":memory:") as db:
        db.row_factory = aiosqlite.Row
        await create_all_tables(db)
        await db.commit()
        await memory_crud.create(db, memory_id="judged", content="dahlia planting notes")
        await j9_eval.insert_event(db, dimension="memory", event_type="recall_fired",
                                   metrics={**metrics, "memory_ids": ["judged"]})
        await db.commit()
        await J9EvalBatchExecutor(db=db, router=judge).execute(SimpleNamespace(task_type="j9_eval_batch"))
    if expected is None:
        assert judge.prompts == []
    else:
        assert len(judge.prompts) == 1 and expected in judge.prompts[0] and "ghp_" not in judge.prompts[0]


@pytest.mark.parametrize("tool", ["memory_recall", "knowledge_recall"])
async def test_mcp_recall_event_stores_no_withheld_text(tmp_path, wire_provider, monkeypatch, tool):
    """Each MCP tool's own recall_fired write (drift mode; an empty knowledge
    base) records the decision, not the caller's text."""
    from genesis.mcp import memory

    provider, _wire = wire_provider
    path = tmp_path / "mcp-event.sqlite"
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
    arguments = {"query": _FIXTURE_VALUE, "corrective": False}
    if tool == "memory_recall":
        arguments |= {"source": "episodic", "mode": "drift", "include_graph": False, "rerank": False}
    try:
        ensure_collections(qdrant)
        memory.init(db=facade, qdrant_client=qdrant, embedding_provider=provider, process_pending_bookmarks=False)
        async with Client(memory.mcp) as client:
            await client.call_tool(tool, arguments)
        await facade.drain(grace_s=2)
    finally:
        await facade.close()
        qdrant.close()
    async with aiosqlite.connect(path) as db:
        rows = await db.execute_fetchall("SELECT metrics_json FROM eval_events WHERE event_type = 'recall_fired'")
    assert len(rows) == 1 and _FIXTURE_VALUE not in rows[0][0]
    assert json.loads(rows[0][0])["query_withheld"] is True


@pytest.mark.parametrize(
    ("value", "query", "withheld"),
    [
        # Mixed runs are distinctive from 6 characters.
        ("ab12cd violet", "find ab12cd", True),
        ("ab12c violet", "find ab12c", False),
        # Digit runs are distinctive from 8 digits, not from the mixed minimum.
        ("48213907 violet", "find 48213907", True),
        ("4821390 violet", "find 4821390", False),
        ("123456 violet", "find 123456", False),
        # A long run matches by any 12-character slice, not by an 11-character one.
        ("violetclaspindigo42", "find claspindigo4", True),
        ("violetclaspindigo42", "find claspindigo", False),
        # Folding: case, compatibility forms and invisible characters.
        (_KEY, "find HQ7MWK3PLZ", True),
        (_KEY, "find ｈｑ７ｍＷｋ３ｐＬｚ", True),
        ("violet clasp indigo", "find vio\u200blet clasp indigo", True),
    ],
)
async def test_distinctive_thresholds_and_folding(wire_provider, value, query, withheld):
    provider, wire = wire_provider
    async with aiosqlite.connect(":memory:") as db:
        await create_all_tables(db)
        await _credential(db, value=value)
        if withheld:
            with pytest.raises(QueryEmbeddingWithheld, match="stored_credential"):
                await embed_recall_query(provider, query, db=db)
        else:
            assert await embed_recall_query(provider, query, db=db) == _VECTOR
    assert wire == ([] if withheld else [query])


async def test_scanner_withholds_what_scrubbing_leaves(wire_provider, monkeypatch):
    provider, wire = wire_provider
    monkeypatch.setattr(query_embedding.scrub, "scrub_text", lambda text: (text, False))
    async with aiosqlite.connect(":memory:") as db:
        await create_all_tables(db)
        await db.commit()
        with pytest.raises(QueryEmbeddingWithheld, match="protected_query"):
            await embed_recall_query(provider, "find AKIA" + "ABCDEFGHIJKLMNOP", db=db)
    assert wire == []


@pytest.mark.parametrize("scrubbed", [(None, False), ("find notes", True)])
async def test_failed_scrub_withholds(wire_provider, monkeypatch, scrubbed):
    provider, wire = wire_provider
    monkeypatch.setattr(query_embedding.scrub, "scrub_text", lambda _text: scrubbed)
    async with aiosqlite.connect(":memory:") as db:
        await create_all_tables(db)
        await db.commit()
        with pytest.raises(QueryEmbeddingWithheld, match="query_scrub_unavailable"):
            await embed_recall_query(provider, _PLAIN_QUERY, db=db)
    assert wire == []


_PLACEHOLDER_BODY = f"[reference.credentials] fixture\n\nValue: {SECRET_PLACEHOLDER}"


@pytest.mark.parametrize(
    "row",
    [
        (_PLACEHOLDER_BODY, None, None),  # a held body that names no secret row
        (_PLACEHOLDER_BODY, "held-fixture", None),  # a secret row with no value
        ("[reference.credentials] fixture\n\nValue: violet", "held-fixture", "violet"),  # inline and held
    ],
)
async def test_inconsistent_credential_row_withholds(wire_provider, monkeypatch, row):
    provider, wire = wire_provider
    monkeypatch.setattr(query_embedding, "_read_rows", AsyncMock(return_value=[row]))
    recall = await prepare_recall_query(_PLAIN_QUERY, None)
    assert (recall.outbound, recall.reason) == (None, "credential_snapshot_unavailable")


async def test_slow_snapshot_read_never_runs_the_check_past_the_deadline(monkeypatch):
    checked = []

    async def slow_rows(_db):
        await asyncio.sleep(0.15)
        return []

    monkeypatch.setattr(query_embedding, "_read_rows", slow_rows)
    monkeypatch.setattr(query_embedding, "_prepare_query", lambda query, _rows: checked.append(query) or query)
    monkeypatch.setattr(query_embedding, "_PREPARE_TIMEOUT_S", 0.05)
    recall = await prepare_recall_query(_PLAIN_QUERY, None)
    assert recall.reason == "privacy_check_timed_out"
    await asyncio.sleep(0.3)
    assert checked == []


async def test_check_finishing_after_the_deadline_is_not_used(monkeypatch):
    """Even when the deadline's cancellation never arrives, a decision reached
    after the deadline is not trusted."""
    import contextlib
    import time
    from types import ModuleType

    async def blocking(query, _db, _deadline):
        time.sleep(0.1)
        return query

    shim = ModuleType("asyncio_shim")
    shim.__dict__.update(vars(asyncio))
    shim.timeout_at = lambda _deadline: contextlib.nullcontext()
    monkeypatch.setattr(query_embedding, "asyncio", shim)
    monkeypatch.setattr(query_embedding, "_prepare_outbound", blocking)
    monkeypatch.setattr(query_embedding, "_PREPARE_TIMEOUT_S", 0.05)
    recall = await prepare_recall_query(_PLAIN_QUERY, None)
    assert (recall.outbound, recall.reason) == (None, "privacy_check_timed_out")


async def test_connection_privacy_read_ignores_its_own_uncommitted_delete(tmp_path, wire_provider):
    provider, wire = wire_provider
    path = tmp_path / "own-delete.sqlite"
    async with aiosqlite.connect(path) as db:
        await db.execute("PRAGMA journal_mode=WAL")
        await create_all_tables(db)
        await _credential(db)
        await db.execute("DELETE FROM knowledge_units WHERE id = 'fixture'")
        assert db.in_transaction
        with pytest.raises(QueryEmbeddingWithheld, match="stored_credential"):
            await embed_recall_query(provider, _FIXTURE_VALUE, db=db)
        await db.rollback()
    assert wire == []


async def test_in_memory_connection_inside_a_transaction_withholds(wire_provider):
    provider, wire = wire_provider
    async with aiosqlite.connect(":memory:") as db:
        await create_all_tables(db)
        await db.commit()
        await db.execute("DELETE FROM knowledge_units")
        assert db.in_transaction
        with pytest.raises(QueryEmbeddingWithheld, match="credential_snapshot_unavailable"):
            await embed_recall_query(provider, _PLAIN_QUERY, db=db)
    assert wire == []


def test_a_recall_decision_cannot_be_constructed_by_hand():
    with pytest.raises(TypeError):
        query_embedding.RecallQuery(_FIXTURE_VALUE, _FIXTURE_VALUE)


_GHP = "ghp_" + "a1B2" * 9
_GHP_QUERY = f"find notes about {_GHP}"
_GHP_OUTBOUND = "find notes about [REDACTED]"


class _RecordingReranker:
    """Matches ``VoyageReranker``'s public surface."""

    enabled = True

    def __init__(self):
        self.queries = []

    async def rerank(self, query, documents, *, top_k=10):
        self.queries.append(query)
        return [{"id": doc["id"], "score": 1.0 - i / 100} for i, doc in enumerate(documents[:top_k])]

    async def close(self):
        return None


async def test_withheld_query_never_reaches_the_reranker(wire_provider, monkeypatch):
    provider, wire = wire_provider
    monkeypatch.setattr(retrieval, "spawn_database_task", lambda _db, task, **_options: task.close())
    reranker = _RecordingReranker()
    qdrant = QdrantClient(":memory:")
    try:
        ensure_collections(qdrant)
        async with aiosqlite.connect(":memory:") as db:
            await create_all_tables(db)
            await _credential(db)
            await memory_crud.create(db, memory_id="keyword-hit", content=f"{_FIXTURE_VALUE} beside the garden notes")
            retriever = retrieval.HybridRetriever(
                embedding_provider=provider, qdrant_client=qdrant, db=db, reranker=reranker,
            )
            options = {"source": "episodic", "rerank": True, "expand_query_terms": False}
            stats = {}
            withheld = await retriever.recall(_FIXTURE_VALUE, stats=stats, **options)
            assert [hit.memory_id for hit in withheld] == ["keyword-hit"]
            assert reranker.queries == []
            assert stats.get("rerank_skipped_query_withheld") is True
            clean = await retriever.recall(_PLAIN_QUERY, **options)
            assert [hit.memory_id for hit in clean] == ["keyword-hit"]
            assert reranker.queries == [_PLAIN_QUERY]
    finally:
        qdrant.close()
    assert wire == [_PLAIN_QUERY]


class _RecordingRouter:
    """Matches ``Router.route_call``'s signature; grades everything irrelevant."""

    def __init__(self):
        self.prompts = []

    async def route_call(self, call_site_id, messages, *, budget_override=False,
                         suppress_dead_letter=False, chain_offset=0, **kwargs):
        self.prompts.append(messages[0]["content"])
        return SimpleNamespace(success=True, content='{"score": 0.0, "rationale": "fixture"}')


@pytest.mark.parametrize("path", ["memory", "knowledge"])
async def test_withheld_query_never_reaches_corrective_grading_web_or_rerank(monkeypatch, path):
    from genesis.mcp.health import web_tools
    from genesis.memory import corrective, graph_expansion, reranker

    searches, recalls = [], []
    rerankers = []

    async def web_search(query, backend="auto", max_results=10, include_domains=None, exclude_domains=None):
        searches.append(query)
        return {"results": []}

    def make_reranker(*_args, **_kwargs):
        rerankers.append(_RecordingReranker())
        return rerankers[-1]

    class Retriever:
        async def recall(self, query, **options):
            recalls.append(query)
            return [SimpleNamespace(memory_id=f"augmented-{len(recalls)}", content="garden notes", score=0.5)]

    monkeypatch.setattr(web_tools, "_impl_web_search", web_search)
    monkeypatch.setattr(reranker, "VoyageReranker", make_reranker)
    monkeypatch.setattr(graph_expansion, "reranker_enabled", lambda: True)
    router = _RecordingRouter()
    results = [{"memory_id": "fixture-hit", "content": "unrelated fixture text", "score": 0.1}]
    async with aiosqlite.connect(":memory:") as db:
        await create_all_tables(db)
        await _credential(db)
        out = await corrective.maybe_correct_recall(
            query=f"find {_FIXTURE_VALUE}", results=results, retriever=Retriever(), db=db, path=path, router=router,
        )
        assert out == results
        assert (router.prompts, searches, recalls, rerankers) == ([], [], [], [])

        await corrective.maybe_correct_recall(
            query=_PLAIN_QUERY, results=results, retriever=Retriever(), db=db, path=path, router=router,
        )
    assert router.prompts and all(_PLAIN_QUERY in prompt for prompt in router.prompts)
    assert recalls == [_PLAIN_QUERY, _PLAIN_QUERY]
    assert searches == ([_PLAIN_QUERY] if path == "knowledge" else [])
    assert [r.queries for r in rerankers] == [[_PLAIN_QUERY]]


def _count_preparations(monkeypatch):
    reads = []
    read_rows = query_embedding._read_rows

    async def counted(db):
        reads.append(db)
        return await read_rows(db)

    monkeypatch.setattr(query_embedding, "_read_rows", counted)
    return reads


async def test_each_recall_request_decides_once(tmp_path, wire_provider, monkeypatch):
    """One credential check per request, shared by the embedding, DRIFT
    fallback, corrective grading and its re-retrieval."""
    from genesis.mcp import memory
    from genesis.memory import corrective
    from genesis.memory.proactive import proactive_context

    provider, wire = wire_provider
    path = tmp_path / "decide-once.sqlite"
    async with aiosqlite.connect(path) as db:
        await db.execute("PRAGMA journal_mode=WAL")
        await create_all_tables(db)
        await _credential(db)
        await memory_crud.create(db, memory_id="keyword-hit", content=f"Notes about {_FIXTURE_VALUE} and dahlias")

    for name in ("_db", "_qdrant", "_store", "_retriever", "_user_model_evolver",
                 "_bookmark_mgr", "_process_pending_bookmarks"):
        monkeypatch.setattr(memory, name, getattr(memory, name))
    monkeypatch.setattr(memory.mcp, "middleware", list(memory.mcp.middleware))
    router = _RecordingRouter()
    monkeypatch.setattr(corrective, "_resolve_router", lambda: router)
    reads = _count_preparations(monkeypatch)
    facade = RequestDatabase(path, max_units=2, max_background_units=1, max_background_jobs=4)
    qdrant = QdrantClient(":memory:")
    try:
        ensure_collections(qdrant)
        memory.init(db=facade, qdrant_client=qdrant, embedding_provider=provider, process_pending_bookmarks=False)
        graded = {}
        async with Client(memory.mcp) as client:
            for query in (_CLEAN_QUERY, _FIXTURE_VALUE):
                reads.clear()
                router.prompts.clear()
                await client.call_tool("memory_recall", {
                    "query": query, "source": "episodic", "mode": "auto", "include_graph": False,
                    "rerank": False, "expand_query_terms": False, "corrective": True,
                })
                assert len(reads) == 1, query
                graded[query] = list(router.prompts)
        assert graded[_CLEAN_QUERY] and all(_CLEAN_QUERY in prompt for prompt in graded[_CLEAN_QUERY])
        assert graded[_FIXTURE_VALUE] == []
        for prompt in (_CLEAN_QUERY, _FIXTURE_VALUE):
            reads.clear()
            async with facade.unit_of_work():
                await proactive_context(prompt=prompt)
            assert len(reads) == 1, prompt
        assert _FIXTURE_VALUE not in " ".join(wire)
    finally:
        await facade.close()
        qdrant.close()


@pytest.mark.parametrize(
    ("description", "value"),
    [
        # A description may spell the value marker before the real value.
        ("see\n\nValue: example", "violet-clasp-indigo"),
        # A one-line value may start like a trailer line.
        ("fixture", "Tags: violet clasp indigo"),
        ("fixture", "Captured: violet clasp indigo"),
    ],
)
async def test_every_value_an_ambiguous_legacy_body_could_hold_is_withheld(wire_provider, description, value):
    provider, wire = wire_provider
    body = f"[reference.credentials] fixture\n\n{description}\n\nValue: {value}\nTags: fixture-tag"
    async with aiosqlite.connect(":memory:") as db:
        await create_all_tables(db)
        await _credential(db, held=False, body=body)
        with pytest.raises(QueryEmbeddingWithheld, match="stored_credential"):
            await embed_recall_query(provider, f"find {value} in my notes", db=db)
        assert await embed_recall_query(provider, _PLAIN_QUERY, db=db) == _VECTOR
    assert wire == [_PLAIN_QUERY]


_FORMATTER_TRAILER = "Tags: fixture-tag, saffron42tag\nCaptured: session=4f7k2q9x via=reference_store at=2026-12-11T03:59:43"


@pytest.mark.parametrize(
    "trailer",
    [
        _FORMATTER_TRAILER,
        # The extraction job's order, and the tool's free-text via= field.
        "Tags: fixture-tag, saffron42tag\nCaptured: via=extraction_job session=4f7k2q9x",
        "Tags: fixture-tag, saffron42tag\nCaptured: session=4f7k2q9x via=manual entry by hand at=2026-12-11",
    ],
)
@pytest.mark.parametrize("fragment", ["4f7k2q9x", "saffron42tag", "session=4f7k2q9x"])
async def test_formatter_trailer_of_a_legacy_body_is_not_a_held_value(wire_provider, fragment, trailer):
    """The old formatters' own Tags and Captured lines are not the credential,
    so a query naming a session id or a tag from them is embedded."""
    provider, wire = wire_provider
    body = f"[reference.credentials] fixture\n\nfixture\n\nValue: violet-clasp-indigo\n{trailer}"
    query = f"find notes from {fragment}"
    async with aiosqlite.connect(":memory:") as db:
        await create_all_tables(db)
        await _credential(db, held=False, body=body)
        assert await embed_recall_query(provider, query, db=db) == _VECTOR
    assert wire == [query]


@pytest.mark.parametrize(
    ("value", "query"),
    [
        ("violet-clasp-indigo", "find violet-clasp-indigo"),
        # A last value line not in the formatter's shape is still the value.
        ("violet clasp\nCaptured: tangerine7", "find tangerine7"),
        ("violet clasp\nCaptured: session=4f7k2q9x", "find 4f7k2q9x"),
    ],
)
async def test_value_before_a_formatter_trailer_is_still_withheld(wire_provider, value, query):
    provider, wire = wire_provider
    body = f"[reference.credentials] fixture\n\nfixture\n\nValue: {value}\n{_FORMATTER_TRAILER}"
    async with aiosqlite.connect(":memory:") as db:
        await create_all_tables(db)
        await _credential(db, held=False, body=body)
        with pytest.raises(QueryEmbeddingWithheld, match="stored_credential"):
            await embed_recall_query(provider, query, db=db)
    assert wire == []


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
        plain = await query_embedding.prepare_recall_query(_PLAIN_QUERY, db)
        assert await retriever._embed_query(plain) == (_VECTOR, True)
        with caplog.at_level("DEBUG"):
            withheld = await query_embedding.prepare_recall_query(_FIXTURE_VALUE, db)
            assert await retriever._embed_query(withheld) == (None, False)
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
            "EXPLAIN QUERY PLAN " + knowledge_crud._CREDENTIAL_SNAPSHOT, ("reference.credentials",),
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


async def test_corrective_grading_web_and_rerank_receive_only_the_scrubbed_query(monkeypatch):
    from genesis.mcp.health import web_tools
    from genesis.memory import corrective, graph_expansion, reranker

    searches, rerankers = [], []

    async def web_search(query, backend="auto", max_results=10, include_domains=None, exclude_domains=None):
        searches.append(query)
        return {"results": []}

    def make_reranker(*_args, **_kwargs):
        rerankers.append(_RecordingReranker())
        return rerankers[-1]

    class Retriever:
        async def recall(self, query, **options):
            return [SimpleNamespace(memory_id="augmented", content="garden notes", score=0.5)]

    monkeypatch.setattr(web_tools, "_impl_web_search", web_search)
    monkeypatch.setattr(reranker, "VoyageReranker", make_reranker)
    monkeypatch.setattr(graph_expansion, "reranker_enabled", lambda: True)
    router = _RecordingRouter()
    async with aiosqlite.connect(":memory:") as db:
        await create_all_tables(db)
        await db.commit()
        await corrective.maybe_correct_recall(
            query=_GHP_QUERY, path="knowledge", router=router, db=db, retriever=Retriever(),
            results=[{"memory_id": "fixture-hit", "content": "unrelated fixture text", "score": 0.1}],
        )
    assert router.prompts and all(_GHP_OUTBOUND in p and _GHP not in p for p in router.prompts)
    assert searches == [_GHP_OUTBOUND]
    assert [r.queries for r in rerankers] == [[_GHP_OUTBOUND]]


async def test_knowledge_recall_decides_against_the_stored_values(tmp_path, wire_provider, monkeypatch):
    from genesis.mcp import memory

    provider, wire = wire_provider
    path = tmp_path / "knowledge-recall.sqlite"
    async with aiosqlite.connect(path) as db:
        await db.execute("PRAGMA journal_mode=WAL")
        await create_all_tables(db)
        await _credential(db)
    for name in ("_db", "_qdrant", "_store", "_retriever", "_user_model_evolver",
                 "_bookmark_mgr", "_process_pending_bookmarks"):
        monkeypatch.setattr(memory, name, getattr(memory, name))
    monkeypatch.setattr(memory.mcp, "middleware", list(memory.mcp.middleware))
    facade = RequestDatabase(path, max_units=2, max_background_units=1, max_background_jobs=4)
    qdrant = QdrantClient(":memory:")
    try:
        ensure_collections(qdrant)
        memory.init(db=facade, qdrant_client=qdrant, embedding_provider=provider, process_pending_bookmarks=False)
        async with Client(memory.mcp) as client:
            for query in (_FIXTURE_VALUE, _CLEAN_QUERY):
                await client.call_tool("knowledge_recall", {"query": query, "corrective": False})
        assert wire == [_CLEAN_QUERY]
    finally:
        await facade.close()
        qdrant.close()
