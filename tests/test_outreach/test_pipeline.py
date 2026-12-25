"""Tests for the outreach pipeline orchestrator."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import aiosqlite
import pytest

from genesis.content.types import DraftRequest, DraftResult, FormatTarget, FormattedContent
from genesis.db.schema import create_all_tables
from genesis.outreach.config import OutreachConfig, QuietHours
from genesis.outreach.governance import GovernanceGate
from genesis.outreach.pipeline import OutreachPipeline
from genesis.outreach.types import (
    OutreachCategory,
    OutreachRequest,
    OutreachStatus,
)


@pytest.fixture
def config():
    return OutreachConfig(
        # Quiet hours are pinned off by the autouse _disable_quiet_hours
        # fixture (conftest.py) so this can't flake on wall-clock time.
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


@pytest.fixture
def mock_drafter():
    drafter = AsyncMock()
    drafter.draft.return_value = DraftResult(
        content=FormattedContent(text="Drafted message", target=FormatTarget.TELEGRAM,
                                  truncated=False, original_length=15),
        model_used="test-model",
        raw_draft="Drafted message",
    )
    return drafter


@pytest.fixture
def mock_formatter():
    formatter = MagicMock()
    formatter.format.return_value = FormattedContent(
        text="Formatted message", target=FormatTarget.TELEGRAM,
        truncated=False, original_length=17,
    )
    return formatter


@pytest.fixture
def mock_channel():
    adapter = AsyncMock()
    adapter.send_message.return_value = "delivery-123"
    return adapter


@pytest.mark.asyncio
async def test_submit_surplus_allowed(config, db, mock_drafter, mock_formatter, mock_channel):
    gate = GovernanceGate(config, db)
    pipeline = OutreachPipeline(
        governance=gate,
        drafter=mock_drafter,
        formatter=mock_formatter,
        channels={"telegram": mock_channel},
        db=db,
        config=config,
        recipients={"telegram": "12345"},
    )
    req = OutreachRequest(
        category=OutreachCategory.SURPLUS,
        topic="Good insight",
        context="Relevant context",
        salience_score=0.9,
        signal_type="surplus_insight",
    )
    result = await pipeline.submit(req)
    assert result.status == OutreachStatus.DELIVERED
    assert result.delivery_id == "delivery-123"
    assert result.channel == "telegram"
    mock_channel.send_message.assert_called_once()
    assert "subject" not in mock_channel.send_message.call_args.kwargs


@pytest.mark.asyncio
async def test_submit_governance_denied(config, db, mock_drafter, mock_formatter, mock_channel):
    gate = GovernanceGate(config, db)
    pipeline = OutreachPipeline(
        governance=gate,
        drafter=mock_drafter,
        formatter=mock_formatter,
        channels={"telegram": mock_channel},
        db=db,
        config=config,
        recipients={"telegram": "12345"},
    )
    req = OutreachRequest(
        category=OutreachCategory.SURPLUS,
        topic="Low salience",
        context="Not important",
        salience_score=0.3,
        signal_type="surplus_insight",
    )
    result = await pipeline.submit(req)
    assert result.status == OutreachStatus.REJECTED
    mock_channel.send_message.assert_not_called()
    # The denial reason must reach result.error so the drain's "will retry"
    # log is diagnosable (was blank: "not delivered (rejected: )").
    assert result.error
    assert result.error == result.governance_result.reason


@pytest.mark.asyncio
async def test_submit_urgent_bypasses_governance(config, db, mock_drafter, mock_formatter, mock_channel):
    gate = GovernanceGate(config, db)
    pipeline = OutreachPipeline(
        governance=gate,
        drafter=mock_drafter,
        formatter=mock_formatter,
        channels={"telegram": mock_channel},
        db=db,
        config=config,
        recipients={"telegram": "12345"},
    )
    req = OutreachRequest(
        category=OutreachCategory.BLOCKER,
        topic="All APIs down",
        context="Critical failure",
        salience_score=1.0,
        signal_type="critical_failure",
    )
    result = await pipeline.submit_urgent(req)
    assert result.status == OutreachStatus.DELIVERED
    mock_channel.send_message.assert_called_once()


@pytest.mark.asyncio
async def test_submit_urgent_verbatim_skips_drafter(config, db, mock_drafter, mock_formatter, mock_channel):
    """A verbatim urgent request delivers `context` exactly — no drafter.

    submit_urgent previously ALWAYS drafted, silently ignoring request.verbatim
    (making e.g. process_reaper's verbatim=True a no-op and letting the LLM
    rewrite machine-factual kill alerts). It must honor the flag like submit().
    """
    gate = GovernanceGate(config, db)
    pipeline = OutreachPipeline(
        governance=gate,
        drafter=mock_drafter,
        formatter=mock_formatter,
        channels={"telegram": mock_channel},
        db=db,
        config=config,
        recipients={"telegram": "12345"},
    )
    req = OutreachRequest(
        category=OutreachCategory.BLOCKER,
        topic="reaper killed pid 4242",
        context="Reaped idle session cc-3 (pid 4242) after 300s idle.",
        salience_score=1.0,
        signal_type="process_reaper",
        verbatim=True,
    )
    result = await pipeline.submit_urgent(req)
    assert result.status == OutreachStatus.DELIVERED
    # The drafter must NOT run — the exact context is delivered.
    mock_drafter.draft.assert_not_called()
    # The formatter receives the verbatim context, not a drafted string.
    mock_formatter.format.assert_called_once()
    assert mock_formatter.format.call_args[0][0] == req.context


@pytest.mark.asyncio
async def test_submit_urgent_non_verbatim_still_drafts(config, db, mock_drafter, mock_formatter, mock_channel):
    """Regression: without verbatim, submit_urgent still routes through the drafter."""
    gate = GovernanceGate(config, db)
    pipeline = OutreachPipeline(
        governance=gate,
        drafter=mock_drafter,
        formatter=mock_formatter,
        channels={"telegram": mock_channel},
        db=db,
        config=config,
        recipients={"telegram": "12345"},
    )
    req = OutreachRequest(
        category=OutreachCategory.BLOCKER,
        topic="All APIs down",
        context="Critical failure",
        salience_score=1.0,
        signal_type="critical_failure",
    )
    result = await pipeline.submit_urgent(req)
    assert result.status == OutreachStatus.DELIVERED
    mock_drafter.draft.assert_called_once()


@pytest.mark.asyncio
async def test_submit_records_in_db(config, db, mock_drafter, mock_formatter, mock_channel):
    from genesis.db.crud import outreach as outreach_crud

    gate = GovernanceGate(config, db)
    pipeline = OutreachPipeline(
        governance=gate,
        drafter=mock_drafter,
        formatter=mock_formatter,
        channels={"telegram": mock_channel},
        db=db,
        config=config,
        recipients={"telegram": "12345"},
    )
    req = OutreachRequest(
        category=OutreachCategory.SURPLUS,
        topic="DB test",
        context="Verify DB write",
        salience_score=0.9,
        signal_type="surplus_insight",
    )
    result = await pipeline.submit(req)
    row = await outreach_crud.get_by_id(db, result.outreach_id)
    assert row is not None
    assert row["channel"] == "telegram"
    assert row["delivered_at"] is not None
    assert row["delivery_id"] == "delivery-123"


@pytest.mark.asyncio
async def test_submit_raw_skips_governance_and_drafter(config, db, mock_drafter, mock_formatter, mock_channel):
    gate = GovernanceGate(config, db)
    pipeline = OutreachPipeline(
        governance=gate,
        drafter=mock_drafter,
        formatter=mock_formatter,
        channels={"telegram": mock_channel},
        db=db,
        config=config,
        recipients={"telegram": "12345"},
    )
    req = OutreachRequest(
        category=OutreachCategory.BLOCKER,
        topic="Infrastructure Alert (batched)",
        context="Raw alert text",
        salience_score=1.0,
        signal_type="health_alert",
    )
    result = await pipeline.submit_raw("Pre-formatted alert text", req)
    assert result.status == OutreachStatus.DELIVERED
    assert result.delivery_id == "delivery-123"
    # Drafter should NOT be called
    mock_drafter.draft.assert_not_called()
    # Channel should receive the formatted text
    mock_channel.send_message.assert_called_once()


@pytest.mark.asyncio
async def test_submit_raw_records_in_db(config, db, mock_drafter, mock_formatter, mock_channel):
    from genesis.db.crud import outreach as outreach_crud

    gate = GovernanceGate(config, db)
    pipeline = OutreachPipeline(
        governance=gate,
        drafter=mock_drafter,
        formatter=mock_formatter,
        channels={"telegram": mock_channel},
        db=db,
        config=config,
        recipients={"telegram": "12345"},
    )
    req = OutreachRequest(
        category=OutreachCategory.BLOCKER,
        topic="Infrastructure Alert (batched)",
        context="Raw alert text",
        salience_score=1.0,
        signal_type="health_alert",
    )
    result = await pipeline.submit_raw("Pre-formatted alert text", req)
    row = await outreach_crud.get_by_id(db, result.outreach_id)
    assert row is not None
    assert row["channel"] == "telegram"
    assert row["delivered_at"] is not None


@pytest.mark.asyncio
async def test_delivery_failure_defers(config, db, mock_drafter, mock_formatter):
    failing_channel = AsyncMock()
    failing_channel.send_message.side_effect = ConnectionError("Network down")
    mock_deferred = AsyncMock()
    mock_deferred.has_open = AsyncMock(return_value=False)  # no open dup

    gate = GovernanceGate(config, db)
    pipeline = OutreachPipeline(
        governance=gate,
        drafter=mock_drafter,
        formatter=mock_formatter,
        channels={"telegram": failing_channel},
        deferred_queue=mock_deferred,
        db=db,
        config=config,
        recipients={"telegram": "12345"},
    )
    req = OutreachRequest(
        category=OutreachCategory.SURPLUS,
        topic="Defer test",
        context="Will fail delivery",
        salience_score=0.9,
        signal_type="surplus_insight",
    )
    result = await pipeline.submit(req)
    assert result.status == OutreachStatus.FAILED
    mock_deferred.enqueue.assert_called_once()
    # Fix B: deferred outreach must use the 'ttl' policy so expire_by_policy
    # actually expires it (the old 'drain' policy never expired → pile-up).
    assert mock_deferred.enqueue.call_args.kwargs["staleness_policy"] == "ttl"
    assert mock_deferred.enqueue.call_args.kwargs["staleness_ttl_s"] == 14400


@pytest.mark.asyncio
async def test_delivery_failure_suppressed_when_open_duplicate(
    config, db, mock_drafter, mock_formatter
):
    """Fix C: a repeated failure for a topic with an already-open deferred row
    does NOT enqueue a second row (the 690-duplicate outage signature)."""
    failing_channel = AsyncMock()
    failing_channel.send_message.side_effect = ConnectionError("Network down")
    mock_deferred = AsyncMock()
    mock_deferred.has_open = AsyncMock(return_value=True)  # dup already queued

    gate = GovernanceGate(config, db)
    pipeline = OutreachPipeline(
        governance=gate,
        drafter=mock_drafter,
        formatter=mock_formatter,
        channels={"telegram": failing_channel},
        deferred_queue=mock_deferred,
        db=db,
        config=config,
        recipients={"telegram": "12345"},
    )
    req = OutreachRequest(
        category=OutreachCategory.SURPLUS,
        topic="Defer test",
        context="Will fail delivery",
        salience_score=0.9,
        signal_type="surplus_insight",
    )
    result = await pipeline.submit(req)
    assert result.status == OutreachStatus.FAILED
    mock_deferred.has_open.assert_awaited_once_with(
        "outreach_delivery", "Defer test", "surplus", "surplus_insight"
    )
    mock_deferred.enqueue.assert_not_called()


@pytest.mark.asyncio
async def test_alert_submit_passes_system_prompt(config, db, mock_drafter, mock_formatter, mock_channel):
    """Alert/blocker drafts should include a system_prompt from OUTREACH_ALERT.md."""
    gate = GovernanceGate(config, db)
    pipeline = OutreachPipeline(
        governance=gate,
        drafter=mock_drafter,
        formatter=mock_formatter,
        channels={"telegram": mock_channel},
        db=db,
        config=config,
        recipients={"telegram": "12345"},
    )
    req = OutreachRequest(
        category=OutreachCategory.ALERT,
        topic="Code audit: high finding in invoker.py",
        context="Exception handling issue",
        salience_score=0.8,
        signal_type="code_audit",
    )
    await pipeline.submit(req)
    mock_drafter.draft.assert_called_once()
    draft_request = mock_drafter.draft.call_args[0][0]
    assert isinstance(draft_request, DraftRequest)
    assert draft_request.system_prompt is not None
    assert "ONLY the final message" in draft_request.system_prompt
    assert draft_request.tone == "urgent"


@pytest.fixture
def supergroup_topic_manager():
    """A TopicManager that resolves a forum thread_id (as in production)."""
    tm = MagicMock()
    tm.resolve_outreach_category.return_value = "general"
    tm.get_or_create_persistent = AsyncMock(return_value=42)
    return tm


@pytest.mark.asyncio
async def test_email_delivery_uses_email_recipient_not_forum_chat_id(
    config, db, mock_drafter, mock_formatter, supergroup_topic_manager
):
    """Email sends must NOT have their recipient overwritten with the Telegram
    forum chat id when the category routes to 'supergroup'.

    Regression for the incident where notification-category follow-up emails
    were addressed to the Telegram forum chat id (-1003741378738), which Gmail
    rejects as an invalid RFC 5321 address — poisoning the deferred queue and,
    via blocking SMTP, starving the event loop. The supergroup/forum routing
    override is Telegram-only.
    """
    email_adapter = AsyncMock()
    email_adapter.send_message.return_value = "<msgid@example.com>"

    pipeline = OutreachPipeline(
        governance=GovernanceGate(config, db),
        drafter=mock_drafter,
        formatter=mock_formatter,
        channels={"email": email_adapter},
        db=db,
        config=config,
        recipients={"email": "prospect@example.com"},
    )
    pipeline.set_forum_chat_id(-1003741378738)
    pipeline.set_topic_manager(supergroup_topic_manager)

    request = OutreachRequest(
        category=OutreachCategory.NOTIFICATION,  # routes to supergroup by default
        topic="Follow-up",
        context="Following up on my note about Genesis",
        salience_score=0.6,
        signal_type="campaign_follow_up",
        channel="email",
    )

    result = await pipeline.submit_raw("Following up on my note", request)

    assert result.status == OutreachStatus.DELIVERED
    recipient_arg = email_adapter.send_message.call_args[0][0]
    assert recipient_arg == "prospect@example.com"
    # message_thread_id is a Telegram concept and must not leak to email
    assert email_adapter.send_message.call_args[1].get("message_thread_id") is None


@pytest.mark.asyncio
async def test_telegram_supergroup_routing_still_uses_forum_chat_id(
    config, db, mock_drafter, mock_formatter, supergroup_topic_manager
):
    """Regression guard: the channel-gating fix must NOT break Telegram.

    A supergroup-routed category on the Telegram channel must still deliver to
    the forum chat id with the resolved thread_id (the original 2026-04-10
    approval-routing behavior).
    """
    telegram_adapter = AsyncMock()
    telegram_adapter.send_message.return_value = "tg-123"

    pipeline = OutreachPipeline(
        governance=GovernanceGate(config, db),
        drafter=mock_drafter,
        formatter=mock_formatter,
        channels={"telegram": telegram_adapter},
        db=db,
        config=config,
        recipients={"telegram": "12345"},
    )
    pipeline.set_forum_chat_id(-1003741378738)
    pipeline.set_topic_manager(supergroup_topic_manager)

    request = OutreachRequest(
        category=OutreachCategory.NOTIFICATION,  # routes to supergroup
        topic="Approval",
        context="Approve pending action",
        salience_score=0.6,
        signal_type="approval",
        channel="telegram",
    )

    result = await pipeline.submit_raw("Approve pending action", request)

    assert result.status == OutreachStatus.DELIVERED
    # Telegram supergroup routing intact: delivered to forum chat id + thread
    assert telegram_adapter.send_message.call_args[0][0] == "-1003741378738"
    assert telegram_adapter.send_message.call_args[1].get("message_thread_id") == 42


@pytest.mark.asyncio
async def test_surplus_submit_no_system_prompt(config, db, mock_drafter, mock_formatter, mock_channel):
    """Non-urgent categories should NOT get the alert system prompt."""
    gate = GovernanceGate(config, db)
    pipeline = OutreachPipeline(
        governance=gate,
        drafter=mock_drafter,
        formatter=mock_formatter,
        channels={"telegram": mock_channel},
        db=db,
        config=config,
        recipients={"telegram": "12345"},
    )
    req = OutreachRequest(
        category=OutreachCategory.SURPLUS,
        topic="Interesting finding",
        context="Some context",
        salience_score=0.9,
        signal_type="surplus_insight",
    )
    await pipeline.submit(req)
    mock_drafter.draft.assert_called_once()
    draft_request = mock_drafter.draft.call_args[0][0]
    assert draft_request.system_prompt is None
    assert draft_request.tone == "conversational"


@pytest.mark.asyncio
async def test_submit_to_email_scrubs_em_dash_end_to_end(config, db, mock_drafter):
    """E2E through the pipeline: a send to an external channel (email) arrives
    with the spaced em dash collapsed by the egress gate."""
    email_adapter = AsyncMock()
    email_adapter.send_message.return_value = "email-123"
    formatter = MagicMock()
    formatter.format.return_value = FormattedContent(
        text="ship it — now", target=FormatTarget.EMAIL,
    )
    pipeline = OutreachPipeline(
        governance=GovernanceGate(config, db),
        drafter=mock_drafter,
        formatter=formatter,
        channels={"email": email_adapter},
        db=db,
        config=config,
        recipients={"email": "prospect@example.com"},
    )
    req = OutreachRequest(
        category=OutreachCategory.SURPLUS,
        topic="t",
        context="c",
        salience_score=0.9,
        signal_type="surplus_insight",
        channel="email",
    )
    result = await pipeline.submit(req)
    assert result.status == OutreachStatus.DELIVERED
    sent_text = email_adapter.send_message.call_args.args[1]
    # The owner ruling is that published prose never carries an em dash: an
    # earned dash is two hyphens closed up. The egress gate now rewrites the
    # BARE form too, not only the spaced one, so this asserts the published
    # form rather than the intermediate one.
    assert sent_text == "ship it--now"


@pytest.mark.asyncio
async def test_submit_to_email_quarantines_secret_end_to_end(config, db, mock_drafter):
    """E2E: an external send carrying a secret is quarantined, never delivered."""
    email_adapter = AsyncMock()
    formatter = MagicMock()
    formatter.format.return_value = FormattedContent(
        text="the key is sk-abcdefghij1234567890ABCDXYZ",
        target=FormatTarget.EMAIL,
    )
    pipeline = OutreachPipeline(
        governance=GovernanceGate(config, db),
        drafter=mock_drafter,
        formatter=formatter,
        channels={"email": email_adapter},
        db=db,
        config=config,
        recipients={"email": "prospect@example.com"},
    )
    req = OutreachRequest(
        category=OutreachCategory.SURPLUS,
        topic="t",
        context="c",
        salience_score=0.9,
        signal_type="surplus_insight",
        channel="email",
    )
    result = await pipeline.submit(req)
    assert result.status == OutreachStatus.FAILED
    assert "quarantine" in (result.error or "").lower()
    email_adapter.send_message.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("approved", [False, True])
@pytest.mark.parametrize("topic,subject", [
    ("[PEER] Résumé review", "[PEER] Résumé review"),
    ("First line\nsecond line", "First line second line"),
    ("Notice\r\nBcc: other@example.com", "Notice Bcc: other@example.com"),
    ("First — second", "First--second"),
    ("Internal /etc/genesis/config.yaml", None),
    ("", "Message from Genesis"),
])
async def test_email_subject_reaches_mime_header(config, db, monkeypatch, approved, topic, subject):
    from email import policy
    from email.parser import BytesParser

    from genesis.channels.email_adapter import EmailAdapter
    from genesis.content.formatter import ContentFormatter

    smtp = MagicMock()
    smtp_class = MagicMock()
    smtp_class.return_value.__enter__.return_value = smtp
    monkeypatch.setattr("genesis.channels.email_adapter.smtplib.SMTP_SSL", smtp_class)
    adapter = EmailAdapter("smtp.invalid", 465, "user", "password", "sender@example.com")
    pipe = OutreachPipeline(
        GovernanceGate(config, db), None, ContentFormatter(), {"email": adapter},
        db=db, config=config,
    )
    if approved:
        result = await pipe.deliver_approved({
            "category": "notification", "message": "The complete message body.",
            "validated_recipient": "recipient@example.com",
        }, subject=topic)
    else:
        # The topic is an internal key, never the subject: only email_subject is.
        result = await pipe.submit(OutreachRequest(
            category=OutreachCategory.NOTIFICATION, topic="internal topic, not a subject",
            email_subject=topic or None,
            context="The complete message body.", salience_score=1.0,
            channel="email", validated_recipient="recipient@example.com", verbatim=True,
        ))
    if subject is None:
        assert result.status == OutreachStatus.FAILED
        smtp_class.assert_not_called()
        return
    assert result.status == OutreachStatus.DELIVERED
    smtp.send_message.assert_called_once()
    message = BytesParser(policy=policy.default).parsebytes(
        smtp.send_message.call_args.args[0].as_bytes(policy=policy.SMTP),
    )
    assert str(message["Subject"]) == subject
    assert message["Bcc"] is None
    assert message["To"] == "recipient@example.com"
    assert message.get_content().strip() == "The complete message body."


# ── self-send / recipient-less terminal guards at the _deliver chokepoint ──


def _email_adapter(from_address):
    from genesis.channels.email_adapter import EmailAdapter
    a = EmailAdapter(
        smtp_host="smtp.invalid", smtp_port=465, username="u",
        password="p", from_address=from_address,
    )
    a.send_message = AsyncMock(return_value="<id@x>")
    return a


def test_email_adapter_exposes_from_address():
    assert _email_adapter("me@self.com").from_address == "me@self.com"


@pytest.mark.asyncio
async def test_email_to_own_address_is_ignored_not_held(
    config, db, mock_drafter, mock_formatter
):
    """A send to the agent's own address is terminally IGNORED — never HELD
    (approval flood) or DEFERred (retry loop)."""
    self_addr = "genesis@example.com"
    adapter = _email_adapter(self_addr)
    gate = AsyncMock()
    pipeline = OutreachPipeline(
        governance=GovernanceGate(config, db),
        drafter=mock_drafter, formatter=mock_formatter,
        channels={"email": adapter}, db=db, config=config,
        recipients={"email": self_addr},  # the misconfigured self default
    )
    pipeline._autonomy_gate = gate
    request = OutreachRequest(
        category=OutreachCategory.NOTIFICATION, topic="hi", context="body",
        salience_score=0.5, signal_type="x", channel="email",
    )

    result = await pipeline.submit_raw("body", request)

    assert result.status == OutreachStatus.IGNORED
    gate.check.assert_not_called()             # never reached the gate (no hold)
    adapter.send_message.assert_not_called()   # never sent


@pytest.mark.asyncio
async def test_email_without_recipient_is_ignored_not_deferred(
    config, db, mock_drafter, mock_formatter
):
    """A recipient-less email is terminally IGNORED, NOT FAILED/deferred — a
    deferred no-recipient email would just loop in the deferred-work queue."""
    adapter = _email_adapter("genesis@example.com")
    pipeline = OutreachPipeline(
        governance=GovernanceGate(config, db),
        drafter=mock_drafter, formatter=mock_formatter,
        channels={"email": adapter}, db=db, config=config,
        recipients={},  # no email default -> recipient resolves to ""
    )
    request = OutreachRequest(
        category=OutreachCategory.NOTIFICATION, topic="hi", context="body",
        salience_score=0.5, signal_type="x", channel="email",
    )

    result = await pipeline.submit_raw("body", request)

    assert result.status == OutreachStatus.IGNORED
    adapter.send_message.assert_not_called()


@pytest.mark.asyncio
async def test_self_send_skipped_on_gate_cleared_resume(
    config, db, mock_drafter, mock_formatter
):
    """The self-guard fires even on the gate_cleared resume path
    (deliver_approved) — an approved self-send must still never be sent."""
    self_addr = "genesis@example.com"
    adapter = _email_adapter(self_addr)
    pipeline = OutreachPipeline(
        governance=GovernanceGate(config, db),
        drafter=mock_drafter, formatter=mock_formatter,
        channels={"email": adapter}, db=db, config=config,
        recipients={"email": self_addr},
    )
    request = OutreachRequest(
        category=OutreachCategory.NOTIFICATION, topic="t", context="c",
        salience_score=0.5, signal_type="x", channel="email",
        validated_recipient=self_addr,
    )
    formatted = FormattedContent(
        text="hi", target=FormatTarget.EMAIL, truncated=False, original_length=2,
    )

    result = await pipeline._deliver(
        "oid", "email", formatted, request, None, gate_cleared=True,
    )

    assert result.status == OutreachStatus.IGNORED
    adapter.send_message.assert_not_called()


@pytest.mark.asyncio
async def test_a_post_send_history_failure_does_not_escape_deliver(
    config, db, mock_drafter, mock_formatter, monkeypatch
):
    """The send is IRREVERSIBLE; everything after it must be too.

    A raise from the history writes propagates to the alert queue's drain,
    which keeps the entry and resends — one alert, two pages, the class issue
    #1781 was — and dedup cannot suppress the retry because it requires the
    delivered_at row that this very failure did not write. Every OTHER
    post-send hook in the block is wrapped with a comment saying a post-send
    raise must never escape; the two writes that matter most were the two that
    were not.
    """
    from genesis.outreach import pipeline as pipeline_mod

    async def boom(*a, **k):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(pipeline_mod.outreach_crud, "create", boom)

    adapter = _email_adapter("genesis@example.com")  # the agent's OWN address
    adapter.send_message = AsyncMock(return_value="msg-1")
    pipeline = OutreachPipeline(
        governance=GovernanceGate(config, db),
        drafter=mock_drafter, formatter=mock_formatter,
        channels={"email": adapter}, db=db, config=config,
        recipients={"email": "ops@example.com"},
    )
    request = OutreachRequest(
        category=OutreachCategory.NOTIFICATION, topic="t", context="c",
        salience_score=0.5, signal_type="x", channel="email",
        validated_recipient="ops@example.com",
    )
    formatted = FormattedContent(
        text="hi", target=FormatTarget.EMAIL, truncated=False, original_length=2,
    )

    result = await pipeline._deliver(
        "oid-post-send", "email", formatted, request, None, gate_cleared=True,
    )

    # The message went out and the caller is told so; the failed bookkeeping
    # is an ERROR line, not a status change and not an exception.
    assert result.status == OutreachStatus.DELIVERED
    adapter.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_deliver_records_history_and_timestamp_in_one_write(
    config, db, mock_drafter, mock_formatter, mock_channel, monkeypatch
):
    """Issue #4144: a confirmed send is recorded with its delivered_at in the
    single create() insert. The old record_delivery second commit must not be
    consulted at all, so even a failing record_delivery cannot strand a
    committed success row with a NULL timestamp."""
    from genesis.outreach import pipeline as pipeline_mod

    captured: dict = {}
    real_create = pipeline_mod.outreach_crud.create

    async def spy_create(db_, **kwargs):
        captured.update(kwargs)
        return await real_create(db_, **kwargs)

    async def boom(*a, **k):
        raise RuntimeError("record_delivery must not be the second commit")

    monkeypatch.setattr(pipeline_mod.outreach_crud, "create", spy_create)
    monkeypatch.setattr(pipeline_mod.outreach_crud, "record_delivery", boom)

    gate = GovernanceGate(config, db)
    pipeline = OutreachPipeline(
        governance=gate,
        drafter=mock_drafter,
        formatter=mock_formatter,
        channels={"telegram": mock_channel},
        db=db,
        config=config,
        recipients={"telegram": "12345"},
    )
    req = OutreachRequest(
        category=OutreachCategory.BLOCKER,
        topic="Atomic history",
        context="Verify one-write recording",
        salience_score=1.0,
        signal_type="atomic_history",
    )
    result = await pipeline.submit_raw("Pre-formatted alert text", req)

    assert result.status == OutreachStatus.DELIVERED
    assert captured.get("delivered_at")  # the timestamp rode the insert itself
    row = await pipeline_mod.outreach_crud.get_by_id(db, result.outreach_id)
    assert row is not None
    assert row["delivered_at"] == captured["delivered_at"]
    assert await pipeline_mod.outreach_crud.delivered_topic_exists(
        db, signal_type="atomic_history", topic="Atomic history",
    ) is True


# ── verbatim (factual notifications skip the LLM drafter) ──────────────────


def _echo_formatter():
    """A formatter that returns its input verbatim, so tests can assert the
    delivered text equals the source (the stock mock_formatter returns a
    constant)."""
    f = MagicMock()
    f.format.side_effect = lambda text, target: FormattedContent(
        text=text, target=target, truncated=False, original_length=len(text),
    )
    return f


@pytest.mark.asyncio
async def test_submit_verbatim_skips_drafter(config, db, mock_drafter, mock_channel):
    """A verbatim request must NOT touch the LLM drafter and must deliver the
    context byte-for-byte. This is the structural guarantee that a factual
    notification can never be creatively rewritten or fabricated."""
    gate = GovernanceGate(config, db)
    pipeline = OutreachPipeline(
        governance=gate,
        drafter=mock_drafter,
        formatter=_echo_formatter(),
        channels={"telegram": mock_channel},
        db=db,
        config=config,
        recipients={"telegram": "12345"},
    )
    req = OutreachRequest(
        category=OutreachCategory.ALERT,
        topic="Task abc123",
        context="Proceeding with task: build a thing (5 steps)",
        salience_score=0.9,
        signal_type="task_progress",
        source_id="task:abc123",
        verbatim=True,
    )
    result = await pipeline.submit(req)

    assert result.status == OutreachStatus.DELIVERED
    mock_drafter.draft.assert_not_called()          # the load-bearing assertion
    assert result.message_content == req.context    # delivered exactly


@pytest.mark.asyncio
async def test_submit_verbatim_empty_context_falls_back_to_topic(
    config, db, mock_drafter, mock_channel,
):
    """Verbatim with an empty context must never deliver an empty string —
    it falls back to the topic (defensive; addresses the reviewer footgun)."""
    gate = GovernanceGate(config, db)
    pipeline = OutreachPipeline(
        governance=gate,
        drafter=mock_drafter,
        formatter=_echo_formatter(),
        channels={"telegram": mock_channel},
        db=db,
        config=config,
        recipients={"telegram": "12345"},
    )
    req = OutreachRequest(
        category=OutreachCategory.ALERT,
        topic="Task abc123",
        context="",
        salience_score=0.9,
        signal_type="task_alert",
        verbatim=True,
    )
    result = await pipeline.submit(req)
    mock_drafter.draft.assert_not_called()
    assert result.message_content == "Task abc123"


@pytest.mark.asyncio
async def test_submit_non_verbatim_still_drafts(config, db, mock_drafter, mock_channel):
    """Regression guard: without verbatim, the drafter is still used (other
    outreach paths are unchanged)."""
    gate = GovernanceGate(config, db)
    pipeline = OutreachPipeline(
        governance=gate,
        drafter=mock_drafter,
        formatter=_echo_formatter(),
        channels={"telegram": mock_channel},
        db=db,
        config=config,
        recipients={"telegram": "12345"},
    )
    req = OutreachRequest(
        category=OutreachCategory.ALERT,
        topic="Health",
        context="disk at 92%",
        salience_score=0.9,
        signal_type="health_alert",
    )
    await pipeline.submit(req)
    mock_drafter.draft.assert_called_once()


# ── voice_text (short spoken TL;DR instead of the full text) ───────────────


def _voice_pipeline(config, db, mock_drafter):
    """Pipeline with a voice channel and task_alert on the voice allowlist."""
    import dataclasses

    voice_cfg = dataclasses.replace(
        config, voice_alert_ids=("task_alert", "task_complete"),
    )
    voice_channel = AsyncMock()
    voice_channel.send_message.return_value = "voice-1"
    telegram = AsyncMock()
    telegram.send_message.return_value = "tg-1"
    pipeline = OutreachPipeline(
        governance=GovernanceGate(voice_cfg, db),
        drafter=mock_drafter,
        formatter=_echo_formatter(),
        channels={"telegram": telegram, "voice": voice_channel},
        db=db,
        config=voice_cfg,
        recipients={"telegram": "12345"},
    )
    return pipeline, voice_channel


@pytest.mark.asyncio
async def test_voice_speaks_voice_text_not_full_message(config, db, mock_drafter):
    """When voice_text is set, the spoken string is the short TL;DR — NOT the
    full delivered text (which may carry paths / tokens the user shouldn't hear
    read aloud)."""
    from unittest.mock import patch

    pipeline, voice_channel = _voice_pipeline(config, db, mock_drafter)
    req = OutreachRequest(
        category=OutreachCategory.ALERT,
        topic="Task abc123",
        context="Build parked by scope gate: reason. Blocked paths: src/genesis/x.py",
        salience_score=0.9,
        signal_type="task_alert",
        source_id="task:abc123",
        verbatim=True,
        voice_text="A build was parked by the safety gate.",
    )
    with patch.object(pipeline, "_in_voice_hours", return_value=True):
        result = await pipeline.submit(req)
    await asyncio.sleep(0)  # let the fire-and-forget voice task record its call

    assert result.message_content == req.context  # Telegram keeps full detail
    voice_channel.send_message.assert_called_once()
    spoken = voice_channel.send_message.call_args.args[1]
    assert spoken == "A build was parked by the safety gate."
    assert "src/genesis" not in spoken  # no path read aloud


@pytest.mark.asyncio
async def test_voice_falls_back_to_full_text_without_voice_text(config, db, mock_drafter):
    """Callers that set no voice_text (e.g. health alerts) keep speaking their
    full text — unchanged behavior."""
    from unittest.mock import patch

    pipeline, voice_channel = _voice_pipeline(config, db, mock_drafter)
    req = OutreachRequest(
        category=OutreachCategory.ALERT,
        topic="Task abc123",
        context="Task completed: build a thing",
        salience_score=0.9,
        signal_type="task_complete",
        source_id="task:abc123",
        verbatim=True,
    )
    with patch.object(pipeline, "_in_voice_hours", return_value=True):
        await pipeline.submit(req)
    await asyncio.sleep(0)

    voice_channel.send_message.assert_called_once()
    assert voice_channel.send_message.call_args.args[1] == "Task completed: build a thing"


@pytest.mark.asyncio
async def test_voice_applies_speech_rendering_to_proactive_text(config, db, mock_drafter):
    """The proactive path applies the same speech rendering as synthesis:
    symbols are spoken ("$" -> "dollars", "<" -> "less than"), markdown is
    stripped, while the delivered (Telegram) text stays untouched."""
    from unittest.mock import patch

    pipeline, voice_channel = _voice_pipeline(config, db, mock_drafter)
    req = OutreachRequest(
        category=OutreachCategory.ALERT,
        topic="Cost alert",
        context="Cost $3.15, latency <5s, pick a|b **now**",
        salience_score=0.9,
        signal_type="task_alert",
        source_id="task:abc123",
        verbatim=True,
    )
    with patch.object(pipeline, "_in_voice_hours", return_value=True):
        result = await pipeline.submit(req)
    await asyncio.sleep(0)

    assert result.message_content == req.context  # delivered text untouched
    voice_channel.send_message.assert_called_once()
    spoken = voice_channel.send_message.call_args.args[1]
    assert "3.15 dollars" in spoken
    assert "less than 5s" in spoken
    assert "a or b" in spoken
    assert "$" not in spoken and "<" not in spoken and "|" not in spoken
    assert "**" not in spoken


@pytest.mark.asyncio
async def test_voice_proactive_truncation_is_marked(config, db, mock_drafter):
    """Long proactive text is cut at the speech budget with the cut marked,
    instead of running raw (unbounded) into the voice channel."""
    from unittest.mock import patch

    pipeline, voice_channel = _voice_pipeline(config, db, mock_drafter)
    req = OutreachRequest(
        category=OutreachCategory.ALERT,
        topic="Long alert",
        context="word " * 800,
        salience_score=0.9,
        signal_type="task_alert",
        source_id="task:abc123",
        verbatim=True,
    )
    with patch.object(pipeline, "_in_voice_hours", return_value=True):
        await pipeline.submit(req)
    await asyncio.sleep(0)

    voice_channel.send_message.assert_called_once()
    spoken = voice_channel.send_message.call_args.args[1]
    assert len(spoken) <= 2000
    assert spoken.endswith("truncated")


@pytest.mark.asyncio
async def test_voice_primary_skipped_delivery_is_ignored_without_history(
    config, db, mock_drafter, mock_formatter,
):
    """A voice adapter reporting nothing speakable (fenced-code-only text)
    must be a terminal skipped (IGNORED) result -- not DELIVERED, not a
    deferred transient failure -- and must write no delivery history, so
    dedup is not blinded by a phantom delivered_at row."""
    from genesis.channels.base import ChannelMessageSkippedError

    voice = AsyncMock()
    voice.send_message = AsyncMock(
        side_effect=ChannelMessageSkippedError(
            "Nothing speakable after speech shaping — message skipped"
        )
    )
    pipeline = OutreachPipeline(
        governance=GovernanceGate(config, db),
        drafter=mock_drafter,
        formatter=mock_formatter,
        channels={"voice": voice},
        db=db,
        config=config,
        recipients={"voice": "home"},
    )
    request = OutreachRequest(
        category=OutreachCategory.NOTIFICATION,
        topic="code only",
        context="```python\ncode\n```",
        salience_score=0.9,
        signal_type="voice_code_only",
        channel="voice",
        validated_recipient="home",
    )
    formatted = FormattedContent(
        text="```python\ncode\n```", target=FormatTarget.GENERIC,
        truncated=False, original_length=17,
    )

    result = await pipeline._deliver("oid-voice-skipped", "voice", formatted, request, None)

    assert result.status == OutreachStatus.IGNORED
    assert result.delivery_id is None
    assert "Nothing speakable" in (result.error or "")
    cursor = await db.execute("SELECT COUNT(*) FROM outreach_history")
    row = await cursor.fetchone()
    assert row[0] == 0


@pytest.mark.asyncio
async def test_empty_delivery_id_is_skipped_not_delivered(
    config, db, mock_drafter, mock_formatter,
):
    """An adapter returning "" (no delivery id) is a skipped send: the
    pipeline must not record delivered_at history or return DELIVERED."""
    voice = AsyncMock()
    voice.send_message = AsyncMock(return_value="")
    pipeline = OutreachPipeline(
        governance=GovernanceGate(config, db),
        drafter=mock_drafter,
        formatter=mock_formatter,
        channels={"voice": voice},
        db=db,
        config=config,
        recipients={"voice": "home"},
    )
    request = OutreachRequest(
        category=OutreachCategory.NOTIFICATION,
        topic="empty id",
        context="hello",
        salience_score=0.9,
        signal_type="voice_empty_id",
        channel="voice",
        validated_recipient="home",
    )
    formatted = FormattedContent(
        text="hello", target=FormatTarget.GENERIC,
        truncated=False, original_length=5,
    )

    result = await pipeline._deliver("oid-voice-empty", "voice", formatted, request, None)

    assert result.status == OutreachStatus.IGNORED
    assert result.delivery_id is None
    cursor = await db.execute("SELECT COUNT(*) FROM outreach_history")
    row = await cursor.fetchone()
    assert row[0] == 0


# ── send-and-wait waiter ordering (context must attach to a REGISTERED waiter) ──
#
# Live failure 2026-07-16: submit_and_wait attached context before any waiter
# existed (registration happened later, inside wait_for_reply). set_context
# silently drops unregistered keys, so every waiter on this path was born
# contextless and standalone replies could never resolve it — they all
# degraded to implicit_activity. These tests drive the REAL ReplyWaiter
# through both send-and-wait paths and assert a standalone reply arriving
# mid-wait resolves the waiter.


def _delivered_result():
    from genesis.outreach.types import OutreachResult

    return OutreachResult(
        outreach_id="o-1", status=OutreachStatus.DELIVERED, channel="telegram",
        message_content="hi", delivery_id="555", chat_id="-100123", thread_id=42,
    )


async def _resolve_when_pending(waiter, text, thread_key):
    for _ in range(200):
        if waiter.pending_count:
            keys = waiter.resolve_scoped_pending(text, thread_key=thread_key)
            if keys:
                return keys
        await asyncio.sleep(0.005)
    return []


@pytest.mark.asyncio
async def test_submit_and_wait_standalone_reply_resolves(config):
    from genesis.outreach.reply_waiter import ReplyWaiter

    pipeline = OutreachPipeline.__new__(OutreachPipeline)
    pipeline._reply_waiter = ReplyWaiter()
    pipeline._inflight_awaited = set()
    pipeline.submit = AsyncMock(return_value=_delivered_result())

    task = asyncio.ensure_future(
        pipeline.submit_and_wait(MagicMock(), timeout_s=5.0),
    )
    keys = await _resolve_when_pending(
        pipeline._reply_waiter, "ok", "-100123:42",
    )
    assert keys == ["555"], "standalone reply did not resolve the waiter"
    result, reply = await task
    assert reply == "ok"
    assert pipeline._reply_waiter.pending_count == 0


@pytest.mark.asyncio
async def test_submit_raw_and_wait_no_key_standalone_reply_resolves(config):
    from genesis.outreach.reply_waiter import ReplyWaiter

    pipeline = OutreachPipeline.__new__(OutreachPipeline)
    pipeline._reply_waiter = ReplyWaiter()
    pipeline._inflight_awaited = set()
    pipeline.submit_raw = AsyncMock(return_value=_delivered_result())

    task = asyncio.ensure_future(
        pipeline.submit_raw_and_wait("txt", MagicMock(), timeout_s=5.0),
    )
    keys = await _resolve_when_pending(
        pipeline._reply_waiter, "approve", "-100123:42",
    )
    assert keys == ["555"]
    result, reply = await task
    assert reply == "approve"


@pytest.mark.asyncio
async def test_submit_raw_and_wait_with_key_still_resolves(config):
    """The pre-registered button-key path keeps working (context on both
    the uuid key and the delivery_id alias)."""
    from genesis.outreach.reply_waiter import ReplyWaiter

    pipeline = OutreachPipeline.__new__(OutreachPipeline)
    pipeline._reply_waiter = ReplyWaiter()
    pipeline._inflight_awaited = set()
    pipeline.submit_raw = AsyncMock(return_value=_delivered_result())

    task = asyncio.ensure_future(
        pipeline.submit_raw_and_wait(
            "txt", MagicMock(), timeout_s=5.0, waiter_key="uuid-1",
        ),
    )
    keys = await _resolve_when_pending(
        pipeline._reply_waiter, "go", "-100123:42",
    )
    assert set(keys) == {"uuid-1", "555"}
    result, reply = await task
    assert reply == "go"


def _button_only_pipeline():
    from genesis.outreach.reply_waiter import ReplyWaiter

    pipeline = OutreachPipeline.__new__(OutreachPipeline)
    pipeline._reply_waiter = ReplyWaiter()
    pipeline._inflight_awaited = set()
    pipeline.submit_raw = AsyncMock(return_value=_delivered_result())
    return pipeline


@pytest.mark.asyncio
async def test_button_only_wait_ignores_typed_and_quoted_replies(config):
    """Host-change approvals: no text in the topic, and no quote-reply to the
    message (its delivery id), may resolve a button-only waiter."""
    pipeline = _button_only_pipeline()
    task = asyncio.ensure_future(pipeline.submit_raw_and_wait(
        "txt", MagicMock(), timeout_s=0.3, waiter_key="uuid-1", button_only=True,
    ))
    for _ in range(200):
        if pipeline._reply_waiter.is_button_only_message(-100123, "555"):
            break
        await asyncio.sleep(0.005)
    # The delivered prompt is recorded under its own chat, from the result.
    assert pipeline._reply_waiter.is_button_only_message(-100123, "555")
    assert not pipeline._reply_waiter.is_button_only_message(777, "555")
    assert pipeline._reply_waiter.resolve_scoped_pending(
        "approve", thread_key="-100123:42") == []
    assert pipeline._reply_waiter.resolve("555", "approve") is False
    _result, reply = await task
    assert reply is None
    assert pipeline._reply_waiter.pending_count == 0
    assert pipeline._reply_waiter._button_only_keys == set()  # cleared on timeout
    assert pipeline._reply_waiter._button_only_msgs == {}


@pytest.mark.asyncio
async def test_button_only_wait_resolves_from_the_button_key(config):
    pipeline = _button_only_pipeline()
    task = asyncio.ensure_future(pipeline.submit_raw_and_wait(
        "txt", MagicMock(), timeout_s=5.0, waiter_key="uuid-1", button_only=True,
    ))
    for _ in range(200):
        if pipeline._reply_waiter.resolve("uuid-1", "approve"):
            break
        await asyncio.sleep(0.005)
    _result, reply = await task
    assert reply == "approve"
    assert pipeline._reply_waiter._button_only_keys == set()  # cleared on tap
    assert pipeline._reply_waiter._button_only_msgs == {}


@pytest.mark.asyncio
async def test_button_only_is_pending_while_the_prompt_is_being_sent(config):
    """The prompt shows before submit_raw returns; a typed word in that gap
    must already meet a pending button-only ask."""
    pipeline = _button_only_pipeline()
    seen = []

    async def send(*_a, **_k):
        seen.append(pipeline._reply_waiter.button_only_pending())
        return _delivered_result()

    pipeline.submit_raw = send
    await pipeline.submit_raw_and_wait(
        "txt", MagicMock(), timeout_s=0.05, waiter_key="uuid-1", button_only=True,
    )
    assert seen == [True]
    assert not pipeline._reply_waiter.button_only_pending()


@pytest.mark.asyncio
@pytest.mark.parametrize("button_only", [True, False])
async def test_a_tap_made_while_the_prompt_is_being_sent_is_kept(config, button_only):
    """A tap that lands before submit_raw returns (its post-send writes) must
    not be lost to a fresh future, on the button-only and the plain button
    (Sentinel) paths alike."""
    pipeline = _button_only_pipeline()

    async def send(*_a, **_k):
        assert pipeline._reply_waiter.resolve("uuid-1", "approve")
        return _delivered_result()

    pipeline.submit_raw = send
    if not button_only:
        pipeline._attach_waiter_context = MagicMock()
    _result, reply = await pipeline.submit_raw_and_wait(
        "txt", MagicMock(), timeout_s=0.5, waiter_key="uuid-1", button_only=button_only,
    )
    assert reply == "approve"


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["raise", "cancel", "undelivered"])
async def test_button_only_record_cleared_when_the_send_fails(config, outcome):
    from genesis.outreach.types import OutreachResult

    pipeline = _button_only_pipeline()
    if outcome in ("raise", "cancel"):
        exc = RuntimeError if outcome == "raise" else asyncio.CancelledError
        pipeline.submit_raw = AsyncMock(side_effect=exc("send failed"))
        with pytest.raises(exc):
            await pipeline.submit_raw_and_wait(
                "txt", MagicMock(), waiter_key="uuid-1", button_only=True,
            )
    else:
        pipeline.submit_raw = AsyncMock(return_value=OutreachResult(
            outreach_id="o-1", status=OutreachStatus.FAILED, channel="telegram",
            message_content="hi",
        ))
        _result, reply = await pipeline.submit_raw_and_wait(
            "txt", MagicMock(), waiter_key="uuid-1", button_only=True,
        )
        assert reply is None
    assert pipeline._reply_waiter._button_only_keys == set()
    assert not pipeline._reply_waiter.button_only_pending()
    assert pipeline._reply_waiter.pending_count == 0


@pytest.mark.asyncio
async def test_button_only_without_a_key_is_refused(config):
    pipeline = _button_only_pipeline()
    with pytest.raises(ValueError, match="waiter_key"):
        await pipeline.submit_raw_and_wait("txt", MagicMock(), button_only=True)


# ── WS-2 P1b: ledger prediction hook at the _deliver chokepoint ──────────────


@pytest.mark.asyncio
async def test_deliver_writes_ledger_predictions(
    config, db, mock_drafter, mock_formatter, mock_channel,
):
    from genesis.db.crud import ledger_predictions

    gate = GovernanceGate(config, db)
    # EXTERNAL channel (discord): reply predictions are created only for external
    # outreach — owner-facing channels (telegram/voice) are skipped, since they solicit
    # no external reply (see test_deliver_owner_channel_skips_ledger_predictions).
    pipeline = OutreachPipeline(
        governance=gate, drafter=mock_drafter, formatter=mock_formatter,
        channels={"discord": mock_channel}, db=db, config=config,
        recipients={"discord": "12345"},
    )
    req = OutreachRequest(
        category=OutreachCategory.SURPLUS, topic="Ledger test", channel="discord",
        context="Predict me", salience_score=0.9, signal_type="surplus_insight",
    )
    result = await pipeline.submit(req)

    rows = await ledger_predictions.list_by_subject(
        db, action_class="outreach_send", subject_ref_id=result.outreach_id,
    )
    assert {r["metric"] for r in rows} == {"reply_received", "positive_engagement"}
    assert all(
        r["provenance"] == "policy_prior" and r["domain"] == "outreach.surplus"
        for r in rows
    )


@pytest.mark.asyncio
async def test_deliver_owner_channel_skips_ledger_predictions(
    config, db, mock_drafter, mock_formatter, mock_channel,
):
    # Owner-facing delivery (telegram) creates NO reply/engagement predictions — the owner
    # gets the message, there is no external reply to predict, so they'd only ever grade as
    # silence and poison outreach calibration.
    from genesis.db.crud import ledger_predictions

    gate = GovernanceGate(config, db)
    pipeline = OutreachPipeline(
        governance=gate, drafter=mock_drafter, formatter=mock_formatter,
        channels={"telegram": mock_channel}, db=db, config=config,
        recipients={"telegram": "12345"},
    )
    req = OutreachRequest(
        category=OutreachCategory.SURPLUS, topic="Owner ping", channel="telegram",
        context="hi", salience_score=0.9, signal_type="surplus_insight",
    )
    result = await pipeline.submit(req)
    rows = await ledger_predictions.list_by_subject(
        db, action_class="outreach_send", subject_ref_id=result.outreach_id,
    )
    assert rows == []  # owner-facing channel → no predictions


@pytest.mark.asyncio
async def test_deliver_threads_stated_confidence(
    config, db, mock_drafter, mock_formatter, mock_channel,
):
    from genesis.db.crud import ledger_predictions

    gate = GovernanceGate(config, db)
    # EXTERNAL channel (discord) — predictions are created only for external outreach.
    pipeline = OutreachPipeline(
        governance=gate, drafter=mock_drafter, formatter=mock_formatter,
        channels={"discord": mock_channel}, db=db, config=config,
        recipients={"discord": "12345"},
    )
    req = OutreachRequest(
        category=OutreachCategory.SURPLUS, topic="Stated", channel="discord",
        context="c", salience_score=0.9, signal_type="surplus_insight",
        stated_confidence=0.3,
    )
    result = await pipeline.submit(req)
    rows = await ledger_predictions.list_by_subject(
        db, action_class="outreach_send", subject_ref_id=result.outreach_id,
    )
    assert rows and all(
        r["provenance"] == "stated" and r["confidence"] == 0.3 for r in rows
    )


@pytest.mark.asyncio
async def test_deliver_survives_ledger_hook_failure(
    config, db, mock_drafter, mock_formatter, mock_channel, monkeypatch,
):
    from genesis.ledger import writers as ledger_writers

    async def _boom(*a, **k):
        raise RuntimeError("ledger down")

    monkeypatch.setattr(ledger_writers, "on_outreach_delivered", _boom)
    gate = GovernanceGate(config, db)
    pipeline = OutreachPipeline(
        governance=gate, drafter=mock_drafter, formatter=mock_formatter,
        channels={"telegram": mock_channel}, db=db, config=config,
        recipients={"telegram": "12345"},
    )
    req = OutreachRequest(
        category=OutreachCategory.SURPLUS, topic="Survive",
        context="c", salience_score=0.9, signal_type="surplus_insight",
    )
    result = await pipeline.submit(req)
    assert result.status == OutreachStatus.DELIVERED


@pytest.mark.asyncio
async def test_held_and_failed_sends_write_no_predictions(
    config, db, mock_drafter, mock_formatter,
):
    """A send that never delivers must never carry a prediction (void-lane
    hygiene: the premise didn't happen)."""
    from genesis.db.crud import ledger_predictions

    failing_channel = AsyncMock()
    failing_channel.send_message.side_effect = RuntimeError("telegram down")
    gate = GovernanceGate(config, db)
    pipeline = OutreachPipeline(
        governance=gate, drafter=mock_drafter, formatter=mock_formatter,
        channels={"telegram": failing_channel}, db=db, config=config,
        recipients={"telegram": "12345"},
    )
    req = OutreachRequest(
        category=OutreachCategory.SURPLUS, topic="Fail",
        context="c", salience_score=0.9, signal_type="surplus_insight",
    )
    result = await pipeline.submit(req)
    assert result.status != OutreachStatus.DELIVERED
    rows = await ledger_predictions.list_by_subject(
        db, action_class="outreach_send", subject_ref_id=result.outreach_id,
    )
    assert rows == []


@pytest.mark.asyncio
async def test_inflight_awaited_concurrent_duplicate_suppressed(config):
    """While an awaited approval is pending, a second identical one is
    SUPPRESSED (never sent) — two identical pending prompts would make a plain
    APPROVE ambiguous (resolve_scoped_pending len(eligible) != 1)."""
    from genesis.outreach.reply_waiter import ReplyWaiter

    pipeline = OutreachPipeline.__new__(OutreachPipeline)
    pipeline._reply_waiter = ReplyWaiter()
    pipeline._inflight_awaited = set()
    pipeline.submit_raw = AsyncMock(return_value=_delivered_result())

    req = OutreachRequest(
        category=OutreachCategory.BLOCKER,
        topic="Grow container root to 40 GiB?",
        context="reply APPROVE / DENY",
        salience_score=1.0,
        signal_type="provision_approval",
    )

    # First call starts waiting (registers a waiter, blocks on the reply).
    task = asyncio.ensure_future(pipeline.submit_raw_and_wait("txt", req, timeout_s=5.0))
    for _ in range(200):
        if pipeline._reply_waiter.pending_count:
            break
        await asyncio.sleep(0.005)
    assert pipeline._reply_waiter.pending_count == 1

    # Second IDENTICAL call while the first is pending -> suppressed, no send.
    pipeline.submit_raw.reset_mock()
    result2, reply2 = await pipeline.submit_raw_and_wait("txt", req, timeout_s=5.0)
    assert result2.status == OutreachStatus.REJECTED
    assert reply2 is None
    pipeline.submit_raw.assert_not_called()
    assert pipeline._reply_waiter.pending_count == 1  # still exactly one prompt

    # Resolve the first; its key releases on completion.
    pipeline._reply_waiter.resolve_scoped_pending("APPROVE", thread_key="-100123:42")
    _r1, reply1 = await task
    assert reply1 == "APPROVE"
    assert pipeline._inflight_awaited == set()


@pytest.mark.asyncio
async def test_inflight_awaited_released_after_timeout_allows_retry(config):
    """A retry after the previous approval TIMED OUT is NOT suppressed — the
    in-flight key releases when the wait ends, the distinction that keeps the
    retry-after-timeout bug fixed (Phase-C 2026-07-18)."""
    from genesis.outreach.reply_waiter import ReplyWaiter

    pipeline = OutreachPipeline.__new__(OutreachPipeline)
    pipeline._reply_waiter = ReplyWaiter()
    pipeline._inflight_awaited = set()
    pipeline.submit_raw = AsyncMock(return_value=_delivered_result())

    req = OutreachRequest(
        category=OutreachCategory.BLOCKER,
        topic="Grow container root to 40 GiB?",
        context="reply APPROVE / DENY",
        salience_score=1.0,
        signal_type="provision_approval",
    )

    # First call times out (no resolver) -> key released.
    _r1, reply1 = await pipeline.submit_raw_and_wait("txt", req, timeout_s=0.05)
    assert reply1 is None
    assert pipeline._inflight_awaited == set()

    # Retry the SAME request -> NOT suppressed, delivered again.
    pipeline.submit_raw.reset_mock()
    _r2, reply2 = await pipeline.submit_raw_and_wait("txt", req, timeout_s=0.05)
    assert reply2 is None
    pipeline.submit_raw.assert_called_once()


@pytest.mark.asyncio
async def test_defer_retry_false_suppresses_the_deferral(config, db, mock_drafter, mock_formatter):
    """A caller with its own durable retry opts out of the pipeline's deferral.

    The alert-queue drain and the recovery worker's re-submissions both set
    defer_retry=False; without the gate the pipeline enqueued a SECOND retrier
    for a delivery someone already owned, and each success was the other's
    duplicate (issue #1781, measured double-page 2026-09-05).
    """
    failing_channel = AsyncMock()
    failing_channel.send_message.side_effect = ConnectionError("Network down")
    mock_deferred = AsyncMock()
    mock_deferred.has_open = AsyncMock(return_value=False)

    gate = GovernanceGate(config, db)
    pipeline = OutreachPipeline(
        governance=gate,
        drafter=mock_drafter,
        formatter=mock_formatter,
        channels={"telegram": failing_channel},
        deferred_queue=mock_deferred,
        db=db,
        config=config,
        recipients={"telegram": "12345"},
    )
    req = OutreachRequest(
        category=OutreachCategory.SURPLUS,
        topic="Defer test",
        context="Will fail delivery; caller owns the retry",
        salience_score=0.9,
        signal_type="queued_alert",
        defer_retry=False,
    )
    result = await pipeline.submit(req)
    assert result.status == OutreachStatus.FAILED
    mock_deferred.enqueue.assert_not_called()
    mock_deferred.has_open.assert_not_awaited()  # gate sits ABOVE the dedup probe


@pytest.mark.asyncio
async def test_unconfigured_channel_is_terminal_and_never_defers(
    config, db, mock_drafter, mock_formatter
):
    """A channel this install cannot reach must NOT enter the retry machinery.

    The counterpart of test_delivery_failure_defers above: a ConnectionError is
    transient and SHOULD defer, but "no webhook is configured for this channel"
    cannot be fixed by retrying — no amount of waiting creates a webhook.

    What deferring costs, all verified in the code rather than assumed:
    resilience/outreach_recovery.py retries a deferred row 5 times over ~2.35h
    (_BACKOFF_SCHEDULE 60/300/900/3600/3600, _MAX_RETRIES 5), rebuilding the
    SAME channel and target_chat_id from the payload each time; on exhaustion it
    files a priority="high" delivery-exhausted observation whose content embeds
    `deferred_id`, so skip_if_duplicate does NOT collapse them across rows. And
    the drain counts DELIVERED/ENGAGED/HELD/IGNORED as terminal while FAILED is
    "transient and retried next cycle" (outreach/scheduler.py), so a FAILED here
    would additionally be re-sent every drain cycle until the 24h age-out.

    IGNORED is the status that stops both, and it already means "the pipeline
    deliberately dropped it" — which is what a misconfigured channel is.
    """
    from genesis.channels.base import ChannelNotConfiguredError

    refusing_channel = AsyncMock()
    refusing_channel.send_message.side_effect = ChannelNotConfiguredError(
        "No Discord webhook configured for channel 'bug-reports'"
    )
    mock_deferred = AsyncMock()
    mock_deferred.has_open = AsyncMock(return_value=False)

    gate = GovernanceGate(config, db)
    pipeline = OutreachPipeline(
        governance=gate,
        drafter=mock_drafter,
        formatter=mock_formatter,
        channels={"telegram": refusing_channel},
        deferred_queue=mock_deferred,
        db=db,
        config=config,
        recipients={"telegram": "12345"},
    )
    req = OutreachRequest(
        category=OutreachCategory.SURPLUS,
        topic="Refusal test",
        context="Channel is not configured",
        salience_score=0.9,
        signal_type="surplus_insight",
    )
    result = await pipeline.submit(req)

    assert result.status == OutreachStatus.IGNORED, (
        "a permanent misconfiguration must be TERMINAL; FAILED would be re-sent "
        "every drain cycle until the 24h age-out"
    )
    mock_deferred.enqueue.assert_not_called()
    # The operator still needs to know WHY — terminal must not mean silent.
    assert "bug-reports" in (result.error or ""), result.error


@pytest.mark.asyncio
async def test_channel_with_no_adapter_at_all_is_terminal_too(
    config, db, mock_drafter, mock_formatter
):
    """The commoner half of the same misconfiguration, and the one the first
    version of this fix missed.

    An install with no ``DISCORD_WEBHOOK_URL`` never registers the Discord
    adapter at all (``runtime/init/outreach.py``), so a Discord send never
    reaches ``send_message`` and never raises ``ChannelNotConfiguredError`` — it
    returns from the no-adapter branch and gets DEFERRED, then retried 5 times
    over ~2.35h and re-attempted every drain cycle until the 24h age-out, each
    exhaustion filing a non-deduping high-priority observation.

    Deferring cannot help: ``self._channels`` is injected once at construction
    and nothing mutates it, so within this process the channel is unreachable.
    """
    mock_deferred = AsyncMock()
    mock_deferred.has_open = AsyncMock(return_value=False)

    gate = GovernanceGate(config, db)
    pipeline = OutreachPipeline(
        governance=gate,
        drafter=mock_drafter,
        formatter=mock_formatter,
        channels={},  # nothing registered — the unconfigured install
        deferred_queue=mock_deferred,
        db=db,
        config=config,
        recipients={"telegram": "12345"},
    )
    req = OutreachRequest(
        category=OutreachCategory.SURPLUS,
        topic="No adapter test",
        context="Nothing is configured at all",
        salience_score=0.9,
        signal_type="surplus_insight",
    )
    result = await pipeline.submit(req)

    assert result.status == OutreachStatus.IGNORED, (
        "a channel with no adapter is unreachable for this whole process; "
        "deferring only buys the retry ladder and the age-out"
    )
    mock_deferred.enqueue.assert_not_called()
    assert "No adapter" in (result.error or ""), result.error


@pytest.mark.asyncio
async def test_missing_recipient_still_defers(
    config, db, mock_drafter, mock_formatter, mock_channel
):
    """The control, and the reason the branch was SPLIT rather than widened.

    A missing recipient is genuinely transient — a reply thread or a later
    configuration read can supply one — so it must keep deferring. A fix that
    made the whole ``not adapter or not recipient`` branch terminal would pass
    the test above while silently dropping recoverable sends.
    """
    mock_deferred = AsyncMock()
    mock_deferred.has_open = AsyncMock(return_value=False)

    gate = GovernanceGate(config, db)
    pipeline = OutreachPipeline(
        governance=gate,
        drafter=mock_drafter,
        formatter=mock_formatter,
        channels={"telegram": mock_channel},
        deferred_queue=mock_deferred,
        db=db,
        config=config,
        recipients={},  # adapter present, recipient absent
    )
    req = OutreachRequest(
        category=OutreachCategory.SURPLUS,
        topic="No recipient test",
        context="Adapter exists, recipient does not",
        salience_score=0.9,
        signal_type="surplus_insight",
    )
    result = await pipeline.submit(req)

    assert result.status == OutreachStatus.FAILED, (
        "a missing recipient is recoverable and must stay retriable"
    )
    mock_deferred.enqueue.assert_called_once()


def _smtp_pipe(monkeypatch, config, db, drafter):
    from genesis.channels.email_adapter import EmailAdapter
    from genesis.content.formatter import ContentFormatter

    smtp = MagicMock()
    smtp_class = MagicMock()
    smtp_class.return_value.__enter__.return_value = smtp
    monkeypatch.setattr("genesis.channels.email_adapter.smtplib.SMTP_SSL", smtp_class)
    adapter = EmailAdapter("smtp.invalid", 465, "user", "password", "sender@example.com")
    pipe = OutreachPipeline(
        GovernanceGate(config, db), drafter, ContentFormatter(), {"email": adapter},
        db=db, config=config,
    )
    return pipe, smtp


def _sent_subject(smtp):
    from email import policy
    from email.parser import BytesParser

    message = BytesParser(policy=policy.default).parsebytes(
        smtp.send_message.call_args.args[0].as_bytes(policy=policy.SMTP),
    )
    return str(message["Subject"])


@pytest.mark.asyncio
@pytest.mark.parametrize(("given", "expected"), [
    ("Weekly backup report", "Weekly backup report"),
    ("A" * 240, "A" * 200),
    (None, "Message from Genesis"),  # safety net only: never the body
])
async def test_an_email_is_sent_with_its_authors_subject(config, db, monkeypatch, given, expected):
    pipe, smtp = _smtp_pipe(monkeypatch, config, db, None)
    result = await pipe.submit(OutreachRequest(
        category=OutreachCategory.NOTIFICATION, topic="The backup finished overnight and",
        email_subject=given,
        context="The backup finished overnight and all checks passed.", salience_score=1.0,
        channel="email", validated_recipient="recipient@example.com", verbatim=True,
    ))
    assert result.status == OutreachStatus.DELIVERED
    assert _sent_subject(smtp) == expected


@pytest.mark.asyncio
async def test_the_drafter_is_never_asked_to_name_an_email(config, db, monkeypatch):
    drafter = MagicMock()
    drafter.draft = AsyncMock()
    pipe, _ = _smtp_pipe(monkeypatch, config, db, drafter)
    await pipe.submit(OutreachRequest(
        category=OutreachCategory.NOTIFICATION, topic="t", context="Body.", salience_score=1.0,
        channel="email", validated_recipient="recipient@example.com", verbatim=True,
    ))
    drafter.draft.assert_not_awaited()
    assert not [c for c in drafter.method_calls if "subject" in c[0]]


@pytest.mark.asyncio
async def test_resume_sends_the_approved_subject(config, db, monkeypatch):
    pipe, smtp = _smtp_pipe(monkeypatch, config, db, None)
    result = await pipe.deliver_approved({
        "category": "notification", "message": "Body.",
        "validated_recipient": "recipient@example.com",
    }, subject="Try Genesis")
    assert result.status == OutreachStatus.DELIVERED
    assert _sent_subject(smtp) == "Try Genesis"


@pytest.mark.asyncio
async def test_a_deferred_email_keeps_its_subject(config, db, mock_formatter):
    failing = AsyncMock()
    failing.send_message.side_effect = ConnectionError("Network down")
    deferred = AsyncMock()
    deferred.has_open = AsyncMock(return_value=False)
    pipe = OutreachPipeline(
        governance=GovernanceGate(config, db), drafter=None, formatter=mock_formatter,
        channels={"email": failing}, deferred_queue=deferred, db=db, config=config,
        recipients={"email": "recipient@example.com"},
    )
    await pipe.submit(OutreachRequest(
        category=OutreachCategory.NOTIFICATION, topic="t", email_subject="Try Genesis",
        context="Body.", salience_score=1.0, channel="email", verbatim=True,
        validated_recipient="recipient@example.com",
    ))
    payload = json.loads(deferred.enqueue.call_args.kwargs["payload"])
    assert payload["email_subject"] == "Try Genesis"


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["key ", "A" * 200 + " "])
async def test_a_quarantined_subject_is_refused_before_the_approval_gate(
    config, db, monkeypatch, prefix,
):
    pipe, smtp = _smtp_pipe(monkeypatch, config, db, None)
    held = MagicMock()
    held.check = AsyncMock()
    pipe.set_autonomy_gate(held)
    result = await pipe.submit(OutreachRequest(
        category=OutreachCategory.NOTIFICATION, topic="t",
        email_subject=prefix + "sk-abcdefghij1234567890ABCDXYZ",
        context="Body.", salience_score=1.0, channel="email", verbatim=True,
        validated_recipient="recipient@example.com",
    ))
    assert result.status == OutreachStatus.FAILED
    assert result.error == "Subject scan quarantine"
    held.check.assert_not_called()
    smtp.send_message.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "value",
    ["nvapi-" + "a" * 40, "eyJ" + "a" * 20 + "." + "b" * 20 + "." + "c" * 43],
    ids=["nvidia", "jwt"],
)
async def test_a_subject_with_a_shared_credential_shape_is_refused_before_the_approval_gate(
    config, db, monkeypatch, value,
):
    # Shapes the scanner adopts from the shared table; synthetic, built from parts.
    pipe, smtp = _smtp_pipe(monkeypatch, config, db, None)
    held = MagicMock()
    held.check = AsyncMock()
    pipe.set_autonomy_gate(held)
    result = await pipe.submit(OutreachRequest(
        category=OutreachCategory.NOTIFICATION, topic="t",
        email_subject="Your access " + value,
        context="Body.", salience_score=1.0, channel="email", verbatim=True,
        validated_recipient="recipient@example.com",
    ))
    assert result.status == OutreachStatus.FAILED
    assert result.error == "Subject scan quarantine"
    held.check.assert_not_called()
    smtp.send_message.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("original", ["A" * 200, "A" * 240, "Re: " + "A" * 200])
