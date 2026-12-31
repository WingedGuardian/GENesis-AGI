"""The fetch destination guard: which addresses a web fetch may reach.

Every address is pinned here rather than left to ``ipaddress.is_global``, whose
membership has moved between CPython versions. Names go through a fake
resolver; only numeric spellings, which never reach DNS, use the real one.
"""

from __future__ import annotations

import socket
import sys

import pytest

from genesis.web import egress
from genesis.web.egress import BlockedDestination, check_url, is_public, public_addresses

# Addresses from every range the guard refuses outright, keyed by that range.
REFUSED_OUTRIGHT = {
    "0/8": ["0.0.0.0", "0.1.2.3"],  # noqa: S104 - an address under test, nothing binds
    "10/8": ["10.0.0.1", "10.255.255.255"],
    "100.64/10": ["100.64.0.1", "100.127.255.254"],
    "127/8": ["127.0.0.1", "127.255.255.254"],
    "169.254/16": ["169.254.169.254", "169.254.0.1"],
    "172.16/12": ["172.16.0.1", "172.31.255.255"],
    "192.0.0/24": ["192.0.0.1", "192.0.0.255"],
    "192.168/16": ["192.168.0.1", "192.168.255.254"],
    "198.18/15": ["198.18.0.1", "198.19.255.255"],
    "224/4": ["224.0.0.1", "239.255.255.255"],
    "240/4": ["240.0.0.1", "255.255.255.255"],
    "::/96": ["::", "::5", "::ffff"],
    "::1": ["::1"],
    "fc00::/7": ["fc00::1", "fd7a:115c:a1e0::1", "fdff::1"],
    "fe80::/10": ["fe80::1", "febf::1"],
    "fec0::/10": ["fec0::1", "feff::1"],
    "ff00::/8": ["ff02::1", "ff0e::1"],
    # IPv4-translated (::ffff:0:0:0/96), refused even when the v4 is public.
    "::ffff:0:0:0/96": ["::ffff:0:808:808", "::ffff:0:127.0.0.1"],
    "64:ff9b:1::/48": ["64:ff9b:1::1", "64:ff9b:1:ffff::1"],
    # IANA marks these not globally reachable; CPython 3.12's is_global misses them.
    "100:0:0:1::/64": ["100:0:0:1::1", "100::1:ffff:ffff:ffff:ffff"],  # RFC 9780 dummy prefix
    "3fff::/20": ["3fff::1", "3fff:fff:ffff:ffff::1"],  # RFC 9637 documentation
    "5f00::/16": ["5f00::1", "5f00:ffff:ffff::1"],  # RFC 9602 SRv6 SIDs
}
# IPv6 forms that carry a v4 address: the v4 decides.
REFUSED_EMBEDDED = {
    "v4-mapped": [
        "::ffff:127.0.0.1",
        "::ffff:10.0.0.1",
        "::ffff:100.64.0.1",
        "::ffff:169.254.169.254",
    ],
    "nat64": ["64:ff9b::7f00:1", "64:ff9b::a00:1", "64:ff9b::6440:1"],
    "6to4": ["2002:7f00:1::", "2002:a9fe:a9fe::1", "2002:c0a8:101::1"],
    "v4-compatible": ["::127.0.0.1"],
}
# Not in the fixed list, but not globally routable either.
REFUSED_NOT_GLOBAL = {
    "not-global": ["192.0.2.1", "198.51.100.7", "203.0.113.5", "2001:db8::1", "100::1"],
    # IETF-reserved IPv6 outside global unicast (2000::/3): never on the internet.
    "outside-2000::/3": ["100:0:0:2::1", "4000::1", "e000::1", "1000::1"],
}
PUBLIC = [
    "8.8.8.8",
    "1.1.1.1",
    "93.184.216.34",
    "2606:4700:4700::1111",
    "2a00:1450:4001:80b::200e",
    "::ffff:8.8.8.8",
    "64:ff9b::808:808",
    "2002:808:808::1",
    "3fff:1000::1",  # just past the 3fff::/20 documentation range
]

