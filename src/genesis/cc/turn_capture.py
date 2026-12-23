"""What a managed turn's stream showed, kept in memory as it arrives (#5933, D7).

The managed runner's stream callback hands every event to :meth:`TurnCapture.observe`.
It keeps the first ``init`` event's CC session id and model (``init`` repeats once
per turn with the same id: MEASURED on CC 2.1.299) and the latest usage snapshot
per assistant ``message.id`` over the main agent and its helpers (lines split from
one message repeat its usage: MEASURED, 260 assistant lines over 134 message ids
on 40 transcripts). It never raises and does no I/O: the callback is awaited
inline by the stream reader, and an exception there kills the child.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

_USAGE_KEYS = (
    ("input_tokens", "input_tokens"),
    ("output_tokens", "output_tokens"),
    ("cache_read_input_tokens", "cache_read_tokens"),
    ("cache_creation_input_tokens", "cache_creation_tokens"),
)


# A token count at or past this is not one CC wrote. The bound keeps every sum a
# session row stores inside SQLite's 64-bit integer, which an oversized value
# would overflow (finalize retries a failed write, so it would never finish).
_MAX_COUNT = 2**53
# CC session ids are UUIDs; the id names the transcript file, so nothing else is kept.
_SESSION_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def _count(value) -> int | None:
    return value if type(value) is int and 0 <= value < _MAX_COUNT else None


def checked_counts(inp, out) -> tuple[int, int] | None:
    """Both token counts when both are counts under the bound, else None."""
    inp, out = _count(inp), _count(out)
    return None if inp is None or out is None else (inp, out)


def checked_cost(value) -> float | None:
    """A reported cost: a finite non-negative number (not a bool), else None."""
    if isinstance(value, int | float) and not isinstance(value, bool) and 0 <= value < _MAX_COUNT:
        return float(value)
    return None


def is_session_id(value) -> bool:
    # fullmatch: `$` with match() would also accept a trailing newline.
    return isinstance(value, str) and bool(_SESSION_ID.fullmatch(value))


def _model_usage_totals(model_usage) -> tuple[int, int] | None:
    """Input and output tokens summed over a result's ``modelUsage``; None unless
    every model's figures are counts and the sums stay under the bound."""
    if not isinstance(model_usage, dict) or not model_usage:
        return None
    inp = out = 0
    for figures in model_usage.values():
        if not isinstance(figures, dict):
            return None
        model_in, model_out = (
            _count(figures.get("inputTokens")),
            _count(figures.get("outputTokens")),
        )
        if model_in is None or model_out is None:
            return None
        inp, out = inp + model_in, out + model_out
    return (inp, out) if inp < _MAX_COUNT and out < _MAX_COUNT else None


@dataclass
class TurnCapture:
    cc_session_id: str = ""
    model: str = ""
    saw_init: bool = False
    # Any event at all: the child started. A turn whose stream showed nothing made
    # no model call, so its zeros are true; after that, a missing figure is unknown.
    saw_stream: bool = False
    result_seen: bool = False
    # The result event's own figures: a cancel that lands after it (during the
    # child's cleanup) returns an empty result, and these are then the truth.
    result_cost: float | None = None
    result_tokens: tuple[int, int] | None = None
    # The background task that records the init event on the session row.
    init_task: asyncio.Task | None = None
    # Latest snapshot per message id; messages with no id are summed as they come.
    _by_message: dict[str, dict[str, int]] = field(default_factory=dict)
    _unkeyed: dict[str, int] = field(default_factory=dict)

    def observe(self, event) -> bool:
        """Record what this event shows. True only for the turn's FIRST init event."""
        try:
            return self._observe(event)
        except Exception:  # noqa: BLE001 - recording must never cost the turn
            logger.debug("Turn capture skipped an event", exc_info=True)
            return False

    def _observe(self, event) -> bool:
        self.saw_stream = True
        raw = getattr(event, "raw", None)
        kind = getattr(event, "event_type", None)
        if kind == "result":
            self.result_seen = True
            if isinstance(raw, dict):
                cost = checked_cost(raw.get("total_cost_usd"))
                if cost is not None:
                    self.result_cost = cost
                usage = raw.get("usage")
                if isinstance(usage, dict):
                    counts = checked_counts(usage.get("input_tokens"), usage.get("output_tokens"))
                    if counts is not None:
                        self.result_tokens = counts
                # `usage` counts the main agent only; `modelUsage` is Claude Code's
                # total for every agent, helpers included (MEASURED 5 of 5), so it
                # wins when it is whole.
                totals = _model_usage_totals(raw.get("modelUsage"))
                if totals is not None:
                    self.result_tokens = totals
            return False
        if kind == "init":
            session = getattr(event, "session_id", None)
            if self.saw_init or not is_session_id(session):
                return False
            self.saw_init = True
            self.cc_session_id = session
            model = raw.get("model") if isinstance(raw, dict) else None
            self.model = model if isinstance(model, str) and model else ""
            return True
        if not isinstance(raw, dict) or raw.get("type") != "assistant":
            return False
        message = raw.get("message")
        usage = message.get("usage") if isinstance(message, dict) else None
        if not isinstance(usage, dict):
            return False
        snapshot = {name: _count(usage.get(key)) for key, name in _USAGE_KEYS}
        mid = message.get("id")
        if isinstance(mid, str) and mid:
            current = self._by_message.setdefault(mid, {})
            current.update({k: v for k, v in snapshot.items() if v is not None})
        else:
            for name, value in snapshot.items():
                if value is not None:
                    self._unkeyed[name] = self._unkeyed.get(name, 0) + value
        return False

    def usage_totals(self) -> dict[str, int]:
        """The stream's sums. A LOWER BOUND: a streamed line carries the usage
        snapshot from before its message finished, so output tokens come out far
        low (MEASURED: 35 vs 1,380). Prefer :func:`transcript_usage`."""
        totals = {name: self._unkeyed.get(name, 0) for _, name in _USAGE_KEYS}
        for snapshot in self._by_message.values():
            for name, value in snapshot.items():
                totals[name] += value
        return totals


