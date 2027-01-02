"""The health line for shared-connection discards (#4511).

``health_status`` shows one line from ``shared_db_write_counts``: the last 7
days of discard events by event and closer kind, the 3 writer origins with the
most discarded rows, "none" when there were none, and "unavailable" when the
table is absent. The memory store's ``owned_write`` / ``owned_fallback`` counts
(written from a later change) are shown apart, and only when they exist. Both
health producers carry it: the server's and the session MCP process's.
"""

from __future__ import annotations

import asyncio
import importlib
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import aiosqlite
import pytest

MIGRATION = importlib.import_module("genesis.db.migrations.20261231233353_shared_db_write_counts")


async def db_write_events(db):
    from genesis.observability.snapshots.db_write_events import db_write_events as snap

    return await snap(db)


# One clock for a test and the code under test, so no assertion breaks at a UTC
# midnight between them (the house pattern, tests/test_routing/test_model_profiles.py).
_NOW = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)


class _FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):  # type: ignore[override]
        return _NOW if tz is not None else _NOW.replace(tzinfo=None)


def _day(ago: int = 0) -> str:
    return (_NOW - timedelta(days=ago)).strftime("%Y-%m-%d")


@pytest.fixture(autouse=True)
def _frozen_clock(monkeypatch):
    # The package re-exports the function under the module's name, so read the
    # module itself from sys.modules.
    import sys

    import genesis.observability.snapshots.db_write_events  # noqa: F401

    snapshot = sys.modules["genesis.observability.snapshots.db_write_events"]
    monkeypatch.setattr(snapshot, "datetime", _FrozenDatetime)


@pytest.fixture
async def db(tmp_path):
    async with aiosqlite.connect(str(tmp_path / "h.db")) as conn:
        await MIGRATION.up(conn)
        await conn.commit()
        yield conn


async def _add(db, *rows):
    for day, process, event, closer, origin, events, nrows, upper in rows:
        await db.execute(
            "INSERT INTO shared_db_write_counts VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (day, process, event, closer, origin, events, nrows, upper),
        )
    await db.commit()


async def test_an_empty_table_says_none(db):
    snap = await db_write_events(db)
    assert snap["status"] == "none"
    assert snap["line"].endswith(": none")
    assert "owned" not in snap


async def test_counting_switched_off_says_off_not_none(db, monkeypatch):
    import genesis.db.write_counts_config as config

    monkeypatch.setattr(config, "effective_mode", lambda: "off")
    section = await db_write_events(db)
    assert section["status"] == "off"
    assert "counting is off" in section["line"] and "none" not in section["line"]


async def test_a_missing_table_says_unavailable(tmp_path):
    async with aiosqlite.connect(str(tmp_path / "old.db")) as conn:
        snap = await db_write_events(conn)
    assert snap["status"] == "unavailable"
    assert "unavailable" in snap["line"]


async def test_no_database_says_unavailable():
    snap = await db_write_events(None)
    assert snap["status"] == "unavailable"


async def test_the_line_groups_by_event_and_closer_and_names_three_origins(db):
    await _add(
        db,
        (_day(0), "server", "discarded", "rollback", "a:f", 2, 5, 0),
        (_day(1), "memory", "discarded", "rollback", "a:f", 1, 4, 0),
        (_day(2), "server", "discarded", "rollback", "b:g", 1, 3, 0),
        (_day(3), "server", "discarded", "close", "c:h", 1, 2, 1),
        (_day(4), "server", "unknown", "engine", "d:i", 1, 1, 0),
        (_day(9), "server", "discarded", "rollback", "old:x", 5, 50, 0),  # outside 7 days
    )
    snap = await db_write_events(db)
    assert snap["status"] == "ok"
    assert snap["discards"] == [
        {
            "event": "discarded",
            "closer": "rollback",
            "events": 4,
            "rows": 12,
            "rows_upper_bound": False,
        },
        {"event": "discarded", "closer": "close", "events": 1, "rows": 2, "rows_upper_bound": True},
        {"event": "unknown", "closer": "engine", "events": 1, "rows": 1, "rows_upper_bound": False},
    ]
    assert [o["origin"] for o in snap["top_origins"]] == ["a:f", "b:g", "c:h"]
    assert snap["top_origins"][0] == {"origin": "a:f", "events": 3, "rows": 9, "rows_upper_bound": False}
    line = snap["line"]
    assert "discarded/rollback 4 events 12 rows" in line
    assert "discarded/close 1 event up to 2 rows" in line
    assert "a:f 9" in line and "d:i" not in line and "old:x" not in line
    assert "owned" not in line


