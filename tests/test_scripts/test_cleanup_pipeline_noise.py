"""scripts/cleanup_pipeline_noise.py: its SQLite commit leaves no queued
embedding work or entity mention behind, and records each delete as completed."""

from __future__ import annotations

import asyncio
import importlib.util
import pathlib
import sqlite3
import types

_SCRIPT = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "cleanup_pipeline_noise.py"


def _load_script() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("cleanup_pipeline_noise", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _StubQdrant:
    deleted: list[str] = []

    def __init__(self, url: str) -> None:
        pass

    def delete(self, collection_name, points_selector):  # noqa: ANN001
        _StubQdrant.deleted.extend(str(p) for p in points_selector.points)


async def _build(path: pathlib.Path) -> None:
    import aiosqlite

    from genesis.db.schema import create_all_tables

    async with aiosqlite.connect(path) as conn:
        await create_all_tables(conn)
        for sql in (
            "INSERT INTO memory_metadata (memory_id, created_at, collection, confidence) "
            "VALUES ('noise', '2026-01-01T00:00:00+00:00', 'knowledge_base', 0.2)",
            "INSERT INTO memory_fts (memory_id, content, source_type, tags, collection) "
            "VALUES ('noise', 'n', 'test', '', 'knowledge_base')",
            "INSERT INTO pending_embeddings (id, memory_id, content, memory_type, collection, "
            "created_at) VALUES ('pe', 'noise', 'n', 'knowledge', 'knowledge_base', "
            "'2026-01-01T00:00:00+00:00')",
            "INSERT INTO entity_mentions (memory_id, entity_id, provenance, source, created_at) "
            "VALUES ('noise', 'ent1', 'EXTRACTED', 'test', '2026-01-01T00:00:00+00:00')",
        ):
            await conn.execute(sql)
        await conn.commit()


def test_cleanup_removes_queue_and_mentions_and_records_the_delete(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert pathlib.Path.home() == tmp_path  # the script hard-codes ~/genesis/data/genesis.db
    db_path = tmp_path / "genesis" / "data" / "genesis.db"
    db_path.parent.mkdir(parents=True)
    asyncio.run(_build(db_path))
    import qdrant_client

    monkeypatch.setattr(qdrant_client, "QdrantClient", _StubQdrant)
    _StubQdrant.deleted = []

    asyncio.run(_load_script().main())

    assert _StubQdrant.deleted == ["noise"]
    raw = sqlite3.connect(db_path)
    try:
        for table in ("memory_metadata", "memory_fts", "pending_embeddings", "entity_mentions"):
            assert (
                raw.execute(f"SELECT COUNT(*) FROM {table} WHERE memory_id = 'noise'").fetchone()[0]
                == 0
            ), table
        assert raw.execute(
            "SELECT status FROM deferred_work_queue WHERE work_type = 'memory_deferred_delete' "
            "AND json_extract(payload_json, '$.topic') = 'noise'"
        ).fetchall() == [("completed",)]
    finally:
        raw.close()
