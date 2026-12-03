"""Real durable queues, governed delivery and HTTP collection/reply cycle."""

import asyncio
import json
from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from genesis.channels.agent_adapter import AgentChannelAdapter
from genesis.content.formatter import ContentFormatter
from genesis.outreach.config import QUIET_HOURS_DISABLED, OutreachConfig
from genesis.outreach.governance import GovernanceGate
from genesis.outreach.pipeline import OutreachPipeline
from genesis.outreach.scheduler import OutreachScheduler
from genesis.peers.conversation import ConversationRefusal
from genesis.peers.outbox import Outbox, PeerEnvelope
from tests.test_peers.test_conversation import (
    ROOT,
    message,
    sdk_client,
    sdk_send,
    sdk_settle,
)
from tests.test_peers.test_conversation import bridge as bridge
from tests.test_peers.test_conversation import http_bridge as http_bridge


def pipeline(b, **changes):
    config = OutreachConfig(
        quiet_hours=QUIET_HOURS_DISABLED,
        channel_preferences={"default": "telegram"},
        thresholds={"notification": 0},
        max_daily=999,
        surplus_daily=999,
        content_daily=999,
        notification_daily=999,
        morning_report_time="07:00",
        engagement_timeout_hours=24,
        engagement_poll_minutes=60,
    )
    config = replace(config, **changes)
    return OutreachPipeline(
        GovernanceGate(config, b.db),
        AsyncMock(),
        ContentFormatter(),
        {"agent": AgentChannelAdapter(b.db)},
        db=b.db,
        config=config,
    )


async def test_store_retry_ack_retains_anchor_and_owner_scope(bridge):
    outbox = Outbox(bridge.registry)
    envelope, existing = await outbox.prepare("alpha", "What do you think?")
    assert existing is None
    await outbox.put(envelope)
    assert await outbox.put(envelope) == envelope.message_id
    rows, _ = await outbox.poll(bridge.identities["alpha"])
    assert rows[0]["message"] == envelope.message
    assert await outbox.poll(bridge.identities["beta"]) == ([], "")
    with pytest.raises(ConversationRefusal, match="not_found"):
        await outbox.ack(bridge.identities["beta"], envelope.message_id)
    with pytest.raises(ConversationRefusal, match="state_conflict"):
        await outbox.prepare("alpha", "Changed retry", message_id=envelope.message_id)
    await outbox.ack(bridge.identities["alpha"], envelope.message_id)
    await outbox.ack(bridge.identities["alpha"], envelope.message_id)
    assert await outbox.poll(bridge.identities["alpha"]) == ([], "")
    _, anchor = await outbox.prepare("alpha", "What do you think?", message_id=envelope.message_id)
    assert anchor["acknowledged_at"]
    assert (await (await bridge.db.execute("SELECT count(*) FROM peer_outbox")).fetchone())[0] == 1


async def test_poll_pages_do_not_consume_and_keep_acked_cursor(bridge):
    box = Outbox(bridge.registry)
    sent = []
    for i in range(3):
        env, _ = await box.prepare("alpha", f"Question {i}")
        await box.put(env)
        sent.append(env)
    first, token = await box.poll(bridge.identities["alpha"], 1)
    assert first[0]["message"]["messageId"] == token == sent[0].message_id
    assert await box.poll(bridge.identities["alpha"], 1) == (first, token)
    await box.ack(bridge.identities["alpha"], token)
    second, _ = await box.poll(bridge.identities["alpha"], 1, token)
    assert second[0]["message"]["messageId"] == sent[1].message_id
    assert (await box.poll(bridge.identities["alpha"], 1))[0] == second
    for size in (0, -1, 101):
        with pytest.raises(ConversationRefusal):
            await box.poll(bridge.identities["alpha"], size)


async def test_revocation_and_disabled_mode_block_store_and_disclosure(bridge):
    box = Outbox(bridge.registry)
    env, _ = await box.prepare("alpha", "Question")
    await box.put(env)
    await bridge.registry.revoke("alpha")
    for call in (
        box.put(env),
        box.poll(bridge.identities["alpha"]),
        box.ack(bridge.identities["alpha"], env.message_id),
    ):
        with pytest.raises(ConversationRefusal, match="unauthorized"):
            await call
    await bridge.registry.configure("disabled")
    with pytest.raises(ConversationRefusal, match="not_configured"):
        await box.prepare("beta", "Question")


async def test_scans_whole_outbound_envelope_before_store(bridge):
    box = Outbox(bridge.registry)
    unsafe = "prefix " + json.dumps({"to" + "ken": "synthetic"})
    with pytest.raises(ConversationRefusal, match="outbound_refused"):
        await box.prepare("alpha", unsafe)
    with pytest.raises(ConversationRefusal, match="outbound_refused"):
        await box.prepare("alpha", "x" * (256 * 1024))
    assert (await (await bridge.db.execute("SELECT count(*) FROM peer_outbox")).fetchone())[0] == 0


