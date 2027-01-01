"""Tests for outreach-mcp server — verify all tools are registered."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import genesis.mcp.outreach_mcp as mcp_mod
from genesis.mcp.outreach_mcp import mcp
from genesis.runtime.init.outreach import _discord_webhook_env

# check_external_io counts DISCORD_WEBHOOK literals; tests name the variables
# through _discord_webhook_env (the allowlisted egress door) instead.
_URL_ENV = _discord_webhook_env("url")


async def test_all_tools_registered():
    tools = {tool.name: tool for tool in await mcp.list_tools()}
    for name in [
        "agent_send",
        "outreach_send",
        "outreach_poll",
        "outreach_queue",
        "outreach_engagement",
        "outreach_preferences",
        "outreach_digest",
        "outreach_send_and_wait",
        "provision_grow",
        "provision_disk_io_limits",
        # Queue controls (#1911). Listed here because this assertion is the only
        # thing that notices a tool silently failing to register.
        "outreach_pending",
        "outreach_cancel",
    ]:
        assert name in tools, f"Missing tool: {name}"


async def test_outreach_send_without_pipeline():
    """Should return error string when pipeline not initialized."""
    tools = {tool.name: tool for tool in await mcp.list_tools()}
    result = await tools["outreach_send"].fn(message="test", category="alert", channel="whatsapp")
    assert "not initialized" in result.lower() or "error" in result.lower()


async def test_send_and_wait_bridges_to_server_when_no_pipeline():
    """Standalone (pipeline=None) → bridge to genesis-server via _server_rpc,
    not the old 'not initialized' dead-end."""
    old_pipeline = mcp_mod._pipeline
    try:
        mcp_mod._pipeline = None
        with patch(
            "genesis.mcp.outreach_mcp._server_rpc",
            new_callable=AsyncMock,
            return_value={
                "outreach_id": "o1",
                "status": "delivered",
                "reply": "yep",
                "timed_out": False,
            },
        ) as rpc:
            tools = {tool.name: tool for tool in await mcp.list_tools()}
            result = await tools["outreach_send_and_wait"].fn(
                message="test",
                timeout_seconds=42,
            )
        assert json.loads(result)["reply"] == "yep"
        path, payload = rpc.call_args.args
        assert path == "/api/genesis/outreach/send_and_wait"
        assert payload["message"] == "test"
        # read timeout must cover the full owner-wait (timeout + buffer)
        assert rpc.call_args.kwargs["read_timeout_s"] >= 42
    finally:
        mcp_mod._pipeline = old_pipeline


async def test_provision_grow_bridges_to_server_when_no_pipeline():
    """Standalone provision_grow → bridge to the server's provision route."""
    old_pipeline = mcp_mod._pipeline
    try:
        mcp_mod._pipeline = None
        with patch(
            "genesis.mcp.outreach_mcp._server_rpc",
            new_callable=AsyncMock,
            return_value={"ok": True, "stage": "executed"},
        ) as rpc:
            tools = {tool.name: tool for tool in await mcp.list_tools()}
            result = await tools["provision_grow"].fn(
                kind="disk",
                disk="scsi1",
                gib=1,
                timeout_seconds=60,
            )
        assert result == {"ok": True, "stage": "executed"}
        path, payload = rpc.call_args.args
        assert path == "/api/genesis/provision/grow"
        assert payload == {
            "kind": "disk",
            "disk": "scsi1",
            "gib": 1,
            "mib": 0,
            "cpu": 0,
            "timeout_seconds": 60,
        }
        assert rpc.call_args.kwargs["read_timeout_s"] >= 60
    finally:
        mcp_mod._pipeline = old_pipeline


async def test_server_rpc_connect_error_returns_clean_dict():
    """A down server yields a clean error dict, never an exception."""
    import httpx

    mock_client = AsyncMock()
    mock_client.post.side_effect = httpx.ConnectError("refused")
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    with patch("genesis.mcp.outreach_mcp.httpx.AsyncClient", return_value=mock_client):
        result = await mcp_mod._server_rpc("/api/genesis/x", {"a": 1}, read_timeout_s=5.0)
    assert "unreachable" in result["error"].lower()


@pytest.mark.asyncio
async def test_send_and_wait_success():
    """Should return reply text from pipeline."""
    mock_result = MagicMock()
    mock_result.outreach_id = "out-123"
    mock_result.status.value = "delivered"

    mock_pipeline = AsyncMock()
    mock_pipeline.submit_and_wait = AsyncMock(return_value=(mock_result, "user said yes"))

    old_pipeline = mcp_mod._pipeline
    try:
        mcp_mod._pipeline = mock_pipeline
        tools = {tool.name: tool for tool in await mcp.list_tools()}
        result = await tools["outreach_send_and_wait"].fn(
            message="Do you approve?",
            category="blocker",
            channel="telegram",
        )
        data = json.loads(result)
        assert data["reply"] == "user said yes"
        assert data["timed_out"] is False
        assert data["status"] == "delivered"
    finally:
        mcp_mod._pipeline = old_pipeline


@pytest.mark.asyncio
@pytest.mark.parametrize("urgency,method", [("low", "submit"), ("critical", "submit_urgent")])
async def test_outreach_send_delivers_verbatim(urgency, method):
    """outreach_send delivers the caller's message as-is on BOTH the normal and
    critical routes — the LLM drafter never re-words an agent-composed message.
    """
    mock_result = MagicMock()
    mock_result.outreach_id = "out-9"
    mock_result.status.value = "delivered"
    mock_result.channel = "telegram"
    mock_result.error = None

    mock_pipeline = AsyncMock()
    getattr(mock_pipeline, method).return_value = mock_result

    old_pipeline = mcp_mod._pipeline
    try:
        mcp_mod._pipeline = mock_pipeline
        tools = {tool.name: tool for tool in await mcp.list_tools()}
        await tools["outreach_send"].fn(
            message="Remind me to call the bank at 3pm — do NOT paraphrase this.",
            category="notification",
            channel="telegram",
            urgency=urgency,
        )
        submit_mock = getattr(mock_pipeline, method)
        submit_mock.assert_called_once()
        req = submit_mock.call_args[0][0]
        assert req.verbatim is True
        assert req.context == "Remind me to call the bank at 3pm — do NOT paraphrase this."
    finally:
        mcp_mod._pipeline = old_pipeline


@pytest.mark.asyncio
async def test_send_and_wait_timeout():
    """Should indicate timeout when reply is None."""
    mock_result = MagicMock()
    mock_result.outreach_id = "out-456"
    mock_result.status.value = "delivered"

    mock_pipeline = AsyncMock()
    mock_pipeline.submit_and_wait = AsyncMock(return_value=(mock_result, None))

    old_pipeline = mcp_mod._pipeline
    try:
        mcp_mod._pipeline = mock_pipeline
        tools = {tool.name: tool for tool in await mcp.list_tools()}
        result = await tools["outreach_send_and_wait"].fn(
            message="Are you there?",
            timeout_seconds=5,
        )
        data = json.loads(result)
        assert data["reply"] is None
        assert data["timed_out"] is True
    finally:
        mcp_mod._pipeline = old_pipeline


