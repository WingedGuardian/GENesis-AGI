"""Where a web fetch may connect: public internet addresses only.

The guard judges addresses, never host names. A host is normalised (UTS46 IDNA,
as httpx and curl do), resolved, and refused when ANY address it resolves to is
not public. A name that does not resolve is not refused here: the fetch fails as
an ordinary DNS failure (block only on a positive match).

``check_url`` returns the URL rebuilt from the parts it checked, with the ASCII
host it resolved, so every backend is handed the string the guard judged.
Connect-time pinning (a redirect hop, a DNS answer that changes between this
check and the connect) is a separate layer (``web/connect_pins.py``); this
module is its classifier.

``util/netclass.py`` is not reused: it answers "LAN or WAN" for the CC network
preflight, fails open on an unresolvable host and caches verdicts, which is the
wrong default for egress.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import socket
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

from genesis.util import trusted_networks

logger = logging.getLogger(__name__)


class BlockedDestination(Exception):
    """A fetch destination refused by the guard; ``reason`` is short and plain."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class GuardTimeout(TimeoutError):
    """The guard's lookup did not answer within the caller's timeout.

    Not a refusal: the destination was not judged, so nothing is connected to and
    the fetch fails as a timeout.
    """

    def __init__(self, host: str, timeout: float) -> None:
        super().__init__(f"Operation timed out: looking up {host} took over {timeout:g} s")
        self.host = host


# Refused outright. Pinned here rather than left to ipaddress.is_global, whose
# membership has moved between CPython versions.
_V4_REFUSED = tuple(
    ipaddress.IPv4Network(n)
    for n in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.0.0.0/24",
        "192.168.0.0/16",
        "198.18.0.0/15",
        "224.0.0.0/4",
        "240.0.0.0/4",
    )
)
_V6_REFUSED = tuple(
    ipaddress.IPv6Network(n)
    for n in (
        "::/96",  # unspecified and v4-compatible
        "::1/128",
        "fc00::/7",
        "fe80::/10",
        "fec0::/10",
        "ff00::/8",
        "::ffff:0:0:0/96",  # IPv4-translated (SIIT)
        "64:ff9b:1::/48",  # local-use NAT64
        # Marked not globally reachable in the IANA IPv6 special-purpose registry
        # and missed by CPython 3.12's is_global.
        "100:0:0:1::/64",  # dummy prefix (RFC 9780)
        "3fff::/20",  # documentation (RFC 9637)
        "5f00::/16",  # SRv6 SIDs (RFC 9602)
    )
)
# IPv6 ranges that carry an IPv4 address: the embedded v4 is judged instead.
_V4_MAPPED = ipaddress.IPv6Network("::ffff:0:0/96")
_NAT64 = ipaddress.IPv6Network("64:ff9b::/96")
_SIX_TO_FOUR = ipaddress.IPv6Network("2002::/16")
#: Every public IPv6 address is global unicast; IETF-reserved space outside it
#: is not reachable on the internet, whatever the runtime's is_global says.
_V6_GLOBAL_UNICAST = ipaddress.IPv6Network("2000::/3")

_IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


# The dashboard's trusted networks (it trusts these peers without a login),
# operator ranges included. Read once per process, like the dashboard's own
# environment; tests reset it (tests/conftest.py).
_trusted: tuple | None = None


def _trusted_networks() -> tuple:
    global _trusted
    if _trusted is None:
        _trusted = trusted_networks.trusted_networks(logger)
    return _trusted


def _in(addr: _IPAddress, networks) -> bool:
    return any(addr.version == net.version and addr in net for net in networks)


def _v4_is_public(addr: ipaddress.IPv4Address, trusted: tuple) -> bool:
    if _in(addr, _V4_REFUSED) or _in(addr, trusted):
        return False
    return addr.is_global


def _embedded_v4(addr: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    if addr in _V4_MAPPED:
        return addr.ipv4_mapped
    if addr in _NAT64:
        return ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF)
    if addr in _SIX_TO_FOUR:
        return addr.sixtofour
    return None


def is_public(ip: str) -> bool:
    """True only for an address on the public internet. Unparseable is not public."""
    try:
        addr = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return False
    trusted = _trusted_networks()
    if isinstance(addr, ipaddress.IPv4Address):
        return _v4_is_public(addr, trusted)
    if _in(addr, _V6_REFUSED) or _in(addr, trusted):
        return False
    embedded = _embedded_v4(addr)
    if embedded is not None:
        return _v4_is_public(embedded, trusted)
    return addr in _V6_GLOBAL_UNICAST and addr.is_global


async def _system_resolve(host: str, port: int) -> list[str]:
    """The host's addresses from the system resolver, unique, in its order."""
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return []
    addresses: list[str] = []
    for *_, sockaddr in infos:
        if sockaddr[0] not in addresses:
            addresses.append(sockaddr[0])
    return addresses


# Replaceable seam: tests swap in a fake so nothing resolves over the network.
_resolve = _system_resolve


