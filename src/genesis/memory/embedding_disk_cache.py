"""Shared, thread-owned disk tier for the embedding cache."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import weakref
from collections import deque
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Lock
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import diskcache

logger = logging.getLogger(__name__)


@dataclass(eq=False)
class _CloseTurn:
    operation: Callable[[], None]
    outcome: Future[None] = field(default_factory=Future)
    claim: Future[None] = field(default_factory=Future)


_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="embedding-disk-cache")
# Only the first ticket can submit disk I/O. Other callers wait on their own
# loops. Close tickets stay in order even when the requesting loop exits.
_turns: deque[Future[None] | _CloseTurn] = deque()
_turns_lock = Lock()


def _next_turn(turn: Future[None] | _CloseTurn) -> Future[None] | _CloseTurn | None:
    with _turns_lock:
        was_first = _turns[0] is turn
        _turns.remove(turn)
        return _turns[0] if was_first and _turns else None


def _wake_turn(turn: Future[None] | _CloseTurn | None, *, on_worker: bool = False) -> None:
    while isinstance(turn, _CloseTurn):
        if not on_worker:
            try:
                _worker.submit(_wake_turn, turn, on_worker=True)
            except BaseException as exc:
                # A submit that raised after enqueue must not run twice.
                if turn.claim.cancel():
                    logger.warning("Could not submit embedding cache close", exc_info=True)
                    turn.outcome.set_exception(exc)
                    turn = _next_turn(turn)
                    continue
            return
        if not turn.claim.set_running_or_notify_cancel():
            return
        try:
            try:
                turn.operation()
            finally:
                _close_abandoned_leases()
        except BaseException as exc:
            logger.warning("Embedding cache worker could not close a lease", exc_info=True)
            turn.outcome.set_exception(exc)
        else:
            turn.outcome.set_result(None)
        turn = _next_turn(turn)
    if turn is not None:
        turn.set_result(None)


def _release_turn(turn: Future[None], *, on_worker: bool = False) -> None:
    _wake_turn(_next_turn(turn), on_worker=on_worker)


async def _disk_call(operation: Callable[[], object]) -> object:
    turn: Future[None] = Future()
    with _turns_lock:
        if not _turns:
            turn.set_result(None)
        _turns.append(turn)
    try:
        if not turn.done():
            await asyncio.shield(asyncio.wrap_future(turn))
    except BaseException:
        _release_turn(turn)
        raise

    # The waiter can leave immediately on cancellation. SQLite retains the
    # turn until the physical operation finishes.
    work: Future[object] = Future()

    def execute() -> None:
        if not work.set_running_or_notify_cancel():
            return
        try:
            try:
                result = operation()
            finally:
                # A submitted first use can establish a lease after its owner
                # was cancelled and queued for cleanup. Retire it afterwards.
                _close_abandoned_leases()
            work.set_result(result)
        except BaseException as exc:
            work.set_exception(exc)
        finally:
            _release_turn(turn, on_worker=True)

    try:
        _worker.submit(execute)
    except BaseException:
        # Submission can raise after enqueue. An unstarted wrapper then has
        # no authority to touch SQLite. A started wrapper still owns its turn.
        if work.cancel():
            _release_turn(turn)
        raise
    wrapped = asyncio.wrap_future(work)
    try:
        return await asyncio.shield(wrapped)
    except asyncio.CancelledError:
        wrapped.add_done_callback(lambda done: done.exception())
        raise


def _open_cache(directory: Path, size_limit: int) -> diskcache.Cache:
    import diskcache
    import diskcache.core

    class JSONDisk(diskcache.Disk):
        """Serialize vectors as JSON and treat legacy pickle entries as misses."""

        def store(self, value, read, key=diskcache.core.UNKNOWN):
            if isinstance(value, (list, dict)):
                value = json.dumps(value)
            return super().store(value, read, key=key)

        def fetch(self, mode, filename, value, read):
            if mode == diskcache.core.MODE_PICKLE:
                return None
            data = super().fetch(mode, filename, value, read)
            if isinstance(data, str):
                with suppress(ValueError):
                    return json.loads(data)
            return data

    return diskcache.Cache(str(directory), size_limit=size_limit, disk=JSONDisk)


# Only the worker touches connection objects and their lease counts.
_connections: dict[Path, tuple[diskcache.Cache, int]] = {}
_abandoned_leases: SimpleQueue[_CacheLease] = SimpleQueue()


def _close_abandoned_leases() -> None:
    while True:
        try:
            lease = _abandoned_leases.get_nowait()
        except Empty:
            return
        try:
            lease.close()
        except Exception:
            logger.warning("Failed to close an abandoned embedding cache lease", exc_info=True)


class _CacheLease:
    def __init__(self, path: Path, size_limit: int) -> None:
        self.path = path
        self.size_limit = size_limit
        self.directory: Path | None = None
        self.unavailable = False
        self.size = 0
        self.next_sample = 0.0

    def _open(self) -> None:
        directory = self.path.resolve()
        if directory in _connections:
            cache, refs = _connections[directory]
        else:
            cache = _open_cache(directory, self.size_limit)
            refs = 0
        _connections[directory] = (cache, refs + 1)
        self.directory = directory

    def call(self, method: str, args: tuple[Any, ...]) -> tuple[Any, int]:
        if self.unavailable:
            return None, 0
        if self.directory is None:
            try:
                self._open()
            except Exception:
                self.unavailable = True
                logger.warning("Failed to initialize embedding disk cache, using L1 only", exc_info=True)
                return None, 0
        cache, _ = _connections[self.directory]
        value = getattr(cache, method)(*args)
        now = time.monotonic()
        if now >= self.next_sample:
            self.next_sample = now + 60
            try:
                self.size = len(cache)
            except Exception:
                logger.debug("Could not sample embedding disk cache size", exc_info=True)
        return value, self.size

    def close(self) -> None:
        if self.directory is None:
            return
        directory, self.directory = self.directory, None
        cache, refs = _connections[directory]
        if refs == 1:
            del _connections[directory]
            cache.close()
        else:
            _connections[directory] = (cache, refs - 1)

class EmbeddingDiskCache:
    """Provider-owned lease and loop-side snapshot of the shared disk tier."""

    def __init__(self, path: Path, size_limit: int) -> None:
        self._lease = _CacheLease(path, size_limit)
        self._finalizer: weakref.finalize | None = None
        self._closing: Future[None] | None = None
        self.size = 0

    async def call(self, method: str, *args: Any) -> Any:
        if self._closing is not None:
            return None
        if self._finalizer is None:
            # Collection can run inside executor submission. The reentrant
            # queue lets the existing worker close this lease on its next turn.
            self._finalizer = weakref.finalize(self, _abandoned_leases.put, self._lease)
            self._finalizer.atexit = False
        lease = self._lease
        value, size = await _disk_call(lambda: lease.call(method, args))
        if self._closing is None:
            self.size = size
        return value

    async def close(self) -> None:
        if self._closing is None:
            # Retain the wrapper until the ordered close so its weakref
            # finalizer cannot retire this lease before earlier operations.
            turn = _CloseTurn(lambda: self._lease.close())
            self._closing = turn.outcome
            with _turns_lock:
                ready = not _turns
                _turns.append(turn)
            if ready:
                _wake_turn(turn)
        observer = asyncio.wrap_future(self._closing)
        try:
            await asyncio.shield(observer)
        except asyncio.CancelledError:
            observer.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)
            raise
        if self._finalizer is not None:
            self._finalizer.detach()
        self.size = 0