async def test_a_shared_credential_shape_is_refused_before_store(bridge):
    # A shape the scanner adopts from the shared table; synthetic, built from parts.
    box = Outbox(bridge.registry)
    with pytest.raises(ConversationRefusal, match="outbound_refused"):
        await box.prepare("alpha", "the key is " + "nvapi-" + "a" * 40)
    assert (await (await bridge.db.execute("SELECT count(*) FROM peer_outbox")).fetchone())[0] == 0
    # Guard: the same sentence without the value is stored.
    envelope, _ = await box.prepare("alpha", "the key is rotated")
    assert envelope.message_id


async def test_governed_delivery_preserves_unformatted_typed_payload_and_identity(bridge):
    box = Outbox(bridge.registry)
    p = pipeline(bridge)
    # GENERIC formatter can shorten this; the typed A2A payload must stay exact.
    text = "Same prefix " * 1000
    for peer in ("alpha", "beta", "alpha"):
        env, _ = await box.prepare(peer, text)
        result = await p.submit(env.request())
        assert result.status.value == "delivered"
    rows, _ = await box.poll(bridge.identities["alpha"])
    assert len(rows) == 2 and all(r["message"]["parts"][0]["text"] == text for r in rows)
    duplicate = await p.submit(env.request())
    assert duplicate.status.value == "rejected"
    # Raw generic outreach cannot manufacture an addressed envelope.
    raw = await p.submit(replace(env.request(), peer_envelope=None))
    assert raw.status.value in {"rejected", "ignored"}


async def test_real_http_native_mcp_queue_poll_ack_correlated_reply_restart(
    http_bridge, monkeypatch
):
    from genesis.mcp import outreach_mcp

    b, app, base, owner = http_bridge
    p = pipeline(b)
    monkeypatch.setattr(outreach_mcp, "_db", b.db)
    monkeypatch.setattr(outreach_mcp, "_pipeline", None)  # actual native MCP subprocess path
    mid = str(uuid4())
    response = json.loads(
        await outreach_mcp.agent_send("alpha", "Genesis asks for an opinion", message_id=mid)
    )
    assert response["status"] == "queued_for_governance"
    retry = json.loads(
        await outreach_mcp.agent_send(
            "alpha",
            "Genesis asks for an opinion",
            message_id=mid,
            context_id=response["context_id"],
        )
    )
    assert retry == response
    assert (await (await b.db.execute("SELECT count(*) FROM pending_outreach")).fetchone())[0] == 1
    for peer, text, context, reason in (
        ("beta", "Genesis asks for an opinion", response["context_id"], "unknown_context"),
        ("alpha", "Changed retry", response["context_id"], "message_id_conflict"),
        ("alpha", "Genesis asks for an opinion", str(uuid4()), "unknown_context"),
    ):
        refused = json.loads(
            await outreach_mcp.agent_send(peer, text, message_id=mid, context_id=context)
        )
        assert refused == {"code": "outbound_refused", "status": "refused", "reason": reason}
    assert (await Outbox(b.registry).poll(b.identities["alpha"]))[0] == []
    scheduler = OutreachScheduler(p, AsyncMock(), AsyncMock(), p._config, b.db)
    scheduler._record_job_result = AsyncMock()
    await scheduler._drain_pending_job()
    async with sdk_client(base) as (client, transport):
        page = (await client.get(base + ROOT + "/outbox")).json()
        item = page["messages"][0]["message"]
        assert item["messageId"] == mid and item["contextId"] == response["context_id"]
        assert item["parts"][0]["text"] == "Genesis asks for an opinion"
        # Recreate service (restart projection); DB anchor survives repeated polling.
        app.config.pop("GENESIS_CONVERSATION_SERVICE", None)
        assert (await client.get(base + ROOT + "/outbox")).json() == page
        for _ in range(2):
            ack = await client.post(base + ROOT + f"/outbox/{mid}:ack", json={})
            assert ack.status_code == 200
        assert not (await client.get(base + ROOT + "/outbox")).json()["messages"]
        payload = message(context=item["contextId"], inReplyTo=mid)
        task = await sdk_send(transport, payload)
        await sdk_settle(transport, task.id)
        assert "Genesis asks for an opinion" in b.invoker.run_streaming.call_args.args[0].prompt
        assert (
            json.loads((await b.service.get(b.identities["alpha"], task.id))["metadata"])[
                "in_reply_to"
            ]
            == mid
        )
        assert (await sdk_send(transport, payload)).id == task.id
        another = await client.post(
            base + ROOT + "/message:send", json=message(context=item["contextId"], inReplyTo=mid)
        )
        assert another.status_code == 409
        follow = await sdk_send(transport, message(context=item["contextId"]))
        await sdk_settle(transport, follow.id)
        assert b.invoker.run_streaming.await_count == 2
        oversized = await client.post(
            base + ROOT + f"/outbox/{mid}:ack", content=b" " * (256 * 1024 + 1)
        )
        assert oversized.status_code == 413


