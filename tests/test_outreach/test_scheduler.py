"""Tests for outreach scheduler."""

from unittest.mock import AsyncMock, patch

import aiosqlite
import pytest

from genesis.db.schema import create_all_tables
from genesis.outreach.config import OutreachConfig, QuietHours
from genesis.outreach.scheduler import OutreachScheduler
from genesis.outreach.types import OutreachCategory, OutreachRequest, OutreachResult, OutreachStatus


@pytest.fixture
def config():
    return OutreachConfig(
        quiet_hours=QuietHours(start="22:00", end="07:00"),
        channel_preferences={"default": "telegram"},
        thresholds={"blocker": 0.0, "alert": 0.3, "surplus": 0.7, "digest": 0.0},
        max_daily=5,
        surplus_daily=1,
        content_daily=3,
        notification_daily=10,
        morning_report_time="07:00",
        engagement_timeout_hours=24,
        engagement_poll_minutes=60,
    )


@pytest.fixture
async def db():
    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = aiosqlite.Row
    await create_all_tables(conn)
    yield conn
    await conn.close()


def test_scheduler_creates(config):
    pipeline = AsyncMock()
    morning = AsyncMock()
    engagement = AsyncMock()
    import unittest.mock

    mock_db = unittest.mock.MagicMock()
    scheduler = OutreachScheduler(pipeline, morning, engagement, config, mock_db)
    assert scheduler is not None


@pytest.mark.asyncio
async def test_surplus_job_picks_best_insight(config, db):
    await db.execute(
        "INSERT INTO surplus_insights (id, content, source_task_type, generating_model, "
        "drive_alignment, confidence, created_at, ttl, promotion_status) VALUES "
        "(?, ?, ?, ?, ?, ?, datetime('now'), datetime('now', '+24 hours'), 'pending')",
        ("si-1", "Great insight", "upgrade_user", "gemini", "cooperation", 0.9),
    )
    await db.commit()

    pipeline = AsyncMock()
    morning = AsyncMock()
    engagement = AsyncMock()
    scheduler = OutreachScheduler(pipeline, morning, engagement, config, db)

    await scheduler._surplus_outreach_job()
    pipeline.submit.assert_called_once()
    call_req = pipeline.submit.call_args[0][0]
    assert call_req.labeled_surplus is True


@pytest.mark.asyncio
async def test_morning_report_job(config, db):
    pipeline = AsyncMock()
    morning = AsyncMock()
    morning.generate.return_value = OutreachRequest(
        category=OutreachCategory.DIGEST,
        topic="Morning Report",
        context="Content",
        salience_score=0.0,
        signal_type="morning_report",
    )
    engagement = AsyncMock()
    scheduler = OutreachScheduler(pipeline, morning, engagement, config, db)

    await scheduler._morning_report_job()
    pipeline.submit.assert_called_once()


@pytest.mark.asyncio
async def test_engagement_poll_job(config, db):
    pipeline = AsyncMock()
    morning = AsyncMock()
    engagement = AsyncMock()
    engagement.check_timeouts.return_value = 0
    scheduler = OutreachScheduler(pipeline, morning, engagement, config, db)

    await scheduler._engagement_poll_job()
    engagement.check_timeouts.assert_called_once_with(timeout_hours=24)


# ── Health check job tests ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_health_check_no_alerts_no_send(config, db):
    """When no immediate-escalation alerts fire, pipeline is not called."""
    pipeline = AsyncMock()
    morning = AsyncMock()
    engagement = AsyncMock()
    scheduler = OutreachScheduler(pipeline, morning, engagement, config, db)

    with patch(
        "genesis.outreach.health_outreach.HealthOutreachBridge.check_and_generate",
        new_callable=AsyncMock,
        return_value=[],
    ):
        await scheduler._health_check_job()

    pipeline.submit_raw.assert_not_called()
    pipeline.submit.assert_not_called()


@pytest.mark.asyncio
async def test_health_check_batches_into_one_message(config, db):
    """Multiple immediate alerts should be batched into one submit_raw call."""
    pipeline = AsyncMock()
    pipeline.submit_raw.return_value = OutreachResult(
        outreach_id="test-id",
        status=OutreachStatus.DELIVERED,
        channel="telegram",
        message_content="batched",
        delivery_id="tg-123",
    )
    morning = AsyncMock()
    engagement = AsyncMock()
    scheduler = OutreachScheduler(pipeline, morning, engagement, config, db)

    mock_requests = [
        OutreachRequest(
            category=OutreachCategory.BLOCKER,
            topic="Infrastructure Alert: infra:tmpfs_low",
            context="/tmp at 5% free",
            salience_score=1.0,
            signal_type="health_alert",
            source_id="infra:tmpfs_low",
        ),
        OutreachRequest(
            category=OutreachCategory.BLOCKER,
            topic="Infrastructure Alert: infra:container_memory_high",
            context="Container memory at 93%",
            salience_score=1.0,
            signal_type="health_alert",
            source_id="infra:container_memory_high",
        ),
    ]

    with patch(
        "genesis.outreach.health_outreach.HealthOutreachBridge.check_and_generate",
        new_callable=AsyncMock,
        return_value=mock_requests,
    ):
        await scheduler._health_check_job()

    # Should be ONE submit_raw call, not two submit calls
    pipeline.submit_raw.assert_called_once()
    pipeline.submit.assert_not_called()

    # The batched text should contain both alert messages
    batched_text = pipeline.submit_raw.call_args[0][0]
    assert "/tmp at 5% free" in batched_text
    assert "Container memory at 93%" in batched_text
    assert "INFRASTRUCTURE ALERT" in batched_text
    assert "2 critical alert(s)" in batched_text