# The IANA IPv6 Special-Purpose Address Registry (last updated 2025-10-09): one
# address from every block marked not globally reachable, each refused whatever
# the running CPython's is_global says. (2001::/23 lists globally reachable
# exceptions; those are not refusals of this table.)
IANA_V6_NOT_GLOBALLY_REACHABLE = {
    "::1/128": "::1",
    "::/128": "::",
    "::ffff:0:0/96": "::ffff:10.0.0.1",
    "64:ff9b:1::/48": "64:ff9b:1::1",
    "100::/64": "100::1",
    "100:0:0:1::/64": "100:0:0:1::1",
    "2001::/23": "2001:100::1",
    "2001:2::/48": "2001:2::1",
    "2001:10::/28": "2001:10::1",  # deprecated ORCHID, no value listed
    "2001:db8::/32": "2001:db8::1",
    "3fff::/20": "3fff::1",
    "5f00::/16": "5f00::1",
    "fc00::/7": "fd00::1",
    "fe80::/10": "fe80::1",
}


@pytest.mark.parametrize(
    "ip",
    [pytest.param(ip, id=block) for block, ip in IANA_V6_NOT_GLOBALLY_REACHABLE.items()],
)
def test_every_iana_v6_block_not_globally_reachable_is_refused(ip):
    assert is_public(ip) is False


def _cases(*tables):
    return [
        pytest.param(ip, id=f"{name}:{ip}")
        for table in tables
        for name, ips in table.items()
        for ip in ips
    ]


@pytest.mark.parametrize("ip", _cases(REFUSED_OUTRIGHT, REFUSED_EMBEDDED, REFUSED_NOT_GLOBAL))
def test_non_public_address_is_refused(ip):
    assert is_public(ip) is False


@pytest.mark.parametrize("ip", PUBLIC)
def test_public_address_is_allowed(ip):
    assert is_public(ip) is True


@pytest.mark.parametrize("ip", ["not-an-ip", "", "127.1", "0177.0.0.1"])
def test_an_unparseable_address_is_not_public(ip):
    assert is_public(ip) is False


def test_scoped_v6_address_is_classified_without_its_zone():
    assert is_public("fe80::1%eth0") is False


def test_dashboard_trusted_networks_are_refused(monkeypatch):
    monkeypatch.setenv("GENESIS_DASHBOARD_TRUSTED_NETWORKS", "8.8.4.0/24,2a00:1450::/32")
    assert is_public("8.8.4.4") is False
    assert is_public("2a00:1450:4001:80b::200e") is False
    assert is_public("::ffff:8.8.4.4") is False
    assert is_public("8.8.8.8") is True


def test_operator_trusted_networks_hold_without_the_dashboard(monkeypatch):
    # The guard reads the ranges from a module of its own, not from the dashboard.
    monkeypatch.setitem(sys.modules, "genesis.dashboard.auth", None)
    monkeypatch.setenv("GENESIS_DASHBOARD_TRUSTED_NETWORKS", "8.8.4.0/24")
    assert is_public("8.8.4.4") is False
    assert is_public("127.0.0.1") is False
    assert is_public("8.8.8.8") is True


def test_trusted_networks_are_read_once_per_process(monkeypatch):
    monkeypatch.setenv("GENESIS_DASHBOARD_TRUSTED_NETWORKS", "8.8.4.0/24")
    assert is_public("8.8.4.4") is False
    monkeypatch.setenv("GENESIS_DASHBOARD_TRUSTED_NETWORKS", "9.9.9.0/24")
    assert is_public("8.8.4.4") is False
    assert is_public("9.9.9.9") is True


def test_dashboard_and_guard_share_one_trusted_network_list(monkeypatch):
    from genesis.dashboard import auth
    from genesis.util import trusted_networks

    monkeypatch.setenv("GENESIS_DASHBOARD_TRUSTED_NETWORKS", "198.51.100.0/24, bad")
    assert auth._trusted_networks() == trusted_networks.trusted_networks()
    assert auth._DEFAULT_TRUSTED_NETWORKS == trusted_networks.DEFAULT_TRUSTED_NETWORKS
    assert auth._LOOPBACK_NETWORKS == trusted_networks.LOOPBACK_NETWORKS


# ── Resolution ──────────────────────────────────────────────────────────


@pytest.fixture
def resolver(monkeypatch):
    """A fake resolver: names map to addresses; every lookup is recorded."""
    table: dict[str, list[str]] = {}
    calls: list[tuple[str, int]] = []

    async def fake(host, port):
        calls.append((host, port))
        return list(table.get(host, []))

    monkeypatch.setattr(egress, "_resolve", fake)
    fake.table = table
    fake.calls = calls
    return fake


