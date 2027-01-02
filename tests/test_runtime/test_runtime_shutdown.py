"""Tests for GenesisRuntime.ashutdown() — async-safe singleton teardown.

Item A from the post-round-3 handoff: ``reset()`` drops the singleton
reference without closing the prior instance's resources. ``ashutdown()``
is the async-aware alternative that tears the instance down cleanly
first, then clears the reference.

These tests use a real ``aiosqlite.connect(":memory:")`` connection
rather than a mock — a mocked test can't prove that a real resource
actually got closed, which is exactly what this fix is supposed to
guarantee.

One test specifically guards the ordering race that an earlier version
of ``ashutdown()`` had: if ``_instance`` is cleared *before* ``shutdown()``
awaits, a concurrent ``instance()`` call gets a fresh runtime instead
of the dying one. The current implementation clears the reference in
a ``finally`` block *after* shutdown completes; the regression test
asserts that a concurrent ``instance()`` call observes the dying
instance (not a new object) while teardown is in flight.
"""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import aiosqlite
import pytest

from genesis.runtime import GenesisRuntime


def test_shutdown_releases_cache_after_serving_loop_exits(tmp_path, monkeypatch, caplog) -> None:
    from genesis.memory import embedding_disk_cache
    from genesis.runtime import _core

    release = threading.Event()
    closed_on: list[int] = []
    cache = embedding_disk_cache.EmbeddingDiskCache(tmp_path, 1_000_000_000)
    monkeypatch.setattr(_core, "_EMBEDDING_CACHE_CLOSE_TIMEOUT_S", 0.01)

    async def serve_and_stop():
        await cache.call("set", "before", [1.0])
        disk, _ = embedding_disk_cache._connections[tmp_path.resolve()]
        original_set = disk.set
        original_close = disk.close
        started = asyncio.Event()
        loop = asyncio.get_running_loop()

        def stalled_set(*args, **kwargs):
            loop.call_soon_threadsafe(started.set)
            assert release.wait(10)
            return original_set(*args, **kwargs)

        def record_close():
            original_close()
            closed_on.append(threading.get_ident())

        monkeypatch.setattr(disk, "set", stalled_set)
        monkeypatch.setattr(disk, "close", record_close)
        runtime = GenesisRuntime.instance()
        runtime._bootstrapped = True
        runtime._db = conn = await aiosqlite.connect(":memory:")
        runtime._storage_embedder = SimpleNamespace(close_cache=cache.close)
        try:
            write = asyncio.create_task(cache.call("set", "pending", [2.0]))
            await asyncio.wait_for(started.wait(), timeout=3)
            await asyncio.wait_for(GenesisRuntime.ashutdown(), timeout=2)

            assert GenesisRuntime._instance is None
            assert "Embedding cache close timed out" in caplog.text
            with pytest.raises(ValueError, match="no active connection"):
                await conn.execute("SELECT 1")
            assert not write.done()
            assert tmp_path.resolve() in embedding_disk_cache._connections
        finally:
            await conn.close()

    GenesisRuntime.reset()
    try:
        asyncio.run(serve_and_stop())
        release.set()
        # The sentinel runs after the worker settles the previously stalled write.
        # No event loop remains to submit the close, and cache stays referenced.
        worker_thread = embedding_disk_cache._worker.submit(threading.get_ident).result(timeout=5)
        assert closed_on == [worker_thread]
        assert tmp_path.resolve() not in embedding_disk_cache._connections
    finally:
        release.set()
        asyncio.run(cache.close())
        GenesisRuntime.reset()


@pytest.mark.asyncio
async def test_ashutdown_closes_real_db_connection_and_clears_singleton() -> None:
    """ashutdown() on a bootstrapped-with-real-DB instance must close the
    aiosqlite connection AND clear the singleton pointer.

    Uses a real in-memory aiosqlite connection because the whole point
    of ashutdown() is to prove that real resources get closed. A mocked
    connection would pass this test trivially without exercising the
    fix.
    """
    GenesisRuntime.reset()
    rt = GenesisRuntime.instance()
    rt._db = await aiosqlite.connect(":memory:")
    rt._bootstrapped = True

    # Sanity: connection works before teardown.
    async with rt._db.execute("SELECT 1") as cursor:
        row = await cursor.fetchone()
        assert row == (1,)

    conn = rt._db
    await GenesisRuntime.ashutdown()

    # Singleton cleared.
    assert GenesisRuntime._instance is None

    # Connection closed — any further use must raise. aiosqlite raises
    # ``ValueError`` from its worker thread when the connection is
    # closed mid-operation; we accept any aiosqlite.Error or
    # ValueError/RuntimeError shape here because aiosqlite does not
    # expose a single canonical ClosedError.
    with pytest.raises((aiosqlite.Error, ValueError, RuntimeError)):
        async with conn.execute("SELECT 1") as cursor:
            await cursor.fetchone()