@pytest.mark.asyncio
async def test_health_check_single_alert_still_batches(config, db):
    """Even a single alert goes through submit_raw (not submit)."""
    pipeline = AsyncMock()
    pipeline.submit_raw.return_value = OutreachResult(
        outreach_id="test-id",
        status=OutreachStatus.DELIVERED,
        channel="telegram",
        message_content="single",
        delivery_id="tg-456",
    )
    morning = AsyncMock()
    engagement = AsyncMock()
    scheduler = OutreachScheduler(pipeline, morning, engagement, config, db)

    mock_requests = [
        OutreachRequest(
            category=OutreachCategory.BLOCKER,
            topic="Infrastructure Alert: infra:tmpfs_low",
            context="/tmp at 3% free",
            salience_score=1.0,
            signal_type="health_alert",
            source_id="infra:tmpfs_low",
        ),
    ]

    with patch(
        "genesis.outreach.health_outreach.HealthOutreachBridge.check_and_generate",
        new_callable=AsyncMock,
        return_value=mock_requests,
    ):
        await scheduler._health_check_job()

    pipeline.submit_raw.assert_called_once()
    batched_text = pipeline.submit_raw.call_args[0][0]
    assert "/tmp at 3% free" in batched_text
    assert "1 critical alert(s)" in batched_text


# ── _drain_pending_job: terminal handling + thread routing + age cap ────────


def _drain_pipeline(status):
    pipeline = AsyncMock()
    result = OutreachResult(
        outreach_id="o",
        status=status,
        channel="email",
        message_content="",
    )
    pipeline.submit = AsyncMock(return_value=result)
    pipeline.submit_urgent = AsyncMock(return_value=result)
    return pipeline


async def _remaining(db):
    """Rows still eligible for the next drain (delivered=0)."""
    from genesis.db.crud import pending_outreach

    return await pending_outreach.drain(db, now="2999-01-01T00:00:00+00:00")


@pytest.mark.asyncio
async def test_drain_reconstructs_request_with_thread_and_recipient(config, db):
    """A queued email row must rebuild an OutreachRequest carrying its thread_id
    + validated_recipient — so _deliver routes to the real recipient, not self."""
    from genesis.db.crud import pending_outreach

    await pending_outreach.enqueue(
        db,
        message="follow up",
        category="notification",
        channel="email",
        thread_id="t1",
        validated_recipient="real@prospect.com",
    )
    pipeline = _drain_pipeline(OutreachStatus.DELIVERED)
    scheduler = OutreachScheduler(pipeline, AsyncMock(), AsyncMock(), config, db)

    await scheduler._drain_pending_job()

    pipeline.submit.assert_called_once()
    req = pipeline.submit.call_args[0][0]
    assert req.thread_id == "t1"
    assert req.validated_recipient == "real@prospect.com"
    # The queue holds already-final agent messages (outreach_send bridge path);
    # they must be delivered VERBATIM, never run back through the LLM drafter.
    assert req.verbatim is True


@pytest.mark.parametrize("subject", ["Try Genesis", None])
@pytest.mark.asyncio
async def test_drain_carries_a_queued_emails_own_subject(config, db, subject):
    """A queued email's subject rides the queue into the rebuilt request. With
    none, the request has none, and the pipeline writes one; the subject is
    never rebuilt from the message text."""
    from genesis.db.crud import pending_outreach

    await pending_outreach.enqueue(
        db,
        message="Try Genesis\n\nIt remembers everything.",
        category="notification",
        channel="email",
        validated_recipient="real@prospect.com",
        email_subject=subject,
    )
    pipeline = _drain_pipeline(OutreachStatus.DELIVERED)
    scheduler = OutreachScheduler(pipeline, AsyncMock(), AsyncMock(), config, db)

    await scheduler._drain_pending_job()

    req = pipeline.submit.call_args[0][0]
    assert req.email_subject == subject
    assert req.context == "Try Genesis\n\nIt remembers everything."


@pytest.mark.asyncio
async def test_drain_carries_the_discord_subchannel_as_recipient(config, db):
    """A queued Discord SUB-CHANNEL row must reach the pipeline as the discord
    ADAPTER plus the sub-channel as the recipient override.

    This is the half a live send caught rather than a test. The drain maps
    "announcements" → channel="discord" so the adapter resolves; without also
    setting target_chat_id, _deliver falls through to
    `self._recipients["discord"]` (OUTREACH_RECIPIENT_DISCORD, default
    "dev-discussion") and the webhook adapter USED to fall back to the default
    webhook rather than failing — so a release announcement posted to the dev
    channel and reported success.

    Until this test existed, scheduler.py's target_chat_id line had NO coverage:
    every other Discord test in the suite stubs `pipeline.submit` on the LIVE
    path (outreach_send), so the drain path was asserted nowhere.
    """
    from genesis.db.crud import pending_outreach

    await pending_outreach.enqueue(
        db, message="v3.0b18 is out", category="notification", channel="announcements",
    )
    pipeline = _drain_pipeline(OutreachStatus.DELIVERED)
    scheduler = OutreachScheduler(pipeline, AsyncMock(), AsyncMock(), config, db)

    await scheduler._drain_pending_job()

    pipeline.submit.assert_called_once()
    req = pipeline.submit.call_args[0][0]
    assert req.channel == "discord", "must route through the discord ADAPTER"
    assert req.target_chat_id == "announcements", (
        "the sub-channel must ride as the recipient override — without it the "
        "drained send lands in OUTREACH_RECIPIENT_DISCORD (default dev-discussion)"
    )


