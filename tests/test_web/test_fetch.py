"""Tests for genesis.web.fetch — WebFetcher with HTML extraction."""

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from genesis.web.fetch import WebFetcher


def _make_httpx_response(
    text: str, content_type: str = "text/html", status_code: int = 200,
) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    resp.headers = {"content-type": content_type}
    resp.raise_for_status = MagicMock()
    return resp


def _make_scrapling_response(
    body: bytes, status: int = 200, content_type: str = "text/html",
) -> MagicMock:
    resp = MagicMock()
    resp.status = status
    resp.body = body
    resp.headers = {"content-type": content_type}
    return resp


SIMPLE_HTML = """
<html>
<head><title>Test Page</title></head>
<body>
<nav>Navigation</nav>
<h1>Hello World</h1>
<p>This is content.</p>
<script>alert('bad')</script>
<style>.x{color:red}</style>
<footer>Footer stuff</footer>
</body>
</html>
"""


@pytest.fixture
def fetcher():
    return WebFetcher(max_chars=50_000)


# ── httpx fallback path tests ────────────────────────────────────


@pytest.mark.asyncio
@patch("genesis.web.fetch._HAS_SCRAPLING", False)
async def test_fetch_html_extracts_text(fetcher: WebFetcher):
    mock_client = MagicMock()
    mock_client.get = AsyncMock(return_value=_make_httpx_response(SIMPLE_HTML))
    fetcher._client = mock_client
    result = await fetcher.fetch("https://example.com")
    assert result.title == "Test Page"
    assert "Hello World" in result.text
    assert "This is content" in result.text
    assert result.status_code == 200
    assert result.error is None
    assert result.client == "httpx"


@pytest.mark.asyncio
@patch("genesis.web.fetch._HAS_SCRAPLING", False)
async def test_fetch_plain_text(fetcher: WebFetcher):
    mock_client = MagicMock()
    mock_client.get = AsyncMock(
        return_value=_make_httpx_response("Plain text here", "text/plain"),
    )
    fetcher._client = mock_client
    result = await fetcher.fetch("https://example.com")
    assert "Plain text here" in result.text
    assert "<external-content" in result.text
    assert result.title == ""
    assert result.client == "httpx"


@pytest.mark.asyncio
@patch("genesis.web.fetch._HAS_SCRAPLING", False)
async def test_fetch_json(fetcher: WebFetcher):
    mock_client = MagicMock()
    mock_client.get = AsyncMock(
        return_value=_make_httpx_response('{"key": "value"}', "application/json"),
    )
    fetcher._client = mock_client
    result = await fetcher.fetch("https://example.com/api")
    assert '"key"' in result.text
    assert result.client == "httpx"


@pytest.mark.asyncio
@patch("genesis.web.fetch._HAS_SCRAPLING", False)
async def test_fetch_binary_returns_error(fetcher: WebFetcher):
    mock_client = MagicMock()
    mock_client.get = AsyncMock(
        return_value=_make_httpx_response("", "application/pdf"),
    )
    fetcher._client = mock_client
    result = await fetcher.fetch("https://example.com/doc.pdf")
    assert result.error is not None
    assert "Unsupported" in result.error
    assert result.client == "httpx"


@pytest.mark.asyncio
@patch("genesis.web.fetch._HAS_SCRAPLING", False)
async def test_fetch_http_error(fetcher: WebFetcher):
    exc = httpx.HTTPStatusError(
        "Not Found", request=MagicMock(), response=MagicMock(status_code=404),
    )
    mock_client = MagicMock()
    mock_client.get = AsyncMock(side_effect=exc)
    fetcher._client = mock_client
    result = await fetcher.fetch("https://example.com/missing")
    assert result.error is not None
    assert result.status_code == 404
    assert result.client == "httpx"


@pytest.mark.asyncio
@patch("genesis.web.fetch._HAS_SCRAPLING", False)
async def test_fetch_connection_error(fetcher: WebFetcher):
    mock_client = MagicMock()
    mock_client.get = AsyncMock(side_effect=httpx.ConnectError("refused"))
    fetcher._client = mock_client
    result = await fetcher.fetch("https://down.example.com")
    assert result.error is not None
    assert result.text == ""
    assert result.client == "httpx"


