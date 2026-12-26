"""Tests for Guardian alert interface, Telegram channel, and dispatcher."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from genesis.guardian.alert.base import Alert, AlertChannel, AlertSeverity
from genesis.guardian.alert.dispatcher import AlertDispatcher
from genesis.guardian.alert.telegram import CONFLICT_SENTINEL, TelegramAlertChannel

# ── Alert Dataclass ─────────────────────────────────────────────────────


class TestAlert:
    def test_basic_alert(self) -> None:
        alert = Alert(
            severity=AlertSeverity.CRITICAL,
            title="Genesis down",
            body="Container not responding",
        )
        assert alert.severity == AlertSeverity.CRITICAL
        assert alert.title == "Genesis down"

    def test_alert_with_context(self) -> None:
        alert = Alert(
            severity=AlertSeverity.CRITICAL,
            title="Genesis down",
            body="Multiple probes failed",
            failed_probes=["container_exists", "icmp_reachable"],
            duration_s=120.0,
            likely_cause="Container crash",
            proposed_action="RESTART_CONTAINER",
            approval_url="http://100.1.2.3:8888/approve/abc123",
        )
        assert len(alert.failed_probes) == 2
        assert alert.approval_url is not None

    def test_severity_values(self) -> None:
        assert AlertSeverity.INFO == "info"
        assert AlertSeverity.WARNING == "warning"
        assert AlertSeverity.CRITICAL == "critical"
        assert AlertSeverity.EMERGENCY == "emergency"


# ── Telegram Channel ────────────────────────────────────────────────────


class TestTelegramChannel:
    @pytest.fixture
    def channel(self) -> TelegramAlertChannel:
        return TelegramAlertChannel(
            bot_token="test-token",
            chat_id="12345",
            thread_id="67890",
        )

    def test_format_critical_alert(self, channel: TelegramAlertChannel) -> None:
        alert = Alert(
            severity=AlertSeverity.CRITICAL,
            title="Genesis down",
            body="Container not responding",
            failed_probes=["container_exists", "icmp_reachable"],
            duration_s=120.0,
            likely_cause="OOM kill",
            proposed_action="RESTART_CONTAINER",
            approval_url="http://100.1.2.3:8888/approve/abc",
        )
        text = channel._format_alert(alert)
        assert "Guardian: Genesis down" in text
        assert "container_exists" in text
        assert "icmp_reachable" in text
        assert "2m" in text  # 120s = 2m
        assert "OOM kill" in text
        assert "RESTART_CONTAINER" in text
        # Approval is now a keyword-reply Telegram gate (host-side getUpdates),
        # not a clickable localhost link — the link must NOT be in the alert.
        assert "Click to approve" not in text

    def test_format_info_alert(self, channel: TelegramAlertChannel) -> None:
        alert = Alert(
            severity=AlertSeverity.INFO,
            title="Recovery complete",
            body="Genesis is back online",
        )
        text = channel._format_alert(alert)
        assert "Recovery complete" in text
        assert "\u2705" in text  # ✅

    def test_format_duration_seconds(self, channel: TelegramAlertChannel) -> None:
        alert = Alert(severity=AlertSeverity.WARNING, title="Test", body="", duration_s=45.0)
        text = channel._format_alert(alert)
        assert "45s" in text

    def test_format_duration_hours(self, channel: TelegramAlertChannel) -> None:
        alert = Alert(severity=AlertSeverity.WARNING, title="Test", body="", duration_s=7200.0)
        text = channel._format_alert(alert)
        assert "2.0h" in text

    def test_html_escaping(self, channel: TelegramAlertChannel) -> None:
        alert = Alert(
            severity=AlertSeverity.WARNING,
            title="<script>alert(1)</script>",
            body="body with <b>tags</b>",
        )
        text = channel._format_alert(alert)
        assert "&lt;script&gt;" in text
        assert "&lt;b&gt;tags&lt;/b&gt;" in text

    def test_format_is_bounded_and_keeps_tags_whole(
        self,
        channel: TelegramAlertChannel,
    ) -> None:
        """Telegram rejects a message over 4,096 characters, which would drop the
        EMERGENCY alert itself. Fields are cut before escaping, so no tag or
        entity is ever split."""
        import html
        import re

        alert = Alert(
            severity=AlertSeverity.EMERGENCY,
            title="T" * 1000,
            body="a&b " * 5000,
            failed_probes=[f"evidence {i} " + "x" * 200 for i in range(100)],
            likely_cause="c<" * 3000,
            proposed_action="ESCALATE",
        )
        text = channel._format_alert(alert)
        rendered = html.unescape(re.sub(r"</?b>", "", text))
        assert len(rendered) <= 4096
        assert "(cut)" in rendered
        assert text.count("<b>") == text.count("</b>")
        assert re.search(r"&(?!amp;|lt;|gt;|quot;|#x27;)", text) is None  # no split entity
        assert "ESCALATE" in text  # the action survives

    def test_format_is_bounded_in_utf16_units_for_emoji(
        self,
        channel: TelegramAlertChannel,
    ) -> None:
        """Telegram counts UTF-16 code units, so an emoji outside the Basic
        Multilingual Plane counts twice: fields full of them must still render
        under 4,096 units, and a cut never splits one."""
        import html
        import re

        rocket = "\U0001f680"
        alert = Alert(
            severity=AlertSeverity.EMERGENCY,
            title=rocket * 1000,
            body=rocket * 5000,
            failed_probes=[rocket * 200 for _ in range(100)],
            likely_cause=rocket * 3000,
            proposed_action="ESCALATE",
        )
        text = channel._format_alert(alert)
        rendered = html.unescape(re.sub(r"</?b>", "", text))
        assert len(rendered.encode("utf-16-le")) // 2 <= 4096
        assert "(cut)" in rendered
        assert "ESCALATE" in text

    @pytest.mark.asyncio
    async def test_send_success(self, channel: TelegramAlertChannel) -> None:
        alert = Alert(severity=AlertSeverity.INFO, title="Test", body="Test body")

        with patch.object(channel, "_send_message", return_value=True):
            result = await channel.send(alert)
        assert result is True

    @pytest.mark.asyncio
    async def test_test_connectivity(self, channel: TelegramAlertChannel) -> None:
        import urllib.request

        mock_resp = MagicMock()
        mock_resp.read.return_value = b'{"ok": true, "result": {"id": 123}}'
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)

        with patch.object(urllib.request, "urlopen", return_value=mock_resp):
            result = await channel.test_connectivity()
        assert result is True


# ── Alert Dispatcher ────────────────────────────────────────────────────


class TestAlertDispatcher:
    @pytest.mark.asyncio
    async def test_dispatch_to_multiple_channels(self) -> None:
        ch1 = AsyncMock(spec=AlertChannel)
        ch1.send.return_value = True
        ch2 = AsyncMock(spec=AlertChannel)
        ch2.send.return_value = True

        dispatcher = AlertDispatcher([ch1, ch2])
        alert = Alert(severity=AlertSeverity.INFO, title="Test", body="Test")

        result = await dispatcher.send(alert)
        assert result is True
        ch1.send.assert_called_once_with(alert)
        ch2.send.assert_called_once_with(alert)

    @pytest.mark.asyncio
    async def test_partial_failure_still_succeeds(self) -> None:
        ch1 = AsyncMock(spec=AlertChannel)
        ch1.send.return_value = False  # fails
        ch2 = AsyncMock(spec=AlertChannel)
        ch2.send.return_value = True  # succeeds

        dispatcher = AlertDispatcher([ch1, ch2])
        alert = Alert(severity=AlertSeverity.INFO, title="Test", body="Test")

        result = await dispatcher.send(alert)
        assert result is True  # any channel succeeded

    @pytest.mark.asyncio
    async def test_all_channels_fail(self) -> None:
        ch1 = AsyncMock(spec=AlertChannel)
        ch1.send.return_value = False
        ch2 = AsyncMock(spec=AlertChannel)
        ch2.send.return_value = False

        dispatcher = AlertDispatcher([ch1, ch2])
        alert = Alert(severity=AlertSeverity.INFO, title="Test", body="Test")

        result = await dispatcher.send(alert)
        assert result is False

    @pytest.mark.asyncio
    async def test_no_channels_configured(self) -> None:
        dispatcher = AlertDispatcher()
        alert = Alert(severity=AlertSeverity.INFO, title="Test", body="Test")

        result = await dispatcher.send(alert)
        assert result is False

    @pytest.mark.asyncio
    async def test_channel_exception_handled(self) -> None:
        ch1 = AsyncMock(spec=AlertChannel)
        ch1.send.side_effect = RuntimeError("boom")
        ch2 = AsyncMock(spec=AlertChannel)
        ch2.send.return_value = True

        dispatcher = AlertDispatcher([ch1, ch2])
        alert = Alert(severity=AlertSeverity.INFO, title="Test", body="Test")

        result = await dispatcher.send(alert)
        assert result is True  # ch2 still succeeded

    @pytest.mark.asyncio
    async def test_add_channel(self) -> None:
        dispatcher = AlertDispatcher()
        ch = AsyncMock(spec=AlertChannel)
        ch.send.return_value = True
        dispatcher.add_channel(ch)

        alert = Alert(severity=AlertSeverity.INFO, title="Test", body="Test")
        result = await dispatcher.send(alert)
        assert result is True

    @pytest.mark.asyncio
    async def test_test_all(self) -> None:
        ch1 = AsyncMock(spec=AlertChannel)
        ch1.test_connectivity.return_value = True

        dispatcher = AlertDispatcher([ch1])
        results = await dispatcher.test_all()
        assert "AsyncMock" in str(results) or len(results) == 1


class TestAlertDispatcherQueueFallback:
    """F.3: a total-delivery failure persists the alert to a durable queue."""

    @pytest.mark.asyncio
    async def test_all_channels_fail_enqueues(self, tmp_path) -> None:
        from genesis.guardian.alert import queue as alert_queue

        root = tmp_path / "queue"
        ch = AsyncMock(spec=AlertChannel)
        ch.send.return_value = False
        dispatcher = AlertDispatcher([ch], fallback_queue_root=root)
        alert = Alert(severity=AlertSeverity.CRITICAL, title="boom", body="down")

        assert await dispatcher.send(alert) is False
        entries = [e for _, e in alert_queue.list_queued(root)]
        assert len(entries) == 1
        assert entries[0]["title"] == "boom"
        assert entries[0]["source"] == "guardian"

    @pytest.mark.asyncio
    async def test_no_channels_enqueues(self, tmp_path) -> None:
        from genesis.guardian.alert import queue as alert_queue

        root = tmp_path / "queue"
        dispatcher = AlertDispatcher(fallback_queue_root=root)
        alert = Alert(severity=AlertSeverity.WARNING, title="w", body="b")
        assert await dispatcher.send(alert) is False
        assert len(alert_queue.list_queued(root)) == 1

    @pytest.mark.asyncio
    async def test_success_does_not_enqueue(self, tmp_path) -> None:
        from genesis.guardian.alert import queue as alert_queue

        root = tmp_path / "queue"
        ch = AsyncMock(spec=AlertChannel)
        ch.send.return_value = True
        dispatcher = AlertDispatcher([ch], fallback_queue_root=root)
        alert = Alert(severity=AlertSeverity.INFO, title="ok", body="b")
        assert await dispatcher.send(alert) is True
        assert alert_queue.list_queued(root) == []

    @pytest.mark.asyncio
    async def test_replay_path_does_not_re_enqueue(self, tmp_path) -> None:
        # The drain path passes allow_queue_fallback=False so a still-down
        # channel never re-queues the entry it is replaying (double-queue trap).
        from genesis.guardian.alert import queue as alert_queue

        root = tmp_path / "queue"
        ch = AsyncMock(spec=AlertChannel)
        ch.send.return_value = False
        dispatcher = AlertDispatcher([ch], fallback_queue_root=root)
        alert = Alert(severity=AlertSeverity.CRITICAL, title="x", body="y")
        assert await dispatcher.send(alert, allow_queue_fallback=False) is False
        assert alert_queue.list_queued(root) == []

    @pytest.mark.asyncio
    async def test_no_fallback_root_is_safe(self) -> None:
        ch = AsyncMock(spec=AlertChannel)
        ch.send.return_value = False
        dispatcher = AlertDispatcher([ch])  # no fallback configured
        alert = Alert(severity=AlertSeverity.WARNING, title="w", body="b")
        assert await dispatcher.send(alert) is False  # no crash


# ── Keyword-reply recovery-approval gate ─────────────────────────────────


def _urlopen_returning(payload: dict) -> MagicMock:
    """Fake urlopen() context manager whose .read() yields `payload` as JSON."""
    resp = MagicMock()
    resp.read.return_value = json.dumps(payload).encode("utf-8")
    resp.__enter__ = lambda s: s
    resp.__exit__ = MagicMock(return_value=False)
    return resp


class TestTelegramKeywordGate:
    """The recovery gate sends a reply-target prompt, then reads the keyword reply.

    Shared-token safety is the load-bearing property: the Guardian must NOT
    advance the getUpdates offset (that would consume updates the main bot needs)
    and must only honour replies to its OWN gate message.
    """

    @pytest.fixture
    def channel(self) -> TelegramAlertChannel:
        return TelegramAlertChannel(
            bot_token="test-token",
            chat_id="12345",
            thread_id="67890",
        )

    # --- _send_message returns the message_id (the reply target) ---

    def test_send_message_returns_message_id(self, channel: TelegramAlertChannel) -> None:
        resp = _urlopen_returning({"ok": True, "result": {"message_id": 4242}})
        with patch.object(urllib.request, "urlopen", return_value=resp):
            assert channel._send_message("hi") == 4242

    def test_send_message_returns_none_when_not_ok(
        self,
        channel: TelegramAlertChannel,
    ) -> None:
        resp = _urlopen_returning({"ok": False, "description": "bad request"})
        with patch.object(urllib.request, "urlopen", return_value=resp):
            assert channel._send_message("hi") is None

    # --- _poll_for_keyword_sync: reply-to filter + keyword match + 409 sentinel ---

    def test_poll_matches_keyword_reply_to_gate(
        self,
        channel: TelegramAlertChannel,
    ) -> None:
        """A keyword reply to OUR gate message is returned, upper-cased."""
        updates = {
            "ok": True,
            "result": [
                {"message": {"text": "approve", "chat": {"id": 12345}, "reply_to_message": {"message_id": 100}}},
            ],
        }
        with patch.object(urllib.request, "urlopen", return_value=_urlopen_returning(updates)):
            kw = channel._poll_for_keyword_sync(100, frozenset({"APPROVE", "DENY"}))
        assert kw == "APPROVE"

    def test_poll_ignores_reply_to_other_message(
        self,
        channel: TelegramAlertChannel,
    ) -> None:
        """A keyword reply to a DIFFERENT message is not ours — ignore it."""
        updates = {
            "ok": True,
            "result": [
                {"message": {"text": "APPROVE", "chat": {"id": 12345}, "reply_to_message": {"message_id": 999}}},
            ],
        }
        with patch.object(urllib.request, "urlopen", return_value=_urlopen_returning(updates)):
            kw = channel._poll_for_keyword_sync(100, frozenset({"APPROVE", "DENY"}))
        assert kw is None

    def test_poll_ignores_non_reply_keyword(
        self,
        channel: TelegramAlertChannel,
    ) -> None:
        """A bare keyword that is NOT a reply (e.g. someone chatting) is ignored."""
        updates = {"ok": True, "result": [{"message": {"text": "APPROVE", "chat": {"id": 12345}}}]}
        with patch.object(urllib.request, "urlopen", return_value=_urlopen_returning(updates)):
            kw = channel._poll_for_keyword_sync(100, frozenset({"APPROVE", "DENY"}))
        assert kw is None

    def test_poll_ignores_non_keyword_reply(
        self,
        channel: TelegramAlertChannel,
    ) -> None:
        """A reply to the gate that isn't an allowed keyword is ignored."""
        updates = {
            "ok": True,
            "result": [
                {"message": {"text": "maybe later", "chat": {"id": 12345}, "reply_to_message": {"message_id": 100}}},
            ],
        }
        with patch.object(urllib.request, "urlopen", return_value=_urlopen_returning(updates)):
            kw = channel._poll_for_keyword_sync(100, frozenset({"APPROVE", "DENY"}))
        assert kw is None

    def test_poll_returns_conflict_sentinel_on_409(
        self,
        channel: TelegramAlertChannel,
    ) -> None:
        """HTTP 409 → CONFLICT_SENTINEL (main bot alive on same token), not None."""
        err = urllib.error.HTTPError("url", 409, "Conflict", {}, None)
        with patch.object(urllib.request, "urlopen", side_effect=err):
            kw = channel._poll_for_keyword_sync(100, frozenset({"APPROVE", "DENY"}))
        assert kw == CONFLICT_SENTINEL

    def test_poll_never_sends_offset(self, channel: TelegramAlertChannel) -> None:
        """SAFETY: with a shared token, advancing the offset would drop the main
        bot's updates. The gate must NEVER send an 'offset' to getUpdates."""
        captured: dict = {}

        def _fake_urlopen(req, timeout=None):
            captured["body"] = json.loads(req.data.decode("utf-8"))
            return _urlopen_returning({"ok": True, "result": []})

        with patch.object(urllib.request, "urlopen", side_effect=_fake_urlopen):
            channel._poll_for_keyword_sync(100, frozenset({"APPROVE"}))
        assert "offset" not in captured["body"]
        # SAFETY: allowed_updates is sticky + bot-global on a shared token. The
        # gate must NOT narrow it (e.g. to ["message"]) or it disables the main
        # bot's callback_query (inline-button) delivery (#666 regression). An
        # empty list = Telegram's default set, which includes callback_query.
        assert captured["body"]["allowed_updates"] == []


