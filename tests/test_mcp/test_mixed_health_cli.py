"""Exercise the ordinary launcher against owned TCP and stdio fixtures."""

from tests.shared_mcp_qualification import QUALIFIED_TEST_STACK as QUALIFIED_TEST_STACK

# isort: split

import asyncio
import json
import os
import shutil
import signal
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from tests.test_mcp.test_shared_cli_startup_contract import listener_bound
from tests.test_mcp.test_shared_cli_startup_contract import shared_install as shared_install
from tests.test_mcp.test_shared_forwarder import receive, send, stop_child

ROOT = Path(__file__).resolve().parents[2]
MODERN = "2026-07-28"
LEGACY = "2025-06-18"


def _health_frontend_environment(install, directory, injection, *, role, mixed):
    directory.mkdir()
    config = json.loads((Path(install.env["GENESIS_HOME"]) / "config/mcp_shared.json").read_text())
    config.update(stage="health-reads", adapter={"argv": [
        "{python}", "{root}/scripts/genesis_mcp_server.py", "--server", "{server}",
    ]})
    (Path(install.env["GENESIS_HOME"]) / "config/mcp_shared.json").write_text(json.dumps(config))
    report = directory / "receipt.jsonl"
    return dict(install.env,
                PYTHONPATH=os.pathsep.join([str(injection), str(ROOT / "src"), str(ROOT)]),
                GENESIS_CC_SESSION="1", GENESIS_SESSION_ORIGIN="external_untrusted",
                LOCAL_HEALTH_TEST_PORT=str(install.port), LOCAL_HEALTH_TEST_REPORT=str(report),
                LOCAL_HEALTH_TEST_ROLE=role, LOCAL_HEALTH_TEST_MIXED="1" if mixed else "0")


def _other_status(env, directory):
    shutil.copytree(env["GENESIS_HOME"], directory)
    (directory / "status.json").write_text(json.dumps({"queue_depths": {"fixture": 9}}))
    env["GENESIS_HOME"] = str(directory)


def _health_injection(tmp_path):
    injection = tmp_path / "injection"
    injection.mkdir()
    (injection / "sitecustomize.py").write_text(
        "import os, traceback\ntry:\n"
        "    from tests.test_mcp.local_health_fixture import install\n    install()\n"
        "except BaseException:\n    traceback.print_exc()\n    os._exit(72)\n"
    )
    return injection


async def _health_backend(install, errors, env):
    child = await asyncio.create_subprocess_exec(
        sys.executable, str(Path(__file__).with_name("shared_cli_lifecycle_child.py")),
        "health", str(install.port), str(install.events), cwd="/", env=env,
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=errors,
    )
    headers = {"Authorization": "Bearer " + "f" * 43,
               "X-Genesis-Caller": json.dumps({"dispatched": True, "supervised": False,
                                              "origin": "external_untrusted"})}
    try:
        async with asyncio.timeout(180), httpx.AsyncClient(headers=headers, trust_env=False) as client:
            while True:
                if child.returncode is not None:
                    raise AssertionError(f"Health backend exited with {child.returncode}: "
                                         f"{Path(errors.name).read_text(errors='replace')[-2000:]}")
                if not listener_bound(install.events):
                    await asyncio.sleep(.05)
                    continue
                try:
                    if (await client.get(f"http://127.0.0.1:{install.port}/status")).status_code == 200:
                        return child
                except httpx.ConnectError:
                    pass
                await asyncio.sleep(.02)
    except BaseException:
        await stop_child(child)
        raise


def _health_frame(era, request_id, method, **params):
    meta = {"fixture.local": {"kept": True}}
    if era == MODERN:
        meta.update({"io.modelcontextprotocol/protocolVersion": MODERN,
                     "io.modelcontextprotocol/clientCapabilities": {}})
    return {"jsonrpc": "2.0", "id": request_id, "method": method,
            "params": {**params, "_meta": {**meta, **params.get("_meta", {})}}}


async def _schemas(child, era):
    schemas, cursor = [], None
    for page in range(20):  # Seven tools per page. Saturation is an error below.
        params = {} if cursor is None else {"cursor": cursor}
        await send(child, _health_frame(era, "list-" + str(page), "tools/list", **params))
        listed = await receive(child)
        assert listed["id"] == "list-" + str(page)
        schemas.extend(listed["result"]["tools"])
        cursor = listed["result"].get("nextCursor")
        if cursor is None:
            break
    assert cursor is None, "catalog cursor traversal saturated"
    return schemas