async def test_reply_preserves_full_thread_subject_in_mime(config, db, monkeypatch, original):
    import genesis.mcp.outreach_mcp as mcp_mod

    pipe, smtp = _smtp_pipe(monkeypatch, config, db, None)
    monkeypatch.setattr(mcp_mod, "_pipeline", pipe)
    monkeypatch.setattr(mcp_mod, "_db", db)
    monkeypatch.setattr("genesis.db.crud.email_threads.get_thread", AsyncMock(return_value={
        "recipient": "recipient@example.com", "subject": original,
    }))
    send = (await mcp_mod.mcp.get_tool("outreach_send")).fn
    await send(
        message="Following up.", category="notification", channel="email",
        thread_id="t1", salience_score=1.0,
    )
    expected = original if original.startswith("Re:") else f"Re: {original}"
    assert _sent_subject(smtp) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("category", "subject", "validated", "gated"),
    [
        ("alert", "relay", None, False),
        ("alert", "relay", "owner@example.com", False),
        ("alert", "relay", "stranger@example.com", True),
        ("alert", "Weekly report", None, True),
        ("notification", "relay", None, True),
    ],
)
async def test_only_a_relay_alert_to_the_owner_skips_the_email_gate(
    config, db, monkeypatch, category, subject, validated, gated,
):
    from genesis.outreach.types import OWNER_RELAY_ALERT_SUBJECT

    pipe, smtp = _smtp_pipe(monkeypatch, config, db, None)
    pipe._recipients = {"email": "owner@example.com"}
    held = MagicMock()
    held.check = AsyncMock(return_value=MagicMock(allow=False, pending_id="p1"))
    pipe.set_autonomy_gate(held)
    result = await pipe.submit(OutreachRequest(
        category=OutreachCategory(category), topic="t",
        email_subject=OWNER_RELAY_ALERT_SUBJECT if subject == "relay" else subject,
        context="A relayed session acted.", salience_score=1.0, channel="email",
        verbatim=True, validated_recipient=validated,
    ))
    assert held.check.called is gated
    assert (result.status == OutreachStatus.HELD) is gated
    assert smtp.send_message.called is not gated


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("summary", "sent_summary"),
    [("Booked the call for Tuesday", True), ("Saved it to /home/someone/private/notes.txt", False)],
)
async def test_a_relay_alert_keeps_its_summary_unless_the_scan_would_block_it(
    config, db, monkeypatch, summary, sent_summary,
):
    from genesis.outreach.types import OWNER_RELAY_ALERT_SUBJECT

    pipe, smtp = _smtp_pipe(monkeypatch, config, db, None)
    pipe._recipients = {"email": "owner@example.com"}
    head = "[abcd1234] Acted on your behalf via alpha: used outreach_send; ended done."
    result = await pipe.submit(OutreachRequest(
        category=OutreachCategory.ALERT, topic="t", email_subject=OWNER_RELAY_ALERT_SUBJECT,
        context=f'{head} Session said: "{summary}"', salience_score=1.0, channel="email",
        verbatim=True,
    ))
    assert result.status == OutreachStatus.DELIVERED
    body = smtp.send_message.call_args.args[0].get_content()
    assert head in body and (summary in body) is sent_summary


