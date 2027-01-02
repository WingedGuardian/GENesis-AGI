"""URL fetching with HTML-to-text extraction for LLM consumption."""

from __future__ import annotations

import logging
import re

import httpx

from genesis.security import ContentSanitizer, ContentSource
from genesis.web import connect_pins
from genesis.web.egress import BlockedDestination, CheckedURL, GuardTimeout, check_url
from genesis.web.types import FetchResult

logger = logging.getLogger(__name__)

_UNAMBIGUOUS_CHALLENGE_MARKERS = (
    "cf-chl",
    "verify you are human",
    "enable javascript and cookies",
)
# Phrases a legitimate long page can quote when discussing a block page, so
# they only count on their own on a short page (see below).
_AMBIGUOUS_CHALLENGE_MARKERS = (
    "just a moment",
    "attention required",
)
_WEAK_CHALLENGE_MARKERS = ("captcha", "cloudflare", "challenge")
# Interstitial chrome that accompanies an ambiguous phrase on a real
# challenge page but not in a prose quotation of it. Generic words such as
# "cloudflare" alone are deliberately absent: an article about Cloudflare
# quoting "just a moment" carries both, yet is real content.
_SECOND_SIGNAL_MARKERS = _UNAMBIGUOUS_CHALLENGE_MARKERS + (
    "checking your browser",
    "site connection is secure",
    "cf-ray",
    "ray id",
    "turnstile",
    "enable javascript",
    "please enable cookies",
)
# Linear-time tag matcher: stopping before another `<` avoids quadratic
# backtracking on long runs of unterminated opening brackets.
_TAG_RE = re.compile(r"<[^<>]*>")


def _markup_ratio(text: str) -> float:
    """Fraction of ``text`` inside ``<...>`` tags (0 for non-HTML text)."""
    if not text:
        return 0.0
    tagged = sum(len(m.group(0)) for m in _TAG_RE.finditer(text))
    return tagged / len(text)


def is_challenge_response(text: str, status_code: int) -> bool:
    """Detect anti-bot challenge responses that need JS rendering.

    A block status (403/429/503) is a challenge on its own. Unambiguous
    markers ("cf-chl", "verify you are human", "enable javascript and
    cookies", ...) count at any body length, so a 200-status interstitial
    longer than 500 chars still escalates. Weak words ("captcha",
    "cloudflare", "challenge") only count on short pages, so a legitimate
    long page that merely mentions "captcha" is not a challenge.

    "just a moment" and "attention required" are ambiguous: a long page can
    quote them while discussing a block page. On a long page they therefore
    need a second signal — another interstitial marker, or raw-HTML markup
    making up a fifth of the text (a challenge page fetched unrendered) —
    while on a short page the phrase essentially is the page and counts.
    """
    if status_code in (403, 429, 503):
        return True
    if not text:
        return False
    lower = text.lower()
    if any(m in lower for m in _UNAMBIGUOUS_CHALLENGE_MARKERS):
        return True
    if any(m in lower for m in _AMBIGUOUS_CHALLENGE_MARKERS):
        if len(text) < 500:
            return True
        if any(m in lower for m in _SECOND_SIGNAL_MARKERS):
            return True
        return _markup_ratio(text) >= 0.2
    if len(text) < 500:
        return any(m in lower for m in _WEAK_CHALLENGE_MARKERS)
    return False

_DEFAULT_MAX_CHARS = 50_000  # ~12k tokens
_DEFAULT_TIMEOUT = 20.0
_USER_AGENT = "Genesis/3.0 (research bot)"

# Scrapling gives TLS fingerprint impersonation via curl_cffi —
# requests appear as real Chrome, bypassing most anti-bot detection.
# The fallback is to plain httpx, which works but loses the impersonation, so
# an import failure is recorded and logged once rather than swallowed.
# `scrapling.fetchers` imports browser-automation packages (playwright and
# browserforge, among others) even for the plain AsyncFetcher, so a missing
# piece used to degrade every fetch with no trace.
_SCRAPLING_IMPORT_ERROR: ImportError | None = None
try:
    from scrapling.engines.static import AsyncFetcherClient as _ScraplingClient
    from scrapling.engines.toolbelt.convertor import ResponseFactory as _ScraplingResponses
    from scrapling.fetchers import AsyncFetcher as _ScraplingFetcher

    _HAS_SCRAPLING = True
