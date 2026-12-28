"""The owner card for a BLOCKED autonomy task (#2124, #2083).

A task that parks in BLOCKED gets one ``task_unblock`` approval row per block
(the block is ``(task_id, blocked_at)``) and a Telegram card whose buttons
depend on the blocker kind. The card never expires, is re-sent every 4 h while
unanswered, stands down when the task leaves BLOCKED, and a tap acts at most
once. Retry / Resume approve the row, which the dispatcher's existing Path 1b
claims; Cancel moves the task BLOCKED -> CANCELLED (phase first, then the row).

Every test runs against a real in-memory database with the real schema, so the
claim query, the conditional UPDATEs and the intake-token trigger are the
production ones.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import aiosqlite
import pytest

from genesis.autonomy.dispatcher import TaskDispatcher
from genesis.autonomy.task_unblock_config import TASK_UNBLOCK_ACTION_TYPE
from genesis.db.crud import approval_requests as ar_crud
from genesis.db.crud import task_states
from genesis.outreach.types import OutreachCategory, OutreachResult, OutreachStatus


@pytest.fixture
async def db():
    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = aiosqlite.Row
    from genesis.db.schema import create_all_tables

    await create_all_tables(conn)
    await conn.commit()
    yield conn
    await conn.close()


class _Pipe:
    """Stands in for OutreachPipeline.submit_raw; records each card sent."""

    def __init__(self, *, delivered: bool = True) -> None:
        self.delivered = delivered
        self.sent: list[tuple[str, object, object]] = []

    async def submit_raw(self, text, request, *, reply_markup=None):
        self.sent.append((text, request, reply_markup))
        n = len(self.sent)
        if self.delivered:
            return OutreachResult(
                outreach_id=f"o{n}",
                status=OutreachStatus.DELIVERED,
                channel="telegram",
                message_content=text,
                delivery_id=f"d{n}",
            )
        return OutreachResult(
            outreach_id=f"o{n}",
            status=OutreachStatus.FAILED,
            channel="telegram",
            message_content="",
            error="down",
        )


BLOCKED_AT = "2026-12-01T10:00:00+00:00"


async def _blocked(
    db,
    task_id="t-blk",
    *,
    kind="question",
    blocked_at=BLOCKED_AT,
    description="Which branch should I use?",
    phase="blocked",
):
    token = await task_states.create_intake_token(db)
    blocker = {
        "description": description,
        "resume_phase": "executing",
        "step_idx": 1,
        "blocked_at": blocked_at,
    }
    if kind is not None:
        blocker["kind"] = kind
    await task_states.create(
        db,
        task_id=task_id,
        description=f"Title of {task_id}",
        current_phase=phase,
        blockers=json.dumps(blocker),
        intake_token=token,
    )
    return await task_states.get_by_id(db, task_id)


async def _rows(db, task_id="t-blk"):
    cur = await db.execute(
        "SELECT * FROM approval_requests WHERE action_type = ? "
        "AND json_extract(context, '$.task_id') = ? ORDER BY created_at",
        (TASK_UNBLOCK_ACTION_TYPE, task_id),
    )
    return [dict(r) for r in await cur.fetchall()]


def _buttons(markup) -> list[str]:
    return [b.callback_data for row in markup.inline_keyboard for b in row]


# ── choices per blocker kind (owner ruling) ───────────────────────────────


def test_choices_per_kind():
    from genesis.autonomy.task_unblock import choices_for

    assert choices_for("question") == ("retry", "cancel")
    assert choices_for("review_error") == ("resume", "cancel")
    assert choices_for("gate") == ("cancel",)
    assert choices_for("step_failed") == ("cancel",)
    assert choices_for(None) == ("cancel",)
    assert choices_for("something-new") == ("cancel",)


# ── ensure_card ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_ensure_card_creates_one_pending_row_with_no_timeout_and_sends(db):
    from genesis.autonomy.task_unblock import ensure_card

    task = await _blocked(db)
    pipe = _Pipe()
    assert await ensure_card(db, pipe, task) == "created"

    rows = await _rows(db)
    assert len(rows) == 1
    row = rows[0]
    assert row["status"] == "pending"
    assert row["timeout_at"] is None  # the card never expires
    ctx = json.loads(row["context"])
    assert ctx["task_id"] == "t-blk"
    assert ctx["blocked_at"] == BLOCKED_AT
    assert ctx["kind"] == "question"
    assert ctx["choices"] == ["retry", "cancel"]
    assert ctx["delivery_id"] == "d1"
    assert ctx["last_sent_at"]

    text, request, markup = pipe.sent[0]
    assert request.category == OutreachCategory.APPROVAL
    assert request.signal_type == "task_unblock"
    assert request.topic == "Task unblock: t-blk"
    assert request.defer_retry is False
    assert request.source_id == f"task-unblock:{row['id']}"
    assert _buttons(markup) == [f"tunblock:retry:{row['id']}", f"tunblock:cancel:{row['id']}"]
    assert "Title of t-blk" in text
    assert "Which branch should I use?" in text
    assert "anything it already did may happen again" in text


@pytest.mark.asyncio
async def test_card_text_escapes_the_blocker(db):
    from genesis.autonomy.task_unblock import ensure_card

    task = await _blocked(db, description="use <b>x</b> & y")
    pipe = _Pipe()
    await ensure_card(db, pipe, task)
    text = pipe.sent[0][0]
    assert "use &lt;b&gt;x&lt;/b&gt; &amp; y" in text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("review_error", ["resume", "cancel"]),
        ("gate", ["cancel"]),
        ("step_failed", ["cancel"]),
        (None, ["cancel"]),  # a legacy blocker written before kinds existed
    ],
)
async def test_buttons_follow_the_kind(db, kind, expected):
    from genesis.autonomy.task_unblock import ensure_card

    task = await _blocked(db, kind=kind)
    pipe = _Pipe()
    await ensure_card(db, pipe, task)
    rid = (await _rows(db))[0]["id"]
    assert _buttons(pipe.sent[0][2]) == [f"tunblock:{c}:{rid}" for c in expected]
    if expected == ["cancel"]:
        assert "the only choice here is to cancel" in pipe.sent[0][0]
    if kind == "step_failed":
        # not the gate wording: a failed step is not "the same check"
        assert "reported that it failed" in pipe.sent[0][0]
        assert "repeat the same check" not in pipe.sent[0][0]


@pytest.mark.asyncio
async def test_ensure_card_is_idempotent_across_cycles(db):
    from genesis.autonomy.task_unblock import ensure_card

    task = await _blocked(db)
    pipe = _Pipe()
    await ensure_card(db, pipe, task)
    for _ in range(3):
        assert await ensure_card(db, pipe, task) == "waiting"
    assert len(await _rows(db)) == 1
    assert len(pipe.sent) == 1


@pytest.mark.asyncio
async def test_undelivered_card_is_resent_each_cycle_until_delivered(db):
    from genesis.autonomy.task_unblock import ensure_card

    task = await _blocked(db)
    pipe = _Pipe(delivered=False)
    await ensure_card(db, pipe, task)
    assert json.loads((await _rows(db))[0]["context"])["delivery_id"] is None
    assert await ensure_card(db, pipe, task) == "resent"
    pipe.delivered = True
    assert await ensure_card(db, pipe, task) == "resent"
    assert await ensure_card(db, pipe, task) == "waiting"
    assert len(pipe.sent) == 3
    assert len(await _rows(db)) == 1


@pytest.mark.asyncio
async def test_delivered_card_is_resent_after_4h_and_not_before(db):
    from genesis.autonomy.task_unblock import ensure_card

    task = await _blocked(db)
    pipe = _Pipe()
    await ensure_card(db, pipe, task)
    row = (await _rows(db))[0]

    async def _age(hours):
        ctx = json.loads(row["context"])
        ctx["last_sent_at"] = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
        await ar_crud.update_context(db, row["id"], context=json.dumps(ctx))
        row["context"] = json.dumps(ctx)

    await _age(3.9)
    assert await ensure_card(db, pipe, task) == "waiting"
    await _age(4.1)
    assert await ensure_card(db, pipe, task) == "resent"
    assert len(pipe.sent) == 2
    # the re-send carries the same row's buttons: any copy resolves one row
    assert _buttons(pipe.sent[1][2]) == _buttons(pipe.sent[0][2])
    # spoken once: the first delivery carries the voice line; a reminder has
    # none and goes out under a signal type off the voice allowlist (the real
    # pipeline is checked in test_a_reminder_is_never_spoken_through_the_real_pipeline)
    assert pipe.sent[0][1].voice_text
    assert pipe.sent[0][1].signal_type == "task_unblock"
    assert pipe.sent[1][1].voice_text is None
    assert pipe.sent[1][1].signal_type == "blocked_task_reminder"


@pytest.mark.asyncio
async def test_reblock_cancels_the_earlier_blocks_row_and_sends_a_new_card(db):
    from genesis.autonomy.task_unblock import ensure_card

    task = await _blocked(db)
    pipe = _Pipe()
    await ensure_card(db, pipe, task)
    new_at = "2026-12-02T10:00:00+00:00"
    await task_states.update(
        db,
        "t-blk",
        blockers=json.dumps(
            {
                "description": "again",
                "resume_phase": "executing",
                "blocked_at": new_at,
                "kind": "gate",
            },
        ),
    )
    task = await task_states.get_by_id(db, "t-blk")
    assert await ensure_card(db, pipe, task) == "created"
    old, new = await _rows(db)
    assert old["status"] == "cancelled"
    assert old["resolved_by"] == "system:task-unblock-reblocked"
    assert new["status"] == "pending"
    assert json.loads(new["context"])["blocked_at"] == new_at


@pytest.mark.asyncio
async def test_the_row_insert_refuses_a_second_pending_row_for_one_block(db):
    """Two producers racing on one block (inline send and the scan) make one row."""
    kw = dict(
        action_type=TASK_UNBLOCK_ACTION_TYPE,
        action_class="reversible",
        description="d",
        task_id="t-blk",
        blocked_at=BLOCKED_AT,
        created_at=datetime.now(UTC).isoformat(),
        context=json.dumps({"task_id": "t-blk", "blocked_at": BLOCKED_AT}),
    )
    assert await ar_crud.create_chained_unless_pending_block(db, id="r1", **kw) is True
    assert await ar_crud.create_chained_unless_pending_block(db, id="r2", **kw) is False
    other = dict(
        kw,
        blocked_at="2026-12-02T00:00:00+00:00",
        context=json.dumps({"task_id": "t-blk", "blocked_at": "2026-12-02T00:00:00+00:00"}),
    )
    assert await ar_crud.create_chained_unless_pending_block(db, id="r3", **other) is True
    assert (await ar_crud.get_by_id(db, "r1"))["timeout_at"] is None


@pytest.mark.asyncio
async def test_card_context_is_claimed_by_the_real_claim_query(db):
    """Contract: ``$.task_id`` is top-level, so Path 1b's claim finds the row."""
    from genesis.autonomy.task_unblock import ensure_card

    task = await _blocked(db)
    await ensure_card(db, _Pipe(), task)
    rid = (await _rows(db))[0]["id"]
    await ar_crud.resolve(
        db,
        rid,
        status="approved",
        resolved_at=datetime.now(UTC).isoformat(),
        resolved_by="telegram:button:1",
    )
    claimed = await ar_crud.claim_approved_for_task(
        db,
        task_id="t-blk",
        action_type=TASK_UNBLOCK_ACTION_TYPE,
    )
    assert claimed == rid


