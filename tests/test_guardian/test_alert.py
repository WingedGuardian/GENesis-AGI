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

    def test_poll_accepts_a_reply_to_an_earlier_gate_id_of_the_same_episode(
        self,
        channel: TelegramAlertChannel,
    ) -> None:
        """#5348: a later run waits on several ids (its own prompt and an
        earlier run's still-open one); a reply to the earlier id counts."""
        updates = {
            "ok": True,
            "result": [
                {"update_id": 7, "message": {"text": "approve", "chat": {"id": 12345}, "reply_to_message": {"message_id": 42}}},
            ],
        }
        with patch.object(urllib.request, "urlopen", return_value=_urlopen_returning(updates)):
            kw = channel._poll_for_keyword_sync((42, 100), frozenset({"APPROVE", "DENY"}))
        assert kw == "APPROVE"

    def test_poll_reports_a_stale_reply_once_not_on_every_replay(
        self,
        channel: TelegramAlertChannel,
    ) -> None:
        """#5348: a keyword reply to a stale (closed/superseded) prompt is
        STALE_SENTINEL once; with no offset the same update replays on the
        next poll and must not be reported (or answered) again."""
        from genesis.guardian.alert.telegram import STALE_SENTINEL

        updates = {
            "ok": True,
            "result": [
                {"update_id": 9, "message": {"text": "APPROVE", "chat": {"id": 12345}, "reply_to_message": {"message_id": 55}}},
            ],
        }
        with patch.object(urllib.request, "urlopen", return_value=_urlopen_returning(updates)):
            first = channel._poll_for_keyword_sync(
                100, frozenset({"APPROVE", "DENY"}), stale_message_ids=(55,),
            )
            second = channel._poll_for_keyword_sync(
                100, frozenset({"APPROVE", "DENY"}), stale_message_ids=(55,),
            )
        assert first == STALE_SENTINEL and second is None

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

    def _poll(self, channel, updates, keywords=frozenset({"APPROVE", "DENY"}),
              gate_message_id=100, stale_message_ids=()):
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
            kw = channel._poll_for_keyword_sync(
                gate_message_id, keywords, stale_message_ids=stale_message_ids,
            )
        return kw, calls

    def test_gate_destination_binds_bot_chat_and_thread_without_leaking_them(
        self, channel,
    ) -> None:
        """#5348: a prompt id is persisted with this fingerprint and only
        re-attached to in the same destination. Same bot/chat/thread matches;
        changing any of them does not; neither token nor chat id is in it."""
        same = TelegramAlertChannel(
            bot_token="test-token", chat_id="12345", thread_id="67890",
        )
        assert channel.gate_destination == same.gate_destination
        assert "test-token" not in channel.gate_destination
        for other in (
            TelegramAlertChannel(bot_token="other-token", chat_id="12345", thread_id="67890"),
            TelegramAlertChannel(bot_token="test-token", chat_id="99999", thread_id="67890"),
            TelegramAlertChannel(bot_token="test-token", chat_id="12345", thread_id="11111"),
            TelegramAlertChannel(bot_token="test-token", chat_id="12345"),
        ):
            assert other.gate_destination != channel.gate_destination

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

    def test_a_tap_on_an_earlier_gate_id_answers_and_a_stale_tap_says_so(
        self, channel,
    ) -> None:
        """#5348: a tap counts on any waited-on id of the episode; a tap on a
        stale prompt is answered 'No longer active', never as the answer."""
        from genesis.guardian.alert.telegram import STALE_SENTINEL

        kw, _calls = self._poll(channel, [_tap(42, "guardian:APPROVE")], gate_message_id=(42, 100))
        assert kw == "APPROVE"
        stale_tap = _tap(55, "guardian:APPROVE")
        stale_tap["update_id"] = 10  # a different update than the consumed tap above
        kw, calls = self._poll(
            channel, [stale_tap], stale_message_ids=(55,),
        )
        assert kw == STALE_SENTINEL
        assert (
            "answerCallbackQuery",
            {"callback_query_id": "q1", "text": "No longer active"},
        ) in calls

    def test_a_consumed_tap_replayed_at_the_next_gate_is_not_stale(
        self, channel,
    ) -> None:
        """#5348: no offset is sent, so Gate 1's accepted tap replays during
        Gate 2's wait, when Gate 1's prompt is stale. It was consumed as
        Gate 1's answer, so it must not be reported stale (or answered)."""
        kw, _ = self._poll(channel, [_tap(100, "guardian:APPROVE")])
        assert kw == "APPROVE"
        kw, calls = self._poll(
            channel, [_tap(100, "guardian:APPROVE")],
            gate_message_id=200, stale_message_ids=(100,),
        )
        assert kw is None
        assert [m for m, _ in calls] == ["getUpdates"]

    def test_a_consumed_typed_reply_replayed_at_the_next_gate_is_not_stale(
        self, channel,
    ) -> None:
        """Same for a typed APPROVE: consumed at Gate 1, its replay at
        Gate 2 (Gate 1 now stale) is silently passed over, not reported."""
        reply = {"update_id": 8, "message": {
            "text": "approve", "chat": {"id": 12345},
            "reply_to_message": {"message_id": 100}}}
        kw, _ = self._poll(channel, [reply])
        assert kw == "APPROVE"
        kw, _ = self._poll(
            channel, [reply], gate_message_id=200, stale_message_ids=(100,),
        )
        assert kw is None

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