@pytest.mark.asyncio
async def test_drain_leaves_a_non_discord_channel_untouched(config, db):
    """The discord branch must not rewrite telegram/email rows.

    Guards the opposite direction of the test above: a mapping applied too
    broadly would give every queued row a target_chat_id, which on TELEGRAM is a
    numeric chat id and would redirect owner messages to a bogus chat.
    """
    from genesis.db.crud import pending_outreach

    await pending_outreach.enqueue(
        db, message="ping", category="notification", channel="telegram",
    )
    pipeline = _drain_pipeline(OutreachStatus.DELIVERED)
    scheduler = OutreachScheduler(pipeline, AsyncMock(), AsyncMock(), config, db)

    await scheduler._drain_pending_job()

    req = pipeline.submit.call_args[0][0]
    assert req.channel == "telegram"
    assert req.target_chat_id is None


@pytest.mark.asyncio
async def test_drain_delivers_verbatim_on_urgent_path(config, db):
    """High-urgency queued rows go through submit_urgent — which must ALSO
    receive verbatim=True so the drafter never rewrites the stored message."""
    from genesis.db.crud import pending_outreach

    await pending_outreach.enqueue(
        db,
        message="Deploy #1234 rolled back to 5ad2bff6.",
        category="notification",
        channel="telegram",
        urgency="high",
    )
    pipeline = _drain_pipeline(OutreachStatus.DELIVERED)
    scheduler = OutreachScheduler(pipeline, AsyncMock(), AsyncMock(), config, db)

    await scheduler._drain_pending_job()

    pipeline.submit_urgent.assert_called_once()
    assert pipeline.submit_urgent.call_args[0][0].verbatim is True


@pytest.mark.asyncio
async def test_drain_held_is_terminal_not_retried(config, db):
    """HELD = handed off to the gate's approval queue; the queue row is done.
    Re-submitting every cycle is exactly the spam multiplier we are killing."""
    from genesis.db.crud import pending_outreach

    await pending_outreach.enqueue(
        db,
        message="x",
        category="notification",
        channel="email",
    )
    pipeline = _drain_pipeline(OutreachStatus.HELD)
    scheduler = OutreachScheduler(pipeline, AsyncMock(), AsyncMock(), config, db)

    await scheduler._drain_pending_job()

    assert await _remaining(db) == []  # marked delivered, not retried


@pytest.mark.asyncio
async def test_drain_ignored_is_terminal(config, db):
    from genesis.db.crud import pending_outreach

    await pending_outreach.enqueue(
        db,
        message="x",
        category="notification",
        channel="email",
    )
    pipeline = _drain_pipeline(OutreachStatus.IGNORED)
    scheduler = OutreachScheduler(pipeline, AsyncMock(), AsyncMock(), config, db)

    await scheduler._drain_pending_job()

    assert await _remaining(db) == []


@pytest.mark.asyncio
async def test_drain_rejected_is_retried(config, db):
    """A transient governance rejection (e.g. quiet_hours) stays queued."""
    from genesis.db.crud import pending_outreach

    await pending_outreach.enqueue(
        db,
        message="x",
        category="notification",
        channel="telegram",
    )
    pipeline = _drain_pipeline(OutreachStatus.REJECTED)
    scheduler = OutreachScheduler(pipeline, AsyncMock(), AsyncMock(), config, db)

    await scheduler._drain_pending_job()

    assert len(await _remaining(db)) == 1  # still pending for next cycle


@pytest.mark.asyncio
async def test_drain_ages_out_perpetually_stuck_row(config, db):
    """A row that never reaches a terminal status must be dropped after 24h
    instead of looping forever (the churn that locked the DB)."""
    from datetime import UTC, datetime, timedelta

    old = (datetime.now(UTC) - timedelta(hours=25)).isoformat()
    await db.execute(
        "INSERT INTO pending_outreach (id, message, category, channel, urgency, "
        "created_at, delivered) VALUES ('old1', 'x', 'notification', 'telegram', "
        "'low', ?, 0)",
        (old,),
    )
    await db.commit()
    pipeline = _drain_pipeline(OutreachStatus.REJECTED)
    scheduler = OutreachScheduler(pipeline, AsyncMock(), AsyncMock(), config, db)

    await scheduler._drain_pending_job()

    pipeline.submit.assert_not_called()  # aged out BEFORE re-submitting
    assert await _remaining(db) == []  # dropped