@pytest.mark.asyncio
async def test_a_relay_alert_the_scan_blocks_even_without_its_summary_goes_as_a_fixed_notice(
    config, db, monkeypatch,
):
    from genesis.outreach.types import OWNER_RELAY_ALERT_SUBJECT

    pipe, smtp = _smtp_pipe(monkeypatch, config, db, None)
    pipe._recipients = {"email": "owner@example.com"}
    # The head itself carries what the scan blocks (here, in the peer's name).
    head = (
        "[abcd1234] Acted on your behalf via /home/someone/private/notes.txt: "
        "used outreach_send; ended done."
    )
    result = await pipe.submit(OutreachRequest(
        category=OutreachCategory.ALERT, topic="t", email_subject=OWNER_RELAY_ALERT_SUBJECT,
        context=f'{head} Session said: "Booked it"', salience_score=1.0, channel="email",
        verbatim=True,
    ))
    assert result.status == OutreachStatus.DELIVERED
    body = smtp.send_message.call_args.args[0].get_content().strip()
    assert body == (
        "[abcd1234] A relayed session may have acted; details withheld by the content scan."
    )



# --- #5287: relay reports and skill proposals post to the Activity topic ---


def _topic_pipe(config, db, mock_drafter, mock_formatter):
    """A Telegram pipeline whose topic manager maps categories as production does."""
    from genesis.channels.telegram.topics import TopicManager

    telegram = AsyncMock()
    telegram.send_message.return_value = "tg-1"
    tm = MagicMock()
    real = TopicManager.__new__(TopicManager)
    tm.resolve_outreach_category.side_effect = real.resolve_outreach_category
    tm.get_or_create_persistent = AsyncMock(return_value=7)
    pipeline = OutreachPipeline(
        governance=GovernanceGate(config, db),
        drafter=mock_drafter,
        formatter=mock_formatter,
        channels={"telegram": telegram},
        db=db,
        config=config,
        recipients={"telegram": "12345"},
    )
    pipeline.set_forum_chat_id(-100123)
    pipeline.set_topic_manager(tm)
    return pipeline, tm


