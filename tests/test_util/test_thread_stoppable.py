"""A cancelled caller stops its transcript-reading worker thread (#6291).

Cancelling a task does not stop a thread started by ``asyncio.to_thread``, and
``asyncio.run`` waits for every default-executor thread before the process can
exit: a whole-transcript parse cancelled at a server stop held the process open
45-90 s. ``to_thread_stoppable`` hands the worker a ``stop`` Event and sets it on
cancellation; the two whole-file readers check it as they go.
"""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import threading
import time

import pytest

from genesis.learning.procedural.struggle_detector import build_spine_and_haystack
from genesis.memory.extraction_job import _file_mentions
from genesis.util.tasks import ThreadStopped, to_thread_stoppable

_LINE = (json.dumps({"type": "user", "message": {"content": "hello there"}}) + "\n").encode()


class _StopAfter:
    """An Event stand-in that reads as set after ``n`` checks."""

    def __init__(self, n: int) -> None:
        self.n = n
        self.calls = 0

    def is_set(self) -> bool:
        self.calls += 1
        return self.calls > self.n


def test_the_parse_stops_within_one_line_of_its_flag(tmp_path, caplog):
    path = tmp_path / "t.jsonl"
    path.write_bytes(_LINE * 1000)
    stop = _StopAfter(10)
    with caplog.at_level(logging.WARNING), pytest.raises(ThreadStopped):
        build_spine_and_haystack(path, stop=stop)
    assert stop.calls == 11
    # A stop is not a parse failure: the parser's catch-all lets it through.
    assert "Failed to parse" not in caplog.text


def test_the_byte_scan_stops_at_its_next_chunk(tmp_path):
    path = tmp_path / "t.jsonl"
    path.write_bytes(b"x" * (3 << 20))  # three 1 MiB chunks, no match
    stop = _StopAfter(1)
    with pytest.raises(ThreadStopped):
        _file_mentions(path, "needle", stop=stop)
    assert stop.calls == 2


def test_without_a_flag_both_readers_behave_as_before(tmp_path):
    path = tmp_path / "t.jsonl"
    path.write_bytes(_LINE * 3)
    spine, _ = build_spine_and_haystack(path)
    assert [e["type"] for e in spine] == ["user"] * 3
    assert _file_mentions(path, "hello") is True
    assert _file_mentions(path, "absent") is False


async def test_a_cancelled_caller_sets_the_workers_flag():
    started = threading.Event()
    seen: dict[str, threading.Event] = {}

    def work(*, stop: threading.Event) -> None:
        seen["stop"] = stop
        started.set()
        stop.wait(10)

    task = asyncio.create_task(to_thread_stoppable(work))
    assert await asyncio.to_thread(started.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert seen["stop"].is_set()


async def test_a_result_and_an_error_pass_through_unchanged():
    def ok(x, *, stop):
        return x * 2

    def boom(*, stop):
        raise ValueError("boom")

    assert await to_thread_stoppable(ok, 21) == 42
    with pytest.raises(ValueError, match="boom"):
        await to_thread_stoppable(boom)


@pytest.mark.parametrize("stoppable", [True, False])
async def test_a_cancelled_parse_of_an_endless_transcript_ends_its_thread(tmp_path, stoppable):
    """The #6291 mechanism, end to end: the parser reads a FIFO that a writer
    keeps feeding, like a transcript far larger than the time left. Once the
    caller is cancelled, the worker closes the file within a second only when it
    runs through ``to_thread_stoppable``; a bare ``to_thread`` keeps reading."""
    fifo = tmp_path / "endless.jsonl"
    os.mkfifo(fifo)
    reader_gone = threading.Event()
    stop_writing = threading.Event()

    def writer() -> None:
        with open(fifo, "wb", buffering=0) as f:
            while not stop_writing.is_set():
                try:
                    f.write(_LINE * 64)
                except OSError as exc:
                    if exc.errno == errno.EPIPE:
                        reader_gone.set()
                        return
                    raise

    feeder = threading.Thread(target=writer, daemon=True)
    feeder.start()
    if stoppable:
        task = asyncio.create_task(to_thread_stoppable(build_spine_and_haystack, fifo))
    else:
        task = asyncio.create_task(asyncio.to_thread(build_spine_and_haystack, fifo))
    await asyncio.sleep(0.3)  # parsing
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    t0 = time.monotonic()
    closed = await asyncio.to_thread(reader_gone.wait, 1.0)
    try:
        if stoppable:
            assert closed, "the worker was still reading 1 s after its caller was cancelled"
            assert time.monotonic() - t0 < 1.0
        else:
            # The control: the old call shape keeps the thread reading.
            assert not closed
    finally:
        stop_writing.set()
        feeder.join(5)
