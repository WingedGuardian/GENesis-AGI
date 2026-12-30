"""Dashboard authentication — optional password-based access control.

If DASHBOARD_PASSWORD is set in secrets.env, the dashboard requires login.
If unset/empty, auth is disabled and the dashboard works as before.

Session: Flask cookie-based, 30-day lifetime. Password comparison uses
hmac.compare_digest (constant-time, no timing attacks).
"""

from __future__ import annotations

import hmac
import ipaddress
import logging
import os
import re
import secrets
from collections import defaultdict
from pathlib import Path
from urllib.parse import urlsplit

from flask import jsonify, redirect, request, session

from genesis.dashboard._blueprint import blueprint
from genesis.env import bearer_matches, bearer_token

logger = logging.getLogger(__name__)

# ── Rate limiting ─────────────────────────────────────────────────────
# Simple in-memory rate limiter: 5 failed attempts per IP, 5-minute lockout.

_MAX_ATTEMPTS = 5
_LOCKOUT_SECONDS = 300
_failed_attempts: dict[str, list[float]] = defaultdict(list)


def _is_rate_limited(ip: str) -> bool:
    """Check if an IP is locked out from login attempts."""
    import time

    now = time.monotonic()
    # Prune old attempts
    _failed_attempts[ip] = [t for t in _failed_attempts[ip] if now - t < _LOCKOUT_SECONDS]
    return len(_failed_attempts[ip]) >= _MAX_ATTEMPTS


def _record_failed_attempt(ip: str) -> None:
    """Record a failed login attempt for rate limiting."""
    import time

    _failed_attempts[ip].append(time.monotonic())


# ── Password & secret key ────────────────────────────────────────────

def get_dashboard_password() -> str | None:
    """Return configured password, or None if auth is disabled."""
    pw = os.environ.get("DASHBOARD_PASSWORD", "").strip()
    return pw if pw else None


_secret_key_cache: str | None = None


def boot_secret_key() -> str | None:
    """The signing key this process loaded, for code with no Flask app at hand."""
    return _secret_key_cache


def get_or_create_secret_key() -> str:
    """Persistent Flask secret key — generates once, reuses across restarts."""
    global _secret_key_cache
    key_file = Path.home() / ".genesis" / "flask_secret_key"
    if key_file.exists():
        try:
            key = key_file.read_text().strip()
            if key:
                _secret_key_cache = key
                return key
        except OSError:
            logger.warning("Could not read flask secret key file", exc_info=True)
    key = secrets.token_hex(32)
    try:
        key_file.parent.mkdir(parents=True, exist_ok=True)
        key_file.write_text(key)
        key_file.chmod(0o600)
    except OSError:
        logger.warning("Could not persist flask secret key", exc_info=True)
    _secret_key_cache = key
    return key


_internal_token_cache: str | None = None


def conflicts_with_cached_internal_token(value: str) -> bool:
    """Compare with the boot-loaded credential without reading/minting a file."""
    return bool(value and _internal_token_cache and hmac.compare_digest(value, _internal_token_cache))


def get_or_create_internal_api_token() -> str:
    """Return the persistent internal API token, generating it once if absent.

    Trusted loopback/host callers send this as a bearer to authenticate to
    ``/api`` mutation endpoints when a dashboard password is set. Generated at
    server boot (mode 0600), cached in-process. INDEPENDENT of the optional
    ``GENESIS_MCP_HTTP_TOKEN`` (unset on typical installs), so the gate always has
    a working token. Mirrors :func:`get_or_create_secret_key`.
    """
    global _internal_token_cache
    if _internal_token_cache:
        return _internal_token_cache
    from genesis.env import internal_api_token_path

    token_file = internal_api_token_path()
    if token_file.exists():
        try:
            tok = token_file.read_text().strip()
            if tok:
                _internal_token_cache = tok
                return tok
        except OSError:
            logger.warning("Could not read internal API token", exc_info=True)
    tok = secrets.token_hex(32)
    try:
        token_file.parent.mkdir(parents=True, exist_ok=True)
        token_file.write_text(tok)
        token_file.chmod(0o600)
    except OSError:
        logger.warning("Could not persist internal API token", exc_info=True)
    _internal_token_cache = tok
    return tok