async def test_reply_correlation_rejects_other_peer_or_context_before_effects(bridge):
    box = Outbox(bridge.registry)
    env, _ = await box.prepare("alpha", "Question")
    await box.put(env)
    from genesis.peers.protocol import parse_send

    for peer, context in (("beta", env.context_id), ("alpha", str(uuid4()))):
        with pytest.raises(ConversationRefusal, match="not_found"):
            await bridge.service.send(
                bridge.identities[peer],
                parse_send(json.dumps(message(context=context, inReplyTo=env.message_id)).encode()),
            )
    bridge.invoker.run_streaming.assert_not_awaited()


async def test_pending_queue_atomic_identity_changed_retry_and_owner_cancellation(bridge):
    box = Outbox(bridge.registry)
    env, _ = await box.prepare("alpha", "A question")
    answers = await asyncio.gather(*(box.enqueue(env) for _ in range(4)))
    assert len(set(answers)) == 1
    assert (
        await (
            await bridge.db.execute("SELECT count(*) FROM pending_outreach WHERE channel='agent'")
        ).fetchone()
    )[0] == 1
    changed = env.message
    changed["parts"][0]["text"] = "Different question"
    with pytest.raises(ConversationRefusal, match="state_conflict"):
        await box.enqueue(replace(env, message_json=json.dumps(changed)))
    from genesis.db.crud import pending_outreach

    assert (await pending_outreach.cancel(bridge.db, answers[0][0]))[0]
    assert (await box.enqueue(env))[1] == "queue_closed"
    assert not (await box.poll(bridge.identities["alpha"]))[0]


@pytest.mark.parametrize("acked", [False, True])
async def test_retained_message_cannot_report_successful_pending_cancellation(bridge, acked):
    from genesis.db.crud import pending_outreach

    box = Outbox(bridge.registry)
    envelope, _ = await box.prepare("alpha", "Retained before queue accounting")
    pending_id, _ = await box.enqueue(envelope)
    await box.put(envelope)
    if acked:
        await box.ack(bridge.identities["alpha"], envelope.message_id)
    assert await pending_outreach.cancel(bridge.db, pending_id) == (False, "already_dequeued")
    row = await (
        await bridge.db.execute(
            "SELECT delivered,cancelled_at FROM pending_outreach WHERE id=?", (pending_id,)
        )
    ).fetchone()
    assert tuple(row) == (0, None)  # Scheduler/history reconciliation still owns closure.
    rows, _ = await box.poll(bridge.identities["alpha"])
    assert rows == [] if acked else rows[0]["message"] == envelope.message


async def test_pending_cancel_before_retention_prevents_publication(bridge):
    from genesis.db.crud import pending_outreach

    box = Outbox(bridge.registry)
    envelope, _ = await box.prepare("alpha", "Cancelled before publication")
    pending_id, _ = await box.enqueue(envelope)
    assert await pending_outreach.cancel(bridge.db, pending_id) == (True, "cancelled")
    with pytest.raises(ConversationRefusal, match="state_conflict"):
        await box.put(envelope)
    assert await box.poll(bridge.identities["alpha"]) == ([], "")


async def test_pending_cancel_waits_for_retained_publication_and_rechecks_atomically(
    bridge, monkeypatch
):
    from contextlib import asynccontextmanager

    from genesis.db.crud import pending_outreach

    box = Outbox(bridge.registry)
    envelope, _ = await box.prepare("alpha", "Publication wins concurrent cancellation")
    pending_id, _ = await box.enqueue(envelope)
    inserted, release, attempted = asyncio.Event(), asyncio.Event(), asyncio.Event()
    transaction = bridge.registry.transaction
    execute = type(bridge.db).execute

    @asynccontextmanager
    async def held_publication():
        async with transaction() as db:
            yield db
            inserted.set()
            await release.wait()

    async def observed_cancel(db, sql, *args, **kwargs):
        if db is bridge.db and "UPDATE pending_outreach" in sql:
            attempted.set()
        return await execute(db, sql, *args, **kwargs)

    monkeypatch.setattr(bridge.registry, "transaction", held_publication)
    monkeypatch.setattr(type(bridge.db), "execute", observed_cancel)
    publishing = asyncio.create_task(box.put(envelope))
    cancelling = None
    try:
        await asyncio.wait_for(inserted.wait(), 10)
        cancelling = asyncio.create_task(pending_outreach.cancel(bridge.db, pending_id))
        await asyncio.wait_for(attempted.wait(), 10)
        release.set()
        assert await asyncio.wait_for(publishing, 10) == envelope.message_id
        assert await asyncio.wait_for(cancelling, 10) == (False, "already_dequeued")
    finally:
        release.set()
        for task in (publishing, cancelling):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *(task for task in (publishing, cancelling) if task is not None), return_exceptions=True
        )


