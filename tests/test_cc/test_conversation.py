"""Tests for ConversationLoop."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from genesis.cc.conversation import ConversationLoop
from genesis.cc.exceptions import CCProcessError, CCSessionError, CCTimeoutError
from genesis.cc.invoker import CCInvoker
from genesis.cc.system_prompt import SystemPromptAssembler
from genesis.cc.types import (
    CCModel,
    CCOutput,
    ChannelType,
    EffortLevel,
)
from genesis.db.crud import cc_sessions


def _make_output(text="Hello from Genesis", session_id="cc-sess-1", **kwargs):
    defaults = dict(
        session_id=session_id,
        text=text,
        model_used="sonnet",
        cost_usd=0.01,
        input_tokens=10,
        output_tokens=5,
        duration_ms=100,
        exit_code=0,
        is_error=False,
    )
    defaults.update(kwargs)
    return CCOutput(**defaults)


@pytest.fixture
def mock_invoker():
    inv = AsyncMock(spec=CCInvoker)
    inv.run = AsyncMock(return_value=_make_output())
    return inv


@pytest.fixture
def assembler(tmp_path):
    (tmp_path / "SOUL.md").write_text("You are Genesis.")
    (tmp_path / "CONVERSATION.md").write_text("Be concise.")
    return SystemPromptAssembler(identity_dir=tmp_path)


@pytest.fixture
async def loop(db, mock_invoker, assembler):
    return ConversationLoop(
        db=db,
        invoker=mock_invoker,
        assembler=assembler,
        day_boundary_hour=0,
    )


@pytest.mark.asyncio
async def test_first_message_creates_session(loop, mock_invoker):
    result = await loop.handle_message("hello", user_id="u1", channel=ChannelType.TERMINAL)
    assert result == "Hello from Genesis"
    call_args = mock_invoker.run.call_args[0][0]
    assert call_args.system_prompt is not None
    assert "You are Genesis." in call_args.system_prompt
    assert call_args.resume_session_id is None


@pytest.mark.asyncio
async def test_second_message_resumes(loop, mock_invoker, db):
    await loop.handle_message("hello", user_id="u1", channel=ChannelType.TERMINAL)
    mock_invoker.run.return_value = _make_output(text="Second reply", session_id="cc-sess-1")
    result = await loop.handle_message("follow up", user_id="u1", channel=ChannelType.TERMINAL)
    assert result == "Second reply"
    call_args = mock_invoker.run.call_args[0][0]
    assert call_args.resume_session_id == "cc-sess-1"
    assert call_args.system_prompt is None


@pytest.mark.asyncio
async def test_cc_session_id_stored(loop, mock_invoker, db):
    await loop.handle_message("hello", user_id="u1", channel=ChannelType.TERMINAL)
    # Verify cc_session_id was stored
    rows = await cc_sessions.query_active(db)
    assert len(rows) == 1
    assert rows[0]["cc_session_id"] == "cc-sess-1"


@pytest.mark.asyncio
async def test_model_override(loop, mock_invoker):
    await loop.handle_message("/model opus hello", user_id="u1", channel=ChannelType.TERMINAL)
    call_args = mock_invoker.run.call_args[0][0]
    assert call_args.model == CCModel.OPUS


@pytest.mark.asyncio
async def test_model_switch_takes_the_channels_per_model_effort(loop, mock_invoker, monkeypatch):
    """`/model opus` with no effort takes the channel's opus default (#4854); an
    explicit effort still wins, and the stored row keeps what was chosen."""
    from genesis.channels import config as channel_config
    from genesis.db.crud import cc_sessions

    monkeypatch.setattr(
        channel_config,
        "_load_yaml_merged",
        lambda name: {"telegram": {"default_effort_by_model": {"opus": "low"}}},
    )
    await loop.handle_message("/model opus hello", user_id="tg-9", channel=ChannelType.TELEGRAM)
    assert mock_invoker.run.call_args[0][0].effort == EffortLevel.LOW
    row = await cc_sessions.get_active_foreground(
        loop._db, user_id="tg-9", channel=str(ChannelType.TELEGRAM), thread_id=None
    )
    assert (row["model"], row["effort"]) == ("opus", "low")

    await loop.handle_message(
        "/model opus /effort max hi", user_id="tg-9", channel=ChannelType.TELEGRAM
    )
    assert mock_invoker.run.call_args[0][0].effort == EffortLevel.MAX


@pytest.mark.asyncio
async def test_an_explicit_effort_equal_to_the_stored_one_survives_a_switch(
    loop, mock_invoker, monkeypatch
):
    """Stored sonnet/high, then `/model opus /effort high`: the explicit high is kept,
    not replaced by the opus default (the chokepoint must be handed the effort)."""
    from genesis.channels import config as channel_config
    from genesis.db.crud import cc_sessions

    monkeypatch.setattr(
        channel_config,
        "_load_yaml_merged",
        lambda name: {"telegram": {"default_effort_by_model": {"opus": "low"}}},
    )
    await loop.handle_message(
        "/model sonnet /effort high hi", user_id="tg-8", channel=ChannelType.TELEGRAM
    )
    await loop.handle_message(
        "/model opus /effort high hi", user_id="tg-8", channel=ChannelType.TELEGRAM
    )
    assert mock_invoker.run.call_args[0][0].effort == EffortLevel.HIGH
    row = await cc_sessions.get_active_foreground(
        loop._db, user_id="tg-8", channel=str(ChannelType.TELEGRAM), thread_id=None
    )
    assert (row["model"], row["effort"]) == ("opus", "high")


@pytest.mark.asyncio
async def test_restating_the_current_model_keeps_a_chosen_effort(loop, mock_invoker, monkeypatch):
    from genesis.channels import config as channel_config

    monkeypatch.setattr(
        channel_config,
        "_load_yaml_merged",
        lambda name: {"telegram": {"default_effort_by_model": {"opus": "low"}}},
    )
    await loop.handle_message(
        "/model opus /effort max hi", user_id="tg-7", channel=ChannelType.TELEGRAM
    )
    await loop.handle_message("/model opus hi", user_id="tg-7", channel=ChannelType.TELEGRAM)
    assert mock_invoker.run.call_args[0][0].effort == EffortLevel.MAX


@pytest.mark.asyncio
async def test_effort_override(loop, mock_invoker):
    await loop.handle_message("/effort high hello", user_id="u1", channel=ChannelType.TERMINAL)
    call_args = mock_invoker.run.call_args[0][0]
    assert call_args.effort == EffortLevel.HIGH


@pytest.mark.asyncio
async def test_morning_reset(loop, mock_invoker, db):
    # Create a session from yesterday
    yesterday = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    await cc_sessions.create(
        db,
        id="old-sess",
        session_type="foreground",
        model="sonnet",
        effort="medium",
        status="active",
        user_id="u1",
        channel="terminal",
        started_at=yesterday,
        last_activity_at=yesterday,
        source_tag="foreground",
    )
    await cc_sessions.update_cc_session_id(db, "old-sess", cc_session_id="cc-old")

    result = await loop.handle_message("good morning", user_id="u1", channel=ChannelType.TERMINAL)
    assert result == "Hello from Genesis"
    # Old session should be completed
    old = await cc_sessions.get_by_id(db, "old-sess")
    assert old["status"] == "completed"
    # New invocation should NOT resume old session
    call_args = mock_invoker.run.call_args[0][0]
    assert call_args.resume_session_id is None
    assert call_args.system_prompt is not None


@pytest.mark.asyncio
async def test_cc_error_returns_message(loop, mock_invoker):
    mock_invoker.run.side_effect = CCProcessError("CC failed")
    result = await loop.handle_message("hello", user_id="u1", channel=ChannelType.TERMINAL)
    assert "[Genesis error:" in result


@pytest.mark.asyncio
async def test_cc_timeout_returns_friendly_message(loop, mock_invoker):
    mock_invoker.run.side_effect = CCTimeoutError("Timeout after 300s")
    result = await loop.handle_message("hello", user_id="u1", channel=ChannelType.TERMINAL)
    assert "timed out" in result.lower()


@pytest.mark.asyncio
async def test_empty_response(loop, mock_invoker):
    mock_invoker.run.return_value = _make_output(text="")
    result = await loop.handle_message("hello", user_id="u1", channel=ChannelType.TERMINAL)
    assert result == ""


@pytest.mark.asyncio
async def test_cleaned_text_used_as_prompt(loop, mock_invoker):
    await loop.handle_message("/model opus What is 2+2?", user_id="u1", channel=ChannelType.TERMINAL)
    call_args = mock_invoker.run.call_args[0][0]
    assert call_args.prompt == "What is 2+2?"
    assert call_args.model == CCModel.OPUS


@pytest.mark.asyncio
async def test_model_persists_across_messages(loop, mock_invoker):
    """Model set on first message should persist to second message without override."""
    await loop.handle_message("/model opus hello", user_id="u1", channel=ChannelType.TERMINAL)
    first_call = mock_invoker.run.call_args[0][0]
    assert first_call.model == CCModel.OPUS

    mock_invoker.run.return_value = _make_output(text="Second reply")
    await loop.handle_message("follow up", user_id="u1", channel=ChannelType.TERMINAL)
    second_call = mock_invoker.run.call_args[0][0]
    assert second_call.model == CCModel.OPUS


@pytest.mark.asyncio
async def test_triage_pipeline_fires_on_response(db, mock_invoker, assembler):
    """When triage_pipeline is provided, it's called after successful response."""
    import asyncio

    triage_mock = AsyncMock()
    loop_with_triage = ConversationLoop(
        db=db,
        invoker=mock_invoker,
        assembler=assembler,
        day_boundary_hour=0,
        triage_pipeline=triage_mock,
    )
    await loop_with_triage.handle_message("hello", user_id="u1", channel=ChannelType.TERMINAL)

    # Triage fires via asyncio.create_task — give it a tick to run
    await asyncio.sleep(0.05)

    triage_mock.assert_awaited_once()
    args = triage_mock.call_args[0]
    assert args[1] == "hello"  # user_text
    assert args[2] == "terminal"  # channel