def test_reset_still_works_for_non_bootstrapped_instance() -> None:
    """Regression guard for the 14 sync ``reset()`` call sites.

    ``reset()`` must remain a side-effect-free no-op on a fresh
    singleton. If Item A accidentally changed its behavior, the
    autonomy / reflection / runtime test suites would break.
    """
    GenesisRuntime.reset()
    a = GenesisRuntime.instance()
    GenesisRuntime.reset()
    b = GenesisRuntime.instance()
    assert a is not b
    assert b.is_bootstrapped is False


@pytest.mark.asyncio
async def test_ashutdown_on_none_instance_is_noop() -> None:
    """ashutdown() must be safe when no singleton exists."""
    GenesisRuntime.reset()
    await GenesisRuntime.ashutdown()  # must not raise
    assert GenesisRuntime._instance is None


@pytest.mark.asyncio
async def test_ashutdown_on_non_bootstrapped_instance_clears_singleton() -> None:
    """ashutdown() on a non-bootstrapped singleton must still clear it.

    ``shutdown()`` returns early when ``_bootstrapped is False``, but
    ``ashutdown()`` must still null the class-level reference so the
    next ``instance()`` call produces a fresh object.
    """
    GenesisRuntime.reset()
    a = GenesisRuntime.instance()
    assert a.is_bootstrapped is False

    await GenesisRuntime.ashutdown()

    assert GenesisRuntime._instance is None
    b = GenesisRuntime.instance()
    assert a is not b


@pytest.mark.asyncio
async def test_ashutdown_ordering_prevents_concurrent_instance_race(
    monkeypatch,
) -> None:
    """Regression guard: an earlier ashutdown() implementation cleared
    ``_instance`` before awaiting ``shutdown()``. That opened a race
    where a concurrent ``instance()`` call during teardown got a fresh
    runtime instead of the dying one. Caught by an adversarial Codex
    review on 2026-04-10.

    The current implementation awaits ``shutdown()`` first, then clears
    ``_instance`` in a ``finally`` block. A concurrent ``instance()``
    call during teardown must therefore still return the dying
    instance — degraded but consistent with in-flight work — not a
    new object.
    """
    GenesisRuntime.reset()
    first = GenesisRuntime.instance()

    # Replace shutdown with a slow stub so we can observe the in-flight
    # window. The stub yields to the loop, giving a concurrent
    # instance() call a chance to race.
    async def slow_shutdown(self: GenesisRuntime) -> None:
        await asyncio.sleep(0.05)

    monkeypatch.setattr(GenesisRuntime, "shutdown", slow_shutdown)

    # Kick off ashutdown and immediately yield to the loop so the
    # shutdown coroutine starts awaiting.
    task = asyncio.create_task(GenesisRuntime.ashutdown())
    await asyncio.sleep(0)

    # While ashutdown is mid-flight, a concurrent instance() call must
    # still return the dying instance, NOT a fresh one.
    during_teardown = GenesisRuntime.instance()
    assert during_teardown is first, (
        "Concurrent instance() during ashutdown() returned a different "
        "object — ashutdown cleared _instance before shutdown() completed, "
        "reintroducing the ordering race caught on 2026-04-10."
    )

    await task

    # After ashutdown completes, the reference is cleared and the next
    # instance() call produces a fresh object.
    assert GenesisRuntime._instance is None
    after_teardown = GenesisRuntime.instance()
    assert after_teardown is not first


