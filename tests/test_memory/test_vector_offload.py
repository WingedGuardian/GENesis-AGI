"""Qdrant vector search runs off the event loop (follow-up ac27b693, PR-2).

Qdrant's client is synchronous; `_gather_vector_candidates` now runs the whole
per-collection search loop in a worker thread via `asyncio.to_thread` so it never
blocks the shared event loop under concurrent recalls. These tests pin (a) that
the blocking search actually executes off the main thread and (b) that the
score-sort / `_collection`-tag / first-hit-wins dedup behavior is unchanged.
"""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from anyio import CancelScope

from genesis.memory.connection_pass import run_connection_pass
from genesis.memory.linker import MemoryLinker
from genesis.memory.retrieval import HybridRetriever


def _retriever() -> HybridRetriever:
    embed = MagicMock()
    embed.embed = AsyncMock(return_value=[0.1] * 1024)
    return HybridRetriever(
        embedding_provider=embed,
        qdrant_client=MagicMock(),
        db=MagicMock(),
    )


def _hit(mid: str, score: float) -> dict:
    return {"id": mid, "score": score, "payload": {"content": mid}}


async def _gather(retriever: HybridRetriever, collections: list[str]):
    return await retriever._gather_vector_candidates(
        vector=[0.1] * 1024,
        collections=collections,
        candidate_limit=10,
        wing=None,
        room=None,
        life_domain=None,
        project_type=None,
        exclude_subsystems=None,
        include_only_subsystems=None,
        include_deprecated=False,
    )


@pytest.mark.asyncio
@patch("genesis.memory.retrieval.qdrant_ops")
async def test_search_runs_off_event_loop(mock_qdrant):
    """The synchronous qdrant_ops.search executes in a worker thread, not on the
    event-loop thread (that is the whole point of the to_thread offload)."""
    main_ident = threading.get_ident()
    seen: dict = {}

    def _search(_client, *, collection, **_kw):
        seen["ident"] = threading.get_ident()
        return [_hit("m1", 0.9)]

    mock_qdrant.search.side_effect = _search

    results, by_id = await _gather(_retriever(), ["c1"])

    assert "ident" in seen, "search was never called"
    assert seen["ident"] != main_ident, "search ran on the event-loop thread (not offloaded)"
    assert [h["id"] for h in results] == ["m1"]
    assert by_id["m1"]["_collection"] == "c1"


@pytest.mark.asyncio
@patch("genesis.memory.retrieval.qdrant_ops")
async def test_sort_tag_dedup_parity(mock_qdrant):
    """Across collections: results stay score-sorted desc, every hit is
    `_collection`-tagged, and the dedup map keeps the first hit in score order
    (so the higher-scoring duplicate wins) — identical to the pre-offload loop."""

    def _search(_client, *, collection, **_kw):
        if collection == "c1":
            return [_hit("dup", 0.5), _hit("m1", 0.9)]
        return [_hit("dup", 0.8), _hit("m2", 0.7)]

    mock_qdrant.search.side_effect = _search

    results, by_id = await _gather(_retriever(), ["c1", "c2"])

    scores = [h["score"] for h in results]
    assert scores == sorted(scores, reverse=True)
    assert all("_collection" in h for h in results)
    # first-hit-wins after the score sort → dup's 0.8 (from c2) beats its 0.5
    assert by_id["dup"]["score"] == 0.8
    assert by_id["dup"]["_collection"] == "c2"
    assert set(by_id) == {"dup", "m1", "m2"}


# --- per-search timers written from inside the worker thread (recall-reliability P1) ---


async def _gather_with_stats(retriever: HybridRetriever, collections: list[str], stats: dict):
    return await retriever._gather_vector_candidates(
        vector=[0.1] * 1024,
        collections=collections,
        candidate_limit=10,
        wing=None,
        room=None,
        life_domain=None,
        project_type=None,
        exclude_subsystems=None,
        include_only_subsystems=None,
        include_deprecated=False,
        stats=stats,
    )


@pytest.mark.asyncio
@patch("genesis.memory.retrieval.qdrant_ops")
async def test_vector_stats_count_each_completed_search(mock_qdrant):
    mock_qdrant.search.side_effect = lambda _c, *, collection, **_kw: [_hit(collection, 0.9)]
    stats: dict = {}

    results, _ = await _gather_with_stats(_retriever(), ["c1", "c2"], stats)

    assert sorted(h["id"] for h in results) == ["c1", "c2"]
    assert stats["vector_planned"] == 2
    assert stats["vector_submitted"] == stats["vector_started"] == stats["vector_done"] == 2
    assert isinstance(stats["vector_queue_ms"], float)
    assert isinstance(stats["vector_call_ms"], float)


