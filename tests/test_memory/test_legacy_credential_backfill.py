"""Replay legacy reference writes with synthetic data and isolated stores."""

from __future__ import annotations

import importlib
import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiosqlite
import pytest
from qdrant_client import QdrantClient

from genesis.db.crud import deferred_work, knowledge, memory, pending_embeddings
from genesis.db.data_migrations.runner import DataMigrationRunner
from genesis.db.schema import create_all_tables
from genesis.mcp import memory_mcp
from genesis.mcp.memory.knowledge import reference_lookup
from genesis.memory import knowledge_ingest, legacy_credentials, reference_ops
from genesis.memory.delete_tombstones import has_open_tombstone
from genesis.memory.knowledge_ingest import UnknownEntryKey, ingest_knowledge_unit
from genesis.qdrant.collections import VECTOR_DIM, ensure_collections, upsert_point
from genesis.resilience.embedding_recovery import EmbeddingRecoveryWorker
from tests.test_memory.test_reference_secret_class_fixes import _PointStore

_DOMAIN = "reference.credentials"
_VALUE = "fixture-old-value-X79z"
_DETAIL = "Synthetic credential for the lab"
_KEY = f"example lab access {_VALUE}"
_MODULE = "d20261211002643_hold_legacy_credentials"
_COLLECTIONS = ("episodic_memory", "knowledge_base")


@pytest.fixture
async def db(tmp_path):
    async with aiosqlite.connect(tmp_path / "scratch.db") as conn:
        conn.row_factory = aiosqlite.Row
        await create_all_tables(conn)
        yield conn


async def _seed(
    db, *, key=_KEY, value=_VALUE, point_id=None, pipeline="reference_store",
    origin="external_untrusted", trailer="", caller_tags=("fixture",),
    project_type="reference", domain=_DOMAIN,
):
    """Seed the pre-holdout SQLite representation, then restore write guards."""
    unit_id = str(uuid.uuid4())
    tags_line = f"\nTags: {', '.join(caller_tags)}" if caller_tags else ""
    body = f"[{_DOMAIN}] {key}\n\n{_DETAIL}\n\nValue: {value}{tags_line}{trailer}"
    tags = ["reference", "credentials", *caller_tags]
    if pipeline == "extraction_job":
        body += "\nCaptured: via=extraction_job session=fixture"
        tags.append("auto_captured")
    triggers = await db.execute_fetchall(
        "SELECT name, sql FROM sqlite_schema "
        "WHERE type = 'trigger' AND tbl_name = 'knowledge_units'"
    )
    for name, _ in triggers:
        await db.execute(f'DROP TRIGGER "{name}"')  # noqa: S608 - repository trigger names
    await db.execute(
        "INSERT INTO knowledge_units (id, project_type, domain, source_doc, concept, body, "
        "tags, ingested_at, qdrant_id, retrieved_count, source_pipeline, name_hash, name_origin, origin_class) "
        "VALUES (?, ?, ?, 'fixture', ?, ?, ?, '2026-01-01', ?, 5, ?, ?, 'trusted', ?)",
        (
            unit_id, project_type, domain, key, body, json.dumps(tags), point_id, pipeline,
            reference_ops.name_hash(key), origin,
        ),
    )
    await db.execute(
        "INSERT INTO knowledge_fts (unit_id, concept, body, tags, domain, project_type) "
        "VALUES (?, ?, ?, 'fixture', ?, ?)",
        (unit_id, key, body, domain, project_type),
    )
    for _, sql in triggers:
        await db.execute(sql)
    await db.commit()
    return unit_id, body


async def _update(db, store, key, value):
    return await ingest_knowledge_unit(
        store=store,
        db=db,
        content=f"[{_DOMAIN}] unused\n\n{_DETAIL}\n\nValue: {value}",
        project="reference",
        domain=_DOMAIN,
        entry_key=key,
        held_value=value,
        held_detail=_DETAIL,
        collection="episodic_memory",
        memory_type="episodic",
    )


