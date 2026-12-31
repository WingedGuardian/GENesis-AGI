"""Degraded-mode memory delete (no MemoryStore): one commit, a full cleanup and a
completed delete record, so the recovery worker cannot publish the memory later
and the reconcile can tell its leftovers from a lost save."""

from __future__ import annotations

import asyncio
import sqlite3
from unittest.mock import AsyncMock, MagicMock, patch

import aiosqlite
import pytest
from flask import Flask

from genesis.dashboard.api import blueprint

_SEED = (
    "INSERT INTO memory_fts (memory_id, content, source_type, tags, collection) "
    "VALUES ('m1', 'body', 'test', '', 'episodic_memory')",
    "INSERT INTO memory_metadata (memory_id, created_at, collection, embedding_status) "
    "VALUES ('m1', '2026-01-01T00:00:00+00:00', 'episodic_memory', 'pending')",
    "INSERT INTO pending_embeddings (id, memory_id, content, memory_type, collection, created_at) "
    "VALUES ('pe1', 'm1', 'body', 'episodic', 'episodic_memory', '2026-01-01T00:00:00+00:00')",
    "INSERT INTO memory_links (source_id, target_id, link_type, strength, created_at) "
    "VALUES ('m1', 'other', 'supports', 0.5, '2026-01-01T00:00:00+00:00')",
    "INSERT INTO entity_mentions (memory_id, entity_id, provenance, source, created_at) "
    "VALUES ('m1', 'ent1', 'EXTRACTED', 'test', '2026-01-01T00:00:00+00:00')",
)


async def _open(path: str) -> aiosqlite.Connection:
    from genesis.db.schema import create_all_tables

    conn = await aiosqlite.connect(path)
    conn.row_factory = aiosqlite.Row
    await create_all_tables(conn)
    for sql in _SEED:
        await conn.execute(sql)
    await conn.commit()
    return conn


def test_degraded_delete_cleans_every_row_and_records_the_delete(tmp_path):
    path = str(tmp_path / "g.db")
    conn = asyncio.run(_open(path))
    rt = MagicMock(is_bootstrapped=True, db=conn, memory_store=None)
    app = Flask(__name__)
    app.register_blueprint(blueprint)
    app.config["TESTING"] = True
    try:
        with patch("genesis.runtime.GenesisRuntime") as runtime:
            runtime.instance.return_value = rt
            resp = app.test_client().delete("/api/genesis/memory/m1")
        assert resp.status_code == 200

        from genesis.resilience.embedding_recovery import EmbeddingRecoveryWorker

        qdrant = MagicMock()
        worker = EmbeddingRecoveryWorker(conn, MagicMock(embed=AsyncMock()), qdrant, pace_per_min=0)
        assert asyncio.run(worker.drain_pending()) == 0
        qdrant.upsert.assert_not_called()
    finally:
        asyncio.run(conn.close())

    raw = sqlite3.connect(path)
    try:
        for table in ("memory_fts", "memory_metadata", "pending_embeddings", "entity_mentions"):
            assert (
                raw.execute(f"SELECT COUNT(*) FROM {table} WHERE memory_id = 'm1'").fetchone()[0]
                == 0
            ), table
        assert raw.execute("SELECT COUNT(*) FROM memory_links").fetchone()[0] == 0
        assert raw.execute(
            "SELECT status FROM deferred_work_queue WHERE work_type = 'memory_deferred_delete' "
            "AND json_extract(payload_json, '$.topic') = 'm1'"
        ).fetchall() == [("completed",)]
    finally:
        raw.close()


def test_degraded_delete_still_refuses_an_embedded_memory(tmp_path):
    """Control: the refusal comes before any write, so no record is left either."""
    path = str(tmp_path / "g.db")
    conn = asyncio.run(_open(path))
    asyncio.run(conn.execute("UPDATE memory_metadata SET embedding_status = 'embedded'"))
    asyncio.run(conn.commit())
    rt = MagicMock(is_bootstrapped=True, db=conn, memory_store=None)
    app = Flask(__name__)
    app.register_blueprint(blueprint)
    try:
        with patch("genesis.runtime.GenesisRuntime") as runtime:
            runtime.instance.return_value = rt
            resp = app.test_client().delete("/api/genesis/memory/m1")
        assert resp.status_code == 503
    finally:
        asyncio.run(conn.close())
    raw = sqlite3.connect(path)
    try:
        assert raw.execute("SELECT COUNT(*) FROM deferred_work_queue").fetchone()[0] == 0
        assert raw.execute("SELECT COUNT(*) FROM memory_metadata").fetchone()[0] == 1
    finally:
        raw.close()



def test_degraded_delete_of_an_unknown_id_records_nothing(tmp_path):
    """Nothing to delete (no full-text row, no metadata): no completed delete
    is recorded, or the reconcile would later treat a same-id point as licensed."""
    path = str(tmp_path / "g.db")
    conn = asyncio.run(_open(path))
    rt = MagicMock(is_bootstrapped=True, db=conn, memory_store=None)
    app = Flask(__name__)
    app.register_blueprint(blueprint)
    try:
        with patch("genesis.runtime.GenesisRuntime") as runtime:
            runtime.instance.return_value = rt
            resp = app.test_client().delete("/api/genesis/memory/nobody")
        assert resp.status_code == 404
    finally:
        asyncio.run(conn.close())
    raw = sqlite3.connect(path)
    try:
        assert raw.execute("SELECT COUNT(*) FROM deferred_work_queue").fetchone()[0] == 0
    finally:
        raw.close()



@pytest.mark.parametrize(
    "result,wording",
    [
        ({"deferred": True}, "vector store unavailable"),
        ({"deferred": True, "intent_failed": True}, "delete record could not be written"),
    ],
)
def test_deferred_delete_names_its_cause(result, wording):
    store = MagicMock()
    store.delete = AsyncMock(return_value=result)
    rt = MagicMock(is_bootstrapped=True, db=MagicMock(), memory_store=store)
    app = Flask(__name__)
    app.register_blueprint(blueprint)
    with patch("genesis.runtime.GenesisRuntime") as runtime:
        runtime.instance.return_value = rt
        resp = app.test_client().delete("/api/genesis/memory/m1")
    assert resp.status_code == 503
    assert wording in resp.get_json()["detail"]