@pytest.mark.asyncio
@patch("genesis.memory.retrieval.qdrant_ops")
async def test_vector_stats_show_a_search_still_inside_the_call(mock_qdrant):
    """A request cancelled mid-search must be able to say the thread had started
    and not finished: the counters are written from the thread, not after the await."""
    release = threading.Event()

    def _search(_client, *, collection, **_kw):
        release.wait(timeout=10)
        return [_hit(collection, 0.9)]

    mock_qdrant.search.side_effect = _search
    stats: dict = {}
    task = asyncio.ensure_future(_gather_with_stats(_retriever(), ["c1", "c2"], stats))
    beats = 0
    for _ in range(200):  # the loop keeps running while the thread is blocked
        await asyncio.sleep(0.01)
        beats += 1
        if stats.get("vector_started") == 1:
            break

    assert beats > 0
    assert stats["vector_planned"] == 2
    assert stats["vector_submitted"] == 1
    assert stats["vector_started"] == 1
    assert "vector_done" not in stats and "vector_call_ms" not in stats
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    for _ in range(200):  # the thread still finishes and records it
        if stats.get("vector_done") == 1:
            break
        await asyncio.sleep(0.01)
    assert stats["vector_done"] == 1
    assert stats["vector_submitted"] == 1  # the second collection was never submitted


@pytest.mark.asyncio
@patch("genesis.memory.retrieval.qdrant_ops")
async def test_vector_stats_count_a_failed_search_as_done(mock_qdrant):
    mock_qdrant.search.side_effect = RuntimeError("vector store down")
    stats: dict = {}

    with pytest.raises(RuntimeError):
        await _gather_with_stats(_retriever(), ["c1"], stats)

    assert stats["vector_started"] == 1
    assert stats["vector_done"] == 1  # a raising call is not left looking in flight


@pytest.mark.parametrize("entry", ["auto_link", "connection_pass"])
async def test_memory_background_search_keeps_the_loop_responsive(db, entry):
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    worker_released_by_heartbeat = False
    qdrant = MagicMock()
    embedder = AsyncMock()
    embedder.embed.return_value = [0.1] * 1024

    def query_points(**_kwargs):
        watchdog = threading.Timer(2, release.set)
        watchdog.start()
        loop.call_soon_threadsafe(started.set)
        try:
            assert release.wait(4)
            return SimpleNamespace(points=[])
        finally:
            watchdog.cancel()

    async def heartbeat():
        nonlocal worker_released_by_heartbeat
        await started.wait()
        for _ in range(3):
            await asyncio.sleep(0)
        worker_released_by_heartbeat = not release.is_set()
        release.set()

    qdrant.query_points.side_effect = query_points
    beats = asyncio.create_task(heartbeat())
    try:
        if entry == "auto_link":
            linker = MemoryLinker(db=db, qdrant_client=qdrant)
            assert await linker.auto_link("synthetic-a", [0.1] * 1024) == []
        else:
            result = await run_connection_pass(
                db=db, qdrant_client=qdrant, embedding_provider=embedder,
                newly_stored=[("synthetic-a", "test memory", "synthetic-session")],
            )
            assert result == {"connections_created": 0, "memories_scanned": 1, "errors": 0}
        await asyncio.wait_for(beats, timeout=2)
        assert worker_released_by_heartbeat
    finally:
        release.set()
        beats.cancel()


@pytest.mark.parametrize("fails", [False, True])
async def test_auto_link_cancelled_search_holds_admission_until_completion(db, fails):
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    qdrant = MagicMock()
    linker = MemoryLinker(db=db, qdrant_client=qdrant)

    def query_points(**_kwargs):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        if fails:
            raise RuntimeError("synthetic late query error")
        return SimpleNamespace(points=[])

    qdrant.query_points.side_effect = query_points
    first = asyncio.create_task(linker.auto_link("synthetic-a", [0.1] * 1024))
    try:
        await asyncio.wait_for(entered.wait(), timeout=3)
        first.cancel()
        await asyncio.sleep(0)
        first.cancel()
        await asyncio.sleep(0)
        assert not first.done()

        second = asyncio.create_task(linker.auto_link("synthetic-b", [0.1] * 1024))
        await asyncio.sleep(0)
        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second
        assert qdrant.query_points.call_count == 1
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await first


async def test_failed_cross_session_query_after_cancel_does_not_process_more_items(db):
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    qdrant = MagicMock()
    embedder = AsyncMock()
    embedder.embed.return_value = [0.1] * 1024

    def query_points(**_kwargs):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        raise RuntimeError("synthetic vector error")

    qdrant.query_points.side_effect = query_points
    task = asyncio.create_task(run_connection_pass(
        db=db, qdrant_client=qdrant, embedding_provider=embedder,
        newly_stored=[("first", "one", "session-a"), ("second", "two", "session-b")],
    ))
    try:
        await asyncio.wait_for(entered.wait(), timeout=3)
        task.cancel()
        await asyncio.sleep(0)
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    embedder.embed.assert_awaited_once()


