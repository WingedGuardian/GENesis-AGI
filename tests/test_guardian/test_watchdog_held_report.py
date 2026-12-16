"""The watchdog reports a Guardian question or Deny held while Genesis runs.

A Guardian approval question persists across checks, and the owner's Deny holds
for the outage. Both are right while Genesis is down. If Genesis's server is
running (this watchdog runs inside it) yet the Guardian has held one for over
six hours, the Guardian is misjudging Genesis; the owner is told once per hold,
with the fix for that case: a held question is stood down by a Guardian pause,
a held Deny means a Guardian signal disagrees, so the Sentinel investigates.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from genesis.guardian.watchdog import GuardianWatchdog

pytestmark = pytest.mark.asyncio


def _iso(hours_ago: float) -> str:
    return (datetime.now(UTC) - timedelta(hours=hours_ago)).isoformat()


def _watchdog(status: dict):
    remote = AsyncMock()
    remote.status = AsyncMock(return_value=status)
    pipeline = MagicMock(submit_raw=AsyncMock())
    w = GuardianWatchdog(remote, event_bus=None, outreach_pipeline=pipeline)
    sentinel = MagicMock(escalate_direct=AsyncMock())
    w.set_sentinel(sentinel)
    return w, remote, pipeline, sentinel


def _sent(pipeline) -> list[str]:
    return [c.args[0] for c in pipeline.submit_raw.await_args_list]


async def test_a_question_held_over_six_hours_is_reported_once_with_the_pause_fix():
    outage = _iso(7)
    w, _, pipeline, sentinel = _watchdog(
        {
            "current_state": "confirmed_dead",
            "first_failure_at": outage,
            "open_gate": {"stage": "gate1", "nonce": "0123456789ab"},
        },
    )
    await w._held.check()
    w._held.last_check = None  # next tick, past the interval
    await w._held.check()
    sent = _sent(pipeline)
    assert len(sent) == 1
    assert "pause the Guardian" in sent[0]
    sentinel.escalate_direct.assert_not_called()


async def test_a_deny_held_over_six_hours_names_its_signals_and_calls_the_sentinel():
    outage = _iso(8)
    w, _, pipeline, sentinel = _watchdog(
        {
            "current_state": "confirmed_dead",
            "first_failure_at": outage,
            "denied_incident": outage,
            "denied_signals": ["http_probe"],
        },
    )
    await w._held.check()
    import asyncio

    await asyncio.sleep(0)
    sent = _sent(pipeline)
    assert len(sent) == 1 and "http_probe" in sent[0]
    sentinel.escalate_direct.assert_awaited_once()
    assert sentinel.escalate_direct.await_args.kwargs["trigger_source"] == "guardian_deny_held"


async def test_a_hold_under_six_hours_is_not_reported():
    w, _, pipeline, _ = _watchdog(
        {
            "current_state": "confirmed_dead",
            "first_failure_at": _iso(5),
            "open_gate": {"stage": "gate1"},
        },
    )
    await w._held.check()
    assert _sent(pipeline) == []


async def test_a_deny_from_an_earlier_outage_is_not_a_hold():
    w, _, pipeline, sentinel = _watchdog(
        {
            "current_state": "confirmed_dead",
            "first_failure_at": _iso(7),
            "denied_incident": _iso(30),
        },
    )
    await w._held.check()
    assert _sent(pipeline) == []
    sentinel.escalate_direct.assert_not_called()


async def test_a_new_outage_re_arms_the_report():
    w, remote, pipeline, _ = _watchdog(
        {
            "current_state": "confirmed_dead",
            "first_failure_at": _iso(7),
            "open_gate": {"stage": "gate1"},
        },
    )
    await w._held.check()
    remote.status.return_value = {
        "current_state": "confirmed_dead",
        "first_failure_at": _iso(6.5),
        "open_gate": {"stage": "gate1"},
    }
    w._held.last_check = None
    await w._held.check()
    assert len(_sent(pipeline)) == 2


async def test_status_is_read_at_most_every_ten_minutes():
    w, remote, _, _ = _watchdog({"current_state": "healthy"})
    await w._held.check()
    await w._held.check()
    assert remote.status.await_count == 1


async def test_an_unreadable_status_reports_nothing_and_never_raises():
    w, remote, pipeline, _ = _watchdog({})
    remote.status.side_effect = RuntimeError("ssh down")
    await w._held.check()
    assert _sent(pipeline) == []


async def test_the_check_runs_on_a_healthy_heartbeat_tick():
    """The point of the report: G1a keeps the heartbeat fresh while a question
    is open, so the check must not sit behind the stale-heartbeat path."""
    from unittest.mock import patch

    from genesis.observability.health import ProbeResult, ProbeStatus

    w, remote, pipeline, _ = _watchdog(
        {
            "current_state": "confirmed_dead",
            "first_failure_at": _iso(7),
            "open_gate": {"stage": "gate1"},
        },
    )
    w._check_code_drift = AsyncMock()
    healthy = ProbeResult(
        name="guardian",
        status=ProbeStatus.HEALTHY,
        latency_ms=1.0,
        checked_at=datetime.now(UTC).isoformat(),
        details={},
    )
    with patch("genesis.observability.health.probe_guardian", return_value=healthy):
        await w.check_and_recover()
    assert len(_sent(pipeline)) == 1


async def test_two_holds_get_distinct_topics_so_outreach_dedup_keeps_both():
    """outreach dedups guardian_alert by topic (24 h): each outage's report must
    carry its own topic, while a repeat of one hold keeps the same topic."""
    w, remote, pipeline, _ = _watchdog(
        {"current_state": "confirmed_dead", "first_failure_at": _iso(7),
         "open_gate": {"stage": "gate1"}},
    )
    await w._held.check()
    remote.status.return_value = {"current_state": "confirmed_dead",
                                  "first_failure_at": _iso(6.5),
                                  "open_gate": {"stage": "gate1"}}
    w._held.last_check = None
    await w._held.check()
    topics = [c.args[1].topic for c in pipeline.submit_raw.await_args_list]
    assert len(topics) == 2 and topics[0] != topics[1]


async def test_a_question_is_aged_from_when_it_was_sent_not_from_the_outage():
    w, _, pipeline, _ = _watchdog(
        {"current_state": "confirmed_dead", "first_failure_at": _iso(9),
         "open_gate": {"stage": "gate2", "sent_at": _iso(2), "failing": ["health_api"]}},
    )
    await w._held.check()
    assert _sent(pipeline) == []


async def test_a_record_that_is_not_a_question_is_not_reported_as_one():
    for stage in ("diagnosing", "executing"):
        w, _, pipeline, _ = _watchdog(
            {"current_state": "confirmed_dead", "first_failure_at": _iso(9),
             "open_gate": {"stage": stage}},
        )
        await w._held.check()
        assert _sent(pipeline) == [], stage


async def test_the_question_report_names_the_failing_signals():
    w, _, pipeline, _ = _watchdog(
        {"current_state": "confirmed_dead", "first_failure_at": _iso(8),
         "open_gate": {"stage": "gate1", "sent_at": _iso(7.5),
                       "failing": ["health_api", "log_freshness"]}},
    )
    await w._held.check()
    assert "health_api, log_freshness" in _sent(pipeline)[0]


async def test_a_failed_hand_off_is_reported_again_at_the_next_interval():
    w, _, pipeline, _ = _watchdog(
        {"current_state": "confirmed_dead", "first_failure_at": _iso(7),
         "open_gate": {"stage": "gate1"}},
    )
    pipeline.submit_raw.side_effect = [RuntimeError("outreach down"), None]
    await w._held.check()
    w._held.last_check = None
    await w._held.check()
    assert pipeline.submit_raw.await_count == 2


async def test_a_deny_report_without_a_sentinel_says_so():
    outage = _iso(8)
    w, _, pipeline, _ = _watchdog(
        {"current_state": "confirmed_dead", "first_failure_at": outage,
         "denied_incident": outage, "denied_signals": ["http_probe"]},
    )
    w.set_sentinel(None)
    await w._held.check()
    assert "Sentinel is not running" in _sent(pipeline)[0]


def _held_deny():
    outage = _iso(8)
    return {"current_state": "confirmed_dead", "first_failure_at": outage,
            "denied_incident": outage, "denied_signals": ["http_probe"]}


async def _next_interval(w):
    import asyncio

    await asyncio.sleep(0)
    await asyncio.sleep(0)
    w._held.last_check = None
    await w._held.check()
    await asyncio.sleep(0)
    await asyncio.sleep(0)


async def test_a_sentinel_that_refuses_the_deny_investigation_is_asked_again_without_a_second_message():
    w, _, pipeline, sentinel = _watchdog(_held_deny())
    sentinel.escalate_direct.side_effect = [
        MagicMock(dispatched=False, parked=False, reason="another session is running"),
        MagicMock(dispatched=True),
    ]
    await w._held.check()
    await _next_interval(w)
    await _next_interval(w)
    assert sentinel.escalate_direct.await_count == 2
    assert len(_sent(pipeline)) == 1


async def test_an_accepted_deny_investigation_is_not_requested_again():
    w, _, pipeline, sentinel = _watchdog(_held_deny())
    sentinel.escalate_direct.return_value = MagicMock(dispatched=True)
    await w._held.check()
    await _next_interval(w)
    assert sentinel.escalate_direct.await_count == 1
    assert len(_sent(pipeline)) == 1


async def test_a_deny_investigation_still_running_is_not_requested_twice():
    import asyncio

    w, _, _, sentinel = _watchdog(_held_deny())
    gate = asyncio.Event()

    async def slow(**_kwargs):
        await gate.wait()
        return MagicMock(dispatched=True)

    sentinel.escalate_direct.side_effect = slow
    await w._held.check()
    await _next_interval(w)
    assert sentinel.escalate_direct.await_count == 1
    gate.set()
    await asyncio.sleep(0)


async def test_a_request_parked_for_the_owners_approval_is_not_asked_again():
    from genesis.sentinel.dispatcher import SentinelResult

    w, _, pipeline, sentinel = _watchdog(_held_deny())
    sentinel.escalate_direct.return_value = SentinelResult(
        dispatched=False, parked=True, reason="Dispatch approval pending: held Deny"
    )
    await w._held.check()
    await _next_interval(w)
    await _next_interval(w)
    assert sentinel.escalate_direct.await_count == 1
    assert len(_sent(pipeline)) == 1


async def test_the_sentinel_request_reason_is_the_same_at_every_ask_for_one_hold():
    w, remote, _, sentinel = _watchdog(_held_deny())
    sentinel.escalate_direct.return_value = MagicMock(dispatched=False, parked=False)
    await w._held.check()
    status = dict(remote.status.return_value)
    w._held.last_check = None
    await _next_interval(w)
    reasons = {c.kwargs["reason"] for c in sentinel.escalate_direct.await_args_list}
    assert sentinel.escalate_direct.await_count == 2
    assert len(reasons) == 1
    reason = reasons.pop()
    # The approval key hashes the reason: an hour count would make each later
    # ask a new approval for the same investigation.
    assert status["first_failure_at"] in reason
    assert " h while" not in reason


def _result(status):
    """What submit_raw really returns: an OutreachResult carrying the status."""
    from genesis.outreach.types import OutreachResult

    return OutreachResult(outreach_id="o1", status=status, channel="telegram", message_content="")


async def test_a_failed_send_is_retried_and_owned_by_the_report_alone():
    """FAILED means outreach did not deliver; the report sends with
    defer_retry=False so its own next-interval retry is the only one."""
    from genesis.outreach.types import OutreachStatus

    w, _, pipeline, _ = _watchdog(
        {"current_state": "confirmed_dead", "first_failure_at": _iso(7),
         "open_gate": {"stage": "gate1"}},
    )
    pipeline.submit_raw.side_effect = [_result(OutreachStatus.FAILED), _result(OutreachStatus.DELIVERED)]
    await w._held.check()
    assert w._held.reported_key is None
    request = pipeline.submit_raw.await_args_list[0].args[1]
    assert request.defer_retry is False
    w._held.last_check = None
    await w._held.check()
    assert pipeline.submit_raw.await_count == 2
    assert w._held.reported_key is not None


async def test_a_deduplicated_send_counts_as_reported():
    from genesis.outreach.types import OutreachStatus

    w, _, pipeline, _ = _watchdog(
        {"current_state": "confirmed_dead", "first_failure_at": _iso(7),
         "open_gate": {"stage": "gate1"}},
    )
    pipeline.submit_raw.return_value = _result(OutreachStatus.REJECTED)
    await w._held.check()
    assert w._held.reported_key is not None


async def test_other_guardian_alerts_keep_the_deferred_retry():
    w, _, pipeline, _ = _watchdog({})
    await w._alert_user(topic="t", context="c", source_id="s")
    assert pipeline.submit_raw.await_args.args[1].defer_retry is True
