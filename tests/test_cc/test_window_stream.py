"""The persistent SDK stream closes turns at idle, even with multiple results."""

import asyncio

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    RateLimitEvent,
    RateLimitInfo,
    ResultMessage,
    SystemMessage,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from genesis.cc.window_stream import WindowStream, WindowUsageLimit


class _Client:
    def __init__(self):
        self.messages = asyncio.Queue()
        self.sent = []

    async def query(self, text):
        self.sent.append(text)

    async def receive_messages(self):
        while (message := await self.messages.get()) is not None:
            yield message

    def emit(self, *messages):
        for message in messages:
            self.messages.put_nowait(message)


def _state(state):
    return SystemMessage("session_state_changed", {"state": state})


def _result(id, total_cost, *, sid="fixture"):
    return ResultMessage(
        "success", 1, 1, False, 1, sid, uuid=id, total_cost_usd=total_cost,
        result="window output", usage={"input_tokens": 3, "output_tokens": 1},
    )


async def test_window_waits_for_idle_and_recognizes_injected_turn():
    client = _Client()
    stream = WindowStream(client, cumulative_cost=True)
    reader = asyncio.create_task(stream.read())
    try:
        await stream.send("wake", wake_kind="initial")
        client.emit(_state("running"), _result("one", 0.25), _result("one", 0.25), _result("two", 0.5))
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(stream.receive(), timeout=0.03)
        with pytest.raises(RuntimeError, match="already processing"):
            await stream.send("overlap", wake_kind="timer")
        client.emit(_state("idle"))
        first = await asyncio.wait_for(stream.receive(), timeout=2)
        assert first.wake_kind == "initial"
        assert first.usage.cost_usd == 0.5
        assert first.usage.input_tokens == 6
        client.emit(_result("two", 0.5), _state("idle"))
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(stream.receive(), timeout=0.03)
        notification = _result("three", 0.75)
        notification.origin = {"kind": "task-notification"}
        client.emit(
            _state("running"), SystemMessage("compact_boundary", {}),
            notification, _state("idle"),
        )
        injected = await asyncio.wait_for(stream.receive(), timeout=2)
        assert injected.wake_kind == "injected"
        assert injected.usage.cost_usd == 0.25
        assert injected.compacted
        assert injected.compaction_event == "compact_boundary"
        assert client.sent == ["wake"]
    finally:
        reader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reader


async def test_window_refuses_a_changed_session_id():
    client = _Client()
    stream = WindowStream(client, cumulative_cost=True)
    client.emit(SystemMessage("init", {"session_id": "fixture"}), _result("bad", 3.0, sid="other"))
    await stream.read()
    with pytest.raises(RuntimeError, match="changed the approved window"):
        await stream.receive()
    assert not stream.idle
    with pytest.raises(RuntimeError, match="changed the approved window"):
        await stream.receive()


async def test_an_ordinary_result_cannot_be_reclassified_as_injected():
    client = _Client()
    stream = WindowStream(client, cumulative_cost=True)
    client.emit(_state("running"), _result("unowned", 0.25), _state("idle"))
    await stream.read()
    with pytest.raises(RuntimeError, match="unowned window result"):
        await stream.receive()


async def test_an_uncertain_write_prevents_a_second_wake():
    client = _Client()

    async def interrupted_write(_):
        raise OSError("fixture write interrupted")

    client.query = interrupted_write
    stream = WindowStream(client, cumulative_cost=True)
    with pytest.raises(OSError, match="write interrupted"):
        await stream.send("first wake", wake_kind="initial")
    assert not stream.idle
    with pytest.raises(RuntimeError, match="already processing"):
        await stream.send("second wake", wake_kind="initial")


@pytest.mark.parametrize("may_have_run_a_tool", [False, True])
async def test_transient_error_is_only_retryable_before_possible_effects(may_have_run_a_tool):
    client = _Client()
    stream = WindowStream(client, cumulative_cost=True)
    reader = asyncio.create_task(stream.read())
    try:
        await stream.send("wake", wake_kind="reactive")
        client.emit(_state("running"))
        if may_have_run_a_tool:
            client.emit(AssistantMessage([ToolUseBlock("fixture", "Bash", {})], "fixture"))
        result = _result("overload", 0.0)
        result.is_error = True
        result.api_error_status = 529
        client.emit(result, _state("idle"))
        completed = await asyncio.wait_for(stream.receive(), timeout=2)
        assert completed.safe_to_retry is not may_have_run_a_tool
    finally:
        reader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reader


