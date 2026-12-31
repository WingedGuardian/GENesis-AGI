"""Continuous-window accounting across an SDK session."""

import pytest
from claude_agent_sdk import ResultMessage

from genesis.cc.window_usage import WindowUsageTracker, context_occupancy


def _result(uuid, cost, *, subtype="success", usage=None):
    return ResultMessage(
        subtype=subtype, duration_ms=10, duration_api_ms=10, is_error=subtype != "success",
        num_turns=1, session_id="fixture", total_cost_usd=cost, usage=usage, uuid=uuid,
    )


def test_usage_distinguishes_per_result_tokens_from_cumulative_cost():
    tracker = WindowUsageTracker(cumulative_cost=True)
    result = _result("result1", 0.25, usage={
        "input_tokens": 10, "output_tokens": 3, "cache_read_input_tokens": 5,
        "cache_creation_input_tokens": 4, "cache_creation": {"ephemeral_1h_input_tokens": 4},
    })
    usage = tracker.summarize([result])
    assert (usage.cost_usd, usage.context_tokens, usage.output_tokens, usage.cache_ttl_bucket) == (
        0.25, 19, 3, "1h",
    )
    assert tracker.summarize([_result("result2", 0.75)]).cost_usd == 0.5
    lost = tracker.summarize([_result("crash", 0, subtype="error_during_execution")])
    assert lost.cost_usd is None
    assert lost.context_tokens is None
    assert tracker.summarize([_result("result3", 1.0)]).cost_usd == 0.25


def test_non_cumulative_cost_and_mixed_cache_buckets():
    tracker = WindowUsageTracker(cumulative_cost=False)
    first = _result("first", 0.25, usage={
        "cache_creation": {"ephemeral_5m_input_tokens": 1, "ephemeral_1h_input_tokens": 8},
    })
    second = _result("second", 0.5)
    result = tracker.summarize([first, second])
    assert result.cost_usd == 0.75
    assert result.cache_ttl_bucket is None
    assert tracker.summarize([_result("third", 0.125)]).cost_usd == 0.125


_FULL = {"input_tokens": 5, "cache_read_input_tokens": 7, "cache_creation_input_tokens": 11}


@pytest.mark.parametrize(("usage", "expected"), [
    (_FULL, 23),
    (None, None),
    ({"input_tokens": 5, "cache_read_input_tokens": 7}, None),
    ({**_FULL, "input_tokens": True}, None),
    ({**_FULL, "cache_read_input_tokens": -1}, None),
    ({**_FULL, "cache_creation_input_tokens": 1.5}, None),
])
def test_context_occupancy_reads_one_complete_request(usage, expected):
    assert context_occupancy(usage) == expected
