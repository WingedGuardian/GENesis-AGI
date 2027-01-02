"""Exercise the actual SDK transport with a disposable stream-json child."""

import asyncio
import json
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import aiosqlite
import pytest

from genesis.cc.child_env import NO_FUTURE_TURNS, SINGLE_TURN_ENV
from genesis.cc.invoker import CCInvoker, _launch_pins, cc_span_settings_path
from genesis.cc.session_manager import SessionManager
from genesis.cc.types import CCInvocation, CCModel
from genesis.cc.window_session import WindowSession
from genesis.db.schema import create_all_tables

_CHILD = """
import json
import os
import sys

def emit(value):
    print(json.dumps(value), flush=True)

if sys.argv[1:] in (["-v"], ["--version"]):
    print("2.1.299 (Claude Code)")
    raise SystemExit

if os.environ.get("STUB_LAUNCH_FILE"):
    with open(os.environ["STUB_LAUNCH_FILE"], "w") as out:
        json.dump({"argv": sys.argv, "env": dict(os.environ)}, out)
assert "--strict-mcp-config" in sys.argv
assert json.loads(sys.argv[sys.argv.index("--mcp-config") + 1]) == {"mcpServers": {}}
assert not any(arg.startswith("--setting-sources") for arg in sys.argv)
assert "--safe-mode" in sys.argv
assert os.environ["GENESIS_CC_SESSION"] == "1"
assert os.environ["GENESIS_EGO_SOURCE"] == "user_ego_cycle"
assert os.environ["CLAUDE_CODE_EMIT_SESSION_STATE_EVENTS"] == "1"
assert not os.environ.get("GH_TOKEN")
turn = 0
model = "haiku"
for line in sys.stdin:
    request = json.loads(line)
    if request["type"] == "control_request":
        if request["request"].get("subtype") == "set_model":
            model = request["request"]["model"]
        emit({"type": "control_response", "response": {"subtype": "success",
            "request_id": request["request_id"], "response": {}}})
    elif request["type"] == "user":
        turn += 1
        emit({"type": "system", "subtype": "init", "session_id": "fixture"})
        emit({"type": "system", "subtype": "session_state_changed", "state": "running"})
        emit({"type": "assistant", "message": {"model": model, "content": [{"type": "text", "text": "fixture"}]}})
        emit({"type": "result", "subtype": "success", "duration_ms": 1,
            "duration_api_ms": 1, "is_error": False, "num_turns": 1, "session_id": "fixture",
            "result": str(turn), "total_cost_usd": turn * 0.25})
        emit({"type": "system", "subtype": "session_state_changed", "state": "idle"})
"""


@pytest.fixture
def stub_invoker(tmp_path, monkeypatch):
    executable = tmp_path / "stub-claude"
    executable.write_text(f"#!{sys.executable}\n{_CHILD}")
    executable.chmod(0o700)
    invoker = CCInvoker(claude_path=str(executable), working_dir=str(tmp_path))
    monkeypatch.setattr(invoker, "_launch_args", AsyncMock(return_value=[]))
    monkeypatch.setattr(invoker, "_apply_login_fallback", AsyncMock(side_effect=lambda env, _: env))
    return invoker


@pytest.mark.real_killpg
@pytest.mark.parametrize("approve_launch", [True, False])
async def test_sdk_launch_acknowledgement_scope_and_cleanup(tmp_path, stub_invoker, approve_launch):
    async with aiosqlite.connect(":memory:") as db:
        db.row_factory = aiosqlite.Row
        await create_all_tables(db)
        driver = WindowSession(stub_invoker, CCInvocation(
            prompt="", model=CCModel.HAIKU, safe_mode=True, disable_tools=True,
            system_prompt="fixture", append_system_prompt=True,
        ))
        calls = []

        async def bind(row_id, process):
            calls.append((row_id, process.pid))
            assert Path(f"/proc/{process.pid}/stat").is_file()
            return approve_launch

        async def start():
            return await driver.start(
                scratch=tmp_path, manager=SessionManager(db=db), source_tag="user_ego_cycle",
                on_process=bind,
            )

        async with asyncio.timeout(10):
            if approve_launch:
                stream = await start()
                try:
                    await stream.send("first", wake_kind="initial")
                    first = await stream.receive()
                    await driver.set_model("sonnet")
                    await stream.send("second", wake_kind="timer")
                    second = await stream.receive()
                    assert (first.result.result, second.result.result) == ("1", "2")
                    assert (first.assistant_model, second.assistant_model) == ("haiku", "sonnet")
                    assert first.usage.cost_usd == second.usage.cost_usd == 0.25
                    assert stream.session_id == "fixture"
                finally:
                    await driver.close()
            else:
                with pytest.raises(RuntimeError, match="launch receipt was refused"):
                    await start()
            with pytest.raises(RuntimeError, match="cannot be started twice"):
                await start()

        [(row_id, pid)] = calls
        with pytest.raises(ProcessLookupError):
            os.killpg(pid, 0)
        [row] = await (await db.execute("SELECT id, source_tag, status FROM cc_sessions")).fetchall()
        assert tuple(row) == (row_id, "user_ego_cycle", "completed" if approve_launch else "failed")
        assert not list(tmp_path.glob("ego-window-*"))


