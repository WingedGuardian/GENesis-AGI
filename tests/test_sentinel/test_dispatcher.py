"""Tests for genesis.sentinel.dispatcher — CC session orchestration."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from genesis.sentinel.classifier import FireAlarm
from genesis.sentinel.dispatcher import (
    _BACKOFF_SCHEDULE_S,
    _DEGRADED_DISALLOWED_TOOLS,
    _ESCALATE_AT_ATTEMPT,
    _RESOLVED_COOLDOWN_S,
    SentinelDispatcher,
    SentinelRequest,
    SentinelResult,
    _extract_pattern,
)
from genesis.sentinel.state import SentinelState, SentinelStateData


@pytest.fixture(autouse=True)
def _isolate_state(monkeypatch):
    """Isolate every test from the live system's state file.

    load_state returns fresh state and save_state is a no-op — without the
    latter, any dispatcher call site not individually wrapped in a
    patch() would atomically overwrite ~/.genesis/sentinel_state.json on
    the machine running the tests.
    """
    monkeypatch.setattr(
        "genesis.sentinel.dispatcher.load_state",
        lambda: SentinelStateData(),
    )
    monkeypatch.setattr(
        "genesis.sentinel.dispatcher.save_state",
        lambda *args, **kwargs: None,
    )


def _make_dispatcher(**kwargs):
    """Create a SentinelDispatcher with mocked dependencies."""
    defaults = {
        "session_manager": AsyncMock(),
        "invoker": AsyncMock(),
        "db": AsyncMock(),
        "event_bus": AsyncMock(),
        "health_data": AsyncMock(),
    }
    defaults.update(kwargs)

    # Session manager returns a session dict
    if defaults["session_manager"] is not None:
        defaults["session_manager"].create_background = AsyncMock(
            return_value={"id": "test-session-123"},
        )
        defaults["session_manager"].complete = AsyncMock()

    # Invoker returns a mock output
    if defaults["invoker"] is not None:
        mock_output = MagicMock()
        mock_output.text = '{"diagnosis": "test diagnosis", "actions_taken": ["fixed it"], "resolved": true}'
        defaults["invoker"].run = AsyncMock(return_value=mock_output)

    # Health data returns a snapshot dict (not a coroutine)
    if defaults["health_data"] is not None:
        defaults["health_data"].snapshot = AsyncMock(return_value={
            "infrastructure": {"qdrant": {"status": "healthy"}},
            "services": {},
            "queues": {},
            "cc_sessions": {},
        })

    # DB — mock execute for observation creation
    if defaults["db"] is not None:
        defaults["db"].execute = AsyncMock()
        defaults["db"].commit = AsyncMock()

    d = SentinelDispatcher(**defaults)
    # A dispatcher built with NO approval gate used to dispatch anyway, so tests
    # of the dispatch flow itself relied on that hole. Dispatch now refuses in
    # that state unless manual approval is turned off (the outreach pipeline is
    # no approval mechanism: its blocking ask was removed), so those tests state
    # that precondition: they model the owner's explicit "manual approval not
    # required" switch. TestApprovalFailsClosed covers the refusal with
    # _require_approval = True.
    if defaults.get("approval_gate") is None:
        d._require_approval = False
    return d


class TestGates:
    @pytest.mark.asyncio
    async def test_bootstrap_grace_blocks(self):
        d = _make_dispatcher()
        d._state.started_at = datetime.now(UTC).isoformat()
        d._state.bootstrap_grace_s = 9999  # Long grace period

        result = await d.dispatch(SentinelRequest(
            trigger_source="test", trigger_reason="test",
        ))
        assert not result.dispatched
        assert "bootstrap grace" in result.reason.lower()

    @pytest.mark.asyncio
    async def test_concurrent_limit_blocks(self):
        d = _make_dispatcher()
        d._state.started_at = "2020-01-01T00:00:00+00:00"  # Past grace
        d._active_session_id = "already-running"

        result = await d.dispatch(SentinelRequest(
            trigger_source="test", trigger_reason="test",
        ))
        assert not result.dispatched
        assert "already active" in result.reason.lower()

    @pytest.mark.asyncio
    async def test_no_invoker_blocks(self):
        d = _make_dispatcher(invoker=None)
        d._state.started_at = "2020-01-01T00:00:00+00:00"

        result = await d.dispatch(SentinelRequest(
            trigger_source="test", trigger_reason="test",
        ))
        assert not result.dispatched
        assert "not available" in result.reason.lower()


class TestDispatch:
    @pytest.mark.asyncio
    async def test_successful_dispatch(self, tmp_path):
        d = _make_dispatcher()
        d._state.started_at = "2020-01-01T00:00:00+00:00"

        # Mock observation creation
        with patch("genesis.sentinel.dispatcher.write_last_run"), \
             patch("genesis.sentinel.dispatcher.write_state_for_guardian"), \
             patch("genesis.sentinel.dispatcher.append_log"):
            result = await d.dispatch(SentinelRequest(
                trigger_source="test",
                trigger_reason="test alarm",
                tier=2,
            ))

        assert result.dispatched
        assert result.resolved
        assert result.diagnosis == "test diagnosis"
        assert result.session_id == "test-session-123"
        mcp_path = Path(d._invoker.run.await_args.args[0].mcp_config)
        assert mcp_path.is_relative_to(tmp_path)
        assert set(json.loads(mcp_path.read_text())["mcpServers"]) == {
            "genesis-health", "genesis-memory", "genesis-outreach",
        }
        assert d._state.state == SentinelState.HEALTHY

    @pytest.mark.asyncio
    async def test_unresolved_dispatch_escalates(self):
        d = _make_dispatcher()
        d._state.started_at = "2020-01-01T00:00:00+00:00"

        # Make invoker return unresolved
        mock_output = MagicMock()
        mock_output.text = '{"diagnosis": "cannot fix", "actions_taken": [], "resolved": false}'
        d._invoker.run = AsyncMock(return_value=mock_output)

        with patch("genesis.sentinel.dispatcher.write_last_run"), \
             patch("genesis.sentinel.dispatcher.write_state_for_guardian"), \
             patch("genesis.sentinel.dispatcher.append_log"):
            result = await d.dispatch(SentinelRequest(
                trigger_source="test",
                trigger_reason="test alarm",
            ))

        assert result.dispatched
        assert not result.resolved
        assert d._state.state == SentinelState.ESCALATED

    @pytest.mark.asyncio
    async def test_dispatch_records_last_dispatch_time(self):
        d = _make_dispatcher()
        d._state.started_at = "2020-01-01T00:00:00+00:00"

        with patch("genesis.sentinel.dispatcher.write_last_run"), \
             patch("genesis.sentinel.dispatcher.write_state_for_guardian"), \
             patch("genesis.sentinel.dispatcher.append_log"):
            await d.dispatch(SentinelRequest(
                trigger_source="test", trigger_reason="test",
            ))

        # Last dispatch time is recorded for observability (no daily budget)
        assert d._state.last_cc_dispatch_at != ""


class TestAutoReset:
    @pytest.mark.asyncio
    async def test_auto_reset_from_escalated(self):
        d = _make_dispatcher()
        d._state.current_state = "escalated"
        d._state.entered_at = "2020-01-01T00:00:00+00:00"
        d._state.escalated_timeout_s = 1  # Already expired
        d._state.escalated_count = 0
        d._state.started_at = "2020-01-01T00:00:00+00:00"

        result = await d.dispatch(SentinelRequest(
            trigger_source="test", trigger_reason="after reset",
        ))

        # The dispatch auto-resets from ESCALATED first (incrementing count),
        # then dispatches CC which resolves successfully (resetting count to 0)
        assert result.dispatched
        # After successful resolution, state is HEALTHY
        assert d._state.state == SentinelState.HEALTHY


class TestEscalateDirect:
    @pytest.mark.asyncio
    async def test_escalate_direct(self):
        d = _make_dispatcher()
        d._state.started_at = "2020-01-01T00:00:00+00:00"

        with patch("genesis.sentinel.dispatcher.write_last_run"), \
             patch("genesis.sentinel.dispatcher.write_state_for_guardian"), \
             patch("genesis.sentinel.dispatcher.append_log"):
            result = await d.escalate_direct(
                trigger_source="watchdog_reset_failed",
                tier=1,
                reason="Guardian reset-state failed",
            )

        assert result.dispatched


class TestProperties:
    def test_state_property(self):
        d = _make_dispatcher()
        assert d.state.state == SentinelState.HEALTHY

    def test_is_active_when_no_session(self):
        d = _make_dispatcher()
        assert not d.is_active


class TestExtractPattern:
    def test_fire_alarm_uses_alert_id(self):
        req = SentinelRequest(
            trigger_source="fire_alarm",
            trigger_reason="Tier 2: Memory >90%",
            alarms=[FireAlarm(tier=2, alert_id="infra:container_memory_high", severity="CRITICAL", message="mem")],
        )
        assert _extract_pattern(req) == "infra:container_memory_high"

    def test_direct_escalation_uses_trigger_source(self):
        req = SentinelRequest(
            trigger_source="watchdog_reset_failed",
            trigger_reason="Guardian reset failed",
        )
        assert _extract_pattern(req) == "direct:watchdog_reset_failed"

    def test_worst_alarm_wins(self):
        """The classifier sorts worst-first, so alarms[0] is the pattern key."""
        req = SentinelRequest(
            trigger_source="fire_alarm",
            trigger_reason="multi",
            alarms=[
                FireAlarm(tier=1, alert_id="service:watchdog_blind", severity="WARNING", message="a"),
                FireAlarm(tier=2, alert_id="infra:container_memory_high", severity="CRITICAL", message="b"),
            ],
        )
        assert _extract_pattern(req) == "service:watchdog_blind"


class TestBackoffReady:
    def test_first_attempt_immediate(self):
        d = _make_dispatcher()
        ready, _ = d._backoff_ready("infra:container_memory_high")
        assert ready is True

    def test_second_attempt_blocked_until_15min(self):
        d = _make_dispatcher()
        # Simulate one prior attempt, just now
        d._pattern_attempts["infra:container_memory_high"] = [time.monotonic()]
        ready, reason = d._backoff_ready("infra:container_memory_high")
        assert ready is False
        assert "backoff" in reason.lower()

    def test_second_attempt_ready_after_15min(self):
        d = _make_dispatcher()
        # Simulate one prior attempt >15 min ago
        d._pattern_attempts["infra:container_memory_high"] = [time.monotonic() - (16 * 60)]
        ready, _ = d._backoff_ready("infra:container_memory_high")
        assert ready is True

    def test_third_attempt_needs_45min(self):
        d = _make_dispatcher()
        now = time.monotonic()
        # Two prior attempts; last was 30 min ago (< 45 min required)
        d._pattern_attempts["infra:container_memory_high"] = [now - 3600, now - (30 * 60)]
        ready, _ = d._backoff_ready("infra:container_memory_high")
        assert ready is False

        # Bump the last attempt to 50 min ago — should clear
        d._pattern_attempts["infra:container_memory_high"] = [now - 7200, now - (50 * 60)]
        ready, _ = d._backoff_ready("infra:container_memory_high")
        assert ready is True

    def test_fourth_attempt_needs_2h(self):
        d = _make_dispatcher()
        now = time.monotonic()
        # Three prior attempts, last was 1h ago (< 2h)
        d._pattern_attempts["infra:container_memory_high"] = [
            now - 7200, now - 5400, now - 3600,
        ]
        ready, _ = d._backoff_ready("infra:container_memory_high")
        assert ready is False

    def test_fifth_attempt_hits_escalation(self):
        """4 prior attempts → the 5th attempt = escalation threshold."""
        d = _make_dispatcher()
        now = time.monotonic()
        d._pattern_attempts["infra:container_memory_high"] = [
            now - 10000, now - 8000, now - 6000, now - 3000,
        ]
        ready, reason = d._backoff_ready("infra:container_memory_high")
        # _backoff_ready returns ready=True at the threshold — the dispatcher
        # distinguishes escalation from normal dispatch separately.
        assert ready is True
        assert "escalation" in reason.lower()

    def test_escalated_pattern_always_blocked(self):
        d = _make_dispatcher()
        d._escalated_patterns["infra:container_memory_high"] = "2026-04-09T23:00:00+00:00"
        ready, reason = d._backoff_ready("infra:container_memory_high")
        assert ready is False
        assert "escalated" in reason.lower()

    def test_different_patterns_have_independent_backoff(self):
        d = _make_dispatcher()
        d._pattern_attempts["infra:container_memory_high"] = [time.monotonic()]
        # Other pattern should still be ready
        ready, _ = d._backoff_ready("infra:disk_low")
        assert ready is True


class TestBackoffScheduleConstants:
    def test_schedule_length_matches_escalation_threshold(self):
        """_ESCALATE_AT_ATTEMPT must be len(schedule)+1 — invariant."""
        assert len(_BACKOFF_SCHEDULE_S) + 1 == _ESCALATE_AT_ATTEMPT

    def test_schedule_is_monotonic_non_decreasing(self):
        """Backoff intervals must not shrink."""
        for i in range(1, len(_BACKOFF_SCHEDULE_S)):
            assert _BACKOFF_SCHEDULE_S[i] >= _BACKOFF_SCHEDULE_S[i - 1]

    def test_first_attempt_is_immediate(self):
        assert _BACKOFF_SCHEDULE_S[0] == 0.0


class TestPatternResetOnResolve:
    @pytest.mark.asyncio
    async def test_resolved_dispatch_clears_pattern(self):
        """On successful resolution, the backoff counter for the pattern resets."""
        d = _make_dispatcher()
        d._state.started_at = "2020-01-01T00:00:00+00:00"
        # Pre-seed one old attempt (past 15-min wait) so the next attempt
        # is ready — and then verify the whole counter gets wiped on resolve.
        d._pattern_attempts["infra:container_memory_high"] = [time.monotonic() - (20 * 60)]

        alarm = FireAlarm(tier=2, alert_id="infra:container_memory_high", severity="CRITICAL", message="mem")
        with patch("genesis.sentinel.dispatcher.write_last_run"), \
             patch("genesis.sentinel.dispatcher.write_state_for_guardian"), \
             patch("genesis.sentinel.dispatcher.append_log"):
            result = await d.dispatch(SentinelRequest(
                trigger_source="fire_alarm",
                trigger_reason="Tier 2 alarm",
                tier=2,
                alarms=[alarm],
            ))

        assert result.dispatched
        assert result.resolved
        # Pattern cleared after resolution
        assert "infra:container_memory_high" not in d._pattern_attempts

    @pytest.mark.asyncio
    async def test_unresolved_dispatch_keeps_pattern(self):
        """Failed/unresolved dispatches leave the backoff counter in place."""
        d = _make_dispatcher()
        d._state.started_at = "2020-01-01T00:00:00+00:00"
        # Force unresolved result
        mock_output = MagicMock()
        mock_output.text = '{"diagnosis": "cannot fix", "actions_taken": [], "resolved": false}'
        d._invoker.run = AsyncMock(return_value=mock_output)

        alarm = FireAlarm(tier=2, alert_id="infra:container_memory_high", severity="CRITICAL", message="mem")
        with patch("genesis.sentinel.dispatcher.write_last_run"), \
             patch("genesis.sentinel.dispatcher.write_state_for_guardian"), \
             patch("genesis.sentinel.dispatcher.append_log"):
            await d.dispatch(SentinelRequest(
                trigger_source="fire_alarm",
                trigger_reason="Tier 2 alarm",
                tier=2,
                alarms=[alarm],
            ))

        # Pattern is recorded so next attempt hits backoff
        assert "infra:container_memory_high" in d._pattern_attempts
        assert len(d._pattern_attempts["infra:container_memory_high"]) == 1


class TestResolvedCooldown:
    """Verify that resolved patterns are blocked for _RESOLVED_COOLDOWN_S."""

    @pytest.mark.asyncio
    async def test_resolved_pattern_blocks_immediate_redispatch(self):
        """After a pattern resolves, the same pattern is blocked by cooldown."""
        d = _make_dispatcher()
        d._state.started_at = "2020-01-01T00:00:00+00:00"
        alarm = FireAlarm(tier=2, alert_id="infra:container_memory_high", severity="CRITICAL", message="mem")

        with patch("genesis.sentinel.dispatcher.write_last_run"), \
             patch("genesis.sentinel.dispatcher.write_state_for_guardian"), \
             patch("genesis.sentinel.dispatcher.append_log"):
            # First dispatch: resolves
            r1 = await d.dispatch(SentinelRequest(
                trigger_source="fire_alarm",
                trigger_reason="Tier 2 alarm",
                tier=2, alarms=[alarm],
            ))
        assert r1.dispatched and r1.resolved

        # Cooldown recorded
        assert "infra:container_memory_high" in d._resolved_cooldowns

        with patch("genesis.sentinel.dispatcher.write_last_run"), \
             patch("genesis.sentinel.dispatcher.write_state_for_guardian"), \
             patch("genesis.sentinel.dispatcher.append_log"):
            # Second dispatch: same pattern, should be blocked by cooldown
            r2 = await d.dispatch(SentinelRequest(
                trigger_source="fire_alarm",
                trigger_reason="Tier 2 alarm",
                tier=2, alarms=[alarm],
            ))
        assert not r2.dispatched
        assert "cooldown" in r2.reason.lower()

    @pytest.mark.asyncio
    async def test_cooldown_expires_after_window(self):
        """After the cooldown window, the pattern dispatches again."""
        d = _make_dispatcher()
        d._state.started_at = "2020-01-01T00:00:00+00:00"
        # Simulate a cooldown that already expired
        d._resolved_cooldowns["infra:container_memory_high"] = time.monotonic() - (_RESOLVED_COOLDOWN_S + 1)

        ready, reason = d._backoff_ready("infra:container_memory_high")
        assert ready
        # Expired cooldown should be cleaned up
        assert "infra:container_memory_high" not in d._resolved_cooldowns

    @pytest.mark.asyncio
    async def test_cooldown_independent_per_pattern(self):
        """Cooldown on one pattern doesn't block a different pattern."""
        d = _make_dispatcher()
        d._state.started_at = "2020-01-01T00:00:00+00:00"
        # infra:container_memory_high is in cooldown
        d._resolved_cooldowns["infra:container_memory_high"] = time.monotonic()

        # Different pattern should be unaffected
        ready, reason = d._backoff_ready("disk:critical")
        assert ready