# ── Machine-caller bearer auth for /v1/* surfaces ───────────────────
#
# ``_check_auth`` below exempts the whole ``/v1/*`` prefix from the dashboard
# SESSION gate, deliberately: those routes serve machine callers that have no
# browser session. That exemption is not an exemption from auth — each such
# route enforces its own bearer check, and this is the one implementation they
# share so a new ``/v1/*`` surface cannot quietly ship without one.


def _presented_bearer_bytes(auth_header: str) -> bytes:
    """The credential after ``Bearer `` as the bytes the client actually sent.

    WSGI (PEP 3333) hands header values over latin-1-decoded, one character per
    received byte, so encoding back to latin-1 recovers those bytes exactly.
    Configured tokens are ASCII, so any non-ASCII byte here simply fails to match.
    A value that is not latin-1 cannot come from a WSGI server; it is encoded as
    UTF-8, which cannot match an ASCII token either.
    """
    value = auth_header[7:]
    try:
        return value.encode("latin-1")
    except UnicodeEncodeError:
        return value.encode("utf-8", "surrogateescape")


def presented_bearer_is(name: str) -> bool:
    """Whether the request's bearer credential equals the configured ``name`` token.

    For callers that have ALREADY authorized the request with
    ``check_bearer_token`` and need to know which accepted token it used — the
    desk route logs a migration notice when a client still sends the broad one.
    An unconfigured token never matches, including an empty credential.
    """
    configured = bearer_token(name)
    auth_header = request.headers.get("Authorization", "")
    if not configured or not auth_header.startswith("Bearer "):
        return False
    return bearer_matches(_presented_bearer_bytes(auth_header), configured)


def check_bearer_token(
    surface: str, *, accept: tuple[str, ...] = ("GENESIS_MCP_HTTP_TOKEN",),
) -> tuple[str, int] | None:
    """Validate a machine caller's ``Authorization: Bearer`` header.

    Returns ``(error message, http status)`` on refusal, or ``None`` when the
    caller is authorized.

    ``accept`` names the token variables this surface honours, and nothing
    else is ever honoured — that is the scope. The default is the broad token.
    The desk route passes ``("GENESIS_DESK_TOKEN", "GENESIS_MCP_HTTP_TOKEN")``
    so a desktop client can hold a credential that opens ONLY the desk route
    (#2442), while the broad token keeps working there during the transition.

    Fail-closed: with none of the accepted tokens configured the surface
    answers 503 rather than opening. These endpoints reach real authority —
    CC invocation, memory writes, the voice graduation write — so
    open-by-default is not acceptable even on a trusted overlay network.

    ``surface`` names the caller in the 503 text only, so an operator who hits
    a disabled endpoint learns which one to configure.
    """
    # A bare string is the missing-comma tuple — ("GENESIS_DESK_TOKEN") — and
    # iterating it reads SINGLE-CHARACTER env names, so any ambient one-letter
    # variable would authenticate. Refuse it rather than fail open.
    if isinstance(accept, str) or not accept:
        raise ValueError("check_bearer_token needs a non-empty tuple of token names")
    # Only CONFIGURED values are candidates. An unconfigured token reads as "",
    # and compare_digest(b"", b"") is True — so comparing against every NAME
    # would let "Bearer " through whenever an accepted token is unset.
    candidates = [v for v in (bearer_token(name) for name in accept) if v]
    if not candidates:
        return (f"{surface} disabled: {' or '.join(accept)} not configured", 503)

    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return ("Missing or invalid Authorization header", 401)

    # Compare BYTES: compare_digest refuses non-ASCII str operands, and WSGI
    # decodes headers as latin-1 — so a header carrying any high byte raised
    # TypeError and surfaced as a 500 with a stack trace per request. Still
    # fail-closed, but a spammable 500 where a 401 belongs. Every candidate is
    # compared (no short-circuit), so timing does not reveal which one matched.
    presented = _presented_bearer_bytes(auth_header)
    matched = False
    for token in candidates:
        matched |= bearer_matches(presented, token)
    if not matched:
        return ("Invalid bearer token", 401)

    return None