async def _resolve_within(name: str, port: int, timeout: float | None) -> list[str]:
    """``_resolve``, bounded by ``timeout`` seconds when one is given.

    On timeout the caller stops waiting and GuardTimeout is raised. The system
    resolver's getaddrinfo runs in an executor thread, which cannot be cancelled:
    it finishes (or stays stalled) in the background and its answer is dropped.
    """
    if timeout is None:
        return await _resolve(name, port)
    try:
        return await asyncio.wait_for(_resolve(name, port), timeout)
    except TimeoutError:
        raise GuardTimeout(name, timeout) from None


def _ascii_host(host: str) -> str:
    """``host`` lower-cased, a non-ASCII name as UTS46 A-labels."""
    name = host.strip()
    if name.isascii():
        return name.lower()
    import idna

    try:
        return idna.encode(name, uts46=True, transitional=False).decode("ascii")
    except (idna.IDNAError, UnicodeError) as exc:
        raise BlockedDestination("host name is not a valid international name") from exc


def _literal(host: str) -> str | None:
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        return None


# A last label that makes a WHATWG URL parser (browsers, Node) read the whole
# host as an IPv4 address: all digits, or 0x followed by hex digits (or none).
_NUMERIC_LABEL = re.compile(r"[0-9]+|0[xX][0-9a-fA-F]*")
_RADIX_DIGITS = {
    16: re.compile(r"[0-9a-fA-F]+"),
    8: re.compile(r"[0-7]+"),
    10: re.compile(r"[0-9]+"),
}


def _ipv4_number(part: str) -> int | None:
    """One part of a WHATWG IPv4 host: decimal, 0-prefixed octal or 0x hex."""
    if not part:
        return None
    if part[:2] in ("0x", "0X"):
        digits, radix = part[2:], 16
    elif len(part) > 1 and part[0] == "0":
        digits, radix = part[1:], 8
    else:
        digits, radix = part, 10
    if not digits:
        return 0
    return int(digits, radix) if _RADIX_DIGITS[radix].fullmatch(digits) else None


def _whatwg_ipv4(name: str) -> str | None:
    """The dotted address a URL parser reads ``name`` as, or None for a name.

    A name that ends in a number but is not a valid IPv4 host (``1.2.3.4.5``,
    ``256.1.1.1``) is refused: parsers disagree about it.
    """
    parts = name.split(".")
    if len(parts) > 1 and parts[-1] == "":
        parts.pop()
    if not _NUMERIC_LABEL.fullmatch(parts[-1]):
        return None
    numbers = [_ipv4_number(p) for p in parts]
    if len(parts) > 4 or None in numbers:
        raise BlockedDestination("ambiguous numeric host")
    *head, last = numbers
    if any(n > 255 for n in head) or last >= 256 ** (5 - len(numbers)):
        raise BlockedDestination("ambiguous numeric host")
    value = last + sum(n * 256 ** (3 - i) for i, n in enumerate(head))
    return str(ipaddress.IPv4Address(value))


# The closed grammar of a DNS name the guard accepts: labels of 1-63 characters
# from [a-z0-9_-], joined by single dots. A label may start or end with a hyphen:
# such hosts exist, and no URL parser or resolver reads one as an address (each
# needs a digit first in every part of a numeric host).
_DNS_LABEL = r"[a-z0-9_-]{1,63}"
_DNS_NAME = re.compile(rf"{_DNS_LABEL}(?:\.{_DNS_LABEL})*")


def _canonical_host(host: str) -> tuple[str, str | None]:
    """``host`` as the guard judges it, and the address when it is one.

    A closed grammar: after at most one trailing dot is removed, lower-casing and
    the A-label conversion, the host is exactly one of an IPv6 literal (bracketed
    in a URL), an IPv4 address as a URL parser reads it (``2130706433``,
    ``0x7f.1`` and ``127.1`` included), or a DNS name of at most 253 characters
    (``_DNS_NAME``). Anything else is refused before resolving. The canonical
    form is a fixed point: judging it again gives the same host.
    """
    if host.startswith("[") or host.endswith("]") or ":" in host:
        inner = host[1:-1] if host[:1] == "[" and host[-1:] == "]" else host
        try:
            addr = ipaddress.IPv6Address(inner)
        except ValueError:
            raise BlockedDestination("ambiguous host") from None
        return str(addr), str(addr)
    name = _ascii_host(host)
    if name.endswith("."):
        name = name[:-1]
    if len(name) > 253 or not _DNS_NAME.fullmatch(name):
        raise BlockedDestination("ambiguous host")
    literal = _whatwg_ipv4(name)
    return literal or name, literal


def remove_dot_segments(path: str) -> str:
    """RFC 3986 section 5.2.4: ``.`` and ``..`` segments removed, nothing decoded.

    A climb above the root stays at the root, so no backend that joins this
    path onto another URL (a proxy's ``/raw/<url>``) can be steered by it.
    """
    output: list[str] = []
    rest = path
    while rest:
        if rest.startswith("../"):
            rest = rest[3:]
        elif rest.startswith("./") or rest.startswith("/./"):
            rest = rest[2:]
        elif rest == "/.":
            rest = "/"
        elif rest.startswith("/../") or rest == "/..":
            rest = "/" + rest[4:]
            if output:
                output.pop()
        elif rest in (".", ".."):
            rest = ""
        else:
            end = rest.find("/", 1 if rest.startswith("/") else 0)
            end = len(rest) if end == -1 else end
            output.append(rest[:end])
            rest = rest[end:]
    return "".join(output)


