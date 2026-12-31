"""idx_deferred_work_type_status: on both build paths, and used by the delete-record reads.

Completed delete records are kept a year, so every lookup of one id's record
must not scan every row of the type (``idx_deferred_work_type`` alone does).
"""

from __future__ import annotations

import importlib

import aiosqlite
import pytest

from genesis.db.crud import memory_links
from genesis.db.schema._tables import INDEXES
from genesis.memory import delete_tombstones

MIGRATION = "20261231000546_deferred_work_type_status_index"
INDEX = "idx_deferred_work_type_status"


def _migration():
    return importlib.import_module(f"genesis.db.migrations.{MIGRATION}")


def _normalize(sql: str) -> str:
    return " ".join(sql.split())


def test_index_ddl_matches_between_build_paths():
    in_tables = [s for s in INDEXES if INDEX in s]
    assert [_normalize(s) for s in in_tables] == [_normalize(_migration()._INDEX_DDL)]


async def _indexes(conn) -> set[str]:
    rows = await conn.execute_fetchall("SELECT name FROM sqlite_master WHERE type = 'index'")
    return {r[0] for r in rows}


async def test_up_adds_the_index_idempotently(tmp_path):
    async with aiosqlite.connect(tmp_path / "legacy.db") as conn:
        await conn.execute(
            "CREATE TABLE deferred_work_queue (id TEXT PRIMARY KEY, work_type TEXT NOT NULL, "
            "status TEXT NOT NULL DEFAULT 'pending', completed_at TEXT)"
        )
        await _migration().up(conn)
        await _migration().up(conn)  # a retried migration must not explode
        assert INDEX in await _indexes(conn)


async def test_up_is_a_noop_before_the_table_exists(tmp_path):
    async with aiosqlite.connect(tmp_path / "empty.db") as conn:
        await _migration().up(conn)  # pre-base path: create_all_tables builds it
        assert INDEX not in await _indexes(conn)


@pytest.fixture
async def traced(tmp_path):
    from genesis.db.schema import create_all_tables

    conn = await aiosqlite.connect(tmp_path / "plan.db")
    await create_all_tables(conn)
    for ddl in INDEXES:
        await conn.execute(ddl)
    await conn.commit()
    seen: list[str] = []
    await conn.set_trace_callback(seen.append)
    try:
        yield conn, seen
    finally:
        await conn.close()


async def _plan(conn, sql: str) -> str:
    rows = await conn.execute_fetchall("EXPLAIN QUERY PLAN " + sql)
    return "\n".join(r[3] for r in rows)


@pytest.mark.parametrize("lookup", ["has_open_tombstone", "has_completed_tombstone"])
async def test_delete_record_lookups_use_the_index(traced, lookup):
    conn, seen = traced
    await getattr(delete_tombstones, lookup)(conn, memory_id="m1")
    await conn.set_trace_callback(None)
    plan = await _plan(conn, next(s for s in seen if "deferred_work_queue" in s))
    assert INDEX in plan, plan


async def test_link_insert_guard_uses_the_index(traced):
    conn, seen = traced
    await memory_links.create(
        conn,
        source_id="a",
        target_id="b",
        link_type="supports",
        created_at="2026-01-01T00:00:00+00:00",
        vector_search_started_at="2026-01-01T00:00:00+00:00",
    )
    await conn.set_trace_callback(None)
    plan = await _plan(conn, next(s for s in seen if "deferred_work_queue" in s))
    assert INDEX in plan, plan
