"""TelegramAdapterV2.pause_polling: stop reading Telegram for a while so the host
Guardian can read the owner's tap itself, then resume on its own."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from genesis.channels.telegram.adapter_v2 import TelegramAdapterV2


class _Updater:
    def __init__(self):
        self.running = True
        self.stops = 0
        self.starts = 0
        self.fail_start = False

    async def stop(self):
        if not self.running:
            raise RuntimeError("This Updater is not running!")
        self.running = False
        self.stops += 1

    async def start_polling(self, **kwargs):
        if self.fail_start:
            raise RuntimeError("network down")
        if self.running:
            raise RuntimeError("This Updater is already running!")
        self.running = True
        self.starts += 1


def _adapter():
    a = TelegramAdapterV2(token="123:abc", conversation_loop=MagicMock())
    a._app = MagicMock()
    a._app.updater = _Updater()
    a._app.bot.id = 123
    a._app.stop = AsyncMock()
    a._app.shutdown = AsyncMock()
    a._watchdog = MagicMock()
    a._watchdog.stop = AsyncMock()
    a._watchdog.start = MagicMock()
    a._persist_offset = MagicMock()
    return a


@pytest.mark.asyncio
async def test_a_pause_stops_reading_then_resumes_on_its_own():
    a = _adapter()
    assert await a.pause_polling(0.05) == "started"
    assert a._app.updater.running is False
    a._watchdog.stop.assert_awaited_once()
    a._persist_offset.assert_called_with(force=True)

    await asyncio.sleep(0.2)
    assert a._app.updater.running is True and a._app.updater.starts == 1
    a._watchdog.start.assert_called_once()


@pytest.mark.asyncio
async def test_a_second_pause_while_paused_changes_nothing():
    a = _adapter()
    assert await a.pause_polling(0.2) == "started"
    assert await a.pause_polling(0.2) == "already"
    assert a._app.updater.stops == 1
    await asyncio.sleep(0.4)
    assert a._app.updater.starts == 1


@pytest.mark.asyncio
async def test_no_pause_while_the_adapter_is_stopping():
    a = _adapter()
    a._stopping = True
    assert await a.pause_polling(0.05) is None
    assert a._app.updater.running is True


@pytest.mark.asyncio
async def test_no_pause_when_the_updater_is_not_running():
    a = _adapter()
    a._app.updater.running = False
    assert await a.pause_polling(0.05) is None
    a._watchdog.stop.assert_not_awaited()


@pytest.mark.asyncio
async def test_stop_during_a_pause_cancels_the_resume_and_does_not_fail(caplog):
    a = _adapter()
    await a.pause_polling(0.1)
    with caplog.at_level("ERROR"):
        await a.stop()
    assert not [r for r in caplog.records if "Failed to stop Telegram" in r.getMessage()]
    await asyncio.sleep(0.25)
    assert a._app.updater.starts == 0  # never resumed after stop
    a._app.stop.assert_awaited_once()
    a._app.shutdown.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_failed_resume_still_restarts_the_watchdog_which_retries_it():
    a = _adapter()
    a._app.updater.fail_start = True
    await a.pause_polling(0.05)
    await asyncio.sleep(0.2)
    assert a._app.updater.running is False
    a._watchdog.start.assert_called_once()


@pytest.mark.asyncio
async def test_a_stall_restart_during_a_pause_is_skipped():
    a = _adapter()
    await a.pause_polling(0.3)
    await a._handle_polling_stall()
    assert a._app.updater.running is False and a._app.updater.starts == 0


@pytest.mark.asyncio
async def test_a_pause_waits_for_a_stall_restart_in_progress():
    """One lock serialises the stall restart and the pause, so a pause never
    meets a half-started updater."""
    a = _adapter()
    a._app.updater.running = False  # the stall restart will start it
    gate = asyncio.Event()
    original = a._app.updater.start_polling

    async def slow_start(**kwargs):
        await gate.wait()
        await original(**kwargs)

    a._app.updater.start_polling = slow_start
    stall = asyncio.create_task(a._handle_polling_stall())
    await asyncio.sleep(0.02)
    pause = asyncio.create_task(a.pause_polling(0.5))
    await asyncio.sleep(0.02)
    assert not pause.done()  # waiting on the restart
    gate.set()
    await stall
    assert await pause == "started"
    assert a._app.updater.running is False  # paused after the restart finished


@pytest.mark.asyncio
async def test_a_pause_that_meets_a_shutdown_arms_no_resume():
    a = _adapter()
    original = a._app.updater.stop

    async def stop_then_shutdown():
        await original()
        a._stopping = True  # stop() began while the updater was stopping

    a._app.updater.stop = stop_then_shutdown
    assert await a.pause_polling(0.05) is None
    assert a._resume_task is None


@pytest.mark.asyncio
async def test_a_resume_that_wakes_after_shutdown_starts_nothing():
    a = _adapter()
    await a._app.updater.stop()
    a._stopping = True
    await a._resume_polling_after(0)
    assert a._app.updater.starts == 0
    a._watchdog.start.assert_not_called()


@pytest.mark.asyncio
async def test_a_failed_offset_write_still_arms_the_resume():
    """Saving the offset is best effort: if it raises, polling must still
    resume after the pause instead of staying stopped until a restart."""
    a = _adapter()
    a._persist_offset = MagicMock(side_effect=OSError("no state dir"))
    assert await a.pause_polling(0.05) == "started"
    await asyncio.sleep(0.2)
    assert a._app.updater.running is True and a._app.updater.starts == 1
    a._watchdog.start.assert_called_once()
