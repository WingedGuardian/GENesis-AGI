"""P4 (#1753): the embedding chain honours a caller's deadline.

With a deadline, each backend attempt gets the time that is left, an attempt
cut by it is recorded as that backend's failure, and the chain raises
``EmbeddingDeadlineExceeded`` without announcing that every backend is down.
Without a deadline nothing changes. The recall path adds three sub-timers and
one WARNING for a slow embed.
"""

from __future__ import annotations

import asyncio
import logging
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from genesis.memory import retrieval
from genesis.memory.embeddings import (
    EmbeddingDeadlineExceeded,
    EmbeddingProvider,
    EmbeddingUnavailableError,
)
from genesis.memory.query_embedding import prepare_recall_query
from genesis.memory.retrieval import HybridRetriever

_VEC = [0.1] * 8


class _Backend:
    """A backend whose answer waits on a gate, or raises."""

    vector_space = "test-space"

    def __init__(self, name: str, *, error: Exception | None = None):
        self.name = name
        self.calls = 0
        self.gate = asyncio.Event()
        self.gate.set()
        self.error = error

    async def embed(self, text: str) -> list[float]:
        self.calls += 1
        await self.gate.wait()
        if self.error is not None:
            raise self.error
        return list(_VEC)

    async def is_available(self) -> bool:
        return True


class _Tracker:
    def __init__(self):
        self.rows: list[tuple[str, bool]] = []

    def record(self, name, *, latency_ms, success, cache_hit=False):
        self.rows.append((name, success))


class _Bus:
    def __init__(self):
        self.events: list[str] = []

    async def emit(self, _subsystem, _severity, event_type, _message):
        self.events.append(event_type)


def _provider(*backends, tracker=None, bus=None):
    return EmbeddingProvider(
        backends=list(backends), activity_tracker=tracker, event_bus=bus, cache_dir=None
    )


# --- the chain under a deadline --------------------------------------------------


async def test_a_stalled_backend_is_cut_at_the_deadline_and_counted_as_its_failure():
    first, second = _Backend("first"), _Backend("second")
    first.gate.clear()
    tracker, bus = _Tracker(), _Bus()
    p = _provider(first, second, tracker=tracker, bus=bus)
    limits: list[float] = []
    real_timeout = asyncio.timeout

    def _spy(delay):
        limits.append(delay)
        return real_timeout(delay)

    t0 = time.monotonic()
    with (
        patch("genesis.memory.embeddings.asyncio.timeout", new=_spy),
        pytest.raises(EmbeddingDeadlineExceeded),
    ):
        await asyncio.wait_for(p.embed("stalled", deadline=t0 + 0.3), 10)
    assert time.monotonic() - t0 < 2.5  # cut at 0.3 s; generous for a loaded box
    # Exact, not wall-clock: the attempt was given the time left to the deadline.
    assert len(limits) == 1 and 0 < limits[0] <= 0.3
    assert first.calls == 1
    assert p._consecutive_backend_failures["first"] == 1
    # The activity tracker is shared with the storage embedder and feeds the
    # dashboard's health display: a caller's deadline is not written there.
    assert tracker.rows == []
    # No time was left, so the second backend was never tried or blamed.
    assert second.calls == 0
    assert "second" not in p._consecutive_backend_failures
    # A deadline is not evidence that every backend is down.
    assert "embedding.failed" not in bus.events
    first.gate.set()


async def test_no_backend_is_tried_or_blamed_once_the_deadline_has_passed():
    """The deadline can already be behind us when the chain starts (a slow
    cache read): a backend that got no time is not called and not counted."""
    first = _Backend("first")
    tracker = _Tracker()
    p = _provider(first, tracker=tracker)
    with pytest.raises(EmbeddingDeadlineExceeded):
        await asyncio.wait_for(p.embed("late", deadline=time.monotonic() - 1.0), 10)
    assert first.calls == 0
    assert p._consecutive_backend_failures == {}
    assert tracker.rows == []


async def test_a_cut_on_the_last_backend_is_a_deadline_not_a_chain_failure():
    """With no backend left to try, the chain must still say the time ran out,
    not that every backend failed."""
    only = _Backend("only")
    only.gate.clear()
    bus = _Bus()
    p = _provider(only, bus=bus)
    with pytest.raises(EmbeddingDeadlineExceeded):
        await asyncio.wait_for(p.embed("stalled", deadline=time.monotonic() + 0.2), 10)
    assert "embedding.failed" not in bus.events
    assert p._consecutive_backend_failures["only"] == 1
    only.gate.set()


async def test_a_deadline_error_is_an_unavailable_error_for_existing_callers():
    first = _Backend("first")
    first.gate.clear()
    p = _provider(first)
    with pytest.raises(EmbeddingUnavailableError):
        await asyncio.wait_for(p.embed("stalled", deadline=time.monotonic() + 0.1), 10)
    first.gate.set()


