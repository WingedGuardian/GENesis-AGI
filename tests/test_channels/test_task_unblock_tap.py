"""Telegram taps on a blocked-task card (``tunblock:<choice>:<request_id>``)."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import aiosqlite
import pytest

from genesis.channels.telegram.handlers_v2 import make_handlers_v2
from genesis.db.crud import approval_requests as ar_crud
from genesis.db.crud import task_states


@pytest.fixture
async def db():
    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = aiosqlite.Row
    from genesis.db.schema import create_all_tables

    await create_all_tables(conn)
    await conn.commit()
    yield conn
    await conn.close()


async def _card(db) -> str:
    token = await task_states.create_intake_token(db)
    await task_states.create(
        db,
        task_id="t-tap",
        description="A task",
        current_phase="blocked",
        blockers=json.dumps(
            {"description": "stuck", "kind": "question", "blocked_at": "2026-12-01T00:00:00+00:00"}
        ),
        intake_token=token,
    )
    await ar_crud.create(
        db,
        id="req-1",
        action_type="task_unblock",
        action_class="reversible",
        description="Unblock t-tap",
        context=json.dumps(
            {
                "task_id": "t-tap",
                "blocked_at": "2026-12-01T00:00:00+00:00",
                "kind": "question",
                "choices": ["retry", "cancel"],
            }
        ),
    )
    return "req-1"


def _update(user_id: int, data: str):
    update = MagicMock()
    update.effective_user = MagicMock()
    update.effective_user.id = user_id
    query = AsyncMock()
    query.data = data
    query.answer = AsyncMock()
    query.edit_message_text = AsyncMock()
    query.message = MagicMock()
    query.message.text = "card"
    query.message.text_html = "<b>card</b>"
    update.callback_query = query
    return update


def _handlers(db):
    loop = AsyncMock(spec=["handle_message_streaming", "_db"])
    return make_handlers_v2(loop, allowed_users={123}, whisper_model="base", db=db)


@pytest.mark.asyncio
async def test_tap_from_a_user_not_on_the_allowlist_is_refused(db, monkeypatch):
    from genesis.channels.telegram import _task_unblock_tap

    await _card(db)
    spy = AsyncMock()
    monkeypatch.setattr(_task_unblock_tap, "apply_tap", spy)
    update = _update(999, "tunblock:cancel:req-1")
    await _handlers(db)["callback_query"](update, MagicMock())
    update.callback_query.answer.assert_called_once_with("Not authorized", show_alert=True)
    spy.assert_not_called()
    assert (await ar_crud.get_by_id(db, "req-1"))["status"] == "pending"
    assert (await task_states.get_by_id(db, "t-tap"))["current_phase"] == "blocked"


@pytest.mark.asyncio
async def test_authorized_cancel_tap_cancels_and_edits_the_card(db, monkeypatch):
    from genesis.channels.telegram import _task_unblock_tap

    await _card(db)
    monkeypatch.setattr(_task_unblock_tap, "_task_executor", lambda: None)
    update = _update(123, "tunblock:cancel:req-1")
    await _handlers(db)["callback_query"](update, MagicMock())
    assert (await task_states.get_by_id(db, "t-tap"))["current_phase"] == "cancelled"
    row = await ar_crud.get_by_id(db, "req-1")
    assert row["status"] == "rejected"
    assert row["resolved_by"] == "telegram:button:123"
    text = update.callback_query.edit_message_text.call_args.kwargs["text"]
    assert text.startswith("<b>card</b>")
    assert "ancel" in text


@pytest.mark.asyncio
async def test_a_second_tap_says_the_card_is_closed(db, monkeypatch):
    from genesis.autonomy.task_unblock import CLOSED_LABEL
    from genesis.channels.telegram import _task_unblock_tap

    await _card(db)
    monkeypatch.setattr(_task_unblock_tap, "_task_executor", lambda: None)
    handlers = _handlers(db)
    await handlers["callback_query"](_update(123, "tunblock:retry:req-1"), MagicMock())
    second = _update(123, "tunblock:cancel:req-1")
    await handlers["callback_query"](second, MagicMock())
    assert CLOSED_LABEL in second.callback_query.edit_message_text.call_args.kwargs["text"]
    assert (await ar_crud.get_by_id(db, "req-1"))["status"] == "approved"
    assert (await task_states.get_by_id(db, "t-tap"))["current_phase"] == "blocked"


@pytest.mark.asyncio
async def test_malformed_tap_data_is_answered_as_closed(db):
    from genesis.autonomy.task_unblock import CLOSED_LABEL

    update = _update(123, "tunblock:cancel")
    await _handlers(db)["callback_query"](update, MagicMock())
    assert CLOSED_LABEL in update.callback_query.edit_message_text.call_args.kwargs["text"]


@pytest.mark.asyncio
async def test_a_busy_cancel_pops_up_and_leaves_the_card_and_buttons(db, monkeypatch):
    """A Cancel refused only because the blocking run is still finishing is
    answered with a pop-up; the card is not edited, so its buttons stay."""
    from genesis.autonomy.task_unblock import BUSY_LABEL
    from genesis.channels.telegram import _task_unblock_tap

    await _card(db)
    executor = MagicMock()
    executor.cancel_blocked = AsyncMock(return_value=False)
    executor.has_run = MagicMock(return_value=True)
    monkeypatch.setattr(_task_unblock_tap, "_task_executor", lambda: executor)
    update = _update(123, "tunblock:cancel:req-1")
    await _handlers(db)["callback_query"](update, MagicMock())
    update.callback_query.answer.assert_called_once_with(text=BUSY_LABEL, show_alert=True)
    update.callback_query.edit_message_text.assert_not_called()
    assert (await ar_crud.get_by_id(db, "req-1"))["status"] == "pending"
    assert (await task_states.get_by_id(db, "t-tap"))["current_phase"] == "blocked"
