"""Retry logic — error classification and delay computation."""

from __future__ import annotations

import json
import math
import random

from genesis.routing.types import ErrorCategory, RetryPolicy

_TRANSIENT_CODES = {500, 502, 503, 504}
_RATE_LIMITED_CODES = {429}  # provider backpressure — fail fast, do NOT trip the breaker
_BAD_REQUEST_CODES = {400, 422}  # deterministic client errors — no retry, no trip
_TIMEOUT_CODES = {408}  # 408 Request Timeout — litellm.Timeout maps here
_PERMANENT_CODES = {401, 404}
_QUOTA_CODES = {402}  # 402 Payment Required is always quota
_MAYBE_QUOTA_CODES = {403}  # 403 is quota only if message contains keywords
_QUOTA_KEYWORDS = frozenset({
    "quota", "exceeded", "billing", "limit", "exhausted",
    "usage", "credits", "subscription", "plan",
})
# A 403 that means "your tier may not use this model" — checked BEFORE
# _QUOTA_KEYWORDS, because the two vocabularies overlap and quota would
# otherwise win: an entitlement message naturally names the thing you do not
# have ("subscription", "plan", "tier"), and two of those three — "subscription"
# and "plan" — are themselves quota keywords. Order is the whole fix; see ErrorCategory.NOT_ENTITLED for why the
# distinction has to exist at all.
#
# Provenance, because these are matched against live vendor prose. The first
# two are MEASURED verbatim from Mistral (2026-09-05, and the same shape in the
# outage from 2026-08-27); zero false positives over 1,093 real error messages
# in `activity_log` that day, with OpenRouter's genuine "Key limit exceeded"
# quota 403 correctly NOT captured. The remaining four are INFERRED, and are of
# two different kinds rather than one:
#   - negation beside an access noun ("does not have access", "not authorized")
#     — consumption language ("exceeded your usage") cannot reach these.
#   - a vendor status TOKEN ("permission_denied"). Broader than entitlement
#     proper: Google returns it at 403 for project-level states too (API not
#     enabled, suspended consumer). Those want the same fail-fast and tolerate
#     the same long cap, so the over-capture is acceptable — but it is
#     over-capture, not a precise match, and is recorded as such.
# KNOWN GAP, measured not assumed: the OpenAI-family phrasing that carries the
# "access" wording ("The model X does not exist or you do not have access to
# it") arrives as 404, which `litellm_delegate` maps to `status_code=404` and
# `_PERMANENT_CODES` sends straight to PERMANENT — so those two markers are
# UNCONFIRMED at 403 and may never fire here. Widening this branch to 404 on
# inference alone was rejected; add a marker when a real one is measured.
_ENTITLEMENT_MARKERS = (
    "tier_not_allowed",
    "not available in your",
    "does not have access",
    "do not have access",
    "not authorized",
    "permission_denied",
)
# A 400/422 whose error TYPE says the prepaid balance is spent. That is a
# billing state, not a fault in the payload: the same request fails identically
# until the account is topped up, so it belongs on the quota path (fail fast,
# breaker record, long cap) and not on BAD_REQUEST's "never recorded" one.
#
# Provenance: MEASURED on a live install as the `type` field of DeepSeek's
# error body: 538 of 538 calls to that provider in the retained activity log
# (2026-11-11 to 2026-11-13, no success among them) failed with it. That log
# is pruned after about a day, so the count cannot be re-derived later. The
# vendor's error-code page lists the state as HTTP 402 (read 2026-11-13); the
# wire status on that install was not recorded. The delegate reports a litellm
# `BadRequestError` as 400 unless it carries 402 (see that handler in
# `litellm_delegate`), so a 402 on the wire takes the `_QUOTA_CODES` branch
# and another wire status with this body lands here.
#
# Matched against the body's `error.type` / `error.code` FIELDS, never as a
# substring of the message. A 400 is the status where a body can carry request
# or generated text back, and BAD_REQUEST stays out of the breaker precisely
# because a 400 is normally the payload's fault: words that merely appear in a
# message must not be able to open a breaker.
# KNOWN GAPS, stated not assumed:
#   - a body that is not embedded JSON (a Python-repr dict, plain prose) is not
#     read and stays BAD_REQUEST, as before.
#   - the body read is the FIRST JSON object in the error string. A reply that
#     is not JSON itself but quotes a JSON object of this exact shape would
#     match. None is recorded.
# Add a token only when a real one is measured.
_BALANCE_ERROR_TOKENS = frozenset({"insufficient_balance_error"})


