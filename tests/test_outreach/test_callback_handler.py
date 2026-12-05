"""Tests for the Telegram callback query handler (inline button approval)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from genesis.outreach.reply_waiter import ReplyWaiter


def _make_ctx(*, reply_waiter=None, allowed_users=None):
    """Create a minimal HandlerContext-like object."""
    ctx = MagicMock()
    ctx.reply_waiter = reply_waiter
    ctx.authorized = MagicMock(side_effect=lambda uid: uid in (allowed_users or set()))
    return ctx


def _make_update(*, user_id, callback_data):
    """Create a minimal Update with callback_query."""
    update = MagicMock()
    update.effective_user = MagicMock()
    update.effective_user.id = user_id

    query = AsyncMock()
    query.data = callback_data
    query.answer = AsyncMock()
    query.edit_message_text = AsyncMock()

    msg = MagicMock()
    msg.text_html = "Original message"
    msg.text = "Original message"
    query.message = msg

    update.callback_query = query
    return update


@pytest.mark.asyncio
async def test_callback_resolves_waiter():
    """Button press resolves the waiter with the action string."""
    waiter = ReplyWaiter()
    waiter.register("key-1")
    ctx = _make_ctx(reply_waiter=waiter, allowed_users={12345})
    update = _make_update(user_id=12345, callback_data="approve:key-1")

    from genesis.channels.telegram._handler_messages import handle_callback_query
    await handle_callback_query(ctx, update, MagicMock())

    update.callback_query.answer.assert_awaited_once()
    update.callback_query.edit_message_text.assert_awaited_once()
    call_kwargs = update.callback_query.edit_message_text.call_args
    assert "Approved" in call_kwargs.kwargs.get("text", call_kwargs.args[0] if call_kwargs.args else "")


@pytest.mark.asyncio
async def test_callback_rejects():
    """Reject button resolves with 'reject'."""
    waiter = ReplyWaiter()
    future = waiter.register("key-2")
    ctx = _make_ctx(reply_waiter=waiter, allowed_users={12345})
    update = _make_update(user_id=12345, callback_data="reject:key-2")

    from genesis.channels.telegram._handler_messages import handle_callback_query
    await handle_callback_query(ctx, update, MagicMock())

    assert future.done()
    assert future.result() == "reject"


@pytest.mark.asyncio
async def test_callback_unauthorized():
    """Unauthorized user gets rejected with alert."""
    waiter = ReplyWaiter()
    waiter.register("key-3")
    ctx = _make_ctx(reply_waiter=waiter, allowed_users={12345})
    update = _make_update(user_id=99999, callback_data="approve:key-3")

    from genesis.channels.telegram._handler_messages import handle_callback_query
    await handle_callback_query(ctx, update, MagicMock())

    update.callback_query.answer.assert_awaited_once_with("Not authorized", show_alert=True)
    # Waiter should NOT be resolved
    assert waiter.pending_count == 1


@pytest.mark.asyncio
async def test_callback_expired_waiter():
    """Button press on expired/processed waiter edits message with feedback."""
    waiter = ReplyWaiter()
    # Don't register — waiter doesn't exist
    ctx = _make_ctx(reply_waiter=waiter, allowed_users={12345})
    update = _make_update(user_id=12345, callback_data="approve:nonexistent")

    from genesis.channels.telegram._handler_messages import handle_callback_query
    await handle_callback_query(ctx, update, MagicMock())

    update.callback_query.answer.assert_awaited_once()
    # Should edit message to show decision label with (expired) tag
    update.callback_query.edit_message_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_callback_malformed_data():
    """Malformed callback data (no colon) is silently ignored."""
    ctx = _make_ctx(reply_waiter=ReplyWaiter(), allowed_users={12345})
    update = _make_update(user_id=12345, callback_data="baddata")

    from genesis.channels.telegram._handler_messages import handle_callback_query
    await handle_callback_query(ctx, update, MagicMock())

    # Should answer the spinner but not try to resolve
    update.callback_query.answer.assert_awaited_once()
    update.callback_query.edit_message_text.assert_not_awaited()


# ---------------------------------------------------------------------------
# Autonomous CLI fallback: cli_approve and cli_approve_all
# ---------------------------------------------------------------------------


def _make_gate_ctx(*, allowed_users=None, resolve_ok=True, batch_count=0):
    """Create a ctx with an autonomous_cli_gate mock."""
    ctx = MagicMock()
    ctx.reply_waiter = None
    ctx.authorized = MagicMock(
        side_effect=lambda uid: uid in (allowed_users or set()),
    )
    gate = MagicMock()
    gate.resolve_request = AsyncMock(return_value=resolve_ok)
    gate.approve_all_pending = AsyncMock(return_value=batch_count)
    # For Fix 2 status-aware labels when resolve_ok=False
    approval_mgr = MagicMock()
    approval_mgr.get_by_id = AsyncMock(return_value={"status": "approved"})
    gate.approval_manager = approval_mgr
    ctx.autonomous_cli_gate = gate
    return ctx, gate


@pytest.mark.asyncio
async def test_cli_approve_resolves_single_request():
    """cli_approve:{request_id} button resolves exactly that request
    via AutonomousCliApprovalGate.resolve_request, not the ReplyWaiter."""
    ctx, gate = _make_gate_ctx(allowed_users={12345})
    update = _make_update(user_id=12345, callback_data="cli_approve:req-abc")

    from genesis.channels.telegram._handler_messages import handle_callback_query
    await handle_callback_query(ctx, update, MagicMock())

    update.callback_query.answer.assert_awaited_once()
    gate.resolve_request.assert_awaited_once()
    call = gate.resolve_request.call_args
    assert call.args[0] == "req-abc"
    assert call.kwargs["decision"] == "approved"
    assert "telegram:button" in call.kwargs["resolved_by"]
    # approve_all_pending must NOT be called — this is single-approve
    gate.approve_all_pending.assert_not_called()
    # Message edit includes the decision
    update.callback_query.edit_message_text.assert_awaited_once()
    edit_text = update.callback_query.edit_message_text.call_args.kwargs["text"]
    assert "Approved" in edit_text


@pytest.mark.asyncio
async def test_cli_approve_all_resolves_batch():
    """cli_approve_all:{request_id} button resolves the triggering
    request AND calls approve_all_pending to clear the queue."""
    ctx, gate = _make_gate_ctx(allowed_users={12345}, batch_count=4)
    update = _make_update(user_id=12345, callback_data="cli_approve_all:req-xyz")

    from genesis.channels.telegram._handler_messages import handle_callback_query
    await handle_callback_query(ctx, update, MagicMock())

    # Both the individual resolve and the batch were called
    gate.resolve_request.assert_awaited_once()
    assert gate.resolve_request.call_args.args[0] == "req-xyz"
    gate.approve_all_pending.assert_awaited_once()
    # Edit message shows the total count
    edit_text = update.callback_query.edit_message_text.call_args.kwargs["text"]
    # 4 batch + 1 triggered = 5 total
    assert "5 total" in edit_text


@pytest.mark.asyncio
async def test_cli_approve_double_click_is_graceful():
    """A second cli_approve press on an already-resolved request
    (resolve_request returns False) must NOT crash — the handler should
    still edit the message with an 'already resolved' indicator."""
    ctx, gate = _make_gate_ctx(allowed_users={12345}, resolve_ok=False)
    update = _make_update(user_id=12345, callback_data="cli_approve:req-dup")

    from genesis.channels.telegram._handler_messages import handle_callback_query
    await handle_callback_query(ctx, update, MagicMock())

    # resolve_request was attempted
    gate.resolve_request.assert_awaited_once()
    # Message edit still happens, with "Already resolved" marker
    update.callback_query.edit_message_text.assert_awaited_once()
    edit_text = update.callback_query.edit_message_text.call_args.kwargs["text"]
    assert "Already approved" in edit_text


@pytest.mark.asyncio
async def test_cli_approve_missing_gate_is_safe():
    """If autonomous_cli_gate is None (not wired), the handler must
    log an error and return WITHOUT crashing.  This guards against
    HandlerContext wiring regressions."""
    ctx = MagicMock()
    ctx.reply_waiter = None
    ctx.authorized = MagicMock(return_value=True)
    ctx.autonomous_cli_gate = None
    update = _make_update(user_id=12345, callback_data="cli_approve:req-none")

    from genesis.channels.telegram._handler_messages import handle_callback_query
    # Should not raise
    await handle_callback_query(ctx, update, MagicMock())
    # Spinner still dismissed
    update.callback_query.answer.assert_awaited_once()
    # No message edit attempted (graceful bail)
    update.callback_query.edit_message_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_cli_approve_unauthorized_user():
    """Unauthorized user pressing cli_approve gets a rejection alert
    and the gate is NOT invoked."""
    ctx, gate = _make_gate_ctx(allowed_users={12345})
    update = _make_update(user_id=99999, callback_data="cli_approve:req-abc")

    from genesis.channels.telegram._handler_messages import handle_callback_query
    await handle_callback_query(ctx, update, MagicMock())

    update.callback_query.answer.assert_awaited_once_with(
        "Not authorized", show_alert=True,
    )
    gate.resolve_request.assert_not_called()


# ---------------------------------------------------------------------------
# Bare-text "approve"/"reject" in Approvals topic
# ---------------------------------------------------------------------------


def test_bare_decision_scoped_vocabulary():
    """_bare_decision matches the shared decision vocabulary: standalone
    phrases and LEADING-token decisions ("Ok sounds good" resolves — the
    2026-07 'Ok did nothing' bug). Non-decision openers must never match:
    this only runs inside the Approvals topic, but conversation there
    still must not accidentally resolve."""
    from genesis.channels.telegram._handler_messages import _bare_decision

    assert _bare_decision("approve") == "approved"
    assert _bare_decision("APPROVE") == "approved"
    assert _bare_decision("  approve  ") == "approved"
    assert _bare_decision("approved") == "approved"
    assert _bare_decision("ok") == "approved"
    assert _bare_decision("yes") == "approved"

    assert _bare_decision("reject") == "rejected"
    assert _bare_decision("REJECT") == "rejected"
    assert _bare_decision("no") == "rejected"
    assert _bare_decision("denied") == "rejected"

    # Leading-token decisions — the fix: quote-reply semantics now apply
    # to bare text in the Approvals topic too.
    assert _bare_decision("Ok sounds good") == "approved"
    assert _bare_decision("approve this please") == "approved"
    assert _bare_decision("yes, let's go") == "approved"
    assert _bare_decision("no, hold off for now") == "rejected"

    # Shared standalone phrases now work here too (parity with proposals).
    assert _bare_decision("sounds good") == "approved"
    assert _bare_decision("go for it") == "approved"
    assert _bare_decision("ship it") == "approved"
    assert _bare_decision("not now") == "rejected"

    # Non-decision openers — must NOT match.
    assert _bare_decision("") is None
    assert _bare_decision("please approve it") is None
    assert _bare_decision("I think we should approve") is None
    assert _bare_decision("random text") is None
    assert _bare_decision("what does this request do?") is None

    # Extra punctuation on a bare token still matches (user is informal)
    assert _bare_decision("approve!") == "approved"
    assert _bare_decision("reject.") == "rejected"


@pytest.mark.asyncio
async def test_bare_approval_skips_quote_replies():
    """A quote-reply must NEVER take the bare-text path: the user pointed
    at a specific approval message, and the reply-specific resolution owns
    it. Without the guard, the widened matcher would intercept 'Ok sounds
    good' quoted onto an OLDER approval and resolve the most recent one."""
    from genesis.channels.telegram._handler_messages import (
        _try_bare_approval_resolution,
    )

    ctx = MagicMock()
    ctx.autonomous_cli_gate = MagicMock()
    ctx.autonomous_cli_gate.resolve_most_recent_pending = AsyncMock()
    msg = MagicMock()
    msg.text = "Ok sounds good"
    msg.reply_to_message = MagicMock()  # it's a quote-reply
    msg.message_thread_id = 42

    consumed = await _try_bare_approval_resolution(ctx, msg, MagicMock())

    assert consumed is False
    ctx.autonomous_cli_gate.resolve_most_recent_pending.assert_not_awaited()


