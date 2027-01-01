"""Real stdio, disposable installation. Never use the active workspace's servers."""

import json
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from genesis.mcp.external_profiles import profile_tools
from scripts import codex_owner_mcp as launcher
from scripts.genesis_mcp_server import parse_args
from tests.test_mcp.test_stdio_startup_contract import stdio_install as stdio_install

ROOT = Path(__file__).resolve().parents[2]
CASES = {
    "health": ("health_status", "session_ledger_add"),
    "memory": ("observation_query", "memory_store"),
    "recon": ("recon_findings", "recon_store_finding"),
    "outreach": ("outreach_pending", "outreach_send"),
}


@pytest.mark.parametrize("service,external", [(s, False) for s in CASES] + [("health", True), ("memory", True)])
async def test_stdio_admission_and_audit(stdio_install, service, external, tmp_path):
    capsule, env = stdio_install
    # Put the offline fixture on the primary source path used by the child.
    source = capsule / "src"
    source.rename(capsule / "original-src")
    source.mkdir()
    (source / "genesis").symlink_to(ROOT / "src/genesis")
    (source / "tests").symlink_to(ROOT / "tests")
    shutil.copy2(tmp_path / "injection/sitecustomize.py", source)
    script = capsule / "scripts/codex_owner_mcp.py"
    shutil.copy2(ROOT / "scripts" / script.name, script)
    env.update(GENESIS_CALLER_PROFILE="validator", GENESIS_MCP_SHARED_STAGE="all")
    if external:
        env["GENESIS_CC_SESSION"] = "1"
    args = ["-I", str(script), "--antigravity", "--server", service]
    params = StdioServerParameters(command=sys.executable, args=args, env=env, cwd=tmp_path)
    read_tool, denied = CASES[service]
    with (tmp_path / "server.stderr").open("w") as errors:
        async with stdio_client(params, errlog=errors) as pipes, ClientSession(*pipes) as client:
            await client.initialize()
            # Direct call before discovery, including a protected eager name.
            result = await client.call_tool(denied, {})
            assert result.is_error and "unavailable" in result.content[0].text
            names = {t.name for t in (await client.list_tools()).tools}
            frozen = json.loads(Path(__file__).with_name("fixtures").joinpath("mcp_catalogs.json").read_text())
            assert names == (profile_tools(service, "external") if external else {t["name"] for t in frozen[service]})
            assert not (await client.call_tool(read_tool, {})).is_error
    report = json.loads((tmp_path / "child-report.json").read_text())
    assert report["source"] == str(ROOT / "src/genesis/__init__.py")
    assert report["listed_without_worker"]
    label = "antigravity-external" if external else "antigravity"
    with sqlite3.connect(env["GENESIS_DB_PATH"]) as db:
        assert db.execute("SELECT client, server, tool, outcome FROM client_tool_calls ORDER BY id").fetchall() == [
            (label, service, denied, "raised"), (label, service, read_tool, "returned"),
        ]


@pytest.mark.parametrize("marker", [None, "", "0"])
def test_unmarked_owner(marker):
    env = {"GIT_DIR": "elsewhere"}
    if marker is not None:
        env["GENESIS_CC_SESSION"] = marker
    argv, child = launcher.plan(["--antigravity", "--server", "recon"], env)
    assert argv[1:] == ["--antigravity", "owner", "--server", "recon"]
    assert "GENESIS_CC_SESSION" not in child
    assert "GIT_DIR" not in child


@pytest.mark.parametrize("markers", [
    {"GENESIS_CC_SESSION": "1"}, {"GENESIS_CC_SESSION": "unexpected"}, {"GENESIS_SESSION_ORIGIN": "task"},
])
def test_floor_preserves_marker_decision_only(markers):
    for service in CASES:
        plan = launcher.plan(["--antigravity", "--server", service], markers)
        if service in {"outreach", "recon"}:
            assert plan is None
        else:
            argv, env = plan
            assert argv[1:] == ["--antigravity", "external", "--server", service]
            assert not markers.keys() & env.keys()


@pytest.mark.parametrize("args", [
    ["--antigravity", "owner", "--server", "health", "--transport", "streamable-http"],
    ["--antigravity", "external", "--server", "outreach"],
    ["--antigravity", "owner", "--server", "ego"],
    ["--antigravity", "owner", "--server", "discord-bot"],
    ["--antigravity", "owner", "--shared-service", "health", "--transport", "streamable-http"],
    ["--antigravity", "owner", "--server", "health", "--external-client", "validator"],
    ["--antigravity", "external", "--antigravity", "owner", "--server", "health"],
    ["--anti", "owner", "--server", "health"],
])
def test_incompatible_invocations_never_bootstrap(args):
    with pytest.raises(SystemExit):
        parse_args(args)
