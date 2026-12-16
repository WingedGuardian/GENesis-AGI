"""SerializedConnection.progress(): how long the current statement has run, and
how long since one finished, readable from another thread.

The watchdog uses it (through the liveness route) to tell a server busy on a
long query, whose awareness tick is queued behind it, from a dead one.
"""

from __future__ import annotations

import asyncio
import threading

import aiosqlite
import pytest

from genesis.db.connection import SerializedConnection

_SLOW = (
    "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 3000000) "
    "SELECT count(*) FROM c"
)


async def _conn() -> SerializedConnection:
    return SerializedConnection(await aiosqlite.connect(":memory:"))


@pytest.mark.asyncio()
async def test_a_fresh_connection_is_not_busy_and_has_finished_nothing():
    db = await _conn()
    try:
        assert db.progress() == {"busy_s": 0.0, "last_done_age_s": None}
    finally:
        await db.close()


@pytest.mark.asyncio()
async def test_a_finished_statement_stamps_progress_and_clears_busy():
    db = await _conn()
    try:
        await db.execute("SELECT 1")
        p = db.progress()
        assert p["busy_s"] == 0.0
        assert p["last_done_age_s"] is not None and p["last_done_age_s"] < 5
    finally:
        await db.close()


@pytest.mark.asyncio()
async def test_a_failed_statement_still_counts_as_progress():
    db = await _conn()
    try:
        with pytest.raises(aiosqlite.Error):
            await db.execute("SELECT * FROM no_such_table")
        assert db.progress()["last_done_age_s"] is not None
    finally:
        await db.close()


@pytest.mark.asyncio()
async def test_a_running_statement_reads_as_busy_from_another_thread():
    """Read the way the liveness route reads it: from a non-loop thread, while
    the statement holds the connection's lock."""
    db = await _conn()
    try:
        seen: list[float] = []
        stop = threading.Event()

        def _sample():
            while not stop.is_set():
                seen.append(db.progress()["busy_s"])
                stop.wait(0.02)

        sampler = threading.Thread(target=_sample)
        sampler.start()
        try:
            await db.execute(_SLOW)
        finally:
            stop.set()
            sampler.join(5)
        assert max(seen) > 0.0, f"never saw the statement as busy: {seen[:5]}"
        assert db.progress()["busy_s"] == 0.0
    finally:
        await db.close()


@pytest.mark.asyncio()
async def test_a_cancelled_statement_is_not_progress():
    """A cancelled statement keeps running on the worker thread: not progress."""
    db = await _conn()
    try:
        task = asyncio.create_task(db.execute(_SLOW))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert db.progress()["last_done_age_s"] is None
    finally:
        await db.close()


_ROWS = (
    "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 2000000) "
    "SELECT x FROM c WHERE x % 1000 = 0"
)


@pytest.mark.asyncio()
async def test_a_running_fetch_reads_as_busy_and_its_end_is_progress():
    """A many-row SELECT does most of its work in fetchall, outside the lock."""
    db = await _conn()
    try:
        cur = await db.execute(_ROWS)
        before = db._last_done_at
        seen: list[float] = []
        stop = threading.Event()

        def _sample():
            while not stop.is_set():
                seen.append(db.progress()["busy_s"])
                stop.wait(0.02)

        sampler = threading.Thread(target=_sample)
        sampler.start()
        try:
            rows = await cur.fetchall()
        finally:
            stop.set()
            sampler.join(5)
        assert len(rows) == 2000
        assert max(seen) > 0.0, f"never saw the fetch as busy: {seen[:5]}"
        assert db.progress()["busy_s"] == 0.0
        assert db._last_done_at > before
    finally:
        await db.close()


@pytest.mark.asyncio()
async def test_a_cancelled_fetch_is_not_progress():
    db = await _conn()
    try:
        cur = await db.execute(_ROWS)
        before = db._last_done_at
        task = asyncio.create_task(cur.fetchall())
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert db._last_done_at == before
    finally:
        await db.close()
