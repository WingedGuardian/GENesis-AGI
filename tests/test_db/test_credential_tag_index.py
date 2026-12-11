"""Credential tag normalization on legacy data and both FTS write paths."""

from importlib import import_module

from genesis.db.crud import knowledge, memory
from genesis.memory.neighbour_labels import _VALUE_ROWS_SQL, credential_ids_among

_PADDED_TEXT = "router\u2003credentials\u2003other"
_ESCAPED_JSON = r'["\u0063redentials", "router"]'
_PADDED_JSON = r'["\u00a0reference.credentials\u00a0", "router"]'


async def test_migration_backfills_both_indexes_and_is_idempotent(db):
    migration = import_module("genesis.db.migrations.20261209020715_credential_tag_index")
    await db.execute(
        "INSERT INTO memory_fts (rowid, memory_id, tags) VALUES (-42, 'legacy-memory', ?)",
        (_PADDED_TEXT,),
    )
    await db.execute(
        "INSERT INTO knowledge_fts (unit_id, tags) VALUES ('legacy-knowledge', ?)",
        (_ESCAPED_JSON,),
    )
    ids = ["legacy-memory", "legacy-knowledge"]
    assert await credential_ids_among(db, ids) == set()

    for _ in range(2):
        await migration.up(db)
        await db.commit()
        assert await credential_ids_among(db, ids) == set(ids)

    rows = await db.execute_fetchall("EXPLAIN QUERY PLAN " + _VALUE_ROWS_SQL, (knowledge.CREDENTIAL_DOMAIN,))
    assert any("SEARCH ku USING INDEX idx_knowledge_units_credential_key" in row[3] for row in rows)


async def test_normalized_fts_writes_preserve_source_tags_and_replacements(db):
    await memory.create(db, memory_id="memo", content="router", tags=_PADDED_TEXT)
    fields = {"project_type": "fixture", "domain": "manual", "source_doc": "fixture",
              "concept": "router", "body": "ordinary text", "id": "manual"}
    await knowledge.insert(db, **fields, tags=_PADDED_JSON, qdrant_id="point")
    ids = ["memo", "manual", "point"]
    assert await credential_ids_among(db, ids) == set(ids)
    row, = await db.execute_fetchall("SELECT tags FROM knowledge_units WHERE id = 'manual'")
    assert row[0] == _PADDED_JSON

    await memory.upsert(db, memory_id="memo", content="router replacement", tags=_ESCAPED_JSON)
    await knowledge.upsert(db, **fields, tags=_ESCAPED_JSON, qdrant_id="point")
    assert await credential_ids_among(db, ids) == set(ids)

    await memory.upsert(db, memory_id="memo", content="router replacement", tags="router")
    await knowledge.upsert(db, **fields, tags='["router"]', qdrant_id="point")
    assert await credential_ids_among(db, ids) == set()


async def test_credential_tag_migration_preserves_unrelated_json_tag_text(db):
    migration = import_module("genesis.db.migrations.20261209020715_credential_tag_index")
    stored = r'["\u0063redentials", "café", "fran\u00e7ais", "\ud800"]'
    expected = stored.replace(r"\u0063redentials", "credentials")
    await db.execute("INSERT INTO memory_fts (memory_id, tags) VALUES ('legacy', ?)", (stored,))
    await db.execute("INSERT INTO knowledge_fts (unit_id, tags) VALUES ('legacy', ?)", (stored,))

    await migration.up(db)
    await db.commit()

    memory_rows = await db.execute_fetchall("SELECT tags FROM memory_fts WHERE memory_id = 'legacy'")
    knowledge_rows = await db.execute_fetchall("SELECT tags FROM knowledge_fts WHERE unit_id = 'legacy'")
    assert memory_rows[0][0] == knowledge_rows[0][0] == expected
    assert await credential_ids_among(db, ["legacy"]) == {"legacy"}
    assert await db.execute_fetchall("SELECT memory_id FROM memory_fts WHERE memory_fts MATCH ?", ('tags:"café"',))


def test_taxonomy_backfill_preserves_unrelated_fts_tag_text(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing
    from types import SimpleNamespace
    from unittest.mock import Mock

    from scripts import backfill_memory_taxonomy

    monkeypatch.setattr(backfill_memory_taxonomy, "Path", SimpleNamespace(home=lambda: tmp_path))
    monkeypatch.setattr("qdrant_client.QdrantClient", Mock())
    monkeypatch.setattr(
        backfill_memory_taxonomy, "classify",
        lambda *_args, **_kwargs: SimpleNamespace(wing="fixture", room="fixture"),
    )
    path = tmp_path / "genesis" / "data" / "genesis.db"
    path.parent.mkdir(parents=True)
    arrays = r'["\u0063redentials", "café", "fran\u00e7ais", "\ud800"]'
    rows = [("array", arrays), ("string", '"café"'), ("empty", "[]"), ("flat", _PADDED_TEXT)]
    expected = [
        ("array", arrays.replace(r"\u0063redentials", "credentials")[:-1] + ', "wing:fixture"]'),
        ("string", '["café", "wing:fixture"]'),
        ("empty", '["wing:fixture"]'),
        ("flat", "router credentials other wing:fixture"),
    ]
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE memory_metadata (memory_id TEXT, wing TEXT, room TEXT)")
        db.execute("CREATE VIRTUAL TABLE memory_fts USING fts5(memory_id, content, source_type, tags, collection)")
        db.executemany("INSERT INTO memory_fts (memory_id, tags) VALUES (?, ?)", rows)
        db.commit()

        for _ in range(2):
            backfill_memory_taxonomy.main()
            assert db.execute("SELECT memory_id, tags FROM memory_fts ORDER BY rowid").fetchall() == expected
            assert db.execute(
                "SELECT memory_id FROM memory_fts WHERE memory_fts MATCH ? ORDER BY rowid",
                ('tags:"café"',),
            ).fetchall() == [("array",), ("string",)]
