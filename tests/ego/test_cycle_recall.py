"""Journal recall uses a scoped stdio server and the existing cycle rows."""

import json
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import aiosqlite
import pytest
from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from fastmcp.exceptions import ToolError

from genesis.cc import session_config
from genesis.db.crud.ego_cycle_search import search
from genesis.db.ego_cycle_search_schema import install_ego_cycle_search_schema
from genesis.db.migrations.runner import MigrationRunner
from genesis.db.schema import create_all_tables

_USER = "user_ego_cycle"
_GENESIS = "genesis_ego_cycle"
_ROOT = Path(__file__).resolve().parents[2]


async def _insert(db, id, source, text, *, rowid=None):
    await db.execute(
        "INSERT INTO ego_cycles(rowid,id,output_text,ego_source,created_at) VALUES(?,?,?,?,?)",
        (rowid, id, text, source, "2026-12-04T00:00:00+00:00"),
    )


async def test_recall_backfills_and_keeps_the_index_after_vacuum(tmp_path):
    path = tmp_path / "journal.sqlite"
    compacted = tmp_path / "compacted.sqlite"
    async with aiosqlite.connect(path) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("""
            CREATE TABLE ego_cycles(
                id TEXT PRIMARY KEY, output_text TEXT, focus_summary TEXT,
                ego_source TEXT, model_used TEXT, created_at TEXT)
            """)
        await _insert(db, "before-index", _USER, "lamplight ÉTÉ İstanbul", rowid=300)
        await db.commit()
        runner = MigrationRunner(db)
        pending = [entry for entry in await runner.get_available() if entry[0] == "20261205192802"]
        assert len(pending) == 1
        runner.get_available = AsyncMock(return_value=pending)
        [result] = await runner.run_pending()
        assert result.success and result.id in await runner.get_applied()
        await install_ego_cycle_search_schema(db)
        await _insert(db, "after-index", _USER, "waterfront", rowid=900)
        await db.commit()
        await db.execute("VACUUM INTO ?", (str(compacted),))

    async with aiosqlite.connect(compacted) as db:
        db.row_factory = aiosqlite.Row

        async def match(phrase):
            return [r["id"] for r in await search(
                db, phrase, sources=(_USER,), limit=5, since=None, include_output_text=False,
            )]

        assert await match("lamplight") == ["before-index"]
        assert await match("été") == ["before-index"]
        assert await match("İstanbul") == ["before-index"]
        assert await match("waterfront") == ["after-index"]
        await db.execute("UPDATE ego_cycles SET output_text='rainfall' WHERE id='after-index'")
        assert await match("waterfront") == []
        assert await match("rainfall") == ["after-index"]
        await db.execute("DELETE FROM ego_cycles WHERE id='after-index'")
        assert await match("rainfall") == []
        await db.execute("INSERT INTO ego_cycle_fts(ego_cycle_fts, rank) VALUES('integrity-check', 1)")


@pytest.mark.parametrize("profile,source", [("ego_cycle_user", _USER), ("ego_cycle_genesis", _GENESIS)])
async def test_ego_only_stdio_profiles_recall_bounded_own_source(tmp_path, monkeypatch, profile, source):
    path = tmp_path / "journal.sqlite"
    async with aiosqlite.connect(path) as db:
        await create_all_tables(db)
        for index in range(24):
            await _insert(db, f"own-{index}", source, "shoreline")
        for fixture_source in (_USER, _GENESIS, "other"):
            await _insert(db, fixture_source, fixture_source, "waterfront " + "x" * 4100)
        await db.commit()

    monkeypatch.setattr(session_config, "_generated_mcp_dir", lambda _: tmp_path / "profiles")
    config = Path(session_config.SessionConfigBuilder().build_mcp_config(profile))
    servers = json.loads(config.read_text())["mcpServers"]
    selected = servers["genesis-ego"]
    assert selected["env"] == {"GENESIS_EGO_SOURCE": source}
    # Matching modification time alone is insufficient when the overlay differs.
    changed = {**selected, "env": {"GENESIS_EGO_SOURCE": "wrong"}}
    config.write_text(json.dumps({"mcpServers": {**servers, "genesis-ego": changed}}))
    session_config.SessionConfigBuilder().build_mcp_config(profile)
    assert json.loads(config.read_text())["mcpServers"]["genesis-ego"] == selected
    assert {
        name for name, names in session_config._MCP_PROFILES.items() if "genesis-ego" in names
    } == {"ego_cycle_user", "ego_cycle_genesis"}

    home = tmp_path / "home"
    flag = home / ".genesis" / "cc_context_enabled"
    flag.parent.mkdir(parents=True)
    flag.touch()
    env = {
        **os.environ, **selected["env"], "GENESIS_DB_PATH": str(path),
        "HOME": str(home), "PYTHONPATH": str(_ROOT / "src"),
    }
    assert selected["command"] == str(_ROOT / ".claude" / "mcp" / "run-mcp-server")
    # For --server ego the wrapper only picks a venv interpreter, which CI does
    # not have; run the script it launches with this test's interpreter.
    script = str(_ROOT / "scripts" / "genesis_mcp_server.py")

    def client(env):
        return Client(StdioTransport(command=sys.executable, args=[script, *selected["args"]], env=env))

    async with client(env) as call:
        assert [tool.name for tool in await call.list_tools()] == ["ego_cycle_recall"]
        result = await call.call_tool("ego_cycle_recall", {"query": "waterfront"})
        [row] = result.structured_content["result"]
        assert row["ego_source"] == source and "output_text" not in row
        default = await call.call_tool("ego_cycle_recall", {"query": "shoreline"})
        capped = await call.call_tool("ego_cycle_recall", {"query": "shoreline", "limit": 100})
        assert len(default.structured_content["result"]) == 5
        assert len(capped.structured_content["result"]) == 20
        result = await call.call_tool("ego_cycle_recall", {
            "query": "waterfront", "ego_source": "both", "include_output_text": True, "limit": 100,
        })
        rows = result.structured_content["result"]
        assert {row["ego_source"] for row in rows} == {_USER, _GENESIS}
        assert all(len(row["output_text"]) == 4000 for row in rows)
        other = _GENESIS if source == _USER else _USER
        with pytest.raises(ToolError, match="your own Ego"):
            await call.call_tool("ego_cycle_recall", {"query": "waterfront", "ego_source": other})
        with pytest.raises(ToolError, match="ISO 8601"):
            await call.call_tool("ego_cycle_recall", {
                "query": "waterfront", "since": "0001-01-01T00:00:00+01:00",
            })

    async with client({**env, "GENESIS_EGO_SOURCE": ""}) as call:
        with pytest.raises(ToolError, match="requires an Ego session"):
            await call.call_tool("ego_cycle_recall", {"query": "waterfront"})
