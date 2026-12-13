"""Claude Code window turns delimited by the CLI's own state events."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import groupby
from typing import Literal

from claude_agent_sdk import (
    AssistantMessage,
    ConversationResetMessage,
    RateLimitEvent,
    ResultMessage,
    ServerToolResultBlock,
    ServerToolUseBlock,
    StreamEvent,
    SystemMessage,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from genesis.cc.window_usage import WindowUsage, WindowUsageTracker, context_occupancy


@dataclass(frozen=True)
class WindowResult:
    wake_kind: Literal["initial", "reactive", "timer", "injected"]
    result: ResultMessage
    usage: WindowUsage
    compacted: bool
    safe_to_retry: bool
    usage_limited: bool
    assistant_model: str | None
    compaction_event: str | None
    started_at: datetime | None = None
    ended_at: datetime | None = None
    ended_monotonic: float | None = None
    started_monotonic: float | None = None
    observed_models: frozenset[str] = frozenset()


class WindowUsageLimit(RuntimeError):
    """Claude Code rejected subscription use without a completed result."""


class WindowStream:
    """Collect all results before idle and reject any change of session identity."""

    def __init__(self, client, *, cumulative_cost: bool) -> None:
        self._client = client
        self._usage = WindowUsageTracker(cumulative_cost=cumulative_cost)
        self._pending = None
        self._busy = False
        self._compaction_seen = False
        self._assistant_model: str | None = None
        self._assistant_models: set[str] = set()
        self._assistant_context: int | None = None
        self._started_at: datetime | None = None
        self._started_monotonic: float | None = None
        self._previous_context_tokens = None
        self._possible_effect = False
        self._usage_limited = False
        self._frames_available = asyncio.Event()
        self._terminal_error: Exception | None = None
        self._results: list[tuple[ResultMessage, str | None, frozenset[str], int | None]] = []
        self._result_ids: set[str] = set()
        self._completed: asyncio.Queue[tuple[WindowResult, ...] | Exception] = asyncio.Queue(maxsize=1)
        self._unread: deque[WindowResult] = deque()
        self.session_id: str | None = None

    @property
    def idle(self) -> bool:
        return (
            self._terminal_error is None and not self._busy
            and self._pending is None and self._completed.empty() and not self._unread
        )

    @property
    def replay_clear(self) -> bool:
        """Whether the stream remains clear of effects or another turn."""
        return (
            self.idle and not self._possible_effect and not self._results
            and not self._compaction_seen and not self._usage_limited and self._assistant_model is None
        )

    @property
    def usage_limited(self) -> bool:
        """A subscription rejection may arrive outside a result frame."""
        return self._usage_limited

    @property
    def active_since(self) -> float | None:
        return self._started_monotonic

    async def send(self, text: str, *, wake_kind: Literal["initial", "reactive", "timer"]) -> None:
        if not self.idle:
            raise RuntimeError("Claude window is already processing a turn")
        self._pending = wake_kind
        # A failed transport write may already have delivered part or all of
        # the wake. Retain ownership until a result arrives or the driver closes.
        await self._client.query(text)

    async def receive(self) -> WindowResult:
        if not self._unread:
            self._unread.extend(await self.receive_completed())
        return self._unread.popleft()

    async def receive_completed(self) -> tuple[WindowResult, ...]:
        """Read every result closed by the same idle frame."""
        completed = self._take_completed()
        return completed if completed is not None else self._unwrap(await self._completed.get())

    async def receive_until_usage_limit(self) -> tuple[WindowResult, ...]:
        """Prefer any settled batch over a standalone subscription rejection."""
        while True:
            completed = self._take_completed()
            if completed is not None:
                return completed
            if self._usage_limited:
                raise WindowUsageLimit("Claude Code rejected the window's subscription use")
            self._frames_available.clear()
            await self._frames_available.wait()

    def _take_completed(self) -> tuple[WindowResult, ...] | None:
        if self._unread:
            turns = tuple(self._unread)
            self._unread.clear()
            return turns
        if not self._completed.empty():
            return self._unwrap(self._completed.get_nowait())
        if self._terminal_error is not None:
            raise self._terminal_error
        return None

    @staticmethod
    def _unwrap(result: tuple[WindowResult, ...] | Exception) -> tuple[WindowResult, ...]:
        if isinstance(result, Exception):
            raise result
        return result

    async def read(self) -> None:
        try:
            async for message in self._client.receive_messages():
                await self._handle(message)
            raise EOFError("Claude Code closed the window stream")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if isinstance(exc, EOFError) and self._usage_limited:
                exc = WindowUsageLimit("Claude Code rejected the window's subscription use")
            self._terminal_error = exc
            await self._completed.put(exc)
            self._frames_available.set()

    def _verify_session(self, session_id: str | None) -> None:
        if not session_id:
            return
        if self.session_id is not None and session_id != self.session_id:
            raise RuntimeError("Claude Code changed the approved window's session ID")
        self.session_id = session_id

    async def _handle(self, message) -> None:
        if isinstance(message, ConversationResetMessage):
            raise RuntimeError("Claude Code reset the approved window's session")
        if isinstance(message, RateLimitEvent):
            self._verify_session(message.session_id)
            if message.rate_limit_info.status == "rejected":
                self._usage_limited = True
                self._frames_available.set()
        if isinstance(message, ResultMessage):
            self._verify_session(message.session_id)
            if message.uuid:
                if message.uuid in self._result_ids:
                    return
                self._result_ids.add(message.uuid)
            _injected_result(message)
            self._results.append((
                message, self._assistant_model, frozenset(self._assistant_models), self._assistant_context,
            ))
            self._clear_assistant_evidence()
            return
        if isinstance(message, AssistantMessage) and message.parent_tool_use_id is None:
            # Every model seen before a result counts as evidence for it, and the
            # latest request's own usage measures how full the context is.
            # Claude Code's own error lines carry model "<synthetic>" and zero
            # usage; they made no request, so they are neither model evidence
            # nor a measure of the context.
            synthetic = message.model == "<synthetic>" or message.error is not None
            self._assistant_model = message.model
            if message.model and not synthetic:
                self._assistant_models.add(message.model)
            if not synthetic and (occupancy := context_occupancy(message.usage)) is not None:
                self._assistant_context = occupancy
        if _possible_tool_effect(message):
            self._possible_effect = True
        if not isinstance(message, SystemMessage):
            return
        if message.subtype == "init":
            self._verify_session(message.data.get("session_id"))
        elif message.subtype == "compact_boundary":
            self._compaction_seen = True
        elif message.subtype == "session_state_changed":
            state = message.data.get("state")
            if state in ("running", "requires_action"):
                if not self._busy:
                    self._started_at = datetime.now(UTC)
                    self._started_monotonic = asyncio.get_running_loop().time()
                self._busy = True
                if state == "requires_action":
                    self._possible_effect = True
            elif state == "idle":
                await self._finish_turn()

    async def _finish_turn(self) -> None:
        if not self._busy and not self._results:
            return
        if not self._results:
            if self._usage_limited:
                self._busy = False
                return
            raise RuntimeError("Claude Code finished a window turn without a result")
        ended_at = datetime.now(UTC)
        ended_monotonic = asyncio.get_running_loop().time()
        boundary = self._compaction_seen
        turns = tuple(
            self._complete(list(results), injected, ended_at, ended_monotonic, boundary)
            for injected, results in groupby(self._results, key=lambda frame: _injected_result(frame[0]))
        )
        if boundary:
            # The batch's measurements may come from either side of the boundary,
            # so none is a baseline; the next measurement starts a new one.
            self._previous_context_tokens = None
        # An injected completion that overlaps the requested wake leaves the
        # origin of intervening tool events ambiguous until that wake finishes.
        self._possible_effect = self._pending is not None
        self._clear_assistant_evidence()
        self._started_at = None
        self._started_monotonic = None
        self._results.clear()
        await self._completed.put(turns)
        self._busy = False
        self._frames_available.set()

    def _clear_assistant_evidence(self) -> None:
        self._assistant_model = None
        self._assistant_models.clear()
        self._assistant_context = None

    def _complete(
        self, frames: list[tuple[ResultMessage, str | None, frozenset[str], int | None]], injected: bool, ended_at: datetime, ended_monotonic: float,
        boundary: bool,
    ) -> WindowResult:
        if not injected and self._pending is None:
            raise RuntimeError("Claude Code returned an unowned window result")
        results = [frame[0] for frame in frames]
        models = frozenset().union(*(frame[2] for frame in frames))
        output_model = frames[-1][1]
        result = results[-1]
        usage = self._usage.summarize(results)
        # Summed usage grows with the number of results in a batch, so only one
        # request's prompt size is comparable from batch to batch.
        context_tokens = next((frame[3] for frame in reversed(frames) if frame[3] is not None), None)
        # A batch holding a boundary may mix measurements from both sides of it,
        # so the drop rule judges only batches without one.
        compacted = self._compaction_seen or (
            not boundary
            and context_tokens is not None
            and self._previous_context_tokens is not None
            and context_tokens < 0.5 * self._previous_context_tokens
        )
        if context_tokens is not None:
            self._previous_context_tokens = context_tokens
        safe_to_retry = (
            self._pending is not None
            and not injected
            and not self._possible_effect
            and not self._usage_limited
            and not compacted
            and len(self._results) == 1
            and result.is_error
            and result.api_error_status in (429, 529)
            and result.num_turns in (0, 1)
            and not result.deferred_tool_use
            and not result.permission_denials
        )
        kind = "injected" if injected else self._pending
        if not injected:
            self._pending = None
        turn = WindowResult(
            kind, result, usage, compacted, safe_to_retry, self._usage_limited,
            output_model if models == {output_model} else None,
            "compact_boundary" if self._compaction_seen else None,
            self._started_at, ended_at, ended_monotonic, self._started_monotonic, models,
        )
        self._compaction_seen = False
        return turn


def _injected_result(result: ResultMessage) -> bool:
    origin = result.origin
    if origin is None or origin.get("kind") == "human":
        return False
    if origin.get("kind") == "task-notification" and not origin.get("subkind"):
        return True
    raise RuntimeError("Claude Code injected a turn outside the approved window's work")


def _possible_tool_effect(message) -> bool:
    if isinstance(message, UserMessage) and (
        message.parent_tool_use_id is not None or message.tool_use_result is not None
    ):
        return True
    if isinstance(message, (AssistantMessage, UserMessage)) and isinstance(message.content, list):
        return any(isinstance(block, (
            ToolUseBlock, ToolResultBlock, ServerToolUseBlock, ServerToolResultBlock,
        )) for block in message.content)
    if isinstance(message, StreamEvent):
        block = message.event.get("content_block", {})
        return message.parent_tool_use_id is not None or block.get("type") in ("tool_use", "server_tool_use")
    return isinstance(message, SystemMessage) and message.subtype.startswith(("task_", "hook_"))
