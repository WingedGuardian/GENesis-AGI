"""Opt-in: the helper-archive job against a real Codex app-server and a loopback model.

A main chat spawns two helpers through the real collaboration tools, the job runs in
``live`` mode against the server's unix socket, and the test checks what Codex then
holds: only the main chat loaded, both helper files under ``archived_sessions/``, and
a follow-up from the main chat reaching a helper with that helper's first task. A
second run of the same shape is the negative control: with the clock at the real
time the helpers are seconds old, and nothing is archived.
"""

import asyncio
import json
import os
import shutil
import socket
import struct
import time
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import aiohttp
import pytest

from genesis.sentinel import codex_helper_archive as cha
from genesis.sentinel import codex_mcp_inventory
from tests.test_hooks.native_codex import routing_provider, unix_app_server

pytestmark = pytest.mark.skipif(
    os.environ.get("GENESIS_CODEX_NATIVE_TESTS") != "1",
    reason="native integration is opt-in",
)

ROOT_TASK = "ROOT TASK: start two helpers."
FIRST = "HELPER TASK: first round, answer done."
SECOND = "HELPER TASK: second round, answer done."
FOLLOW_UP = "FOLLOW UP: ask the first helper again."


def _message(text):
    return {
        "type": "message",
        "id": "msg_fixture",
        "role": "assistant",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }


def _call(name, call_id, arguments):
    return {
        "type": "function_call",
        "id": f"fc_{call_id}",
        "call_id": call_id,
        "namespace": "collaboration",
        "name": name,
        "arguments": json.dumps(arguments),
    }


def decide(body):
    """The main chat spawns h1 and h2 and, on the follow-up, sends h1 a second task; helpers answer."""
    items = body.get("input", [])
    flat = json.dumps(items)
    if "Generate a concise" in flat:
        return _message('{"title":"fixture"}')
    if ROOT_TASK not in flat:
        return _message("helper done")
    called = [item.get("name") for item in items if item.get("type") == "function_call"]
    if FOLLOW_UP in flat:
        if "followup_task" not in called:
            return _call("followup_task", "call_follow", {"target": "h1", "message": SECOND})
        return _message("follow-up sent")
    spawned = called.count("spawn_agent")
    if spawned < 2:
        name = f"h{spawned + 1}"
        return _call(
            "spawn_agent",
            f"call_{name}",
            {"task_name": name, "message": FIRST, "fork_turns": "none"},
        )
    return _message("main done")


def _config(root: Path, url: str) -> dict[str, str]:
    home = root / "codex"
    home.mkdir()
    (root / "workspace").mkdir()
    (home / "config.toml").write_text(f"""
# TEST FIXTURE ONLY: isolated home, loopback model, no tools of its own.
model = "gpt-6.1-sol"
model_provider = "fixture"
approval_policy = "never"
sandbox_mode = "read-only"
[analytics]
enabled = false
[features]
plugins = false
remote_plugin = false
daemon_updates = false
[model_providers.fixture]
name = "fixture"
base_url = {json.dumps(url)}
wire_api = "responses"
requires_openai_auth = false
supports_websockets = false
request_max_retries = 0
stream_max_retries = 0
stream_idle_timeout_ms = 10000
[projects.{json.dumps(str(root / "workspace"))}]
trust_level = "trusted"
""")
    return {"PATH": os.environ["PATH"], "HOME": str(root), "CODEX_HOME": str(home)}


class _Client:
    """A second client on the server's socket: starts the main chat and its turns."""

    def __init__(self, ws):
        self.ws = ws
        self.sequence = 0
        self.notifications: list[dict] = []

    async def request(self, method, params):
        self.sequence += 1
        await self.ws.send_json({"id": self.sequence, "method": method, "params": params})
        while True:
            reply = await asyncio.wait_for(self.ws.receive_json(), 60)
            if reply.get("id") == self.sequence and "method" not in reply:
                assert "error" not in reply, reply
                return reply["result"]
            self.notifications.append(reply)

    async def turn(self, thread_id, text):
        start = len(self.notifications)
        await self.request(
            "turn/start", {"threadId": thread_id, "input": [{"type": "text", "text": text}]}
        )
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            for event in self.notifications[start:]:
                if (
                    event.get("method") == "turn/completed"
                    and event["params"].get("threadId") == thread_id
                ):
                    return event
            self.notifications.append(await asyncio.wait_for(self.ws.receive_json(), 60))
        raise AssertionError("the main chat's turn did not complete")

    async def chats(self):
        ids = (await self.request("thread/loaded/list", {"limit": 64, "cursor": None}))["data"]
        out = {}
        for chat_id in ids:
            thread = (
                await self.request("thread/read", {"threadId": chat_id, "includeTurns": False})
            )["thread"]
            out[chat_id] = thread
        return out