@pytest.fixture
def chat_capture(monkeypatch):
    """The runtime services capture uses, and a spy where the background task starts."""
    from unittest.mock import MagicMock

    from genesis.learning import corrections
    from genesis.runtime import GenesisRuntime

    rt = SimpleNamespace(router=object(), memory_store=object(), idle_detector=None)
    monkeypatch.setattr(GenesisRuntime, "peek", classmethod(lambda cls: rt))
    spy = MagicMock()
    monkeypatch.setattr(corrections, "spawn_chat_capture", spy)
    return rt, spy


@pytest.mark.asyncio
async def test_an_owner_chat_message_is_captured_with_the_owners_words(
    db, mock_invoker, assembler, chat_capture
):
    """A quote-reply hands capture the OWNER's words (never the composite), keyed
    by chat, thread and message; the triage call is unchanged."""
    rt, spy = chat_capture
    mock_invoker.run_streaming = AsyncMock(return_value=_make_output())
    loop = ConversationLoop(db=db, invoker=mock_invoker, assembler=assembler, day_boundary_hour=0)
    composite = "[User replied to this message:]\nquoted\n\n[User's reply:]\nstop that"
    await loop.handle_message_streaming(
        composite, user_id="tg-1", channel=ChannelType.TELEGRAM, chat_id="42",
        thread_id="7", intent_text="stop that", message_id=99,
    )
    conn, router, memory, turn = spy.call_args.args
    assert (conn, router, memory) == (db, rt.router, rt.memory_store)
    assert (turn.chat_id, turn.thread_id, turn.message_id, turn.text) == (42, 7, 99, "stop that")
    session = await cc_sessions.get_active_foreground(
        db, user_id="tg-1", channel="telegram", thread_id="7"
    )
    assert turn.session_id == session["id"]


@pytest.mark.asyncio
async def test_a_chat_turn_starts_before_its_reply_exists(db, mock_invoker, assembler, chat_capture):
    """The quote check reads Genesis messages stored before the turn began, so the
    turn must be handed to capture before the model runs (and its reply is sent)."""
    from datetime import UTC, datetime

    _, spy = chat_capture
    called_at = []

    async def _stream(inv, on_event=None):
        called_at.append(datetime.now(UTC).isoformat(timespec="microseconds"))
        return _make_output()

    mock_invoker.run_streaming = AsyncMock(side_effect=_stream)
    loop = ConversationLoop(db=db, invoker=mock_invoker, assembler=assembler, day_boundary_hour=0)
    await loop.handle_message_streaming(
        "never do that", user_id="tg-1", channel=ChannelType.TELEGRAM, chat_id="42",
        message_id=5,
    )
    assert spy.call_args.args[3].started <= called_at[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [CCTimeoutError("slow"), CCProcessError("boom")])
async def test_a_turn_whose_call_fails_is_still_captured(
    db, mock_invoker, assembler, chat_capture, error
):
    _, spy = chat_capture
    mock_invoker.run_streaming = AsyncMock(side_effect=error)
    loop = ConversationLoop(db=db, invoker=mock_invoker, assembler=assembler, day_boundary_hour=0)
    await loop.handle_message_streaming(
        "never do that", user_id="tg-1", channel=ChannelType.TELEGRAM, chat_id="42",
        message_id=5,
    )
    assert spy.call_args.args[3].message_id == 5


@pytest.mark.asyncio
async def test_a_terminal_turn_is_keyed_by_session_and_clock(
    db, mock_invoker, assembler, chat_capture
):
    _, spy = chat_capture
    mock_invoker.run_streaming = AsyncMock(return_value=_make_output())
    loop = ConversationLoop(db=db, invoker=mock_invoker, assembler=assembler, day_boundary_hour=0)
    for reply in ("First reply", "Second reply", "Third reply"):
        mock_invoker.run_streaming.return_value = _make_output(text=reply)
        await loop.handle_message_streaming("stop that", user_id="u1", channel=ChannelType.TERMINAL)
    # The first turn has no kept reply to check quotes against, so it is skipped.
    second, third = (c.args[3] for c in spy.call_args_list)
    assert second.chat_id is None and second.text == "stop that"
    assert second.earlier == ("First reply",)
    assert second.session_id == third.session_id and second.message_id < third.message_id
    assert third.earlier == ("First reply", "Second reply")  # the replies before it


@pytest.mark.asyncio
async def test_a_terminal_turn_with_no_kept_reply_is_not_captured(
    db, mock_invoker, assembler, chat_capture, caplog
):
    """After a restart or reset the loop holds no reply for the session: no quote
    check (spec S2) is possible, so the turn is skipped rather than risked."""
    _, spy = chat_capture
    mock_invoker.run_streaming = AsyncMock(return_value=_make_output())
    loop = ConversationLoop(db=db, invoker=mock_invoker, assembler=assembler, day_boundary_hour=0)
    with caplog.at_level("INFO", logger="genesis.cc.conversation"):
        await loop.handle_message_streaming("stop that", user_id="u1", channel=ChannelType.TERMINAL)
    spy.assert_not_called()
    assert "no earlier reply kept" in caplog.text


@pytest.mark.asyncio
async def test_a_failed_terminal_turn_keeps_the_text_it_showed(
    db, mock_invoker, assembler, chat_capture
):
    """A replay-unsafe failure after text was streamed returns only a notice; the
    shown text is still kept, so the next turn's quote check covers it."""
    from genesis.cc.exceptions import CCStreamTruncatedError
    from genesis.cc.types import StreamEvent

    _, spy = chat_capture
    calls = 0

    async def _stream(inv, on_event=None):
        nonlocal calls
        calls += 1
        if calls == 2:
            await on_event(StreamEvent(event_type="text", text="Shown before "))
            await on_event(StreamEvent(event_type="text", text="the failure."))
            raise CCStreamTruncatedError("line over the limit")
        return _make_output(text=f"Reply {calls}")

    mock_invoker.run_streaming = AsyncMock(side_effect=_stream)
    loop = ConversationLoop(db=db, invoker=mock_invoker, assembler=assembler, day_boundary_hour=0)
    for _ in range(2):
        await loop.handle_message_streaming("stop that", user_id="u1", channel=ChannelType.TERMINAL)
    notice = list(loop._replies.values())[0][-1]
    assert "Shown before the failure." not in notice  # the turn returned a notice
    await loop.handle_message_streaming("stop that", user_id="u1", channel=ChannelType.TERMINAL)
    earlier = spy.call_args.args[3].earlier
    assert earlier[:2] == ("Reply 1", "Shown before the failure.")
    assert earlier[-1] == notice


