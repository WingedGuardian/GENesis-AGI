"""`genesis serve` and the clean-stop record (genesis.db.clean_stop): the deferred
check starts after bootstrap, and the record is written after the serve loop
returns, inside the server's process lock, only after a clean database close."""

from __future__ import annotations

import asyncio
import sys
import threading
from types import SimpleNamespace

import pytest

import genesis.__main__ as entry
from genesis.db import background_check, clean_stop
from genesis.hosting import standalone


class _Runtime:
    def __init__(self, *, deferred: bool, bootstrapped: bool = True):
        self._db_check_deferred = deferred
        self.is_bootstrapped = bootstrapped
        self._db_closed_ok = False


# Only a hang ends this wait: the launch normally lands within milliseconds.
_HANG_S = 60


class _FakeAdapter:
    def __init__(self, runtime, calls, launched: threading.Event | None = None):
        self._runtime = runtime
        self._shutdown_event = None
        self.calls = calls
        # Set by the start stub when a launch is expected; None when none is.
        self.launched = launched

    async def bootstrap(self):
        self.calls.append("bootstrap")

    async def serve(self):
        self.calls.append("serve")
        # The launch is a background task: serving does not wait for it. The
        # test does, so the serve loop does not end before the launch lands.
        if self.launched is not None:
            assert await asyncio.to_thread(self.launched.wait, _HANG_S), "no launch"

    async def shutdown(self):
        self.calls.append("shutdown")
        self._runtime._db_closed_ok = True


@pytest.fixture()
def serve_world(monkeypatch):
    calls: list[str] = []
    launched = threading.Event()
    monkeypatch.setattr(
        "genesis.runtime.init.secrets.unloadable_secrets_file",
        lambda: None,
    )

    def start(path):
        calls.append(f"check:{path}")
        launched.set()
        return True

    monkeypatch.setattr(background_check, "start", start)

    def run(runtime, *, expect_launch: bool):
        adapter = _FakeAdapter(runtime, calls, launched if expect_launch else None)
        monkeypatch.setattr(standalone, "StandaloneAdapter", lambda **kw: adapter)
        args = SimpleNamespace(host="127.0.0.1", port=0, no_telegram=True)
        return asyncio.run(entry._serve(args))

    return run, calls


def test_a_deferred_check_starts_after_bootstrap_without_holding_up_serving(serve_world):
    run, calls = serve_world
    rt = _Runtime(deferred=True)
    assert run(rt, expect_launch=True) is rt
    assert calls[0] == "bootstrap"
    assert [c for c in calls if c.startswith("check:")] != []
    assert calls[-1] == "shutdown"


@pytest.mark.parametrize(("deferred", "bootstrapped"), [(False, True), (True, False)])
def test_no_check_starts_otherwise(serve_world, deferred, bootstrapped):
    run, calls = serve_world
    run(_Runtime(deferred=deferred, bootstrapped=bootstrapped), expect_launch=False)
    assert calls == ["bootstrap", "serve", "shutdown"]


def test_a_slow_launch_does_not_hold_up_serving(serve_world, monkeypatch):
    run, calls = serve_world
    release = threading.Event()

    def slow_start(path):
        release.wait(5)
        calls.append("check:slow")
        return True

    monkeypatch.setattr(background_check, "start", slow_start)

    from genesis.hosting import standalone as sa

    class _Adapter(_FakeAdapter):
        async def serve(self):
            self.calls.append("serve")
            release.set()

    rt = _Runtime(deferred=True)
    monkeypatch.setattr(sa, "StandaloneAdapter", lambda **kw: _Adapter(rt, calls))
    args = SimpleNamespace(host="127.0.0.1", port=0, no_telegram=True)
    asyncio.run(entry._serve(args))
    # "serve" came before the launch finished: serving did not wait for it.
    assert calls.index("serve") < (calls.index("check:slow") if "check:slow" in calls else 10**6)


@pytest.fixture()
def recorded(monkeypatch):
    seen: list[str] = []
    monkeypatch.setattr(clean_stop, "record", lambda path: seen.append(str(path)) or True)
    monkeypatch.setattr("genesis.db.integrity.database_is_quarantined", lambda path: False)
    return seen


def test_a_clean_close_is_recorded(recorded):
    rt = _Runtime(deferred=False)
    rt._db_closed_ok = True
    entry._record_clean_stop(rt)
    assert len(recorded) == 1


@pytest.mark.parametrize("runtime", [None, _Runtime(deferred=False)])
def test_no_record_without_a_clean_close(recorded, runtime):
    entry._record_clean_stop(runtime)
    assert recorded == []


def test_no_record_while_quarantined(recorded, monkeypatch):
    monkeypatch.setattr("genesis.db.integrity.database_is_quarantined", lambda path: True)
    rt = _Runtime(deferred=False)
    rt._db_closed_ok = True
    entry._record_clean_stop(rt)
    assert recorded == []


def test_a_failing_record_never_raises(monkeypatch):
    def boom(path):
        raise RuntimeError("disk gone")

    monkeypatch.setattr(clean_stop, "record", boom)
    monkeypatch.setattr("genesis.db.integrity.database_is_quarantined", lambda path: False)
    rt = _Runtime(deferred=False)
    rt._db_closed_ok = True
    entry._record_clean_stop(rt)


def test_main_records_inside_the_process_lock_after_the_serve_loop(monkeypatch):
    order: list[str] = []

    class _Lock:
        def __init__(self, name):
            assert name == "genesis-server"

        def __enter__(self):
            order.append("lock")

        def __exit__(self, *exc):
            order.append("unlock")
            return False

    def fake_run(coro):
        coro.close()
        order.append("serve-loop")
        return "rt"

    monkeypatch.setattr("genesis.util.process_lock.ProcessLock", _Lock)
    monkeypatch.setattr(entry.asyncio, "run", fake_run)
    monkeypatch.setattr(entry, "_record_clean_stop", lambda rt: order.append(f"record:{rt}"))
    monkeypatch.setattr(sys, "argv", ["genesis", "serve"])
    entry.main()
    assert order == ["lock", "serve-loop", "record:rt", "unlock"]


def test_main_writes_no_record_when_the_serve_loop_raises(monkeypatch):
    order: list[str] = []

    def fake_run(coro):
        coro.close()
        raise SystemExit(1)

    monkeypatch.setattr(
        "genesis.util.process_lock.ProcessLock",
        lambda name: _NullLock(),
    )
    monkeypatch.setattr(entry.asyncio, "run", fake_run)
    monkeypatch.setattr(entry, "_record_clean_stop", lambda rt: order.append("record"))
    monkeypatch.setattr(sys, "argv", ["genesis", "serve"])
    with pytest.raises(SystemExit):
        entry.main()
    assert order == []


class _NullLock:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False
