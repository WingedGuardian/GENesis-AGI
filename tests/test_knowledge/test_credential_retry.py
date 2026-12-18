"""Recover exact failed credential work through the normal MCP ingest tools."""

from __future__ import annotations

import asyncio
import importlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiosqlite
import pytest
from fastmcp import Client
from qdrant_client import QdrantClient

from genesis.db.crud import knowledge
from genesis.db.readonly_query import ReadOnlyViolation, run_readonly_query
from genesis.db.schema import create_all_tables
from genesis.knowledge.credential_retry import PendingCredential, RetryAcknowledgement, RetryReceipt
from genesis.knowledge.distillation import KnowledgeUnit
from genesis.knowledge.manifest import ManifestManager
from genesis.knowledge.orchestrator import KnowledgeOrchestrator
from genesis.knowledge.processors.base import ProcessedContent
from genesis.knowledge.processors.registry import ContentProcessorRegistry
from genesis.knowledge.processors.text import TextProcessor
from genesis.mcp import memory_mcp
from genesis.mcp.memory.knowledge import knowledge_ingest_source, reference_delete, reference_store
from genesis.memory.store import MemoryStore
from genesis.qdrant.collections import VECTOR_DIM, ensure_collections

_FIRST = "synthetic-A1 held fixture"
_MISSING = "synthetic-B2 held fixture"
_DOMAIN = "reference.credentials"


@pytest.fixture
async def ingest_fixture(tmp_path, monkeypatch):
    path = tmp_path / "scratch.db"
    qdrant = QdrantClient(":memory:", force_disable_check_same_thread=True)
    ensure_collections(qdrant)
    processor = TextProcessor()
    registry = ContentProcessorRegistry()
    registry.register_extensions(processor, [".txt"])
    manifest_root = tmp_path / "manifest"
    source = tmp_path / "docs" / "fixture.txt"
    source.parent.mkdir()
    source.write_text("A synthetic document containing the original fixture.")
    state = SimpleNamespace(fail=True)
    written = KnowledgeUnit("first fixture", _FIRST, _DOMAIN)
    missing = KnowledgeUnit("", _MISSING, _DOMAIN)
    plain = KnowledgeUnit("ordinary fixture", "Ordinary synthetic note", "reference.fact")
    distill = SimpleNamespace(distill=AsyncMock(return_value=[plain, written, missing]), last_extraction_ratio=1.0)
    embed = AsyncMock(return_value=[0.5] * VECTOR_DIM)
    original_store = KnowledgeOrchestrator._store_credential_unit

    async def transient(memory, unit, **kwargs):
        if state.fail and unit.body == _MISSING:
            raise OSError("synthetic credential write outage")
        return await original_store(memory, unit, **kwargs)

    def orchestrator():
        return KnowledgeOrchestrator(
            registry=registry,
            distillation=distill,
            manifest=ManifestManager(manifest_root),
        )

    monkeypatch.setattr("genesis.env.genesis_db_path", lambda: path)
    monkeypatch.setattr("genesis.knowledge.manifest._KNOWLEDGE_ROOT", manifest_root)
    knowledge_tools = importlib.import_module("genesis.mcp.memory.knowledge")
    monkeypatch.setattr(knowledge_tools, "_get_orchestrator", orchestrator)
    monkeypatch.setattr(KnowledgeOrchestrator, "_store_credential_unit", staticmethod(transient))
    async with aiosqlite.connect(path) as db:
        db.row_factory = aiosqlite.Row
        await create_all_tables(db)
        await db.commit()
        store = MemoryStore(
            embedding_provider=SimpleNamespace(embed=embed, tracker=None, model_name="fixture"),
            qdrant_client=qdrant, db=db,
        )
        monkeypatch.setattr(memory_mcp, "_store", store)
        monkeypatch.setattr(memory_mcp, "_db", db)
        monkeypatch.setattr(memory_mcp, "_require_init", lambda: None)
        yield SimpleNamespace(
            db=db, qdrant=qdrant, processor=processor, registry=registry, distill=distill, embed=embed,
            source=str(source), state=state, manifest=ManifestManager(manifest_root),
            path=path, store=store, orchestrator=orchestrator,
        )
    qdrant.close()


async def _ingest(source, **kwargs):
    entry = getattr(knowledge_ingest_source, "fn", knowledge_ingest_source)
    return await entry(source, project_type="reference", **kwargs)


async def _partial(fixture):
    initial = await _ingest(fixture.source)
    assert initial["error"] is None and len(initial["unit_ids"]) == 2
    assert "credential_unit_not_stored:OSError" in initial["quality_flags"]
    receipt = await RetryReceipt.load(fixture.source)
    assert len(receipt.pending) == 1 and receipt.pending[0].unit.body == _MISSING
    assert set(receipt.unit_ids) == set(initial["unit_ids"])
    fixture.state.fail = False
    return initial


async def test_mcp_file_replay_passes_through_batch_and_preserves_prior_units(ingest_fixture, monkeypatch):
    fixture = ingest_fixture
    async with Client(memory_mcp.mcp) as client:
        initial = (await client.call_tool(
            "knowledge_ingest_source", {"source": fixture.source, "project_type": "reference"},
        )).data
        assert initial["error"] is None and len(initial["unit_ids"]) == 2
        assert "credential_unit_not_stored:OSError" in initial["quality_flags"]
        fixture.state.fail = False
        no_process = AsyncMock(side_effect=AssertionError("unchanged local retry reached the processor"))
        monkeypatch.setattr(fixture.processor, "process", no_process)
        retry = (await client.call_tool(
            "knowledge_ingest_batch", {"directory": str(Path(fixture.source).parent), "project_type": "reference"},
        )).data
    assert retry["total_units"] == 1 and not retry["results"][0]["quality_flags"]
    assert await RetryReceipt.load(fixture.source) is None
    ids = fixture.manifest.get_units_for_source(fixture.source)
    assert retry["results"][0]["unit_ids"] == ids
    resumed, = set(ids) - set(initial["unit_ids"])
    assert set(initial["unit_ids"]) < set(ids)
    assert await knowledge.get_reference_secret(fixture.db, resumed) == _MISSING
    fixture.distill.distill.assert_awaited_once()
    no_process.assert_not_awaited()
    assert all(_MISSING not in call.args[0] for call in fixture.embed.await_args_list)
    for sql in ("SELECT concept, body, tags FROM knowledge_fts", "SELECT content, tags FROM memory_fts"):
        assert all(_MISSING not in str(tuple(row)) for row in await fixture.db.execute_fetchall(sql))
    points, _ = fixture.qdrant.scroll("knowledge_base", with_payload=True)
    assert points
    assert all(_MISSING not in str(point.payload) for point in points)