async def test_injected_completion_does_not_finish_the_owned_turn_or_clear_possible_effects():
    client = _Client()
    stream = WindowStream(client, cumulative_cost=True)
    reader = asyncio.create_task(stream.read())
    try:
        await stream.send("wake", wake_kind="initial")
        injected = _result("injected", 0.25)
        injected.origin = {"kind": "task-notification"}
        client.emit(
            _state("running"), UserMessage([ToolResultBlock("known tool")]), injected, _state("idle"),
        )
        assert (await asyncio.wait_for(stream.receive(), timeout=2)).wake_kind == "injected"
        assert not stream.idle
        failed = _result("failed", 0.25)
        failed.api_error_status = 429
        failed.is_error = True
        client.emit(_state("running"), failed, _state("idle"))
        result = await asyncio.wait_for(stream.receive(), timeout=2)
        assert result.wake_kind == "initial"
        assert not result.safe_to_retry
    finally:
        reader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reader


async def test_subscription_limit_is_different_from_retryable_http_throttle():
    client = _Client()
    stream = WindowStream(client, cumulative_cost=True)
    reader = asyncio.create_task(stream.read())
    try:
        await stream.send("wake", wake_kind="initial")
        result = _result("limited", 0.0)
        result.api_error_status = 429
        result.is_error = True
        client.emit(
            _state("running"), RateLimitEvent(RateLimitInfo("rejected"), "event", "fixture"),
            result, _state("idle"),
        )
        completed = await asyncio.wait_for(stream.receive(), timeout=2)
        assert completed.usage_limited
        assert not completed.safe_to_retry
    finally:
        reader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reader


@pytest.mark.parametrize("end", [_state("idle"), None])
async def test_subscription_rejection_without_result_survives_idle_or_closed_transport(end):
    client = _Client()
    stream = WindowStream(client, cumulative_cost=True)
    await stream.send("wake", wake_kind="initial")
    client.emit(_state("running"), RateLimitEvent(RateLimitInfo("rejected"), "event", "fixture"), end)
    reader = asyncio.create_task(stream.read())
    try:
        with pytest.raises(WindowUsageLimit):
            await asyncio.wait_for(stream.receive_until_usage_limit(), timeout=1)
        assert stream.usage_limited
    finally:
        if not reader.done():
            reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)


async def test_grouped_results_keep_separate_model_evidence_for_each_turn():
    client = _Client()
    stream = WindowStream(client, cumulative_cost=True)
    await stream.send("wake", wake_kind="initial")
    injected = _result("injected", 0.25)
    injected.origin = {"kind": "task-notification"}
    client.emit(
        _state("running"), AssistantMessage([], "claude-sonnet-fixture"), injected,
        AssistantMessage([], "claude-opus-fixture"), _result("owned", 0.5), _state("idle"),
    )
    reader = asyncio.create_task(stream.read())
    try:
        turns = await asyncio.wait_for(stream.receive_until_usage_limit(), timeout=1)
        assert [(turn.wake_kind, turn.assistant_model) for turn in turns] == [
            ("injected", "claude-sonnet-fixture"), ("initial", "claude-opus-fixture"),
        ]
        assert sum(turn.usage.cost_usd for turn in turns) == pytest.approx(0.5)
    finally:
        reader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reader


async def test_every_assistant_model_before_a_result_is_observed():
    client = _Client()
    stream = WindowStream(client, cumulative_cost=True)
    await stream.send("wake", wake_kind="initial")
    client.emit(
        _state("running"), AssistantMessage([], "claude-sonnet-fixture"),
        AssistantMessage([], "claude-opus-fixture"), _result("owned", 0.5), _state("idle"),
    )
    reader = asyncio.create_task(stream.read())
    try:
        [turn] = await asyncio.wait_for(stream.receive_until_usage_limit(), timeout=1)
        assert turn.observed_models == {"claude-sonnet-fixture", "claude-opus-fixture"}
        assert turn.assistant_model is None
    finally:
        reader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reader