def is_authenticated() -> bool:
    """Check if current request has a valid session.

    Returns ``True`` when no password is configured — "auth disabled". That is
    correct for a GATE (``if not is_authenticated(): 401``): an install that
    chose not to set a password is not refused its own dashboard.

    It is WRONG for a disclosure decision. See ``has_verified_credential``.
    """
    if not get_dashboard_password():
        return True  # Auth disabled
    return session.get("authenticated") is True


def has_internal_bearer() -> bool:
    """Is this request carrying the valid internal API bearer token?

    Extracted rather than re-implemented at each gate: ``check_api_mutation_auth``
    performs the same check inline, and two gates disagreeing about who counts as
    a trusted machine caller is precisely the defect this exists to prevent — a
    caller the mutation gate blesses being refused by a sibling gate on the same
    request.

    CSRF-immune by construction, which is why the mutation gate checks it FIRST
    and origin-independently: an attacker in a browser cannot read a 0600 file to
    forge the header. Never true when no token can be produced.
    """
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return False
    expected = get_or_create_internal_api_token()
    if not expected:
        return False
    # Compare BYTES, exactly as ``check_bearer_token`` above already does.
    # ``compare_digest`` REFUSES non-ASCII str operands, and WSGI decodes
    # headers as latin-1 — so any high byte in the header raised TypeError and
    # surfaced as a 500 with a stack trace. Still fail-closed, but a spammable
    # 500 where a 401 belongs, on the widest surface in the app.
    presented = header[7:].encode("utf-8", "surrogateescape")
    return hmac.compare_digest(presented, expected.encode("utf-8", "surrogateescape"))


def has_verified_credential() -> bool:
    """Did this request PROVE who it is? Never true without a password set.

    The distinction from ``is_authenticated`` is the whole point, and the two
    are not interchangeable:

    * ``is_authenticated`` answers *"may this request proceed?"* and opens up
      when no password is configured, so an unconfigured install keeps working.
    * ``has_verified_credential`` answers *"has this caller demonstrated it is
      the operator?"* — and with no password configured, nothing can, because
      there is no credential to present.

    Use this for any decision that REVEALS something rather than admitting
    someone. Gating disclosure on ``is_authenticated`` inverts it: the flag
    that chooses redact-vs-reveal flips to REVEAL on exactly the installs that
    have no credential, so a passwordless box serves its secrets to whoever can
    reach it. That was live on three sites — the provider-key values and two
    backup-config routes — and is what this predicate exists to prevent.

    Deliberately session-only: it does NOT accept the internal bearer token.
    All three current callers are the dashboard's own browser front-end, so no
    machine caller needs it, and a process holding that 0600 token can already
    read the same values straight out of the environment — accepting it here
    would widen the surface while buying nothing.

    NO ROTATION-EVICTION, and the reason is worth keeping because two reviewers
    asked for it and an earlier revision of this file shipped it. The idea was
    to bind the session to a keyed tag of the password it was issued against, so
    rotating the password evicted stale cookies from the disclosure path. It was
    removed because it is DOMINATED, not because it was expensive: a session
    carrying a stale tag still satisfies ``is_authenticated``, which is what
    gates ``routes/terminal.py`` (a bash PTY, so ``cat secrets.env``) and
    ``routes/references.py`` ``/reveal`` (plaintext credentials, per its own
    docstring). Rotation would therefore have evicted the holder from ONE
    credential surface while leaving a shell and a reveal route open — a
    defence whose absence is not the exposure it appears to be.

    The sharpest leg is not either of those, though, and it is worth stating
    because it settles the question without depending on the terminal or the
    reveal route existing at all: with a password configured this predicate and
    ``is_authenticated`` are the SAME expression, so a stale-tag cookie also
    satisfied the API mutation gate. Same-origin is decided from a request
    header a non-browser client sets for itself, so the holder could simply
    write a NEW dashboard password through the secrets route and then log in
    cleanly. Rotation-eviction of the READ path was defeated by the WRITE path
    in one request — not merely dominated, circumventable.

    The harvested-session hazard it was aimed at is addressed at the login route
    below, which mints nothing when no password is configured — but that guard is
    PROSPECTIVE, and the distinction matters enough to state rather than imply. A
    cookie issued by an older revision, on an install that then set a password,
    still satisfies this predicate. It is not chased here because it is dominated
    by the same reasoning: that cookie already owns the terminal PTY and the
    reveal route, so evicting it from value disclosure alone buys nothing. The
    defence that would actually close it is a session epoch — rotating the Flask
    signing key, or versioning sessions when the password changes — which evicts
    every surface at once rather than one. That is a separate change and is not
    made here.
    """
    return bool(get_dashboard_password()) and session.get("authenticated") is True