def _relay_alert():
    from genesis.outreach.types import OWNER_RELAY_ALERT_SUBJECT

    return OutreachRequest(
        category=OutreachCategory.ALERT, topic="t", email_subject=OWNER_RELAY_ALERT_SUBJECT,
        context="[abcd1234] Acted on your behalf via alpha: used outreach_send; ended done.",
        salience_score=1.0, channel="telegram", verbatim=True,
    )


@pytest.mark.asyncio
async def test_a_relay_alert_posts_to_the_activity_topic(config, db, mock_drafter, mock_formatter):
    pipeline, tm = _topic_pipe(config, db, mock_drafter, mock_formatter)

    result = await pipeline.submit(_relay_alert())

    assert result.status == OutreachStatus.DELIVERED
    tm.get_or_create_persistent.assert_awaited_once_with("activity")


@pytest.mark.asyncio
async def test_a_skill_proposal_posts_to_the_activity_topic(config, db, mock_drafter, mock_formatter):
    pipeline, tm = _topic_pipe(config, db, mock_drafter, mock_formatter)

    result = await pipeline.submit(OutreachRequest(
        category=OutreachCategory.ALERT, topic="Skill improvement: demo",
        context="Skill 'demo' has a minor improvement proposal: tighter steps",
        salience_score=0.6, signal_type="skill_proposal", channel="telegram", verbatim=True,
    ))

    assert result.status == OutreachStatus.DELIVERED
    tm.get_or_create_persistent.assert_awaited_once_with("activity")


