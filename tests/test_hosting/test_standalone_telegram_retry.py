"""A Telegram start that fails at boot is retried (#5726).

Before this, one timed-out call inside ``adapter.start()`` left the server
running with the adapter registered for sending but never polling, and with no
forum topics wired, until the next restart.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from genesis.hosting import _telegram_startup
from genesis.hosting.standalone import StandaloneAdapter
from genesis.outreach.types import OutreachStatus

pytestmark = pytest.mark.asyncio


class _Adapter:
    """A stand-in for TelegramAdapterV2: start() fails ``fail_times`` times."""

    payment_approvals = None
    _stopping = False

    def __init__(self, fail_times: int) -> None:
        self.fail_times = fail_times
        self.starts = 0
        self._app = None

    async def start(self) -> None:
        self.starts += 1
        # Like the real start(): a new Application on every call.
        self._app = MagicMock(running=False, shutdown=AsyncMock(), stop=AsyncMock())
        if self.starts <= self.fail_times:
            raise TimeoutError("Timed out")


def _host(pipeline=None):
    host = StandaloneAdapter()
    host._runtime = MagicMock(outreach_pipeline=pipeline)
    return host


async def _run_start(host, adapter, config):
    with (
        patch("genesis.util.process_lock.ProcessLock.is_locked", return_value=False),
        patch("genesis.channels.bridge._load_bridge_config", return_value=config),
        patch("genesis.channels.bridge.create_telegram_adapter", return_value=adapter),
        patch("genesis.payments.approval.attach_telegram"),
        patch.object(_telegram_startup, "RETRY_DELAYS_S", (0.0,)),
    ):
        await host._start_telegram()
        if host._telegram_retry_task is not None:
            await asyncio.wait_for(host._telegram_retry_task, timeout=5)


def _config():
    from genesis.channels.bridge_config import build_bridge_config

    return build_bridge_config({"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_ALLOWED_USERS": "1"})


async def test_a_failed_start_is_retried_until_polling_runs(monkeypatch):
    monkeypatch.setenv("TTS_ENABLED", "false")
    host = _host()
    adapter = _Adapter(fail_times=2)

    await _run_start(host, adapter, _config())

    assert adapter.starts == 3
    assert host._telegram_polling is True


async def test_topics_are_wired_after_a_late_start(monkeypatch):
    """The topic wiring runs once start() finally succeeds, so outreach
    routes to the forum topics instead of the direct chat."""
    monkeypatch.setenv("TTS_ENABLED", "false")
    pipeline = MagicMock()
    host = _host(pipeline)
    adapter = _Adapter(fail_times=1)
    config = _config()
    config["forum_chat_id"] = -100

    topic_manager = MagicMock(
        load_persisted=AsyncMock(),
        get_or_create_persistent=AsyncMock(return_value=7),
        _persistent_topics={},
    )
    with patch(
        "genesis.channels.telegram.topics.TopicManager",
        return_value=topic_manager,
    ):
        await _run_start(host, adapter, config)

    assert adapter.starts == 2
    pipeline.set_topic_manager.assert_called_once_with(topic_manager)
    pipeline.set_forum_chat_id.assert_called_once_with(-100)


async def test_the_owner_is_told_once_while_it_keeps_failing(monkeypatch):
    monkeypatch.setenv("TTS_ENABLED", "false")
    pipeline = MagicMock(
        submit_raw=AsyncMock(
            return_value=SimpleNamespace(status=OutreachStatus.DELIVERED),
        ),
    )
    host = _host(pipeline)
    adapter = _Adapter(fail_times=_telegram_startup.ALERT_AFTER + 3)

    await _run_start(host, adapter, _config())

    assert host._telegram_polling is True  # control: it did start in the end
    signals = [c.args[1].signal_type for c in pipeline.submit_raw.await_args_list]
    # One "not reading" alert, then one "reading again" once it started.
    assert signals == ["telegram_start_failed", "telegram_start_recovered"]


async def test_an_undelivered_alert_is_not_resubmitted_every_cycle(monkeypatch):
    """The outreach retry queue owns redelivery: a FAILED submission still
    counts as told, so a long outage does not queue one alert per cycle."""
    monkeypatch.setenv("TTS_ENABLED", "false")
    pipeline = MagicMock(
        submit_raw=AsyncMock(return_value=SimpleNamespace(status=OutreachStatus.FAILED)),
    )
    host = _host(pipeline)
    adapter = _Adapter(fail_times=_telegram_startup.ALERT_AFTER + 6)

    await _run_start(host, adapter, _config())

    signals = [c.args[1].signal_type for c in pipeline.submit_raw.await_args_list]
    assert signals.count("telegram_start_failed") == 1


async def test_no_start_when_the_delay_and_shutdown_end_together():
    """The backoff delay and a shutdown can end in the same loop step; the
    retry must not start Telegram again once shutdown has begun."""
    host = _host()
    adapter = _Adapter(fail_times=10**6)

    async def delay_ends_as_shutdown_begins(aw, timeout):
        aw.close()
        host._shutdown_event.set()
        raise TimeoutError

    with patch.object(_telegram_startup, "wait_for", delay_ends_as_shutdown_begins):
        await _telegram_startup.retry_start(host, adapter, _config())
    assert adapter.starts == 0


async def test_shutdown_ends_the_retry(monkeypatch):
    monkeypatch.setenv("TTS_ENABLED", "false")
    host = _host()
    adapter = _Adapter(fail_times=10**6)
    with (
        patch("genesis.util.process_lock.ProcessLock.is_locked", return_value=False),
        patch("genesis.channels.bridge._load_bridge_config", return_value=_config()),
        patch("genesis.channels.bridge.create_telegram_adapter", return_value=adapter),
        patch.object(_telegram_startup, "RETRY_DELAYS_S", (0.01,)),
    ):
        await host._start_telegram()
        await asyncio.sleep(0.05)
        host._shutdown_event.set()
        starts_at_shutdown = adapter.starts
        await asyncio.wait_for(host._telegram_retry_task, timeout=5)
    assert host._telegram_polling is False
    # No start is attempted once shutdown has begun.
    assert adapter.starts == starts_at_shutdown


async def test_a_rejected_token_alerts_at_once_and_keeps_retrying(monkeypatch):
    """Telegram answering 401/404 (InvalidToken) is usually permanent but a
    proxy fault reads the same: tell the owner at once, retry rarely."""
    from telegram.error import InvalidToken

    monkeypatch.setenv("TTS_ENABLED", "false")
    pipeline = MagicMock(
        submit_raw=AsyncMock(
            return_value=SimpleNamespace(status=OutreachStatus.DELIVERED),
        ),
    )
    host = _host(pipeline)
    adapter = _Adapter(fail_times=0)

    async def start():
        adapter.starts += 1
        if adapter.starts <= 2:
            raise InvalidToken("Unauthorized")

    adapter.start = start
    with patch.object(_telegram_startup, "REJECTED_RETRY_S", 0.0):
        await _run_start(host, adapter, _config())
    assert adapter.starts == 3
    assert host._telegram_polling is True
    signals = [c.args[1].signal_type for c in pipeline.submit_raw.await_args_list]
    assert signals == ["telegram_token_rejected", "telegram_start_recovered"]


async def test_a_token_rejected_at_the_alert_threshold_still_says_check_the_token(monkeypatch):
    """Timeouts up to the alert threshold, then InvalidToken: the owner must get
    the token warning, not only the generic one sent a moment earlier."""
    from telegram.error import InvalidToken

    monkeypatch.setenv("TTS_ENABLED", "false")
    pipeline = MagicMock(
        submit_raw=AsyncMock(return_value=SimpleNamespace(status=OutreachStatus.DELIVERED)),
    )
    host = _host(pipeline)
    adapter = _Adapter(fail_times=0)
    timeouts = _telegram_startup.ALERT_AFTER

    async def start():
        adapter.starts += 1
        if adapter.starts <= timeouts:
            raise TimeoutError("Timed out")
        if adapter.starts == timeouts + 1:
            raise InvalidToken("Unauthorized")

    adapter.start = start
    with patch.object(_telegram_startup, "REJECTED_RETRY_S", 0.0):
        await _run_start(host, adapter, _config())
    signals = [c.args[1].signal_type for c in pipeline.submit_raw.await_args_list]
    assert signals == ["telegram_token_rejected", "telegram_start_recovered"]


async def test_a_rejected_submission_is_not_counted_as_told(monkeypatch):
    """submit_raw returning REJECTED queued nothing: the owner was not told."""
    monkeypatch.setenv("TTS_ENABLED", "false")
    pipeline = MagicMock(
        submit_raw=AsyncMock(return_value=SimpleNamespace(status=OutreachStatus.REJECTED)),
    )
    host = _host(pipeline)
    told = await _telegram_startup._tell_owner(
        host, "x", topic="t", signal_type="telegram_start_failed",
    )
    assert told is False


def test_telegram_start_signals_are_never_deduplicated_by_time():
    """retry_start tells the owner at most once per boot (its own state machine);
    a 24 h dedup window would drop the second boot's alert."""
    from genesis.outreach.governance import _DEDUP_WINDOWS

    for signal in ("telegram_start_failed", "telegram_token_rejected",
                   "telegram_start_recovered"):
        assert _DEDUP_WINDOWS.get(signal) == 0, signal


async def test_a_token_rejected_after_the_generic_alert_still_gets_its_own(monkeypatch):
    """A boot-time network fault sends the generic alert; a later 401 changes
    what the owner must do, so it gets its own message too."""
    from telegram.error import InvalidToken

    monkeypatch.setenv("TTS_ENABLED", "false")
    pipeline = MagicMock(
        submit_raw=AsyncMock(return_value=SimpleNamespace(status=OutreachStatus.DELIVERED)),
    )
    host = _host(pipeline)
    adapter = _Adapter(fail_times=0)
    timeouts = _telegram_startup.ALERT_AFTER + 1

    async def start():
        adapter.starts += 1
        if adapter.starts <= timeouts:
            raise TimeoutError("Timed out")
        if adapter.starts == timeouts + 1:
            raise InvalidToken("Unauthorized")

    adapter.start = start
    with patch.object(_telegram_startup, "REJECTED_RETRY_S", 0.0):
        await _run_start(host, adapter, _config())
    signals = [c.args[1].signal_type for c in pipeline.submit_raw.await_args_list]
    assert signals == [
        "telegram_start_failed", "telegram_token_rejected", "telegram_start_recovered",
    ]
