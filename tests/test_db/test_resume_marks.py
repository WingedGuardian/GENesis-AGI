"""resume_marks: schema on both build paths, and its CRUD.

A fresh install builds the table from ``db/schema/_tables.py``; an existing one
gets it from migration 20261202192656. Both must agree.
"""

from __future__ import annotations

import importlib

import aiosqlite
import pytest

from genesis.db.crud import resume_marks
from genesis.db.schema._tables import TABLES

MIGRATION = "20261202192656_resume_marks"
JUDGE_KEYS_MIGRATION = "20261202200205_resume_marks_judge_keys"


def _migration(name=MIGRATION):
    return importlib.import_module(f"genesis.db.migrations.{name}")


def _normalize(sql: str) -> str:
    return " ".join(sql.split())


def test_table_ddl_matches_between_build_paths():
    assert _normalize(_migration()._TABLE_DDL) == _normalize(TABLES["resume_marks"])


@pytest.fixture
async def conn(tmp_path):
    db = await aiosqlite.connect(str(tmp_path / "marks.db"))
    try:
        for _ in range(2):  # idempotent
            await _migration().up(db)
            await _migration(JUDGE_KEYS_MIGRATION).up(db)
        await db.commit()
        yield db
    finally:
        await db.close()


async def _upsert(db, session_id="s1", verdict="MARK", **kw):
    fields = {"size_at_judge": 100, "last_entry_ts_at_judge": "2026-12-01T00:00:00Z"}
    fields.update(kw)
    await resume_marks.upsert_verdict(db, session_id=session_id, verdict=verdict, **fields)


async def test_upsert_and_get(conn):
    await _upsert(
        conn,
        judge_a="DONE",
        judge_a_confidence="high",
        judge_a_model="m-a",
        judge_b="DONE",
        judge_b_confidence="medium",
        audit="CONFIRM",
    )
    row = await resume_marks.get(conn, "s1")
    assert row["verdict"] == "MARK"
    assert row["judge_a"] == "DONE" and row["judge_a_model"] == "m-a"
    assert (row["judge_a_confidence"], row["judge_b_confidence"]) == ("high", "medium")
    assert row["size_at_judge"] == 100
    assert row["judged_at"]
    assert await resume_marks.get(conn, "missing") is None


async def test_rejudge_overwrites_the_verdict_and_keeps_marked_at(conn):
    await _upsert(conn)
    assert await resume_marks.mark(conn, "s1", marked_at="2026-12-02T06:00:00+00:00")
    await _upsert(conn, judge_b_confidence="high")
    await _upsert(conn, verdict="NOT_DONE", size_at_judge=250, judge_a="NOT_DONE")
    row = await resume_marks.get(conn, "s1")
    assert row["verdict"] == "NOT_DONE" and row["size_at_judge"] == 250
    assert row["audit"] is None  # stale stage answers do not survive a rejudge
    assert row["judge_b_confidence"] is None
    assert row["marked_at"] == "2026-12-02T06:00:00+00:00"


@pytest.mark.parametrize("verdict", ["FAILED", "DONE", ""])
async def test_failures_and_unknown_verdicts_are_never_stored(conn, verdict):
    with pytest.raises(ValueError):
        await _upsert(conn, verdict=verdict)
    assert await resume_marks.get(conn, "s1") is None


async def test_mark_only_applies_to_a_mark_verdict(conn):
    await _upsert(conn, session_id="vetoed", verdict="VETO", veto="A")
    assert not await resume_marks.mark(conn, "vetoed")
    assert not await resume_marks.mark(conn, "absent")
    assert (await resume_marks.get(conn, "vetoed"))["marked_at"] is None


async def test_remark_clears_the_old_strip(conn):
    await _upsert(conn)
    await resume_marks.mark(conn, "s1", marked_at="2026-12-01T06:00:00+00:00")
    await conn.execute("UPDATE resume_marks SET stripped_seen_at = 'x' WHERE session_id = 's1'")
    assert await resume_marks.mark(conn, "s1", marked_at="2026-12-03T06:00:00+00:00")
    row = await resume_marks.get(conn, "s1")
    assert row["stripped_seen_at"] is None
    assert row["marked_at"] == "2026-12-03T06:00:00+00:00"


async def test_delete_missing_refuses_an_empty_listing(conn, caplog):
    """An unreadable transcript folder lists nothing; that must not wipe the table."""
    await _upsert(conn, session_id="keep")
    assert await resume_marks.delete_missing(conn, []) == 0
    assert await resume_marks.get(conn, "keep") is not None
    assert "refusing to delete" in caplog.text


async def test_delete_missing(conn):
    for sid in ("keep", "gone1", "gone2"):
        await _upsert(conn, session_id=sid)
    assert await resume_marks.delete_missing(conn, {"keep", "never-judged"}) == 2
    assert await resume_marks.get(conn, "keep") is not None
    assert await resume_marks.get(conn, "gone1") is None
    assert await resume_marks.delete_missing(conn, ["keep"]) == 0


async def test_judge_keys_on_both_build_paths(tmp_path):
    """The base path adds the columns after creating the table; the migration skips a missing table."""
    from genesis.db.schema import create_all_tables

    async with aiosqlite.connect(str(tmp_path / "base.db")) as db:
        await create_all_tables(db)
        cols = [
            r[1] for r in await (await db.execute("PRAGMA table_info(resume_marks)")).fetchall()
        ]
        assert cols[-2:] == ["prompt_hash", "context_hash"]
    async with aiosqlite.connect(str(tmp_path / "empty.db")) as db:
        await _migration(JUDGE_KEYS_MIGRATION).up(db)  # no table: a no-op


async def test_record_stripped_only_after_a_mark_and_once(conn):
    await _upsert(conn, prompt_hash="abc", context_hash="def")
    row = await resume_marks.get(conn, "s1")
    assert (row["prompt_hash"], row["context_hash"]) == ("abc", "def")
    assert not await resume_marks.record_stripped(conn, "s1")  # never marked
    await resume_marks.mark(conn, "s1")
    assert await resume_marks.record_stripped(conn, "s1", seen_at="t1")
    assert not await resume_marks.record_stripped(conn, "s1", seen_at="t2")
    assert (await resume_marks.get(conn, "s1"))["stripped_seen_at"] == "t1"