async def test_regular_write_first_rekeys_the_unit_and_preserves_old_update_key(db):
    store = _PointStore()
    old_point = str(uuid.uuid4())
    unit_id, old_body = await _seed(db, point_id=old_point)
    store.points[old_point] = old_body

    result = await _update(db, store, _KEY, "synthetic-new-value-Q42x")
    assert result == unit_id
    assert reference_ops.OPAQUE_KEY.fullmatch(result.concept)
    fts = (await db.execute_fetchall(
        "SELECT concept, body, tags FROM knowledge_fts WHERE unit_id = ?", (unit_id,),
    ))[0]
    assert all(_VALUE not in field for field in fts)
    assert _VALUE not in store.points[(await knowledge.get(db, unit_id))["qdrant_id"]]

    rotated = await _update(db, store, _KEY, "fixture-third-value-P26y")
    assert rotated == unit_id and rotated.concept == result.concept
    row = await knowledge.get(db, unit_id)
    assert row["retrieved_count"] == 5
    assert await reference_ops.reveal_reference(db, row) == ("fixture-third-value-P26y", _DETAIL)

    assert await reference_ops.delete_reference_entry(db, store, unit_id)
    with pytest.raises(UnknownEntryKey):
        await _update(db, store, _KEY, "synthetic-unwritten-value")


async def _pending(db, memory_id, body):
    return await pending_embeddings.create(
        db, id=str(uuid.uuid4()), memory_id=memory_id, content=body, memory_type="episodic",
        collection="episodic_memory", created_at="2026-01-01",
    )


@pytest.fixture
async def migration_store(db, tmp_path, monkeypatch):
    migration = importlib.import_module(f"genesis.db.data_migrations.{_MODULE}")
    monkeypatch.setattr(migration, "genesis_db_path", lambda: tmp_path / "scratch.db")
    monkeypatch.setattr(
        DataMigrationRunner, "_discover", lambda self: [(_MODULE[1:15], _MODULE, Path(_MODULE))],
    )
    qdrant = QdrantClient(":memory:", force_disable_check_same_thread=True)
    ensure_collections(qdrant)
    embedder = SimpleNamespace(
        embed=AsyncMock(return_value=[0.5] * VECTOR_DIM), tracker=None, model_name="fixture",
    )
    provider = MagicMock(return_value=embedder)
    provider.build_chain.return_value = []
    close = qdrant.close
    monkeypatch.setattr(qdrant, "close", lambda: None)
    monkeypatch.setattr(migration, "get_client", lambda: qdrant)
    monkeypatch.setattr(migration, "EmbeddingProvider", provider)
    yield migration, qdrant, embedder
    close()