@pytest.mark.asyncio
async def test_a_turn_with_text_before_a_tool_is_kept_once(
    db, mock_invoker, assembler, chat_capture
):
    """The reply is only the last message; the turn showed more, kept as one entry."""
    from genesis.cc.types import StreamEvent

    _, spy = chat_capture

    async def _stream(inv, on_event=None):
        await on_event(StreamEvent(event_type="text", text="Let me check. "))
        await on_event(StreamEvent(event_type="text", text="Done."))
        return _make_output(text="Done.")

    mock_invoker.run_streaming = AsyncMock(side_effect=_stream)
    loop = ConversationLoop(db=db, invoker=mock_invoker, assembler=assembler, day_boundary_hour=0)
    for _ in range(2):
        await loop.handle_message_streaming("stop that", user_id="u1", channel=ChannelType.TERMINAL)
    assert spy.call_args.args[3].earlier == ("Let me check. Done.",)


@pytest.mark.asyncio
async def test_a_stale_resume_moves_the_kept_replies_to_the_new_session(
    db, mock_invoker, assembler, chat_capture
):
    _, spy = chat_capture
    await _setup_session_with_cc_sid(db)
    calls = 0

    async def _stream(inv, on_event=None):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise CCSessionError("session expired")
        return _make_output(text=f"Reply {calls}", session_id=f"cc-new-{calls}")

    mock_invoker.run_streaming = AsyncMock(side_effect=_stream)
    loop = ConversationLoop(db=db, invoker=mock_invoker, assembler=assembler, day_boundary_hour=0)
    loop._remember_reply("resume-sess", "Earlier reply")
    await loop.handle_message_streaming("stop that", user_id="u1", channel=ChannelType.TERMINAL)
    await loop.handle_message_streaming("stop that", user_id="u1", channel=ChannelType.TERMINAL)
    after = spy.call_args.args[3]
    assert after.session_id != "resume-sess"
    assert after.earlier == ("Earlier reply", "Reply 2")  # from before and during the recovery
    assert "resume-sess" not in loop._replies


@pytest.mark.asyncio
async def test_no_capture_without_a_running_runtime(
    db, mock_invoker, assembler, chat_capture, monkeypatch
):
    """peek(), never instance(): capture does not build a blank runtime."""
    from genesis.runtime import GenesisRuntime

    _, spy = chat_capture
    monkeypatch.setattr(GenesisRuntime, "peek", classmethod(lambda cls: None))
    mock_invoker.run_streaming = AsyncMock(return_value=_make_output())
    loop = ConversationLoop(db=db, invoker=mock_invoker, assembler=assembler, day_boundary_hour=0)
    for _ in range(2):  # the second turn has a kept reply; only the runtime is missing
        await loop.handle_message_streaming("stop that", user_id="u1", channel=ChannelType.TERMINAL)
    spy.assert_not_called()


def test_reply_memory_is_bounded(loop, monkeypatch):
    from genesis.cc import conversation

    monkeypatch.setattr(conversation, "_REPLY_SESSIONS", 2)
    monkeypatch.setattr(conversation, "_REPLY_MEMORY", 2)
    for session, reply in [("a", "1"), ("a", "2"), ("a", "3"), ("b", "x"), ("c", "y")]:
        loop._remember_reply(session, reply)
    assert list(loop._replies) == ["b", "c"]  # the least recently active went first
    loop._remember_reply("b", "z")
    assert list(loop._replies) == ["c", "b"]
    assert list(loop._replies["b"]) == ["x", "z"]


@pytest.mark.asyncio
async def test_no_capture_without_an_owner_message(db, mock_invoker, assembler, chat_capture):
    """Telegram with no owner message id (another user, a forward) and a gateway
    channel hand nothing to capture."""
    _, spy = chat_capture
    mock_invoker.run_streaming = AsyncMock(return_value=_make_output())
    loop = ConversationLoop(db=db, invoker=mock_invoker, assembler=assembler, day_boundary_hour=0)
    await loop.handle_message_streaming(
        "stop that", user_id="tg-2", channel=ChannelType.TELEGRAM, chat_id="42"
    )
    await loop.handle_message_streaming(
        "stop that", user_id="w1", channel=ChannelType.WEB, chat_id="42", message_id=5
    )
    spy.assert_not_called()


@pytest.mark.asyncio
async def test_should_reset_handles_naive_timestamp(loop, mock_invoker, db):
    """Morning reset should handle naive (no timezone) ISO timestamps."""
    yesterday_naive = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S")
    await cc_sessions.create(
        db,
        id="naive-sess",
        session_type="foreground",
        model="sonnet",
        effort="medium",
        status="active",
        user_id="u1",
        channel="terminal",
        started_at=yesterday_naive,
        last_activity_at=yesterday_naive,
        source_tag="foreground",
    )
    await cc_sessions.update_cc_session_id(db, "naive-sess", cc_session_id="cc-naive")

    # Should not crash on naive datetime comparison
    result = await loop.handle_message("hello", user_id="u1", channel=ChannelType.TERMINAL)
    assert result == "Hello from Genesis"
    old = await cc_sessions.get_by_id(db, "naive-sess")
    assert old["status"] == "completed"


# --- Resume-failure recovery tests ---


async def _setup_session_with_cc_sid(db, *, user_id="u1", cc_session_id="cc-stale"):
    """Create an active foreground session that already has a cc_session_id."""
    now = datetime.now(UTC).isoformat()
    await cc_sessions.create(
        db,
        id="resume-sess",
        session_type="foreground",
        model="sonnet",
        effort="medium",
        status="active",
        user_id=user_id,
        channel="terminal",
        started_at=now,
        last_activity_at=now,
        source_tag="foreground",
    )
    await cc_sessions.update_cc_session_id(db, "resume-sess", cc_session_id=cc_session_id)


@pytest.mark.asyncio
async def test_resume_failure_retries_fresh(loop, mock_invoker, db):
    """When resume fails (raises CCError), loop recovers and retries fresh."""
    await _setup_session_with_cc_sid(db)

    # First call (resume) raises, second call (fresh) succeeds
    call_count = 0
    async def _run_side_effect(inv):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise CCSessionError("session not found")
        return _make_output(text="Fresh response", session_id="cc-new-1")

    mock_invoker.run = AsyncMock(side_effect=_run_side_effect)

    result = await loop.handle_message("hello", user_id="u1", channel=ChannelType.TERMINAL)
    assert result == "Fresh response"

    # Old session should be failed
    old = await cc_sessions.get_by_id(db, "resume-sess")
    assert old["status"] == "failed"

    # Invoker was called twice: once with resume, once without
    assert call_count == 2
    first_call = mock_invoker.run.call_args_list[0][0][0]
    assert first_call.resume_session_id == "cc-stale"
    second_call = mock_invoker.run.call_args_list[1][0][0]
    assert second_call.resume_session_id is None
    assert second_call.system_prompt is not None


@pytest.mark.asyncio
async def test_resume_failure_streaming_retries_fresh(loop, mock_invoker, db):
    """Streaming path also recovers from resume failure."""
    await _setup_session_with_cc_sid(db)

    call_count = 0
    async def _stream_side_effect(inv, on_event=None):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise CCSessionError("session expired")
        return _make_output(text="Fresh streaming", session_id="cc-new-2")

    mock_invoker.run_streaming = AsyncMock(side_effect=_stream_side_effect)

    result = await loop.handle_message_streaming(
        "hello", user_id="u1", channel=ChannelType.TERMINAL,
    )
    assert result == "Fresh streaming"

    old = await cc_sessions.get_by_id(db, "resume-sess")
    assert old["status"] == "failed"

    assert call_count == 2


@pytest.mark.asyncio
async def test_resume_timeout_not_retried(loop, mock_invoker, db):
    """A timeout on a resume must NOT retry fresh (2026-06-30 double-timeout).

    Regression: CCTimeoutError is a CCError, so the stale-resume recovery used
    to fire on timeout and burn a second full window. It must now propagate to
    the terminal handler after a single attempt.
    """
    await _setup_session_with_cc_sid(db)

    call_count = 0

    async def _run_side_effect(inv):
        nonlocal call_count
        call_count += 1
        raise CCTimeoutError("Timeout after 7200s")

    mock_invoker.run = AsyncMock(side_effect=_run_side_effect)

    result = await loop.handle_message("hello", user_id="u1", channel=ChannelType.TERMINAL)
    assert "timed out" in result.lower()
    # Exactly ONE attempt — no fresh retry on timeout.
    assert call_count == 1