async def test_public_name_returns_its_addresses(resolver):
    resolver.table["example.com"] = ["93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"]
    assert await public_addresses("example.com", 443) == [
        "93.184.216.34",
        "2606:2800:220:1:248:1893:25c8:1946",
    ]
    assert resolver.calls == [("example.com", 443)]


async def test_any_non_public_answer_refuses_the_name(resolver):
    resolver.table["mixed.example"] = ["93.184.216.34", "127.0.0.1"]
    with pytest.raises(BlockedDestination) as info:
        await public_addresses("mixed.example", 80)
    assert info.value.reason


async def test_an_unresolvable_name_is_not_refused(resolver):
    assert await public_addresses("nowhere.example", 443) == []
    assert (await check_url("https://nowhere.example/x")).url == "https://nowhere.example/x"


@pytest.mark.parametrize("host", ["127.0.0.1", "[::1]", "::1", "[::ffff:127.0.0.1]", "10.1.2.3"])
async def test_an_ip_literal_is_classified_without_resolving(resolver, host):
    with pytest.raises(BlockedDestination):
        await public_addresses(host, 80)
    assert resolver.calls == []


async def test_a_public_literal_is_returned_without_resolving(resolver):
    assert await public_addresses("[2606:4700:4700::1111]", 443) == ["2606:4700:4700::1111"]
    assert await public_addresses("8.8.8.8", 443) == ["8.8.8.8"]
    assert resolver.calls == []


# Hosts a WHATWG URL parser (browsers, Node) reads as IPv4 addresses, with the
# address it reads; None = refused. Judged without resolving.
WHATWG_NUMERIC = [
    ("2130706433", None),
    ("0177.0.0.1", None),
    ("0x7f.1", None),
    ("127.1", None),
    ("0", None),
    ("127.0.0.1.", None),
    ("0x7f.1.", None),
    ("2130706433.", None),
    ("0x.0x.0x.1", None),  # 0.0.0.1
    ("0x", None),  # 0.0.0.0
    ("1.2.3.4.5", None),  # ends in a number, five parts: not an address, refused
    ("256.1.1.1", None),
    ("1.2.3.08", None),  # 08 is not octal
    ("1..2", None),
    ("1.2.3.4.", "1.2.3.4"),
    ("8.8.8.8", "8.8.8.8"),
    ("0x8.0x8.0x8.0x8", "8.8.8.8"),
    ("134744072", "8.8.8.8"),
    ("0010.8.8.8", "8.8.8.8"),
]


@pytest.mark.parametrize(("host", "address"), WHATWG_NUMERIC)
async def test_numeric_hosts_are_judged_as_a_url_parser_reads_them(resolver, host, address):
    if address is None:
        with pytest.raises(BlockedDestination):
            await check_url(f"http://{host}/p")
    else:
        checked = await check_url(f"http://{host}/p")
        assert checked.host == address
        assert checked.url == f"http://{address}/p"
        assert checked.addresses == (address,)
    assert resolver.calls == []


@pytest.mark.parametrize(
    "host", ["localhost", "localhost.", "LOCALHOST", "foo.localhost", "a.b.localhost."]
)
async def test_localhost_names_are_refused_without_resolving(resolver, host):
    with pytest.raises(BlockedDestination):
        await check_url(f"http://{host}:8000/")
    assert resolver.calls == []


async def test_a_trailing_dot_is_dropped_from_the_checked_name(resolver):
    checked = await check_url("http://example.com./a")
    assert checked.host == "example.com"
    assert checked.url == "http://example.com/a"
    assert resolver.calls == [("example.com", 80)]


async def test_a_last_label_that_is_not_numeric_makes_a_name(resolver):
    checked = await check_url("http://0x7f.1.x/")
    assert checked.host == "0x7f.1.x"
    assert resolver.calls == [("0x7f.1.x", 80)]


@pytest.mark.parametrize("url", ["http://[v1.127.0.0.1]/", "http://[v1.x]/"])
async def test_a_bracketed_host_that_is_not_ipv6_is_refused(resolver, url):
    with pytest.raises(BlockedDestination):
        await check_url(url)
    assert resolver.calls == []


