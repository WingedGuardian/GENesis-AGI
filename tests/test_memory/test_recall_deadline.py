"""P9: prompt recall runs its two lanes side by side under a deadline.

With ``deadlines`` (only the budgeted proactive path passes them) the outbound
lane (embed, then vector search) and the local lane (event calendar, query
expansion, keyword search) start together; whatever is back by the lanes
deadline is used, and a missing lane is recorded in ``stats``. Without
``deadlines`` the stages run one after the other in today's order.

Every stall below is an event the test controls, so the timing is exact.
"""

from __future__ import annotations

import asyncio
import gc
import threading
import time
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from genesis.memory import retrieval
from genesis.memory.embeddings import EmbeddingDeadlineExceeded
from genesis.memory.retrieval import HybridRetriever, RecallDeadlines


@pytest.fixture(autouse=True)
def _no_ghost_filter(monkeypatch):
    """The MagicMock db answers every metadata read empty, so the ghost filter
    would drop every fabricated hit (see test_recall_deferral.py)."""

    async def _none(db, ids):
        return set()

    monkeypatch.setattr("genesis.memory.retrieval.metadata_missing_ids", _none)


def _qdrant_hit(mid: str, score: float) -> dict:
    return {
        "id": mid,
        "score": score,
        "payload": {
            "content": f"content for {mid}",
            "source": "test",
            "memory_type": "episodic",
            "tags": [],
            "confidence": 0.8,
            "created_at": datetime.now(UTC).isoformat(),
            "retrieved_count": 1,
            "source_type": "memory",
        },
    }


def _fts_row(mid: str) -> dict:
    return {
        "memory_id": mid,
        "content": f"keyword content for {mid}",
        "source_type": "memory",
        "collection": "episodic_memory",
        "rank": -1.0,
    }


class Harness:
    """A real HybridRetriever whose three slow calls are event-controlled."""

    def __init__(self, mock_qdrant, mock_crud, mock_links):
        self.order: list[str] = []
        self.embed_gate = asyncio.Event()
        self.embed_gate.set()
        self.vector_gate = threading.Event()
        self.vector_gate.set()
        self.fts_gate = asyncio.Event()
        self.fts_gate.set()
        self.fts_started = asyncio.Event()
        self.embed_calls = 0
        self.embed_kwargs: list[dict] = []
        self.deadlines: RecallDeadlines | None = None
        self.vector_error: Exception | None = None
        self.fts_error: Exception | None = None
        self.embed_error: Exception | None = None

        async def _embed(text, **kwargs):
            self.embed_calls += 1
            self.embed_kwargs.append(kwargs)
            self.order.append("embed")
            await self.embed_gate.wait()
            if self.embed_error is not None:
                raise self.embed_error
            return [0.1] * 1024

        def _search(client, **kwargs):
            self.order.append(f"vector:{kwargs['collection']}")
            self.vector_gate.wait(10)
            if self.vector_error is not None:
                raise self.vector_error
            return [_qdrant_hit("vec-1", 0.9)]

        async def _search_ranked(db, **kwargs):
            self.order.append("fts")
            self.fts_started.set()
            await self.fts_gate.wait()
            if self.fts_error is not None:
                raise self.fts_error
            return [_fts_row("kw-1")]

        embed = MagicMock()
        embed.embed = AsyncMock(side_effect=_embed)
        db = MagicMock(spec_set=["execute", "execute_fetchall", "commit"])
        db.execute = AsyncMock()
        db.execute_fetchall = AsyncMock(return_value=[])
        db.commit = AsyncMock()
        self.retriever = HybridRetriever(embedding_provider=embed, qdrant_client=MagicMock(), db=db)
        mock_qdrant.search.side_effect = _search
        mock_qdrant.update_payload = MagicMock()
        mock_crud.search_ranked = AsyncMock(side_effect=_search_ranked)
        mock_crud.batch_created_at = AsyncMock(return_value={})
        mock_links.batch_link_counts = AsyncMock(return_value={})
        mock_links.inter_candidate_links = AsyncMock(return_value=[])

        async def _no_events(query, intent, limit):
            self.order.append("event")
            return []

        self.retriever._gather_event_candidates = _no_events

    async def prepared(self, query: str = "test query"):
        """The request's privacy decision, made before any timed window. The
        check has its own 0.25 s limit, which a loaded box can exceed; a check
        that timed out is retried here rather than inside a test's deadline."""
        from genesis.memory.query_embedding import prepare_recall_query

        for _ in range(40):
            decision = await prepare_recall_query(query, self.retriever._db)
            if decision.outbound is not None:
                return decision
        raise AssertionError(f"the privacy check never passed: {decision.reason}")

    async def recall(
        self, *, lanes_in: float | None = None, final_in: float = 5.0, stats=None, **kw
    ):
        stats = {} if stats is None else stats
        kw.setdefault("prepared", await self.prepared())
        deadlines = None
        if lanes_in is not None:
            now = time.monotonic()
            deadlines = RecallDeadlines(lanes=now + lanes_in, final=now + final_in)
        self.deadlines = deadlines
        extra = {"deadlines": deadlines} if deadlines is not None else {}
        results = await self.retriever.recall(
            "test query",
            limit=5,
            source="episodic",
            stats=stats,
            defer_side_effects=True,
            rerank=False,
            **extra,
            **kw,
        )
        return results, stats