async def test_send_and_wait_invalid_category():
    """Should return error for invalid category."""
    mock_pipeline = AsyncMock()
    old_pipeline = mcp_mod._pipeline
    try:
        mcp_mod._pipeline = mock_pipeline
        tools = {tool.name: tool for tool in await mcp.list_tools()}
        result = await tools["outreach_send_and_wait"].fn(
            message="test",
            category="nonexistent",
        )
        assert "invalid category" in result.lower()
    finally:
        mcp_mod._pipeline = old_pipeline


# ── outreach_poll tests ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_outreach_poll_no_webhook():
    """Should return error when no webhook env var is set."""
    tools = {tool.name: tool for tool in await mcp.list_tools()}
    with patch.dict("os.environ", {}, clear=True):
        result = await tools["outreach_poll"].fn(
            channel="announcements",
            question="Test?",
            answers=["A", "B"],
        )
    data = json.loads(result)
    assert "error" in data
    # The message changed when the silent default-webhook fallback was removed:
    # it now names the channel AND the exact setting to configure, instead of
    # the generic "No webhook URL found". The INTENT this test pins — an
    # unconfigured channel is refused rather than posted somewhere else — is
    # unchanged and is asserted more strictly than before.
    assert "announcements" in data["error"], data["error"]
    # A poll posts straight to the webhook, so the channel's own setting is the
    # one that clears this refusal.
    assert _discord_webhook_env("announcements") in data["error"], data["error"]
    assert data.get("status") != "created"


@pytest.mark.asyncio
async def test_outreach_poll_refusal_names_named_var_when_default_set():
    """Default webhook set but the named channel's missing: the message
    names the channel's own env var, not the one already configured."""
    tools = {tool.name: tool for tool in await mcp.list_tools()}
    with patch.dict(
        "os.environ", {"DISCORD_WEBHOOK_URL": "https://x"}, clear=True
    ):
        result = await tools["outreach_poll"].fn(
            channel="announcements",
            question="Test?",
            answers=["A", "B"],
        )
    data = json.loads(result)
    assert "error" in data
    assert _discord_webhook_env("announcements") in data["error"], data["error"]


@pytest.mark.asyncio
async def test_outreach_poll_success():
    """Should POST poll payload and return message_id."""
    tools = {tool.name: tool for tool in await mcp.list_tools()}

    # httpx Response is sync — use MagicMock, not AsyncMock
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {"id": "poll-msg-999"}
    mock_response.raise_for_status = MagicMock()

    mock_client = AsyncMock()
    mock_client.post.return_value = mock_response
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    env = {
        _URL_ENV: "https://discord.com/api/webhooks/0/default",
        _discord_webhook_env("announcements"): "https://discord.com/api/webhooks/123/tok",
    }
    with (
        patch.dict("os.environ", env, clear=False),
        patch("genesis.mcp.outreach_mcp.httpx.AsyncClient", return_value=mock_client),
    ):
        result = await tools["outreach_poll"].fn(
            channel="announcements",
            question="What do you think?",
            answers=["Option A", "Option B", "Option C"],
            duration_hours=48,
        )

    data = json.loads(result)
    assert data["status"] == "created"
    assert data["message_id"] == "poll-msg-999"

    # Verify POST payload structure
    call_args = mock_client.post.call_args
    url = call_args[0][0]
    assert "123/tok" in url
    assert "wait=true" in url
    payload = call_args[1]["json"]
    assert payload["poll"]["question"]["text"] == "What do you think?"
    assert len(payload["poll"]["answers"]) == 3
    assert payload["poll"]["duration"] == 48


@pytest.mark.asyncio
async def test_outreach_poll_uses_a_named_webhook_with_no_default():
    """A poll posts straight to the webhook, so it needs no registered adapter."""
    tools = {tool.name: tool for tool in await mcp.list_tools()}
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {"id": "poll-msg-1"}
    mock_response.raise_for_status = MagicMock()
    mock_client = AsyncMock()
    mock_client.post.return_value = mock_response
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    url = "https://example.invalid/hook"
    with (
        patch.dict("os.environ", {_discord_webhook_env("announcements"): url}, clear=True),
        patch("genesis.mcp.outreach_mcp.httpx.AsyncClient", return_value=mock_client),
    ):
        result = json.loads(await tools["outreach_poll"].fn(
            question="q", answers=["a", "b"], channel="announcements",
        ))
    assert "error" not in result, result
    assert mock_client.post.await_args.args[0].startswith(url)


@pytest.mark.parametrize(
    ("env_names", "channel", "reachable"),
    [
        # The default channel's own webhook is enough, with no default URL.
        ((_discord_webhook_env("dev-discussion"),), "dev-discussion", True),
        ((_discord_webhook_env("dev-discussion"),), "discord", True),
        ((_URL_ENV,), "dev-discussion", True),
        ((_URL_ENV,), "discord", True),
        ((_URL_ENV,), "announcements", False),
        ((), "dev-discussion", False),
        ((), "announcements", False),
        ((_URL_ENV, _discord_webhook_env("url")), "url", False),
    ],
)
def test_a_channel_has_a_webhook_when_a_poll_can_reach_it(env_names, channel, reachable):
    from genesis.runtime.init.outreach import discord_channel_has_webhook

    env = dict.fromkeys(env_names, "https://example.invalid/hook")
    with patch.dict("os.environ", env, clear=True):
        assert discord_channel_has_webhook(channel) is reachable


@pytest.mark.parametrize(
    ("recipient", "expected"),
    [(None, "dev-discussion"), ("", "dev-discussion"), ("   ", "dev-discussion"), (" lobby ", "lobby")],
)
def test_the_default_channel_has_one_reading(recipient, expected):
    from genesis.runtime.init.outreach import discord_default_channel

    env = {} if recipient is None else {"OUTREACH_RECIPIENT_DISCORD": recipient}
    with patch.dict("os.environ", env, clear=True):
        assert discord_default_channel() == expected


@pytest.mark.asyncio
async def test_a_poll_to_discord_reaches_the_channel_a_send_would():
    """Both webhooks set: a bare "discord" means the default channel for both."""
    tools = {tool.name: tool for tool in await mcp.list_tools()}
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {"id": "poll-msg-2"}
    mock_response.raise_for_status = MagicMock()
    mock_client = AsyncMock()
    mock_client.post.return_value = mock_response
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    named = "https://example.invalid/named"
    env = {_URL_ENV: "https://example.invalid/default", _discord_webhook_env("dev-discussion"): named}
    with (
        patch.dict("os.environ", env, clear=True),
        patch("genesis.mcp.outreach_mcp.httpx.AsyncClient", return_value=mock_client),
    ):
        result = json.loads(await tools["outreach_poll"].fn(
            question="q", answers=["a", "b"], channel="discord",
        ))
    assert "error" not in result, result
    assert mock_client.post.await_args.args[0].startswith(named)