async def test_interrupted_projection_keeps_credential_acknowledged_across_reopen(ingest_fixture, monkeypatch):
    fixture = ingest_fixture
    initial = await _partial(fixture)
    project = ManifestManager.project_retry

    def interrupt(*args, **kwargs):
        raise OSError("synthetic manifest interruption")

    monkeypatch.setattr(ManifestManager, "project_retry", interrupt)
    interrupted = await _ingest(fixture.source)
    assert interrupted["quality_flags"] == ["credential_retry_unavailable"] and interrupted["error"]
    committed = await RetryReceipt.load(fixture.source)
    assert not committed.pending
    resumed, = set(committed.unit_ids) - set(initial["unit_ids"])
    assert await knowledge.get_reference_secret(fixture.db, resumed) == _MISSING

    # A user delete after the atomic acknowledgement must remain effective.
    assert await knowledge.delete(fixture.db, resumed)
    monkeypatch.setattr(ManifestManager, "project_retry", project)
    retry = await _ingest(fixture.source)
    assert retry["units_created"] == 0 and set(retry["unit_ids"]) == set(initial["unit_ids"])
    assert await RetryReceipt.load(fixture.source) is None
    fixture.distill.distill.assert_awaited_once()


@pytest.mark.parametrize("project", ["reference", "personal"])
async def test_changed_attempt_keeps_committed_ids_from_an_interrupted_projection(ingest_fixture, monkeypatch, project):
    fixture = ingest_fixture
    initial = await _partial(fixture)
    project_retry = ManifestManager.project_retry

    def interrupt(*args, **kwargs):
        raise OSError("synthetic manifest interruption")

    monkeypatch.setattr(ManifestManager, "project_retry", interrupt)
    interrupted = await _ingest(fixture.source)
    assert interrupted["quality_flags"] == ["credential_retry_unavailable"] and interrupted["error"]
    receipt = await RetryReceipt.load(fixture.source)
    assert not receipt.pending and set(receipt.unit_ids) > set(initial["unit_ids"])
    monkeypatch.setattr(ManifestManager, "project_retry", project_retry)
    fixture.distill.distill.return_value = [KnowledgeUnit("another fixture", "A new synthetic note", "notes")]
    entry = getattr(knowledge_ingest_source, "fn", knowledge_ingest_source)
    changed = await entry(fixture.source, project_type=project, purpose=["different options"])
    assert changed["units_created"] == 1
    assert set(changed["unit_ids"]) > set(receipt.unit_ids)
    assert set(fixture.manifest.get_units_for_source(fixture.source)) == set(changed["unit_ids"])
    assert await RetryReceipt.load(fixture.source) is None


async def test_replay_linking_an_existing_credential_reports_zero_created(ingest_fixture):
    fixture = ingest_fixture
    unit = fixture.distill.distill.return_value[-1]
    unit.concept = "named fixture"
    initial = await _partial(fixture)
    existing_id = await KnowledgeOrchestrator._store_credential_unit(
        memory_mcp, unit, project_type="reference", source="another source",
        purpose=None, origin_class="external_untrusted",
    )
    result = await _ingest(fixture.source)
    assert result["units_created"] == 0
    assert set(result["unit_ids"]) == {*initial["unit_ids"], existing_id}
    assert await RetryReceipt.load(fixture.source) is None


async def test_completed_reference_ownership_survives_later_project_changes(ingest_fixture):
    fixture = ingest_fixture
    await _partial(fixture)
    completed = await _ingest(fixture.source)
    assert await RetryReceipt.load(fixture.source) is None
    owned = set(completed["unit_ids"])
    entry = getattr(knowledge_ingest_source, "fn", knowledge_ingest_source)
    for index in range(2):
        fixture.distill.distill.return_value = [KnowledgeUnit(f"note {index}", f"Details {index}", "notes")]
        result = await entry(fixture.source, project_type="personal", domain=f"notes{index}")
        assert result["units_created"] == 1
        assert set(result["unit_ids"]) > owned
        owned = set(result["unit_ids"])
    assert set(fixture.manifest.get_units_for_source(fixture.source)) == owned


async def test_deleting_a_source_before_projection_marker_does_not_resume_its_receipt(ingest_fixture, monkeypatch):
    fixture = ingest_fixture
    save = RetryReceipt.save

    async def interrupt(receipt, **kwargs):
        if receipt.projected:
            raise OSError("synthetic projection marker interruption")
        return await save(receipt, **kwargs)

    monkeypatch.setattr(RetryReceipt, "save", interrupt)
    interrupted = await _ingest(fixture.source)
    assert "credential_retry_unavailable" in interrupted["quality_flags"] and interrupted["error"]
    receipt = await RetryReceipt.load(fixture.source)
    assert receipt.pending and not receipt.projected
    deletion = getattr(reference_delete, "fn", reference_delete)
    for unit_id in receipt.unit_ids:
        assert await deletion(unit_id)
    assert not fixture.manifest.has_source(fixture.source)
    assert fixture.manifest.list_sources() == []
    assert await RetryReceipt.load(fixture.source) is None

    fixture.state.fail = False
    fixture.distill.distill.return_value = []
    result = await _ingest(fixture.source)
    assert result["unit_ids"] == [] and result["quality_flags"] == ["no_units_extracted"]
    assert fixture.distill.distill.await_count == 2
    assert await RetryReceipt.load(fixture.source) is None


