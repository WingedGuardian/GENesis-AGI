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
  The request's timeout bounds the whole loop, the guard's lookup on each hop
  included, and credential headers go only to the origin of the URL asked for.
  A redirect's Location is resolved as RFC 3986 section 5.2 says, as curl does.
- httpx (the fallback backend): an httpcore network backend whose
  ``connect_tcp`` asks the guard about the host it is given, within the connect
  timeout, and connects only to a checked address, so every hop httpx follows
  is judged at connect time.

A name the guard could not resolve is not connected to at all; the fetch fails
as an ordinary name-resolution failure, not as a refusal.

Behind a proxy (an environment proxy or an explicit ``proxy``), a request the
proxy settings send to the proxy is judged by its URL, every redirect hop
included, and the proxy makes the connection (logged once at INFO). Every other
request, a host the settings exempt included, is pinned as above. On the curl
path Python reads the settings and decides each hop's route (``hop_proxy``):
curl is handed that one proxy with an empty no-proxy list and never reads the
proxy environment itself, so a hop goes either to the proxy Python chose or,
pinned, to a checked address.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import re
import time
import urllib.request
from typing import Any
from urllib.parse import urlsplit

import httpcore
import httpx

from genesis.web.egress import (
    BlockedDestination,
    CheckedURL,
    GuardTimeout,
    check_url,
    public_addresses,
    remove_dot_segments,
)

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


def curl_env_proxy(url: str) -> str | None:
    """The environment proxy for ``url``, or None when it goes direct.

    The variables are the ones libcurl reads: ``http_proxy`` (lower case only)
    for http, otherwise ``<scheme>_proxy`` in either case, then
    ``all_proxy``/``ALL_PROXY``. ``no_proxy``/``NO_PROXY`` is read by Python
    (``urllib.request.proxy_bypass_environment``). This reading is the decision:
    curl is handed the proxy it names and never reads the environment itself, so
    a ``no_proxy`` entry the two parsers read differently cannot send a hop
    Python judged as proxied straight to the network unpinned.
    """
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    names = ["http_proxy"] if scheme == "http" else [f"{scheme}_proxy", f"{scheme.upper()}_PROXY"]
    names += ["all_proxy", "ALL_PROXY"]
    proxy = next((os.environ[name] for name in names if os.environ.get(name)), None)
    if proxy is None:
        return None
    no_proxy = os.environ.get("no_proxy") or os.environ.get("NO_PROXY")
    host = parts.hostname or ""
    if no_proxy and urllib.request.proxy_bypass_environment(host, {"no": no_proxy}):
        return None
    return proxy


def hop_proxy(url: str, explicit: dict) -> str | None:
    """The proxy one hop is sent through, or None for a direct, pinned connect.

    ``explicit`` holds the caller's ``proxy``/``proxies`` arguments. A ``proxy``
    is used for every hop. From ``proxies`` the entry is chosen as curl_cffi
    chooses it (``requests/utils.py``, ``set_curl_options``): the URL's scheme,
    else ``all``, overridden by a ``<scheme>://<host>`` or ``all://<host>`` key.
    With no explicit entry for the hop, the environment decides (curl_env_proxy).
    """
    if explicit.get("proxy"):
        return _proxy_resolves_names(explicit["proxy"])
    proxies = explicit.get("proxies") or {}
    parts = urlsplit(url)
    proxy = proxies.get(parts.scheme, proxies.get("all"))
    if parts.hostname:
        proxy = (
            proxies.get(
                f"{parts.scheme}://{parts.hostname}", proxies.get(f"all://{parts.hostname}")
            )
            or proxy
        )
    return _proxy_resolves_names(proxy or curl_env_proxy(url))


#: SOCKS schemes where curl resolves the name itself and sends the proxy an
#: address, mapped to the variant where the proxy resolves it, so a proxied hop
#: is judged by its URL like any other proxied hop and no local lookup is used.
_REMOTE_RESOLVING = {"socks5": "socks5h", "socks4": "socks4a", "socks": "socks5h"}


def _proxy_resolves_names(proxy: str | None) -> str | None:
    if not proxy or "://" not in proxy:
        return proxy
    scheme, rest = proxy.split("://", 1)
    remote = _REMOTE_RESOLVING.get(scheme.lower())
    return f"{remote}://{rest}" if remote else proxy


def connect_to_entry(address: str) -> str:
    """A CONNECT_TO entry sending any host and port to ``address``, same port."""
    return f"::[{address}]:" if ":" in address else f"::{address}:"


def _slist_append(entry: bytes) -> Any:
    """A new one-entry curl string list; NULL when libcurl could not allocate it."""
    from curl_cffi._wrapper import ffi, lib

    return lib.curl_slist_append(ffi.NULL, entry)