@pytest.mark.parametrize("mode", ["prevent", "allow"])
async def test_the_window_keeps_background_tasks_and_denies_future_turn_tools(
    tmp_path, stub_invoker, monkeypatch, mode
):
    """#5948 A6: the window reads every turn, so in each mode of the lever its
    launch env and its settings pins carry none of the one-turn names; it still
    denies the six future-turn tools itself; and the settings file the allowlist
    check is given is the one it launches with (deny: the fork entry alone, AM-7)."""
    launch_file = tmp_path / "launch.json"
    monkeypatch.setenv("STUB_LAUNCH_FILE", str(launch_file))
    monkeypatch.setenv("GENESIS_HEADLESS_BACKGROUND", mode)
    for name in SINGLE_TURN_ENV:
        monkeypatch.delenv(name, raising=False)
    checked: list[dict[str, str]] = []
    verify = stub_invoker.verify_allowlist_enforceable

    async def recording_verify(inv, *, settings_pins=None):
        checked.append(dict(settings_pins))
        return await verify(inv, settings_pins=settings_pins)

    monkeypatch.setattr(stub_invoker, "verify_allowlist_enforceable", recording_verify)
    inv = CCInvocation(prompt="", model=CCModel.HAIKU, safe_mode=True, disable_tools=True,
                       system_prompt="fixture", append_system_prompt=True)
    async with aiosqlite.connect(":memory:") as db:
        db.row_factory = aiosqlite.Row
        await create_all_tables(db)
        driver = WindowSession(stub_invoker, inv)

        async def bind(row_id, process):
            return True

        async with asyncio.timeout(10):
            await driver.start(scratch=tmp_path, manager=SessionManager(db=db),
                               source_tag="user_ego_cycle", on_process=bind)
            await driver.close()

    launch = json.loads(launch_file.read_text())
    argv, env = launch["argv"], launch["env"]
    assert not set(SINGLE_TURN_ENV) & set(env), env
    [pins] = checked
    assert not set(SINGLE_TURN_ENV) & set(pins), pins
    denied = argv[argv.index("--disallowedTools") + 1].split(",")
    assert set(NO_FUTURE_TURNS) <= set(denied), denied
    settings = argv[argv.index("--settings") + 1]
    assert settings == cc_span_settings_path(_launch_pins(inv, pins))
    assert json.loads(Path(settings).read_text())["permissions"] == {"deny": ["Agent(fork)"]}


async def test_close_during_registration_records_and_closes_the_row(tmp_path, stub_invoker):
    async with aiosqlite.connect(":memory:") as db:
        db.row_factory = aiosqlite.Row
        await create_all_tables(db)
        manager = SessionManager(db=db)
        register = manager.create_background
        registered = asyncio.Event()
        release = asyncio.Event()

        async def delayed_register(**kwargs):
            row = await register(**kwargs)
            registered.set()
            await release.wait()
            return row

        manager.create_background = delayed_register
        bind = AsyncMock()
        driver = WindowSession(stub_invoker, CCInvocation(prompt="", model=CCModel.HAIKU))
        async with asyncio.timeout(10):
            start = asyncio.create_task(driver.start(
                scratch=tmp_path, manager=manager, source_tag="user_ego_cycle", on_process=bind,
            ))
            await registered.wait()
            close = asyncio.create_task(driver.close())
            while not driver._start_task.cancelling():
                await asyncio.sleep(0)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await start
            await close

        bind.assert_not_awaited()
        [row] = await (await db.execute("SELECT id, status FROM cc_sessions")).fetchall()
        assert tuple(row) == (driver.session_row_id, "completed")
        assert not list(tmp_path.glob("ego-window-*"))


@pytest.mark.real_killpg
async def test_close_during_launch_acknowledgement_reaps_the_group(tmp_path, stub_invoker):
    async with aiosqlite.connect(":memory:") as db:
        db.row_factory = aiosqlite.Row
        await create_all_tables(db)
        driver = WindowSession(stub_invoker, CCInvocation(prompt="", model=CCModel.HAIKU))
        received = asyncio.Future()

        async def bind(row_id, process):
            received.set_result(process)
            await asyncio.Future()  # The database write is still in progress.

        async with asyncio.timeout(15):
            start = asyncio.create_task(driver.start(
                scratch=tmp_path, manager=SessionManager(db=db),
                source_tag="user_ego_cycle", on_process=bind,
            ))
            process = await received
            await driver.close()
            with pytest.raises(asyncio.CancelledError):
                await start

        with pytest.raises(ProcessLookupError):
            os.killpg(process.pid, 0)
        assert not list(tmp_path.glob("ego-window-*"))