async def test_check_url_reports_what_it_judged(resolver):
    resolver.table["example.com"] = ["93.184.216.34", "2606:2800:220:1::1"]
    checked = await check_url("https://Example.com:8443/a")
    assert checked == egress.CheckedURL(
        url="https://example.com:8443/a",
        host="example.com",
        port=8443,
        addresses=("93.184.216.34", "2606:2800:220:1::1"),
    )
    assert (await check_url("http://[2606:4700:4700::1111]/")).port == 80
    v6 = await check_url("https://[2606:4700:4700::1111]/")
    assert (v6.host, v6.port, v6.addresses) == (
        "2606:4700:4700::1111",
        443,
        ("2606:4700:4700::1111",),
    )
    with pytest.raises(AttributeError):
        checked.url = "x"


async def test_full_width_loopback_literal_is_refused(resolver):
    with pytest.raises(BlockedDestination):
        await check_url("http://１２７．０．０．１/")
    assert resolver.calls == []


async def test_full_width_name_is_judged_as_its_ascii_form(resolver):
    with pytest.raises(BlockedDestination):
        await check_url("http://ｌｏｃａｌｈｏｓｔ:8000/")
    resolver.table["nas.example"] = ["10.0.0.9"]
    with pytest.raises(BlockedDestination):
        await check_url("http://ｎａｓ.example:8000/")
    assert resolver.calls == [("nas.example", 8000)]


async def test_idna_name_is_resolved_with_uts46_nontransitional(resolver):
    resolver.table["xn--fa-hia.example"] = ["10.0.0.5"]
    with pytest.raises(BlockedDestination):
        await check_url("https://faß.example/")
    assert resolver.calls == [("xn--fa-hia.example", 443)]


async def test_checked_url_carries_the_ascii_host_it_resolved(resolver):
    resolver.table["xn--bcher-kva.example"] = ["93.184.216.34"]
    assert (
        await check_url("https://Bücher.example/a?b=1")
    ).url == "https://xn--bcher-kva.example/a?b=1"


async def test_an_invalid_international_name_is_refused(resolver):
    with pytest.raises(BlockedDestination):
        await check_url("https://a‍b.example/")  # ZWJ, not valid in this position
    assert resolver.calls == []


# ── URL checks ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1\\@evil.example/",
        "http://evil.example\\.attacker.example/",
        "http://evil .example/",
        "http://evil.example%2f@127.0.0.1/",
        "http://127.0.0.1%2e/",
        "http://evil.example\x01/",
        "http://a@b@evil.example/",
    ],
)
async def test_an_ambiguous_authority_is_refused_before_resolving(resolver, url):
    resolver.table["evil.example"] = ["93.184.216.34"]
    with pytest.raises(BlockedDestination):
        await check_url(url)
    assert resolver.calls == []


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ftp://example.com/x",
        "gopher://example.com/",
        "data:text/plain,hi",
        "javascript:alert(1)",
    ],
)
async def test_a_non_http_scheme_is_refused(resolver, url):
    with pytest.raises(BlockedDestination):
        await check_url(url)
    assert resolver.calls == []


@pytest.mark.parametrize(
    "url", ["http:///path", "http://[::1/", "http://example.com:abc/", "https:"]
)
async def test_a_url_without_a_clear_host_is_refused(resolver, url):
    with pytest.raises(BlockedDestination):
        await check_url(url)


async def test_fragment_trick_is_judged_by_the_parsed_host(resolver):
    with pytest.raises(BlockedDestination):
        await check_url("http://127.0.0.1#@evil.example/")


async def test_checked_url_is_re_serialised_from_its_parts(resolver):
    resolver.table["example.com"] = ["93.184.216.34"]
    assert (
        await check_url("HTTPS://Example.COM/Path?q=1#f")
    ).url == "https://example.com/Path?q=1#f"
    assert (await check_url("https://example.com")).url == "https://example.com"
    assert (
        await check_url("http://user:pw@example.com:8080/a")
    ).url == "http://user:pw@example.com:8080/a"
    assert (
        await check_url("http://[2606:4700:4700::1111]:8080/x")
    ).url == "http://[2606:4700:4700::1111]:8080/x"
    assert ("example.com", 8080) in resolver.calls
    assert ("example.com", 443) in resolver.calls


async def test_blocked_destination_carries_a_reason():
    exc = BlockedDestination("short reason")
    assert exc.reason == "short reason"
    assert str(exc) == "short reason"


# ── The real resolver seam ──────────────────────────────────────────────


async def test_system_resolver_returns_nothing_for_an_unknown_name(monkeypatch):
    def fail(*_a, **_k):
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

    monkeypatch.setattr(socket, "getaddrinfo", fail)
    assert await egress._system_resolve("nowhere.example", 443) == []