@pytest.mark.asyncio
@patch("genesis.web.fetch._HAS_SCRAPLING", False)
async def test_fetch_truncation(fetcher: WebFetcher):
    long_html = "<html><body><p>" + "x" * 1000 + "</p></body></html>"
    mock_client = MagicMock()
    mock_client.get = AsyncMock(return_value=_make_httpx_response(long_html))
    fetcher._client = mock_client
    result = await fetcher.fetch("https://example.com", max_chars=100)
    assert result.truncated is True
    assert "x" * 50 in result.text
    assert "<external-content" in result.text
    assert result.client == "httpx"


@pytest.mark.asyncio
@patch("genesis.web.fetch._HAS_SCRAPLING", False)
async def test_fetch_noise_stripping(fetcher: WebFetcher):
    mock_client = MagicMock()
    mock_client.get = AsyncMock(return_value=_make_httpx_response(SIMPLE_HTML))
    fetcher._client = mock_client
    result = await fetcher.fetch("https://example.com")
    assert "alert" not in result.text
    assert "Navigation" not in result.text
    assert "Footer stuff" not in result.text
    assert "color:red" not in result.text
    assert result.client == "httpx"


@pytest.mark.asyncio
@patch("genesis.web.fetch._HAS_SCRAPLING", True)
async def test_httpx_can_be_forced_when_scrapling_is_available(fetcher: WebFetcher):
    mock_client = MagicMock()
    mock_client.get = AsyncMock(return_value=_make_httpx_response(SIMPLE_HTML))
    fetcher._client = mock_client
    with patch(
        "genesis.web.fetch._scrapling_get",
        AsyncMock(side_effect=AssertionError("Scrapling must not run")),
    ) as scrapling_get:
        result = await fetcher.fetch("https://example.com", client="httpx")

    mock_client.get.assert_awaited_once()
    assert mock_client.get.call_args.args == ("https://example.com",)
    scrapling_get.assert_not_awaited()
    assert result.client == "httpx"


# ── Scrapling path tests ─────────────────────────────────────────


@pytest.mark.asyncio
@patch("genesis.web.fetch._HAS_SCRAPLING", True)
async def test_scrapling_html_extracts_text(fetcher: WebFetcher):
    mock_resp = _make_scrapling_response(SIMPLE_HTML.encode())
    with patch("genesis.web.fetch._scrapling_get", AsyncMock(return_value=mock_resp)) as get:
        result = await fetcher.fetch("https://example.com")
    assert result.title == "Test Page"
    assert "Hello World" in result.text
    assert result.status_code == 200
    assert result.error is None
    assert result.client == "scrapling"
    get.assert_awaited_once()
    assert get.call_args.args[0].url == "https://example.com"


@pytest.mark.asyncio
@patch("genesis.web.fetch._HAS_SCRAPLING", True)
async def test_scrapling_status_error(fetcher: WebFetcher):
    mock_resp = _make_scrapling_response(b"", status=403)
    with patch("genesis.web.fetch._scrapling_get", AsyncMock(return_value=mock_resp)):
        result = await fetcher.fetch("https://blocked.example.com")
    assert result.error is not None
    assert result.status_code == 403
    assert result.client == "scrapling"


@pytest.mark.asyncio
@patch("genesis.web.fetch._HAS_SCRAPLING", True)
async def test_scrapling_connection_error(fetcher: WebFetcher):
    with patch("genesis.web.fetch._scrapling_get", AsyncMock(side_effect=ConnectionError("refused"))):
        result = await fetcher.fetch("https://down.example.com")
    assert result.error is not None
    assert result.text == ""
    assert result.client == "scrapling"


@pytest.mark.asyncio
@patch("genesis.web.fetch._HAS_SCRAPLING", True)
async def test_scrapling_plain_text(fetcher: WebFetcher):
    mock_resp = _make_scrapling_response(b"Just plain text", content_type="text/plain")
    with patch("genesis.web.fetch._scrapling_get", AsyncMock(return_value=mock_resp)):
        result = await fetcher.fetch("https://example.com/plain")
    assert "Just plain text" in result.text
    assert "<external-content" in result.text
    assert result.client == "scrapling"