def check_password(input_password: str) -> bool:
    """Constant-time password comparison."""
    pw = get_dashboard_password()
    if not pw:
        return True
    return hmac.compare_digest(input_password.encode(), pw.encode())


# ── Static assets (needed by login page before auth) ────────────────

_STATIC_PREFIXES = (
    "/index.css",
    "/css/",
    "/js/",
    "/vendor/",
    "/public/",
    "/favicon",
)


# ── before_request hook ──────────────────────────────────────────────

@blueprint.before_request
def _check_auth():
    """Gate the dashboard web UI behind password auth when configured.

    Auth scope: browser-facing HTML pages ONLY. The dashboard is
    reachable from any IP (proxied through the host VM), so this
    auth gate protects against unauthorized browser access.

    API and programmatic endpoints (/api/*, /v1/*) pass through
    freely — Guardian probes, OpenClaw, MCP tools, and any machine
    caller should never be blocked. Auth is a door on the web
    dashboard, not a lockdown on Genesis's API surface.
    """
    # Auth disabled — no password set
    if not get_dashboard_password():
        return None

    # All API/programmatic routes are open — auth gates the web UI only
    if request.path.startswith("/api/") or request.path.startswith("/v1/"):
        return None

    # Static assets needed by login page
    if any(request.path.startswith(p) for p in _STATIC_PREFIXES):
        return None

    # Note: /genesis/login is an app-level route (standalone.py), not on this
    # blueprint, so blueprint before_request hooks don't fire for it.

    # Check session
    if is_authenticated():
        return None

    # Unauthenticated page request → redirect to login
    return redirect("/genesis/login")


# ── App-level /api mutation gate (registered in standalone.py) ────────

# Env kill switch: an operator can disable the /api mutation gate WITHOUT
# unsetting the dashboard password, if an unforeseen machine caller breaks.
_API_AUTH_OFF = ("off", "0", "false", "no")


def api_mutation_auth_disabled() -> bool:
    """Has the operator switched the /api mutation gate off (``GENESIS_DASHBOARD_API_AUTH``)?

    One reading for every gate that guards a mutation, so the escape hatch
    reopens the same requests everywhere it is honoured.
    """
    return os.environ.get("GENESIS_DASHBOARD_API_AUTH", "on").strip().lower() in _API_AUTH_OFF

# Genesis-OWNED API route prefixes the gate protects. Scoped deliberately: in Agent
# Zero hosting mode the gate is installed on AZ's host-owned Flask app, so a broad
# "/api/" match would also reject AZ's OWN native /api/* routes. Every Genesis
# mutation route lives under one of these (dashboard + outreach are /api/genesis/*;
# the tool API is /api/t/*), so this covers all of ours and none of the host's.
_GENESIS_API_PREFIXES = ("/api/genesis/", "/api/t/")


# CSRF: Sec-Fetch-Site values that indicate a request is NOT a cross-origin ride.
# ``same-origin`` = our own page's fetch; ``none`` = a direct user action (typed
# URL / bookmark). ``same-site`` and ``cross-site`` are the CSRF-risky values.
_SAFE_FETCH_SITES = frozenset({"same-origin", "none"})


