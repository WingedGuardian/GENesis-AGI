"""Tests for dream cycle consolidation engine."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sqlite3
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from genesis.memory.dream_cycle import (
    _CAPACITY_ABORT_THRESHOLD,
    _SLICE_ATTEMPT_CAP,
    MAX_BUCKET_SIZE,
    MAX_CLUSTER_SIZE,
    WORKLIST_WORK_TYPE,
    _build_synthesis_prompt,
    _CapacityBreaker,
    _parse_synthesis_response,
    _persist_worklist,
    _rank_and_cap_clusters,
    _read_mem_available_mb,
    _size_distribution,
    _synthesize_clusters,
    _UnionFind,
    run,
    run_synthesis_drain,
)
from genesis.resilience.deferred_work import DeferredWorkQueue


@pytest.fixture
def db(file_db):
    return file_db


def _fake_cluster(n: int = 2, wing: str = "memory", room: str = "store"):
    """A minimal cluster of n memory points for synthesis-loop tests."""
    return [
        {"id": f"{wing}-{room}-{i}", "wing": wing, "room": room,
         "payload": {"content": f"fact {i}", "confidence": 0.8}}
        for i in range(n)
    ]


def _created_synthesis(db, mid: str):
    async def create(*args, **kwargs):
        from genesis.db.crud import memory

        await memory.create_metadata(db, memory_id=mid, created_at="2026-03-11T12:00:00+00:00")
        return mid, True

    return AsyncMock(side_effect=create)


def _fresh_report():
    return {
        "clusters_merged": 0, "clusters_skipped_large": 0,
        "memories_deprecated": 0, "adversarial_blocked": 0,
        "shrink_gate_blocked": 0, "rollback_flagged": False,
        "aborted_capacity": False, "errors": [],
    }

# All Qdrant functions are imported inside function bodies, so we patch
# at the source (genesis.qdrant.collections.*) not at dream_cycle.*.
_SCROLL = "genesis.qdrant.collections.scroll_points"
_SEARCH = "genesis.qdrant.collections.search"
_UPDATE = "genesis.qdrant.collections.update_payload"
_DELETE = "genesis.qdrant.collections.delete_point"
_BATCH_VEC = "genesis.memory.dream_cycle._batch_get_vectors"


# ── Capacity breaker ─────────────────────────────────────────────────────


class TestCapacityBreaker:
    def test_trips_after_threshold_consecutive_exhaustions(self):
        b = _CapacityBreaker(threshold=3)
        assert b.tripped is False
        b.record_exhaustion()
        b.record_exhaustion()
        assert b.tripped is False
        b.record_exhaustion()
        assert b.tripped is True

    def test_progress_resets_the_streak(self):
        b = _CapacityBreaker(threshold=3)
        b.record_exhaustion()
        b.record_exhaustion()
        b.record_progress()
        b.record_exhaustion()
        b.record_exhaustion()
        assert b.tripped is False


class TestSynthesizeClustersBreaker:
    @pytest.mark.asyncio
    async def test_aborts_on_consecutive_exhaustion(self):
        """Provider-chain exhaustion aborts the loop after the threshold instead
        of grinding every cluster (the 2026-06-14 pathology)."""
        clusters = [_fake_cluster() for _ in range(_CAPACITY_ABORT_THRESHOLD + 3)]
        router = AsyncMock()
        router.route_call = AsyncMock(return_value=MagicMock(
            success=False, error="All providers exhausted",
        ))
        report = _fresh_report()
        await _synthesize_clusters(
            clusters, run_id="t", qdrant=MagicMock(), db=AsyncMock(),
            router=router, store=AsyncMock(),
            max_merges=100, max_cluster_size=10, report=report,
        )
        assert report["aborted_capacity"] is True
        assert report["clusters_merged"] == 0
        # Aborted after ~threshold attempts, NOT all clusters
        assert len(report["errors"]) == _CAPACITY_ABORT_THRESHOLD
        # rollback flag must NOT fire on a capacity abort
        assert report["rollback_flagged"] is False

    @pytest.mark.asyncio
    async def test_quality_blocks_do_not_abort(self):
        """Genuine adversarial quality blocks do NOT trip the capacity breaker —
        every cluster is processed."""
        n = _CAPACITY_ABORT_THRESHOLD + 3
        clusters = [_fake_cluster() for _ in range(n)]
        synthesis_json = json.dumps({
            "content": "consolidated " * 20, "tags": ["t"], "confidence": 0.9,
            "memory_class": "fact", "wing": "memory", "room": "store",
            "synthesis_notes": "x",
        })
        challenge_fail = json.dumps({"verdict": "FAIL", "missing": ["a detail"]})

        async def _call(call_site, messages, **kw):
            if call_site == "dream_cycle_synthesis":
                return MagicMock(success=True, content=synthesis_json)
            return MagicMock(success=True, content=challenge_fail)
        router = AsyncMock()
        router.route_call = AsyncMock(side_effect=_call)
        report = _fresh_report()
        await _synthesize_clusters(
            clusters, run_id="t", qdrant=MagicMock(), db=AsyncMock(),
            router=router, store=AsyncMock(),
            max_merges=100, max_cluster_size=10, report=report,
        )
        assert report["aborted_capacity"] is False
        assert report["adversarial_blocked"] == n
        assert report["clusters_merged"] == 0


# ── Union-Find ───────────────────────────────────────────────────────────


class TestUnionFind:
    def test_singleton(self):
        uf = _UnionFind()
        assert uf.find("a") == "a"

    def test_union_two(self):
        uf = _UnionFind()
        uf.union("a", "b")
        assert uf.find("a") == uf.find("b")

    def test_union_chain(self):
        uf = _UnionFind()
        uf.union("a", "b")
        uf.union("b", "c")
        assert uf.find("a") == uf.find("c")

    def test_components(self):
        uf = _UnionFind()
        uf.union("a", "b")
        uf.union("c", "d")
        comps = uf.components()
        roots = list(comps.keys())
        assert len(roots) == 2
        sizes = sorted(len(v) for v in comps.values())
        assert sizes == [2, 2]

    def test_no_false_merge(self):
        uf = _UnionFind()
        uf.find("a")
        uf.find("b")
        assert uf.find("a") != uf.find("b")


# ── Prompt Building ──────────────────────────────────────────────────────


class TestBuildSynthesisPrompt:
    def test_includes_all_memories(self):
        cluster = [
            {"id": "m1", "payload": {"content": "fact A", "confidence": 0.9, "source": "s1", "created_at": "2026-01-01"}},
            {"id": "m2", "payload": {"content": "fact B", "confidence": 0.7, "source": "s2", "created_at": "2026-01-02"}},
        ]
        prompt = _build_synthesis_prompt(cluster, "memory", "retrieval")
        assert "fact A" in prompt
        assert "fact B" in prompt
        assert "wing=memory" in prompt
        assert "room=retrieval" in prompt
        assert "2 total" in prompt

    def test_handles_missing_fields(self):
        cluster = [
            {"id": "m1", "payload": {"content": "x"}},
            {"id": "m2", "payload": {"content": "y"}},
        ]
        prompt = _build_synthesis_prompt(cluster, "general", "uncategorized")
        assert "x" in prompt
        assert "y" in prompt


# ── Response Parsing ─────────────────────────────────────────────────────


class TestParseSynthesisResponse:
    def test_valid_json(self):
        response = json.dumps({
            "content": "merged content",
            "tags": ["a", "b"],
            "confidence": 0.95,
            "memory_class": "fact",
            "wing": "memory",
            "room": "store",
            "synthesis_notes": "combined A and B",
        })
        result = _parse_synthesis_response(response, "default_wing", "default_room")
        assert result["content"] == "merged content"
        assert result["confidence"] == 0.95
        assert result["wing"] == "memory"

    def test_json_with_markdown_fences(self):
        response = '```json\n{"content": "test", "tags": []}\n```'
        result = _parse_synthesis_response(response, "w", "r")
        assert result["content"] == "test"

    def test_invalid_json_fallback(self):
        response = "This is not JSON at all"
        result = _parse_synthesis_response(response, "w", "r")
        assert result["content"] == response
        assert result["wing"] == "w"
        assert result["room"] == "r"

    def test_missing_content_field(self):
        response = json.dumps({"tags": ["a"]})
        result = _parse_synthesis_response(response, "w", "r")
        # Falls back to raw response
        assert "tags" in result["content"]


# ── Size Distribution ────────────────────────────────────────────────────


class TestSizeDistribution:
    def test_categorizes_correctly(self):
        clusters = [
            [{"id": "1"}, {"id": "2"}],
            [{"id": "1"}, {"id": "2"}, {"id": "3"}],
            [{"id": str(i)} for i in range(5)],
            [{"id": str(i)} for i in range(8)],
            [{"id": str(i)} for i in range(15)],
        ]
        dist = _size_distribution(clusters)
        assert dist["2-3"] == 2
        assert dist["4-5"] == 1
        assert dist["6-10"] == 1
        assert dist["11+"] == 1


# ── Dry-Run Integration ─────────────────────────────────────────────────


class TestDryRun:
    @pytest.mark.asyncio
    async def test_dry_run_returns_report_without_changes(self):
        """Dry run clusters + persists the worklist but stores no memories."""
        mock_qdrant = MagicMock()
        mock_db = AsyncMock()
        mock_router = AsyncMock()
        mock_store = AsyncMock()

        with patch(_SCROLL) as mock_scroll, \
             patch(_SEARCH) as mock_search, \
             patch(_BATCH_VEC) as mock_vec, \
             patch(
                 "genesis.memory.dream_cycle._persist_worklist",
                 new_callable=AsyncMock,
                 return_value={"enqueued": 1, "oversize_flagged": 0, "superseded": 0},
             ) as mock_persist:
            mock_scroll.return_value = (
                [
                    {"id": "p1", "payload": {"wing": "memory", "room": "store", "content": "fact A", "confidence": 0.9}},
                    {"id": "p2", "payload": {"wing": "memory", "room": "store", "content": "fact A rephrased", "confidence": 0.8}},
                ],
                None,
            )
            mock_search.return_value = [
                {"id": "p2", "score": 0.92, "payload": {}},
            ]
            mock_vec.return_value = {"p1": [0.1] * 768, "p2": [0.1] * 768}

            report = await run(
                qdrant=mock_qdrant,
                db=mock_db,
                router=mock_router,
                store=mock_store,
                dry_run=True,
            )

        assert report["dry_run"] is True
        assert report["clusters_found"] >= 1
        # Worklist maintenance runs in ALL modes — clustering + enqueue IS the
        # weekly job; the merge decision is gated on the drain side.
        mock_persist.assert_awaited_once()
        assert report["worklist_enqueued"] == 1
        # Synthesis-outcome keys moved to the drain report — a permanent
        # "0 merged" here must not masquerade as a synthesis result.
        assert "clusters_merged" not in report
        # Consolidation must not write any new memories in dry_run
        mock_store.store.assert_not_called()
        mock_store.store_reporting_creation.assert_not_called()
        # Note: Sprint 2 phases (link repair, entity resolution, etc.) may
        # issue read-only DB queries even in dry_run — that's expected.
        # The key assertion is that no synthesized memories were stored.


class TestSynthesizeClustersSkipsLarge:
    @pytest.mark.asyncio
    async def test_oversize_cluster_skipped_no_llm(self):
        """Defense-in-depth: even if an oversize cluster reaches synthesis
        (worklist excludes them at enqueue), it is skipped without LLM calls."""
        router = AsyncMock()
        report = _fresh_report()
        await _synthesize_clusters(
            [_fake_cluster(MAX_CLUSTER_SIZE + 2)],
            run_id="t", qdrant=MagicMock(), db=AsyncMock(),
            router=router, store=AsyncMock(),
            max_merges=100, max_cluster_size=MAX_CLUSTER_SIZE, report=report,
        )
        assert report["clusters_skipped_large"] == 1
        assert report["clusters_merged"] == 0
        router.route_call.assert_not_called()


# ── Worklist persistence (weekly → queue) ───────────────────────────────


def _clusters_of_sizes(*sizes: int):
    return [_fake_cluster(n, room=f"r{i}") for i, n in enumerate(sizes)]


class TestWorklist:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("action", ["ABORT", "IGNORE"])
    async def test_failed_second_insert_preserves_the_previous_batch(self, db, action):
        async def pending():
            return await db.execute_fetchall(
                "SELECT id, payload_json FROM deferred_work_queue ORDER BY id",
            )

        await _persist_worklist(db, _clusters_of_sizes(2), weekly_run_id="previous")
        prior = await pending()
        fail = "RAISE(ABORT, 'fixture rejection')" if action == "ABORT" else "RAISE(IGNORE)"
        await db.execute(
            f"""CREATE TRIGGER reject_second_worklist_slice BEFORE INSERT ON deferred_work_queue
                WHEN json_extract(NEW.payload_json, '$.room') = 'r1'
                BEGIN SELECT {fail}; END""",
        )
        await db.commit()
        with pytest.raises((sqlite3.IntegrityError, RuntimeError)):
            await _persist_worklist(db, _clusters_of_sizes(3, 2), weekly_run_id="replacement")

        assert await pending() == prior

    @pytest.mark.asyncio
    async def test_publication_after_a_failed_link_insert_does_not_wait_on_the_shared_connection(
        self, db, monkeypatch,
    ):
        """A failed insert's implicit transaction is settled before the owned writer opens."""
        from genesis.db.crud import memory_links
        from genesis.memory import dream_cycle

        async def racing_cross_wing_scan(*, db, **_kwargs):
            link = dict(source_id="a", target_id="b", link_type="related_to", created_at="t")
            await memory_links.create(db, **link)
            # The real scan ignores a duplicate link the same way.
            with contextlib.suppress(sqlite3.IntegrityError):
                await memory_links.create(db, **link)
            assert db.in_transaction
            return [], {}

        clusters = _clusters_of_sizes(3, 2)
        monkeypatch.setenv("GENESIS_DREAM_SHIELD_DISABLED", "1")
        monkeypatch.setattr(dream_cycle, "_read_mem_available_mb", lambda: None)
        monkeypatch.setattr(
            dream_cycle, "_scroll_and_group",
            AsyncMock(return_value={("memory", "store"): [{"id": "a"}, {"id": "b"}]}),
        )
        monkeypatch.setattr(dream_cycle, "_cluster_bucket", AsyncMock(return_value=clusters))
        monkeypatch.setattr(dream_cycle, "_cross_wing_scan", racing_cross_wing_scan)
        for phase_path in (
            "dream_link_repair.run_link_repair",
            "dream_entity_scan.run_entity_resolution",
            "dream_orphan_detection.run_orphan_detection",
            "dream_centrality.run_centrality_recompute",
        ):
            monkeypatch.setattr(f"genesis.memory.{phase_path}", AsyncMock(return_value={}))

        report = await asyncio.wait_for(
            run(qdrant=MagicMock(), db=db, router=AsyncMock(), store=AsyncMock(), dry_run=True),
            timeout=4,
        )

        assert report["worklist_enqueued"] == 2
        assert not any(entry["phase"] == "worklist_persist" for entry in report["errors"])
        assert not db.in_transaction
        queue = DeferredWorkQueue(db)
        assert await queue.count_pending(work_type=WORKLIST_WORK_TYPE) == 2

    @pytest.mark.asyncio
    async def test_failed_write_then_failed_close_raises_the_write_with_a_note(self, db, monkeypatch):
        from genesis.db.connection import SerializedConnection

        await _persist_worklist(db, _clusters_of_sizes(2), weekly_run_id="previous")
        prior = await db.execute_fetchall("SELECT id FROM deferred_work_queue")
        await db.execute(
            """CREATE TRIGGER reject_worklist_slice BEFORE INSERT ON deferred_work_queue
               BEGIN SELECT RAISE(ABORT, 'fixture rejection'); END""",
        )
        await db.commit()
        close = SerializedConnection.close

        async def close_then_raise(connection):
            await close(connection)
            if connection is not db:
                raise RuntimeError("fixture close failure")

        with monkeypatch.context() as patcher:
            patcher.setattr(SerializedConnection, "close", close_then_raise)
            with pytest.raises(sqlite3.IntegrityError) as raised:
                await _persist_worklist(db, _clusters_of_sizes(3), weekly_run_id="replacement")

        assert any("fixture close failure" in note for note in raised.value.__notes__)
        assert await db.execute_fetchall("SELECT id FROM deferred_work_queue") == prior

    @pytest.mark.asyncio
    async def test_cancellation_before_commit_keeps_the_visible_batch(self, db, monkeypatch):
        from genesis.db.connection import SerializedConnection

        queue = DeferredWorkQueue(db)
        await _persist_worklist(db, _clusters_of_sizes(2), weekly_run_id="previous")
        previous = await queue.next_pending(work_type=WORKLIST_WORK_TYPE)
        ready = asyncio.Event()
        resume = asyncio.Event()
        commit = SerializedConnection.commit

        async def pause_commit(connection):
            if connection is not db:
                ready.set()
                await resume.wait()
            await commit(connection)

        with monkeypatch.context() as patcher:
            patcher.setattr(SerializedConnection, "commit", pause_commit)
            replacement = asyncio.create_task(
                _persist_worklist(db, _clusters_of_sizes(4, 3), weekly_run_id="new"),
            )
            try:
                await asyncio.wait_for(ready.wait(), timeout=5)
                visible = await queue.next_pending(work_type=WORKLIST_WORK_TYPE)
                assert visible["id"] == previous["id"]
                assert await queue.count_pending(work_type=WORKLIST_WORK_TYPE) == 1
            finally:
                replacement.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await replacement

        after_cancel = await queue.next_pending(work_type=WORKLIST_WORK_TYPE)
        assert after_cancel["id"] == previous["id"]
        result = await _persist_worklist(db, _clusters_of_sizes(4, 3), weekly_run_id="retry")
        assert result["superseded"] == 1
        assert await queue.count_pending(work_type=WORKLIST_WORK_TYPE) == 2

    @pytest.mark.asyncio
    async def test_cancellation_during_sqlite_commit_publishes_the_complete_batch(self, db, monkeypatch):
        from genesis.db import connection

        await _persist_worklist(db, _clusters_of_sizes(2), weekly_run_id="previous")
        loop = asyncio.get_running_loop()
        committing = asyncio.Event()
        resume = threading.Event()
        open_db = connection.get_db

        def trace(sql):
            if sql == "COMMIT":
                loop.call_soon_threadsafe(committing.set)
                resume.wait(timeout=10)

        async def traced_writer(*args, **kwargs):
            writer = await open_db(*args, **kwargs)
            await writer.set_trace_callback(trace)
            return writer

        monkeypatch.setattr(connection, "get_db", traced_writer)
        replacement = asyncio.create_task(
            _persist_worklist(db, _clusters_of_sizes(4, 3), weekly_run_id="replacement"),
        )
        try:
            await asyncio.wait_for(committing.wait(), timeout=5)
        finally:
            # Unconditional, so a timeout cannot leave the task to outlive the fixture.
            replacement.cancel()
            resume.set()
            (outcome,) = await asyncio.gather(replacement, return_exceptions=True)

        assert isinstance(outcome, asyncio.CancelledError)
        rows = await db.execute_fetchall(
            "SELECT json_extract(payload_json, '$.weekly_run_id') FROM deferred_work_queue",
        )
        assert [row[0] for row in rows] == ["replacement", "replacement"]

    @pytest.mark.asyncio
    async def test_empty_complete_batch_preserves_claimed_and_unrelated_rows(self, db):
        queue = DeferredWorkQueue(db)
        await _persist_worklist(db, _clusters_of_sizes(4, 2), weekly_run_id="previous")
        claimed = await queue.next_pending(work_type=WORKLIST_WORK_TYPE)
        assert await queue.claim_pending(claimed["id"])
        stale = await queue.next_pending(work_type=WORKLIST_WORK_TYPE)
        other = await queue.enqueue("other", None, 50, "{}", "fixture")

        result = await _persist_worklist(db, [], weekly_run_id="empty")

        assert result["superseded"] == 1
        assert result["enqueued"] == 0
        assert not await queue.claim_pending(stale["id"])
        rows = await db.execute_fetchall("SELECT id, status FROM deferred_work_queue")
        assert {tuple(row) for row in rows} == {(claimed["id"], "processing"), (other, "pending")}

    @pytest.mark.asyncio
    async def test_daily_drain_does_not_rehydrate_an_already_claimed_slice(self, db, monkeypatch):
        queue = DeferredWorkQueue(db)
        await _persist_worklist(db, _clusters_of_sizes(2), weekly_run_id="previous")
        stale = await queue.next_pending(work_type=WORKLIST_WORK_TYPE)
        assert await queue.claim_pending(stale["id"])
        monkeypatch.setattr(DeferredWorkQueue, "next_pending", AsyncMock(return_value=stale))
        rehydrate = MagicMock(return_value=[])
        monkeypatch.setattr("genesis.memory.dream_cycle._rehydrate_cluster", rehydrate)

        await run_synthesis_drain(
            qdrant=MagicMock(), db=db, router=AsyncMock(), store=AsyncMock(),
            budget=1, dry_run=True,
        )

        rehydrate.assert_not_called()

    @pytest.mark.asyncio
    async def test_enqueues_value_ordered_and_supersedes(self, db):
        """Slices drain biggest-first; a fresh weekly run replaces the old list."""
        queue = DeferredWorkQueue(db)
        result = await _persist_worklist(
            db, _clusters_of_sizes(2, 5, 3), weekly_run_id="week-1",
        )
        assert result == {"enqueued": 3, "oversize_flagged": 0, "superseded": 0}
        assert await queue.count_pending(work_type=WORKLIST_WORK_TYPE) == 3

        # FIFO-within-priority == enqueue order == size desc
        first = await queue.next_pending(work_type=WORKLIST_WORK_TYPE)
        payload = json.loads(first["payload_json"])
        assert len(payload["member_ids"]) == 5
        assert payload["weekly_run_id"] == "week-1"
        assert payload["value_score"] == 5

        # A fresh weekly re-cluster is authoritative: old rows deleted
        result2 = await _persist_worklist(
            db, _clusters_of_sizes(4), weekly_run_id="week-2",
        )
        assert result2["superseded"] == 3
        assert await queue.count_pending(work_type=WORKLIST_WORK_TYPE) == 1
        only = await queue.next_pending(work_type=WORKLIST_WORK_TYPE)
        assert json.loads(only["payload_json"])["weekly_run_id"] == "week-2"

    @pytest.mark.asyncio
    async def test_top_k_cap(self, db):
        """Only the top-K by value are persisted; the tail is dropped."""
        queue = DeferredWorkQueue(db)
        result = await _persist_worklist(
            db, _clusters_of_sizes(2, 6, 3, 5, 4), weekly_run_id="w", cap=3,
        )
        assert result["enqueued"] == 3
        sizes = []
        for _ in range(3):
            item = await queue.next_pending(work_type=WORKLIST_WORK_TYPE)
            sizes.append(json.loads(item["payload_json"])["value_score"])
            await queue.mark_completed(item["id"])
        assert sizes == [6, 5, 4]

    @pytest.mark.asyncio
    async def test_oversize_excluded_and_flagged(self, db):
        """Clusters > MAX_CLUSTER_SIZE never enter the worklist (FM-1) — they
        would rank FIRST (size desc) yet be unmergeable, wasting drain budget
        weekly and making shadow reports unfaithful to live behavior."""
        queue = DeferredWorkQueue(db)
        clusters = [_fake_cluster(MAX_CLUSTER_SIZE + 3), _fake_cluster(3)]
        result = await _persist_worklist(db, clusters, weekly_run_id="w")
        assert result["enqueued"] == 1
        assert result["oversize_flagged"] == 1
        item = await queue.next_pending(work_type=WORKLIST_WORK_TYPE)
        assert len(json.loads(item["payload_json"])["member_ids"]) == 3

    def test_rank_and_cap_excludes_oversize(self):
        ranked = _rank_and_cap_clusters(
            _clusters_of_sizes(12, 4, 2), cap=10, max_cluster_size=10,
        )
        assert [len(c) for c in ranked] == [4, 2]