async def _judge(host: str, port: int, timeout: float | None = None) -> tuple[str, list[str]]:
    """``host`` as judged, and its addresses; BlockedDestination if any is refused,
    GuardTimeout if the lookup takes longer than ``timeout``."""
    name, literal = _canonical_host(host)
    if literal is not None:
        if not is_public(literal):
            raise BlockedDestination("not a public address")
        return name, [literal]
    if name == "localhost" or name.endswith(".localhost"):  # RFC 6761
        raise BlockedDestination("not a public address")
    addresses = await _resolve_within(name, port, timeout)
    if any(not is_public(a) for a in addresses):
        raise BlockedDestination(f"{name} resolves to a non-public address")
    return name, addresses


async def public_addresses(host: str, port: int, timeout: float | None = None) -> list[str]:
    """The addresses ``host`` resolves to, refused if any is not public.

    An IP literal, or a name a URL parser reads as one, is judged directly; a
    ``localhost`` name is refused unresolved. A name that does not resolve
    returns []. A lookup longer than ``timeout`` seconds raises GuardTimeout.
    """
    try:
        return (await _judge(host, port, timeout))[1]
    except (BlockedDestination, GuardTimeout):
        raise
    except Exception as exc:
        logger.warning("fetch guard could not check a host", exc_info=True)
        raise BlockedDestination("destination could not be checked") from exc


@dataclass(frozen=True)
class CheckedURL:
    """What ``check_url`` judged: the URL to fetch, its host and port, and the
    addresses that host resolved to (empty when it did not resolve)."""

    url: str
    host: str
    port: int
    addresses: tuple[str, ...]


# Characters that make an authority mean different hosts to different parsers.
_AMBIGUOUS_AUTHORITY = re.compile(r"[\\%\s\x00-\x1f\x7f]")
_RAW_AUTHORITY = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:(?://)?([^/?#]*)")
_DEFAULT_PORTS = {"http": 80, "https": 443}


async def check_url(url: str, timeout: float | None = None) -> CheckedURL:
    """``url`` rebuilt from its checked parts, or BlockedDestination.

    Nothing else leaves it, whatever the string, except GuardTimeout when the
    host's lookup takes longer than ``timeout`` seconds. Its result checks again
    to itself: ``check_url(check_url(u).url)`` gives the same ``CheckedURL``. An
    empty query or fragment (``?``, ``#``) is kept, as curl keeps it.
    """
    try:
        return await _check_url(url, timeout)
    except (BlockedDestination, GuardTimeout):
        raise
    except Exception as exc:
        logger.warning("fetch guard could not read a URL", exc_info=True)
        raise BlockedDestination("unreadable URL") from exc


def _unsplit(scheme: str, netloc: str, path: str, query: str | None, fragment: str | None) -> str:
    """``urlunsplit``, except that a query or fragment present but empty is kept."""
    url = urlunsplit((scheme, netloc, path, "", ""))
    if query is not None:
        url += "?" + query
    if fragment is not None:
        url += "#" + fragment
    return url


async def _check_url(url: str, timeout: float | None) -> CheckedURL:
    raw = _RAW_AUTHORITY.match(url.strip())
    if raw and _AMBIGUOUS_AUTHORITY.search(raw.group(1)):
        raise BlockedDestination("ambiguous host in URL")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise BlockedDestination("URL could not be parsed") from exc
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS:
        raise BlockedDestination(
            f"only http and https URLs are fetched, not {scheme or 'no scheme'}"
        )
    if _AMBIGUOUS_AUTHORITY.search(parts.netloc) or parts.netloc.count("@") > 1:
        raise BlockedDestination("ambiguous host in URL")
    if not parts.hostname:
        raise BlockedDestination("URL has no host")
    userinfo, _, hostport = parts.netloc.rpartition("@")
    # urlsplit drops the brackets from hostname; keep them so a bracketed host
    # that is not IPv6 (``[v1.x]``) is refused rather than re-serialised bare.
    bracketed = f"[{parts.hostname}]" if hostport.startswith("[") else parts.hostname
    effective_port = port if port is not None else _DEFAULT_PORTS[scheme]
    host, addresses = await _judge(bracketed, effective_port, timeout)
    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        netloc = f"{netloc}:{port}"
    if userinfo:
        netloc = f"{userinfo}@{netloc}"
    # urlsplit returns "" for an absent query and for an empty one; the URL says which
    # (it splits at the first "#", then at the first "?", as urlsplit does).
    before_fragment, has_fragment, _ = url.partition("#")
    query = parts.query if parts.query or "?" in before_fragment else None
    fragment = parts.fragment if has_fragment else None
    return CheckedURL(
        url=_unsplit(scheme, netloc, remove_dot_segments(parts.path), query, fragment),
        host=host,
        port=effective_port,
        addresses=tuple(addresses),
    )