async def test_the_chain_still_advances_inside_the_deadline():
    first = _Backend("first", error=RuntimeError("down"))
    second = _Backend("second")
    tracker, bus = _Tracker(), _Bus()
    p = _provider(first, second, tracker=tracker, bus=bus)
    assert await p.embed("ok", deadline=time.monotonic() + 30.0) == _VEC
    assert first.calls == 1 and second.calls == 1
    assert "embedding.fallback" in bus.events
    # A backend that failed by itself is still recorded in the tracker.
    assert tracker.rows == [("first", False), ("second", True)]


async def test_every_backend_failing_by_itself_is_still_announced_under_a_deadline():
    first = _Backend("first", error=RuntimeError("down"))
    second = _Backend("second", error=RuntimeError("down too"))
    bus = _Bus()
    p = _provider(first, second, bus=bus)
    with pytest.raises(EmbeddingUnavailableError) as raised:
        await p.embed("down", deadline=time.monotonic() + 30.0)
    assert not isinstance(raised.value, EmbeddingDeadlineExceeded)
    assert "embedding.failed" in bus.events


async def test_without_a_deadline_a_slow_backend_is_waited_for():
    first = _Backend("first")
    first.gate.clear()
    p = _provider(first)
    with patch("genesis.memory.embeddings.asyncio.timeout") as bound:
        task = asyncio.ensure_future(p.embed("slow"))
        await asyncio.sleep(0.2)
        assert not task.done()
        first.gate.set()
        assert await task == _VEC
    bound.assert_not_called()


# --- the sub-timers ---------------------------------------------------------------


async def test_the_sink_splits_the_embed_into_cache_read_provider_and_cache_write():
    p = _provider(_Backend("first"))
    sink: dict = {}
    await p.embed("fresh", sink=sink)
    assert set(sink) == {"embed_cache_get_ms", "embed_remote_ms", "embed_cache_put_ms"}
    assert all(isinstance(v, float) and v >= 0 for v in sink.values())
    again: dict = {}
    await p.embed("fresh", sink=again)
    assert set(again) == {"embed_cache_get_ms"}  # served from the cache: no provider call


async def test_the_sink_times_a_provider_call_that_was_cut():
    first = _Backend("first")
    first.gate.clear()
    sink: dict = {}
    with pytest.raises(EmbeddingDeadlineExceeded):
        await asyncio.wait_for(
            _provider(first).embed("stalled", deadline=time.monotonic() + 0.1, sink=sink), 10
        )
    assert "embed_remote_ms" in sink and "embed_cache_put_ms" not in sink  # nothing to cache
    first.gate.set()


# --- the recall path --------------------------------------------------------------


def _retriever(provider):
    db = MagicMock(spec_set=["execute", "execute_fetchall", "commit"])
    db.execute = AsyncMock()
    db.execute_fetchall = AsyncMock(return_value=[])
    db.commit = AsyncMock()
    return HybridRetriever(embedding_provider=provider, qdrant_client=MagicMock(), db=db)


async def _decision(retriever, query="test query"):
    """The privacy decision, retried outside any timed window (its own limit is
    0.25 s, which a loaded box can exceed)."""
    for _ in range(40):
        made = await prepare_recall_query(query, retriever._db)
        if made.outbound is not None:
            return made
    raise AssertionError(f"the privacy check never passed: {made.reason}")


async def test_recall_embed_without_a_deadline_calls_the_provider_as_on_main():
    seen: list[tuple] = []

    class _Strict:
        async def embed(self, text):  # main's signature: no keyword arguments
            seen.append((text,))
            return list(_VEC)

    r = _retriever(_Strict())
    assert await r._embed_query(await _decision(r)) == (_VEC, True)
    assert seen == [("test query",)]


async def test_recall_embed_forwards_the_deadline_and_reports_a_cut():
    first = _Backend("first")
    first.gate.clear()
    r = _retriever(_provider(first))
    made = await _decision(r)
    sink: dict = {}
    t0 = time.monotonic()
    cut = await asyncio.wait_for(r._embed_query(made, deadline=t0 + 0.2, sink=sink), 10)
    assert cut == (None, False)
    assert time.monotonic() - t0 < 2.5
    assert sink["embed_deadline_hit"] is True
    first.gate.set()


async def test_a_slow_recall_embed_logs_one_warning(caplog):
    backend = _Backend("first")
    r = _retriever(_provider(backend))
    made = await _decision(r)

    async def _slow(text):
        await asyncio.sleep(0.1)
        return list(_VEC)

    backend.embed = _slow
    with (
        patch.object(retrieval, "_SLOW_RECALL_EMBED_S", 0.05),
        caplog.at_level(logging.WARNING, logger="genesis.memory.retrieval"),
    ):
        assert await r._embed_query(made, sink={}) == (_VEC, True)
    slow = [rec for rec in caplog.records if "Recall embed took" in rec.getMessage()]
    assert len(slow) == 1 and slow[0].levelno == logging.WARNING