@pytest.mark.asyncio
@patch("genesis.web.fetch._HAS_SCRAPLING", True)
async def test_scrapling_unsupported_content_type(fetcher: WebFetcher):
    mock_resp = _make_scrapling_response(b"\x00\x01", content_type="application/pdf")
    with patch("genesis.web.fetch._scrapling_get", AsyncMock(return_value=mock_resp)):
        result = await fetcher.fetch("https://example.com/doc.pdf")
    assert result.error is not None
    assert "Unsupported" in result.error
    assert result.client == "scrapling"


@pytest.mark.asyncio
@patch("genesis.web.fetch._HAS_SCRAPLING", False)
async def test_fetch_truncation_reports_total_chars(fetcher: WebFetcher):
    long_html = "<html><body><p>" + "x" * 1000 + "</p></body></html>"
    mock_client = MagicMock()
    mock_client.get = AsyncMock(return_value=_make_httpx_response(long_html))
    fetcher._client = mock_client
    result = await fetcher.fetch("https://example.com", max_chars=100)
    assert result.truncated is True
    assert result.total_chars is not None
    assert result.total_chars > 100
    assert result.total_chars > len(result.text)


# ── Destination guard ────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(("has_scrapling", "client"), [(True, None), (False, None), (True, "httpx")])
@pytest.mark.parametrize("url", ["http://127.0.0.1:5000/", "http://[::1]/", "https://10.0.0.1/x", "file:///etc/hosts"])
async def test_non_public_destination_is_refused_before_fetching(fetcher: WebFetcher, has_scrapling, client, url):
    with (
        patch("genesis.web.fetch._HAS_SCRAPLING", has_scrapling),
        patch.object(fetcher, "_fetch_scrapling", new_callable=AsyncMock) as scrapling,
        patch.object(fetcher, "_fetch_httpx", new_callable=AsyncMock) as plain,
    ):
        result = await fetcher.fetch(url, client=client)
    assert result.error.startswith("destination not allowed: ")
    assert result.status_code == 0
    assert result.text == ""
    scrapling.assert_not_awaited()
    plain.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_5000_digit_host_is_a_failed_result_not_an_exception(fetcher: WebFetcher):
    with patch.object(fetcher, "_fetch_scrapling", new_callable=AsyncMock) as scrapling:
        result = await fetcher.fetch("http://" + "1" * 5000 + "/")
    assert result.error.startswith("destination not allowed: ")
    scrapling.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_unexpected_check_error_is_a_failed_result(fetcher: WebFetcher, monkeypatch):
    from genesis.web import egress

    async def broken(host, port):
        raise RuntimeError("resolver fell over")

    monkeypatch.setattr(egress, "_resolve", broken)
    with patch.object(fetcher, "_fetch_scrapling", new_callable=AsyncMock) as scrapling:
        result = await fetcher.fetch("https://example.com/")
    assert result.error.startswith("destination not allowed: ")
    scrapling.assert_not_awaited()


# ── Connect-time pins, as WebFetcher uses them ───────────────────


def _fetch_module():
    # `genesis.web` re-exports a function named `fetch`, so import the module by path.
    import importlib

    return importlib.import_module("genesis.web.fetch")


def _stub_scrapling_args(monkeypatch):
    """Scrapling's request arguments without its fetcher extra (CI shards do not
    install it): the guard, the redirect loop and the pins under test are this
    repo's code, so they run unchanged."""
    monkeypatch.setattr(
        _fetch_module(),
        "_scrapling_request_args",
        lambda url, timeout: {"impersonate": "chrome", "timeout": timeout, "max_redirects": 30},
    )


