"""The marker migration that lets boots skip the memory_metadata backfill check.

The database path is patched on the migration module itself (build-session: a
migration imports it directly, so the suite-wide fixture does not isolate it).
"""

from __future__ import annotations

import sqlite3

import pytest

import genesis.db.data_migrations.d20261229000718_backfill_memory_metadata as mig
from genesis.db.schema._tables import FTS5_DDL, TABLES


def _seed(path, *, fts, meta=(), with_fts=True) -> None:
    db = sqlite3.connect(path)
    db.execute(TABLES["memory_metadata"])
    if with_fts:
        db.execute(FTS5_DDL)
        db.executemany(
            "INSERT INTO memory_fts (memory_id, content, source_type, tags, collection) "
            "VALUES (?, 'text', 'test', '', 'episodic_memory')",
            [(m,) for m in fts],
        )
    db.executemany(
        "INSERT INTO memory_metadata (memory_id, created_at) VALUES (?, '2026-01-01T00:00:00+00:00')",
        [(m,) for m in meta],
    )
    db.commit()
    db.close()


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    path = tmp_path / "genesis.db"
    monkeypatch.setattr(mig, "genesis_db_path", lambda: str(path))
    return path


def _snapshot(path):
    db = sqlite3.connect(path)
    try:
        return sorted(db.execute("SELECT memory_id FROM memory_metadata").fetchall())
    finally:
        db.close()


def test_backfill_still_needed_keeps_it_unverified(db_path):
    """Metadata short of FTS: the boot backfill must keep running."""
    _seed(db_path, fts=["a", "b", "c"], meta=["a"])
    before = _snapshot(db_path)
    assert mig.migrate() == {}
    assert mig.verify() is False
    assert _snapshot(db_path) == before  # writes nothing


def test_backfilled_install_completes(db_path):
    _seed(db_path, fts=["a", "b"], meta=["a", "b"])
    assert mig.migrate() == {}
    assert mig.verify() is True


def test_metadata_outnumbering_fts_completes(db_path):
    """The boot trigger, kept: one FTS row without metadata is not the backfill's
    case when metadata outnumbers FTS (the cleanup tripwire reports it)."""
    _seed(db_path, fts=["ghost"], meta=["a", "b"])
    assert mig.verify() is True


def test_duplicate_fts_rows_with_nothing_to_backfill_complete(db_path):
    """Counts alone stay short when memory_fts holds a duplicate id, though every
    FTS row has metadata and the backfill would insert nothing: that completes,
    or the runner would record a failure on every boot."""
    _seed(db_path, fts=["a", "a", "b"], meta=["a", "b"])
    assert mig.verify() is True


def test_fresh_install_completes(db_path):
    _seed(db_path, fts=[])
    assert mig.verify() is True


def test_reads_the_configured_file_when_its_name_has_a_hash(tmp_path, monkeypatch):
    """A raw path in a SQLite URI treats '#' as a fragment: genesis#copy.db would
    open genesis. The configured file still needs the backfill here."""
    target = tmp_path / "genesis#copy.db"
    _seed(target, fts=["a", "b"], meta=[])
    _seed(tmp_path / "genesis", fts=[])  # what a raw URI would open instead
    monkeypatch.setattr(mig, "genesis_db_path", lambda: str(target))
    assert mig.verify() is False


def test_no_fts_table_completes(db_path):
    _seed(db_path, fts=[], with_fts=False)
    assert mig.verify() is True
