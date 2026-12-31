"""Exercise session ownership through actual database and application boundaries."""

from datetime import UTC, datetime, timedelta
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import Mock

import aiosqlite
import pytest

from genesis.cc import foreground_reaper
from genesis.dashboard.routes import cc_sessions as dashboard
from genesis.db.crud import cc_sessions
from genesis.memory import extraction_job
from genesis.observability.snapshots.memory_health import _extraction_coverage
from genesis.resilience.cc_budget import CCBudgetTracker

NOW = datetime(2026, 12, 31, 10, tzinfo=UTC)


async def insert(db, name, client, age=0):
    ts = (NOW - timedelta(minutes=age)).isoformat()
    await db.execute(
        """INSERT INTO cc_sessions
           (id,cc_session_id,client,session_type,model,started_at,last_activity_at)
           VALUES (?,?,?,'foreground','native',?,?)""", (name, name, client, ts, ts)
    )
    await db.commit()


async def test_upgrade_and_replay():
    migration = import_module("genesis.db.migrations.20261231172328_cc_sessions_client")
    async with aiosqlite.connect(":memory:") as conn:
        await migration.up(conn)
        await conn.execute("CREATE TABLE cc_sessions(id TEXT PRIMARY KEY)")
        await conn.execute("INSERT INTO cc_sessions VALUES ('legacy')")
        await migration.up(conn)
        await conn.execute("INSERT INTO cc_sessions VALUES ('external','antigravity')")
        await migration.up(conn)
        assert await conn.execute_fetchall("SELECT id,client FROM cc_sessions ORDER BY id") == [
            ("external", "antigravity"), ("legacy", None)
        ]


async def test_counts_and_dashboard(db, tmp_path):
    for name in ("antigravity", "codex"):
        await insert(db, name, name)
    await insert(db, "claude", None)
    await db.execute("UPDATE cc_sessions SET last_extracted_line=2 WHERE client IS NOT NULL")
    assert await CCBudgetTracker(db, max_sessions_per_hour=20, clock=lambda: NOW)._count_recent_sessions() == 1
    assert await _extraction_coverage(db) == {"total_sessions": 1, "extracted": 0, "coverage_pct": 0.0}
    result = await dashboard._collect_detail(db, [], NOW)
    assert result["stats"]["discrepant"] == 1
    for row in result["sessions"]:
        assert row["flags"] == ([] if row["client"] else ["db_active_no_proc"])
        detail = await dashboard._collect_session_detail(db, row["id"], sessions_dir=tmp_path, now=NOW)
        assert detail["session"]["client"] == row["client"]


async def test_model_and_effort_refused_before_cache(db, monkeypatch):
    from genesis.mcp import health_mcp
    from genesis.mcp.health import session_control

    await insert(db, "sid", "antigravity")
    monkeypatch.setattr(health_mcp, "_service", SimpleNamespace(_db=db))
    persist = Mock()
    monkeypatch.setattr(session_control, "_persist_session_config", persist)
    assert "error" in await session_control._impl_session_set_model("sid", "opus")
    assert "error" in await session_control._impl_session_set_effort("sid", "high")
    assert "error" in await session_control.session_config("sid", model="opus", effort="high")
    persist.assert_not_called()
    row = await cc_sessions.get_by_id(db, "sid")
    assert (row["model"], row["effort"]) == ("native", "medium")


async def test_idle_checkpoint_without_claude_transcript(db, monkeypatch):
    await insert(db, "agy", "antigravity", 31)
    monkeypatch.setattr(foreground_reaper, "_transcript_path", lambda *_: pytest.fail("Claude path"))
    runtime = SimpleNamespace(_db=db)
    for hours, expect in [(0, 0), (25, 1)]:
        result = await foreground_reaper.reap_dark_foreground(
            runtime, mode="notify", now=NOW + timedelta(hours=hours), idle_hours=24
        )
        assert result["reaped"] == expect and not result["notified"]
    assert (await cc_sessions.get_by_id(db, "agy"))["status"] == "checkpointed"


async def test_extraction_and_queued_rebuild_skip_external(db, tmp_path, monkeypatch):
    await insert(db, "same-id", "antigravity")
    (tmp_path / "same-id.jsonl").write_text("{}\n")
    assert not await extraction_job._find_extractable_sessions(db, transcript_dir=tmp_path)
    assert (await cc_sessions.get_by_id(db, "same-id"))["client"] == "antigravity"
    monkeypatch.setattr(extraction_job, "lesson_builder_mode", lambda: "live")
    monkeypatch.setattr(extraction_job, "_find_transcript", lambda *_: pytest.fail("transcript lookup"))
    await extraction_job._enqueue_procedure_rebuild(db, "same-id", "same-id", trigger="score")
    query = "SELECT status FROM deferred_work_queue WHERE work_type = ?"
    params = (extraction_job._PROCEDURE_REBUILD_WORK,)
    assert [row[0] for row in await db.execute_fetchall(query, params)] == ["pending"]
    await extraction_job._drain_procedure_rebuilds(
        db=db, router=None, transcript_dir=tmp_path, summary={}, max_procedures_per_session=1
    )
    assert [row[0] for row in await db.execute_fetchall(query, params)] == ["discarded"]
