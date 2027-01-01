"""Compute-routing type definitions — enums, frozen dataclasses, protocols."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol


class BeforeAttemptError(RuntimeError):
    """A checked request could not be dispatched locally."""


class BeforeAttemptTimeout(BeforeAttemptError):
    """Local authorization exhausted the attempt budget before dispatch."""


class BeforeAttemptUnavailable(BeforeAttemptError):
    """The provider configuration has no verified authorization transport."""


class BeforeAttemptAfterRedirect(BeforeAttemptError):
    """A provider returned a redirect before the next request was denied."""

    def __init__(self, denial: Exception, status_code: int) -> None:
        super().__init__("Authorization stopped a redirected provider request")
        self.denial = denial
        self.status_code = status_code


class ProviderState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class ErrorCategory(StrEnum):
    TRANSIENT = "transient"
    DEGRADED = "degraded"
    PERMANENT = "permanent"
    QUOTA_EXHAUSTED = "quota_exhausted"
    # A provider that hung past its timeout. NOT retried against the same
    # provider (a hung provider won't un-hang on immediate retry) — the router
    # fails fast to the next provider in the chain, but the circuit breaker
    # still records the failure so a repeatedly-hanging provider trips OPEN.
    TIMEOUT = "timeout"
    # A rate-limit (HTTP 429). Expected provider backpressure, NOT a health
    # failure: the router fails fast to the next chain member and the breaker
    # does NOT trip (the per-provider rate gate is the right brake — tripping
    # would take a reachable provider offline for every other call site).
    RATE_LIMITED = "rate_limited"
    # A deterministic client-side error (HTTP 400/422: context-overflow,
    # content-policy, malformed/unprocessable request). No same-provider retry
    # and the breaker does NOT trip — it's our payload's fault, not the
    # provider's health, so tripping would wrongly take a healthy provider down.
    # Carve-out: a 400/422 whose error type is a measured balance token is a
    # billing state and classifies QUOTA_EXHAUSTED (`retry._BALANCE_ERROR_TOKENS`).
    BAD_REQUEST = "bad_request"
    # An entitlement 403: the credential authenticates fine, but THIS account
    # tier may not use this model. Distinct from both neighbours on purpose,
    # because it needs one behaviour from each and neither alone is right:
    #   - like PERMANENT, it must fail FAST (no same-provider retry). MEASURED
    #     2026-09-05: the retry stack cost ~11.9s avg / 19.2s max per exposure
    #     (n=15) sleeping on a provider whose answer could not change, against
    #     a 180-600s aggregate `max_total_s` — i.e. a few percent of the walk's
    #     budget each time it is reached, not the whole of it.
    #   - like QUOTA_EXHAUSTED, it takes the LONG breaker cap — an entitlement
    #     does not change in 30 minutes.
    #     BE PRECISE ABOUT WHAT THAT BUYS, because the obvious reading is wrong.
    #     `_effective_open_duration()` is `min(open_duration_s * 2**(trip-1),
    #     cap)`, and every provider in config/model_routing.yaml sets
    #     `open_duration_s: 120`, so the two curves are:
    #        long cap  [120, 240, 480, 960, 1920, 3840, 7680, 14400]
    #        short cap [120, 240, 480, 960, 1800, 1800, 1800, 1800]
    #     IDENTICAL for trips 1-4. They diverge at trip 5 and only reach the
    #     nominal 8x at trip 8 — roughly 4.2h into a CONTINUOUS outage. And
    #     `load_state` caps `trip_count` at 3 on restart (circuit_breaker.py),
    #     so any deploy or crash resets the escalation to the shared part of the
    #     curve. A freshly-tripping entitlement-dead provider is therefore held
    #     out for exactly as long as a PERMANENT one; the long cap is a
    #     saturation property, not a first-failure one.
    #     (Cross-model review, 2026-09-06 — the earlier wording here claimed the
    #     8x as though it applied from the first trip.)
    # Classifying it as either one alone gives up the other half. MEASURED:
    # `mistral-large-latest` returned this continuously from 2026-08-27 while
    # its "not available in your subscription tier" message matched
    # `_QUOTA_KEYWORDS` and bought it the retry-with-backoff path.
    NOT_ENTITLED = "not_entitled"


class DegradationLevel(StrEnum):
    NORMAL = "L0"
    FALLBACK = "L1"
    REDUCED = "L2"
    ESSENTIAL = "L3"
    MEMORY_IMPAIRED = "L4"
    LOCAL_COMPUTE_DOWN = "L5"


class BudgetStatus(StrEnum):
    UNDER_LIMIT = "under_limit"
    WARNING = "warning"
    EXCEEDED = "exceeded"


def scrub_required(data_policy: str | None, is_free: bool) -> bool:
    """Whether a call to a provider is scrubbed before it is sent (spec AM-7):
    one that may keep what it receives, or any free provider not on this
    machine. The one statement of the rule; the delegate and the overlay
    fallback both read it."""
    return data_policy == "trains" or (is_free and data_policy != "local")


@dataclass(frozen=True)
class ProviderConfig:
    name: str
    provider_type: str
    model_id: str
    is_free: bool
    rpm_limit: int | None
    open_duration_s: int
    base_url: str | None = None
    keep_alive: str | int | None = None
    enabled: bool = True
    profile: str | None = None
    # Extra litellm.acompletion() kwargs applied per-provider, as defaults
    # under explicit call kwargs (the delegate merges via setdefault; an
    # extra_body sub-dict is deep-merged, caller-wins). Used for Groq gpt-oss
    # reasoning controls: {"extra_body": {"include_reasoning": False,
    # "reasoning_effort": "low"}}. RESERVED keys — do NOT place api_key /
    # api_base / timeout / num_retries here; the delegate sets those itself
    # and a stray value would override its guards. hash=False: dict is
    # unhashable and ProviderConfig is frozen (hashable on its other fields).
    params: dict | None = field(default=None, hash=False)
    # False when no API key env var is configured for this provider.
    # Set by the config loader at parse time. Router treats False as
    # down-by-config (skip in chain walk, no LiteLLM call, no CB trip),
    # mirroring the behaviour for a tripped breaker. Snapshot surfaces
    # this so partially-configured installs see the state on the dashboard.
    has_api_key: bool = True
    # Provider-side DAILY caps, each in the provider's OWN unit — requests
    # per UTC day and tokens per UTC day. Never converted between units
    # A provider may carry either, both, or neither: as shipped, Groq sets
    # both and Gemini sets neither. None = no daily budget for that unit.
    # Enforced by DailyBudgetLedger via chain-walk DESELECTION, never a
    # breaker trip. NOTE: a daily budget is per API key/account — keep one
    # provider entry per account for daily-limited providers, or one real
    # budget splits across counters and neither trips.
    rpd_limit: int | None = None
    tpd_limit: int | None = None
    # What the provider may do with what it receives: "local" (stays on this
    # machine), "no_train" or "trains". None only on a provider not marked
    # free that sets none. The delegate scrubs the messages before a call to a
    # "trains" provider, and to a free provider that is not "local".
    data_policy: str | None = None


@dataclass(frozen=True)
class CallSiteConfig:
    id: str
    chain: list[str]
    default_paid: bool = False
    never_pays: bool = False
    retry_profile: str = "default"
    # Runtime dispatch mode, read by AutonomousDispatchRouter.route():
    #   "dual" (default) — API chain first, CLI fallback on exhaustion
    #   "cli"             — skip the API chain entirely, go straight to
    #                       the CLI approval gate (user wants CC CLI)
    #   "api"             — API-only; if the chain exhausts, return
    #                       mode="blocked" instead of escalating to CLI
    # Stored under ``call_sites.<id>.dispatch`` in model_routing.yaml.
    # Legacy alias ``"cc"`` (written by earlier dashboard code before
    # the three-state selector landed) is accepted at load time and
    # normalized to ``"cli"`` — see ``config._normalize_dispatch``.
    dispatch: str = "dual"


@dataclass(frozen=True)
class RetryPolicy:
    max_retries: int = 3
    base_delay_ms: int = 500
    max_delay_ms: int = 30000
    backoff_multiplier: float = 2.0
    jitter_pct: float = 0.25
    # Aggregate wall-clock ceiling (seconds) across the whole route_call chain
    # walk — retries x chain length. None = no aggregate cap (today's behavior).
    # A GATE checked only BETWEEN attempts/providers: it never interrupts an
    # in-flight call (the delegate's per-attempt timeout owns that). It bounds
    # the retry-multiplier on a SINGLE completion, NOT Genesis's cognition (a
    # reflection is many bounded completions).
    max_total_s: float | None = None


@dataclass(frozen=True)
class CallResult:
    success: bool
    content: str | None = None
    error: str | None = None
    status_code: int | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cost_usd: float = 0.0
    cost_known: bool = True
    retry_after_s: float | None = None
    # A 429 whose provider said a DAILY quota is spent (not per-minute
    # backpressure); retry_after_s then names the provider's own reset, and the
    # daily-budget ledger deselects the provider until it.
    daily_quota_exhausted: bool = False
    # A 429 whose response HEADERS said how long to stay away (Retry-After) or
    # that the account's limit is zero: seconds to skip this provider, at most
    # 6 hours (retry.rate_limit_hold_s). Kept apart from retry_after_s, which
    # names a DAILY quota's reset; the daily-budget ledger holds the provider
    # in process memory for this long.
    rate_limit_hold_s: float | None = None
    # Did the request actually REACH the provider? False only where the
    # delegate caught an exception carrying no HTTP status — DNS, socket and
    # TLS failures — which it reports as a synthesized 500 indistinguishable
    # from a real server error. Anything that consumes a provider's allowance
    # must not count those: the vendor never saw the request. Defaults True so
    # every existing construction keeps its meaning (Codex P2, PR #1624).
    reached_provider: bool = True
    # The egress scrub sent nothing: it could not run, or withheld the text.
    scrub_refused: bool = False
    # The egress scrub ran and kept this call's text from leaving (spec AM-20);
    # the same text is withheld from every provider the scrub covers.
    scrub_withheld: bool = False
    # The model id the provider reports having served (``response.model``).
    # Differs from the configured id on floating routes (e.g. an OpenRouter
    # ``~…-latest`` alias), and for dated snapshots; None when not reported.
    served_model: str | None = None


@dataclass(frozen=True)
class RoutingResult:
    success: bool
    call_site_id: str
    provider_used: str | None = None
    model_id: str | None = None
    content: str | None = None
    attempts: int = 0
    fallback_used: bool = False
    failed_providers: tuple[str, ...] = ()
    error: str | None = None
    dead_lettered: bool = False
    # Every provider attempted refused this call's text at the egress scrub
    # (spec AM-21): a caller may drop it instead of keeping it to retry.
    scrub_withheld: bool = False
    # True when the chain walk stopped at the aggregate wall-clock deadline
    # (RetryPolicy.max_total_s) instead of exhausting every provider. The span
    # classifier reads this because a deadline break can abandon the walk with
    # attempts == 0 and no provider in `failed_providers` (max_total_s == 0) —
    # indistinguishable from intentional non-execution by the result alone.
    deadline_exceeded: bool = False
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    # Whether cost_usd is a measured value (litellm priced it) vs unknown.
    # Lets a trace span distinguish a genuine $0 (free tier) from unmeasured.
    cost_known: bool = True
    # The model the provider reports having served. ``model_id`` stays the
    # CONFIGURED id, which identity checks compare against (e.g. the procedure
    # extractor's validated-model gate); this field records what actually ran.
    served_model: str | None = None


@dataclass(frozen=True)
class RoutingConfig:
    providers: dict[str, ProviderConfig]
    call_sites: dict[str, CallSiteConfig]
    retry_profiles: dict[str, RetryPolicy]
    # Provider name → provider_type for providers disabled at config load
    # (e.g., no API key). Stored for the API keys dashboard display.
    disabled_providers: dict[str, str] = field(default_factory=dict)


class CallDelegate(Protocol):
    async def call(
        self, provider: str, model_id: str, messages: list[dict], **kwargs
    ) -> CallResult: ...
