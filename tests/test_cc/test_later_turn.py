"""The later-turn detector (#5948, spec D8): what it marks, and what it reports."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from genesis.cc.later_turn import (
    BACKGROUND_TASK,
    LATER_RESULT,
    is_later_result,
    lists_a_task,
    mark_for,
    report_later_turn,
)
from genesis.runtime import GenesisRuntime

_LOGGER = "genesis.cc.later_turn"


@pytest.mark.parametrize("index", [1, 2, 7])
def test_an_integer_index_above_zero_is_a_later_result(index):
    assert is_later_result({"type": "result", "result_index": index}) is True


@pytest.mark.parametrize("index", [0, -1, "1", 1.0, True, None])
def test_any_other_index_is_not_a_later_result(index):
    # `True` is an int in Python; a boolean is still not an index.
    assert is_later_result({"type": "result", "result_index": index}) is False


def test_a_result_with_no_index_or_no_mapping_is_not_later():
    assert is_later_result({"type": "result"}) is False
    assert is_later_result(None) is False
    assert is_later_result(["result_index", 1]) is False


def test_a_background_tasks_event_lists_a_task_only_when_its_tasks_are_non_empty():
    listed = {
        "type": "system",
        "subtype": "background_tasks_changed",
        "tasks": [{"task_id": "t1", "task_type": "local_bash"}],
    }
    assert lists_a_task(listed) is True
    assert lists_a_task({**listed, "tasks": []}) is False
    assert lists_a_task({**listed, "tasks": None}) is False
    assert lists_a_task({**listed, "subtype": "init"}) is False
    assert lists_a_task({**listed, "type": "assistant"}) is False
    assert lists_a_task("background_tasks_changed") is False


def test_a_later_result_outranks_a_listed_task():
    later = {"result_index": 1}
    first = {"result_index": 0}
    assert mark_for(later, saw_task=True) == LATER_RESULT
    assert mark_for(later, saw_task=False) == LATER_RESULT
    assert mark_for(first, saw_task=True) == BACKGROUND_TASK
    assert mark_for(first, saw_task=False) == ""
    assert mark_for({}, saw_task=False) == ""


@pytest.fixture
def bus(monkeypatch):
    bus = SimpleNamespace(emit=AsyncMock())
    monkeypatch.setattr(
        GenesisRuntime, "peek", classmethod(lambda cls: SimpleNamespace(_event_bus=bus))
    )
    return bus


def _warnings(caplog):
    return [r for r in caplog.records if r.name == _LOGGER and r.levelno == logging.WARNING]


@pytest.mark.asyncio
async def test_a_mark_logs_one_warning_and_emits_one_event(bus, caplog):
    from genesis.observability.types import Severity, Subsystem

    caplog.set_level(logging.WARNING, logger=_LOGGER)
    await report_later_turn(BACKGROUND_TASK, "sess-1")

    lines = _warnings(caplog)
    assert len(lines) == 1
    assert BACKGROUND_TASK in lines[0].getMessage()
    assert "sess-1" in lines[0].getMessage()
    bus.emit.assert_awaited_once()
    call = bus.emit.await_args
    assert call.args[:3] == (Subsystem.PROVIDERS, Severity.WARNING, "cc.later_turn")
    assert call.kwargs == {"cc_session_id": "sess-1", "mark": BACKGROUND_TASK}


@pytest.mark.asyncio
async def test_no_mark_reports_nothing(bus, caplog):
    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    await report_later_turn("", "sess-1")
    assert _warnings(caplog) == []
    bus.emit.assert_not_awaited()


@pytest.mark.asyncio
async def test_with_no_bus_the_warning_is_the_record(monkeypatch, caplog):
    monkeypatch.setattr(
        GenesisRuntime, "peek", classmethod(lambda cls: SimpleNamespace(_event_bus=None))
    )
    caplog.set_level(logging.WARNING, logger=_LOGGER)
    await report_later_turn(LATER_RESULT, "sess-2")
    assert len(_warnings(caplog)) == 1


@pytest.mark.asyncio
async def test_a_failing_bus_never_raises(monkeypatch, caplog):
    failing = SimpleNamespace(emit=AsyncMock(side_effect=RuntimeError("bus down")))
    monkeypatch.setattr(
        GenesisRuntime, "peek", classmethod(lambda cls: SimpleNamespace(_event_bus=failing))
    )
    caplog.set_level(logging.WARNING, logger=_LOGGER)
    await report_later_turn(LATER_RESULT, "sess-3")
    assert len(_warnings(caplog)) == 1


@pytest.mark.asyncio
async def test_a_private_run_is_recorded_without_its_session_id(bus, caplog):
    """Inside private_execution() (every managed peer session) the mark is still
    logged once and emitted once, and the provider session id appears in neither."""
    from genesis.util.execution_privacy import private_execution

    caplog.set_level(logging.WARNING, logger=_LOGGER)
    with private_execution():
        await report_later_turn(LATER_RESULT, "private-sess")
    lines = _warnings(caplog)
    assert len(lines) == 1 and LATER_RESULT in lines[0].getMessage()
    assert "private-sess" not in lines[0].getMessage()
    bus.emit.assert_awaited_once()
    assert bus.emit.await_args.kwargs == {"cc_session_id": "(private)", "mark": LATER_RESULT}