@pytest.mark.asyncio
async def test_approved_unconsumed_row_makes_no_new_card(db):
    from genesis.autonomy.task_unblock import apply_tap, ensure_card

    task = await _blocked(db)
    pipe = _Pipe()
    await ensure_card(db, pipe, task)
    rid = (await _rows(db))[0]["id"]
    await apply_tap(db, rid, "retry", 1)
    assert await ensure_card(db, pipe, task) == "approved"
    assert len(await _rows(db)) == 1
    assert len(pipe.sent) == 1


@pytest.mark.asyncio
async def test_spent_claim_with_the_task_still_blocked_gets_a_new_card(db):
    """The re-ask contract of ``_resume_claimed``: the producer re-asks."""
    from genesis.autonomy.task_unblock import apply_tap, ensure_card

    task = await _blocked(db)
    pipe = _Pipe()
    await ensure_card(db, pipe, task)
    rid = (await _rows(db))[0]["id"]
    await apply_tap(db, rid, "retry", 1)
    assert (
        await ar_crud.claim_approved_for_task(
            db,
            task_id="t-blk",
            action_type=TASK_UNBLOCK_ACTION_TYPE,
        )
        == rid
    )
    assert await ensure_card(db, pipe, task) == "created"
    rows = await _rows(db)
    assert [r["status"] for r in rows] == ["approved", "pending"]