def _assistant(context_tokens):
    return AssistantMessage([], "claude-opus-fixture", usage={
        "input_tokens": context_tokens, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0,
    })


@pytest.mark.parametrize(("first", "second", "compacted"), [
    ((100, 100, 100), (110,), False),
    ((1000,), (100,), True),
])
async def test_compaction_is_inferred_from_context_occupancy_not_summed_usage(first, second, compacted):
    client = _Client()
    stream = WindowStream(client, cumulative_cost=False)
    reader = asyncio.create_task(stream.read())
    try:
        turns = []
        for number, batch in enumerate((first, second)):
            await stream.send("wake", wake_kind="timer")
            frames = []
            for index, tokens in enumerate(batch):
                result = _result(f"{number}-{index}", 0.25)
                result.usage = {"input_tokens": tokens, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
                frames += [_assistant(tokens), result]
            client.emit(_state("running"), *frames, _state("idle"))
            turns += await asyncio.wait_for(stream.receive_until_usage_limit(), timeout=1)
        assert turns[-1].compacted is compacted
        assert turns[-1].compaction_event is None
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)


@pytest.mark.parametrize(("model", "error"), [("<synthetic>", None), ("claude-opus-fixture", "server_error")])
async def test_a_synthetic_error_line_is_not_a_context_measurement(model, error):
    client = _Client()
    stream = WindowStream(client, cumulative_cost=False)
    synthetic = AssistantMessage([], model, error=error, usage={
        "input_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0,
    })
    reader = asyncio.create_task(stream.read())
    try:
        turns = []
        for number, frames in enumerate(((_assistant(50_000),), (_assistant(52_000), synthetic))):
            await stream.send("wake", wake_kind="timer")
            client.emit(_state("running"), *frames, _result(str(number), 0.25), _state("idle"))
            turns += await asyncio.wait_for(stream.receive_until_usage_limit(), timeout=1)
        assert turns[-1].compacted is False
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)


async def test_one_compaction_is_reported_once():
    client = _Client()
    stream = WindowStream(client, cumulative_cost=False)
    reader = asyncio.create_task(stream.read())
    try:
        turns = []
        batches = (
            (_assistant(150_000),),
            (SystemMessage("compact_boundary", {}),),
            (_assistant(20_000),),
        )
        for number, frames in enumerate(batches):
            await stream.send("wake", wake_kind="timer")
            client.emit(_state("running"), *frames, _result(str(number), 0.25), _state("idle"))
            turns += await asyncio.wait_for(stream.receive_until_usage_limit(), timeout=1)
        assert [(turn.compacted, turn.compaction_event) for turn in turns] == [
            (False, None), (True, "compact_boundary"), (False, None),
        ]
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)


async def test_a_synthetic_error_line_is_not_model_evidence():
    client = _Client()
    stream = WindowStream(client, cumulative_cost=True)
    await stream.send("wake", wake_kind="initial")
    client.emit(
        _state("running"), AssistantMessage([], "claude-opus-fixture"),
        AssistantMessage([], "<synthetic>", error="rate_limit"), _result("owned", 0.5), _state("idle"),
    )
    reader = asyncio.create_task(stream.read())
    try:
        [turn] = await asyncio.wait_for(stream.receive_until_usage_limit(), timeout=1)
        assert turn.observed_models == {"claude-opus-fixture"}
        # The output itself came from the error line, so no model is claimed for it.
        assert turn.assistant_model is None
    finally:
        reader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reader


async def test_a_boundary_between_groups_in_one_batch_is_reported_once():
    client = _Client()
    stream = WindowStream(client, cumulative_cost=False)
    reader = asyncio.create_task(stream.read())
    try:
        turns = []
        notification = _result("notification", 0.25)
        notification.origin = {"kind": "task-notification"}
        batches = (
            (_assistant(150_000), _result("0", 0.25)),
            (_assistant(150_000), _result("1", 0.25), SystemMessage("compact_boundary", {}), notification),
            (_assistant(20_000), _result("2", 0.25)),
        )
        for frames in batches:
            await stream.send("wake", wake_kind="timer")
            client.emit(_state("running"), *frames, _state("idle"))
            turns += await asyncio.wait_for(stream.receive_until_usage_limit(), timeout=1)
        assert [turn.compacted for turn in turns] == [False, True, False, False]
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)