except ImportError as _exc:
    _ScraplingFetcher = None  # type: ignore[misc,assignment]
    _ScraplingClient = None  # type: ignore[misc,assignment]
    _ScraplingResponses = None  # type: ignore[misc,assignment]
    _HAS_SCRAPLING = False
    _SCRAPLING_IMPORT_ERROR = _exc
_scrapling_failure_logged = False


def _scrapling_request_args(url: str, timeout: float) -> dict:
    """The curl_cffi request arguments Scrapling's ``AsyncFetcher.get`` would send:
    its impersonation, stealth headers and redirect bound, built by Scrapling."""
    return _ScraplingClient()._merge_request_args(url=url, impersonate="chrome", timeout=timeout)


def _scrapling_response(raw):
    """A curl_cffi response as Scrapling's AsyncFetcher returns it."""
    return _ScraplingResponses.from_http_request(raw, _ScraplingFetcher._generate_parser_arguments())


async def _scrapling_get(checked: CheckedURL, timeout: float, deadline: float | None = None):
    """Scrapling's GET with redirects followed by the guard, pinned on every hop.

    Scrapling builds its own curl session, which offers no way to pin where it
    connects, so curl_cffi is driven here with the arguments Scrapling builds and
    the final response is handed to Scrapling's own conversion.
    """
    args = _scrapling_request_args(checked.url, timeout)
    raw = await connect_pins.curl_request(checked, args, deadline=deadline)
    return _scrapling_response(raw)


def _log_scrapling_unavailable_once() -> None:
    global _scrapling_failure_logged
    if _HAS_SCRAPLING or _scrapling_failure_logged:
        return
    _scrapling_failure_logged = True
    logger.warning(
        "Scrapling is unavailable: its fetcher could not be imported, so web "
        "fetches use plain httpx without TLS impersonation. Import error: %s",
        _SCRAPLING_IMPORT_ERROR,
        exc_info=_SCRAPLING_IMPORT_ERROR,
    )


