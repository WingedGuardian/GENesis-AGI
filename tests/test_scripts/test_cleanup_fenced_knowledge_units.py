"""scripts/cleanup_fenced_knowledge_units.py: a deferred memory-layer delete
keeps the knowledge_units row for a re-run and is reported as failed."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import pathlib
import sqlite3
import types
from unittest.mock import AsyncMock, MagicMock

_SCRIPT = (
    pathlib.Path(__file__).resolve().parents[2] / "scripts" / "cleanup_fenced_knowledge_units.py"
)


def _load_script() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("cleanup_fenced_knowledge_units", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _build(path: pathlib.Path) -> None:
    import aiosqlite

    from genesis.db.schema import create_all_tables

    body = "Anticipatory Research\n\n```json\n" + json.dumps({"findings": []}) + "\n```"
    async with aiosqlite.connect(path) as conn:
        await create_all_tables(conn)
        await conn.execute(
            "INSERT INTO knowledge_units (id, project_type, domain, source_doc, concept, body, "
            "ingested_at, qdrant_id) VALUES ('ku1', 'genesis', 'research', 'intake:surplus', "
            "'c', ?, '2026-01-01T00:00:00+00:00', 'q1')",
            (body,),
        )
        await conn.commit()


def test_deferred_delete_keeps_the_row_and_fails_the_run(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GENESIS_HOME", str(tmp_path / ".genesis"))
    from genesis.env import genesis_db_path

    db_path = genesis_db_path()  # conftest isolates it per test
    assert pathlib.Path.home() == tmp_path
    assert db_path.is_relative_to(tmp_path)  # never the live database
    asyncio.run(_build(db_path))

    import qdrant_client

    import genesis.knowledge.manifest as manifest
    import genesis.memory.embeddings as embeddings
    import genesis.memory.linker as linker
    import genesis.memory.store as store_mod

    store = MagicMock()
    store.delete = AsyncMock(return_value={"deferred": True})
    # The manifest root is fixed at import; keep the old code's cleanup off it.
    monkeypatch.setattr(manifest, "_KNOWLEDGE_ROOT", tmp_path / "knowledge")
    monkeypatch.setattr(qdrant_client, "QdrantClient", MagicMock())
    monkeypatch.setattr(embeddings, "EmbeddingProvider", MagicMock())
    monkeypatch.setattr(linker, "MemoryLinker", MagicMock())
    monkeypatch.setattr(store_mod, "MemoryStore", MagicMock(return_value=store))

    caplog.set_level(logging.INFO, logger="cleanup_fenced_ku")
    code = asyncio.run(_load_script().main(execute=True, limit=None))

    store.delete.assert_awaited_once_with("q1")
    raw = sqlite3.connect(db_path)
    try:
        assert raw.execute("SELECT id FROM knowledge_units").fetchall() == [("ku1",)]
    finally:
        raw.close()
    assert code == 1
    assert any(
        "failed the memory-layer cascade" in r.getMessage() and "ku1" in r.getMessage()
        for r in caplog.records
    )