async def test_system_resolver_returns_unique_addresses(monkeypatch):
    def answer(host, port, *_a, **_k):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2606:2800:220:1::1", port, 0, 0)),
        ]

    monkeypatch.setattr(socket, "getaddrinfo", answer)
    assert await egress._system_resolve("example.com", 443) == [
        "93.184.216.34",
        "2606:2800:220:1::1",
    ]


# ── A closed host grammar: one canonical host, checked once and for all ────


@pytest.mark.parametrize(
    "host",
    [
        "localhost..",
        "localhost...",
        "admin.localhost...",
        "a..b.example",
        ".example.com",
        "a" * 64 + ".example",
        ".".join(["a" * 63] * 4),  # 255 characters
        "exa!mple.com",
    ],
)
async def test_a_host_outside_the_grammar_is_refused_before_resolving(resolver, host):
    with pytest.raises(BlockedDestination):
        await check_url(f"http://{host}/")
    assert resolver.calls == []


@pytest.mark.parametrize("host", ["-a.example", "a-.example", "x.-.example", "-1.example"])
async def test_a_label_may_start_or_end_with_a_hyphen(resolver, host):
    # Real hosts use them, and no URL parser or resolver reads one as an address.
    checked = await check_url(f"http://{host}/")
    assert checked.host == host
    assert resolver.calls == [(host, 80)]


@pytest.mark.parametrize("host", ["1.2.3.-4", "0x-1", "127.0.0.-1"])
async def test_a_hyphenated_last_label_is_a_name_not_a_number(resolver, host):
    resolver.table[host] = ["127.0.0.1"]
    with pytest.raises(BlockedDestination):
        await check_url(f"http://{host}/")
    assert resolver.calls == [(host, 80)]


def test_the_254_character_case_is_really_254():
    assert len(".".join(["a" * 63] * 3 + ["a" * 61])) == 253
    assert len(".".join(["a" * 63] * 3 + ["a" * 62])) == 254


async def test_a_254_character_name_is_refused_and_253_allowed(resolver):
    with pytest.raises(BlockedDestination):
        await check_url("http://" + ".".join(["a" * 63] * 3 + ["a" * 62]) + "/")
    name = ".".join(["a" * 63] * 3 + ["a" * 61])
    assert (await check_url(f"http://{name}/")).host == name
    label = "b" * 63 + ".example"
    assert (await check_url(f"http://{label}/")).host == label


async def test_the_real_resolver_is_never_reached_by_a_name_idna_rejects(monkeypatch):
    # The system resolver answers [] for an empty label (idna refuses it before
    # any lookup), which the guard used to read as "unresolvable, allowed".
    assert await egress._system_resolve("localhost..", 80) == []
    reached = []

    async def spy(host, port):
        reached.append(host)
        return await egress._system_resolve(host, port)

    monkeypatch.setattr(egress, "_resolve", spy)
    for url in ("http://localhost../", "http://localhost.../", "http://admin.localhost.../"):
        with pytest.raises(BlockedDestination):
            await check_url(url)
    assert reached == []


def _random_host(rng) -> str:
    def label() -> str:
        kind = rng.choice(
            ["alpha", "alpha", "dec", "hex", "oct", "uni", "empty", "hyphen", "long", "localhost"]
        )
        if kind == "alpha":
            return "".join(rng.choice("abcXYZ019_-") for _ in range(rng.randint(1, 12)))
        if kind == "dec":
            return str(rng.randint(0, 2**33))
        if kind == "hex":
            return (
                "0"
                + rng.choice("xX")
                + "".join(rng.choice("0123456789abcdefABCDEF") for _ in range(rng.randint(0, 9)))
            )
        if kind == "oct":
            return "0" + "".join(rng.choice("01234567") for _ in range(rng.randint(1, 11)))
        if kind == "uni":
            return rng.choice(
                ["bücher", "ｌｏｃａｌｈｏｓｔ", "例え", "ＥＸＡＭＰＬＥ", "faß", "１２７"]
            )
        if kind == "empty":
            return ""
        if kind == "hyphen":
            return rng.choice(["-a", "a-", "-", "a-b"])
        if kind == "long":
            return "c" * rng.randint(60, 70)
        return "LocalHost"

    labels = [label() for _ in range(rng.randint(1, 5))]
    return ".".join(labels) + "." * rng.randint(0, 3)


