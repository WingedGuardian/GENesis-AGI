"""Turn-independent CC fallback recovery — note_home_recovery + the safety probe.

GENESIS_HOME is redirected to a temp dir (autouse fixture) so these never touch
the real ~/.genesis/cc_fallback_state.json the live server reads.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from genesis.cc import fallback_state
from genesis.cc.exceptions import CCRateLimitError
from genesis.cc.fallback_recovery import note_home_recovery
from genesis.cc.provider_readiness import READY
from genesis.cc.types import CCOutput, StreamEvent
from genesis.resilience.cc_fallback_probe import CCFallbackProbeWorker


def _output(*, is_error: bool = False, roster_model: str = "claude") -> CCOutput:
    return CCOutput(
        session_id="probe-1",
        text=READY,
        model_used="claude",
        cost_usd=0.0,
        input_tokens=1,
        output_tokens=1,
        duration_ms=1,
        exit_code=0 if not is_error else 1,
        is_error=is_error,
        roster_model=roster_model,
        tools_used=(),
    )


def _invoker(*, output=None, error=None):
    async def run(invocation, on_event):
        if error:
            raise error
        await on_event(
            StreamEvent(
                "init", raw={"type": "system", "subtype": "init", "tools": [], "mcp_servers": []}
            )
        )
        return output

    invoker = AsyncMock()
    invoker.run_streaming = AsyncMock(side_effect=run)
    return invoker


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("GENESIS_HOME", str(tmp_path))
    fallback_state.clear()
    yield
    fallback_state.clear()


class TestNoteHomeRecovery:
    @pytest.mark.asyncio
    async def test_clears_active_and_returns_true(self):
        fallback_state.enter("claude", "glm-5.2", "rate_limit")
        assert await note_home_recovery() is True
        assert fallback_state.read().is_fallback is False

    @pytest.mark.asyncio
    async def test_noop_when_inactive(self):
        assert await note_home_recovery() is False

    @pytest.mark.asyncio
    async def test_idempotent_second_call(self):
        fallback_state.enter("claude", "glm-5.2", "rate_limit")
        assert await note_home_recovery() is True
        assert await note_home_recovery() is False  # already cleared → fires once


class TestProbeWorker:
    @pytest.mark.asyncio
    async def test_uncertain_cleanup_quarantines_worker_until_runtime_recreation(self, monkeypatch):
        import asyncio

        from genesis.util.proc_kill import ProcessCleanupUncertain

        worker = CCFallbackProbeWorker(invoker=AsyncMock())
        worker._probe_once = AsyncMock(
            side_effect=[ProcessCleanupUncertain(), asyncio.CancelledError()]
        )
        monkeypatch.setattr("genesis.resilience.cc_fallback_probe.asyncio.sleep", AsyncMock())
        await worker._loop()
        assert worker._probe_once.await_count == 1
        worker.start()
        assert worker._task is None
        await worker.stop()
        worker.start()
        assert worker._task is None

    @pytest.fixture
    def _stub_overrides(self, monkeypatch):
        """Record overrides_for() calls and return {} (no real config/keys needed)."""
        from genesis.cc import roster

        calls: list[str] = []
        monkeypatch.setattr(roster, "overrides_for", lambda name, *a, **k: calls.append(name) or {})
        return calls

    @pytest.mark.asyncio
    async def test_noop_when_not_in_fallback(self, _stub_overrides):
        invoker = AsyncMock()
        invoker.run = AsyncMock()
        await CCFallbackProbeWorker(invoker=invoker)._probe_once()
        invoker.run_streaming.assert_not_awaited()  # zero cost in the healthy state
        assert _stub_overrides == []  # never resolved a model when healthy

    @pytest.mark.asyncio
    async def test_clears_on_home_success(self, _stub_overrides):
        fallback_state.enter("claude", "glm-5.2", "rate_limit")
        invoker = _invoker(output=_output())
        await CCFallbackProbeWorker(invoker=invoker)._probe_once()
        invoker.run_streaming.assert_awaited_once()
        probe = invoker.run_streaming.call_args.args[0]
        assert probe.safe_mode and probe.disable_tools and not probe.bare
        assert fallback_state.read().is_fallback is False

    @pytest.mark.asyncio
    async def test_probes_the_actual_home_model_not_native_claude(self, _stub_overrides):
        # default=peer: home is glm-5.2. The probe MUST resolve overrides for glm-5.2
        # (the down model), not hardcode native Claude — else it would falsely clear.
        fallback_state.enter("glm-5.2", "claude", "rate_limit")
        invoker = _invoker(output=_output(roster_model="glm-5.2"))
        await CCFallbackProbeWorker(invoker=invoker)._probe_once()
        assert _stub_overrides == ["glm-5.2"]  # probed the HOME model
        assert fallback_state.read().is_fallback is False

    @pytest.mark.asyncio
    async def test_stays_in_fallback_on_rate_limit(self, _stub_overrides):
        fallback_state.enter("claude", "glm-5.2", "rate_limit")
        invoker = _invoker(error=CCRateLimitError("still down"))
        await CCFallbackProbeWorker(invoker=invoker)._probe_once()
        assert fallback_state.read().is_fallback is True  # not cleared

    @pytest.mark.asyncio
    async def test_stays_in_fallback_on_error_output(self, _stub_overrides):
        fallback_state.enter("claude", "glm-5.2", "rate_limit")
        from genesis.cc.exceptions import CCProcessError

        invoker = _invoker(output=_output(is_error=True))
        with pytest.raises(CCProcessError):
            await CCFallbackProbeWorker(invoker=invoker)._probe_once()
        assert fallback_state.read().is_fallback is True


# --- #5286: the fallback records WHY the home provider was unavailable ---

from datetime import UTC, datetime, timedelta  # noqa: E402
from types import SimpleNamespace  # noqa: E402

from genesis.cc import fallback_recovery  # noqa: E402
from genesis.cc.exceptions import (  # noqa: E402
    CCOverloadedError,
    CCProcessError,
    CCQuotaExhaustedError,
)
from genesis.runtime import GenesisRuntime  # noqa: E402


@pytest.mark.parametrize(
    ("exc", "cause"),
    [
        (CCOverloadedError("529"), "overloaded"),
        (CCRateLimitError("429"), "rate_limit"),
        (CCQuotaExhaustedError("limit"), "quota"),
        (CCProcessError("insufficient credit"), "credit"),
        (CCProcessError("exit 1"), "unknown"),
        (ValueError("boom"), "unknown"),
        (None, "unknown"),
    ],
)
def test_refusal_cause_maps_each_refusal(exc, cause):
    assert fallback_recovery.refusal_cause(exc) == cause


def test_refusal_detail_reads_a_reset_from_the_error_text():
    exc = CCRateLimitError("limit", raw_text="You've hit your limit · resets in 2h 30m")
    detail = fallback_recovery.refusal_detail(exc)
    assert detail["cause"] == "rate_limit"
    reset = datetime.fromisoformat(detail["reset_at"])
    assert reset.tzinfo is not None
    assert timedelta(hours=2) < reset - datetime.now(UTC) < timedelta(hours=3)


def test_refusal_detail_without_a_reset_records_none():
    detail = fallback_recovery.refusal_detail(CCProcessError("insufficient credit"))
    assert detail == {"cause": "credit", "limit_kind": "unknown", "reset_at": None}


@pytest.mark.parametrize(
    ("cause", "phrase"),
    [
        ("rate_limit", "is rate-limited"),
        ("overloaded", "is overloaded"),
        ("quota", "is out of quota"),
        ("credit", "is out of credit"),
        ("unknown", "is unavailable"),
        ("anything-else", "is unavailable"),
    ],
)
def test_cause_phrase_is_fixed_per_cause(cause, phrase):
    assert fallback_recovery.cause_phrase(cause) == phrase


@pytest.fixture
def bus(monkeypatch):
    bus = SimpleNamespace(emit=AsyncMock())
    monkeypatch.setattr(
        GenesisRuntime, "peek", classmethod(lambda cls: SimpleNamespace(_event_bus=bus))
    )
    monkeypatch.setattr(fallback_recovery, "fire_fallback_alert", AsyncMock())
    return bus


def _events(bus, event_type):
    return [c for c in bus.emit.await_args_list if c.args[2] == event_type]


@pytest.mark.asyncio
async def test_entered_event_carries_the_cause(bus):
    from genesis.observability.types import Severity, Subsystem

    detail = {"cause": "quota", "limit_kind": "weekly", "reset_at": "2026-12-03T05:00:00+00:00"}
    await fallback_recovery.note_fallback_entered("claude", "glm", detail)

    (call,) = _events(bus, "cc.fallback_entered")
    assert call.args[0] is Subsystem.PROVIDERS and call.args[1] is Severity.WARNING
    assert call.kwargs == {
        "home": "claude",
        "peer": "glm",
        "cause": "quota",
        "limit_kind": "weekly",
        "reset_at": "2026-12-03T05:00:00+00:00",
    }


@pytest.mark.asyncio
async def test_recovery_emits_one_recovered_event_with_home_peer_cause_and_duration(bus):
    from genesis.observability.types import Severity, Subsystem

    fallback_state.enter("claude", "glm", "quota")

    assert await note_home_recovery() is True
    assert await note_home_recovery() is False

    (call,) = _events(bus, "cc.fallback_recovered")
    assert call.args[0] is Subsystem.PROVIDERS and call.args[1] is Severity.INFO
    assert call.kwargs["home"] == "claude"
    assert call.kwargs["peer"] == "glm"
    assert call.kwargs["cause"] == "quota"
    assert isinstance(call.kwargs["duration_s"], int) and call.kwargs["duration_s"] >= 0
    fallback_recovery.fire_fallback_alert.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["none", "no_bus", "raising_bus"])
async def test_recovery_alert_survives_a_missing_or_broken_bus(monkeypatch, runtime):
    alert = AsyncMock()
    monkeypatch.setattr(fallback_recovery, "fire_fallback_alert", alert)
    if runtime == "none":
        peeked = None
    elif runtime == "no_bus":
        peeked = SimpleNamespace(_event_bus=None)
    else:
        peeked = SimpleNamespace(
            _event_bus=SimpleNamespace(emit=AsyncMock(side_effect=RuntimeError("bus")))
        )
    monkeypatch.setattr(GenesisRuntime, "peek", classmethod(lambda cls: peeked))
    fallback_state.enter("claude", "glm", "rate_limit")

    assert await note_home_recovery() is True
    alert.assert_awaited_once()
    await fallback_recovery.note_fallback_entered("claude", "glm", {"cause": "quota"})


@pytest.mark.asyncio
async def test_a_malformed_since_still_alerts_and_records(bus, tmp_path):
    import json

    path = tmp_path / "cc_fallback_state.json"
    path.write_text(
        json.dumps(
            {
                "is_fallback": True,
                "original": "claude",
                "fallback": "glm",
                "reason": "rate_limit",
                "since": "",
            }
        )
    )

    assert await note_home_recovery() is True
    fallback_recovery.fire_fallback_alert.assert_awaited_once()
    (call,) = _events(bus, "cc.fallback_recovered")
    assert call.kwargs["duration_s"] is None


def test_a_reset_on_another_day_names_the_day(monkeypatch):
    monkeypatch.setattr("genesis.env.user_timezone", lambda: "UTC")
    later = (datetime.now(UTC) + timedelta(days=3)).replace(
        hour=9, minute=0, second=0, microsecond=0
    )
    suffix = fallback_recovery.reset_suffix(later.isoformat())
    assert suffix == f" (resets {later.strftime('%a')} around 9:00 AM UTC)"


def test_a_reset_today_shows_only_the_time(monkeypatch):
    monkeypatch.setattr("genesis.env.user_timezone", lambda: "UTC")
    soon = datetime.now(UTC)  # same date as the check inside, barring the midnight tick
    suffix = fallback_recovery.reset_suffix(soon.isoformat())
    assert suffix.startswith(" (resets around ") and soon.strftime("%a") not in suffix