async def _finish_health_backend(backend, install):
    if backend is None:
        return
    if backend.returncode is None:
        backend.send_signal(signal.SIGTERM)
    # Uvicorn restores/re-raises the signal after graceful shutdown.
    try:
        assert await asyncio.wait_for(backend.wait(), 30) == -signal.SIGTERM
    finally:
        await stop_child(backend)
    events = [json.loads(line) for line in install.events.read_text().splitlines()]
    assert events.count("resources-closed") == 1 and events[-1] == "resources-closed"
    assert events.index("lifespan-stopped") < events.index("resources-closed")
    assert max(i for i, event in enumerate(events) if event == "drain-confirmed") < events.index("resources-closed")


@pytest.mark.parametrize("service", ["health"])
@pytest.mark.parametrize("era,init_stamp,stall", [
    (LEGACY, False, False), (MODERN, False, False), (LEGACY, True, False), (LEGACY, False, True),
], ids=["legacy", "modern", "legacy-modern-meta", "legacy-stalled-notification"])
async def test_ordinary_health_entry_composes_local_remote_catalog_and_progress(
    tmp_path, service, era, init_stamp, stall, shared_install,
):
    injection = _health_injection(tmp_path)
    backend_env = _health_frontend_environment(shared_install, tmp_path / "backend", injection, role="backend", mixed=False)
    if stall:
        backend_env["LOCAL_HEALTH_TEST_BACKEND"] = "stall-notification"
    backend = None
    catalogs = []
    with (tmp_path / "backend.stderr").open("w") as backend_errors:
        try:
            backend = await _health_backend(shared_install, backend_errors, backend_env)
            for mode in ("ordinary", "mixed"):
                directory = tmp_path / mode
                env = _health_frontend_environment(shared_install, directory, injection, role=mode, mixed=mode == "mixed")
                child = None
                with (directory / "stderr.log").open("w") as errors:
                    try:
                        child = await asyncio.create_subprocess_exec(
                            sys.executable, str(ROOT / "scripts/genesis_mcp_server.py"), "--server", "health",
                            cwd="/", env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                            stderr=errors, limit=1024 * 1024,
                        )
                        if era == LEGACY:
                            initialize = {"jsonrpc": "2.0", "id": "init", "method": "initialize", "params": {
                                "protocolVersion": LEGACY, "capabilities": {"roots": {}},
                                "clientInfo": {"name": "fixture", "version": "1"},
                            }}
                            if init_stamp:
                                initialize["params"]["_meta"] = _health_frame(MODERN, 0, "ping")["params"]["_meta"]
                            await send(child, initialize)
                            initialized = await receive(child, timeout=120)
                            (directory / "initialize.json").write_text(json.dumps({"request": initialize, "response": initialized}))
                            assert initialized["id"] == "init" and "result" in initialized
                            await send(child, {"jsonrpc": "2.0", "method": "notifications/initialized"})
                            if stall and mode == "mixed":
                                report = Path(env["LOCAL_HEALTH_TEST_REPORT"])
                                async with asyncio.timeout(10):
                                    while '"method": "DELETE"' not in report.read_text():
                                        await asyncio.sleep(.01)
                                await send(child, _health_frame(era, "still-local", "tools/call", name="browser_fill",
                                                                arguments={"selector": "#fixture", "value": "ok"}))
                                assert not (await receive(child))["result"].get("isError")
                        # Modern mode's first request is a tool, with no handshake/discovery.
                        await send(child, _health_frame(era, 3, "tools/call", name="health_status", arguments={}))
                        called = await receive(child, timeout=120)
                        assert type(called["id"]) is int and called["id"] == 3
                        snapshot = json.loads(called["result"]["content"][0]["text"])
                        assert snapshot["queues"] == {"fixture": 7}
                        assert snapshot["services"] == {"fixture": "backend" if mode == "mixed" else mode}
                        schemas = await _schemas(child, era)
                        (directory / "catalog.json").write_text(json.dumps(schemas))
                        catalogs.append(schemas)
                        if era == MODERN:
                            await send(child, {"jsonrpc": "2.0", "id": "opposite-era", "method": "initialize", "params": {
                                "protocolVersion": LEGACY, "capabilities": {}, "clientInfo": {"name": "fixture", "version": "1"},
                            }})
                        else:
                            await send(child, _health_frame(MODERN, "opposite-era", "tools/call", name="health_status", arguments={}))
                        rejected = await receive(child)
                        assert rejected["id"] == "opposite-era" and rejected["error"]["code"] == (-32022 if era == MODERN else -32600)
                        await send(child, _health_frame(era, "local-original", "tools/call", name="browser_fill",
                                                       arguments={"selector": "#synthetic", "value": "fixture"},
                                                       _meta={"progressToken": "fixture-progress"}))
                        messages = [await receive(child), await receive(child)]
                        progress = next(m for m in messages if m.get("method") == "notifications/progress")
                        filled = next(m for m in messages if m.get("id") == "local-original")
                        assert progress["params"]["progressToken"] == "fixture-progress"
                        assert not filled["result"].get("isError")
                        if mode == "mixed" and era == LEGACY and not init_stamp:
                            callbacks = {}
                            for name, arguments in (("health_status", {}),
                                                    ("browser_fill", {"selector": "#synthetic", "value": "callback"})):
                                await send(child, _health_frame(era, f"callback-{name}", "tools/call", name=name,
                                                               arguments=arguments, _meta={"fixture.callback": True}))
                                callback = await receive(child)
                                assert callback.get("method") == "roots/list", callback
                                callbacks[name] = callback
                            assert len({callback["id"] for callback in callbacks.values()}) == 2
                            for name, callback in reversed(callbacks.items()):
                                if stall and name == "browser_fill":
                                    await send(child, {"jsonrpc": "2.0", "method": "notifications/cancelled",
                                                       "params": {"requestId": "callback-browser_fill"}})
                                    cancelled = await receive(child)
                                    assert cancelled["method"] == "notifications/cancelled"
                                    assert cancelled["params"]["requestId"] == callback["id"]
                                    continue  # The remote callback must still receive its own result.
                                roots = [{"uri": "file:///fixture", "name": name}]
                                await send(child, {"jsonrpc": "2.0", "id": callback["id"], "result": {"roots": roots}})
                                reply = await receive(child)
                                assert reply.get("id") == f"callback-{name}", reply
                                assert reply["result"]["structuredContent"]["fixture_roots"] == [name]
                        child.stdin.close()
                        assert await asyncio.wait_for(child.wait(), 30) == 0
                    finally:
                        await stop_child(child)
                receipts = [json.loads(line) for line in Path(env["LOCAL_HEALTH_TEST_REPORT"]).read_text().splitlines()]
                source = next(r for r in receipts if r["event"] == "source")
                assert source["argv"] == [str(ROOT / "scripts/genesis_mcp_server.py"), "--server", "health"]
                bodies = [r for r in receipts if r["event"] == "body"]
                local_ids = ["still-local", "local-original"] if stall and mode == "mixed" else ["local-original"]
                if mode == "mixed" and era == LEGACY and not init_stamp:
                    local_ids.append("callback-browser_fill")
                assert [r["id"] for r in bodies if r["tool"] == "browser_fill"] == local_ids
                assert all(r["meta"]["fixture.local"] == {"kept": True} for r in bodies)
                assert len([r for r in bodies if r["tool"] == "health_status"]) == (0 if mode == "mixed" else 1)
                wire = [r for r in receipts if r["event"] == "http-request"]
                if mode == "mixed":
                    assert len([r for r in receipts if r["event"] == "lifespan-enter"]) == 1
                    assert [r["active"] for r in receipts if r["event"] == "lifespan-returned"] == [0]
                    assert wire and all(r["path"] == "/mcp/health/v2" for r in wire)
                    assert wire[0]["method"] == "HEAD"
                    if era == LEGACY:
                        forwarded = [r for r in wire if (r["body"] or {}).get("method") == "initialize"]
                        assert len(forwarded) == (2 if stall else 1)
                        assert all(r["body"] == initialize and r["protocol"] == LEGACY for r in forwarded)
                else:
                    assert not wire
                assert [r["active"] for r in receipts if r["event"] == "browser-cleanup-returned"] == [0]
                assert next(i for i, r in enumerate(receipts) if r["event"] == "handler-finished") < next(
                    i for i, r in enumerate(receipts) if r["event"] == "browser-cleanup-returned")
            assert catalogs[0] == catalogs[1]
            frozen = json.loads((Path(__file__).with_name("fixtures") / "mcp_catalogs.json").read_text())["health"]
            assert {t["name"] for t in catalogs[0]} == {t["name"] for t in frozen}
            backend_receipts = [json.loads(line) for line in Path(backend_env["LOCAL_HEALTH_TEST_REPORT"]).read_text().splitlines()]
            remote_ids = [3, "callback-health_status"] if era == LEGACY and not init_stamp else [3]
            assert [r["id"] for r in backend_receipts if r["event"] == "body" and r["tool"] == "health_status"] == remote_ids
        finally:
            await _finish_health_backend(backend, shared_install)