@pytest.mark.asyncio
async def test_rejected_row_with_the_task_still_blocked_finishes_the_cancel(db):
    from genesis.autonomy.task_unblock import ensure_card

    task = await _blocked(db)
    pipe = _Pipe()
    await ensure_card(db, pipe, task)
    rid = (await _rows(db))[0]["id"]
    # A rejection the phase write never followed (no such writer exists today).
    await ar_crud.resolve(
        db,
        rid,
        status="rejected",
        resolved_at=datetime.now(UTC).isoformat(),
        resolved_by="telegram:button:1",
    )
    assert await ensure_card(db, pipe, task) == "cancelled"
    assert (await task_states.get_by_id(db, "t-blk"))["current_phase"] == "cancelled"
    assert len(await _rows(db)) == 1


@pytest.mark.asyncio
async def test_system_cancelled_row_gets_a_new_card(db):
    from genesis.autonomy.task_unblock import ensure_card

    task = await _blocked(db)
    pipe = _Pipe()
    await ensure_card(db, pipe, task)
    rid = (await _rows(db))[0]["id"]
    await ar_crud.resolve(
        db,
        rid,
        status="cancelled",
        resolved_at=datetime.now(UTC).isoformat(),
        resolved_by="system:claim-sweep",
    )
    assert await ensure_card(db, pipe, task) == "created"
    assert [r["status"] for r in await _rows(db)] == ["cancelled", "pending"]


@pytest.mark.asyncio
async def test_blocker_without_blocked_at_is_skipped(db, caplog):
    from genesis.autonomy.task_unblock import ensure_card

    token = await task_states.create_intake_token(db)
    await task_states.create(
        db,
        task_id="t-raw",
        description="x",
        current_phase="blocked",
        blockers="not json",
        intake_token=token,
    )
    task = await task_states.get_by_id(db, "t-raw")
    pipe = _Pipe()
    assert await ensure_card(db, pipe, task) == "skipped"
    assert pipe.sent == []
    assert await _rows(db, "t-raw") == []
    assert any(r.levelname == "WARNING" for r in caplog.records)


# ── apply_tap ─────────────────────────────────────────────────────────────


async def _card(db, **kw):
    from genesis.autonomy.task_unblock import ensure_card

    task = await _blocked(db, **kw)
    await ensure_card(db, _Pipe(), task)
    return (await _rows(db, task["task_id"]))[-1]["id"]


@pytest.mark.asyncio
async def test_a_choice_the_card_does_not_offer_is_refused(db):
    from genesis.autonomy.task_unblock import CLOSED_LABEL, apply_tap

    rid = await _card(db, kind="gate")
    assert await apply_tap(db, rid, "retry", 1) == CLOSED_LABEL
    row = await ar_crud.get_by_id(db, rid)
    assert row["status"] == "pending"


@pytest.mark.asyncio
async def test_unknown_request_and_other_types_are_refused(db):
    from genesis.autonomy.task_unblock import CLOSED_LABEL, apply_tap

    assert await apply_tap(db, "nope", "cancel", 1) == CLOSED_LABEL
    await ar_crud.create(
        db,
        id="other",
        action_type="autonomous_cli_fallback",
        action_class="reversible",
        description="d",
        context=json.dumps({"task_id": "t-blk", "choices": ["cancel"]}),
    )
    assert await apply_tap(db, "other", "cancel", 1) == CLOSED_LABEL
    assert (await ar_crud.get_by_id(db, "other"))["status"] == "pending"


