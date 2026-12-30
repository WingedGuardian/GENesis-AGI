"""Web monitoring fetches its listed URLs through the fetch destination guard.

Nothing here opens a socket: names go through a fake resolver and httpx runs
over an in-memory httpcore network backend that records every connect.
"""

from __future__ import annotations

import aiosqlite
import httpcore
import pytest

from genesis.recon.web_monitoring import WebMonitoringJob
from genesis.web import connect_pins, egress

PUBLIC = "93.184.216.34"


class _Stream(httpcore.AsyncNetworkStream):
    def __init__(self, reply: bytes):
        self._chunks = [reply]

    async def read(self, max_bytes, timeout=None):
        return self._chunks.pop(0) if self._chunks else b""

    async def write(self, buffer, timeout=None):
        return None

    async def aclose(self):
        return None

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        return self

    def get_extra_info(self, info):
        return None


class _Backend(httpcore.AsyncNetworkBackend):
    def __init__(self, replies):
        self.replies = list(replies)
        self.connects: list[tuple[str, int]] = []
        self.timeouts: list[float | None] = []

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.connects.append((host, port))
        self.timeouts.append(timeout)
        return _Stream(self.replies.pop(0))

    async def sleep(self, seconds):
        return None


def _reply(status=200, headers=(), body=b"<html>watched page</html>"):
    head = [f"HTTP/1.1 {status} X", f"Content-Length: {len(body)}", "Connection: close", *headers]
    return ("\r\n".join(head) + "\r\n\r\n").encode() + body


@pytest.fixture
def network(monkeypatch):
    """Names from a table; the pinned transport runs over a recording backend."""
    table: dict[str, list[str]] = {}

    async def resolve(host, port):
        return list(table.get(host, []))

    monkeypatch.setattr(egress, "_resolve", resolve)
    for name in (
        "http_proxy",
        "HTTP_PROXY",
        "https_proxy",
        "HTTPS_PROXY",
        "all_proxy",
        "ALL_PROXY",
    ):
        monkeypatch.delenv(name, raising=False)
    backend = _Backend([])
    real = connect_pins.pinned_httpx_transport
    monkeypatch.setattr(
        connect_pins, "pinned_httpx_transport", lambda inner=None: real(inner=backend)
    )
    return table, backend


@pytest.fixture
async def db():
    async with aiosqlite.connect(":memory:") as conn:
        yield conn


async def _stored(db, url):
    try:
        cursor = await db.execute(
            "SELECT content_hash FROM web_monitoring_hashes WHERE url = ?", (url,)
        )
    except aiosqlite.OperationalError:
        return None
    row = await cursor.fetchone()
    return row[0] if row else None


async def test_a_redirect_to_a_non_public_address_is_refused(network, db):
    table, backend = network
    table["watched.example"] = [PUBLIC]
    backend.replies = [_reply(302, ["Location: http://127.0.0.1:5000/api/genesis/health"])]
    changed = await WebMonitoringJob(db=db)._check_source({"url": "http://watched.example/news"})
    assert changed is False
    assert backend.connects == [(PUBLIC, 80)]
    assert await _stored(db, "http://watched.example/news") is None


async def test_a_redirect_to_a_name_resolving_non_public_is_refused(network, db):
    table, backend = network
    table["watched.example"] = [PUBLIC]
    table["nas.example"] = ["192.168.1.10"]
    backend.replies = [_reply(301, ["Location: http://nas.example/"])]
    changed = await WebMonitoringJob(db=db)._check_source({"url": "http://watched.example/"})
    assert changed is False
    assert backend.connects == [(PUBLIC, 80)]


async def test_a_listed_non_public_url_is_refused_without_connecting(network, db):
    _, backend = network
    changed = await WebMonitoringJob(db=db)._check_source({"url": "http://10.0.0.5/status"})
    assert changed is False
    assert backend.connects == []


async def test_a_public_page_is_fetched_through_the_pin_and_hashed(network, db):
    table, backend = network
    table["watched.example"] = [PUBLIC]
    backend.replies = [_reply(302, ["Location: /moved"]), _reply()]
    changed = await WebMonitoringJob(db=db)._check_source({"url": "http://watched.example/"})
    assert changed is False  # first sight is the baseline
    assert backend.connects == [(PUBLIC, 80), (PUBLIC, 80)]
    assert await _stored(db, "http://watched.example/") is not None


async def test_a_stalled_guard_lookup_ends_within_the_fetch_timeout(network, db, monkeypatch):
    import asyncio

    from genesis.recon import web_monitoring

    _, backend = network
    never = asyncio.Event()
    cancelled: list[str] = []

    async def stall(host, port):
        try:
            await never.wait()
        except asyncio.CancelledError:
            cancelled.append(host)
            raise
        return []

    monkeypatch.setattr(egress, "_resolve", stall)
    monkeypatch.setattr(web_monitoring, "_FETCH_TIMEOUT_S", 0.05)
    changed = await WebMonitoringJob(db=db)._check_source({"url": "http://stall.example/"})
    assert cancelled == ["stall.example"]  # given up at the bound, not waited out
    assert changed is False
    assert backend.connects == []


async def test_the_check_and_the_connect_share_one_bound(network, db, monkeypatch):
    """The 30 s bound: the up-front check's lookup takes 10 s, the connect's own
    lookup another 10, so the connect is given the last 10, not a fresh 30."""
    _, backend = network
    now = {"t": 1000.0}

    async def slow(host, port):
        now["t"] += 10
        return [PUBLIC]

    monkeypatch.setattr(connect_pins, "_clock", lambda: now["t"])
    monkeypatch.setattr(egress, "_resolve", slow)
    backend.replies = [_reply()]
    await WebMonitoringJob(db=db)._check_source({"url": "http://slow.example/"})
    assert backend.connects == [(PUBLIC, 80)]
    assert backend.timeouts == [10]
