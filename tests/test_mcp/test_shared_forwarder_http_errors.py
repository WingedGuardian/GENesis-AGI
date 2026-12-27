"""Actual SDK HTTP failure branches with an in-memory effect journal."""

from tests.shared_mcp_qualification import QUALIFIED_TEST_STACK as QUALIFIED_TEST_STACK

# isort: split
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import anyio
import httpx2
import pytest
from mcp.shared.exceptions import MCPError
from mcp.shared.inbound import decode_header_value
from mcp_types import ErrorData, JSONRPCError, JSONRPCResponse

from genesis.mcp.shared_client import _connection
from genesis.mcp.shared_paths import FORWARDER_ENDPOINT


def peer_settings():
    return SimpleNamespace(
        http=SimpleNamespace(service="health", url="http://127.0.0.1:1/mcp"),
        shutdown_grace_s=.25,
    )


@asynccontextmanager
async def mock_peer(monkeypatch, backend, *, health_reads=False):
    actual_client = httpx2.AsyncClient

    def client(*args, **kwargs):
        return actual_client(*args, **kwargs, transport=httpx2.MockTransport(backend))

    monkeypatch.setattr(_connection.httpx2, "AsyncClient", client)
    settings = peer_settings()
    async with anyio.create_task_group() as owners:
        peer = _connection.RemotePeer(owners, settings, lambda: {"Authorization": "Bearer fixture"},
                                      health_reads=health_reads)
        try:
            yield peer
        finally:
            await peer.close()
            owners.cancel_scope.cancel()


@pytest.mark.parametrize("phase", ["initial", "replay", "queued"])
async def test_health_initialized_post_must_settle_before_dispatch(monkeypatch, phase):
    replay = phase == "replay"
    sessions = []
    notifications, calls, deleted = [], [], []
    version = "2025-06-18"
    stalled = True
    release_delete = anyio.Event()

    async def backend(request):
        if request.method == "GET":
            await anyio.sleep_forever()
        if request.method == "DELETE":
            deleted.append(request.headers["mcp-session-id"])
            if replay and deleted[-1] == "fixture-1":
                await release_delete.wait()
            return httpx2.Response(204)
        body = json.loads(request.content)
        if body["method"] == "initialize":
            sessions.append(f"fixture-{len(sessions)}")
            return httpx2.Response(200, headers={"mcp-session-id": sessions[-1]}, json={
                "jsonrpc": "2.0", "id": body["id"], "result": {"protocolVersion": version},
            })
        if body["method"] == "notifications/initialized":
            notifications.append(request.headers["mcp-session-id"])
            if stalled and len(notifications) == (2 if replay else 1):
                await anyio.sleep_forever()
            return httpx2.Response(202)
        calls.append(body["id"])
        return httpx2.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"ok": True}})

    monkeypatch.setattr(_connection, "_NEGOTIATION_SECONDS", .5)
    with anyio.fail_after(5):
        async with mock_peer(monkeypatch, backend, health_reads=True) as peer:
            peer.settings.shutdown_grace_s = 2
            peer.arm_initialize(version)
            await peer.request(SimpleNamespace(request_id="init"), "initialize", {"protocolVersion": version})
            if replay:
                await peer.notify(None, "notifications/initialized", None)
                await peer.close()
            started = anyio.current_time()
            async def attempt():
                with pytest.raises(MCPError):
                    if replay:
                        await peer.request(SimpleNamespace(request_id="before"), "tools/call", None)
                    else:
                        await peer.notify(None, "notifications/initialized", None)

            if phase == "queued":
                async with peer.lock, anyio.create_task_group() as blocked:
                    blocked.start_soon(attempt)
            else:
                await attempt()
            release_delete.set()
            assert anyio.current_time() - started < 1.5
            assert not calls
            stalled = False
            assert await peer.request(SimpleNamespace(request_id="after"), "tools/call", None) == {"ok": True}
            assert calls == ["after"]
    assert len(sessions) == (3 if replay else 2)
    assert notifications == (sessions[1:] if phase == "queued" else sessions)
    assert deleted == sessions