@pytest.mark.parametrize("cleanup_failure", [None, "receipt", "manifest"])
async def test_last_reference_delete_wins_over_a_waiting_replay(ingest_fixture, monkeypatch, cleanup_failure):
    fixture = ingest_fixture
    initial = await _partial(fixture)
    first, last = initial["unit_ids"]
    deletion = getattr(reference_delete, "fn", reference_delete)
    assert await deletion(first)
    cleanup_started = asyncio.Event()
    replay_started = asyncio.Event()
    cleanup_allowed = asyncio.Event()
    retry_module = importlib.import_module("genesis.knowledge.credential_retry")
    cleanup = retry_module.project_unit_deletion
    store = KnowledgeOrchestrator._store_credential_unit
    embedding_calls = fixture.embed.await_count

    async def pause(unit_id):
        cleanup_started.set()
        await cleanup_allowed.wait()
        if cleanup_failure == "manifest":
            raise OSError("synthetic manifest cleanup failure")
        return await cleanup(unit_id)

    async def observe(*args, **kwargs):
        replay_started.set()
        return await store(*args, **kwargs)

    async def unavailable(*args, **kwargs):
        raise OSError("synthetic discard cleanup failure")

    if cleanup_failure == "receipt":
        monkeypatch.setattr(RetryReceipt, "discard_deleted_source", classmethod(unavailable))
    monkeypatch.setattr(retry_module, "project_unit_deletion", pause)
    monkeypatch.setattr(KnowledgeOrchestrator, "_store_credential_unit", staticmethod(observe))
    removing = asyncio.create_task(deletion(last))
    await asyncio.wait_for(cleanup_started.wait(), timeout=5)
    replaying = asyncio.create_task(_ingest(fixture.source))
    try:
        await asyncio.wait_for(replay_started.wait(), timeout=5)
    finally:
        cleanup_allowed.set()
    assert await removing
    replay = await replaying
    assert replay["quality_flags"] == ["credential_retry_discarded"]
    assert await RetryReceipt.load(fixture.source) is None
    assert not await fixture.db.execute_fetchall("SELECT id FROM knowledge_units")
    assert not fixture.manifest.has_source(fixture.source)
    assert fixture.embed.await_count == embedding_calls


async def test_source_that_initially_stored_nothing_remains_retryable(ingest_fixture):
    fixture = ingest_fixture
    fixture.distill.distill.return_value = [fixture.distill.distill.return_value[-1]]
    first = await _ingest(fixture.source)
    assert first["unit_ids"] == [] and "credential_unit_not_stored:OSError" in first["quality_flags"]
    receipt = await RetryReceipt.load(fixture.source)
    assert not receipt.unit_ids and receipt.pending

    fixture.state.fail = False
    replay = await _ingest(fixture.source)
    assert replay["units_created"] == 1 and not replay["quality_flags"]
    assert await RetryReceipt.load(fixture.source) is None
    fixture.distill.distill.assert_awaited_once()


async def test_empty_changed_revision_retires_pending_work_and_keeps_live_ids(ingest_fixture):
    fixture = ingest_fixture
    initial = await _partial(fixture)
    Path(fixture.source).write_text("")
    changed = await _ingest(fixture.source)
    assert changed["quality_flags"] == ["empty_content"]
    assert changed["unit_ids"] == initial["unit_ids"]
    assert await RetryReceipt.load(fixture.source) is None
    fixture.distill.distill.assert_awaited_once()


async def test_failed_acknowledgement_rolls_back_credential_publication(ingest_fixture, monkeypatch):
    fixture = ingest_fixture
    initial = await _partial(fixture)
    complete = RetryAcknowledgement._complete

    async def interrupt(*args, **kwargs):
        raise OSError("synthetic acknowledgement interruption")

    monkeypatch.setattr(RetryAcknowledgement, "_complete", interrupt)
    retry = await _ingest(fixture.source)
    assert retry["units_created"] == 0 and set(retry["unit_ids"]) == set(initial["unit_ids"])
    rows = await fixture.db.execute_fetchall("SELECT id FROM knowledge_units")
    assert {r[0] for r in rows} == set(initial["unit_ids"])
    assert (await RetryReceipt.load(fixture.source)).pending
    monkeypatch.setattr(RetryAcknowledgement, "_complete", complete)
    retry = await _ingest(fixture.source)
    assert retry["units_created"] == 1 and set(initial["unit_ids"]) < set(retry["unit_ids"])


async def test_matching_concurrent_calls_replay_once(ingest_fixture):
    fixture = ingest_fixture
    await _partial(fixture)
    first, second = await asyncio.gather(_ingest(fixture.source), _ingest(fixture.source))
    assert sorted([first["units_created"], second["units_created"]]) == [0, 1]
    assert len(set(first["unit_ids"])) == 3 and first["unit_ids"] == second["unit_ids"]
    fixture.distill.distill.assert_awaited_once()


async def test_cancelled_replay_settles_its_admitted_write_before_releasing_source(ingest_fixture, monkeypatch):
    fixture = ingest_fixture
    initial = await _partial(fixture)
    writing = asyncio.Event()
    resume = asyncio.Event()
    publish = RetryAcknowledgement.publish

    async def pause(ack, write_kwargs):
        writing.set()
        await resume.wait()
        return await publish(ack, write_kwargs)

    monkeypatch.setattr(RetryAcknowledgement, "publish", pause)
    first = asyncio.create_task(_ingest(fixture.source))
    await asyncio.wait_for(writing.wait(), timeout=5)
    first.cancel()
    second = asyncio.create_task(_ingest(fixture.source))
    resume.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    retry = await second
    assert retry["units_created"] == 0 and set(retry["unit_ids"]) > set(initial["unit_ids"])
    assert await RetryReceipt.load(fixture.source) is None
    fixture.distill.distill.assert_awaited_once()