async def test_runner_replays_old_payload_retirement_and_preserves_audited_lookup(
    db, migration_store, monkeypatch,
):
    migration, qdrant, embedder = migration_store
    key = "example lab access"
    point_id = str(uuid.uuid4())
    unit_id, old_body = await _seed(db, key=key, point_id=point_id)
    for collection in _COLLECTIONS:
        upsert_point(
            qdrant, collection=collection, point_id=point_id,
            vector=[0.5] * VECTOR_DIM, payload={"content": old_body},
        )
    await memory.create(db, memory_id=point_id, content=old_body)
    await memory.create_metadata(db, memory_id=point_id, created_at="2026-01-01")
    pending_id = await _pending(db, point_id, old_body)
    assert not await pending_embeddings.ready_for_provider(db, id=pending_id, memory_id=point_id)

    retrieve = qdrant.retrieve

    def unavailable(*args, **kwargs):
        if point_id in kwargs.get("ids", ()):
            raise ConnectionError("synthetic Qdrant unavailability")
        return retrieve(*args, **kwargs)

    monkeypatch.setattr(qdrant, "retrieve", unavailable)
    first, = await DataMigrationRunner(db).run_pending()
    assert not first["success"]
    assert not await migration.verify()
    assert not await pending_embeddings.ready_for_provider(db, id=pending_id, memory_id=point_id)
    assert await has_open_tombstone(db, memory_id=point_id)
    assert await legacy_credentials.retirement_ids(db) == [point_id]
    interim = await knowledge.get(db, unit_id)
    assert await reference_ops.reveal_reference(db, interim) == (_VALUE, _DETAIL)

    monkeypatch.setattr(qdrant, "retrieve", retrieve)
    second, = await DataMigrationRunner(db).run_pending()
    assert second["success"] and second["summary"] == {"converted": 0, "retired": 1}
    assert await migration.verify()
    assert await DataMigrationRunner(db).run_pending() == []
    assert not await has_open_tombstone(db, memory_id=point_id)
    assert not await db.execute_fetchall("SELECT 1 FROM memory_fts WHERE memory_id = ?", (point_id,))
    assert not await db.execute_fetchall("SELECT 1 FROM memory_metadata WHERE memory_id = ?", (point_id,))
    assert not await pending_embeddings.exists_for_memory(db, memory_id=point_id)
    for collection in _COLLECTIONS:
        assert not qdrant.retrieve(collection, [point_id])
    row = await knowledge.get(db, unit_id)
    assert row["qdrant_id"] == interim["qdrant_id"] != point_id
    assert row["retrieved_count"] == 5
    assert row["name_hash"] == reference_ops.name_hash(key)
    assert row["origin_class"] == "external_untrusted"
    assert row["secret_ref"]
    indexed = (await db.execute_fetchall(
        "SELECT concept, body, tags FROM knowledge_fts WHERE unit_id = ?", (unit_id,),
    ))[0]
    active_memory = (await db.execute_fetchall(
        "SELECT content, tags FROM memory_fts WHERE memory_id = ?", (row["qdrant_id"],),
    ))[0]
    new_point, = qdrant.retrieve("episodic_memory", [row["qdrant_id"]], with_payload=True)
    assert new_point.payload["origin_class"] == "external_untrusted"
    assert (await memory.get_taxonomy(db, row["qdrant_id"]))["origin_class"] == "external_untrusted"
    assert embedder.embed.await_count == 1
    surfaces = (*indexed, *active_memory, str(new_point.payload), embedder.embed.await_args.args[0])
    assert all(_VALUE not in field and _DETAIL not in field for field in surfaces)

    async def vector_lookup(*args, **kwargs):
        points = qdrant.query_points("episodic_memory", query=[0.5] * VECTOR_DIM).points
        return [SimpleNamespace(memory_id=str(point.id)) for point in points]

    monkeypatch.setattr(memory_mcp, "_require_init", lambda: None)
    monkeypatch.setattr(memory_mcp, "_db", db)
    monkeypatch.setattr(memory_mcp, "_retriever", SimpleNamespace(recall=vector_lookup))
    lookup = getattr(reference_lookup, "fn", reference_lookup)
    result, = await lookup(key, kind="credentials", accessor_context="fixture verification")
    assert result["unit_id"] == unit_id and result["concept"] == row["concept"]
    assert result["origin"] == "both"
    assert reference_ops.parse_reference_body(result["body"]) == {"value": _VALUE, "description": _DETAIL}
    assert "legacy_key_digest" not in str(result["meta"])
    assert await db.execute_fetchall(
        "SELECT 1 FROM credential_access_log WHERE unit_id = ? AND accessor_context = 'fixture verification'",
        (unit_id,),
    )


async def test_recovery_skips_prefetched_legacy_body_without_starving_later_items(db, monkeypatch):
    point_id = str(uuid.uuid4())
    _, old_body = await _seed(db, point_id=point_id)
    pending_id = await _pending(db, point_id, old_body)
    eligible_id = str(uuid.uuid4())
    await pending_embeddings.create(
        db, id=eligible_id, memory_id=str(uuid.uuid4()), content="fixture notes", memory_type="episodic",
        collection="episodic_memory", created_at="2026-01-02",
    )
    eligible, = await pending_embeddings.query_pending(db, limit=1)
    assert eligible["id"] == eligible_id
    monkeypatch.setattr(pending_embeddings, "query_pending", AsyncMock(return_value=[
        {"id": pending_id, "memory_id": point_id, "content": old_body},
    ]))
    embedder = SimpleNamespace(embed=AsyncMock())
    worker = EmbeddingRecoveryWorker(db, embedder, None, pace_per_min=0)
    assert await worker.drain_pending() == 0
    embedder.embed.assert_not_awaited()


async def test_masking_preserves_identity_of_a_truncated_extraction_name(db):
    store = _PointStore()
    key = ("x" * 114) + " " + _VALUE[:5]
    unit_id, _ = await _seed(db, key=key, pipeline="extraction_job")
    result = await _update(db, store, key, "next-synthetic-value")
    assert result == unit_id
    assert result.name == ("x" * 114) + " [held]"
    rotated = await _update(db, store, key, "another-synthetic-value")
    assert rotated == unit_id and rotated.name == result.name