@pytest.mark.asyncio
async def test_drain_preserves_future_scheduled_reminder_at_due_time(config, db):
    """A reminder scheduled far ahead (enqueued 30h ago, deliver_after just now)
    must NOT be aged out when it finally becomes due — the retry cap ages from
    deliver_after, not created_at. Before the fix, "remind me next week" was
    silently dropped at delivery time. (Voice remind, PR #1236.)"""
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    created = (now - timedelta(hours=30)).isoformat()  # enqueued 30h ago
    due = (now - timedelta(minutes=1)).isoformat()  # became due a minute ago
    await db.execute(
        "INSERT INTO pending_outreach (id, message, category, channel, urgency, "
        "created_at, deliver_after, delivered) VALUES ('sched1', 'Reminder: call', "
        "'notification', 'telegram', 'high', ?, ?, 0)",
        (created, due),
    )
    await db.commit()
    pipeline = _drain_pipeline(OutreachStatus.DELIVERED)
    scheduler = OutreachScheduler(pipeline, AsyncMock(), AsyncMock(), config, db)

    await scheduler._drain_pending_job()

    pipeline.submit_urgent.assert_called_once()  # delivered, NOT aged out
    assert await _remaining(db) == []  # cleared as delivered (sent)


@pytest.mark.asyncio
async def test_drain_ages_out_row_stuck_past_its_deliver_after(config, db):
    """The retry cap still fires for a genuinely stuck row: due 26h ago and
    never delivered → dropped. Confirms the deliver_after age basis did not
    disable the cap for overdue rows."""
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    created = (now - timedelta(hours=30)).isoformat()
    due = (now - timedelta(hours=26)).isoformat()  # overdue 26h, still stuck
    await db.execute(
        "INSERT INTO pending_outreach (id, message, category, channel, urgency, "
        "created_at, deliver_after, delivered) VALUES ('sched2', 'x', "
        "'notification', 'telegram', 'low', ?, ?, 0)",
        (created, due),
    )
    await db.commit()
    pipeline = _drain_pipeline(OutreachStatus.REJECTED)
    scheduler = OutreachScheduler(pipeline, AsyncMock(), AsyncMock(), config, db)

    await scheduler._drain_pending_job()

    pipeline.submit.assert_not_called()  # aged out
    assert await _remaining(db) == []  # dropped


@pytest.mark.asyncio
async def test_drain_null_id_row_is_cleared_not_looped(config, db):
    """A legacy NULL-id row must be cleared via the rowid fallback, not
    re-drained forever. Before the fix, mark_delivered(WHERE id=NULL) matched
    nothing, so the row (aged out every cycle) never left the queue."""
    from datetime import UTC, datetime, timedelta

    old = (datetime.now(UTC) - timedelta(hours=25)).isoformat()
    # NULL id: omit the id column (SQLite allows NULL in a TEXT PRIMARY KEY).
    await db.execute(
        "INSERT INTO pending_outreach (message, category, channel, urgency, "
        "created_at, delivered) VALUES ('x', 'notification', 'telegram', "
        "'low', ?, 0)",
        (old,),
    )
    await db.commit()
    pipeline = _drain_pipeline(OutreachStatus.REJECTED)
    scheduler = OutreachScheduler(pipeline, AsyncMock(), AsyncMock(), config, db)

    await scheduler._drain_pending_job()

    assert await _remaining(db) == []  # cleared by rowid, not looping forever


@pytest.mark.asyncio
async def test_drain_null_id_row_delivered_terminal(config, db):
    """A deliverable NULL-id row reaches a terminal status and clears by rowid."""
    from datetime import UTC, datetime

    now = datetime.now(UTC).isoformat()
    await db.execute(
        "INSERT INTO pending_outreach (message, category, channel, urgency, "
        "created_at, delivered) VALUES ('x', 'notification', 'telegram', "
        "'low', ?, 0)",
        (now,),
    )
    await db.commit()
    pipeline = _drain_pipeline(OutreachStatus.DELIVERED)
    scheduler = OutreachScheduler(pipeline, AsyncMock(), AsyncMock(), config, db)

    await scheduler._drain_pending_job()

    assert await _remaining(db) == []  # delivered + marked via rowid fallback


@pytest.mark.asyncio
async def test_drain_ages_out_naive_timestamp_row(config, db):
    """A created_at WITHOUT a tz offset must still age out — a naive timestamp
    must not silently bypass the cap (and loop forever)."""
    from datetime import UTC, datetime, timedelta

    old_naive = (datetime.now(UTC) - timedelta(hours=25)).replace(tzinfo=None).isoformat()
    assert "+00:00" not in old_naive  # genuinely naive
    await db.execute(
        "INSERT INTO pending_outreach (id, message, category, channel, urgency, "
        "created_at, delivered) VALUES ('oldnaive', 'x', 'notification', "
        "'telegram', 'low', ?, 0)",
        (old_naive,),
    )
    await db.commit()
    pipeline = _drain_pipeline(OutreachStatus.REJECTED)
    scheduler = OutreachScheduler(pipeline, AsyncMock(), AsyncMock(), config, db)

    await scheduler._drain_pending_job()

    pipeline.submit.assert_not_called()
    assert await _remaining(db) == []


# ── ambient health alert gating (cause-aware state machine) ─────────────────
# governance dedups ambient_health with window=0 ("the monitor's state machine
# gates re-alerts") — so THIS state machine is the only thing standing between
# the user and a silently-swallowed second fault.


