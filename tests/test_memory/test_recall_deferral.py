"""Recall side-effect deferral + sub-stage telemetry (follow-up ac27b693).

The proactive per-prompt path passes ``defer_side_effects=True`` so recall's
write-backs and eval emits run on a background task AFTER results return — off
the 4.5s route budget. Deep-search callers (default False) keep them inline.
These tests pin both halves of that contract plus the new per-stage timings.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from genesis.memory.retrieval import HybridRetriever


@pytest.fixture(autouse=True)
def _no_ghost_filter(monkeypatch):
    """These tests fabricate Qdrant hits over a MagicMock db whose empty query
    answers make every candidate look like a metadata-less ghost — the recall
    ghost filter would (correctly, per its contract) drop them all. Neutralize
    it here; its behavior is pinned in test_retrieval.py and
    test_delete_tombstones.py."""

    async def _none(db, ids):
        return set()

    monkeypatch.setattr("genesis.memory.retrieval.metadata_missing_ids", _none)


def _qdrant_hit(mid: str, score: float) -> dict:
    now = datetime.now(UTC).isoformat()
    return {
        "id": mid,
        "score": score,
        "payload": {
            "content": f"content for {mid}",
            "source": "test",
            "memory_type": "episodic",
            "tags": [],
            "confidence": 0.8,
            "created_at": now,
            "retrieved_count": 5,
            "source_type": "memory",
        },
    }


def _build_retriever():
    embed = MagicMock()
    embed.embed = AsyncMock(return_value=[0.1] * 1024)
    # The recall privacy check reads held reference values; none are stored.
    db = MagicMock(spec_set=["execute", "execute_fetchall", "commit"])
    db.execute = AsyncMock()
    db.execute_fetchall = AsyncMock(return_value=[])
    db.commit = AsyncMock()
    return HybridRetriever(
        embedding_provider=embed,
        qdrant_client=MagicMock(),
        db=db,
    )


def _wire(mock_qdrant, mock_crud, mock_links):
    mock_qdrant.search.return_value = [_qdrant_hit("mem-1", 0.95)]
    mock_qdrant.update_payload = MagicMock()
    mock_crud.search_ranked = AsyncMock(return_value=[])
    mock_crud.batch_created_at = AsyncMock(return_value={})
    mock_links.batch_link_counts = AsyncMock(return_value={})
    mock_links.inter_candidate_links = AsyncMock(return_value=[])


@pytest.mark.asyncio
@pytest.mark.parametrize('has_results', [True, False])
@pytest.mark.parametrize('outcome', [True, False, None])
@patch("genesis.memory.retrieval.expand_query", new_callable=AsyncMock, return_value="test")
@patch("genesis.memory.retrieval.memory_links")
@patch("genesis.memory.retrieval.memory_crud")
@patch("genesis.memory.retrieval.qdrant_ops")
async def test_both_recall_branches_handle_scheduling_outcomes(
    mock_qdrant, mock_crud, mock_links, _exp, has_results, outcome, monkeypatch,
):
    from genesis.memory import retrieval

    retriever = _build_retriever()
    _wire(mock_qdrant, mock_crud, mock_links)
    if not has_results:
        mock_qdrant.search.return_value = []
    shadow = AsyncMock(return_value=None)
    monkeypatch.setattr(retriever, '_maybe_entity_lane_shadow', shadow)
    jobs = []
    refused = []

    def schedule(coroutine, **options):
        if outcome is True:
            jobs.append(asyncio.create_task(coroutine))
        else:
            coroutine.close()
            refused.append(coroutine)
        return outcome

    monkeypatch.setattr(retrieval, '_schedule_deferred_side_effects', schedule)
    results = await retriever.recall('test', limit=5, defer_side_effects=True)
    assert bool(results) == has_results
    if outcome is False:
        assert shadow.await_count == 1  # rejected work ran inline, from a fresh instance
        if has_results:
            assert mock_qdrant.update_payload.call_count >= 1
    else:
        assert shadow.await_count == 0
    if jobs:
        await asyncio.gather(*jobs)
        assert shadow.await_count == 1  # accepted deferred work did not also run inline
    if outcome is None:
        assert shadow.await_count == 0  # shutdown refusal must not access resources inline


@pytest.mark.asyncio
@patch("genesis.memory.retrieval.expand_query", new_callable=AsyncMock, return_value="test")
@patch("genesis.memory.retrieval.memory_links")
@patch("genesis.memory.retrieval.memory_crud")
@patch("genesis.memory.retrieval.qdrant_ops")
async def test_deferred_writeback_runs_after_return(mock_qdrant, mock_crud, mock_links, _exp):
    """defer_side_effects=True: results return BEFORE the Qdrant write-back fires;
    the write-back then runs on the background task."""
    retriever = _build_retriever()
    _wire(mock_qdrant, mock_crud, mock_links)

    results = await retriever.recall("test", limit=5, defer_side_effects=True)
    assert results  # got results synchronously
    # The retrieved_count write-back has NOT fired yet — it's deferred.
    assert mock_qdrant.update_payload.call_count == 0

    # Let the background task run.
    for _ in range(20):
        if mock_qdrant.update_payload.call_count > 0:
            break
        await asyncio.sleep(0.02)
    assert mock_qdrant.update_payload.call_count >= 1


@pytest.mark.asyncio
@patch("genesis.memory.retrieval.expand_query", new_callable=AsyncMock, return_value="test")
@patch("genesis.memory.retrieval.memory_links")
@patch("genesis.memory.retrieval.memory_crud")
@patch("genesis.memory.retrieval.qdrant_ops")
async def test_inline_writeback_is_synchronous(mock_qdrant, mock_crud, mock_links, _exp):
    """Default path (deep search): the write-back fires INLINE before recall
    returns — byte-for-byte the pre-change behavior."""
    retriever = _build_retriever()
    _wire(mock_qdrant, mock_crud, mock_links)

    await retriever.recall("test", limit=5)  # defer_side_effects defaults False
    # Already fired by the time recall returned — no background wait needed.
    assert mock_qdrant.update_payload.call_count >= 1


@pytest.mark.asyncio
@patch("genesis.memory.retrieval.expand_query", new_callable=AsyncMock, return_value="test")
@patch("genesis.memory.retrieval.memory_links")
@patch("genesis.memory.retrieval.memory_crud")
@patch("genesis.memory.retrieval.qdrant_ops")
async def test_backstop_falls_back_to_inline_at_cap(mock_qdrant, mock_crud, mock_links, _exp):
    """When the in-flight backstop is saturated, defer_side_effects=True runs the
    write-back INLINE (synchronously) rather than piling up another task — a
    write is never dropped, memory can't grow unbounded."""
    from genesis.memory import retrieval

    retriever = _build_retriever()
    _wire(mock_qdrant, mock_crud, mock_links)

    saved = retrieval._deferred_side_effects_count
    retrieval._deferred_side_effects_count = retrieval._DEFERRED_SIDE_EFFECT_CAP
    try:
        await retriever.recall("test", limit=5, defer_side_effects=True)
        # At cap → inline: the write-back already fired, no background wait.
        assert mock_qdrant.update_payload.call_count >= 1
    finally:
        retrieval._deferred_side_effects_count = saved