# ── Daily synthesis drain ────────────────────────────────────────────────


def _drain_qdrant(points_by_id: dict[str, dict]):
    """Qdrant mock for the drain: healthy preflight + batch retrieve that
    returns only the ids present in ``points_by_id`` (Qdrant semantics)."""
    q = MagicMock()

    def _retrieve(*, collection_name, ids, with_payload, with_vectors):
        return [
            SimpleNamespace(id=i, payload=points_by_id[i])
            for i in ids if i in points_by_id
        ]

    q.retrieve = MagicMock(side_effect=_retrieve)
    return q


def _live_points(cluster) -> dict[str, dict]:
    return {item["id"]: dict(item["payload"]) for item in cluster}


class TestSynthesisDrain:
    @pytest.mark.asyncio
    async def test_shadow_reports_would_merge_without_mutation(self, db):
        """SHADOW exercises the full queue lifecycle: no LLM, no writes."""
        clusters = _clusters_of_sizes(3, 2)
        await _persist_worklist(db, clusters, weekly_run_id="w")
        points = {**_live_points(clusters[0]), **_live_points(clusters[1])}
        router = AsyncMock()
        store = AsyncMock()

        report = await run_synthesis_drain(
            qdrant=_drain_qdrant(points), db=db, router=router, store=store,
            budget=10, dry_run=True,
        )

        assert report["dry_run"] is True
        assert report["drained"] == 2
        assert report["would_merge"] == 2
        assert report["clusters_merged"] == 0
        router.route_call.assert_not_called()
        store.store.assert_not_called()
        store.store_reporting_creation.assert_not_called()
        queue = DeferredWorkQueue(db)
        assert await queue.count_pending(work_type=WORKLIST_WORK_TYPE) == 0

    @pytest.mark.asyncio
    async def test_drain_honors_budget(self, db):
        """At most ``budget`` slices are consumed per drain."""
        clusters = _clusters_of_sizes(2, 2, 2, 2, 2)
        await _persist_worklist(db, clusters, weekly_run_id="w")
        points: dict[str, dict] = {}
        for c in clusters:
            points.update(_live_points(c))

        report = await run_synthesis_drain(
            qdrant=_drain_qdrant(points), db=db,
            router=AsyncMock(), store=AsyncMock(), budget=2, dry_run=True,
        )

        assert report["drained"] == 2
        queue = DeferredWorkQueue(db)
        assert await queue.count_pending(work_type=WORKLIST_WORK_TYPE) == 3

    @pytest.mark.asyncio
    async def test_stale_slice_completed_not_discarded(self, db):
        """<2 live members = normal lifecycle no-op: completed, NOT discarded —
        discarded rows surface as failures on the dashboard errors view (FM-5)."""
        cluster = _fake_cluster(2)
        await _persist_worklist(db, [cluster], weekly_run_id="w")
        points = _live_points(cluster)
        points[cluster[0]["id"]]["deprecated"] = True  # one member deprecated

        report = await run_synthesis_drain(
            qdrant=_drain_qdrant(points), db=db,
            router=AsyncMock(), store=AsyncMock(), budget=10, dry_run=True,
        )

        assert report["stale_skipped"] == 1
        assert report["would_merge"] == 0
        cursor = await db.execute(
            "SELECT status FROM deferred_work_queue WHERE work_type = ?",
            (WORKLIST_WORK_TYPE,),
        )
        rows = await cursor.fetchall()
        assert [r["status"] for r in rows] == ["completed"]

    @pytest.mark.asyncio
    async def test_qdrant_preflight_abort_consumes_nothing(self, db):
        """Qdrant down at drain start: abort without touching the worklist —
        an outage must not mass-discard the week's top-value slices (FM-2)."""
        await _persist_worklist(db, _clusters_of_sizes(2), weekly_run_id="w")
        qdrant = MagicMock()
        qdrant.get_collection = MagicMock(side_effect=ConnectionError("down"))

        report = await run_synthesis_drain(
            qdrant=qdrant, db=db,
            router=AsyncMock(), store=AsyncMock(), budget=10, dry_run=True,
        )

        assert report["aborted_infra"] is True
        assert report["drained"] == 0
        queue = DeferredWorkQueue(db)
        assert await queue.count_pending(work_type=WORKLIST_WORK_TYPE) == 1

    @pytest.mark.asyncio
    async def test_mid_drain_infra_error_resets_item(self, db):
        """Qdrant dies after preflight: in-flight item goes back to pending
        and the drain aborts — never discard on infrastructure failure (FM-2)."""
        await _persist_worklist(db, _clusters_of_sizes(2), weekly_run_id="w")
        qdrant = MagicMock()
        qdrant.retrieve = MagicMock(side_effect=ConnectionError("died mid-drain"))

        report = await run_synthesis_drain(
            qdrant=qdrant, db=db,
            router=AsyncMock(), store=AsyncMock(), budget=10, dry_run=True,
        )

        assert report["aborted_infra"] is True
        assert report["drained"] == 0
        queue = DeferredWorkQueue(db)
        assert await queue.count_pending(work_type=WORKLIST_WORK_TYPE) == 1

    @pytest.mark.asyncio
    async def test_superseded_item_skipped(self, db):
        """claim_pending returning False (row deleted by a racing weekly
        supersede) skips the item instead of processing a ghost (FM-10)."""
        cluster = _fake_cluster(2)
        await _persist_worklist(db, [cluster], weekly_run_id="w")

        with patch.object(
            DeferredWorkQueue, "claim_pending",
            new_callable=AsyncMock, return_value=False,
        ):
            report = await run_synthesis_drain(
                qdrant=_drain_qdrant(_live_points(cluster)), db=db,
                router=AsyncMock(), store=AsyncMock(), budget=3, dry_run=True,
            )

        assert report["drained"] == 0
        assert report["would_merge"] == 0

    @pytest.mark.asyncio
    async def test_live_drain_synthesizes_and_deprecates(self, db):
        """LIVE drain: rehydrates, calls LLM, stores synthesis, deprecates
        originals, and completes the queue item (the old weekly live path,
        now driven from the drain)."""
        cluster = _fake_cluster(2)
        await _persist_worklist(db, [cluster], weekly_run_id="w")

        store = AsyncMock()
        store.store_reporting_creation = _created_synthesis(db, "new-synth-id")
        store.linker = None
        synthesis_json = json.dumps({
            "content": "Merged fact 0 and fact 1 into one canonical record",
            "tags": ["test"], "confidence": 0.9, "memory_class": "fact",
            "wing": "memory", "room": "store", "synthesis_notes": "combined",
        })
        adversarial_json = json.dumps({"verdict": "PASS"})
        router = AsyncMock()
        router.route_call = AsyncMock(side_effect=[
            MagicMock(success=True, content=synthesis_json),
            MagicMock(success=True, content=adversarial_json),
        ])

        with patch(_UPDATE) as mock_update:
            report = await run_synthesis_drain(
                qdrant=_drain_qdrant(_live_points(cluster)), db=db,
                router=router, store=store, budget=10, dry_run=False,
            )

        assert report["dry_run"] is False
        assert report["clusters_merged"] == 1
        assert report["memories_deprecated"] == 2
        store.store_reporting_creation.assert_called_once()
        assert (
            store.store_reporting_creation.call_args[1]["source_pipeline"] == "dream_cycle"
        )
        # 1 synthesized_from + 2 deprecated originals
        assert mock_update.call_count >= 3
        cursor = await db.execute(
            "SELECT status FROM deferred_work_queue WHERE work_type = ?",
            (WORKLIST_WORK_TYPE,),
        )
        rows = await cursor.fetchall()
        assert [r["status"] for r in rows] == ["completed"]

    @pytest.mark.asyncio
    async def test_live_drain_rewires_external_links(self, db):
        """LIVE merge copies an original's external edge onto the synthesis so it
        does not dangle on the deprecated original (COPY — original keeps its edge)."""
        from genesis.db.crud import memory_links

        cluster = _fake_cluster(2)  # ids memory-store-0, memory-store-1
        await _persist_worklist(db, [cluster], weekly_run_id="w")
        await db.execute(
            "INSERT INTO memory_metadata (memory_id, created_at, deprecated) VALUES (?,?,0)",
            ("ext-neighbor", "2026-01-01T00:00:00+00:00"),
        )
        await memory_links.create(
            db, source_id="memory-store-0", target_id="ext-neighbor",
            link_type="supports", strength=0.7, created_at="2026-01-01",
        )
        await db.commit()

        store = AsyncMock()
        store.store_reporting_creation = _created_synthesis(db, "new-synth-id")
        store.linker = None
        synthesis_json = json.dumps({
            "content": "Merged fact 0 and fact 1 into one canonical record",
            "tags": ["test"], "confidence": 0.9, "memory_class": "fact",
            "wing": "memory", "room": "store", "synthesis_notes": "combined",
        })
        router = AsyncMock()
        router.route_call = AsyncMock(side_effect=[
            MagicMock(success=True, content=synthesis_json),
            MagicMock(success=True, content=json.dumps({"verdict": "PASS"})),
        ])

        with patch(_UPDATE):
            report = await run_synthesis_drain(
                qdrant=_drain_qdrant(_live_points(cluster)), db=db,
                router=router, store=store, budget=10, dry_run=False,
            )

        assert report["links_copied"] >= 1
        syn_pairs = {
            (link["source_id"], link["target_id"])
            for link in await memory_links.get_links_for(db, "new-synth-id")
        }
        assert ("new-synth-id", "ext-neighbor") in syn_pairs  # rewired
        # COPY: the (now-deprecated) original still holds its edge.
        orig_pairs = {
            (link["source_id"], link["target_id"])
            for link in await memory_links.get_links_for(db, "memory-store-0")
        }
        assert ("memory-store-0", "ext-neighbor") in orig_pairs

    @pytest.mark.asyncio
    async def test_live_drain_records_synthesis_as_successor(self, db):
        """Each retired original names the synthesis in SQLite ``superseded_by``
        (+ ``superseded_at``), not only in its Qdrant payload — the forward
        pointer recall and the supersession chain read. ``deprecated_at`` is
        still stamped: synthesis copies edges first, so link aging is safe."""
        cluster = _fake_cluster(2)
        await _persist_worklist(db, [cluster], weekly_run_id="w")
        for item in cluster:
            await db.execute(
                "INSERT INTO memory_metadata (memory_id, created_at, deprecated) "
                "VALUES (?,?,0)",
                (item["id"], "2026-01-01T00:00:00+00:00"),
            )
        await db.commit()

        store = AsyncMock()
        store.store_reporting_creation = _created_synthesis(db, "new-synth-id")
        store.linker = None
        synthesis_json = json.dumps({
            "content": "Merged fact 0 and fact 1 into one canonical record",
            "tags": ["test"], "confidence": 0.9, "memory_class": "fact",
            "wing": "memory", "room": "store", "synthesis_notes": "combined",
        })
        router = AsyncMock()
        router.route_call = AsyncMock(side_effect=[
            MagicMock(success=True, content=synthesis_json),
            MagicMock(success=True, content=json.dumps({"verdict": "PASS"})),
        ])

        with patch(_UPDATE):
            report = await run_synthesis_drain(
                qdrant=_drain_qdrant(_live_points(cluster)), db=db,
                router=router, store=store, budget=10, dry_run=False,
            )

        assert report["memories_deprecated"] == 2
        for item in cluster:
            cur = await db.execute(
                "SELECT deprecated, superseded_by, superseded_at, deprecated_at "
                "FROM memory_metadata WHERE memory_id = ?",
                (item["id"],),
            )
            row = dict(await cur.fetchone())
            assert row["deprecated"] == 1
            assert row["superseded_by"] == "new-synth-id"
            assert row["superseded_at"] is not None
            assert row["deprecated_at"] is not None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("dedup_target", ["original", "unrelated"])
    async def test_synthesis_deduped_onto_an_existing_memory_is_blocked(
        self, db, dedup_target,
    ):
        """When exact-content dedup returns an EXISTING memory instead of
        creating one, nothing may be written: that memory would otherwise be
        stamped as this run's synthesis (rollback hard-deletes those) and the
        originals pointed at it. Covers a hit on one of the cluster's own
        originals (which would also point at itself) and on an unrelated one."""
        cluster = _fake_cluster(2)
        await _persist_worklist(db, [cluster], weekly_run_id="w")
        for item in cluster:
            await db.execute(
                "INSERT INTO memory_metadata (memory_id, created_at, deprecated) "
                "VALUES (?,?,0)",
                (item["id"], "2026-01-01T00:00:00+00:00"),
            )
        await db.commit()

        store = AsyncMock()
        existing_id = cluster[0]["id"] if dedup_target == "original" else "old-unrelated"
        if dedup_target == "unrelated":
            await db.execute(
                "INSERT INTO memory_metadata (memory_id, created_at, deprecated) "
                "VALUES (?,?,0)",
                (existing_id, "2025-01-01T00:00:00+00:00"),
            )
            await db.commit()
        store.store_reporting_creation = AsyncMock(return_value=(existing_id, False))
        store.linker = None
        synthesis_json = json.dumps({
            "content": "Merged fact 0 and fact 1 into one canonical record",
            "tags": ["test"], "confidence": 0.9, "memory_class": "fact",
            "wing": "memory", "room": "store", "synthesis_notes": "combined",
        })
        router = AsyncMock()
        router.route_call = AsyncMock(side_effect=[
            MagicMock(success=True, content=synthesis_json),
            MagicMock(success=True, content=json.dumps({"verdict": "PASS"})),
        ])

        with patch(_UPDATE) as mock_update:
            report = await run_synthesis_drain(
                qdrant=_drain_qdrant(_live_points(cluster)), db=db,
                router=router, store=store, budget=10, dry_run=False,
            )

        assert report["clusters_merged"] == 0
        assert report["memories_deprecated"] == 0
        mock_update.assert_not_called()
        for mid in {item["id"] for item in cluster} | {existing_id}:
            cur = await db.execute(
                "SELECT deprecated, superseded_by, dream_cycle_run_id "
                "FROM memory_metadata WHERE memory_id = ?",
                (mid,),
            )
            row = dict(await cur.fetchone())
            assert row == {
                "deprecated": 0, "superseded_by": None, "dream_cycle_run_id": None,
            }