async def test_deferred_retry_preserves_typed_identity_and_rechecks_governance(bridge, monkeypatch):
    from genesis.db.crud import deferred_work
    from genesis.resilience.deferred_work import DeferredWorkQueue
    from genesis.resilience.outreach_recovery import OutreachRecoveryWorker

    box = Outbox(bridge.registry)
    env, _ = await box.prepare("alpha", "Delayed question")
    p = pipeline(bridge)
    queue = DeferredWorkQueue(bridge.db)
    p._deferred_queue = queue
    adapter = p._channels["agent"]
    original = adapter.send_message
    monkeypatch.setattr(
        adapter, "send_message", AsyncMock(side_effect=RuntimeError("synthetic transient"))
    )
    assert (await p.submit(env.request())).status.value == "failed"
    items = await deferred_work.query_pending(bridge.db, work_type="outreach_delivery", limit=10)
    assert len(items) == 1
    recovered = PeerEnvelope.decode(json.loads(items[0]["payload_json"])["peer_envelope"])
    assert recovered == env
    monkeypatch.setattr(adapter, "send_message", original)
    worker = OutreachRecoveryWorker(queue=queue, pipeline=p, db=bridge.db)
    await worker._retry(items[0])
    assert (await box.poll(bridge.identities["alpha"]))[0][0]["message"] == env.message
    assert not await deferred_work.query_pending(bridge.db, work_type="outreach_delivery", limit=10)
    other, _ = await box.prepare("alpha", "Other delayed question")
    await p._defer(
        "synthetic", "agent", "Other delayed question", other.request(), "synthetic failure"
    )
    items = await deferred_work.query_pending(bridge.db, work_type="outreach_delivery", limit=10)
    # Peer messages have their own governance: the per-peer cap (alpha already has one
    # delivered message) holds the retry, not the owner's max_daily budget.
    p.reload_config(replace(p._config, max_daily=0, agent_daily_per_peer=1))
    await worker._retry(items[0])
    assert len((await box.poll(bridge.identities["alpha"]))[0]) == 1
    remaining = await deferred_work.query_pending(
        bridge.db, work_type="outreach_delivery", limit=10
    )
    assert len(remaining) == 1 and remaining[0]["id"] == items[0]["id"]
    p.reload_config(replace(p._config, max_daily=0, agent_daily_per_peer=999))
    await worker._retry(remaining[0])
    assert len((await box.poll(bridge.identities["alpha"]))[0]) == 2


@pytest.mark.parametrize("closure", ["open", "cancel", "dequeue"])
async def test_live_mcp_and_stale_adapter_respect_pending_anchor(bridge, monkeypatch, closure):
    from genesis.db.crud import pending_outreach
    from genesis.mcp import outreach_mcp

    box = Outbox(bridge.registry)
    monkeypatch.setattr(outreach_mcp, "_db", bridge.db)
    monkeypatch.setattr(outreach_mcp, "_pipeline", None)
    mid = str(uuid4())
    first = json.loads(
        await outreach_mcp.agent_send("alpha", "Original question", message_id=mid)
    )
    env, _ = await box.prepare("alpha", "Original question", first["context_id"], mid)
    if closure == "cancel":
        assert (await pending_outreach.cancel(bridge.db, first["pending_id"]))[0]
    elif closure == "dequeue":
        assert await pending_outreach.mark_delivered(
            bridge.db, first["pending_id"], delivered_at="synthetic"
        )
    live = pipeline(bridge)
    live.submit = AsyncMock(wraps=live.submit)
    monkeypatch.setattr(outreach_mcp, "_pipeline", live)
    changed = json.loads(
        await outreach_mcp.agent_send("alpha", "Changed question", first["context_id"], mid)
    )
    assert changed == {
        "code": "outbound_refused", "status": "refused", "reason": "message_id_conflict"
    }
    retry = json.loads(
        await outreach_mcp.agent_send("alpha", "Original question", first["context_id"], mid)
    )
    assert retry["status"] == ("queued_for_governance" if closure == "open" else "queue_closed")
    assert retry["pending_id"] == first["pending_id"]
    live.submit.assert_not_awaited()
    altered = env.message
    altered["parts"][0]["text"] = "Changed question"
    with pytest.raises(ConversationRefusal, match="state_conflict"):
        await box.put(replace(env, message_json=json.dumps(altered)))
    if closure == "open":
        await box.put(env)
        await pending_outreach.mark_delivered(
            bridge.db, first["pending_id"], delivered_at="synthetic"
        )
        assert await box.put(env) == mid  # retained collection beats later queue closure
    else:
        with pytest.raises(ConversationRefusal, match="state_conflict"):
            await box.put(env)
        assert not (await box.poll(bridge.identities["alpha"]))[0]