@pytest.mark.asyncio
async def test_second_tap_is_refused(db):
    from genesis.autonomy.task_unblock import CLOSED_LABEL, apply_tap

    rid = await _card(db)
    first = await apply_tap(db, rid, "retry", 7)
    assert first != CLOSED_LABEL
    row = await ar_crud.get_by_id(db, rid)
    assert row["status"] == "approved"
    assert row["resolved_by"] == "telegram:button:7"
    assert await apply_tap(db, rid, "cancel", 7) == CLOSED_LABEL
    assert await apply_tap(db, rid, "retry", 7) == CLOSED_LABEL
    assert (await task_states.get_by_id(db, "t-blk"))["current_phase"] == "blocked"


@pytest.mark.asyncio
async def test_retry_is_claimed_by_the_real_path_1b_which_runs_the_task(db):
    from genesis.autonomy.task_unblock import apply_tap

    rid = await _card(db)
    await apply_tap(db, rid, "retry", 1)
    executor = MagicMock()
    executor.execute = AsyncMock(return_value=True)
    executor._semaphore_released = set()
    dispatcher = TaskDispatcher(db=db, executor=executor, outreach_pipeline=_Pipe())
    assert await dispatcher.dispatch_cycle() == 1
    for _ in range(5):
        await asyncio.sleep(0)
    executor.execute.assert_awaited_once_with("t-blk")
    assert (await ar_crud.get_by_id(db, rid))["consumed_at"] is not None


@pytest.mark.asyncio
async def test_cancel_moves_a_blocked_task_to_cancelled_then_rejects_the_row(db):
    from genesis.autonomy.task_unblock import apply_tap

    rid = await _card(db)
    label = await apply_tap(db, rid, "cancel", 3)
    assert "ancel" in label
    assert (await task_states.get_by_id(db, "t-blk"))["current_phase"] == "cancelled"
    row = await ar_crud.get_by_id(db, rid)
    assert row["status"] == "rejected"
    assert row["resolved_by"] == "telegram:button:3"


@pytest.mark.asyncio
async def test_cancel_leaves_a_task_that_already_left_blocked_alone(db):
    from genesis.autonomy.task_unblock import CLOSED_LABEL, apply_tap

    rid = await _card(db)
    await task_states.update(db, "t-blk", current_phase="executing")
    assert await apply_tap(db, rid, "cancel", 3) == CLOSED_LABEL
    assert (await task_states.get_by_id(db, "t-blk"))["current_phase"] == "executing"
    assert (await ar_crud.get_by_id(db, rid))["status"] == "pending"


@pytest.mark.asyncio
async def test_cancel_while_a_run_is_active_answers_busy_and_keeps_the_card(db):
    """A run in flight (``_active_tasks``: the run that blocked the task, still
    sending its card, or a resume) refuses the cancel, and the card says to
    tap again instead of claiming it is closed; once the run is gone the same
    card cancels."""
    from genesis.autonomy.executor.engine import CCSessionExecutor
    from genesis.autonomy.executor.types import TaskPhase
    from genesis.autonomy.task_unblock import BUSY_LABEL, apply_tap

    rid = await _card(db)
    executor = CCSessionExecutor(
        db=db, invoker=AsyncMock(), decomposer=AsyncMock(), reviewer=AsyncMock()
    )
    executor._active_tasks["t-blk"] = TaskPhase.EXECUTING
    assert await apply_tap(db, rid, "cancel", 3, executor=executor) == BUSY_LABEL
    assert (await task_states.get_by_id(db, "t-blk"))["current_phase"] == "blocked"
    assert (await ar_crud.get_by_id(db, rid))["status"] == "pending"

    executor._active_tasks.pop("t-blk")
    assert "ancel" in await apply_tap(db, rid, "cancel", 3, executor=executor)
    assert (await task_states.get_by_id(db, "t-blk"))["current_phase"] == "cancelled"
    assert (await ar_crud.get_by_id(db, rid))["status"] == "rejected"


@pytest.mark.asyncio
async def test_a_cancel_that_read_the_card_before_a_retry_won_does_nothing(db, monkeypatch):
    """Concurrent taps: Cancel read the row as pending, then Retry approved it.
    Cancel must not cancel the task (the approved Retry stands)."""
    from genesis.autonomy import task_unblock
    from genesis.autonomy.task_unblock import CLOSED_LABEL, apply_tap

    rid = await _card(db)
    stale = await ar_crud.get_by_id(db, rid)
    assert "Retry" in await apply_tap(db, rid, "retry", 1)

    async def stale_read(_db, _id):
        return stale

    monkeypatch.setattr(task_unblock.ar_crud, "get_by_id", stale_read)
    assert await apply_tap(db, rid, "cancel", 2) == CLOSED_LABEL
    monkeypatch.undo()
    assert (await task_states.get_by_id(db, "t-blk"))["current_phase"] == "blocked"
    row = await ar_crud.get_by_id(db, rid)
    assert row["status"] == "approved"
    assert row["resolved_by"] == "telegram:button:1"


@pytest.mark.asyncio
async def test_a_retry_after_a_concurrent_cancel_moved_the_phase_does_nothing(db):
    """Concurrent taps: Cancel moved the task to cancelled and has not yet
    rejected the row. Retry must not approve a request for a cancelled task."""
    from genesis.autonomy.task_unblock import CLOSED_LABEL, apply_tap, cancel_blocked_task

    rid = await _card(db)
    assert await cancel_blocked_task(db, "t-blk", while_pending=rid) is True
    assert await apply_tap(db, rid, "retry", 1) == CLOSED_LABEL
    assert (await ar_crud.get_by_id(db, rid))["status"] == "pending"
    assert (await task_states.get_by_id(db, "t-blk"))["current_phase"] == "cancelled"