# ── Daily drain: capacity-recovery lifecycle (PR-4) ──────────────────────


class TestSynthesisDrainCapacityRecovery:
    """A capacity-failed slice (provider chain / adversarial review exhausted,
    or left un-attempted by a breaker trip) is RESET to pending for a future
    drain instead of being silently completed — the cognition-loss net. A retry
    cap completes-with-warning past ``_SLICE_ATTEMPT_CAP`` claims (no infinite
    retry). Merged/quality-blocked/error slices still complete as before."""

    @staticmethod
    async def _rows(db):
        cursor = await db.execute(
            "SELECT id, status, attempts FROM deferred_work_queue "
            "WHERE work_type = ?",
            (WORKLIST_WORK_TYPE,),
        )
        return await cursor.fetchall()

    @pytest.mark.asyncio
    async def test_exhausted_slice_reset_to_pending(self, db):
        """Provider exhaustion resets the slice to pending (recoverable), NOT
        completed — the drop this PR fixes."""
        cluster = _fake_cluster(2)
        await _persist_worklist(db, [cluster], weekly_run_id="w")
        router = AsyncMock()
        router.route_call = AsyncMock(
            return_value=MagicMock(success=False, error="All providers exhausted")
        )

        report = await run_synthesis_drain(
            qdrant=_drain_qdrant(_live_points(cluster)), db=db,
            router=router, store=AsyncMock(), budget=10, dry_run=False,
        )

        assert report["slices_reset"] == 1
        assert report["slices_capped"] == 0
        assert report["clusters_merged"] == 0
        rows = await self._rows(db)
        assert [r["status"] for r in rows] == ["pending"]
        # Claimed once this drain (claim_pending), then reset — attempts stays 1.
        assert [r["attempts"] for r in rows] == [1]

    @pytest.mark.asyncio
    async def test_slice_at_attempt_cap_completed_with_warning(self, db, caplog):
        """Past _SLICE_ATTEMPT_CAP claims, a still-failing slice is completed
        with a WARNING instead of retried forever."""
        cluster = _fake_cluster(2)
        await _persist_worklist(db, [cluster], weekly_run_id="w")
        # Pre-age so THIS drain's claim is the cap-th attempt.
        await db.execute(
            "UPDATE deferred_work_queue SET attempts = ? WHERE work_type = ?",
            (_SLICE_ATTEMPT_CAP - 1, WORKLIST_WORK_TYPE),
        )
        await db.commit()
        router = AsyncMock()
        router.route_call = AsyncMock(
            return_value=MagicMock(success=False, error="All providers exhausted")
        )

        with caplog.at_level(logging.WARNING):
            report = await run_synthesis_drain(
                qdrant=_drain_qdrant(_live_points(cluster)), db=db,
                router=router, store=AsyncMock(), budget=10, dry_run=False,
            )

        assert report["slices_capped"] == 1
        assert report["slices_reset"] == 0
        rows = await self._rows(db)
        assert [r["status"] for r in rows] == ["completed"]
        assert "without further retry" in caplog.text

    @pytest.mark.asyncio
    async def test_mixed_batch_completes_merged_resets_exhausted(self, db):
        """One drain, two slices: the merged one completes, the exhausted one
        resets — outcomes are mapped per-slice, not batch-wide."""
        big = _fake_cluster(3, room="big")  # bigger → attempted first
        small = _fake_cluster(2, room="small")
        await _persist_worklist(db, [big, small], weekly_run_id="w")
        points = {**_live_points(big), **_live_points(small)}
        synthesis_json = json.dumps({
            "content": "Merged into one canonical record " * 3,
            "tags": ["t"], "confidence": 0.9, "memory_class": "fact",
            "wing": "memory", "room": "store", "synthesis_notes": "x",
        })
        adversarial_json = json.dumps({"verdict": "PASS"})
        store = AsyncMock()
        store.store_reporting_creation = _created_synthesis(db, "synth-id")
        store.linker = None
        router = AsyncMock()
        router.route_call = AsyncMock(side_effect=[
            MagicMock(success=True, content=synthesis_json),   # big: synthesis
            MagicMock(success=True, content=adversarial_json),  # big: adversarial
            MagicMock(success=False, error="exhausted"),        # small: synthesis
        ])

        with patch(_UPDATE):
            report = await run_synthesis_drain(
                qdrant=_drain_qdrant(points), db=db,
                router=router, store=store, budget=10, dry_run=False,
            )

        assert report["clusters_merged"] == 1
        assert report["slices_reset"] == 1
        assert report["slices_capped"] == 0
        rows = await self._rows(db)
        assert sorted(r["status"] for r in rows) == ["completed", "pending"]

    @pytest.mark.asyncio
    async def test_capacity_abort_resets_unattempted_slices(self, db):
        """When the breaker trips mid-batch, the un-attempted slices are reset
        too — a capacity abort must not silently complete untried work."""
        n = _CAPACITY_ABORT_THRESHOLD + 1
        clusters = [_fake_cluster(2, room=f"r{i}") for i in range(n)]
        await _persist_worklist(db, clusters, weekly_run_id="w")
        points: dict[str, dict] = {}
        for c in clusters:
            points.update(_live_points(c))
        router = AsyncMock()
        router.route_call = AsyncMock(
            return_value=MagicMock(success=False, error="All providers exhausted")
        )

        report = await run_synthesis_drain(
            qdrant=_drain_qdrant(points), db=db,
            router=router, store=AsyncMock(), budget=100, dry_run=False,
        )

        assert report["aborted_capacity"] is True
        assert report["slices_reset"] == n  # every slice recoverable, none dropped
        assert report["slices_capped"] == 0
        rows = await self._rows(db)
        assert len(rows) == n
        assert all(r["status"] == "pending" for r in rows)

    @pytest.mark.asyncio
    async def test_capacity_abort_does_not_charge_retry_cap(self, db):
        """During a provider-outage abort, even slices already at the cap
        boundary are RESET, not capped — the breaker lets only a few slices get
        an LLM call per drain, so charging the rest (claimed-but-unattempted, or
        exhausted-during-outage) would drop never-recoverable work after a few
        outage days. The cap is for slice-specific poison, not systemic outages."""
        n = _CAPACITY_ABORT_THRESHOLD + 1
        clusters = [_fake_cluster(2, room=f"r{i}") for i in range(n)]
        await _persist_worklist(db, clusters, weekly_run_id="w")
        # Pre-age EVERY slice to the cap boundary: absent the outage gate, this
        # drain's claim (attempt _SLICE_ATTEMPT_CAP) would complete them all.
        await db.execute(
            "UPDATE deferred_work_queue SET attempts = ? WHERE work_type = ?",
            (_SLICE_ATTEMPT_CAP - 1, WORKLIST_WORK_TYPE),
        )
        await db.commit()
        points: dict[str, dict] = {}
        for c in clusters:
            points.update(_live_points(c))
        router = AsyncMock()
        router.route_call = AsyncMock(
            return_value=MagicMock(success=False, error="All providers exhausted")
        )

        report = await run_synthesis_drain(
            qdrant=_drain_qdrant(points), db=db,
            router=router, store=AsyncMock(), budget=100, dry_run=False,
        )

        assert report["aborted_capacity"] is True
        assert report["slices_capped"] == 0  # outage → nothing charged the cap
        assert report["slices_reset"] == n
        rows = await self._rows(db)
        assert all(r["status"] == "pending" for r in rows)

    @pytest.mark.asyncio
    async def test_quality_blocked_slice_still_completed(self, db):
        """A genuine quality block (adversarial review ran and FAILed — not a
        capacity failure) still COMPLETES the slice; it must NOT be reset. Only
        capacity failures are recoverable — re-cluster reshapes a blocked one."""
        cluster = _fake_cluster(2)
        await _persist_worklist(db, [cluster], weekly_run_id="w")
        synthesis_json = json.dumps({
            "content": "Merged into one canonical record " * 3,
            "tags": ["t"], "confidence": 0.9, "memory_class": "fact",
            "wing": "memory", "room": "store", "synthesis_notes": "x",
        })
        challenge_fail = json.dumps({"verdict": "FAIL", "missing": ["a detail"]})
        store = AsyncMock()
        store.store_reporting_creation = _created_synthesis(db, "synth-id")
        store.linker = None
        router = AsyncMock()
        router.route_call = AsyncMock(side_effect=[
            MagicMock(success=True, content=synthesis_json),   # synthesis OK
            MagicMock(success=True, content=challenge_fail),   # review FAILs
        ])

        with patch(_UPDATE):
            report = await run_synthesis_drain(
                qdrant=_drain_qdrant(_live_points(cluster)), db=db,
                router=router, store=store, budget=10, dry_run=False,
            )

        assert report["clusters_merged"] == 0
        assert report["adversarial_blocked"] == 1
        assert report["slices_reset"] == 0
        assert report["slices_capped"] == 0
        rows = await self._rows(db)
        assert [r["status"] for r in rows] == ["completed"]

    @pytest.mark.asyncio
    async def test_generic_error_slice_still_completed(self, db):
        """A NON-capacity synthesis error completes the slice (re-cluster next
        week) — the reset path is reserved for capacity failures only."""
        cluster = _fake_cluster(2)
        await _persist_worklist(db, [cluster], weekly_run_id="w")

        with patch(
            "genesis.memory.dream_cycle._synthesize_and_deprecate",
            new_callable=AsyncMock, side_effect=RuntimeError("boom"),
        ):
            report = await run_synthesis_drain(
                qdrant=_drain_qdrant(_live_points(cluster)), db=db,
                router=AsyncMock(), store=AsyncMock(), budget=10, dry_run=False,
            )

        assert report["slices_reset"] == 0
        assert report["slices_capped"] == 0
        assert len(report["errors"]) == 1  # generic error recorded, not retried
        rows = await self._rows(db)
        assert [r["status"] for r in rows] == ["completed"]


