"""Connect-time pins: a fetch connects only to an address the guard judged.

Nothing here opens a socket to anything. Names go through a fake resolver; the
curl path runs against a fake session (the redirect loop, pins and backstop are
this module's code; curl's own connect is measured separately, see
``test_real_curl_handle_takes_the_pin``), and the httpx path runs real httpx and
httpcore over a recording in-memory network backend.
"""

from __future__ import annotations

import logging

import httpcore
import httpx
import pytest

from genesis.web import connect_pins, egress
from genesis.web.egress import BlockedDestination, check_url

PUBLIC = "93.184.216.34"
PUBLIC_2 = "93.184.216.35"
PUBLIC_V6 = "2606:2800:220:1::1"


@pytest.fixture
def resolver(monkeypatch):
    """A fake resolver: a name maps to a list of answers, one per lookup (the
    last answer repeats); every lookup is recorded."""
    table: dict[str, list[list[str]]] = {}
    calls: list[tuple[str, int]] = []

    async def fake(host, port):
        calls.append((host, port))
        answers = table.get(host)
        if not answers:
            return []
        return list(answers.pop(0) if len(answers) > 1 else answers[0])

    monkeypatch.setattr(egress, "_resolve", fake)
    fake.table = table
    fake.calls = calls
    return fake


@pytest.fixture(autouse=True)
def _proxy_not_yet_logged(monkeypatch):
    # The proxy environment itself is cleared for every web test (tests/test_web/conftest.py).
    monkeypatch.setattr(connect_pins, "_proxy_logged", False)


# ── The curl path: a fake session records what each request was pinned to ──


class FakeResponse:
    def __init__(self, status=200, headers=None, primary_ip=PUBLIC, content=b"ok", cookies=None):
        self.status_code = status
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        self.primary_ip = primary_ip
        self.content = content
        self.set_cookies = cookies or {}


class FakeCurlSession:
    """Stands in for the pinned curl_cffi session. ``script(request)`` returns a
    FakeResponse or raises; cookies a response sets are sent on later requests,
    as curl's cookie engine does within one session."""

    instances: list[FakeCurlSession] = []

    def __init__(self, script, **kwargs):
        self.script = script
        self.kwargs = kwargs
        self.pin = None
        self.trust_env = True
        self.cookies: dict[str, str] = {}
        self.requests: list[dict] = []
        self.closed = False
        FakeCurlSession.instances.append(self)

    async def request(self, method, url, **kwargs):
        request = {
            "method": method,
            "url": url,
            "pin": self.pin,
            "trust_env": self.trust_env,
            "cookies": dict(self.cookies),
            **kwargs,
        }
        self.requests.append(request)
        response = self.script(request)
        self.cookies.update(response.set_cookies)
        return response

    async def close(self):
        self.closed = True


@pytest.fixture
def curl(monkeypatch):
    """Install a scripted fake session; returns a setter for the script."""
    FakeCurlSession.instances = []
    state = {"script": lambda request: FakeResponse()}

    def factory(**kwargs):
        return FakeCurlSession(lambda request: state["script"](request), **kwargs)

    monkeypatch.setattr(connect_pins, "_new_curl_session", factory)

    def set_script(script):
        state["script"] = script

    set_script.sessions = FakeCurlSession.instances
    return set_script


ARGS = {"impersonate": "chrome", "timeout": 5, "max_redirects": 30, "allow_redirects": "safe"}


async def _get(url, args=ARGS, **kwargs):
    return await connect_pins.curl_request(await check_url(url), dict(args), **kwargs)


def _requests(curl):
    return [r for s in curl.sessions for r in s.requests]


async def test_curl_first_request_is_pinned_to_the_checked_address(resolver, curl):
    resolver.table["public.example"] = [[PUBLIC]]
    response = await _get("https://public.example/a")
    assert response.status_code == 200
    [request] = _requests(curl)
    assert request["pin"] == f"::{PUBLIC}:"
    assert request["allow_redirects"] is False
    assert request["trust_env"] is False  # an env proxy cannot silently undo the pin
    assert request["impersonate"] == "chrome"
    assert curl.sessions[0].closed


async def test_curl_ipv6_pin_is_bracketed(resolver, curl):
    resolver.table["v6.example"] = [[PUBLIC_V6]]
    curl(lambda request: FakeResponse(primary_ip=PUBLIC_V6))
    await _get("https://v6.example/")
    assert _requests(curl)[0]["pin"] == f"::[{PUBLIC_V6}]:"


async def test_curl_does_not_connect_when_the_name_did_not_resolve(resolver, curl):
    with pytest.raises(connect_pins.NameNotResolved) as info:
        await _get("https://nowhere.example/")
    assert not isinstance(info.value, BlockedDestination)
    assert "Could not resolve host: nowhere.example" in str(info.value)
    assert curl.sessions == []


async def test_curl_tries_each_checked_address_in_turn(resolver, curl):
    from curl_cffi.curl import CurlError

    resolver.table["two.example"] = [[PUBLIC, PUBLIC_2]]

    def script(request):
        if request["pin"] == f"::{PUBLIC}:":
            raise CurlError("connect failed")
        return FakeResponse(primary_ip=PUBLIC_2)

    curl(script)
    response = await _get("https://two.example/")
    assert response.primary_ip == PUBLIC_2
    assert [r["pin"] for r in _requests(curl)] == [f"::{PUBLIC}:", f"::{PUBLIC_2}:"]


async def test_curl_raises_the_last_error_when_every_address_fails(resolver, curl, monkeypatch):
    from curl_cffi.curl import CurlError

    monkeypatch.setattr(connect_pins, "_RETRY_DELAY_S", 0)
    resolver.table["down.example"] = [[PUBLIC]]

    def script(request):
        raise CurlError("connect failed")

    curl(script)
    with pytest.raises(CurlError):
        await _get("https://down.example/")
    # Scrapling's retry count is kept: three attempts on the one address.
    assert [r["pin"] for r in _requests(curl)] == [f"::{PUBLIC}:"] * 3


async def test_curl_rebinding_answer_never_reaches_loopback(resolver, curl):
    # The guard's lookup says public; any later lookup says loopback.
    resolver.table["rebind.example"] = [[PUBLIC], ["127.0.0.1"]]
    checked = await check_url("https://rebind.example/")
    response = await connect_pins.curl_request(checked, dict(ARGS))
    assert response.status_code == 200
    assert [r["pin"] for r in _requests(curl)] == [f"::{PUBLIC}:"]
    assert len(resolver.calls) == 1  # the request reused the guard's answer