@pytest.mark.asyncio
async def test_the_two_tap_writes_each_check_the_other_side(db):
    """Store level: Cancel needs the card pending; Retry needs the task blocked."""
    now = datetime.now(UTC).isoformat()
    rid = await _card(db)
    await ar_crud.resolve(db, rid, status="approved", resolved_at=now)
    assert await task_states.cancel_if_blocked(db, "t-blk", now, while_pending=rid) is False
    assert (await task_states.get_by_id(db, "t-blk"))["current_phase"] == "blocked"
    assert await task_states.cancel_if_blocked(db, "t-blk", now, while_pending="no-such") is False

    rid2 = await _card(db, task_id="t-two")
    await task_states.update(db, "t-two", current_phase="cancelled")
    assert await ar_crud.approve_if_task_blocked(
        db, rid2, task_id="t-two", blocked_at=BLOCKED_AT, resolved_at=now
    ) is False
    assert (await ar_crud.get_by_id(db, rid2))["status"] == "pending"
    await task_states.update(db, "t-two", current_phase="blocked")
    assert await ar_crud.approve_if_task_blocked(
        db, rid2, task_id="t-two", blocked_at=BLOCKED_AT, resolved_at=now
    ) is True


@pytest.mark.asyncio
async def test_an_answer_to_an_earlier_block_never_acts_on_a_later_one(db):
    """The card's block is bound in the same write: a still-pending card for
    block X neither approves nor cancels the task once it is blocked on Y."""
    from genesis.autonomy.task_unblock import CLOSED_LABEL, apply_tap

    rid = await _card(db)
    later = json.dumps({
        "description": "a later question",
        "resume_phase": "executing",
        "step_idx": 2,
        "blocked_at": "2026-12-02T10:00:00+00:00",
        "kind": "question",
    })
    await task_states.update(db, "t-blk", blockers=later)
    assert await apply_tap(db, rid, "retry", 1) == CLOSED_LABEL
    assert await apply_tap(db, rid, "cancel", 1) == CLOSED_LABEL
    assert (await ar_crud.get_by_id(db, rid))["status"] == "pending"
    assert (await task_states.get_by_id(db, "t-blk"))["current_phase"] == "blocked"


# ── stand_down ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_stand_down_cancels_the_row_of_a_task_that_left_blocked(db):
    from genesis.autonomy.task_unblock import CLOSED_LABEL, apply_tap, stand_down

    rid = await _card(db)
    keep = await _card(db, task_id="t-still")
    await task_states.update(db, "t-blk", current_phase="executing")
    assert await stand_down(db) == 1
    row = await ar_crud.get_by_id(db, rid)
    assert row["status"] == "cancelled"
    assert row["resolved_by"] == "system:task-unblock-standdown"
    assert (await ar_crud.get_by_id(db, keep))["status"] == "pending"
    assert await apply_tap(db, rid, "cancel", 1) == CLOSED_LABEL


@pytest.mark.asyncio
async def test_stand_down_cancels_a_row_for_a_superseded_block(db):
    from genesis.autonomy.task_unblock import stand_down

    rid = await _card(db)
    await task_states.update(
        db,
        "t-blk",
        blockers=json.dumps(
            {"description": "x", "blocked_at": "2026-12-09T00:00:00+00:00"},
        ),
    )
    assert await stand_down(db) == 1
    assert (await ar_crud.get_by_id(db, rid))["status"] == "cancelled"


# ── dispatcher: Path 1c and recover_incomplete ────────────────────────────


def _dispatcher(db, pipe):
    executor = MagicMock()
    executor.execute = AsyncMock(return_value=True)
    executor._semaphore_released = set()
    return TaskDispatcher(db=db, executor=executor, outreach_pipeline=pipe)


@pytest.mark.asyncio
async def test_dispatch_cycle_makes_a_card_for_a_blocked_task_once(db):
    await _blocked(db)
    pipe = _Pipe()
    d = _dispatcher(db, pipe)
    await d.dispatch_cycle()
    await d.dispatch_cycle()
    assert len(pipe.sent) == 1
    assert len(await _rows(db)) == 1


@pytest.mark.asyncio
async def test_dispatch_cycle_skips_a_task_with_a_live_dispatch(db):
    await _blocked(db)
    pipe = _Pipe()
    d = _dispatcher(db, pipe)
    d._dispatch_inflight.add("t-blk")
    await d.dispatch_cycle()
    assert pipe.sent == []


@pytest.mark.asyncio
async def test_dispatch_cycle_stands_down_cards_even_when_observations_fail(db):
    rid = await _card(db)
    await task_states.update(db, "t-blk", current_phase="cancelled")
    d = _dispatcher(db, _Pipe())
    from unittest.mock import patch

    with patch("genesis.db.crud.observations.query", AsyncMock(side_effect=RuntimeError)):
        await d.dispatch_cycle()
    assert (await ar_crud.get_by_id(db, rid))["status"] == "cancelled"


@pytest.mark.asyncio
async def test_dispatch_cycle_without_a_pipeline_logs_once_and_sends_nothing(db, caplog):
    await _blocked(db)
    d = TaskDispatcher(db=db, executor=MagicMock())
    await d.dispatch_cycle()
    await d.dispatch_cycle()
    errors = [r for r in caplog.records if r.levelname == "ERROR" and "t-blk" in r.getMessage()]
    assert len(errors) == 1
    assert await _rows(db) == []