@pytest.mark.asyncio
async def test_ashutdown_clears_instance_even_when_shutdown_raises(
    monkeypatch,
) -> None:
    """If ``shutdown()`` raises unexpectedly, ``ashutdown()`` must
    still clear the singleton reference in the ``finally`` block.

    Otherwise a partially-wired runtime leaves a dangling defunct
    pointer that defeats the purpose of the next ``reset()`` /
    ``instance()`` call. Also caught by the Codex review.
    """
    GenesisRuntime.reset()
    GenesisRuntime.instance()

    async def raising_shutdown(self: GenesisRuntime) -> None:
        raise RuntimeError("simulated shutdown failure")

    monkeypatch.setattr(GenesisRuntime, "shutdown", raising_shutdown)

    # ashutdown catches and logs the exception; it must NOT propagate,
    # and the singleton reference must still be cleared.
    await GenesisRuntime.ashutdown()

    assert GenesisRuntime._instance is None


@pytest.mark.asyncio
async def test_shutdown_stops_direct_session_runner_before_db_close() -> None:
    """Review P2 ordering guard: the direct-session runner's in-flight tasks
    are cancelled-and-awaited while the DB connection is still OPEN — that's
    the whole point (the CancelledError handler persists terminal status).
    The fake runner proves it by using the DB inside its shutdown()."""
    GenesisRuntime.reset()
    rt = GenesisRuntime.instance()
    rt._db = await aiosqlite.connect(":memory:")
    rt._bootstrapped = True

    db_was_usable: list[bool] = []

    class _FakeRunner:
        async def shutdown(self) -> int:
            try:
                async with rt._db.execute("SELECT 1") as cursor:
                    db_was_usable.append((await cursor.fetchone()) == (1,))
            except Exception:
                db_was_usable.append(False)
            return 0

    rt._direct_session_runner = _FakeRunner()
    try:
        await GenesisRuntime.ashutdown()
    finally:
        GenesisRuntime.reset()

    assert db_was_usable == [True], (
        "runner.shutdown() must run BEFORE the DB closes"
    )


@pytest.mark.asyncio
async def test_stop_outbound_senders_stops_worker() -> None:
    """stop_outbound_senders() must stop the outreach recovery worker so a late
    retry can't fire through a Telegram send client the host is about to close
    (the 2026-07-15 Sentinel-approval discard)."""
    from unittest.mock import AsyncMock, MagicMock

    GenesisRuntime.reset()
    rt = GenesisRuntime.instance()
    worker = MagicMock()
    worker.stop = AsyncMock()
    rt._outreach_recovery_worker = worker

    await rt.stop_outbound_senders()

    worker.stop.assert_awaited_once()
    GenesisRuntime.reset()


@pytest.mark.asyncio
async def test_stop_outbound_senders_noop_when_worker_absent() -> None:
    """When outreach init never ran, the attribute is unset — getattr(None)
    must make this a safe no-op, never an AttributeError."""
    GenesisRuntime.reset()
    rt = GenesisRuntime.instance()
    # Ensure the attribute is genuinely absent.
    if hasattr(rt, "_outreach_recovery_worker"):
        delattr(rt, "_outreach_recovery_worker")

    await rt.stop_outbound_senders()  # must not raise
    GenesisRuntime.reset()


@pytest.mark.asyncio
async def test_stop_outbound_senders_swallows_worker_error() -> None:
    """A failing worker.stop() must never block or crash shutdown."""
    from unittest.mock import AsyncMock, MagicMock

    GenesisRuntime.reset()
    rt = GenesisRuntime.instance()
    worker = MagicMock()
    worker.stop = AsyncMock(side_effect=RuntimeError("boom"))
    rt._outreach_recovery_worker = worker

    await rt.stop_outbound_senders()  # must not raise
    worker.stop.assert_awaited_once()
    GenesisRuntime.reset()


# ── Clean stop and quarantine (genesis.db.clean_stop) ─────────────────────────


@pytest.mark.asyncio
async def test_a_clean_db_close_is_flagged_for_the_clean_stop_record(monkeypatch) -> None:
    monkeypatch.setattr("genesis.db.integrity.database_is_quarantined", lambda path: False)
    GenesisRuntime.reset()
    rt = GenesisRuntime.instance()
    rt._db = await aiosqlite.connect(":memory:")
    rt._bootstrapped = True
    try:
        assert rt._db_closed_ok is False
        await rt.shutdown()
        assert rt._db_closed_ok is True
    finally:
        GenesisRuntime.reset()