async def test_failed_initialization_does_not_hold_local_handshake_for_delete(monkeypatch):
    from genesis.mcp.shared_client import _local

    release = anyio.Event()
    deleted = []

    async def backend(request):
        if request.method == "DELETE":
            deleted.append(request.headers["mcp-session-id"])
            await release.wait()
            return httpx2.Response(204)
        return httpx2.Response(200, headers={"mcp-session-id": "retiring"}, json={
            "jsonrpc": "2.0", "id": "first", "result": {"protocolVersion": "2025-11-25"},
        })

    async with mock_peer(monkeypatch, backend, health_reads=True) as peer:
        peer.settings.shutdown_grace_s = 2
        routes = _local._Routes(SimpleNamespace(remote=peer), None)
        context = SimpleNamespace(message=SimpleNamespace(params=SimpleNamespace(protocol_version="2025-06-18")))
        token = _local._FRAME.set(_local._Frame("first", "initialize", {"protocolVersion": "2025-06-18"}))
        try:
            with anyio.fail_after(1):
                assert await routes.on_initialize(context, AsyncMock(return_value="local")) == "local"
            assert routes.local_only
        finally:
            release.set()
            _local._FRAME.reset(token)
    assert deleted == ["retiring"]


async def exchange(monkeypatch, response, method="tools/call"):
    posts = []

    async def backend(request):
        # MockTransport cannot reach a real endpoint, even for a faulty redirect.
        assert request.url.host == "127.0.0.1" and request.method == "POST"
        body = json.loads(request.content)
        posts.append({"path": request.url.path, "body": body})
        if request.url.path == "/relocated":
            return httpx2.Response(200, json={"jsonrpc": "2.0", "id": body["id"],
                                             "result": {"fixture": 7}})
        return response(body)

    async with mock_peer(monkeypatch, backend) as peer:
        try:
            reply = await peer.request(SimpleNamespace(request_id="original"), method, {
                "name": "fixture", "arguments": {},
                "protocolVersion": "2026-07-28", "capabilities": {},
                "clientInfo": {"name": "fixture", "version": "1"},
                "_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}})
        except MCPError as error:
            reply = error
    return posts, reply


@pytest.mark.parametrize(("method", "params"), [
    ("extension/état", {}),
    ("tools/list", {"_meta": {"io.modelcontextprotocol/protocolVersion": "préversion"}}),
    ("tools/call", {"name": chr(0xD800)}),
])
async def test_unrepresentable_request_headers_refuse_before_connecting(method, params):
    peer = _connection.RemotePeer(None, peer_settings(), None)
    with pytest.raises(MCPError) as caught:
        await peer.request(SimpleNamespace(request_id="original"), method, params)
    assert caught.value.code == -32600
    assert caught.value.message == "Invalid shared MCP request headers"


@pytest.mark.parametrize("version", [None, "", " préversion", "bad\nversion"])
async def test_initialize_rejects_version_that_later_headers_cannot_carry(monkeypatch, version):
    posts, error = await exchange(monkeypatch, lambda body: httpx2.Response(200, json={
        "jsonrpc": "2.0", "id": body["id"], "result": {"protocolVersion": version},
    }), method="initialize")
    assert len(posts) == 1
    assert isinstance(error, MCPError) and error.code == -32600
    assert error.message == "Invalid shared MCP initialization"


@pytest.mark.parametrize(("method", "key"), [
    ("tools/call", "name"), ("prompts/get", "name"), ("resources/read", "uri"),
])
@pytest.mark.parametrize("name", ["ordinary", "café", "=?base64?YWJj?="])
def test_name_headers_round_trip_through_sdk(method, key, name):
    peer = _connection.RemotePeer(None, peer_settings(), None)
    headers = peer._stamp(method, {key: name})
    assert headers["mcp-name"].isascii()
    assert decode_header_value(headers["mcp-name"]) == name


async def test_initial_notification_is_recorded_only_after_dispatch(monkeypatch):
    peer = _connection.RemotePeer(None, peer_settings(), None)

    async def dispatch(*_):
        assert not peer.initialized

    async def get_generation():
        assert not peer.initialized
        return SimpleNamespace(dispatcher=SimpleNamespace(notify=AsyncMock(side_effect=dispatch)))

    monkeypatch.setattr(peer, "_get", get_generation)
    await peer.notify(None, "notifications/initialized", None)
    assert peer.initialized


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("origin", ["same", "other"])
@pytest.mark.parametrize("method", ["tools/call", "tools/list", "initialize"])
async def test_redirect_never_resends_or_discloses_location(monkeypatch, status, origin, method):
    location = ("/relocated" if origin == "same" else "http://127.0.0.1:2/relocated") + "?fixture=PRIVATE"
    posts, error = await exchange(monkeypatch, lambda _: httpx2.Response(status, headers={"Location": location}), method)
    assert len(posts) == 1 and posts[0]["body"]["id"] == "original"
    assert isinstance(error, MCPError) and error.code == -32600
    assert error.message == ("Outcome unknown; not resent" if method == "tools/call"
                             else "Invalid shared MCP response")
    assert error.data == {"transport_error_code": -32600}


@pytest.mark.parametrize("kind", ["accepted", "content-type", "generic-500", "generic-401", "generic-403"])
@pytest.mark.parametrize("method", ["tools/call", "tools/list", "initialize"])
async def test_http_standin_is_safe_and_explicit(monkeypatch, kind, method):
    def response(_):
        status = 202 if kind == "accepted" else int(kind.removeprefix("generic-")) if kind.startswith("generic-") else 200
        return httpx2.Response(status, headers={"Content-Type": "text/PRIVATE"}, content=b"PRIVATE")

    posts, error = await exchange(monkeypatch, response, method)
    assert len(posts) == 1
    assert isinstance(error, MCPError)
    assert error.message == ("Outcome unknown; not resent" if method == "tools/call"
                             else "Invalid shared MCP response")
    assert error.data == {"transport_error_code": error.code}


@pytest.mark.parametrize("status", [400, 404, 500])
@pytest.mark.parametrize("method", ["tools/call", "tools/list", "initialize"])
@pytest.mark.parametrize("code", [-32600, -32601, -32602, -32700])
async def test_typed_business_error_keeps_code_message_and_data(monkeypatch, status, method, code):
    business = {"code": code, "message": "fixture business refusal", "data": {"fixture": 7}}
    posts, error = await exchange(monkeypatch, lambda body: httpx2.Response(
        status, json={"jsonrpc": "2.0", "id": body["id"], "error": business}), method)
    assert len(posts) == 1 and isinstance(error, MCPError)
    assert error.code == business["code"] and error.message == business["message"]
    assert error.data == business["data"]


@pytest.mark.parametrize("method", ["tools/call", "tools/list", "initialize"])
async def test_business_parse_error_is_not_mistaken_for_transport(monkeypatch, method):
    business = {"code": -32700, "message": "fixture business error", "data": {"fixture": 7}}
    posts, error = await exchange(monkeypatch, lambda body: httpx2.Response(200, json={
        "jsonrpc": "2.0", "id": body["id"], "error": business,
    }), method)
    assert len(posts) == 1 and posts[0]["body"]["id"] == "original"
    assert isinstance(error, MCPError)
    assert error.code == business["code"] and error.message == business["message"]
    assert error.data == business["data"]


async def test_reserved_backend_error_signature_gets_safe_diagnostic(monkeypatch):
    business = {"code": -32700, "message": "Failed to parse JSON response: fixture",
                "data": {"fixture": 7}}
    posts, error = await exchange(monkeypatch, lambda body: httpx2.Response(200, json={
        "jsonrpc": "2.0", "id": body["id"], "error": business,
    }))
    assert len(posts) == 1
    assert error.code == -32700 and error.message == "Outcome unknown; not resent"
    assert error.data == {"transport_error_code": -32700}


class UnreadBody(httpx2.AsyncByteStream):
    async def __aiter__(self):
        await anyio.sleep_forever()
        yield b""


@pytest.mark.parametrize("content_type", ["text/html", "application/json"])
@pytest.mark.parametrize("frame_type", ["notification", "result", "error"])
async def test_non_request_404_does_not_read_the_body_or_hold_the_writer(monkeypatch, content_type, frame_type):
    async def backend(request):
        if request.method == "DELETE":
            return httpx2.Response(204)
        body = json.loads(request.content)
        if body.get("method") == "initialize":
            return httpx2.Response(200, headers={"mcp-session-id": "fixture-session"}, json={
                "jsonrpc": "2.0", "id": body["id"], "result": {"protocolVersion": "2025-06-18"},
            })
        if body.get("method") == "notifications/fixture" or body.get("id") == "reverse":
            assert request.headers["mcp-session-id"] == "fixture-session"
            return httpx2.Response(404, headers={"content-type": content_type}, stream=UnreadBody())
        return httpx2.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"fixture": 7}})

    with anyio.fail_after(5):
        async with mock_peer(monkeypatch, backend) as peer:
            await peer.request(SimpleNamespace(request_id="init"), "initialize", {"protocolVersion": "2025-06-18"})
            if frame_type == "notification":
                await peer.notify(None, "notifications/fixture", None)
            elif frame_type == "result":
                await peer.current.dispatcher._write(JSONRPCResponse(jsonrpc="2.0", id="reverse", result={}))
            else:
                await peer.current.dispatcher._write(JSONRPCError(
                    jsonrpc="2.0", id="reverse", error=ErrorData(code=-32600, message="fixture"),
                ))
            assert await peer.request(SimpleNamespace(request_id="next"), "tools/list", None) == {"fixture": 7}