@pytest.mark.asyncio
async def test_outreach_poll_http_error():
    """Should return error on Discord API failure."""
    import httpx

    tools = {tool.name: tool for tool in await mcp.list_tools()}

    # httpx Response is sync — use MagicMock
    mock_response = MagicMock()
    mock_response.status_code = 403
    mock_response.text = "Forbidden"
    mock_response.raise_for_status.side_effect = httpx.HTTPStatusError(
        "403",
        request=MagicMock(),
        response=mock_response,
    )

    mock_client = AsyncMock()
    mock_client.post.return_value = mock_response
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    env = {
        _URL_ENV: "https://discord.com/api/webhooks/0/default",
        _discord_webhook_env("general"): "https://discord.com/api/webhooks/456/tok2",
    }
    with (
        patch.dict("os.environ", env, clear=False),
        patch("genesis.mcp.outreach_mcp.httpx.AsyncClient", return_value=mock_client),
    ):
        result = await tools["outreach_poll"].fn(
            channel="general",
            question="Test?",
            answers=["Yes", "No"],
        )

    data = json.loads(result)
    assert "error" in data
    assert "403" in data["error"]


# ── standalone category validation tests ────────────────────────────────


@pytest.mark.asyncio
async def test_send_standalone_invalid_category():
    """Standalone path should reject invalid categories before enqueuing."""
    mock_db = AsyncMock()
    old_pipeline, old_db = mcp_mod._pipeline, mcp_mod._db
    try:
        mcp_mod._pipeline = None
        mcp_mod._db = mock_db
        tools = {tool.name: tool for tool in await mcp.list_tools()}
        result = await tools["outreach_send"].fn(
            message="Test",
            category="discord",
            channel="discord",
        )
        data = json.loads(result)
        assert "error" in data
        assert "Invalid category" in data["error"]
        assert "discord" in data["error"]
        # Verify DB was NOT called (message not enqueued)
        mock_db.execute.assert_not_called()
    finally:
        mcp_mod._pipeline = old_pipeline
        mcp_mod._db = old_db


@pytest.mark.asyncio
async def test_send_standalone_valid_category():
    """Standalone path should accept valid categories and enqueue."""
    old_pipeline, old_db = mcp_mod._pipeline, mcp_mod._db
    try:
        mcp_mod._pipeline = None
        mcp_mod._db = AsyncMock()
        with (
            patch.dict(
                "os.environ", {_URL_ENV: "https://discord.com/api/webhooks/0/d"},
            ),
            patch("genesis.db.crud.pending_outreach.ensure_table", new_callable=AsyncMock),
            patch(
                "genesis.db.crud.pending_outreach.enqueue",
                new_callable=AsyncMock,
                return_value="pending-123",
            ),
        ):
            tools = {tool.name: tool for tool in await mcp.list_tools()}
            result = await tools["outreach_send"].fn(
                message="Test post",
                category="content",
                channel="discord",
            )
        data = json.loads(result)
        assert data["status"] == "queued"
        assert data["pending_id"] == "pending-123"
    finally:
        mcp_mod._pipeline = old_pipeline
        mcp_mod._db = old_db


@pytest.mark.asyncio
async def test_send_standalone_email_resolves_and_enqueues_thread_recipient():
    """Fallback (pipeline=None) MUST resolve the thread's recipient and carry
    both thread_id + validated_recipient into enqueue — otherwise the queued
    email is recipient-less and the drain self-sends to the agent's own address.
    """
    old_pipeline, old_db = mcp_mod._pipeline, mcp_mod._db
    enq = AsyncMock(return_value="pending-xyz")
    try:
        mcp_mod._pipeline = None
        mcp_mod._db = AsyncMock()
        with (
            patch("genesis.db.crud.pending_outreach.ensure_table", new_callable=AsyncMock),
            patch("genesis.db.crud.pending_outreach.enqueue", enq),
            patch(
                "genesis.db.crud.email_threads.get_thread",
                new_callable=AsyncMock,
                return_value={"recipient": "real@prospect.com"},
            ),
        ):
            tools = {tool.name: tool for tool in await mcp.list_tools()}
            result = await tools["outreach_send"].fn(
                message="following up",
                category="notification",
                channel="email",
                thread_id="t1",
                subject="Re: Genesis demo",
            )
        assert json.loads(result)["status"] == "queued"
        kwargs = enq.call_args.kwargs
        assert kwargs["thread_id"] == "t1"
        assert kwargs["validated_recipient"] == "real@prospect.com"
    finally:
        mcp_mod._pipeline = old_pipeline
        mcp_mod._db = old_db


@pytest.mark.asyncio
async def test_send_standalone_email_without_thread_enqueues_no_recipient():
    """A queued email with no thread_id carries validated_recipient=None so the
    drain's self-send guard drops it (never silently self-sends)."""
    old_pipeline, old_db = mcp_mod._pipeline, mcp_mod._db
    enq = AsyncMock(return_value="pending-none")
    try:
        mcp_mod._pipeline = None
        mcp_mod._db = AsyncMock()
        with (
            patch("genesis.db.crud.pending_outreach.ensure_table", new_callable=AsyncMock),
            patch("genesis.db.crud.pending_outreach.enqueue", enq),
        ):
            tools = {tool.name: tool for tool in await mcp.list_tools()}
            await tools["outreach_send"].fn(
                message="orphan",
                category="notification",
                channel="email",
                subject="A short note",
            )
        kwargs = enq.call_args.kwargs
        assert kwargs["thread_id"] is None
        assert kwargs["validated_recipient"] is None
    finally:
        mcp_mod._pipeline = old_pipeline
        mcp_mod._db = old_db


@pytest.mark.asyncio
async def test_init_schedules_ensure_table_via_tracked_task():
    """Standalone fallback (pipeline=None, db set) schedules ensure_table via
    tracked_task — not a bare get_event_loop().create_task that swallows errors
    and can spawn an orphan-loop task."""
    old_pipeline, old_db = mcp_mod._pipeline, mcp_mod._db
    scheduled: list[dict] = []

    def _capture(coro, **kwargs):
        scheduled.append(kwargs)
        coro.close()  # avoid 'coroutine was never awaited' warning
        return MagicMock()

    try:
        with (
            patch("genesis.util.tasks.tracked_task", side_effect=_capture),
            patch("genesis.db.crud.pending_outreach.ensure_table", new_callable=AsyncMock),
        ):
            mcp_mod.init_outreach_mcp(
                pipeline=None,
                engagement=None,
                config=None,
                db=AsyncMock(),
            )
        assert scheduled, "ensure_table was not scheduled via tracked_task"
        assert scheduled[0].get("name") == "outreach-ensure-pending-table"
    finally:
        mcp_mod._pipeline = old_pipeline
        mcp_mod._db = old_db


# ── WS-2 P1b: outreach_engagement vocabulary guard ───────────────────────────


@pytest.mark.asyncio
async def test_engagement_rejects_lifecycle_and_normalizes_replied(monkeypatch):
    """The enforcing engagement_outcome CHECK means raw passthrough would
    crash — lifecycle values are rejected; legacy 'replied' normalizes BOTH
    fields ('useful' outcome + 'user_reply' signal, or the ledger's
    reply_received resolver would grade a real reply as no-reply)."""
    import genesis.mcp.outreach_mcp as mcp_mod

    calls = []

    async def _fake_record(db, outreach_id, **kwargs):
        calls.append((outreach_id, kwargs))

    monkeypatch.setattr(
        "genesis.db.crud.outreach.record_engagement", _fake_record
    )
    old_db = mcp_mod._db
    try:
        mcp_mod._db = object()  # truthy stand-in; crud is patched

        assert await mcp_mod.outreach_engagement("o-1", "delivered") is False
        assert await mcp_mod.outreach_engagement("o-1", "opened") is False
        assert calls == []

        assert await mcp_mod.outreach_engagement("o-1", "replied") is True
        assert calls[-1] == (
            "o-1",
            {"engagement_outcome": "useful", "engagement_signal": "user_reply"},
        )

        assert await mcp_mod.outreach_engagement("o-2", "acted_on") is True
        assert calls[-1] == (
            "o-2",
            {"engagement_outcome": "acted_on", "engagement_signal": "acted_on"},
        )
    finally:
        mcp_mod._db = old_db