def _ambient_snapshot(**overrides):
    from datetime import UTC, datetime

    base = {
        "ts": datetime.now(UTC).isoformat(),
        "active_connections": 1,
        "diar_enabled": True,
        "diar_worker_alive": True,
    }
    base.update(overrides)
    return base


async def _ambient_tick(scheduler, snapshot):
    with (
        patch(
            "genesis.observability.ambient_health.load_ambient_remote_config",
            return_value=object(),
        ),
        patch(
            "genesis.observability.ambient_health.read_edge_health",
            AsyncMock(return_value=snapshot),
        ),
    ):
        await scheduler._ambient_health_job()


def _make_scheduler(config, db):
    return OutreachScheduler(AsyncMock(), AsyncMock(), AsyncMock(), config, db)


@pytest.mark.asyncio
async def test_ambient_new_cause_realerts_while_already_degraded(config, db):
    scheduler = _make_scheduler(config, db)

    # Tick 1: diar worker dead -> degraded, alert fires.
    await _ambient_tick(scheduler, _ambient_snapshot(diar_worker_alive=False))
    assert scheduler._pipeline.submit_raw.call_count == 1

    # Tick 2: diar recovered, but an INDEPENDENT fault (RSS regression)
    # appeared while still degraded — a bare status-edge gate would swallow
    # it and the user would never hear about the leak.
    await _ambient_tick(scheduler, _ambient_snapshot(rss_total_mb=1200.0))
    assert scheduler._pipeline.submit_raw.call_count == 2
    assert "RSS" in scheduler._pipeline.submit_raw.call_args[0][0]


@pytest.mark.asyncio
async def test_ambient_same_cause_does_not_nag(config, db):
    scheduler = _make_scheduler(config, db)
    await _ambient_tick(scheduler, _ambient_snapshot(rss_total_mb=1200.0))
    # Same cause next tick, different live value — must NOT re-alert.
    await _ambient_tick(scheduler, _ambient_snapshot(rss_total_mb=1300.0))
    assert scheduler._pipeline.submit_raw.call_count == 1


@pytest.mark.asyncio
async def test_ambient_down_then_new_degraded_cause_alerts(config, db):
    from datetime import UTC, datetime, timedelta

    scheduler = _make_scheduler(config, db)
    stale = (datetime.now(UTC) - timedelta(minutes=10)).isoformat()
    await _ambient_tick(scheduler, _ambient_snapshot(ts=stale))  # down, alert 1
    # Heartbeat recovers but lands straight on an RSS breach: new cause, alert 2.
    await _ambient_tick(scheduler, _ambient_snapshot(rss_total_mb=1200.0))
    assert scheduler._pipeline.submit_raw.call_count == 2


@pytest.mark.asyncio
async def test_ambient_recovery_then_rebreach_realerts(config, db):
    scheduler = _make_scheduler(config, db)
    await _ambient_tick(scheduler, _ambient_snapshot(rss_total_mb=1200.0))  # alert 1
    await _ambient_tick(scheduler, _ambient_snapshot())  # recovery notice (2)
    await _ambient_tick(scheduler, _ambient_snapshot(rss_total_mb=1200.0))  # alert 3
    assert scheduler._pipeline.submit_raw.call_count == 3


@pytest.mark.asyncio
async def test_ambient_rss_alert_text_names_leak_not_down(config, db):
    scheduler = _make_scheduler(config, db)
    await _ambient_tick(scheduler, _ambient_snapshot(rss_total_mb=1200.0))
    text = scheduler._pipeline.submit_raw.call_args[0][0]
    assert "down/hung" not in text  # the bridge is alive — don't misdiagnose
    assert "RSS" in text


@pytest.mark.parametrize(
    ("causes", "expected"),
    [
        (("bridge-dead",), "ambient-bridge.service"),
        (("recovery-failing",), "auto-recovery exhausted"),
        (("diar-worker",), "diarization worker"),
        (("rss-total",), "leak regression"),
        (("rss-diar-child",), "leak regression"),
        ((), "journalctl"),  # default fallback when no known cause
    ],
)
def test_ambient_remedy_hint_per_cause(causes, expected):
    assert expected in OutreachScheduler._ambient_remedy_hint(causes)


def test_ambient_remedy_hint_precedence():
    # bridge-dead outranks recovery-failing; recovery-failing outranks diar/rss.
    assert "ambient-bridge.service" in OutreachScheduler._ambient_remedy_hint(
        ("bridge-dead", "recovery-failing")
    )
    assert "auto-recovery exhausted" in OutreachScheduler._ambient_remedy_hint(
        ("recovery-failing", "diar-worker", "rss-total")
    )


@pytest.mark.asyncio
async def test_ambient_recovery_failing_alerts_with_remedy(config, db):
    # End-to-end job path: a recovery_failing snapshot degrades and alerts, and the
    # alert text carries both the reason and the recovery-failing remedy hint.
    scheduler = _make_scheduler(config, db)
    await _ambient_tick(
        scheduler,
        _ambient_snapshot(
            active_connections=0,
            recovery_failing=True,
            failed_reboot_count=2,
            device_dark_since="2026-06-18T06:00:00+00:00",
            last_reboot_error="ConnectionError",
        ),
    )
    scheduler._pipeline.submit_raw.assert_called_once()
    text = scheduler._pipeline.submit_raw.call_args[0][0]
    assert "auto-recovery exhausted" in text
    assert "ESPHome API" in text  # the recovery-failing remedy hint