@pytest.mark.asyncio
async def test_recover_incomplete_gives_a_blocked_task_a_card(db):
    """#2083: the 're-notifying' log line was true of nothing."""
    await _blocked(db, kind=None)
    pipe = _Pipe()
    d = _dispatcher(db, pipe)
    assert await d.recover_incomplete() == 1
    assert len(pipe.sent) == 1
    rid = (await _rows(db))[0]["id"]
    assert _buttons(pipe.sent[0][2]) == [f"tunblock:cancel:{rid}"]


# ── B1: a 4 h re-send is never deduplicated away ──────────────────────────


@pytest.mark.asyncio
async def test_a_second_card_send_inside_4h_is_still_delivered(db):
    from genesis.content.types import FormattedContent
    from genesis.outreach.config import OutreachConfig, QuietHours
    from genesis.outreach.governance import GovernanceGate
    from genesis.outreach.pipeline import OutreachPipeline
    from genesis.outreach.types import OutreachRequest

    cfg = OutreachConfig(
        quiet_hours=QuietHours(start="22:00", end="07:00"),
        channel_preferences={"default": "telegram"},
        thresholds={"blocker": 0.0, "alert": 0.0, "surplus": 0.7, "digest": 0.0},
        max_daily=50,
        surplus_daily=1,
        content_daily=3,
        notification_daily=50,
        morning_report_time="07:00",
        engagement_timeout_hours=24,
        engagement_poll_minutes=60,
    )
    echo = MagicMock()
    echo.format.side_effect = lambda text, target: FormattedContent(
        text=text,
        target=target,
        truncated=False,
        original_length=len(text),
    )
    telegram = AsyncMock()
    telegram.send_message.return_value = "tg-1"
    pipeline = OutreachPipeline(
        governance=GovernanceGate(cfg, db),
        drafter=AsyncMock(),
        formatter=echo,
        channels={"telegram": telegram},
        db=db,
        config=cfg,
        recipients={"telegram": "12345"},
    )
    req = OutreachRequest(
        category=OutreachCategory.APPROVAL,
        topic="Task unblock: t-blk",
        context="card",
        salience_score=1.0,
        signal_type="task_unblock",
        source_id="task-unblock:r1",
        verbatim=True,
        defer_retry=False,
    )
    first = await pipeline.submit_raw("card", req)
    second = await pipeline.submit_raw("card", req)
    assert first.status == OutreachStatus.DELIVERED
    assert second.status == OutreachStatus.DELIVERED


# ── shared Cancel ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_cancel_if_blocked_is_conditional_on_the_phase(db):
    await _blocked(db)
    await _blocked(db, task_id="t-run", phase="executing")
    now = datetime.now(UTC).isoformat()
    assert await task_states.cancel_if_blocked(db, "t-blk", now) is True
    assert await task_states.cancel_if_blocked(db, "t-blk", now) is False
    assert await task_states.cancel_if_blocked(db, "t-run", now) is False
    blk = await task_states.get_by_id(db, "t-blk")
    assert blk["current_phase"] == "cancelled"
    assert blk["updated_at"] == now
    assert (await task_states.get_by_id(db, "t-run"))["current_phase"] == "executing"


def _executor(db, event_bus=None):
    from genesis.autonomy.executor.engine import CCSessionExecutor

    return CCSessionExecutor(
        db=db,
        invoker=AsyncMock(),
        decomposer=AsyncMock(),
        reviewer=AsyncMock(),
        event_bus=event_bus,
    )


@pytest.mark.asyncio
async def test_executor_cancel_blocked_emits_the_phase_change(db):
    await _blocked(db)
    bus = MagicMock()
    bus.emit = AsyncMock()
    ex = _executor(db, bus)
    assert await ex.cancel_blocked("t-blk") is True
    assert (await task_states.get_by_id(db, "t-blk"))["current_phase"] == "cancelled"
    args, kwargs = bus.emit.call_args
    assert args[2] == "task.phase_changed"
    assert kwargs["task_id"] == "t-blk"
    assert kwargs["from_phase"] == "blocked"
    assert kwargs["to_phase"] == "cancelled"
    # a second cancel finds nothing to do and emits nothing
    bus.emit.reset_mock()
    assert await ex.cancel_blocked("t-blk") is False
    bus.emit.assert_not_called()


@pytest.mark.asyncio
async def test_executor_cancel_blocked_refuses_a_task_with_a_run(db):
    from genesis.autonomy.executor.types import TaskPhase

    await _blocked(db)
    ex = _executor(db)
    ex._active_tasks["t-blk"] = TaskPhase.EXECUTING
    assert await ex.cancel_blocked("t-blk") is False
    assert (await task_states.get_by_id(db, "t-blk"))["current_phase"] == "blocked"


@pytest.mark.asyncio
async def test_mcp_task_control_cancel_works_on_a_blocked_task(db, monkeypatch):
    from genesis.mcp.health import task_tools

    await _blocked(db)
    monkeypatch.setattr(task_tools, "_executor", _executor(db))
    result = await task_tools._impl_task_control("t-blk", "cancel")
    assert result == {"task_id": "t-blk", "status": "cancelled"}
    assert (await task_states.get_by_id(db, "t-blk"))["current_phase"] == "cancelled"
    # a terminal task is still "not found or not active"
    assert "error" in await task_tools._impl_task_control("t-blk", "cancel")


# ── the generic approve paths keep refusing this type ─────────────────────


@pytest.mark.asyncio
async def test_generic_resolve_and_approve_all_refuse_task_unblock(db):
    from genesis.autonomy.approval import ApprovalManager
    from genesis.autonomy.approval_gate import AutonomousCliApprovalGate

    rid = await _card(db)
    gate = AutonomousCliApprovalGate(runtime=MagicMock(), approval_manager=ApprovalManager(db=db))
    assert (
        await gate.resolve_request(rid, decision="approved", resolved_by="telegram:button:1")
        is False
    )
    assert await gate.approve_all_pending(resolved_by="telegram:batch:1") == 0
    assert (await ar_crud.get_by_id(db, rid))["status"] == "pending"