async def test_the_window_keeps_six_days_back_and_drops_seven(db):
    await _add(
        db,
        (_day(6), "server", "discarded", "rollback", "a:edge", 1, 4, 0),
        (_day(7), "server", "discarded", "rollback", "a:out", 1, 9, 0),
    )
    snap = await db_write_events(db)
    assert "a:edge 4" in snap["line"] and "a:out" not in snap["line"]


async def test_an_origin_with_an_upper_bound_says_up_to(db):
    await _add(db, (_day(0), "server", "discarded", "rollback", "a:f", 1, 3, 1))
    snap = await db_write_events(db)
    assert "top origins by rows: a:f up to 3" in snap["line"]
    assert snap["top_origins"][0]["rows_upper_bound"] is True


async def test_owned_counts_are_shown_apart_only_when_they_exist(db):
    await _add(
        db,
        (_day(0), "server", "owned_write", "none", "memory_store", 10, 10, 0),
        (_day(0), "server", "owned_fallback", "lock", "memory_store", 1, 1, 0),
    )
    snap = await db_write_events(db)
    assert snap["status"] == "none"  # no discards
    assert snap["owned"] == {"owned_write": 10, "owned_fallback": 1}
    assert "owned_write 10" in snap["line"] and "owned_fallback 1" in snap["line"]
    assert snap["top_origins"] == []


async def test_a_failed_read_says_error_and_never_raises():
    broken = AsyncMock()
    broken.execute = AsyncMock(side_effect=RuntimeError("disk gone"))
    snap = await db_write_events(broken)
    assert snap["status"] == "error"


# ── Wiring: both producers and the tool ──────────────────────────────────


# Every other section the server snapshot assembles: stubbed, so the wiring test
# reaches no real probe (HTTP, systemctl) and runs in milliseconds.
_OTHER_SECTIONS = (
    "api_key_health", "awareness", "call_sites", "cc_sessions", "conversation_activity", "cost",
    "deploy_health", "eval_staleness", "infrastructure", "mcp_status", "memory_health",
    "outreach_stats", "proactive_memory_metrics", "provider_activity", "queues", "reflex",
    "services_async", "surplus_status",
)


def _stub_other_sections(monkeypatch):
    import inspect

    import genesis.observability.snapshots as sections

    for name in _OTHER_SECTIONS:
        if inspect.iscoroutinefunction(getattr(sections, name)):

            async def _empty(*args, **kwargs):
                return {}
        else:

            def _empty(*args, **kwargs):
                return {}

        monkeypatch.setattr(sections, name, _empty)


@pytest.mark.usefixtures("deploy_engine_unanswered")
def test_the_server_snapshot_carries_the_section(monkeypatch):
    from genesis.observability.health_data import HealthDataService

    async def fake(db):
        return {"status": "ok", "line": "fake"}

    _stub_other_sections(monkeypatch)
    monkeypatch.setattr("genesis.observability.snapshots.db_write_events", fake, raising=False)
    db = AsyncMock()

    async def _execute(sql, params=None):
        cursor = AsyncMock()
        cursor.fetchone = AsyncMock(return_value=None)
        cursor.fetchall = AsyncMock(return_value=[])
        return cursor

    db.execute = AsyncMock(side_effect=_execute)
    snap = asyncio.run(HealthDataService(db=db).snapshot())
    assert snap["db_write_events"] == {"status": "ok", "line": "fake"}


async def test_the_session_snapshot_reads_the_table(tmp_path, db):
    from genesis.mcp.standalone_health import StandaloneHealthDataService

    await _add(db, (_day(0), "server", "discarded", "close", "a:f", 1, 1, 0))
    status = tmp_path / "status.json"
    status.write_text(json.dumps({"timestamp": "2026-12-31T00:00:00+00:00"}))
    snap = await StandaloneHealthDataService(status_path=status, db=db).snapshot()
    assert snap["db_write_events"]["status"] == "ok"
    assert "discarded/close 1 event 1 row" in snap["db_write_events"]["line"]


async def test_the_session_snapshot_says_not_read_when_enrichment_did_not_run(tmp_path):
    from genesis.mcp.standalone_health import StandaloneHealthDataService

    status = tmp_path / "status.json"
    status.write_text(json.dumps({"timestamp": "2026-12-31T00:00:00+00:00"}))
    snap = await StandaloneHealthDataService(status_path=status, db=None).snapshot()
    assert snap["db_write_events"] == {"status": "not_read"}


async def test_health_status_returns_the_section():
    import genesis.mcp.health_mcp as health_mcp_mod
    from genesis.mcp.health.status import _impl_health_status

    svc = AsyncMock()
    svc.snapshot.return_value = {"db_write_events": {"status": "none", "line": "x: none"}}
    old = health_mcp_mod._service
    try:
        health_mcp_mod._service = svc
        result = await _impl_health_status()
    finally:
        health_mcp_mod._service = old
    assert result["db_write_events"] == {"status": "none", "line": "x: none"}