@pytest.mark.asyncio
async def test_drain_does_not_send_a_row_cancelled_after_the_snapshot(config, db):
    """A cancel landing between drain and send must stop the send.

    `drain` takes a snapshot of up to 20 rows and the loop then sends them one at a
    time, each costing an LLM draft plus an adapter round-trip — so the snapshot is
    stale by seconds to minutes. That is exactly when someone cancels: they cancel
    because the message is about to go out. Without a re-read, cancel() reports
    "cancelled", the message ships anyway, and the row ends up recorded as BOTH
    cancelled and delivered — a contradiction no reader can resolve.

    Simulated by cancelling from inside the pipeline's submit, which runs at the
    same point in the sequence a concurrent cancel would.
    """
    from genesis.db.crud import pending_outreach

    first = await pending_outreach.enqueue(
        db, message="first", category="notification", channel="telegram"
    )
    second = await pending_outreach.enqueue(
        db, message="second — cancelled while the first is in flight",
        category="notification", channel="telegram",
    )

    pipeline = _drain_pipeline(OutreachStatus.DELIVERED)
    original = pipeline.submit

    async def _submit_then_cancel_the_next(req):
        # Runs while row 1 is being sent — the real window.
        await pending_outreach.cancel(db, second)
        return await original(req)

    pipeline.submit = AsyncMock(side_effect=_submit_then_cancel_the_next)
    scheduler = OutreachScheduler(pipeline, AsyncMock(), AsyncMock(), config, db)

    await scheduler._drain_pending_job()

    sent = [c[0][0].context for c in pipeline.submit.call_args_list]
    assert any("first" in m for m in sent), "the uncancelled row must still send"
    assert not any("cancelled while" in m for m in sent), (
        "the row cancelled after the drain snapshot was still sent — cancel() told "
        "the caller it was cancelled and the recipient got it anyway"
    )

    cur = await db.execute(
        "SELECT delivered, cancelled_at FROM pending_outreach WHERE id = ?", (second,)
    )
    row = await cur.fetchone()
    assert row["cancelled_at"] is not None
    assert row["delivered"] == 0, (
        "a cancelled row must not also be marked delivered — that is the "
        "contradictory record this guard exists to prevent"
    )
    assert first  # the id is used only to distinguish the two rows


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("configured", "subject", "channel", "text"),
    [
        ({"email"}, "relay", "email", "a & b"),
        ({"email"}, "relay-summary", "email", '[s] Acted via m: used x; ended done. Session said: "/home/x/secret"'),
        ({"telegram", "email"}, "relay", "telegram", "a &amp; b"),
        ({"email"}, "Weekly", "telegram", "a &amp; b"),
        (set(), "relay", "telegram", "a &amp; b"),
    ],
)
async def test_drain_sends_a_relay_alert_by_email_where_telegram_is_absent(
    config, db, configured, subject, channel, text
):
    from genesis.db.crud import pending_outreach
    from genesis.outreach.types import OWNER_RELAY_ALERT_SUBJECT

    message = "a &amp; b"
    if subject == "relay-summary":
        message = '[s] Acted via m: used x; ended done. Session said: &quot;/home/x/secret&quot;'
    await pending_outreach.enqueue(
        db, message=message, category="alert", channel="telegram",
        email_subject=OWNER_RELAY_ALERT_SUBJECT if subject.startswith("relay") else subject,
    )
    pipeline = _drain_pipeline(OutreachStatus.DELIVERED)
    pipeline.channel_configured = lambda name: name in configured
    scheduler = OutreachScheduler(pipeline, AsyncMock(), AsyncMock(), config, db)

    await scheduler._drain_pending_job()

    req = pipeline.submit.call_args[0][0]
    assert req.channel == channel and req.context == text
    # A rerouted alert has one retry owner, its queue row.
    assert req.defer_retry is not subject.startswith("relay")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("queued", "message", "configured", "channel", "text"),
    [
        # Queued plain for email, which this install cannot reach.
        ("email", "a & b", {"telegram"}, "telegram", "a &amp; b"),
        # Queued escaped for a channel this install has no owner route on.
        ("discord", "a &amp; b", {"email"}, "email", "a & b"),
        ("voice", "a &amp; b", {"telegram", "email"}, "telegram", "a &amp; b"),
        # The preference is configured: never rerouted.
        ("email", "a & b", {"telegram", "email"}, "email", "a & b"),
        # Discord is a public webhook: a relay alert never goes there, even
        # where it is configured (owner ruling 2026-11-28).
        ("discord", "a &amp; b", {"discord", "email"}, "email", "a & b"),
        ("discord", "a &amp; b", {"discord", "telegram", "email"}, "telegram", "a &amp; b"),
    ],
)
async def test_drain_falls_back_to_any_configured_owner_channel_for_a_relay_alert(
    config, db, queued, message, configured, channel, text
):
    from genesis.db.crud import pending_outreach
    from genesis.outreach.types import OWNER_RELAY_ALERT_SUBJECT

    await pending_outreach.enqueue(
        db, message=message, category="alert", channel=queued,
        email_subject=OWNER_RELAY_ALERT_SUBJECT,
    )
    pipeline = _drain_pipeline(OutreachStatus.DELIVERED)
    pipeline.channel_configured = lambda name: name in configured
    scheduler = OutreachScheduler(pipeline, AsyncMock(), AsyncMock(), config, db)

    await scheduler._drain_pending_job()

    req = pipeline.submit.call_args[0][0]
    assert req.channel == channel and req.context == text
    assert req.channel != "agent" and req.defer_retry is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("queued", "message", "configured", "channel", "text"),
    [
        # Telegram is the owner's preference but unreachable here: email takes it.
        ("telegram", "a &amp; b", {"email"}, "email", "a & b"),
        ("email", "a & b", {"telegram"}, "telegram", "a &amp; b"),
        ("telegram", "a &amp; b", {"telegram", "email"}, "telegram", "a &amp; b"),
    ],
)
async def test_drain_routes_the_disk_notice_as_an_owner_alert(
    config, db, queued, message, configured, channel, text
):
    from genesis.db.crud import pending_outreach
    from genesis.outreach.types import OWNER_DISK_NOTICE_SUBJECT

    # Trailing space: the drain normalizes the subject as the pipeline does.
    await pending_outreach.enqueue(
        db, message=message, category="alert", channel=queued,
        email_subject=OWNER_DISK_NOTICE_SUBJECT + " ",
    )
    pipeline = _drain_pipeline(OutreachStatus.DELIVERED)
    pipeline.channel_configured = lambda name: name in configured
    scheduler = OutreachScheduler(pipeline, AsyncMock(), AsyncMock(), config, db)

    await scheduler._drain_pending_job()

    req = pipeline.submit.call_args[0][0]
    assert req.channel == channel and req.context == text
    # One retry owner, its queue row: no second copy in deferred recovery.
    assert req.defer_retry is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("queued", "configured", "sent"),
    [
        ("email", set(), "telegram"),
        ("agent", set(), "telegram"),
        # Never the Discord webhook or voice, even with nowhere else to go.
        ("discord", {"discord"}, "telegram"),
        ("announcements", {"discord"}, "telegram"),
        ("voice", set(), "telegram"),
    ],
)
async def test_drain_logs_a_relay_alert_with_no_owner_channel_at_all(
    config, db, caplog, queued, configured, sent
):
    from genesis.db.crud import pending_outreach
    from genesis.outreach.types import OWNER_RELAY_ALERT_SUBJECT

    await pending_outreach.enqueue(
        db, message="a &amp; b", category="alert", channel=queued,
        email_subject=OWNER_RELAY_ALERT_SUBJECT,
    )
    pipeline = _drain_pipeline(OutreachStatus.IGNORED)
    # Neither owner channel is reachable; the agent channel never takes an alert.
    pipeline.channel_configured = lambda name: name == "agent" or name in configured
    scheduler = OutreachScheduler(pipeline, AsyncMock(), AsyncMock(), config, db)

    with caplog.at_level("ERROR", logger="genesis.outreach.scheduler"):
        await scheduler._drain_pending_job()

    # Never the agent channel, which would fail its envelope decode every drain.
    assert pipeline.submit.call_args[0][0].channel == sent
    assert any("no configured owner channel" in r.getMessage() for r in caplog.records)