@pytest.mark.asyncio
async def test_resume_timeout_streaming_not_retried(loop, mock_invoker, db):
    """Streaming path (the actual incident path) also must not retry on timeout."""
    await _setup_session_with_cc_sid(db)

    call_count = 0

    async def _stream_side_effect(inv, on_event=None):
        nonlocal call_count
        call_count += 1
        raise CCTimeoutError("Timeout after 7200s")

    mock_invoker.run_streaming = AsyncMock(side_effect=_stream_side_effect)

    result = await loop.handle_message_streaming(
        "hello", user_id="u1", channel=ChannelType.TERMINAL,
    )
    assert "timed out" in result.lower()
    assert call_count == 1


@pytest.mark.asyncio
async def test_fresh_session_failure_not_retried(loop, mock_invoker):
    """Error on first message (no resume) returns error without retry."""
    mock_invoker.run.side_effect = CCProcessError("process crashed")

    result = await loop.handle_message("hello", user_id="u1", channel=ChannelType.TERMINAL)
    assert "[Genesis error:" in result

    # Only one call — no retry since it wasn't a resume attempt
    assert mock_invoker.run.call_count == 1


@pytest.mark.asyncio
async def test_resume_retry_also_fails(loop, mock_invoker, db):
    """When both resume and fresh retry fail, error is returned (no loop)."""
    await _setup_session_with_cc_sid(db)

    mock_invoker.run.side_effect = CCProcessError("process crashed")

    result = await loop.handle_message("hello", user_id="u1", channel=ChannelType.TERMINAL)
    assert "[Genesis error:" in result
    assert "process crashed" in result

    # Exactly 2 calls — resume attempt + one retry, no infinite loop
    assert mock_invoker.run.call_count == 2


# --- Session lock tests ---


@pytest.mark.asyncio
async def test_session_lock_identity(loop):
    """Same session_id returns same lock object; different IDs return different locks."""
    lock1 = loop._get_lock("sess-1")
    lock2 = loop._get_lock("sess-1")
    assert lock1 is lock2
    lock3 = loop._get_lock("sess-2")
    assert lock3 is not lock1


# --- Model/effort change feedback tests ---


@pytest.mark.asyncio
async def test_model_change_emits_system_notice(loop, mock_invoker, db):
    """Switching model in streaming emits a system_notice event."""
    from genesis.cc.types import StreamEvent

    mock_invoker.run_streaming = AsyncMock(return_value=_make_output(text="Done"))

    collected: list[StreamEvent] = []

    async def on_event(ev: StreamEvent):
        collected.append(ev)

    # First message: sets session to default sonnet
    await loop.handle_message_streaming(
        "hello", user_id="u1", channel=ChannelType.TERMINAL,
        on_event=on_event,
    )

    collected.clear()

    # Second message: switch to opus
    await loop.handle_message_streaming(
        "/model opus what now?", user_id="u1", channel=ChannelType.TERMINAL,
        on_event=on_event,
    )

    notices = [e for e in collected if e.event_type == "system_notice"]
    assert len(notices) >= 1
    assert "Opus" in notices[0].text


@pytest.mark.asyncio
async def test_effort_change_emits_system_notice(loop, mock_invoker, db):
    """Switching effort in streaming emits a system_notice event."""
    from genesis.cc.types import StreamEvent

    mock_invoker.run_streaming = AsyncMock(return_value=_make_output(text="Done"))

    collected: list[StreamEvent] = []

    async def on_event(ev: StreamEvent):
        collected.append(ev)

    # First message: default medium effort
    await loop.handle_message_streaming(
        "hello", user_id="u1", channel=ChannelType.TERMINAL,
        on_event=on_event,
    )

    collected.clear()

    # Second message: switch effort
    await loop.handle_message_streaming(
        "/effort high tell me more", user_id="u1", channel=ChannelType.TERMINAL,
        on_event=on_event,
    )

    notices = [e for e in collected if e.event_type == "system_notice"]
    assert len(notices) >= 1
    assert "high" in notices[0].text


# ── Contingency fallback tests ─────────────────────────────────────────


def _make_contingency_mock(*, success=True, content="Kimi fallback response", model="kimi-k2.5"):
    from genesis.cc.contingency import ContingencyResult

    mock = AsyncMock()
    mock.dispatch_conversation = AsyncMock(
        return_value=ContingencyResult(
            success=success,
            content=content,
            model=model,
            reason="" if success else "routing failed",
        )
    )
    return mock


@pytest.fixture
async def loop_with_contingency(db, mock_invoker, assembler):
    contingency = _make_contingency_mock()
    return ConversationLoop(
        db=db,
        invoker=mock_invoker,
        assembler=assembler,
        day_boundary_hour=0,
        contingency=contingency,
    ), contingency


@pytest.mark.asyncio
async def test_quota_exhausted_triggers_contingency(loop_with_contingency, mock_invoker):
    """When CC raises CCQuotaExhaustedError, contingency dispatcher is called."""
    from genesis.cc.exceptions import CCQuotaExhaustedError

    loop, contingency = loop_with_contingency
    mock_invoker.run.side_effect = CCQuotaExhaustedError("usage limit reached")

    result = await loop.handle_message("hello", user_id="u1", channel=ChannelType.TERMINAL)
    assert "Contingency mode" in result
    assert "Kimi fallback response" in result
    contingency.dispatch_conversation.assert_awaited_once()


@pytest.mark.asyncio
async def test_rate_limit_triggers_contingency(loop_with_contingency, mock_invoker):
    """When CC raises CCRateLimitError, contingency dispatcher is called."""
    from genesis.cc.exceptions import CCRateLimitError

    loop, contingency = loop_with_contingency
    mock_invoker.run.side_effect = CCRateLimitError("429 rate limited")

    result = await loop.handle_message("hello", user_id="u1", channel=ChannelType.TERMINAL)
    assert "Contingency mode" in result
    contingency.dispatch_conversation.assert_awaited_once()


@pytest.mark.asyncio
async def test_quota_exhausted_contingency_fails(loop_with_contingency, mock_invoker):
    """When both CC and contingency fail, error string is returned."""
    from genesis.cc.exceptions import CCQuotaExhaustedError

    loop, contingency = loop_with_contingency
    mock_invoker.run.side_effect = CCQuotaExhaustedError("usage limit")
    contingency.dispatch_conversation = AsyncMock(
        return_value=_make_contingency_mock(success=False).dispatch_conversation.return_value
    )

    result = await loop.handle_message("hello", user_id="u1", channel=ChannelType.TERMINAL)
    assert "Rate limit reached" in result


@pytest.mark.asyncio
async def test_timeout_skips_contingency(loop_with_contingency, mock_invoker):
    """CCTimeoutError should NOT trigger contingency (timeout is not an availability issue)."""
    loop, contingency = loop_with_contingency
    mock_invoker.run.side_effect = CCTimeoutError("Timeout after 300s")

    result = await loop.handle_message("hello", user_id="u1", channel=ChannelType.TERMINAL)
    assert "timed out" in result.lower()
    contingency.dispatch_conversation.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_contingency_configured(db, mock_invoker, assembler):
    """When no contingency dispatcher is configured, error string is returned directly."""
    from genesis.cc.exceptions import CCQuotaExhaustedError

    loop = ConversationLoop(
        db=db,
        invoker=mock_invoker,
        assembler=assembler,
        day_boundary_hour=0,
        contingency=None,
    )
    mock_invoker.run.side_effect = CCQuotaExhaustedError("usage limit")

    result = await loop.handle_message("hello", user_id="u1", channel=ChannelType.TERMINAL)
    assert "Rate limit reached" in result