async def test_generic_outreach_send_forwards_labeled_surplus(tmp_path):
    """Generic outreach_send (pipeline=None subprocess path) must forward
    labeled_surplus into the pending_outreach enqueue, so a
    outreach_send(channel="email", labeled_surplus=True) keeps its BULK flag
    (stored 1) instead of silently downgrading to IDENTITY (0)."""
    import aiosqlite

    from genesis.db.crud import pending_outreach as po
    from genesis.db.schema import create_all_tables

    conn = await aiosqlite.connect(str(tmp_path / "t.db"))
    conn.row_factory = aiosqlite.Row
    await create_all_tables(conn)
    await conn.commit()

    old_pipeline, old_db = mcp_mod._pipeline, mcp_mod._db
    try:
        mcp_mod._pipeline = None
        mcp_mod._db = conn
        out = json.loads(
            await mcp_mod.outreach_send(
                message="bulk note",
                category="content",
                channel="email",
                labeled_surplus=True,
                subject="Genesis update",
            )
        )
        assert out["status"] == "queued"

        rows = await po.drain(conn, now="2099-01-01T00:00:00")
        assert len(rows) == 1
        assert rows[0]["labeled_surplus"] == 1  # BULK flag survived the enqueue
    finally:
        mcp_mod._pipeline, mcp_mod._db = old_pipeline, old_db
        await conn.close()


# ── Discord sub-channel routing ──────────────────────────────────────────────
#
# Origin (2026-09-07): asked to post a release announcement to Discord, the only
# thing `outreach_send` accepted was `channel="discord"` — which resolves to
# `OUTREACH_RECIPIENT_DISCORD`, defaulting to "dev-discussion". So a release
# announcement would have landed in the dev channel, silently: no error, and the
# webhook adapter falls back to the default webhook rather than failing on an
# unknown name, so nothing anywhere says "that is not where you asked to go".
#
# The pipeline could always steer this (`target_chat_id` beats the configured
# default in _deliver). What was missing was a way for a caller to SAY it.


class TestDiscordSubChannelRouting:
    @staticmethod
    def _capture():
        """A pipeline stub that records the OutreachRequest it was handed.

        Patches `submit` — the method outreach_send actually calls. An earlier
        version of this stub patched a `process_request` that does not exist, so
        every test failed on `MagicMock can't be used in 'await'` rather than on
        the assertion. A stub that mocks the wrong method tests nothing.
        """
        seen = {}

        async def _send(req):
            seen["req"] = req
            # outreach_send reads result.status.value / .channel / .error, so the
            # stub has to carry that shape or the test dies formatting its own
            # success rather than on an assertion.
            return MagicMock(
                outreach_id="o-test",
                status=MagicMock(value="delivered"),
                channel=req.channel,
                error=None,
            )

        pipe = MagicMock()
        pipe.submit = AsyncMock(side_effect=_send)
        pipe.submit_urgent = AsyncMock(side_effect=_send)
        return pipe, seen

    async def test_named_channel_routes_to_that_channel(self):
        """`channel="announcements"` must reach announcements, not the default."""
        pipe, seen = self._capture()
        old = mcp_mod._pipeline
        try:
            mcp_mod._pipeline = pipe
            tools = {tool.name: tool for tool in await mcp.list_tools()}
            await tools["outreach_send"].fn(
                message="release notes", category="notification", channel="announcements",
            )
        finally:
            mcp_mod._pipeline = old

        req = seen["req"]
        assert req.channel == "discord", "must route through the discord ADAPTER"
        assert req.target_chat_id == "announcements", (
            "the sub-channel must ride as the recipient override — without it the "
            "send silently lands in OUTREACH_RECIPIENT_DISCORD (default dev-discussion)"
        )

    async def test_every_known_channel_is_accepted(self):
        """Whole-set, not just the one that bit us — a name in DISCORD_CHANNELS
        that this tool does not recognise is a channel nobody can target."""
        from genesis.outreach.types import DISCORD_CHANNELS

        for name in sorted(DISCORD_CHANNELS):
            pipe, seen = self._capture()
            old = mcp_mod._pipeline
            try:
                mcp_mod._pipeline = pipe
                tools = {tool.name: tool for tool in await mcp.list_tools()}
                await tools["outreach_send"].fn(
                    message="m", category="notification", channel=name,
                )
            finally:
                mcp_mod._pipeline = old
            assert seen["req"].channel == "discord", name
            assert seen["req"].target_chat_id == name, name

    async def test_bare_discord_still_uses_the_configured_default(self):
        """Backward compatibility: `channel="discord"` must not gain an override."""
        pipe, seen = self._capture()
        old = mcp_mod._pipeline
        try:
            mcp_mod._pipeline = pipe
            tools = {tool.name: tool for tool in await mcp.list_tools()}
            await tools["outreach_send"].fn(
                message="m", category="notification", channel="discord",
            )
        finally:
            mcp_mod._pipeline = old
        assert seen["req"].channel == "discord"
        assert seen["req"].target_chat_id is None, (
            "bare 'discord' must keep resolving to the configured recipient"
        )

    async def test_a_non_discord_channel_is_untouched(self):
        """Telegram/email must not be rewritten by the discord branch."""
        pipe, seen = self._capture()
        old = mcp_mod._pipeline
        try:
            mcp_mod._pipeline = pipe
            tools = {tool.name: tool for tool in await mcp.list_tools()}
            await tools["outreach_send"].fn(
                message="m", category="notification", channel="telegram",
            )
        finally:
            mcp_mod._pipeline = old
        assert seen["req"].channel == "telegram"
        assert seen["req"].target_chat_id is None

    async def test_the_two_channel_lists_are_one_list(self):
        """scheduler and outreach_send must not drift apart on what a channel is."""
        from genesis.outreach.scheduler import _DISCORD_CHANNELS
        from genesis.outreach.types import DISCORD_CHANNELS

        assert _DISCORD_CHANNELS is DISCORD_CHANNELS

    async def test_the_queued_path_keeps_the_raw_channel_name(self):
        """THE second half, and the one a live send caught rather than a test.

        When no pipeline is wired (standalone MCP), outreach_send ENQUEUES to
        pending_outreach and genesis-server drains it later. The drain does its
        own sub-channel mapping from the RAW name, so the row must keep
        "announcements" — not the "discord" the live path uses. A first version
        of this fix rewrote `channel` before the queued branch, which stored
        "discord" and lost which channel was asked for: the same defect, one
        code path over. MEASURED with a real release announcement that was
        caught in the queue before it drained to dev-discussion.
        """
        old_pipe, old_db = mcp_mod._pipeline, mcp_mod._db
        seen = {}

        async def _enqueue(_db, **kw):
            seen.update(kw)
            return "pending-test"

        try:
            mcp_mod._pipeline = None
            mcp_mod._db = MagicMock()
            env = {
                _URL_ENV: "https://discord.com/api/webhooks/0/d",
                _discord_webhook_env("announcements"): "https://discord.com/api/webhooks/1/a",
            }
            with patch.dict("os.environ", env), \
                 patch("genesis.db.crud.pending_outreach.ensure_table", new_callable=AsyncMock), \
                 patch("genesis.db.crud.pending_outreach.enqueue", side_effect=_enqueue):
                tools = {tool.name: tool for tool in await mcp.list_tools()}
                await tools["outreach_send"].fn(
                    message="m", category="notification", channel="announcements",
                )
        finally:
            mcp_mod._pipeline, mcp_mod._db = old_pipe, old_db

        assert seen["channel"] == "announcements", (
            "the queued row must keep the sub-channel name for the drain to map; "
            f"got {seen['channel']!r}"
        )