def _patched(test):
    """Same stack as stacked decorators, innermost first: the test receives
    (qdrant_ops, memory_crud, memory_links, expand_query)."""
    test = patch("genesis.memory.retrieval.qdrant_ops")(test)
    test = patch("genesis.memory.retrieval.memory_crud")(test)
    test = patch("genesis.memory.retrieval.memory_links")(test)
    return patch(
        "genesis.memory.retrieval.expand_query", new_callable=AsyncMock, return_value="test query"
    )(test)


def _ids(results) -> set[str]:
    return {r.memory_id for r in results}


@_patched
async def test_without_deadlines_stages_run_in_todays_order(mock_qdrant, mock_crud, mock_links, _e):
    h = Harness(mock_qdrant, mock_crud, mock_links)
    results, stats = await h.recall()
    assert h.order == ["embed", "vector:episodic_memory", "event", "fts"]
    assert _ids(results) == {"vec-1", "kw-1"}
    for key in (
        "embed_done",
        "vector_lane_missing",
        "fts_lane_missing",
        "lanes_wait_ms",
        "query_vector",
        "embedding_available",
    ):
        assert key not in stats, key


@_patched
async def test_with_deadlines_keyword_search_starts_while_the_embed_is_stalled(
    mock_qdrant, mock_crud, mock_links, _e
):
    h = Harness(mock_qdrant, mock_crud, mock_links)
    h.embed_gate.clear()
    task = asyncio.ensure_future(h.recall(lanes_in=2.0))
    await asyncio.wait_for(h.fts_started.wait(), 1.0)
    assert "vector:episodic_memory" not in h.order
    h.embed_gate.set()
    results, stats = await task
    assert _ids(results) == {"vec-1", "kw-1"}
    assert stats["embed_done"] is True and stats["embedding_available"] is True
    assert "vector_lane_missing" not in stats and "fts_lane_missing" not in stats
    assert stats["lanes_wait_ms"] >= 0
    assert stats["query_vector"] == [0.1] * 1024


@_patched
async def test_stalled_embed_returns_keyword_results_at_the_lanes_deadline(
    mock_qdrant, mock_crud, mock_links, _e
):
    h = Harness(mock_qdrant, mock_crud, mock_links)
    h.embed_gate.clear()
    waits: list[float | None] = []
    real_wait = asyncio.wait

    async def _spy(fs, *, timeout=None, return_when=asyncio.ALL_COMPLETED):
        if return_when == asyncio.FIRST_EXCEPTION:  # the wait for the two lanes
            waits.append(timeout)
        return await real_wait(fs, timeout=timeout, return_when=return_when)

    t0 = time.monotonic()
    with patch("genesis.memory.retrieval.asyncio.wait", new=_spy):
        results, stats = await h.recall(lanes_in=0.3)
    assert time.monotonic() - t0 < 2.5  # lanes deadline 0.3 s, generous for a loaded box
    # The wall-clock bound above is loose on purpose; this one is exact: the
    # wait for the lanes is given the time left to the lanes deadline, no more.
    assert len(waits) == 1 and waits[0] is not None and 0 <= waits[0] <= 0.3
    assert _ids(results) == {"kw-1"}
    assert h.embed_calls == 1  # one embedding chain per request
    assert stats["vector_lane_missing"] is True
    assert "embed_done" not in stats and "query_vector" not in stats
    h.embed_gate.set()