async def test_cancelled_replay_leaves_later_pending_credentials_for_the_next_request(ingest_fixture, monkeypatch):
    fixture = ingest_fixture
    other = "synthetic-C3 held fixture"
    fixture.distill.distill.return_value.append(KnowledgeUnit("", other, _DOMAIN))
    transient = KnowledgeOrchestrator._store_credential_unit

    async def failing(memory, unit, **kwargs):
        if fixture.state.fail and unit.body == other:
            raise OSError("synthetic credential write outage")
        return await transient(memory, unit, **kwargs)

    monkeypatch.setattr(KnowledgeOrchestrator, "_store_credential_unit", staticmethod(failing))
    initial = await _ingest(fixture.source)
    assert len((await RetryReceipt.load(fixture.source)).pending) == 2
    fixture.state.fail = False
    writing = asyncio.Event()
    resume = asyncio.Event()
    published = []
    publish = RetryAcknowledgement.publish

    async def pause(ack, write_kwargs):
        published.append(ack.pending.id)
        if len(published) == 1:
            writing.set()
            await resume.wait()
        return await publish(ack, write_kwargs)

    monkeypatch.setattr(RetryAcknowledgement, "publish", pause)
    first = asyncio.create_task(_ingest(fixture.source))
    await asyncio.wait_for(writing.wait(), timeout=5)
    first.cancel()
    resume.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert len(published) == 1
    assert len((await RetryReceipt.load(fixture.source)).pending) == 1

    retry = await _ingest(fixture.source)
    assert len(published) == 2
    assert retry["units_created"] == 1 and len(retry["unit_ids"]) == 4
    assert set(initial["unit_ids"]) < set(retry["unit_ids"])
    assert await RetryReceipt.load(fixture.source) is None
    fixture.distill.distill.assert_awaited_once()


async def test_deleting_every_committed_unit_before_first_projection_retires_pending_work(ingest_fixture, monkeypatch):
    fixture = ingest_fixture
    retry_module = importlib.import_module("genesis.knowledge.credential_retry")
    publish = retry_module.publish_source_generation
    deletion = getattr(reference_delete, "fn", reference_delete)

    async def delete_first(manifest, generation, **kwargs):
        assert generation.unit_ids and generation.pending
        for unit_id in generation.unit_ids:
            assert await deletion(unit_id)
        return await publish(manifest, generation, **kwargs)

    monkeypatch.setattr(retry_module, "publish_source_generation", delete_first)
    first = await _ingest(fixture.source)
    assert first["unit_ids"] == [] and first["units_created"] == 0
    assert "credential_retry_discarded" in first["quality_flags"]
    assert "credential_retry_unavailable" not in first["quality_flags"]
    assert await RetryReceipt.load(fixture.source) is None
    assert not fixture.manifest.has_source(fixture.source)

    # The deletion is honoured as one after projection is: a matching request
    # processes the source again instead of replaying the retired credential.
    monkeypatch.setattr(retry_module, "publish_source_generation", publish)
    fixture.state.fail = False
    again = await _ingest(fixture.source)
    assert fixture.distill.distill.await_count == 2
    assert again["units_created"] == 3 and not again["quality_flags"]
    assert await RetryReceipt.load(fixture.source) is None


async def _unsaved_receipt(fixture, monkeypatch):
    save = RetryReceipt.save

    async def unavailable(*args, **kwargs):
        raise OSError("synthetic receipt storage outage")

    monkeypatch.setattr(RetryReceipt, "save", unavailable)
    first = await _ingest(fixture.source)
    monkeypatch.setattr(RetryReceipt, "save", save)
    assert "credential_retry_unavailable" in first["quality_flags"] and first["error"] is None
    assert await RetryReceipt.load(fixture.source) is None
    assert fixture.manifest.source_record(fixture.source)["incomplete"]
    fixture.state.fail = False
    return first


async def _credentials(fixture):
    rows = await fixture.db.execute_fetchall("SELECT id FROM knowledge_units WHERE domain = ?", (_DOMAIN,))
    return {row[0]: await knowledge.get_reference_secret(fixture.db, row[0]) for row in rows}


def _rebuild_units(fixture, *, renamed):
    plain, written, missing = fixture.distill.distill.return_value[:3]
    if renamed:
        written = KnowledgeUnit("first fixture renamed", _FIRST, _DOMAIN)
    fixture.distill.distill.return_value = [plain, written, missing]


async def _lose_receipt(fixture):
    """A source whose retry receipt is gone while its incomplete entry and a credential remain."""
    initial = await _partial(fixture)
    await (await RetryReceipt.load(fixture.source)).remove()
    assert fixture.manifest.source_record(fixture.source)["incomplete"]
    return initial


async def test_failed_extraction_after_a_lost_receipt_deletes_nothing(ingest_fixture, monkeypatch):
    fixture = ingest_fixture
    await _lose_receipt(fixture)
    old_credentials = await _credentials(fixture)
    _rebuild_units(fixture, renamed=True)
    units = fixture.distill.distill.return_value
    fixture.distill.distill.side_effect = OSError("synthetic distillation outage")
    with pytest.raises(OSError):
        await _ingest(fixture.source)
    assert await _credentials(fixture) == old_credentials
    assert fixture.manifest.source_record(fixture.source)["incomplete"]

    fixture.distill.distill.side_effect = None
    fixture.distill.distill.return_value = units
    rebuilt = await _ingest(fixture.source)
    assert rebuilt["error"] is None and not rebuilt["quality_flags"]
    credentials = await _credentials(fixture)
    assert set(old_credentials) <= set(credentials) and _MISSING in credentials.values()