async def test_alias_reserves_an_opaque_looking_legacy_key(db, monkeypatch):
    store = _PointStore()
    old_key = "cred-012345abcdef"
    unit_id, _ = await _seed(db, key=old_key)
    values = iter(("111111111111", "012345abcdef", "222222222222"))
    monkeypatch.setattr(knowledge_ingest, "secrets", SimpleNamespace(token_hex=lambda _: next(values)))
    migrated = await _update(db, store, old_key, "synthetic-replacement")
    new = await ingest_knowledge_unit(
        db=db, store=store, project="reference", domain=_DOMAIN, concept="another lab entry",
        content=f"[{_DOMAIN}] another lab entry\n\nValue: second-synthetic-value",
    )
    assert migrated.concept == "cred-111111111111"
    assert new.concept == "cred-222222222222" and new != unit_id
    assert await _update(db, store, old_key, "different-synthetic-value") == unit_id


async def test_failed_retirement_enqueue_rolls_back_held_publication(db, monkeypatch):
    store = _PointStore()
    old_point = str(uuid.uuid4())
    unit_id, old_body = await _seed(db, point_id=old_point)
    store.points[old_point] = old_body

    original = deferred_work.create

    async def interrupt(*args, **kwargs):
        if kwargs["work_type"] == legacy_credentials.WORK_TYPE:
            raise RuntimeError("synthetic publication interruption")
        return await original(*args, **kwargs)

    monkeypatch.setattr(deferred_work, "create", interrupt)
    with pytest.raises(RuntimeError, match="synthetic publication interruption"):
        await _update(db, store, _KEY, "synthetic-replacement")
    row = await knowledge.get(db, unit_id)
    assert row["body"] == old_body and row["concept"] == _KEY and row["secret_ref"] is None
    assert store.points == {old_point: old_body}
    assert await legacy_credentials.remaining(db) == (1, 0)
    assert not await db.execute_fetchall("SELECT id FROM reference_secrets")


async def test_shared_point_stays_until_its_last_reference_is_gone(db, migration_store):
    _, qdrant, _ = migration_store
    old_point = str(uuid.uuid4())
    _, old_body = await _seed(db, point_id=old_point)
    upsert_point(
        qdrant, collection="episodic_memory", point_id=old_point,
        vector=[0.5] * VECTOR_DIM, payload={"content": old_body},
    )
    other, _ = await knowledge.upsert(
        db, project_type="notes", domain="example", source_doc="fixture",
        concept="other reference", body="ordinary body", qdrant_id=old_point,
    )
    await memory.create(db, memory_id=old_point, content=old_body)
    assert await memory.find_exact_duplicate(db, content=old_body) is None
    first, = await DataMigrationRunner(db).run_pending()
    assert not first["success"]
    assert await legacy_credentials.remaining(db) == (0, 1)
    assert qdrant.retrieve("episodic_memory", [old_point])
    assert not await has_open_tombstone(db, memory_id=old_point)
    assert await memory.find_exact_duplicate(db, content=old_body) is None

    assert await knowledge.delete(db, other)
    second, = await DataMigrationRunner(db).run_pending()
    assert second["success"] and second["summary"]["retired"] == 1
    assert not qdrant.retrieve("episodic_memory", [old_point])


async def test_clean_install_skips_service_setup(db, migration_store, monkeypatch):
    migration, _, _ = migration_store
    client = MagicMock(side_effect=AssertionError("no vector client needed"))
    monkeypatch.setattr(migration, "get_client", client)
    outcome, = await DataMigrationRunner(db).run_pending()
    assert outcome["success"] and outcome["summary"] == {"converted": 0, "retired": 0}
    client.assert_not_called()