# ── Rollback ─────────────────────────────────────────────────────────────


class TestRollback:
    async def test_rollback_restores_and_deletes(self, db):
        from genesis.memory.dream_cycle import rollback

        await db.executemany(
            "INSERT INTO memory_metadata (memory_id, created_at, deprecated, dream_cycle_run_id) VALUES "
            "(?, '2026-01-01', ?, ?)",
            [("orig-1", 1, "fixture"), ("orig-2", 1, "fixture"), ("synth-1", 0, "synthesis:fixture")],
        )
        await db.commit()
        qdrant = MagicMock()
        report = await rollback("fixture", qdrant=qdrant, db=db)
        assert report["restored"] == 2
        assert report["syntheses_deleted"] == 1
        assert report["errors"] == []
        assert qdrant.set_payload.call_count == 2
        qdrant.delete.assert_called_once()

    async def test_qdrant_delete_failure_keeps_the_synthesis_retryable(self, db):
        from genesis.db.crud import memory, pending_embeddings
        from genesis.memory.dream_cycle import rollback

        await memory.create_metadata(db, memory_id="fixture-synth", created_at="2026-03-11")
        await db.execute(
            "UPDATE memory_metadata SET dream_cycle_run_id = 'synthesis:fixture' WHERE memory_id = 'fixture-synth'"
        )
        await pending_embeddings.create(
            db, id="pending-synth", memory_id="fixture-synth", content="fixture",
            collection="episodic_memory", memory_type="episodic", created_at="2026-03-11",
        )
        qdrant = MagicMock()
        qdrant.delete.side_effect = [RuntimeError("synthetic vector outage"), None]
        first = await rollback("fixture", qdrant=qdrant, db=db)
        assert first["syntheses_deleted"] == 0 and len(first["errors"]) == 1
        assert await memory.get_metadata(db, "fixture-synth") is not None
        assert await pending_embeddings.exists_for_memory(db, memory_id="fixture-synth")
        assert not db.in_transaction

        second = await rollback("fixture", qdrant=qdrant, db=db)
        assert second["syntheses_deleted"] == 1 and second["errors"] == []
        assert await memory.get_metadata(db, "fixture-synth") is None
        assert not await pending_embeddings.exists_for_memory(db, memory_id="fixture-synth")
        rows = await db.execute_fetchall(
            "SELECT status, completed_at FROM deferred_work_queue WHERE work_type = 'memory_deferred_delete'"
        )
        assert len(rows) == 1 and rows[0][0] == "completed" and rows[0][1]

    @pytest.mark.parametrize("delete_fails", [False, True])
    async def test_rollback_reports_writer_close_failure_without_deleting_more(self, db, monkeypatch, delete_fails):
        from genesis.db import connection
        from genesis.memory.dream_cycle import rollback

        await db.executemany(
            "INSERT INTO memory_metadata (memory_id, created_at, dream_cycle_run_id) "
            "VALUES (?, '2026-01-01', 'synthesis:fixture')",
            [("synth-1",), ("synth-2",)],
        )
        await db.commit()
        get_db = connection.get_db

        class OwnedWriter:
            def __init__(self, writer):
                self.writer = writer

            def __getattr__(self, name):
                return getattr(self.writer, name)

            async def close(self):
                await self.writer.close()
                raise OSError("synthetic writer close error")

        async def open_owned(*args, **kwargs):
            return OwnedWriter(await get_db(*args, **kwargs))

        monkeypatch.setattr(connection, "get_db", open_owned)
        qdrant = MagicMock()
        if delete_fails:
            qdrant.delete.side_effect = RuntimeError("synthetic vector outage")
        report = await rollback("fixture", qdrant=qdrant, db=db)
        qdrant.delete.assert_called_once()
        assert report["syntheses_deleted"] == (0 if delete_fails else 1)
        assert report["errors"][-1]["phase"] == "writer_close"
        assert "synthetic writer close error" in report["errors"][-1]["error"]
        if delete_fails:
            assert report["errors"][0]["error"] == "synthetic vector outage"
        rows = await db.execute_fetchall(
            "SELECT memory_id FROM memory_metadata WHERE dream_cycle_run_id = 'synthesis:fixture'",
        )
        assert len(rows) == (2 if delete_fails else 1)

    async def test_unrelated_commit_cannot_release_the_rollback_delete_guard(self, db, monkeypatch):
        from genesis.db import connection
        from genesis.memory.dream_cycle import rollback

        paths = await db.execute_fetchall("PRAGMA database_list")
        path = next(row[2] for row in paths if row[1] == "main")
        await db.execute(
            "INSERT INTO memory_metadata (memory_id, created_at, dream_cycle_run_id) "
            "VALUES ('synth-1', '2026-01-01', 'synthesis:fixture')"
        )
        await db.commit()
        committed_shared = False
        get_db = connection.get_db

        class OwnedWriter:
            def __init__(self, writer):
                self.writer = writer

            def __getattr__(self, name):
                return getattr(self.writer, name)

            def execute(self, sql, *args, **kwargs):
                command = self.writer.execute(sql, *args, **kwargs)
                if not sql.startswith("DELETE FROM memory_metadata"):
                    return command

                async def interleave():
                    nonlocal committed_shared
                    cursor = await command
                    await db.commit()
                    committed_shared = True
                    return cursor

                return interleave()

        async def open_owned(*args, **kwargs):
            return OwnedWriter(await get_db(*args, **kwargs))

        def physical_delete(**kwargs):
            assert committed_shared
            with (
                contextlib.closing(sqlite3.connect(path, timeout=0)) as peer,
                pytest.raises(sqlite3.OperationalError, match="locked"),
            ):
                peer.execute("UPDATE memory_metadata SET dream_cycle_run_id = NULL WHERE memory_id = 'synth-1'")

        monkeypatch.setattr(connection, "get_db", open_owned)
        qdrant = MagicMock()
        qdrant.delete.side_effect = physical_delete
        report = await rollback("fixture", qdrant=qdrant, db=db)
        assert report["syntheses_deleted"] == 1 and report["errors"] == []
        qdrant.delete.assert_called_once()

    @pytest.mark.asyncio
    async def test_rollback_clears_the_forward_pointer(self, db):
        """A restored original must not keep pointing at a successor the
        rollback just deleted (synthesis) or un-merged (entity survivor)."""
        from genesis.memory.dream_cycle import rollback

        rows = [
            # synthesis original: pointer + deprecated_at
            ("orig-syn", "run-x", "synth-1", "2026-01-02", "2026-01-02"),
            # entity-merge original: pointer, no deprecated_at
            ("orig-ent", "run-x", "survivor-1", "2026-01-02", None),
        ]
        for mid, run_id, succ, sup_at, dep_at in rows:
            await db.execute(
                "INSERT INTO memory_metadata (memory_id, created_at, deprecated, "
                "dream_cycle_run_id, superseded_by, superseded_at, deprecated_at) "
                "VALUES (?, '2026-01-01', 1, ?, ?, ?, ?)",
                (mid, run_id, succ, sup_at, dep_at),
            )
        await db.commit()

        with patch(_UPDATE), patch(_DELETE):
            report = await rollback("run-x", qdrant=MagicMock(), db=db)

        assert report["restored"] == 2
        for mid, *_ in rows:
            cur = await db.execute(
                "SELECT deprecated, superseded_by, superseded_at, deprecated_at, "
                "dream_cycle_run_id FROM memory_metadata WHERE memory_id = ?",
                (mid,),
            )
            row = dict(await cur.fetchone())
            assert row == {
                "deprecated": 0, "superseded_by": None, "superseded_at": None,
                "deprecated_at": None, "dream_cycle_run_id": None,
            }


