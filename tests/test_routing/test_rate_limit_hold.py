"""Rate-limit hold: a provider that keeps answering 429 is skipped for a while.

The hold lives on the daily-budget ledger in process memory. Two ways in: by
count (3 or more 429s in a row, the first at least 60 s ago: 15 minutes,
doubling to 6 hours while it keeps refusing) and by the provider's own word
(a 429 whose headers carry ``Retry-After`` or a zero rate limit). A success
ends every hold. A 429 still never trips the circuit breaker.

Time is an injected clock throughout: nothing here sleeps or reads the wall
clock.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from genesis.routing.circuit_breaker import CircuitBreakerRegistry
from genesis.routing.daily_budget import DailyBudgetLedger
from genesis.routing.degradation import DegradationTracker
from genesis.routing.retry import MAX_RATE_LIMIT_HOLD_S, rate_limit_hold_s
from genesis.routing.router import Router
from genesis.routing.standalone import NullCostTracker
from genesis.routing.types import (
    CallResult,
    CallSiteConfig,
    ProviderConfig,
    ProviderState,
    RetryPolicy,
    RoutingConfig,
)

SIX_HOURS = 6 * 3600
MESSAGES = [{"role": "user", "content": "x"}]


@pytest.fixture(autouse=True)
def _no_kill_switch(monkeypatch):
    """Sibling-leak guard: the kill switch would make every hold test vacuous."""
    monkeypatch.delenv("GENESIS_DAILY_BUDGET_DISABLED", raising=False)


class _Clock:
    def __init__(self):
        self.start = datetime(2026, 9, 2, 12, 0, tzinfo=UTC)
        self.now = self.start

    def __call__(self) -> datetime:
        return self.now

    def at(self, seconds: float) -> None:
        """Move to ``seconds`` after the start."""
        self.now = self.start + timedelta(seconds=seconds)


def _cfg(name="refuser", *, model="m") -> ProviderConfig:
    return ProviderConfig(
        name=name,
        provider_type="mistral",
        model_id=model,
        is_free=True,
        rpm_limit=None,
        open_duration_s=120,
    )


def _refused(hold_s: float | None = None) -> CallResult:
    return CallResult(
        success=False,
        error="rate limited",
        status_code=429,
        rate_limit_hold_s=hold_s,
    )


def _failed(status: int) -> CallResult:
    return CallResult(success=False, error="e", status_code=status)


def _ok() -> CallResult:
    return CallResult(success=True, content="x")


@pytest.fixture
def clock():
    return _Clock()


@pytest.fixture
def ledger(tmp_path, clock):
    return DailyBudgetLedger(state_path=tmp_path / "budget.json", clock=clock)


def _refuse_at(ledger, clock, cfg, *seconds: float, hold_s: float | None = None) -> None:
    for second in seconds:
        clock.at(second)
        ledger.record(cfg, _refused(hold_s))


# ── the header parse ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({"x-ratelimit-limit-req-minute": "0"}, SIX_HOURS),
        ({"X-RateLimit-Limit-Requests": 0}, SIX_HOURS),
        ({"ratelimit-limit": "0.0"}, SIX_HOURS),
        ({"retry-after": "120"}, 120.0),
        ({"Retry-After": " 7 "}, 7.0),
        ({"retry-after": 2.5}, 2.5),
        ({"retry-after": "99999"}, SIX_HOURS),  # bounded
        ({"retry-after": "120", "x-ratelimit-limit-req-minute": "0"}, SIX_HOURS),  # the longer
        ({b"retry-after": b"30"}, 30.0),
        # Not a hold:
        ({"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"}, None),  # the HTTP-date form
        ({"retry-after": "0"}, None),
        ({"retry-after": "-1"}, None),
        ({"retry-after": "nan"}, None),
        ({"retry-after": "inf"}, None),
        ({"retry-after": 10**400}, None),  # too large for a float: not a hold, no error
        ({"retry-after": True}, None),
        ({"retry-after": None}, None),
        ({"retry-after-ms": "120000"}, None),  # another header, not seconds
        ({"x-ratelimit-limit-requests": "30"}, None),  # a real limit
        ({"x-ratelimit-remaining-requests": "0"}, None),  # spent, not zero-limit
        ({"x-ratelimit-limit-requests": "0, 0;w=60"}, None),  # not the plain value 0
        ({}, None),
    ],
)
def test_the_hold_a_429s_headers_ask_for(headers, expected):
    assert rate_limit_hold_s(headers) == expected


def test_the_cap_is_six_hours():
    assert MAX_RATE_LIMIT_HOLD_S == SIX_HOURS


@pytest.mark.parametrize("headers", [None, 7, "retry-after: 120", object()])
def test_headers_that_are_not_a_mapping_read_as_no_hold(headers):
    assert rate_limit_hold_s(headers) is None


def test_headers_whose_read_raises_are_treated_as_none():
    class _Broken:
        def items(self):
            raise RuntimeError("headers are gone")

    assert rate_limit_hold_s(_Broken()) is None


# ── the hold by count (ledger) ────────────────────────────────────────


def test_three_refusals_over_a_minute_hold_for_15_minutes(ledger, clock):
    cfg = _cfg()
    _refuse_at(ledger, clock, cfg, 0, 30)
    assert ledger.held(cfg) is False  # two refusals are not three
    _refuse_at(ledger, clock, cfg, 70)

    assert ledger.held(cfg) is True
    clock.at(70 + 899)
    assert ledger.held(cfg) is True
    clock.at(70 + 900)
    assert ledger.held(cfg) is False  # the hold is over; the next attempt decides


def test_a_burst_inside_a_minute_holds_nothing_until_a_minute_has_passed(ledger, clock):
    cfg = _cfg()
    _refuse_at(ledger, clock, cfg, 0, 5, 10)
    clock.at(11)
    assert ledger.held(cfg) is False

    _refuse_at(ledger, clock, cfg, 65)
    assert ledger.held(cfg) is True


def test_a_provider_refusing_every_15_seconds_is_held_a_minute_after_its_first_refusal(
    ledger, clock
):
    """The minute is counted from the FIRST refusal of the run, so steady
    refusals faster than twice a minute are still caught."""
    cfg = _cfg()
    _refuse_at(ledger, clock, cfg, 0, 15, 30, 45)
    assert ledger.held(cfg) is False
    _refuse_at(ledger, clock, cfg, 60)
    assert ledger.held(cfg) is True


def test_a_success_ends_the_run_so_later_refusals_start_over(ledger, clock):
    cfg = _cfg()
    _refuse_at(ledger, clock, cfg, 0, 30)
    clock.at(40)
    ledger.record(cfg, _ok())
    _refuse_at(ledger, clock, cfg, 70, 100)

    assert ledger.held(cfg) is False  # only two refusals since the success


def test_a_refusal_at_the_deciding_attempt_doubles_the_hold_up_to_six_hours(ledger, clock):
    cfg = _cfg()
    _refuse_at(ledger, clock, cfg, 0, 30, 70)  # first hold: 900 s, until 970
    at = 970.0
    lengths = []
    for _ in range(6):
        clock.at(at)
        assert ledger.held(cfg) is False
        ledger.record(cfg, _refused())  # the deciding attempt is refused
        clock.at(at + 1)
        assert ledger.held(cfg) is True
        # Find where this hold ends by stepping to its last second and past it.
        length = next(
            n
            for n in (1800, 3600, 7200, 14400, 21600)
            if _held_at(ledger, clock, cfg, at + n - 1) and not _held_at(ledger, clock, cfg, at + n)
        )
        lengths.append(length)
        at += length
    assert lengths == [1800, 3600, 7200, 14400, 21600, 21600]

    # A success resets the length: the next hold by count is 15 minutes again.
    clock.at(at)
    ledger.record(cfg, _ok())
    _refuse_at(ledger, clock, cfg, at + 10, at + 40, at + 80)
    assert _held_at(ledger, clock, cfg, at + 80 + 899)
    assert not _held_at(ledger, clock, cfg, at + 80 + 900)


def _held_at(ledger, clock, cfg, seconds: float) -> bool:
    clock.at(seconds)
    return ledger.held(cfg)


def test_a_refusal_already_in_flight_when_a_hold_began_changes_nothing(ledger, clock):
    cfg = _cfg()
    _refuse_at(ledger, clock, cfg, 0, 30, 70)  # held until 970
    _refuse_at(ledger, clock, cfg, 71, 72, 500)  # attempts that were in flight

    assert not _held_at(ledger, clock, cfg, 970)  # still 15 minutes, not longer
    ledger.record(cfg, _refused())  # the deciding attempt
    assert _held_at(ledger, clock, cfg, 970 + 1799)
    assert not _held_at(ledger, clock, cfg, 970 + 1800)  # doubled once


def test_two_deciding_attempts_admitted_together_double_the_hold_once(ledger, clock):
    cfg = _cfg()
    _refuse_at(ledger, clock, cfg, 0, 30, 70)
    clock.at(970)
    ledger.record(cfg, _refused())
    ledger.record(cfg, _refused())  # a second walk admitted at the same moment

    assert _held_at(ledger, clock, cfg, 970 + 1799)
    assert not _held_at(ledger, clock, cfg, 970 + 1800)


def test_a_failure_that_is_not_a_429_leaves_the_deciding_state_alone(ledger, clock):
    cfg = _cfg()
    _refuse_at(ledger, clock, cfg, 0, 30, 70)
    clock.at(970)
    ledger.record(cfg, _failed(503))  # neither a refusal nor a recovery
    assert ledger.held(cfg) is False

    _refuse_at(ledger, clock, cfg, 980)  # the next refusal still doubles
    assert _held_at(ledger, clock, cfg, 980 + 1799)
    assert not _held_at(ledger, clock, cfg, 980 + 1800)


@pytest.mark.parametrize("status", [503, 402, 408, 500])
def test_other_failures_start_no_hold(ledger, clock, status):
    cfg = _cfg()
    for second in (0, 30, 60, 90, 120):
        clock.at(second)
        ledger.record(cfg, _failed(status))
    assert ledger.held(cfg) is False


# ── the hold by the provider's word (ledger) ──────────────────────────


def test_a_retry_after_of_120_seconds_holds_for_120_seconds(ledger, clock):
    cfg = _cfg()
    _refuse_at(ledger, clock, cfg, 0, hold_s=120.0)

    assert _held_at(ledger, clock, cfg, 119)
    assert not _held_at(ledger, clock, cfg, 121)


def test_a_zero_limit_holds_for_six_hours(ledger, clock):
    cfg = _cfg()
    _refuse_at(ledger, clock, cfg, 0, hold_s=float(SIX_HOURS))

    assert _held_at(ledger, clock, cfg, SIX_HOURS - 60)
    assert not _held_at(ledger, clock, cfg, SIX_HOURS + 60)


@pytest.mark.parametrize("bad", [0, -5, float("nan"), float("inf"), True, "120", None])
# (a huge integer is bounded, not rejected: see the next test)
def test_a_hold_value_that_is_not_a_positive_number_holds_nothing(ledger, clock, bad):
    cfg = _cfg()
    clock.at(0)
    ledger.record(cfg, replace(_refused(), rate_limit_hold_s=bad))
    assert _held_at(ledger, clock, cfg, 1) is False


def test_a_reported_hold_is_bounded_to_six_hours_in_the_ledger_too(ledger, clock):
    cfg = _cfg()
    _refuse_at(ledger, clock, cfg, 0, hold_s=10 * 24 * 3600.0)
    assert not _held_at(ledger, clock, cfg, SIX_HOURS + 60)

    other = _cfg("other")
    clock.at(0)
    ledger.record(other, replace(_refused(), rate_limit_hold_s=10**400))  # no OverflowError
    assert _held_at(ledger, clock, other, SIX_HOURS - 60)
    assert not _held_at(ledger, clock, other, SIX_HOURS + 60)


def test_a_success_ends_a_hold_the_headers_asked_for(ledger, clock):
    cfg = _cfg()
    _refuse_at(ledger, clock, cfg, 0, hold_s=3600.0)
    clock.at(10)
    ledger.record(cfg, _ok())  # an attempt already in flight came back good
    assert ledger.held(cfg) is False


def test_a_hold_the_headers_asked_for_leaves_the_doubling_length_alone(ledger, clock):
    cfg = _cfg()
    _refuse_at(ledger, clock, cfg, 0, 30, 70)  # by count: 900 s, until 970
    _refuse_at(ledger, clock, cfg, 970, hold_s=120.0)  # the deciding attempt

    # Doubled from 900 to 1800 (not derived from the 120 the header named).
    assert _held_at(ledger, clock, cfg, 970 + 1799)
    assert not _held_at(ledger, clock, cfg, 970 + 1800)


def test_a_shorter_later_header_does_not_shorten_a_hold_in_force(ledger, clock):
    cfg = _cfg()
    _refuse_at(ledger, clock, cfg, 0, hold_s=600.0)
    _refuse_at(ledger, clock, cfg, 1, hold_s=5.0)  # in flight, names less
    assert _held_at(ledger, clock, cfg, 599)


# ── scope: memory only, per model, per ledger ─────────────────────────


def test_the_state_file_is_byte_identical_after_holds_are_set(tmp_path, clock):
    """The hold is never persisted: a ledger that already has a state file
    leaves its bytes untouched while it sets a hold by count and by header."""
    path = tmp_path / "budget.json"
    counted = ProviderConfig(
        name="counted",
        provider_type="groq",
        model_id="m",
        is_free=True,
        rpm_limit=None,
        open_duration_s=120,
        rpd_limit=100,
    )
    ledger = DailyBudgetLedger(state_path=path, clock=clock)
    ledger.record(counted, _ok())  # a counted request, so the file exists
    before = path.read_bytes()

    cfg = _cfg()
    _refuse_at(ledger, clock, cfg, 0, 30, 70)
    _refuse_at(ledger, clock, counted, 71, hold_s=120.0)

    assert ledger.held(cfg) is True and ledger.held(counted) is True
    assert path.read_bytes() == before
    # And a new ledger on the same file (a restart) holds nothing.
    assert DailyBudgetLedger(state_path=path, clock=clock).held(cfg) is False


def test_a_ledger_that_does_not_persist_holds_and_writes_no_file(tmp_path, clock):
    path = tmp_path / "budget.json"
    ledger = DailyBudgetLedger(state_path=path, clock=clock, persist=False)
    cfg = _cfg()
    _refuse_at(ledger, clock, cfg, 0, 30, 70)

    assert ledger.held(cfg) is True
    assert not path.exists()


def test_a_hold_is_void_once_the_provider_points_at_another_model(ledger, clock):
    cfg = _cfg(model="old-model")
    _refuse_at(ledger, clock, cfg, 0, 30, 70)
    assert ledger.held(cfg) is True

    assert ledger.held(_cfg(model="new-model")) is False
    # The refusals were about the old model: the new one starts a fresh run.
    _refuse_at(ledger, clock, _cfg(model="new-model"), 80)
    assert ledger.held(_cfg(model="new-model")) is False


def test_the_kill_switch_turns_the_hold_off(ledger, clock, monkeypatch):
    cfg = _cfg()
    _refuse_at(ledger, clock, cfg, 0, 30, 70)
    assert ledger.held(cfg) is True

    monkeypatch.setenv("GENESIS_DAILY_BUDGET_DISABLED", "1")
    assert ledger.held(cfg) is False
    other = _cfg("other")
    _refuse_at(ledger, clock, other, 100, 130, 170)  # nothing is recorded either
    monkeypatch.delenv("GENESIS_DAILY_BUDGET_DISABLED")
    assert ledger.held(other) is False


# ── through the real Router ───────────────────────────────────────────


class _RecordingBus:
    """Minimal event-bus double implementing the emit contract the router uses."""

    def __init__(self):
        self.events = []

    async def emit(self, subsystem, severity, event_type, message, **details):
        self.events.append({"type": event_type, "message": message})


class _Delegate:
    """Answers each provider with a scripted result and counts the calls."""

    def __init__(self, results: dict[str, CallResult]):
        self.results = results
        self.calls: list[str] = []

    async def call(self, provider, model_id, messages, **kwargs):
        self.calls.append(provider)
        return self.results[provider]


def _router(providers, chain, delegate, *, ledger, bus=None):
    config = RoutingConfig(
        providers=providers,
        call_sites={"site": CallSiteConfig(id="site", chain=chain)},
        retry_profiles={
            "default": RetryPolicy(max_retries=0, base_delay_ms=1, jitter_pct=0.0),
        },
    )
    breakers = CircuitBreakerRegistry(providers, persist=False)
    router = Router(
        config=config,
        breakers=breakers,
        cost_tracker=NullCostTracker(),
        degradation=DegradationTracker(),
        delegate=delegate,
        daily_budget=ledger,
        event_bus=bus,
    )
    return router, breakers


@pytest.mark.asyncio
async def test_a_held_provider_gets_no_attempt_and_the_skip_names_the_hold(ledger, clock):
    """Three refusals at 0, 30 and 70 s: for the next 15 minutes the router
    skips the provider, says why, and then tries it exactly once."""
    cfg = _cfg()
    delegate = _Delegate({"refuser": _refused()})
    bus = _RecordingBus()
    router, _breakers = _router({"refuser": cfg}, ["refuser"], delegate, ledger=ledger, bus=bus)

    for second in (0, 30, 70):
        clock.at(second)
        await router.route_call("site", MESSAGES)
    assert delegate.calls == ["refuser"] * 3

    for second in (71, 400, 969):
        clock.at(second)
        result = await router.route_call("site", MESSAGES)
        assert result.success is False
    assert delegate.calls == ["refuser"] * 3  # no attempt while held
    skips = [e["message"] for e in bus.events if e["type"] == "all_exhausted"][-3:]
    assert len(skips) == 3 and all("refuser (rate-limit hold)" in m for m in skips)

    clock.at(970)
    await router.route_call("site", MESSAGES)
    assert delegate.calls == ["refuser"] * 4  # the deciding attempt


@pytest.mark.asyncio
async def test_a_held_provider_is_passed_over_for_the_next_in_the_chain(ledger, clock):
    providers = {"refuser": _cfg(), "healthy": _cfg("healthy")}
    delegate = _Delegate({"refuser": _refused(), "healthy": _ok()})
    router, _breakers = _router(providers, ["refuser", "healthy"], delegate, ledger=ledger)

    for second in (0, 30, 70):
        clock.at(second)
        await router.route_call("site", MESSAGES)
    delegate.calls.clear()

    clock.at(100)
    result = await router.route_call("site", MESSAGES)
    assert result.success is True and result.provider_used == "healthy"
    assert delegate.calls == ["healthy"]


@pytest.mark.asyncio
async def test_refusals_never_trip_the_breaker_and_other_failures_still_count(ledger, clock):
    providers = {"refuser": _cfg(), "down": _cfg("down")}
    delegate = _Delegate({"refuser": _refused(), "down": _failed(503)})
    router, breakers = _router(providers, ["refuser", "down"], delegate, ledger=ledger)

    for second in (0, 1, 2, 3, 4, 5, 6, 7, 8, 9):  # ten refusals inside ten seconds
        clock.at(second)
        await router.route_call("site", MESSAGES)

    assert delegate.calls.count("refuser") == 10  # a burst holds nothing
    refuser = breakers.get("refuser")
    assert refuser.consecutive_failures == 0 and refuser.state == ProviderState.CLOSED
    # A 503 is a health signal: it opened that provider's breaker as before.
    assert breakers.get("down").state == ProviderState.OPEN
    assert ledger.held(providers["down"]) is False  # and never a hold


@pytest.mark.asyncio
async def test_a_router_built_without_a_ledger_holds_nothing(clock):
    cfg = _cfg()
    delegate = _Delegate({"refuser": _refused(hold_s=3600.0)})
    router, _breakers = _router({"refuser": cfg}, ["refuser"], delegate, ledger=None)

    for _ in range(5):
        await router.route_call("site", MESSAGES)
    assert delegate.calls == ["refuser"] * 5


@pytest.mark.asyncio
async def test_a_held_provider_is_skipped_before_its_rate_gate(ledger, clock, monkeypatch):
    """The first check comes before the rate gate, so a held provider never
    makes a caller sleep for a slot it will not use. (The recheck after the
    gate would still skip it, but only after the wait.)"""
    cfg = _cfg()
    delegate = _Delegate({"refuser": _refused()})
    router, _breakers = _router({"refuser": cfg}, ["refuser"], delegate, ledger=ledger)
    _refuse_at(ledger, clock, cfg, 0, 30, 70)
    gate = AsyncMock()
    monkeypatch.setattr(router._rate_gates, "acquire", gate)

    clock.at(100)
    await router.route_call("site", MESSAGES)

    gate.assert_not_awaited()
    assert delegate.calls == []


@pytest.mark.asyncio
async def test_a_hold_started_while_a_caller_waits_at_the_rate_gate_is_honoured(
    ledger, clock, monkeypatch
):
    """The hold is rechecked after the rate gate: a caller that queued before
    the hold began must not resume into the provider after it has."""
    cfg = _cfg()
    delegate = _Delegate({"refuser": _refused()})
    bus = _RecordingBus()
    router, _breakers = _router({"refuser": cfg}, ["refuser"], delegate, ledger=ledger, bus=bus)

    async def _hold_begins_during_the_wait(_name):
        _refuse_at(ledger, clock, cfg, 0, 30, 70)

    monkeypatch.setattr(router._rate_gates, "acquire", _hold_begins_during_the_wait)
    result = await router.route_call("site", MESSAGES)

    assert result.success is False and delegate.calls == []
    assert "rate-limit hold (after rate gate)" in bus.events[-1]["message"]


# ── through the real delegate and litellm's own exception mapping ─────


def _mapped_429(provider_type: str, model: str, headers: dict[str, str]):
    """The exception litellm itself raises for a 429 carrying ``headers``."""
    import httpx
    import litellm
    import openai

    request = httpx.Request("POST", "https://provider.invalid/v1/chat/completions")
    response = httpx.Response(
        429,
        headers=headers,
        request=request,
        json={"error": {"message": "rate limited"}},
    )
    original = openai.RateLimitError("rate limited", response=response, body=None)
    try:
        litellm.exception_type(
            model=model,
            original_exception=original,
            custom_llm_provider=provider_type,
        )
    except litellm.RateLimitError as mapped:
        return mapped
    raise AssertionError("litellm did not map the 429 to RateLimitError")


async def _delegate_result(monkeypatch, headers: dict[str, str]) -> CallResult:
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    import litellm

    from genesis.routing.litellm_delegate import LiteLLMDelegate

    provider = ProviderConfig(
        name="test-provider",
        provider_type="mistral",
        model_id="mistral-medium-latest",
        is_free=True,
        rpm_limit=30,
        open_duration_s=120,
    )
    config = RoutingConfig(providers={"test-provider": provider}, call_sites={}, retry_profiles={})
    error = _mapped_429("mistral", "mistral/mistral-medium-latest", headers)
    monkeypatch.setattr(litellm, "acompletion", AsyncMock(side_effect=error))
    return await LiteLLMDelegate(config).call(
        "test-provider",
        "mistral-medium-latest",
        MESSAGES,
    )


@pytest.mark.asyncio
async def test_a_zero_limit_header_reaches_the_ledger_as_a_six_hour_hold(
    monkeypatch, ledger, clock
):
    result = await _delegate_result(monkeypatch, {"x-ratelimit-limit-req-minute": "0"})

    assert result.status_code == 429 and result.success is False
    assert result.rate_limit_hold_s == SIX_HOURS
    cfg = _cfg()
    clock.at(0)
    ledger.record(cfg, result)
    assert _held_at(ledger, clock, cfg, SIX_HOURS - 60)
    assert not _held_at(ledger, clock, cfg, SIX_HOURS + 60)


@pytest.mark.asyncio
async def test_a_retry_after_header_reaches_the_ledger_as_that_many_seconds(
    monkeypatch, ledger, clock
):
    result = await _delegate_result(monkeypatch, {"Retry-After": "120"})

    assert result.status_code == 429 and result.rate_limit_hold_s == 120.0
    cfg = _cfg()
    clock.at(0)
    ledger.record(cfg, result)
    assert _held_at(ledger, clock, cfg, 119)
    assert not _held_at(ledger, clock, cfg, 121)


@pytest.mark.asyncio
async def test_a_429_without_those_headers_names_no_hold(monkeypatch):
    result = await _delegate_result(monkeypatch, {"x-ratelimit-limit-requests": "30"})

    assert result.status_code == 429 and result.rate_limit_hold_s is None