@pytest.mark.parametrize("entry", ["auto_link", "connection_pass"])
@pytest.mark.parametrize("operation", [
    "target-retirement", "source-retirement", "target-delete", "source-delete", "target-rollback", "source-rollback",
])
async def test_link_search_skips_an_endpoint_changed_during_sampling(db, entry, operation):
    from genesis.db.crud import memory, memory_links
    from genesis.memory.delete_tombstones import complete_open_tombstones, enqueue_tombstone
    from genesis.memory.dream_cycle import rollback
    from genesis.memory.dream_entity_scan import _deprecate_memory

    for mid in ("origin", "retired", "survivor"):
        await memory.create_metadata(db, memory_id=mid, created_at="2026-03-11T12:00:00+00:00")
    loop = asyncio.get_running_loop()
    captured = asyncio.Event()
    release = threading.Event()
    qdrant = MagicMock()

    def query(**kwargs):
        loop.call_soon_threadsafe(captured.set)
        assert release.wait(5)
        return SimpleNamespace(points=[
            SimpleNamespace(id="retired", score=0.95, payload={}),
            SimpleNamespace(id="legacy", score=0.9, payload={}),
        ])

    qdrant.query_points.side_effect = query
    if entry == "auto_link":
        linker = MemoryLinker(db=db, qdrant_client=qdrant)
        call = linker.auto_link("origin", [0.1] * 1024)
    else:
        embedder = AsyncMock()
        embedder.embed.return_value = [0.1] * 1024
        call = run_connection_pass(
            db=db, qdrant_client=qdrant, embedding_provider=embedder,
            newly_stored=[("origin", "fixture", "session")],
        )
    links = asyncio.create_task(call)
    try:
        await asyncio.wait_for(captured.wait(), 3)
        removed = "retired" if operation.startswith("target-") else "origin"
        if operation.endswith("-retirement"):
            await _deprecate_memory(qdrant, db, removed, survivor_id="survivor", run_id="fixture")
        else:
            if operation.endswith("-rollback"):
                await db.execute(
                    "UPDATE memory_metadata SET dream_cycle_run_id = 'synthesis:fixture' WHERE memory_id = ?",
                    (removed,),
                )
                await db.commit()
                assert (await rollback("fixture", qdrant=qdrant, db=db))["syntheses_deleted"] == 1
            else:
                assert await enqueue_tombstone(db, memory_id=removed, reason="fixture")
                assert await memory.delete_metadata(db, memory_id=removed)
                assert await complete_open_tombstones(db, memory_id=removed) == 1
        assert not links.done()
    finally:
        release.set()
        await links
    expected = set() if operation.startswith("source-") else {"legacy"}
    assert {link["target_id"] for link in await memory_links.get_links_for(db, "origin")} == expected


async def test_cancelled_scope_does_not_admit_a_worker_or_memory_write(db):
    from anyio import CancelScope

    from genesis.db.request_database import run_resource_thread
    from genesis.memory._locks import write_memory_ids

    worker, write = MagicMock(), AsyncMock()
    with CancelScope() as worker_scope:
        worker_scope.cancel()
        await run_resource_thread(db, worker, settle_on_cancel=True)
    with CancelScope() as write_scope:
        write_scope.cancel()
        await write_memory_ids(db, write, "fixture")
    assert worker_scope.cancelled_caught and write_scope.cancelled_caught
    worker.assert_not_called()
    write.assert_not_awaited()


@pytest.mark.parametrize("entry", ["auto_link", "connection_pass"])
async def test_background_search_delivers_anyio_cancellation_after_settlement(db, entry):
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    qdrant = MagicMock()
    embedder = AsyncMock()
    embedder.embed.return_value = [0.1] * 1024
    scope = CancelScope()

    def query_points(**_kwargs):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return SimpleNamespace(points=[])

    async def run():
        with scope:
            if entry == "auto_link":
                linker = MemoryLinker(db=db, qdrant_client=qdrant)
                await linker.auto_link("first", [0.1] * 1024)
            else:
                await run_connection_pass(
                    db=db, qdrant_client=qdrant, embedding_provider=embedder,
                    newly_stored=[("first", "one", "session-a")],
                )

    qdrant.query_points.side_effect = query_points
    task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(entered.wait(), timeout=3)
        scope.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
    await task
    assert scope.cancelled_caught


async def test_cross_session_search_preserves_filters_score_order_and_error_count(db):
    embedder = AsyncMock()
    embedder.embed.return_value = [0.1] * 1024
    qdrant = MagicMock()
    qdrant.query_points.side_effect = [
        RuntimeError("synthetic lookup failure"),
        SimpleNamespace(points=[
            SimpleNamespace(id="below-threshold", score=0.7, payload={}),
            SimpleNamespace(id="first-hit", score=0.83, payload={}),
            SimpleNamespace(id="second-hit", score=0.9, payload={}),
        ]),
    ]
    with patch("genesis.db.crud.memory_links.create", new_callable=AsyncMock) as create:
        result = await run_connection_pass(
            db=db, qdrant_client=qdrant, embedding_provider=embedder,
            max_links_per_memory=1,
            newly_stored=[("one", "text one", "session-a"), ("two", "text two", "session-b")],
        )
    assert result == {"connections_created": 1, "memories_scanned": 2, "errors": 1}
    assert create.await_args.kwargs["target_id"] == "first-hit"
    query = qdrant.query_points.call_args.kwargs
    assert query["collection_name"] == "episodic_memory"
    assert [(item.key, item.match.value) for item in query["query_filter"].must_not] == [
        ("deprecated", True), ("source_session_id", "session-b"),
    ]