@_patched
async def test_stalled_vector_search_keeps_the_embedding_and_returns_keyword_results(
    mock_qdrant, mock_crud, mock_links, _e
):
    h = Harness(mock_qdrant, mock_crud, mock_links)
    h.vector_gate.clear()
    trace: dict = {}
    try:
        results, stats = await h.recall(lanes_in=0.3, trace=trace)
    finally:
        h.vector_gate.set()
    assert _ids(results) == {"kw-1"}
    assert stats["embed_done"] is True
    assert stats["embedding_available"] is True  # truthful: the embed succeeded
    assert trace["embedding_available"] is True  # and the trace says the same
    assert trace["lanes"]["vector"] == []
    assert stats["query_vector"] == [0.1] * 1024
    assert stats["vector_lane_missing"] is True


@_patched
async def test_stalled_keyword_search_returns_vector_results(
    mock_qdrant, mock_crud, mock_links, _e
):
    h = Harness(mock_qdrant, mock_crud, mock_links)
    h.fts_gate.clear()
    results, stats = await h.recall(lanes_in=0.3)
    h.fts_gate.set()
    assert _ids(results) == {"vec-1"}
    assert stats["fts_lane_missing"] is True
    assert "vector_lane_missing" not in stats


@_patched
async def test_both_lanes_stalled_waits_past_the_deadline_for_the_first_to_finish(
    mock_qdrant, mock_crud, mock_links, _e
):
    h = Harness(mock_qdrant, mock_crud, mock_links)
    h.embed_gate.clear()
    h.fts_gate.clear()
    task = asyncio.ensure_future(h.recall(lanes_in=0.1))
    await asyncio.sleep(0.4)
    assert not task.done()  # nothing to return yet: the route's own limit still applies
    h.fts_gate.set()
    results, stats = await asyncio.wait_for(task, 2.0)
    assert _ids(results) == {"kw-1"}
    assert stats["vector_lane_missing"] is True
    h.embed_gate.set()


@_patched
async def test_a_failed_embed_does_not_make_recall_answer_empty_at_the_deadline(
    mock_qdrant, mock_crud, mock_links, _e
):
    """The outbound lane is back, but with no embedding: it has nothing to fuse.
    Answering at the deadline would be an empty 200 (no hook fallback), so the
    keyword lane is waited for, as when neither lane is back."""
    from genesis.memory.embeddings import EmbeddingUnavailableError

    h = Harness(mock_qdrant, mock_crud, mock_links)
    h.embed_error = EmbeddingUnavailableError("every backend down")
    h.fts_gate.clear()
    task = asyncio.ensure_future(h.recall(lanes_in=0.1))
    await asyncio.sleep(0.4)
    assert not task.done()
    h.fts_gate.set()
    results, stats = await asyncio.wait_for(task, 2.0)
    assert _ids(results) == {"kw-1"}
    assert stats["embed_done"] is True and stats["embedding_available"] is False
    assert "fts_lane_missing" not in stats and "vector_lane_missing" not in stats
    h.embed_error = None


@_patched
async def test_a_withheld_prompt_does_not_make_recall_answer_empty_at_the_deadline(
    mock_qdrant, mock_crud, mock_links, _e
):
    h = Harness(mock_qdrant, mock_crud, mock_links)
    h.fts_gate.clear()
    stats: dict = {}
    now = time.monotonic()
    task = asyncio.ensure_future(
        h.retriever.recall(
            "word " * 2000,  # over the length limit: never embedded
            limit=5,
            source="episodic",
            stats=stats,
            defer_side_effects=True,
            rerank=False,
            deadlines=RecallDeadlines(lanes=now + 0.1, final=now + 5.0),
        )
    )
    await asyncio.sleep(0.4)
    assert not task.done()
    h.fts_gate.set()
    results = await asyncio.wait_for(task, 2.0)
    assert _ids(results) == {"kw-1"}
    assert stats["withheld_reason"] == "query_too_long"
    assert "fts_lane_missing" not in stats


