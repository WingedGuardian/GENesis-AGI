"""Exact digest selection and receipt recovery on disposable databases."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiosqlite
import pytest

from genesis.channels.telegram import _handler_messages
from genesis.channels.telegram.topics import TopicManager
from genesis.db.crud import ego, ego_window_digests, ego_windows
from genesis.db.schema import create_all_tables
from genesis.ego.compaction import CompactionEngine
from genesis.ego.proposals import TOPIC_CATEGORY, ProposalWorkflow
from genesis.ego.types import EgoCycle

_AT = "2026-12-05T20:00:00+00:00"
_SOURCE = "user_ego_cycle"
_CHAT = -1001


async def _proposal(db, proposal_id, *, eligible=True, status="pending", source=_SOURCE):
    await ego.create_proposal(
        db, id=proposal_id, action_type="investigate", content=f"fixture {proposal_id}",
        cycle_id="C", ego_source=source, status=status, window_digest_eligible=eligible,
    )


async def test_digest_keeps_ordered_snapshot_and_same_body_until_verified_delivery(tmp_path):
    db_path = tmp_path / "windows.db"
    original = ego_window_digests.FrozenWindowDigest(
        "D", "W", "Frozen text · 1. second · 2. first", (("second", 1), ("first", 2)), _AT,
    )
    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        await create_all_tables(db)
        assert await ego_windows.create_window(
            db, window_id="W", ego_source=_SOURCE, action_label="fixture",
            model="opus", window_minutes=60, requested_at=_AT,
        )
        await CompactionEngine(db=db).store_cycle(EgoCycle(
            id="C", output_text="fixture", created_at=_AT, ego_source=_SOURCE,
            mode="continuous", window_id="W", turn_index=1,
        ))
        await _proposal(db, "first")
        await _proposal(db, "second")
        await _proposal(db, "quiet", eligible=False)
        await _proposal(db, "tabled", status="tabled")
        await _proposal(db, "foreign", source="genesis_ego_cycle")
        candidates = await ego_window_digests.list_candidates(db, "W")
        assert {row["id"] for row in candidates} == {"first", "second"}
        assert not await ego_window_digests.freeze(db, original)
        await db.execute("UPDATE ego_proposals SET revision_num = 2, window_digest_revision = 2 WHERE id = 'first'")
        assert await ego_window_digests.freeze(db, original)
        assert await ego_window_digests.claim_delivery_attempt(db, original, now=_AT, final=False)
        assert not await ego_window_digests.claim_delivery_attempt(
            db, original, now="2026-12-05T20:14:59+00:00", final=False,
        )
        assert await ego_window_digests.claim_delivery_attempt(
            db, original, now="2026-12-05T20:15:00+00:00", final=False,
        )
        await _proposal(db, "third")
        third = replace(original, id="D3", body="Later fixture", proposal_revisions=(("third", 1),))
        assert not await ego_window_digests.freeze(db, third)
        await db.execute("UPDATE ego_proposals SET revision_num = 3 WHERE id = 'first'")
        await db.commit()

    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        assert await ego_window_digests.get_undelivered(db, "W") == original
        assert await ego_window_digests.get_by_delivery(db, _CHAT, "111") is None
        assert await ego_window_digests.record_delivery(db, "D", ("111", "112"), chat_id=_CHAT, delivered_at=_AT)
        assert not await ego_window_digests.record_delivery(db, "D", ("113",), chat_id=_CHAT, delivered_at=_AT)
        assert await ego_window_digests.get_by_delivery(db, _CHAT, "111") == original
        assert await ego_window_digests.get_by_delivery(db, _CHAT, "112") == original
        assert await ego_window_digests.get_by_delivery(db, _CHAT, "113") is None
        assert await ego_window_digests.get_by_delivery(db, _CHAT - 1, "111") is None
        assert await ego_window_digests.freeze(db, third)
        with pytest.raises(aiosqlite.IntegrityError):
            await ego_window_digests.record_delivery(db, "D3", ("114", "111"), chat_id=_CHAT, delivered_at=_AT)
        assert await ego_window_digests.get_undelivered(db, "W") == third
        assert await ego_window_digests.get_by_delivery(db, _CHAT, "114") is None
        assert await ego_window_digests.record_delivery(db, "D3", ("111",), chat_id=_CHAT - 1, delivered_at=_AT)
        assert await ego_window_digests.get_by_delivery(db, _CHAT - 1, "111") == third
        assert await ego_window_digests.list_candidates(db, "W") == []


async def test_upgrade_defaults_existing_proposals_to_ineligible():
    migration = import_module("genesis.db.migrations.20261205204000_ego_window_digests")
    async with aiosqlite.connect(":memory:") as db:
        await db.execute("CREATE TABLE ego_proposals (id TEXT PRIMARY KEY, content TEXT)")
        await db.execute("INSERT INTO ego_proposals VALUES ('old', 'classic fixture')")
        await migration.up(db)
        await migration.up(db)
        row = await (await db.execute("SELECT content, window_digest_revision FROM ego_proposals")).fetchone()
        assert row == ("classic fixture", None)


async def test_final_digest_reserves_one_fresh_delivery_across_recovery(monkeypatch):
    async with aiosqlite.connect(":memory:") as db:
        db.row_factory = aiosqlite.Row
        await create_all_tables(db)
        assert await ego_windows.create_window(
            db, window_id="W", ego_source=_SOURCE, action_label="fixture",
            model="opus", window_minutes=60, requested_at=_AT,
        )
        await CompactionEngine(db=db).store_cycle(EgoCycle(
            id="C", output_text="fixture", created_at=_AT, ego_source=_SOURCE,
            mode="continuous", window_id="W", turn_index=1,
        ))
        workflow = ProposalWorkflow(db=db)
        topic = TopicManager(bot=Mock(), forum_chat_id=_CHAT)
        topic._persistent_topics[TOPIC_CATEGORY] = 5
        workflow.set_topic_manager(topic)
        send = AsyncMock(side_effect=map(str, range(10, 20)))
        monkeypatch.setattr(topic, "_send_single", send)

        await _proposal(db, "normal")
        assert await workflow.flush_window_digest("W")
        await _proposal(db, "buffered")
        assert not await workflow.flush_window_digest("W")
        unsent = await ego_window_digests.get_undelivered(db, "W")
        assert unsent is not None
        await _proposal(db, "later")

        assert await workflow.flush_window_digest("W", final=True)
        assert send.await_count == 2
        final = await ego_window_digests.get_by_delivery(db, _CHAT, "11")
        assert dict(final.proposal_revisions) == {"buffered": 1, "later": 1}

        await _proposal(db, "recovered")
        recovered = ProposalWorkflow(db=db)
        recovered.set_topic_manager(topic)
        assert not await recovered.flush_window_digest("W", final=True)
        assert send.await_count == 2
        queued = await ego_window_digests.get_undelivered(db, "W")
        assert queued.proposal_revisions == (("recovered", 1),)


async def test_normal_flush_discards_a_stale_never_attempted_reservation(monkeypatch):
    async with aiosqlite.connect(":memory:") as db:
        db.row_factory = aiosqlite.Row
        await create_all_tables(db)
        assert await ego_windows.create_window(
            db, window_id="W", ego_source=_SOURCE, action_label="fixture",
            model="opus", window_minutes=60, requested_at=_AT,
        )
        await CompactionEngine(db=db).store_cycle(EgoCycle(
            id="C", output_text="fixture", created_at=_AT, ego_source=_SOURCE,
            mode="continuous", window_id="W", turn_index=1,
        ))
        workflow = ProposalWorkflow(db=db)
        topic = TopicManager(bot=Mock(), forum_chat_id=_CHAT)
        topic._persistent_topics[TOPIC_CATEGORY] = 5
        workflow.set_topic_manager(topic)
        send = AsyncMock(side_effect=map(str, range(10, 20)))
        monkeypatch.setattr(topic, "_send_single", send)
        await _proposal(db, "normal")
        assert await workflow.flush_window_digest("W")
        await _proposal(db, "stale")
        assert not await workflow.flush_window_digest("W")
        assert await ego.revise_proposal(db, "stale", expected_revision=1, content="Changed after reservation") == 2
        await db.execute(
            "UPDATE ego_window_digests SET last_attempt_at = ? WHERE delivered_at IS NOT NULL",
            ((datetime.now(UTC) - timedelta(minutes=16)).isoformat(),),
        )
        await db.commit()

        assert not await workflow.flush_window_digest("W")
        assert send.await_count == 1
        assert await ego_window_digests.get_undelivered(db, "W") is None


async def test_normal_and_final_flush_share_one_delivery_lock(monkeypatch):
    async with aiosqlite.connect(":memory:") as db:
        db.row_factory = aiosqlite.Row
        await create_all_tables(db)
        assert await ego_windows.create_window(
            db, window_id="W", ego_source=_SOURCE, action_label="fixture",
            model="opus", window_minutes=60, requested_at=_AT,
        )
        await CompactionEngine(db=db).store_cycle(EgoCycle(
            id="C", output_text="fixture", created_at=_AT, ego_source=_SOURCE,
            mode="continuous", window_id="W", turn_index=1,
        ))
        workflow = ProposalWorkflow(db=db)
        topic = TopicManager(bot=Mock(), forum_chat_id=_CHAT)
        topic._persistent_topics[TOPIC_CATEGORY] = 5
        workflow.set_topic_manager(topic)
        normal_sending, final_read, allow_send = asyncio.Event(), asyncio.Event(), asyncio.Event()
        delivered = []

        async def send(text, **_kwargs):
            delivered.append(text)
            if len(delivered) == 1:
                normal_sending.set()
                async with asyncio.timeout(5):
                    await allow_send.wait()
            return str(10 + len(delivered))

        read_pending = ego_window_digests.get_undelivered

        async def observe_read(*args, **kwargs):
            pending = await read_pending(*args, **kwargs)
            if asyncio.current_task().get_name() == "final-digest-fixture":
                final_read.set()
            return pending

        monkeypatch.setattr(topic, "_send_single", send)
        monkeypatch.setattr(ego_window_digests, "get_undelivered", observe_read)
        await _proposal(db, "normal")
        async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
            normal = tasks.create_task(workflow.flush_window_digest("W"))
            await normal_sending.wait()
            await _proposal(db, "later")
            final = tasks.create_task(workflow.flush_window_digest("W", final=True), name="final-digest-fixture")
            try:
                async with asyncio.timeout(0.25):
                    await final_read.wait()
            except TimeoutError:
                pass
            allow_send.set()
        assert normal.result() and final.result()
        assert len(delivered) == 2
        last = await ego_window_digests.get_by_delivery(db, _CHAT, "12")
        assert last.proposal_revisions == (("later", 1),)


@pytest.mark.parametrize(
    ("quoted", "classic"),
    [("Classic approval", True), ("Continuous Ego digest\n1. fixture", False), (None, False)],
)
async def test_digest_lookup_failure_preserves_identifiable_classic_quotes(monkeypatch, quoted, classic):
    read_digest = AsyncMock(side_effect=aiosqlite.OperationalError("unavailable"))
    monkeypatch.setattr(ego_window_digests, "get_by_delivery", read_digest)
    monkeypatch.setattr(_handler_messages, "_persist_tg_message", AsyncMock())
    monkeypatch.setattr(_handler_messages, "_try_bare_approval_resolution", AsyncMock(return_value=False))
    monkeypatch.setattr(_handler_messages, "_try_button_only_reply_nudge", AsyncMock(return_value=False))
    gate = SimpleNamespace(resolve_from_reply=AsyncMock(return_value=True))
    ctx = SimpleNamespace(
        db=Mock(), proposal_workflow=Mock(), authorized=lambda _: True, thread_id=lambda _: 5,
        dedupe_instance=SimpleNamespace(should_skip=lambda _: False), autonomous_cli_gate=gate,
    )
    msg = SimpleNamespace(
        chat=SimpleNamespace(id=_CHAT), message_id=22, text="approve", reply_text=AsyncMock(),
        reply_to_message=SimpleNamespace(message_id=10, text=quoted),
    )
    await _handler_messages.handle_text(ctx, SimpleNamespace(effective_user=SimpleNamespace(id=1), message=msg), None)
    read_digest.assert_awaited_once()
    if classic:
        gate.resolve_from_reply.assert_awaited_once_with("10", "approve")
        msg.reply_text.assert_not_awaited()
    else:
        gate.resolve_from_reply.assert_not_awaited()
        assert "couldn’t verify" in msg.reply_text.await_args.args[0]


@pytest.mark.parametrize(
    ("message", "before"), [("approve 1", "pending"), ("reject 1", "pending"), ("cancel 1", "approved")],
)
async def test_proposal_reply_cannot_use_a_receipt_rolled_back_after_lookup(monkeypatch, message, before):
    async with aiosqlite.connect(":memory:") as db:
        db.row_factory = aiosqlite.Row
        await create_all_tables(db)
        assert await ego_windows.create_window(
            db, window_id="W", ego_source=_SOURCE, action_label="fixture",
            model="opus", window_minutes=60, requested_at=_AT,
        )
        await CompactionEngine(db=db).store_cycle(EgoCycle(
            id="C", output_text="fixture", created_at=_AT, ego_source=_SOURCE,
            mode="continuous", window_id="W", turn_index=1,
        ))
        await _proposal(db, "target")
        workflow = ProposalWorkflow(db=db)
        digest = await workflow.freeze_window_digest("W")
        if before == "approved":
            assert await ego.resolve_proposal(db, "target", status=before)

        await db.execute(
            """UPDATE ego_window_digests SET delivered_at = ?, delivery_chat_id = ?, delivery_ids = '["10"]'
               WHERE id = ?""",
            (_AT, _CHAT, digest.id),
        )
        read_digest = ego_window_digests.get_by_delivery

        async def read_before_rollback(*args):
            seen = await read_digest(*args)
            assert seen == digest
            await db.rollback()
            return seen

        monkeypatch.setattr(ego_window_digests, "get_by_delivery", read_before_rollback)
        monkeypatch.setattr(_handler_messages, "_persist_tg_message", AsyncMock())
        sweep = Mock()
        monkeypatch.setattr(_handler_messages, "_trigger_immediate_sweep", sweep)
        ctx = SimpleNamespace(
            db=db, proposal_workflow=workflow, authorized=lambda _: True, thread_id=lambda _: 5,
            dedupe_instance=SimpleNamespace(should_skip=lambda _: False),
        )
        msg = SimpleNamespace(
            chat=SimpleNamespace(id=_CHAT), message_id=22, text=message, reply_text=AsyncMock(),
            reply_to_message=SimpleNamespace(message_id=10, text="Continuous Ego digest\n1. fixture"),
        )
        await _handler_messages.handle_text(
            ctx, SimpleNamespace(effective_user=SimpleNamespace(id=1), message=msg), None,
        )
        assert await read_digest(db, _CHAT, "10") is None
        assert (await ego.get_proposal(db, "target"))["status"] == before
        sweep.assert_not_called()


async def test_revision_cannot_inherit_an_earlier_versions_digest_permission():
    async with aiosqlite.connect(":memory:") as db:
        db.row_factory = aiosqlite.Row
        await create_all_tables(db)
        assert await ego_windows.create_window(
            db, window_id="W", ego_source=_SOURCE, action_label="fixture",
            model="opus", window_minutes=60, requested_at=_AT,
        )
        await CompactionEngine(db=db).store_cycle(EgoCycle(
            id="C", output_text="fixture", created_at=_AT, ego_source=_SOURCE,
            mode="continuous", window_id="W", turn_index=1,
        ))
        await _proposal(db, "target")
        workflow = ProposalWorkflow(db=db)
        original = await workflow.freeze_window_digest("W")
        assert original.proposal_revisions == (("target", 1),)
        assert await ego_window_digests.record_delivery(db, original.id, ("10",), chat_id=_CHAT, delivered_at=_AT)
        assert await ego.revise_proposal(db, "target", expected_revision=1, content="Revised quietly") == 2

        assert await workflow.freeze_window_digest("W") is None
        assert (await ego.get_proposal(db, "target"))["content"] == "Revised quietly"


async def test_frozen_telegram_digest_retries_partial_delivery_and_resolves_only_its_display_order(monkeypatch):
    async with aiosqlite.connect(":memory:") as db:
        db.row_factory = aiosqlite.Row
        await create_all_tables(db)
        assert await ego_windows.create_window(
            db, window_id="W", ego_source=_SOURCE, action_label="fixture",
            model="opus", window_minutes=60, requested_at=_AT,
        )
        await CompactionEngine(db=db).store_cycle(EgoCycle(
            id="C", output_text="fixture", created_at=_AT, ego_source=_SOURCE,
            mode="continuous", window_id="W", turn_index=1,
        ))
        topic = TopicManager(bot=Mock(), forum_chat_id=_CHAT)
        topic._persistent_topics[TOPIC_CATEGORY] = 5
        workflow = ProposalWorkflow(db=db)
        workflow.set_topic_manager(topic)
        drafts = [
            {
                "content": f"Fixture subject {i} " + "subject details " * 28,
                "rationale": "reason for the fixture " * 15,
                "execution_plan": "work steps " * 19,
                "action_type": "investigate",
                "urgency": "critical" if i == 5 else "low",
                "confidence": 0.9,
            }
            for i in range(6)
        ]
        _, first, _ = await workflow.create_batch(drafts[:3], cycle_id="C", ego_source=_SOURCE,
                                                    window_digest_eligible=True)
        _, second, _ = await workflow.create_batch(drafts[3:], cycle_id="C", ego_source=_SOURCE,
                                                     window_digest_eligible=True)
        _, quiet, _ = await workflow.create_batch(
            [{**drafts[0], "content": "quiet fixture"}], cycle_id="C", ego_source=_SOURCE,
        )
        digest = await workflow.freeze_window_digest("W")
        assert digest.proposal_revisions[0] == (second[-1], 1)
        assert quiet[0] not in dict(digest.proposal_revisions)
        assert len(digest.body) > 4096

        send = AsyncMock(side_effect=["10", None])
        monkeypatch.setattr(topic, "_send_single", send)
        assert not await workflow.deliver_frozen_window_digest(digest)
        before = [c.args[0] for c in send.await_args_list]
        assert await ego_window_digests.get_by_delivery(db, _CHAT, "10") is None
        assert await workflow.freeze_window_digest("W") == digest
        replaced = []

        async def recreate_during_second_chunk(text, **kwargs):
            replaced.append(text)
            if len(replaced) == 2:
                topic._persistent_topics[TOPIC_CATEGORY] = 6
            return f"1{len(replaced) + 4}"

        monkeypatch.setattr(topic, "_send_single", AsyncMock(side_effect=recreate_during_second_chunk))
        assert not await workflow.deliver_frozen_window_digest(digest, final=True)
        assert replaced == before
        assert await ego_window_digests.get_by_delivery(db, _CHAT, "15") is None
        monkeypatch.setattr(topic, "_send_single", send)
        send.reset_mock()
        send.side_effect = map(str, range(20, 40))
        assert await workflow.deliver_frozen_window_digest(digest, final=True)
        assert before == [c.args[0] for c in send.await_args_list[:len(before)]]
        assert not await workflow.deliver_frozen_window_digest(digest)
        assert await ego_window_digests.get_by_delivery(db, _CHAT, "21") == digest

        gate = SimpleNamespace(resolve_from_reply=AsyncMock(return_value=True))
        ctx = SimpleNamespace(
            db=db, proposal_workflow=workflow, authorized=lambda _: True, thread_id=lambda _: 5,
            dedupe_instance=SimpleNamespace(should_skip=lambda _: False), autonomous_cli_gate=gate,
        )
        sweep = Mock()
        monkeypatch.setattr(_handler_messages, "_trigger_immediate_sweep", sweep)
        monkeypatch.setattr(_handler_messages, "_persist_tg_message", AsyncMock())
        message = SimpleNamespace(
            chat=SimpleNamespace(id=_CHAT), message_id=22, text="yes", reply_text=AsyncMock(),
            reply_to_message=SimpleNamespace(message_id=10, text=before[0]),
        )
        update = SimpleNamespace(effective_user=SimpleNamespace(id=1), message=message)
        await _handler_messages.handle_text(ctx, update, None)
        assert (await ego.get_proposal(db, second[-1]))["status"] == "pending"
        assert "unconfirmed" in message.reply_text.await_args.args[0]
        message.reply_to_message.message_id = 21
        for ambiguous in ("yes", "go ahead", "no"):
            message.text = ambiguous
            await _handler_messages.handle_text(ctx, update, None)
            assert (await ego.get_proposal(db, second[-1]))["status"] == "pending"
            assert "approve N" in message.reply_text.await_args.args[0]
        sweep.assert_not_called()
        message.text = "approve 1"
        await _handler_messages.handle_text(ctx, update, None)
        assert (await ego.get_proposal(db, second[-1]))["status"] == "approved"
        message.reply_to_message.message_id = 20
        await _handler_messages.handle_text(ctx, update, None)
        sweep.assert_called_once()
        gate.resolve_from_reply.assert_not_awaited()

        ordinal = next(idx for idx, item in enumerate(digest.proposal_revisions, 1) if item[0] == first[0])
        await db.execute("UPDATE ego_proposals SET revision_num = 2 WHERE id = ?", (first[0],))
        message.text = f"approve {ordinal}"
        await _handler_messages.handle_text(ctx, update, None)
        assert (await ego.get_proposal(db, first[0]))["status"] == "pending"
        assert (await ego.get_proposal(db, quiet[0]))["status"] == "pending"
        assert await workflow.freeze_window_digest("W") is None
        message.text = "approve all pending"
        await _handler_messages.handle_text(ctx, update, None)
        assert (await ego.get_proposal(db, quiet[0]))["status"] == "pending"
        message.text = "cancel 1"
        await _handler_messages.handle_text(ctx, update, None)
        assert (await ego.get_proposal(db, second[-1]))["status"] == "rejected"
        message.text = "approve all"
        await _handler_messages.handle_text(ctx, update, None)
        assert (await ego.get_proposal(db, first[1]))["status"] == "approved"
        assert (await ego.get_proposal(db, first[0]))["status"] == "pending"
        assert (await ego.get_proposal(db, quiet[0]))["status"] == "pending"
