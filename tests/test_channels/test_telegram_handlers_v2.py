"""Tests for Telegram V2 handlers — covers key V2-specific behavior.

Covers:
- Final message always sent (draft skip removed)
- /stop interrupt flow with (user_id, chat_id) keying
- Pending settings application + cleanup on error
- Update deduplication
- _persist_tg_message direction parameter
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from genesis.cc.exceptions import (
    CCMCPError,
    CCQuotaExhaustedError,
    CCRateLimitError,
    CCTimeoutError,
)
from genesis.cc.types import ChannelType
from genesis.channels.telegram.handlers_v2 import make_handlers_v2
from genesis.channels.telegram.transport.update_dedupe import (
    TelegramUpdateDedupe,
    message_key,
)


def _make_update(user_id=123, text="hello", chat_id=456, message_id=789):
    """Build a mock Telegram Update with V2-compatible fields."""
    update = MagicMock()
    update.effective_user = MagicMock()
    update.effective_user.id = user_id
    update.update_id = message_id

    msg = MagicMock()
    msg.text = text
    msg.message_id = message_id
    msg.chat = MagicMock()
    msg.chat.id = chat_id
    msg.chat.type = "private"
    msg.chat.send_action = AsyncMock()
    msg.reply_text = AsyncMock()
    msg.reply_markdown_v2 = AsyncMock()
    msg.reply_html = AsyncMock()
    msg.message_thread_id = None
    msg.forward_origin = None

    update.message = msg
    update.effective_message = msg
    return update


def _make_context():
    ctx = MagicMock()
    ctx.bot = MagicMock()
    return ctx


@pytest.fixture
def mock_loop():
    loop = AsyncMock(spec=["handle_message_streaming", "_db"])
    loop.handle_message_streaming = AsyncMock(return_value="Genesis response")
    loop._db = MagicMock()
    return loop


@pytest.fixture
def mock_adapter():
    adapter = MagicMock()
    adapter.get_chat_lock = MagicMock(return_value=asyncio.Lock())
    adapter._app = MagicMock()
    adapter._app.bot = MagicMock()
    adapter._app.bot.send_message_draft = AsyncMock(return_value=True)
    return adapter


@pytest.fixture
def dedupe():
    return TelegramUpdateDedupe()


@pytest.fixture
def handlers(mock_loop, mock_adapter, dedupe):
    return make_handlers_v2(
        mock_loop,
        allowed_users={123},
        whisper_model="base",
        adapter=mock_adapter,
        db=mock_loop._db,
        dedupe=dedupe,
        owner_id=123,
    )


# ── Final message always sent ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_text_handler_always_sends_final_reply(handlers, mock_loop):
    """After draft skip logic was removed, final message is always sent."""
    update = _make_update(text="Hello Genesis")
    ctx = _make_context()

    await handlers["text"](update, ctx)

    mock_loop.handle_message_streaming.assert_called_once()
    # The handler should attempt to reply via reply_text or reply_html.
    # At least one reply method must have been called.
    msg = update.message
    assert (
        msg.reply_text.called or msg.reply_html.called or msg.reply_markdown_v2.called
    ), "No reply sent — final message delivery may be broken"


@pytest.mark.asyncio
async def test_text_handler_calls_streaming(handlers, mock_loop):
    """Text handler uses handle_message_streaming, not handle_message."""
    update = _make_update(text="test message")
    ctx = _make_context()

    await handlers["text"](update, ctx)

    mock_loop.handle_message_streaming.assert_called_once()
    args, kwargs = mock_loop.handle_message_streaming.call_args
    assert args[0] == "test message"
    assert kwargs["user_id"] == "tg-123"
    assert kwargs["channel"] == ChannelType.TELEGRAM
    assert kwargs["message_id"] == 789  # the stored inbound message: learned-rules capture
    assert kwargs["replied_text"] is None  # replies to no message of this bot
    assert kwargs["owner_text"] == "test message"  # no quote entities to mark


# ── /stop interrupt keying ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_stop_handler_per_chat_keying(handlers):
    """The /stop command should be keyed by (user_id, chat_id), not just user_id."""
    # Build two updates from same user, different chats
    update_chat1 = _make_update(user_id=123, chat_id=100, text="/stop")
    update_chat2 = _make_update(user_id=123, chat_id=200, text="/stop")
    ctx = _make_context()

    # Both should succeed without error (no cross-chat confusion)
    await handlers["stop"](update_chat1, ctx)
    await handlers["stop"](update_chat2, ctx)

    # Verify both got replies
    update_chat1.message.reply_text.assert_called()
    update_chat2.message.reply_text.assert_called()


# ── Update deduplication ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_deduplicate_skips_repeated_update(handlers, mock_loop, dedupe):
    """Same update received twice should be processed only once."""
    update = _make_update(text="duplicate test", message_id=42)
    ctx = _make_context()

    # First call — should process
    await handlers["text"](update, ctx)
    assert mock_loop.handle_message_streaming.call_count == 1

    # Second call with same update_id — should skip
    await handlers["text"](update, ctx)
    assert mock_loop.handle_message_streaming.call_count == 1


# ── Message key generation ───────────────────────────────────────────────


def test_message_key_uniqueness():
    """message_key should produce unique keys for different messages."""
    key1 = message_key(100, 1)
    key2 = message_key(100, 2)
    key3 = message_key(200, 1)

    assert key1 != key2  # Different message_id
    assert key1 != key3  # Different chat_id
    assert key2 != key3


# ── Authorization ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_unauthorized_user_rejected(handlers, mock_loop):
    """User not in allowed_users should get no response."""
    update = _make_update(user_id=999, text="unauthorized")
    ctx = _make_context()

    await handlers["text"](update, ctx)

    # Conversation loop should NOT be called for unauthorized users
    mock_loop.handle_message_streaming.assert_not_called()


# ── Pending settings ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_model_command_stores_pending(handlers):
    """/model command should store pending settings for next message."""
    update = _make_update(text="opus", user_id=123)
    ctx = _make_context()

    await handlers["model"](update, ctx)
    update.message.reply_text.assert_called()


@pytest.mark.asyncio
async def test_effort_command_stores_pending(handlers):
    """/effort command should store pending settings for next message."""
    update = _make_update(text="high", user_id=123)
    ctx = _make_context()

    await handlers["effort"](update, ctx)
    update.message.reply_text.assert_called()


# ── TG message persistence direction ────────────────────────────────────


@pytest.mark.asyncio
async def test_persist_inbound_message(mock_loop):
    """Inbound messages should be stored with direction='inbound'."""
    db = AsyncMock()
    db.execute = AsyncMock()
    db.commit = AsyncMock()

    from genesis.db.crud.telegram_messages import store
    await store(
        db,
        chat_id=123,
        message_id=456,
        sender="user",
        content="hello",
        direction="inbound",
    )
    db.execute.assert_called_once()
    call_args = db.execute.call_args[0]
    # direction should be in the SQL values
    assert "direction" in call_args[0]
    assert "inbound" in call_args[1]


@pytest.mark.asyncio
async def test_persist_outbound_message(mock_loop):
    """Outbound messages should be stored with direction='outbound'."""
    db = AsyncMock()
    db.execute = AsyncMock()
    db.commit = AsyncMock()

    from genesis.db.crud.telegram_messages import store
    await store(
        db,
        chat_id=123,
        message_id=456,
        sender="genesis",
        content="response",
        direction="outbound",
    )
    db.execute.assert_called_once()
    call_args = db.execute.call_args[0]
    assert "outbound" in call_args[1]


# ── _reply_formatted returns sent Message ────────────────────────────────


@pytest.mark.asyncio
async def test_reply_formatted_returns_sent_message():
    """_reply_formatted should return the Message object from reply_text."""
    from genesis.channels.telegram.handlers_v2 import _reply_formatted

    mock_msg = MagicMock()
    sent = MagicMock()
    sent.message_id = 9999
    mock_msg.reply_text = AsyncMock(return_value=sent)

    result = await _reply_formatted(mock_msg, "hello")

    assert result is sent
    assert result.message_id == 9999


# ── Outbound persistence uses sent message ID ───────────────────────────


@pytest.mark.asyncio
async def test_outbound_persist_uses_sent_message_id(handlers, mock_loop):
    """Outbound messages should be persisted with the SENT message's ID, not the user's."""
    update = _make_update(text="Hello Genesis", message_id=100)
    ctx = _make_context()

    # Make reply_text return a Message with a different ID than the user's
    sent_msg = MagicMock()
    sent_msg.message_id = 555  # Different from user's 100
    update.message.reply_text = AsyncMock(return_value=sent_msg)

    mock_loop.handle_message_streaming = AsyncMock(return_value="Genesis response")

    with patch("genesis.db.crud.telegram_messages.store", new_callable=AsyncMock) as mock_store:
        await handlers["text"](update, ctx)

    # Find the outbound call (sender="genesis")
    outbound_calls = [
        c for c in mock_store.call_args_list
        if c.kwargs.get("sender") == "genesis"
    ]
    assert len(outbound_calls) >= 1, "No outbound persist call found"
    persisted_msg_id = outbound_calls[0].kwargs.get("message_id")
    assert persisted_msg_id == 555, (
        f"Expected sent message ID 555, got {persisted_msg_id} — "
        "outbound persistence is still using the user's message ID"
    )


# ── _format_error type dispatch ──────────────────────────────────────────


def test_format_error_type_dispatch():
    """_format_error should return specific messages for each CC exception type."""
    from genesis.channels.telegram.handlers_v2 import _format_error

    assert "taking too long" in _format_error(CCTimeoutError("test"))
    assert "usage limit" in _format_error(CCQuotaExhaustedError("test"))
    assert "Rate limit" in _format_error(CCRateLimitError("test"))
    from genesis.cc.exceptions import CCOverloadedError

    # A subclass of CCRateLimitError, but a different cause: capacity, not a limit.
    overloaded = _format_error(CCOverloadedError("test"))
    assert "overloaded" in overloaded and "Rate limit" not in overloaded
    assert "Tool server error" in _format_error(CCMCPError("test"))
    # Generic Exception should hit fallback
    assert "something went wrong" in _format_error(Exception("unknown")).lower()


# ── Exception handler sends specific error messages ──────────────────────


@pytest.mark.asyncio
async def test_text_handler_sends_specific_error_on_timeout(handlers, mock_loop):
    """When CC raises CCTimeoutError, user should see 'taking too long', not generic error."""
    update = _make_update(text="slow request")
    ctx = _make_context()
    mock_loop.handle_message_streaming = AsyncMock(side_effect=CCTimeoutError("timed out"))

    await handlers["text"](update, ctx)

    reply_text = update.message.reply_text.call_args[0][0]
    assert "taking too long" in reply_text.lower(), (
        f"Expected timeout-specific message, got: {reply_text}"
    )


@pytest.mark.asyncio
async def test_text_handler_sends_specific_error_on_rate_limit(handlers, mock_loop):
    """When CC raises CCRateLimitError, user should see 'Rate limit', not generic error."""
    update = _make_update(text="rate limited request")
    ctx = _make_context()
    mock_loop.handle_message_streaming = AsyncMock(side_effect=CCRateLimitError("429"))

    await handlers["text"](update, ctx)

    reply_text = update.message.reply_text.call_args[0][0]
    assert "rate limit" in reply_text.lower(), (
        f"Expected rate-limit-specific message, got: {reply_text}"
    )


# ── Voice handler tests ──────────────────────────────────────────────────


def _make_voice_update(user_id=123, chat_id=456, message_id=789, file_size=1000):
    """Build a mock Telegram Update with voice attachment."""
    update = _make_update(user_id=user_id, chat_id=chat_id, message_id=message_id)
    voice = MagicMock()
    voice.file_id = "test_file_id"
    voice.file_size = file_size
    update.message.voice = voice
    update.message.audio = None
    update.message.text = None
    return update


def _make_voice_context(transcribed_text="hello from voice"):
    """Build a mock context with get_file + download chain."""
    ctx = _make_context()
    mock_file = MagicMock()
    mock_file.download_as_bytearray = AsyncMock(return_value=bytearray(b"fake-audio"))
    ctx.bot.get_file = AsyncMock(return_value=mock_file)
    return ctx


@pytest.mark.asyncio
async def test_voice_file_too_large_rejected(handlers, mock_loop):
    """Voice files >20MB should be rejected with a user-facing message."""
    update = _make_voice_update(file_size=25 * 1024 * 1024)  # 25MB
    ctx = _make_context()

    await handlers["voice"](update, ctx)

    mock_loop.handle_message_streaming.assert_not_called()
    reply_text = update.message.reply_text.call_args[0][0]
    assert "too large" in reply_text.lower()


@pytest.mark.asyncio
async def test_voice_transcription_failure_replies_error(handlers, mock_loop):
    """When STT returns empty text, reply with transcription failure message."""
    update = _make_voice_update()
    ctx = _make_voice_context()

    with patch("genesis.channels.stt.transcribe", new_callable=AsyncMock, return_value=""):
        await handlers["voice"](update, ctx)

    mock_loop.handle_message_streaming.assert_not_called()
    reply_text = update.message.reply_text.call_args[0][0]
    assert "couldn't transcribe" in reply_text.lower()


@pytest.mark.asyncio
async def test_voice_transcription_success_calls_cc(handlers, mock_loop):
    """Successful transcription should invoke CC with the transcribed text."""
    update = _make_voice_update()
    ctx = _make_voice_context()

    with patch("genesis.channels.stt.transcribe", new_callable=AsyncMock, return_value="hello from voice"):
        await handlers["voice"](update, ctx)

    mock_loop.handle_message_streaming.assert_called_once()
    call_args = mock_loop.handle_message_streaming.call_args
    assert call_args.args[0] == "hello from voice"
    assert call_args.kwargs["message_id"] == 789


@pytest.mark.asyncio
async def test_voice_unauthorized_user_rejected(handlers, mock_loop):
    """Voice from unauthorized user should not be processed."""
    update = _make_voice_update(user_id=999)
    ctx = _make_context()

    await handlers["voice"](update, ctx)

    mock_loop.handle_message_streaming.assert_not_called()


@pytest.mark.asyncio
async def test_voice_dedup_skips_repeated(handlers, mock_loop):
    """Same voice message received twice should be processed only once."""
    update = _make_voice_update(message_id=42)
    ctx = _make_voice_context()

    with patch("genesis.channels.stt.transcribe", new_callable=AsyncMock, return_value="hello"):
        await handlers["voice"](update, ctx)
        await handlers["voice"](update, ctx)

    assert mock_loop.handle_message_streaming.call_count == 1


@pytest.mark.asyncio
async def test_voice_outbound_persist_has_direction(handlers, mock_loop):
    """Voice response should be persisted with direction='outbound'."""
    update = _make_voice_update()
    ctx = _make_voice_context()

    with patch("genesis.channels.stt.transcribe", new_callable=AsyncMock, return_value="hello"), \
         patch("genesis.db.crud.telegram_messages.store", new_callable=AsyncMock) as mock_store:
        await handlers["voice"](update, ctx)

    outbound_calls = [
        c for c in mock_store.call_args_list
        if c.kwargs.get("sender") == "genesis"
    ]
    assert len(outbound_calls) >= 1, "No outbound persist call found"
    assert outbound_calls[0].kwargs.get("direction") == "outbound"


# ── Outreach reply detection ─────────────────────────────────────────────


@pytest.fixture
def handlers_with_waiter(mock_loop, mock_adapter, dedupe):
    """Handlers with a mock reply_waiter injected."""
    waiter = MagicMock()
    waiter.resolve = MagicMock(return_value=True)
    # Scoped standalone resolution defaults to "nothing pending here" so
    # unrelated messages continue to normal CC flow.
    waiter.resolve_scoped_pending = MagicMock(return_value=[])
    # No button-only (host-change) prompt is waiting.
    waiter.is_button_only_message = MagicMock(return_value=False)
    waiter.button_only_pending = MagicMock(return_value=False)
    return make_handlers_v2(
        mock_loop,
        allowed_users={123},
        whisper_model="base",
        adapter=mock_adapter,
        db=mock_loop._db,
        dedupe=dedupe,
        reply_waiter=waiter,
    ), waiter


@pytest.mark.asyncio
async def test_outreach_reply_resolved_skips_cc(handlers_with_waiter, mock_loop):
    """When reply_waiter.resolve() returns True, CC should NOT be invoked."""
    handlers, waiter = handlers_with_waiter
    update = _make_update(text="yes I got it", message_id=200)
    # Set up reply_to_message pointing to outreach delivery
    update.message.reply_to_message = MagicMock()
    update.message.reply_to_message.message_id = 100
    ctx = _make_context()

    await handlers["text"](update, ctx)

    waiter.resolve.assert_called_once_with("100", "yes I got it")
    mock_loop.handle_message_streaming.assert_not_called()


@pytest.mark.asyncio
async def test_outreach_reply_unresolved_continues_to_cc(handlers_with_waiter, mock_loop):
    """When reply_waiter.resolve() returns False, normal CC flow should continue."""
    handlers, waiter = handlers_with_waiter
    waiter.resolve = MagicMock(return_value=False)
    update = _make_update(text="this is a normal reply", message_id=200)
    update.message.reply_to_message = MagicMock()
    update.message.reply_to_message.message_id = 100
    ctx = _make_context()

    await handlers["text"](update, ctx)

    waiter.resolve.assert_called_once()
    mock_loop.handle_message_streaming.assert_called_once()


@pytest.mark.asyncio
async def test_standalone_message_resolves_scoped_waiter(
    handlers_with_waiter, mock_loop,
):
    """A NON-quote-reply message that resolves a chat+topic-scoped waiter is
    consumed (no CC invocation) — the scoped replacement for the disabled
    resolve_any_pending."""
    handlers, waiter = handlers_with_waiter
    waiter.resolve_scoped_pending = MagicMock(return_value=["uuid-abc", "77"])
    update = _make_update(text="ok", message_id=201)
    update.message.reply_to_message = None
    ctx = _make_context()

    await handlers["text"](update, ctx)

    waiter.resolve_scoped_pending.assert_called_once()
    assert waiter.resolve_scoped_pending.call_args.kwargs["thread_key"]
    mock_loop.handle_message_streaming.assert_not_called()


@pytest.mark.asyncio
async def test_standalone_resolution_records_engagement(mock_loop, mock_adapter, dedupe):
    """A standalone reply that resolves a scoped waiter is persisted on the
    outreach record via record_reply — the write-back that makes the reply
    visible to the DB (only quote-replies had it before). Alias keys that
    miss the store fall through to the key that matches."""
    waiter = MagicMock()
    waiter.resolve_scoped_pending = MagicMock(return_value=["uuid-abc", "77"])
    tracker = MagicMock()
    tracker.record_reply = AsyncMock(return_value=True)
    handlers = make_handlers_v2(
        mock_loop,
        allowed_users={123},
        whisper_model="base",
        adapter=mock_adapter,
        db=mock_loop._db,
        dedupe=dedupe,
        reply_waiter=waiter,
        engagement_tracker=tracker,
    )
    update = _make_update(text="sounds good", message_id=202)
    update.message.reply_to_message = None
    ctx = _make_context()

    async def fake_find(db, delivery_id):
        # The UUID alias is unknown to the store; the message_id matches.
        return {"id": "outreach-1"} if delivery_id == "77" else None

    with patch(
        "genesis.db.crud.outreach.find_by_delivery_id", side_effect=fake_find,
    ):
        await handlers["text"](update, ctx)

    tracker.record_reply.assert_awaited_once_with("outreach-1", "sounds good")
    mock_loop.handle_message_streaming.assert_not_called()


@pytest.mark.asyncio
async def test_standalone_writeback_failure_still_consumes(mock_loop, mock_adapter, dedupe):
    """A write-back failure never blocks the already-resolved waiter — the
    message stays consumed (no CC invocation), errors are swallowed."""
    waiter = MagicMock()
    waiter.resolve_scoped_pending = MagicMock(return_value=["77"])
    tracker = MagicMock()
    tracker.record_reply = AsyncMock(side_effect=RuntimeError("db down"))
    handlers = make_handlers_v2(
        mock_loop,
        allowed_users={123},
        whisper_model="base",
        adapter=mock_adapter,
        db=mock_loop._db,
        dedupe=dedupe,
        reply_waiter=waiter,
        engagement_tracker=tracker,
    )
    update = _make_update(text="ok", message_id=203)
    update.message.reply_to_message = None
    ctx = _make_context()

    with patch(
        "genesis.db.crud.outreach.find_by_delivery_id",
        new_callable=AsyncMock, return_value={"id": "outreach-2"},
    ):
        await handlers["text"](update, ctx)

    mock_loop.handle_message_streaming.assert_not_called()


@pytest.mark.asyncio
async def test_no_reply_waiter_processes_normally(handlers, mock_loop):
    """Without reply_waiter, reply-to messages should be processed normally."""
    update = _make_update(text="replying to something", message_id=200)
    update.message.reply_to_message = MagicMock()
    update.message.reply_to_message.message_id = 100
    ctx = _make_context()

    await handlers["text"](update, ctx)

    mock_loop.handle_message_streaming.assert_called_once()


# ── Error path tests ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_connection_error_no_text_sends_generic_message(handlers, mock_loop):
    """ConnectionError without accumulated text should send 'Connection issue' reply."""
    update = _make_update(text="test connection error")
    ctx = _make_context()
    mock_loop.handle_message_streaming = AsyncMock(side_effect=ConnectionError("lost"))

    await handlers["text"](update, ctx)

    reply_text = update.message.reply_text.call_args[0][0]
    assert "connection issue" in reply_text.lower(), (
        f"Expected connection-issue message, got: {reply_text}"
    )


@pytest.mark.asyncio
async def test_cc_error_sends_formatted_error(handlers, mock_loop):
    """CCMCPError should produce 'Tool server error' message."""
    update = _make_update(text="test mcp error")
    ctx = _make_context()
    mock_loop.handle_message_streaming = AsyncMock(
        side_effect=CCMCPError("connection refused", server_name="genesis-memory"),
    )

    await handlers["text"](update, ctx)

    reply_text = update.message.reply_text.call_args[0][0]
    assert "tool server error" in reply_text.lower(), (
        f"Expected tool server error message, got: {reply_text}"
    )


@pytest.mark.asyncio
async def test_cc_quota_exhausted_sends_contingency_message(handlers, mock_loop):
    """CCQuotaExhaustedError should produce 'contingency mode' message."""
    update = _make_update(text="test quota")
    ctx = _make_context()
    mock_loop.handle_message_streaming = AsyncMock(
        side_effect=CCQuotaExhaustedError("quota exceeded"),
    )

    await handlers["text"](update, ctx)

    reply_text = update.message.reply_text.call_args[0][0]
    assert "contingency" in reply_text.lower(), (
        f"Expected contingency-mode message, got: {reply_text}"
    )


# ── /help command ────────────────────────────────────────────────────────


def test_help_command_exists_in_handlers(handlers):
    """/help should be registered as a handler alias for /start."""
    assert "help" in handlers
    assert callable(handlers["help"])
    # Help and start should both be wrappers around cmd_start
    # (they may be different wrapper objects but should behave identically)
    assert handlers["help"].__name__ == "wrapper"
    assert handlers["start"].__name__ == "wrapper"


# ── DraftStreamer interaction ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_text_handler_sends_real_message_even_with_draft(handlers, mock_loop):
    """Real message should always be sent, even when DraftStreamer was active.

    Drafts are ephemeral previews — the final reply_text is the delivery
    mechanism.  This test verifies the "always send real message" invariant.
    """
    update = _make_update(text="test with draft")
    ctx = _make_context()
    mock_loop.handle_message_streaming = AsyncMock(return_value="Genesis response")

    await handlers["text"](update, ctx)

    # reply_text must have been called (real message delivery)
    msg = update.message
    assert msg.reply_text.called, "No reply_text call — real message not delivered"


# ── Photo handler ────────────────────────────────────────────────────────


def _make_photo_update(user_id=123, chat_id=456, message_id=789, file_size=5000, caption=None):
    """Build a mock Telegram Update with a photo attachment."""
    update = _make_update(user_id=user_id, chat_id=chat_id, message_id=message_id)
    photo = MagicMock()
    photo.file_id = "photo_file_id"
    photo.file_size = file_size
    update.message.photo = [MagicMock(), photo]  # Two sizes; last is largest
    update.message.text = None
    update.message.caption = caption
    return update


def _make_media_context():
    """Build a mock context with get_file + download chain for media."""
    ctx = _make_context()
    mock_file = MagicMock()
    mock_file.download_as_bytearray = AsyncMock(return_value=bytearray(b"fake-image-data"))
    ctx.bot.get_file = AsyncMock(return_value=mock_file)
    return ctx


@pytest.mark.asyncio
async def test_photo_downloads_and_processes(handlers, mock_loop):
    """Photo should be downloaded, saved, and sent to CC for analysis."""
    update = _make_photo_update(caption="What's this?")
    ctx = _make_media_context()

    with patch("genesis.channels.telegram._handler_messages._MEDIA_DIR") as mock_dir, \
         patch("genesis.channels.telegram._handler_messages.time") as mock_time:
        mock_dir.mkdir = MagicMock()
        mock_dir.__truediv__ = MagicMock(return_value=MagicMock())
        mock_path = mock_dir.__truediv__.return_value
        mock_path.write_bytes = MagicMock()
        mock_path.name = "photo_789_1000.jpg"
        mock_path.unlink = MagicMock()
        mock_time.time.return_value = 1000

        await handlers["photo"](update, ctx)

    mock_loop.handle_message_streaming.assert_called_once()
    call_args = mock_loop.handle_message_streaming.call_args
    assert "What's this?" in call_args.args[0]
    assert call_args.kwargs["message_id"] == 789
    assert call_args.kwargs["owner_text"] == "What's this?"  # the caption, not the prompt


@pytest.mark.asyncio
async def test_photo_too_large_rejected(handlers, mock_loop):
    """Photos >20MB should be rejected with a user-facing message."""
    update = _make_photo_update(file_size=25 * 1024 * 1024)
    ctx = _make_media_context()

    await handlers["photo"](update, ctx)

    mock_loop.handle_message_streaming.assert_not_called()
    reply_text = update.message.reply_text.call_args[0][0]
    assert "too large" in reply_text.lower()


@pytest.mark.asyncio
async def test_photo_unauthorized_rejected(handlers, mock_loop):
    """Photo from unauthorized user should not be processed."""
    update = _make_photo_update(user_id=999)
    ctx = _make_media_context()

    await handlers["photo"](update, ctx)
    mock_loop.handle_message_streaming.assert_not_called()


@pytest.mark.asyncio
async def test_photo_dedup_skips_repeated(handlers, mock_loop):
    """Same photo message received twice should be processed only once."""
    update = _make_photo_update(message_id=42)
    ctx = _make_media_context()

    with patch("genesis.channels.telegram._handler_messages._MEDIA_DIR") as mock_dir, \
         patch("genesis.channels.telegram._handler_messages.time") as mock_time:
        mock_dir.mkdir = MagicMock()
        mock_dir.__truediv__ = MagicMock(return_value=MagicMock())
        mock_path = mock_dir.__truediv__.return_value
        mock_path.write_bytes = MagicMock()
        mock_path.name = "photo_42_1000.jpg"
        mock_path.unlink = MagicMock()
        mock_time.time.return_value = 1000

        await handlers["photo"](update, ctx)
        await handlers["photo"](update, ctx)

    assert mock_loop.handle_message_streaming.call_count == 1


# ── Document handler ────────────────────────────────────────────────────


def _make_doc_update(
    user_id=123, chat_id=456, message_id=789,
    file_name="report.pdf", mime_type="application/pdf",
    file_size=10000, caption=None,
):
    """Build a mock Telegram Update with a document attachment."""
    update = _make_update(user_id=user_id, chat_id=chat_id, message_id=message_id)
    doc = MagicMock()
    doc.file_id = "doc_file_id"
    doc.file_name = file_name
    doc.mime_type = mime_type
    doc.file_size = file_size
    update.message.document = doc
    update.message.text = None
    update.message.caption = caption
    return update


@pytest.mark.asyncio
async def test_document_downloads_and_processes(handlers, mock_loop):
    """PDF document should be downloaded and sent to CC for analysis."""
    update = _make_doc_update(caption="Summarize this")
    ctx = _make_media_context()

    with patch("genesis.channels.telegram._handler_messages._MEDIA_DIR") as mock_dir, \
         patch("genesis.channels.telegram._handler_messages.time") as mock_time:
        mock_dir.mkdir = MagicMock()
        mock_dir.__truediv__ = MagicMock(return_value=MagicMock())
        mock_path = mock_dir.__truediv__.return_value
        mock_path.write_bytes = MagicMock()
        mock_path.name = "doc_789_1000.pdf"
        mock_path.unlink = MagicMock()
        mock_time.time.return_value = 1000

        await handlers["document"](update, ctx)

    mock_loop.handle_message_streaming.assert_called_once()
    call_args = mock_loop.handle_message_streaming.call_args
    assert "Summarize this" in call_args.args[0]


@pytest.mark.asyncio
async def test_document_unsupported_mime_rejected(handlers, mock_loop):
    """Documents with unsupported MIME types should be rejected with honest message."""
    update = _make_doc_update(mime_type="application/zip", file_name="archive.zip")
    ctx = _make_media_context()

    await handlers["document"](update, ctx)

    mock_loop.handle_message_streaming.assert_not_called()
    reply_text = update.message.reply_text.call_args[0][0]
    assert "pdfs" in reply_text.lower()


@pytest.mark.asyncio
async def test_document_image_mime_accepted(handlers, mock_loop):
    """Documents with image/* MIME types should be accepted."""
    update = _make_doc_update(mime_type="image/png", file_name="screenshot.png")
    ctx = _make_media_context()

    with patch("genesis.channels.telegram._handler_messages._MEDIA_DIR") as mock_dir, \
         patch("genesis.channels.telegram._handler_messages.time") as mock_time:
        mock_dir.mkdir = MagicMock()
        mock_dir.__truediv__ = MagicMock(return_value=MagicMock())
        mock_path = mock_dir.__truediv__.return_value
        mock_path.write_bytes = MagicMock()
        mock_path.name = "doc_789_1000.png"
        mock_path.unlink = MagicMock()
        mock_time.time.return_value = 1000

        await handlers["document"](update, ctx)

    mock_loop.handle_message_streaming.assert_called_once()


@pytest.mark.asyncio
async def test_document_too_large_rejected(handlers, mock_loop):
    """Documents >20MB should be rejected."""
    update = _make_doc_update(file_size=25 * 1024 * 1024)
    ctx = _make_media_context()

    await handlers["document"](update, ctx)

    mock_loop.handle_message_streaming.assert_not_called()
    reply_text = update.message.reply_text.call_args[0][0]
    assert "too large" in reply_text.lower()


@pytest.mark.asyncio
async def test_document_handler_registered(handlers):
    """Document handler should exist in the handler dict."""
    assert "document" in handlers
    assert callable(handlers["document"])


# ── Voice + text co-delivery tests ─────────────────────────────────────


@pytest.fixture
def voice_helper():
    """Mock VoiceDeliveryHelper that succeeds."""
    helper = MagicMock()
    helper.synthesize_and_deliver = AsyncMock(return_value=True)
    helper.available = True
    return helper


@pytest.fixture
def handlers_voice(mock_loop, mock_adapter, dedupe, voice_helper):
    """Handlers with voice_helper injected so want_voice() can return True."""
    return make_handlers_v2(
        mock_loop,
        allowed_users={123},
        whisper_model="base",
        voice_helper=voice_helper,
        adapter=mock_adapter,
        db=mock_loop._db,
        dedupe=dedupe,
    )


@pytest.mark.asyncio
async def test_voice_response_always_includes_text(handlers_voice, mock_loop, voice_helper):
    """Voice input must always send text response, even when voice delivery succeeds."""
    update = _make_voice_update()
    ctx = _make_voice_context()
    mock_loop.handle_message_streaming = AsyncMock(return_value="Genesis response")

    sent_msg = MagicMock()
    sent_msg.message_id = 555
    update.message.reply_text = AsyncMock(return_value=sent_msg)

    with patch("genesis.channels.stt.transcribe", new_callable=AsyncMock, return_value="hello"):
        await handlers_voice["voice"](update, ctx)

    reply_calls = update.message.reply_text.call_args_list
    text_bodies = [str(c) for c in reply_calls]
    joined = " ".join(text_bodies)
    assert "Genesis response" in joined, (
        f"Text response not sent alongside voice. Reply calls: {text_bodies}"
    )
    voice_helper.synthesize_and_deliver.assert_called_once()


@pytest.mark.asyncio
async def test_text_voice_mode_sends_both(handlers_voice, mock_loop, voice_helper):
    """In 'voice' mode, text input should produce BOTH text and voice responses."""
    update = _make_update(text="Hello Genesis")
    ctx = _make_context()
    mock_loop.handle_message_streaming = AsyncMock(return_value="Genesis response")

    sent_msg = MagicMock()
    sent_msg.message_id = 555
    update.message.reply_text = AsyncMock(return_value=sent_msg)

    from genesis.channels.telegram._handler_context import HandlerContext
    with patch.object(HandlerContext, "want_voice", return_value=True):
        await handlers_voice["text"](update, ctx)

    assert update.message.reply_text.called, "Text response not sent in voice mode"
    voice_helper.synthesize_and_deliver.assert_called_once()


@pytest.mark.asyncio
async def test_text_voice_mode_speaks_the_reply_without_the_header(
    handlers_voice, mock_loop, voice_helper
):
    """#5151: the [Model / Effort] header is text-only — TTS reads the reply,
    not the label, so the model name is not spoken and does not count toward
    the speech length cap."""
    from genesis.channels.telegram.transport.streaming import DraftStreamer

    update = _make_update(text="Hello Genesis")
    ctx = _make_context()

    mock_loop.handle_message_streaming = AsyncMock(return_value="Genesis response")

    sent_msg = MagicMock()
    sent_msg.message_id = 555
    update.message.reply_text = AsyncMock(return_value=sent_msg)

    bot = MagicMock()
    bot.send_message_draft = AsyncMock()
    prefixed = DraftStreamer(
        bot=bot, chat_id=456, draft_id=3, prefix="[Opus 5.5 / High]", prefix_effort="High"
    )

    from genesis.channels.telegram._handler_context import HandlerContext

    with (
        patch.object(HandlerContext, "want_voice", return_value=True),
        patch(
            "genesis.channels.telegram._handler_messages._make_streamer",
            new_callable=AsyncMock,
            return_value=prefixed,
        ),
    ):
        await handlers_voice["text"](update, ctx)

    # The text reply carries the header; the spoken one does not.
    joined = " ".join(str(c) for c in update.message.reply_text.call_args_list)
    assert "[Opus 5.5 / High]" in joined, f"Text reply lost its header. Calls: {joined}"
    voice_helper.synthesize_and_deliver.assert_called_once()
    assert voice_helper.synthesize_and_deliver.call_args.args[2] == "Genesis response"


@pytest.mark.asyncio
async def test_voice_response_speaks_the_reply_without_the_header(
    handlers_voice, mock_loop, voice_helper
):
    """#5151: same as the text flow — the spoken reply carries no header."""
    from genesis.channels.telegram.transport.streaming import DraftStreamer

    update = _make_voice_update()
    ctx = _make_voice_context()

    mock_loop.handle_message_streaming = AsyncMock(return_value="Genesis response")

    sent_msg = MagicMock()
    sent_msg.message_id = 555
    update.message.reply_text = AsyncMock(return_value=sent_msg)

    bot = MagicMock()
    bot.send_message_draft = AsyncMock()
    prefixed = DraftStreamer(
        bot=bot, chat_id=456, draft_id=3, prefix="[Opus 5.5 / High]", prefix_effort="High"
    )

    with (
        patch("genesis.channels.stt.transcribe", new_callable=AsyncMock, return_value="hello"),
        patch(
            "genesis.channels.telegram._handler_messages._make_streamer",
            new_callable=AsyncMock,
            return_value=prefixed,
        ),
    ):
        await handlers_voice["voice"](update, ctx)

    voice_helper.synthesize_and_deliver.assert_called_once()
    assert voice_helper.synthesize_and_deliver.call_args.args[2] == "Genesis response"


@pytest.mark.asyncio
async def test_voice_failure_does_not_affect_text(handlers_voice, mock_loop, voice_helper):
    """When TTS fails, text response should already have been delivered."""
    update = _make_voice_update()
    ctx = _make_voice_context()
    mock_loop.handle_message_streaming = AsyncMock(return_value="Genesis response")

    sent_msg = MagicMock()
    sent_msg.message_id = 555
    update.message.reply_text = AsyncMock(return_value=sent_msg)

    voice_helper.synthesize_and_deliver = AsyncMock(side_effect=Exception("TTS failed"))

    with patch("genesis.channels.stt.transcribe", new_callable=AsyncMock, return_value="hello"):
        await handlers_voice["voice"](update, ctx)

    reply_calls = update.message.reply_text.call_args_list
    text_bodies = [str(c) for c in reply_calls]
    joined = " ".join(text_bodies)
    assert "Genesis response" in joined, (
        f"Text response missing after voice failure. Reply calls: {text_bodies}"
    )


@pytest.mark.asyncio
async def test_voice_transcription_prefix_always_present(handlers_voice, mock_loop, voice_helper):
    """Voice input response should always include transcription prefix."""
    update = _make_voice_update()
    ctx = _make_voice_context()
    mock_loop.handle_message_streaming = AsyncMock(return_value="Genesis response")

    sent_msg = MagicMock()
    sent_msg.message_id = 555
    update.message.reply_text = AsyncMock(return_value=sent_msg)

    with patch("genesis.channels.stt.transcribe", new_callable=AsyncMock, return_value="hello from voice"):
        await handlers_voice["voice"](update, ctx)

    reply_calls = update.message.reply_text.call_args_list
    text_bodies = [str(c) for c in reply_calls]
    joined = " ".join(text_bodies)
    assert "hello from voice" in joined, (
        f"Transcription echo missing. Reply calls: {text_bodies}"
    )


# ── Message chunking tests ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_reply_formatted_chunks_long_message():
    """_reply_formatted should split messages exceeding 4096 chars into chunks."""
    from genesis.channels.telegram.handlers_v2 import _reply_formatted

    mock_msg = MagicMock()
    sent = MagicMock()
    sent.message_id = 9999
    mock_msg.reply_text = AsyncMock(return_value=sent)

    # Create a message that exceeds 4096 chars
    long_text = "a" * 5000
    result = await _reply_formatted(mock_msg, long_text)

    # Should have been called at least twice (chunked)
    assert mock_msg.reply_text.call_count >= 2, (
        f"Expected multiple reply_text calls for 5000-char message, got {mock_msg.reply_text.call_count}"
    )
    assert result is sent  # Returns last sent message


@pytest.mark.asyncio
async def test_reply_formatted_no_chunk_short_message():
    """_reply_formatted should send short messages as-is, no chunking."""
    from genesis.channels.telegram.handlers_v2 import _reply_formatted

    mock_msg = MagicMock()
    sent = MagicMock()
    sent.message_id = 1234
    mock_msg.reply_text = AsyncMock(return_value=sent)

    result = await _reply_formatted(mock_msg, "short message")

    assert mock_msg.reply_text.call_count == 1
    assert result is sent


@pytest.mark.asyncio
async def test_reply_formatted_chunk_preserves_code_blocks():
    """Chunking should not break code blocks across messages."""
    from genesis.channels.telegram.handlers_v2 import _reply_formatted

    mock_msg = MagicMock()
    sent = MagicMock()
    mock_msg.reply_text = AsyncMock(return_value=sent)

    # 4000 chars of text + a code block that pushes over 4096
    long_text = "A" * 4000 + "\n```python\nprint('hello')\n```\n" + "B" * 100
    await _reply_formatted(mock_msg, long_text)

    # Should have chunked — each chunk with balanced fences
    assert mock_msg.reply_text.call_count >= 2


# ── Voice transcription decoupling tests ────────────────────────────────


@pytest.mark.asyncio
async def test_voice_transcription_sent_separately(handlers_voice, mock_loop, voice_helper):
    """Voice transcription should be a separate message, not a prefix on the response."""
    update = _make_voice_update()
    ctx = _make_voice_context()
    mock_loop.handle_message_streaming = AsyncMock(return_value="Genesis response")

    sent_msg = MagicMock()
    sent_msg.message_id = 555
    update.message.reply_text = AsyncMock(return_value=sent_msg)

    with patch("genesis.channels.stt.transcribe", new_callable=AsyncMock, return_value="hello from voice"):
        await handlers_voice["voice"](update, ctx)

    # Check that no single reply_text call contains BOTH the transcription and response
    for call in update.message.reply_text.call_args_list:
        text_arg = str(call)
        has_transcription = "hello from voice" in text_arg
        has_response = "Genesis response" in text_arg
        assert not (has_transcription and has_response), (
            f"Transcription and response should be separate messages, got combined: {text_arg}"
        )


# ── BadRequest error formatting test ────────────────────────────────────


def test_format_error_bad_request():
    """BadRequest errors should show the specific Telegram error message."""
    from telegram.error import BadRequest

    from genesis.channels.telegram.handlers_v2 import _format_error

    err = BadRequest("Message is too long")
    result = _format_error(err)
    assert "Message is too long" in result
    assert "Telegram error" in result


# ── Callback query handler tests ──────────────────────────────────────


def _make_callback_update(
    user_id=123, callback_data="cli_approve:req-1", message_text="Approval request"
):
    """Build a mock Telegram Update for callback query testing."""
    update = MagicMock()
    update.effective_user = MagicMock()
    update.effective_user.id = user_id
    update.message = None
    update.effective_message = None

    query = AsyncMock()
    query.data = callback_data
    query.answer = AsyncMock()
    query.edit_message_text = AsyncMock()
    query.message = MagicMock()
    query.message.text = message_text
    query.message.text_html = f"<b>{message_text}</b>"

    update.callback_query = query
    return update


@pytest.fixture
def handlers_with_gate(mock_loop, mock_adapter, dedupe):
    gate = AsyncMock()
    gate.resolve_request = AsyncMock(return_value=True)
    gate.approve_all_pending = AsyncMock(return_value=2)
    return make_handlers_v2(
        mock_loop,
        allowed_users={123},
        whisper_model="base",
        adapter=mock_adapter,
        db=mock_loop._db,
        dedupe=dedupe,
        autonomous_cli_gate=gate,
    ), gate


@pytest.mark.asyncio
async def test_callback_cli_approve_resolves(handlers_with_gate):
    """Single cli_approve callback should resolve the request."""
    handlers, gate = handlers_with_gate
    update = _make_callback_update(callback_data="cli_approve:req-abc")
    ctx = _make_context()

    await handlers["callback_query"](update, ctx)

    gate.resolve_request.assert_called_once_with(
        "req-abc", decision="approved", resolved_by="telegram:button:123",
    )
    update.callback_query.answer.assert_called_once()


@pytest.mark.asyncio
async def test_callback_cli_approve_all_batch(handlers_with_gate):
    """Batch cli_approve_all should resolve triggering request + all pending."""
    handlers, gate = handlers_with_gate
    update = _make_callback_update(callback_data="cli_approve_all:req-xyz")
    ctx = _make_context()

    await handlers["callback_query"](update, ctx)

    gate.resolve_request.assert_called_once_with(
        "req-xyz", decision="approved", resolved_by="telegram:batch:123",
    )
    gate.approve_all_pending.assert_called_once_with(
        resolved_by="telegram:batch:123",
    )


@pytest.mark.asyncio
async def test_callback_stale_query_still_resolves(handlers_with_gate):
    """Stale callback (query.answer fails) should still resolve the approval."""
    handlers, gate = handlers_with_gate
    update = _make_callback_update(callback_data="cli_approve:req-stale")
    update.callback_query.answer = AsyncMock(
        side_effect=Exception("Query is too old"),
    )
    ctx = _make_context()

    await handlers["callback_query"](update, ctx)

    gate.resolve_request.assert_called_once_with(
        "req-stale", decision="approved", resolved_by="telegram:button:123",
    )


@pytest.mark.asyncio
async def test_callback_already_resolved_shows_status(handlers_with_gate):
    """Already-resolved request should show current status, not error."""
    handlers, gate = handlers_with_gate
    gate.resolve_request = AsyncMock(return_value=False)
    # _resolution_label looks up the gate's approval_manager
    gate.approval_manager = AsyncMock()
    gate.approval_manager.get_by_id = AsyncMock(
        return_value={"status": "expired"},
    )
    update = _make_callback_update(callback_data="cli_approve:req-old")
    ctx = _make_context()

    await handlers["callback_query"](update, ctx)

    # Should have tried to edit message with status
    update.callback_query.edit_message_text.assert_called_once()
    call_kwargs = update.callback_query.edit_message_text.call_args
    assert "Expired" in call_kwargs.kwargs.get("text", call_kwargs.args[0] if call_kwargs.args else "")


@pytest.mark.asyncio
async def test_callback_unauthorized_rejected():
    """Unauthorized user should get rejected with no approval resolution."""
    handlers = make_handlers_v2(
        AsyncMock(spec=["handle_message_streaming", "_db"]),
        allowed_users={123},
        whisper_model="base",
    )
    update = _make_callback_update(user_id=999)  # Not in allowed_users
    ctx = _make_context()

    await handlers["callback_query"](update, ctx)

    # Handler should reject unauthorized user and attempt to notify them
    update.callback_query.answer.assert_called_once_with(
        "Not authorized", show_alert=True,
    )


@pytest.mark.asyncio
async def test_callback_unknown_action_ignored(handlers_with_gate):
    """Unknown callback action should be silently ignored."""
    handlers, gate = handlers_with_gate
    update = _make_callback_update(callback_data="unknown:some-key")
    ctx = _make_context()

    await handlers["callback_query"](update, ctx)

    gate.resolve_request.assert_not_called()
    gate.approve_all_pending.assert_not_called()


# ── Truncation notice must not replace a streamed answer ─────────────────


@pytest.mark.asyncio
async def test_truncation_notice_does_not_discard_the_streamed_answer(
    handlers, mock_loop, monkeypatch
):
    """A truncated turn returns the notice as an ORDINARY response, so it
    takes the normal delivery branch and never reaches the accumulated-text
    rescues in the exception handlers.

    `disable()` has just torn down the ephemeral draft by then, so
    `streamer.accumulated_text` is the only durable copy of what the user was
    reading — and sending the notice alone replaces a completed answer with
    "Genesis lost this answer" (Codex P1, PR #1625).
    """
    from genesis.cc.conversation import _TRUNCATION_NOTICE

    streamed_answer = "Here is the complete answer the user was reading."

    fake_streamer = MagicMock()
    fake_streamer.accumulated_text = streamed_answer
    fake_streamer._prefix = ""
    fake_streamer.owed_header = ""
    fake_streamer.disable = MagicMock()
    fake_streamer.flush = AsyncMock()

    monkeypatch.setattr(
        "genesis.channels.telegram._handler_messages._make_streamer",
        AsyncMock(return_value=fake_streamer),
    )
    mock_loop.handle_message_streaming = AsyncMock(return_value=_TRUNCATION_NOTICE)

    update = _make_update(text="a question whose answer got truncated")
    ctx = _make_context()
    await handlers["text"](update, ctx)

    sent = "\n".join(
        str(c[0][0]) for c in update.message.reply_text.call_args_list if c[0]
    )
    assert streamed_answer in sent, (
        "the streamed answer was discarded and replaced by the truncation "
        f"notice — the user lost a completed answer. Sent: {sent!r}"
    )
    assert "lost this answer" in sent, (
        "the truncation warning was dropped; the turn really did end early "
        "and the user must be told"
    )


@pytest.mark.asyncio
async def test_an_ordinary_response_is_not_concatenated_with_the_draft(
    handlers, mock_loop, monkeypatch
):
    """CONTROL. In every non-truncated case the returned response IS the
    authoritative final text and the accumulated draft is a prefix of it, so
    a rescue that fired unconditionally would deliver the answer twice."""
    fake_streamer = MagicMock()
    fake_streamer.accumulated_text = "Partial ans"
    fake_streamer._prefix = ""
    fake_streamer.owed_header = ""
    fake_streamer.disable = MagicMock()
    fake_streamer.flush = AsyncMock()

    monkeypatch.setattr(
        "genesis.channels.telegram._handler_messages._make_streamer",
        AsyncMock(return_value=fake_streamer),
    )
    mock_loop.handle_message_streaming = AsyncMock(return_value="Partial answer, completed.")

    update = _make_update(text="an ordinary question")
    ctx = _make_context()
    await handlers["text"](update, ctx)

    sent = "\n".join(
        str(c[0][0]) for c in update.message.reply_text.call_args_list if c[0]
    )
    assert sent.count("Partial ans") == 1, (
        f"the draft was concatenated onto the final answer, duplicating it: {sent!r}"
    )


@pytest.mark.asyncio
async def test_a_rescued_answer_carries_the_header_it_still_owes(
    handlers, mock_loop, monkeypatch
):
    """#5144: the session is told not to write a header, so a fresh-session
    answer rescued after a connection error gets the relay's header, once."""
    from genesis.channels.telegram.transport.streaming import DraftStreamer

    streamer = DraftStreamer(bot=None, chat_id=456, draft_id=1, prefix="[Opus 5.5 / High]")
    streamer.disable()
    streamer._text = "Half of the answer the user was reading."
    monkeypatch.setattr(
        "genesis.channels.telegram._handler_messages._make_streamer",
        AsyncMock(return_value=streamer),
    )
    mock_loop.handle_message_streaming = AsyncMock(side_effect=ConnectionError("lost"))

    update = _make_update(text="a question whose connection dropped")
    await handlers["text"](update, _make_context())

    sent = [str(c[0][0]) for c in update.message.reply_text.call_args_list if c[0]]
    assert sent and sent[-1].startswith(
        "[Opus 5.5 / High]\nHalf of the answer"
    ), sent
    assert streamer.owed_header == ""


# ── Learned-rules capture: only the owner's own messages carry an id ──────


@pytest.mark.asyncio
async def test_another_allowed_user_or_a_forward_carries_no_message_id(
    mock_loop, mock_adapter, dedupe
):
    handlers = make_handlers_v2(
        mock_loop,
        allowed_users={123, 321},
        whisper_model="base",
        adapter=mock_adapter,
        db=mock_loop._db,
        dedupe=dedupe,
        owner_id=123,
    )
    forwarded = _make_update(message_id=790)
    forwarded.message.forward_origin = MagicMock()  # forwarded text is not the owner's
    for update in (_make_update(user_id=321), forwarded):
        mock_loop.handle_message_streaming.reset_mock()
        await handlers["text"](update, _make_context())
        mock_loop.handle_message_streaming.assert_called_once()
        assert mock_loop.handle_message_streaming.call_args.kwargs["message_id"] is None


@pytest.mark.asyncio
async def test_a_forwarded_photo_caption_carries_no_message_id(handlers, mock_loop):
    update = _make_photo_update(caption="Never do this")
    update.message.forward_origin = MagicMock()
    with patch("genesis.channels.telegram._handler_messages._MEDIA_DIR") as mock_dir:
        mock_dir.__truediv__ = MagicMock(return_value=MagicMock())
        await handlers["photo"](update, _make_media_context())
    assert mock_loop.handle_message_streaming.call_args.kwargs["message_id"] is None


def test_the_reply_target_is_read_from_the_update_for_this_bot_only():
    from types import SimpleNamespace

    from genesis.channels.telegram._handler_context import TRANSCRIPT_ECHO, HandlerContext

    bot = SimpleNamespace(id=1, is_bot=True)

    def msg(sender, text=None, caption=None):
        target = SimpleNamespace(from_user=sender, text=text, caption=caption)
        return SimpleNamespace(reply_to_message=target, get_bot=lambda: bot)

    read = HandlerContext.reply_target_text
    assert read(msg(bot, text="Chunk two of the answer")) == "Chunk two of the answer"
    assert read(msg(bot, caption="A photo Genesis sent")) == "A photo Genesis sent"
    assert read(msg(SimpleNamespace(id=2, is_bot=True), text="another bot")) is None
    assert read(msg(SimpleNamespace(id=123, is_bot=False), text="the owner")) is None
    assert read(SimpleNamespace(reply_to_message=None, get_bot=lambda: bot)) is None
    # the voice transcript echo is the owner's words, not Genesis text
    assert read(msg(bot, text=f"{TRANSCRIPT_ECHO}always ask first")) is None
    assert read(msg(bot)) is None  # a bot-made topic root: no text, no caption

    def broken():
        raise RuntimeError("no bot attached")

    no_bot = msg(bot, text="x")
    no_bot.get_bot = broken
    assert read(no_bot) is None  # the stored row is used instead


def test_telegram_quote_and_code_blocks_become_pasted_markdown():
    from telegram import MessageEntity

    from genesis.channels.telegram._handler_context import quoted_as_markdown
    from genesis.learning.corrections import _own_lines

    emoji = chr(0x1F600)  # two UTF-16 units, as Telegram counts offsets
    quote = "Always run tests before committing"
    text = f"{emoji} see this\n{quote}\nNo, never squash."
    start = 2 + len(" see this\n")
    marked = quoted_as_markdown(text, (MessageEntity(MessageEntity.BLOCKQUOTE, start, len(quote)),))
    assert f"> {quote}" in marked
    own = _own_lines(marked)
    assert quote not in own and "No, never squash." in own and "see this" in own

    code = "x ```y``` z"
    pre = MessageEntity(MessageEntity.PRE, 0, len(code))
    inline = MessageEntity(MessageEntity.CODE, len(code) + 1, 2)
    marked = quoted_as_markdown(f"{code} ls", (pre, inline))
    assert "````" in marked and code not in _own_lines(marked)
    assert _own_lines(marked).strip() == "ls"  # inline code stays owner text
    assert quoted_as_markdown("plain", ()) == "plain"


def test_capture_text_reads_the_caption_and_its_entities():
    from types import SimpleNamespace

    from telegram import MessageEntity

    from genesis.channels.telegram._handler_context import HandlerContext

    quoted = MessageEntity(MessageEntity.EXPANDABLE_BLOCKQUOTE, 0, 6)
    msg = SimpleNamespace(text=None, entities=(), caption="quoted bit", caption_entities=(quoted,))
    assert HandlerContext.capture_text(msg, caption=True).strip().startswith("> quoted")
    assert HandlerContext.capture_text(SimpleNamespace(text=None, entities=None)) == ""


def test_a_span_nested_at_the_start_of_a_quote_keeps_the_whole_quote():
    from telegram import MessageEntity

    from genesis.channels.telegram._handler_context import quoted_as_markdown
    from genesis.learning.corrections import _own_lines

    text = "AAAA\nBBBB CCCC\nmine"
    entities = (
        MessageEntity(MessageEntity.PRE, 0, 4),  # nested at the quote start
        MessageEntity(MessageEntity.BLOCKQUOTE, 0, 14),
    )
    own = _own_lines(quoted_as_markdown(text, entities))
    assert "BBBB" not in own and "AAAA" not in own and "mine" in own