@_patched
async def test_a_vector_search_with_no_hits_does_not_make_recall_answer_empty(
    mock_qdrant, mock_crud, mock_links, _e
):
    """An embedding was made but the search found nothing: the outbound lane
    still contributes no candidates, so the keyword lane is waited for."""
    h = Harness(mock_qdrant, mock_crud, mock_links)
    mock_qdrant.search.side_effect = lambda client, **kwargs: []
    h.fts_gate.clear()
    task = asyncio.ensure_future(h.recall(lanes_in=0.1))
    await asyncio.sleep(0.4)
    assert not task.done()
    h.fts_gate.set()
    results, stats = await asyncio.wait_for(task, 2.0)
    assert _ids(results) == {"kw-1"}
    assert stats["embedding_available"] is True and "fts_lane_missing" not in stats


@_patched
async def test_a_vector_lane_with_hits_still_lets_a_slow_keyword_lane_go(
    mock_qdrant, mock_crud, mock_links, _e
):
    """The control: with vector candidates in hand, a keyword lane that is not
    back by the deadline is abandoned and the vector results are returned."""
    h = Harness(mock_qdrant, mock_crud, mock_links)
    h.fts_gate.clear()
    results, stats = await asyncio.wait_for(h.recall(lanes_in=0.2), 2.5)
    assert _ids(results) == {"vec-1"}
    assert stats["fts_lane_missing"] is True
    h.fts_gate.set()


@_patched
async def test_cancelling_recall_cancels_both_lanes(mock_qdrant, mock_crud, mock_links, _e):
    h = Harness(mock_qdrant, mock_crud, mock_links)
    h.embed_gate.clear()
    h.fts_gate.clear()
    before = set(asyncio.all_tasks())
    task = asyncio.ensure_future(h.recall(lanes_in=5.0))
    await asyncio.wait_for(h.fts_started.wait(), 1.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.05)
    leftover = {t for t in asyncio.all_tasks() - before if not t.done()}
    assert leftover <= {asyncio.current_task()}


@_patched
async def test_a_lane_that_raises_fails_the_request_and_cancels_its_sibling(
    mock_qdrant, mock_crud, mock_links, _e
):
    h = Harness(mock_qdrant, mock_crud, mock_links)
    h.vector_error = RuntimeError("vector store down")
    h.fts_gate.clear()
    before = set(asyncio.all_tasks())
    t0 = time.monotonic()
    with pytest.raises(RuntimeError, match="vector store down"):
        await h.recall(lanes_in=2.0)
    # Fails at once, as when the stages ran in turn: not after the 2 s window.
    assert time.monotonic() - t0 < 1.0
    await asyncio.sleep(0.05)
    leftover = {t for t in asyncio.all_tasks() - before if not t.done()}
    assert leftover <= {asyncio.current_task()}


@_patched
async def test_a_failing_lane_is_not_recorded_as_a_lane_that_ran_out_of_time(
    mock_qdrant, mock_crud, mock_links, _e
):
    """The keyword lane raises while the embed is still out: the request fails
    with that error, and the error trace must not also say the other lane ran
    out of time."""
    h = Harness(mock_qdrant, mock_crud, mock_links)
    h.fts_error = RuntimeError("keyword search failed")
    h.embed_gate.clear()
    stats: dict = {}
    with pytest.raises(RuntimeError, match="keyword search failed"):
        await h.recall(lanes_in=2.0, stats=stats)
    assert "vector_lane_missing" not in stats and "fts_lane_missing" not in stats
    h.embed_gate.set()