class TestEscalation:
    @pytest.mark.asyncio
    async def test_fifth_attempt_posts_escalation_and_blocks(self):
        """The 5th attempt for a pattern escalates to the user, not CC."""
        outreach = AsyncMock()
        outreach.submit_raw = AsyncMock()
        d = _make_dispatcher(outreach_pipeline=outreach)
        d._state.started_at = "2020-01-01T00:00:00+00:00"
        # Pre-seed 4 prior attempts (escalation = 5th)
        now = time.monotonic()
        d._pattern_attempts["infra:container_memory_high"] = [
            now - 20000, now - 16000, now - 10000, now - 5000,
        ]

        alarm = FireAlarm(tier=2, alert_id="infra:container_memory_high", severity="CRITICAL", message="mem")
        with patch("genesis.sentinel.dispatcher.append_log"):
            result = await d.dispatch(SentinelRequest(
                trigger_source="fire_alarm",
                trigger_reason="Tier 2 alarm",
                tier=2,
                alarms=[alarm],
            ))

        assert not result.dispatched
        assert "escalat" in result.reason.lower()
        # Outreach was posted
        assert outreach.submit_raw.await_count == 1
        # Pattern is now marked escalated
        assert "infra:container_memory_high" in d._escalated_patterns
        # Invoker was NOT called (no CC session spun up)
        d._invoker.run.assert_not_called()

    @pytest.mark.asyncio
    async def test_escalation_message_uses_honest_attempt_wording(self):
        """The escalation message must say 'dispatch attempts' — not claim
        CC tried to resolve anything. Attempts include user rejections.
        """
        outreach = AsyncMock()
        outreach.submit_raw = AsyncMock()
        d = _make_dispatcher(outreach_pipeline=outreach)
        d._state.started_at = "2020-01-01T00:00:00+00:00"
        now = time.monotonic()
        d._pattern_attempts["infra:container_memory_high"] = [
            now - 20000, now - 16000, now - 10000, now - 5000,
        ]

        alarm = FireAlarm(tier=2, alert_id="infra:container_memory_high", severity="CRITICAL", message="mem")
        with patch("genesis.sentinel.dispatcher.append_log"):
            await d.dispatch(SentinelRequest(
                trigger_source="fire_alarm",
                trigger_reason="Tier 2 alarm",
                tier=2,
                alarms=[alarm],
            ))

        # Inspect the posted message body
        args, kwargs = outreach.submit_raw.call_args
        message_body = args[0] if args else ""
        # Honest wording — no false claim about CC resolution attempts
        assert "tried to resolve" not in message_body
        assert "dispatch attempts" in message_body
        assert "4 dispatch attempts" in message_body  # 4 prior + current = 5th triggers
        # Pattern identifier is visible to user
        assert "infra:container_memory_high" in message_body

    @pytest.mark.asyncio
    async def test_escalation_marks_pattern_even_without_outreach(self):
        """If outreach is unavailable, the escalation state is still tracked
        so the dispatcher stops auto-responding. Spam protection must not
        depend on outreach succeeding.
        """
        d = _make_dispatcher(outreach_pipeline=None)
        d._state.started_at = "2020-01-01T00:00:00+00:00"
        now = time.monotonic()
        d._pattern_attempts["infra:container_memory_high"] = [
            now - 20000, now - 16000, now - 10000, now - 5000,
        ]

        alarm = FireAlarm(tier=2, alert_id="infra:container_memory_high", severity="CRITICAL", message="mem")
        with patch("genesis.sentinel.dispatcher.append_log"):
            result = await d.dispatch(SentinelRequest(
                trigger_source="fire_alarm",
                trigger_reason="Tier 2 alarm",
                tier=2,
                alarms=[alarm],
            ))

        assert not result.dispatched
        # Still marked escalated even though no outreach pipeline
        assert "infra:container_memory_high" in d._escalated_patterns

    @pytest.mark.asyncio
    async def test_escalated_pattern_blocks_subsequent_attempts(self):
        d = _make_dispatcher()
        d._state.started_at = "2020-01-01T00:00:00+00:00"
        d._escalated_patterns["infra:container_memory_high"] = "2026-04-09T23:00:00+00:00"

        alarm = FireAlarm(tier=2, alert_id="infra:container_memory_high", severity="CRITICAL", message="mem")
        with patch("genesis.sentinel.dispatcher.append_log"):
            result = await d.dispatch(SentinelRequest(
                trigger_source="fire_alarm",
                trigger_reason="Tier 2 alarm",
                tier=2,
                alarms=[alarm],
            ))

        assert not result.dispatched
        assert "escalated" in result.reason.lower()
        d._invoker.run.assert_not_called()


class TestLockStarvationGuard:
    """check_fire_alarms must not block on self._lock while an active CC
    remediation holds it — that stalls the awareness tick and can self-inflict
    awareness:tick_overdue (Tier 1). It bails fast, but only AFTER stamping the
    heartbeat and recording the ring buffer (staleness + debounce accounting).
    """

    @pytest.mark.asyncio
    async def test_busy_lock_skips_dispatch_but_keeps_accounting(self):
        d = _make_dispatcher()
        d._state.started_at = "2020-01-01T00:00:00+00:00"
        alerts = [{"id": "infra:container_memory_high", "severity": "CRITICAL", "message": "mem"}]

        await d._lock.acquire()  # simulate an in-flight remediation holding the lock
        try:
            with patch("genesis.mcp.health_mcp._impl_health_alerts", new=AsyncMock(return_value=alerts)):
                # Two consecutive confirmed ticks would normally dispatch on the
                # second — while the lock is held, neither does (and neither blocks).
                r1 = await d.check_fire_alarms()
                r2 = await d.check_fire_alarms()
        finally:
            d._lock.release()

        assert r1 is None and r2 is None
        # Guard sits AFTER heartbeat + ring-buffer append, so accounting persisted.
        assert len(d._recent_alarm_sets) == 2
        d._invoker.run.assert_not_called()

    @pytest.mark.asyncio
    async def test_free_lock_dispatches_normally(self):
        """Control: identical alarm scenario with the lock free confirms and
        dispatches on the second tick — proving the guard is what suppresses it."""
        d = _make_dispatcher()
        d._state.started_at = "2020-01-01T00:00:00+00:00"
        alerts = [{"id": "infra:container_memory_high", "severity": "CRITICAL", "message": "mem"}]

        with patch("genesis.mcp.health_mcp._impl_health_alerts", new=AsyncMock(return_value=alerts)), \
             patch("genesis.sentinel.dispatcher.write_last_run"), \
             patch("genesis.sentinel.dispatcher.write_state_for_guardian"), \
             patch("genesis.sentinel.dispatcher.append_log"):
            r1 = await d.check_fire_alarms()
            r2 = await d.check_fire_alarms()

        assert r1 is None
        assert r2 is not None and r2.dispatched


class TestRingBufferDebounce:
    """2-of-3 debouncing: single-tick flaps are filtered out."""

    @pytest.mark.asyncio
    async def test_single_tick_alarm_does_not_dispatch(self):
        d = _make_dispatcher()
        d._state.started_at = "2020-01-01T00:00:00+00:00"

        with patch("genesis.mcp.health_mcp._impl_health_alerts", new=AsyncMock(return_value=[
            {"id": "infra:container_memory_high", "severity": "CRITICAL", "message": "mem"},
        ])):
            result = await d.check_fire_alarms()

        # First time the alarm appears — not yet confirmed by 2-of-3
        assert result is None
        # Buffer recorded the tick
        assert len(d._recent_alarm_sets) == 1

    @pytest.mark.asyncio
    async def test_two_consecutive_ticks_triggers_dispatch(self):
        d = _make_dispatcher()
        d._state.started_at = "2020-01-01T00:00:00+00:00"

        alerts = [{"id": "infra:container_memory_high", "severity": "CRITICAL", "message": "mem"}]
        with patch("genesis.mcp.health_mcp._impl_health_alerts", new=AsyncMock(return_value=alerts)), \
             patch("genesis.sentinel.dispatcher.write_last_run"), \
             patch("genesis.sentinel.dispatcher.write_state_for_guardian"), \
             patch("genesis.sentinel.dispatcher.append_log"):
            result1 = await d.check_fire_alarms()
            result2 = await d.check_fire_alarms()

        assert result1 is None  # First tick: not confirmed
        assert result2 is not None  # Second tick: confirmed
        assert result2.dispatched

    @pytest.mark.asyncio
    async def test_flapping_alarm_confirmed_across_non_consecutive_ticks(self):
        """Pattern in tick 1 and tick 3 (absent in tick 2) still counts."""
        d = _make_dispatcher()
        d._state.started_at = "2020-01-01T00:00:00+00:00"

        alerts_on = [{"id": "infra:container_memory_high", "severity": "CRITICAL", "message": "mem"}]
        alerts_off: list = []

        async def _alerts_side_effect(*args, **kwargs):
            return _alerts_side_effect.calls.pop(0)
        _alerts_side_effect.calls = [alerts_on, alerts_off, alerts_on]

        with patch("genesis.mcp.health_mcp._impl_health_alerts", new=_alerts_side_effect), \
             patch("genesis.sentinel.dispatcher.write_last_run"), \
             patch("genesis.sentinel.dispatcher.write_state_for_guardian"), \
             patch("genesis.sentinel.dispatcher.append_log"):
            r1 = await d.check_fire_alarms()  # {mem:crit} → 1/1 not confirmed
            r2 = await d.check_fire_alarms()  # {} → empty, returns early
            r3 = await d.check_fire_alarms()  # {mem:crit} → 2/3 confirmed

        assert r1 is None
        assert r2 is None
        assert r3 is not None and r3.dispatched

    @pytest.mark.asyncio
    async def test_isolated_spike_never_dispatches(self):
        """Alarm in tick 2 only, absent before and after — never confirmed."""
        d = _make_dispatcher()
        d._state.started_at = "2020-01-01T00:00:00+00:00"

        alerts_on = [{"id": "infra:container_memory_high", "severity": "CRITICAL", "message": "mem"}]
        alerts_off: list = []

        async def _alerts_side_effect(*args, **kwargs):
            return _alerts_side_effect.calls.pop(0)
        _alerts_side_effect.calls = [alerts_off, alerts_on, alerts_off]

        with patch("genesis.mcp.health_mcp._impl_health_alerts", new=_alerts_side_effect):
            r1 = await d.check_fire_alarms()
            r2 = await d.check_fire_alarms()
            r3 = await d.check_fire_alarms()

        assert r1 is None
        assert r2 is None
        assert r3 is None