async def test_check_url_is_idempotent_over_generated_hosts(resolver):
    import random

    rng = random.Random(20261228)
    passed = 0
    for _ in range(3000):
        host = _random_host(rng)
        url = f"http://{host}:8080/a/./b/../c?q=1"
        try:
            first = await check_url(url)
        except BlockedDestination:
            continue
        passed += 1
        second = await check_url(first.url)  # must not raise where the first passed
        assert second == first, (host, first, second)
    assert passed > 200  # the allowed side is exercised too (417 of 3000 with this seed)


async def test_any_string_leaves_check_url_only_as_blocked_destination(resolver):
    import contextlib
    import random

    rng = random.Random(7)
    alphabet = "ab0x.:/[]@%\\ \t。．‍-_#?" + "1" * 5
    for _ in range(3000):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 40)))
        for url in (text, f"http://{text}/", f"https://{text}"):
            with contextlib.suppress(BlockedDestination):
                await check_url(url)


async def test_a_5000_digit_host_is_refused_not_raised(resolver):
    with pytest.raises(BlockedDestination):
        await check_url("http://" + "1" * 5000 + "/")
    with pytest.raises(BlockedDestination):
        await public_addresses("1" * 5000, 80)


# ── Dot segments: removed at the source, for every backend ─────────────


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/a/./b/../c", "/a/c"),
        ("/../x", "/x"),
        ("/../../../http://other.example/x", "/http://other.example/x"),
        ("/a/..", "/"),
        ("/a/.", "/a/"),
        ("/a/b/", "/a/b/"),
        ("/a/%2e%2e/b", "/a/%2e%2e/b"),
        ("/a/%2E%2E/b", "/a/%2E%2E/b"),
        ("/a..b/c.d", "/a..b/c.d"),
        ("", ""),
        ("/", "/"),
    ],
)
async def test_dot_segments_are_removed_from_the_checked_path(resolver, path, expected):
    checked = await check_url(f"https://public.example{path}?q=../x#..")
    assert checked.url == f"https://public.example{expected}?q=../x#.."


# ── The guard's lookup is bounded by the caller's timeout ──────────────


@pytest.fixture
def stalled_resolver(monkeypatch):
    """A resolver that never answers: it waits on an event nothing sets."""
    import asyncio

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
    return cancelled


async def test_a_stalled_lookup_times_out_within_the_timeout(stalled_resolver):
    with pytest.raises(egress.GuardTimeout) as info:
        await check_url("https://stall.example/", timeout=0.05)
    # Given up at the timeout (the lookup was cancelled), and the error names it.
    assert stalled_resolver == ["stall.example"]
    assert "took over 0.05 s" in str(info.value)
    assert isinstance(info.value, TimeoutError)
    assert not isinstance(info.value, BlockedDestination)
    assert "timed out" in str(info.value)


async def test_public_addresses_takes_the_timeout_too(stalled_resolver):
    with pytest.raises(egress.GuardTimeout):
        await public_addresses("stall.example", 443, timeout=0.05)


async def test_a_lookup_within_its_timeout_is_unchanged(resolver):
    resolver.table["example.com"] = ["93.184.216.34"]
    checked = await check_url("https://example.com/", timeout=5)
    assert checked.addresses == ("93.184.216.34",)


async def test_a_literal_needs_no_lookup_so_no_timeout(stalled_resolver):
    checked = await check_url("https://93.184.216.34/", timeout=0.05)
    assert checked.addresses == ("93.184.216.34",)


# ── An empty query or fragment is kept, as curl keeps it ───────────────


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://public.example/a?", "https://public.example/a?"),
        ("https://public.example/a?#", "https://public.example/a?#"),
        ("https://public.example/a#", "https://public.example/a#"),
        ("https://public.example?", "https://public.example?"),
        ("https://public.example/a//b?q", "https://public.example/a//b?q"),
    ],
)
async def test_an_empty_query_or_fragment_is_kept(resolver, url, expected):
    checked = await check_url(url)
    assert checked.url == expected
    assert (await check_url(checked.url)) == checked


def test_a_runners_trusted_networks_do_not_reach_the_guard():
    """tests/conftest.py clears the dashboard's trusted-network override, so a
    runner that sets one (say, covering the public test addresses) cannot change
    what the guard refuses here."""
    import os

    assert "GENESIS_DASHBOARD_TRUSTED_NETWORKS" not in os.environ
    assert is_public("93.184.216.34")
