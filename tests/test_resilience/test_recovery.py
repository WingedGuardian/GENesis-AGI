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
    mocks["dead_letter"].replay_pending = AsyncMock(return_value=0)
    mocks["dead_letter"].expire_old = AsyncMock(return_value=0)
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

    async def test_replays_dead_letters(self, orchestrator, mocks):
        mocks["dead_letter"].replay_pending = AsyncMock(return_value=4)
        report = await orchestrator.run_recovery()
        assert report.dead_letters_replayed == 4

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

    async def test_redispatch_when_dispatch_fn_set(self, orchestrator, mocks):
        """With dispatch_fn set and redispatch available, uses redispatch."""
        mocks["dead_letter"].redispatch = AsyncMock(return_value=(3, 1))
        orchestrator.set_dispatch_fn(AsyncMock())
        report = await orchestrator.run_recovery()
        assert report.dead_letters_replayed == 3
        assert report.dead_letters_failed == 1
        mocks["dead_letter"].redispatch.assert_awaited_once()

    async def test_fallback_to_replay_without_dispatch_fn(self, orchestrator, mocks):
        """Without dispatch_fn, falls back to replay_pending."""
        orchestrator._dispatch_fn = None
        mocks["dead_letter"].replay_pending = AsyncMock(return_value=2)
        report = await orchestrator.run_recovery()
        assert report.dead_letters_replayed == 2
        mocks["dead_letter"].replay_pending.assert_awaited_once()

    async def test_redispatch_skipped_when_degraded(self, orchestrator, mocks):
        """WS-6: while any axis is degraded, re-dispatch (embedding drain + dead-letter
        replay) is skipped, but housekeeping (expire) still runs."""
        from genesis.resilience.state import CloudStatus as _Cloud
        mocks["state_machine"].update_cloud(_Cloud.FALLBACK)  # degrade
        report = await orchestrator.run_recovery()
        mocks["embedding_worker"].drain_pending.assert_not_awaited()
        mocks["dead_letter"].replay_pending.assert_not_awaited()
        # housekeeping still runs
        mocks["deferred_queue"].expire_stale.assert_awaited()
        mocks["deferred_queue"].expire_stuck_processing.assert_awaited()
        assert report.embeddings_recovered == 0
        assert report.dead_letters_replayed == 0

    async def test_tmp_pressure_does_not_gate_redispatch(self, orchestrator, mocks):
        """WS-6: cc-tmp pressure (a monitoring signal) must NOT suppress re-dispatch —
        it doesn't impair Qdrant or LLM providers."""
        from genesis.resilience.state import TmpPressureStatus
        mocks["state_machine"].update_tmp_pressure(TmpPressureStatus.MODERATE)
        mocks["embedding_worker"].drain_pending = AsyncMock(return_value=5)
        report = await orchestrator.run_recovery()
        mocks["embedding_worker"].drain_pending.assert_awaited_once_with(limit=500)
        assert report.embeddings_recovered == 5


class TestDeadLetterExpiry:
    """Housekeeping expires dead letters past their per-type limit on every run.

    The replay step is skipped while any axis is degraded, which is when
    exhausted-provider items pile up; without this they stayed pending (and
    counted as stuck) until the daily expiry job.
    """

    async def test_past_limit_items_expire_while_degraded(self, db):
        from datetime import UTC, datetime, timedelta

        from genesis.db.crud import dead_letter as dl_crud
        from genesis.resilience.state import CloudStatus as _Cloud
        from genesis.routing.dead_letter import DeadLetterQueue

        now = datetime(2026, 3, 4, 12, 0, 0, tzinfo=UTC)

        def queue_at(hours_ago: float) -> DeadLetterQueue:
            return DeadLetterQueue(db, clock=lambda: now - timedelta(hours=hours_ago))

        past_limit = await queue_at(7).enqueue("chain_exhausted:x", "{}", "p", "err")
        in_limit = await queue_at(2).enqueue("chain_exhausted:x", "{}", "p", "err")
        # No short limit for this type: 10 h is well inside the 72 h default.
        default_limit = await queue_at(10).enqueue("llm_call", "{}", "p", "err")

        state_machine = ResilienceStateMachine()
        state_machine.update_cloud(_Cloud.FALLBACK)
        deferred = AsyncMock()
        deferred.expire_stale = AsyncMock(return_value=0)
        deferred.count_pending = AsyncMock(return_value=0)
        dispatched = []

        async def dispatch(call_site_id, messages, **kwargs):
            dispatched.append(call_site_id)

        orchestrator = RecoveryOrchestrator(
            db=None,
            state_machine=state_machine,
            deferred_queue=deferred,
            embedding_worker=AsyncMock(),
            dead_letter=queue_at(0),
        )
        orchestrator.set_dispatch_fn(dispatch)

        report = await orchestrator.run_recovery()

        assert report.dead_letters_expired == 1
        assert (await dl_crud.get_by_id(db, past_limit))["status"] == "expired"
        assert (await dl_crud.get_by_id(db, in_limit))["status"] == "pending"
        assert (await dl_crud.get_by_id(db, default_limit))["status"] == "pending"
        assert dispatched == []  # degraded: nothing is replayed

    async def test_expiry_runs_before_the_replay(self, orchestrator, mocks):
        order = []
        mocks["dead_letter"].expire_old = AsyncMock(
            side_effect=lambda: order.append("expire") or 2
        )
        mocks["dead_letter"].replay_pending = AsyncMock(
            side_effect=lambda **_: order.append("replay") or 0
        )

        report = await orchestrator.run_recovery()

        assert order == ["expire", "replay"]
        assert report.dead_letters_expired == 2

    async def test_a_failed_expiry_does_not_stop_recovery(self, orchestrator, mocks):
        mocks["dead_letter"].expire_old = AsyncMock(side_effect=RuntimeError("db busy"))
        mocks["embedding_worker"].drain_pending = AsyncMock(return_value=5)

        report = await orchestrator.run_recovery()

        assert report.dead_letters_expired == 0
        assert report.embeddings_recovered == 5
        mocks["dead_letter"].replay_pending.assert_awaited_once()