@_patched
async def test_when_both_lanes_fail_the_second_failure_is_not_reported_as_unretrieved(
    mock_qdrant, mock_crud, mock_links, _e
):
    """Both lanes raise in the same loop pass: one error fails the request and
    the other must still be read, or asyncio logs 'Task exception was never
    retrieved' when the lane is collected."""
    loop = asyncio.get_running_loop()
    seen: list[dict] = []
    old = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, ctx: seen.append(ctx))
    try:
        h = Harness(mock_qdrant, mock_crud, mock_links)
        h.embed_error = RuntimeError("embed failed")
        h.fts_error = RuntimeError("keyword search failed")
        raised = False
        try:
            await h.recall(lanes_in=2.0)
        except RuntimeError:
            raised = True
        assert raised
        # The stored exceptions carry tracebacks whose frames hold the lane
        # tasks: drop them, or the tasks are never collected and nothing is
        # ever logged, with or without the reaper.
        h.embed_error = h.fts_error = None
        del h
        for _ in range(3):
            gc.collect()
            await asyncio.sleep(0.01)
    finally:
        loop.set_exception_handler(old)
    assert not [c for c in seen if "never retrieved" in str(c.get("message", ""))]


@_patched
async def test_the_embed_gets_its_own_deadline_just_ahead_of_the_lanes_deadline(
    mock_qdrant, mock_crud, mock_links, _e
):
    h = Harness(mock_qdrant, mock_crud, mock_links)
    await h.recall(lanes_in=2.0)
    kwargs = h.embed_kwargs[0]
    assert kwargs["deadline"] == pytest.approx(
        h.deadlines.lanes - retrieval._EMBED_HEAD_START_S, rel=0, abs=1e-6
    )
    assert isinstance(kwargs["sink"], dict)


@_patched
async def test_without_deadlines_the_embed_is_called_as_on_main(
    mock_qdrant, mock_crud, mock_links, _e
):
    h = Harness(mock_qdrant, mock_crud, mock_links)
    await h.recall()
    assert h.embed_kwargs == [{}]


@_patched
async def test_an_embed_cut_by_its_deadline_is_reported_and_keyword_results_return(
    mock_qdrant, mock_crud, mock_links, _e
):
    h = Harness(mock_qdrant, mock_crud, mock_links)
    h.embed_error = EmbeddingDeadlineExceeded("deadline reached")
    results, stats = await h.recall(lanes_in=2.0)
    assert _ids(results) == {"kw-1"}
    assert stats["embed_done"] is True and stats["embedding_available"] is False
    assert stats["embed_deadline_hit"] is True
    assert "vector_lane_missing" not in stats  # the lane finished; it was not abandoned
    h.embed_error = None


@_patched
async def test_the_embeds_sub_timers_reach_stats_even_when_the_lane_is_abandoned(
    mock_qdrant, mock_crud, mock_links, _e
):
    h = Harness(mock_qdrant, mock_crud, mock_links)
    real_embed = h.retriever._embeddings.embed.side_effect

    async def _embed(text, **kwargs):
        kwargs["sink"]["embed_cache_get_ms"] = 12.0  # the cache read finished, then the stall
        return await real_embed(text, **kwargs)

    h.retriever._embeddings.embed.side_effect = _embed
    h.embed_gate.clear()
    results, stats = await h.recall(lanes_in=0.3)
    assert stats["vector_lane_missing"] is True
    assert stats["embed_cache_get_ms"] == 12.0
    h.embed_gate.set()


@_patched
async def test_withheld_query_is_recorded_with_its_reason(mock_qdrant, mock_crud, mock_links, _e):
    from genesis.memory import query_embedding

    h = Harness(mock_qdrant, mock_crud, mock_links)
    long_query = "word " * 2000  # over the 4,096-character limit
    stats: dict = {}
    now = time.monotonic()
    await h.retriever.recall(
        long_query,
        limit=5,
        source="episodic",
        stats=stats,
        defer_side_effects=True,
        rerank=False,
        deadlines=RecallDeadlines(lanes=now + 2.0, final=now + 5.0),
    )
    assert len(long_query) > query_embedding._MAX_QUERY_CHARS
    assert stats["withheld_reason"] == "query_too_long"
    assert stats["embed_done"] is True and stats["embedding_available"] is False
    assert h.embed_calls == 0