@pytest.mark.asyncio
async def test_streaming_quota_contingency(loop_with_contingency, mock_invoker):
    """Streaming handler also triggers contingency on quota exhaustion."""
    from genesis.cc.exceptions import CCQuotaExhaustedError

    loop, contingency = loop_with_contingency
    mock_invoker.run_streaming = AsyncMock(side_effect=CCQuotaExhaustedError("usage limit"))

    result = await loop.handle_message_streaming(
        "hello", user_id="u1", channel=ChannelType.TERMINAL,
    )
    assert "Contingency mode" in result
    contingency.dispatch_conversation.assert_awaited_once()


# --- Channel research-reroute nudge (delivery-model re-land, ledger 24a6857a) ---


async def _capture_streaming_system_prompt(loop, *, channel, user_id):
    """Drive handle_message_streaming, capturing the CCInvocation.system_prompt."""
    captured = {}

    async def _fake_try(invocation, *, session, **kw):
        captured["system_prompt"] = invocation.system_prompt
        return _make_output(), session

    loop._try_invoke_streaming = _fake_try
    await loop.handle_message_streaming(
        "please run deep research on SOC AI agents",
        user_id=user_id,
        channel=channel,
        thread_id=None,
    )
    return captured["system_prompt"]


@pytest.mark.asyncio
async def test_streaming_appends_research_routing_for_telegram(loop):
    from genesis.cc.conversation import _BG_RESEARCH_ROUTING

    sp = await _capture_streaming_system_prompt(
        loop, channel=ChannelType.TELEGRAM, user_id="tg-1"
    )
    assert sp is not None
    assert _BG_RESEARCH_ROUTING in sp
    assert "direct_session_run" in sp


@pytest.mark.asyncio
async def test_streaming_omits_research_routing_for_terminal(loop):
    from genesis.cc.conversation import _BG_RESEARCH_ROUTING

    sp = await _capture_streaming_system_prompt(
        loop, channel=ChannelType.TERMINAL, user_id="term-1"
    )
    assert sp is not None
    assert _BG_RESEARCH_ROUTING not in sp


@pytest.mark.asyncio
async def test_handle_message_appends_routing_for_telegram(loop, mock_invoker):
    """Non-streaming path gets the nudge on a delivery-addressable (Telegram) channel."""
    from genesis.cc.conversation import _BG_RESEARCH_ROUTING

    await loop.handle_message(
        "please run deep research on X", user_id="tg-2", channel=ChannelType.TELEGRAM
    )
    inv = mock_invoker.run.call_args[0][0]
    assert inv.system_prompt is not None
    assert _BG_RESEARCH_ROUTING in inv.system_prompt


@pytest.mark.asyncio
async def test_handle_message_omits_routing_for_web(loop, mock_invoker):
    """WEB/OpenClaw is NOT addressable by deliver_to_origin (the resolver only
    resolves Telegram), so the nudge is withheld — promising a report-back the
    delivery model would silently redirect to the owner surface is the exact
    silent-loss class this feature prevents."""
    from genesis.cc.conversation import _BG_RESEARCH_ROUTING

    await loop.handle_message(
        "please run deep research on X", user_id="web-1", channel=ChannelType.WEB
    )
    inv = mock_invoker.run.call_args[0][0]
    assert _BG_RESEARCH_ROUTING not in (inv.system_prompt or "")


@pytest.mark.asyncio
async def test_handle_message_omits_routing_for_terminal(loop, mock_invoker):
    from genesis.cc.conversation import _BG_RESEARCH_ROUTING

    await loop.handle_message(
        "please run deep research on X", user_id="term-2", channel=ChannelType.TERMINAL
    )
    inv = mock_invoker.run.call_args[0][0]
    assert _BG_RESEARCH_ROUTING not in (inv.system_prompt or "")


@pytest.mark.asyncio
async def test_origin_delivery_supported_matches_addressable_set():
    """The reroute gate and the delivery resolver share one source of truth: only
    Telegram origins can actually be delivered back to (see
    DirectSessionRunner._resolve_origin_target)."""
    from genesis.cc.types import ChannelType as CT
    from genesis.cc.types import origin_delivery_supported

    assert origin_delivery_supported(CT.TELEGRAM) is True
    assert origin_delivery_supported("telegram") is True
    for ch in (CT.WEB, CT.WHATSAPP, CT.VOICE, CT.TERMINAL):
        assert origin_delivery_supported(ch) is False
    assert origin_delivery_supported(None) is False


@pytest.mark.asyncio
async def test_research_routing_nudge_uses_delivery_model():
    """The re-landed nudge routes via deliver_to_origin (delivery model), NOT the
    removed notify boolean — otherwise a successful run would go silent."""
    from genesis.cc.conversation import _BG_RESEARCH_ROUTING

    assert "deliver_to_origin=true" in _BG_RESEARCH_ROUTING
    assert "notify=true" not in _BG_RESEARCH_ROUTING
    assert 'profile="research"' in _BG_RESEARCH_ROUTING


def test_research_routing_puts_the_answer_to_a_specific_ask_first():
    """A specific ask gets its answer from the obvious source as the turn's first
    text, before any further tool call; more digging comes after, announced (#4852)."""
    from genesis.cc.conversation import _BG_RESEARCH_ROUTING

    block = _BG_RESEARCH_ROUTING
    assert "## Answer first" in block
    assert "before any further tool call" in block
    assert "obvious source" in block
    assert "say what you are still checking" in block


@pytest.mark.asyncio
async def test_build_fresh_invocation_applies_routing_for_channel(loop):
    """Stale-resume recovery rebuilds the prompt from scratch — the routing nudge
    must survive onto the fresh (retry) invocation for a dispatched channel."""
    from genesis.cc.conversation import _BG_RESEARCH_ROUTING

    inv = await loop._build_fresh_invocation(
        "deep research please",
        model=CCModel.SONNET,
        effort=EffortLevel.MEDIUM,
        channel=ChannelType.TELEGRAM,
    )
    assert inv.system_prompt is not None
    assert _BG_RESEARCH_ROUTING in inv.system_prompt

    inv_term = await loop._build_fresh_invocation(
        "deep research please",
        model=CCModel.SONNET,
        effort=EffortLevel.MEDIUM,
        channel=ChannelType.TERMINAL,
    )
    assert _BG_RESEARCH_ROUTING not in (inv_term.system_prompt or "")


@pytest.mark.asyncio
async def test_should_reset_uses_local_midnight_not_utc(loop, monkeypatch):
    """_should_reset keys the daily reset off LOCAL midnight, not UTC midnight.

    Regression guard: a UTC-offset install used to reset sessions at ~20:00
    local (UTC midnight) instead of local midnight.
    """
    from zoneinfo import ZoneInfo

    import genesis.util.tz as tz_module

    # Fixed UTC-4 offset (Etc/GMT+4) — no real location, install-generic.
    monkeypatch.setattr(tz_module, "_USER_TZ", ZoneInfo("Etc/GMT+4"))

    # now = 2026-08-24 12:00 UTC (08:00 at UTC-4). Local midnight = 2026-08-24 04:00 UTC.
    now = datetime(2026, 8, 24, 12, 0, tzinfo=UTC)

    # Started 02:00 UTC — before LOCAL midnight (04:00 UTC) but after UTC
    # midnight (00:00 UTC). Local semantics → reset; buggy UTC → no reset.
    assert loop._should_reset({"started_at": "2026-08-24T02:00:00+00:00"}, now=now) is True
    # Started 06:00 UTC — after local midnight → not stale yet today.
    assert loop._should_reset({"started_at": "2026-08-24T06:00:00+00:00"}, now=now) is False


# ── Stream-truncation degradation (PR #1625) ───────────────────────────