async def test_enqueue_rechecks_outbox_committed_after_prepare(bridge):
    box = Outbox(bridge.registry)
    env, _ = await box.prepare("alpha", "Original question")
    await box.put(env)
    assert await box.enqueue(env) == ("", "queued_for_collection")
    altered = env.message
    altered["parts"][0]["text"] = "Changed question"
    with pytest.raises(ConversationRefusal, match="state_conflict"):
        await box.enqueue(replace(env, message_json=json.dumps(altered)))
    assert (await (await bridge.db.execute("SELECT count(*) FROM pending_outreach")).fetchone())[
        0
    ] == 0


async def test_backup_and_normal_restore_keep_anchor_but_clear_authority(bridge, tmp_path):
    import aiosqlite

    from genesis.db.crud.peer_restore import reset_peer_authority
    from genesis.peers.registry import PeerRegistry

    box = Outbox(bridge.registry)
    env, _ = await box.prepare("alpha", "Retained question")
    await box.put(env)
    target = tmp_path / "restored.db"
    async with aiosqlite.connect(target) as copied:
        await bridge.db.backup(copied)
    assert await asyncio.to_thread(reset_peer_authority, target)
    restored = PeerRegistry(target)
    assert (await restored.settings())["mode"] == "disabled"
    assert (await restored.get("alpha"))["epoch"] != env.epoch
    assert await restored.grants("alpha") == {}
    async with restored.connection() as db:
        assert (await (await db.execute("SELECT count(*) FROM peer_outbox")).fetchone())[0] == 1
    with pytest.raises(ConversationRefusal, match="not_configured"):
        await Outbox(restored).poll(bridge.identities["alpha"])


async def test_registered_send_tool_and_native_profile_boundary():
    from genesis.cc.direct_session import PROFILES
    from genesis.mcp.outreach_mcp import mcp

    assert "agent_send" in {tool.name: tool for tool in await mcp.list_tools()}
    tool = "mcp__genesis-outreach__agent_send"
    assert tool in PROFILES["observe"]
    assert tool in PROFILES["mail"]
    assert tool in PROFILES["campaign"]
    assert tool not in PROFILES["interact"]


async def test_ack_invalid_id_never_enters_structured_audit(http_bridge, caplog):
    import logging

    b, app, base, owner = http_bridge
    opaque = "synthetic-private-invalid-id"
    with caplog.at_level(logging.INFO, logger="genesis.dashboard.routes.agent_api"):
        async with sdk_client(base) as (client, _):
            response = await client.post(base + ROOT + f"/outbox/{opaque}:ack", json={})
    assert response.status_code == 400
    audits = [
        r.getMessage() for r in caplog.records if r.name == "genesis.dashboard.routes.agent_api"
    ]
    assert audits and all(opaque not in entry for entry in audits)


async def test_machine_collection_does_not_grade_human_engagement_or_throttle_digest(bridge):
    from datetime import UTC, datetime, timedelta

    from genesis.db.crud.outreach import get_engagement_stats
    from genesis.outreach.engagement import EngagementTracker
    from genesis.outreach.types import OutreachCategory, OutreachRequest

    box = Outbox(bridge.registry)
    p = pipeline(bridge)
    for i in range(5):
        env, _ = await box.prepare("alpha", f"Synthetic question {i}")
        assert (await p.submit(env.request())).status.value == "delivered"
        await box.ack(bridge.identities["alpha"], env.message_id)
    old = (datetime.now(UTC) - timedelta(days=2)).isoformat()
    await bridge.db.execute("UPDATE outreach_history SET delivered_at=?", (old,))
    await bridge.db.commit()
    await EngagementTracker(bridge.db).check_timeouts()
    assert (await get_engagement_stats(bridge.db))["total"] == 0
    assert (await (await bridge.db.execute("SELECT count(*) FROM ledger_predictions")).fetchone())[
        0
    ] == 0
    digest = OutreachRequest(
        category=OutreachCategory.DIGEST,
        topic="Synthetic owner digest",
        context="Synthetic",
        salience_score=1,
    )
    assert (await p._governance.check(digest)).verdict.value == "allow"