async def test_curl_rebinding_on_a_redirect_hop_is_refused(resolver, curl):
    resolver.table["rebind.example"] = [[PUBLIC], ["127.0.0.1"]]
    curl(
        lambda request: (
            FakeResponse(302, {"Location": "/again"})
            if request["url"].endswith("/")
            else FakeResponse()
        )
    )
    with pytest.raises(BlockedDestination):
        await _get("https://rebind.example/")
    assert [r["pin"] for r in _requests(curl)] == [f"::{PUBLIC}:"]


@pytest.mark.parametrize(
    "location",
    [
        "http://127.0.0.1:5000/",
        "http://[::1]/",
        "http://2130706433/",
        "http://nas.example/",  # a private name
        "http://mixed.example/",  # a public name with a non-public answer
        "http://localhost/",
        "file:///etc/passwd",
    ],
)
async def test_curl_redirect_to_a_non_public_destination_is_refused_on_the_hop(
    resolver, curl, location
):
    resolver.table["public.example"] = [[PUBLIC]]
    resolver.table["nas.example"] = [["10.0.0.5"]]
    resolver.table["mixed.example"] = [[PUBLIC_2, "127.0.0.1"]]
    curl(lambda request: FakeResponse(302, {"Location": location}))
    with pytest.raises(BlockedDestination):
        await _get("https://public.example/")
    assert len(_requests(curl)) == 1


@pytest.mark.parametrize(
    ("status", "method", "expected"),
    [
        (301, "POST", "GET"),
        (302, "POST", "GET"),
        (303, "POST", "GET"),
        (303, "PUT", "GET"),
        (303, "HEAD", "HEAD"),
        (307, "POST", "POST"),
        (308, "POST", "POST"),
        (301, "GET", "GET"),
        (308, "PUT", "PUT"),
    ],
)
async def test_curl_redirect_method_handling(resolver, curl, status, method, expected):
    resolver.table["public.example"] = [[PUBLIC]]
    curl(
        lambda request: (
            FakeResponse(status, {"Location": "/next"})
            if request["url"].endswith("/start")
            else FakeResponse()
        )
    )
    await _get("https://public.example/start", method=method, data=b"body")
    first, second = _requests(curl)
    assert (first["method"], first["data"]) == (method, b"body")
    assert second["method"] == expected
    assert second["data"] == (None if expected != method else b"body")


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        ("/next?x=1", "https://public.example/next?x=1"),
        ("other", "https://public.example/dir/other"),
        ("../up", "https://public.example/up"),
        ("//public.example/abs", "https://public.example/abs"),
        ("https://public.example:8443/p", "https://public.example:8443/p"),
    ],
)
async def test_curl_relative_location_is_resolved_against_the_current_url(
    resolver, curl, location, expected
):
    resolver.table["public.example"] = [[PUBLIC]]
    curl(
        lambda request: (
            FakeResponse(302, {"Location": location})
            if request["url"].endswith("/dir/page")
            else FakeResponse()
        )
    )
    await _get("https://public.example/dir/page")
    assert _requests(curl)[1]["url"] == expected


async def test_curl_redirect_loop_stops_at_the_hop_bound(resolver, curl):
    resolver.table["loop.example"] = [[PUBLIC]]
    curl(lambda request: FakeResponse(302, {"Location": "/again"}))
    with pytest.raises(connect_pins.TooManyRedirects) as info:
        await _get("https://loop.example/", {**ARGS, "max_redirects": 3})
    assert "Maximum (3) redirects followed" in str(info.value)
    assert len(_requests(curl)) == 4  # the first request and three redirects


async def test_curl_unlimited_redirects_are_bounded_anyway(resolver, curl):
    resolver.table["loop.example"] = [[PUBLIC]]
    curl(lambda request: FakeResponse(302, {"Location": "/again"}))
    with pytest.raises(connect_pins.TooManyRedirects):
        await _get("https://loop.example/", {**ARGS, "max_redirects": -1})
    assert len(_requests(curl)) == connect_pins.DEFAULT_MAX_REDIRECTS + 1


async def test_curl_cookies_from_hop_one_are_sent_on_hop_two(resolver, curl):
    resolver.table["public.example"] = [[PUBLIC]]
    curl(
        lambda request: (
            FakeResponse(302, {"Location": "/two"}, cookies={"sid": "abc"})
            if request["url"].endswith("/one")
            else FakeResponse()
        )
    )
    await _get("https://public.example/one")
    assert len(curl.sessions) == 1  # one session per fetch
    first, second = _requests(curl)
    assert first["cookies"] == {}
    assert second["cookies"] == {"sid": "abc"}


async def test_curl_a_redirect_without_location_is_the_response(resolver, curl):
    resolver.table["public.example"] = [[PUBLIC]]
    curl(lambda request: FakeResponse(302))
    response = await _get("https://public.example/")
    assert response.status_code == 302
    assert len(_requests(curl)) == 1


# ── One deadline for the whole fetch: hops and retries share the timeout ──


@pytest.fixture
def clock(monkeypatch):
    """A controlled clock: time moves only when a test (or a retry pause) moves it."""
    state = {"now": 1000.0}

    def advance(seconds):
        state["now"] += seconds

    async def sleep(seconds):
        advance(seconds)

    monkeypatch.setattr(connect_pins, "_clock", lambda: state["now"])
    monkeypatch.setattr(connect_pins, "_sleep", sleep)
    advance.state = state
    return advance


async def test_curl_every_hop_gets_only_the_time_left(resolver, curl, clock):
    from curl_cffi.requests.exceptions import Timeout

    resolver.table["public.example"] = [[PUBLIC]]

    def script(request):
        clock(4)  # each hop takes four seconds
        return FakeResponse(302, {"Location": "/again"})

    curl(script)
    with pytest.raises(Timeout):
        await _get("https://public.example/", {**ARGS, "timeout": 10})
    assert [r["timeout"] for r in _requests(curl)] == [10, 6, 2]


async def test_curl_retries_get_only_the_time_left(resolver, curl, clock):
    from curl_cffi.curl import CurlError
    from curl_cffi.requests.exceptions import Timeout

    resolver.table["down.example"] = [[PUBLIC]]

    def script(request):
        clock(4)
        raise CurlError("connect failed")

    curl(script)
    with pytest.raises(Timeout):
        await _get("https://down.example/", {**ARGS, "timeout": 10})
    # 4 s, the 1 s retry pause, 4 s, then only the length of a pause is left: no third try.
    assert [r["timeout"] for r in _requests(curl)] == [10, 5]