async def test_one_ended_sse_request_does_not_cancel_pending_neighbor(monkeypatch):
    entered, release = anyio.Event(), anyio.Event()
    posts, replies = [], []

    async def backend(request):
        request_id = json.loads(request.content)["id"]
        posts.append(request_id)
        if request_id == "ended":
            return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=b": fixture\n\n")
        entered.set()
        await release.wait()
        return httpx2.Response(200, json={"jsonrpc": "2.0", "id": request_id, "result": {"fixture": 7}})

    with anyio.fail_after(5):
        async with mock_peer(monkeypatch, backend) as peer:
            async def pending():
                replies.append(await peer.request(SimpleNamespace(request_id="pending"), "tools/call", None))

            async with anyio.create_task_group() as requests:
                requests.start_soon(pending)
                await entered.wait()
                with pytest.raises(MCPError, match="Outcome unknown; not resent"):
                    await peer.request(SimpleNamespace(request_id="ended"), "tools/call", None)
                release.set()
    assert replies == [{"fixture": 7}]
    assert posts == ["pending", "ended"]


@pytest.mark.parametrize("version", ["2025-06-18", "2025-11-25"])
@pytest.mark.parametrize("canonical", [False, True])
@pytest.mark.parametrize("cancel_first", [False, True])
@pytest.mark.parametrize("failure", ["sse", "http"])
async def test_legacy_session_rechecks_before_the_next_tool(monkeypatch, caplog, version, canonical, cancel_first, failure):
    posts, checks, started, deletions = [], [], [], []
    offered = "2025-03-26"
    probe_entered = anyio.Event()

    async def backend(request):
        assert request.url.path == FORWARDER_ENDPOINT
        session = request.headers.get("mcp-session-id")
        if request.method == "GET":
            assert request.headers["accept"] == "application/json"
            assert request.headers["mcp-protocol-version"] == version
            checks.append(session)
            if cancel_first and len(checks) == 1:
                probe_entered.set()
                await anyio.sleep_forever()
            return httpx2.Response(404, json={
                "jsonrpc": "2.0", "id": None if canonical else "ordinary",
                "error": {"code": -32600, "message": "Session not found"},
            })
        if request.method == "DELETE":
            deletions.append((session, request.headers.get("mcp-protocol-version"),
                              request.headers.get("authorization") == "Bearer fixture"))
            # The expired session accepts 404. A refused final cleanup is
            # the positive control for the warning capture in the same run.
            if canonical:
                return httpx2.Response(404 if session == "fixture-0" else 500)
            return httpx2.Response(204)
        body = json.loads(request.content)
        request_id = body["id"]
        if body["method"] == "initialize":
            assert body["params"]["protocolVersion"] == offered
            started.append(f"fixture-{len(started)}")
            return httpx2.Response(200, headers={"mcp-session-id": started[-1]}, json={
                "jsonrpc": "2.0", "id": request_id, "result": {"protocolVersion": version},
            })
        assert request.headers["mcp-protocol-version"] == version
        posts.append((request_id, session))
        if request_id == "ended":
            if failure == "http":
                return httpx2.Response(500, text="fixture")
            return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=b": fixture\n\n")
        return httpx2.Response(200, json={"jsonrpc": "2.0", "id": request_id, "result": {"fixture": 7}})

    with anyio.fail_after(5):
        async with mock_peer(monkeypatch, backend) as peer:
            await peer.request(SimpleNamespace(request_id="init"), "initialize", {"protocolVersion": offered})
            with pytest.raises(MCPError, match="Outcome unknown; not resent"):
                await peer.request(SimpleNamespace(request_id="ended"), "tools/call", None)
            if cancel_first:
                with anyio.CancelScope() as scope:
                    async def cancel_probe():
                        await probe_entered.wait()
                        scope.cancel()

                    async with anyio.create_task_group() as requests:
                        requests.start_soon(cancel_probe)
                        await peer.request(SimpleNamespace(request_id="cancelled"), "tools/call", None)
                assert scope.cancelled_caught
            assert await peer.request(SimpleNamespace(request_id="later"), "tools/call", None) == {"fixture": 7}
            assert deletions == ([("fixture-0", version, True)] if canonical else [])
    assert checks == ["fixture-0"] * (2 if cancel_first else 1)
    assert posts == [("ended", "fixture-0"), ("later", "fixture-1" if canonical else "fixture-0")]
    assert deletions == [(session, version, True) for session in started]
    warnings = [record.getMessage() for record in caplog.records
                if record.name == _connection.__name__ and "session cleanup" in record.getMessage()]
    assert warnings == (["Shared MCP session cleanup refused (500)"] if canonical else [])