@pytest.mark.parametrize("operation", ["entity", "synthesis", "restore", "delete"])
async def test_dream_writer_waits_for_recovery_publication(db, monkeypatch, operation):
    from genesis.db.crud import memory, pending_embeddings
    from genesis.memory import _locks, dream_cycle, dream_entity_scan
    from genesis.resilience.embedding_recovery import EmbeddingRecoveryWorker

    cluster = _fake_cluster()
    target, other = [item["id"] for item in cluster]
    stamp, run_id = "2026-03-11T12:00:00+00:00", "fixture"
    for mid in (target, other, "synthesis"):
        await memory.create_metadata(
            db, memory_id=mid, created_at=stamp, embedding_status="pending" if mid == target else "embedded",
        )
    if operation == "restore":
        await memory.mark_dream_retired(db, target, run_id=run_id, successor_id=other, timestamp=stamp)
    elif operation == "delete":
        await db.execute(
            "UPDATE memory_metadata SET dream_cycle_run_id = ? WHERE memory_id = ?",
            (f"synthesis:{run_id}", target),
        )
    await pending_embeddings.create(
        db, id="pending-target", memory_id=target, content="synthetic",
        collection="episodic_memory", memory_type="episodic", created_at=stamp,
    )

    vectors = {mid: {"deprecated": mid == target and operation == "restore"}
               for mid in (target, other, "synthesis")}
    qdrant = MagicMock()
    loop = asyncio.get_running_loop()
    upserting, writer_waiting = asyncio.Event(), asyncio.Event()
    release = threading.Event()

    def upsert(*, points, **kwargs):
        point, = points
        loop.call_soon_threadsafe(upserting.set)
        assert release.wait(5), "recovery must upsert off the event loop"
        vectors[point.id] = point.payload

    qdrant.upsert.side_effect = upsert
    qdrant.set_payload.side_effect = lambda **kwargs: vectors[kwargs["points"][0]].update(kwargs["payload"])
    qdrant.delete.side_effect = lambda **kwargs: vectors.pop(kwargs["points_selector"].points[0])
    recovery = EmbeddingRecoveryWorker(
        db=db, qdrant_client=qdrant,
        embedding_provider=SimpleNamespace(embed=AsyncMock(return_value=[0.1] * 1024)),
        pace_per_min=0,
    )

    async def mutate():
        if operation == "entity":
            return await dream_entity_scan._deprecate_memory(qdrant, db, target, survivor_id=other, run_id=run_id)
        if operation == "synthesis":
            router = AsyncMock()
            router.route_call.side_effect = [
                SimpleNamespace(success=True, content=json.dumps({
                    "content": "Merged fact 0 and fact 1 into one canonical record",
                    "tags": ["test"], "confidence": 0.9, "memory_class": "fact",
                    "wing": "memory", "room": "store", "synthesis_notes": "combined",
                })),
                SimpleNamespace(success=True, content='{"verdict": "PASS"}'),
            ]
            store = SimpleNamespace(
                store_reporting_creation=AsyncMock(return_value=("synthesis", True)), linker=None,
            )
            return await dream_cycle._synthesize_and_deprecate(
                cluster=cluster, run_id=run_id, qdrant=qdrant, db=db, router=router, store=store,
            )
        return await dream_cycle.rollback(run_id, qdrant=qdrant, db=db)

    get_lock = _locks.memory_id_lock

    def observe_lock(mid):
        if mid == target:
            writer_waiting.set()
        return get_lock(mid)

    monkeypatch.setattr(_locks, "memory_id_lock", observe_lock)
    monkeypatch.setattr(dream_cycle, "memory_id_lock", observe_lock)
    drain = asyncio.create_task(recovery.drain_pending())
    writer = None
    try:
        await asyncio.wait_for(upserting.wait(), 3)
        writer = asyncio.create_task(mutate())
        await asyncio.wait_for(writer_waiting.wait(), 3)
        assert not writer.done()
        assert vectors[target]["deprecated"] is (operation == "restore")
        if operation == "synthesis":
            assert (await memory.get_metadata(db, "synthesis"))["dream_cycle_run_id"] is None
            assert (await dream_cycle.rollback(run_id, qdrant=qdrant, db=db))["syntheses_deleted"] == 0
    finally:
        release.set()
        assert await drain == 1
        if writer is not None:
            await writer
    metadata = await memory.get_metadata(db, target)
    if operation == "delete":
        assert metadata is None
        assert target not in vectors
        assert not await pending_embeddings.exists_for_memory(db, memory_id=target)
    else:
        deprecated = operation in ("entity", "synthesis")
        assert bool(metadata["deprecated"]) is deprecated
        assert bool(vectors[target].get("deprecated")) is deprecated
        if deprecated:
            field, successor = ("merged_into", other) if operation == "entity" else ("synthesized_into", "synthesis")
            assert vectors[target][field] == metadata["superseded_by"] == successor


@pytest.mark.parametrize("deleting", [False, True])
async def test_zero_row_rollback_releases_sqlite_writer_before_waiting_for_next_id(db, monkeypatch, deleting):
    from genesis.db.connection import get_db
    from genesis.memory import _locks, dream_cycle

    paths = await db.execute_fetchall("PRAGMA database_list")
    path = next(row[2] for row in paths if row[1] == "main")
    other = await get_db(path)
    run_stamp = "synthesis:fixture" if deleting else "fixture"
    await db.executemany(
        "INSERT INTO memory_metadata (memory_id, created_at, deprecated, dream_cycle_run_id) VALUES "
        "(?, '2026-01-01', ?, ?)",
        [(mid, int(not deleting), run_stamp) for mid in ("a", "b")],
    )
    await db.commit()
    get_lock = _locks.memory_id_lock
    a, b = get_lock("a"), get_lock("b")
    await a.acquire()
    await b.acquire()
    waiting = asyncio.Queue()

    def observe(mid):
        waiting.put_nowait(mid)
        return get_lock(mid)

    monkeypatch.setattr(_locks, "memory_id_lock", observe)
    task = asyncio.create_task(dream_cycle.rollback("fixture", qdrant=MagicMock(), db=db))
    try:
        first = await asyncio.wait_for(waiting.get(), 3)
        await other.execute("UPDATE memory_metadata SET dream_cycle_run_id = NULL WHERE memory_id = ?", (first,))
        await other.commit()
        get_lock(first).release()
        assert await asyncio.wait_for(waiting.get(), 3) != first
        assert not db.in_transaction
        await other.execute("UPDATE memory_metadata SET created_at = '2026-03-01' WHERE memory_id = ?", (first,))
        await other.commit()
    finally:
        if a.locked():
            a.release()
        if b.locked():
            b.release()
        try:
            await task
        finally:
            await other.close()