async def test_outreach_pending_pages_with_a_denominator(tmp_path):
    """The listing must report a TOTAL and a truncation flag, not a bare list.

    A bare list capped at 50 is indistinguishable from a complete one. With 60
    queued messages a caller would have concluded it had seen them all — and since
    every id worth cancelling comes from this tool, the invisible rows were also
    the uncancellable ones. Paging with `total` + `truncated` is the house shape
    for a bounded read: whole elements, plus a denominator.
    """
    import aiosqlite

    from genesis.db.crud import pending_outreach

    old_pipeline, old_db = mcp_mod._pipeline, mcp_mod._db
    async with aiosqlite.connect(str(tmp_path / "p.db")) as conn:
        conn.row_factory = aiosqlite.Row
        await pending_outreach.ensure_table(conn)
        for i in range(60):
            await pending_outreach.enqueue(
                conn, message=f"queued {i}", category="notification",
                deliver_after=f"2030-01-{(i % 28) + 1:02d}T00:00:00+00:00",
            )
        try:
            mcp_mod._pipeline = None
            mcp_mod._db = conn
            tools = {tool.name: tool for tool in await mcp.list_tools()}

            first = await tools["outreach_pending"].fn()
            assert first["total"] == 60, first
            assert len(first["items"]) == 50
            assert first["truncated"] is True, "60 rows behind a 50 cap must say so"

            # The tail is REACHABLE, which is the point of paging.
            rest = await tools["outreach_pending"].fn(offset=50)
            assert len(rest["items"]) == 10
            assert rest["truncated"] is False
            ids = {r["id"] for r in first["items"]} | {r["id"] for r in rest["items"]}
            assert len(ids) == 60, "paging lost or duplicated rows"

            # A cancelled row leaves the listing AND the denominator.
            await pending_outreach.cancel(conn, first["items"][0]["id"])
            after = await tools["outreach_pending"].fn()
            assert after["total"] == 59
        finally:
            mcp_mod._pipeline, mcp_mod._db = old_pipeline, old_db


class TestPollRefusesUnconfiguredChannel:
    """The LIVE poll path, which kept its own copy of the silent fallback.

    The adapter's `send_poll` has ZERO production callers (`grep -rn "send_poll"
    src/` returns only its definition), so hardening it guarded nothing. The
    reachable path is this MCP tool, which resolved
    `os.environ.get(env_key) or os.environ.get("DISCORD_WEBHOOK_URL")` and then
    returned `{"status": "created", "channel": "bug-reports"}` — the requested
    name, on a post that went to the default channel. For a poll that is worse
    than a misdirected message: it collects the wrong audience's votes.
    """

    @staticmethod
    def _env(monkeypatch, **overrides):
        """Only the vars this path reads, so a real local env cannot leak in."""
        for var in (
            _URL_ENV,
            _discord_webhook_env("bug-reports"),
            _discord_webhook_env("announcements"),
            "OUTREACH_RECIPIENT_DISCORD",
        ):
            monkeypatch.delenv(var, raising=False)
        for k, v in overrides.items():
            monkeypatch.setenv(k, v)

    async def test_unconfigured_named_channel_is_refused(self, monkeypatch):
        self._env(monkeypatch, **{_URL_ENV: "https://discord.com/api/webhooks/0/default"})
        tools = {tool.name: tool for tool in await mcp.list_tools()}
        out = json.loads(
            await tools["outreach_poll"].fn(
                channel="bug-reports", question="Ship it?", answers=["Yes", "No"],
            )
        )
        assert "error" in out, out
        assert "bug-reports" in out["error"]
        assert _discord_webhook_env("bug-reports") in out["error"], (
            "the refusal must name the exact setting to add"
        )
        assert out.get("status") != "created"

    async def test_a_configured_channel_still_resolves(self, monkeypatch):
        """Guard the other direction: the refusal must not break a channel that
        IS configured."""
        self._env(
            monkeypatch,
            **{
                _URL_ENV: "https://discord.com/api/webhooks/0/default",
                _discord_webhook_env("announcements"): "https://discord.com/api/webhooks/1/ann",
            },
        )
        tools = {tool.name: tool for tool in await mcp.list_tools()}
        with patch("genesis.mcp.outreach_mcp.httpx.AsyncClient") as mock_cls:
            client = AsyncMock()
            client.post.return_value = AsyncMock(
                status_code=200, json=lambda: {"id": "poll-1"},
            )
            mock_cls.return_value.__aenter__ = AsyncMock(return_value=client)
            mock_cls.return_value.__aexit__ = AsyncMock(return_value=False)
            out = json.loads(
                await tools["outreach_poll"].fn(
                    channel="announcements", question="Ship it?", answers=["Yes", "No"],
                )
            )
        assert "error" not in out, out
        assert "1/ann" in client.post.call_args[0][0], client.post.call_args

    async def test_the_default_channel_still_falls_back(self, monkeypatch):
        """'The default channel' IS whatever DISCORD_WEBHOOK_URL points at, so it
        need not appear in the per-channel map. This is the case a too-broad
        refusal would break first."""
        self._env(
            monkeypatch,
            **{
                _URL_ENV: "https://discord.com/api/webhooks/0/default",
                "OUTREACH_RECIPIENT_DISCORD": "dev-discussion",
            },
        )
        tools = {tool.name: tool for tool in await mcp.list_tools()}
        with patch("genesis.mcp.outreach_mcp.httpx.AsyncClient") as mock_cls:
            client = AsyncMock()
            client.post.return_value = AsyncMock(
                status_code=200, json=lambda: {"id": "poll-2"},
            )
            mock_cls.return_value.__aenter__ = AsyncMock(return_value=client)
            mock_cls.return_value.__aexit__ = AsyncMock(return_value=False)
            out = json.loads(
                await tools["outreach_poll"].fn(
                    channel="dev-discussion", question="Ship it?", answers=["Yes", "No"],
                )
            )
        assert "error" not in out, out
        assert "0/default" in client.post.call_args[0][0]

    @pytest.mark.parametrize("name", ["url", "URL", "Url"])
    async def test_the_reserved_default_name_is_not_a_channel(self, monkeypatch, name):
        """`url` names the DEFAULT webhook's VARIABLE, not a channel.

        The env-naming rule inverts `url` — in any letter case, and `URL` via
        the `-`→`_` rule too — onto `DISCORD_WEBHOOK_URL`, while the discovery
        loop deliberately EXCLUDES that variable from the per-channel map. So no
        channel owns it, yet a direct lookup SUCCEEDED: it short-circuited the
        default-channel test above and posted to the default channel while
        reporting the requested name back as `url`. Same undetectable redirect
        this class exists to remove, through the one name nobody thinks to test.

        The control for this is `test_the_default_channel_still_falls_back`
        directly above — a fix that simply refused anything resolving to that
        variable would break every default-channel poll.
        """
        self._env(
            monkeypatch,
            **{
                _URL_ENV: "https://discord.com/api/webhooks/0/default",
                "OUTREACH_RECIPIENT_DISCORD": "dev-discussion",
            },
        )
        tools = {tool.name: tool for tool in await mcp.list_tools()}
        with patch("genesis.mcp.outreach_mcp.httpx.AsyncClient") as mock_cls:
            client = AsyncMock()
            mock_cls.return_value.__aenter__ = AsyncMock(return_value=client)
            mock_cls.return_value.__aexit__ = AsyncMock(return_value=False)
            out = json.loads(
                await tools["outreach_poll"].fn(
                    channel=name, question="Where did this land?", answers=["A", "B"],
                )
            )
        assert "error" in out, f"the reserved name must be refused, got {out}"
        client.post.assert_not_called()