async def test_legacy_decoder_preserves_exact_value_and_placeholder_update_keeps_it(db, migration_store):
    value = "  synthetic value\nTags: literal value line \t"
    unit_id, _ = await _seed(
        db, key="example reference\nwith a second line", value=value,
        trailer="\nCaptured: session=fixture\ncontinued capture metadata",
    )
    outcome, = await DataMigrationRunner(db).run_pending()
    assert outcome["success"]
    item = await knowledge.get(db, unit_id)
    assert await reference_ops.reveal_reference(db, item) == (value, _DETAIL)

    old_key = "another legacy example"
    prior_id, _ = await _seed(db, key=old_key, value=value)
    await _update(db, _PointStore(), old_key, reference_ops.SECRET_PLACEHOLDER)
    prior = await knowledge.get(db, prior_id)
    assert await reference_ops.reveal_reference(db, prior) == (value, _DETAIL)


@pytest.mark.parametrize(("value", "trailer"), [
    ("synthetic\n\nValue: ambiguous", ""),
    ("synthetic value", "\nCaptured: session=fixture\nTags: fixture"),
])
async def test_ambiguous_legacy_body_stays_eligible(db, migration_store, value, trailer):
    _, _, embedder = migration_store
    key = "example legacy reference"
    unit_id, body = await _seed(db, key=key, value=value, trailer=trailer)
    outcome, = await DataMigrationRunner(db).run_pending()
    assert not outcome["success"]
    item = await knowledge.get(db, unit_id)
    assert item["secret_ref"] is None and item["body"] == body
    embedder.embed.assert_not_awaited()
    with pytest.raises(legacy_credentials.LegacyCredentialUnresolved):
        await _update(db, _PointStore(), key, "fresh-synthetic-value")


async def test_historical_card_name_is_redacted_and_card_value_is_not_held(db):
    store = _PointStore()
    test_number = "4111 1111 1111 1111"
    key = f"fixture label {test_number}"
    unit_id, _ = await _seed(db, key=key)
    stored = await _update(db, store, key, "fresh-synthetic-value")
    assert stored == unit_id and test_number not in stored.name
    assert all(test_number not in content for content in store.points.values())
    retained_id, _ = await _seed(db, key="obsolete fixture entry", value=test_number)
    with pytest.raises(legacy_credentials.LegacyCredentialUnresolved):
        await _update(db, store, "obsolete fixture entry", reference_ops.SECRET_PLACEHOLDER)
    assert (await knowledge.get(db, retained_id))["secret_ref"] is None


async def test_stale_migration_snapshot_cannot_overwrite_a_live_update(db):
    store = _PointStore()
    unit_id, _ = await _seed(db)
    snapshot = await knowledge.get(db, unit_id)
    await _update(db, store, _KEY, "fresh-synthetic-value")
    with pytest.raises(knowledge.CredentialKeyChanged):
        await knowledge_ingest.migrate_inline_credential(store=store, db=db, row=snapshot)
    item = await knowledge.get(db, unit_id)
    assert await reference_ops.reveal_reference(db, item) == ("fresh-synthetic-value", _DETAIL)


async def test_fts_only_old_memory_and_canonical_empty_value_are_migrated(db, migration_store):
    _, qdrant, _ = migration_store
    old_point = str(uuid.uuid4())
    unit_id, body = await _seed(db, key="example no-vector entry", value="", point_id=old_point)
    await memory.create(db, memory_id=old_point, content=body)
    outcome, = await DataMigrationRunner(db).run_pending()
    assert outcome["success"] and outcome["summary"]["retired"] == 1
    assert not qdrant.retrieve("episodic_memory", [old_point])
    assert not await db.execute_fetchall("SELECT 1 FROM memory_fts WHERE memory_id = ?", (old_point,))
    row = await knowledge.get(db, unit_id)
    assert await reference_ops.reveal_reference(db, row) == ("", _DETAIL)