def _error_body(error_msg: str) -> dict | None:
    """The first JSON object embedded in a provider error string, or None.

    Never raises: its callers run where an exception would escape the router
    instead of falling through to the next provider.
    """
    start = error_msg.find("{")
    if start < 0:
        return None
    try:
        body, _ = json.JSONDecoder().raw_decode(error_msg[start:])
    except (ValueError, RecursionError):  # malformed, or nested past the stack
        return None
    return body if isinstance(body, dict) else None


def _balance_exhausted(error_msg: str) -> bool:
    """True when the error body's own type or code is a balance token."""
    body = _error_body(error_msg)
    error = body.get("error") if body is not None else None
    if not isinstance(error, dict):
        return False
    for key in ("type", "code"):
        value = error.get(key)
        if isinstance(value, str) and value.lower() in _BALANCE_ERROR_TOKENS:
            return True
    return False


def classify_error(status_code: int | None, error_msg: str) -> ErrorCategory:
    """Classify an error into a category for routing decisions."""
    if status_code is not None:
        if status_code in _QUOTA_CODES:
            return ErrorCategory.QUOTA_EXHAUSTED
        if status_code in _MAYBE_QUOTA_CODES:
            msg_lower = error_msg.lower()
            if any(m in msg_lower for m in _ENTITLEMENT_MARKERS):
                return ErrorCategory.NOT_ENTITLED
            if any(kw in msg_lower for kw in _QUOTA_KEYWORDS):
                return ErrorCategory.QUOTA_EXHAUSTED
            return ErrorCategory.PERMANENT
        if status_code in _PERMANENT_CODES:
            return ErrorCategory.PERMANENT
        if status_code in _BAD_REQUEST_CODES:
            if _balance_exhausted(error_msg):
                return ErrorCategory.QUOTA_EXHAUSTED
            return ErrorCategory.BAD_REQUEST
        if status_code in _RATE_LIMITED_CODES:
            return ErrorCategory.RATE_LIMITED
        if status_code in _TIMEOUT_CODES:
            return ErrorCategory.TIMEOUT
        if status_code in _TRANSIENT_CODES:
            return ErrorCategory.TRANSIENT

    msg = error_msg.lower()
    if "timeout" in msg:
        return ErrorCategory.TIMEOUT
    if "connection" in msg:
        return ErrorCategory.TRANSIENT
    if "malformed" in msg or "partial" in msg or "truncated" in msg:
        return ErrorCategory.DEGRADED

    return ErrorCategory.TRANSIENT


#: Longest reset a DAILY quota can name, with margin. A value past this is not
#: a daily reset we can account for, and honouring it would deselect a
#: provider for longer than any day lasts.
_MAX_DAILY_RESET_S = 26 * 3600