async def test_scratch_recall_agrees_with_dream_retirement_and_rollback():
    from genesis.db.crud import memory, pending_embeddings
    from genesis.eval.longmemeval.store import ephemeral_store
    from genesis.memory.dream_cycle import rollback
    from genesis.memory.dream_entity_scan import _deprecate_memory
    from genesis.qdrant.collections import VECTOR_DIM
    from genesis.resilience.embedding_recovery import EmbeddingRecoveryWorker

    embedder = SimpleNamespace(embed=AsyncMock(return_value=[0.1] * VECTOR_DIM), tracker=None)
    async with ephemeral_store(embedding_provider=embedder) as env:
        old = await env.store.store("router original fixture", "fixture")
        survivor = await env.store.store("router survivor fixture", "fixture")
        assert await pending_embeddings.count_pending(env.db) == 0
        await memory.set_embedding_status(env.db, old, "pending")
        await pending_embeddings.create(
            env.db, id="pending-original", memory_id=old, content="router original fixture",
            collection="episodic_memory", memory_type="episodic", created_at="2026-03-11T12:00:00+00:00",
        )
        recovery = EmbeddingRecoveryWorker(
            db=env.db, qdrant_client=env.qdrant, embedding_provider=embedder, pace_per_min=0,
        )
        upsert = env.qdrant.upsert
        loop = asyncio.get_running_loop()
        entered, release = asyncio.Event(), threading.Event()

        def pause_upsert(**kwargs):
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            return upsert(**kwargs)

        retire = None
        with patch.object(env.qdrant, "upsert", side_effect=pause_upsert):
            drain = asyncio.create_task(recovery.drain_pending())
            try:
                await asyncio.wait_for(entered.wait(), 3)
                retire = asyncio.create_task(_deprecate_memory(
                    env.qdrant, env.db, old, survivor_id=survivor, run_id="fixture",
                ))
                await asyncio.sleep(0)
                assert not retire.done()
            finally:
                release.set()
                assert await drain == 1
                if retire is not None:
                    await retire

        async def recall(*, include_deprecated=False):
            hits = await env.retriever.recall(
                "router", source="episodic", rerank=False, include_deprecated=include_deprecated,
            )
            return {hit.memory_id for hit in hits}

        assert old not in await recall()
        assert {old, survivor} <= await recall(include_deprecated=True)
        result = await rollback("fixture", qdrant=env.qdrant, db=env.db)
        assert result["restored"] == 1
        assert {old, survivor} <= await recall()


# ── Bucket Chunking ────────────────────────────────────────────────────


class TestBucketChunking:
    @pytest.mark.asyncio
    async def test_large_bucket_is_chunked(self):
        """A bucket exceeding MAX_BUCKET_SIZE gets split into chunks."""
        mock_qdrant = MagicMock()
        mock_db = AsyncMock()
        mock_router = AsyncMock()
        mock_store = AsyncMock()

        # Create a bucket larger than MAX_BUCKET_SIZE
        n_points = MAX_BUCKET_SIZE + 200  # 700 points → 2 chunks
        points = [
            {
                "id": f"p{i}",
                "payload": {
                    "wing": "memory", "room": "store",
                    "content": f"fact {i}", "confidence": 0.5,
                },
            }
            for i in range(n_points)
        ]

        search_call_count = 0

        def mock_search_fn(*args, **kwargs):
            nonlocal search_call_count
            search_call_count += 1
            # Return no neighbors — no clusters formed
            return []

        with patch(_SCROLL) as mock_scroll, \
             patch(_SEARCH, side_effect=mock_search_fn), \
             patch(_BATCH_VEC) as mock_vec:
            mock_scroll.return_value = (points, None)
            mock_vec.return_value = {
                f"p{i}": [0.1] * 768 for i in range(n_points)
            }

            report = await run(
                qdrant=mock_qdrant,
                db=mock_db,
                router=mock_router,
                store=mock_store,
                dry_run=True,
            )

        # All points should be searched (across chunks)
        assert search_call_count == n_points
        assert report["total_points"] == n_points
        # bucket_sizes should report the full pre-chunk size
        assert report["bucket_sizes"]["memory/store"] == n_points

    @pytest.mark.asyncio
    async def test_tail_chunk_of_one_skipped(self):
        """A bucket of MAX_BUCKET_SIZE+1 splits into 500 + 1; the 1-point tail is skipped."""
        mock_qdrant = MagicMock()
        mock_db = AsyncMock()
        mock_router = AsyncMock()
        mock_store = AsyncMock()

        n_points = MAX_BUCKET_SIZE + 1  # 501 → chunks of 500 + 1
        points = [
            {
                "id": f"p{i}",
                "payload": {
                    "wing": "memory", "room": "store",
                    "content": f"fact {i}", "confidence": 0.5,
                },
            }
            for i in range(n_points)
        ]

        search_call_count = 0

        def mock_search_fn(*args, **kwargs):
            nonlocal search_call_count
            search_call_count += 1
            return []

        with patch(_SCROLL) as mock_scroll, \
             patch(_SEARCH, side_effect=mock_search_fn), \
             patch(_BATCH_VEC) as mock_vec:
            mock_scroll.return_value = (points, None)
            mock_vec.return_value = {
                f"p{i}": [0.1] * 768 for i in range(n_points)
            }

            await run(
                qdrant=mock_qdrant,
                db=mock_db,
                router=mock_router,
                store=mock_store,
                dry_run=True,
            )

        # Only 500 points searched — tail chunk of 1 skipped
        assert search_call_count == MAX_BUCKET_SIZE

    @pytest.mark.asyncio
    async def test_small_bucket_not_chunked(self):
        """Buckets within MAX_BUCKET_SIZE are processed in one pass."""
        mock_qdrant = MagicMock()
        mock_db = AsyncMock()
        mock_router = AsyncMock()
        mock_store = AsyncMock()

        points = [
            {
                "id": f"p{i}",
                "payload": {
                    "wing": "memory", "room": "store",
                    "content": f"fact {i}", "confidence": 0.5,
                },
            }
            for i in range(10)
        ]

        with patch(_SCROLL) as mock_scroll, \
             patch(_SEARCH, return_value=[]), \
             patch(_BATCH_VEC) as mock_vec:
            mock_scroll.return_value = (points, None)
            mock_vec.return_value = {
                f"p{i}": [0.1] * 768 for i in range(10)
            }

            report = await run(
                qdrant=mock_qdrant,
                db=mock_db,
                router=mock_router,
                store=mock_store,
                dry_run=True,
            )

        assert report["total_points"] == 10
        assert report["bucket_sizes"]["memory/store"] == 10


# ── Memory Preflight ────────────────────────────────────────────────────


class TestMemoryPreflight:
    @pytest.mark.asyncio
    async def test_aborts_on_low_memory(self):
        """Dream cycle aborts early when available memory is too low."""
        mock_qdrant = MagicMock()
        mock_db = AsyncMock()
        mock_router = AsyncMock()
        mock_store = AsyncMock()

        with patch(
            "genesis.memory.dream_cycle._read_mem_available_mb",
            return_value=100,  # 100MB < 256MB threshold
        ):
            report = await run(
                qdrant=mock_qdrant,
                db=mock_db,
                router=mock_router,
                store=mock_store,
                dry_run=True,
            )

        assert "aborted" in report
        assert "low_memory" in report["aborted"]
        # Should NOT have scrolled Qdrant at all
        assert "total_points" not in report

    @pytest.mark.asyncio
    async def test_proceeds_when_memory_ok(self):
        """Dream cycle proceeds when sufficient memory is available."""
        mock_qdrant = MagicMock()
        mock_db = AsyncMock()
        mock_router = AsyncMock()
        mock_store = AsyncMock()

        with patch(
            "genesis.memory.dream_cycle._read_mem_available_mb",
            return_value=8000,  # 8GB — plenty
        ), patch(_SCROLL, return_value=([], None)):
            report = await run(
                qdrant=mock_qdrant,
                db=mock_db,
                router=mock_router,
                store=mock_store,
                dry_run=True,
            )

        assert "aborted" not in report
        assert report["total_points"] == 0

    @pytest.mark.asyncio
    async def test_skips_check_on_non_linux(self):
        """Non-Linux systems (None return) skip preflight, proceed normally."""
        mock_qdrant = MagicMock()
        mock_db = AsyncMock()
        mock_router = AsyncMock()
        mock_store = AsyncMock()

        with patch(
            "genesis.memory.dream_cycle._read_mem_available_mb",
            return_value=None,  # Non-Linux
        ), patch(_SCROLL, return_value=([], None)):
            report = await run(
                qdrant=mock_qdrant,
                db=mock_db,
                router=mock_router,
                store=mock_store,
                dry_run=True,
            )

        assert "aborted" not in report

    def test_read_mem_available_returns_int(self):
        """Smoke test — on Linux this should return an int."""
        result = _read_mem_available_mb()
        # We're on Linux, so this should work
        assert result is not None
        assert isinstance(result, int)
        assert result > 0


# ── Async Yielding ──────────────────────────────────────────────────────


class TestAsyncYielding:
    @pytest.mark.asyncio
    async def test_clustering_runs_in_thread_pool(self):
        """Clustering runs via asyncio.to_thread to avoid event loop starvation."""
        mock_qdrant = MagicMock()
        mock_db = AsyncMock()
        mock_router = AsyncMock()
        mock_store = AsyncMock()

        n_points = 10
        points = [
            {
                "id": f"p{i}",
                "payload": {
                    "wing": "memory", "room": "store",
                    "content": f"fact {i}", "confidence": 0.5,
                },
            }
            for i in range(n_points)
        ]

        with patch(_SCROLL) as mock_scroll, \
             patch(_SEARCH, return_value=[]), \
             patch(_BATCH_VEC) as mock_vec, \
             patch("genesis.memory.dream_cycle.asyncio.to_thread", new_callable=AsyncMock) as mock_to_thread:
            mock_scroll.return_value = (points, None)
            mock_vec.return_value = {
                f"p{i}": [0.1] * 768 for i in range(n_points)
            }
            # to_thread wraps both _scroll_and_group_sync and _cluster_bucket_sync
            # First call: _scroll_and_group → return buckets
            # Second call: _cluster_bucket → return empty clusters
            # Third call: entity resolution phase also calls _scroll_and_group
            mock_to_thread.side_effect = [
                {("memory", "store"): points},  # _scroll_and_group result (consolidation)
                [],  # _cluster_bucket result (no clusters)
                {("memory", "store"): points},  # _scroll_and_group result (entity resolution)
            ]

            await run(
                qdrant=mock_qdrant,
                db=mock_db,
                router=mock_router,
                store=mock_store,
                dry_run=True,
            )

        # scroll-and-group, cluster-bucket, and entity-resolution scroll should use to_thread
        assert mock_to_thread.call_count >= 2
        # First call should be _scroll_and_group_sync
        first_call_fn = mock_to_thread.call_args_list[0][0][0]
        assert first_call_fn.__name__ == "_scroll_and_group_sync"


# ── Importance shield wiring (worklist embedding + drain re-check) ────────────


def _conf_cluster(confs, wing="memory", room="store", tag=""):
    """Cluster with explicit per-member confidence (for shield tests)."""
    return [
        {
            "id": f"{tag}{wing}-{room}-{i}",
            "wing": wing,
            "room": room,
            "payload": {"content": f"fact {i}", "confidence": c, "wing": wing, "room": room},
        }
        for i, c in enumerate(confs)
    ]