# ── review fixes: B1 quote-reply, B2 reminder voice, S1 phase, S2 attribution, N3 ──


async def _cli_row_with_delivery(db, rid="cli-1", delivery_id="d-cli"):
    """A pending CLI-fallback row a quote-reply IS allowed to resolve (control)."""
    await ar_crud.create(
        db,
        id=rid,
        action_type="autonomous_cli_fallback",
        action_class="reversible",
        description="cli action",
        context=json.dumps({"delivery_id": delivery_id}),
    )
    return rid


def _gate(db):
    from genesis.autonomy.approval import ApprovalManager
    from genesis.autonomy.approval_gate import AutonomousCliApprovalGate

    return AutonomousCliApprovalGate(runtime=MagicMock(), approval_manager=ApprovalManager(db=db))


@pytest.mark.asyncio
async def test_a_quote_reply_never_resolves_a_task_unblock_card(db):
    """B1: the card's delivery_id must not become a generic quote-reply target.

    ``hydrate_delivery_map`` maps every pending row's delivery_id, and
    ``resolve_from_reply`` resolved straight through the manager, so "yes"
    quoted onto the card approved it -- a Retry the owner never tapped."""
    rid = await _card(db)
    ctx = json.loads((await ar_crud.get_by_id(db, rid))["context"])
    assert ctx["delivery_id"] == "d1", "the card carries a delivery_id"
    cli = await _cli_row_with_delivery(db)
    gate = _gate(db)
    assert await gate.hydrate_delivery_map(db) == 1, "only the CLI row is mapped"
    assert await gate.resolve_from_reply("d1", "yes") is False
    assert (await ar_crud.get_by_id(db, rid))["status"] == "pending"
    # The funnel refuses even when a mapping exists by some other route.
    gate._delivery_to_request["d1"] = rid
    assert await gate.resolve_from_reply("d1", "approve") is False
    assert (await ar_crud.get_by_id(db, rid))["status"] == "pending"
    # control: the quote-reply path still works for the type it serves
    assert await gate.resolve_from_reply("d-cli", "yes") is True
    assert (await ar_crud.get_by_id(db, cli))["status"] == "approved"


@pytest.mark.asyncio
async def test_bare_word_and_voice_approvals_never_reach_a_task_unblock_card(db):
    """The other generic resolvers are allowlists that do not name this type."""
    rid = await _card(db)
    gate = _gate(db)
    assert (
        await gate.resolve_most_recent_pending(decision="approved", resolved_by="telegram:1")
        is None
    )
    assert await gate.pending_voice_actions() == []
    assert (await gate.resolve_pending_voice(decision="approved", resolved_by="voice"))[
        "status"
    ] == "none"
    assert (
        await gate.resolve_pending_voice(
            decision="approved", resolved_by="voice", request_id=rid
        )
    )["status"] == "none"
    assert (await ar_crud.get_by_id(db, rid))["status"] == "pending"


def test_the_generic_refusal_set_names_every_own_consent_type():
    from genesis.autonomy.approval_gate import GENERIC_REFUSED_ACTION_TYPES
    from genesis.autonomy.desktop_gate import DESKTOP_GATE_ACTION_TYPE
    from genesis.payments.approval import PAYMENT_APPROVAL_ACTION_TYPE

    assert frozenset(
        {DESKTOP_GATE_ACTION_TYPE, TASK_UNBLOCK_ACTION_TYPE, PAYMENT_APPROVAL_ACTION_TYPE}
    ) == GENERIC_REFUSED_ACTION_TYPES


@pytest.mark.asyncio
async def test_a_reminder_is_never_spoken_through_the_real_pipeline(db, monkeypatch):
    """B2: the voice line is spoken on a card's FIRST delivery only.

    With ``voice_text=None`` the pipeline speaks the full card text, and the
    allowlist matches ``signal_type`` by PREFIX, so a reminder must go out under
    a signal type no allowlist entry prefixes."""
    from genesis.autonomy.task_unblock import VOICE_TEXT, ensure_card

    pipeline, telegram, voice = _real_pipeline(db, monkeypatch)
    task = await _blocked(db)
    assert await ensure_card(db, pipeline, task) == "created"
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert [c.args for c in voice.send_message.await_args_list] == [("", VOICE_TEXT)]

    row = (await _rows(db))[0]
    ctx = json.loads(row["context"])
    ctx["last_sent_at"] = (datetime.now(UTC) - timedelta(hours=4.1)).isoformat()
    await ar_crud.update_context(db, row["id"], context=json.dumps(ctx))
    assert await ensure_card(db, pipeline, task) == "resent"
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert telegram.send_message.await_count == 2, "the reminder was delivered"
    assert voice.send_message.await_count == 1, "and not spoken"


def test_the_reminder_signal_type_is_off_the_shipped_voice_allowlist():
    """The yaml mirror replaces the code default, so check both by prefix."""
    from pathlib import Path

    from genesis.autonomy.task_unblock import REMINDER_SIGNAL_TYPE, SIGNAL_TYPE
    from genesis.outreach.config import OutreachConfig, load_outreach_config

    yaml_path = Path(__file__).resolve().parents[2] / "config" / "outreach.yaml"
    for ids in (OutreachConfig.voice_alert_ids, load_outreach_config(yaml_path).voice_alert_ids):
        assert any(SIGNAL_TYPE.startswith(a) for a in ids), "control: the first send IS spoken"
        for cand in (REMINDER_SIGNAL_TYPE, "task-unblock:any-request-id"):
            assert not any(cand.startswith(a.strip()) for a in ids if a.strip()), cand


