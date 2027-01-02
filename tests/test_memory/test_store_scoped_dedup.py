"""Actual store + owned SQLite coverage for normalized duplicate identity."""
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from genesis.db.crud import memory
from genesis.memory import entity_resolution
from genesis.memory.store import MemoryStore
from genesis.perception.confidence import ConfidenceGatesConfig


@pytest.fixture
def owned_store(db, monkeypatch):
    monkeypatch.setattr(entity_resolution, "load_aliases", lambda: {"CC": "Claude Code", "équipe": "Team"})
    legacy = Mock(wraps=entity_resolution.legacy_normalize_content)
    monkeypatch.setattr(entity_resolution, "legacy_normalize_content", legacy)
    monkeypatch.setattr("genesis.perception.confidence.load_config", ConfidenceGatesConfig)
    embeddings = MagicMock()
    embeddings.embed = AsyncMock(side_effect=AssertionError("unexpected embedding"))
    return MemoryStore(embedding_provider=embeddings, qdrant_client=MagicMock(), db=db), legacy


@pytest.mark.parametrize(
    "text", ["CC helps", "cc helps", "ÉQUIPE 東京", "unchanged", "see src/genesis/cc/x.py and ~/.genesis/cc-tmp"]
)
async def test_actual_store_keeps_the_text_as_written(db, owned_store, text):
    store, _ = owned_store
    first, created = await store.store_reporting_creation(text, "synthetic", force_fts5_only=True)
    assert created is True
    second, created = await store.store_reporting_creation(text, "synthetic", force_fts5_only=True)
    assert (second, created) == (first, False)
    rows = await db.execute_fetchall("SELECT content FROM memory_fts")
    assert [row[0] for row in rows] == [text]  # byte for byte: no alias rewrite
    assert await store.store(text, "synthetic", force_fts5_only=True) == first
    store._embeddings.embed.assert_not_awaited()


async def test_raw_match_precedes_the_legacy_normalised_form(db, owned_store):
    store, legacy = owned_store
    # a row stored by the old rule is still found
    await memory.create(db, memory_id="legacy", content="Claude Code helps")
    await memory.create_metadata(db, memory_id="legacy", created_at="2020-01-01T00:00:00+00:00")
    assert await store.store_reporting_creation("CC helps", "synthetic") == ("legacy", False)
    # an exact row wins over it
    await memory.create(db, memory_id="raw", content="CC helps")
    await memory.create_metadata(db, memory_id="raw", created_at="2020-01-01T00:00:00+00:00")
    assert await store.store_reporting_creation("CC helps", "synthetic") == ("raw", False)
    assert legacy.call_count == 2


async def test_failed_legacy_normalisation_preserves_raw_dedup(db, owned_store):
    store, legacy = owned_store
    legacy.side_effect = RuntimeError("owned alias failure")
    await memory.create(db, memory_id="raw", content="CC helps")
    await memory.create_metadata(db, memory_id="raw", created_at="2020-01-01T00:00:00+00:00")
    assert await store.store_reporting_creation("CC helps", "synthetic") == ("raw", False)
    legacy.assert_called_once_with("CC helps")


@pytest.mark.parametrize("scope", [None, "worker", ""])
async def test_raw_fallback_keeps_the_same_visibility_scope(db, owned_store, scope):
    store, _ = owned_store
    for mid, subsystem in [("other", "unrelated"), ("own", scope)]:
        await memory.create(db, memory_id=mid, content="CC helps")
        await memory.create_metadata(
            db, memory_id=mid, created_at="2020-01-01T00:00:00+00:00",
            source_subsystem=subsystem,
        )
    assert await store.store_reporting_creation(
        "CC helps", "synthetic", source_subsystem=scope,
    ) == ("own", False)


async def test_unchanged_text_looks_up_once(db, owned_store, monkeypatch):
    store, _ = owned_store
    lookup = AsyncMock(wraps=memory.find_exact_duplicate)
    monkeypatch.setattr(memory, "find_exact_duplicate", lookup)
    await store.store("unchanged", "synthetic", force_fts5_only=True)
    lookup.assert_awaited_once_with(db, content="unchanged", source_subsystem=None)


async def test_actual_store_dedup_keeps_subsystem_and_user_identities_separate(db, owned_store):
    store, _ = owned_store
    ids = []
    for subsystem in [None, "worker", "other", ""]:
        mid, created = await store.store_reporting_creation("CC helps", "synthetic", source_subsystem=subsystem, force_fts5_only=True)
        assert created
        ids.append(mid)
        assert await store.store_reporting_creation("CC helps", "synthetic", source_subsystem=subsystem) == (mid, False)
    assert len(set(ids)) == 4