async def test_curl_no_retry_pause_is_taken_when_the_deadline_falls_within_it(
    resolver, curl, clock
):
    from curl_cffi.curl import CurlError
    from curl_cffi.requests.exceptions import Timeout

    resolver.table["down.example"] = [[PUBLIC]]

    def script(request):
        clock(9.5)
        raise CurlError("connect failed")

    curl(script)
    with pytest.raises(Timeout):
        await _get("https://down.example/", {**ARGS, "timeout": 10})
    assert len(_requests(curl)) == 1
    assert clock.state["now"] - 1000 == 9.5  # the fetch ends at once, not after a 1 s pause


async def test_curl_a_deadline_under_a_millisecond_is_a_timeout_not_no_timeout(
    resolver, curl, clock
):
    # curl reads a timeout of 0 ms as "no timeout", so a sliver of time left ends the fetch.
    from curl_cffi.requests.exceptions import Timeout

    resolver.table["public.example"] = [[PUBLIC]]

    def script(request):
        clock(5 - 0.0004)
        return FakeResponse(302, {"Location": "/again"})

    curl(script)
    with pytest.raises(Timeout):
        await _get("https://public.example/", {**ARGS, "timeout": 5})
    assert len(_requests(curl)) == 1


async def test_curl_a_fetch_within_its_deadline_is_unchanged(resolver, curl, clock):
    resolver.table["public.example"] = [[PUBLIC]]

    def script(request):
        clock(1)
        return (
            FakeResponse(302, {"Location": "/two"})
            if request["url"].endswith("/one")
            else FakeResponse()
        )

    curl(script)
    response = await _get("https://public.example/one", {**ARGS, "timeout": 10})
    assert response.status_code == 200
    assert [r["timeout"] for r in _requests(curl)] == [10, 9]


async def test_curl_without_a_timeout_has_no_deadline(resolver, curl, clock):
    resolver.table["public.example"] = [[PUBLIC]]
    curl(lambda request: FakeResponse())
    await _get("https://public.example/", {**ARGS, "timeout": None})
    assert _requests(curl)[0]["timeout"] is None


async def test_curl_several_addresses_get_a_short_connect_timeout(resolver, curl, clock):
    from curl_cffi.curl import CurlError

    resolver.table["two.example"] = [[PUBLIC, PUBLIC_2]]

    def script(request):
        if request["pin"] == f"::{PUBLIC}:":
            clock(connect_pins.CONNECT_TIMEOUT_PER_ADDRESS_S)  # a dead address
            raise CurlError("connect timed out")
        return FakeResponse(primary_ip=PUBLIC_2)

    curl(script)
    await _get("https://two.example/", {**ARGS, "timeout": 30})
    bound = connect_pins.CONNECT_TIMEOUT_PER_ADDRESS_S
    assert bound < 30
    # (connect, read): curl_cffi caps the whole attempt at their sum, the time left.
    assert [r["timeout"] for r in _requests(curl)] == [(bound, 30 - bound), (bound, 30 - 2 * bound)]


async def test_curl_one_address_keeps_a_plain_timeout(resolver, curl, clock):
    resolver.table["public.example"] = [[PUBLIC]]
    curl(lambda request: FakeResponse())
    await _get("https://public.example/", {**ARGS, "timeout": 30})
    assert _requests(curl)[0]["timeout"] == 30


# ── Credentials stay with the host they were meant for ──

_SECRET_HEADERS = {
    "Authorization": "Bearer t",
    "cookie": "a=1",
    "Proxy-Authorization": "Basic p",
}


@pytest.mark.parametrize(
    "location",
    ["https://other.example/x", "http://public.example/x", "https://public.example:8443/x"],
)
async def test_curl_a_hop_to_another_origin_drops_credential_headers(resolver, curl, location):
    resolver.table["public.example"] = [[PUBLIC]]
    resolver.table["other.example"] = [[PUBLIC_2]]
    curl(
        lambda request: (
            FakeResponse(302, {"Location": location})
            if request["url"] == "https://public.example/"
            else FakeResponse(primary_ip=PUBLIC_2 if "other" in request["url"] else PUBLIC)
        )
    )
    headers = {**_SECRET_HEADERS, "User-Agent": "ua"}
    await _get("https://public.example/", {**ARGS, "headers": headers, "auth": ("user", "pass")})
    first, second = _requests(curl)
    assert first["headers"] == headers and first["auth"] == ("user", "pass")
    assert second["headers"] == {"User-Agent": "ua"}
    assert second.get("auth") is None
    assert headers == {**_SECRET_HEADERS, "User-Agent": "ua"}  # the caller's dict is untouched


async def test_curl_a_same_origin_hop_keeps_credential_headers(resolver, curl):
    resolver.table["public.example"] = [[PUBLIC]]
    curl(
        lambda request: (
            FakeResponse(302, {"Location": "/two"})
            if request["url"].endswith("/one")
            else FakeResponse()
        )
    )
    await _get("https://public.example/one", {**ARGS, "headers": dict(_SECRET_HEADERS)})
    first, second = _requests(curl)
    assert second["headers"] == _SECRET_HEADERS


@pytest.mark.parametrize("primary_ip", ["127.0.0.1", "93.184.216.99", "", "not-an-ip"])
async def test_curl_response_from_an_unchecked_address_is_dropped(resolver, curl, primary_ip):
    resolver.table["public.example"] = [[PUBLIC]]
    curl(lambda request: FakeResponse(primary_ip=primary_ip))
    with pytest.raises(BlockedDestination):
        await _get("https://public.example/")


async def test_curl_backstop_accepts_any_address_judged_in_this_fetch(resolver, curl):
    # A kept-alive connection from an earlier hop of the same fetch is fine.
    resolver.table["a.example"] = [[PUBLIC]]
    resolver.table["b.example"] = [[PUBLIC_2]]
    curl(
        lambda request: (
            FakeResponse(302, {"Location": "https://b.example/"})
            if "a.example" in request["url"]
            else FakeResponse(primary_ip=PUBLIC)
        )
    )
    response = await _get("https://a.example/")
    assert response.status_code == 200


async def test_curl_behind_an_env_proxy_skips_pins_and_logs_once(
    resolver, curl, monkeypatch, caplog
):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    resolver.table["public.example"] = [[PUBLIC]]
    curl(lambda request: FakeResponse(primary_ip="203.0.113.50"))  # the proxy's address
    with caplog.at_level(logging.INFO, logger="genesis.web.connect_pins"):
        first = await _get("https://public.example/")
        second = await _get("https://public.example/")
    assert first.status_code == second.status_code == 200
    # Python chose the proxy, so curl is handed it and reads no environment itself.
    assert all(
        r["pin"] is None and r["trust_env"] is False and r["proxy"] == "http://proxy.example:3128"
        for r in _requests(curl)
    )
    notes = [r for r in caplog.records if "proxy" in r.getMessage()]
    assert len(notes) == 1 and notes[0].levelno == logging.INFO


