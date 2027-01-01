"""One owned Claude SDK session for an approved continuous Ego window."""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
from collections.abc import Awaitable, Callable
from pathlib import Path
from tempfile import TemporaryDirectory

from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient

from genesis.cc.checkout_lock import checkout_admission
from genesis.cc.child_env import NO_FUTURE_TURNS, without_single_turn
from genesis.cc.invoker import (
    CCInvoker,
    _settings_env_pins,
    cost_is_cumulative_for,
    flush_session_failure_counts,
)
from genesis.cc.session_manager import SessionManager
from genesis.cc.types import CCInvocation, SessionType, clamp_effort, model_supports_effort
from genesis.cc.window_process import (
    WindowProcess,
    acknowledge_window_process,
    kill_window_group,
    prepare_window_launcher,
    wait_for_window_process,
)
from genesis.cc.window_stream import WindowStream
from genesis.observability.session_context import session_scope
from genesis.util.proc_kill import DEFAULT_REAP_TIMEOUT_S, ProcessCleanupUncertain

# Local launcher handshake only. The approved window bounds the provider turn.
_LAUNCH_RECEIPT_TIMEOUT_S = 30


def window_options(
    invoker: CCInvoker,
    invocation: CCInvocation,
    *,
    launcher: Path,
    env: dict[str, str],
    settings_pins: dict[str, str],
) -> ClaudeAgentOptions:
    if (
        invocation.resume_session_id is not None or invocation.peer_segment is not None
        or invocation.bare or not invocation.strict_mcp_config or invocation.model_id_override
    ):
        raise ValueError("window requires a fresh native Claude session with strict MCP")
    prompt, append = invoker._invocation_system_prompt(invocation)
    if append or prompt is None:
        system_prompt = {"type": "preset", "preset": "claude_code"}
        if prompt:
            system_prompt["append"] = prompt
    else:
        system_prompt = prompt
    extra_args = {}
    if invocation.skip_permissions:
        extra_args["dangerously-skip-permissions"] = None
    if invocation.safe_mode:
        extra_args["safe-mode"] = None
    if invocation.no_session_persistence:
        extra_args["no-session-persistence"] = None

    effort = None
    if model_supports_effort(invocation.model):
        effort = str(clamp_effort(invocation.model, invocation.effort))
    return ClaudeAgentOptions(
        cli_path=launcher,
        system_prompt=system_prompt,
        settings=invoker._invocation_settings(invocation, settings_pins),
        setting_sources=None,
        cwd=invocation.working_dir or invoker._working_dir,
        strict_mcp_config=True,
        mcp_servers=invocation.mcp_config or '{"mcpServers":{}}',
        tools=[] if invocation.disable_tools else None,
        allowed_tools=list(invocation.allowed_tools or ()),
        disallowed_tools=list(dict.fromkeys([*(invocation.disallowed_tools or ()), *NO_FUTURE_TURNS])),
        model=str(invocation.model),
        effort=effort,
        extra_args=extra_args,
        include_partial_messages=True,
        include_hook_events=True,
        max_buffer_size=10 * 1024 * 1024,
        env={**env, "CLAUDE_CODE_EMIT_SESSION_STATE_EVENTS": "1"},
    )