@pytest.fixture
def public_resolver(monkeypatch):
    """Names resolve to a scripted list of answers (the last one repeats)."""
    from genesis.web import egress

    table: dict[str, list[list[str]]] = {}
    calls: list[str] = []

    async def fake(host, port):
        calls.append(host)
        answers = table.get(host) or [[]]
        return list(answers.pop(0) if len(answers) > 1 else answers[0])

    monkeypatch.setattr(egress, "_resolve", fake)
    fake.table = table
    fake.calls = calls
    return fake


@pytest.mark.asyncio
@patch("genesis.web.fetch._HAS_SCRAPLING", True)
async def test_fetch_reuses_a_checked_url_it_is_given(fetcher: WebFetcher, public_resolver):
    from genesis.web.egress import check_url

    public_resolver.table["example.com"] = [["93.184.216.34"]]
    checked = await check_url("https://example.com/a")
    mock_resp = _make_scrapling_response(b"text", content_type="text/plain")
    with patch("genesis.web.fetch._scrapling_get", AsyncMock(return_value=mock_resp)) as get:
        result = await fetcher.fetch(checked.url, checked=checked)
    assert result.error is None
    assert get.call_args.args[0] is checked
    assert public_resolver.calls == ["example.com"]  # the entry check only


@pytest.mark.asyncio
@patch("genesis.web.fetch._HAS_SCRAPLING", True)
async def test_fetch_rechecks_a_checked_url_for_another_url(fetcher: WebFetcher, public_resolver):
    from genesis.web.egress import check_url

    public_resolver.table["example.com"] = [["93.184.216.34"]]
    checked = await check_url("https://example.com/a")
    result = await fetcher.fetch("http://127.0.0.1/", checked=checked)
    assert result.error.startswith("destination not allowed: ")


@pytest.mark.asyncio
@patch("genesis.web.fetch._HAS_SCRAPLING", True)
async def test_scrapling_unresolved_name_is_a_dns_failure_not_a_refusal(fetcher: WebFetcher, monkeypatch):
    from genesis.web import connect_pins

    def no_session(**_kwargs):
        raise AssertionError("no connect may be attempted")

    monkeypatch.setattr(connect_pins, "_new_curl_session", no_session)
    _stub_scrapling_args(monkeypatch)
    result = await fetcher.fetch("https://nowhere.example/")
    assert result.error == "Could not resolve host: nowhere.example"
    assert result.status_code == 0
    assert result.client == "scrapling"


@pytest.mark.asyncio
@patch("genesis.web.fetch._HAS_SCRAPLING", True)
async def test_scrapling_redirect_refusal_is_a_failed_result(fetcher: WebFetcher):
    from genesis.web.egress import BlockedDestination

    with patch("genesis.web.fetch._scrapling_get", AsyncMock(side_effect=BlockedDestination("not a public address"))):
        result = await fetcher.fetch("https://example.com/")
    assert result.error == "destination not allowed: not a public address"
    assert result.status_code == 0
    assert result.text == ""


@pytest.mark.asyncio
@patch("genesis.web.fetch._HAS_SCRAPLING", True)
async def test_scrapling_rebinding_answer_never_reaches_loopback(fetcher: WebFetcher, public_resolver, monkeypatch):
    from genesis.web import connect_pins

    public_resolver.table["rebind.example"] = [["93.184.216.34"], ["127.0.0.1"]]
    pins: list = []

    class Session:
        pin = None
        trust_env = True

        async def request(self, method, url, **kwargs):
            pins.append(self.pin)
            response = MagicMock(status_code=200, primary_ip="93.184.216.34", headers={})
            return response

        async def close(self):
            pass

    monkeypatch.setattr(connect_pins, "_new_curl_session", lambda **_kw: Session())
    _stub_scrapling_args(monkeypatch)
    monkeypatch.setattr(
        _fetch_module(), "_scrapling_response",
        lambda raw: _make_scrapling_response(b"ok", content_type="text/plain"),
    )
    result = await fetcher.fetch("https://rebind.example/")
    assert result.error is None
    assert pins == ["::93.184.216.34:"]