class TestShieldWorklistEmbedding:
    @pytest.mark.asyncio
    async def test_persist_embeds_shield_block(self, db):
        """When shield_thresholds is passed, each slice payload carries them so
        the drain can re-check against the frozen bar."""
        clusters = _clusters_of_sizes(3)
        await _persist_worklist(
            db, clusters, weekly_run_id="w",
            shield_thresholds={"activation_threshold": 0.42, "centrality_threshold": None},
        )
        cursor = await db.execute(
            "SELECT payload_json FROM deferred_work_queue WHERE work_type = ?",
            (WORKLIST_WORK_TYPE,),
        )
        payload = json.loads((await cursor.fetchone())[0])
        assert payload["shield"] == {"activation_threshold": 0.42, "centrality_threshold": None}

    @pytest.mark.asyncio
    async def test_persist_without_thresholds_has_no_shield_block(self, db):
        """Backward compatible: no shield_thresholds → no shield block."""
        await _persist_worklist(db, _clusters_of_sizes(2), weekly_run_id="w")
        cursor = await db.execute(
            "SELECT payload_json FROM deferred_work_queue WHERE work_type = ?",
            (WORKLIST_WORK_TYPE,),
        )
        payload = json.loads((await cursor.fetchone())[0])
        assert "shield" not in payload


class TestShieldRunWiring:
    @pytest.mark.asyncio
    async def test_run_computes_shield_and_passes_thresholds(self, db):
        """End-to-end through run(): the shield computes real thresholds over the
        scrolled population and threads them into _persist_worklist."""
        mock_qdrant = MagicMock()
        with patch(_SCROLL) as mock_scroll, patch(_SEARCH) as mock_search, \
             patch(_BATCH_VEC) as mock_vec, patch(
                 "genesis.memory.dream_cycle._persist_worklist",
                 new_callable=AsyncMock,
                 return_value={"enqueued": 0, "oversize_flagged": 0, "superseded": 0},
             ) as mock_persist:
            mock_scroll.return_value = (
                [
                    {"id": "p1", "payload": {"wing": "memory", "room": "store",
                                             "content": "fact A", "confidence": 0.9}},
                    {"id": "p2", "payload": {"wing": "memory", "room": "store",
                                             "content": "fact A rephrased", "confidence": 0.8}},
                ],
                None,
            )
            mock_search.return_value = [{"id": "p2", "score": 0.92, "payload": {}}]
            mock_vec.return_value = {"p1": [0.1] * 768, "p2": [0.1] * 768}

            report = await run(
                qdrant=mock_qdrant, db=db, router=AsyncMock(),
                store=AsyncMock(), dry_run=True,
            )

        assert report["shield"]["enabled"] is True
        # Real activation percentile computed over the 2 scrolled points.
        assert report["shield"]["activation_threshold"] is not None
        assert report["shield"]["population"] == 2
        # Thresholds were threaded into the worklist persist call.
        passed = mock_persist.call_args.kwargs["shield_thresholds"]
        assert passed is not None
        assert "activation_threshold" in passed


class TestShieldDrainRecheck:
    @pytest.mark.asyncio
    async def test_drain_trims_high_confidence_member(self, db):
        """A member crossing the confidence floor is filtered at drain; the
        unshielded remainder (>=2) still merges."""
        cluster = _conf_cluster([0.4, 0.4, 0.99])  # 3rd shielded by floor 0.95
        await _persist_worklist(
            db, [cluster], weekly_run_id="w",
            shield_thresholds={"activation_threshold": 999.0, "centrality_threshold": None},
        )
        report = await run_synthesis_drain(
            qdrant=_drain_qdrant(_live_points(cluster)), db=db,
            router=AsyncMock(), store=AsyncMock(), budget=10, dry_run=True,
        )
        assert report["drained"] == 1
        assert report["shield_members_skipped"] == 1
        assert report["would_merge"] == 1  # 2 survivors still mergeable
        assert report["shield_skipped"] == 0

    @pytest.mark.asyncio
    async def test_drain_shield_drops_cluster_below_two(self, db):
        """Shield removing a member from a 2-cluster leaves <2 survivors → the
        cluster is completed as a shield-skip, distinct from stale-skip."""
        cluster = _conf_cluster([0.4, 0.99])
        await _persist_worklist(
            db, [cluster], weekly_run_id="w",
            shield_thresholds={"activation_threshold": 999.0, "centrality_threshold": None},
        )
        report = await run_synthesis_drain(
            qdrant=_drain_qdrant(_live_points(cluster)), db=db,
            router=AsyncMock(), store=AsyncMock(), budget=10, dry_run=True,
        )
        assert report["shield_skipped"] == 1
        assert report["stale_skipped"] == 0
        assert report["would_merge"] == 0
        cursor = await db.execute(
            "SELECT status FROM deferred_work_queue WHERE work_type = ?",
            (WORKLIST_WORK_TYPE,),
        )
        assert [r["status"] for r in await cursor.fetchall()] == ["completed"]

    @pytest.mark.asyncio
    async def test_drain_missing_shield_block_counted_not_filtered(self, db):
        """A pre-upgrade slice (no shield block) is NOT filtered but is counted —
        the counter is the PR2 live-flip precondition (must reach 0)."""
        cluster = _conf_cluster([0.99, 0.99])  # would all be shielded IF filtered
        await _persist_worklist(db, [cluster], weekly_run_id="w")  # no thresholds
        report = await run_synthesis_drain(
            qdrant=_drain_qdrant(_live_points(cluster)), db=db,
            router=AsyncMock(), store=AsyncMock(), budget=10, dry_run=True,
        )
        assert report["shield_missing_thresholds"] == 1
        assert report["shield_members_skipped"] == 0
        assert report["would_merge"] == 1  # unfiltered — still merges

    @pytest.mark.asyncio
    async def test_drain_shield_kill_switch_disables_filtering(self, db, monkeypatch):
        """With the shield disabled, a slice carrying thresholds is NOT filtered."""
        from genesis.memory import dream_shield_config
        monkeypatch.setattr(dream_shield_config, "shield_enabled", lambda: False)
        cluster = _conf_cluster([0.99, 0.99])
        await _persist_worklist(
            db, [cluster], weekly_run_id="w",
            shield_thresholds={"activation_threshold": 0.0, "centrality_threshold": None},
        )
        report = await run_synthesis_drain(
            qdrant=_drain_qdrant(_live_points(cluster)), db=db,
            router=AsyncMock(), store=AsyncMock(), budget=10, dry_run=True,
        )
        assert report["shield_members_skipped"] == 0
        assert report["would_merge"] == 1


class TestSynthesisWingVocabulary:
    """An invalid wing from the model must not beat the cluster's own wing.

    `dict.get(key, default)` falls back only when the key is ABSENT, so a model
    emitting `"wing": "architecture"` won over `default_wing`. MemoryStore then
    drops the invalid value and re-classifies from CONTENT, whose terminal
    fallback is ("general", "uncategorized") — the exact pile the WING_AUDIT
    surplus task exists to drain. The write-path guard would have fed the
    backlog it was added to protect.
    """

    def test_invalid_wing_falls_back_to_the_cluster_wing(self):
        from genesis.memory.dream_cycle import _parse_synthesis_response

        response = json.dumps(
            {"content": "merged", "wing": "architecture", "room": "whatever"}
        )
        result = _parse_synthesis_response(response, "memory", "retrieval")
        assert result["wing"] == "memory", result["wing"]

    def test_valid_wing_from_the_model_is_kept(self):
        from genesis.memory.dream_cycle import _parse_synthesis_response

        response = json.dumps({"content": "merged", "wing": "learning"})
        result = _parse_synthesis_response(response, "memory", "retrieval")
        assert result["wing"] == "learning"

    def test_missing_wing_still_falls_back(self):
        from genesis.memory.dream_cycle import _parse_synthesis_response

        result = _parse_synthesis_response(
            json.dumps({"content": "merged"}), "memory", "retrieval"
        )
        assert result["wing"] == "memory"

    def test_prompt_enumerates_the_controlled_vocabulary(self):
        """LLM-first: the guard is a backstop, the prompt is the root cause.
        A schema line reading "<wing>" invites a plausible invention."""
        from genesis.memory.dream_cycle import _build_synthesis_prompt
        from genesis.memory.taxonomy import WINGS

        cluster = [{"id": "m1", "payload": {"content": "a"}}]
        prompt = _build_synthesis_prompt(cluster, "memory", "retrieval")
        for wing in sorted(WINGS):
            assert wing in prompt, f"{wing} missing from the synthesis prompt"
        assert '"<wing>"' not in prompt


# ── Dream writes vs a concurrent explicit supersede (#3014 round 2) ─────


class _SupersedeFirst:
    """Wraps a real connection: just before the first statement starting with
    *prefix* runs, commit an explicit supersede of *memory_id*. Deterministically
    reproduces a ``MemoryStore.supersede`` landing between rollback's SELECT and
    its write."""

    def __init__(self, db, prefix, memory_id):
        self._db, self._prefix, self._mid, self.fired = db, prefix, memory_id, False

    def __getattr__(self, name):
        return getattr(self._db, name)

    async def execute(self, sql, *args, **kwargs):
        if not self.fired and sql.startswith(self._prefix):
            from genesis.db.crud import memory as memory_crud

            self.fired = True
            await memory_crud.mark_superseded(
                self._db, self._mid, "explicit-new", "2026-01-03",
            )
        return await self._db.execute(sql, *args, **kwargs)


async def _meta_row(db, mid):
    cur = await db.execute(
        "SELECT deprecated, superseded_by, dream_cycle_run_id "
        "FROM memory_metadata WHERE memory_id = ?",
        (mid,),
    )
    row = await cur.fetchone()
    return dict(row) if row else None


