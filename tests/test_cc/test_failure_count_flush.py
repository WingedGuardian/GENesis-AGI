"""#5141: a session's owed CC failure counts are flushed when the session ends."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import genesis.cc.invoker as inv_mod
from genesis.cc.exceptions import CCTimeoutError
from genesis.cc.types import CCInvocation
from genesis.observability.events import GenesisEventBus
from genesis.observability.session_context import get_session_id, session_scope, set_session_id

_INV = CCInvocation(prompt="x", caller_tag="ego.cycle")


class _Bus:
    def __init__(self):
        self.emit = AsyncMock()

    def retired(self) -> list[tuple[str | None, int]]:
        return [
            (c.kwargs["session_id"], c.kwargs["coalesced"])
            for c in self.emit.await_args_list
            if c.kwargs.get("retired")
        ]


@pytest.fixture
def bus(monkeypatch):
    fake = _Bus()
    monkeypatch.setattr(inv_mod, "_runtime_event_bus", lambda: fake)
    inv_mod._reset_failure_event_state()
    yield fake
    inv_mod._reset_failure_event_state()


async def _fail_twice() -> None:
    """One emitted failure and one swallowed: the current session owes 1."""
    for _ in range(2):
        await inv_mod._emit_invocation_failed_event(CCTimeoutError("slow"), _INV, streaming=False)


async def test_scope_flushes_the_session_set_inside_it_and_restores_the_caller(bus):
    with session_scope("caller"):
        async with inv_mod.flushing_session_failure_counts():
            set_session_id("cycle-1")
            await _fail_twice()
        assert get_session_id() == "caller"
    assert bus.retired() == [("cycle-1", 1)]


async def test_scope_flushes_when_the_block_raises(bus):
    with pytest.raises(RuntimeError):
        async with inv_mod.flushing_session_failure_counts():
            set_session_id("cycle-1")
            await _fail_twice()
            raise RuntimeError("cycle crashed")
    assert bus.retired() == [("cycle-1", 1)]
    assert get_session_id() is None


async def test_scope_flushes_when_the_block_is_cancelled(bus):
    async def cycle():
        async with inv_mod.flushing_session_failure_counts():
            set_session_id("cycle-1")
            await _fail_twice()
            await asyncio.Event().wait()

    task = asyncio.create_task(cycle())
    while not inv_mod._failure_event_state:
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert bus.retired() == [("cycle-1", 1)]


async def test_scope_never_flushes_an_enclosing_owners_session(bus):
    """A block that sets no session of its own (it runs inside its caller's)
    ends nothing: the enclosing owner flushes its own session later."""
    with session_scope("outer"):
        async with inv_mod.flushing_session_failure_counts():
            await _fail_twice()
        assert bus.retired() == []
        assert {k[3] for k in inv_mod._failure_event_state} == {"outer"}


async def test_an_ego_cycle_that_raises_still_flushes(bus):
    """The maintainer's ask on #5141: the ego cycle sets its session with
    set_session_id and had no end to hook. run_unified_cycle gives it one, so a
    cycle that raises still reports what its session owes."""
    from genesis.ego.session import EgoSession

    async def inner(signals, **kwargs):
        set_session_id("ego-session-1")
        await _fail_twice()
        raise RuntimeError("cycle crashed after the failures")

    ego = SimpleNamespace(_run_unified_cycle_inner=inner)
    with session_scope("cadence"), pytest.raises(RuntimeError):
        await EgoSession.run_unified_cycle(ego, [])
    assert bus.retired() == [("ego-session-1", 1)]


async def test_an_ego_cycle_that_completes_flushes_and_restores(bus):
    from genesis.ego.session import EgoSession

    async def inner(signals, **kwargs):
        set_session_id("ego-session-2")
        await _fail_twice()
        return None

    ego = SimpleNamespace(_run_unified_cycle_inner=inner)
    with session_scope("cadence"):
        assert await EgoSession.run_unified_cycle(ego, []) is None
        assert get_session_id() == "cadence"
    assert bus.retired() == [("ego-session-2", 1)]


async def test_shutdown_flushes_every_owed_count_before_the_bus_stops(monkeypatch):
    """The maintainer's ask on #5141: runtime shutdown declares everything still
    owed (sessions that never ended, unscoped callers, open windows), on the
    runtime's own bus, before that bus is stopped."""
    from genesis.runtime import GenesisRuntime

    inv_mod._reset_failure_event_state()
    owing = GenesisEventBus()
    monkeypatch.setattr(inv_mod, "_runtime_event_bus", lambda: owing)
    for session in ("never-ended", None):  # each: one emitted, one owed
        with session_scope(session):
            await _fail_twice()
    assert {k[3]: s[1] for k, s in inv_mod._failure_event_state.items()} == {
        "never-ended": 1,
        None: 1,
    }

    rt = GenesisRuntime.__new__(GenesisRuntime)
    GenesisRuntime.__init__(rt)
    bus = GenesisEventBus()
    retired_when_stopped: list[int] = []
    real_stop = bus.stop

    async def stop():
        retired_when_stopped.append(sum(1 for e in bus._ring if e.details.get("retired")))
        await real_stop()

    bus.stop = stop
    rt._event_bus = bus
    rt._bootstrapped = True
    await rt.shutdown()

    retired = [e for e in bus._ring if e.details.get("retired")]
    assert sorted((e.details["session_id"] or "", e.details["coalesced"]) for e in retired) == [
        ("", 1),
        ("never-ended", 1),
    ]
    assert retired_when_stopped == [2]  # declared before the bus stopped
    assert inv_mod._failure_event_state == {}


@pytest.mark.parametrize("already_done", [False, True])
async def test_a_window_close_that_fails_still_flushes(bus, already_done):
    """Review on #5857 (CodeRabbit): a cleanup error during close() must not
    skip the flush, whether close() waits for the failing cleanup or finds it
    already finished. The cleanup's own error still reaches the caller."""
    from genesis.cc.window_session import WindowSession

    with session_scope("window-1"):
        await _fail_twice()

    async def failing_close(reason, failed):
        await asyncio.sleep(0)
        raise RuntimeError("disconnect failed")

    window = SimpleNamespace(session_row_id="window-1", _close_task=None, _close=failing_close)
    if already_done:
        window._close_task = asyncio.create_task(failing_close("x", False))
        with pytest.raises(RuntimeError):
            await window._close_task
    with pytest.raises(RuntimeError, match="disconnect failed"):
        await WindowSession.close(window)
    assert bus.retired() == [("window-1", 1)]


@pytest.mark.parametrize("managed", [False, True])
@pytest.mark.parametrize("ending", ["returns", "raises", "cancelled"])
async def test_a_direct_or_managed_session_flushes_when_it_ends(bus, monkeypatch, managed, ending):
    """#5141: the timer no longer covers sessions, so the runner flushes its
    session's counts however the run ends. A managed run fails in a child task
    that sets its own session context, as ``_execute`` does."""
    from genesis.cc import managed_session
    from genesis.cc.direct_session import DirectSessionRunner

    failed = asyncio.Event()

    async def work():
        set_session_id("direct-1")
        await _fail_twice()

    async def run(*_args):
        if managed:
            await asyncio.create_task(work())
        else:
            await work()
        failed.set()
        if ending == "raises":
            raise RuntimeError("run crashed")
        if ending == "cancelled":
            await asyncio.Event().wait()
        return "result"

    monkeypatch.setattr(managed_session, "run_managed", run)
    runner = SimpleNamespace(_run_session=run, _managed_cancel={"direct-1": asyncio.Event()})
    task = asyncio.create_task(
        DirectSessionRunner._run_session_registered(
            runner, SimpleNamespace(managed=managed), "direct-1", "unit-1"
        )
    )
    await asyncio.wait_for(failed.wait(), 5)
    if ending == "cancelled":
        task.cancel()
    [outcome] = await asyncio.gather(task, return_exceptions=True)
    expected = {"returns": str, "raises": RuntimeError, "cancelled": asyncio.CancelledError}
    assert isinstance(outcome, expected[ending])
    assert bus.retired() == [("direct-1", 1)]


@pytest.mark.parametrize(
    ("job", "inner", "args"),
    [
        ("reflect", "_reflect_inner", (SimpleNamespace(value="Deep"), None)),
        ("run_weekly_assessment", "_run_weekly_assessment", ()),
        ("run_quality_calibration", "_run_quality_calibration", ()),
    ],
)
@pytest.mark.parametrize("ending", ["returns", "raises", "cancelled"])
async def test_every_reflection_job_flushes_its_session(bus, monkeypatch, job, inner, args, ending):
    """#5141: each reflection job ends its session, and flushes what it owes,
    however the job ends."""
    from genesis.cc.reflection_bridge import _bridge

    monkeypatch.setattr(_bridge.cc_sessions_crud, "get_by_id", AsyncMock(return_value=None))
    bridge = _bridge.CCReflectionBridge.__new__(_bridge.CCReflectionBridge)
    bridge._db = None

    async def body(*_args, **_kwargs):
        _bridge._track_row("reflection-1")
        set_session_id("reflection-1")
        await _fail_twice()
        if ending == "raises":
            raise RuntimeError("quota spent")
        if ending == "cancelled":
            raise asyncio.CancelledError
        return SimpleNamespace(success=True)

    monkeypatch.setattr(bridge, inner, body)
    with session_scope("scheduler"):
        call = getattr(bridge, job)(*args, db=None)
        if ending == "returns":
            assert (await call).success
        else:
            error = RuntimeError if ending == "raises" else asyncio.CancelledError
            with pytest.raises(error):
                await call
    assert bus.retired() == [("reflection-1", 1)]
