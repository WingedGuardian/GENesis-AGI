"""WS-8 PR-D full-slice E2E — the headline earn/lose loop through REAL components
(gate + pipeline + resolution watcher + promotion handler + flag), only the email
adapter is faked.

Narrative asserted end to end:
  cold reply HOLDS (all-ASK) → owner approves N → cell earns competence →
  becomes promotable → owner approves a promotion proposal → cell GRANTED →
  a reply now sends AUTONOMOUSLY and is logged → owner flags it as bad →
  the cell craters back to ASK (trust is easy to lose).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import aiosqlite
import pytest

from genesis.autonomy.approval import ApprovalManager
from genesis.autonomy.email_gate import EmailAutonomyGate
from genesis.autonomy.email_gate_watcher import drain_pending_email_sends
from genesis.autonomy.types import CellState
from genesis.content.types import FormatTarget, FormattedContent
from genesis.db.crud import autonomous_email_sends as aes
from genesis.db.crud import capability_grants as cg
from genesis.db.crud import ego as ego_crud
from genesis.db.crud import pending_email_sends as pes
from genesis.db.schema import create_all_tables
from genesis.ego.cadence import EgoCadenceManager
from genesis.ego.cell_promotion import handle_cell_promotion_resolution
from genesis.outreach.config import OutreachConfig, QuietHours
from genesis.outreach.governance import GovernanceGate
from genesis.outreach.pipeline import OutreachPipeline
from genesis.outreach.types import OutreachCategory, OutreachRequest, OutreachStatus

_CELL = {"domain": "email", "verb": "send", "risk_class": "standard"}


class _Rt:
    """Minimal runtime double for the resolution watcher (reads _db + pipeline)."""

    def __init__(self, db, pipeline):
        self._db = db
        self._outreach_pipeline = pipeline


@pytest.fixture
def config():
    return OutreachConfig(
        quiet_hours=QuietHours(start="22:00", end="07:00"),
        channel_preferences={"default": "email"},
        thresholds={"blocker": 0.0, "surplus": 0.0},
        max_daily=999,
        surplus_daily=999,
        content_daily=999,
        notification_daily=999,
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


def _pipeline(config, db, adapter):
    formatter = MagicMock()
    formatter.format.return_value = FormattedContent(text="re: hi", target=FormatTarget.EMAIL)
    pipe = OutreachPipeline(
        governance=GovernanceGate(config, db),
        drafter=AsyncMock(),
        formatter=formatter,
        channels={"email": adapter},
        db=db,
        config=config,
        recipients={"email": "fallback@example.com"},
    )
    pipe.set_autonomy_gate(
        EmailAutonomyGate(db=db, approval_manager=ApprovalManager(db=db), event_bus=None)
    )
    return pipe


async def _add_inbound(db, thread, sender):
    await db.execute(
        "INSERT INTO email_thread_messages (thread_id, message_id, direction, sender, received_at) "
        "VALUES (?, ?, 'received', ?, ?)",
        (thread, f"m-{thread}", sender, "2026-06-21T00:00:00"),
    )
    await db.commit()


def _reply(recipient="alice@example.com", thread="t1"):
    return OutreachRequest(
        category=OutreachCategory.SURPLUS,
        topic="re: hi",
        context="body",
        salience_score=0.9,
        signal_type="email_reply",
        channel="email",
        validated_recipient=recipient,
        thread_id=thread,
    )


async def _approve_all_held_and_drain(db, rt):
    mgr = ApprovalManager(db=db)
    for row in await pes.list_held(db):
        await mgr.resolve(row["request_id"], status="approved")
    return await drain_pending_email_sends(rt)


@pytest.mark.asyncio
async def test_full_earn_grant_send_flag_demote_loop(config, db):
    adapter = AsyncMock()
    adapter.send_message.return_value = "<m@x>"
    pipe = _pipeline(config, db, adapter)
    rt = _Rt(db, pipe)
    await _add_inbound(db, "t1", "alice@example.com")  # known correspondent

    # 1. COLD START (all-ASK): the very first autonomous reply HOLDS, not sent.
    r = await pipe.submit_raw("re: hi", _reply())
    assert r.status == OutreachStatus.HELD
    adapter.send_message.assert_not_called()
    # the gate created the cell at ASK on first sight (CLASSIFY), not GRANTED
    assert (await cg.get_cell(db, **_CELL))["state"] == CellState.ASK.value

    # 2. EARN: owner approves 5 held replies → 5 successes on the standard cell.
    sent = await _approve_all_held_and_drain(db, rt)
    assert sent == 1  # the one held above, now approved+delivered
    for _ in range(4):
        await pipe.submit_raw("re: hi", _reply())
        await _approve_all_held_and_drain(db, rt)
    cell = await cg.get_cell(db, **_CELL)
    assert cell["successes"] == 5 and cell["state"] == CellState.ASK.value

    # 3. PROMOTABLE: the cell now qualifies for an owner-approved promotion.
    cands = await cg.detect_promotable_cells(db)
    assert [c["id"] for c in cands] == ["email:send:standard"]

    # 4. PROMOTE: build the real cadence proposal, owner approves it → GRANTED.
    #    The proposal is stored and approved first, as a real approval is: the
    #    handler claims the stored approved row before it promotes.
    built = EgoCadenceManager._build_cell_promotion_proposal(cands[0])
    await ego_crud.create_proposal(
        db,
        id="promo1",
        action_type=built["action_type"],
        action_category=built["action_category"],
        content=built["content"],
        rationale=built["rationale"],
        confidence=built["confidence"],
        urgency=built["urgency"],
        expected_outputs=json.dumps(built["expected_outputs"]),
    )
    await ego_crud.resolve_proposal(db, "promo1", status="approved")
    prop = await ego_crud.get_proposal(db, "promo1")
    assert await handle_cell_promotion_resolution(db, prop, "approved") is True
    assert (await cg.get_cell(db, **_CELL))["state"] == CellState.GRANTED.value
    stored = await ego_crud.get_proposal(db, "promo1")
    assert stored["status"] == "executed"
    assert stored["user_response"] == "cell email:send:standard promoted to GRANTED"

    # 5. AUTONOMOUS SEND: a reply now goes out WITHOUT holding, and is logged.
    adapter.send_message.reset_mock()
    r = await pipe.submit_raw("re: hi", _reply())
    assert r.status == OutreachStatus.DELIVERED
    adapter.send_message.assert_called_once()
    log = await aes.list_recent(db)
    assert len(log) == 1 and log[0]["recipient"] == "alice@example.com"
    cell = await cg.get_cell(db, **_CELL)
    assert cell["successes"] == 5  # autonomous use is NOT a success signal
    assert cell["last_used_at"] is not None

    # 6. FLAG: owner flags the autonomous send as bad (the dashboard route's
    #    orchestration) → records a correction → the cell craters back to ASK.
    now = datetime.now(UTC).isoformat()
    flagged = await aes.mark_flagged(db, log[0]["id"], flagged_at=now)
    assert flagged is True
    state = await cg.record_correction(db, origin_class="first_party", updated_at=now, **_CELL)
    assert state == CellState.ASK
    cell = await cg.get_cell(db, **_CELL)
    assert cell["state"] == CellState.ASK.value
    assert cell["weighted_corrections"] >= 1.0  # crater deepens re-earn

    # 7. Re-flag is idempotent: no second demotion path is taken.
    assert await aes.mark_flagged(db, log[0]["id"], flagged_at=now) is False


@pytest.mark.asyncio
async def test_granted_bulk_autonomous_send_stamps_prospect_contacted(config, db, monkeypatch):
    """The GRANTED-cell autonomous path delivers INLINE in pipeline._deliver, NEVER
    through the email-gate drain — so the loop-fix (advance the prospect
    active → contacted) must fire there too. Without it, a delivered cold send leaves
    the prospect 'active' forever once BULK graduates, and the campaign re-pitches it
    every tick, unsupervised — the highest-stakes moment for the loop-fix to hold."""
    from genesis.db.crud import capability_grants as cg
    from genesis.db.crud import marketing_prospects as mp

    _ts = "2026-06-21T00:00:00"
    monkeypatch.setattr("genesis.outreach.marketing_config.effective_mode", lambda: "live")
    await cg.ensure_cell(db, domain="email", verb="send", risk_class="bulk", updated_at=_ts)
    await db.execute(
        "UPDATE capability_grants SET state = 'granted', granted_at = ? WHERE id = ?",
        (_ts, cg.cell_id("email", "send", "bulk")),
    )
    await db.commit()
    await mp.create(db, id="p1", email="prospect@example.com", created_at=_ts, updated_at=_ts)

    adapter = AsyncMock()
    adapter.send_message.return_value = "<m@x>"
    pipe = _pipeline(config, db, adapter)

    req = OutreachRequest(
        category=OutreachCategory.NOTIFICATION,
        topic="cold pitch",
        context="body",
        salience_score=0.5,
        signal_type="marketing_cold",
        channel="email",
        validated_recipient="prospect@example.com",
        labeled_surplus=True,  # → classifies BULK at the gate
        verbatim=True,
    )
    r = await pipe.submit_raw("cold pitch", req)
    assert r.status == OutreachStatus.DELIVERED  # autonomous — no hold
    adapter.send_message.assert_called_once()
    assert (await mp.get_by_id(db, "p1"))[
        "status"
    ] == "contacted"  # loop-fix at the granted chokepoint
    assert await mp.list_active(db) == []


@pytest.mark.asyncio
async def test_granted_bulk_send_survives_stamp_failure(config, db, monkeypatch):
    """The granted-path contact-stamp runs AFTER the irreversible adapter.send, so a
    transient DB error in the stamp must NOT raise out of _deliver: the message is
    already out, and a post-send raise would report FAILED (re-attempt → dup) and
    strand thread registration. Assert the send still reports DELIVERED and the
    adapter was called exactly once despite the stamp blowing up (best-effort wrap).
    RED on the pre-wrap bare-await code."""
    from genesis.db.crud import capability_grants as cg
    from genesis.db.crud import marketing_prospects as mp

    _ts = "2026-06-21T00:00:00"
    monkeypatch.setattr("genesis.outreach.marketing_config.effective_mode", lambda: "live")
    await cg.ensure_cell(db, domain="email", verb="send", risk_class="bulk", updated_at=_ts)
    await db.execute(
        "UPDATE capability_grants SET state = 'granted', granted_at = ? WHERE id = ?",
        (_ts, cg.cell_id("email", "send", "bulk")),
    )
    await db.commit()
    await mp.create(db, id="p1", email="prospect@example.com", created_at=_ts, updated_at=_ts)

    async def _boom(*a, **k):
        raise RuntimeError("simulated DB error stamping the prospect post-send")

    monkeypatch.setattr(mp, "mark_contacted_in_recipient", _boom)

    adapter = AsyncMock()
    adapter.send_message.return_value = "<m@x>"
    pipe = _pipeline(config, db, adapter)

    req = OutreachRequest(
        category=OutreachCategory.NOTIFICATION,
        topic="cold pitch",
        context="body",
        salience_score=0.5,
        signal_type="marketing_cold",
        channel="email",
        validated_recipient="prospect@example.com",
        labeled_surplus=True,  # → classifies BULK at the gate
        verbatim=True,
    )
    r = await pipe.submit_raw("cold pitch", req)
    assert r.status == OutreachStatus.DELIVERED  # completed send NOT broken by the stamp failure
    adapter.send_message.assert_called_once()  # sent exactly once — no re-attempt


@pytest.mark.asyncio
async def test_granted_partly_refused_send_stamps_only_accepted_prospect(config, db, monkeypatch):
    """The GRANTED-cell path stamps inline in pipeline._deliver, so it must pass the
    adapter's refused set too: a prospect the server refused stays active. RED if
    `refused=` is dropped from the granted-path stamp call.

    The BULK scope guard admits only a single curated prospect on a granted cell
    (email_gate.py, `recipient_not_curated`), and smtplib raises when its only
    recipient is refused, so a real partial refusal cannot reach this path today.
    The fake delivery id below pins the hand-off itself, so a later path that does
    send to several recipients inherits it."""
    from genesis.channels.email_adapter import EmailDeliveryId
    from genesis.db.crud import capability_grants as cg
    from genesis.db.crud import marketing_prospects as mp

    _ts = "2026-06-21T00:00:00"
    monkeypatch.setattr("genesis.outreach.marketing_config.effective_mode", lambda: "live")
    await cg.ensure_cell(db, domain="email", verb="send", risk_class="bulk", updated_at=_ts)
    await db.execute(
        "UPDATE capability_grants SET state = 'granted', granted_at = ? WHERE id = ?",
        (_ts, cg.cell_id("email", "send", "bulk")),
    )
    await db.commit()
    await mp.create(db, id="p1", email="prospect@example.com", created_at=_ts, updated_at=_ts)

    adapter = AsyncMock()
    adapter.send_message.return_value = EmailDeliveryId(
        "<m@example.com>", {"prospect@example.com": (450, b"mailbox busy")}
    )
    pipe = _pipeline(config, db, adapter)

    req = OutreachRequest(
        category=OutreachCategory.NOTIFICATION,
        topic="cold pitch",
        context="body",
        salience_score=0.5,
        signal_type="marketing_cold",
        channel="email",
        validated_recipient="prospect@example.com",
        labeled_surplus=True,  # → classifies BULK at the gate
        verbatim=True,
    )
    r = await pipe.submit_raw("cold pitch", req)
    assert r.status == OutreachStatus.DELIVERED  # granted: no hold
    adapter.send_message.assert_called_once()
    assert r.refused_recipients == ("prospect@example.com",)
    assert (await mp.get_by_id(db, "p1"))["status"] == "active"  # refused: not stamped


@pytest.mark.asyncio
async def test_partly_refused_approved_send_stamps_only_accepted_prospect(config, db, monkeypatch):
    """Through the real pipeline and drain: the adapter's delivery id names a
    recipient the server refused, the pipeline result carries it, and the drain
    stamps only the prospect the server accepted."""
    from genesis.autonomy import email_gate_watcher as egw
    from genesis.channels.email_adapter import EmailDeliveryId
    from genesis.db.crud import marketing_prospects as mp

    _ts = "2026-06-21T00:00:00"
    monkeypatch.setattr(egw, "_marketing_mode", lambda: "observe")
    for pid, email in (("p1", "one@example.com"), ("p2", "two@example.com")):
        await mp.create(db, id=pid, email=email, created_at=_ts, updated_at=_ts)
    mgr = ApprovalManager(db=db)
    rid = await mgr.request_approval(
        action_type="email_capability_gate",
        action_class="costly_reversible",
        description="d",
        context=json.dumps({"subject": "hi"}),
    )
    await mgr.resolve(rid, status="approved")
    await pes.create(
        db,
        id="h1",
        request_id=rid,
        validated_recipient="One <one@example.com>, Two <two@example.com>",
        category="notification",
        message="follow-up",
        held_at=_ts,
        cell_domain="email",
        cell_verb="send",
        cell_risk_class="identity",
    )

    adapter = AsyncMock()
    adapter.send_message.return_value = EmailDeliveryId(
        "<m@example.com>", {"two@example.com": (450, b"mailbox busy")}
    )
    pipe = _pipeline(config, db, adapter)

    assert await drain_pending_email_sends(_Rt(db, pipe)) == 1
    adapter.send_message.assert_called_once()
    assert (await pes.get_by_id(db, "h1"))["status"] == "sent"
    assert (await mp.get_by_id(db, "p1"))["status"] == "contacted"
    assert (await mp.get_by_id(db, "p2"))["status"] == "active"
