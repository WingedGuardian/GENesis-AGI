"""Connect-time pins: a fetch connects only to an address the guard judged.

``egress.check_url`` judges a URL before a backend runs. This module makes the
backends keep to that verdict, on the first request and on every redirect hop,
so a redirect to a non-public address, or a DNS answer that changes between
the check and the connect, cannot move a fetch off the addresses judged public.

- curl (Scrapling's default backend, through curl_cffi): one session per fetch,
  curl's own redirect following off, and a redirect loop here that checks each
  hop with ``check_url``. Every request carries a CONNECT_TO pin in the
  wildcard-host form (``::<address>:``), so curl connects to the checked address
  whatever host it parses from the URL; TLS and the Host header still use the
  URL's name. The connection's ``primary_ip`` is checked after each response.
  The request's timeout bounds the whole loop, and credential headers go only
  to the origin of the URL asked for.
- httpx (the fallback backend): an httpcore network backend whose
  ``connect_tcp`` asks the guard about the host it is given and connects only
  to a checked address, so every hop httpx follows is judged at connect time.

A name the guard could not resolve is not connected to at all; the fetch fails
as an ordinary name-resolution failure, not as a refusal.

Behind a proxy (an environment proxy or an explicit ``proxy``), a request the
proxy settings send to the proxy is judged by its URL, every redirect hop
included, and the proxy makes the connection (logged once at INFO). Every other
request, a host the settings exempt included, is pinned as above.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import time
import urllib.request
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpcore
import httpx

from genesis.web.egress import BlockedDestination, CheckedURL, check_url, public_addresses

logger = logging.getLogger(__name__)


class NameNotResolved(Exception):
    """The guard's lookup returned no address, so nothing was connected to."""

    def __init__(self, host: str) -> None:
        super().__init__(f"Could not resolve host: {host}")
        self.host = host


class TooManyRedirects(Exception):
    """More redirects than the hop bound."""


REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
# curl's and Scrapling's default; also the bound when a caller asks for no limit.
DEFAULT_MAX_REDIRECTS = 30
# Scrapling's AsyncFetcher retries a failed request three times, a second apart.
_RETRIES = 3
_RETRY_DELAY_S = 1.0
# When a host has several checked addresses they are tried one after another, so
# each connect is bounded on its own and a dead address costs this, not the whole
# request timeout. 5 s covers a TCP handshake that needs Linux's first two SYN
# retransmits (sent 1 s and 3 s after the first SYN) plus a TLS handshake on a
# slow link, and is a quarter of WebFetcher's 20 s default timeout. The
# happy-eyeballs delays (curl 200 ms, RFC 8305 250 ms) are head starts for
# attempts run in parallel, not give-up times, so they do not fit sequential tries.
CONNECT_TIMEOUT_PER_ADDRESS_S = 5.0
# curl reads a timeout of 0 ms as "no timeout", so less time left than this ends the fetch.
_MIN_TIMEOUT_S = 0.001
# Request headers that carry credentials; dropped on a hop to another origin, as
# curl and browsers do. The session's cookie jar still sends cookies by domain.
_CREDENTIAL_HEADERS = frozenset({"authorization", "cookie", "proxy-authorization"})

# Indirections so tests drive time without sleeping.
_clock = time.monotonic
_sleep = asyncio.sleep

_proxy_logged = False


def log_proxy_once() -> None:
    """Note, once per process, that a proxy makes some connections, judged by URL only."""
    global _proxy_logged
    if not _proxy_logged:
        _proxy_logged = True
        logger.info(
            "web fetch: a proxy is configured; requests sent to it are judged by URL "
            "on every hop, and every other connect is still pinned"
        )


def redirect_method(status: int, method: str) -> str:
    """The method for the next hop, as browsers and httpx choose it."""
    if status == 303 and method != "HEAD":
        return "GET"
    if status in (301, 302) and method == "POST":
        return "GET"
    return method


# ── curl ──────────────────────────────────────────────────────────────────