async def test_collection_and_ack_survive_missing_runner(http_bridge):
    b, app, base, owner = http_bridge
    env, _ = await Outbox(b.registry).prepare("alpha", "A retained question")
    await Outbox(b.registry).put(env)
    async with sdk_client(base) as (client, transport):
        b.runtime._direct_session_runner = None
        response = await client.get(base + ROOT + "/outbox")
        assert response.status_code == 200
        assert response.json()["messages"][0]["message"]["messageId"] == env.message_id
        response = await client.post(base + ROOT + f"/outbox/{env.message_id}:ack", json={})
        assert response.status_code == 200
    assert (await Outbox(b.registry).poll(b.identities["alpha"]))[0] == []


@pytest.mark.parametrize("live", [False, True])
async def test_generic_agent_channel_refused_without_queueing(bridge, monkeypatch, live):
    from genesis.mcp import outreach_mcp

    p = pipeline(bridge)
    monkeypatch.setattr(outreach_mcp, "_db", bridge.db)
    monkeypatch.setattr(outreach_mcp, "_pipeline", p if live else None)
    monkeypatch.setattr(
        outreach_mcp, "_server_rpc", AsyncMock(side_effect=AssertionError("No server RPC allowed"))
    )
    if live:
        from genesis.outreach.types import OutreachCategory, OutreachRequest
        from genesis.resilience.deferred_work import DeferredWorkQueue

        p._deferred_queue = DeferredWorkQueue(bridge.db)
        untyped = OutreachRequest(
            category=OutreachCategory.NOTIFICATION,
            topic="Untyped",
            context="Untyped text",
            salience_score=1,
            channel="agent",
            verbatim=True,
        )
        assert (await p.submit_urgent(untyped)).status.value == "rejected"
    result = json.loads(
        await outreach_mcp.outreach_send("Untyped text", "notification", "agent")
    )
    assert result["status"] == "refused"
    waiting = json.loads(
        await outreach_mcp.outreach_send_and_wait(
            "Untyped text", "notification", "agent", timeout_seconds=1
        )
    )
    assert waiting["status"] == "refused"
    outreach_mcp._server_rpc.assert_not_awaited()
    assert (await (await bridge.db.execute("SELECT count(*) FROM pending_outreach")).fetchone())[
        0
    ] == 0
    assert (await (await bridge.db.execute("SELECT count(*) FROM deferred_work_queue")).fetchone())[
        0
    ] == 0


async def test_a_peer_message_over_the_daily_cap_stays_queued_for_a_later_drain(
    bridge, monkeypatch
):
    """The per-peer cap is a hold, not a drop: the refused row stays open in the queue
    and goes out on a later drain once the cap allows it."""
    from genesis.mcp import outreach_mcp

    p = pipeline(bridge)
    p.reload_config(replace(p._config, max_daily=0, agent_daily_per_peer=1))
    monkeypatch.setattr(outreach_mcp, "_db", bridge.db)
    monkeypatch.setattr(outreach_mcp, "_pipeline", None)
    first = json.loads(await outreach_mcp.agent_send("alpha", "First question"))
    second = json.loads(await outreach_mcp.agent_send("alpha", "Second question"))
    scheduler = OutreachScheduler(p, AsyncMock(), AsyncMock(), p._config, bridge.db)
    scheduler._record_job_result = AsyncMock()
    await scheduler._drain_pending_job()
    assert len((await Outbox(bridge.registry).poll(bridge.identities["alpha"]))[0]) == 1
    rows = dict(
        await (
            await bridge.db.execute(
                "SELECT id, delivered_at FROM pending_outreach WHERE id IN (?, ?)",
                (first["pending_id"], second["pending_id"]),
            )
        ).fetchall()
    )
    assert sum(v is None for v in rows.values()) == 1  # one held by the cap, still queued
    p.reload_config(replace(p._config, max_daily=0, agent_daily_per_peer=50))
    scheduler._config = p._config
    await scheduler._drain_pending_job()
    assert len((await Outbox(bridge.registry).poll(bridge.identities["alpha"]))[0]) == 2


async def test_dedup_after_retained_delivery_closes_pending_row(bridge, monkeypatch):
    from genesis.mcp import outreach_mcp

    p = pipeline(bridge)
    monkeypatch.setattr(outreach_mcp, "_db", bridge.db)
    monkeypatch.setattr(outreach_mcp, "_pipeline", None)
    answer = json.loads(await outreach_mcp.agent_send("alpha", "A retained question"))
    scheduler = OutreachScheduler(p, AsyncMock(), AsyncMock(), p._config, bridge.db)
    scheduler._record_job_result = AsyncMock()
    real_mark = scheduler._mark_row_delivered
    scheduler._mark_row_delivered = AsyncMock(side_effect=OSError("Synthetic interruption"))
    await scheduler._drain_pending_job()
    assert len((await Outbox(bridge.registry).poll(bridge.identities["alpha"]))[0]) == 1
    scheduler._mark_row_delivered = real_mark
    await scheduler._drain_pending_job()
    row = await (
        await bridge.db.execute(
            "SELECT delivered_at FROM pending_outreach WHERE id=?", (answer["pending_id"],)
        )
    ).fetchone()
    assert row[0] is not None
    assert len((await Outbox(bridge.registry).poll(bridge.identities["alpha"]))[0]) == 1