async def test_curl_behind_an_env_proxy_still_checks_each_hop(resolver, curl, monkeypatch):
    monkeypatch.setenv("https_proxy", "http://proxy.example:3128")
    monkeypatch.setenv("http_proxy", "http://proxy.example:3128")
    resolver.table["public.example"] = [[PUBLIC]]
    curl(lambda request: FakeResponse(302, {"Location": "http://127.0.0.1/"}))
    with pytest.raises(BlockedDestination):
        await _get("https://public.example/")


async def test_curl_behind_an_env_proxy_does_not_need_a_resolved_name(resolver, curl, monkeypatch):
    # The proxy resolves the target; an empty answer here is not a DNS failure.
    monkeypatch.setenv("ALL_PROXY", "http://proxy.example:3128")
    response = await _get("https://nowhere.example/")
    assert response.status_code == 200


@pytest.mark.parametrize(
    ("env", "url", "proxied"),
    [
        ({"https_proxy": "http://p:1"}, "https://x.example/", True),
        ({"HTTPS_PROXY": "http://p:1"}, "https://x.example/", True),
        ({"http_proxy": "http://p:1"}, "http://x.example/", True),
        ({"HTTP_PROXY": "http://p:1"}, "http://x.example/", False),  # libcurl ignores it
        ({"ALL_PROXY": "http://p:1"}, "http://x.example/", True),
        ({"all_proxy": "http://p:1"}, "https://x.example/", True),
        ({"https_proxy": "http://p:1", "no_proxy": "x.example"}, "https://x.example/", False),
        ({"https_proxy": "http://p:1", "NO_PROXY": ".example"}, "https://x.example/", False),
        ({"https_proxy": "http://p:1", "no_proxy": "other.example"}, "https://x.example/", True),
        ({"http_proxy": "http://p:1"}, "https://x.example/", False),
        ({}, "https://x.example/", False),
    ],
)
def test_curl_env_proxy_reading_follows_libcurl(monkeypatch, env, url, proxied):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert (connect_pins.curl_env_proxy(url) == "http://p:1") is proxied
    assert (connect_pins.curl_env_proxy(url) is None) is not proxied


async def test_curl_an_explicit_proxy_argument_skips_pins(resolver, curl):
    resolver.table["public.example"] = [[PUBLIC]]
    curl(lambda request: FakeResponse(primary_ip="203.0.113.50"))
    await _get("https://public.example/", {**ARGS, "proxy": "http://proxy.example:3128"})
    [request] = _requests(curl)
    assert request["pin"] is None
    assert request["proxy"] == "http://proxy.example:3128"
    assert request["trust_env"] is False
    assert "proxies" not in request


# ── Python decides each hop's route; curl follows that decision exactly ──


async def test_curl_a_host_python_proxies_goes_to_the_proxy_whatever_libcurl_reads(
    resolver, curl, monkeypatch
):
    # Python's no_proxy reading keeps one.invalid proxied; libcurl's own reading of
    # the trailing-dot entry would bypass the proxy and connect directly, unpinned.
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    monkeypatch.setenv("NO_PROXY", "one.invalid.")
    resolver.table["one.invalid"] = [[PUBLIC]]
    curl(lambda request: FakeResponse(primary_ip="203.0.113.50"))
    await _get("https://one.invalid/")
    [request] = _requests(curl)
    assert request["proxy"] == "http://proxy.example:3128"
    assert request["trust_env"] is False  # libcurl never reads the proxy environment
    assert request["pin"] is None


async def test_curl_explicit_proxies_without_this_scheme_leave_the_hop_pinned(resolver, curl):
    resolver.table["public.example"] = [[PUBLIC]]
    await _get("https://public.example/", {**ARGS, "proxies": {"http": "http://proxy.example:1"}})
    [request] = _requests(curl)
    assert request["pin"] == f"::{PUBLIC}:"
    assert request.get("proxy") is None and "proxies" not in request
    assert request["trust_env"] is False


@pytest.mark.parametrize(
    ("proxies", "url", "expected"),
    [
        ({"https": "http://p:1"}, "https://x.example/", "http://p:1"),
        ({"all": "http://p:2"}, "https://x.example/", "http://p:2"),
        ({"https": "http://p:1", "all": "http://p:2"}, "https://x.example/", "http://p:1"),
        (
            {"all": "http://p:2", "https://x.example": "http://p:3"},
            "https://x.example/",
            "http://p:3",
        ),
        ({"all://x.example": "http://p:4"}, "https://x.example/", "http://p:4"),
        ({"http": "http://p:1"}, "https://x.example/", None),
    ],
)
def test_curl_explicit_proxies_are_chosen_as_curl_cffi_chooses(proxies, url, expected):
    assert connect_pins.hop_proxy(url, {"proxies": proxies}) == expected


@pytest.mark.parametrize(
    ("proxy", "expected"),
    [
        ("socks5://p:1080", "socks5h://p:1080"),
        ("SOCKS5://p:1080", "socks5h://p:1080"),
        ("socks4://p:1080", "socks4a://p:1080"),
        ("socks://p:1080", "socks5h://p:1080"),
        ("socks5h://p:1080", "socks5h://p:1080"),
        ("http://p:3128", "http://p:3128"),
    ],
)
def test_curl_a_socks_proxy_resolves_the_name_itself(proxy, expected):
    """With socks5:// or socks4:// curl would look the name up locally and hand
    the proxy an address no check saw; the proxy-resolving variant is used."""
    assert connect_pins.hop_proxy("https://x.example/", {"proxy": proxy}) == expected


def _real_session_options():
    """Options that make a real curl fail before sending anything: the target's
    name is answered from the handle's own DNS cache and the interface cannot
    bind (45). A proxy with a scheme curl does not support fails first (7), so
    the error code says which route curl took."""
    from curl_cffi import CurlOpt

    return {
        CurlOpt.RESOLVE: ["one.invalid:443:198.51.100.9"],
        CurlOpt.INTERFACE: b"if!nosuchif0",
    }


_UNUSABLE_PROXY = "unsupported-scheme://192.0.2.1:3128"