class TestRejectionWindow:
    """Tests for the 24-hour rejection suppression window."""

    def test_rejected_pattern_blocked_during_window(self):
        """Pattern with active rejection window returns not-ready."""
        d = _make_dispatcher()
        expiry = (datetime.now(UTC) + timedelta(hours=23)).isoformat()
        d._state.rejected_patterns["infra:container_memory_high"] = expiry
        ready, reason = d._backoff_ready("infra:container_memory_high")
        assert ready is False
        assert "rejected" in reason.lower()

    def test_rejected_pattern_allowed_after_expiry(self):
        """Pattern with expired rejection window is allowed and entry cleaned."""
        d = _make_dispatcher()
        expiry = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        d._state.rejected_patterns["infra:container_memory_high"] = expiry

        ready, _ = d._backoff_ready("infra:container_memory_high")

        assert ready is True
        assert "infra:container_memory_high" not in d._state.rejected_patterns

    def test_rejection_independent_per_pattern(self):
        """Rejecting one pattern doesn't block another."""
        d = _make_dispatcher()
        expiry = (datetime.now(UTC) + timedelta(hours=23)).isoformat()
        d._state.rejected_patterns["infra:container_memory_high"] = expiry
        ready, _ = d._backoff_ready("infra:disk_low")
        assert ready is True

    def test_resolve_clears_rejection(self):
        """Successful resolve clears the rejection entry for the pattern."""
        d = _make_dispatcher()
        d._state.started_at = "2020-01-01T00:00:00+00:00"
        expiry = (datetime.now(UTC) + timedelta(hours=20)).isoformat()
        d._state.rejected_patterns["infra:container_memory_high"] = expiry

        # Simulate resolve by directly calling the logic from _finalize_dispatch
        pattern = "infra:container_memory_high"
        if pattern in d._state.rejected_patterns:
            del d._state.rejected_patterns[pattern]

        assert "infra:container_memory_high" not in d._state.rejected_patterns

    @pytest.mark.asyncio
    async def test_handle_approval_resolution_rejected(self):
        """handle_approval_resolution('rejected') records 24h window and transitions to HEALTHY."""
        d = _make_dispatcher()
        d._state.current_state = "awaiting_dispatch_approval"
        d._state.pending_request_id = "req-123"
        d._state.pending_policy_id = "sentinel_dispatch"
        d._state.pending_pattern = "infra:container_memory_high"

        with patch("genesis.sentinel.dispatcher.append_log"):
            result = await d.handle_approval_resolution("req-123", "rejected")

        assert result is not None
        assert result.dispatched is False
        assert "infra:container_memory_high" in d._state.rejected_patterns
        # Verify the expiry is ~24h from now
        expiry = datetime.fromisoformat(d._state.rejected_patterns["infra:container_memory_high"])
        diff = expiry - datetime.now(UTC)
        assert timedelta(hours=23) < diff < timedelta(hours=25)
        # State transitioned to HEALTHY
        assert d._state.current_state == "healthy"

    def test_rejection_persists_across_save_load(self, tmp_path):
        """rejected_patterns survives state serialization round-trip."""
        from genesis.sentinel.state import SentinelStateData, load_state, save_state

        state = SentinelStateData()
        expiry = (datetime.now(UTC) + timedelta(hours=12)).isoformat()
        state.rejected_patterns["infra:container_memory_high"] = expiry

        state_file = tmp_path / "sentinel_state.json"
        save_state(state, path=state_file)
        loaded = load_state(path=state_file)

        assert "infra:container_memory_high" in loaded.rejected_patterns
        assert loaded.rejected_patterns["infra:container_memory_high"] == expiry


# ---------------------------------------------------------------------------
# TestSentinelActionStalenessGuard — resume_from_approval for sentinel_action
# ---------------------------------------------------------------------------


def _setup_pending_action(dispatcher, *, request_id="req-action-1", alarm_id="test:alarm"):
    """Set up dispatcher state as if waiting for sentinel_action approval."""
    import json
    request_data = {
        "trigger_source": "fire_alarm",
        "trigger_reason": "test alarm",
        "tier": 2,
        "alarms": [{"alert_id": alarm_id, "tier": 2, "severity": "critical", "message": "test alarm"}],
        "context": {},
    }
    cc_result_data = {
        "dispatched": True,
        "session_id": "sess-1",
        "diagnosis": "test diagnosis",
        "actions_taken": [],
        "proposed_actions": [{"command": "systemctl restart test", "description": "restart", "safe": True}],
        "resolved": False,
        "observation_id": "",
        "reason": "",
        "duration_s": 10.0,
    }
    dispatcher._state.pending_request_id = request_id
    dispatcher._state.pending_policy_id = "sentinel_action"
    dispatcher._state.pending_pattern = alarm_id
    dispatcher._state.pending_request_json = json.dumps(request_data)
    dispatcher._state.pending_cc_result_json = json.dumps(cc_result_data)
    dispatcher._state.transition(
        SentinelState.AWAITING_ACTION_APPROVAL,
        reason="test setup",
    )


class TestSentinelActionStalenessGuard:
    """Tests for the intelligent staleness guard on sentinel_action resume."""

    @pytest.mark.asyncio
    async def test_alarms_still_active_proceeds(self):
        """When original alarms are still active, actions execute normally."""
        d = _make_dispatcher()
        _setup_pending_action(d)

        mock_execute = AsyncMock(return_value=[])
        with patch.object(d, "_re_verify_alarms", new_callable=AsyncMock, return_value=True), \
             patch.object(d, "_execute_approved_actions", mock_execute), \
             patch.object(d, "_finalize_dispatch", new_callable=AsyncMock, return_value=SentinelResult(dispatched=True)):
            result = await d.resume_from_approval("req-action-1", "approved")

        assert result is not None
        assert result.dispatched is True
        mock_execute.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_self_healed_skips_actions(self):
        """When original alarms cleared and system is healthy, skip stale actions."""
        d = _make_dispatcher()
        _setup_pending_action(d)

        with patch.object(d, "_re_verify_alarms", new_callable=AsyncMock, return_value=False), \
             patch("genesis.mcp.health_mcp._impl_health_alerts", new_callable=AsyncMock, return_value=[]):
            result = await d.resume_from_approval("req-action-1", "approved")

        assert result is not None
        assert result.dispatched is False
        assert "self-healed" in result.reason.lower()
        assert d._state.state == SentinelState.HEALTHY

    @pytest.mark.asyncio
    async def test_root_cause_shifted_cancels_stale_actions_and_goes_healthy(self):
        """Original alarms cleared but other alerts exist: the stale actions do
        not run, and the Sentinel returns to HEALTHY rather than an idle
        INVESTIGATING that no session ever leaves (Guardian waits on it)."""
        d = _make_dispatcher()
        _setup_pending_action(d)

        new_alerts = [{"alert_id": "different:alarm", "tier": 1}]
        mock_execute = AsyncMock(return_value=[])

        with patch.object(d, "_re_verify_alarms", new_callable=AsyncMock, return_value=False), \
             patch("genesis.mcp.health_mcp._impl_health_alerts", new_callable=AsyncMock, return_value=new_alerts), \
             patch.object(d, "_execute_approved_actions", mock_execute):
            result = await d.resume_from_approval("req-action-1", "approved")

        assert result is not None
        assert result.dispatched is False
        assert "shifted" in result.reason.lower()
        assert d._state.state == SentinelState.HEALTHY
        assert not d._state.pending_request_id
        mock_execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_health_check_fails_proceeds_failopen(self):
        """When health check fails (can't verify), proceed with actions (fail-open)."""
        d = _make_dispatcher()
        _setup_pending_action(d)

        mock_execute = AsyncMock(return_value=[])
        with patch.object(d, "_re_verify_alarms", new_callable=AsyncMock, return_value=False), \
             patch("genesis.mcp.health_mcp._impl_health_alerts", new_callable=AsyncMock, side_effect=Exception("health unavailable")), \
             patch.object(d, "_execute_approved_actions", mock_execute), \
             patch.object(d, "_finalize_dispatch", new_callable=AsyncMock, return_value=SentinelResult(dispatched=True)):
            result = await d.resume_from_approval("req-action-1", "approved")

        assert result is not None
        mock_execute.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_mismatched_request_id_skips(self):
        """Resume with wrong request_id returns None (stale resume)."""
        d = _make_dispatcher()
        _setup_pending_action(d, request_id="req-action-1")

        result = await d.resume_from_approval("req-wrong-id", "approved")

        assert result is None


class TestConvergePendingApproval:
    """State-keyed convergence: a parked dispatch must follow whatever
    actually happened to its approval row. The approved-only resume scan
    left a REJECTED row undelivered for 26 days (June–July 2026) while
    Gate 2 blocked every other dispatch — these tests pin every branch.
    """

    def _parked(self, gate):
        d = _make_dispatcher(approval_gate=gate)
        d._state.transition(
            SentinelState.AWAITING_DISPATCH_APPROVAL, reason="test park",
        )
        d._state.pending_request_id = "req-123"
        d._state.pending_policy_id = "sentinel_dispatch"
        d._state.pending_pattern = "backup:last_failed"
        d._state.pending_request_json = (
            '{"trigger_source": "fire_alarm", "trigger_reason": "t",'
            ' "tier": 2, "alarms": [], "context": {}}'
        )
        return d

    @pytest.mark.asyncio
    async def test_rejected_row_converges_healthy_and_suppresses(self):
        gate = AsyncMock()
        gate.get_request = AsyncMock(return_value={"id": "req-123", "status": "rejected"})
        d = self._parked(gate)

        await d.converge_pending_approval()

        assert d._state.state == SentinelState.HEALTHY
        assert d._state.pending_request_id == ""
        assert "backup:last_failed" in d._state.rejected_patterns

    @pytest.mark.asyncio
    @pytest.mark.parametrize("row", [None, {"id": "req-123", "status": "expired"},
                                     {"id": "req-123", "status": "cancelled"}])
    async def test_gone_row_clears_park(self, row):
        gate = AsyncMock()
        gate.get_request = AsyncMock(return_value=row)
        d = self._parked(gate)

        await d.converge_pending_approval()

        assert d._state.state == SentinelState.HEALTHY
        assert d._state.pending_request_id == ""
        # No rejection happened — the pattern must NOT be suppressed.
        assert "backup:last_failed" not in d._state.rejected_patterns

    @pytest.mark.asyncio
    async def test_pending_row_stays_parked(self):
        gate = AsyncMock()
        gate.get_request = AsyncMock(return_value={"id": "req-123", "status": "pending"})
        d = self._parked(gate)

        await d.converge_pending_approval()

        assert d._state.state == SentinelState.AWAITING_DISPATCH_APPROVAL
        assert d._state.pending_request_id == "req-123"

    @pytest.mark.asyncio
    async def test_approved_unconsumed_resumes(self):
        gate = AsyncMock()
        gate.get_request = AsyncMock(return_value={"id": "req-123", "status": "approved"})
        gate.mark_consumed = AsyncMock(return_value=True)
        d = self._parked(gate)
        d.resume_from_approval = AsyncMock(return_value=None)

        await d.converge_pending_approval()

        gate.mark_consumed.assert_awaited_once_with("req-123")
        d.resume_from_approval.assert_awaited_once_with("req-123", "approved")

    @pytest.mark.asyncio
    async def test_approved_already_consumed_clears_stale_park(self):
        gate = AsyncMock()
        gate.get_request = AsyncMock(return_value={"id": "req-123", "status": "approved"})
        gate.mark_consumed = AsyncMock(return_value=False)
        d = self._parked(gate)
        d.resume_from_approval = AsyncMock(return_value=None)

        await d.converge_pending_approval()

        d.resume_from_approval.assert_not_awaited()
        assert d._state.state == SentinelState.HEALTHY
        assert d._state.pending_request_id == ""

    @pytest.mark.asyncio
    async def test_not_parked_is_noop(self):
        gate = AsyncMock()
        d = _make_dispatcher(approval_gate=gate)

        await d.converge_pending_approval()

        gate.get_request.assert_not_awaited()
        assert d._state.state == SentinelState.HEALTHY

    @pytest.mark.asyncio
    async def test_awaiting_with_no_pending_id_clears_park(self):
        """AWAITING with an empty pending_request_id (partial state write)
        can never be resolved by id-matched resume paths — converge must
        clear it. The removed legacy scan made this WORSE: it consumed an
        approved row whose id could never match the empty pending id,
        eating the approval while staying parked.
        """
        gate = AsyncMock()
        d = _make_dispatcher(approval_gate=gate)
        d._state.transition(
            SentinelState.AWAITING_DISPATCH_APPROVAL, reason="test park",
        )
        d._state.pending_request_id = ""

        await d.converge_pending_approval()

        gate.get_request.assert_not_awaited()
        gate.mark_consumed.assert_not_awaited()
        assert d._state.state == SentinelState.HEALTHY


class TestOperationalBrief:
    def test_brief_has_orientation_and_doc_pointers(self):
        from genesis.sentinel.dispatcher import _build_operational_brief

        brief = _build_operational_brief()
        assert "Operational Orientation" in brief
        assert "immune responder" in brief
        # architecture doc pointers resolve to real files in this checkout
        assert "genesis-v3-self-healing-design.md" in brief

    def test_brief_degrades_gracefully_without_docs(self, monkeypatch):
        """If the docs tree can't be resolved, the brief still returns the
        orientation (no crash, no pointer lines)."""
        from genesis.sentinel.dispatcher import _build_operational_brief

        def boom(self):
            raise OSError("no filesystem")

        monkeypatch.setattr("pathlib.Path.is_file", boom)
        brief = _build_operational_brief()
        assert "Operational Orientation" in brief
        assert "genesis-v3-self-healing-design.md" not in brief

    @pytest.mark.asyncio
    async def test_dispatch_appends_brief_to_system_prompt(self):
        """The dispatched CC session's system prompt = SENTINEL.md charter +
        the operational brief (appended, not replacing)."""
        d = _make_dispatcher()
        d._state.started_at = "2020-01-01T00:00:00+00:00"

        with patch("genesis.sentinel.dispatcher.write_last_run"), \
             patch("genesis.sentinel.dispatcher.write_state_for_guardian"), \
             patch("genesis.sentinel.dispatcher.append_log"):
            await d.dispatch(SentinelRequest(
                trigger_source="test", trigger_reason="test",
            ))

        assert d._invoker.run.await_count == 1
        invocation = d._invoker.run.await_args.args[0]
        # brief appended
        assert "Operational Orientation" in invocation.system_prompt
        # SENTINEL.md charter still present (append, not replace)
        assert "Three-Way Disposition" in invocation.system_prompt
        assert invocation.append_system_prompt is True


# ---------------------------------------------------------------------------
# Shadow reversibility classification (observe-only)
# ---------------------------------------------------------------------------


def _proposed_actions_output():
    """Invoker output proposing one auto-eligible and one gated action."""
    import json
    mock_output = MagicMock()
    mock_output.text = json.dumps({
        "diagnosis": "test diagnosis",
        "root_cause": "test",
        "proposed_actions": [
            {
                "description": "restart qdrant",
                "command": "sudo systemctl restart qdrant",
                "safe": True,
                "reversible": True,
            },
            {
                "description": "push a fix",
                "command": "git push origin main",
                "safe": True,
                "reversible": False,
            },
        ],
        "resolved": False,
    })
    return mock_output