@_patched
async def test_rerank_is_skipped_without_feeding_the_breaker_when_time_is_short(
    mock_qdrant, mock_crud, mock_links, _e
):
    h = Harness(mock_qdrant, mock_crud, mock_links)
    h.retriever._reranker = MagicMock()
    seen: list[dict] = []

    async def _fake_rerank(**kwargs):
        seen.append(kwargs)
        return kwargs["fused"]

    h.retriever._maybe_rerank = _fake_rerank
    stats: dict = {}
    prepared = await h.prepared()
    now = time.monotonic()
    await h.retriever.recall(
        "test query",
        prepared=prepared,
        limit=5,
        source="episodic",
        stats=stats,
        defer_side_effects=True,
        rerank=True,
        rerank_timeout_s=1.0,
        deadlines=RecallDeadlines(lanes=now + 1.0, final=now + 0.35),
    )
    assert seen[-1]["rerank"] is False
    assert stats["rerank_no_time"] is True


def _rerank_harness(mock_qdrant, mock_crud, mock_links):
    h = Harness(mock_qdrant, mock_crud, mock_links)
    h.retriever._reranker = MagicMock()
    seen: list[dict] = []

    async def _fake_rerank(**kwargs):
        seen.append(kwargs)
        return kwargs["fused"]

    h.retriever._maybe_rerank = _fake_rerank
    return h, seen


@_patched
async def test_rerank_is_skipped_unless_its_whole_timebox_fits(mock_qdrant, mock_crud, mock_links, _e):
    """0.7 s left after the tail reserve is less than the 1.0 s timebox: a
    shortened timebox would expire as a timeout and feed the shared breaker,
    so the call is skipped instead (owner, 2026-12-24)."""
    h, seen = _rerank_harness(mock_qdrant, mock_crud, mock_links)
    stats: dict = {}
    prepared = await h.prepared()
    now = time.monotonic()
    await h.retriever.recall(
        "test query", prepared=prepared, limit=5, source="episodic", stats=stats, defer_side_effects=True,
        rerank=True, rerank_timeout_s=1.0,
        deadlines=RecallDeadlines(lanes=now + 0.5, final=now + 1.0),
    )
    assert seen[-1]["rerank"] is False
    assert seen[-1]["timeout_s"] == 1.0  # never shortened
    assert stats["rerank_no_time"] is True


@_patched
async def test_rerank_runs_with_its_full_timebox_when_it_fits(mock_qdrant, mock_crud, mock_links, _e):
    h, seen = _rerank_harness(mock_qdrant, mock_crud, mock_links)
    stats: dict = {}
    prepared = await h.prepared()
    now = time.monotonic()
    await h.retriever.recall(
        "test query", prepared=prepared, limit=5, source="episodic", stats=stats, defer_side_effects=True,
        rerank=True, rerank_timeout_s=1.0,
        deadlines=RecallDeadlines(lanes=now + 1.0, final=now + 5.0),
    )
    assert seen[-1]["rerank"] is True and seen[-1]["timeout_s"] == 1.0
    assert "rerank_no_time" not in stats


@_patched
async def test_a_withheld_query_is_not_reported_as_short_of_time_for_rerank(
    mock_qdrant, mock_crud, mock_links, _e
):
    h, seen = _rerank_harness(mock_qdrant, mock_crud, mock_links)
    stats: dict = {}
    now = time.monotonic()
    await h.retriever.recall(
        "word " * 2000, limit=5, source="episodic", stats=stats, defer_side_effects=True,
        rerank=True, rerank_timeout_s=1.0,
        deadlines=RecallDeadlines(lanes=now + 1.0, final=now + 0.35),
    )
    assert "rerank_no_time" not in stats


@_patched
async def test_rerank_untouched_without_deadlines(mock_qdrant, mock_crud, mock_links, _e):
    h = Harness(mock_qdrant, mock_crud, mock_links)
    h.retriever._reranker = MagicMock()
    seen: list[dict] = []

    async def _fake_rerank(**kwargs):
        seen.append(kwargs)
        return kwargs["fused"]

    h.retriever._maybe_rerank = _fake_rerank
    stats: dict = {}
    await h.retriever.recall(
        "test query",
        limit=5,
        source="episodic",
        stats=stats,
        defer_side_effects=True,
        rerank=True,
        rerank_timeout_s=1.0,
    )
    assert seen[-1]["rerank"] is True and seen[-1]["timeout_s"] == 1.0
    assert "rerank_no_time" not in stats