async def test_real_curl_takes_the_proxy_python_chose_despite_libcurls_no_proxy(
    resolver, monkeypatch
):
    from curl_cffi.curl import CurlError

    monkeypatch.setenv("HTTPS_PROXY", _UNUSABLE_PROXY)
    monkeypatch.setenv("NO_PROXY", "one.invalid.")
    monkeypatch.setattr(connect_pins, "_RETRY_DELAY_S", 0)
    resolver.table["one.invalid"] = [[PUBLIC]]
    real = connect_pins._new_curl_session
    monkeypatch.setattr(
        connect_pins,
        "_new_curl_session",
        lambda **kw: real(curl_options=_real_session_options(), **kw),
    )
    with pytest.raises(CurlError) as info:
        await _get("https://one.invalid/", {"timeout": 3})
    assert info.value.code == 7, str(info.value)  # the proxy, not a direct connect (45)


async def test_real_pinned_session_empties_noproxy_on_every_handle(monkeypatch):
    # The session's own layer, independent of curl_cffi's trust_env handling: even
    # a session that trusts the environment cannot let no_proxy bypass the proxy.
    from curl_cffi.curl import CurlError

    monkeypatch.setenv("NO_PROXY", "one.invalid")
    session = connect_pins._new_curl_session(
        trust_env=True, timeout=3, curl_options=_real_session_options()
    )
    try:
        with pytest.raises(CurlError) as info:
            await session.get("https://one.invalid/", proxy=_UNUSABLE_PROXY)
    finally:
        await session.close()
    assert info.value.code == 7, str(info.value)


# ── A pin that cannot be allocated stops the request ──


def test_a_failed_pin_allocation_is_refused(monkeypatch):
    from curl_cffi import Curl
    from curl_cffi._wrapper import ffi

    monkeypatch.setattr(connect_pins, "_slist_append", lambda entry: ffi.NULL)
    handle = Curl()
    try:
        with pytest.raises(RuntimeError, match="pin"):
            connect_pins._set_connect_to(handle, "::93.184.216.34:")
        assert connect_pins._set_connect_to(handle, None) == 0  # no allocation asked for
    finally:
        handle.close()


async def test_a_failed_pin_allocation_releases_the_handle_and_sends_nothing(monkeypatch):
    from curl_cffi._wrapper import ffi

    monkeypatch.setattr(connect_pins, "_slist_append", lambda entry: ffi.NULL)
    session = connect_pins._new_curl_session(impersonate="chrome")
    released = []
    real_release = session.release_curl
    monkeypatch.setattr(
        session, "release_curl", lambda handle: (released.append(handle), real_release(handle))
    )
    try:
        session.pin = "::93.184.216.34:"
        with pytest.raises(RuntimeError, match="pin"):
            await session.pop_curl()
    finally:
        await session.close()
    assert len(released) == 1


def test_connect_to_entries():
    assert connect_pins.connect_to_entry("93.184.216.34") == "::93.184.216.34:"
    assert connect_pins.connect_to_entry("2606:2800:220:1::1") == "::[2606:2800:220:1::1]:"


def test_real_curl_handle_takes_the_pin():
    # curl_cffi's setopt cannot pass CONNECT_TO (it is a string list curl_cffi
    # only builds for headers and RESOLVE), so the pin goes on the handle
    # directly. Setting it touches no network.
    from curl_cffi import Curl

    handle = Curl()
    try:
        assert connect_pins._set_connect_to(handle, "::93.184.216.34:") == 0
        assert connect_pins._set_connect_to(handle, "::[2606:2800:220:1::1]:") == 0
        assert connect_pins._set_connect_to(handle, None) == 0
    finally:
        handle.close()


async def test_real_pinned_session_pins_every_handle_it_hands_out(monkeypatch):
    seen = []
    real = connect_pins._set_connect_to

    def spy(handle, entry):
        seen.append(entry)
        return real(handle, entry)

    monkeypatch.setattr(connect_pins, "_set_connect_to", spy)
    session = connect_pins._new_curl_session(impersonate="chrome")
    try:
        session.pin = "::93.184.216.34:"
        handle = await session.pop_curl()
        session.release_curl(handle)
        session.pin = None
        handle = await session.pop_curl()
        session.release_curl(handle)
    finally:
        await session.close()
    assert seen == ["::93.184.216.34:", None]


# ── The httpx path: real httpx over a recording in-memory network ─────────


class RecordingStream(httpcore.AsyncMockStream):
    def __init__(self, buffer, log):
        super().__init__(buffer)
        self.log = log

    async def write(self, buffer, timeout=None):
        self.log["written"].append(buffer)

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        self.log["sni"].append(server_hostname)
        return self


class RecordingBackend(httpcore.AsyncNetworkBackend):
    """Records every connect; ``replies`` maps a path to the response bytes."""

    def __init__(self, replies, refuse=()):
        self.replies = replies
        self.refuse = set(refuse)
        self.connects: list[tuple[str, int]] = []
        self.timeouts: list[float | None] = []
        self.log = {"written": [], "sni": []}

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.connects.append((host, port))
        self.timeouts.append(timeout)
        if host in self.refuse:
            raise httpcore.ConnectError("refused")
        return RecordingStream(list(self.replies.pop(0)), self.log)

    async def sleep(self, seconds):
        return None


def _reply(status=200, headers=(), body=b"ok"):
    head = [f"HTTP/1.1 {status} X", f"Content-Length: {len(body)}", "Connection: close", *headers]
    return [("\r\n".join(head) + "\r\n\r\n").encode() + body]


def _client(backend):
    return httpx.AsyncClient(
        transport=connect_pins.pinned_httpx_transport(inner=backend), follow_redirects=True
    )


async def test_httpx_connects_to_the_checked_address_with_the_name_for_tls(resolver):
    resolver.table["public.example"] = [[PUBLIC]]
    backend = RecordingBackend([_reply()])
    async with _client(backend) as client:
        response = await client.get("https://public.example/a")
    assert response.status_code == 200
    assert backend.connects == [(PUBLIC, 443)]
    assert backend.log["sni"] == ["public.example"]
    assert b"Host: public.example" in b"".join(backend.log["written"])


async def test_httpx_tries_each_checked_address_in_turn(resolver):
    resolver.table["two.example"] = [[PUBLIC, PUBLIC_2]]
    backend = RecordingBackend([_reply()], refuse={PUBLIC})
    async with _client(backend) as client:
        response = await client.get("http://two.example/")
    assert response.status_code == 200
    assert backend.connects == [(PUBLIC, 80), (PUBLIC_2, 80)]


async def test_httpx_does_not_connect_when_the_name_did_not_resolve(resolver):
    backend = RecordingBackend([_reply()])
    async with _client(backend) as client:
        with pytest.raises(httpx.ConnectError) as info:
            await client.get("http://nowhere.example/")
    assert "Could not resolve host: nowhere.example" in str(info.value)
    assert backend.connects == []


