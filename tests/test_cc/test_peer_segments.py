"""Peer execution opts in to containment without changing legacy invocation."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import secrets
import subprocess
import sys
import threading
import time
from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock

import pytest

from genesis.cc import invoker as invoker_module
from genesis.cc import peer_segment
from genesis.cc.exceptions import CCProcessError
from genesis.cc.invoker import CCInvoker
from genesis.cc.peer_segment import PeerSegment
from genesis.cc.types import CCInvocation, CCOutput
from genesis.observability import spans


@pytest.fixture
def peer_invocation(tmp_path):
    config = tmp_path / "facade.json"
    config.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "genesis_peer": {
                        "command": sys.executable,
                        "args": [
                            "-P",
                            "-m",
                            "genesis.peers.facade",
                            "--lease-file",
                            str(tmp_path / "lease.json"),
                        ],
                    }
                }
            }
        )
    )
    config.chmod(0o600)
    return CCInvocation(
        prompt="external request",
        system_prompt="Explicit Genesis identity and authorized context.",
        working_dir=str(tmp_path),
        mcp_config=str(config),
        origin="external_untrusted",
        peer_segment=PeerSegment(
            segment_id="a" * 32,
            deadline_at=time.time() + 60,
            tools=("mcp__genesis_peer__perform",),
        ),
    )


def test_peer_arguments_exclude_ambient_customizations(peer_invocation, monkeypatch):
    # A peer launch must never prepare the owner dispatch-hook settings file.
    def forbidden(*args, **kwargs):
        raise AssertionError("owner settings builder reached from peer invocation")

    monkeypatch.setattr("genesis.cc.invoker.cc_span_settings_path", forbidden)
    args = CCInvoker(claude_path="/fixture/claude")._build_args(peer_invocation)
    for flag in ("--tools", "--setting-sources"):
        assert args[args.index(flag) + 1] == ""
    assert args[args.index("--permission-mode") + 1] == "dontAsk"
    assert args[args.index("--allowedTools") + 1] == "mcp__genesis_peer__perform"
    assert "--strict-mcp-config" in args
    assert "--disable-slash-commands" in args
    assert "--no-chrome" in args
    assert "--no-session-persistence" in args
    assert "--dangerously-skip-permissions" not in args


@pytest.mark.parametrize(
    "changes",
    [
        {"skip_permissions": True},
        {"resume_session_id": "owner-session"},
        {"strict_mcp_config": False},
        {"bare": True},
        {"safe_mode": True},
        {"supervised": True},
        {"origin": None},
        {"mcp_config": None},
        {"system_prompt": None},
        {"working_dir": None},
        {"allowed_tools": ["Bash"]},
        {"disallowed_tools": ["mcp__genesis_peer__perform"]},
        {"append_system_prompt": True},
        {"bash_allowlist": ("gh",)},
        {"skill_tags": ["owner-skill"]},
        {"env_overrides": {"CLAUDE_CODE_SIMPLE": "1"}},
        {"output_format": "stream-json"},
        {"output_format": "text"},
    ],
)
def test_peer_rejects_unsafe_invocation_overrides(peer_invocation, changes):
    with pytest.raises(ValueError):
        replace(peer_invocation, **changes)


@pytest.mark.parametrize(
    "case",
    [
        "extra_server",
        "command",
        "env",
        "relative_lease",
        "no_safe_path",
        "public",
        "symlink",
        "oversize",
        "fifo",
    ],
)
def test_launch_rejects_nonfacade_configuration(peer_invocation, tmp_path, case):
    path = tmp_path / "facade.json"
    config = json.loads(path.read_text())
    server = config["mcpServers"]["genesis_peer"]
    if case == "extra_server":
        config["mcpServers"]["owner"] = {"command": "owner"}
    elif case == "command":
        server["command"] = "/bin/sh"
    elif case == "env":
        server["env"] = {"GH_TOKEN": ""}
    elif case == "relative_lease":
        server["args"][-1] = "lease.json"
    elif case == "no_safe_path":
        # The pre-fix shape: without -P, `python -m` imports from the peer cwd.
        server["args"].remove("-P")
    if case == "public":
        path.chmod(0o644)
    elif case == "symlink":
        target = tmp_path / "target.json"
        path.rename(target)
        path.symlink_to(target)
    elif case == "fifo":
        path.unlink()
        os.mkfifo(path, 0o600)
    else:
        path.write_text(" " * 4097 if case == "oversize" else json.dumps(config))
    with pytest.raises(ValueError, match="facade-only configuration"):
        CCInvoker(claude_path="/fixture/claude")._build_args(peer_invocation)


def test_documented_facade_configuration_is_the_validated_shape(peer_invocation, tmp_path):
    # The reference doc is what an owner copies; it must launch with -P and pass.
    from pathlib import Path

    doc = Path(__file__).parents[2] / "docs" / "reference" / "peer-execution.md"
    line = next(
        text for text in doc.read_text().splitlines() if text.startswith('{"mcpServers"')
    )
    rendered = line.replace("<sys.executable>", sys.executable).replace(
        "<absolute lease path>", str(tmp_path / "lease.json")
    )
    assert json.loads(rendered)["mcpServers"]["genesis_peer"]["args"][0] == "-P"
    path = tmp_path / "facade.json"
    path.write_text(rendered)
    peer_invocation.peer_segment.validate_facade_config(str(path))


def test_facade_safe_path_flag_ignores_planted_package(tmp_path):
    # Behavioural proof of the flag the validator pins: from a cwd holding a
    # planted `genesis` package, -P imports the installed one instead.
    planted = tmp_path / "genesis"
    planted.mkdir()
    (planted / "__init__.py").write_text("raise SystemExit('planted package imported')\n")
    probe = "import genesis, sys; sys.stdout.write(genesis.__file__)"
    unsafe = subprocess.run(
        [sys.executable, "-c", probe], cwd=tmp_path, capture_output=True, text=True,
        env={"PATH": os.environ.get("PATH", "")}, timeout=60,
    )
    assert unsafe.returncode != 0 and "planted" in unsafe.stderr
    safe = subprocess.run(
        [sys.executable, "-P", "-c", probe], cwd=tmp_path, capture_output=True, text=True,
        env={"PATH": os.environ.get("PATH", "")}, timeout=60,
    )
    assert safe.returncode == 0
    assert not safe.stdout.startswith(str(tmp_path))


@pytest.mark.parametrize("tool", ["Bash", "mcp__genesis_peer__*", "mcp__owner__read", ""])
def test_peer_tool_names_are_exact_facade_rules(tool):
    with pytest.raises(ValueError):
        PeerSegment(segment_id="a" * 32, deadline_at=time.time() + 60, tools=(tool,))


def test_peer_scope_has_named_lifetime_and_parent(peer_invocation):
    args = peer_invocation.peer_segment.scope_args(("IOWeight=100",))
    assert args[:5] == ["systemd-run", "--user", "--scope", "--collect", "--quiet"]
    assert "--unit=genesis-peer-" + "a" * 32 + ".scope" in args
    for property_value in (
        "IOWeight=100",
        "BindsTo=genesis-server.service",
        "After=genesis-server.service",
        "KillMode=control-group",
        "SendSIGKILL=yes",
        "TimeoutStopSec=10s",
    ):
        assert property_value in args
    runtime = next(value for value in args if value.startswith("RuntimeMaxSec="))
    assert 0 < float(runtime.split("=", 1)[1][:-1]) <= 60
    assert args[-1] == "--"


def test_expired_segment_never_spawns():
    peer = PeerSegment(
        segment_id="a" * 32, deadline_at=time.time() - 1, tools=("mcp__genesis_peer__perform",)
    )
    with pytest.raises(ValueError, match="expired"):
        peer.scope_args(())


def test_peer_environment_preserves_provider_auth_without_owner_authority(
    peer_invocation, monkeypatch
):
    for name in ("GENESIS_MCP_HTTP_TOKEN", "GENESIS_DESK_TOKEN", "GITHUB_TOKEN", "GH_TOKEN"):
        monkeypatch.setenv(name, secrets.token_urlsafe(32))
    monkeypatch.setenv("ANTHROPIC_API_KEY", secrets.token_urlsafe(32))
    monkeypatch.setenv("GENESIS_SESSION_ID", "owner-session")
    monkeypatch.setenv("GENESIS_SESSION_SUPERVISED", "1")
    monkeypatch.setenv("BASH_ENV", "/fixture/shell-startup")
    env = CCInvoker(claude_path="/fixture/claude")._build_env(peer_invocation)
    assert "ANTHROPIC_API_KEY" in env
    assert env.get("HOME") == os.environ.get("HOME")
    assert env.get("GENESIS_SESSION_ORIGIN") == "external_untrusted"
    assert not {
        "GENESIS_MCP_HTTP_TOKEN",
        "GENESIS_DESK_TOKEN",
        "GENESIS_SESSION_ID",
        "GENESIS_SESSION_SUPERVISED",
        "BASH_ENV",
    }.intersection(env)
    assert all(env[name] == "" for name in invoker_module._GH_CREDENTIAL_ENV)
    CCInvoker._launch_env(env, peer_invocation)


@pytest.mark.parametrize("mode", ["prevent", "allow"])
def test_a_contained_peer_gets_one_turn_through_its_launch_env(peer_invocation, monkeypatch, mode):
    """#5948 A4: a contained peer carries no --settings and no --disallowedTools
    (its tools are its facade), and gets the one-turn assignments in prevent
    through _launch_env, the step that pins its env."""
    from genesis.cc.child_env import SINGLE_TURN_ENV

    monkeypatch.setenv("GENESIS_HEADLESS_BACKGROUND", mode)
    invoker = CCInvoker(claude_path="/fixture/claude")
    args = invoker._build_args(peer_invocation)
    assert "--settings" not in args and "--disallowedTools" not in args
    env = CCInvoker._launch_env(invoker._build_env(peer_invocation), peer_invocation)
    one_turn = {k: env.get(k) for k in SINGLE_TURN_ENV}
    assert one_turn == (SINGLE_TURN_ENV if mode == "prevent" else dict.fromkeys(SINGLE_TURN_ENV))


@pytest.mark.parametrize("populated", ["0", "1"])
def test_scope_drain_checks_descendants_not_launcher_pid(
    peer_invocation, tmp_path, monkeypatch, populated
):
    peer = peer_invocation.peer_segment
    root = tmp_path / "cgroup"
    group = root / peer.unit_name
    group.mkdir(parents=True)
    (root / "cgroup.controllers").write_text("memory\n")
    (group / "cgroup.events").write_text(f"populated {populated}\nfrozen 0\n")
    monkeypatch.setattr(peer_segment, "_CGROUP_ROOT", root)
    calls = []

    def systemctl(args, **kwargs):
        calls.append(args)
        if "show" in args:
            return subprocess.CompletedProcess(
                args,
                0,
                f"LoadState=loaded\nActiveState=failed\nControlGroup=/{peer.unit_name}\n",
                "",
            )
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr(peer_segment.subprocess, "run", systemctl)
    if populated == "0":
        peer._stop_scope()
    else:
        with pytest.raises(RuntimeError, match="drain was not confirmed"):
            peer._stop_scope()
    assert os.path.isabs(calls[-1][0]) and os.path.basename(calls[-1][0]) == "systemctl"
    assert calls[-1][1:] == ["--user", "stop", peer.unit_name]


def test_failed_manager_query_is_not_an_empty_scope(peer_invocation, monkeypatch):
    monkeypatch.setattr(
        peer_segment.subprocess,
        "run",
        lambda args, **kwargs: subprocess.CompletedProcess(args, 1, "", "bus unavailable"),
    )
    with pytest.raises(RuntimeError, match="state could not be confirmed"):
        peer_invocation.peer_segment._stop_scope()


_BUS = ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")


def test_a_server_without_bus_variables_still_reaches_the_user_manager(
    peer_invocation, monkeypatch
):
    """A server started without the user-bus variables gives a contained launch
    and its scope queries the per-uid defaults systemctl_env() supplies, so
    systemd-run --user can start the scope and cleanup can confirm it."""
    for name in _BUS:
        monkeypatch.delenv(name, raising=False)
    uid = os.getuid()
    expected = {
        "XDG_RUNTIME_DIR": f"/run/user/{uid}",
        "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{uid}/bus",
    }
    env = peer_invocation.peer_segment.environment(peer_invocation)
    assert {name: env.get(name) for name in _BUS} == expected
    seen = []

    def systemctl(args, **kwargs):
        seen.append(kwargs.get("env") or {})
        return subprocess.CompletedProcess(args, 1, "", "")

    monkeypatch.setattr(peer_segment.subprocess, "run", systemctl)
    with pytest.raises(RuntimeError, match="state could not be confirmed"):
        peer_invocation.peer_segment._show_scope()
    assert {name: seen[-1].get(name) for name in _BUS} == expected


def test_inherited_bus_variables_are_kept(peer_invocation, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/fixture-runtime")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/fixture-runtime/bus")
    env = peer_invocation.peer_segment.environment(peer_invocation)
    assert env["XDG_RUNTIME_DIR"] == "/run/fixture-runtime"
    assert env["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/run/fixture-runtime/bus"


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("outcome", ["success", "error", "cancel"])
async def test_public_run_always_drains_peer_scope(
    peer_invocation, monkeypatch, streaming, outcome
):
    monkeypatch.setattr(invoker_module.roster, "apply_active", lambda inv: (inv, ""))
    monkeypatch.setattr(invoker_module, "inflight", lambda *args: contextlib.nullcontext())
    invoker = CCInvoker(claude_path="/fixture/claude")
    error = {
        "success": None,
        "error": RuntimeError("fixture failure"),
        "cancel": asyncio.CancelledError(),
    }[outcome]
    traced = AsyncMock(return_value="complete", side_effect=error)
    monkeypatch.setattr(invoker, "_run_streaming_traced" if streaming else "_run_traced", traced)
    drained = AsyncMock()
    monkeypatch.setattr(PeerSegment, "stop_and_drain", drained)
    call = invoker.run_streaming if streaming else invoker.run
    if error is None:
        assert await call(peer_invocation) == "complete"
    else:
        with pytest.raises(type(error)):
            await call(peer_invocation)
    drained.assert_awaited_once()


@pytest.mark.parametrize("streaming", [False, True])
async def test_private_spawn_callback_error_is_not_logged(
    peer_invocation, monkeypatch, caplog, streaming
):
    monkeypatch.setattr(PeerSegment, "launch_args", lambda self, args, env, cwd, props: self.scope_args(props) + args)
    async def fail_callback(pid):
        raise RuntimeError("private callback prose")

    invocation = replace(peer_invocation, on_spawn=fail_callback)
    invoker = CCInvoker(claude_path="/fixture/claude")
    monkeypatch.setattr(invoker_module.roster, "apply_active", lambda inv: (inv, ""))
    monkeypatch.setattr(invoker_module, "inflight", lambda *args: contextlib.nullcontext())
    monkeypatch.setattr(invoker_module, "set_oom_score_adj", lambda *args: None)
    monkeypatch.setattr(invoker, "_network_preflight", AsyncMock())
    monkeypatch.setattr(invoker, "verify_allowlist_enforceable", AsyncMock())
    monkeypatch.setattr(invoker, "_build_env", lambda inv: {})
    monkeypatch.setattr(invoker, "_apply_login_fallback", AsyncMock(side_effect=lambda env, inv: env))
    monkeypatch.setattr(invoker, "_launch_env", lambda env, inv: env)
    monkeypatch.setattr(invoker, "_with_cost_semantics", AsyncMock(side_effect=lambda output, *args: output))
    monkeypatch.setattr(PeerSegment, "stop_and_drain", AsyncMock())
    result = json.dumps({"type": "result", "subtype": "success", "is_error": False,
                         "result": "complete", "session_id": "fixture", "usage": {}}).encode()
    monkeypatch.setattr(invoker_module, "process_group_alive", lambda proc: False)
    monkeypatch.setattr(invoker_module, "kill_process_group", lambda proc: None)
    monkeypatch.setattr(invoker_module, "confirm_process_exit", AsyncMock())
    proc = MagicMock(pid=42000, returncode=0)
    proc.communicate = AsyncMock(return_value=(result, b""))
    proc.wait = AsyncMock(return_value=0)
    proc.stdin.drain = AsyncMock()
    proc.stdout = asyncio.StreamReader()
    proc.stdout.feed_data(result + b"\n")
    proc.stdout.feed_eof()
    proc.stderr = asyncio.StreamReader()
    proc.stderr.feed_eof()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))
    call = invoker.run_streaming if streaming else invoker.run
    output = await call(invocation)
    assert output.text == "complete"
    warnings = [record for record in caplog.records if "on_spawn callback failed" in record.message]
    assert warnings == []  # Shared private scope suppresses callback diagnostics.
    assert "private callback prose" not in caplog.text


@pytest.mark.parametrize("first_streaming", [False, True])
@pytest.mark.parametrize("second_streaming", [False, True])
@pytest.mark.parametrize("other_loop", [False, True])
async def test_duplicate_invocation_never_drains_owner(
    peer_invocation, monkeypatch, first_streaming, second_streaming, other_loop
):
    monkeypatch.setattr(invoker_module.roster, "apply_active", lambda inv: (inv, ""))
    monkeypatch.setattr(invoker_module, "inflight", lambda *args: contextlib.nullcontext())
    first = CCInvoker(claude_path="/fixture/claude")
    second = CCInvoker(claude_path="/fixture/claude")
    entered, finish_body, draining, finish_drain = (asyncio.Event() for _ in range(4))

    async def traced(*args):
        entered.set()
        await finish_body.wait()
        return "complete"

    async def drain():
        draining.set()
        await finish_drain.wait()

    for invoker in (first, second):
        monkeypatch.setattr(invoker, "_run_traced", traced)
        monkeypatch.setattr(invoker, "_run_streaming_traced", traced)
    drained = AsyncMock(side_effect=drain)
    monkeypatch.setattr(PeerSegment, "stop_and_drain", drained)
    first_call = first.run_streaming if first_streaming else first.run
    second_call = second.run_streaming if second_streaming else second.run

    async def reject_duplicate():
        with pytest.raises(RuntimeError, match="already active"):
            if other_loop:
                await asyncio.to_thread(lambda: asyncio.run(second_call(peer_invocation)))
            else:
                await second_call(peer_invocation)

    task = asyncio.create_task(first_call(peer_invocation))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        await reject_duplicate()
        assert not task.done()
        drained.assert_not_awaited()
        finish_body.set()
        await asyncio.wait_for(draining.wait(), 5)
        await reject_duplicate()
        assert drained.await_count == 1
        finish_drain.set()
        assert await asyncio.wait_for(task, 5) == "complete"
        assert await second_call(peer_invocation) == "complete"
        assert drained.await_count == 2
    finally:
        finish_body.set()
        finish_drain.set()
        await asyncio.wait_for(task, 5)


@pytest.mark.parametrize("cleanup_error", [RuntimeError, asyncio.CancelledError])
async def test_unknown_drain_retains_invocation_claim(peer_invocation, monkeypatch, cleanup_error):
    monkeypatch.setattr(invoker_module.roster, "apply_active", lambda inv: (inv, ""))
    monkeypatch.setattr(invoker_module, "inflight", lambda *args: contextlib.nullcontext())
    invoker = CCInvoker(claude_path="/fixture/claude")
    traced = AsyncMock(return_value="complete")
    monkeypatch.setattr(invoker, "_run_traced", traced)
    drained = AsyncMock(side_effect=cleanup_error())
    monkeypatch.setattr(PeerSegment, "stop_and_drain", drained)
    try:
        from genesis.util.proc_kill import ProcessCleanupUncertain

        with pytest.raises(ProcessCleanupUncertain):
            await invoker.run(peer_invocation)
        with pytest.raises(RuntimeError, match="awaiting reconciliation"):
            await invoker.run(peer_invocation)
        traced.assert_awaited_once()
        drained.assert_awaited_once()
    finally:
        # The fixture deliberately leaves an unknown drain; retire only its
        # synthetic claim so other tests can reuse their fixture identifier.
        with peer_segment._INVOCATION_LOCK:
            peer_segment._INVOCATION_UNITS.discard(peer_invocation.peer_segment.unit_name)


async def test_repeated_cancellation_waits_for_process_drain(peer_invocation, monkeypatch):
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    drained = threading.Event()

    def stop_scope(self):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5), "fixture never released cleanup"
        drained.set()

    monkeypatch.setattr(PeerSegment, "_stop_scope", stop_scope)
    task = asyncio.create_task(peer_invocation.peer_segment.stop_and_drain())
    try:
        await asyncio.wait_for(started.wait(), 5)
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        assert drained.is_set()
    finally:
        release.set()


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("outcome", ["exception", "error_result"])
@pytest.mark.parametrize("failing_sink", ["none", "writer", "bus"])
async def test_peer_errors_are_redacted_from_child_and_parent_spans(
    peer_invocation, monkeypatch, caplog, streaming, outcome, failing_sink
):
    records = []

    class Writer:
        def record(self, span):
            records.append(span)
            if failing_sink == "writer":
                raise RuntimeError("synthetic writer failure")

    class Bus:
        async def emit(self, *args, **kwargs):
            raise RuntimeError("synthetic bus failure")

    import logging

    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(
        invoker_module, "_runtime_event_bus", lambda: Bus() if failing_sink == "bus" else None
    )

    monkeypatch.setattr(spans, "_writer", Writer())
    monkeypatch.setattr(spans, "_enabled", True)
    monkeypatch.setattr(invoker_module.roster, "apply_active", lambda inv: (inv, ""))
    monkeypatch.setattr(invoker_module, "inflight", lambda *args: contextlib.nullcontext())
    monkeypatch.setattr(PeerSegment, "stop_and_drain", AsyncMock())
    invoker = CCInvoker(claude_path="/fixture/claude")
    monkeypatch.setattr(invoker, "_network_preflight", AsyncMock())
    private = "synthetic private error content"
    inner = (
        AsyncMock(side_effect=CCProcessError(private))
        if outcome == "exception"
        else AsyncMock(
            return_value=CCOutput(
                text="",
                session_id="fixture",
                model_used="fixture",
                cost_usd=0,
                input_tokens=0,
                output_tokens=0,
                duration_ms=0,
                exit_code=0,
                is_error=True,
                error_message=private,
            )
        )
    )
    monkeypatch.setattr(invoker, "_run_streaming_inner" if streaming else "_run_inner", inner)
    call = invoker.run_streaming if streaming else invoker.run
    if outcome == "exception":
        with pytest.raises(CCProcessError), spans.start_span("parent"):
            await call(peer_invocation)
    else:
        with spans.start_span("parent"):
            await call(peer_invocation)
    assert len(records) == 2
    assert all(private not in (record.status_message or "") for record in records)
    assert next(r for r in records if r.name == "cc.session").status == "error"
    assert private not in caplog.text


@pytest.mark.parametrize(
    ("load", "active", "empty"),
    [
        ("loaded", "inactive", True),
        ("loaded", "failed", True),
        ("not-found", "inactive", True),
        ("loaded", "active", False),
        ("error", "inactive", False),
        ("not-found", "active", False),
    ],
)
def test_empty_scope_requires_confirmed_terminal_manager_state(
    peer_invocation, tmp_path, monkeypatch, load, active, empty
):
    (tmp_path / "cgroup.controllers").write_text("memory\n")
    monkeypatch.setattr(peer_segment, "_CGROUP_ROOT", tmp_path)
    monkeypatch.setattr(
        peer_segment.subprocess,
        "run",
        lambda args, **kwargs: subprocess.CompletedProcess(
            args, 0, f"LoadState={load}\nActiveState={active}\nControlGroup=\n", ""
        ),
    )
    if empty:
        peer_invocation.peer_segment._stop_scope()
    else:
        with pytest.raises(RuntimeError, match="control group could not be confirmed"):
            peer_invocation.peer_segment._stop_scope()


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("outcome", ["success", "error", "cancel_wait"])
async def test_peer_launch_waits_for_checkout_and_releases_before_drain(
    peer_invocation, monkeypatch, tmp_path, streaming, outcome
):
    import fcntl

    from genesis.cc import checkout_lock

    path = tmp_path / "checkout.lock"
    monkeypatch.setattr(checkout_lock, "checkout_lock_path", lambda: path)
    monkeypatch.setattr(checkout_lock, "_POLL_S", 0.01)
    waiting = asyncio.Event()
    original_admit = invoker_module.admit_launch

    async def admit():
        waiting.set()
        return await original_admit()

    monkeypatch.setattr(invoker_module, "admit_launch", admit)
    reads = []
    monkeypatch.setattr(
        invoker_module.roster, "apply_active", lambda inv: (reads.append(inv) or inv, "")
    )
    invoker = CCInvoker(claude_path="/fixture/claude")

    async def traced(*args):
        probe = os.open(path, os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(probe)
        if outcome == "error":
            raise RuntimeError("fixture launch failure")
        return "complete"

    monkeypatch.setattr(invoker, "_run_streaming_traced" if streaming else "_run_traced", traced)
    drains = []

    async def drain(self):
        probe = os.open(path, os.O_RDWR)
        try:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            drains.append(self.unit_name)
        finally:
            os.close(probe)

    monkeypatch.setattr(PeerSegment, "stop_and_drain", drain)
    exclusive = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(exclusive, fcntl.LOCK_EX)
    call = invoker.run_streaming if streaming else invoker.run
    task = asyncio.create_task(call(peer_invocation))
    try:
        await asyncio.wait_for(waiting.wait(), 1)
        await asyncio.sleep(0.05)
        assert not reads and not task.done()
        with pytest.raises(RuntimeError, match="already active"):
            await call(peer_invocation)
        assert not drains
        if outcome == "cancel_wait":
            task.cancel()
        fcntl.flock(exclusive, fcntl.LOCK_UN)
        if outcome == "success":
            assert await task == "complete"
        else:
            error = asyncio.CancelledError if outcome == "cancel_wait" else RuntimeError
            with pytest.raises(error):
                await task
        assert len(reads) == (0 if outcome == "cancel_wait" else 1)
        assert drains == [peer_invocation.peer_segment.unit_name]
    finally:
        os.close(exclusive)
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


def _stream_without_result(invoker, monkeypatch, returncode, text="partial"):
    # These fixtures exercise result handling, not executable lookup.
    monkeypatch.setattr(PeerSegment, "launch_args", lambda self, args, env, cwd, props: self.scope_args(props) + args)
    monkeypatch.setattr(invoker_module.roster, "apply_active", lambda inv: (inv, ""))
    monkeypatch.setattr(invoker_module, "inflight", lambda *args: contextlib.nullcontext())
    monkeypatch.setattr(invoker_module, "set_oom_score_adj", lambda *args: None)
    monkeypatch.setattr(invoker_module, "process_group_alive", lambda proc: False)
    monkeypatch.setattr(invoker_module, "kill_process_group", lambda proc: None)
    monkeypatch.setattr(invoker_module, "confirm_process_exit", AsyncMock())
    monkeypatch.setattr(invoker, "_network_preflight", AsyncMock())
    monkeypatch.setattr(invoker, "verify_allowlist_enforceable", AsyncMock())
    monkeypatch.setattr(invoker, "_build_env", lambda inv: {})
    monkeypatch.setattr(invoker, "_apply_login_fallback", AsyncMock(side_effect=lambda env, inv: env))
    monkeypatch.setattr(invoker, "_launch_env", lambda env, inv: env)
    monkeypatch.setattr(invoker, "_with_cost_semantics", AsyncMock(side_effect=lambda output, *args: output))
    monkeypatch.setattr(PeerSegment, "stop_and_drain", AsyncMock())
    monkeypatch.setattr(
        invoker_module,
        "_settings_env_pins",
        lambda *args: {},
    )
    partial = json.dumps(
        {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}
    ).encode()
    proc = MagicMock(pid=42001, returncode=returncode)
    proc.wait = AsyncMock(return_value=returncode)
    proc.stdin.drain = AsyncMock()
    proc.stdout = asyncio.StreamReader()
    proc.stdout.feed_data(partial + b"\n")
    proc.stdout.feed_eof()
    proc.stderr = asyncio.StreamReader()
    proc.stderr.feed_eof()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))


@pytest.mark.parametrize("returncode", [1, -9, -15, None])
async def test_killed_peer_stream_without_result_is_an_error(
    peer_invocation, monkeypatch, returncode
):
    # Deadline expiry inside the scope, or systemd-run refusing/terminating it,
    # ends the stream with no result event. That is a failed segment, never an
    # empty success a caller testing `not output.is_error` would record.
    invoker = CCInvoker(claude_path="/fixture/claude")
    _stream_without_result(invoker, monkeypatch, returncode)
    with pytest.raises(CCProcessError):
        await invoker.run_streaming(peer_invocation)


async def test_peer_text_cannot_mark_the_owner_cli_limited(peer_invocation, monkeypatch):
    # The collected text is peer-steered. Writing a quota phrase and then
    # stalling past the deadline must yield a plain process error, never a
    # rate-limit/quota classification or an owner status change.
    invoker = CCInvoker(claude_path="/fixture/claude")
    _stream_without_result(invoker, monkeypatch, -9, text="usage limit reached")
    notify = AsyncMock()
    monkeypatch.setattr(invoker, "_on_cc_status_change", notify)
    with pytest.raises(CCProcessError) as exc:
        await invoker.run_streaming(peer_invocation)
    assert type(exc.value) is CCProcessError
    notify.assert_not_awaited()


async def test_clean_peer_stream_without_result_keeps_collected_text(
    peer_invocation, monkeypatch
):
    invoker = CCInvoker(claude_path="/fixture/claude")
    _stream_without_result(invoker, monkeypatch, 0)
    output = await invoker.run_streaming(peer_invocation)
    assert not output.is_error
    assert output.text == "partial"
    assert output.exit_code == 0


async def test_owner_stream_without_result_is_unchanged_by_peer_exit_rule(monkeypatch, tmp_path):
    # Scope pin: the nonzero-exit rule is peer-only. An owner stream keeps the
    # established fallback (collected text, reported exit code).
    invoker = CCInvoker(claude_path="/fixture/claude")
    _stream_without_result(invoker, monkeypatch, -9)
    output = await invoker.run_streaming(CCInvocation(prompt="owner", working_dir=str(tmp_path)))
    assert not output.is_error
    assert output.text == "partial"
    assert output.exit_code == -9


def _stream_peer_events(invoker, monkeypatch, events, returncode=0):
    # Same launch-mechanics monkeypatches as _stream_without_result, but feeds
    # an arbitrary event stream (e.g. a rate_limit_event) instead of a single
    # partial-text line with no result.
    monkeypatch.setattr(PeerSegment, "launch_args", lambda self, args, env, cwd, props: self.scope_args(props) + args)
    monkeypatch.setattr(invoker_module.roster, "apply_active", lambda inv: (inv, ""))
    monkeypatch.setattr(invoker_module, "inflight", lambda *args: contextlib.nullcontext())
    monkeypatch.setattr(invoker_module, "set_oom_score_adj", lambda *args: None)
    monkeypatch.setattr(invoker_module, "process_group_alive", lambda proc: False)
    monkeypatch.setattr(invoker_module, "kill_process_group", lambda proc: None)
    monkeypatch.setattr(invoker_module, "confirm_process_exit", AsyncMock())
    monkeypatch.setattr(invoker, "_network_preflight", AsyncMock())
    monkeypatch.setattr(invoker, "verify_allowlist_enforceable", AsyncMock())
    monkeypatch.setattr(invoker, "_build_env", lambda inv: {})
    monkeypatch.setattr(invoker, "_apply_login_fallback", AsyncMock(side_effect=lambda env, inv: env))
    monkeypatch.setattr(invoker, "_launch_env", lambda env, inv: env)
    monkeypatch.setattr(invoker, "_with_cost_semantics", AsyncMock(side_effect=lambda output, *args: output))
    monkeypatch.setattr(PeerSegment, "stop_and_drain", AsyncMock())
    monkeypatch.setattr(invoker_module, "_settings_env_pins", lambda *args: {})
    data = b"\n".join(json.dumps(event).encode() for event in events) + b"\n"
    proc = MagicMock(pid=42002, returncode=returncode)
    proc.wait = AsyncMock(return_value=returncode)
    proc.stdin.drain = AsyncMock()
    proc.stdout = asyncio.StreamReader()
    proc.stdout.feed_data(data)
    proc.stdout.feed_eof()
    proc.stderr = asyncio.StreamReader()
    proc.stderr.feed_eof()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))


async def test_peer_success_cannot_clear_the_owner_cli_limited_state(
    peer_invocation, monkeypatch
):
    # A returncode-0 peer stream with no result event is the success path
    # that reuses collected text (test_clean_peer_stream_without_result_keeps_
    # collected_text). If the owner's CLI is currently marked limited, that
    # unrelated peer success must never clear it.
    invoker = CCInvoker(claude_path="/fixture/claude")
    _stream_without_result(invoker, monkeypatch, 0)
    invoker._last_was_error = True
    notify = AsyncMock()
    monkeypatch.setattr(invoker, "_on_cc_status_change", notify)
    output = await invoker.run_streaming(peer_invocation)
    assert not output.is_error
    notify.assert_not_awaited()
    assert invoker._last_was_error is True


async def test_peer_rate_limit_event_cannot_mark_the_owner_rate_limited(
    peer_invocation, monkeypatch
):
    # A rate_limit_event is a signal from the PEER's own routed provider
    # (anthropic_base_url), not the owner's Claude account. Neither the
    # with-content nor the empty-response branch may set RATE_LIMITED.
    invoker = CCInvoker(claude_path="/fixture/claude")
    events = [
        {"type": "system", "subtype": "init", "session_id": "s1"},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "peer reply"}]}},
        {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected"}},
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": "peer reply",
            "session_id": "s1",
            "total_cost_usd": 0.0,
            "duration_ms": 10,
            "usage": {"input_tokens": 1, "output_tokens": 1},
            "modelUsage": {},
        },
    ]
    _stream_peer_events(invoker, monkeypatch, events)
    notify = AsyncMock()
    monkeypatch.setattr(invoker, "_on_cc_status_change", notify)
    output = await invoker.run_streaming(peer_invocation)
    assert output.text == "peer reply"
    notify.assert_not_awaited()


async def test_peer_rate_limit_event_with_empty_response_cannot_mark_owner_rate_limited(
    peer_invocation, monkeypatch
):
    from genesis.cc.exceptions import CCRateLimitError

    invoker = CCInvoker(claude_path="/fixture/claude")
    events = [
        {"type": "system", "subtype": "init", "session_id": "s1"},
        {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected"}},
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": "",
            "session_id": "s1",
            "total_cost_usd": 0.0,
            "duration_ms": 10,
            "usage": {"input_tokens": 1, "output_tokens": 0},
            "modelUsage": {},
        },
    ]
    _stream_peer_events(invoker, monkeypatch, events)
    notify = AsyncMock()
    monkeypatch.setattr(invoker, "_on_cc_status_change", notify)
    with pytest.raises(CCRateLimitError):
        await invoker.run_streaming(peer_invocation)
    notify.assert_not_awaited()


async def test_peer_non_streaming_success_cannot_clear_the_owner_cli_limited_state(
    peer_invocation, monkeypatch
):
    # The non-streaming run() path's own recovery block (same class of bug as
    # the streaming sites above): a peer success on its own routed provider
    # must never clear an owner CLI-limited state.
    monkeypatch.setattr(PeerSegment, "launch_args", lambda self, args, env, cwd, props: self.scope_args(props) + args)
    monkeypatch.setattr(invoker_module.roster, "apply_active", lambda inv: (inv, ""))
    monkeypatch.setattr(invoker_module, "inflight", lambda *args: contextlib.nullcontext())
    monkeypatch.setattr(invoker_module, "set_oom_score_adj", lambda *args: None)
    monkeypatch.setattr(invoker_module, "process_group_alive", lambda proc: False)
    monkeypatch.setattr(invoker_module, "kill_process_group", lambda proc: None)
    monkeypatch.setattr(invoker_module, "confirm_process_exit", AsyncMock())
    invoker = CCInvoker(claude_path="/fixture/claude")
    monkeypatch.setattr(invoker, "_network_preflight", AsyncMock())
    monkeypatch.setattr(invoker, "verify_allowlist_enforceable", AsyncMock())
    monkeypatch.setattr(invoker, "_build_env", lambda inv: {})
    monkeypatch.setattr(invoker, "_apply_login_fallback", AsyncMock(side_effect=lambda env, inv: env))
    monkeypatch.setattr(invoker, "_launch_env", lambda env, inv: env)
    monkeypatch.setattr(invoker, "_with_cost_semantics", AsyncMock(side_effect=lambda output, *args: output))
    monkeypatch.setattr(PeerSegment, "stop_and_drain", AsyncMock())
    monkeypatch.setattr(invoker_module, "_settings_env_pins", lambda *args: {})
    invoker._last_was_error = True
    notify = AsyncMock()
    monkeypatch.setattr(invoker, "_on_cc_status_change", notify)

    result_line = json.dumps(
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": "peer reply",
            "session_id": "sess-peer-1",
            "total_cost_usd": 0.0,
            "duration_ms": 10,
            "usage": {"input_tokens": 1, "output_tokens": 1},
            "modelUsage": {},
        }
    )
    proc = MagicMock(pid=42003, returncode=0)
    proc.communicate = AsyncMock(return_value=(result_line.encode(), b""))
    proc.wait = AsyncMock(return_value=0)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))

    output = await invoker.run(peer_invocation)
    assert not output.is_error
    notify.assert_not_awaited()
    assert invoker._last_was_error is True


def test_peer_environment_keeps_tmpdir_with_the_cc_tmpdir(peer_invocation, tmp_path):
    """The CLI's own temp files follow TMPDIR; the peer env sets it with
    CLAUDE_CODE_TMPDIR, as the ordinary path does, instead of falling back to /tmp."""
    invocation = replace(peer_invocation, claude_code_tmpdir=str(tmp_path / "cc-tmp"))
    env = CCInvoker(claude_path="/fixture/claude")._build_env(invocation)
    assert env["TMPDIR"] == env["CLAUDE_CODE_TMPDIR"] == str(tmp_path / "cc-tmp")


def test_scope_state_uses_systemctl_from_absolute_path_entries_only(tmp_path, monkeypatch):
    """A relative PATH entry resolves against the server's cwd; systemctl is taken
    from absolute entries only, as launch_args resolves systemd-run."""
    for where in ("rel/bin", "abs/bin"):
        fake = tmp_path / where / "systemctl"
        fake.parent.mkdir(parents=True)
        fake.write_text("#!/bin/sh\nexit 0\n")
        fake.chmod(0o755)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", os.pathsep.join(["rel/bin", str(tmp_path / "abs" / "bin")]))
    seen = []

    def run(argv, **kwargs):
        seen.append(argv[0])
        return subprocess.CompletedProcess(
            argv, 0, stdout="LoadState=loaded\nActiveState=active\nControlGroup=/x\n"
        )

    monkeypatch.setattr(peer_segment.subprocess, "run", run)
    peer = PeerSegment(
        segment_id="a" * 32, deadline_at=time.time() + 60, tools=("mcp__genesis_peer__perform",)
    )
    peer._show_scope()
    assert seen == [str(tmp_path / "abs" / "bin" / "systemctl")]
    monkeypatch.setenv("PATH", "rel/bin")
    with pytest.raises(RuntimeError, match="could not be confirmed"):
        peer._show_scope()


@pytest.mark.parametrize("missing", ["systemctl", "cgroup v2", "deadline"])
def test_a_host_that_cannot_contain_a_peer_refuses_before_the_claim(
    tmp_path, monkeypatch, missing
):
    """Cleanup cannot tell never-launched from maybe-launched, so a missing
    precondition is refused before the claim exists: nothing is held, and the
    error is a plain refusal, not an unconfirmed drain."""
    from genesis.util.proc_kill import ProcessCleanupUncertain

    root = tmp_path / "cgroup"
    root.mkdir()
    (root / "cgroup.controllers").write_text("memory\n")
    tool = tmp_path / "bin" / "systemctl"
    tool.parent.mkdir()
    tool.write_text("#!/bin/sh\nexit 0\n")
    tool.chmod(0o755)
    monkeypatch.setattr(peer_segment, "_CGROUP_ROOT", root)
    monkeypatch.setenv("PATH", str(tool.parent))
    deadline = time.time() + 60
    if missing == "systemctl":
        monkeypatch.setenv("PATH", "relative/bin")
    elif missing == "cgroup v2":
        (root / "cgroup.controllers").unlink()
    else:
        deadline = time.time() - 1
    peer = PeerSegment(
        segment_id="b" * 32, deadline_at=deadline, tools=("mcp__genesis_peer__perform",)
    )
    calls = []
    monkeypatch.setattr(peer_segment.subprocess, "run", lambda *a, **k: calls.append(a))

    async def enter():
        async with peer.invocation():
            raise AssertionError("the body must not run")

    expected = ValueError if missing == "deadline" else CCProcessError
    with pytest.raises(expected) as caught:
        asyncio.run(enter())
    assert not isinstance(caught.value, ProcessCleanupUncertain)
    assert peer.unit_name not in peer_segment._INVOCATION_UNITS
    assert calls == []  # no cleanup query for a claim that never existed