# --- Button-only prompts (host-change approvals) in the Approvals topic ---


def _approvals_runtime(thread_id=42):
    from unittest.mock import patch

    rt = MagicMock()
    rt.outreach_pipeline.topic_manager.get_thread_id.side_effect = (
        lambda k: thread_id if k == "approvals" else None
    )
    return patch("genesis.runtime.GenesisRuntime.instance", return_value=rt)


@pytest.mark.asyncio
async def test_bare_word_never_resolves_a_cli_request_while_a_button_only_ask_waits():
    """A typed 'approve' meant for a host change must not approve the newest
    background-session request; it gets a 'tap the button' nudge instead."""
    from genesis.channels.telegram._handler_messages import (
        _try_bare_approval_resolution,
    )

    waiter = ReplyWaiter()
    waiter.register("uuid-1")
    waiter.mark_button_only("uuid-1")
    waiter.attach_button_only_message("uuid-1", -100123, "555")
    ctx = MagicMock()
    ctx.reply_waiter = waiter
    ctx.autonomous_cli_gate = MagicMock()
    ctx.autonomous_cli_gate.resolve_most_recent_pending = AsyncMock(return_value="cli-1")
    msg = AsyncMock()
    msg.text = "approve"
    msg.reply_to_message = None
    msg.message_thread_id = 42

    with _approvals_runtime():
        consumed = await _try_bare_approval_resolution(ctx, msg, MagicMock())

    assert consumed is True
    ctx.autonomous_cli_gate.resolve_most_recent_pending.assert_not_awaited()
    assert "button" in msg.reply_text.await_args.args[0]
    assert waiter.button_only_pending()  # the host-change ask is untouched