@pytest.mark.asyncio
@patch("genesis.memory.retrieval.expand_query", new_callable=AsyncMock, return_value="test")
@patch("genesis.memory.retrieval.memory_links")
@patch("genesis.memory.retrieval.memory_crud")
@patch("genesis.memory.retrieval.qdrant_ops")
async def test_backstop_slot_reserved_synchronously(mock_qdrant, mock_crud, mock_links, _exp):
    """The in-flight slot is reserved when the task is SCHEDULED (before it
    runs), not when its body starts — so a same-tick burst can't queue past the
    cap. After recall returns the count is already >=1; it drains back to the
    starting value once the task completes."""
    from genesis.memory import retrieval

    retriever = _build_retriever()
    _wire(mock_qdrant, mock_crud, mock_links)

    start = retrieval._deferred_side_effects_count
    await retriever.recall("test", limit=5, defer_side_effects=True)
    # Reserved synchronously at schedule time — the task has not been awaited yet.
    assert retrieval._deferred_side_effects_count == start + 1
    # Write-back also hasn't run yet (task not started).
    assert mock_qdrant.update_payload.call_count == 0

    # Drain: the task runs, does the write-back, and releases the slot.
    for _ in range(20):
        if retrieval._deferred_side_effects_count == start:
            break
        await asyncio.sleep(0.02)
    assert retrieval._deferred_side_effects_count == start
    assert mock_qdrant.update_payload.call_count >= 1


@pytest.mark.asyncio
@patch("genesis.memory.retrieval.expand_query", new_callable=AsyncMock, return_value="test")
@patch("genesis.memory.retrieval.memory_links")
@patch("genesis.memory.retrieval.memory_crud")
@patch("genesis.memory.retrieval.qdrant_ops")
async def test_stats_carries_substage_timings(mock_qdrant, mock_crud, mock_links, _exp):
    """A caller-owned stats dict is populated with per-stage read timings."""
    retriever = _build_retriever()
    _wire(mock_qdrant, mock_crud, mock_links)

    stats: dict = {}
    await retriever.recall("test", limit=5, stats=stats, defer_side_effects=True)
    for key in (
        "reembed_ms",
        "vector_queue_ms",
        "vector_call_ms",
        "vector_ms",
        "event_ms",
        "expand_ms",
        "fts_ms",
        "expired_ms",
        "activation_ms",
        "breadcrumbs_ms",
        "assembly_ms",
    ):
        assert key in stats, f"missing {key} in {stats}"
        assert isinstance(stats[key], float)
    # Every planned search was submitted, started and finished.
    assert stats["vector_planned"] >= 1
    assert (
        stats["vector_planned"]
        == stats["vector_submitted"]
        == stats["vector_started"]
        == stats["vector_done"]
    )

    # A-4: the same keys reach the timings the cancel log line and trace carry.
    from genesis.memory import proactive

    timings: dict = {}
    proactive._fold_engine_substages(timings, stats)
    for key in ("reembed", "vector_queue", "vector_call", "vector", "assembly"):
        assert key in timings, f"{key} lost in the fold: {sorted(timings)}"
    for key in ("vector_planned", "vector_submitted", "vector_started", "vector_done"):
        assert timings[key] == stats[key]

    # Drain the deferred task so it doesn't outlive the test.
    for _ in range(20):
        if mock_qdrant.update_payload.call_count > 0:
            break
        await asyncio.sleep(0.02)