async def test_a_slow_recall_embed_without_a_budget_logs_nothing_new(caplog):
    """No sink means no budget (the setting is off): that path is unchanged."""
    backend = _Backend("first")
    r = _retriever(_provider(backend))
    made = await _decision(r)

    async def _slow(text):
        await asyncio.sleep(0.1)
        return list(_VEC)

    backend.embed = _slow
    with (
        patch.object(retrieval, "_SLOW_RECALL_EMBED_S", 0.05),
        caplog.at_level(logging.WARNING, logger="genesis.memory.retrieval"),
    ):
        assert await r._embed_query(made) == (_VEC, True)
    assert not [rec for rec in caplog.records if rec.name == "genesis.memory.retrieval"]


async def test_a_fast_recall_embed_logs_no_warning(caplog):
    r = _retriever(_provider(_Backend("first")))
    made = await _decision(r)
    with caplog.at_level(logging.WARNING, logger="genesis.memory.retrieval"):
        assert await r._embed_query(made, sink={}) == (_VEC, True)
    assert not [rec for rec in caplog.records if "Recall embed took" in rec.getMessage()]


async def test_a_recall_embed_cut_at_its_deadline_logs_one_warning(caplog):
    first = _Backend("first")
    first.gate.clear()
    r = _retriever(_provider(first))
    made = await _decision(r)
    with caplog.at_level(logging.WARNING, logger="genesis.memory.retrieval"):
        await asyncio.wait_for(
            r._embed_query(made, deadline=time.monotonic() + 0.1, sink={}), 10
        )
    warned = [rec for rec in caplog.records if rec.name == "genesis.memory.retrieval"]
    assert len(warned) == 1 and "deadline" in warned[0].getMessage()
    first.gate.set()


# --- through recall, with the real provider ------------------------------------------


async def test_ollama_style_retry_stays_inside_the_deadline():
    """The local backend retries once after a read timeout, sleeping 1 s first.
    Under a deadline that retry is inside the bound, not after it."""
    import httpx

    from genesis.memory.embeddings import OllamaBackend

    client = MagicMock()
    client.post = AsyncMock(side_effect=httpx.ReadTimeout("slow"))
    backend = OllamaBackend("http://203.0.113.7:11434", client=client)
    p = EmbeddingProvider(backends=[backend], cache_dir=None)
    t0 = time.monotonic()
    with pytest.raises(EmbeddingDeadlineExceeded):
        await asyncio.wait_for(p.embed("retry", deadline=t0 + 0.3), 10)
    assert time.monotonic() - t0 < 0.95  # cut inside the 1 s pause before the retry
    assert client.post.await_count == 1


async def test_a_stalled_backend_under_recalls_deadline_returns_keyword_results():
    """A-5 end to end: the real provider with a stalled backend, through
    ``recall`` with deadlines. The embed is cut at its own deadline and counted
    against the backend; the keyword lane, slower than the lanes deadline here,
    is still waited for and its results come back."""
    from genesis.memory.retrieval import RecallDeadlines

    first = _Backend("first")
    first.gate.clear()
    provider = _provider(first)
    r = _retriever(provider)
    fts_gate = asyncio.Event()

    async def _search_ranked(db, **kwargs):
        await fts_gate.wait()
        return [
            {
                "memory_id": "kw-1",
                "content": "keyword hit",
                "source_type": "memory",
                "collection": "episodic_memory",
                "rank": -1.0,
            }
        ]

    async def _no_events(query, intent, limit):
        return []

    r._gather_event_candidates = _no_events
    made = await _decision(r)
    stats: dict = {}
    with (
        patch("genesis.memory.retrieval.qdrant_ops"),
        patch("genesis.memory.retrieval.memory_crud") as crud,
        patch("genesis.memory.retrieval.memory_links") as links,
        patch("genesis.memory.retrieval.expand_query", new=AsyncMock(return_value="test query")),
    ):
        crud.search_ranked = AsyncMock(side_effect=_search_ranked)
        crud.batch_created_at = AsyncMock(return_value={})
        links.batch_link_counts = AsyncMock(return_value={})
        links.inter_candidate_links = AsyncMock(return_value=[])
        now = time.monotonic()
        task = asyncio.ensure_future(
            r.recall(
                "test query",
                prepared=made,
                limit=5,
                source="episodic",
                stats=stats,
                defer_side_effects=True,
                rerank=False,
                deadlines=RecallDeadlines(lanes=now + 0.4, final=now + 5.0),
            )
        )
        try:
            for _ in range(200):  # the cut is due at 0.3 s; allow a loaded box 10 s
                if stats.get("embed_deadline_hit"):
                    break
                await asyncio.sleep(0.05)
            assert stats.get("embed_deadline_hit") is True
            await asyncio.sleep(max(0.0, now + 0.7 - time.monotonic()))
            # The lanes deadline (0.4 s) has passed with only a candidate-less
            # outbound lane back. An answer now would be empty, so recall is
            # still waiting for the keywords.
            assert not task.done()
            assert provider._consecutive_backend_failures["first"] == 1
            fts_gate.set()
            results = await asyncio.wait_for(task, 10)
        finally:
            fts_gate.set()
            if not task.done():
                task.cancel()
    assert {res.memory_id for res in results} == {"kw-1"}
    assert first.calls == 1  # one embedding chain for the request
    first.gate.set()