async def test_lost_receipt_keeps_an_earlier_generations_credential(ingest_fixture, monkeypatch):
    # The entry also carries an earlier revision's credential, which the
    # receipt-less generation never wrote.
    fixture = ingest_fixture
    earlier = "synthetic-Z9 prior-content fixture"
    plain = KnowledgeUnit("ordinary fixture", "Ordinary synthetic note", "reference.fact")
    fixture.state.fail = False
    fixture.distill.distill.return_value = [plain, KnowledgeUnit("old fixture", earlier, _DOMAIN)]
    assert (await _ingest(fixture.source))["error"] is None
    earlier_id, = (unit_id for unit_id, value in (await _credentials(fixture)).items() if value == earlier)

    Path(fixture.source).write_text("A synthetic document, revised.")
    fixture.state.fail = True
    fixture.distill.distill.return_value = [
        plain, KnowledgeUnit("first fixture", _FIRST, _DOMAIN), KnowledgeUnit("", _MISSING, _DOMAIN),
    ]
    await _unsaved_receipt(fixture, monkeypatch)
    assert earlier_id in fixture.manifest.source_record(fixture.source)["unit_ids"]
    _rebuild_units(fixture, renamed=True)

    rebuilt = await _ingest(fixture.source)
    assert rebuilt["error"] is None and not rebuilt["quality_flags"]
    credentials = await _credentials(fixture)
    assert credentials[earlier_id] == earlier
    assert sorted(credentials.values()) == sorted([earlier, _FIRST, _MISSING])
    assert earlier_id in rebuilt["unit_ids"]


async def test_lost_receipt_keeps_a_user_edited_credential(ingest_fixture, monkeypatch):
    fixture = ingest_fixture
    await _lose_receipt(fixture)
    (edited_id,) = await _credentials(fixture)
    monkeypatch.setattr(memory_mcp, "_qdrant", fixture.qdrant)
    row = await knowledge.get(fixture.db, edited_id)
    store = getattr(reference_store, "fn", reference_store)
    edited_value = "synthetic-E5 user correction"
    stored = await store(
        kind="credentials", identifier="unused", value=edited_value, description="fixture",
        entry_key=row["concept"],
    )
    assert stored.startswith(edited_id)
    _rebuild_units(fixture, renamed=True)

    rebuilt = await _ingest(fixture.source)
    assert rebuilt["error"] is None
    assert await knowledge.get_reference_secret(fixture.db, edited_id) == edited_value


async def test_lost_receipt_keeps_another_writers_credential_it_deduplicated_onto(ingest_fixture, monkeypatch):
    fixture = ingest_fixture
    written = fixture.distill.distill.return_value[1]
    uploaded_id = await KnowledgeOrchestrator._store_credential_unit(
        memory_mcp, written, project_type="reference", source="an uploaded fixture",
        purpose=None, origin_class="external_untrusted",
    )
    first = await _lose_receipt(fixture)
    assert uploaded_id in first["unit_ids"]
    _rebuild_units(fixture, renamed=True)

    rebuilt = await _ingest(fixture.source)
    assert rebuilt["error"] is None
    assert await knowledge.get_reference_secret(fixture.db, uploaded_id) == _FIRST


async def test_lost_receipt_keeps_an_earlier_generations_credential_it_reused(ingest_fixture, monkeypatch):
    # An earlier revision's row for an identical credential is never this
    # generation's to delete when a rebuild renames the credential.
    fixture = ingest_fixture
    fixture.state.fail = False
    assert (await _ingest(fixture.source))["error"] is None
    earlier_id, = (unit_id for unit_id, value in (await _credentials(fixture)).items() if value == _FIRST)

    Path(fixture.source).write_text("A synthetic document, revised.")
    fixture.state.fail = True
    first = await _unsaved_receipt(fixture, monkeypatch)
    assert earlier_id in first["unit_ids"]
    _rebuild_units(fixture, renamed=True)

    rebuilt = await _ingest(fixture.source)
    assert rebuilt["error"] is None
    assert (await _credentials(fixture))[earlier_id] == _FIRST


def _failing_distillation(fixture, monkeypatch):
    from genesis.knowledge.distillation import DistillationPipeline

    outage = SimpleNamespace(success=False, content=None, error="synthetic LLM outage")
    pipeline = DistillationPipeline(SimpleNamespace(route_call=AsyncMock(return_value=outage)))
    monkeypatch.setattr(fixture.distill, "distill", pipeline.distill)


async def test_changed_ingest_options_do_not_consume_old_replay(ingest_fixture):
    fixture = ingest_fixture
    initial = await _partial(fixture)
    fixture.distill.distill.return_value = [KnowledgeUnit("additional fixture", "New note", "reference.fact")]
    retry = await _ingest(fixture.source, purpose=["another context"])
    assert fixture.distill.distill.await_count == 2
    assert retry["units_created"] == 1 and set(initial["unit_ids"]) < set(retry["unit_ids"])
    assert await RetryReceipt.load(fixture.source) is None


@pytest.mark.parametrize("change", ["bytes", "domain", "context", "other-path"])
async def test_only_matching_source_revision_and_options_replay(ingest_fixture, change):
    fixture = ingest_fixture
    await _partial(fixture)
    source = fixture.source
    options = {}
    if change == "bytes":
        # TextProcessor strips this trailing whitespace. Match the bytes,
        # including when extracting them would produce the old text.
        with Path(source).open("a") as stream:
            stream.write("\n\n")
    elif change == "domain":
        options["domain"] = "reference.fact"
    elif change == "context":
        options["user_context"] = "different context"
    else:
        sibling = Path(source).with_name("other.txt")
        sibling.write_bytes(Path(source).read_bytes())
        source = str(sibling)
    fixture.distill.distill.return_value = [KnowledgeUnit("unrelated fixture", "New note", "reference.fact")]
    result = await fixture.orchestrator().ingest_source(source, project_type="reference", **options)
    assert result.units_created == 1 and fixture.distill.distill.await_count == 2
    receipt = await RetryReceipt.load(fixture.source)
    assert bool(receipt) == (change == "other-path")


async def test_real_card_refusal_never_enters_the_receipt(ingest_fixture):
    fixture = ingest_fixture
    synthetic_card = "4111 1111 1111 1111"
    fixture.distill.distill.return_value.append(KnowledgeUnit("card fixture", synthetic_card, _DOMAIN))
    first = await _partial(fixture)
    assert "credential_unit_not_stored:card_number" in first["quality_flags"]
    assert synthetic_card not in repr(await RetryReceipt.load(fixture.source))
    second = await _ingest(fixture.source)
    assert second["units_created"] == 1
    assert second["quality_flags"] == ["credential_unit_not_stored:card_number"]
    assert all(synthetic_card not in call.args[0] for call in fixture.embed.await_args_list)