@pytest.mark.asyncio
async def test_a_truncated_turn_degrades_to_contingency_and_never_parks(
    loop_with_contingency, mock_invoker, monkeypatch,
):
    """Typing the size failure must not cost the turn its SAFE degradation.

    `CCStreamTruncatedError` is a `CCProcessError`, so it stopped matching the
    `(CCQuotaExhaustedError, CCRateLimitError)` handler — and with it went the
    rate-limit stamp, the failure-detector class, and `_try_contingency`. The
    turn fell to the terminal `except CCError` and dead-ended on raw internal
    prose. Contingency routes through the API with NO CC tool access, so it is
    the one fallback that cannot repeat what the truncated run already did.

    The PARK stays suppressed on purpose: `park_conversation` stores the prompt
    for a resume worker to re-dispatch with full tools, which is a SCHEDULED
    replay of the exact hazard.
    """
    from genesis.cc import rate_limit_park
    from genesis.cc.exceptions import CCRateLimitError, CCStreamTruncatedError

    loop, contingency = loop_with_contingency
    parked: list = []
    monkeypatch.setattr(
        rate_limit_park, "park_conversation",
        AsyncMock(side_effect=lambda *a, **k: parked.append(a)),
    )

    exc = CCStreamTruncatedError("dropped 1 over-limit line")
    exc.__cause__ = CCRateLimitError("429")
    mock_invoker.run.side_effect = exc

    result = await loop.handle_message("hello", user_id="u1", channel=ChannelType.TERMINAL)

    assert "Contingency mode" in result, f"turn dead-ended instead: {result!r}"
    contingency.dispatch_conversation.assert_awaited_once()
    assert not parked, "a truncated turn queued itself for a full-tools re-dispatch"
    assert mock_invoker.run.await_count == 1, "the prompt was replayed"


@pytest.mark.asyncio
async def test_a_truncated_turn_records_the_rate_limit_it_was_hiding(
    loop_with_contingency, mock_invoker, db,
):
    """The provider's classification survives as `__cause__`, and the stamp is
    recovered from it rather than guessed from the message text. Without this
    the account looks healthy to scheduling while it is actually rate-limited.
    """
    from genesis.cc.exceptions import CCQuotaExhaustedError, CCStreamTruncatedError

    loop, _ = loop_with_contingency
    exc = CCStreamTruncatedError("dropped 1 over-limit line")
    exc.__cause__ = CCQuotaExhaustedError("usage limit reached")
    mock_invoker.run.side_effect = exc

    await loop.handle_message("hello", user_id="u1", channel=ChannelType.TERMINAL)

    row = await cc_sessions.get_active_foreground(db, user_id="u1", channel="terminal")
    assert row is not None and row.get("rate_limited_at"), (
        "a rate limit behind a truncation went unrecorded"
    )


@pytest.mark.asyncio
async def test_a_truncation_with_no_rate_limit_cause_records_none(
    loop_with_contingency, mock_invoker, db,
):
    """CLAUSE COVER for the `__cause__` isinstance check.

    An ordinary truncation (no provider limit behind it) must not stamp the
    session rate-limited — that stamp drives scheduling back-off, and a false
    one throttles a healthy account.
    """
    from genesis.cc.exceptions import CCStreamTruncatedError

    loop, _ = loop_with_contingency
    mock_invoker.run.side_effect = CCStreamTruncatedError("dropped 1 over-limit line")

    await loop.handle_message("hello", user_id="u1", channel=ChannelType.TERMINAL)

    row = await cc_sessions.get_active_foreground(db, user_id="u1", channel="terminal")
    assert row is not None and not row.get("rate_limited_at"), (
        "a plain truncation was recorded as a rate limit"
    )


@pytest.mark.asyncio
async def test_a_truncation_after_streaming_does_not_answer_twice(
    loop_with_contingency, mock_invoker,
):
    """The BOUND on the contingency degradation — and it must not be silence.

    An oversized TOOL-RESULT line can be dropped after answer text already
    reached the user. Running contingency then stacks a second,
    differently-sourced answer on top of what is on screen.

    But returning "" is the wrong way to stop it, which is the correction this
    test now carries (Codex P1, PR #1625 round 4). `streamed["text"]` records
    that a text EVENT passed `_failover_tracked`, NOT that anything was
    delivered: outside a private Telegram chat the streamer is None
    (`_handler_messages.py:122-128`) and `_on_event` no-ops
    (`_handler_context.py:99`) while the flag still flips. An empty return
    there shows the user nothing at all — a silent empty success, the exact
    shape this PR exists to prevent. A short notice is safe when text DID
    arrive and is the only output when it did not.
    """
    from genesis.cc.exceptions import CCStreamTruncatedError
    from genesis.cc.types import StreamEvent

    loop, contingency = loop_with_contingency

    async def _stream_then_drop(inv, on_event=None):
        if on_event:
            await on_event(StreamEvent(event_type="text", text="half an answer"))
        raise CCStreamTruncatedError("dropped 1 over-limit line")

    mock_invoker.run_streaming = AsyncMock(side_effect=_stream_then_drop)

    result = await loop.handle_message_streaming(
        "hello", user_id="u1", channel=ChannelType.TERMINAL, on_event=AsyncMock(),
    )

    # No second answer...
    contingency.dispatch_conversation.assert_not_awaited()
    assert "Kimi fallback response" not in result
    # ...and no silence either. The second assertion is the one that would have
    # caught the regression; `!= ""` alone would pass on any stray whitespace.
    assert result.strip(), "a truncated turn returned an empty, non-error reply"
    assert "lost this answer" in result, f"the user was told nothing useful: {result!r}"


@pytest.mark.asyncio
async def test_a_truncated_failover_peer_is_never_parked(
    loop_with_contingency, mock_invoker, monkeypatch,
):
    """The park hazard, reached through the FAILOVER peer rather than the home
    attempt — the route the earlier suppression did not cover.

    When the home model is rate-limited and a roster peer runs tools but then
    truncates before emitting text, `_try_roster_failover` used to return a
    bare `None`. Both call sites read that as ordinary exhausted failover, so
    when contingency was also unavailable they called `park_conversation` —
    which in live mode durably schedules the SAME prompt for a later
    full-tools direct session, repeating every write and send the truncated
    peer had already performed (Codex P1, PR #1625).

    The helper now returns `UNREPLAYABLE`, which permits tool-less contingency
    and forbids the park.
    """
    from genesis.cc import rate_limit_park
    from genesis.cc.conversation import UNREPLAYABLE
    from genesis.cc.exceptions import CCRateLimitError

    loop, contingency = loop_with_contingency
    parked: list = []
    monkeypatch.setattr(
        rate_limit_park, "park_conversation",
        AsyncMock(side_effect=lambda *a, **k: parked.append(a)),
    )
    # Contingency unavailable — the only branch that reaches the park.
    # Unsuccessful RESULT, not None: _try_contingency reads result.success,
    # so None would crash before reaching the branch under test.
    contingency.dispatch_conversation = AsyncMock(
        return_value=SimpleNamespace(success=False, reason="unavailable",
                                     text=None, model=None),
    )
    monkeypatch.setattr(
        loop, "_try_roster_failover", AsyncMock(return_value=UNREPLAYABLE),
    )
    mock_invoker.run.side_effect = CCRateLimitError("429")

    result = await loop.handle_message(
        "hello", user_id="u1", channel=ChannelType.TERMINAL,
    )

    assert not parked, (
        "a truncated failover peer queued its prompt for a full-tools "
        "re-dispatch — every write and send it already performed will run again"
    )
    assert result, "the turn returned nothing at all"


@pytest.mark.asyncio
async def test_an_ordinary_exhausted_failover_still_parks(
    loop_with_contingency, mock_invoker, monkeypatch,
):
    """CONTROL, and it is what keeps the sentinel meaningful.

    Parking is the CORRECT behaviour when the peer chain is merely exhausted
    and nothing ran — the turn auto-resumes when capacity returns. An
    implementation that suppressed every park would satisfy the test above
    while silently dropping turns that should have been retried.
    """
    from genesis.cc import rate_limit_park
    from genesis.cc.exceptions import CCRateLimitError

    loop, contingency = loop_with_contingency
    parked: list = []
    monkeypatch.setattr(
        rate_limit_park, "park_conversation",
        AsyncMock(side_effect=lambda *a, **k: parked.append(a)
                  or SimpleNamespace(copy="parked")),
    )
    contingency.dispatch_conversation = AsyncMock(
        return_value=SimpleNamespace(success=False, reason="unavailable",
                                     text=None, model=None),
    )
    monkeypatch.setattr(loop, "_try_roster_failover", AsyncMock(return_value=None))
    mock_invoker.run.side_effect = CCRateLimitError("429")

    await loop.handle_message("hello", user_id="u1", channel=ChannelType.TERMINAL)

    assert parked, (
        "an ordinary exhausted failover was NOT parked — turns that should "
        "auto-resume when capacity returns are now dropped instead"
    )