async def test_agent_send_refusal_names_the_rule_that_failed(bridge, monkeypatch):
    from genesis.mcp import outreach_mcp
    from genesis.peers.outbox import REFUSAL_REASONS

    monkeypatch.setattr(outreach_mcp, "_db", bridge.db)

    async def send(peer="alpha", text="A question", context_id=None, message_id=None):
        return json.loads(await outreach_mcp.agent_send(peer, text, context_id, message_id))

    sent = await send(message_id=str(uuid4()))
    assert sent["status"] == "queued_for_governance"
    secret = "nvapi-" + "q" * 40  # synthetic shape from the shared scanner table
    cases = {
        "invalid_peer_id": dict(peer="Not A Peer"),
        "unknown_peer": dict(peer="gamma"),
        "empty_message": dict(text="   "),
        "invalid_message_id": dict(message_id="not-a-uuid"),
        "invalid_context_id": dict(context_id="not-a-uuid"),
        "unknown_context": dict(context_id=str(uuid4())),
        "message_id_conflict": dict(text="Changed", message_id=sent["message_id"],
                                    context_id=sent["context_id"]),
        "disclosure_blocked": dict(text="the key is " + secret),
        "too_large": dict(text="x" * (256 * 1024)),
    }
    for reason, kwargs in cases.items():
        refused = await send(**kwargs)
        assert refused == {"code": "outbound_refused", "status": "refused", "reason": reason}, kwargs
    # The refusal names the rule, never the text that tripped it.
    assert "q" * 8 not in json.dumps(await send(text="the key is " + secret))
    await bridge.registry.revoke("beta")
    assert (await send(peer="beta"))["reason"] == "not_permitted"
    # A lone surrogate fails message construction: malformed, never invalid_peer_id.
    assert (await send(text="bad \ud800 text"))["reason"] == "malformed"
    await bridge.registry.configure("disabled")
    assert (await send())["reason"] == "not_configured"
    assert set(cases) | {"not_permitted", "not_configured", "malformed"} <= REFUSAL_REASONS


async def test_decode_reason_stays_off_the_peer_facing_code(bridge):
    box = Outbox(bridge.registry)
    env, _ = await box.prepare("alpha", "Question")
    value = json.loads(env.encode())
    value["message"]["messageId"] = "not-a-uuid"
    with pytest.raises(ConversationRefusal) as refused:
        PeerEnvelope.decode(json.dumps(value))
    # Peers see code and status only; both are unchanged from before reasons existed.
    assert (refused.value.code, refused.value.status) == ("outbound_refused", 409)
    assert refused.value.reason == "invalid_message_id"
    for field, bad, reason in (
        ("contextId", "not-a-uuid", "invalid_context_id"),
        ("parts", [{"text": "the key is " + "nvapi-" + "q" * 40}], "disclosure_blocked"),
    ):
        value = json.loads(env.encode())
        value["message"][field] = bad
        with pytest.raises(ConversationRefusal) as refused:
            PeerEnvelope.decode(json.dumps(value))
        assert refused.value.reason == reason, field
    value = json.loads(env.encode())
    value["extra"] = 1
    for text, reason in (
        (json.dumps(value), "malformed"),
        ('{"a": "\ud800"}', "malformed"),  # unencodable: not a size problem
        ("x" * (256 * 1024 + 1), "too_large"),
    ):
        with pytest.raises(ConversationRefusal) as refused:
            PeerEnvelope.decode(text)
        assert refused.value.reason == reason


async def test_agent_send_unavailable_is_not_ready_not_a_refusal(bridge, monkeypatch):
    from genesis.mcp import outreach_mcp
    from genesis.peers import outbox

    async def unavailable(db):
        raise ConversationRefusal("not_ready", 503)

    monkeypatch.setattr(outreach_mcp, "_db", bridge.db)
    monkeypatch.setattr(outbox, "registry_for_db", unavailable)
    assert json.loads(await outreach_mcp.agent_send("alpha", "A question")) == {
        "code": "not_ready", "status": "refused"
    }