async def test_a_boundary_after_the_owned_result_is_reported_once():
    client = _Client()
    stream = WindowStream(client, cumulative_cost=False)
    reader = asyncio.create_task(stream.read())
    try:
        turns = []
        notification = _result("notification", 0.25)
        notification.origin = {"kind": "task-notification"}
        batches = (
            (_assistant(150_000), _result("0", 0.25)),
            (_assistant(150_000), notification, _assistant(150_000), _result("1", 0.25),
             SystemMessage("compact_boundary", {})),
            (_assistant(20_000), _result("2", 0.25)),
        )
        for frames in batches:
            await stream.send("wake", wake_kind="timer")
            client.emit(_state("running"), *frames, _state("idle"))
            turns += await asyncio.wait_for(stream.receive_until_usage_limit(), timeout=1)
        assert [turn.compacted for turn in turns] == [False, True, False, False]
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)


async def test_a_boundary_between_two_measuring_groups_is_reported_once():
    client = _Client()
    stream = WindowStream(client, cumulative_cost=False)
    reader = asyncio.create_task(stream.read())
    try:
        turns = []
        notification = _result("notification", 0.25)
        notification.origin = {"kind": "task-notification"}
        batches = (
            (_assistant(150_000), _result("0", 0.25)),
            (_assistant(150_000), notification, SystemMessage("compact_boundary", {}),
             _assistant(20_000), _result("1", 0.25)),
            (_assistant(21_000), _result("2", 0.25)),
        )
        for frames in batches:
            await stream.send("wake", wake_kind="timer")
            client.emit(_state("running"), *frames, _state("idle"))
            turns += await asyncio.wait_for(stream.receive_until_usage_limit(), timeout=1)
        assert [turn.compacted for turn in turns] == [False, True, False, False]
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)


async def test_a_missing_model_is_not_model_evidence():
    client = _Client()
    stream = WindowStream(client, cumulative_cost=True)
    await stream.send("wake", wake_kind="initial")
    client.emit(_state("running"), AssistantMessage([], None), _result("owned", 0.5), _state("idle"))
    reader = asyncio.create_task(stream.read())
    try:
        [turn] = await asyncio.wait_for(stream.receive_until_usage_limit(), timeout=1)
        assert turn.observed_models == frozenset()
    finally:
        reader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reader


@pytest.mark.parametrize("last_model", [None, "claude-opus-fixture"])
async def test_injected_group_requires_matching_model_evidence_on_the_result_it_returns(last_model):
    client = _Client()
    stream = WindowStream(client, cumulative_cost=True)
    first = _result("first", 0.25)
    last = _result("last", 0.5)
    first.origin = last.origin = {"kind": "task-notification"}
    last_assistant = (AssistantMessage([], last_model),) if last_model else ()
    client.emit(
        _state("running"), AssistantMessage([], "claude-sonnet-fixture"),
        first, *last_assistant, last, _state("idle"),
    )
    reader = asyncio.create_task(stream.read())
    try:
        [turn] = await asyncio.wait_for(stream.receive_until_usage_limit(), timeout=1)
        assert turn.result.uuid == "last"
        assert turn.assistant_model is None
        assert turn.observed_models == ({"claude-sonnet-fixture", last_model} if last_model else {"claude-sonnet-fixture"})
        assert turn.usage.cost_usd == 0.5
    finally:
        reader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reader


async def test_scheduled_injected_result_is_rejected():
    client = _Client()
    stream = WindowStream(client, cumulative_cost=True)
    injected = _result("injected", 0.25)
    injected.origin = {"kind": "task-notification", "subkind": "scheduled-trigger"}
    client.emit(injected)
    await stream.read()
    with pytest.raises(RuntimeError, match="outside the approved window"):
        await stream.receive()