async def test_replay_preserves_source_quality_flags(ingest_fixture, monkeypatch):
    fixture = ingest_fixture
    detector = SimpleNamespace(detected_patterns=("fixture pattern",), risk_score=0.4)
    monkeypatch.setattr("genesis.knowledge.orchestrator._SANITIZER.sanitize", lambda *_: detector)
    first = await _partial(fixture)
    assert "injection_patterns_detected:1" in first["quality_flags"]
    retry = await _ingest(fixture.source)
    assert retry["quality_flags"] == ["injection_patterns_detected:1"]


async def test_retry_preserves_the_writer_redaction_and_hides_its_receipt_from_queries(ingest_fixture):
    fixture = ingest_fixture
    sample_card = "4111111111111111"
    old_source = Path(fixture.source)
    new_source = old_source.with_name(f"{sample_card}.txt")
    old_source.rename(new_source)
    fixture.source = str(new_source)
    original, waiting = fixture.distill.distill.return_value[-2:]
    for unit in (original, waiting):
        unit.tags = ["safe fixture tag", "4111", "1111", "1111", "1111", "another safe tag"]
        unit.section_title = "4111 1111"
        unit.source_date = "1111 1111"
    first = await _partial(fixture)
    saved = await fixture.db.execute_fetchall("SELECT source_key, receipt FROM knowledge_credential_retries")
    assert sample_card not in repr(saved) and fixture.source not in repr(saved)
    with pytest.raises(ReadOnlyViolation):
        run_readonly_query(fixture.path, "SELECT receipt FROM knowledge_credential_retries")
    assert run_readonly_query(fixture.path, "SELECT count(*) FROM knowledge_units").rows == [(2,)]

    replay = await _ingest(fixture.source)
    new_id, = set(replay["unit_ids"]) - set(first["unit_ids"])
    resolved = []
    for unit_id in replay["unit_ids"]:
        row = await knowledge.get(fixture.db, unit_id)
        if row["secret_ref"] is not None:
            secret_row, = await fixture.db.execute_fetchall(
                "SELECT meta FROM reference_secrets WHERE id = ?", (row["secret_ref"],),
            )
            meta = json.loads(secret_row["meta"])
            resolved.append((unit_id, meta["tags"], meta["provenance"]))
    assert len(resolved) == 2 and any(unit_id == new_id for unit_id, *_ in resolved)
    assert resolved[0][1:] == resolved[1][1:]


async def test_new_partial_generation_recovers_when_the_old_manifest_survives(ingest_fixture, monkeypatch):
    fixture = ingest_fixture
    await _partial(fixture)
    prior = fixture.manifest.source_record(fixture.source)
    fixture.state.fail = True
    add_source = ManifestManager.add_source

    def interrupt(*args, **kwargs):
        raise OSError("synthetic initial projection interruption")

    monkeypatch.setattr(ManifestManager, "add_source", interrupt)
    interrupted = await _ingest(fixture.source, purpose=["changed context"])
    assert "credential_retry_unavailable" in interrupted["quality_flags"] and interrupted["error"]
    saved = await RetryReceipt.load(fixture.source)
    assert saved.generation != prior["retry_generation"] and not saved.projected
    assert fixture.manifest.source_record(fixture.source) == prior

    fixture.state.fail = False
    monkeypatch.setattr(ManifestManager, "add_source", add_source)
    result = await _ingest(fixture.source, purpose=["changed context"])
    assert result["units_created"] == 1
    current = fixture.manifest.source_record(fixture.source)
    assert current["ingest_options"] == saved.options
    assert set(current["unit_ids"]) > set(prior["unit_ids"])
    assert await RetryReceipt.load(fixture.source) is None


async def test_matching_processed_text_cannot_replay_an_unverified_local_file(ingest_fixture, monkeypatch):
    fixture = ingest_fixture
    initial = await _partial(fixture)
    monkeypatch.setattr(KnowledgeOrchestrator, "_retry_file_revision", AsyncMock(return_value=None))
    retry = await _ingest(fixture.source)
    assert retry["unit_ids"] == initial["unit_ids"]
    assert retry["quality_flags"] == ["credential_retry_source_unverified"]
    assert (await RetryReceipt.load(fixture.source)).pending
    fixture.distill.distill.assert_awaited_once()


async def test_url_revalidates_source_without_running_distillation_again(ingest_fixture):
    fixture = ingest_fixture
    url = "https://example.org/fixture"
    fetch = AsyncMock(return_value=ProcessedContent(text="synthetic URL text", source_type="web", source_path=url))
    fixture.registry.register_url_pattern(SimpleNamespace(can_handle=lambda _: True, process=fetch), r"^https://")
    first = await _ingest(url)
    assert len(first["unit_ids"]) == 2 and "credential_unit_not_stored:OSError" in first["quality_flags"]
    fixture.state.fail = False
    second = await _ingest(url)
    assert second["units_created"] == 1 and len(second["unit_ids"]) == 3
    assert fetch.await_count == 2
    fixture.distill.distill.assert_awaited_once()


def test_receipt_excludes_card_values_and_redacts_metadata_before_storage():
    synthetic_card = "4111 1111 1111 1111"
    assert PendingCredential.from_failure(
        KnowledgeUnit("sample", synthetic_card, _DOMAIN), "OSError", source="sample",
    ) is None
    accepted = PendingCredential.from_failure(
        KnowledgeUnit(synthetic_card, _MISSING, _DOMAIN, tags=[synthetic_card], caveats=[synthetic_card]),
        "OSError", source="sample",
    )
    assert accepted is not None and accepted.unit.body == _MISSING
    assert synthetic_card not in repr(accepted)


class _Crash(BaseException):
    """Stands in for the process dying: no ``except Exception`` handler sees it."""


async def test_receipt_save_failure_commits_no_credential(ingest_fixture, monkeypatch):
    fixture = ingest_fixture
    first = await _unsaved_receipt(fixture, monkeypatch)
    assert await _credentials(fixture) == {}
    assert len(first["unit_ids"]) == 1

    rebuilt = await _ingest(fixture.source)
    assert fixture.distill.distill.await_count == 2
    assert rebuilt["error"] is None and not rebuilt["quality_flags"]
    assert sorted((await _credentials(fixture)).values()) == sorted([_FIRST, _MISSING])
    assert await RetryReceipt.load(fixture.source) is None
    assert not fixture.manifest.source_record(fixture.source).get("incomplete")