async def test_httpx_rebinding_answer_never_reaches_loopback(resolver):
    # The entry check sees a public address; the connect-time lookup sees loopback.
    resolver.table["rebind.example"] = [[PUBLIC], ["127.0.0.1"]]
    await check_url("http://rebind.example/")
    backend = RecordingBackend([_reply()])
    async with _client(backend) as client:
        with pytest.raises(BlockedDestination):
            await client.get("http://rebind.example/")
    assert backend.connects == []


@pytest.mark.parametrize(
    "location",
    [
        "http://127.0.0.1:5000/",
        "http://[::1]/",
        "http://nas.example/",
        "http://mixed.example/",
        "http://localhost/",
    ],
)
async def test_httpx_redirect_to_a_non_public_destination_is_refused_on_the_hop(resolver, location):
    resolver.table["public.example"] = [[PUBLIC]]
    resolver.table["nas.example"] = [["10.0.0.5"]]
    resolver.table["mixed.example"] = [[PUBLIC_2, "127.0.0.1"]]
    backend = RecordingBackend([_reply(302, [f"Location: {location}"])])
    async with _client(backend) as client:
        with pytest.raises(BlockedDestination):
            await client.get("http://public.example/")
    assert backend.connects == [(PUBLIC, 80)]


async def test_httpx_redirect_hop_rebinding_is_refused(resolver):
    resolver.table["rebind.example"] = [[PUBLIC], ["127.0.0.1"]]
    backend = RecordingBackend([_reply(302, ["Location: /again"])])
    async with _client(backend) as client:
        with pytest.raises(BlockedDestination):
            await client.get("http://rebind.example/")
    assert backend.connects == [(PUBLIC, 80)]


async def test_httpx_cookies_and_relative_location_carry_across_hops(resolver):
    resolver.table["public.example"] = [[PUBLIC]]
    backend = RecordingBackend(
        [_reply(302, ["Location: next", "Set-Cookie: sid=abc; Path=/"]), _reply()]
    )
    async with _client(backend) as client:
        response = await client.get("http://public.example/dir/page")
    assert str(response.url) == "http://public.example/dir/next"
    assert backend.connects == [(PUBLIC, 80), (PUBLIC, 80)]
    written = b"".join(backend.log["written"])
    second_request = written[written.index(b"GET /dir/next") :]
    assert b"sid=abc" in second_request


def test_httpx_transport_is_pinned(monkeypatch):
    transport = connect_pins.pinned_httpx_transport()
    assert isinstance(transport._pool._network_backend, connect_pins.PinnedNetworkBackend)


@pytest.mark.parametrize("missing", ["_pool", "_network_backend"])
def test_httpx_transport_fails_closed_when_the_backend_attribute_is_missing(monkeypatch, missing):
    """The pin replaces a private httpcore attribute; if a release renames it,
    no client is built (an unpinned one would connect anywhere)."""
    from types import SimpleNamespace

    class ChangedTransport:
        def __init__(self):
            if missing != "_pool":
                self._pool = SimpleNamespace()

    monkeypatch.setattr(connect_pins.httpx, "AsyncHTTPTransport", ChangedTransport)
    with pytest.raises(RuntimeError, match="_network_backend"):
        connect_pins.pinned_httpx_transport()
    with pytest.raises(RuntimeError, match="_network_backend"):
        connect_pins.guarded_httpx_client()


async def test_httpx_several_addresses_get_a_short_connect_timeout(resolver):
    resolver.table["two.example"] = [[PUBLIC, PUBLIC_2]]
    backend = RecordingBackend([_reply()], refuse={PUBLIC})
    async with httpx.AsyncClient(
        transport=connect_pins.pinned_httpx_transport(inner=backend), timeout=30
    ) as client:
        await client.get("http://two.example/")
    bound = connect_pins.CONNECT_TIMEOUT_PER_ADDRESS_S
    assert bound < 30
    assert backend.timeouts == [bound, bound]


async def test_httpx_one_address_keeps_the_callers_connect_timeout(resolver, clock):
    resolver.table["public.example"] = [[PUBLIC]]
    backend = RecordingBackend([_reply()])
    async with httpx.AsyncClient(
        transport=connect_pins.pinned_httpx_transport(inner=backend), timeout=30
    ) as client:
        await client.get("http://public.example/")
    assert backend.timeouts == [30]


async def test_httpx_a_shorter_caller_timeout_is_kept_with_several_addresses(resolver, clock):
    resolver.table["two.example"] = [[PUBLIC, PUBLIC_2]]
    backend = RecordingBackend([_reply()])
    async with httpx.AsyncClient(
        transport=connect_pins.pinned_httpx_transport(inner=backend), timeout=1
    ) as client:
        await client.get("http://two.example/")
    assert backend.timeouts == [1]


async def test_httpx_the_lookup_and_every_address_share_one_connect_deadline(monkeypatch, clock):
    """A 12 s connect: the guard's lookup takes 2 s, then each dead address its
    5 s bound, so the third address has no time left and the connect fails as a
    timeout after 12 s, not 2 + 3 x 5."""
    addresses = [PUBLIC, PUBLIC_2, "93.184.216.36"]

    async def slow_lookup(host, port):
        clock(2)
        return addresses

    class Dead(RecordingBackend):
        async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
            self.timeouts.append(timeout)
            clock(timeout)
            raise httpcore.ConnectTimeout("")

    monkeypatch.setattr(egress, "_resolve", slow_lookup)
    inner = Dead([])
    with pytest.raises(httpcore.ConnectTimeout) as raised:
        await connect_pins.PinnedNetworkBackend(inner).connect_tcp("three.example", 443, timeout=12)
    assert inner.timeouts == [5, 5]
    assert clock.state["now"] - 1000 == 12
    assert "timed out" in str(raised.value) and "12 s" in str(raised.value)


async def test_httpx_unix_sockets_are_refused():
    backend = connect_pins.PinnedNetworkBackend(RecordingBackend([]))
    with pytest.raises(httpcore.ConnectError):
        await backend.connect_unix_socket("/tmp/x.sock")


@pytest.mark.parametrize(
    ("env", "proxied"),
    [
        ({"HTTPS_PROXY": "http://p:1"}, True),
        ({"http_proxy": "http://p:1"}, True),
        ({"ALL_PROXY": "socks5://p:1"}, True),
        ({"NO_PROXY": "x.example"}, False),
        ({}, False),
    ],
)
def test_httpx_env_proxy_reading(monkeypatch, env, proxied):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert connect_pins.httpx_env_proxied() is proxied


