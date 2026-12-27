"""Caller-file semantics through actual wrappers, stdio and shared HTTP."""

from tests.shared_mcp_qualification import QUALIFIED_TEST_STACK as QUALIFIED_TEST_STACK

# isort: split
import asyncio
import hashlib
import json
import sys
from pathlib import Path

import httpx
import pytest

from genesis.knowledge.file_sources import check_file_origin
from genesis.knowledge.manifest import ManifestManager
from genesis.knowledge.reconcile_source import reconcile_file_origin
from tests.test_mcp.test_shared_cli_startup_contract import shared_install as shared_install
from tests.test_mcp.test_shared_forwarder import frame, receive, send, stop_child
from tests.test_mcp.test_shared_http_runtime import unpack


@pytest.mark.parametrize("service", ["memory"])
@pytest.mark.parametrize("era", ["2026-07-28", "2025-06-18"])
async def test_actual_ingestion_keeps_caller_file_and_source_identity(tmp_path, era, shared_install):
    install = shared_install
    caller, server = tmp_path / "caller", tmp_path / "server"
    scenarios = [(tool, argument, cached) for tool, argument in [
        ("knowledge_ingest_source", "source"), ("knowledge_ingest_batch", "directory"),
    ] for cached in [False, True]]
    manifest = ManifestManager(root=tmp_path / "manifest")
    for index, (_, _, cached) in enumerate(scenarios):
        identity = f"case-{index}/note.txt"
        for folder, text in [(caller, "CALLER fixture"), (server, "SERVER collision")]:
            (folder / f"case-{index}").mkdir(parents=True)
            (folder / identity).write_text(text)
        if cached:
            check_file_origin(manifest, identity, (caller / identity).resolve(), reserve=True)
            extracted = manifest.save_extracted_text(identity, "CALLER fixture", "text")
            manifest.add_source(identity, source_type="text", extracted_path=extracted,
                                unit_ids=[f"prior-unit-{index}"],
                                content_hash=hashlib.sha256(b"CALLER fixture").hexdigest()[:32])
    legacy_source = "retired.txt"
    legacy_file = caller / legacy_source
    legacy_file.write_text("kept legacy fixture")
    legacy_path = manifest.save_extracted_text(legacy_source, "kept legacy fixture", "text")
    manifest.add_source(legacy_source, source_type="text", extracted_path=legacy_path,
                        unit_ids=["legacy-unit"], content_hash=hashlib.sha256(b"kept legacy fixture").hexdigest()[:32])
    staging = tmp_path / "pageindex-tmp"
    env = dict(install.env, GENESIS_CC_SESSION="1", GENESIS_SESSION_ORIGIN="external_untrusted",
               GENESIS_BIG_TMP=str(staging))
    inside_pdf = Path(env["HOME"]) / "inside.pdf"
    inside_pdf.write_text("CALLER inside PDF fixture")
    (caller / "linked.pdf").symlink_to(inside_pdf)
    (caller / "outside.pdf").write_text("CALLER outside PDF fixture")
    (server / "linked.pdf").write_text("SERVER PDF collision")
    headers = {"Authorization": "Bearer " + "f" * 43,
               "X-Genesis-Caller": json.dumps({"dispatched": True, "supervised": False,
                                              "origin": "external_untrusted"})}
    backend = frontend = None
    mismatches, receipts = [], []
    with (tmp_path / "backend.stderr").open("wb") as backend_error, \
            (tmp_path / "frontend.stderr").open("wb") as frontend_error:
        try:
            backend = await asyncio.create_subprocess_exec(
                sys.executable, str(Path(__file__).with_name("shared_paths_backend.py")),
                str(tmp_path), str(install.port), cwd=server, env=env,
                stdout=asyncio.subprocess.DEVNULL, stderr=backend_error,
            )
            # Bound the complete readiness operation rather than each HTTP read.
            async with httpx.AsyncClient(trust_env=False, headers=headers, timeout=None) as control, asyncio.timeout(120):  # noqa: S113
                while True:
                    assert backend.returncode is None
                    try:
                        if (await control.get(f"http://127.0.0.1:{install.port}/status")).status_code == 200:
                            break
                    except httpx.ConnectError:
                        pass
                    await asyncio.sleep(.02)
            frontend = await asyncio.create_subprocess_exec(
                sys.executable, str(Path(__file__).with_name("shared_forwarder_child.py")),
                "memory", str(install.port), cwd=caller, env=env,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=frontend_error,
            )
            if era == "2025-06-18":
                await send(frontend, {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
                    "protocolVersion": era, "capabilities": {}, "clientInfo": {"name": "fixture", "version": "1"}}})
                assert (await receive(frontend))["result"]["protocolVersion"] == era
                await send(frontend, {"jsonrpc": "2.0", "method": "notifications/initialized"})
            for index, (tool, argument, cached) in enumerate(scenarios):
                identity = f"case-{index}/note.txt"
                event_path = tmp_path / "path-events.jsonl"
                previous = len(event_path.read_text().splitlines()) if event_path.exists() else 0
                request = frame(19 + index, "tools/call", name=tool, arguments={
                    argument: identity if argument == "source" else f"case-{index}", "project_type": "synthetic"})
                if era == "2025-06-18":
                    request["params"].pop("_meta")
                await send(frontend, request)
                reply = await receive(frontend)
                assert type(reply["id"]) is int and reply["id"] == 19 + index
                assert not reply["result"].get("isError"), reply
                payload = reply["result"]["structuredContent"]
                row = payload if argument == "source" else payload["results"][0]
                events = [json.loads(line) for line in event_path.read_text().splitlines()[previous:]]
                distilled = [item for item in events if item["event"] == "distill"]
                expected = [] if cached else [{"event": "distill", "text": "CALLER fixture", "source": identity}]
                retained = ManifestManager(root=tmp_path / "manifest").get_units_for_source(identity)
                expected_units = [f"prior-unit-{index}"]
                matches = (row["source"] == identity and distilled == expected
                           and (not cached or (row["source_type"] == "cached"
                                and row["quality_flags"] == ["duplicate_source"]
                                and retained == expected_units
                                and (argument != "source" or row["unit_ids"] == expected_units))))
                receipt = {"tool": tool, "cached": cached, "row": row,
                           "distilled": distilled, "retained_units": retained, "matches": matches}
                receipts.append(receipt)
                if not matches:
                    mismatches.append(receipt)
            (tmp_path / "path-receipts.json").write_text(json.dumps(receipts, indent=2))
            actual_sources = {item["source"] for item in ManifestManager(root=tmp_path / "manifest").list_sources()}
            assert actual_sources == {f"case-{index}/note.txt" for index in range(4)} | {legacy_source}
            events = tmp_path / "path-events.jsonl"
            previous = len(events.read_text().splitlines())
            request = frame("legacy-owner", "tools/call", name="knowledge_ingest_source",
                            arguments={"source": legacy_source, "project_type": "synthetic"})
            if era == "2025-06-18":
                request["params"].pop("_meta")
            await send(frontend, request)
            reply = await receive(frontend)
            result = reply["result"]["structuredContent"]
            assert reply["id"] == "legacy-owner" and "file origin" in result["error"], reply
            assert result["unit_ids"] == [] and legacy_path.read_text() == "kept legacy fixture"
            assert [json.loads(line)["event"] for line in events.read_text().splitlines()[previous:]] == [
                "orchestrator",
            ]
            assert reconcile_file_origin(manifest, legacy_source, legacy_file, apply=True)["status"] == "reconciled"
            previous += 1
            request["id"] = "reconciled-owner"
            await send(frontend, request)
            reply = await receive(frontend)
            result = reply["result"]["structuredContent"]
            assert reply["id"] == "reconciled-owner" and result["error"] is None, reply
            assert result["source_type"] == "cached" and result["unit_ids"] == ["legacy-unit"]
            assert [json.loads(line)["event"] for line in events.read_text().splitlines()[previous:]] == [
                "orchestrator",
            ]
            # Exercise the public metadata seam on the actual backend. No
            # malformed/misbound hint may reach its orchestrator constructor.
            actual_path = str(caller / "case-0/note.txt")
            control_path = caller / "direct-control.txt"
            control_path.write_text("CALLER direct control")
            valid = {"argument": "source", "original": "case-0/note.txt", "actual": actual_path}
            url_identity = {**valid, "original": "https://example.org/synthetic"}
            hints = [None, {}, {**valid, "extra": True}, {**valid, "argument": "directory"},
                     {**valid, "original": 3}, {**valid, "actual": "/different.txt"},
                     url_identity]
            refused = []
            async with httpx.AsyncClient(trust_env=False, headers={
                **headers, "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": "2026-07-28", "mcp-method": "tools/call",
                "mcp-name": "knowledge_ingest_source",
            }) as control:
                for endpoint in ("/mcp", "/mcp/v1"):
                    request = frame("direct-control", "tools/call", name="knowledge_ingest_source",
                                    arguments={"source": str(control_path), "project_type": "synthetic"})
                    url = f"http://127.0.0.1:{install.port}" + endpoint
                    reply = unpack(await control.post(url, json=request))
                    assert reply["id"] == "direct-control" and not reply["result"].get("isError"), reply
                    assert reply["result"]["structuredContent"]["source"] == str(control_path)
                    before = events.read_text()
                    for hint in hints + ([valid] if endpoint == "/mcp" else []):
                        request = frame("bad-hint", "tools/call", name="knowledge_ingest_source",
                                        arguments={"source": actual_path, "project_type": "synthetic"})
                        request["params"]["_meta"]["genesis/callerPath"] = hint
                        response = await control.post(url, json=request)
                        reply = unpack(response)
                        assert reply["id"] == "bad-hint" and reply["result"]["isError"], reply
                        expected_error = "Invalid caller file identity metadata"
                        if endpoint == "/mcp/v1" and hint is url_identity:
                            expected_error = "URL identity cannot replace a file source"
                        assert expected_error in reply["result"]["content"][0]["text"]
                        assert events.read_text() == before
                        refused.append({"endpoint": endpoint, "status": response.status_code, "reply": reply})
                    request = frame("old-relative", "tools/call", name="knowledge_ingest_source",
                                    arguments={"source": "case-0/note.txt", "project_type": "synthetic"})
                    reply = unpack(await control.post(url, json=request))
                    assert reply["id"] == "old-relative" and reply["result"]["isError"], reply
                    assert "absolute path or updated forwarder" in reply["result"]["content"][0]["text"]
                    assert events.read_text() == before
            request = frame("native-conflict", "tools/call", name="knowledge_ingest_source",
                            arguments={"source": "case-0/note.txt", "project_type": "synthetic"})
            request["params"]["_meta"] = {"genesis/callerPath": valid}
            if era == "2026-07-28":
                request["params"]["_meta"].update({
                    "io.modelcontextprotocol/protocolVersion": era,
                    "io.modelcontextprotocol/clientCapabilities": {},
                })
            await send(frontend, request)
            reply = await receive(frontend)
            assert reply["id"] == "native-conflict" and reply["error"]["code"] == -32600
            assert reply["error"]["message"] == "Caller file metadata is reserved for the forwarder"
            assert events.read_text() == before
            # Absence of the OPTIONAL hint remains valid on an absolute call,
            # after the malformed requests and frontend refusal.
            request = frame("unhinted", "tools/call", name="knowledge_ingest_source",
                            arguments={"source": actual_path, "project_type": "synthetic"})
            if era == "2025-06-18":
                request["params"].pop("_meta")
            await send(frontend, request)
            reply = await receive(frontend)
            assert not reply["result"].get("isError"), reply
            assert reply["result"]["structuredContent"]["source"] == actual_path
            assert json.loads(events.read_text().splitlines()[-1]) == {
                "event": "distill", "text": "CALLER fixture", "source": actual_path}
            for source, indexed in (("linked.pdf", True), ("outside.pdf", False)):
                request = frame(source, "tools/call", name="knowledge_ingest_source",
                                arguments={"source": source, "project_type": "synthetic"})
                if era == "2025-06-18":
                    request["params"].pop("_meta")
                await send(frontend, request)
                reply = await receive(frontend)
                assert reply["id"] == source and not reply["result"].get("isError"), reply
                result = reply["result"]["structuredContent"]
                assert result["source"] == source and result["error"] is None
                assert "tree_index_failed" not in result["quality_flags"]
                expected_id = "pi-fixture" if indexed else None
                assert result.get("tree_index_doc_id") == expected_id
                assert ManifestManager(root=tmp_path / "manifest").get_tree_index_doc_id(source) == expected_id
            uploads = [event for line in events.read_text().splitlines()
                       if (event := json.loads(line))["event"] == "pageindex-submit"]
            (upload,) = uploads
            staged = Path(upload["path"])
            assert staged.is_relative_to(staging) and staged.name == "linked.pdf"
            assert upload["text"] == "CALLER inside PDF fixture"
            assert not staged.parent.exists()
            (tmp_path / "path-refusals.json").write_text(json.dumps(refused, indent=2))
            frontend.stdin.close()
            assert await asyncio.wait_for(frontend.wait(), 30) == 0
        finally:
            await asyncio.gather(stop_child(frontend), stop_child(backend))
    assert not mismatches, ("CALLER_PATH_SEMANTICS", mismatches)