@pytest.mark.asyncio
async def test_bare_word_resolves_cli_request_once_no_button_only_ask_waits():
    from genesis.channels.telegram._handler_messages import (
        _try_bare_approval_resolution,
    )

    waiter = ReplyWaiter()
    waiter.register("uuid-1")
    waiter.mark_button_only("uuid-1")
    waiter.attach_button_only_message("uuid-1", -100123, "555")
    waiter.resolve("uuid-1", "approve")  # tapped: no longer waiting
    ctx = MagicMock()
    ctx.reply_waiter = waiter
    ctx.autonomous_cli_gate = MagicMock()
    ctx.autonomous_cli_gate.resolve_most_recent_pending = AsyncMock(return_value="cli-1")
    msg = AsyncMock()
    msg.text = "approve"
    msg.reply_to_message = None
    msg.message_thread_id = 42

    with _approvals_runtime():
        consumed = await _try_bare_approval_resolution(ctx, msg, MagicMock())

    assert consumed is True
    ctx.autonomous_cli_gate.resolve_most_recent_pending.assert_awaited_once()


def test_reply_waiter_tracks_button_only_prompts():
    import asyncio

    async def run():
        waiter = ReplyWaiter()
        waiter.register("uuid-1")
        waiter.mark_button_only("uuid-1")
        # Pending from before the send, before any message id is known.
        assert waiter.button_only_pending()
        waiter.attach_button_only_message("uuid-1", -100123, "555")
        assert waiter.is_button_only_message(-100123, "555")
        assert waiter.is_button_only_message("-100123", "555")
        assert not waiter.is_button_only_message(-100123, "556")
        # Message ids are per chat: the same id elsewhere is another message.
        assert not waiter.is_button_only_message(777, "555")
        waiter.remove("uuid-1")
        assert not waiter.button_only_pending()
        assert not waiter.is_button_only_message(-100123, "555")
        waiter.clear_button_only("uuid-1")
        assert waiter._button_only_keys == set()
        assert waiter._button_only_msgs == {}

    asyncio.run(run())