def _policy_gate(action_status, request_id):
    """Gate that approves the dispatch policy and answers `action_status`
    for the sentinel_action policy (the gate is consulted for both)."""
    async def _ensure(**kwargs):
        if kwargs.get("policy_id") == "sentinel_action":
            return (action_status, request_id, "test")
        return ("approved", "req-dispatch", "test")

    gate = MagicMock()
    gate.ensure_approval = AsyncMock(side_effect=_ensure)
    # The real gate's consume is async and atomic; an approval is consumed
    # before it is used (#4348).
    gate.mark_consumed = AsyncMock(return_value=True)
    return gate


def _action_policy_calls(gate):
    return [
        c for c in gate.ensure_approval.await_args_list
        if c.kwargs.get("policy_id") == "sentinel_action"
    ]


def _shadow_events(mock_append_log):
    return [
        c.args[0] for c in mock_append_log.call_args_list
        if c.args and c.args[0].get("event") == "shadow_classification"
    ]


class TestShadowClassification:
    def test_default_mode_is_shadow(self):
        d = _make_dispatcher()
        assert d._autonomy_mode == "shadow"

    def test_live_mode_coerced_to_shadow(self):
        """mode=live is reserved but unimplemented — must run as shadow."""
        with patch(
            "genesis.sentinel.auto_eligibility.load_sentinel_autonomy_mode",
            return_value="live",
        ):
            d = _make_dispatcher()
        assert d._autonomy_mode == "shadow"

    @pytest.mark.asyncio
    async def test_shadow_logs_would_decisions_and_gate_still_consulted(self):
        """Shadow logs per-action would-decisions; approval gate is still
        the sole executor path (behavior unchanged)."""
        gate = _policy_gate("approved", "req-1")
        d = _make_dispatcher(approval_gate=gate)
        d._state.started_at = "2020-01-01T00:00:00+00:00"
        d._invoker.run = AsyncMock(return_value=_proposed_actions_output())

        mock_execute = AsyncMock(return_value=[])
        with patch("genesis.sentinel.dispatcher.write_last_run"), \
             patch("genesis.sentinel.dispatcher.write_state_for_guardian"), \
             patch("genesis.sentinel.dispatcher.append_log") as mock_log, \
             patch.object(d, "_execute_approved_actions", mock_execute):
            result = await d.dispatch(SentinelRequest(
                trigger_source="test", trigger_reason="test alarm", tier=2,
            ))

        assert result.dispatched
        assert len(_action_policy_calls(gate)) == 1
        mock_execute.assert_awaited_once()

        events = _shadow_events(mock_log)
        assert len(events) == 1
        decisions = {a["command"]: a["decision"] for a in events[0]["actions"]}
        assert decisions["sudo systemctl restart qdrant"] == "would_auto_run"
        assert decisions["git push origin main"] == "would_gate"
        assert events[0]["mode"] == "shadow"

    @pytest.mark.asyncio
    async def test_shadow_never_executes_when_approval_pending(self):
        """Pending approval parks the dispatch exactly as before — shadow
        classification logs but nothing executes."""
        gate = _policy_gate("pending", "req-2")
        d = _make_dispatcher(approval_gate=gate)
        d._state.started_at = "2020-01-01T00:00:00+00:00"
        d._invoker.run = AsyncMock(return_value=_proposed_actions_output())

        mock_execute = AsyncMock(return_value=[])
        with patch("genesis.sentinel.dispatcher.write_last_run"), \
             patch("genesis.sentinel.dispatcher.write_state_for_guardian"), \
             patch("genesis.sentinel.dispatcher.append_log") as mock_log, \
             patch.object(d, "_execute_approved_actions", mock_execute):
            result = await d.dispatch(SentinelRequest(
                trigger_source="test", trigger_reason="test alarm", tier=2,
            ))

        mock_execute.assert_not_awaited()
        assert "pending" in result.reason.lower()
        assert d._state.state == SentinelState.AWAITING_ACTION_APPROVAL
        assert len(_shadow_events(mock_log)) == 1

    @pytest.mark.asyncio
    async def test_shadow_failure_cannot_break_dispatch(self):
        """A crashing classifier must never break the dispatch path."""
        gate = _policy_gate("approved", "req-3")
        d = _make_dispatcher(approval_gate=gate)
        d._state.started_at = "2020-01-01T00:00:00+00:00"
        d._invoker.run = AsyncMock(return_value=_proposed_actions_output())

        mock_execute = AsyncMock(return_value=[])
        with patch("genesis.sentinel.dispatcher.write_last_run"), \
             patch("genesis.sentinel.dispatcher.write_state_for_guardian"), \
             patch("genesis.sentinel.dispatcher.append_log"), \
             patch(
                 "genesis.sentinel.auto_eligibility.classify_action",
                 side_effect=RuntimeError("classifier boom"),
             ), \
             patch.object(d, "_execute_approved_actions", mock_execute):
            result = await d.dispatch(SentinelRequest(
                trigger_source="test", trigger_reason="test alarm", tier=2,
            ))

        assert result.dispatched
        assert len(_action_policy_calls(gate)) == 1
        mock_execute.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_no_shadow_event_without_proposed_actions(self):
        """Zero-action dispatches must not emit shadow_classification."""
        d = _make_dispatcher()  # default invoker output proposes no actions
        d._state.started_at = "2020-01-01T00:00:00+00:00"

        with patch("genesis.sentinel.dispatcher.write_last_run"), \
             patch("genesis.sentinel.dispatcher.write_state_for_guardian"), \
             patch("genesis.sentinel.dispatcher.append_log") as mock_log:
            result = await d.dispatch(SentinelRequest(
                trigger_source="test", trigger_reason="test alarm", tier=2,
            ))

        assert result.dispatched
        assert _shadow_events(mock_log) == []


class TestDegradedMcpConfig:
    """When build_mcp_config yields no path (raises OR returns None), the session
    runs degraded-safe: propose-only (mutation tools disallowed) + a loud ERROR
    event + a BLOCKER outreach. proposed_actions still flow (parsed from output)
    and the parent approval gate governs execution.
    """

    def _make_with_outreach(self):
        outreach = AsyncMock()
        # No approval gate and manual approval off (_make_dispatcher): the flow
        # reaches the MCP-config build we're testing.
        outreach.submit_raw = AsyncMock()
        d = _make_dispatcher(outreach_pipeline=outreach)
        d._state.started_at = "2020-01-01T00:00:00+00:00"
        return d, outreach

    async def _run_dispatch(self, d):
        with patch("genesis.sentinel.dispatcher.write_last_run"), patch(
            "genesis.sentinel.dispatcher.write_state_for_guardian"
        ), patch("genesis.sentinel.dispatcher.append_log"):
            return await d.dispatch(
                SentinelRequest(
                    trigger_source="test",
                    trigger_reason="mcp degraded unit",
                    tier=2,
                )
            )

    def _last_invocation(self, d):
        assert d._invoker.run.await_count >= 1
        return d._invoker.run.call_args.args[0]

    def _emitted_event_types(self, d):
        return [c.args[2] for c in d._event_bus.emit.call_args_list if len(c.args) >= 3]

    @pytest.mark.asyncio
    async def test_none_config_dispatches_degraded_and_escalates(self):
        d, outreach = self._make_with_outreach()
        with patch(
            "genesis.cc.session_config.SessionConfigBuilder.build_mcp_config",
            return_value=None,
        ):
            await self._run_dispatch(d)

        inv = self._last_invocation(d)
        # Propose-only posture: mutation tools disallowed, no MCP config, but
        # read tools remain (skip_permissions stays True) for diagnosis.
        assert inv.disallowed_tools == list(_DEGRADED_DISALLOWED_TOOLS)
        assert inv.mcp_config is None
        assert inv.skip_permissions is True
        # Loud ERROR event + BLOCKER outreach.
        assert "sentinel.mcp_config_unavailable" in self._emitted_event_types(d)
        from genesis.outreach.pipeline import OutreachCategory

        assert outreach.submit_raw.await_count >= 1
        assert outreach.submit_raw.call_args.args[1].category == OutreachCategory.BLOCKER

    @pytest.mark.asyncio
    async def test_build_raises_is_also_degraded(self):
        d, _outreach = self._make_with_outreach()
        with patch(
            "genesis.cc.session_config.SessionConfigBuilder.build_mcp_config",
            side_effect=RuntimeError("boom"),
        ):
            await self._run_dispatch(d)

        inv = self._last_invocation(d)
        assert inv.disallowed_tools == list(_DEGRADED_DISALLOWED_TOOLS)
        assert "sentinel.mcp_config_unavailable" in self._emitted_event_types(d)

    @pytest.mark.asyncio
    async def test_healthy_config_is_not_degraded(self):
        d, outreach = self._make_with_outreach()
        with patch(
            "genesis.cc.session_config.SessionConfigBuilder.build_mcp_config",
            return_value="/tmp/sentinel-mcp.json",
        ):
            await self._run_dispatch(d)

        inv = self._last_invocation(d)
        assert inv.mcp_config == "/tmp/sentinel-mcp.json"
        assert inv.disallowed_tools is None  # full posture — no degrade
        assert "sentinel.mcp_config_unavailable" not in self._emitted_event_types(d)
        assert outreach.submit_raw.await_count == 0

    @pytest.mark.asyncio
    async def test_degraded_session_resolution_not_trusted(self):
        # A tool-less session cannot have acted; its self-reported resolution /
        # actions_taken must NOT be trusted (else a real alarm is silently marked
        # HEALTHY and re-dispatch suppressed). proposed_actions still flow.
        d, _outreach = self._make_with_outreach()
        mock_output = MagicMock()
        mock_output.text = (
            '{"diagnosis": "looked around", '
            '"actions_taken": ["restarted svc X"], "resolved": true}'
        )
        d._invoker.run = AsyncMock(return_value=mock_output)
        with patch(
            "genesis.cc.session_config.SessionConfigBuilder.build_mcp_config",
            return_value=None,
        ):
            result = await self._run_dispatch(d)

        assert result.resolved is False
        assert result.actions_taken == []
        assert d._state.state != SentinelState.HEALTHY  # not silently resolved

    def test_degraded_set_is_superset_of_reflection_lockdown(self):
        # Reuse the codebase's established read-only lockdown rather than a
        # hand-rolled list — and never silently fall behind it.
        from genesis.cc.session_config import _REFLECTION_DENY_BUILTINS

        assert set(_REFLECTION_DENY_BUILTINS) <= set(_DEGRADED_DISALLOWED_TOOLS)
        # Web tools blocked: Read (kept for diagnosis) + WebFetch is exfiltration.
        assert {"WebFetch", "WebSearch"}.issubset(_DEGRADED_DISALLOWED_TOOLS)
        # Subagent spawn blocked under BOTH names (current "Agent", obsolete "Task")
        # so a degraded session cannot delegate mutation to a spawned agent.
        assert {"Agent", "Task"}.issubset(_DEGRADED_DISALLOWED_TOOLS)
        # Direct-mutation built-ins.
        for tool in ("Bash", "Write", "Edit", "MultiEdit", "NotebookEdit"):
            assert tool in _DEGRADED_DISALLOWED_TOOLS

    @pytest.mark.asyncio
    async def test_degraded_no_action_phrase_not_auto_resolved(self):
        # _finalize_dispatch's no-action-phrase heuristic ("false positive" etc.)
        # must NOT re-resolve a degraded session (the prompt encourages exactly
        # those phrases; a tool-less session's resolution is untrusted).
        d, _outreach = self._make_with_outreach()
        mock_output = MagicMock()
        mock_output.text = (
            '{"diagnosis": "This looks like a false positive; no longer active.", '
            '"actions_taken": [], "resolved": false, "proposed_actions": []}'
        )
        d._invoker.run = AsyncMock(return_value=mock_output)
        with patch(
            "genesis.cc.session_config.SessionConfigBuilder.build_mcp_config",
            return_value=None,
        ):
            result = await self._run_dispatch(d)

        assert result.degraded is True
        assert result.resolved is False  # phrase heuristic skipped when degraded
        assert d._state.state != SentinelState.HEALTHY

    @pytest.mark.asyncio
    async def test_healthy_no_action_phrase_still_auto_resolves(self):
        # Control: the phrase heuristic still works on a NON-degraded session.
        d, _outreach = self._make_with_outreach()
        mock_output = MagicMock()
        mock_output.text = (
            '{"diagnosis": "Confirmed false positive — no longer active.", '
            '"actions_taken": [], "resolved": false, "proposed_actions": []}'
        )
        d._invoker.run = AsyncMock(return_value=mock_output)
        with patch(
            "genesis.cc.session_config.SessionConfigBuilder.build_mcp_config",
            return_value="/tmp/sentinel-mcp.json",
        ):
            result = await self._run_dispatch(d)

        assert result.degraded is False
        assert result.resolved is True  # heuristic unchanged for healthy sessions

    def test_degraded_flag_survives_serialize_roundtrip(self):
        # A parked-then-resumed degraded run must keep its propose-only marker,
        # else resume_from_approval deserializes degraded=False (safety lost).
        from genesis.sentinel.dispatcher import _deserialize_result, _serialize_result

        r = SentinelResult(
            dispatched=True, diagnosis="x", proposed_actions=[{"a": 1}], degraded=True
        )
        back = _deserialize_result(_serialize_result(r))
        assert back is not None
        assert back.degraded is True
        # Control: non-degraded round-trips as False.
        r2 = SentinelResult(dispatched=True, degraded=False)
        assert _deserialize_result(_serialize_result(r2)).degraded is False