def _tap(message_id: int, data: str, chat: dict | None = None, query_id: str = "q1") -> dict:
    return {"update_id": 9, "callback_query": {
        "id": query_id, "data": data,
        "message": {"message_id": message_id, "chat": chat or {"id": 12345}},
    }}


class _InlineThread:
    """Runs a side call's thread target at start(), so a test sees it deterministically."""

    def __init__(self, target, args=(), daemon=None):
        self._target, self._args = target, args

    def start(self):
        self._target(*self._args)


class TestTelegramGateButtons:
    """Approve/Deny buttons on a gate: a tap on the gate's own button, in the
    configured chat, answers it; the typed reply stays a backup route."""

    @pytest.fixture
    def channel(self) -> TelegramAlertChannel:
        return TelegramAlertChannel(bot_token="test-token", chat_id="12345", thread_id="67890")

    def _poll(self, channel, updates, keywords=frozenset({"APPROVE", "DENY"})):
        calls: list[tuple[str, dict]] = []

        def _fake(req, timeout=None):
            method = req.full_url.rsplit("/", 1)[-1]
            calls.append((method, json.loads(req.data.decode("utf-8"))))
            if method == "getUpdates":
                return _urlopen_returning({"ok": True, "result": updates})
            return _urlopen_returning({"ok": True, "result": True})

        with (
            patch.object(urllib.request, "urlopen", side_effect=_fake),
            patch("genesis.guardian.alert.telegram.threading.Thread", _InlineThread),
        ):
            kw = channel._poll_for_keyword_sync(100, keywords)
        return kw, calls

    @pytest.mark.parametrize("word", ["APPROVE", "DENY"])
    def test_a_tap_on_the_gate_button_answers_it(self, channel, word) -> None:
        kw, calls = self._poll(channel, [_tap(100, f"guardian:{word}")])
        assert kw == word
        assert ("answerCallbackQuery", {"callback_query_id": "q1", "text": "Received"}) in calls
        # The tap rides the same poll: no offset, filter left at the default set.
        body = dict(calls)["getUpdates"]
        assert "offset" not in body and body["allowed_updates"] == []

    @pytest.mark.parametrize("update", [
        _tap(101, "guardian:APPROVE"),                       # another message's button
        _tap(100, "guardian:APPROVE", chat={"id": 999}),     # same id, another chat
        _tap(100, "approve:some-key"),                        # a main-bot button
        _tap(100, "guardian:MAYBE"),                          # not a gate keyword
        {"update_id": 9, "callback_query": {"id": "q1", "data": "guardian:APPROVE"}},
    ])
    def test_other_taps_are_ignored(self, channel, update) -> None:
        kw, calls = self._poll(channel, [update])
        assert kw is None
        assert [m for m, _ in calls] == ["getUpdates"]

    def test_a_typed_reply_still_answers_the_gate(self, channel) -> None:
        reply = {"update_id": 8, "message": {
            "text": "deny", "chat": {"id": 12345}, "reply_to_message": {"message_id": 100}}}
        kw, _ = self._poll(channel, [reply])
        assert kw == "DENY"

    def test_a_typed_reply_from_another_chat_is_ignored(self, channel) -> None:
        """Message ids are per chat: a reply to the same id elsewhere is not a
        reply to the gate."""
        reply = {"update_id": 8, "message": {
            "text": "approve", "chat": {"id": 999}, "reply_to_message": {"message_id": 100}}}
        kw, _ = self._poll(channel, [reply])
        assert kw is None

    def test_a_negative_supergroup_id_matches(self) -> None:
        channel = TelegramAlertChannel(bot_token="t", chat_id="-1001234567890")
        kw, _ = self._poll(channel, [_tap(100, "guardian:APPROVE", chat={"id": -1001234567890})])
        assert kw == "APPROVE"

    def test_a_failed_tap_answer_never_loses_the_keyword(self, channel) -> None:
        """A stale tap's answerCallbackQuery often fails; with no offset the
        same update returns every poll, so losing the keyword would leave the
        gate unanswerable."""

        def _fake(req, timeout=None):
            if req.full_url.endswith("/getUpdates"):
                return _urlopen_returning({"ok": True, "result": [_tap(100, "guardian:APPROVE")]})
            raise urllib.error.HTTPError(req.full_url, 400, "query is too old", {}, None)

        with (
            patch.object(urllib.request, "urlopen", side_effect=_fake),
            patch("genesis.guardian.alert.telegram.threading.Thread", _InlineThread),
        ):
            assert channel._poll_for_keyword_sync(100, frozenset({"APPROVE"})) == "APPROVE"

    def test_a_slow_tap_answer_never_delays_the_keyword(self, channel) -> None:
        """The acknowledgement runs off the answer path: a tap made just before
        a gate's deadline must not become late while it waits on Telegram."""
        import threading
        import time

        release = threading.Event()

        def _fake(req, timeout=None):
            if req.full_url.endswith("/getUpdates"):
                return _urlopen_returning({"ok": True, "result": [_tap(100, "guardian:APPROVE")]})
            release.wait(5)  # a slow answerCallbackQuery
            return _urlopen_returning({"ok": True, "result": True})

        with patch.object(urllib.request, "urlopen", side_effect=_fake):
            start = time.monotonic()
            kw = channel._poll_for_keyword_sync(100, frozenset({"APPROVE"}))
            elapsed = time.monotonic() - start
            release.set()
        assert kw == "APPROVE" and elapsed < 1.0

    def test_an_at_name_chat_matches_by_username(self) -> None:
        channel = TelegramAlertChannel(bot_token="t", chat_id="@OpsChat")
        kw, _ = self._poll(channel, [_tap(100, "guardian:APPROVE", chat={"id": -5, "username": "opschat"})])
        assert kw == "APPROVE"
        kw, _ = self._poll(channel, [_tap(100, "guardian:APPROVE", chat={"id": -5, "username": "other"})])
        assert kw is None

    async def test_send_gate_carries_the_buttons_through_the_plain_text_retry(self, channel) -> None:
        bodies: list[dict] = []

        def _fake(req, timeout=None):
            bodies.append(json.loads(req.data.decode("utf-8")))
            if len(bodies) == 1:
                raise urllib.error.HTTPError(
                    req.full_url, 400, "Bad Request", {},
                    __import__("io").BytesIO(b"can't parse entities"),
                )
            return _urlopen_returning({"ok": True, "result": {"message_id": 77}})

        with patch.object(urllib.request, "urlopen", side_effect=_fake):
            assert await channel.send_gate("<b>Gate</b>") == 77
        buttons = [b["callback_data"] for b in bodies[0]["reply_markup"]["inline_keyboard"][0]]
        assert buttons == ["guardian:APPROVE", "guardian:DENY"]
        assert bodies[1]["reply_markup"] == bodies[0]["reply_markup"]
        assert bodies[1]["parse_mode"] == ""

    async def test_close_gate_drops_the_buttons_and_never_raises(self, channel) -> None:
        seen: list[str] = []

        def _fake(req, timeout=None):
            seen.append(req.full_url.rsplit("/", 1)[-1])
            raise OSError("network down")

        with patch.object(urllib.request, "urlopen", side_effect=_fake):
            await channel.close_gate(100)
        assert seen == ["editMessageReplyMarkup"]