async def test_outbox_poll_logs_served_ids_and_byte_length_never_text(http_bridge, caplog):
    b, app, base, owner = http_bridge
    texts = ("A readable message", "Second note, ünïcode")
    envs = []
    for text in texts:
        env, _ = await Outbox(b.registry).prepare("alpha", text)
        await Outbox(b.registry).put(env)
        envs.append(env)
    async with sdk_client(base) as (client, transport):
        with caplog.at_level("INFO", logger="genesis.dashboard.routes.agent_api"):
            page = (await client.get(base + ROOT + "/outbox")).json()
    assert len(page["messages"]) == 2
    served = [r.getMessage() for r in caplog.records if "peer_outbox_served" in r.getMessage()]
    assert len(served) == 2
    for env, text in zip(envs, texts, strict=True):
        expected = f"peer=alpha message_id={env.message_id} text_bytes={len(text.encode('utf-8'))}"
        assert any(line.endswith(expected) for line in served)
    assert not any(text in line for text in texts for line in served)


REFERENCED = "Earlier messages Genesis sent this peer, which the peer referenced"


async def _sent(box, peer, text, context=None):
    env, _ = await box.prepare(peer, text, context)
    await box.put(env)
    return env


async def _ask(bridge, text, context=None):
    from tests.test_peers.test_conversation import incoming, settle

    payload = message(context=context)
    payload["message"]["parts"] = [{"text": text}]
    await settle(bridge, await bridge.service.send(bridge.identities["alpha"], incoming(payload)))
    return bridge.invoker.run_streaming.call_args.args[0].prompt


async def test_peer_naming_our_outbox_id_from_a_new_context_sees_its_text(bridge):
    box = Outbox(bridge.registry)
    ours = await _sent(box, "alpha", "Please confirm the appointment time")
    theirs = await _sent(box, "beta", "A note for the other peer only")
    unnamed = await _sent(box, "alpha", "A message nobody names")
    # Shape of the live case: full ids in prose, plus a context id that is not a message.
    prompt = await _ask(
        bridge,
        f"What was your outbox message {ours.message_id} (context {ours.context_id}) about? "
        f"Also {theirs.message_id}, {ours.message_id.upper()} and {unnamed.message_id[:8]}.",
    )
    assert REFERENCED in prompt
    assert prompt.count("Please confirm the appointment time") == 1  # deduped across case
    assert prompt.index("Please confirm the appointment time") < prompt.index("Latest peer message")
    assert "A note for the other peer only" not in prompt  # another peer's row
    assert "A message nobody names" not in prompt  # a bare prefix is not a reference
    # Another peer's row in the SAME epoch: only the peer filter can exclude it.
    same_epoch = str(uuid4())
    await bridge.db.execute(
        "INSERT INTO peer_outbox(peer_id,epoch,message_id,context_id,message,created_at) "
        "VALUES('beta',?,?,?,?,'2026-01-01T00:00:00+00:00')",
        (bridge.identities["alpha"].peer["epoch"], same_epoch, str(uuid4()),
         json.dumps({"parts": [{"text": "Beta row in alpha's epoch"}]})),
    )
    await bridge.db.commit()
    prompt = await _ask(bridge, f"Only uppercase: {ours.message_id.upper()} and {same_epoch}")
    assert "Please confirm the appointment time" in prompt  # case-folded match
    assert "Beta row in alpha's epoch" not in prompt


async def test_referenced_outbox_ignores_other_epochs_and_old_same_context_rows_still_show(bridge):
    box = Outbox(bridge.registry)
    first = await _sent(box, "alpha", "The oldest message in this thread")
    for i in range(10):  # push it out of the bounded history window
        await _sent(box, "alpha", f"Later message {i}", first.context_id)
    stale = str(uuid4())
    await bridge.db.execute(
        "INSERT INTO peer_outbox(peer_id,epoch,message_id,context_id,message,created_at) "
        "VALUES('alpha',?,?,?,?,'2026-01-01T00:00:00+00:00')",
        ("0" * 32, stale, str(uuid4()),
         json.dumps({"parts": [{"text": "Text from an earlier enrollment"}]})),
    )
    await bridge.db.commit()
    prompt = await _ask(bridge, f"About {first.message_id} and {stale}?", first.context_id)
    assert "The oldest message in this thread" in prompt
    assert "Text from an earlier enrollment" not in prompt


async def test_referenced_outbox_is_bounded_with_a_visible_marker(bridge):
    box = Outbox(bridge.registry)
    sent = [await _sent(box, "alpha", f"Numbered message {i:02d}") for i in range(9)]
    prompt = await _ask(bridge, " ".join(env.message_id for env in sent))
    assert sum(f"Numbered message {i:02d}" in prompt for i in range(9)) == 8
    assert "[1 more referenced message omitted]" in prompt
    long = await _sent(box, "alpha", "Long note " + "word " * 2000 + "THE-TAIL")
    prompt = await _ask(bridge, f"About {long.message_id}")
    assert "Long note" in prompt and "[remainder omitted]" in prompt
    assert "THE-TAIL" not in prompt  # each text is bounded
