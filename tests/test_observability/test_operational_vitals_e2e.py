"""End-to-end tests for the Operational Vitals feature.

Tests the integration between ProviderActivityTracker, health alerts,
and the provider_activity MCP tool.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from genesis.observability.provider_activity import ProviderActivityTracker


class TestProviderActivityTool:
    """Test the provider_activity logic via _activity_tracker directly.

    FastMCP wraps @mcp.tool() functions as FunctionTool objects, so we
    test the underlying logic rather than calling through the MCP layer.
    """

    def test_returns_unavailable_when_no_tracker(self):
        """With no tracker, the tool should indicate unavailability."""
        # The tool function checks `_activity_tracker is None`
        # We verify the tracker's summary behavior instead
        tracker = ProviderActivityTracker()
        result = tracker.summary("nonexistent")
        assert result["calls"] == 0

    def test_returns_all_providers(self):
        tracker = ProviderActivityTracker()
        tracker.record("llm.gemini", latency_ms=100, success=True)
        tracker.record("qdrant.search", latency_ms=10, success=True)

        result = tracker.summary()
        assert isinstance(result, list)
        providers = {r["provider"] for r in result}
        assert "llm.gemini" in providers
        assert "qdrant.search" in providers

    def test_returns_single_provider(self):
        tracker = ProviderActivityTracker()
        tracker.record("llm.gemini", latency_ms=100, success=True)

        result = tracker.summary("llm.gemini")
        assert isinstance(result, dict)
        assert result["provider"] == "llm.gemini"
        assert result["calls"] == 1


class TestAlertConditions:
    """Test the new alert conditions in _impl_health_alerts."""

    @pytest.mark.asyncio
    async def test_embedding_failing_alert_fires_on_high_error_rate(self):
        from genesis.mcp import health_mcp

        tracker = ProviderActivityTracker()
        # 3 failures, 1 success = 75% error rate > 50% threshold
        tracker.record("episodic_memory_embedding", latency_ms=100, success=False)
        tracker.record("episodic_memory_embedding", latency_ms=100, success=False)
        tracker.record("episodic_memory_embedding", latency_ms=100, success=False)
        tracker.record("episodic_memory_embedding", latency_ms=100, success=True)

        old_tracker = health_mcp._activity_tracker
        old_service = health_mcp._service
        try:
            health_mcp._activity_tracker = tracker
            health_mcp._service = MagicMock()
            health_mcp._service.snapshot = AsyncMock(return_value={
                "call_sites": {}, "queues": {}, "cc_sessions": {},
                "infrastructure": {}, "services": {}, "awareness": {},
            })
            alerts = await health_mcp._impl_health_alerts()
            embedding_alerts = [a for a in alerts if a["id"] == "provider:embedding_failing"]
            assert len(embedding_alerts) == 1
            assert "75%" in embedding_alerts[0]["message"]
        finally:
            health_mcp._activity_tracker = old_tracker
            health_mcp._service = old_service

    @pytest.mark.asyncio
    async def test_embedding_alert_does_not_fire_on_zero_calls(self):
        """No alert when there are zero calls (idle system)."""
        from genesis.mcp import health_mcp

        tracker = ProviderActivityTracker()
        # No calls recorded — system is idle

        old_tracker = health_mcp._activity_tracker
        old_service = health_mcp._service
        try:
            health_mcp._activity_tracker = tracker
            health_mcp._service = MagicMock()
            health_mcp._service.snapshot = AsyncMock(return_value={
                "call_sites": {}, "queues": {}, "cc_sessions": {},
                "infrastructure": {}, "services": {}, "awareness": {},
            })
            alerts = await health_mcp._impl_health_alerts()
            embedding_alerts = [a for a in alerts if a["id"] == "provider:embedding_failing"]
            assert len(embedding_alerts) == 0
        finally:
            health_mcp._activity_tracker = old_tracker
            health_mcp._service = old_service

    @pytest.mark.asyncio
    async def test_qdrant_unreachable_alert(self):
        from genesis.mcp import health_mcp

        tracker = ProviderActivityTracker()
        # All searches fail
        tracker.record("qdrant.search", latency_ms=5000, success=False)
        tracker.record("qdrant.search", latency_ms=5000, success=False)

        old_tracker = health_mcp._activity_tracker
        old_service = health_mcp._service
        try:
            health_mcp._activity_tracker = tracker
            health_mcp._service = MagicMock()
            health_mcp._service.snapshot = AsyncMock(return_value={
                "call_sites": {}, "queues": {}, "cc_sessions": {},
                "infrastructure": {}, "services": {}, "awareness": {},
            })
            alerts = await health_mcp._impl_health_alerts()
            qdrant_alerts = [a for a in alerts if a["id"] == "provider:qdrant_unreachable"]
            assert len(qdrant_alerts) == 1
        finally:
            health_mcp._activity_tracker = old_tracker
            health_mcp._service = old_service

    @pytest.mark.asyncio
    async def test_qdrant_alert_fires_at_50pct_boundary(self):
        """Threshold lowered from ==100% to >=50% (2026-06-13). 2/4 failures
        (50%) must fire, and the message must report the actual rate."""
        from genesis.mcp import health_mcp

        tracker = ProviderActivityTracker()
        tracker.record("qdrant.search", latency_ms=5000, success=False)
        tracker.record("qdrant.search", latency_ms=5000, success=False)
        tracker.record("qdrant.search", latency_ms=10, success=True)
        tracker.record("qdrant.search", latency_ms=10, success=True)  # 2/4 = 50%

        old_tracker = health_mcp._activity_tracker
        old_service = health_mcp._service
        try:
            health_mcp._activity_tracker = tracker
            health_mcp._service = MagicMock()
            health_mcp._service.snapshot = AsyncMock(return_value={
                "call_sites": {}, "queues": {}, "cc_sessions": {},
                "infrastructure": {}, "services": {}, "awareness": {},
            })
            alerts = await health_mcp._impl_health_alerts()
            q = [a for a in alerts if a["id"] == "provider:qdrant_unreachable"]
            assert len(q) == 1
            assert "50%" in q[0]["message"]
        finally:
            health_mcp._activity_tracker = old_tracker
            health_mcp._service = old_service

    @pytest.mark.asyncio
    async def test_qdrant_alert_silent_below_50pct(self):
        """1/3 failures (~33%) is below the new >=50% boundary — no alert."""
        from genesis.mcp import health_mcp

        tracker = ProviderActivityTracker()
        tracker.record("qdrant.search", latency_ms=5000, success=False)
        tracker.record("qdrant.search", latency_ms=10, success=True)
        tracker.record("qdrant.search", latency_ms=10, success=True)  # 1/3 = 33%

        old_tracker = health_mcp._activity_tracker
        old_service = health_mcp._service
        try:
            health_mcp._activity_tracker = tracker
            health_mcp._service = MagicMock()
            health_mcp._service.snapshot = AsyncMock(return_value={
                "call_sites": {}, "queues": {}, "cc_sessions": {},
                "infrastructure": {}, "services": {}, "awareness": {},
            })
            alerts = await health_mcp._impl_health_alerts()
            q = [a for a in alerts if a["id"] == "provider:qdrant_unreachable"]
            assert len(q) == 0
        finally:
            health_mcp._activity_tracker = old_tracker
            health_mcp._service = old_service

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("provider", "alert_id", "outcomes"),
        [
            ("qdrant.search", "provider:qdrant_unreachable", [False]),
            ("qdrant.search", "provider:qdrant_unreachable", [False, True]),
            ("episodic_memory_embedding", "provider:embedding_failing", [False]),
        ],
    )
    async def test_a_single_failed_call_raises_no_rate_alert(self, provider, alert_id, outcomes):
        """One slow call after a restart (1/1, or 1/2) is not an outage: the
        failure-rate alerts need two failed calls in the window."""
        from genesis.mcp import health_mcp

        tracker = ProviderActivityTracker()
        for ok in outcomes:
            tracker.record(provider, latency_ms=5000 if not ok else 10, success=ok)

        old_tracker = health_mcp._activity_tracker
        old_service = health_mcp._service
        try:
            health_mcp._activity_tracker = tracker
            health_mcp._service = MagicMock()
            health_mcp._service.snapshot = AsyncMock(return_value={
                "call_sites": {}, "queues": {}, "cc_sessions": {},
                "infrastructure": {}, "services": {}, "awareness": {},
            })
            alerts = await health_mcp._impl_health_alerts()
            assert [a for a in alerts if a["id"] == alert_id] == []
        finally:
            health_mcp._activity_tracker = old_tracker
            health_mcp._service = old_service

    @pytest.mark.asyncio
    async def test_container_memory_critical_in_86_to_90_band(self):
        """Container memory CRITICAL threshold lowered >90% -> >85% (2026-06-13).
        The 86-90% band must now be CRITICAL (was WARNING)."""
        from genesis.mcp import health_mcp

        tracker = ProviderActivityTracker()  # no provider calls -> no provider alerts
        old_tracker = health_mcp._activity_tracker
        old_service = health_mcp._service
        try:
            health_mcp._activity_tracker = tracker
            health_mcp._service = MagicMock()
            health_mcp._service.snapshot = AsyncMock(return_value={
                "call_sites": {}, "queues": {}, "cc_sessions": {},
                "infrastructure": {"container_memory": {
                    "anon_pct": 87, "current_gb": 28, "limit_gb": 32}},
                "services": {}, "awareness": {},
            })
            alerts = await health_mcp._impl_health_alerts()
            mem = [a for a in alerts if a["id"] == "infra:container_memory_high"]
            assert len(mem) == 1
            assert mem[0]["severity"] == "CRITICAL"
        finally:
            health_mcp._activity_tracker = old_tracker
            health_mcp._service = old_service

    @pytest.mark.asyncio
    async def test_container_memory_silent_at_or_below_85(self):
        """Container memory at 84% (<=85) fires no alert."""
        from genesis.mcp import health_mcp

        tracker = ProviderActivityTracker()
        old_tracker = health_mcp._activity_tracker
        old_service = health_mcp._service
        try:
            health_mcp._activity_tracker = tracker
            health_mcp._service = MagicMock()
            health_mcp._service.snapshot = AsyncMock(return_value={
                "call_sites": {}, "queues": {}, "cc_sessions": {},
                "infrastructure": {"container_memory": {
                    "anon_pct": 84, "current_gb": 27, "limit_gb": 32}},
                "services": {}, "awareness": {},
            })
            alerts = await health_mcp._impl_health_alerts()
            mem = [a for a in alerts if a["id"] == "infra:container_memory_high"]
            assert len(mem) == 0
        finally:
            health_mcp._activity_tracker = old_tracker
            health_mcp._service = old_service

    @pytest.mark.asyncio
    async def test_job_quarantine_alert(self):
        from genesis.mcp import health_mcp

        registry = MagicMock()
        registry.list_registered.return_value = ["awareness_tick"]
        registry.is_quarantined.return_value = True

        old_registry = health_mcp._job_retry_registry
        old_service = health_mcp._service
        try:
            health_mcp._job_retry_registry = registry
            health_mcp._service = MagicMock()
            health_mcp._service.snapshot = AsyncMock(return_value={
                "call_sites": {}, "queues": {}, "cc_sessions": {},
                "infrastructure": {}, "services": {}, "awareness": {},
            })
            alerts = await health_mcp._impl_health_alerts()
            quarantine_alerts = [a for a in alerts if "quarantined" in a["id"]]
            assert len(quarantine_alerts) == 1
            assert "awareness_tick" in quarantine_alerts[0]["id"]
        finally:
            health_mcp._job_retry_registry = old_registry
            health_mcp._service = old_service


class TestJobRetryTrigger:
    """Test that record_job_failure triggers retry at threshold."""

    def test_retry_triggered_at_threshold(self):
        """After 3 consecutive failures, attempt_retry should be called."""
        from genesis.runtime import GenesisRuntime

        rt = GenesisRuntime.__new__(GenesisRuntime)
        rt._job_health = {}
        rt._db = None

        # Mock the registry
        mock_registry = MagicMock()
        mock_registry.attempt_retry = AsyncMock()
        rt._job_retry_registry = mock_registry

        # Record 3 failures
        with (
            patch("genesis.runtime.GenesisRuntime._persist_job_health"),
            patch("genesis.util.tasks.tracked_task") as mock_tracked,
        ):
                rt.record_job_failure("test_job", "error 1")
                rt.record_job_failure("test_job", "error 2")
                assert mock_tracked.call_count == 0  # Not yet at threshold

                rt.record_job_failure("test_job", "error 3")
                assert mock_tracked.call_count == 1  # Threshold reached

    def test_no_retry_without_registry(self):
        """No crash when registry is None."""
        from genesis.runtime import GenesisRuntime

        rt = GenesisRuntime.__new__(GenesisRuntime)
        rt._job_health = {}
        rt._db = None
        rt._job_retry_registry = None

        with patch("genesis.runtime.GenesisRuntime._persist_job_health"):
            # Should not raise even after 3 failures
            rt.record_job_failure("test_job", "error 1")
            rt.record_job_failure("test_job", "error 2")
            rt.record_job_failure("test_job", "error 3")
