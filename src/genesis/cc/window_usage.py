"""Account for results from one persistent Claude Code process."""

from __future__ import annotations

import math
from dataclasses import dataclass

from claude_agent_sdk import ResultMessage


@dataclass(frozen=True)
class WindowUsage:
    cost_usd: float | None
    input_tokens: int | None
    output_tokens: int | None
    cache_read_tokens: int | None
    cache_creation_tokens: int | None
    cache_ttl_bucket: str | None

    @property
    def context_tokens(self) -> int | None:
        values = (self.input_tokens, self.cache_read_tokens, self.cache_creation_tokens)
        if any(value is None for value in values):
            return None
        return sum(value for value in values if value is not None)


class WindowUsageTracker:
    def __init__(self, *, cumulative_cost: bool) -> None:
        self._cumulative_cost = cumulative_cost
        self._last_cost = 0.0

    def summarize(self, results: list[ResultMessage]) -> WindowUsage:
        """Account for distinct results and keep the last trustworthy cost on a crash."""
        costs = [result.total_cost_usd for result in results if _valid_cost(result)]
        if self._cumulative_cost and costs:
            current = max(cost for cost in costs if cost is not None)
            if current < self._last_cost:
                raise RuntimeError("Claude Code changed the window cost baseline")
            delta = current - self._last_cost
            self._last_cost = current
        else:
            delta = sum(cost for cost in costs if cost is not None) if costs else None

        usage = [
            result.usage for result in results
            if result.usage is not None
            and not (result.subtype == "error_during_execution" and result.total_cost_usd == 0)
        ]

        def tokens(key: str) -> int | None:
            values = [row[key] for row in usage if type(row.get(key)) is int and row[key] >= 0]
            return sum(values) if values else None

        buckets = {
            bucket for row in usage if isinstance(details := row.get("cache_creation"), dict)
            for bucket in ("5m", "1h")
            if type(amount := details.get(f"ephemeral_{bucket}_input_tokens")) is int and amount > 0
        }
        return WindowUsage(
            delta, tokens("input_tokens"), tokens("output_tokens"),
            tokens("cache_read_input_tokens"), tokens("cache_creation_input_tokens"),
            next(iter(buckets)) if len(buckets) == 1 else None,
        )


def context_occupancy(usage: dict | None) -> int | None:
    """The prompt size of one model request, from that request's own usage."""
    if not isinstance(usage, dict):
        return None
    values = [usage.get(key) for key in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")]
    if any(type(value) is not int or value < 0 for value in values):
        return None
    return sum(values)


def _valid_cost(result: ResultMessage) -> bool:
    cost = result.total_cost_usd
    return (
        cost is not None
        and math.isfinite(cost)
        and cost >= 0
        and not (result.subtype == "error_during_execution" and cost == 0)
    )