# --- Session self-knowledge on RESUMED turns (measured 2026-09-02) ----------
# A Telegram DM session refused "switch to Opus, medium effort", claiming it
# could not change its own model. session_config existed and GENESIS_SESSION_ID
# was in its env. The gap was self-knowledge, and it had to survive RESUME:
# a resumed turn sends no system prompt, so anything stated only at session
# start is absent from every later turn — including the turn that failed.


@pytest.mark.asyncio
async def test_streaming_carries_session_control_on_a_FRESH_turn(loop):
    sp = await _capture_streaming_system_prompt(
        loop, channel=ChannelType.TELEGRAM, user_id="tg-ctl-1"
    )
    assert sp is not None
    assert "session_config" in sp
    # The id is interpolated, not read from the (stale-prone) env var.
    assert "GENESIS_SESSION_ID" not in sp


@pytest.mark.asyncio
async def test_streaming_carries_session_control_on_a_RESUMED_turn(loop, db):
    """THE case that matters. On resume the system prompt is None, so the block
    must arrive via --append-system-prompt or it is absent exactly when needed."""
    captured = {}

    async def _fake_try(invocation, *, session, **kw):
        captured["sp"] = invocation.system_prompt
        captured["resume"] = invocation.resume_session_id
        return _make_output(), session

    loop._try_invoke_streaming = _fake_try
    # First turn establishes the session and its cc_session_id.
    await loop.handle_message_streaming(
        "hello", user_id="tg-ctl-2", channel=ChannelType.TELEGRAM, thread_id=None,
    )
    # Second turn resumes it.
    await loop.handle_message_streaming(
        "switch to opus", user_id="tg-ctl-2", channel=ChannelType.TELEGRAM,
        thread_id=None,
    )
    sp = captured["sp"]
    # PIN the resume branch. Without this the test passes even if the second
    # turn silently took the fresh path, since that path gets the block too.
    assert captured["resume"] == "cc-sess-1", captured["resume"]
    assert "You are Genesis." not in (sp or ""), "took the fresh path, not resume"
    assert sp is not None, "resumed turn carried NO system prompt at all"
    assert "session_config" in sp, sp[:400]


@pytest.mark.asyncio
async def test_session_control_reports_the_CURRENT_model_not_the_original(loop, db):
    """After a /model switch the session's own description must follow. Values
    stated only in the fresh-session prompt go stale for the conversation's life."""
    captured = {}

    async def _fake_try(invocation, *, session, **kw):
        captured["sp"] = invocation.system_prompt
        return _make_output(), session

    loop._try_invoke_streaming = _fake_try
    await loop.handle_message_streaming(
        "hi", user_id="tg-ctl-3", channel=ChannelType.TELEGRAM, thread_id=None,
    )
    session = await cc_sessions.get_active_foreground(
        db, user_id="tg-ctl-3", channel=str(ChannelType.TELEGRAM), thread_id=None,
    )
    await cc_sessions.update_model_effort(db, session["id"], model="opus", effort="low")
    await loop.handle_message_streaming(
        "and now?", user_id="tg-ctl-3", channel=ChannelType.TELEGRAM, thread_id=None,
    )
    assert "model=opus" in captured["sp"], captured["sp"][:400]
    assert "effort=low" in captured["sp"], captured["sp"][:400]


def test_session_control_states_no_active_effort_on_haiku():
    """Haiku does not use --effort: `invoker._build_args` gates the flag on
    `model_supports_effort`, so a stored effort never reaches dispatch. But
    `session_config` writes the row and returns success anyway — so a block that
    printed `effort=high` would have the session confirm a change dispatch never
    saw, the exact false self-belief this block exists to remove."""
    from genesis.cc.conversation import _session_control_block

    block = _session_control_block(
        ChannelType.TELEGRAM, CCModel.HAIKU, EffortLevel.HIGH, "sess-haiku",
    )
    assert "effort=high" not in block, block
    assert "has no effort setting" in block, block
    # "think harder" is not a switch this session can make, so it is not offered
    # as an example on this branch.
    assert "think harder" not in block, block
    # The capability itself is still advertised — this narrows the claim, it
    # does not withhold the tool.
    assert "session_config" in block, block

    # Control: an effort-capable tier still states its ACTIVE effort, so the
    # assertion above is about Haiku and not about the sentence disappearing.
    opus = _session_control_block(
        ChannelType.TELEGRAM, CCModel.OPUS, EffortLevel.HIGH, "sess-opus",
    )
    assert "effort=high" in opus, opus


def test_session_control_permits_reporting_an_absent_tool():
    """An absent tool is not "the tool returned an error". When genesis-health
    fails to start, `session_config` is simply not registered, and an absolute
    "never claim otherwise" would compel a fabricated success in exactly the
    session that can least deliver one."""
    from genesis.cc.conversation import _session_control_block

    block = _session_control_block(
        ChannelType.TELEGRAM, CCModel.SONNET, EffortLevel.MEDIUM, "sess-abs",
    )
    assert "never claim otherwise" not in block, block
    assert "absent from this session" in block, block


@pytest.mark.asyncio
async def test_session_control_withheld_on_terminal(loop, mock_invoker, db):
    """TERMINAL has Claude Code's own /model and /effort, and its resumed turns
    deliberately carry NO system prompt (test_second_message_resumes pins that)."""
    await loop.handle_message("hello", user_id="u-term", channel=ChannelType.TERMINAL)
    first = mock_invoker.run.call_args[0][0]
    assert "session_config" not in (first.system_prompt or "")

    await loop.handle_message("again", user_id="u-term", channel=ChannelType.TERMINAL)
    second = mock_invoker.run.call_args[0][0]
    assert second.resume_session_id is not None
    assert second.system_prompt is None


@pytest.mark.asyncio
async def test_handle_message_carries_session_control_for_telegram(loop, mock_invoker):
    """The non-streaming path had NO positive coverage: deleting its injection
    left every test green. It is also the OpenClaw production path."""
    await loop.handle_message("hi", user_id="tg-ctl-4", channel=ChannelType.TELEGRAM)
    sp = mock_invoker.run.call_args[0][0].system_prompt
    assert "session_config" in (sp or ""), (sp or "")[:300]


@pytest.mark.asyncio
async def test_session_control_withheld_on_web(loop, mock_invoker):
    """WEB is OpenClaw's /v1/chat/completions — registered with NO auth gate and
    stamped supervised=False / origin=external_untrusted. Telling THAT session it
    can switch its own model, and never to refuse, hands an anonymous caller a
    lever the user is supposed to own."""
    await loop.handle_message("hi", user_id="web-ctl-1", channel=ChannelType.WEB)
    sp = mock_invoker.run.call_args[0][0].system_prompt
    assert "session_config" not in (sp or ""), (sp or "")[:300]


@pytest.mark.asyncio
async def test_contingency_reassembles_identity_on_a_RESUMED_turn(
    loop_with_contingency, mock_invoker
):
    """`system_prompt is None` was a RESUME SENTINEL, not a null guard.

    Two degraded paths used it to decide whether to re-assemble Genesis identity
    for a fresh peer. A resumed turn's prompt is NOT None once anything is
    appended to it — the research-routing nudge already does this on Telegram —
    so the sentinel silently failed and the contingency shipped that fragment
    alone to a tool-less router LLM: an assistant answering as Genesis with no
    SOUL.md, no persona, during the outage contingency exists to survive.

    The guard is now keyed on the resume FACT, so an appended fragment cannot
    disable it.
    """
    from genesis.cc.exceptions import CCQuotaExhaustedError

    loop, contingency = loop_with_contingency
    # Turn 1 establishes the session so that turn 2 RESUMES it.
    await loop.handle_message("hello", user_id="tg-cx", channel=ChannelType.TELEGRAM)
    mock_invoker.run.side_effect = CCQuotaExhaustedError("usage limit reached")

    await loop.handle_message("follow up", user_id="tg-cx", channel=ChannelType.TELEGRAM)

    contingency.dispatch_conversation.assert_awaited()
    kwargs = contingency.dispatch_conversation.await_args.kwargs
    args = contingency.dispatch_conversation.await_args.args
    system_prompt = kwargs.get("system_prompt") or (args[1] if len(args) > 1 else "")
    # The distinguishing fact: FULL identity, not just the appended fragment
    # that a resumed turn's prompt had been reduced to.
    assert "You are Genesis." in (system_prompt or ""), (system_prompt or "")[:300]