@_patched
async def test_cancelled_recall_during_lane_wait_keeps_lane_fields_and_degraded_reason(
    mock_qdrant, mock_crud, mock_links, _e
):
    from genesis.memory.proactive import _degraded_reasons

    h = Harness(mock_qdrant, mock_crud, mock_links)
    h.vector_gate.clear()
    stats: dict = {"budget_mode": True}
    prepared = await h.prepared()
    now = time.monotonic()

    task = asyncio.ensure_future(
        h.retriever.recall(
            "test query",
            prepared=prepared,
            limit=5,
            source="episodic",
            stats=stats,
            defer_side_effects=True,
            rerank=False,
            deadlines=RecallDeadlines(lanes=now + 5.0, final=now + 10.0),
        )
    )
    try:
        # Wait until embed completed and vector search is parked on vector_gate.
        deadline = time.monotonic() + 2.0
        while not stats.get("embed_done") and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert stats.get("embed_done") is True
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        h.vector_gate.set()

    assert stats["lanes_wait_ms"] >= 0
    assert stats["vector_lane_missing"] is True
    assert stats["embed_done"] is True
    assert stats["embedding_available"] is True
    assert "reembed_ms" in stats
    reasons = _degraded_reasons(
        stats,
        vector=stats.get("query_vector"),
        rerank_requested=False,
        trace={"outcome": "cancelled:lanes"},
    )
    assert "vector_timed_out" in reasons


async def test_graph_timeout_degraded_reason_follows_lookup_start_mode():
    from genesis.memory import graph_expansion
    from genesis.memory.proactive import _degraded_reasons
    from genesis.memory.retrieval import RetrievalResult

    seed = RetrievalResult(
        memory_id="m1",
        content="memory 1",
        source="episodic",
        memory_type="fact",
        score=0.9,
        vector_rank=1,
        fts_rank=None,
        activation_score=1.0,
        payload={},
    )
    gate = asyncio.Event()

    async def _slow_expand(*_a, **_kw):
        await gate.wait()
        return []

    # Case 1: lookup started in shadow mode, then config flipped to live before _degraded_reasons runs.
    stats_shadow: dict = {"budget_mode": True}
    with (
        patch.object(graph_expansion, "load_recall_config", return_value={"graph_expansion": {"mode": "shadow"}}),
        patch.object(graph_expansion, "expand_neighbors", side_effect=_slow_expand),
    ):
        await graph_expansion.maybe_expand(
            MagicMock(),
            MagicMock(),
            [seed],
            surface="proactive",
            stats=stats_shadow,
            deadline=time.monotonic() + 0.02,
        )
    assert stats_shadow["graph_timed_out"] is True
    assert stats_shadow["graph_mode"] == "shadow"
    with patch.object(graph_expansion, "expansion_mode", return_value="live"):
        assert "graph_timed_out" not in _degraded_reasons(stats_shadow, vector=[0.1], rerank_requested=False)

    # Case 2: lookup started in live mode, then config flipped to shadow before _degraded_reasons runs.
    stats_live: dict = {"budget_mode": True}
    with (
        patch.object(graph_expansion, "load_recall_config", return_value={"graph_expansion": {"mode": "live"}}),
        patch.object(graph_expansion, "expand_neighbors", side_effect=_slow_expand),
    ):
        await graph_expansion.maybe_expand(
            MagicMock(),
            MagicMock(),
            [seed],
            surface="proactive",
            stats=stats_live,
            deadline=time.monotonic() + 0.02,
        )
    assert stats_live["graph_timed_out"] is True
    assert stats_live["graph_mode"] == "live"
    with patch.object(graph_expansion, "expansion_mode", return_value="shadow"):
        assert "graph_timed_out" in _degraded_reasons(stats_live, vector=[0.1], rerank_requested=False)

