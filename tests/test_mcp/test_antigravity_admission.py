"""Exercise every registered name with harmless functions instead of production bodies."""

import asyncio
import json
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.utilities.versions import VersionSpec

from genesis.caller_context import (
    CallerContext,
    caller_context,
    client_kind,
    client_session_name,
    record_session_id,
)
from genesis.mcp.antigravity_stdio import install, preapproved
from genesis.mcp.external_profiles import (
    ExternalProfileMiddleware,
    current_external_profile,
    profile_tools,
)
from genesis.observability.client_call_log import ClientCallLogMiddleware
from genesis.observability.mcp_middleware import install_instrumentation
from tests.test_observability.test_client_call_log import _audit_rows, _knowledge
from tests.test_observability.test_client_call_log import audit_db as audit_db

ROOT = Path(__file__).resolve().parents[2]
POLICY = ROOT / "config/mcp_tool_classification.toml"
REGISTRY = json.loads(Path(__file__).with_name("fixtures").joinpath("mcp_catalogs.json").read_text())


def fixture_server(service, entered):
    mcp = FastMCP(f"genesis-{service}")
    module = {"health": "health.status", "memory": "memory.core"}.get(service, f"{service}_mcp")

    def register(name):
        async def body() -> str:
            entered.append((name, caller_context(), client_kind(current_external_profile.get()), client_session_name()))
            return "ok"

        body.__name__ = name
        body.__module__ = f"genesis.mcp.{module}"
        mcp.tool(body)

    for item in REGISTRY[service]:
        register(item["name"])
    return mcp


@pytest.mark.parametrize("service,role", [
    ("health", "owner"), ("memory", "owner"), ("recon", "owner"), ("outreach", "owner"),
    ("health", "external"), ("memory", "external"),
])
async def test_full_catalog_matches_independent_codex_grants(service, role, monkeypatch):
    codex = tomllib.loads((ROOT / ".codex/config.toml").read_text())
    rules = codex["mcp_servers"][f"genesis-{service}"]["tools"]
    expected = {name for name, rule in rules.items() if rule["approval_mode"] == "approve"}
    entered = []
    server = fixture_server(service, entered)
    names = {item["name"] for item in REGISTRY[service]}
    identity = CallerContext(dispatched=False, profile="antigravity")
    if role == "external":
        server.add_middleware(ExternalProfileMiddleware(service, role))
        expected = profile_tools(service, role)
        identity = CallerContext(profile="antigravity-external", origin="external_untrusted")
    install(server, service, role, POLICY)
    with pytest.raises(ToolError, match="unavailable"):
        await server.call_tool(next(iter(expected)), {})
    monkeypatch.setenv("GENESIS_CALLER_PROFILE", "validator")
    monkeypatch.setenv("CODEX_THREAD_ID", "not-this-client")
    before = caller_context()
    async with server._lifespan(server):
        assert {t.name for t in await server.list_tools()} == (expected if role == "external" else names)
        with pytest.raises(ToolError, match="unavailable"):
            await server.call_tool(next(iter(expected)), {}, version=VersionSpec(eq="1"))
        for name in names | {"missing", "MEMORY_RECALL", "memory_recall ", "memory_recaⅼl"}:
            if name in expected:
                await server.call_tool(name, {})
            else:
                with pytest.raises(ToolError, match="unavailable"):
                    await server.call_tool(name, {})
        assert sorted(row[0] for row in entered) == sorted(expected)
        for _, caller, kind, display in entered:
            assert caller == identity
            assert kind == identity.profile and display == "Antigravity session"
            assert record_session_id(kind) is None
    assert caller_context() == before
    with pytest.raises(ToolError, match="unavailable"):
        await server.call_tool(next(iter(expected)), {})


async def test_concurrent_floor_calls_log_after_reinit_and_restore_identity(monkeypatch):
    entered = []
    server = fixture_server("memory", entered)
    server.add_middleware(ExternalProfileMiddleware("memory", "external"))
    install(server, "memory", "external", POLICY)
    before = caller_context()
    sink = AsyncMock()
    monkeypatch.setattr(ClientCallLogMiddleware, "_log", sink)
    async with server._lifespan(server):
        for _ in range(2):
            install_instrumentation(server, Mock(), "memory", None)
        assert {t.name for t in await server.list_tools()} == profile_tools("memory", "external")
        results = await asyncio.gather(*(server.call_tool(n, {}) for n in ("memory_recall", "reference_lookup")),
                                       return_exceptions=True)
        assert isinstance(results[1], ToolError)
        assert entered == [("memory_recall", CallerContext(profile="antigravity-external", origin="external_untrusted"),
                            "antigravity-external", "Antigravity session")]
        assert sorted((r.args[0], r.args[1], r.args[3]) for r in sink.await_args_list) == [
            ("antigravity-external", "memory_recall", "returned"),
            ("antigravity-external", "reference_lookup", "raised"),
        ]
    assert caller_context() == before and current_external_profile.get() is None