def test_scrapling_request_args_keep_scrapling_impersonation():
    fetch_mod = _fetch_module()
    if not fetch_mod._HAS_SCRAPLING:
        pytest.skip("Scrapling is not installed")
    args = fetch_mod._scrapling_request_args("https://example.com/", 7.0)
    assert args["impersonate"] == "chrome"
    assert args["timeout"] == 7.0
    assert args["headers"].get("referer") == "https://www.google.com/"
    assert args["max_redirects"] == 30


@pytest.mark.asyncio
@patch("genesis.web.fetch._HAS_SCRAPLING", False)
async def test_httpx_refusal_from_the_transport_is_a_failed_result(fetcher: WebFetcher):
    from genesis.web.egress import BlockedDestination

    mock_client = MagicMock()
    mock_client.get = AsyncMock(side_effect=BlockedDestination("not a public address"))
    fetcher._client = mock_client
    result = await fetcher.fetch("https://example.com/")
    assert result.error == "destination not allowed: not a public address"
    assert result.status_code == 0


def test_httpx_client_is_pinned_without_a_proxy():
    from genesis.web import connect_pins

    client = WebFetcher()._get_httpx_client()
    assert isinstance(client._transport._pool._network_backend, connect_pins.PinnedNetworkBackend)


def test_httpx_client_keeps_an_env_proxy_and_logs_once(monkeypatch, caplog):
    import logging

    from genesis.web import connect_pins

    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    monkeypatch.setattr(connect_pins, "_proxy_logged", False)
    with caplog.at_level(logging.INFO, logger="genesis.web.connect_pins"):
        first = WebFetcher()._get_httpx_client()
        WebFetcher()._get_httpx_client()
    mounted = [t for t in first._mounts.values() if t is not None]
    assert mounted, "the env proxy must stay in effect"
    # Routes the proxy does not take still use the pinned default transport.
    assert isinstance(first._transport._pool._network_backend, connect_pins.PinnedNetworkBackend)
    assert len([r for r in caplog.records if "proxy" in r.getMessage()]) == 1


@pytest.mark.asyncio
@patch("genesis.web.fetch._HAS_SCRAPLING", False)
async def test_fetch_fails_closed_when_the_pinned_transport_cannot_be_built(fetcher: WebFetcher):
    def broken():
        raise RuntimeError("httpx transport has no _network_backend")

    fetcher._get_httpx_client = broken
    result = await fetcher.fetch("https://example.com")
    assert result.text == ""
    assert result.error is not None and "fetch unavailable" in result.error



@pytest.mark.asyncio
@patch("genesis.web.fetch._HAS_SCRAPLING", False)
@pytest.mark.parametrize("error", [ImportError("socksio is not installed"), ValueError("bad proxy scheme")])
async def test_fetch_a_proxy_httpx_cannot_use_is_an_ordinary_failure(fetcher: WebFetcher, error):
    def broken():
        raise error

    fetcher._get_httpx_client = broken
    result = await fetcher.fetch("https://example.com")
    assert result.text == ""
    assert result.error is not None and "fetch unavailable" in result.error


@pytest.mark.asyncio
@pytest.mark.parametrize("client", [None, "httpx"])
async def test_a_stalled_guard_lookup_is_a_timeout_within_the_fetch_timeout(monkeypatch, client):
    import asyncio

    from genesis.web import egress

    never = asyncio.Event()

    async def stall(host, port):
        await never.wait()
        return []

    monkeypatch.setattr(egress, "_resolve", stall)
    fetcher = WebFetcher(timeout_s=0.05)
    with (
        patch.object(fetcher, "_fetch_scrapling", new_callable=AsyncMock) as scrapling,
        patch.object(fetcher, "_fetch_httpx", new_callable=AsyncMock) as plain,
    ):
        result = await fetcher.fetch("https://stall.example/", client=client)
    # The lookup was bounded by the fetch's own timeout: the error names it.
    assert "timed out" in result.error and "took over 0.05 s" in result.error
    assert not result.error.startswith("destination not allowed")
    assert result.status_code == 0 and result.text == ""
    scrapling.assert_not_called()
    plain.assert_not_called()


