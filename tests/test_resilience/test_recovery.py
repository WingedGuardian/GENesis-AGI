"""Tests for RecoveryOrchestrator."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from genesis.observability.types import ProbeResult, ProbeStatus
from genesis.resilience.recovery import RecoveryOrchestrator
from genesis.resilience.state import (
    CCStatus,
    CloudStatus,
    ResilienceState,
    ResilienceStateMachine,
)


@pytest.fixture
def mocks():
    return {
        "db": AsyncMock(),
        "state_machine": ResilienceStateMachine(),
        "deferred_queue": AsyncMock(),
        "embedding_worker": AsyncMock(),
        "dead_letter": AsyncMock(),
        "event_bus": AsyncMock(),
    }


@pytest.fixture
def orchestrator(mocks):
    mocks["deferred_queue"].expire_stale = AsyncMock(return_value=0)
    mocks["deferred_queue"].drain_by_priority = AsyncMock(return_value=[])
    mocks["deferred_queue"].count_pending = AsyncMock(return_value=0)
    mocks["embedding_worker"].drain_pending = AsyncMock(return_value=0)
    mocks["dead_letter"].get_pending_count = AsyncMock(return_value=0)
    return RecoveryOrchestrator(
        db=mocks["db"],
        state_machine=mocks["state_machine"],
        deferred_queue=mocks["deferred_queue"],
        embedding_worker=mocks["embedding_worker"],
        dead_letter=mocks["dead_letter"],
        event_bus=mocks["event_bus"],
        confirmation_probes=2,
        confirmation_interval_s=0,
    )


class TestShouldRecover:
    async def test_detects_improvement(self, orchestrator):
        old = ResilienceState(cloud=CloudStatus.FALLBACK)
        new = ResilienceState(cloud=CloudStatus.NORMAL)
        assert await orchestrator.should_recover(old, new) is True

    async def test_detects_cc_improvement(self, orchestrator):
        old = ResilienceState(cc=CCStatus.THROTTLED)
        new = ResilienceState(cc=CCStatus.NORMAL)
        assert await orchestrator.should_recover(old, new) is True

    async def test_no_improvement(self, orchestrator):
        old = ResilienceState(cloud=CloudStatus.NORMAL)
        new = ResilienceState(cloud=CloudStatus.NORMAL)
        assert await orchestrator.should_recover(old, new) is False

    async def test_degradation_not_recovery(self, orchestrator):
        old = ResilienceState(cloud=CloudStatus.NORMAL)
        new = ResilienceState(cloud=CloudStatus.FALLBACK)
        assert await orchestrator.should_recover(old, new) is False


class TestConfirmRecovery:
    async def test_passes_when_all_healthy(self, orchestrator):
        probe = AsyncMock(return_value=ProbeResult(
            name="test", status=ProbeStatus.HEALTHY, latency_ms=10,
        ))
        orchestrator._health_probes = [probe]
        assert await orchestrator.confirm_recovery() is True
        assert probe.call_count == 2  # confirmation_probes=2

    async def test_fails_when_probe_fails(self, orchestrator):
        call_count = [0]
        async def flaky_probe():
            call_count[0] += 1
            if call_count[0] == 2:
                return ProbeResult(name="test", status=ProbeStatus.DOWN, latency_ms=10)
            return ProbeResult(name="test", status=ProbeStatus.HEALTHY, latency_ms=10)
        orchestrator._health_probes = [flaky_probe]
        assert await orchestrator.confirm_recovery() is False

    async def test_no_probes_returns_true(self, orchestrator):
        orchestrator._health_probes = []
        assert await orchestrator.confirm_recovery() is True


class TestRunRecovery:
    async def test_expires_stale_first(self, orchestrator, mocks):
        mocks["deferred_queue"].expire_stale = AsyncMock(return_value=3)
        report = await orchestrator.run_recovery()
        assert report.items_expired == 3
        mocks["deferred_queue"].expire_stale.assert_awaited_once()

    async def test_drains_embeddings(self, orchestrator, mocks):
        mocks["embedding_worker"].drain_pending = AsyncMock(return_value=5)
        report = await orchestrator.run_recovery()
        assert report.embeddings_recovered == 5
        mocks["embedding_worker"].drain_pending.assert_awaited_once_with(limit=500)

    async def test_deferred_work_left_pending_not_completed(self, orchestrator, mocks):
        """WS-6: recovery must NOT mark un-executed deferred items completed (data loss).

        The old behaviour drained items and marked them completed without executing
        them — silently dropping reflection/outreach work. Items must be left pending.
        """
        items = [{"id": "a"}, {"id": "b"}]
        mocks["deferred_queue"].drain_by_priority = AsyncMock(return_value=items)
        mocks["deferred_queue"].mark_processing = AsyncMock(return_value=True)
        mocks["deferred_queue"].mark_completed = AsyncMock(return_value=True)
        mocks["deferred_queue"].count_pending = AsyncMock(return_value=2)
        report = await orchestrator.run_recovery()
        mocks["deferred_queue"].mark_completed.assert_not_awaited()
        assert report.items_pending == 2  # left pending, not completed

    async def test_reports_dead_letters_pending(self, orchestrator, mocks):
        mocks["dead_letter"].get_pending_count = AsyncMock(return_value=4)
        report = await orchestrator.run_recovery()
        assert report.dead_letters_pending == 4

    async def test_a_failed_dead_letter_count_does_not_fail_recovery(self, orchestrator, mocks):
        mocks["dead_letter"].get_pending_count = AsyncMock(side_effect=RuntimeError("db"))
        mocks["embedding_worker"].drain_pending = AsyncMock(return_value=5)
        report = await orchestrator.run_recovery()
        assert report.dead_letters_pending is None  # not counted, never a false 0
        assert report.embeddings_recovered == 5

    async def test_no_dead_letter_queue_reports_not_counted(self, mocks):
        orchestrator = RecoveryOrchestrator(
            db=None,
            state_machine=mocks["state_machine"],
            deferred_queue=mocks["deferred_queue"],
            embedding_worker=mocks["embedding_worker"],
            dead_letter=None,
        )
        mocks["deferred_queue"].count_pending = AsyncMock(return_value=0)
        report = await orchestrator.run_recovery()
        assert report.dead_letters_pending is None

    async def test_queue_overflow_emits_event(self, orchestrator, mocks):
        mocks["deferred_queue"].count_pending = AsyncMock(return_value=1500)
        orchestrator._queue_overflow_threshold = 1000
        await orchestrator.run_recovery()
        mocks["event_bus"].emit.assert_awaited()
        call_args = mocks["event_bus"].emit.call_args
        assert "overflow" in call_args[0][2]

    async def test_report_has_duration(self, orchestrator):
        report = await orchestrator.run_recovery()
        assert report.duration_s >= 0.0

    async def test_recovery_makes_no_router_call_and_reports_the_pending_count(
        self, db, mocks
    ):
        """#6119: recovery no longer re-runs failed model calls, whose answers
        nothing received. With five rows in a real queue, a recovery run calls
        no router, leaves the rows pending for the expiry job, and reports how
        many there are."""
        from genesis.routing.dead_letter import DeadLetterQueue

        dlq = DeadLetterQueue(db)
        for i in range(5):
            await dlq.enqueue(
                f"chain_exhausted:site_{i}",
                {"call_site_id": f"site_{i}", "messages": []},
                "all", "All providers exhausted",
            )
        mocks["deferred_queue"].expire_stale = AsyncMock(return_value=0)
        mocks["deferred_queue"].count_pending = AsyncMock(return_value=0)
        mocks["embedding_worker"].drain_pending = AsyncMock(return_value=0)
        orchestrator = RecoveryOrchestrator(
            db=db,
            state_machine=mocks["state_machine"],
            deferred_queue=mocks["deferred_queue"],
            embedding_worker=mocks["embedding_worker"],
            dead_letter=dlq,
            event_bus=mocks["event_bus"],
        )
        router_call = AsyncMock()
        if hasattr(orchestrator, "set_dispatch_fn"):  # the wiring this change removes
            orchestrator.set_dispatch_fn(router_call)

        report = await orchestrator.run_recovery()

        router_call.assert_not_awaited()
        assert not hasattr(RecoveryOrchestrator, "set_dispatch_fn")
        assert report.dead_letters_pending == 5
        assert not hasattr(report, "dead_letters_replayed")
        assert not hasattr(report, "dead_letters_failed")
        assert await dlq.get_pending_count() == 5

    async def test_embedding_drain_skipped_when_degraded(self, orchestrator, mocks):
        """WS-6: while any axis is degraded, the embedding drain is skipped, but
        housekeeping (expire) still runs and the dead-letter count, a read, is
        still reported."""
        from genesis.resilience.state import CloudStatus as _Cloud
        mocks["state_machine"].update_cloud(_Cloud.FALLBACK)  # degrade
        mocks["dead_letter"].get_pending_count = AsyncMock(return_value=7)
        report = await orchestrator.run_recovery()
        mocks["embedding_worker"].drain_pending.assert_not_awaited()
        # housekeeping still runs
        mocks["deferred_queue"].expire_stale.assert_awaited()
        mocks["deferred_queue"].expire_stuck_processing.assert_awaited()
        assert report.embeddings_recovered == 0
        assert report.dead_letters_pending == 7

    async def test_tmp_pressure_does_not_gate_the_embedding_drain(self, orchestrator, mocks):
        """WS-6: cc-tmp pressure (a monitoring signal) must NOT suppress the
        embedding drain — it doesn't impair Qdrant."""
        from genesis.resilience.state import TmpPressureStatus
        mocks["state_machine"].update_tmp_pressure(TmpPressureStatus.MODERATE)
        mocks["embedding_worker"].drain_pending = AsyncMock(return_value=5)
        report = await orchestrator.run_recovery()
        mocks["embedding_worker"].drain_pending.assert_awaited_once_with(limit=500)
        assert report.embeddings_recovered == 5