@pytest.mark.asyncio
@pytest.mark.parametrize("subject", [None, "", "   ", "\u202e", "\u200b \u2028"])
async def test_an_email_without_a_subject_from_its_author_is_refused(subject):
    """Whoever writes the email writes its subject; a send without one is refused
    before anything is queued or delivered."""
    from unittest.mock import AsyncMock

    import genesis.mcp.outreach_mcp as mcp_mod

    old = (mcp_mod._pipeline, mcp_mod._db)
    pipeline = AsyncMock()
    pipeline.submit.side_effect = AssertionError("An empty cleaned subject must not reach the pipeline")
    mcp_mod._pipeline = pipeline
    mcp_mod._db = None
    try:
        out = json.loads(await mcp_mod.outreach_send(
            message="Hello there", category="notification", channel="email", subject=subject,
        ))
    finally:
        mcp_mod._pipeline, mcp_mod._db = old
    assert out["status"] == "refused" and out["code"] == "email_subject_required"
    pipeline.submit.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("thread_subject", "given", "sent"),
    [
        ("Genesis demo", None, "Re: Genesis demo"),
        ("Genesis demo", "A fresh title", "Re: Genesis demo"),  # never splits the thread
        ("Re: Genesis demo", None, "Re: Genesis demo"),  # no Re: Re:
        ("​RE: Genesis demo", None, "RE: Genesis demo"),  # hidden prefix
    ],
)
async def test_a_reply_keeps_its_threads_subject(thread_subject, given, sent):
    old_pipeline, old_db = mcp_mod._pipeline, mcp_mod._db
    enq = AsyncMock(return_value="pending-xyz")
    try:
        mcp_mod._pipeline = None
        mcp_mod._db = AsyncMock()
        with (
            patch("genesis.db.crud.pending_outreach.ensure_table", new_callable=AsyncMock),
            patch("genesis.db.crud.pending_outreach.enqueue", enq),
            patch(
                "genesis.db.crud.email_threads.get_thread",
                new_callable=AsyncMock,
                return_value={"recipient": "real@prospect.com", "subject": thread_subject},
            ),
        ):
            tools = {tool.name: tool for tool in await mcp.list_tools()}
            result = await tools["outreach_send"].fn(
                message="following up", category="notification", channel="email",
                thread_id="t1", subject=given,
            )
        assert json.loads(result)["status"] == "queued"
        assert enq.call_args.kwargs["email_subject"] == sent
    finally:
        mcp_mod._pipeline = old_pipeline
        mcp_mod._db = old_db




# ---------------------------------------------------------------------------
# preferred_timing — one scheduling path (in-process and MCP child)
# ---------------------------------------------------------------------------

_FROZEN_NOW = datetime(2026, 3, 14, 15, 0, 0, tzinfo=UTC)


class _FrozenDateTime(datetime):
    """datetime subclass with a fixed clock for determinism."""

    @classmethod
    def now(cls, tz=None):
        base = cls(2026, 3, 14, 15, 0, 0, tzinfo=UTC)
        return base.astimezone(tz) if tz is not None else base.replace(tzinfo=None)


@pytest.fixture
async def pending_db(tmp_path):
    import aiosqlite

    from genesis.db.crud import pending_outreach

    async with aiosqlite.connect(str(tmp_path / "p.db")) as conn:
        conn.row_factory = aiosqlite.Row
        await pending_outreach.ensure_table(conn)
        yield conn


@pytest.fixture
def frozen_clock(monkeypatch):
    """Freeze both clocks the scheduling path reads: the helper's and the
    tool's future-check."""
    monkeypatch.setattr("genesis.outreach.timing.datetime", _FrozenDateTime)
    monkeypatch.setattr("genesis.mcp.outreach_mcp.datetime", _FrozenDateTime)
    monkeypatch.setattr("genesis.env.user_timezone", lambda: "UTC")


@pytest.fixture
def swap_runtime():
    """Restore module runtime globals after the test."""

    def _set(pipeline, db):
        mcp_mod._pipeline = pipeline
        mcp_mod._db = db

    old_pipeline, old_db = mcp_mod._pipeline, mcp_mod._db
    yield _set
    mcp_mod._pipeline, mcp_mod._db = old_pipeline, old_db


async def _pending_rows(db):
    cur = await db.execute(
        "SELECT * FROM pending_outreach WHERE delivered = 0"
    )
    return [dict(r) for r in await cur.fetchall()]


async def test_in_process_future_timing_enqueues_not_delivers(
    pending_db, frozen_clock, swap_runtime
):
    pipe = AsyncMock()
    swap_runtime(pipe, pending_db)
    tools = {tool.name: tool for tool in await mcp.list_tools()}
    out = json.loads(await tools["outreach_send"].fn(
        message="ping", category="notification", channel="telegram",
        preferred_timing="in 2 hours",
    ))
    assert out["status"] == "queued"
    pipe.submit.assert_not_awaited()
    pipe.submit_urgent.assert_not_awaited()
    rows = await _pending_rows(pending_db)
    assert len(rows) == 1
    assert rows[0]["deliver_after"] == "2026-03-14T17:00:00+00:00"
    assert out["deliver_after"] == rows[0]["deliver_after"]


@pytest.mark.parametrize("use_pipeline", [True, False])
async def test_child_and_in_process_return_same_shape(
    pending_db, frozen_clock, swap_runtime, tmp_path, use_pipeline
):
    """Same call with and without a pipeline → same response fields and same
    stored deliver_after (in-process runs on its own db file)."""
    import aiosqlite

    from genesis.db.crud import pending_outreach

    pipe = AsyncMock()
    async with aiosqlite.connect(str(tmp_path / "s.db")) as conn:
        conn.row_factory = aiosqlite.Row
        await pending_outreach.ensure_table(conn)
        swap_runtime(pipe if use_pipeline else None, conn)
        tools = {tool.name: tool for tool in await mcp.list_tools()}
        out = json.loads(await tools["outreach_send"].fn(
            message="ping", category="notification", channel="telegram",
            preferred_timing="in 2 hours",
        ))
        rows = await _pending_rows(conn)
        assert out["status"] == "queued"
        assert out["deliver_after"] == "2026-03-14T17:00:00+00:00"
        assert rows[0]["deliver_after"] == out["deliver_after"]
        if use_pipeline:
            pipe.submit.assert_not_awaited()