def _origin_matches_host(url: str) -> bool:
    """True when ``url``'s host[:port] equals the request's ``Host`` header and its
    scheme can be this server's.

    Host comparison is case-insensitive (hostnames are per RFC; browsers already
    lowercase, this covers hand-crafted same-origin tooling) — a case mismatch can
    only make the check stricter (fail-closed), never open a bypass.

    Scheme: only ``http``/``https`` origins can be ours, and an ``http`` origin on a
    request that arrived over TLS is a different origin. Where TLS ends at a proxy
    the server sees plain HTTP; there ``Sec-Fetch-Site``, which current browsers
    send to ``https``/``wss`` targets, is checked first by ``_is_same_origin_request``.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or (scheme == "http" and request.is_secure):
        return False
    return bool(parts.netloc) and parts.netloc.lower() == (request.host or "").lower()


def _is_same_origin_request() -> bool:
    """Whether a request is same-origin — the CSRF check for the cookie auth path,
    also used by the terminal WebSocket gate.

    ``SameSite=Lax`` attaches the session cookie on same-*site* requests too (a
    sibling origin on another port/subdomain of the dashboard host), so a valid
    cookie is not proof of same-origin intent. Primary signal is ``Sec-Fetch-Site``
    (browser-set, unforgeable by page JS, present on every current browser): safe
    iff ``same-origin`` or ``none``. When it is absent (older browser / non-browser
    client) fall back to matching the ``Origin`` (then ``Referer``) host against the
    request ``Host``. When NO same-origin signal is present at all, **fail closed** —
    a legitimate machine caller authenticates with the internal bearer, not the
    cookie, so a cookie-only request with no origin signal is refused (per the OWASP
    CSRF Fetch-Metadata guidance: treat absent Sec-Fetch-* as unknown, do not fail
    open).
    """
    sec_fetch_site = request.headers.get("Sec-Fetch-Site", "").strip().lower()
    if sec_fetch_site:
        return sec_fetch_site in _SAFE_FETCH_SITES
    origin = request.headers.get("Origin", "").strip()
    if origin:
        return _origin_matches_host(origin)
    referer = request.headers.get("Referer", "").strip()
    if referer:
        return _origin_matches_host(referer)
    return False


def is_same_origin_request() -> bool:
    """Public entry to the same-origin check, for gates outside this module.

    One implementation for every caller: the mutation gate and the terminal
    WebSocket gate must agree about what counts as same-origin.
    """
    return _is_same_origin_request()


def check_api_mutation_auth():
    """App-level gate: require auth for ``/api/**`` STATE-CHANGING requests when a
    dashboard password is set.

    Registered as an app-level ``before_request`` (NOT blueprint-level) so it
    covers every blueprint uniformly — the main dashboard blueprint AND the
    separate ``outreach_api`` blueprint, whose mutation routes a blueprint-scoped
    hook would miss.

    Open (returns None): everything when no password is set; when the kill switch
    ``GENESIS_DASHBOARD_API_AUTH=off`` is set; any path outside the Genesis-owned
    API prefixes ``_GENESIS_API_PREFIXES`` (HTML is handled by the blueprint gate;
    ``/v1/*`` enforces its own bearer; a co-hosting framework's own ``/api/*`` routes
    are left alone); GET/HEAD/OPTIONS (non-mutating — guardian/health probes and
    dashboard polling stay open); and the ``/api/genesis/auth/*`` login/logout
    endpoints. A mutation passes with a valid internal bearer token, OR a valid
    session cookie on a same-origin request (Sec-Fetch-Site / Origin — CSRF guard).
    A cookie-authed cross-origin/originless mutation is rejected 403; a request with
    no credential at all is rejected 401.
    """
    # Peer credentials never convey owner authority, including on installs
    # with passwordless mutations or a valid accompanying browser cookie.
    # Check names even for revoked peers; do not create an unconfigured DB.
    if request.method not in ("GET", "HEAD", "OPTIONS") and request.path.startswith(
        _GENESIS_API_PREFIXES
    ):
        from genesis.peers.auth import BACKEND_TOKEN

        names = (BACKEND_TOKEN, *(
            name for name in os.environ
            if re.fullmatch(r"GENESIS_PEER_[A-Z0-9_]+_TOKEN", name)
        ))
        if any(presented_bearer_is(name) for name in names):
            return jsonify(error="Owner authority required", code="unauthorized"), 403
    if not get_dashboard_password():
        return None
    if api_mutation_auth_disabled():
        return None

    path = request.path
    if not path.startswith(_GENESIS_API_PREFIXES):
        return None
    if path.startswith("/api/genesis/auth/"):
        return None
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return None

    # Trusted machine caller (internal bearer token) — CSRF-immune (an attacker
    # cannot read the 0600 token file), so it is checked FIRST and is
    # origin-independent.
    if has_internal_bearer():
        return None

    # Trusted browser session (session cookie). A cookie is NOT proof of
    # same-origin intent (``SameSite=Lax`` still attaches it on a same-site sibling
    # origin), so a cookie-authed mutation must ALSO be same-origin — CSRF
    # defense-in-depth. Fail-closed on a cross-origin/originless cookie request.
    if is_authenticated():
        if _is_same_origin_request():
            return None
        return jsonify({"error": "cross-origin request refused"}), 403

    return jsonify({"error": "authentication required"}), 401


# ── App-level /api/genesis network-scope gate ─────────────────────────
#
# The mutation gate above leaves every READ open, and /api/genesis/* reads serve
# stored memory, knowledge, session-transcript and observation content -- which
# is where any secret a user ever pasted into a conversation ends up. Rather than
# list the content routes (a denylist the next route would miss), every
# /api/genesis/* route is refused unless the TCP peer is on a trusted network,
# and only the routes a host-side supervisor probes from outside stay open.
#
# ``request.remote_addr`` is the TCP peer: the standalone host installs no
# proxy-header middleware, so a forwarded-for header cannot claim a trusted
# address. That is NOT verifiable for a host that mounts these blueprints on an
# app it does not own (the Agent Zero adapter): if that app trusts forwarded
# headers, a spoofed loopback address passes this gate. A reverse proxy that
# forwards from 127.0.0.1 (e.g. a path-scoped tailnet serve) likewise inherits
# loopback trust for whatever paths IT exposes -- scope the proxy, not this gate.
#
# Both Genesis-owned prefixes are covered: the tool API (/api/t/) returns the
# same recall content, and its own auth is the mutation gate, which is a no-op
# when no dashboard password is set.

_NETWORK_SCOPE_OFF = ("off", "0", "false", "no")

# Loopback (local processes, SSH tunnels) and the Tailscale address ranges.
_DEFAULT_TRUSTED_NETWORKS = ("127.0.0.0/8", "::1/128", "100.64.0.0/10", "fd7a:115c:a1e0::/48")
# Always trusted, even when an operator override replaces the list above, so a
# bad override can never lock the install out of its own API.
_LOOPBACK_NETWORKS = (ipaddress.ip_network("127.0.0.0/8"), ipaddress.ip_network("::1/128"))

# Exact (method, path) pairs reachable from ANY network: what the host-side
# supervisor actually calls -- its liveness, heartbeat and pause-state READS and
# its dialogue POST. Method-scoped on purpose: POST /pause (the kill switch) is
# not something an outside caller needs.
_OPEN_FROM_ANY_NETWORK = frozenset({
    ("GET", "/api/genesis/health"),
    ("GET", "/api/genesis/heartbeat"),
    ("GET", "/api/genesis/pause"),
    ("POST", "/api/genesis/guardian-dialogue"),
})


def _trusted_networks() -> tuple:
    """Trusted networks: the override env var REPLACES the default; loopback always."""
    raw = os.environ.get("GENESIS_DASHBOARD_TRUSTED_NETWORKS")
    entries = _DEFAULT_TRUSTED_NETWORKS if raw is None else raw.split(",")
    nets = list(_LOOPBACK_NETWORKS)
    for entry in entries:
        entry = entry.strip()
        if not entry:
            continue
        try:
            nets.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            # Skipped, not widened: an unparseable entry narrows access.
            logger.warning("GENESIS_DASHBOARD_TRUSTED_NETWORKS: ignoring invalid entry")
    return tuple(nets)


def _peer_is_trusted(addr: str | None) -> bool:
    if not addr:
        return False
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return any(ip.version == net.version and ip in net for net in _trusted_networks())


def check_api_network_scope():
    """App-level gate: refuse Genesis-owned API routes to untrusted peers.

    Covers ``_GENESIS_API_PREFIXES`` (``/api/genesis/`` and the tool API
    ``/api/t/``). Independent of the dashboard password -- it holds with auth
    disabled. Open: any path outside those prefixes, the exact supervisor
    (method, path) pairs in ``_OPEN_FROM_ANY_NETWORK``, and everything when
    ``GENESIS_DASHBOARD_NETWORK_SCOPE=off``. Everything else from an untrusted or
    unknown peer gets 403.
    """
    if os.environ.get("GENESIS_DASHBOARD_NETWORK_SCOPE", "on").strip().lower() in _NETWORK_SCOPE_OFF:
        return None
    path = request.path
    if not path.startswith(_GENESIS_API_PREFIXES):
        return None
    if (request.method, path) in _OPEN_FROM_ANY_NETWORK:
        return None
    if _peer_is_trusted(request.remote_addr):
        return None
    return jsonify({"error": "not available from this network"}), 403


def apply_dashboard_gates(app) -> None:
    """Register every app-level dashboard gate, the Host gate first.

    Every supported host that mounts the dashboard blueprints calls this. The
    Host gate runs before the network-scope and mutation gates, so a request
    addressed to a foreign name is refused before anything else looks at it.
    Idempotent, like ``apply_api_mutation_gate``.
    """
    if not getattr(app, "_genesis_host_gate_applied", False):
        from genesis.dashboard.host_gate import check_host_header

        app.before_request(check_host_header)
        app._genesis_host_gate_applied = True
    apply_api_mutation_gate(app)


def apply_api_mutation_gate(app) -> None:
    """Mint the internal API token and register the app-level ``/api`` mutation gate.

    EVERY supported host that mounts the dashboard/outreach blueprints must call
    this, or setting ``DASHBOARD_PASSWORD`` would leave ``/api`` mutations
    unauthenticated in that mode (the blueprint-level auth hook deliberately exempts
    ``/api/*``). Idempotent — guarded by a flag on the app so a double-call (or a
    host that both creates the app and re-registers blueprints) can't stack the
    hook.
    """
    if getattr(app, "_genesis_api_mutation_gate_applied", False):
        return
    get_or_create_internal_api_token()  # mint once (0600) before the gate needs it
    # Network scope first: a refused peer never reaches the auth checks.
    app.before_request(check_api_network_scope)
    app.before_request(check_api_mutation_auth)
    app._genesis_api_mutation_gate_applied = True


# ── Routes ────────────────────────────────────────────────────────────

@blueprint.route("/api/genesis/auth/status")
def auth_status():
    """Check whether auth is enabled and whether the user is logged in."""
    pw = get_dashboard_password()
    return jsonify({
        "enabled": pw is not None,
        "authenticated": is_authenticated(),
    })


@blueprint.route("/api/genesis/auth/login", methods=["POST"])
def auth_login():
    """Validate password, create session."""
    ip = request.remote_addr or "unknown"

    if _is_rate_limited(ip):
        logger.warning("Dashboard login rate-limited for %s", ip)
        return jsonify({"error": "Too many attempts. Try again in a few minutes."}), 429

    data = request.get_json(silent=True) or {}
    password = data.get("password", "")

    if not password:
        return jsonify({"error": "Password required"}), 400

    # Mint NOTHING when there is no credential to check against. ``check_password``
    # returns True in that state ("auth disabled"), so without this guard any POST
    # to this route received a permanent 30-day session on a passwordless install —
    # and that cookie outlived the configuration change, so an operator who later
    # set a password inherited a session an attacker had already harvested. That
    # defeats the exact remediation this file recommends, which is why the check
    # is here and not only at the disclosure sites.
    pw = get_dashboard_password()
    if not pw:
        logger.info("Dashboard login attempted from %s while auth is disabled", ip)
        return jsonify({"status": "auth_disabled"})

    if check_password(password):
        session.permanent = True
        session["authenticated"] = True
        logger.info("Dashboard login successful from %s", ip)
        return jsonify({"status": "ok"})

    _record_failed_attempt(ip)
    logger.warning("Dashboard login failed from %s", ip)
    return jsonify({"error": "Invalid password"}), 401


@blueprint.route("/api/genesis/auth/logout", methods=["POST"])
def auth_logout():
    """Clear session, redirect to login."""
    session.clear()
    return jsonify({"status": "ok"})


# ── Login page ────────────────────────────────────────────────────────

_LOGIN_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Genesis — Login</title>
  <link rel="stylesheet" href="/index.css">
  <!-- tokens + components AFTER index.css, for the same reason every other page
       links them: index.css pins `html, body` to `overflow: hidden;
       position: fixed`, written for an app shell, and an ordinary document
       cannot scroll under it. MEASURED on this page before this line existed:
       `html` computed `overflow: hidden`, `position: fixed`, and
       `scrollHeight == innerHeight` with scrolling unavailable — the login card
       fits a normal viewport, so nothing was visibly wrong until the viewport
       was short or the error variant made the card taller.
       components.css carries the shared neutralisation; tokens.css carries the
       variables components.css is built on. Linking them rather than copying
       three declarations into the <style> below is the whole point — this page
       was missed precisely because the fix used to be copied per page. -->
  <link rel="stylesheet" href="/css/tokens.css">
  <link rel="stylesheet" href="/css/components.css">
  <style>
    body {
      margin: 0; padding: 0;
      background: var(--color-bg-primary, #0a0a0f);
      color: var(--color-text-primary, #e0e0e0);
      font-family: 'JetBrains Mono', 'Fira Code', 'SF Mono', monospace;
      display: flex; justify-content: center; align-items: center;
      min-height: 100vh;
    }
    .login-card {
      background: var(--color-bg-secondary, #12121a);
      border: 1px solid var(--color-border, #2a2a3a);
      border-radius: 8px; padding: 2rem; width: 320px;
      text-align: center;
    }
    .login-card h1 {
      font-size: 1.2rem; margin: 0 0 0.25rem 0;
      color: var(--color-text-primary, #e0e0e0);
    }
    .login-card .subtitle {
      font-size: 0.72rem; color: var(--color-text-secondary, #888);
      margin-bottom: 1.5rem;
    }
    .login-card input[type="password"] {
      width: 100%; padding: 0.6rem 0.8rem; font-size: 0.85rem;
      border: 1px solid var(--color-border, #2a2a3a);
      border-radius: 4px; background: var(--color-background, #0a0a0f);
      color: var(--color-text-primary, #e0e0e0);
      font-family: inherit; box-sizing: border-box;
      outline: none;
    }
    .login-card input:focus {
      border-color: var(--color-primary, #2196F3);
    }
    .login-card button {
      width: 100%; padding: 0.6rem; margin-top: 0.75rem;
      font-size: 0.82rem; font-family: inherit;
      background: var(--color-primary, #2196F3); color: #fff;
      border: none; border-radius: 4px; cursor: pointer;
    }
    .login-card button:hover { opacity: 0.9; }
    .login-card button:disabled { opacity: 0.5; cursor: wait; }
    .error {
      color: #d9534f; font-size: 0.74rem; margin-top: 0.5rem;
      min-height: 1.2em;
    }
  </style>
</head>
<body>
  <div class="login-card">
    <h1>Genesis</h1>
    <div class="subtitle">Dashboard authentication</div>
    <form id="login-form">
      <input type="password" id="pw" placeholder="Password" autofocus>
      <button type="submit" id="btn">Login</button>
      <div class="error" id="err"></div>
    </form>
  </div>
  <script>
    document.getElementById('login-form').addEventListener('submit', async (e) => {
      e.preventDefault();
      const btn = document.getElementById('btn');
      const err = document.getElementById('err');
      const pw = document.getElementById('pw').value;
      if (!pw) { err.textContent = 'Enter a password'; return; }
      btn.disabled = true; err.textContent = '';
      try {
        const resp = await fetch('/api/genesis/auth/login', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          credentials: 'same-origin',
          body: JSON.stringify({password: pw}),
        });
        const body = await resp.json().catch(() => ({}));
        if (resp.ok && body.status === 'auth_disabled') {
          // 200, but NOTHING was minted: there is no password to check
          // against. Redirecting here told the operator they were logged in
          // while the session that gates the protected views did not exist,
          // so values stayed hidden with no explanation.
          err.textContent = 'No dashboard password is configured, so there is '
            + 'nothing to log in to. Set one in Secrets to enable the '
            + 'protected views.';
        } else if (resp.ok) {
          window.location.href = '/genesis';
        } else {
          err.textContent = body.error || 'Login failed';
          document.getElementById('pw').select();
        }
      } catch (ex) {
        err.textContent = 'Connection error';
      }
      btn.disabled = false;
    });
  </script>
</body>
</html>
"""


def login_page_html() -> str:
    """Return the login page HTML."""
    return _LOGIN_HTML