@pytest.mark.parametrize("service", ["health"])
@pytest.mark.parametrize("ending", ["cancel", "EOF"])
async def test_ordinary_health_entry_settles_local_work_before_browser_close(tmp_path, service, ending, shared_install):
    injection = _health_injection(tmp_path)
    backend_env = _health_frontend_environment(shared_install, tmp_path / "backend", injection, role="backend", mixed=False)
    env = _health_frontend_environment(shared_install, tmp_path / "mixed", injection, role="mixed", mixed=True)
    backend = child = None
    with (tmp_path / "backend.stderr").open("w") as backend_errors, (tmp_path / "mixed/stderr.log").open("w") as errors:
        try:
            backend = await _health_backend(shared_install, backend_errors, backend_env)
            child = await asyncio.create_subprocess_exec(
                sys.executable, str(ROOT / "scripts/genesis_mcp_server.py"), "--server", "health", cwd="/", env=env,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=errors,
            )
            await send(child, _health_frame(MODERN, 3, "tools/call", name="health_status", arguments={}))
            assert (await receive(child, timeout=120))["id"] == 3
            await send(child, _health_frame(MODERN, "held", "tools/call", name="browser_fill",
                                           arguments={"selector": "#synthetic", "value": "hold"},
                                           _meta={"progressToken": "held-progress", "fixture.lane": "local"}))
            progress = await receive(child)
            assert progress["method"] == "notifications/progress"
            assert progress["params"]["progressToken"] == "held-progress"
            # A remote request must keep its own frame while the local handler is still held.
            await send(child, _health_frame(MODERN, 4, "tools/call", name="health_status", arguments={},
                                           _meta={"fixture.lane": "remote"}))
            overlap = await receive(child)
            assert type(overlap["id"]) is int and overlap["id"] == 4
            assert json.loads(overlap["result"]["content"][0]["text"])["queues"] == {"fixture": 7}
            live = [json.loads(line) for line in Path(env["LOCAL_HEALTH_TEST_REPORT"]).read_text().splitlines()]
            assert not any(row["event"] == "handler-finished" for row in live)
            local = next(row for row in live if row["event"] == "body" and row["tool"] == "browser_fill")
            assert local["id"] == "held" and local["meta"]["fixture.lane"] == "local"
            remote = [json.loads(line) for line in Path(backend_env["LOCAL_HEALTH_TEST_REPORT"]).read_text().splitlines()]
            body = next(row for row in remote if row["event"] == "body" and row["id"] == 4)
            assert body["meta"]["fixture.lane"] == "remote"
            if ending == "cancel":
                await send(child, {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": "held"}})
                await send(child, _health_frame(MODERN, "after-cancel", "tools/list"))
                listed = await receive(child)
                assert listed["id"] == "after-cancel" and listed["result"]["tools"]
                async with asyncio.timeout(5):
                    while '"event": "handler-finished"' not in Path(env["LOCAL_HEALTH_TEST_REPORT"]).read_text():
                        await asyncio.sleep(.01)
            child.stdin.close()
            assert await asyncio.wait_for(child.wait(), 30) == 0
            receipts = [json.loads(line) for line in Path(env["LOCAL_HEALTH_TEST_REPORT"]).read_text().splitlines()]
            ended = next(i for i, row in enumerate(receipts) if row["event"] == "handler-finished")
            cleaned = next(i for i, row in enumerate(receipts) if row["event"] == "browser-cleanup-returned")
            db_closed = next(i for i, row in enumerate(receipts) if row["event"] == "db-close-returned" and i > cleaned)
            returned = next(i for i, row in enumerate(receipts) if row["event"] == "lifespan-returned")
            assert ended < cleaned < db_closed < returned
            assert receipts[cleaned]["active"] == receipts[returned]["active"] == 0
            assert len([row for row in receipts if row["event"] == "browser-cleanup-returned"]) == 1
        finally:
            await stop_child(child)
            await _finish_health_backend(backend, shared_install)


@pytest.mark.parametrize("service", ["health"])
@pytest.mark.parametrize("era,backend_mode", [
    (era, mode) for era in (LEGACY, MODERN)
    for mode in ("older", "other-catalog", "slow-probe", "other-status", "other-db", "other-home")
] + [(LEGACY, mode) for mode in ("init-401", "init-409", "init-404", "init-stall", "full")])
async def test_fresh_health_client_keeps_ordinary_startup_on_incompatible_backend(
    tmp_path, service, backend_mode, era, shared_install,
):
    injection = _health_injection(tmp_path)
    backend_env = _health_frontend_environment(shared_install, tmp_path / "backend", injection, role="backend", mixed=False)
    backend_env["LOCAL_HEALTH_TEST_BACKEND"] = backend_mode
    directory = tmp_path / "client"
    env = _health_frontend_environment(shared_install, directory, injection, role="mixed", mixed=True)
    rejected_init = backend_mode.startswith("init-") or backend_mode == "full"
    if backend_mode == "full":
        config = Path(env["GENESIS_HOME"]) / "config/mcp_shared.json"
        data = json.loads(config.read_text())
        data["servers"]["health"]["session_idle_timeout_s"] = 300
        config.write_text(json.dumps(data))
    if backend_mode == "other-status":
        _other_status(backend_env, tmp_path / "other-state")
    if backend_mode == "other-home":
        backend_env["HOME"] = str(tmp_path / "other-home")
    if backend_mode == "other-db":
        other = tmp_path / "other.db"
        shutil.copyfile(backend_env.pop("GENESIS_DB_PATH"), other)
        secrets = tmp_path / "backend.env"
        secrets.write_text(f"GENESIS_DB_PATH={other}\n")
        backend_env["SECRETS_PATH"] = str(secrets)
    with (tmp_path / "backend.stderr").open("w") as backend_errors, (directory / "stderr.log").open("w") as errors:
        backend = await _health_backend(shared_install, backend_errors, backend_env)
        child = None
        try:
            initialize = {"jsonrpc": "2.0", "id": "init", "method": "initialize", "params": {
                "protocolVersion": LEGACY, "capabilities": {}, "clientInfo": {"name": "fixture", "version": "1"},
            }}
            if backend_mode == "full":
                headers = {"Authorization": "Bearer " + "f" * 43, "MCP-Protocol-Version": LEGACY,
                           "Accept": "application/json, text/event-stream",
                           "X-Genesis-Caller": json.dumps({"dispatched": True, "supervised": False,
                                                            "origin": "external_untrusted"})}
                async with httpx.AsyncClient(headers=headers, trust_env=False) as client:
                    for expected in (200, 200, 503):
                        response = await client.post(f"http://127.0.0.1:{shared_install.port}/mcp", json=initialize)
                        assert response.status_code == expected
            child = await asyncio.create_subprocess_exec(
                sys.executable, str(ROOT / "scripts/genesis_mcp_server.py"), "--server", "health",
                cwd="/", env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=errors,
            )
            if era == LEGACY:
                await send(child, initialize)
                if backend_mode == "init-stall":
                    report = Path(env["LOCAL_HEALTH_TEST_REPORT"])
                    async with asyncio.timeout(120):
                        while not report.exists() or '"method": "POST"' not in report.read_text():
                            await asyncio.sleep(.01)
                    assert "result" in await receive(child, timeout=9)
                else:
                    assert "result" in await receive(child, timeout=120)
                await send(child, {"jsonrpc": "2.0", "method": "notifications/initialized"})
            if rejected_init:
                schemas = await _schemas(child, era)
                frozen = json.loads((Path(__file__).with_name("fixtures") / "mcp_catalogs.json").read_text())["health"]
                assert {tool["name"] for tool in schemas} == {tool["name"] for tool in frozen}
                await send(child, _health_frame(era, 2, "tools/call", name="browser_fill",
                                                arguments={"selector": "fixture", "value": "ok"}))
                assert not (await receive(child))["result"].get("isError")
            await send(child, _health_frame(era, 3, "tools/call", name="health_status", arguments={}))
            reply = await receive(child, timeout=120)
            assert reply["id"] == 3 and json.loads(reply["result"]["content"][0]["text"])["queues"] == {"fixture": 7}
            child.stdin.close()
            assert await asyncio.wait_for(child.wait(), 30) == 0
            client_rows = [json.loads(line) for line in Path(env["LOCAL_HEALTH_TEST_REPORT"]).read_text().splitlines()]
            wire = [row["method"] for row in client_rows if row["event"] == "http-request"]
            assert wire == (["HEAD", "POST"] if rejected_init else ["HEAD"])
            assert [row["id"] for row in client_rows if row["event"] == "body"] == ([2, 3] if rejected_init else [3])
            backend_rows = Path(backend_env["LOCAL_HEALTH_TEST_REPORT"]).read_text().splitlines()
            assert all(json.loads(line)["event"] != "body" for line in backend_rows)
        finally:
            await stop_child(child)
            await _finish_health_backend(backend, shared_install)


@pytest.mark.parametrize("service", ["health"])
@pytest.mark.parametrize("era", [LEGACY, MODERN])
async def test_ordinary_health_refuses_incompatible_backends_after_idle_restart(
    tmp_path, service, era, shared_install,
):
    injection = _health_injection(tmp_path)
    env = _health_frontend_environment(shared_install, tmp_path / "client", injection, role="mixed", mixed=True)
    initialize = {"jsonrpc": "2.0", "id": "initialize", "method": "initialize", "params": {
        "protocolVersion": LEGACY, "capabilities": {}, "clientInfo": {"name": "fixture", "version": "1"},
    }}
    child = None
    with (tmp_path / "client/stderr.log").open("w") as errors:
        try:
            for sequence, mode in enumerate(("current", "older", "other-catalog", "other-status", "current")):
                directory = tmp_path / f"backend-{sequence}"
                install = SimpleNamespace(**(vars(shared_install) | {"events": directory / "events.jsonl"}))
                backend_env = _health_frontend_environment(install, directory, injection, role="backend", mixed=False)
                backend_env["LOCAL_HEALTH_TEST_BACKEND"] = mode
                if mode == "other-status":
                    _other_status(backend_env, directory / "other-state")
                with (directory / "stderr.log").open("w") as backend_errors:
                    backend = await _health_backend(install, backend_errors, backend_env)
                    try:
                        if child is None:
                            child = await asyncio.create_subprocess_exec(
                                sys.executable, str(ROOT / "scripts/genesis_mcp_server.py"), "--server", "health",
                                cwd="/", env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=errors,
                            )
                            if era == LEGACY:
                                await send(child, initialize)
                                assert "result" in await receive(child, timeout=120)
                                await send(child, {"jsonrpc": "2.0", "method": "notifications/initialized"})
                        await send(child, _health_frame(era, sequence, "tools/call", name="health_status", arguments={}))
                        reply = await receive(child, timeout=120)
                        assert reply["id"] == sequence
                        report = Path(backend_env["LOCAL_HEALTH_TEST_REPORT"])
                        effects = [row for line in report.read_text().splitlines()
                                   if (row := json.loads(line))["event"] == "body"]
                        if mode == "current":
                            assert "result" in reply and not reply["result"].get("isError")
                            assert [row["id"] for row in effects] == [sequence]
                        else:
                            assert "error" in reply or reply["result"].get("isError")
                            assert effects == []
                            await send(child, _health_frame(era, "local", "tools/call", name="browser_fill",
                                                            arguments={"selector": "fixture", "value": "ok"}))
                            local = await receive(child)
                            assert local["id"] == "local" and not local["result"].get("isError")
                    finally:
                        await _finish_health_backend(backend, install)
            child.stdin.close()
            assert await asyncio.wait_for(child.wait(), 30) == 0
        finally:
            await stop_child(child)