async def test_curl_an_unreadable_redirect_location_is_a_refusal(resolver, curl):
    resolver.table["pub.example"] = [[PUBLIC]]
    curl(lambda request: FakeResponse(302, {"Location": "http://[::1]@pub.example/"}))
    with pytest.raises(BlockedDestination):
        await _get("https://pub.example/")


# ── httpx behind a proxy: every hop is judged before it is sent ──


async def test_httpx_behind_a_proxy_judges_each_redirect_hop(resolver, monkeypatch):
    resolver.table["pub.example"] = [[PUBLIC]]
    monkeypatch.setattr(connect_pins, "httpx_env_proxied", lambda: True)
    monkeypatch.setattr(connect_pins, "_proxy_logged", True)
    sent = []

    def handler(request):
        sent.append(str(request.url))
        return httpx.Response(302, headers={"Location": "http://127.0.0.1:5000/admin"})

    async with connect_pins.guarded_httpx_client(
        transport=httpx.MockTransport(handler), follow_redirects=True
    ) as client:
        with pytest.raises(BlockedDestination):
            await client.get("https://pub.example/")
    assert sent == ["https://pub.example/"]


async def test_httpx_behind_a_proxy_keeps_the_callers_request_hooks(resolver, monkeypatch):
    resolver.table["pub.example"] = [[PUBLIC]]
    monkeypatch.setattr(connect_pins, "httpx_env_proxied", lambda: True)
    monkeypatch.setattr(connect_pins, "_proxy_logged", True)
    seen = []

    async def mine(request):
        seen.append(str(request.url))

    async with connect_pins.guarded_httpx_client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, text="ok")),
        event_hooks={"request": [mine]},
    ) as client:
        resp = await client.get("https://pub.example/")
    assert resp.status_code == 200 and seen == ["https://pub.example/"]


# ── the real libcurl honours the pin (no packet leaves: the interface cannot bind) ──


@pytest.mark.parametrize("address", ["192.0.2.7", "2001:db8::7"])
async def test_real_curl_connects_to_the_pinned_address_not_the_name(address):
    """With the pin, curl skips the name and fails binding the interface for the
    pinned address (45), so nothing is sent. A ``.invalid`` name never resolves
    (RFC 6761), so curl reaching the interface step at all means it took the
    pinned address. No unpinned run: that would send the name to the system
    resolver, a real DNS query."""
    curl_cffi = pytest.importorskip("curl_cffi")

    async def code(pin):
        session = connect_pins._new_curl_session(
            allow_redirects=False,
            trust_env=False,
            timeout=3,
            curl_options={curl_cffi.CurlOpt.INTERFACE: b"if!nosuchif0"},
        )
        session.pin = pin
        try:
            await session.get("http://pinned.invalid/")
        except curl_cffi.CurlError as exc:
            return exc.code
        finally:
            await session.close()
        return 0

    assert await code(connect_pins.connect_to_entry(address)) == 45


async def test_httpx_proxy_exempt_host_is_still_pinned_against_rebinding(resolver, monkeypatch):
    """Only HTTP_PROXY is set, so an https URL goes direct. The name answers
    public to the up-front check and loopback at connect time: the pinned
    backend refuses the connect."""
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setattr(connect_pins, "_proxy_logged", True)
    resolver.table["rebind.example"] = [[PUBLIC], ["127.0.0.1"]]
    attempts = []

    class Recording(httpcore.AsyncNetworkBackend):
        async def connect_tcp(
            self, host, port, timeout=None, local_address=None, socket_options=None
        ):
            attempts.append(host)
            raise httpcore.ConnectError("no network in tests")

        async def connect_unix_socket(self, path, timeout=None, socket_options=None):
            raise httpcore.ConnectError("no unix sockets")

        async def sleep(self, seconds):
            return None

    real = connect_pins.pinned_httpx_transport
    monkeypatch.setattr(
        connect_pins, "pinned_httpx_transport", lambda inner=None: real(Recording())
    )
    async with connect_pins.guarded_httpx_client() as client:
        with pytest.raises(BlockedDestination):
            await client.get("https://rebind.example/")
    assert "127.0.0.1" not in attempts