@pytest.mark.asyncio
async def test_quote_reply_to_a_button_only_prompt_is_nudged_not_resolved():
    from genesis.channels.telegram._handler_messages import _try_button_only_reply_nudge

    waiter = ReplyWaiter()
    future = waiter.register("uuid-1")
    waiter.mark_button_only("uuid-1")
    waiter.attach_button_only_message("uuid-1", -100123, "555")
    ctx = MagicMock()
    ctx.reply_waiter = waiter
    msg = AsyncMock()
    msg.chat.id = -100123

    assert await _try_button_only_reply_nudge(ctx, msg, "555") is True
    assert "button" in msg.reply_text.await_args.args[0]
    assert not future.done()
    # A reply to any other message is left to the normal resolvers.
    other = AsyncMock()
    other.chat.id = -100123
    assert await _try_button_only_reply_nudge(ctx, other, "556") is False
    # So is a reply to the same message id in another chat (a DM).
    dm = AsyncMock()
    dm.chat.id = 777
    assert await _try_button_only_reply_nudge(ctx, dm, "555") is False
    dm.reply_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_guardian_gate_tap_reaching_the_main_bot_is_answered_not_dismissed():
    """A host Guardian button tap the main bot reads (Genesis is up) is not
    dismissed as if it worked, and resolves nothing."""
    waiter = ReplyWaiter()
    waiter.register("APPROVE")
    ctx = _make_ctx(reply_waiter=waiter, allowed_users={12345})
    update = _make_update(user_id=12345, callback_data="guardian:APPROVE")

    from genesis.channels.telegram._handler_messages import handle_callback_query
    await handle_callback_query(ctx, update, MagicMock())

    answer = update.callback_query.answer.await_args
    assert "did not record" in answer.args[0] and answer.kwargs["show_alert"] is True
    update.callback_query.edit_message_text.assert_not_awaited()
    assert waiter.pending_count == 1
