"""Exercise the ordinary launcher against owned TCP and stdio fixtures."""

from tests.shared_mcp_qualification import QUALIFIED_TEST_STACK as QUALIFIED_TEST_STACK

# isort: split

import asyncio
import json
import os
import signal
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from tests.test_mcp.test_shared_cli_startup_contract import shared_install as shared_install
from tests.test_mcp.test_shared_forwarder import receive, send

ROOT = Path(__file__).resolve().parents[2]
MODERN = "2026-07-28"
LEGACY = "2025-06-18"


def _health_frontend_environment(install, directory, injection, *, role, mixed):
    home = directory / "home"
    state = home / ".genesis"
    (state / "config").mkdir(parents=True)
    (state / "cc_context_enabled").touch()
    (state / "status.json").write_text(json.dumps({"queue_depths": {"fixture": 9}}))
    (state / "empty.env").write_text("")
    credentials = state / "mcp_credentials"
    credentials.mkdir(mode=0o700)
    token = credentials / "forwarder"
    token.write_text("f" * 43 + "\n")
    token.chmod(0o600)
    config = json.loads((Path(install.env["GENESIS_HOME"]) / "config/mcp_shared.json").read_text())
    config.update(stage="health-reads", adapter={"argv": [
        "{python}", "{root}/scripts/genesis_mcp_server.py", "--server", "{server}",
    ]})
    (state / "config/mcp_shared.json").write_text(json.dumps(config))
    report = directory / "receipt.jsonl"
    return dict(install.env, HOME=str(home), GENESIS_HOME=str(state), SECRETS_PATH=str(state / "empty.env"),
                PYTHONPATH=os.pathsep.join([str(injection), str(ROOT / "src"), str(ROOT)]),
                GENESIS_CC_SESSION="1", GENESIS_SESSION_ORIGIN="external_untrusted",
                LOCAL_HEALTH_TEST_PORT=str(install.port), LOCAL_HEALTH_TEST_REPORT=str(report),
                LOCAL_HEALTH_TEST_ROLE=role, LOCAL_HEALTH_TEST_MIXED="1" if mixed else "0")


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
                try:
                    if (await client.get(f"http://127.0.0.1:{install.port}/status")).status_code == 200:
                        return child
                except httpx.ConnectError:
                    pass
                await asyncio.sleep(.02)
    except BaseException:
        if child.returncode is None:
            child.terminate()
            await child.wait()
        raise


def _health_frame(era, request_id, method, **params):
    meta = {"fixture.local": {"kept": True}}
    if era == MODERN:
        meta.update({"io.modelcontextprotocol/protocolVersion": MODERN,
                     "io.modelcontextprotocol/clientCapabilities": {}})
    return {"jsonrpc": "2.0", "id": request_id, "method": method,
            "params": {**params, "_meta": {**meta, **params.get("_meta", {})}}}


async def _finish_health_backend(backend, install):
    if backend is None:
        return
    if backend.returncode is None:
        backend.send_signal(signal.SIGTERM)
    # Uvicorn restores/re-raises the signal after graceful shutdown.
    assert await asyncio.wait_for(backend.wait(), 30) == -signal.SIGTERM
    events = [json.loads(line) for line in install.events.read_text().splitlines()]
    assert events.count("resources-closed") == 1 and events[-1] == "resources-closed"
    assert events.index("lifespan-stopped") < events.index("resources-closed")
    assert max(i for i, event in enumerate(events) if event == "drain-confirmed") < events.index("resources-closed")


@pytest.mark.parametrize("service", ["health"])
@pytest.mark.parametrize("era,init_stamp", [(LEGACY, False), (MODERN, False), (LEGACY, True)],
                         ids=["legacy", "modern", "legacy-modern-meta"])