def test_was_resume_stays_required_at_the_chokepoint():
    """LOCK on the fix itself, not on one call site.

    `was_resume` shipped with a `False` default, and every call site had to
    REMEMBER to pass it. Three later sites did not: they inherited the
    default, silently skipped identity assembly on resumed turns, merged
    without a conflict, and broke no test — because `system_prompt is None`
    is the broken proxy the parameter exists to replace, and on Telegram a
    resumed prompt is never None.

    Making it required turns that whole class into a TypeError at the call
    site. A default restored here would re-open it while every existing test
    stays green (they all pass it explicitly), so the guarantee is asserted
    on the SIGNATURE rather than on behaviour. (PR #1625 merge audit.)
    """
    import inspect

    from genesis.cc.conversation import ConversationLoop

    for name in ("_try_contingency", "_handle_stream_truncated"):
        sig = inspect.signature(getattr(ConversationLoop, name))
        param = sig.parameters.get("was_resume")
        assert param is not None, f"{name} lost its was_resume parameter"
        assert param.default is inspect.Parameter.empty, (
            f"{name}.was_resume regained a default — a future call site can "
            "now inherit it and silently skip identity assembly on a resumed "
            "turn, with no conflict and no failing test"
        )


@pytest.mark.asyncio
async def test_a_resumed_turn_reaching_contingency_via_truncation_keeps_identity(
    loop_with_contingency, mock_invoker
):
    """The DIMENSION the suite was missing, and why 95 green tests proved
    nothing about it.

    Main's identity test drives a RESUMED Telegram turn through the
    rate-limit call site. This branch's truncation tests drive TERMINAL with
    no resume through a DIFFERENT call site. Disjoint — so a resumed turn
    reaching contingency through the TRUNCATION path was covered by neither,
    and that site had silently inherited `was_resume=False`.

    Same assertion as main's test, aimed at the site this branch added: the
    tool-less router must receive full Genesis identity, not the appended
    fragment a resumed prompt had been reduced to.
    """
    from genesis.cc.exceptions import CCStreamTruncatedError

    loop, contingency = loop_with_contingency
    # Turn 1 establishes the session so that turn 2 RESUMES it.
    await loop.handle_message("hello", user_id="tg-trunc", channel=ChannelType.TELEGRAM)
    mock_invoker.run.side_effect = CCStreamTruncatedError("dropped 1 over-limit line")

    await loop.handle_message("follow up", user_id="tg-trunc", channel=ChannelType.TELEGRAM)

    contingency.dispatch_conversation.assert_awaited()
    kwargs = contingency.dispatch_conversation.await_args.kwargs
    args = contingency.dispatch_conversation.await_args.args
    system_prompt = kwargs.get("system_prompt") or (args[1] if len(args) > 1 else "")
    assert "You are Genesis." in (system_prompt or ""), (
        "a resumed turn degraded through the TRUNCATION path handed the "
        "tool-less router a prompt with no Genesis identity: "
        f"{(system_prompt or '')[:300]!r}"
    )


@pytest.mark.asyncio
async def test_a_queued_model_switch_keeps_an_effort_set_while_it_waited(loop, db):
    """A model-only switch must not write back the effort from its pre-lock snapshot:
    an /effort that committed while it waited for the session lock is kept (review
    finding: inferred effort passed as an explicit override)."""
    from genesis.cc.types import CCModel, EffortLevel

    await cc_sessions.create(
        db, id="tg-q-1", session_type="foreground", model="sonnet", effort="high",
        started_at="2026-11-18T00:00:00+00:00", last_activity_at="2026-11-18T00:00:00+00:00",
        user_id="tg-q-1", channel=str(ChannelType.TELEGRAM),
    )
    snapshot = await cc_sessions.get_by_id(db, "tg-q-1")
    await cc_sessions.update_model_effort(db, snapshot["id"], effort="max")
    applied = await loop._persist_overrides(
        snapshot, CCModel.OPUS, EffortLevel(snapshot["effort"]), effort_explicit=False,
    )
    row = await cc_sessions.get_by_id(db, snapshot["id"])
    assert (row["model"], row["effort"], applied) == ("opus", "max", EffortLevel.MAX)


@pytest.mark.asyncio
async def test_an_explicit_effort_with_a_model_switch_is_written_even_if_unchanged(loop, db):
    from genesis.cc.types import CCModel, EffortLevel

    await cc_sessions.create(
        db, id="tg-q-2", session_type="foreground", model="sonnet", effort="high",
        started_at="2026-11-18T00:00:00+00:00", last_activity_at="2026-11-18T00:00:00+00:00",
        user_id="tg-q-2", channel=str(ChannelType.TELEGRAM),
    )
    snapshot = await cc_sessions.get_by_id(db, "tg-q-2")
    explicit = EffortLevel(snapshot["effort"])
    applied = await loop._persist_overrides(
        snapshot, CCModel.OPUS, explicit, effort_explicit=True,
    )
    row = await cc_sessions.get_by_id(db, snapshot["id"])
    assert (row["model"], row["effort"], applied) == ("opus", str(explicit), explicit)


@pytest.mark.asyncio
async def test_a_switch_takes_the_configured_default_over_an_effort_set_meanwhile(loop, db, monkeypatch):
    """With a per-model default configured, a real switch applies it even over an
    /effort that landed while the switch waited (that effort was for the old model)."""
    from genesis.cc.types import CCModel, EffortLevel
    from genesis.channels import config as channel_config

    monkeypatch.setattr(
        channel_config, "_load_yaml_merged",
        lambda name: {"telegram": {"default_effort_by_model": {"opus": "medium"}}},
    )
    await cc_sessions.create(
        db, id="tg-q-3", session_type="foreground", model="sonnet", effort="high",
        started_at="2026-11-18T00:00:00+00:00", last_activity_at="2026-11-18T00:00:00+00:00",
        user_id="tg-q-3", channel=str(ChannelType.TELEGRAM),
    )
    snapshot = await cc_sessions.get_by_id(db, "tg-q-3")
    await cc_sessions.update_model_effort(db, "tg-q-3", effort="max")
    applied = await loop._persist_overrides(
        snapshot, CCModel.OPUS, EffortLevel.HIGH, effort_explicit=False,
    )
    row = await cc_sessions.get_by_id(db, "tg-q-3")
    assert (row["model"], row["effort"], applied) == ("opus", "medium", EffortLevel.MEDIUM)


@pytest.mark.asyncio
async def test_the_turn_resolves_model_and_effort_from_the_row_under_the_lock(loop, db):
    """The snapshot is read before the lock and /model, /effort write without it, so
    the turn resolves both from one re-read: an /effort set while it waited is used,
    and a /model that landed meanwhile never runs with the old model (review findings)."""
    from genesis.cc.types import CCModel, EffortLevel

    await cc_sessions.create(
        db, id="tg-q-4", session_type="foreground", model="sonnet", effort="high",
        started_at="2026-11-18T00:00:00+00:00", last_activity_at="2026-11-18T00:00:00+00:00",
        user_id="tg-q-4", channel=str(ChannelType.TELEGRAM),
    )
    snapshot = await cc_sessions.get_by_id(db, "tg-q-4")
    plain = SimpleNamespace(model_override=None, effort_override=None)
    tg = ChannelType.TELEGRAM

    await cc_sessions.update_model_effort(db, "tg-q-4", effort="max")
    fresh, model, effort = await loop._resolve_under_lock(snapshot, plain, tg)
    assert (model, effort, fresh["effort"]) == (CCModel.SONNET, EffortLevel.MAX, "max")
    assert await loop._persist_overrides(fresh, model, effort, effort_explicit=False) == "max"

    await cc_sessions.update_model_effort(db, "tg-q-4", model="opus", effort="low")
    _, model, effort = await loop._resolve_under_lock(snapshot, plain, tg)
    assert (model, effort) == (CCModel.OPUS, EffortLevel.LOW)

    explicit = SimpleNamespace(model_override=None, effort_override=EffortLevel.MEDIUM)
    _, model, effort = await loop._resolve_under_lock(snapshot, explicit, tg)
    assert (model, effort) == (CCModel.OPUS, EffortLevel.MEDIUM)
