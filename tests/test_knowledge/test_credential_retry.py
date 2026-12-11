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
from genesis.mcp.memory.knowledge import knowledge_ingest_source, reference_delete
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


async def test_numbered_migration_creates_the_same_private_receipt_table():
    migration = importlib.import_module("genesis.db.migrations.20261211013517_knowledge_credential_retries")
    async with aiosqlite.connect(":memory:") as db:
        await migration.up(db)
        await migration.up(db)
        assert await db.execute_fetchall("PRAGMA table_info(knowledge_credential_retries)")