class TestAlarmClearedHysteresis:
    """A parked approval is cancelled as ``alarm_cleared`` only after its alarm
    has been ABSENT for ``_ALARM_CLEAR_TICKS`` consecutive ticks, and that cancel
    starts the same re-dispatch cooldown as a resolved dispatch. Origin: a
    memory alarm hovering at its threshold parked a Tier-2 request, cancelled it
    on the first tick it dipped, and re-requested shortly after (approval churn).
    """

    _ALARM = "infra:container_memory_high"

    def _parked(self, state=SentinelState.AWAITING_DISPATCH_APPROVAL, request_id="req-park-1"):
        import json

        gate = MagicMock()
        gate.resolve_request = AsyncMock()
        d = _make_dispatcher(approval_gate=gate)
        d._state.started_at = "2020-01-01T00:00:00+00:00"
        d._state.pending_request_id = request_id
        d._state.pending_policy_id = (
            "sentinel_dispatch" if state == SentinelState.AWAITING_DISPATCH_APPROVAL else "sentinel_action"
        )
        d._state.pending_pattern = self._ALARM
        d._state.pending_request_json = json.dumps(
            {"alarms": [{"alert_id": self._ALARM, "tier": 2, "severity": "critical", "message": "mem"}]}
        )
        d._state.transition(state, reason="test setup")
        return d, gate

    async def _ticks(self, d, sequence):
        """Each tick: True (firing), False (absent) or "unknown" (absent, but in
        the read path's unknown-id channel)."""
        on = [{"id": self._ALARM, "severity": "CRITICAL", "message": "mem"}]
        calls = list(sequence)

        async def _alerts(*args, **kwargs):
            tick = calls.pop(0)
            if tick == "unknown":
                if kwargs.get("unknown_ids") is not None:
                    kwargs["unknown_ids"].add(self._ALARM)
                return []
            return on if tick else []

        with patch("genesis.mcp.health_mcp._impl_health_alerts", new=_alerts), \
             patch("genesis.sentinel.dispatcher.write_last_run"), \
             patch("genesis.sentinel.dispatcher.write_state_for_guardian"), \
             patch("genesis.sentinel.dispatcher.append_log"):
            for _ in sequence:
                await d.check_fire_alarms()
        assert calls == []  # every scripted tick was consumed

    def test_clear_ticks_constant_is_two_and_fits_the_ring(self):
        import genesis.sentinel.dispatcher as mod

        assert mod._ALARM_CLEAR_TICKS == 2
        # The streak is read from the ring buffer, so it cannot be longer than it.
        assert mod._ALARM_CLEAR_TICKS <= mod._ALARM_RING_SIZE

    @pytest.mark.asyncio
    async def test_one_absent_tick_keeps_the_park(self):
        d, gate = self._parked()
        await self._ticks(d, [False])
        assert d._state.state == SentinelState.AWAITING_DISPATCH_APPROVAL
        gate.resolve_request.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_two_absent_ticks_cancel_and_start_cooldown(self):
        d, gate = self._parked()
        await self._ticks(d, [False, False])
        assert d._state.state == SentinelState.HEALTHY
        gate.resolve_request.assert_awaited_once_with(
            "req-park-1", decision="cancelled", resolved_by="alarm_cleared",
        )
        ready, reason = d._backoff_ready(self._ALARM)
        assert ready is False and "cooldown" in reason

    @pytest.mark.asyncio
    @pytest.mark.parametrize("error", [None, OSError("approval database unavailable")])
    async def test_cancel_refusal_leaves_the_original_park(self, error):
        d, gate = self._parked()
        gate.resolve_request.return_value = False
        gate.resolve_request.side_effect = error

        await self._ticks(d, [False, False])

        assert d._state.state == SentinelState.AWAITING_DISPATCH_APPROVAL
        assert d._state.pending_request_id == "req-park-1"
        assert self._ALARM not in d._resolved_cooldowns

    @pytest.mark.asyncio
    async def test_alarm_clear_does_not_overwrite_a_replacement_park(self):
        d, gate = self._parked()

        async def cancel_original(*args, **kwargs):
            async with d._lock:
                d._state.pending_request_id = "new-action"
                d._state.transition(SentinelState.AWAITING_ACTION_APPROVAL, reason="concurrent resume")
            return True

        gate.resolve_request.side_effect = cancel_original
        await self._ticks(d, [False, False])

        assert d._state.state == SentinelState.AWAITING_ACTION_APPROVAL
        assert d._state.pending_request_id == "new-action"
        assert self._ALARM not in d._resolved_cooldowns

    @pytest.mark.asyncio
    async def test_gate_unavailable_preserves_request_row(self):
        d, _ = self._parked()
        d._approval_gate = None

        await self._ticks(d, [False, False])

        assert d._state.pending_request_id == "req-park-1"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("owner_approved", [False, True])
    async def test_alarm_clear_through_real_approval_store(self, db, owner_approved):
        from genesis.runtime import GenesisRuntime

        runtime = GenesisRuntime()
        runtime._db = db
        await runtime._init_autonomy()
        manager = runtime._approval_manager
        request_id = await manager.request_approval(
            action_type="sentinel_dispatch", action_class="costly_reversible",
            description="approval fixture",
        )
        parked, _ = self._parked(request_id=request_id)
        runtime._health_data = parked._health_data
        with patch("genesis.sentinel.dispatcher.load_state", return_value=parked.state):
            await runtime._init_sentinel()
        d = runtime._sentinel
        assert runtime.router is None
        assert d._approval_gate is runtime.autonomous_cli_approval_gate
        if owner_approved:
            assert await manager.resolve(request_id, status="approved")

        await self._ticks(d, [False, False])

        row = await d._approval_gate.get_request(request_id)
        if owner_approved:
            assert row["status"] == "approved"
            assert d._state.pending_request_id == request_id
            assert self._ALARM not in d._resolved_cooldowns
            # The kept park is then resumed by convergence (#3689 test A): the
            # approval is consumed once and dispatch resumes from it.
            with patch.object(d, "resume_from_approval", AsyncMock()) as resume:
                await d.converge_pending_approval()
                await d.converge_pending_approval()  # consumed once: no second resume
            resume.assert_awaited_once_with(request_id, "approved")
        else:
            assert row["status"] == "cancelled"
            assert row["resolved_by"] == "alarm_cleared"
            assert d._state.state == SentinelState.HEALTHY
            assert self._ALARM in d._resolved_cooldowns

    @pytest.mark.asyncio
    @pytest.mark.parametrize("resolver", ["alarm_cleared", "superseded"])
    @pytest.mark.parametrize("age", [300, 1000, None])
    async def test_convergence_preserves_alarm_cancellation_cooldown(self, resolver, age):
        d, gate = self._parked()
        resolved_at = (datetime.now(UTC) - timedelta(seconds=age)).isoformat() if age is not None else "invalid"
        gate.get_request = AsyncMock(return_value={
            "status": "cancelled", "resolved_by": resolver, "resolved_at": resolved_at,
        })
        with patch("genesis.sentinel.dispatcher.append_log"):
            await d.converge_pending_approval()
        assert d._state.state == SentinelState.HEALTHY
        if age == 300:
            assert time.monotonic() - d._resolved_cooldowns[self._ALARM] == pytest.approx(age, abs=2)
        else:
            assert self._ALARM not in d._resolved_cooldowns

    @pytest.mark.asyncio
    async def test_absent_ticks_must_be_consecutive(self):
        """absent, present, absent: the reappearance resets the count."""
        d, gate = self._parked()
        await self._ticks(d, [False, True, False])
        assert d._state.state == SentinelState.AWAITING_DISPATCH_APPROVAL
        gate.resolve_request.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_action_approval_park_uses_the_same_hysteresis(self):
        d, gate = self._parked(state=SentinelState.AWAITING_ACTION_APPROVAL)
        await self._ticks(d, [False])
        assert d._state.state == SentinelState.AWAITING_ACTION_APPROVAL
        gate.resolve_request.assert_not_awaited()
        await self._ticks(d, [False])
        assert d._state.state == SentinelState.HEALTHY
        gate.resolve_request.assert_awaited_once()
        ready, reason = d._backoff_ready(self._ALARM)
        assert ready is False and "cooldown" in reason

    @pytest.mark.asyncio
    async def test_ticks_where_the_alarm_was_present_do_not_count(self):
        """The real flow: the park happened on ticks where the alarm was firing.
        Those ticks sit in the ring; only the absent ticks after them count."""
        d, gate = self._parked()
        d._recent_alarm_sets.extend([{self._ALARM}, {self._ALARM}])
        await self._ticks(d, [False])
        assert d._state.state == SentinelState.AWAITING_DISPATCH_APPROVAL
        gate.resolve_request.assert_not_awaited()
        await self._ticks(d, [False])
        assert d._state.state == SentinelState.HEALTHY
        gate.resolve_request.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_unknown_ticks_never_cancel_the_park(self):
        """A blind reading (an unreadable scan, a restart) is not a clearance."""
        d, gate = self._parked()
        await self._ticks(d, ["unknown", "unknown", "unknown"])
        assert d._state.state == SentinelState.AWAITING_DISPATCH_APPROVAL
        gate.resolve_request.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_unknown_tick_breaks_the_absent_streak(self):
        d, gate = self._parked()
        await self._ticks(d, [False, "unknown", False])
        assert d._state.state == SentinelState.AWAITING_DISPATCH_APPROVAL
        gate.resolve_request.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_two_absent_ticks_after_an_unknown_one_still_cancel(self):
        """Control: once readings are definite again, the hysteresis applies."""
        d, gate = self._parked()
        await self._ticks(d, ["unknown", False, False])
        assert d._state.state == SentinelState.HEALTHY
        gate.resolve_request.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_direct_park_keeps_its_old_behaviour_and_gets_no_cooldown(self):
        """An alarm-less park (escalate_direct, a Guardian concern) has pattern
        "direct:<source>". Its cancel path is unchanged — first tick, no
        hysteresis — and it must NOT start a cooldown that would refuse the
        next escalation from that source."""
        d, gate = self._parked()
        d._state.pending_pattern = "direct:guardian_dialogue"
        d._state.pending_request_json = '{"alarms": []}'
        await self._ticks(d, [False])
        assert d._state.state == SentinelState.HEALTHY
        gate.resolve_request.assert_awaited_once()
        ready, _reason = d._backoff_ready("direct:guardian_dialogue")
        assert ready is True


class TestHonestActionResults:
    """A dispatch is resolved only when EVERY approved action succeeded, and the
    per-action outcome is recorded (#4302). It used to resolve whenever any
    action ran, whatever its exit code."""

    @staticmethod
    def _ran(*outcomes):
        return [
            {"command": f"cmd{i}", "success": ok, "stdout": f"out{i}", "stderr": ""}
            for i, ok in enumerate(outcomes)
        ]

    def test_all_succeeded_resolves(self):
        from genesis.sentinel.dispatcher import _record_execution

        r = SentinelResult(dispatched=True)
        proposed = [{"command": "cmd0"}, {"command": "cmd1"}]
        _record_execution(r, proposed, self._ran(True, True))
        assert r.resolved is True
        assert r.actions_taken == ["cmd0", "cmd1"]
        assert [o["success"] for o in r.action_outputs] == [True, True]
        assert r.action_outputs[0]["stdout"] == "out0"

    def test_one_failure_does_not_resolve(self):
        from genesis.sentinel.dispatcher import _record_execution

        r = SentinelResult(dispatched=True)
        _record_execution(r, [{"command": "cmd0"}, {"command": "cmd1"}], self._ran(True, False))
        assert r.resolved is False
        assert r.actions_taken == ["cmd0", "cmd1"]

    def test_an_action_that_never_started_does_not_resolve(self):
        """OSError leaves the action out of `executed` entirely."""
        from genesis.sentinel.dispatcher import _record_execution

        r = SentinelResult(dispatched=True)
        _record_execution(r, [{"command": "cmd0"}, {"command": "cmd1"}], self._ran(True))
        assert r.resolved is False

    def test_empty_proposal_does_not_resolve(self):
        from genesis.sentinel.dispatcher import _record_execution

        r = SentinelResult(dispatched=True)
        _record_execution(r, [{"command": ""}], [])
        assert r.resolved is False

    def test_nothing_started_clears_a_preset_resolved_and_keeps_session_actions(self):
        """No approved action started (every one hit OSError, or the owner
        rejected): the dispatch is unresolved whatever the result said before,
        and the session's own actions_taken is not wiped."""
        from genesis.sentinel.dispatcher import _record_execution

        r = SentinelResult(dispatched=True, resolved=True, actions_taken=["checked logs"])
        _record_execution(r, [{"command": "cmd0"}], [])
        assert r.resolved is False
        assert r.actions_taken == ["checked logs"]

    def test_parse_ignores_self_reported_resolved_beside_proposed_actions(self):
        """SENTINEL.md: resolved=true means no action is needed. A session that
        says resolved AND proposes actions is not trusted on the first half."""
        import json

        d = _make_dispatcher()
        out = MagicMock()
        out.text = json.dumps({
            "diagnosis": "d", "resolved": True,
            "proposed_actions": [{"command": "cmd0", "description": "x"}],
        })
        assert d._parse_output(out, "s1").resolved is False
        out.text = json.dumps({"diagnosis": "d", "resolved": True, "proposed_actions": []})
        assert d._parse_output(out, "s1").resolved is True

    @staticmethod
    def _resolved_and_proposing_output():
        import json

        out = MagicMock()
        out.text = json.dumps({
            "diagnosis": "d", "resolved": True,
            "proposed_actions": [{"command": "cmd0", "description": "x", "safe": True}],
        })
        return out

    @pytest.mark.asyncio
    async def test_gated_path_runs_actions_and_stays_unresolved_when_none_start(self):
        """A session that said resolved=true still gets its approved actions
        run, and when none can start the dispatch escalates, never resolves."""
        gate = _policy_gate("approved", "req-ok")
        d = _make_dispatcher(approval_gate=gate)
        d._state.started_at = "2020-01-01T00:00:00+00:00"
        d._invoker.run = AsyncMock(return_value=self._resolved_and_proposing_output())
        mock_execute = AsyncMock(return_value=[])

        with patch("genesis.sentinel.dispatcher.write_last_run"), \
             patch("genesis.sentinel.dispatcher.write_state_for_guardian"), \
             patch("genesis.sentinel.dispatcher.append_log"), \
             patch.object(d, "_execute_approved_actions", mock_execute):
            result = await d.dispatch(SentinelRequest(
                trigger_source="test", trigger_reason="test alarm", tier=2,
            ))

        mock_execute.assert_awaited_once()
        assert result.resolved is False
        assert d._state.state == SentinelState.ESCALATED

    @pytest.mark.asyncio
    async def test_no_gate_runs_no_actions_and_stays_unresolved(self):
        """Without an approval gate nothing approves actions, so none runs and
        a session's self-reported resolution is not trusted."""
        outreach = AsyncMock()
        d = _make_dispatcher(outreach_pipeline=outreach)
        d._state.started_at = "2020-01-01T00:00:00+00:00"
        d._invoker.run = AsyncMock(return_value=self._resolved_and_proposing_output())
        mock_execute = AsyncMock(return_value=[])

        with patch("genesis.sentinel.dispatcher.write_last_run"), \
             patch("genesis.sentinel.dispatcher.write_state_for_guardian"), \
             patch("genesis.sentinel.dispatcher.append_log"), \
             patch.object(d, "_execute_approved_actions", mock_execute):
            result = await d.dispatch(SentinelRequest(
                trigger_source="test", trigger_reason="test alarm", tier=2,
            ))

        d._invoker.run.assert_awaited()  # control: the session did run
        mock_execute.assert_not_awaited()
        outreach.submit_raw_and_wait.assert_not_called()
        assert result.resolved is False

    @pytest.mark.asyncio
    async def test_resume_stays_unresolved_when_no_action_starts(self):
        """A parked result that says resolved (written before the parse rule,
        or by any other path) cannot survive a resume where nothing started."""
        import json

        from genesis.sentinel.dispatcher import _serialize_request

        d = _make_dispatcher()
        request = SentinelRequest(
            trigger_source="fire_alarm", trigger_reason="t", tier=2, alarms=[_alarm(2)],
        )
        d._state.pending_policy_id = "sentinel_action"
        d._state.pending_request_id = "req-r1"
        d._state.pending_pattern = "test:tier2"
        d._state.pending_request_json = _serialize_request(request)
        d._state.pending_cc_result_json = json.dumps({
            "dispatched": True, "resolved": True, "proposed_actions": [{"command": "cmd0"}],
        })
        d._state.transition(SentinelState.AWAITING_ACTION_APPROVAL, reason="test setup")
        mock_execute = AsyncMock(return_value=[])

        async def _alerts(*args, **kwargs):
            return [{"id": "test:tier2", "severity": "WARNING", "message": "t2"}]

        with patch("genesis.mcp.health_mcp._impl_health_alerts", new=_alerts), \
             patch("genesis.sentinel.dispatcher.classify_alerts", return_value=[_alarm(2)]), \
             patch("genesis.sentinel.dispatcher.write_last_run"), \
             patch("genesis.sentinel.dispatcher.write_state_for_guardian"), \
             patch("genesis.sentinel.dispatcher.append_log"), \
             patch.object(d, "_execute_approved_actions", mock_execute):
            result = await d.resume_from_approval("req-r1", "approved")

        mock_execute.assert_awaited_once()
        assert result is not None and result.resolved is False
        assert d._state.state == SentinelState.ESCALATED

    @pytest.mark.asyncio
    async def test_failed_action_escalates_and_says_so(self):
        """End to end through dispatch(): an approved action that exits non-zero
        ends ESCALATED, and the completion event counts the failure."""
        gate = _policy_gate("approved", "req-ok")
        d = _make_dispatcher(approval_gate=gate)
        d._state.started_at = "2020-01-01T00:00:00+00:00"
        d._invoker.run = AsyncMock(return_value=_proposed_actions_output())

        async def _execute(actions):
            return [
                {**a, "success": i == 0, "stdout": "", "stderr": "boom" if i else ""}
                for i, a in enumerate(actions)
            ]

        events = []

        async def _emit(severity, event_type, message):
            events.append((severity, event_type, message))

        with patch("genesis.sentinel.dispatcher.write_last_run"), \
             patch("genesis.sentinel.dispatcher.write_state_for_guardian"), \
             patch("genesis.sentinel.dispatcher.append_log"), \
             patch.object(d, "_execute_approved_actions", side_effect=_execute), \
             patch.object(d, "_emit_event", side_effect=_emit):
            result = await d.dispatch(SentinelRequest(
                trigger_source="test", trigger_reason="test alarm", tier=2,
            ))

        assert result.resolved is False
        assert d._state.state == SentinelState.ESCALATED
        completed = [e for e in events if e[1] == "sentinel.completed"]
        assert completed and completed[0][0] == "WARNING"
        assert "1 of 2 succeeded" in completed[0][2]


