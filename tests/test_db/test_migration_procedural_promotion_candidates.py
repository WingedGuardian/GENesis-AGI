"""Migration 20261212191139 — idx_procedural_promotion_candidates (#4960).

Verifies the covering index is created on a pre-existing procedural_memory
table (the existing-DB upgrade path), the add is idempotent, a missing table
is a safe no-op (the runner's lifecycle tests apply migrations to a bare DB),
and the DDL matches the canonical INDEXES entry byte-for-byte (the covering
property depends on the exact column set). Mirrors the 0049 shape.
"""

from __future__ import annotations

import importlib

import aiosqlite
import pytest

MIG = importlib.import_module(
    "genesis.db.migrations.20261212191139_procedural_promotion_candidates_index"
)

_DDL = """
    CREATE TABLE procedural_memory (
        id TEXT PRIMARY KEY, task_type TEXT NOT NULL, confidence REAL NOT NULL DEFAULT 0.0,
        activation_tier TEXT NOT NULL DEFAULT 'DORMANT',
        success_count INTEGER NOT NULL DEFAULT 0,
        failure_count INTEGER NOT NULL DEFAULT 0,
        failure_modes TEXT, promotion_history TEXT,
        draft INTEGER NOT NULL DEFAULT 1,
        invocation_count INTEGER NOT NULL DEFAULT 0,
        tool_trigger TEXT, lesson TEXT,
        deprecated INTEGER NOT NULL DEFAULT 0,
        quarantined INTEGER NOT NULL DEFAULT 0
    )
"""


async def _indexes(db: aiosqlite.Connection) -> set[str]:
    cur = await db.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='procedural_memory'"
    )
    return {row[0] for row in await cur.fetchall()}


@pytest.mark.asyncio
async def test_up_adds_index_to_existing_table(tmp_path):
    async with aiosqlite.connect(str(tmp_path / "t.db")) as db:
        await db.execute(_DDL)
        assert "idx_procedural_promotion_candidates" not in await _indexes(db)
        await MIG.up(db)
        assert "idx_procedural_promotion_candidates" in await _indexes(db)


@pytest.mark.asyncio
async def test_up_is_idempotent(tmp_path):
    async with aiosqlite.connect(str(tmp_path / "t.db")) as db:
        await db.execute(_DDL)
        await MIG.up(db)
        await MIG.up(db)  # second run must not raise
        assert "idx_procedural_promotion_candidates" in await _indexes(db)


@pytest.mark.asyncio
async def test_up_noop_when_table_absent(tmp_path):
    async with aiosqlite.connect(str(tmp_path / "t.db")) as db:
        await MIG.up(db)  # no procedural_memory — safe no-op
        cur = await db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='procedural_memory'"
        )
        assert await cur.fetchone() is None


@pytest.mark.asyncio
async def test_down_drops_index(tmp_path):
    async with aiosqlite.connect(str(tmp_path / "t.db")) as db:
        await db.execute(_DDL)
        await MIG.up(db)
        await MIG.down(db)
        assert "idx_procedural_promotion_candidates" not in await _indexes(db)


def test_ddl_matches_canonical_indexes_entry():
    from genesis.db.schema._tables import INDEXES

    canonical = next(s for s in INDEXES if "idx_procedural_promotion_candidates" in s)
    assert canonical == MIG._INDEX_DDL