def _peer_identity(sock: Path):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.connect(str(sock))
        pid, _uid, _gid = struct.unpack(
            "3i", probe.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        )
    return codex_mcp_inventory._current_identity(pid)


@pytest.fixture
def app_binary():
    binary = os.environ.get("GENESIS_CODEX_APP_SERVER_BIN") or shutil.which("codex")
    assert binary and Path(binary).is_file(), "opt-in native checks require the codex binary"
    return binary


async def test_live_archive_on_a_real_codex_server(tmp_path, monkeypatch, app_binary):
    root = tmp_path / "native"
    root.mkdir()
    with routing_provider(decide) as (url, requests):
        env = _config(root, url)
        home = Path(env["CODEX_HOME"])
        with unix_app_server(app_binary, root, env) as (_process, sock):
            identity = _peer_identity(sock)
            monkeypatch.setattr(
                codex_mcp_inventory,
                "latest",
                lambda: codex_mcp_inventory.Inventory(
                    datetime.now(UTC).isoformat(),
                    "complete",
                    daemon=identity,
                ),
            )
            monkeypatch.setattr(cha, "_servers", lambda: [(sock, home)])
            monkeypatch.setattr(
                cha, "load_settings", lambda path=None: cha.Settings(cha.MODE_LIVE, 6)
            )
            monkeypatch.setattr(cha, "_STATE", cha._State())
            bus = AsyncMock()
            async with aiohttp.ClientSession(
                connector=aiohttp.UnixConnector(path=str(sock))
            ) as session:
                ws = await session.ws_connect("http://localhost/")
                client = _Client(ws)
                await client.request(
                    "initialize",
                    {
                        "clientInfo": {"name": "genesis_native_fixture", "version": "1"},
                        "capabilities": {"experimentalApi": True},
                    },
                )
                await ws.send_json({"method": "initialized"})
                main = (
                    await client.request(
                        "thread/start",
                        {
                            "cwd": str(root / "workspace"),
                            "modelProvider": "fixture",
                            "allowProviderModelFallback": False,
                        },
                    )
                )["thread"]["id"]
                await client.turn(main, ROOT_TASK)
                deadline = time.monotonic() + 60
                while True:
                    chats = await client.chats()
                    helpers = [c for c in chats.values() if isinstance(c.get("source"), dict)]
                    if len(helpers) == 2 and all(c["status"]["type"] == "idle" for c in helpers):
                        break
                    assert time.monotonic() < deadline, chats
                    await asyncio.sleep(1)
                helper_ids = {c["id"]: c for c in helpers}
                assert all(
                    isinstance(c["updatedAt"], int) and abs(c["updatedAt"] - time.time()) < 120
                    for c in helpers
                ), helpers  # updatedAt is epoch seconds

                # Negative control: at the real time the helpers are seconds old.
                assert await cha.run(bus, None) is None
                assert set(await client.chats()) == {main, *helper_ids}
                assert not any(call.kwargs.get("archived") for call in bus.emit.call_args_list)

                # Seven hours on, both helpers are old by both timestamps.
                assert await cha.run(bus, None, now=lambda: time.time() + 7 * 3600) is None
                assert set(await client.chats()) == {main}
                archived_files = {
                    p.name for p in (home / "archived_sessions").rglob("rollout-*.jsonl")
                }
                assert all(
                    any(chat_id in name for name in archived_files) for chat_id in helper_ids
                )
                event = bus.emit.call_args.kwargs
                assert sorted(event["archived"]) == sorted(helper_ids)
                assert event["server"]["pid"] == identity[1]

                # A follow-up from the main chat still reaches a helper, with its first task.
                before = len(requests)
                await client.turn(main, FOLLOW_UP)
                deadline = time.monotonic() + 60
                while not any(
                    SECOND in json.dumps(body.get("input", []))
                    and ROOT_TASK not in json.dumps(body.get("input", []))
                    for body in requests[before:]
                ):
                    assert time.monotonic() < deadline, "no helper request carried the second task"
                    await asyncio.sleep(1)
                helper_request = next(
                    json.dumps(body.get("input", []))
                    for body in requests[before:]
                    if SECOND in json.dumps(body.get("input", []))
                    and ROOT_TASK not in json.dumps(body.get("input", []))
                )
                assert FIRST in helper_request
                await ws.close()