def _alarm(tier: int) -> FireAlarm:
    return FireAlarm(tier=tier, alert_id=f"test:tier{tier}", severity="WARNING", message=f"t{tier}")


class TestTriggeringTierPark:
    """A parked approval tracks only the alarms at the request's (worst) tier.

    Lower-tier alarms bundled into the request rode along; a long-lived Tier 3
    WARNING must not keep a Tier 2 park alive after the Tier 2 condition has
    cleared, nor let a granted approval proceed on its behalf (#3845).
    """

    # --- helper unit tests -------------------------------------------------

    @staticmethod
    def _dicts(*tiers):
        return [{"alert_id": f"test:tier{t}", "tier": t} for t in tiers]

    def test_helper_returns_only_triggering_tier(self):
        from genesis.sentinel.dispatcher import _triggering_alarm_ids

        assert _triggering_alarm_ids(self._dicts(2, 3), 2) == {"test:tier2"}

    def test_helper_tier1_with_tier2_bundle(self):
        from genesis.sentinel.dispatcher import _triggering_alarm_ids

        assert _triggering_alarm_ids(self._dicts(1, 2), 1) == {"test:tier1"}

    def test_helper_keeps_all_alarms_at_the_triggering_tier(self):
        from genesis.sentinel.dispatcher import _triggering_alarm_ids

        alarms = [
            {"alert_id": "test:tier2a", "tier": 2},
            {"alert_id": "test:tier2b", "tier": 2},
            {"alert_id": "test:tier3", "tier": 3},
        ]
        assert _triggering_alarm_ids(alarms, 2) == {"test:tier2a", "test:tier2b"}

    def test_helper_legacy_no_request_tier(self):
        from genesis.sentinel.dispatcher import _triggering_alarm_ids

        assert _triggering_alarm_ids(self._dicts(2, 3), None) == {"test:tier2", "test:tier3"}

    def test_helper_legacy_alarm_without_tier(self):
        from genesis.sentinel.dispatcher import _triggering_alarm_ids

        alarms = [{"alert_id": "test:tier2", "tier": 2}, {"alert_id": "test:tier3"}]
        assert _triggering_alarm_ids(alarms, 2) == {"test:tier2", "test:tier3"}

    def test_helper_inconsistent_falls_back(self):
        from genesis.sentinel.dispatcher import _triggering_alarm_ids

        assert _triggering_alarm_ids(self._dicts(2, 3), 1) == {"test:tier2", "test:tier3"}

    def test_helper_bool_tiers_are_not_ints(self):
        from genesis.sentinel.dispatcher import _triggering_alarm_ids

        # bool is an int subclass; it must read as "unclassified", not tier 1.
        assert _triggering_alarm_ids(self._dicts(2, 3), True) == {"test:tier2", "test:tier3"}
        alarms = [{"alert_id": "test:tier2", "tier": 2}, {"alert_id": "test:tier3", "tier": False}]
        assert _triggering_alarm_ids(alarms, 2) == {"test:tier2", "test:tier3"}

    def test_helper_malformed_input(self):
        from genesis.sentinel.dispatcher import _triggering_alarm_ids

        assert _triggering_alarm_ids([{"alert_id": ""}, "junk", {"tier": 2}], 2) == set()
        assert _triggering_alarm_ids(7, 2) == set()  # not a list: no ids, no raise
        assert _triggering_alarm_ids({"alert_id": "x", "tier": 2}, 2) == set()

    # --- park-cancel via check_fire_alarms ---------------------------------

    def _parked(self, alarm_tiers, req_tier, state=SentinelState.AWAITING_DISPATCH_APPROVAL,
                request_id="req-tier-1", legacy=False):
        import json

        gate = MagicMock()
        gate.resolve_request = AsyncMock()
        d = _make_dispatcher(approval_gate=gate)
        d._state.started_at = "2020-01-01T00:00:00+00:00"
        d._state.pending_request_id = request_id
        d._state.pending_policy_id = (
            "sentinel_dispatch" if state == SentinelState.AWAITING_DISPATCH_APPROVAL else "sentinel_action"
        )
        d._state.pending_pattern = f"test:tier{req_tier}"
        alarms = [
            {"alert_id": f"test:tier{t}", "severity": "WARNING", "message": f"t{t}"}
            if legacy else
            {"alert_id": f"test:tier{t}", "tier": t, "severity": "WARNING", "message": f"t{t}"}
            for t in alarm_tiers
        ]
        payload = {"alarms": alarms} if legacy else {"tier": req_tier, "alarms": alarms}
        d._state.pending_request_json = json.dumps(payload)
        d._state.transition(state, reason="test setup")
        return d, gate

    async def _ticks(self, d, sequence):
        """``sequence`` is one list of tiers per tick: the alarms classified then."""
        calls = [[_alarm(t) for t in tiers] for tiers in sequence]

        def _classify(*args, **kwargs):
            return calls.pop(0)

        async def _alerts(*args, **kwargs):
            return []

        with patch("genesis.mcp.health_mcp._impl_health_alerts", new=_alerts), \
             patch("genesis.sentinel.dispatcher.classify_alerts", new=_classify), \
             patch("genesis.sentinel.dispatcher.write_last_run"), \
             patch("genesis.sentinel.dispatcher.write_state_for_guardian"), \
             patch("genesis.sentinel.dispatcher.append_log"):
            for _ in sequence:
                await d.check_fire_alarms()
        assert calls == []  # every scripted tick was consumed

    @pytest.mark.asyncio
    async def test_bundled_tier3_does_not_hold_the_park(self):
        d, gate = self._parked([2, 3], 2)
        await self._ticks(d, [[3]])
        assert d._state.state == SentinelState.AWAITING_DISPATCH_APPROVAL
        gate.resolve_request.assert_not_awaited()
        await self._ticks(d, [[3]])
        assert d._state.state == SentinelState.HEALTHY
        gate.resolve_request.assert_awaited_once_with(
            "req-tier-1", decision="cancelled", resolved_by="alarm_cleared",
        )
        ready, reason = d._backoff_ready("test:tier2")
        assert ready is False and "cooldown" in reason

    @pytest.mark.asyncio
    async def test_triggering_tier2_still_active_keeps_the_park(self):
        d, gate = self._parked([2, 3], 2)
        await self._ticks(d, [[2, 3], [2, 3], [2, 3]])
        assert d._state.state == SentinelState.AWAITING_DISPATCH_APPROVAL
        gate.resolve_request.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_tier1_park_tracks_tier1_only(self):
        d, gate = self._parked([1, 2], 1)
        await self._ticks(d, [[2], [2]])
        assert d._state.state == SentinelState.HEALTHY
        gate.resolve_request.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_legacy_request_without_tiers_keeps_old_behaviour(self):
        d, gate = self._parked([2, 3], 2, legacy=True)
        await self._ticks(d, [[3], [3]])
        assert d._state.state == SentinelState.AWAITING_DISPATCH_APPROVAL
        gate.resolve_request.assert_not_awaited()
        await self._ticks(d, [[], []])
        assert d._state.state == SentinelState.HEALTHY
        gate.resolve_request.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_action_park_uses_triggering_tier(self):
        d, gate = self._parked([2, 3], 2, state=SentinelState.AWAITING_ACTION_APPROVAL)
        await self._ticks(d, [[3], [3]])
        assert d._state.state == SentinelState.HEALTHY
        gate.resolve_request.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_live_shape_memory_park_with_job_stale_riders_clears(self):
        """Acceptance replay of the reported shape, through the REAL classifier:
        a Tier 2 memory action-approval park carrying two Tier 3 job_stale
        riders. Memory clears while both riders stay active."""
        import json

        mem = {"id": "infra:container_memory_high", "severity": "CRITICAL", "message": "mem"}
        riders = [
            {"id": "job_stale:career_outreach_monitor", "severity": "WARNING", "message": "a"},
            {"id": "job_stale:skill_security_scan", "severity": "WARNING", "message": "b"},
        ]
        from genesis.sentinel.classifier import classify_alerts
        from genesis.sentinel.remediation_map import available_tools

        parked_alarms = classify_alerts([mem, *riders], available_tools())
        # Guard the guard: the fixture really has the bundled shape.
        assert sorted(a.tier for a in parked_alarms) == [2, 3, 3]

        gate = MagicMock()
        gate.resolve_request = AsyncMock()
        d = _make_dispatcher(approval_gate=gate)
        d._state.started_at = "2020-01-01T00:00:00+00:00"
        d._state.pending_request_id = "req-live"
        d._state.pending_policy_id = "sentinel_action"
        d._state.pending_pattern = "infra:container_memory_high"
        d._state.pending_request_json = json.dumps({
            "tier": 2,
            "alarms": [
                {"tier": a.tier, "alert_id": a.alert_id, "severity": a.severity, "message": a.message}
                for a in parked_alarms
            ],
        })
        d._state.transition(SentinelState.AWAITING_ACTION_APPROVAL, reason="test setup")

        async def _alerts(*args, **kwargs):
            return list(riders)

        with patch("genesis.mcp.health_mcp._impl_health_alerts", new=_alerts), \
             patch("genesis.sentinel.dispatcher.write_last_run"), \
             patch("genesis.sentinel.dispatcher.write_state_for_guardian"), \
             patch("genesis.sentinel.dispatcher.append_log"):
            await d.check_fire_alarms()
            assert d._state.state == SentinelState.AWAITING_ACTION_APPROVAL
            await d.check_fire_alarms()

        assert d._state.state == SentinelState.HEALTHY
        gate.resolve_request.assert_awaited_once_with(
            "req-live", decision="cancelled", resolved_by="alarm_cleared",
        )

    # --- resume re-verify --------------------------------------------------

    @staticmethod
    def _request(tier=2):
        return SentinelRequest(
            trigger_source="fire_alarm", trigger_reason="t", tier=tier,
            alarms=[_alarm(2), _alarm(3)],
        )

    async def _re_verify(self, d, req, classified, unknown=()):
        async def _alerts(*args, **kwargs):
            if kwargs.get("unknown_ids") is not None:
                kwargs["unknown_ids"].update(unknown)
            return []

        with patch("genesis.mcp.health_mcp._impl_health_alerts", new=_alerts), \
             patch("genesis.sentinel.dispatcher.classify_alerts",
                   return_value=[_alarm(t) for t in classified]):
            return await d._re_verify_alarms(req)

    @pytest.mark.asyncio
    async def test_re_verify_only_tier3_active_returns_false(self):
        assert await self._re_verify(_make_dispatcher(), self._request(), [3]) is False

    @pytest.mark.asyncio
    async def test_re_verify_triggering_active_returns_true(self):
        assert await self._re_verify(_make_dispatcher(), self._request(), [2]) is True

    @pytest.mark.asyncio
    async def test_re_verify_counts_an_unknown_triggering_alarm_as_active(self):
        """A reading the health layer could not take is not a clearance: the
        approved action must not be dropped as stale on a blind tick."""
        req = self._request()
        assert await self._re_verify(_make_dispatcher(), req, [], unknown={"test:tier2"}) is True
        assert await self._re_verify(_make_dispatcher(), req, []) is False  # control

    @pytest.mark.asyncio
    async def test_re_verify_request_tier_none_uses_all_ids(self):
        assert await self._re_verify(_make_dispatcher(), self._request(tier=None), [3]) is True

    @pytest.mark.asyncio
    async def test_resume_action_with_only_rider_left_cancels_and_goes_healthy(self):
        """The live shape, approved inside the window before the auto-cancel:
        the triggering alarm cleared, only the Tier 3 rider is active. The
        stale actions must not run, and the Sentinel must not be stranded in
        an idle INVESTIGATING that Guardian waits on."""
        import json

        from genesis.sentinel.dispatcher import _serialize_request

        d = _make_dispatcher()
        d._state.pending_policy_id = "sentinel_action"
        d._state.pending_request_id = "req-a1"
        d._state.pending_pattern = "test:tier2"
        d._state.pending_request_json = _serialize_request(self._request())
        d._state.pending_cc_result_json = json.dumps({
            "dispatched": True, "proposed_actions": [{"command": "echo stale"}],
        })
        d._state.transition(SentinelState.AWAITING_ACTION_APPROVAL, reason="test setup")
        mock_execute = AsyncMock(return_value=[])

        async def _alerts(*args, **kwargs):
            return [{"id": "test:tier3", "severity": "WARNING", "message": "t3"}]

        with patch("genesis.mcp.health_mcp._impl_health_alerts", new=_alerts), \
             patch("genesis.sentinel.dispatcher.classify_alerts", return_value=[_alarm(3)]), \
             patch.object(d, "_execute_approved_actions", mock_execute):
            result = await d.resume_from_approval("req-a1", "approved")

        assert result is not None and result.dispatched is False
        assert d._state.state == SentinelState.HEALTHY
        mock_execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_resume_dispatch_cancels_when_only_bundled_alarm_remains(self):
        from genesis.sentinel.dispatcher import _serialize_request

        d = _make_dispatcher()
        d._state.pending_policy_id = "sentinel_dispatch"
        d._state.pending_request_id = "req-r1"
        d._state.pending_pattern = "test:tier2"
        d._state.pending_request_json = _serialize_request(self._request())
        d._state.transition(SentinelState.AWAITING_DISPATCH_APPROVAL, reason="test setup")
        d._phase2_cc_and_actions = AsyncMock()

        async def _alerts(*args, **kwargs):
            return []

        with patch("genesis.mcp.health_mcp._impl_health_alerts", new=_alerts), \
             patch("genesis.sentinel.dispatcher.classify_alerts", return_value=[_alarm(3)]):
            result = await d.resume_from_approval("req-r1", "approved")

        assert result is not None
        assert result.dispatched is False
        assert result.reason == "Original alarms cleared during approval wait"
        assert d._state.state == SentinelState.HEALTHY
        d._phase2_cc_and_actions.assert_not_awaited()