def daily_quota_reset_s(error_msg: str) -> float | None:
    """Seconds until a provider-side DAILY quota resets, or None.

    Reads Google's structured error (``google.rpc.QuotaFailure`` and
    ``google.rpc.RetryInfo`` in ``error.details``), as the Gemini API returns
    it inside a 429. MEASURED on a live install (2026-10-06/07): the free
    tier's daily cap answers with quotaId
    ``GenerateRequestsPerDayPerProjectPerModel-FreeTier`` and a
    ``retryDelay`` such as ``"21279s"`` naming the next reset (00:00 UTC for
    every one of 38 logged 429s).

    The delay is honoured as the earliest time to call again, not as proof of
    the reset: Google defines ``retryDelay`` as a minimum wait. Measured, it
    has named the real reset (calls succeeded right after 00:00 UTC); if it
    were ever shorter, the cost is one more 429 that re-blocks with a fresh
    delay, never a longer silence.

    Only a quota whose id says PerDay counts: a per-minute 429 is ordinary
    backpressure and stays fail-fast. Anything this cannot decode returns
    None, which leaves the 429 exactly as it was handled before. It never
    raises: it runs inside the delegate's 429 handler, where an exception would
    escape the router instead of falling through to the next provider.
    """
    body = _error_body(error_msg)
    error = body.get("error") if body is not None else None
    details = error.get("details") if isinstance(error, dict) else None
    if not isinstance(details, list):
        return None
    daily = False
    delay: float | None = None
    for item in details:
        if not isinstance(item, dict):
            continue
        violations = item.get("violations")
        for violation in violations if isinstance(violations, list) else ():
            quota_id = violation.get("quotaId") if isinstance(violation, dict) else None
            if isinstance(quota_id, str) and "PerDay" in quota_id:
                daily = True
        retry = item.get("retryDelay")
        if isinstance(retry, str) and retry.endswith("s"):
            try:
                delay = float(retry[:-1])
            except ValueError:
                delay = None
    if not daily or delay is None or not 0 < delay <= _MAX_DAILY_RESET_S:
        return None
    return delay


#: Longest a rate-limit hold may last, whatever started it (a provider's own
#: header, or repeated refusals doubling the hold).
MAX_RATE_LIMIT_HOLD_S = 6 * 3600


def _header_number(value: object) -> float | None:
    """A header value as a finite number, or None (an HTTP-date is not one)."""
    if isinstance(value, bytes):
        value = value.decode("latin-1")
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):  # not a number; an int too large for a float
        return None
    return number if math.isfinite(number) else None


def rate_limit_hold_s(headers: object) -> float | None:
    """Seconds to skip a provider after a 429, as its response headers say.

    Two signals, both the provider's own word:

    - ``Retry-After`` carrying a number of seconds above 0: that many seconds.
      The header's other form, an HTTP-date, is not read, and neither is a
      differently named header such as ``retry-after-ms``.
    - a header whose name contains ``ratelimit-limit`` carrying the value 0:
      the account's limit is zero, so the longest hold. MEASURED on a live
      install (2026-12-24): Mistral answers an account without an allowance
      for a model with 429 and ``x-ratelimit-limit-req-minute: 0``.

    With both present the longer wins. The result is at most
    ``MAX_RATE_LIMIT_HOLD_S``. None when the headers carry neither signal or
    cannot be read. It never raises: it runs inside the delegate's 429
    handler, where an exception would escape the router instead of falling
    through to the next provider.
    """
    try:
        items = list(headers.items())  # type: ignore[attr-defined]
    except Exception:
        return None
    hold: float | None = None
    for name, value in items:
        if isinstance(name, bytes):
            name = name.decode("latin-1")
        if not isinstance(name, str):
            continue
        key = name.strip().lower()
        number = _header_number(value)
        if number is None:
            continue
        if key == "retry-after" and number > 0:
            asked = min(number, float(MAX_RATE_LIMIT_HOLD_S))
        elif "ratelimit-limit" in key and number == 0:
            asked = float(MAX_RATE_LIMIT_HOLD_S)
        else:
            continue
        hold = asked if hold is None else max(hold, asked)
    return hold


def compute_delay(policy: RetryPolicy, attempt: int) -> float:
    """Compute retry delay in seconds with exponential backoff and jitter."""
    # A large multiplier overflows the power long before the cap applies
    # (1e308 ** 2), and nothing above this catches it: an OverflowError here
    # would fail the call mid-retry. The cap is the answer either way.
    try:
        raw = policy.base_delay_ms * (policy.backoff_multiplier**attempt)
    except OverflowError:
        raw = math.inf
    capped = min(raw, policy.max_delay_ms)
    jitter = capped * policy.jitter_pct
    delay_ms = capped + random.uniform(-jitter, jitter)  # noqa: S311
    return max(0.0, delay_ms / 1000.0)