def _read_transcript(file: Path) -> tuple[dict[str, dict], str | None, dict[str, dict]]:
    """One transcript file: latest usage per message id, the last message id, and
    the final usage each Agent tool result reports for its helper (by agent id)."""
    by_message: dict[str, dict] = {}
    last: str | None = None
    finals: dict[str, dict] = {}
    # No link is followed and opening a pipe never blocks; only a regular file is read.
    fd = os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("not a regular file")
        handle = os.fdopen(fd, encoding="utf-8", errors="replace")
    except BaseException:
        os.close(fd)
        raise
    with handle:
        for line in handle:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if not isinstance(record, dict):
                continue
            tool_result = record.get("toolUseResult")
            if isinstance(tool_result, dict):
                agent, usage = tool_result.get("agentId"), tool_result.get("usage")
                if isinstance(agent, str) and isinstance(usage, dict):
                    finals[agent] = usage
            message = record.get("message")
            if record.get("type") != "assistant" or not isinstance(message, dict):
                continue
            mid, usage = message.get("id"), message.get("usage")
            if isinstance(mid, str) and isinstance(usage, dict):
                by_message[mid] = usage
                last = mid
    return by_message, last, finals


def _helper_files(helpers: Path) -> list[Path]:
    """The helper transcripts under ``helpers``: every ``*.jsonl`` directly in it,
    then each ``agent-*.jsonl`` in the directories below it (Workflow workers sit
    in ``workflows/<id>/`` beside a ``journal.jsonl``, which is not a transcript).
    A linked directory is not entered."""
    files = sorted(helpers.glob("*.jsonl"))
    nested: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(helpers, followlinks=False):
        dirnames.sort()
        if Path(dirpath) == helpers:
            continue
        nested.extend(
            Path(dirpath) / name
            for name in sorted(filenames)
            if name.startswith("agent-") and name.endswith(".jsonl")
        )
    return files + nested


def transcript_usage(path: Path) -> dict[str, int] | None:
    """Token totals from a session's transcript and its helpers' transcripts
    (``<session>/subagents/agent-<id>.jsonl`` beside it, and Workflow workers'
    ``<session>/subagents/workflows/<id>/agent-<id>.jsonl``), latest usage per
    message id.

    A helper's own file keeps its LAST message's early usage snapshot; the final
    usage is on the Agent tool result in the main transcript, so it replaces that
    message's (D7.5). MEASURED 2026-12-21 on CC 2.1.299, 5 of 5 runs with helpers:
    equal to Claude Code's own totals on all four counts (the helper files alone
    gave 67-86% of the output tokens). A helper with no tool result yet (still
    running at the cut-off, or started in the background) keeps its file's figure,
    so the totals are then a lower bound. A Workflow worker never gets an Agent
    tool result in the main transcript, so its last message always keeps its file's
    early figure: with workers the totals are a lower bound even on a completed run. None when the main transcript is
    unreadable, so the caller falls back instead of recording zeros. Only regular
    files are read (a link or a pipe is skipped), and totals past the count bound
    make the result None.
    """
    session_dir = path.parent / path.stem
    helpers = session_dir / "subagents"
    # A linked directory is not followed (O_NOFOLLOW guards only the file itself).
    linked = session_dir.is_symlink() or helpers.is_symlink()
    files = [path, *([] if linked else _helper_files(helpers))]
    by_message: dict[str, dict] = {}
    finals: dict[str, dict] = {}
    for index, file in enumerate(files):
        try:
            usages, last, file_finals = _read_transcript(file)
        except Exception:  # noqa: BLE001 - an unreadable file is a missing figure, not a crash
            if index == 0:
                return None
            continue
        if index == 0:
            finals = file_finals
        else:
            final = finals.get(file.stem.removeprefix("agent-"))
            if last is not None and final is not None:
                usages[last] = final
        by_message.update(usages)
    totals = {name: 0 for _, name in _USAGE_KEYS}
    for usage in by_message.values():
        for key, name in _USAGE_KEYS:
            totals[name] += _count(usage.get(key)) or 0
    if any(value >= _MAX_COUNT for value in totals.values()):
        return None
    return totals