# ── _critical_observations_job: a delivered page keeps its paged mark ───────


def _paging_scheduler(config, db, status=OutreachStatus.DELIVERED):
    scheduler = _make_scheduler(config, db)
    scheduler._pipeline.submit_raw = AsyncMock(
        return_value=OutreachResult(
            outreach_id="o", status=status, channel="telegram", message_content=""
        )
    )
    scheduler._record_job_result = AsyncMock()
    return scheduler


async def _critical_obs(db, obs_id="obs-1"):
    from genesis.db.crud import observations as obs_crud

    await obs_crud.create(
        db,
        id=obs_id,
        source="test_guard",
        type="infrastructure_alert",
        content=f"something is on ({obs_id})",
        priority="critical",
        created_at="2026-01-01T00:00:00+00:00",
    )


async def _surfaced(db, obs_id="obs-1"):
    cur = await db.execute(
        "SELECT surfaced_at, surfaced_count FROM observations WHERE id = ?", (obs_id,)
    )
    row = await cur.fetchone()
    return row[0], row[1]


@pytest.mark.asyncio
async def test_a_delivered_critical_page_is_marked_and_not_sent_again(config, db):
    scheduler = _paging_scheduler(config, db)
    await _critical_obs(db)

    await scheduler._critical_observations_job()
    at, count = await _surfaced(db)
    assert at is not None and count == 1

    await scheduler._critical_observations_job()
    assert scheduler._pipeline.submit_raw.await_count == 1
    assert scheduler._critical_obs_delivered == set(), "a marked page was still remembered"


