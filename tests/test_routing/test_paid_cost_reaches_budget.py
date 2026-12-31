"""A paid call's cost reaches the spend record and the budget gate (#6261).

The test that would have caught #6261: every unit test of the delegate passed
while paid OpenRouter calls were recorded as a known $0 and never reached
``cost_events``, so the daily limit could not see them. This drives the whole
path instead: a real ``Router``, ``CostTracker`` and ``LiteLLMDelegate``, with
only litellm's network call and price lookup stubbed.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from genesis.db.crud import budgets as budgets_crud
from genesis.db.crud import cost_events as cost_events_crud
from genesis.routing.circuit_breaker import CircuitBreakerRegistry
from genesis.routing.cost_tracker import CostTracker
from genesis.routing.degradation import DegradationTracker
from genesis.routing.litellm_delegate import LiteLLMDelegate
from genesis.routing.router import Router
from genesis.routing.types import (
    BudgetStatus,
    CallSiteConfig,
    ProviderConfig,
    RetryPolicy,
    RoutingConfig,
)


class _Bus:
    """Collects emitted events."""

    def __init__(self):
        self.events = []

    async def emit(self, *args, **kwargs):
        self.events.append((args, kwargs))


class _Profiles:
    def get(self, name):
        if name == "paid-profile":
            return SimpleNamespace(cost_per_mtok_in=0.80, cost_per_mtok_out=2.56)
        return None


def _response():
    usage = SimpleNamespace(prompt_tokens=1_000_000, completion_tokens=1_000_000)
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))],
        usage=usage,
    )


async def test_a_zero_priced_paid_call_is_recorded_and_trips_the_daily_limit(db):
    providers = {
        "paid": ProviderConfig(
            name="paid",
            provider_type="openrouter",
            model_id="vendor/model",
            is_free=False,
            rpm_limit=None,
            open_duration_s=120,
            profile="paid-profile",
        ),
    }
    config = RoutingConfig(
        providers=providers,
        call_sites={"site": CallSiteConfig(id="site", chain=["paid"])},
        retry_profiles={"default": RetryPolicy(max_retries=0)},
    )
    tracker = CostTracker(db)
    now = datetime.now(UTC).isoformat()
    await budgets_crud.create(
        db,
        id="daily-test",
        budget_type="daily",
        limit_usd=1.00,
        created_at=now,
        updated_at=now,
    )
    router = Router(
        config=config,
        breakers=CircuitBreakerRegistry(providers),
        cost_tracker=tracker,
        degradation=DegradationTracker(),
        delegate=LiteLLMDelegate(config, profile_registry=_Profiles()),
    )
    assert await tracker.check_budget() == BudgetStatus.UNDER_LIMIT

    with patch("genesis.routing.litellm_delegate.litellm") as mock_litellm:
        mock_litellm.acompletion = AsyncMock(return_value=_response())
        mock_litellm.completion_cost.return_value = 0.0  # litellm's price-less match
        result = await router.route_call("site", [{"role": "user", "content": "Hi"}])

    assert result.success
    # 1M in + 1M out at the profile's 0.80 / 2.56 per MTok.
    assert abs(await cost_events_crud.sum_cost(db) - 3.36) < 1e-9
    assert await tracker.check_budget() == BudgetStatus.EXCEEDED


async def test_a_paid_call_with_no_price_and_no_profile_is_still_recorded(db):
    """No price from litellm and no profile: the cost is unknown, and the router
    still writes a cost_events row (cost_known 0) and raises provider.cost_unknown,
    so the call is visible instead of silently free."""
    providers = {
        "paid": ProviderConfig(
            name="paid", provider_type="openrouter", model_id="vendor/model",
            is_free=False, rpm_limit=None, open_duration_s=120, profile="missing",
        ),
    }
    config = RoutingConfig(
        providers=providers,
        call_sites={"site": CallSiteConfig(id="site", chain=["paid"])},
        retry_profiles={"default": RetryPolicy(max_retries=0)},
    )
    bus = _Bus()
    router = Router(
        config=config,
        breakers=CircuitBreakerRegistry(providers),
        cost_tracker=CostTracker(db),
        degradation=DegradationTracker(),
        delegate=LiteLLMDelegate(config, profile_registry=_Profiles()),
        event_bus=bus,
    )
    with patch("genesis.routing.litellm_delegate.litellm") as mock_litellm:
        mock_litellm.acompletion = AsyncMock(return_value=_response())
        mock_litellm.completion_cost.return_value = 0.0
        result = await router.route_call("site", [{"role": "user", "content": "Hi"}])

    assert result.success
    cursor = await db.execute("SELECT cost_usd, cost_known FROM cost_events WHERE provider = 'paid'")
    assert [tuple(r) for r in await cursor.fetchall()] == [(0.0, 0)]
    assert any("provider.cost_unknown" in args for args, _ in bus.events)