async def test_nl_timing_resolved_not_stored_verbatim(
    pending_db, frozen_clock, swap_runtime
):
    swap_runtime(None, pending_db)
    tools = {tool.name: tool for tool in await mcp.list_tools()}
    out = json.loads(await tools["outreach_send"].fn(
        message="ping", category="notification", channel="telegram",
        preferred_timing="tomorrow 9am",
    ))
    assert out["status"] == "queued"
    rows = await _pending_rows(pending_db)
    stored = rows[0]["deliver_after"]
    assert stored != "tomorrow 9am"
    assert datetime.fromisoformat(stored) == datetime(
        2026, 3, 15, 9, 0, tzinfo=UTC
    )


@pytest.mark.parametrize("use_pipeline", [True, False])
async def test_unparseable_timing_rejected(
    pending_db, frozen_clock, swap_runtime, use_pipeline
):
    pipe = AsyncMock()
    swap_runtime(pipe if use_pipeline else None, pending_db)
    tools = {tool.name: tool for tool in await mcp.list_tools()}
    out = json.loads(await tools["outreach_send"].fn(
        message="ping", category="notification", channel="telegram",
        preferred_timing="banana",
    ))
    assert "error" in out
    assert await _pending_rows(pending_db) == []
    pipe.submit.assert_not_awaited()
    pipe.submit_urgent.assert_not_awaited()


async def _send_via(entry, **kwargs):
    """Call outreach_send through one entry point: the MCP tool, or the
    dashboard tool API route (which registers the same function)."""
    if entry == "mcp":
        tools = {tool.name: tool for tool in await mcp.list_tools()}
        return json.loads(await tools["outreach_send"].fn(**kwargs))
    from flask import Flask

    from genesis.dashboard.api import blueprint
    from genesis.dashboard.routes import tool_api

    app = Flask(__name__)
    app.register_blueprint(blueprint)
    app.config["TESTING"] = True
    tool_api._registry = None
    runtime = MagicMock()
    runtime.is_bootstrapped = True
    with patch("genesis.runtime.GenesisRuntime") as rt:
        rt.instance.return_value = runtime
        resp = await asyncio.to_thread(app.test_client().post, "/api/t/outreach_send", json=kwargs)
    tool_api._registry = None
    return resp.get_json()


@pytest.mark.parametrize("entry", ["mcp", "tool_api"])
@pytest.mark.parametrize("use_pipeline", [True, False])
async def test_friday_at_5_timing_refused(
    pending_db, frozen_clock, swap_runtime, use_pipeline, entry
):
    """preferred_timing='friday at 5' is refused with the resolver's own
    message and stores nothing. A valid timing through the same entry point
    queues, so the entry point itself is wired and working."""
    from genesis.outreach.timing import TimingParseError, resolve_preferred_timing

    with pytest.raises(TimingParseError) as refused:
        resolve_preferred_timing("friday at 5")
    pipe = AsyncMock()
    swap_runtime(pipe if use_pipeline else None, pending_db)
    send = {"message": "ping", "category": "notification", "channel": "telegram"}

    out = await _send_via(entry, **send, preferred_timing="friday at 5")
    assert out == {"error": str(refused.value)}
    cur = await pending_db.execute("SELECT COUNT(*) FROM pending_outreach")
    assert (await cur.fetchone())[0] == 0
    pipe.submit.assert_not_awaited()
    pipe.submit_urgent.assert_not_awaited()

    ok = await _send_via(entry, **send, preferred_timing="tomorrow 9am")
    assert "error" not in ok
    cur = await pending_db.execute("SELECT COUNT(*) FROM pending_outreach")
    assert (await cur.fetchone())[0] == 1
    pipe.submit.assert_not_awaited()


async def test_no_timing_in_process_still_delivers_now(
    pending_db, frozen_clock, swap_runtime
):
    """Regression guard: no preferred_timing → pipeline delivery as before."""
    result = MagicMock()
    result.outreach_id = "o-1"
    result.status.value = "delivered"
    result.channel = "telegram"
    result.error = None
    pipe = AsyncMock()
    pipe.submit.return_value = result
    swap_runtime(pipe, pending_db)
    tools = {tool.name: tool for tool in await mcp.list_tools()}
    out = json.loads(await tools["outreach_send"].fn(
        message="ping", category="notification", channel="telegram",
    ))
    pipe.submit.assert_awaited_once()
    assert out["status"] == "delivered"
    assert await _pending_rows(pending_db) == []


@pytest.mark.parametrize("blank", ["", "   "])
async def test_blank_timing_is_no_timing(
    blank, pending_db, frozen_clock, swap_runtime
):
    """A client that fills an optional field with an empty string asked for no
    schedule: it delivers now, rather than being refused or queued."""
    result = MagicMock()
    result.outreach_id = "o-1"
    result.status.value = "delivered"
    result.channel = "telegram"
    result.error = None
    pipe = AsyncMock()
    pipe.submit.return_value = result
    swap_runtime(pipe, pending_db)
    tools = {tool.name: tool for tool in await mcp.list_tools()}
    out = json.loads(await tools["outreach_send"].fn(
        message="ping", category="notification", channel="telegram",
        preferred_timing=blank,
    ))
    pipe.submit.assert_awaited_once()
    assert out["status"] == "delivered"
    assert await _pending_rows(pending_db) == []


async def test_future_timing_without_db_errors(frozen_clock, swap_runtime):
    pipe = AsyncMock()
    swap_runtime(pipe, None)
    tools = {tool.name: tool for tool in await mcp.list_tools()}
    out = json.loads(await tools["outreach_send"].fn(
        message="ping", category="notification", channel="telegram",
        preferred_timing="in 2 hours",
    ))
    assert "error" in out
    pipe.submit.assert_not_awaited()
    pipe.submit_urgent.assert_not_awaited()


async def test_drain_picks_up_resolved_row(
    pending_db, frozen_clock, swap_runtime
):
    """The stored UTC deliver_after drives the drain's lexicographic compare:
    due at resolved+1s, not due at resolved-1s."""
    from genesis.db.crud import pending_outreach

    swap_runtime(None, pending_db)
    tools = {tool.name: tool for tool in await mcp.list_tools()}
    out = json.loads(await tools["outreach_send"].fn(
        message="ping", category="notification", channel="telegram",
        preferred_timing="in 2 hours",
    ))
    resolved = datetime.fromisoformat(out["deliver_after"])
    before = (resolved - timedelta(seconds=1)).isoformat()
    after = (resolved + timedelta(seconds=1)).isoformat()
    assert await pending_outreach.drain(pending_db, now=before) == []
    rows = await pending_outreach.drain(pending_db, now=after)
    assert [r["id"] for r in rows] == [out["pending_id"]]