@pytest.mark.asyncio
async def test_a_lost_paged_mark_is_written_again_and_the_page_is_never_repeated(config, db):
    """The mark can return normally and not persist (a foreign rollback on the
    shared connection). The next run marks the row again, and the page is not
    sent twice even after the 30-minute window has expired."""
    from genesis.db.crud import observations as obs_crud

    scheduler = _paging_scheduler(config, db)
    await _critical_obs(db)

    real_mark = obs_crud.mark_surfaced
    with patch.object(obs_crud, "mark_surfaced", AsyncMock(return_value=1)) as lost:
        await scheduler._critical_observations_job()
        assert lost.await_count == 1
        assert await _surfaced(db) == (None, 0), "the fixture did not lose the mark"

        # The window expires and the mark is still being lost: no second page.
        scheduler._critical_obs_sent.clear()
        await scheduler._critical_observations_job()
        assert lost.await_count == 2, "the lost mark was not attempted again"
    assert scheduler._pipeline.submit_raw.await_count == 1

    assert obs_crud.mark_surfaced is real_mark
    await scheduler._critical_observations_job()
    at, count = await _surfaced(db)
    assert at is not None and count == 1
    assert scheduler._pipeline.submit_raw.await_count == 1

    await scheduler._critical_observations_job()
    assert scheduler._critical_obs_delivered == set()
    assert scheduler._pipeline.submit_raw.await_count == 1


@pytest.mark.asyncio
async def test_a_row_listed_before_the_repair_forgot_it_is_not_sent_again(config, db):
    """The listing is read before the repair. When the repair then reads the
    mark as committed and forgets the id, the row from this run's listing is
    still one this process delivered, and is not sent again."""
    from genesis.db.crud import observations as obs_crud

    scheduler = _paging_scheduler(config, db)
    await _critical_obs(db)
    with patch.object(obs_crud, "mark_surfaced", AsyncMock(return_value=1)):
        await scheduler._critical_observations_job()
    assert await _surfaced(db) == (None, 0), "the fixture did not leave the row listed"

    scheduler._critical_obs_sent.clear()
    with patch.object(obs_crud, "unsurfaced_among", AsyncMock(return_value=[])) as read:
        await scheduler._critical_observations_job()
    assert read.await_count == 1
    assert scheduler._critical_obs_delivered == set(), "the repair did not forget the id"
    assert scheduler._pipeline.submit_raw.await_count == 1


@pytest.mark.asyncio
async def test_a_forgotten_id_does_not_page_from_the_cached_listing(config, db):
    """The listing can be older than a committed mark. Once the repair has read
    the mark and forgotten the id, the cached copy of that listing must not
    page it when the query of the next run fails."""
    from genesis.db.crud import observations as obs_crud

    scheduler = _paging_scheduler(config, db)
    await _critical_obs(db)
    with patch.object(obs_crud, "mark_surfaced", AsyncMock(return_value=1)):
        await scheduler._critical_observations_job()
    scheduler._critical_obs_sent.clear()
    with patch.object(obs_crud, "unsurfaced_among", AsyncMock(return_value=[])):
        await scheduler._critical_observations_job()
    assert scheduler._critical_obs_delivered == set(), "the repair did not forget the id"

    with patch.object(obs_crud, "get_unsurfaced", AsyncMock(side_effect=RuntimeError("locked"))) as failed:
        await scheduler._critical_observations_job()
    assert failed.await_count == 1
    assert scheduler._pipeline.submit_raw.await_count == 1


@pytest.mark.asyncio
async def test_an_undelivered_critical_page_is_not_marked_by_the_repair(config, db):
    """Only a DELIVERED page is remembered: a rejected one must stay unmarked,
    so it can still page once its window expires."""
    scheduler = _paging_scheduler(config, db, status=OutreachStatus.REJECTED)
    await _critical_obs(db)

    await scheduler._critical_observations_job()
    assert scheduler._critical_obs_delivered == set()
    scheduler._critical_obs_sent.clear()
    await scheduler._critical_observations_job()
    assert await _surfaced(db) == (None, 0)
    assert scheduler._pipeline.submit_raw.await_count == 2


@pytest.mark.asyncio
async def test_a_lost_mark_is_repaired_on_a_row_dismissed_since(config, db):
    """Dismissed before the repair ran: the row is still marked. Its writer's
    ``resume_period`` then reads it as paged and does not reopen it, so the
    owner's dismiss does not turn into a second page."""
    from genesis.db.crud import observations as obs_crud

    scheduler = _paging_scheduler(config, db)
    await _critical_obs(db)
    with patch.object(obs_crud, "mark_surfaced", AsyncMock(return_value=1)):
        await scheduler._critical_observations_job()
    assert await _surfaced(db) == (None, 0), "the fixture did not lose the mark"

    await db.execute(
        "UPDATE observations SET resolved = 1, resolved_at = ?, resolution_notes = 'dismissed' "
        "WHERE id = 'obs-1'",
        ("2026-01-01T00:10:00+00:00",),
    )
    await db.commit()

    await scheduler._critical_observations_job()
    at, count = await _surfaced(db)
    assert at is not None and count == 1, "a dismissed row lost its paged mark for good"

    cur = await db.execute("SELECT content_hash FROM observations WHERE id = 'obs-1'")
    content_hash = (await cur.fetchone())[0]
    assert await obs_crud.resume_period(
        db, source="test_guard", type="infrastructure_alert", content_hash=content_hash
    )
    cur = await db.execute("SELECT resolved FROM observations WHERE id = 'obs-1'")
    assert (await cur.fetchone())[0] == 1, "a row that paged was reopened to page again"
    scheduler._critical_obs_sent.clear()
    await scheduler._critical_observations_job()
    assert scheduler._pipeline.submit_raw.await_count == 1