def curl_env_proxied(url: str) -> bool:
    """Whether libcurl would send ``url`` through an environment proxy.

    libcurl's reading: ``http_proxy`` (lower case only) for http, otherwise
    ``<scheme>_proxy`` in either case, then ``all_proxy``/``ALL_PROXY``, unless
    ``no_proxy``/``NO_PROXY`` covers the host.
    """
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    names = ["http_proxy"] if scheme == "http" else [f"{scheme}_proxy", f"{scheme.upper()}_PROXY"]
    names += ["all_proxy", "ALL_PROXY"]
    if not any(os.environ.get(name) for name in names):
        return False
    no_proxy = os.environ.get("no_proxy") or os.environ.get("NO_PROXY")
    host = parts.hostname or ""
    return not (no_proxy and urllib.request.proxy_bypass_environment(host, {"no": no_proxy}))


def connect_to_entry(address: str) -> str:
    """A CONNECT_TO entry sending any host and port to ``address``, same port."""
    return f"::[{address}]:" if ":" in address else f"::{address}:"


def _set_connect_to(curl: Any, entry: str | None) -> int:
    """Put ``entry`` (or nothing) in the handle's CONNECT_TO list.

    curl_cffi's ``setopt`` builds string lists only for headers and RESOLVE, so
    the list is built here with curl_cffi's own libcurl bindings. The list stays
    referenced from the handle until the next call replaces it; curl_cffi resets
    the handle (dropping curl's pointer to it) when the request ends.
    """
    from curl_cffi import CurlOpt
    from curl_cffi._wrapper import ffi, lib

    if entry is None:
        slist = ffi.NULL
    else:
        slist = ffi.gc(lib.curl_slist_append(ffi.NULL, entry.encode()), lib.curl_slist_free_all)
    ret = lib._curl_easy_setopt(curl._curl, CurlOpt.CONNECT_TO, slist)
    curl._genesis_connect_to = slist  # keeps the list alive while curl may read it
    return ret


_curl_session_class: type | None = None


def _new_curl_session(**kwargs: Any) -> Any:
    """A curl_cffi AsyncSession whose every handle carries the session's ``pin``."""
    global _curl_session_class
    if _curl_session_class is None:
        from curl_cffi.requests import AsyncSession

        class PinnedCurlSession(AsyncSession):
            pin: str | None = None

            async def pop_curl(self):
                curl = await super().pop_curl()
                if _set_connect_to(curl, self.pin) != 0:
                    self.release_curl(curl)
                    raise RuntimeError("curl refused the connect pin")
                return curl

        _curl_session_class = PinnedCurlSession
    return _curl_session_class(**kwargs)


def _connected_to_judged(primary_ip: object, judged: set) -> bool:
    try:
        return ipaddress.ip_address(str(primary_ip)) in judged
    except ValueError:
        return False


def _timed_out(total: float) -> Exception:
    """The error curl raises when a request's timeout runs out."""
    from curl_cffi.const import CurlECode
    from curl_cffi.requests.exceptions import Timeout

    return Timeout(
        f"Operation timed out: the {total:g} s timeout ran out across redirects and retries",
        CurlECode.OPERATION_TIMEDOUT,
    )


def _total_timeout(timeout: Any) -> float | None:
    """The whole-request seconds a curl_cffi ``timeout`` allows; None for no limit."""
    if isinstance(timeout, tuple):
        return float(sum(timeout)) or None
    if isinstance(timeout, (int, float)) and timeout > 0:
        return float(timeout)
    return None


def _attempt_timeout(timeout: Any, deadline: float, total: float, several: bool) -> Any:
    """The ``timeout`` for one attempt: the time left before ``deadline``, with a
    short connect bound when the host has several addresses to try."""
    remaining = deadline - _clock()
    if remaining < _MIN_TIMEOUT_S:
        raise _timed_out(total)
    connect = timeout[0] if isinstance(timeout, tuple) else None
    if several:
        connect = min(connect or CONNECT_TIMEOUT_PER_ADDRESS_S, CONNECT_TIMEOUT_PER_ADDRESS_S)
    if connect is None:
        return remaining
    connect = min(connect, remaining)
    # curl_cffi caps the whole attempt at connect + read, which is the time left.
    return (connect, remaining - connect)


