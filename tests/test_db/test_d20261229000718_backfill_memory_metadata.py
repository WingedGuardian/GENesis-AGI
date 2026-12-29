"""The memory_metadata backfill, moved from the boot schema pass to a data migration.

Every store it touches is patched on the migration module itself: the database
path and the Qdrant client (build-session: a migration imports these names
directly, so the suite-wide fixture does not isolate it).
"""

from __future__ import annotations

import sqlite3

import pytest

import genesis.db.data_migrations.d20261229000718_backfill_memory_metadata as mig
from genesis.db.schema._tables import FTS5_DDL, TABLES


def _seed(path, *, fts, meta=(), pending=(), with_fts=True) -> None:
    db = sqlite3.connect(path)
    db.execute(TABLES["memory_metadata"])
    db.execute(TABLES["pending_embeddings"])
    if with_fts:
        db.execute(FTS5_DDL)
        db.executemany(
            "INSERT INTO memory_fts (memory_id, content, source_type, tags, collection) "
            "VALUES (?, 'text', 'test', '', ?)",
            fts,
        )
    db.executemany(
        "INSERT INTO memory_metadata (memory_id, created_at) VALUES (?, '2026-01-01T00:00:00+00:00')",
        [(m,) for m in meta],
    )
    db.executemany(
        "INSERT INTO pending_embeddings (id, memory_id, content, memory_type, collection, created_at) "
        "VALUES (?, ?, 'text', 'episodic', 'episodic_memory', ?)",
        [(f"pe-{m}", m, ts) for m, ts in pending],
    )
    db.commit()
    db.close()


def _rows(path) -> dict:
    db = sqlite3.connect(path)
    try:
        return {
            r[0]: r[1:]
            for r in db.execute(
                "SELECT memory_id, created_at, collection, confidence, embedding_status "
                "FROM memory_metadata"
            )
        }
    finally:
        db.close()


class _FakeClient:
    pass


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    path = tmp_path / "genesis.db"
    monkeypatch.setattr(mig, "genesis_db_path", lambda: str(path))
    return path


def _qdrant(monkeypatch, points: dict[str, list[dict]]):
    monkeypatch.setattr(mig, "get_client", lambda: _FakeClient())

    def _scroll(client, *, collection, limit, offset):
        return points.get(collection, []), None

    monkeypatch.setattr(mig, "scroll_points", _scroll)


def test_backfills_each_source_in_priority_order(db_path, monkeypatch):
    _seed(
        db_path,
        fts=[("q1", "episodic_memory"), ("p1", "knowledge_base"), ("e1", None)],
        pending=[("p1", "2026-05-05T00:00:00+00:00"), ("q1", "2026-06-06T00:00:00+00:00")],
    )
    _qdrant(
        monkeypatch,
        {
            "knowledge_base": [
                {
                    "id": "q1",
                    "payload": {"created_at": "2026-04-04T00:00:00+00:00", "confidence": 0.7},
                }
            ]
        },
    )

    assert mig.verify() is False
    assert mig.migrate() == {"inserted": 3, "qdrant": 1, "pending": 1, "epoch": 1}
    assert mig.verify() is True
    assert _rows(db_path) == {
        "q1": ("2026-04-04T00:00:00+00:00", "knowledge_base", 0.7, "embedded"),
        "p1": ("2026-05-05T00:00:00+00:00", "knowledge_base", None, "pending"),
        "e1": ("1970-01-01T00:00:00+00:00", "episodic_memory", None, "fts5_only"),
    }


def test_qdrant_down_falls_back(db_path, monkeypatch):
    _seed(db_path, fts=[("q1", "episodic_memory")])

    def _down():
        raise ConnectionError("qdrant down")

    monkeypatch.setattr(mig, "get_client", _down)
    assert mig.migrate()["epoch"] == 1
    assert _rows(db_path)["q1"][3] == "fts5_only"


def test_fresh_install_is_a_noop(db_path, monkeypatch):
    _seed(db_path, fts=[])
    monkeypatch.setattr(mig, "get_client", pytest.fail)
    assert mig.verify() is True
    assert mig.migrate() == {"inserted": 0}


def test_metadata_already_outnumbers_fts_is_a_noop(db_path, monkeypatch):
    """The boot-time trigger, kept: one FTS row without metadata is not this
    migration's case when metadata outnumbers FTS (the cleanup tripwire reports it)."""
    _seed(db_path, fts=[("ghost", "episodic_memory")], meta=["a", "b"])
    monkeypatch.setattr(mig, "get_client", pytest.fail)
    assert mig.verify() is True
    assert mig.migrate() == {"inserted": 0}
    assert "ghost" not in _rows(db_path)


def test_no_fts_table_is_a_noop(db_path, monkeypatch):
    _seed(db_path, fts=[], with_fts=False)
    monkeypatch.setattr(mig, "get_client", pytest.fail)
    assert mig.verify() is True
    assert mig.migrate() == {"inserted": 0}


def test_rerun_inserts_nothing(db_path, monkeypatch):
    _seed(db_path, fts=[("e1", "episodic_memory")])
    monkeypatch.setattr(mig, "get_client", lambda: (_ for _ in ()).throw(ConnectionError()))
    mig.migrate()
    assert mig.migrate() == {"inserted": 0}
