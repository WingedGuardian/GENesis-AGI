"""A failed TelegramAdapterV2.start() releases what it opened (#5726).

The server now retries a failed start; each attempt builds a new Application.
When ``get_me`` raises inside ``initialize()``, PTB's ``Application.shutdown()``
returns early while the bot's HTTP clients are already open, so without the
release every retry would leak them. Uses a real Application (no network:
``Bot.get_me`` is patched to raise).
"""

from unittest.mock import MagicMock, patch

import pytest
from telegram.error import TimedOut

from genesis.channels.telegram.adapter_v2 import TelegramAdapterV2

pytestmark = pytest.mark.asyncio


def _clients(app):
    reqs = app.bot._request  # (get_updates request, default request)
    return [r._client for r in reqs]


async def test_a_failed_start_closes_the_bot_clients():
    adapter = TelegramAdapterV2(token="123:abc", conversation_loop=MagicMock())
    with (
        patch("telegram.Bot.get_me", side_effect=TimedOut("Timed out")),
        pytest.raises(TimedOut),
    ):
        await adapter.start()
    clients = _clients(adapter._app)
    assert clients, "control: the app built request clients"
    assert all(c.is_closed for c in clients)


async def test_a_second_start_after_a_failure_builds_a_new_app():
    adapter = TelegramAdapterV2(token="123:abc", conversation_loop=MagicMock())
    with patch("telegram.Bot.get_me", side_effect=TimedOut("Timed out")):
        with pytest.raises(TimedOut):
            await adapter.start()
        first = adapter._app
        with pytest.raises(TimedOut):
            await adapter.start()
    assert adapter._app is not first
    assert all(c.is_closed for c in _clients(first))


async def test_a_client_reopened_between_attempts_is_closed_by_the_next():
    """A send between attempts reopens the failed app's client
    (send_with_client_heal); the next start() must close it again."""
    adapter = TelegramAdapterV2(token="123:abc", conversation_loop=MagicMock())
    with patch("telegram.Bot.get_me", side_effect=TimedOut("Timed out")):
        with pytest.raises(TimedOut):
            await adapter.start()
        first = adapter._app
        await first.bot.request.initialize()  # what a heal does
        assert not all(c.is_closed for c in _clients(first)), "control: reopened"
        with pytest.raises(TimedOut):
            await adapter.start()
    assert all(c.is_closed for c in _clients(first))


async def test_a_failed_start_closes_both_clients_even_if_bot_shutdown_does_not():
    """PTB 21.0's Bot.shutdown() can return without closing either request after
    a failed get_me (fixed upstream later); both clients must still be closed."""
    from unittest.mock import AsyncMock

    adapter = TelegramAdapterV2(token="123:abc", conversation_loop=MagicMock())
    with (
        patch("telegram.Bot.get_me", side_effect=TimedOut("Timed out")),
        patch("telegram.Bot.shutdown", new=AsyncMock()),
        pytest.raises(TimedOut),
    ):
        await adapter.start()
    clients = _clients(adapter._app)
    assert len(clients) == 2
    assert all(c.is_closed for c in clients)
