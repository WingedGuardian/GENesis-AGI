"""Exercise the actual disk-cache boundary with a concurrent loop heartbeat."""

import asyncio
import sqlite3
import threading
from unittest.mock import AsyncMock

import diskcache
import pytest

from genesis.memory.embeddings import EmbeddingProvider


@pytest.mark.parametrize("operation", ["get", "set"])
async def test_embed_does_not_block_the_loop(tmp_path, monkeypatch, operation):
    provider = EmbeddingProvider(backends=[], cache_dir=tmp_path)
    monkeypatch.setattr(provider, "_embed_remote", AsyncMock(return_value=[1.0]))
    original = getattr(diskcache.Cache, operation)
    entered = threading.Event()
    release = threading.Event()
    released_by_heartbeat = False

    def blocked(cache, *args, **kwargs):
        # In the inline control the heartbeat cannot run. The watchdog keeps
        # that assertion failure bounded even when the loop is blocked.
        watchdog = threading.Timer(2, release.set)
        watchdog.start()
        entered.set()
        try:
            assert release.wait(4)
        finally:
            watchdog.cancel()
        return original(cache, *args, **kwargs)

    async def heartbeat():
        nonlocal released_by_heartbeat
        while not entered.is_set():
            await asyncio.sleep(0)
        for _ in range(3):
            await asyncio.sleep(0)
        released_by_heartbeat = not release.is_set()
        release.set()

    monkeypatch.setattr(diskcache.Cache, operation, blocked)
    try:
        beats = asyncio.create_task(heartbeat())
        assert await provider.embed("synthetic text") == [1.0]
        await asyncio.wait_for(beats, timeout=2)
        assert released_by_heartbeat
    finally:
        release.set()
        result = provider.close_cache()
        if asyncio.iscoroutine(result):
            await result


async def test_cancelled_disk_writes_keep_physical_order_and_close_drains(tmp_path, monkeypatch):
    provider = EmbeddingProvider(backends=[], cache_dir=tmp_path)
    entered = threading.Event()
    release = threading.Event()
    writes = []
    original = diskcache.Cache.set

    def blocking_set(cache, key, vector, *args, **kwargs):
        writes.append(vector)
        if vector == [1.0]:
            entered.set()
            assert release.wait(5)
        return original(cache, key, vector, *args, **kwargs)

    monkeypatch.setattr(diskcache.Cache, "set", blocking_set)
    old = asyncio.create_task(provider._cache_put("key", [1.0]))
    try:
        assert await asyncio.to_thread(entered.wait, 4)
        old.cancel()
        with pytest.raises(asyncio.CancelledError):
            await old

        waiting = asyncio.create_task(provider._cache_put("key", [2.0]))
        await asyncio.sleep(0)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting

        latest = asyncio.create_task(provider._cache_put("key", [3.0]))
        await asyncio.sleep(0)
        close = asyncio.create_task(provider.close_cache())
        await asyncio.sleep(0)
        assert not latest.done()
        assert not close.done()
        assert writes == [[1.0]]
    finally:
        release.set()
        await provider.close_cache()
    await latest
    await close
    assert writes == [[1.0], [3.0]]

    reader = EmbeddingProvider(backends=[], cache_dir=tmp_path)
    try:
        assert await reader.embed("key") == [3.0]
    finally:
        await reader.close_cache()


async def test_a_disk_read_cannot_promote_over_a_newer_write(tmp_path, monkeypatch):
    provider = EmbeddingProvider(backends=[], cache_dir=tmp_path)
    entered = asyncio.Event()
    release = asyncio.Event()
    other_key = provider._cache_key("other")

    async def disk_call(operation, key, *_args):
        if operation == "get":
            if key == other_key:
                return [2.0]
            entered.set()
            await release.wait()
            return [1.0]
        return True

    monkeypatch.setattr(provider._disk_cache, "call", disk_call)
    reading = asyncio.create_task(provider.embed("key"))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        assert await provider.embed("other") == [2.0]
        await provider._cache_put("key", [3.0])
    finally:
        release.set()
        await reading
        await provider.close_cache()
    assert provider._cache[provider._cache_key("key")][0] == [3.0]
    assert other_key in provider._cache


@pytest.mark.parametrize(
    "value, expected",
    [(None, 1_000_000_000), (2_000_000, 2_000_000), (2**63, 1_000_000_000)],
)
async def test_cache_size_setting_reaches_disk(tmp_path, monkeypatch, value, expected):
    from genesis import env

    memory = {} if value is None else {"embedding_cache_size_bytes": value}
    monkeypatch.setattr(env, "_local_section", lambda _: memory)
    provider = EmbeddingProvider(backends=[], cache_dir=tmp_path)
    try:
        await provider._cache_put("key", [1.0])
    finally:
        await provider.close_cache()
    with sqlite3.connect(tmp_path / "cache.db") as db:
        (limit,) = db.execute("SELECT value FROM Settings WHERE key = 'size_limit'").fetchone()
    assert limit == expected