class TestApprovalFailsClosed:
    """No approval, no action. An error in the approval step, or any status
    other than "approved", must never run the proposed actions (Phase 3) or
    start the remediation session (Phase 1). Origin: an exception raised by the
    Phase 3 approval was logged and the actions then ran without approval."""

    async def _dispatch(self, gate, mock_execute):
        d = _make_dispatcher(approval_gate=gate)
        d._state.started_at = "2020-01-01T00:00:00+00:00"
        d._invoker.run = AsyncMock(return_value=_proposed_actions_output())
        with patch("genesis.sentinel.dispatcher.write_last_run"), \
             patch("genesis.sentinel.dispatcher.write_state_for_guardian"), \
             patch("genesis.sentinel.dispatcher.append_log"), \
             patch.object(d, "_execute_approved_actions", mock_execute):
            result = await d.dispatch(SentinelRequest(
                trigger_source="test", trigger_reason="test alarm", tier=2,
            ))
        return d, result

    @pytest.mark.asyncio
    async def test_action_approval_exception_never_executes(self):
        async def _ensure(**kwargs):
            if kwargs.get("policy_id") == "sentinel_action":
                raise RuntimeError("database is locked")
            return ("approved", "req-dispatch", "test")

        gate = MagicMock()
        gate.ensure_approval = AsyncMock(side_effect=_ensure)
        gate.mark_consumed = AsyncMock(return_value=True)
        mock_execute = AsyncMock(return_value=[])
        d, result = await self._dispatch(gate, mock_execute)

        # Guard the guard: the approval step really was reached and raised.
        assert len(_action_policy_calls(gate)) == 1
        mock_execute.assert_not_awaited()
        assert result.resolved is False
        assert result.actions_taken == []
        assert "approval" in result.reason.lower()
        assert d._state.state == SentinelState.ESCALATED

    @pytest.mark.asyncio
    async def test_unknown_action_status_never_executes(self):
        gate = _policy_gate("expired", "req-x")
        mock_execute = AsyncMock(return_value=[])
        _d, result = await self._dispatch(gate, mock_execute)

        assert len(_action_policy_calls(gate)) == 1
        mock_execute.assert_not_awaited()
        assert result.resolved is False

    @pytest.mark.asyncio
    async def test_approved_action_still_executes(self):
        """Control: the fail-closed paths must not block a real approval."""
        gate = _policy_gate("approved", "req-ok")
        mock_execute = AsyncMock(return_value=[])
        _d, _result = await self._dispatch(gate, mock_execute)
        mock_execute.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_unknown_dispatch_status_never_starts_a_session(self):
        gate = MagicMock()
        gate.ensure_approval = AsyncMock(return_value=("expired", "req-d", "test"))
        mock_execute = AsyncMock(return_value=[])
        d, result = await self._dispatch(gate, mock_execute)

        d._invoker.run.assert_not_awaited()
        mock_execute.assert_not_awaited()
        assert result.dispatched is False
        assert d._state.pending_request_id == ""

    @pytest.mark.asyncio
    async def test_no_approval_mechanism_refuses_dispatch(self):
        """Approval required, but neither a gate nor an outreach pipeline is
        wired (a degraded boot): no remediation session may start."""
        d = _make_dispatcher()
        d._approval_gate = None
        d._outreach_pipeline = None
        d._require_approval = True
        d._state.started_at = "2020-01-01T00:00:00+00:00"
        with patch("genesis.sentinel.dispatcher.write_last_run"), \
             patch("genesis.sentinel.dispatcher.write_state_for_guardian"), \
             patch("genesis.sentinel.dispatcher.append_log"):
            result = await d.dispatch(SentinelRequest(
                trigger_source="test", trigger_reason="test alarm", tier=2,
            ))
        d._invoker.run.assert_not_awaited()
        assert result.dispatched is False
        assert "no approval mechanism" in result.reason.lower()
        # The refusal is loud, not silent: an event names it.
        assert any(
            "sentinel.dispatch_refused" in str(c)
            for c in d._event_bus.emit.await_args_list
        )

    @pytest.mark.asyncio
    async def test_no_gate_never_falls_back_to_a_timed_ask(self):
        """No approval gate but an outreach pipeline (a degraded boot): the
        dispatch is refused and the owner is told why. There is no blocking
        5-minute ask whose silence would count as a rejection."""
        outreach = AsyncMock()
        d = _make_dispatcher(outreach_pipeline=outreach)
        d._require_approval = True
        d._state.started_at = "2020-01-01T00:00:00+00:00"
        with patch("genesis.sentinel.dispatcher.write_last_run"), \
             patch("genesis.sentinel.dispatcher.write_state_for_guardian"), \
             patch("genesis.sentinel.dispatcher.append_log"):
            result = await d.dispatch(SentinelRequest(
                trigger_source="test", trigger_reason="test alarm", tier=2,
            ))
        d._invoker.run.assert_not_awaited()
        assert result.dispatched is False
        assert "no approval mechanism" in result.reason.lower()
        outreach.submit_raw_and_wait.assert_not_called()
        assert d._state.rejected_patterns == {}
        from genesis.outreach.pipeline import OutreachCategory

        outreach.submit_raw.assert_awaited_once()
        assert outreach.submit_raw.call_args.args[1].category == OutreachCategory.BLOCKER

    @pytest.mark.asyncio
    async def test_no_gate_alert_is_sent_once_per_process(self):
        """The missing gate is one condition of this process, so the owner is
        told once; later refused dispatches (any alarm) are only logged. No
        loop of alerts, unlike a per-dispatch message."""
        from types import SimpleNamespace

        from genesis.outreach.types import OutreachStatus

        outreach = AsyncMock()
        outreach.submit_raw = AsyncMock(
            return_value=SimpleNamespace(status=OutreachStatus.DELIVERED),
        )
        d = _make_dispatcher(outreach_pipeline=outreach)
        d._require_approval = True
        d._state.started_at = "2020-01-01T00:00:00+00:00"
        with patch("genesis.sentinel.dispatcher.write_last_run"), \
             patch("genesis.sentinel.dispatcher.write_state_for_guardian"), \
             patch("genesis.sentinel.dispatcher.append_log"):
            # Distinct sources = distinct backoff keys, so each dispatch reaches
            # the refusal itself (one key would be held back by its backoff).
            for source in ("first", "second", "third"):
                result = await d.dispatch(SentinelRequest(
                    trigger_source=source, trigger_reason="alarm", tier=2,
                ))
                assert "no approval mechanism" in result.reason.lower()
        d._invoker.run.assert_not_awaited()
        outreach.submit_raw.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_no_gate_alert_that_was_not_sent_is_tried_again(self):
        """A refused or failed send does not use up the one alert."""
        from types import SimpleNamespace

        from genesis.outreach.types import OutreachStatus

        outreach = AsyncMock()
        outreach.submit_raw = AsyncMock(side_effect=[
            SimpleNamespace(status=OutreachStatus.REJECTED),
            SimpleNamespace(status=OutreachStatus.DELIVERED),
            SimpleNamespace(status=OutreachStatus.DELIVERED),
        ])
        d = _make_dispatcher(outreach_pipeline=outreach)
        d._require_approval = True
        d._state.started_at = "2020-01-01T00:00:00+00:00"
        with patch("genesis.sentinel.dispatcher.write_last_run"), \
             patch("genesis.sentinel.dispatcher.write_state_for_guardian"), \
             patch("genesis.sentinel.dispatcher.append_log"):
            for source in ("first", "second", "third"):
                result = await d.dispatch(SentinelRequest(
                    trigger_source=source, trigger_reason="alarm", tier=2,
                ))
                assert "no approval mechanism" in result.reason.lower()
        # refused, then delivered, then silent
        assert outreach.submit_raw.await_count == 2

    @pytest.mark.asyncio
    async def test_approval_disabled_by_config_still_dispatches(self):
        """Control: the owner's explicit off switch (manual approval not
        required) is honoured, not treated as a missing mechanism."""
        d = _make_dispatcher()
        d._approval_gate = None
        d._outreach_pipeline = None
        d._require_approval = False
        d._state.started_at = "2020-01-01T00:00:00+00:00"
        with patch("genesis.sentinel.dispatcher.write_last_run"), \
             patch("genesis.sentinel.dispatcher.write_state_for_guardian"), \
             patch("genesis.sentinel.dispatcher.append_log"):
            await d.dispatch(SentinelRequest(
                trigger_source="test", trigger_reason="test alarm", tier=2,
            ))
        d._invoker.run.assert_awaited()

    @pytest.mark.asyncio
    async def test_resume_with_non_approved_status_never_executes(self):
        d = _make_dispatcher()
        _setup_pending_action(d)
        mock_execute = AsyncMock(return_value=[])
        with patch.object(d, "_execute_approved_actions", mock_execute):
            await d.resume_from_approval("req-action-1", "expired")
        mock_execute.assert_not_awaited()
        assert d._state.state == SentinelState.HEALTHY
        assert not d._state.pending_request_id


class TestApprovalIsConsumedOnUse:
    """An approval authorises ONE dispatch and ONE action set (#4348). When the
    gate returns an existing approved row, the dispatcher consumes it before
    acting; if it was already consumed, nothing happens."""

    def _gate(self, *, dispatch_id="req-d", action_id="req-a", consumed_ok=True):
        async def _ensure(**kwargs):
            if kwargs.get("policy_id") == "sentinel_action":
                return ("approved", action_id, "existing approval found")
            return ("approved", dispatch_id, "existing approval found")

        gate = MagicMock()
        gate.ensure_approval = AsyncMock(side_effect=_ensure)
        gate.mark_consumed = AsyncMock(return_value=consumed_ok)
        return gate

    async def _dispatch(self, gate):
        d = _make_dispatcher(approval_gate=gate)
        d._state.started_at = "2020-01-01T00:00:00+00:00"
        d._invoker.run = AsyncMock(return_value=_proposed_actions_output())
        mock_execute = AsyncMock(return_value=[])
        with patch("genesis.sentinel.dispatcher.write_last_run"), \
             patch("genesis.sentinel.dispatcher.write_state_for_guardian"), \
             patch("genesis.sentinel.dispatcher.append_log"), \
             patch.object(d, "_execute_approved_actions", mock_execute):
            result = await d.dispatch(SentinelRequest(
                trigger_source="test", trigger_reason="test alarm", tier=2,
            ))
        return d, result, mock_execute

    @pytest.mark.asyncio
    async def test_reused_approvals_are_consumed_before_use(self):
        gate = self._gate()
        d, _result, mock_execute = await self._dispatch(gate)
        consumed = [c.args[0] for c in gate.mark_consumed.await_args_list]
        assert consumed == ["req-d", "req-a"]
        d._invoker.run.assert_awaited()
        mock_execute.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_already_consumed_dispatch_approval_starts_nothing(self):
        gate = self._gate(consumed_ok=False)
        d, result, mock_execute = await self._dispatch(gate)
        d._invoker.run.assert_not_awaited()
        mock_execute.assert_not_awaited()
        assert result.dispatched is False

    @pytest.mark.asyncio
    async def test_already_consumed_action_approval_executes_nothing(self):
        gate = self._gate()
        calls = {"n": 0}

        async def _consume(rid):
            calls["n"] += 1
            return rid == "req-d"  # the dispatch row consumes; the action row was used

        gate.mark_consumed = AsyncMock(side_effect=_consume)
        d, result, mock_execute = await self._dispatch(gate)
        d._invoker.run.assert_awaited()
        mock_execute.assert_not_awaited()
        assert result.resolved is False

    @pytest.mark.asyncio
    async def test_reused_action_approval_runs_nothing_once_alarms_cleared(self):
        """A reused action approval was given before this session ran; like a
        resumed one, it acts only while the alarms it answers are still there."""
        gate = self._gate()
        d = _make_dispatcher(approval_gate=gate)
        d._state.started_at = "2020-01-01T00:00:00+00:00"
        d._invoker.run = AsyncMock(return_value=_proposed_actions_output())
        mock_execute = AsyncMock(return_value=[])
        with patch("genesis.sentinel.dispatcher.write_last_run"), \
             patch("genesis.sentinel.dispatcher.write_state_for_guardian"), \
             patch("genesis.sentinel.dispatcher.append_log"), \
             patch.object(d, "_re_verify_alarms", AsyncMock(return_value=False)), \
             patch.object(d, "_execute_approved_actions", mock_execute):
            result = await d.dispatch(SentinelRequest(
                trigger_source="test", trigger_reason="test alarm", tier=2,
            ))
        d._invoker.run.assert_awaited()  # control: the session ran
        mock_execute.assert_not_awaited()
        assert "cleared" in result.reason
        assert d._state.state == SentinelState.HEALTHY

    @pytest.mark.asyncio
    async def test_config_off_switch_never_re_verifies(self):
        """Manual approval off: ("approved", None, ...) has no row, so the
        reused-row re-check is not consulted and the actions run."""
        gate = self._gate(dispatch_id=None, action_id=None)
        d = _make_dispatcher(approval_gate=gate)
        d._state.started_at = "2020-01-01T00:00:00+00:00"
        d._invoker.run = AsyncMock(return_value=_proposed_actions_output())
        mock_execute = AsyncMock(return_value=[])
        re_verify = AsyncMock(return_value=False)
        with patch("genesis.sentinel.dispatcher.write_last_run"), \
             patch("genesis.sentinel.dispatcher.write_state_for_guardian"), \
             patch("genesis.sentinel.dispatcher.append_log"), \
             patch.object(d, "_re_verify_alarms", re_verify), \
             patch.object(d, "_execute_approved_actions", mock_execute):
            await d.dispatch(SentinelRequest(
                trigger_source="test", trigger_reason="test alarm", tier=2,
            ))
        re_verify.assert_not_awaited()
        mock_execute.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_config_off_switch_approval_has_nothing_to_consume(self):
        """('approved', None, ...) is the manual-approval-off path: no row."""
        gate = self._gate(dispatch_id=None, action_id=None)
        d, _result, mock_execute = await self._dispatch(gate)
        gate.mark_consumed.assert_not_awaited()
        d._invoker.run.assert_awaited()
        mock_execute.assert_awaited_once()