def test_httpx_proxy_routes_keep_the_proxy_and_direct_routes_are_pinned(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("NO_PROXY", "internal.example")
    monkeypatch.setattr(connect_pins, "_proxy_logged", True)
    client = connect_pins.guarded_httpx_client()
    proxied = client._transport_for_url(httpx.URL("http://public.example/"))
    exempt = client._transport_for_url(httpx.URL("http://internal.example/"))
    https = client._transport_for_url(httpx.URL("https://public.example/"))
    assert proxied is not client._transport
    assert exempt is client._transport and https is client._transport
    assert isinstance(client._transport._pool._network_backend, connect_pins.PinnedNetworkBackend)


@pytest.mark.parametrize("name", ["proxy", "proxies", "mounts"])
def test_httpx_client_refuses_arguments_that_bypass_the_pin(name):
    value = {"all://": None} if name == "mounts" else "http://proxy.invalid:3128"
    with pytest.raises(TypeError, match=name):
        connect_pins.guarded_httpx_client(**{name: value})


# ── The guard's lookup on a redirect hop is bounded by the fetch's deadline ──


async def test_curl_a_stalled_lookup_on_a_redirect_hop_is_a_timeout(curl, monkeypatch):
    import asyncio

    from curl_cffi.requests.exceptions import Timeout

    never = asyncio.Event()
    cancelled: list[str] = []

    async def resolve(host, port):
        if host == "stall.example":
            try:
                await never.wait()
            except asyncio.CancelledError:
                cancelled.append(host)
                raise
        return [PUBLIC]

    monkeypatch.setattr(egress, "_resolve", resolve)
    curl(lambda request: FakeResponse(302, {"Location": "https://stall.example/"}))
    with pytest.raises(Timeout) as raised:
        await _get("https://public.example/", {**ARGS, "timeout": 0.2})
    # The hop's lookup was given up when the fetch's time ran out, not waited out.
    assert cancelled == ["stall.example"]
    assert "the 0.2 s timeout" in str(raised.value)
    assert [r["url"] for r in _requests(curl)] == ["https://public.example/"]


async def test_httpx_a_stalled_lookup_is_a_connect_timeout(monkeypatch):
    import asyncio

    never = asyncio.Event()

    async def resolve(host, port):
        await never.wait()
        return [PUBLIC]

    monkeypatch.setattr(egress, "_resolve", resolve)
    inner = RecordingBackend([])
    backend = connect_pins.PinnedNetworkBackend(inner)
    with pytest.raises(httpcore.ConnectTimeout):
        await backend.connect_tcp("stall.example", 443, timeout=0.05)
    assert inner.connects == []


# ── Redirect targets: RFC 3986 reference resolution, as curl resolves them ──

_RFC3986_BASE = "http://a/b/c/d;p?q"


@pytest.mark.parametrize(
    ("reference", "expected"),
    [
        # RFC 3986 section 5.4.1, normal examples.
        ("g:h", "g:h"),
        ("g", "http://a/b/c/g"),
        ("./g", "http://a/b/c/g"),
        ("g/", "http://a/b/c/g/"),
        ("/g", "http://a/g"),
        ("//g", "http://g"),
        ("?y", "http://a/b/c/d;p?y"),
        ("g?y", "http://a/b/c/g?y"),
        ("#s", "http://a/b/c/d;p?q#s"),
        ("g#s", "http://a/b/c/g#s"),
        ("g?y#s", "http://a/b/c/g?y#s"),
        (";x", "http://a/b/c/;x"),
        ("g;x", "http://a/b/c/g;x"),
        ("g;x?y#s", "http://a/b/c/g;x?y#s"),
        ("", "http://a/b/c/d;p?q"),
        (".", "http://a/b/c/"),
        ("./", "http://a/b/c/"),
        ("..", "http://a/b/"),
        ("../", "http://a/b/"),
        ("../g", "http://a/b/g"),
        ("../..", "http://a/"),
        ("../../", "http://a/"),
        ("../../g", "http://a/g"),
        # Section 5.4.2, abnormal examples (strict parser).
        ("../../../g", "http://a/g"),
        ("../../../../g", "http://a/g"),
        ("/./g", "http://a/g"),
        ("/../g", "http://a/g"),
        ("g.", "http://a/b/c/g."),
        (".g", "http://a/b/c/.g"),
        ("g..", "http://a/b/c/g.."),
        ("..g", "http://a/b/c/..g"),
        ("./../g", "http://a/b/g"),
        ("./g/.", "http://a/b/c/g/"),
        ("g/./h", "http://a/b/c/g/h"),
        ("g/../h", "http://a/b/c/h"),
        ("g;x=1/./y", "http://a/b/c/g;x=1/y"),
        ("g;x=1/../y", "http://a/b/c/y"),
        ("g?y/./x", "http://a/b/c/g?y/./x"),
        ("g?y/../x", "http://a/b/c/g?y/../x"),
        ("g#s/./x", "http://a/b/c/g#s/./x"),
        ("g#s/../x", "http://a/b/c/g#s/../x"),
        ("http:g", "http:g"),
    ],
)
def test_reference_resolution_follows_rfc3986(reference, expected):
    assert connect_pins.resolve_reference(_RFC3986_BASE, reference) == expected


@pytest.mark.parametrize(
    ("reference", "expected"),
    [
        ("objects/a//b", "https://example.com/dir/objects/a//b"),  # empty segments kept
        ("?", "https://example.com/dir/start?"),  # an empty query replaces the old one
        ("?#", "https://example.com/dir/start?#"),
        ("#", "https://example.com/dir/start?old=1#"),
        ("//other.example", "https://other.example"),
    ],
)
def test_reference_resolution_keeps_what_urljoin_drops(reference, expected):
    base = "https://example.com/dir/start?old=1"
    assert connect_pins.resolve_reference(base, reference) == expected


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        ("objects/a//b", "https://example.com/dir/objects/a//b"),
        ("?", "https://example.com/dir/start?"),
    ],
)
async def test_curl_follows_a_relative_location_as_curl_would(resolver, curl, location, expected):
    resolver.table["example.com"] = [[PUBLIC]]
    curl(
        lambda request: (
            FakeResponse(302, {"Location": location})
            if request["url"] == "https://example.com/dir/start?old=1"
            else FakeResponse()
        )
    )
    await _get("https://example.com/dir/start?old=1")
    assert [r["url"] for r in _requests(curl)] == ["https://example.com/dir/start?old=1", expected]


async def test_httpx_proxy_hook_bounds_its_lookup_by_the_connect_timeout(monkeypatch):
    import asyncio

    from genesis.web import egress

    never = asyncio.Event()

    async def stalled(host, port):
        await never.wait()
        return []

    monkeypatch.setattr(egress, "_resolve", stalled)
    request = httpx.Request("GET", "https://stall.example/", extensions={"timeout": {"connect": 0.05}})
    # Raised as httpx's own connect timeout (an HTTPError), as the pinned
    # backend does for the same lookup, so a client's error handling sees it.
    with pytest.raises(httpx.ConnectTimeout) as raised:
        await connect_pins._check_request(request)
    assert raised.value.request is request
    assert isinstance(raised.value.__cause__, egress.GuardTimeout)


async def test_httpx_proxy_hook_leaves_the_request_only_the_connect_time_left(monkeypatch, clock):
    """The hook's lookup counts against the request's connect timeout: the proxy
    (or pinned) connect that follows gets what is left; the other phases keep theirs."""

    async def slow_lookup(host, port):
        clock(0.3)
        return [PUBLIC]

    monkeypatch.setattr(egress, "_resolve", slow_lookup)
    timeout = {"connect": 1.0, "read": 1.0, "write": 1.0, "pool": 1.0}
    request = httpx.Request("GET", "https://slow.example/", extensions={"timeout": timeout})
    await connect_pins._check_request(request)
    assert request.extensions["timeout"]["connect"] == pytest.approx(0.7)
    assert request.extensions["timeout"]["read"] == 1.0
    assert timeout["connect"] == 1.0  # the caller's dict is not changed


async def test_httpx_every_redirect_hop_gets_only_the_time_left_before_the_fetch_deadline(
    monkeypatch, clock
):
    """httpx gives each redirect hop the request's full connect timeout; a fetch
    deadline carried on the request gives every hop only what is left, and a hop
    that starts past it fails as a timeout with a message, without being sent."""
    monkeypatch.setattr(connect_pins, "httpx_env_proxied", lambda: False)
    seen = []

    def handler(request):
        seen.append(request.extensions["timeout"]["connect"])
        clock(6)  # each hop takes 6 s of the fetch's 20
        n = len(seen)
        return httpx.Response(302, headers={"Location": f"https://pub.example/{n}"})

    deadline = connect_pins._clock() + 20
    async with connect_pins.guarded_httpx_client(
        transport=httpx.MockTransport(handler),
        follow_redirects=True,
        timeout=httpx.Timeout(20),
    ) as client:
        with pytest.raises(httpx.ConnectTimeout) as raised:
            await client.get(
                "https://pub.example/", extensions={connect_pins.DEADLINE_KEY: deadline}
            )
    assert seen == [20, 14, 8, 2]
    assert str(raised.value)