async def test_ordinary_health_entry_composes_local_remote_catalog_and_progress(
    tmp_path, service, era, init_stamp, shared_install,
):
    injection = _health_injection(tmp_path)
    backend_env = _health_frontend_environment(shared_install, tmp_path / "backend", injection, role="backend", mixed=False)
    # The independent shared source has a distinct seeded status value.
    (Path(backend_env["GENESIS_HOME"]) / "status.json").write_text(json.dumps({"queue_depths": {"fixture": 7}}))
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
                        # Modern mode's first request is a tool, with no handshake/discovery.
                        await send(child, _health_frame(era, 3, "tools/call", name="health_status", arguments={}))
                        called = await receive(child, timeout=120)
                        assert type(called["id"]) is int and called["id"] == 3
                        assert json.loads(called["result"]["content"][0]["text"])["queues"] == {"fixture": 7 if mode == "mixed" else 9}
                        schemas, cursor = [], None
                        for page in range(20):  #92tools/page7; saturation is an error below.
                            params = {} if cursor is None else {"cursor": cursor}
                            await send(child, _health_frame(era, "list-" + str(page), "tools/list", **params))
                            listed = await receive(child)
                            assert listed["id"] == "list-" + str(page)
                            schemas.extend(listed["result"]["tools"])
                            cursor = listed["result"].get("nextCursor")
                            if cursor is None:
                                break
                        assert cursor is None, "catalog cursor traversal saturated"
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
                            for name, arguments in (("health_status", {}),
                                                    ("browser_fill", {"selector": "#synthetic", "value": "callback"})):
                                await send(child, _health_frame(era, f"callback-{name}", "tools/call", name=name,
                                                               arguments=arguments, _meta={"fixture.callback": True}))
                                callback = await receive(child)
                                assert callback["method"] == "roots/list"
                                roots = [{"uri": "file:///fixture", "name": name}]
                                await send(child, {"jsonrpc": "2.0", "id": callback["id"], "result": {"roots": roots}})
                                reply = await receive(child)
                                assert reply["id"] == f"callback-{name}"
                                assert reply["result"]["structuredContent"]["fixture_roots"] == [name]
                        child.stdin.close()
                        assert await asyncio.wait_for(child.wait(), 30) == 0
                    finally:
                        if child is not None and child.returncode is None:
                            child.terminate()
                            await child.wait()
                receipts = [json.loads(line) for line in Path(env["LOCAL_HEALTH_TEST_REPORT"]).read_text().splitlines()]
                source = next(r for r in receipts if r["event"] == "source")
                assert source["argv"] == [str(ROOT / "scripts/genesis_mcp_server.py"), "--server", "health"]
                bodies = [r for r in receipts if r["event"] == "body"]
                local_ids = ["local-original"]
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
                        assert len(forwarded) == 1 and forwarded[0]["body"] == initialize
                        assert forwarded[0]["protocol"] == LEGACY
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
    (Path(backend_env["GENESIS_HOME"]) / "status.json").write_text(json.dumps({"queue_depths": {"fixture": 7}}))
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
            if child is not None and child.returncode is None:
                child.terminate()
                await child.wait()
            await _finish_health_backend(backend, shared_install)


@pytest.mark.parametrize("service", ["health"])
@pytest.mark.parametrize("backend_mode,era", [("older", LEGACY), ("other-catalog", MODERN), ("slow-probe", MODERN)])
async def test_fresh_health_client_keeps_ordinary_startup_on_incompatible_backend(
    tmp_path, service, backend_mode, era, shared_install,
):
    injection = _health_injection(tmp_path)
    backend_env = _health_frontend_environment(shared_install, tmp_path / "backend", injection, role="backend", mixed=False)
    backend_env["LOCAL_HEALTH_TEST_BACKEND"] = backend_mode
    directory = tmp_path / "client"
    env = _health_frontend_environment(shared_install, directory, injection, role="mixed", mixed=True)
    with (tmp_path / "backend.stderr").open("w") as backend_errors, (directory / "stderr.log").open("w") as errors:
        backend = await _health_backend(shared_install, backend_errors, backend_env)
        child = None
        try:
            child = await asyncio.create_subprocess_exec(
                sys.executable, str(ROOT / "scripts/genesis_mcp_server.py"), "--server", "health",
                cwd="/", env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=errors,
            )
            if era == LEGACY:
                await send(child, {"jsonrpc": "2.0", "id": "init", "method": "initialize", "params": {
                    "protocolVersion": LEGACY, "capabilities": {}, "clientInfo": {"name": "fixture", "version": "1"},
                }})
                assert "result" in await receive(child, timeout=120)
                await send(child, {"jsonrpc": "2.0", "method": "notifications/initialized"})
            await send(child, _health_frame(era, 3, "tools/call", name="health_status", arguments={}))
            reply = await receive(child, timeout=120)
            assert reply["id"] == 3 and json.loads(reply["result"]["content"][0]["text"])["queues"] == {"fixture": 9}
            child.stdin.close()
            assert await asyncio.wait_for(child.wait(), 30) == 0
            client_rows = [json.loads(line) for line in Path(env["LOCAL_HEALTH_TEST_REPORT"]).read_text().splitlines()]
            assert [row["method"] for row in client_rows if row["event"] == "http-request"] == ["HEAD"]
            assert [row["id"] for row in client_rows if row["event"] == "body"] == [3]
            backend_rows = Path(backend_env["LOCAL_HEALTH_TEST_REPORT"]).read_text().splitlines()
            assert all(json.loads(line)["event"] != "body" for line in backend_rows)
        finally:
            if child is not None and child.returncode is None:
                child.terminate()
                await child.wait()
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
            for sequence, mode in enumerate(("current", "older", "other-catalog", "current")):
                directory = tmp_path / f"backend-{sequence}"
                install = SimpleNamespace(**(vars(shared_install) | {"events": directory / "events.jsonl"}))
                backend_env = _health_frontend_environment(install, directory, injection, role="backend", mixed=False)
                backend_env["LOCAL_HEALTH_TEST_BACKEND"] = mode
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
                    finally:
                        await _finish_health_backend(backend, install)
            child.stdin.close()
            assert await asyncio.wait_for(child.wait(), 30) == 0
        finally:
            if child is not None and child.returncode is None:
                child.terminate()
                await child.wait()
