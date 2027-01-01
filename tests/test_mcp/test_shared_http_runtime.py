"""Actual SDK dispatch and caller/resource boundaries with synthetic tools."""

# Qualification precedes every version-specific import.
from tests.shared_mcp_qualification import QUALIFIED_TEST_STACK as QUALIFIED_TEST_STACK

# isort: split

import asyncio
import json
from dataclasses import asdict
from types import SimpleNamespace

import aiosqlite
import httpx
import pytest
from fastmcp import FastMCP

import genesis.caller_context as identity
from genesis.caller_credentials import CallerResolver
from genesis.db.request_database import RequestDatabase
from genesis.mcp.external_profiles import current_external_profile
from genesis.mcp.shared_http import SharedHTTPConfig, build_http_app
from genesis.mcp.shared_paths import HEALTH_READ_ENDPOINT, health_read_headers
from genesis.observability.mcp_middleware import install_instrumentation
from genesis.observability.provider_activity import ProviderActivityTracker


def unpack(response):
    if response.headers.get("content-type", "").startswith("text/event-stream"):
        messages = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        return next(item for item in messages if "result" in item or "error" in item)
    return response.json()


@pytest.fixture
async def runtime(tmp_path, monkeypatch, request):
    for name in identity.IDENTITY_ENV_VARS:
        monkeypatch.setenv(name, "fixture")
    monkeypatch.setattr(identity, "_shared_service", False)
    path = tmp_path / "shared.db"
    async with aiosqlite.connect(path) as connection:
        await connection.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE update_history(status TEXT, completed_at TEXT, new_commit TEXT);
            CREATE TABLE activity_log(provider TEXT, latency_ms REAL, success INTEGER,
                                      cache_hit INTEGER, error_message TEXT, created_at TEXT);
        """)
    db = RequestDatabase(path, max_units=2, max_background_units=1, max_background_jobs=4)
    tracker = ProviderActivityTracker()
    tracker.set_db(db)
    server = FastMCP("shared-fixture")
    state = SimpleNamespace(enabled=True, calls=0, entered=asyncio.Event(), release=asyncio.Event())

    async def health_status(marker: str = "fixture", wait: bool = False, fail: bool = False):
        state.calls += 1
        tracker.record(marker, latency_ms=1, success=True)
        state.entered.set()
        if wait:
            await state.release.wait()
        if fail:
            raise ValueError("synthetic failure")
        # Exercise a real unit, not just context propagation in isolation.
        await db.execute("SELECT 1")
        return {**asdict(identity.caller_context()), "role": current_external_profile.get()}

    health_status.__module__ = "genesis.mcp.health.status"
    server.tool(health_status)

    async def hidden():
        state.calls += 1
        return "unavailable"

    hidden.__module__ = "genesis.mcp.health.status"
    server.tool(hidden, name="private_fixture")

    async def local():
        state.calls += 1
        return "local"

    local.__module__ = "genesis.mcp.health.browser"
    server.tool(local, name="local_fixture")
    install_instrumentation(server, tracker, "health", db)
    config = SharedHTTPConfig("health", "http://127.0.0.1:9123/mcp", 2, 1, 2,
                              getattr(request, "param", 30), 4096)
    resolver = CallerResolver("f" * 43, {"external": "e" * 43, "validator": "v" * 43})
    app = await build_http_app(server, config=config, resolver=resolver, database=db, tracker=tracker,
                               loaded_commit="a" * 40, started_at="2026-01-01T00:00:00+00:00",
                               enabled=lambda: state.enabled, status_path=tmp_path / "status.json")
    headers = {"Authorization": "Bearer " + "e" * 43, "Accept": "application/json, text/event-stream",
               "MCP-Protocol-Version": "2026-07-28"}
    ready, stop = asyncio.get_running_loop().create_future(), asyncio.Event()

    async def own_lifespan():
        try:
            async with app.router.lifespan_context(app):
                ready.set_result(None)
                await stop.wait()
        except BaseException as error:
            if not ready.done():
                ready.set_exception(error)
            raise

    owner = asyncio.create_task(own_lifespan())
    try:
        await ready
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app),
                                     base_url="http://127.0.0.1:9123", headers=headers) as client:
            yield SimpleNamespace(app=app, client=client, db=db, path=path, tracker=tracker, state=state)
    finally:
        state.release.set()
        stop.set()
        await owner
        if tracker._flush_task is not None:
            await tracker._flush_task
        await db.close()


async def rpc(runtime, method, params=None, *, path="/mcp", **options):
    params = {**(params or {}), "_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
                                        "io.modelcontextprotocol/clientCapabilities": {}}}
    headers = {"mcp-method": method, **options.pop("headers", {})}
    if method == "tools/call":
        headers["mcp-name"] = params["name"]
    return await runtime.client.post(path, json={"jsonrpc": "2.0", "id": 7, "method": method,
                                                 "params": params}, headers=headers, **options)


async def call(runtime, name="health_status", arguments=None, **options):
    return await rpc(runtime, "tools/call", {"name": name, "arguments": arguments or {}}, **options)


async def health_headers(runtime):
    headers = {
        "authorization": "Bearer " + "f" * 43,
        "x-genesis-caller": json.dumps({
            "dispatched": True, "supervised": False, "session_id": "fixture-slot",
            "origin": None, "transcript_id": None, "legacy_session_id": None,
        }),
    }
    status = await runtime.client.get("/status", headers=headers)
    assert status.status_code == 200
    revision = status.json()["catalog_revision"]
    return headers, revision, health_read_headers(revision, runtime.path, runtime.path.parent / "status.json")


async def test_health_read_route_binds_catalog_at_dispatch(runtime):
    headers, revision, binding = await health_headers(runtime)
    path = HEALTH_READ_ENDPOINT
    probe_headers = {**headers, "x-genesis-health-catalog": revision}
    # A catalog-only pre-binding client must never be admitted.
    assert (await runtime.client.head(path, headers=probe_headers)).status_code == 409
    probe_headers = {**headers, **binding}
    assert (await runtime.client.head(path, headers=probe_headers)).status_code == 204
    assert (await runtime.client.head(path, headers=headers)).status_code == 409
    # The default fixture client has a valid external profile credential.
    assert (await runtime.client.head(path, headers=binding)).status_code == 409
    assert (await call(runtime, path=path, headers=binding)).status_code == 409
    assert (await call(runtime, "private_fixture", path=path, headers=probe_headers)).status_code == 400
    assert runtime.state.calls == 0
    result = await call(runtime, path=path, headers=probe_headers)
    assert result.status_code == 200
    assert unpack(result)["result"]["structuredContent"]["session_id"] == "fixture-slot"
    assert runtime.state.calls == 1

    result = await call(runtime, path=path, headers={**probe_headers, "x-genesis-health-catalog": "0" * 64})
    assert result.status_code == 409
    assert runtime.state.calls == 1


@pytest.mark.parametrize("field", ["catalog", "scope"])
@pytest.mark.parametrize("fault", ["missing", "different", "duplicate"])
async def test_health_binding_refused_before_dispatch(runtime, field, fault):
    headers, _, binding = await health_headers(runtime)
    key = "x-genesis-health-" + field
    correct = binding.pop(key)
    fields = list((headers | binding).items())
    if fault == "different":
        fields.append((key, "0" * 64))
    elif fault == "duplicate":
        fields.extend([(key, correct)] * 2)
    for method in ("HEAD", "POST"):
        response = await runtime.client.request(method, HEALTH_READ_ENDPOINT, headers=fields, json={
            "jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "health_status"},
        })
        assert response.status_code == 409
        assert response.headers["x-genesis-health-refusal"] == field
    assert runtime.state.calls == 0


async def test_health_cleanup_requires_owner_but_survives_disable_and_binding_change(runtime):
    headers, _, binding = await health_headers(runtime)
    headers["MCP-Protocol-Version"] = "2025-11-25"
    first = await runtime.client.post(HEALTH_READ_ENDPOINT, headers=headers | binding,
        json={"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
            "protocolVersion": "2025-11-25", "capabilities": {},
            "clientInfo": {"name": "fixture", "version": "1"}}})
    assert first.status_code == 200
    assert (await initialize(runtime)).status_code == 200
    assert (await initialize(runtime)).status_code == 503
    headers["Mcp-Session-Id"] = first.headers["mcp-session-id"]
    runtime.state.enabled = False
    wrong = {**headers, "x-genesis-caller": headers["x-genesis-caller"].replace("fixture-slot", "another")}
    assert (await runtime.client.delete(HEALTH_READ_ENDPOINT, headers=wrong)).status_code == 404
    assert (await runtime.client.delete(HEALTH_READ_ENDPOINT, headers=headers)).status_code == 200
    runtime.state.enabled = True
    assert (await initialize(runtime)).status_code == 200


async def persisted(runtime):
    if runtime.tracker._flush_task is not None:
        await runtime.tracker._flush_task
    # A record appended while an existing flush runs may remain queued until
    # another record schedules a flush. Observe after explicit batch settlement;
    # this test does not assert immediate/automatic durability.
    if runtime.tracker._write_batch:
        async with runtime.db.unit_of_work():
            await runtime.tracker._flush_to_db()
    async with aiosqlite.connect(runtime.path) as observer:
        cursor = await observer.execute("SELECT provider FROM activity_log")
        return [row[0] for row in await cursor.fetchall()]


async def test_real_message_suppression_and_ordinary_followup(runtime):
    validator = await call(runtime, arguments={"marker": "validator"},
                           headers={"Authorization": "Bearer " + "v" * 43})
    assert validator.status_code == 200
    result = unpack(validator)["result"]
    assert not result.get("isError")
    assert result["structuredContent"]["profile"] == "validator"
    assert await persisted(runtime) == []
    assert sum(row["calls"] for row in runtime.tracker.summary()) == 2
    ordinary = await call(runtime, arguments={"marker": "ordinary"})
    assert not unpack(ordinary)["result"].get("isError")
    assert sorted(await persisted(runtime)) == ["mcp.health.health_status", "ordinary"]
    assert runtime.tracker.persist_activity is True
    assert current_external_profile.get() is None


async def test_auth_and_authority_apply_to_status_and_controls(runtime):
    for method, path in [("GET", "/status"), ("HEAD", "/status"), ("GET", "/mcp"), ("DELETE", "/mcp")]:
        invalid = await runtime.client.request(method, path, headers={"Authorization": "Bearer invalid"})
        assert invalid.status_code == 401
        wrong_host = await runtime.client.request(method, path, headers={"Host": "127.0.0.1:9124"})
        assert wrong_host.status_code == 421
    status = await runtime.client.get("/status")
    assert status.status_code == 200 and status.json()["stale"] is None
    assert "external_untrusted" not in status.text and "genesis_caller" not in status.text
    assert (await runtime.client.head("/status")).content == b""


async def test_profile_and_local_refusal_precede_body_and_unit(runtime):
    listed = unpack(await rpc(runtime, "tools/list"))
    assert [tool["name"] for tool in listed["result"]["tools"]] == ["health_status"]
    for name in ("private_fixture", "local_fixture", "unknown"):
        reply = unpack(await call(runtime, name))
        assert reply.get("error") or reply["result"].get("isError")
    assert runtime.state.calls == 0 and await persisted(runtime) == []
    runtime.state.enabled = False
    assert (await runtime.client.get("/status")).json()["enabled"] is False
    reply = unpack(await call(runtime))
    assert reply.get("error") or reply["result"].get("isError")
    assert runtime.state.calls == 0


async def test_busy_refusal_keeps_first_work_and_status_available(runtime):
    first = asyncio.create_task(call(runtime, arguments={"wait": True}))
    try:
        await asyncio.wait_for(runtime.state.entered.wait(), 2)
        second = unpack(await call(runtime))
        assert second["error"]["message"] == "Shared MCP service busy"
        status = (await runtime.client.get("/status")).json()
        assert status["active_tools"] == 1 and status["busy_refusals"] == 1
        assert runtime.state.calls == 1
    finally:
        runtime.state.release.set()
        reply = await first
    assert not unpack(reply)["result"].get("isError")
    assert (await runtime.client.get("/status")).json()["active_tools"] == 0


async def test_freshness_recomputes_after_rollback(runtime):
    async with runtime.db.unit_of_work():
        await runtime.db.execute("INSERT INTO update_history VALUES ('success', ?, ?)",
                                 ("2026-02-01T00:00:00+00:00", "b" * 40))
    assert (await runtime.client.get("/status")).json()["stale"] is True
    async with runtime.db.unit_of_work():
        await runtime.db.execute("UPDATE update_history SET new_commit=?", ("a" * 40,))
    assert (await runtime.client.get("/status")).json()["stale"] is False


async def test_task_augmentation_refused_before_tool_body(runtime):
    response = await rpc(runtime, "tools/call", {"name": "health_status", "task": {"ttl": 1000}})
    if response.status_code == 200:
        reply = unpack(response)
        assert reply.get("error") or reply["result"].get("isError")
    else:
        assert response.status_code == 400
    assert runtime.state.calls == 0


@pytest.mark.parametrize("token", ["e", "v"])
async def test_tool_error_releases_admission_and_keeps_profile_policy(runtime, token):
    response = await call(runtime, arguments={"marker": "error-marker", "fail": True},
                          headers={"Authorization": "Bearer " + token * 43})
    assert unpack(response)["result"]["isError"] is True
    assert (await runtime.client.get("/status")).json()["active_tools"] == 0
    rows = await persisted(runtime)
    assert ("error-marker" in rows) is (token == "e")
    assert ("mcp.health.health_status" in rows) is (token == "e")
    assert not unpack(await call(runtime))["result"].get("isError")


async def test_invalid_auth_precedes_malformed_and_oversized_body(runtime):
    for body in (b"invalid-json", b"x" * 5000):
        response = await runtime.client.post("/mcp", content=body,
            headers={"Content-Type": "application/json", "Authorization": "Bearer invalid"})
        assert response.status_code == 401
    valid = await runtime.client.post("/mcp", content=b"x" * 5000,
                                     headers={"Content-Type": "application/json"})
    assert valid.status_code == 413 and runtime.state.calls == 0


async def initialize(runtime):
    return await runtime.client.post("/mcp", headers={"MCP-Protocol-Version": "2025-11-25"},
        json={"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
            "protocolVersion": "2025-11-25", "capabilities": {},
            "clientInfo": {"name": "fixture", "version": "1"}}})


async def test_session_cap_and_authenticated_delete(runtime):
    first, second = await initialize(runtime), await initialize(runtime)
    assert first.status_code == second.status_code == 200
    assert (await initialize(runtime)).status_code == 503
    headers = {"MCP-Protocol-Version": "2025-11-25", "Mcp-Session-Id": first.headers["mcp-session-id"]}
    refused = await runtime.client.delete("/mcp", headers={**headers, "Authorization": "Bearer " + "v" * 43})
    assert refused.status_code == 404
    assert (await runtime.client.delete("/mcp", headers=headers)).status_code == 200
    assert (await initialize(runtime)).status_code == 200


@pytest.mark.parametrize("runtime", [.1], indirect=True)
async def test_configured_idle_timeout_releases_session(runtime):
    first = await initialize(runtime)
    assert first.status_code == 200
    await asyncio.sleep(.25)
    expired = await runtime.client.delete("/mcp", headers={"MCP-Protocol-Version": "2025-11-25",
                                                         "Mcp-Session-Id": first.headers["mcp-session-id"]})
    assert expired.status_code == 404
    assert (await initialize(runtime)).status_code == 200


async def test_persisting_tracker_requires_background_budgets(tmp_path, monkeypatch):
    for name in identity.IDENTITY_ENV_VARS:
        monkeypatch.setenv(name, "fixture")
    monkeypatch.setattr(identity, "_shared_service", False)
    db = RequestDatabase(tmp_path / "foreground-only.db", max_units=1)
    tracker = ProviderActivityTracker()
    tracker.set_db(db)
    server = FastMCP("foreground-only")
    install_instrumentation(server, tracker, "health", db)
    options = {"config": SharedHTTPConfig("health", "http://127.0.0.1:9123/mcp", 1, 1, 2, 30, 4096),
               "resolver": CallerResolver("f" * 43, {"external": "e" * 43, "validator": "v" * 43}),
               "database": db, "tracker": tracker, "loaded_commit": "a" * 40,
               "started_at": "2026-01-01T00:00:00+00:00", "enabled": lambda: True}
    try:
        # A tool's tracker.record() would otherwise raise when its flush is detached.
        with pytest.raises(ValueError, match="background budgets"):
            await build_http_app(server, **options)
        assert identity._shared_service is False
        tracker.persist_activity = False
        await build_http_app(server, **options)
    finally:
        await db.close()


async def test_status_stays_bounded_while_every_foreground_unit_is_held(runtime):
    first = asyncio.create_task(call(runtime, arguments={"wait": True}))
    held, release = asyncio.Event(), asyncio.Event()

    async def hold_last_unit():
        async with runtime.db.unit_of_work():
            held.set()
            await release.wait()

    holder = asyncio.create_task(hold_last_unit())
    try:
        await asyncio.wait_for(runtime.state.entered.wait(), 2)
        await asyncio.wait_for(held.wait(), 2)
        # The foreground checkout timeout is 10s; status must not wait it out.
        status = (await asyncio.wait_for(runtime.client.get("/status"), 5)).json()
        assert status["stale"] is None and status["active_tools"] == 1
    finally:
        release.set()
        runtime.state.release.set()
        await holder
        reply = await first
    assert not unpack(reply)["result"].get("isError")


async def test_tool_replaced_after_capture_is_neither_listed_nor_dispatched(runtime):
    async def health_status(marker: str = "fixture"):
        runtime.state.calls += 1
        return "replacement"

    health_status.__module__ = "genesis.mcp.health.browser"
    runtime.app.state.fastmcp_server.tool(health_status)
    listed = unpack(await rpc(runtime, "tools/list"))
    assert listed["result"]["tools"] == []
    reply = unpack(await call(runtime))
    assert reply.get("error") or reply["result"].get("isError")
    assert runtime.state.calls == 0


@pytest.fixture
def recorded_flushing(monkeypatch):
    """Replaces the discard-count flusher before the app's lifespan starts."""
    import contextlib

    import genesis.db.write_counts as write_counts

    calls = []

    @contextlib.asynccontextmanager
    async def fake(db_path, *, process):
        calls.append(("enter", str(db_path), process))
        yield
        calls.append(("exit", str(db_path), process))

    monkeypatch.setattr(write_counts, "flushing", fake)
    return calls


async def test_shared_service_saves_its_discard_counts(recorded_flushing, runtime):
    assert recorded_flushing == [("enter", str(runtime.path), "shared-health")]