async def _send_pinned(
    session: Any,
    method: str,
    hop: CheckedURL,
    proxied: bool,
    args: dict,
    deadline: float | None = None,
) -> Any:
    """One hop: each checked address in turn, Scrapling's retry count at least,
    every attempt within the fetch's ``deadline`` (a ``_clock`` time)."""
    from curl_cffi.curl import CurlError

    entries = [None] if proxied else [connect_to_entry(a) for a in hop.addresses]
    session.trust_env = proxied  # when pinned, an env proxy must not take over
    attempts = max(_RETRIES, len(entries))
    timeout = args.get("timeout")
    total = _total_timeout(timeout)
    for attempt in range(attempts):
        if attempt >= len(entries):
            await _sleep(_RETRY_DELAY_S)
        session.pin = entries[attempt % len(entries)]
        if deadline is not None and total is not None:
            args = {**args, "timeout": _attempt_timeout(timeout, deadline, total, len(entries) > 1)}
        try:
            return await session.request(method, hop.url, **args)
        except CurlError as exc:
            if attempt == attempts - 1:
                raise
            logger.debug("curl attempt %d for %s failed: %s", attempt + 1, hop.url, exc)
    raise RuntimeError("unreachable: the last attempt returns or raises")


def _origin(hop: CheckedURL) -> tuple[str, str, int]:
    return (urlsplit(hop.url).scheme, hop.host, hop.port)


def _without_credentials(args: dict) -> dict:
    """``args`` for a hop to another origin: no credential headers, no ``auth``."""
    stripped = {k: v for k, v in args.items() if k != "auth"}
    headers = args.get("headers")
    if isinstance(headers, dict):
        stripped["headers"] = {
            k: v for k, v in headers.items() if k.lower() not in _CREDENTIAL_HEADERS
        }
    return stripped


async def curl_request(
    checked: CheckedURL,
    request_args: dict,
    *,
    method: str = "GET",
    data: Any = None,
) -> Any:
    """Fetch ``checked`` with curl, following redirects here, pinned on every hop.

    ``request_args`` are the curl_cffi request arguments (Scrapling builds them:
    impersonation, headers, timeout). Returns the final curl_cffi response.
    Raises BlockedDestination for a refused hop or a response from an address
    the guard did not judge, NameNotResolved when a hop's name did not resolve,
    TooManyRedirects past the hop bound, or curl's own error (its Timeout when
    the request's timeout runs out, which bounds the whole fetch: every hop and
    retry gets only the time left). Credential headers and ``auth`` go only to
    the origin of the URL asked for.
    """
    args = dict(request_args)
    args.pop("url", None)
    args.pop("allow_redirects", None)
    max_redirects = args.pop("max_redirects", DEFAULT_MAX_REDIRECTS)
    if max_redirects is None or max_redirects < 0:
        max_redirects = DEFAULT_MAX_REDIRECTS
    explicit_proxy = bool(args.get("proxy") or args.get("proxies"))
    # One deadline for the whole fetch: every hop and retry gets only what is left.
    total = _total_timeout(args.get("timeout"))
    deadline = None if total is None else _clock() + total
    origin = _origin(checked)
    cross_origin_args = _without_credentials(args)

    hop = checked
    judged: set = set()
    session = None
    try:
        for redirects in range(max_redirects + 1):
            proxied = explicit_proxy or curl_env_proxied(hop.url)
            if proxied:
                log_proxy_once()
            elif not hop.addresses:
                raise NameNotResolved(hop.host)
            judged.update(ipaddress.ip_address(a) for a in hop.addresses)
            if session is None:
                session = _new_curl_session()
            hop_args = args if _origin(hop) == origin else cross_origin_args
            response = await _send_pinned(
                session,
                method,
                hop,
                proxied,
                {**hop_args, "data": data, "allow_redirects": False},
                deadline,
            )
            if not proxied and not _connected_to_judged(response.primary_ip, judged):
                raise BlockedDestination("connected to an address the guard did not check")
            location = response.headers.get("location")
            if response.status_code not in REDIRECT_STATUSES or not location:
                return response
            if redirects == max_redirects:
                break
            next_method = redirect_method(response.status_code, method)
            if next_method != method:
                data = None
            method = next_method
            try:
                target = urljoin(hop.url, location)
            except ValueError:
                raise BlockedDestination("the redirect location cannot be read") from None
            hop = await check_url(target)
        raise TooManyRedirects(f"Maximum ({max_redirects}) redirects followed")
    finally:
        if session is not None:
            await session.close()


# ── httpx ─────────────────────────────────────────────────────────────────


def httpx_env_proxied() -> bool:
    """Whether httpx would route requests through an environment proxy."""
    proxies = urllib.request.getproxies()
    return any(proxies.get(key) for key in ("http", "https", "all"))