def _set_connect_to(curl: Any, entry: str | None) -> int:
    """Put ``entry`` (or nothing) in the handle's CONNECT_TO list.

    curl_cffi's ``setopt`` builds string lists only for headers and RESOLVE, so
    the list is built here with curl_cffi's own libcurl bindings. The list stays
    referenced from the handle until the next call replaces it; curl_cffi resets
    the handle (dropping curl's pointer to it) when the request ends. A list
    libcurl could not allocate raises: a NULL list would install no pin.
    """
    from curl_cffi import CurlOpt
    from curl_cffi._wrapper import ffi, lib

    if entry is None:
        slist = ffi.NULL
    else:
        raw = _slist_append(entry.encode())
        if raw == ffi.NULL:
            raise RuntimeError("curl could not allocate the connect pin")
        slist = ffi.gc(raw, lib.curl_slist_free_all)
    ret = lib._curl_easy_setopt(curl._curl, CurlOpt.CONNECT_TO, slist)
    curl._genesis_connect_to = slist  # keeps the list alive while curl may read it
    return ret


def _pin_handle(curl: Any, entry: str | None) -> None:
    """Pin the handle to ``entry`` and empty its no-proxy list, or raise.

    The empty NOPROXY means a proxy handed to curl is used for every host: the
    route is decided in Python (hop_proxy), never by libcurl's no_proxy reading.
    curl_cffi also empties it for a session that does not trust the environment;
    setting it here keeps that true whatever the session's settings.
    """
    from curl_cffi import CurlOpt

    if _set_connect_to(curl, entry) != 0:
        raise RuntimeError("curl refused the connect pin")
    if curl.setopt(CurlOpt.NOPROXY, "") != 0:
        raise RuntimeError("curl refused the empty no-proxy list")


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
                try:
                    _pin_handle(curl, self.pin)
                except BaseException:
                    self.release_curl(curl)  # the request is not sent
                    raise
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
    proxy: str | None,
    args: dict,
    deadline: float | None = None,
) -> Any:
    """One hop: through ``proxy`` when Python chose one, otherwise to each checked
    address in turn; Scrapling's retry count at least, every attempt within the
    fetch's ``deadline`` (a ``_clock`` time)."""
    from curl_cffi.curl import CurlError

    entries = [None] if proxy else [connect_to_entry(a) for a in hop.addresses]
    # libcurl never reads the proxy environment: the route is the one chosen here.
    session.trust_env = False
    if proxy:
        args = {**args, "proxy": proxy}
    attempts = max(_RETRIES, len(entries))
    timeout = args.get("timeout")
    total = _total_timeout(timeout)
    for attempt in range(attempts):
        if attempt >= len(entries):
            if deadline is not None and total is not None and deadline - _clock() <= _RETRY_DELAY_S:
                raise _timed_out(total)  # no time for a try after the pause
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


# RFC 3986 Appendix B: splits any string into its five components; a group that
# did not take part (None) is an absent component, "" an empty one.
_URI_REFERENCE = re.compile(
    r"(?:([^:/?#]+):)?(?://([^/?#]*))?([^?#]*)(?:\?([^#]*))?(?:#(.*))?", re.S
)


def _components(reference: str) -> tuple[str | None, str | None, str, str | None, str | None]:
    match = _URI_REFERENCE.fullmatch(reference)
    if match is None:  # every string matches; kept as a guard against an edit
        raise ValueError("unreadable URI reference")
    scheme, authority, path, query, fragment = match.groups()
    return scheme, authority, path, query, fragment


def resolve_reference(base: str, reference: str) -> str:
    """``reference`` resolved against ``base`` (RFC 3986 section 5.2, strict).

    Unlike ``urllib.parse.urljoin``, empty path segments are kept and an empty
    query (``?``) replaces the base's query, as curl resolves a redirect.
    """
    b_scheme, b_authority, b_path, b_query, _ = _components(base)
    if b_scheme is None:
        raise ValueError("the base URL has no scheme")
    scheme, authority, path, query, fragment = _components(reference)
    if scheme is None:
        scheme = b_scheme
        if authority is None:
            authority = b_authority
            if path == "":
                path = b_path
                query = b_query if query is None else query
            elif not path.startswith("/"):
                # Section 5.2.3, merge: the reference replaces the base's last segment.
                if b_authority is not None and b_path == "":
                    path = "/" + path
                else:
                    path = b_path[: b_path.rfind("/") + 1] + path
    path = remove_dot_segments(path)
    # Section 5.3, recomposition.
    target = f"{scheme}:"
    if authority is not None:
        target += f"//{authority}"
    target += path
    if query is not None:
        target += f"?{query}"
    if fragment is not None:
        target += f"#{fragment}"
    return target


