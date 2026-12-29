"""P9 at the route: the submit stamp and the partial-results lever.

``_async_route`` stamps the moment it hands a coroutine to the runtime loop (the
same instant its own timeout starts), so the recall engine can count its budget
from the route's clock rather than from when the loop got round to it. The
recall route passes ``budget_s`` and that stamp only when
``proactive.partial_results`` is on.
"""

from __future__ import annotations

import asyncio
import threading
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from flask import Flask

from genesis.dashboard._blueprint import _async_route, route_submitted_at
from genesis.dashboard.api import blueprint
from genesis.memory.turn_kind import KINDS


def _running_loop() -> asyncio.AbstractEventLoop:
    loop = asyncio.new_event_loop()
    t = threading.Thread(
        target=lambda: (asyncio.set_event_loop(loop), loop.run_forever()), daemon=True
    )
    t.start()
    deadline = time.monotonic() + 5
    while not loop.is_running() and time.monotonic() < deadline:
        time.sleep(0.01)
    return loop


def test_the_coroutine_sees_the_submit_stamp():
    loop = _running_loop()
    app = Flask(__name__)
    app.config["GENESIS_EVENT_LOOP"] = loop

    @_async_route(timeout=2.0)
    async def handler():
        await asyncio.sleep(0.05)
        return route_submitted_at()

    try:
        before = time.monotonic()
        with app.test_request_context("/"):
            stamp = handler()
        after = time.monotonic()
    finally:
        loop.call_soon_threadsafe(loop.stop)
    assert stamp is not None
    assert before <= stamp <= after - 0.04  # taken at submit, not when the body ran


def test_the_stamp_does_not_leak_into_the_calling_thread():
    loop = _running_loop()
    app = Flask(__name__)
    app.config["GENESIS_EVENT_LOOP"] = loop

    @_async_route(timeout=2.0)
    async def handler():
        return "ok"

    try:
        with app.test_request_context("/"):
            assert handler() == "ok"
    finally:
        loop.call_soon_threadsafe(loop.stop)
    assert route_submitted_at() is None


def test_outside_a_route_there_is_no_stamp():
    assert route_submitted_at() is None


def test_the_stamp_is_set_on_the_no_loop_fallback_too():
    app = Flask(__name__)

    @_async_route(timeout=2.0)
    async def handler():
        return route_submitted_at()

    with app.test_request_context("/"):
        assert handler() is not None


def _client():
    app = Flask(__name__)
    app.register_blueprint(blueprint)
    app.config["TESTING"] = True
    return app.test_client()


def _rt():
    rt = MagicMock()
    rt.is_bootstrapped = True
    rt.db = MagicMock()
    return rt


_PAYLOAD = {
    "status": "ok",
    "lines": [],
    "results": [],
    "procedure": None,
    "shadow": {},
    "budget": {},
    "embedding": None,
    "timings_ms": {},
    "engine": {},
}


def _post(lever: bool, **extra):
    engine = AsyncMock(return_value=_PAYLOAD)
    with (
        patch("genesis.runtime.GenesisRuntime") as MockRT,
        patch("genesis.memory.proactive.proactive_enabled", return_value=True),
        patch("genesis.memory.proactive.partial_results_enabled", return_value=lever),
        patch("genesis.memory.proactive.proactive_context", new=engine),
    ):
        MockRT.instance.return_value = _rt()
        resp = _client().post(
            "/api/genesis/hook/recall", json={"prompt": "hello", "session_id": "s", **extra}
        )
    assert resp.status_code == 200
    return engine.await_args.kwargs


def test_lever_on_passes_the_budget_and_the_stamp():
    from genesis.dashboard.routes.proactive import ROUTE_BUDGET_S

    kwargs = _post(True)
    assert kwargs["budget_s"] == ROUTE_BUDGET_S == 4.5
    assert isinstance(kwargs["started_at"], float)


def test_lever_off_call_is_todays():
    kwargs = _post(False)
    assert "budget_s" not in kwargs and "started_at" not in kwargs
    assert set(kwargs) == {
        "prompt", "session_id", "profile", "file_keywords", "suppress_ids", "trigger"
    }


# The hook's turn kind reaches the engine, so the recall trace can record it.


@pytest.mark.parametrize("kind", KINDS)
def test_a_known_turn_kind_is_passed_through(kind):
    assert _post(False, trigger=kind)["trigger"] == kind


def test_a_request_without_a_turn_kind_is_absent():
    # a hook older than the turn-kind change, or a dev script
    assert _post(False)["trigger"] == "absent"


@pytest.mark.parametrize("value", ["bogus", "", "HUMAN", 5, None, ["human"], {"kind": "human"}, True])
def test_a_turn_kind_outside_the_set_is_unknown(value):
    assert _post(False, trigger=value)["trigger"] == "unknown"