class PinnedNetworkBackend(httpcore.AsyncNetworkBackend):
    """Connects only to an address the guard judged for the host asked for.

    httpcore hands ``connect_tcp`` the URL's host; TLS (SNI and certificate
    checks) is started afterwards on the returned stream with that same host,
    so connecting to the checked address changes nothing else.
    """

    def __init__(self, inner: httpcore.AsyncNetworkBackend) -> None:
        self._inner = inner

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        addresses = await public_addresses(host, port)
        if not addresses:
            raise httpcore.ConnectError(f"Could not resolve host: {host}")
        if len(addresses) > 1:  # tried in turn: a dead one costs a short bound
            timeout = min(timeout or CONNECT_TIMEOUT_PER_ADDRESS_S, CONNECT_TIMEOUT_PER_ADDRESS_S)
        for index, address in enumerate(addresses):
            try:
                return await self._inner.connect_tcp(
                    address,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout):
                if index == len(addresses) - 1:
                    raise
        raise RuntimeError("unreachable: the last address returns or raises")

    async def connect_unix_socket(
        self, path: str, timeout: float | None = None, socket_options: Any = None
    ) -> httpcore.AsyncNetworkStream:
        raise httpcore.ConnectError("web fetches do not use unix sockets")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def pinned_httpx_transport(
    inner: httpcore.AsyncNetworkBackend | None = None,
) -> httpx.AsyncHTTPTransport:
    """httpx's default transport with its network backend wrapped in the pin.

    httpx builds its connection pool inside the transport and offers no
    parameter for the backend, so the pool's backend is wrapped after
    construction (httpcore 1.0's ``network_backend``, stored on the pool and
    handed to each connection it creates). A transport passed to a client
    turns off httpx's environment proxies; guarded_httpx_client rebuilds them
    as mounts over this transport.
    """
    transport = httpx.AsyncHTTPTransport()
    pool = getattr(transport, "_pool", None)
    if pool is None or not hasattr(pool, "_network_backend"):
        # Fail closed: an httpx/httpcore release without this attribute would
        # otherwise give a client that connects wherever the name resolves.
        raise RuntimeError(
            "web fetch: httpx's connection pool has no _network_backend to pin; "
            "refusing to build an unpinned client"
        )
    pool._network_backend = PinnedNetworkBackend(inner or pool._network_backend)
    return transport


async def _check_request(request: httpx.Request) -> None:
    """Judge each request's URL, the first and every redirect hop."""
    await check_url(str(request.url))


def _proxy_mounts() -> dict[str, httpx.AsyncBaseTransport | None]:
    """httpx's own reading of the proxy environment, as explicit mounts.

    A proxied route gets a proxy transport; a route the proxy settings exempt
    maps to None, which httpx sends through the client's default transport (the
    pinned one). Passing a transport turns httpx's environment reading off, so
    it is rebuilt here from httpx's own helper; without that helper the client
    is not built (fail closed).
    """
    try:
        from httpx._utils import get_environment_proxies
    except ImportError as exc:
        raise RuntimeError("web fetch: httpx has no proxy-environment reader") from exc
    return {
        pattern: (httpx.AsyncHTTPTransport(proxy=url) if url else None)
        for pattern, url in get_environment_proxies().items()
    }


def guarded_httpx_client(**kwargs: Any) -> httpx.AsyncClient:
    """An httpx client whose every direct connect is pinned.

    With no proxy configured every connect goes through the pinned backend.
    With one, requests the proxy settings route to a proxy are sent through it
    (logged once) and every other route, a host the settings exempt included,
    still uses the pinned transport. Behind a proxy each request's URL, every
    redirect hop included, is also judged before it is sent, as the curl path
    does.
    """
    for name in ("proxy", "proxies", "mounts"):
        if kwargs.get(name):
            raise TypeError(f"guarded_httpx_client does not take {name}= (it would bypass the pin)")
    transport = kwargs.pop("transport", None) or pinned_httpx_transport()
    if httpx_env_proxied():
        log_proxy_once()
        hooks = dict(kwargs.pop("event_hooks", None) or {})
        hooks["request"] = [_check_request, *hooks.get("request", [])]
        kwargs.pop("mounts", None)
        return httpx.AsyncClient(
            transport=transport, mounts=_proxy_mounts(), event_hooks=hooks, **kwargs
        )
    return httpx.AsyncClient(transport=transport, **kwargs)