@pytest.mark.parametrize("shared", [False, True])
async def test_inline_delete_leaves_retirement_work_if_it_cannot_remove_the_point(
    db, migration_store, shared,
):
    _, qdrant, _ = migration_store
    old_point = str(uuid.uuid4())
    unit_id, body = await _seed(db, point_id=old_point)
    await memory.create(db, memory_id=old_point, content=body)
    upsert_point(
        qdrant, collection="episodic_memory", point_id=old_point,
        vector=[0.5] * VECTOR_DIM, payload={"content": body},
    )
    if shared:
        other, _ = await knowledge.upsert(
            db, project_type="notes", domain="fixture", source_doc="test",
            concept="other reference", body="ordinary body", qdrant_id=old_point,
        )
    assert await reference_ops.delete_reference_entry(db, _PointStore() if shared else None, unit_id)
    assert await knowledge.get(db, unit_id) is None
    assert await legacy_credentials.remaining(db) == (0, 1)
    assert qdrant.retrieve("episodic_memory", [old_point])
    if shared:
        first, = await DataMigrationRunner(db).run_pending()
        assert not first["success"]
        assert qdrant.retrieve("episodic_memory", [old_point])
        assert await knowledge.delete(db, other)
    outcome, = await DataMigrationRunner(db).run_pending()
    assert outcome["success"] and outcome["summary"]["retired"] == 1
    assert not qdrant.retrieve("episodic_memory", [old_point])


@pytest.mark.parametrize(
    ("project_type", "domain"),
    [
        ("Reference", " Reference.Credentials\t"),
        ("\u00a0Reference\u00a0", "Reference.Credentials"),
        ("Reference", "\u2007Reference.Credentials\u2007"),
    ],
    ids=["ascii", "unicode-project", "unicode-domain"],
)
async def test_mixed_spelling_legacy_row_is_selected_converted_and_canonicalized(
    db, migration_store, project_type, domain,
):
    migration, _, _ = migration_store
    old_point = str(uuid.uuid4())
    unit_id, body = await _seed(
        db, key="example mixed spelling", point_id=old_point,
        project_type=project_type, domain=domain,
    )
    await memory.create(db, memory_id=old_point, content=body)
    assert not await migration.verify()
    assert await legacy_credentials.legacy_unit_ids(db) == [unit_id]
    outcome, = await DataMigrationRunner(db).run_pending()
    assert outcome["success"] and outcome["summary"] == {"converted": 1, "retired": 1}
    assert await legacy_credentials.remaining(db) == (0, 0)
    assert await migration.verify()
    row = await knowledge.get(db, unit_id)
    assert (row["project_type"], row["domain"]) == ("reference", _DOMAIN) and row["secret_ref"]
    assert reference_ops.OPAQUE_KEY.fullmatch(row["concept"])
    assert await reference_ops.reveal_reference(db, row) == (_VALUE, _DETAIL)
    indexed = (await db.execute_fetchall(
        "SELECT concept, body, domain, project_type FROM knowledge_fts WHERE unit_id = ?", (unit_id,),
    ))[0]
    assert tuple(indexed)[2:] == (_DOMAIN, "reference")
    assert all(_VALUE not in field for field in indexed)
    assert not await db.execute_fetchall("SELECT 1 FROM memory_fts WHERE memory_id = ?", (old_point,))
    assert len(await db.execute_fetchall("SELECT id FROM reference_secrets")) == 1


async def test_mixed_spelling_row_whose_name_is_held_canonically_stays_unresolved(db, migration_store):
    key = "example contested name"
    held = await ingest_knowledge_unit(
        db=db, store=_PointStore(), project="reference", domain=_DOMAIN, concept=key,
        content=f"[{_DOMAIN}] {key}\n\nValue: canonical-synthetic-value",
    )
    unit_id, body = await _seed(db, key=key, project_type="REFERENCE")
    outcome, = await DataMigrationRunner(db).run_pending()
    assert not outcome["success"]
    row = await knowledge.get(db, unit_id)
    assert row["project_type"] == "REFERENCE" and row["body"] == body and row["secret_ref"] is None
    kept = await knowledge.get(db, held)
    assert await reference_ops.reveal_reference(db, kept) == ("canonical-synthetic-value", "")
    assert len(await db.execute_fetchall("SELECT id FROM reference_secrets")) == 1


async def test_nonempty_tag_list_of_an_empty_tag_keeps_its_trailer_out_of_the_value(db, migration_store):
    unit_id, body = await _seed(db, key="example empty tag", caller_tags=("",))
    assert body.endswith(f"Value: {_VALUE}\nTags: ")
    outcome, = await DataMigrationRunner(db).run_pending()
    assert outcome["success"]
    row = await knowledge.get(db, unit_id)
    assert await reference_ops.reveal_reference(db, row) == (_VALUE, _DETAIL)
