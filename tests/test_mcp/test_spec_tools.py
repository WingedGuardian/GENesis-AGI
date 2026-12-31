"""spec_list tool: the same data the assembler builds, read-only (spec R-42, R-43, A-14)."""

from __future__ import annotations

from datetime import UTC, datetime

import aiosqlite

from genesis.mcp.health import spec_tools
from genesis.session_awareness import spec_list as lst

NOW = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)


async def test_the_tool_returns_what_the_assembler_builds(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "output" / "specs").mkdir(parents=True)
    (home / "output" / "specs" / "2026-12-01-a-design.md").write_text("---\nstatus: draft\n---\n")
    monkeypatch.setenv("GENESIS_HOME", str(home))
    monkeypatch.delenv("GENESIS_OUTPUT_DIR", raising=False)
    monkeypatch.setenv("GENESIS_PLANS_DIR", str(tmp_path / "plans"))
    monkeypatch.setattr(lst, "repo_root", lambda: tmp_path)
    async with aiosqlite.connect(str(tmp_path / "g.db")) as db:
        direct = await lst.build_spec_list(db, now=NOW)
        via_tool = await spec_tools._impl_spec_list(db, now=NOW)
        filtered = await spec_tools._impl_spec_list(db, now=NOW, state="draft")
    assert via_tool == direct
    assert [s["name"] for s in filtered["specs"]] == ["2026-12-01-a-design.md"]


async def test_an_unknown_state_is_refused(tmp_path):
    async with aiosqlite.connect(str(tmp_path / "g.db")) as db:
        out = await spec_tools._impl_spec_list(db, now=NOW, state="half done")
    assert out["status"] == "error" and "draft" in out["message"]