async def _check_hop(target: str, deadline: float | None, total: float | None) -> CheckedURL:
    """``check_url`` for a redirect hop, its lookup bounded by the time left."""
    if deadline is None or total is None:
        return await check_url(target)
    remaining = deadline - _clock()
    if remaining < _MIN_TIMEOUT_S:
        raise _timed_out(total)
    try:
        return await check_url(target, timeout=remaining)
    except GuardTimeout:
        raise _timed_out(total) from None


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
    deadline: float | None = None,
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
    # Each hop's route is decided in Python (hop_proxy) and handed to curl as one proxy.
    explicit = {name: args.pop(name) for name in ("proxy", "proxies") if name in args}
    # One deadline for the whole fetch: every hop and retry gets only what is left.
    # A caller that started the timeout earlier (WebFetcher's entry check) passes
    # its ``deadline``, a ``_clock`` time, so its own check counts against it.
    total = _total_timeout(args.get("timeout"))
    if deadline is None and total is not None:
        deadline = _clock() + total
    origin = _origin(checked)
    cross_origin_args = _without_credentials(args)

    hop = checked
    judged: set = set()
    session = None
    try:
        for redirects in range(max_redirects + 1):
            proxy = hop_proxy(hop.url, explicit)
            if proxy:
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
                proxy,
                {**hop_args, "data": data, "allow_redirects": False},
                deadline,
            )
            if not proxy and not _connected_to_judged(response.primary_ip, judged):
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
                target = resolve_reference(hop.url, location)
            except ValueError:
                raise BlockedDestination("the redirect location cannot be read") from None
            hop = await _check_hop(target, deadline, total)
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
        # One deadline, as httpx's own connect has: the guard's lookup and every
        # address tried get only the time left of the connect timeout.
        deadline = None if timeout is None else _clock() + timeout
        try:
            addresses = await public_addresses(host, port, timeout=timeout)
        except GuardTimeout as exc:
            raise httpcore.ConnectTimeout(str(exc)) from exc
        if not addresses:
            raise httpcore.ConnectError(f"Could not resolve host: {host}")
        for index, address in enumerate(addresses):
            left = None if deadline is None else deadline - _clock()
            # With a message: an httpx timeout whose text is empty reads as no error in WebFetcher.
            if left is not None and left < _MIN_TIMEOUT_S:
                raise httpcore.ConnectTimeout(
                    f"Operation timed out: connecting to {host} took over {timeout:g} s"
                )
            if len(addresses) > 1:  # tried in turn: a dead one costs a short bound
                left = min(left or CONNECT_TIMEOUT_PER_ADDRESS_S, CONNECT_TIMEOUT_PER_ADDRESS_S)
            try:
                return await self._inner.connect_tcp(
                    address,
                    port,
                    timeout=left,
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


#: Request extension holding a fetch's deadline (on ``_clock``). httpx hands a
#: request's extensions to each redirect hop, so every hop sees it.
DEADLINE_KEY = "genesis_deadline"


async def _share_deadline(request: httpx.Request) -> None:
    """Give each request, every redirect hop included, only the connect time left
    before its fetch's deadline: httpx gives each hop the full connect timeout.
    A hop that starts past the deadline is not sent."""
    deadline = request.extensions.get(DEADLINE_KEY)
    if deadline is None:
        return
    left = deadline - _clock()
    if left < _MIN_TIMEOUT_S:
        raise httpx.ConnectTimeout(
            f"Operation timed out: the fetch ran past its timeout before {request.url.host}",
            request=request,
        )
    timeouts = request.extensions.get("timeout") or {}
    connect = timeouts.get("connect")
    request.extensions["timeout"] = {**timeouts, "connect": left if connect is None else min(left, connect)}


async def _check_request(request: httpx.Request) -> None:
    """Judge each request's URL, the first and every redirect hop, within the
    request's own connect timeout. A lookup that runs out of it is raised as
    httpx's own connect timeout, as the pinned backend does, so a client's
    httpx error handling sees it; the request is still not sent."""
    # The connect that follows gets only what the lookup left: httpx reads the
    # request's timeout when it sends, after this hook (a redirect hop copies it,
    # so later hops start from what is left).
    timeouts = request.extensions.get("timeout") or {}
    timeout = timeouts.get("connect")
    start = _clock()
    try:
        await check_url(str(request.url), timeout=timeout)
    except GuardTimeout as exc:
        raise httpx.ConnectTimeout(str(exc), request=request) from exc
    if timeout is not None:
        left = timeout - (_clock() - start)
        if left < _MIN_TIMEOUT_S:
            lookup = GuardTimeout(request.url.host, timeout)
            raise httpx.ConnectTimeout(str(lookup), request=request)
        request.extensions["timeout"] = {**timeouts, "connect": left}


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
    hooks = dict(kwargs.pop("event_hooks", None) or {})
    if httpx_env_proxied():
        log_proxy_once()
        hooks["request"] = [_share_deadline, _check_request, *hooks.get("request", [])]
        kwargs.pop("mounts", None)
        return httpx.AsyncClient(
            transport=transport, mounts=_proxy_mounts(), event_hooks=hooks, **kwargs
        )
    hooks["request"] = [_share_deadline, *hooks.get("request", [])]
    return httpx.AsyncClient(transport=transport, event_hooks=hooks, **kwargs)