class WebFetcher:
    """Async URL fetcher with HTML-to-text extraction.

    Uses Scrapling (curl_cffi) when available for TLS fingerprint
    impersonation, falling back to plain httpx otherwise.
    """

    def __init__(
        self,
        *,
        timeout_s: float = _DEFAULT_TIMEOUT,
        max_chars: int = _DEFAULT_MAX_CHARS,
    ) -> None:
        self._timeout_s = timeout_s
        self._client: httpx.AsyncClient | None = None
        self._max_chars = max_chars
        _log_scrapling_unavailable_once()

    def _get_httpx_client(self) -> httpx.AsyncClient:
        if self._client is None:
            # Pinned: every direct connect, redirect hops included, goes to an
            # address the guard judged; a route the proxy settings send to a proxy
            # is judged by its URL.
            self._client = connect_pins.guarded_httpx_client(
                timeout=self._timeout_s,
                follow_redirects=True,
                headers={"User-Agent": _USER_AGENT},
            )
        return self._client

    async def fetch(
        self,
        url: str,
        *,
        max_chars: int | None = None,
        client: str | None = None,
        checked: CheckedURL | None = None,
    ) -> FetchResult:
        """Fetch a URL and return cleaned text. Never raises.

        ``checked`` is the guard's verdict on ``url`` when the caller already has
        it; the entry check is then skipped (httpx's pinned connect still looks the
        name up and judges it). The fetch's timeout starts before the entry check:
        curl's whole request and httpx's connect get only what it left, and running
        out of it fails the fetch as a timeout.
        """
        limit = max_chars or self._max_chars
        actual_client = "scrapling" if _HAS_SCRAPLING and client != "httpx" else "httpx"
        deadline = connect_pins._clock() + self._timeout_s

        try:
            if checked is None or checked.url != url:
                checked = await check_url(url, timeout=self._timeout_s)
        except BlockedDestination as exc:
            return FetchResult(
                url=url, text="", error=f"destination not allowed: {exc.reason}",
                client=actual_client,
            )
        except GuardTimeout as exc:
            logger.warning("Fetch failed for %s: %s", url, exc)
            return FetchResult(url=url, text="", error=str(exc), client=actual_client)
        url = checked.url
        if deadline - connect_pins._clock() < connect_pins._MIN_TIMEOUT_S:
            error = str(GuardTimeout(checked.host, self._timeout_s))
            return FetchResult(url=url, text="", error=error, client=actual_client)

        if actual_client == "scrapling":
            body, status_code, content_type, error = await self._fetch_scrapling(checked, deadline)
        else:
            body, status_code, content_type, error = await self._fetch_httpx(url, deadline)

        if error:
            return FetchResult(
                url=url, text="", status_code=status_code, error=error,
                client=actual_client,
            )

        is_html = (
            "text/html" in content_type
            or "application/xhtml" in content_type
            or body.lstrip()[:15].lower().startswith(("<!doctype", "<html"))
        )
        if is_html:
            try:
                text, title = _extract_html(body)
            except Exception:
                logger.warning("HTML extraction failed for %s — using raw text", url, exc_info=True)
                text, title = body[:5000], ""
        elif "text/plain" in content_type or "application/json" in content_type or not content_type:
            text, title = body, ""
        else:
            return FetchResult(
                url=url, text="", status_code=status_code,
                error=f"Unsupported content type: {content_type}", client=actual_client,
            )

        total_chars = len(text)
        # Classify challenge status on the full extracted text before max_chars
        # truncation so a small max_chars window cannot trigger short-page
        # heuristics on a clean long document.
        soft_block = is_challenge_response(text, status_code)
        truncated = total_chars > limit
        if truncated:
            text = text[:limit]

        sanitizer = ContentSanitizer()
        text = sanitizer.wrap_content(text, ContentSource.WEB_FETCH)

        return FetchResult(
            url=url, text=text, title=title,
            status_code=status_code, truncated=truncated, client=actual_client,
            total_chars=total_chars, soft_block=soft_block,
        )

    async def _fetch_scrapling(self, checked: CheckedURL, deadline: float) -> tuple[str, int, str, str | None]:
        """Fetch via Scrapling with TLS fingerprint impersonation, pinned to the
        addresses the guard judged on every hop.

        Returns (body, status_code, content_type, error).
        """
        url = checked.url
        try:
            resp = await _scrapling_get(checked, self._timeout_s, deadline)
        except BlockedDestination as exc:
            logger.warning("Scrapling fetch refused a destination: %s", exc.reason)
            return "", 0, "", f"destination not allowed: {exc.reason}"
        except Exception as exc:
            logger.warning("Scrapling fetch failed for %s: %s", url, exc)
            return "", 0, "", str(exc)

        if resp.status >= 400:
            error = f"HTTP {resp.status}"
            logger.warning("Fetch failed for %s: %s", url, error)
            return "", resp.status, "", error

        content_type = resp.headers.get("content-type", "")
        body = resp.body.decode("utf-8", errors="replace")
        return body, resp.status, content_type, None

    async def _fetch_httpx(self, url: str, deadline: float) -> tuple[str, int, str, str | None]:
        """Fetch via plain httpx (fallback when Scrapling's fetcher cannot be imported).

        Returns (body, status_code, content_type, error).
        """
        # The connect (its guard lookup included) gets only the time left before
        # ``deadline``; each read keeps the whole timeout, as httpx bounds reads.
        connect = max(deadline - connect_pins._clock(), connect_pins._MIN_TIMEOUT_S)
        try:
            client = self._get_httpx_client()
        except (RuntimeError, ImportError, ValueError) as exc:
            # The client could not be built (an httpx/httpcore change, or a proxy
            # httpx cannot use): fail closed, as an ordinary fetch failure.
            logger.error("httpx fetch unavailable: %s", exc)
            return "", 0, "", f"fetch unavailable: {exc}"
        try:
            resp = await client.get(
                url,
                timeout=httpx.Timeout(self._timeout_s, connect=connect),
                # Every redirect hop shares the fetch's deadline (connect_pins).
                extensions={connect_pins.DEADLINE_KEY: deadline},
            )
            resp.raise_for_status()
        except BlockedDestination as exc:
            # Raised at connect time by the pinned transport (a redirect hop).
            logger.warning("httpx fetch refused a destination: %s", exc.reason)
            return "", 0, "", f"destination not allowed: {exc.reason}"
        except httpx.HTTPError as exc:
            logger.warning("Fetch failed for %s: %s", url, exc)
            status = getattr(exc, "response", None)
            code = status.status_code if status else 0
            return "", code, "", str(exc)
        content_type = resp.headers.get("content-type", "")
        return resp.text, resp.status_code, content_type, None


def _extract_html(html: str) -> tuple[str, str]:
    """Extract readable text and title from HTML."""
    import html2text
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "lxml")

    title = soup.title.string.strip() if soup.title and soup.title.string else ""

    for tag in soup(["script", "style", "nav", "header", "footer", "aside", "iframe"]):
        tag.decompose()

    h = html2text.HTML2Text()
    h.ignore_links = False
    h.ignore_images = True
    h.body_width = 0
    text = h.handle(str(soup))

    return text.strip(), title