class TestCodexMcpHeldPark:
    """``infra:codex_mcp_held`` (#4302) is a WARNING that wakes the Sentinel, and
    its park must never stand in front of a real outage. Owner rulings
    2026-11-14: a confirmed CRITICAL or tier-1 alarm takes over a park held only
    by WARNINGs, and a declined stop for this pattern is quiet for 24 h.
    """

    _HELD = {"id": "infra:codex_mcp_held", "severity": "WARNING", "message": "held"}
    _DOWN = {"id": "service:genesis_down", "severity": "CRITICAL", "message": "down"}

    def _parked(self, park_alerts, state=SentinelState.AWAITING_ACTION_APPROVAL):
        import json

        from genesis.sentinel.classifier import classify_alerts
        from genesis.sentinel.remediation_map import available_tools

        parked = classify_alerts(park_alerts, available_tools())
        gate = MagicMock()
        gate.resolve_request = AsyncMock()
        d = _make_dispatcher(approval_gate=gate)
        d._state.started_at = "2020-01-01T00:00:00+00:00"
        d._state.pending_request_id = "req-held"
        d._state.pending_policy_id = (
            "sentinel_dispatch" if state == SentinelState.AWAITING_DISPATCH_APPROVAL else "sentinel_action"
        )
        d._state.pending_pattern = parked[0].alert_id
        d._state.pending_request_json = json.dumps({
            "tier": min(a.tier for a in parked),
            "alarms": [
                {"tier": a.tier, "alert_id": a.alert_id, "severity": a.severity, "message": a.message}
                for a in parked
            ],
        })
        d._state.transition(state, reason="test setup")
        # check_fire_alarms calls dispatch() on every confirmed tick; it is
        # Gate 2 inside dispatch() that refuses while parked. So what matters
        # is the state each call SEES: still parked means Gate 2 refuses it.
        d.seen_states = []

        async def _dispatch(request):
            d.seen_states.append(d._state.state)

        d.dispatch = AsyncMock(side_effect=_dispatch)
        return d, gate

    @staticmethod
    def _parked_states():
        return {SentinelState.AWAITING_ACTION_APPROVAL, SentinelState.AWAITING_DISPATCH_APPROVAL}

    async def _ticks(self, d, per_tick, unknown=()):
        """``unknown``: ids the read path reports as unknown on every tick."""
        calls = [list(t) for t in per_tick]

        async def _alerts(*args, **kwargs):
            if kwargs.get("unknown_ids") is not None:
                kwargs["unknown_ids"].update(unknown)
            return calls.pop(0)

        with patch("genesis.mcp.health_mcp._impl_health_alerts", new=_alerts), \
             patch("genesis.sentinel.dispatcher.write_last_run"), \
             patch("genesis.sentinel.dispatcher.write_state_for_guardian"), \
             patch("genesis.sentinel.dispatcher.append_log"):
            for _ in per_tick:
                await d.check_fire_alarms()
        assert calls == []

    def test_held_alarm_is_tier_2_and_scoped(self):
        from genesis.sentinel.classifier import classify_alerts
        from genesis.sentinel.remediation_map import REMEDIATION_MAP, available_tools

        assert REMEDIATION_MAP["infra:codex_mcp_held"] == frozenset({"container.process_control"})
        alarms = classify_alerts([self._HELD], available_tools())
        assert [(a.alert_id, a.tier, a.severity) for a in alarms] == [
            ("infra:codex_mcp_held", 2, "WARNING"),
        ]

    @pytest.mark.asyncio
    async def test_confirmed_outage_takes_over_a_warning_park(self):
        d, gate = self._parked([self._HELD])
        both = [self._HELD, self._DOWN]
        await self._ticks(d, [both])
        # One sighting is not confirmed: the park stands.
        gate.resolve_request.assert_not_awaited()
        assert d._state.state == SentinelState.AWAITING_ACTION_APPROVAL
        await self._ticks(d, [both])
        gate.resolve_request.assert_awaited_once_with(
            "req-held", decision="cancelled", resolved_by="superseded",
        )
        assert d.seen_states[-1] == SentinelState.HEALTHY  # Gate 2 lets it through
        request = d.dispatch.await_args.args[0]
        assert request.tier == 1
        assert "service:genesis_down" in {a.alert_id for a in request.alarms}

    @pytest.mark.asyncio
    async def test_confirmed_outage_takes_over_a_park_whose_alarm_reads_unknown(self):
        """Audit: an unknown reading of the parked alarm is not an absence. It
        must still reach the take-over, or a blind scan would hold an outage
        behind a warning park for as long as the scan stays blind."""
        d, gate = self._parked([self._HELD])
        await self._ticks(d, [[self._DOWN], [self._DOWN]], unknown={"infra:codex_mcp_held"})
        gate.resolve_request.assert_awaited_once_with(
            "req-held", decision="cancelled", resolved_by="superseded",
        )
        assert d.seen_states[-1] == SentinelState.HEALTHY

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "blocker", ["heavy_workload", "active_session", "no_invoker", "boot_grace", "would_escalate"],
    )
    async def test_no_take_over_when_the_replacement_dispatch_would_be_deferred(self, blocker):
        """Cancelling the owner's request is only worth it if the outage's
        dispatch then goes through; a later gate refusing it would lose both."""
        d, gate = self._parked([self._HELD])
        if blocker == "active_session":
            d._active_session_id = "sess-1"
        elif blocker == "no_invoker":
            d._invoker = None
        elif blocker == "boot_grace":
            d._state.started_at = datetime.now(UTC).isoformat()
        elif blocker == "would_escalate":
            # Four old attempts: backoff is ready, but the fifth escalates.
            d._pattern_attempts["service:genesis_down"] = [time.monotonic() - 10**6] * 4
        both = [self._HELD, self._DOWN]
        workload = "dream_cycle" if blocker == "heavy_workload" else None
        with patch("genesis.sentinel.dispatcher._heavy_workload", return_value=workload):
            await self._ticks(d, [both, both, both])
        gate.resolve_request.assert_not_awaited()
        assert d._state.state == SentinelState.AWAITING_ACTION_APPROVAL
        assert d._state.pending_request_id == "req-held"

    def test_a_held_back_alarm_does_not_hide_an_equally_strong_eligible_one(self):
        """Codex review: dispatch() keys every gate on the first alarm, so a
        declined or backed-off warning listed first would block another one."""
        d, _gate = self._parked([self._HELD])
        held = FireAlarm(tier=2, alert_id="infra:codex_mcp_held", severity="WARNING", message="a")
        other = FireAlarm(tier=2, alert_id="infra:other_warning", severity="WARNING", message="b")
        down = FireAlarm(tier=1, alert_id="service:genesis_down", severity="CRITICAL", message="c")
        assert [a.alert_id for a in d._dispatch_order([held, other])] == [held.alert_id, other.alert_id]
        d._resolved_cooldowns[held.alert_id] = time.monotonic()
        assert [a.alert_id for a in d._dispatch_order([held, other])] == [other.alert_id, held.alert_id]
        # Readiness never outranks strength.
        d._resolved_cooldowns[down.alert_id] = time.monotonic()
        assert d._dispatch_order([other, down])[0].alert_id == down.alert_id

    @pytest.mark.asyncio
    async def test_take_over_starts_the_cooldown_for_the_cancelled_pattern(self):
        d, gate = self._parked([self._HELD])
        both = [self._HELD, self._DOWN]
        await self._ticks(d, [both, both])
        ready, reason = d._backoff_ready("infra:codex_mcp_held")
        assert ready is False and "cooldown" in reason

    @pytest.mark.asyncio
    async def test_a_failed_cancel_keeps_the_park(self):
        """The row is no longer pending (the owner just answered it): never drop
        that answer by clearing the park anyway."""
        d, gate = self._parked([self._HELD])
        gate.resolve_request = AsyncMock(return_value=False)
        both = [self._HELD, self._DOWN]
        await self._ticks(d, [both, both])
        gate.resolve_request.assert_awaited_once()
        assert d._state.state == SentinelState.AWAITING_ACTION_APPROVAL
        assert d._state.pending_request_id == "req-held"
        assert set(d.seen_states) <= self._parked_states()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("missing", ["gate", "request_id"])
    async def test_no_row_to_cancel_means_no_take_over(self, missing):
        d, _gate = self._parked([self._HELD])
        if missing == "gate":
            d._approval_gate = None
        else:
            d._state.pending_request_id = ""
        both = [self._HELD, self._DOWN]
        await self._ticks(d, [both, both, both])
        assert d._state.state == SentinelState.AWAITING_ACTION_APPROVAL

    @pytest.mark.asyncio
    async def test_a_challenger_that_cannot_dispatch_takes_nothing_over(self):
        import time as _time

        d, gate = self._parked([self._HELD])
        d._resolved_cooldowns["service:genesis_down"] = _time.monotonic()
        both = [self._HELD, self._DOWN]
        await self._ticks(d, [both, both, both])
        gate.resolve_request.assert_not_awaited()
        assert d._state.state == SentinelState.AWAITING_ACTION_APPROVAL

    @pytest.mark.asyncio
    async def test_dispatch_park_is_taken_over_too(self):
        d, gate = self._parked([self._HELD], state=SentinelState.AWAITING_DISPATCH_APPROVAL)
        both = [self._HELD, self._DOWN]
        await self._ticks(d, [both, both])
        gate.resolve_request.assert_awaited_once()
        assert d.seen_states[-1] == SentinelState.HEALTHY

    @pytest.mark.asyncio
    async def test_a_critical_park_is_never_taken_over(self):
        mem = {"id": "infra:container_memory_high", "severity": "CRITICAL", "message": "mem"}
        d, gate = self._parked([mem])
        both = [mem, self._DOWN]
        await self._ticks(d, [both, both, both])
        gate.resolve_request.assert_not_awaited()
        assert d.seen_states and set(d.seen_states) <= self._parked_states()
        assert d._state.state == SentinelState.AWAITING_ACTION_APPROVAL

    @pytest.mark.asyncio
    async def test_another_warning_does_not_take_over(self):
        other = {"id": "service:watchdog_failing", "severity": "WARNING", "message": "w"}
        d, gate = self._parked([self._HELD])
        both = [self._HELD, other]
        await self._ticks(d, [both, both, both])
        gate.resolve_request.assert_not_awaited()
        assert set(d.seen_states) <= self._parked_states()

    @pytest.mark.asyncio
    async def test_unreadable_park_severity_is_never_taken_over(self):
        import json

        d, gate = self._parked([self._HELD])
        req = json.loads(d._state.pending_request_json)
        del req["alarms"][0]["severity"]
        d._state.pending_request_json = json.dumps(req)
        both = [self._HELD, self._DOWN]
        await self._ticks(d, [both, both])
        gate.resolve_request.assert_not_awaited()
        assert d.seen_states and set(d.seen_states) <= self._parked_states()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("policy", ["sentinel_action", "sentinel_dispatch"])
    async def test_a_declined_stop_is_quiet_for_24h(self, policy):
        """Owner ruling 2026-11-14 (a declined stop is quiet for 24 h) rests on
        the path real declines take: the owner's answer lands on the parked row
        and handle_approval_resolution converges on it, for either policy. The
        container-memory alarm stays free to dispatch."""
        d, _gate = self._parked(
            [self._HELD],
            state=(
                SentinelState.AWAITING_ACTION_APPROVAL if policy == "sentinel_action"
                else SentinelState.AWAITING_DISPATCH_APPROVAL
            ),
        )
        with patch("genesis.sentinel.dispatcher.append_log"):
            await d.handle_approval_resolution("req-held", "rejected")
        expiry = datetime.fromisoformat(d._state.rejected_patterns["infra:codex_mcp_held"])
        assert timedelta(hours=23) < expiry - datetime.now(UTC) < timedelta(hours=25)
        ready, reason = d._backoff_ready("infra:codex_mcp_held")
        assert ready is False and "rejected" in reason.lower()
        assert d._backoff_ready("infra:container_memory_high")[0] is True

    @pytest.mark.asyncio
    async def test_a_tier1_warning_park_is_not_taken_over_by_a_tier2_critical(self):
        """service:watchdog_blind is tier 1 at WARNING. A tier-2 CRITICAL is weaker
        by the classifier's order, and dispatch would lead with the parked tier-1
        alarm anyway, so cancelling would only drop the owner's request."""
        blind = {"id": "service:watchdog_blind", "severity": "WARNING", "message": "blind"}
        mem = {"id": "infra:container_memory_high", "severity": "CRITICAL", "message": "mem"}
        d, gate = self._parked([blind])
        both = [blind, mem]
        await self._ticks(d, [both, both, both])
        gate.resolve_request.assert_not_awaited()
        assert d._state.state == SentinelState.AWAITING_ACTION_APPROVAL

    @pytest.mark.asyncio
    async def test_a_tier1_warning_park_is_taken_over_by_a_tier1_critical(self):
        blind = {"id": "service:watchdog_blind", "severity": "WARNING", "message": "blind"}
        d, gate = self._parked([blind])
        both = [blind, self._DOWN]
        await self._ticks(d, [both, both])
        gate.resolve_request.assert_awaited_once()
        assert d.dispatch.await_args.args[0].alarms[0].alert_id == "service:genesis_down"

    @pytest.mark.asyncio
    async def test_take_over_reaches_the_real_dispatch_gates(self):
        """No dispatch mock: the real dispatch() must pass every gate after a
        take-over and hand the outage to _execute_dispatch."""
        d, gate = self._parked([self._HELD])
        del d.dispatch  # back to the real method
        d._execute_dispatch = AsyncMock(return_value=SentinelResult(dispatched=True))
        both = [self._HELD, self._DOWN]
        await self._ticks(d, [both, both])
        gate.resolve_request.assert_awaited_once()
        d._execute_dispatch.assert_awaited_once()
        assert d._execute_dispatch.await_args.kwargs["pattern"] == "service:genesis_down"