@pytest.mark.asyncio
async def test_any_other_alert_still_posts_to_alerts(config, db, mock_drafter, mock_formatter):
    pipeline, tm = _topic_pipe(config, db, mock_drafter, mock_formatter)

    result = await pipeline.submit(OutreachRequest(
        category=OutreachCategory.ALERT, topic="Disk filling",
        context="Disk at 91%", salience_score=1.0, signal_type="health_alert",
        channel="telegram", verbatim=True,
    ))

    assert result.status == OutreachStatus.DELIVERED
    tm.get_or_create_persistent.assert_awaited_once_with("alert")


@pytest.mark.asyncio
async def test_a_relay_alert_keeps_its_category_and_governance(config, db, mock_drafter, mock_formatter):
    """Only the topic moves: category and the governance verdict are as before."""
    request = _relay_alert()
    expected = await GovernanceGate(config, db).check(request)
    pipeline, _tm = _topic_pipe(config, db, mock_drafter, mock_formatter)

    result = await pipeline.submit(request)

    assert result.governance_result == expected
    # What was actually delivered is still an ALERT (changing the category is the
    # named wrong fix: it would drop the relay report's delivery guarantees).
    rows = await (await db.execute("SELECT category FROM outreach_history")).fetchall()
    assert [r[0] for r in rows] == ["alert"]


@pytest.mark.asyncio
async def test_a_drained_relay_alert_posts_to_activity(config, db, mock_drafter, mock_formatter):
    """The queue drain's shape: signal pending_queue, no retry, the reserved subject."""
    from genesis.outreach.types import OWNER_RELAY_ALERT_SUBJECT

    pipeline, tm = _topic_pipe(config, db, mock_drafter, mock_formatter)
    text = "[abcd1234] Acted on your behalf via alpha: used outreach_send; ended done."
    result = await pipeline.submit_raw(text, OutreachRequest(
        category=OutreachCategory.ALERT, topic=text[:100], email_subject=OWNER_RELAY_ALERT_SUBJECT,
        context=text, salience_score=0.7, signal_type="pending_queue", channel="telegram",
        defer_retry=False,
    ))

    assert result.status == OutreachStatus.DELIVERED
    tm.get_or_create_persistent.assert_awaited_once_with("activity")