class WindowSession:
    """Start once, publish one launch identity, and own cleanup."""

    def __init__(self, invoker: CCInvoker, invocation: CCInvocation, *, client_factory=ClaudeSDKClient):
        self._invoker = invoker
        self._invocation = invocation
        self._client_factory = client_factory
        self._client = None
        self._started = False
        self._directory = None
        self._process = None
        self._read_task = None
        self._start_task = None
        self._close_task = None
        self._manager = None
        self.session_row_id: str | None = None

    async def start(
        self, *, scratch: Path, manager: SessionManager, source_tag: str,
        on_process: Callable[[str, WindowProcess], Awaitable[bool]],
        close_on_start_failure: bool = True,
    ) -> WindowStream:
        if self._started or self._close_task is not None:
            raise RuntimeError("a window session cannot be started twice")
        self._started = True
        if source_tag not in ("user_ego_cycle", "genesis_ego_cycle"):
            raise ValueError("a continuous window must have an Ego background source tag")
        self._manager = manager
        self._start_task = asyncio.create_task(self._register_and_start(
            scratch, manager, source_tag, on_process,
        ))
        try:
            return await self._start_task
        except BaseException:
            if close_on_start_failure:
                await self.close(reason="start_failed", failed=True)
            raise

    async def _register_and_start(
        self, scratch: Path, manager: SessionManager, source_tag: str,
        on_process: Callable[[str, WindowProcess], Awaitable[bool]],
    ) -> WindowStream:
        inv = self._invocation
        register = asyncio.create_task(manager.create_background(
            session_type=SessionType.BACKGROUND_TASK, model=inv.model,
            effort=inv.effort, source_tag=source_tag,
        ))
        interrupted = False
        while not register.done():
            try:
                await asyncio.shield(register)
            except asyncio.CancelledError:
                interrupted = True
        self.session_row_id = register.result()["id"]
        if interrupted:
            raise asyncio.CancelledError
        with session_scope(self.session_row_id):
            return await self._start(scratch, source_tag, on_process)

    async def _start(
        self, scratch: Path, source_tag: str,
        on_process: Callable[[str, WindowProcess], Awaitable[bool]],
    ) -> WindowStream:
        async with checkout_admission():
            cumulative_cost = await self._connect(scratch, source_tag, on_process)
        stream = WindowStream(self._client, cumulative_cost=cumulative_cost)
        self._read_task = asyncio.create_task(stream.read(), name="ego-window-read")
        return stream

    async def _connect(
        self, scratch: Path, source_tag: str,
        on_process: Callable[[str, WindowProcess], Awaitable[bool]],
    ) -> bool:
        inv = self._invocation
        invoker = self._invoker
        # This session reads every turn (cc/window_stream.py), so it keeps
        # background tasks in both modes of the headless_background lever:
        # the one-turn assignments come off the pins before the allowlist check,
        # so the settings file it verifies is the one launched (#5948, D5).
        pins = without_single_turn(await asyncio.to_thread(_settings_env_pins, tuple(inv.bash_allowlist)))
        await invoker.verify_allowlist_enforceable(inv, settings_pins=pins)
        env = await invoker._apply_login_fallback(invoker._build_env(inv), inv)
        env = without_single_turn(invoker._launch_env({**env, "GENESIS_EGO_SOURCE": source_tag}, inv))
        claude = shutil.which(invoker._claude_path, path=env.get("PATH"))
        if claude is None:
            raise FileNotFoundError("the selected Claude Code binary is unavailable")
        version = await invoker._cc_version(inv, binary_path=claude)
        if version is None:
            raise RuntimeError("Claude Code version is required for window usage accounting")
        scope = await invoker._launch_args(inv, [], env)
        self._directory = TemporaryDirectory(prefix="ego-window-", dir=scratch)
        directory = Path(self._directory.name)
        launcher, launch_env = prepare_window_launcher(directory, claude=claude, env=env, scope=scope)
        options = window_options(invoker, inv, launcher=launcher, env=launch_env, settings_pins=pins)
        self._client = self._client_factory(options)
        connect = asyncio.create_task(self._client.connect())
        try:
            async with asyncio.timeout(_LAUNCH_RECEIPT_TIMEOUT_S):
                self._process = await wait_for_window_process(directory, connect)
                if not await on_process(self.session_row_id, self._process):
                    raise RuntimeError("window launch receipt was refused")
                acknowledge_window_process(directory)
            await connect
        finally:
            if not connect.done():
                connect.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await connect
        return cost_is_cumulative_for(version)

    async def set_model(self, model: str) -> None:
        if self._client is None:
            raise RuntimeError("window is closed")
        await self._client.set_model(model)

    async def close(self, *, reason: str = "owner_stopped", failed: bool = False) -> None:
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close(reason, failed))
        cancelled = False
        try:
            while not self._close_task.done():
                try:
                    await asyncio.shield(self._close_task)
                except asyncio.CancelledError:
                    cancelled = True
                except Exception:
                    break  # the close failed: re-raised by result() below
            self._close_task.result()
        finally:
            # The window's session ends here, however the close went: declare
            # any CC failure count it still owes (#5141). Idempotent, and
            # observability only: it must not mask the close's own outcome.
            with contextlib.suppress(Exception):
                await flush_session_failure_counts(self.session_row_id)
        if cancelled:
            raise asyncio.CancelledError

    async def _close(self, reason: str, failed: bool) -> None:
        if self._start_task is not None and not self._start_task.done():
            self._start_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._start_task
        try:
            if self._process is not None:
                kill_window_group(self._process)
        finally:
            if self._directory is not None:
                self._directory.cleanup()
                self._directory = None
            if self._read_task is not None:
                self._read_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._read_task
                self._read_task = None
            if self._client is not None:
                await self._client.disconnect()
                self._client = None
        if self._process is not None:
            await _confirm_group_gone(self._process)
            self._process = None
        if self._manager is not None and self.session_row_id is not None:
            if failed:
                await self._manager.fail(self.session_row_id, reason=reason)
            else:
                await self._manager.complete(self.session_row_id, outcome_reason=reason)


async def _confirm_group_gone(process: WindowProcess) -> None:
    try:
        async with asyncio.timeout(DEFAULT_REAP_TIMEOUT_S):
            while True:
                try:
                    os.killpg(process.pid, 0)
                except ProcessLookupError:
                    return
                await asyncio.sleep(0.05)
    except (TimeoutError, OSError) as exc:
        raise ProcessCleanupUncertain(
            "Claude window process group exit is unconfirmed", process=process,
        ) from exc