@pytest.fixture
def slow_entry_check(monkeypatch):
    """A controlled clock, and a lookup for slow.example that takes 15 s of it."""
    from genesis.web import connect_pins, egress

    now = {"t": 1000.0}

    async def lookup(host, port):
        now["t"] += 15
        return ["93.184.216.34"]

    monkeypatch.setattr(connect_pins, "_clock", lambda: now["t"])
    monkeypatch.setattr(egress, "_resolve", lookup)
    return now


@pytest.mark.asyncio
@patch("genesis.web.fetch._HAS_SCRAPLING", True)
async def test_curl_gets_only_the_time_the_entry_check_left(slow_entry_check, monkeypatch):
    from genesis.web import connect_pins

    sent: list = []

    class Session:
        pin = None
        trust_env = True

        async def request(self, method, url, **kwargs):
            sent.append(kwargs["timeout"])
            return MagicMock(status_code=200, primary_ip="93.184.216.34", headers={})

        async def close(self):
            pass

    monkeypatch.setattr(connect_pins, "_new_curl_session", lambda **_kw: Session())
    _stub_scrapling_args(monkeypatch)
    monkeypatch.setattr(
        _fetch_module(), "_scrapling_response",
        lambda raw: _make_scrapling_response(b"ok", content_type="text/plain"),
    )
    result = await WebFetcher(timeout_s=20).fetch("https://slow.example/")
    assert result.error is None
    assert sent == [5]  # 20 s, less the 15 s the entry check took


@pytest.mark.asyncio
@patch("genesis.web.fetch._HAS_SCRAPLING", False)
async def test_httpx_connect_gets_only_the_time_the_entry_check_left(slow_entry_check):
    from genesis.web import connect_pins

    fetcher = WebFetcher(timeout_s=20)
    mock_client = MagicMock()
    mock_client.get = AsyncMock(return_value=_make_httpx_response("ok", "text/plain"))
    fetcher._client = mock_client
    result = await fetcher.fetch("https://slow.example/")
    assert result.error is None
    timeout = mock_client.get.call_args.kwargs["timeout"]
    assert timeout.connect == 5  # its lookup and connect share what the entry check left
    assert timeout.read == 20
    # Every redirect hop shares the same deadline: 5 s from now (connect_pins).
    deadline = mock_client.get.call_args.kwargs["extensions"][connect_pins.DEADLINE_KEY]
    assert deadline - connect_pins._clock() == 5


@pytest.mark.asyncio
@pytest.mark.parametrize("client", [None, "httpx"])
async def test_an_entry_check_that_uses_the_whole_timeout_starts_no_backend(
    slow_entry_check, client
):
    fetcher = WebFetcher(timeout_s=15)
    with (
        patch.object(fetcher, "_fetch_scrapling", new_callable=AsyncMock) as scrapling,
        patch.object(fetcher, "_fetch_httpx", new_callable=AsyncMock) as plain,
    ):
        result = await fetcher.fetch("https://slow.example/", client=client)
    assert "timed out" in result.error and "15 s" in result.error
    scrapling.assert_not_called()
    plain.assert_not_called()


@pytest.mark.asyncio
async def test_a_stalled_lookup_in_the_proxy_hook_is_the_fetchs_timeout_error(monkeypatch):
    """Behind an environment proxy the request hook judges each URL; a lookup
    that stalls there returns the fetch's timeout error, not an exception, and
    the request is never sent (the proxy name cannot resolve, so a sent request
    would fail with a different error)."""
    import asyncio

    from genesis.web import connect_pins, egress

    never = asyncio.Event()

    async def stall(host, port):
        await never.wait()
        return []

    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setattr(connect_pins, "_proxy_logged", True)
    monkeypatch.setattr(egress, "_resolve", stall)
    # Room for building the proxied client, so the hook's own lookup is what
    # runs out (a deadline gone before the hook is its own, tested elsewhere).
    deadline = connect_pins._clock() + 0.5
    body, status, _, error = await WebFetcher(timeout_s=0.5)._fetch_httpx(
        "https://stall.example/", deadline
    )
    assert (body, status) == ("", 0)
    assert error is not None and "looking up stall.example" in error