async def test_crash_before_acknowledgement_replays_each_pending_credential_once(ingest_fixture, monkeypatch):
    fixture = ingest_fixture
    fixture.state.fail = False
    store = KnowledgeOrchestrator._store_credential_unit

    async def crash(*args, **kwargs):
        raise _Crash

    monkeypatch.setattr(KnowledgeOrchestrator, "_store_credential_unit", staticmethod(crash))
    with pytest.raises(_Crash):
        await _ingest(fixture.source)
    receipt = await RetryReceipt.load(fixture.source)
    assert receipt is not None and not receipt.projected
    assert sorted(item.unit.body for item in receipt.pending) == sorted([_FIRST, _MISSING])
    assert await _credentials(fixture) == {}

    monkeypatch.setattr(KnowledgeOrchestrator, "_store_credential_unit", staticmethod(store))
    replay = await _ingest(fixture.source)
    assert replay["units_created"] == 2 and len(replay["unit_ids"]) == 3 and not replay["quality_flags"]
    fixture.distill.distill.assert_awaited_once()
    assert await RetryReceipt.load(fixture.source) is None
    again = await _ingest(fixture.source)
    assert again["units_created"] == 0 and set(again["unit_ids"]) == set(replay["unit_ids"])
    credentials = await _credentials(fixture)
    assert sorted(credentials.values()) == sorted([_FIRST, _MISSING])
    assert set(credentials) < set(replay["unit_ids"])


async def test_successful_ingest_writes_credentials_through_acknowledgement_and_leaves_nothing_pending(
    ingest_fixture, monkeypatch,
):
    fixture = ingest_fixture
    fixture.state.fail = False
    published = []
    publish = RetryAcknowledgement.publish

    async def observe(ack, write_kwargs):
        published.append(ack.pending.unit.body)
        return await publish(ack, write_kwargs)

    monkeypatch.setattr(RetryAcknowledgement, "publish", observe)
    result = await _ingest(fixture.source)
    assert result["error"] is None and result["units_created"] == 3 and not result["quality_flags"]
    assert sorted(published) == sorted([_FIRST, _MISSING])
    assert await RetryReceipt.load(fixture.source) is None
    assert not await fixture.db.execute_fetchall("SELECT 1 FROM knowledge_credential_retries")
    entry = fixture.manifest.source_record(fixture.source)
    assert not entry.get("incomplete") and set(entry["unit_ids"]) == set(result["unit_ids"])


@pytest.mark.parametrize("rebuild", ["omitted", "renamed", "outage"])
async def test_a_rebuild_never_deletes_an_existing_credential(ingest_fixture, monkeypatch, rebuild):
    fixture = ingest_fixture
    await _lose_receipt(fixture)
    before = await _credentials(fixture)
    assert sorted(before.values()) == [_FIRST]
    plain, written, missing = fixture.distill.distill.return_value[:3]
    if rebuild == "omitted":
        fixture.distill.distill.return_value = [plain, missing]
    elif rebuild == "renamed":
        fixture.distill.distill.return_value = [plain, KnowledgeUnit("first fixture renamed", _FIRST, _DOMAIN), missing]
    else:
        _failing_distillation(fixture, monkeypatch)

    rebuilt = await _ingest(fixture.source)
    assert rebuilt["source_type"] != "cached"
    after = await _credentials(fixture)
    assert all(after.get(unit_id) == value for unit_id, value in before.items())
    if rebuild == "outage":
        assert "distillation_incomplete" in rebuilt["quality_flags"]
        assert fixture.manifest.source_record(fixture.source)["incomplete"]
    else:
        assert _MISSING in after.values()
        assert set(before) <= set(fixture.manifest.get_units_for_source(fixture.source))


async def test_a_partly_failed_extraction_is_flagged_and_never_extracted_again(ingest_fixture):
    fixture = ingest_fixture
    fixture.state.fail = False
    units = fixture.distill.distill.return_value

    async def partly(content, *, failures=None, **kwargs):
        if failures is not None:
            failures.append(1)
        return units

    fixture.distill.distill = AsyncMock(side_effect=partly)
    first = await _ingest(fixture.source)
    assert "distillation_incomplete" in first["quality_flags"] and first["units_created"] == 3
    assert not fixture.manifest.source_record(fixture.source).get("incomplete")
    again = await _ingest(fixture.source)
    assert again["source_type"] == "cached"
    fixture.distill.distill.assert_awaited_once()
    assert sorted((await _credentials(fixture)).values()) == sorted([_FIRST, _MISSING])


async def test_an_extraction_that_failed_and_yielded_nothing_stays_retryable(ingest_fixture, monkeypatch):
    fixture = ingest_fixture
    fixture.state.fail = False
    units = fixture.distill.distill.return_value
    working = fixture.distill.distill
    _failing_distillation(fixture, monkeypatch)
    failed = await _ingest(fixture.source)
    assert failed["unit_ids"] == [] and "distillation_incomplete" in failed["quality_flags"]
    assert fixture.manifest.source_record(fixture.source)["incomplete"]

    monkeypatch.setattr(fixture.distill, "distill", working)
    working.return_value = units
    retried = await _ingest(fixture.source)
    assert retried["source_type"] != "cached" and retried["units_created"] == 3
    assert sorted((await _credentials(fixture)).values()) == sorted([_FIRST, _MISSING])


def _observe_acknowledged(monkeypatch):
    published = []
    publish = RetryAcknowledgement.publish

    async def observe(ack, write_kwargs):
        published.append(ack.pending.unit.body)
        return await publish(ack, write_kwargs)

    monkeypatch.setattr(RetryAcknowledgement, "publish", observe)
    return published