def _real_pipeline(db, monkeypatch):
    from genesis.content.types import FormattedContent
    from genesis.outreach.config import OutreachConfig, QuietHours
    from genesis.outreach.governance import GovernanceGate
    from genesis.outreach.pipeline import OutreachPipeline

    cfg = OutreachConfig(
        quiet_hours=QuietHours(start="22:00", end="07:00"),
        channel_preferences={"default": "telegram"},
        thresholds={"blocker": 0.0, "alert": 0.0, "surplus": 0.7, "digest": 0.0},
        max_daily=50,
        surplus_daily=1,
        content_daily=3,
        notification_daily=50,
        morning_report_time="07:00",
        engagement_timeout_hours=24,
        engagement_poll_minutes=60,
    )
    echo = MagicMock()
    echo.format.side_effect = lambda text, target: FormattedContent(
        text=text, target=target, truncated=False, original_length=len(text)
    )
    telegram = AsyncMock()
    telegram.send_message.return_value = "tg-1"
    voice = AsyncMock()
    voice.send_message.return_value = "v-1"
    pipeline = OutreachPipeline(
        governance=GovernanceGate(cfg, db),
        drafter=AsyncMock(),
        formatter=echo,
        channels={"telegram": telegram, "voice": voice},
        db=db,
        config=cfg,
        recipients={"telegram": "12345"},
    )
    monkeypatch.setattr(pipeline, "_in_voice_hours", lambda: True)
    # A quiet-hours run of this test must not hold the Telegram send.
    monkeypatch.setattr(pipeline._governance, "_in_quiet_hours", lambda: False)
    return pipeline, telegram, voice


@pytest.mark.asyncio
async def test_ensure_card_makes_nothing_for_a_task_that_is_not_blocked(db):
    """S1: a refused BLOCKED transition leaves the blocker JSON on a task that
    is still running; the card must follow the phase, not the blocker."""
    from genesis.autonomy.task_unblock import ensure_card

    task = await _blocked(db, phase="executing")
    pipe = _Pipe()
    assert await ensure_card(db, pipe, task) == "skipped"
    assert pipe.sent == []
    assert await _rows(db) == []


@pytest.mark.asyncio
async def test_stand_down_attributes_a_row_whose_task_was_cancelled(db):
    """S2: Cancel writes the phase first; a crash before the row's reject
    leaves a CANCELLED task with a pending row. Stand-down must not record
    that as a plain system stand-down of a card nobody answered."""
    from genesis.autonomy.task_unblock import stand_down

    rid = await _card(db)
    other = await _card(db, task_id="t-ran")
    assert await task_states.cancel_if_blocked(db, "t-blk", datetime.now(UTC).isoformat())
    await task_states.update(db, "t-ran", current_phase="executing")
    assert await stand_down(db) == 2
    assert (await ar_crud.get_by_id(db, rid))["resolved_by"] == (
        "system:task-unblock-standdown:task-cancelled"
    )
    assert (await ar_crud.get_by_id(db, other))["resolved_by"] == "system:task-unblock-standdown"


@pytest.mark.parametrize("route", ["/api/genesis/approvals", "/api/genesis/comms"])
def test_both_dashboard_queues_withhold_task_unblock_rows(route):
    """N3: those queues render generic Approve buttons the gate refuses."""
    from unittest.mock import patch

    from flask import Flask

    from genesis.dashboard.api import blueprint

    app = Flask(__name__)
    app.register_blueprint(blueprint)
    app.config["TESTING"] = True
    rows = [
        {"id": "tu", "action_type": TASK_UNBLOCK_ACTION_TYPE, "context": "{}"},
        {"id": "c", "action_type": "autonomous_cli_fallback", "context": "{}"},
    ]
    rt = MagicMock()
    rt.is_bootstrapped = True
    with (
        patch("genesis.runtime.GenesisRuntime") as runtime,
        patch(
            "genesis.db.crud.approval_requests.list_pending",
            new_callable=AsyncMock,
            return_value=[dict(r) for r in rows],
        ),
        patch("genesis.db.crud.ego.list_pending_proposals", AsyncMock(return_value=[])),
    ):
        runtime.instance.return_value = rt
        body = app.test_client().get(route).get_json()
    got = body if isinstance(body, list) else body["pending_approvals"]
    assert [r["id"] for r in got] == ["c"]


@pytest.mark.asyncio
async def test_a_blocker_that_is_not_json_fails_the_tap_guards_without_an_error(db):
    """Plain-text blockers on a BLOCKED task (never written by the card path,
    but legal in the table) simply do not match; no SQL error reaches a tap."""
    now = datetime.now(UTC).isoformat()
    rid = await _card(db)
    await task_states.update(db, "t-blk", blockers="stuck on something")
    assert await ar_crud.approve_if_task_blocked(
        db, rid, task_id="t-blk", blocked_at=BLOCKED_AT, resolved_at=now
    ) is False
    assert await task_states.cancel_if_blocked(
        db, "t-blk", now, while_pending=rid, blocked_at=BLOCKED_AT
    ) is False
    assert (await task_states.get_by_id(db, "t-blk"))["current_phase"] == "blocked"
    assert (await ar_crud.get_by_id(db, rid))["status"] == "pending"