async def test_reference_audit_uses_scoped_owner(audit_db, monkeypatch):
    knowledge = _knowledge()
    server = fixture_server("memory", [])
    server.local_provider.remove_tool("reference_lookup")
    monkeypatch.setattr(knowledge, "_memory_mod", lambda: SimpleNamespace(_db=audit_db))

    async def reference_lookup() -> str:
        await knowledge._log_credential_access(["synthetic"], accessor_context="client=claude")
        return "ok"

    reference_lookup.__module__ = knowledge.__name__
    server.tool(reference_lookup)
    install(server, "memory", "owner", POLICY)
    async with server._lifespan(server):
        await server.call_tool("reference_lookup", {})
    assert await _audit_rows(audit_db) == [("synthetic", "client=claude", "antigravity")]


async def test_same_name_replacement_and_alias_are_refused():
    entered = []
    server = fixture_server("memory", entered)
    install(server, "memory", "owner", POLICY)
    async with server._lifespan(server):
        server.local_provider.remove_tool("memory_recall")

        @server.tool
        async def memory_recall() -> str:
            entered.append("replacement")
            return "unexpected"

        with pytest.raises(ToolError, match="unavailable"):
            await server.call_tool("memory_recall", {})
    assert entered == []

    aliased = fixture_server("memory", entered)
    aliased.local_provider.remove_tool("memory_recall")
    writer = await aliased.get_tool("memory_store")
    aliased.tool(writer.fn, name="memory_recall")
    install(aliased, "memory", "owner", POLICY)
    with pytest.raises(ValueError, match="alias"):
        async with aliased._lifespan(aliased):
            pytest.fail("served an alias")


@pytest.mark.parametrize("bad", ['"health_status"', '["*"]', '["a", "a"]', "[false]"])
def test_invalid_classification_and_missing_floor_refuse_startup(tmp_path, bad):
    path = tmp_path / "policy.toml"
    with pytest.raises(FileNotFoundError):
        preapproved(path, "health")
    prefix, grants = POLICY.read_text().split("preapproved = ", 1)
    path.write_text(prefix + "preapproved = " + bad + grants.split("]", 1)[1])
    with pytest.raises(ValueError):
        preapproved(path, "health")
    with pytest.raises(ValueError, match="floor"):
        install(fixture_server("health", []), "health", "external", POLICY)


async def test_a_mismatched_service_or_unqualified_registry_never_serves():
    server = fixture_server("memory", [])
    with pytest.raises(ValueError, match="invocation"):
        install(server, "health", "owner", POLICY)

    @server.resource("data://fixture")
    async def fixture() -> str:
        return "unqualified"

    install(server, "memory", "owner", POLICY)
    with pytest.raises(ValueError, match="capability surface"):
        async with server._lifespan(server):
            pytest.fail("served an unqualified surface")


async def test_cancelled_request_restores_identity_and_records_outcome(monkeypatch):
    server = fixture_server("memory", [])
    server.local_provider.remove_tool("memory_recall")

    async def memory_recall() -> str:
        assert client_kind("validator") == "codex-sealed"
        raise asyncio.CancelledError

    memory_recall.__module__ = "genesis.mcp.memory.core"
    server.tool(memory_recall)
    sink = AsyncMock()
    monkeypatch.setattr(ClientCallLogMiddleware, "_log", sink)
    install_instrumentation(server, Mock(), "memory", None)
    install(server, "memory", "owner", POLICY)
    before = caller_context()
    async with server._lifespan(server):
        with pytest.raises(asyncio.CancelledError):
            await server.call_tool("memory_recall", {})
    assert caller_context() == before
    assert sink.await_args.args[0] == "antigravity" and sink.await_args.args[3] == "cancelled"

@pytest.mark.parametrize("role", ["owner", "external"])
async def test_running_server_intersects_startup_and_current_policy(tmp_path, role):
    path = tmp_path / "policy.toml"
    original = POLICY.read_text()
    path.write_text(original)
    entered = []
    server = fixture_server("memory", entered)
    if role == "external":
        server.add_middleware(ExternalProfileMiddleware("memory", role))
    install(server, "memory", role, path)
    async with server._lifespan(server):
        await server.call_tool("memory_recall", {})
        path.write_text(original.replace('"memory_recall",', '"memory_store",', 1))
        for tool in ("memory_recall", "memory_store"):
            with pytest.raises(ToolError, match="unavailable"):
                await server.call_tool(tool, {})
        path.write_text("invalid")
        with pytest.raises(ToolError, match="policy unavailable"):
            await server.call_tool("memory_recall", {})
        path.unlink()
        with pytest.raises(ToolError, match="policy unavailable"):
            await server.call_tool("memory_recall", {})
        path.write_text(original)
        await server.call_tool("memory_recall", {})
    assert [row[0] for row in entered] == ["memory_recall"] * 2