_SPLIT_CARD_DIGITS = "key part 4111 then 1111 then 1111 then 1111"
_ESCAPED_CARD_DIGITS = '{"key": "' + "".join(f"\\u{ord(d):04x}" for d in "4111111111111111") + '"}'


@pytest.mark.parametrize("body", [_SPLIT_CARD_DIGITS, _ESCAPED_CARD_DIGITS], ids=["split", "escaped"])
async def test_a_body_the_writer_accepts_is_held_acknowledged_and_owned(ingest_fixture, monkeypatch, body):
    # The writer refuses only a card it recognises. A body it accepts is held
    # and written through the acknowledgement like any other credential.
    fixture = ingest_fixture
    fixture.state.fail = False
    plain, written = fixture.distill.distill.return_value[:2]
    fixture.distill.distill.return_value = [plain, written, KnowledgeUnit("odd fixture", body, _DOMAIN)]
    published = _observe_acknowledged(monkeypatch)
    result = await _ingest(fixture.source)
    credential_id, = (unit_id for unit_id, value in (await _credentials(fixture)).items() if value == body)
    assert sorted(published) == sorted([_FIRST, body])
    assert credential_id in result["unit_ids"]
    assert credential_id in fixture.manifest.get_units_for_source(fixture.source)


async def test_a_credential_committed_before_its_writer_failed_is_still_owned(ingest_fixture, monkeypatch):
    # The acknowledged commit is the record: the receipt row, not what the
    # writer returned, decides which credentials the source owns.
    fixture = ingest_fixture
    fixture.state.fail = False
    publish = RetryAcknowledgement.publish
    calls = []

    async def commit_then_fail(ack, write_kwargs):
        result = await publish(ack, write_kwargs)
        calls.append(ack.pending.unit.body)
        if len(calls) == 1:
            raise OSError("synthetic failure after the acknowledged commit")
        return result

    monkeypatch.setattr(RetryAcknowledgement, "publish", commit_then_fail)
    result = await _ingest(fixture.source)
    credentials = await _credentials(fixture)
    assert sorted(credentials.values()) == sorted([_FIRST, _MISSING])
    assert set(credentials) <= set(fixture.manifest.get_units_for_source(fixture.source))
    assert set(credentials) <= set(result["unit_ids"])
    assert not any(flag.startswith("credential_unit_not_stored") for flag in result["quality_flags"])
    assert await RetryReceipt.load(fixture.source) is None


async def test_an_acknowledgement_for_an_item_no_longer_pending_writes_nothing(ingest_fixture):
    fixture = ingest_fixture
    fixture.state.fail = False
    item = PendingCredential.from_failure(KnowledgeUnit("held fixture", _FIRST, _DOMAIN), "pending", source=fixture.source)
    generation = RetryReceipt(fixture.source, None, "revision", None, "text", "extracted", None, "hash", [], [item], [])
    await generation.save()

    async def write(unit, pending):
        return await KnowledgeOrchestrator._store_credential_unit(
            memory_mcp, unit, project_type="reference", source=fixture.source, purpose=None,
            origin_class="external_untrusted",
            retry_ack=RetryAcknowledgement(fixture.source, generation.generation, pending, fixture.manifest),
        )

    await write(item.unit, item)
    other = KnowledgeUnit("other fixture", "synthetic-D4 held fixture", _DOMAIN)
    with pytest.raises(RuntimeError):
        await write(other, PendingCredential(other, "pending", None, {}, id=item.id))
    assert sorted((await _credentials(fixture)).values()) == [_FIRST]


async def test_a_failed_refresh_after_writing_ahead_keeps_the_receipt(ingest_fixture, monkeypatch):
    fixture = ingest_fixture
    save = RetryReceipt.save

    async def refresh_fails(receipt, **kwargs):
        refreshing = kwargs.get("db") is None and not receipt.projected
        if refreshing and any(item.reason != "pending" for item in receipt.pending):
            raise OSError("synthetic receipt refresh outage")
        return await save(receipt, **kwargs)

    monkeypatch.setattr(RetryReceipt, "save", refresh_fails)
    first = await _ingest(fixture.source)
    assert "credential_unit_not_stored:OSError" in first["quality_flags"]
    assert "credential_retry_unavailable" not in first["quality_flags"]
    receipt = await RetryReceipt.load(fixture.source)
    assert receipt is not None and [item.unit.body for item in receipt.pending] == [_MISSING]

    monkeypatch.setattr(RetryReceipt, "save", save)
    fixture.state.fail = False
    replay = await _ingest(fixture.source)
    assert replay["units_created"] == 1 and len(replay["unit_ids"]) == 3
    fixture.distill.distill.assert_awaited_once()


async def test_an_unverifiable_revision_reports_a_failed_credential_and_never_extracts_again(ingest_fixture, monkeypatch):
    # Without a verified revision nothing can replay, so the failure is
    # reported and the source cached; extracting it again could store a
    # reworded copy of the credential that was written.
    fixture = ingest_fixture
    monkeypatch.setattr(KnowledgeOrchestrator, "_retry_file_revision", AsyncMock(return_value=None))
    first = await _ingest(fixture.source)
    assert "credential_unit_not_stored:OSError" in first["quality_flags"]
    assert "credential_retry_unavailable" in first["quality_flags"]
    assert await RetryReceipt.load(fixture.source) is None
    assert not fixture.manifest.source_record(fixture.source).get("incomplete")
    (written_id, value), = (await _credentials(fixture)).items()
    assert value == _FIRST and written_id in fixture.manifest.get_units_for_source(fixture.source)

    fixture.state.fail = False
    _rebuild_units(fixture, renamed=True)
    again = await _ingest(fixture.source)
    assert again["source_type"] == "cached"
    fixture.distill.distill.assert_awaited_once()
    assert list((await _credentials(fixture)).values()) == [_FIRST]


async def test_numbered_migration_creates_the_same_private_receipt_table():
    migration = importlib.import_module("genesis.db.migrations.20261211013517_knowledge_credential_retries")
    async with aiosqlite.connect(":memory:") as db:
        await migration.up(db)
        await migration.up(db)
        assert await db.execute_fetchall("PRAGMA table_info(knowledge_credential_retries)")