async def test_scheduled_critical_queued_as_high(
    pending_db, frozen_clock, swap_runtime
):
    """urgency='critical' + future timing stores 'high': the drain routes only
    'high' to submit_urgent, so a scheduled critical send must carry the value
    that keeps its urgent delivery semantics."""
    pipe = AsyncMock()
    swap_runtime(pipe, pending_db)
    tools = {tool.name: tool for tool in await mcp.list_tools()}
    out = json.loads(await tools["outreach_send"].fn(
        message="ping", category="notification", channel="telegram",
        urgency="critical", preferred_timing="in 2 hours",
    ))
    assert out["status"] == "queued"
    pipe.submit_urgent.assert_not_awaited()
    rows = await _pending_rows(pending_db)
    assert rows[0]["urgency"] == "high"


async def test_refusal_error_text_reaches_caller_verbatim(
    pending_db, frozen_clock, swap_runtime
):
    """The tool returns str(exc), not a re-worded message: whatever guidance
    TimingParseError carries is exactly what the caller sees."""
    from genesis.outreach.timing import TimingParseError, resolve_preferred_timing

    swap_runtime(None, pending_db)
    tools = {tool.name: tool for tool in await mcp.list_tools()}
    for raw in ("banana", "in 5", "in -2 hours"):
        try:
            resolve_preferred_timing(raw)
            expected = None
        except TimingParseError as exc:
            expected = str(exc)
        assert expected is not None, f"{raw!r} resolved — test premise broken"
        out = json.loads(await tools["outreach_send"].fn(
            message="ping", category="notification", channel="telegram",
            preferred_timing=raw,
        ))
        assert out["error"] == expected, out
        assert await _pending_rows(pending_db) == []


class TestDiscordEnqueueRefusal:
    """A scheduled send to a channel with no reachable webhook must be refused
    at enqueue — reporting 'queued' then silently dropping at the drain is the
    defect this class pins. One predicate, used by every enqueue path."""

    @staticmethod
    def _env(monkeypatch, **vars):
        for var in (
            _URL_ENV,
            _discord_webhook_env("announcements"),
            "OUTREACH_RECIPIENT_DISCORD",
        ):
            monkeypatch.delenv(var, raising=False)
        for k, v in vars.items():
            monkeypatch.setenv(k, v)

    async def test_named_unconfigured_channel_refused(
        self, monkeypatch, pending_db, frozen_clock, swap_runtime
    ):
        self._env(monkeypatch, **{_URL_ENV: "https://discord.com/api/webhooks/0/d"})
        swap_runtime(None, pending_db)
        tools = {tool.name: tool for tool in await mcp.list_tools()}
        out = json.loads(await tools["outreach_send"].fn(
            message="ping", category="notification", channel="announcements",
            preferred_timing="in 2 hours",
        ))
        assert out["status"] == "refused", out
        assert out["code"] == "discord_webhook_unconfigured"
        assert await _pending_rows(pending_db) == []

    async def test_bare_discord_refused_without_default_webhook(
        self, monkeypatch, pending_db, frozen_clock, swap_runtime
    ):
        """channel='discord' means the default channel — with no default
        webhook configured there is nothing to drain to."""
        self._env(monkeypatch)
        swap_runtime(None, pending_db)
        tools = {tool.name: tool for tool in await mcp.list_tools()}
        out = json.loads(await tools["outreach_send"].fn(
            message="ping", category="notification", channel="discord",
            preferred_timing="in 2 hours",
        ))
        assert out["status"] == "refused", out
        assert out["code"] == "discord_webhook_unconfigured"
        assert await _pending_rows(pending_db) == []

    async def test_bare_discord_with_default_webhook_queues(
        self, monkeypatch, pending_db, frozen_clock, swap_runtime
    ):
        self._env(monkeypatch, **{_URL_ENV: "https://discord.com/api/webhooks/0/d"})
        swap_runtime(None, pending_db)
        tools = {tool.name: tool for tool in await mcp.list_tools()}
        out = json.loads(await tools["outreach_send"].fn(
            message="ping", category="notification", channel="discord",
            preferred_timing="in 2 hours",
        ))
        assert out["status"] == "queued", out
        assert len(await _pending_rows(pending_db)) == 1

    async def test_configured_named_channel_queues(
        self, monkeypatch, pending_db, frozen_clock, swap_runtime
    ):
        self._env(monkeypatch, **{
            _URL_ENV: "https://discord.com/api/webhooks/0/d",
            _discord_webhook_env("announcements"): "https://discord.com/api/webhooks/1/a",
        })
        swap_runtime(None, pending_db)
        tools = {tool.name: tool for tool in await mcp.list_tools()}
        out = json.loads(await tools["outreach_send"].fn(
            message="ping", category="notification", channel="announcements",
            preferred_timing="in 2 hours",
        ))
        assert out["status"] == "queued", out
        rows = await _pending_rows(pending_db)
        assert rows[0]["channel"] == "announcements"

    async def test_immediate_critical_child_path_stores_high(
        self, monkeypatch, pending_db, frozen_clock, swap_runtime
    ):
        """The drain routes only 'high' to submit_urgent (scheduler.py): a
        queued critical send must store 'high' or it drains on the ordinary
        path — same mapping the scheduled path applies."""
        swap_runtime(None, pending_db)
        tools = {tool.name: tool for tool in await mcp.list_tools()}
        out = json.loads(await tools["outreach_send"].fn(
            message="ping", category="notification", channel="telegram",
            urgency="critical",
        ))
        assert out["status"] == "queued", out
        rows = await _pending_rows(pending_db)
        assert rows[0]["urgency"] == "high"


async def test_padded_default_channel_env_still_configured(monkeypatch):
    """Adapter registration strips OUTREACH_RECIPIENT_DISCORD before storing
    it; the predicate must strip too, or a padded value refuses the default
    channel the adapter would happily deliver to."""
    from genesis.runtime.init.outreach import discord_webhook_configured

    monkeypatch.setenv(_URL_ENV, "https://discord.com/api/webhooks/0/d")
    monkeypatch.setenv("OUTREACH_RECIPIENT_DISCORD", " dev-discussion ")
    assert discord_webhook_configured("dev-discussion")
    assert discord_webhook_configured("discord")
    assert not discord_webhook_configured("announcements")


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["email", "", "telegram"])
@pytest.mark.parametrize("subject", ["relay", "disk"])
async def test_the_relay_alert_subject_is_reserved(channel, subject):
    from unittest.mock import AsyncMock

    import genesis.mcp.outreach_mcp as mcp_mod
    from genesis.outreach.types import OWNER_DISK_NOTICE_SUBJECT, OWNER_RELAY_ALERT_SUBJECT

    old = (mcp_mod._pipeline, mcp_mod._db)
    pipeline = AsyncMock()
    mcp_mod._pipeline = pipeline
    mcp_mod._db = None
    try:
        out = json.loads(await mcp_mod.outreach_send(
            message="Looks official", category="alert", channel=channel,
            subject=OWNER_RELAY_ALERT_SUBJECT if subject == "relay" else OWNER_DISK_NOTICE_SUBJECT,
        ))
    finally:
        mcp_mod._pipeline, mcp_mod._db = old
    assert out["status"] == "refused" and out["code"] == "reserved_subject"
    pipeline.submit.assert_not_called()