NESTED_ROOT = "ROOT TASK: start one helper that starts another."
NESTED_FIRST = "HELPER TASK: start your own helper, then answer done."
NESTED_SUB = "SUB TASK: answer done."


def decide_nested(body):
    """The main chat starts h1; h1 starts its own helper s1; s1 answers."""
    items = body.get("input", [])
    flat = json.dumps(items)
    if "Generate a concise" in flat:
        return _message('{"title":"fixture"}')
    called = [item.get("name") for item in items if item.get("type") == "function_call"]
    if NESTED_ROOT in flat:
        if "spawn_agent" not in called:
            return _call(
                "spawn_agent",
                "call_h1",
                {"task_name": "h1", "message": NESTED_FIRST, "fork_turns": "none"},
            )
        return _message("main done")
    if NESTED_FIRST in flat and "spawn_agent" not in called:
        return _call(
            "spawn_agent",
            "call_s1",
            {"task_name": "s1", "message": NESTED_SUB, "fork_turns": "none"},
        )
    return _message("helper done")


async def test_a_helper_and_its_own_helper_on_a_real_codex_server(
    tmp_path, monkeypatch, app_binary
):
    """Codex archives a chat's whole spawn subtree; the job must call only for the leaf, then the parent."""
    root = tmp_path / "nested"
    root.mkdir()
    with routing_provider(decide_nested) as (url, _requests):
        env = _config(root, url)
        home = Path(env["CODEX_HOME"])
        with unix_app_server(app_binary, root, env) as (_process, sock):
            identity = _peer_identity(sock)
            monkeypatch.setattr(
                codex_mcp_inventory,
                "latest",
                lambda: codex_mcp_inventory.Inventory(
                    datetime.now(UTC).isoformat(), "complete", daemon=identity
                ),
            )
            monkeypatch.setattr(cha, "_servers", lambda: [(sock, home)])
            monkeypatch.setattr(
                cha, "load_settings", lambda path=None: cha.Settings(cha.MODE_LIVE, 6)
            )
            monkeypatch.setattr(cha, "_STATE", cha._State())
            bus = AsyncMock()
            later = lambda: time.time() + 7 * 3600  # noqa: E731
            async with aiohttp.ClientSession(
                connector=aiohttp.UnixConnector(path=str(sock))
            ) as session:
                ws = await session.ws_connect("http://localhost/")
                client = _Client(ws)
                await client.request(
                    "initialize",
                    {
                        "clientInfo": {"name": "genesis_native_fixture", "version": "1"},
                        "capabilities": {"experimentalApi": True},
                    },
                )
                await ws.send_json({"method": "initialized"})
                main = (
                    await client.request(
                        "thread/start",
                        {
                            "cwd": str(root / "workspace"),
                            "modelProvider": "fixture",
                            "allowProviderModelFallback": False,
                        },
                    )
                )["thread"]["id"]
                await client.turn(main, NESTED_ROOT)
                deadline = time.monotonic() + 60
                while True:
                    chats = await client.chats()
                    helpers = {
                        c["id"]: c for c in chats.values() if isinstance(c.get("source"), dict)
                    }
                    if len(helpers) == 2 and all(
                        c["status"]["type"] == "idle" for c in helpers.values()
                    ):
                        break
                    assert time.monotonic() < deadline, chats
                    await asyncio.sleep(1)
                [h1] = [c["id"] for c in helpers.values() if c.get("parentThreadId") == main]
                [s1] = [c["id"] for c in helpers.values() if c.get("parentThreadId") == h1]

                assert await cha.run(bus, None, now=later) is None
                assert bus.emit.call_args.kwargs["sent"] == [s1]
                assert set(await client.chats()) == {main, h1}

                assert await cha.run(bus, None, now=later) is None
                assert bus.emit.call_args.kwargs["sent"] == [h1]
                assert set(await client.chats()) == {main}
                archived_files = [
                    p.name for p in (home / "archived_sessions").rglob("rollout-*.jsonl")
                ]
                assert all(any(chat_id in name for name in archived_files) for chat_id in (h1, s1))
                await ws.close()