class TestDreamWritesYieldToExplicitSupersede:
    @pytest.mark.asyncio
    async def test_rollback_keeps_an_original_superseded_after_its_select(self, db):
        from genesis.memory.dream_cycle import rollback

        await db.execute(
            "INSERT INTO memory_metadata (memory_id, created_at, deprecated, "
            "dream_cycle_run_id, superseded_by, superseded_at) "
            "VALUES ('orig', '2026-01-01', 1, 'run-x', 'synth-1', '2026-01-02')",
        )
        await db.commit()
        proxy = _SupersedeFirst(db, "UPDATE memory_metadata SET deprecated = 0", "orig")

        with patch(_UPDATE) as mock_update, patch(_DELETE):
            report = await rollback("run-x", qdrant=MagicMock(), db=proxy)

        assert proxy.fired
        assert report["restored"] == 0
        mock_update.assert_not_called()
        assert await _meta_row(db, "orig") == {
            "deprecated": 1, "superseded_by": "explicit-new", "dream_cycle_run_id": None,
        }

    async def test_rollback_keeps_a_synthesis_superseded_after_its_select(self, db, monkeypatch):
        from genesis.db.crud import memory
        from genesis.memory import _locks
        from genesis.memory.dream_cycle import rollback

        await db.execute(
            "INSERT INTO memory_metadata (memory_id, created_at, deprecated, "
            "dream_cycle_run_id) VALUES ('synth-1', '2026-01-02', 0, 'synthesis:run-x')",
        )
        await db.commit()
        get_lock = _locks.memory_id_lock
        synthesis_lock = get_lock("synth-1")
        selected = asyncio.Event()
        qdrant = MagicMock()

        def observe(mid):
            if mid == "synth-1":
                selected.set()
            return get_lock(mid)

        monkeypatch.setattr(_locks, "memory_id_lock", observe)
        async with synthesis_lock:
            task = asyncio.create_task(rollback("run-x", qdrant=qdrant, db=db))
            await asyncio.wait_for(selected.wait(), 3)
            await memory.mark_superseded(db, "synth-1", "explicit-new", "2026-01-03")
        assert (await task)["syntheses_deleted"] == 0
        qdrant.delete.assert_not_called()
        assert await _meta_row(db, "synth-1") == {
            "deprecated": 1, "superseded_by": "explicit-new", "dream_cycle_run_id": None,
        }

    @pytest.mark.asyncio
    async def test_rollback_keeps_a_synthesis_named_as_an_explicit_successor(self, db):
        """Superseding an original with the synthesis its own run made: rollback
        must not hard-delete that synthesis and leave the original pointing at a
        deleted memory. The run's other original is still restored."""
        from genesis.db.crud import memory as memory_crud
        from genesis.memory.dream_cycle import rollback

        await db.execute(
            "INSERT INTO memory_metadata (memory_id, created_at, deprecated, "
            "dream_cycle_run_id) VALUES ('synth-1', '2026-01-02', 0, 'synthesis:run-x')",
        )
        for mid in ("orig-a", "orig-b"):
            await db.execute(
                "INSERT INTO memory_metadata (memory_id, created_at, deprecated, "
                "dream_cycle_run_id, superseded_by, superseded_at) "
                "VALUES (?, '2026-01-01', 1, 'run-x', 'synth-1', '2026-01-02')",
                (mid,),
            )
        await db.commit()
        await memory_crud.mark_superseded(db, "orig-a", "synth-1", "2026-01-03")

        with patch(_UPDATE), patch(_DELETE) as mock_delete:
            report = await rollback("run-x", qdrant=MagicMock(), db=db)

        assert report["syntheses_deleted"] == 0
        mock_delete.assert_not_called()
        # The stamp stays: link repair keeps exempting its provenance edges.
        assert await _meta_row(db, "synth-1") == {
            "deprecated": 0, "superseded_by": None, "dream_cycle_run_id": "synthesis:run-x",
        }
        assert await _meta_row(db, "orig-a") == {
            "deprecated": 1, "superseded_by": "synth-1", "dream_cycle_run_id": None,
        }
        assert report["restored"] == 1
        assert (await _meta_row(db, "orig-b"))["deprecated"] == 0

    @pytest.mark.asyncio
    async def test_rollback_still_deletes_a_synthesis_only_its_own_run_names(self, db):
        """The keep rule must not swallow the ordinary case: a synthesis named
        only by this run's own originals is deleted once they are restored."""
        from genesis.memory.dream_cycle import rollback

        await db.execute(
            "INSERT INTO memory_metadata (memory_id, created_at, deprecated, "
            "dream_cycle_run_id) VALUES ('synth-1', '2026-01-02', 0, 'synthesis:run-x')",
        )
        for mid in ("orig-a", "orig-b"):
            await db.execute(
                "INSERT INTO memory_metadata (memory_id, created_at, deprecated, "
                "dream_cycle_run_id, superseded_by, superseded_at) "
                "VALUES (?, '2026-01-01', 1, 'run-x', 'synth-1', '2026-01-02')",
                (mid,),
            )
        await db.commit()

        with patch(_UPDATE), patch(_DELETE) as mock_delete:
            report = await rollback("run-x", qdrant=MagicMock(), db=db)

        assert report["restored"] == 2
        assert report["syntheses_deleted"] == 1
        mock_delete.assert_called_once()
        assert await _meta_row(db, "synth-1") is None
        for mid in ("orig-a", "orig-b"):
            assert await _meta_row(db, mid) == {
                "deprecated": 0, "superseded_by": None, "dream_cycle_run_id": None,
            }

    @pytest.mark.asyncio
    async def test_rollback_keeps_a_synthesis_another_memory_was_merged_into(self, db):
        """An entity merge can pick a live synthesis as its survivor. Rolling back
        the run that made the synthesis must not delete it from under the merged
        memory, whose superseded_by names it."""
        from genesis.memory.dream_cycle import rollback

        await db.execute(
            "INSERT INTO memory_metadata (memory_id, created_at, deprecated, "
            "dream_cycle_run_id) VALUES ('synth-1', '2026-01-02', 0, 'synthesis:run-x')",
        )
        await db.execute(
            "INSERT INTO memory_metadata (memory_id, created_at, deprecated, "
            "dream_cycle_run_id, superseded_by, superseded_at) "
            "VALUES ('merged', '2026-01-01', 1, 'run-y', 'synth-1', '2026-01-03')",
        )
        await db.commit()

        with patch(_UPDATE), patch(_DELETE) as mock_delete:
            report = await rollback("run-x", qdrant=MagicMock(), db=db)

        assert report["syntheses_deleted"] == 0
        mock_delete.assert_not_called()
        assert (await _meta_row(db, "synth-1"))["deprecated"] == 0
        assert (await _meta_row(db, "merged"))["superseded_by"] == "synth-1"

    @pytest.mark.asyncio
    async def test_synthesis_leaves_an_already_retired_original_alone(self, db):
        """An explicit supersede whose Qdrant mirror failed leaves the point
        live, so it can enter a cluster. Synthesis must keep its successor and
        run (SQLite) and its point (Qdrant), and count only what it retired."""
        cluster = _fake_cluster(3)
        await _persist_worklist(db, [cluster], weekly_run_id="w")
        for item in cluster[:2]:
            await db.execute(
                "INSERT INTO memory_metadata (memory_id, created_at, deprecated) "
                "VALUES (?,?,0)",
                (item["id"], "2026-01-01T00:00:00+00:00"),
            )
        held = cluster[2]["id"]
        await db.execute(
            "INSERT INTO memory_metadata (memory_id, created_at, deprecated, "
            "superseded_by, superseded_at) VALUES (?, ?, 1, 'explicit-new', ?)",
            (held, "2026-01-01T00:00:00+00:00", "2026-01-02T00:00:00+00:00"),
        )
        await db.commit()

        store = AsyncMock()
        store.store_reporting_creation = _created_synthesis(db, "new-synth-id")
        store.linker = None
        synthesis_json = json.dumps({
            "content": "Merged facts 0, 1 and 2 into one canonical record",
            "tags": ["test"], "confidence": 0.9, "memory_class": "fact",
            "wing": "memory", "room": "store", "synthesis_notes": "combined",
        })
        router = AsyncMock()
        router.route_call = AsyncMock(side_effect=[
            MagicMock(success=True, content=synthesis_json),
            MagicMock(success=True, content=json.dumps({"verdict": "PASS"})),
        ])

        with patch(_UPDATE) as mock_update:
            report = await run_synthesis_drain(
                qdrant=_drain_qdrant(_live_points(cluster)), db=db,
                router=router, store=store, budget=10, dry_run=False,
            )

        assert report["memories_deprecated"] == 2
        # Left out before the LLM: its superseded text is not resynthesized.
        assert "fact 2" not in str(router.route_call.call_args_list[0])
        held_calls = [
            c.kwargs["payload"] for c in mock_update.call_args_list
            if c.kwargs.get("point_id") == held
        ]
        assert held_calls == [{"deprecated": True}]  # flag healed, no new pointer
        synth_from = [
            c.kwargs["payload"]["synthesized_from"] for c in mock_update.call_args_list
            if "synthesized_from" in c.kwargs["payload"]
        ]
        assert synth_from == [[cluster[0]["id"], cluster[1]["id"]]]
        assert await _meta_row(db, held) == {
            "deprecated": 1, "superseded_by": "explicit-new", "dream_cycle_run_id": None,
        }
        for item in cluster[:2]:
            row = await _meta_row(db, item["id"])
            assert row["superseded_by"] == "new-synth-id"

    @pytest.mark.asyncio
    async def test_cluster_left_with_one_live_member_is_blocked(self, db):
        """Every member but one already retired: nothing to consolidate, so no
        LLM call, no new memory, and the live member stays untouched."""
        cluster = _fake_cluster(2)
        await _persist_worklist(db, [cluster], weekly_run_id="w")
        await db.execute(
            "INSERT INTO memory_metadata (memory_id, created_at, deprecated) "
            "VALUES (?, '2026-01-01T00:00:00+00:00', 0)",
            (cluster[0]["id"],),
        )
        await db.execute(
            "INSERT INTO memory_metadata (memory_id, created_at, deprecated, "
            "superseded_by) VALUES (?, '2026-01-01T00:00:00+00:00', 1, 'explicit-new')",
            (cluster[1]["id"],),
        )
        await db.commit()
        store = AsyncMock()
        store.linker = None
        router = AsyncMock()

        with patch(_UPDATE):
            report = await run_synthesis_drain(
                qdrant=_drain_qdrant(_live_points(cluster)), db=db,
                router=router, store=store, budget=10, dry_run=False,
            )

        assert report["clusters_merged"] == 0
        router.route_call.assert_not_called()
        store.store_reporting_creation.assert_not_called()
        assert await _meta_row(db, cluster[0]["id"]) == {
            "deprecated": 0, "superseded_by": None, "dream_cycle_run_id": None,
        }


class TestCrossWingScan:
    @pytest.mark.asyncio
    async def test_fetches_vectors_only_for_query_wings(self, db):
        """The last wing is only searched, so its points never need a vector."""
        from genesis.memory.dream_cycle import _cross_wing_scan

        buckets = {
            (wing, "store"): [{"id": f"{wing}-{i}", "payload": {"confidence": 0.9}} for i in range(2)]
            for wing in ("alpha", "beta", "gamma")
        }
        with patch(_BATCH_VEC, return_value={}) as mock_vec, patch(_SEARCH, return_value=[]):
            findings, errors = await _cross_wing_scan(
                qdrant=MagicMock(), db=db, buckets=buckets, run_id="run",
            )

        assert mock_vec.call_args.args[1] == ["alpha-0", "alpha-1", "beta-0", "beta-1"]
        assert (findings, errors) == ([], {})


@pytest.mark.asyncio
async def test_a_clustering_chunk_renews_only_when_most_of_its_searches_answered(db, monkeypatch):
    """Real clustering code, fake search: progress follows the majority rule (#6092)."""
    from genesis.memory import dream_cycle

    buckets = {
        ("memory", "ok"): ["ok1", "ok2", "ok3"],  # 3 of 3 answer: renews
        ("memory", "dead"): ["dead1", "dead2", "dead3"],  # all fail: no renewal
        ("memory", "mostly"): ["ok4", "dead4", "dead5"],  # 1 answers, 2 fail: none
        ("memory", "half"): ["ok5", "ok6", "dead6"],  # 2 answer, 1 fails: renews
        ("memory", "tie"): ["ok7", "dead7"],  # 1 answers, 1 fails: a tie does not renew
    }
    ids = [pid for pids in buckets.values() for pid in pids]
    by_vector = {float(i): pid for i, pid in enumerate(ids)}
    events: list[str] = []
    on_loop_thread: list[bool] = []

    def fake_search(_client, *, query_vector, **_kwargs):
        pid = by_vector[query_vector[0]]
        events.append(pid)
        if pid.startswith("dead"):
            raise TimeoutError("timed out")
        return []

    def progress():
        on_loop_thread.append(threading.current_thread() is threading.main_thread())
        events.append("progress")

    async def fake_entity_resolution(**kwargs):
        assert kwargs["progress"] is progress  # the same callback is handed on
        events.append("entity_resolution")
        return {}

    monkeypatch.setenv("GENESIS_DREAM_SHIELD_DISABLED", "1")
    monkeypatch.setattr(dream_cycle, "MAX_BUCKET_SIZE", 3)
    monkeypatch.setattr(dream_cycle, "_read_mem_available_mb", lambda: None)
    monkeypatch.setattr(
        dream_cycle, "_scroll_and_group",
        AsyncMock(return_value={key: [{"id": pid} for pid in pids] for key, pids in buckets.items()}),
    )
    monkeypatch.setattr(
        dream_cycle, "_batch_get_vectors",
        lambda _q, point_ids, **_k: {pid: [float(ids.index(pid)), 0.0] for pid in point_ids},
    )
    monkeypatch.setattr("genesis.qdrant.collections.search", fake_search)
    monkeypatch.setattr(dream_cycle, "_cross_wing_scan", AsyncMock(return_value=([], {})))
    monkeypatch.setattr(
        "genesis.memory.dream_entity_scan.run_entity_resolution", fake_entity_resolution,
    )
    for path in (
        "dream_link_repair.run_link_repair",
        "dream_orphan_detection.run_orphan_detection",
        "dream_centrality.run_centrality_recompute",
    ):
        monkeypatch.setattr(f"genesis.memory.{path}", AsyncMock(return_value={}))

    report = await run(
        qdrant=MagicMock(), db=db, router=AsyncMock(), store=AsyncMock(), dry_run=True,
        progress=progress,
    )

    assert events == [
        "ok1", "ok2", "ok3", "progress",
        "dead1", "dead2", "dead3",
        "ok4", "dead4", "dead5",
        "ok5", "ok6", "dead6", "progress",
        "ok7", "dead7",
        "entity_resolution",
    ]
    assert on_loop_thread == [True, True]
    assert report["clustering"]["failure_counts"] == {"search/TimeoutError": 7}