@pytest.mark.asyncio
async def test_a_failed_db_close_is_not_a_clean_stop(monkeypatch) -> None:
    monkeypatch.setattr("genesis.db.integrity.database_is_quarantined", lambda path: False)
    GenesisRuntime.reset()
    rt = GenesisRuntime.instance()

    class _FailingDb:
        async def close(self):
            raise OSError("disk gone")

    rt._db = _FailingDb()
    rt._bootstrapped = True
    try:
        await rt.shutdown()
        assert rt._db_closed_ok is False
    finally:
        GenesisRuntime.reset()
# ── The final discard-count flush (#4511) ─────────────────────────────────


class _ClosingDb:
    """Stands in for the shared connection: has a file path, records close."""

    def __init__(self, path, order, *, fail=False):
        self._db_path = path
        self._order = order
        self._fail = fail

    async def close(self):
        self._order.append("close")
        if self._fail:
            raise OSError("disk gone")


@pytest.mark.asyncio
@pytest.mark.parametrize("close_fails", [False, True])
async def test_shutdown_flushes_the_discard_counts_after_closing_the_db(
    monkeypatch, tmp_path, close_fails
) -> None:
    from genesis.db import write_counts

    monkeypatch.setattr("genesis.db.integrity.database_is_quarantined", lambda path: False)
    order: list = []

    async def fake_flush(path, *, process, reraise=False, lock_wait_ms=None):
        order.append(("flush", path, process))
        return 0

    monkeypatch.setattr(write_counts, "flush", fake_flush)
    GenesisRuntime.reset()
    rt = GenesisRuntime.instance()
    rt._db = _ClosingDb(tmp_path / "genesis.db", order, fail=close_fails)
    rt._bootstrapped = True
    try:
        await rt.shutdown()
    finally:
        GenesisRuntime.reset()
    assert order == ["close", ("flush", tmp_path / "genesis.db", "server")]


@pytest.mark.asyncio
async def test_a_failing_shutdown_flush_never_raises_out_of_shutdown(monkeypatch, tmp_path) -> None:
    from genesis.db import write_counts

    monkeypatch.setattr("genesis.db.integrity.database_is_quarantined", lambda path: False)

    async def broken_flush(path, *, process, reraise=False, lock_wait_ms=None):
        raise RuntimeError("flush broke")

    monkeypatch.setattr(write_counts, "flush", broken_flush)
    GenesisRuntime.reset()
    rt = GenesisRuntime.instance()
    rt._db = _ClosingDb(tmp_path / "genesis.db", [])
    rt._bootstrapped = True
    try:
        await rt.shutdown()
        assert rt._db_closed_ok is True
        assert rt._bootstrapped is False
    finally:
        GenesisRuntime.reset()


@pytest.mark.asyncio
async def test_the_shutdown_flush_is_bounded(monkeypatch, tmp_path, caplog) -> None:
    import logging

    from genesis.db import write_counts

    monkeypatch.setattr("genesis.db.integrity.database_is_quarantined", lambda path: False)
    monkeypatch.setattr(write_counts, "FLUSH_LIMIT_S", 0.2)
    monkeypatch.setattr(write_counts, "enabled", lambda: True)
    write_counts.record("discarded", "close", "a:f", rows=1)

    async def stalled_flush(path, *, process, reraise=False, lock_wait_ms=None):
        await asyncio.sleep(3600)

    monkeypatch.setattr(write_counts, "flush", stalled_flush)
    GenesisRuntime.reset()
    rt = GenesisRuntime.instance()
    rt._db = _ClosingDb(tmp_path / "genesis.db", [])
    rt._bootstrapped = True
    try:
        with caplog.at_level(logging.WARNING, logger="genesis.db.write_counts"):
            await asyncio.wait_for(rt.shutdown(), 10)
    finally:
        GenesisRuntime.reset()
        write_counts._reset()
    assert "1 event(s) left in memory and lost at exit" in caplog.text


@pytest.mark.asyncio
async def test_an_in_memory_db_is_not_flushed(monkeypatch) -> None:
    from genesis.db import write_counts

    monkeypatch.setattr("genesis.db.integrity.database_is_quarantined", lambda path: False)
    calls = []

    async def fake_flush(path, *, process, reraise=False, lock_wait_ms=None):
        calls.append(path)
        return 0

    monkeypatch.setattr(write_counts, "flush", fake_flush)
    GenesisRuntime.reset()
    rt = GenesisRuntime.instance()
    rt._db = await aiosqlite.connect(":memory:")
    rt._bootstrapped = True
    try:
        await rt.shutdown()
    finally:
        GenesisRuntime.reset()
    assert calls == []
