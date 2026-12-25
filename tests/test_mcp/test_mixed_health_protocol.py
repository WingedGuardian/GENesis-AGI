"""Parity of the mixed frontend and ordinary SDK with isolated tool effects."""

from tests.shared_mcp_qualification import QUALIFIED_TEST_STACK as QUALIFIED_TEST_STACK

# isort: split

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import anyio
import pytest
from mcp import MCPError

from genesis.mcp.shared_client import _connection, _local, _stdio
from genesis.mcp.shared_client._connection import RemotePeer
from tests.test_mcp.local_health_protocol import SEQUENCES, compare


@pytest.mark.parametrize("sequence", SEQUENCES)
@pytest.mark.parametrize("id_kind", ["int", "str"])
async def test_mixed_sdk_protocol(monkeypatch, sequence, id_kind):
    ordinary, mixed = await compare(monkeypatch, sequence, id_kind)
    if sequence == "hidden-hash":
        assert mixed["responses"][0]["result"]["isError"] is True
        assert mixed["effects"] == mixed["requests"] == []
        return

    assert mixed["responses"] == ordinary["responses"]
    assert [{k: v for k, v in row.items() if k != "owner"} for row in mixed["effects"]] == [
        {k: v for k, v in row.items() if k != "owner"} for row in ordinary["effects"]
    ]
    if sequence == "failed-init":
        assert [r["method"] for r in mixed["requests"]] == ["initialize"]
        assert [r["owner"] for r in mixed["effects"]] == ["local", "local"]
        return
    assert all(row["owner"] == ("remote" if row["name"] == "health_status" else "local")
               for row in mixed["effects"])
    assert all(type(row["id"]) is (int if id_kind == "int" else str) for row in mixed["requests"])
    if sequence.startswith("remote-"):
        assert [row["id"] for row in mixed["requests"]] == [3 if id_kind == "int" else "native-0"]


async def test_backend_must_agree_before_the_mixed_handshake_commits(monkeypatch):
    settings = SimpleNamespace(http=SimpleNamespace(service="health", url="http://127.0.0.1:9123/mcp"))
    peer = RemotePeer(None, settings, lambda: {}, health_reads=True)
    dispatcher = SimpleNamespace(send_raw_request=AsyncMock(side_effect=[
        {"protocolVersion": "2025-11-25"}, {"protocolVersion": "2025-06-18"},
    ]))
    first = SimpleNamespace(dispatcher=dispatcher, stop=anyio.Event(), failed=False, retired=False,
                            session_id=None)
    second = SimpleNamespace(dispatcher=dispatcher, version=None)
    monkeypatch.setattr(peer, "_get", AsyncMock(side_effect=[first, second]))
    params = {"protocolVersion": "2025-06-18"}
    peer.arm_initialize("2025-06-18")
    with pytest.raises(MCPError, match="differs from the local handshake"):
        await peer.request(SimpleNamespace(request_id="first"), "initialize", params)
    assert first.failed and first.stop.is_set()
    assert peer.initialization is None and peer.version is None
    assert peer.negotiation.done.is_set() and not peer.negotiation.succeeded

    peer.arm_initialize("2025-06-18")
    reply = await peer.request(SimpleNamespace(request_id="retry"), "initialize", params)
    assert reply["protocolVersion"] == second.version == "2025-06-18"
    assert peer.negotiation.succeeded


async def test_replayed_handshake_refuses_changed_version_before_initialized(monkeypatch):
    settings = SimpleNamespace(http=SimpleNamespace(service="health", url="http://127.0.0.1:9123/mcp"))
    send = AsyncMock(return_value={"protocolVersion": "2025-11-25"})
    notify = AsyncMock()

    @asynccontextmanager
    async def transport(*args, **kwargs):
        yield None, None

    async def run(*args, task_status):
        task_status.started()
        await anyio.sleep_forever()

    monkeypatch.setattr(_connection, "streamable_http_client", transport)
    monkeypatch.setattr(_connection, "JSONRPCDispatcher",
                        lambda *_: SimpleNamespace(run=run, send_raw_request=send, notify=notify))
    async with anyio.create_task_group() as group:
        peer = RemotePeer(group, settings, lambda: {}, health_reads=True)
        peer.version = "2025-06-18"
        peer.initialization = (7, {"protocolVersion": peer.version}, peer.version)
        peer.initialized = True
        with pytest.raises(MCPError, match="could not initialize"):
            await peer._get()
        assert peer.current is None and peer.version == "2025-06-18"
    send.assert_awaited_once()
    notify.assert_not_awaited()


async def test_stalled_replay_releases_waiters_without_timing_out_tool_execution(monkeypatch):
    settings = SimpleNamespace(http=SimpleNamespace(service="health", url="http://127.0.0.1:9123/mcp"))
    # Acquisition constructs a real HTTP client even with the stub transport.
    # Give setup headroom on capped runners, then exceed that budget in the tool.
    budget = .5
    stalled = True
    calls, failures = [], []

    async def send(method, params, options):
        calls.append(method)
        if method == "initialize":
            if stalled:
                await anyio.sleep_forever()
            return {"protocolVersion": "2025-06-18"}
        await anyio.sleep(budget + .15)
        return {"ok": True}

    @asynccontextmanager
    async def transport(*args, **kwargs):
        yield None, None

    async def run(*args, task_status):
        task_status.started()
        await anyio.sleep_forever()

    async def attempt():
        with pytest.raises(MCPError, match="timed out"):
            await peer._get()
        failures.append(True)

    monkeypatch.setattr(_connection, "_NEGOTIATION_SECONDS", budget)
    monkeypatch.setattr(_connection, "streamable_http_client", transport)
    monkeypatch.setattr(_connection, "JSONRPCDispatcher",
                        lambda *_: SimpleNamespace(run=run, send_raw_request=send, _closed=False))
    with anyio.fail_after(5):
        async with anyio.create_task_group() as group:
            peer = RemotePeer(group, settings, lambda: {}, health_reads=True)
            peer.version = "2025-06-18"
            peer.initialization = (7, {"protocolVersion": peer.version}, peer.version)
            async with anyio.create_task_group() as waiting:
                waiting.start_soon(attempt)
                waiting.start_soon(attempt)
            assert len(failures) == 2 and peer.current is None
            assert calls and set(calls) == {"initialize"}
            stalled = False
            assert await peer.request(SimpleNamespace(request_id=8), "tools/call", None) == {"ok": True}
            await peer.close()
            assert calls.count("tools/call") == 1


async def test_local_lifespan_exits_before_retiring_remote_client(monkeypatch):
    events = []

    async def close():
        events.append("remote closed")

    @asynccontextmanager
    async def local_peer(*args):
        try:
            yield SimpleNamespace(close=close)
        finally:
            await anyio.lowlevel.checkpoint()
            events.append("local exit")

    monkeypatch.setattr(_local, "local_peer", local_peer)
    async with _stdio._frontend(None, None, None, object(), None):
        events.append("frontend active")
    assert events == ["frontend active", "local exit", "remote closed"]
