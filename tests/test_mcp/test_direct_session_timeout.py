"""direct_session_run's runtime limit: 2 h by default, 4 h at most (owner ruling)."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from genesis.mcp.health import direct_session_tools


@pytest.mark.parametrize(
    ("kwargs", "timeout_s"),
    [
        ({}, 7200),  # default: 2 hours
        ({"timeout_minutes": 30}, 1800),  # a shorter request is honoured
        ({"timeout_minutes": 240}, 14400),  # the cap itself
        ({"timeout_minutes": 999}, 14400),  # anything longer is capped at 4 hours
    ],
)
async def test_timeout_default_and_cap(monkeypatch, kwargs, timeout_s):
    enqueue = AsyncMock(return_value="dsq-1")
    monkeypatch.setattr(direct_session_tools, "_db", object())
    with patch("genesis.db.crud.direct_session_queue.enqueue", enqueue):
        await direct_session_tools._impl_direct_session_run("p", **kwargs)
    assert enqueue.await_args.kwargs["timeout_s"] == timeout_s