class TestTelegramNonceGates:
    """Gates 1 and 2 (#5348): nonce buttons, one short read that returns every
    gate tap and typed reply in the chat, and the edit that closes a question."""

    @pytest.fixture
    def channel(self) -> TelegramAlertChannel:
        return TelegramAlertChannel(bot_token="123:abc", chat_id="12345", thread_id="67890")

    async def test_send_gate_with_a_nonce_names_it_in_both_buttons(self, channel) -> None:
        bodies: list[dict] = []

        def _fake(req, timeout=None):
            bodies.append(json.loads(req.data.decode("utf-8")))
            return _urlopen_returning({"ok": True, "result": {"message_id": 5}})

        with patch.object(urllib.request, "urlopen", side_effect=_fake):
            assert await channel.send_gate("<b>Gate</b>", nonce="0123456789ab") == 5
        buttons = [b["callback_data"] for b in bodies[0]["reply_markup"]["inline_keyboard"][0]]
        assert buttons == ["guardian:APPROVE:0123456789ab", "guardian:DENY:0123456789ab"]
        assert all(len(b.encode()) <= 64 for b in buttons)

    async def test_c4951179932_send_gate_keeps_the_numeric_chat_id_of_an_at_name_chat(
        self,
    ) -> None:
        """An @name chat has no numeric id in the config; the send's own
        response names it, and the gate keeps it for matching relayed taps."""
        channel = TelegramAlertChannel(bot_token="123:abc", chat_id="@example_chat")
        reply = {"ok": True, "result": {"message_id": 5, "chat": {"id": -1001234567890}}}
        with patch.object(urllib.request, "urlopen", return_value=_urlopen_returning(reply)):
            assert await channel.send_gate("<b>Gate</b>", nonce="0123456789ab") == 5
        assert channel.last_gate_chat_id == -1001234567890
        # A failed send names no chat, so a stale id is never carried forward.
        with patch.object(urllib.request, "urlopen", side_effect=OSError("down")):
            assert await channel.send_gate("<b>Gate</b>", nonce="0123456789ab") is None
        assert channel.last_gate_chat_id is None

    def test_one_read_returns_every_gate_tap_and_reply_in_the_chat(self, channel) -> None:
        captured: dict = {}
        updates = [
            {**_tap(100, "guardian:APPROVE:0123456789ab", query_id="a"), "update_id": 1},
            {**_tap(101, "guardian:DENY:aaaaaaaaaaaa", query_id="b"), "update_id": 2},
            {**_tap(100, "guardian:APPROVE:0123456789ab", chat={"id": 9}), "update_id": 3},
            {**_tap(100, "cli_approve:7"), "update_id": 4},  # not a Guardian button
            {"update_id": 5, "message": {"text": " deny ", "chat": {"id": 12345},
                                         "reply_to_message": {"message_id": 100}}},
        ]

        def _fake(req, timeout=None):
            captured["body"] = json.loads(req.data.decode("utf-8"))
            captured["timeout"] = timeout
            return _urlopen_returning({"ok": True, "result": updates})

        with patch.object(urllib.request, "urlopen", side_effect=_fake):
            conflict, taps = channel._read_gate_updates_sync(2)
        assert conflict is False
        assert [(t["update_id"], t["kind"], t["data"], t["message_id"]) for t in taps] == [
            (1, "callback", "guardian:APPROVE:0123456789ab", 100),
            (2, "callback", "guardian:DENY:aaaaaaaaaaaa", 101),
            (5, "reply", "DENY", 100),
        ]
        # Shared-token safety: no offset, the default update set, a short read.
        assert "offset" not in captured["body"] and captured["body"]["allowed_updates"] == []
        assert captured["body"]["timeout"] == 2

    def test_6007_a_full_page_warns_that_taps_and_replies_past_it_wait(
        self, channel, caplog,
    ) -> None:
        """Telegram returns at most 100 updates and the Guardian sends no offset:
        a tap OR a typed reply past the page is not read (#6005)."""
        page = [{"update_id": i, "message": {"text": "hi", "chat": {"id": 9}}} for i in range(100)]
        with (
            patch.object(
                urllib.request, "urlopen",
                return_value=_urlopen_returning({"ok": True, "result": page}),
            ),
            caplog.at_level("WARNING"),
        ):
            channel._read_gate_updates_sync(2)
        line = next(r.getMessage() for r in caplog.records if "100-update" in r.getMessage())
        assert "tap or typed reply" in line
        assert "not read until older updates are acknowledged or expire" in line
        assert "still reaches" not in line

    def test_a_409_is_reported_as_a_conflict_not_an_error(self, channel) -> None:
        err = urllib.error.HTTPError("u", 409, "Conflict", {}, __import__("io").BytesIO(b""))
        with patch.object(urllib.request, "urlopen", side_effect=err):
            assert channel._read_gate_updates_sync(2) == (True, [])

    async def test_edit_gate_replaces_the_text_and_drops_the_buttons(self, channel) -> None:
        calls: list[tuple[str, dict]] = []

        def _fake(req, timeout=None):
            calls.append((req.full_url.rsplit("/", 1)[-1], json.loads(req.data.decode("utf-8"))))
            return _urlopen_returning({"ok": True, "result": True})

        with patch.object(urllib.request, "urlopen", side_effect=_fake):
            assert await channel.edit_gate(100, "<b>closed</b>") is True
        method, body = calls[0]
        assert method == "editMessageText" and body["message_id"] == 100
        assert body["reply_markup"] == {"inline_keyboard": []}

    async def test_edit_gate_never_raises(self, channel) -> None:
        with patch.object(urllib.request, "urlopen", side_effect=OSError("down")):
            assert await channel.edit_gate(100, "x") is False

    def test_dest_fingerprint_names_the_bot_and_chat_not_the_token(self, channel) -> None:
        other = TelegramAlertChannel(bot_token="123:other-secret", chat_id="12345", thread_id="67890")
        moved = TelegramAlertChannel(bot_token="123:abc", chat_id="555")
        assert channel.dest_fingerprint == other.dest_fingerprint  # same bot id, same chat
        assert channel.dest_fingerprint != moved.dest_fingerprint
        assert "abc" not in channel.dest_fingerprint
        assert channel.chat_matches_id(12345) and not channel.chat_matches_id(9)
