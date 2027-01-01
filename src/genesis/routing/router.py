"""Core router — walks fallback chains with circuit breakers, budgets, and degradation."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid
from collections.abc import Awaitable, Callable
from functools import partial

from genesis.db.crud.events import MSG_GROUP_PREFIX_LEN
from genesis.observability.call_site_recorder import record_last_run
from genesis.observability.events import GenesisEventBus
from genesis.observability.provider_activity import ProviderActivityTracker
from genesis.observability.spans import SpanKind, start_span
from genesis.observability.types import Severity, Subsystem
from genesis.routing.call_scope import ROUTE_CALL
from genesis.routing.circuit_breaker import CircuitBreakerRegistry
from genesis.routing.cost_tracker import CostTracker
from genesis.routing.daily_budget import DailyBudgetLedger
from genesis.routing.dead_letter import DeadLetterQueue
from genesis.routing.degradation import DegradationTracker
from genesis.routing.essential import build_essential_provider_map
from genesis.routing.litellm_delegate import LiteLLMDelegate, scrubs_before_send
from genesis.routing.provider_identity import provider_identity, retirement_failure
from genesis.routing.rate_gate import RateGateRegistry
from genesis.routing.retry import classify_error, compute_delay
from genesis.routing.types import (
    BeforeAttemptAfterRedirect,
    BeforeAttemptTimeout,
    BeforeAttemptUnavailable,
    BudgetStatus,
    CallDelegate,
    CallResult,
    ErrorCategory,
    RoutingConfig,
    RoutingResult,
)

logger = logging.getLogger(__name__)


class _AuthorizationStopped(Exception):
    def __init__(self, error: Exception) -> None:
        self.error = error

# Sentinel error prefix returned by route_call() when the call_site_id does
# not exist in the current routing config (a stale id after a config reload,
# or a caller's typo), as distinct from an ordinary provider-exhaustion
# failure.
UNKNOWN_CALL_SITE_ERROR_PREFIX = "Unknown call site:"

# How many provider names an exhaustion line names before it summarises. A
# chain is single digits today, so this never trims in practice — it is here so
# that a future long chain cannot turn one ERROR line into a paragraph in
# `journalctl`, which is where this message is read. Applied per clause
# (`failed:` and `skipped:` each), so the line stays bounded either way.
_FAILED_NAMES_IN_MESSAGE = 8


def _bounded_names(names: list[str]) -> str:
    shown = names[:_FAILED_NAMES_IN_MESSAGE]
    listed = ", ".join(shown)
    if len(names) > len(shown):
        listed += f", +{len(names) - len(shown)} more"
    return listed


def _exhaustion_clause(
    called_failed: list[str], skipped: list[tuple[str, str]]
) -> str:
    """The `; failed: a, b; skipped: c (breaker open)` tail of an exhaustion
    message, or '' when the walk recorded nothing.

    `failed` lists only providers that were actually CALLED and returned a
    failure. A provider passed over before any call is listed under `skipped`
    with its reason — an open breaker, a missing API key, an exceeded budget —
    because printing it as `failed` reads as an outage where there may be
    none: partial API-key configuration is the NORMAL state of a fresh
    install, and a budget gate is a decision, not a fault.

    EMPTY IS A REAL STATE AND IT SAYS SOMETHING: only the aggregate deadline
    abandons the walk while recording nothing, and `failed: ` or `skipped: `
    with nothing after it would read as a formatting bug — the
    `N attempted of M walkable` counts carry that case on their own; 0 of 7
    is the whole story there.
    """
    parts = []
    if called_failed:
        parts.append(f"; failed: {_bounded_names(called_failed)}")
    if skipped:
        parts.append(
            f"; skipped: {_bounded_names([f'{n} ({r})' for n, r in skipped])}"
        )
    return "".join(parts)


class Router:
    """Routes LLM calls through provider fallback chains with resilience."""

    def __init__(
        self,
        config: RoutingConfig,
        breakers: CircuitBreakerRegistry,
        cost_tracker: CostTracker,
        degradation: DegradationTracker,
        delegate: CallDelegate,
        event_bus: GenesisEventBus | None = None,
        dead_letter: DeadLetterQueue | None = None,
        daily_budget: DailyBudgetLedger | None = None,
    ) -> None:
        self._routing_lock = threading.RLock()
        self.config = config
        self.breakers = breakers
        self.cost_tracker = cost_tracker
        self.degradation = degradation
        self.delegate = delegate
        self._event_bus = event_bus
        self._dead_letter = dead_letter
        self._daily_budget = daily_budget
        self._activity_tracker: ProviderActivityTracker | None = None
        self._rate_gates = self._build_rate_gates(config)

    @staticmethod
    def _build_rate_gates(config: RoutingConfig) -> RateGateRegistry:
        """Create rate gates for providers with RPM limits."""
        registry = RateGateRegistry()
        for name, provider in config.providers.items():
            if provider.rpm_limit is not None and provider.rpm_limit > 0:
                registry.register(name, provider.rpm_limit)
        return registry

    def health_snapshot(self) -> tuple[RoutingConfig, dict]:
        """Bind health readers/probes to the same generation as routed calls."""
        with self._routing_lock:
            return self.config, {name: self.breakers.get(name) for name in self.config.providers}

    def health_resilience(self, config: RoutingConfig, captured_breakers, state_machine) -> dict:
        """Render captured health; only the current generation projects live state.

        The identity check and projection share reload's publication lock, so a
        concurrent reload cannot publish between validation and the cloud update.
        """
        from genesis.observability.snapshots.infrastructure import resilience_state_detail

        with self._routing_lock:
            machine = state_machine if self.config is config else None
            return resilience_state_detail(captured_breakers, machine)

    def set_activity_tracker(self, tracker: ProviderActivityTracker) -> None:
        """Inject activity tracker for per-provider call metrics."""
        self._activity_tracker = tracker

    def reload_config(self, new_config: RoutingConfig) -> None:
        """Publish coherent request bindings while retaining runtime registries.

        Existing requests capture their config/delegate/gates/breakers before
        yielding. Removed or replaced breakers are detached from live callbacks.
        Preparation failure leaves the previous bindings in place. Callers may
        separately run ``scan_dlq_orphans_after_reload()`` after this sync method.
        """
        with self._routing_lock:
            old_sites = set(self.config.call_sites)
            new_sites = set(new_config.call_sites)
            delegate = (
                self.delegate.for_config(new_config)
                if isinstance(self.delegate, LiteLLMDelegate) else self.delegate
            )
            gates = self._rate_gates.reconfigured(new_config.providers, self.breakers._alias_target)
            essential_sites = build_essential_provider_map(new_config)
            self.breakers.update_providers(new_config.providers)
            self.breakers.refresh_essential_sites(essential_sites)
            self.config = new_config
            self.delegate = delegate
            self._rate_gates = gates

        # The onboarding floor derives its accepted LLM provider types from this
        # config's call-site chains (lru-cached). Invalidate here — inside
        # reload_config, so EVERY caller refreshes it — or the ego gate/dashboard
        # would keep honoring the pre-reload provider set until a restart. A floor
        # glitch must never break a routing reload, hence the guard.
        try:
            from genesis.onboarding.floor import invalidate_provider_type_cache

            invalidate_provider_type_cache()
        except Exception:  # noqa: BLE001
            logger.debug("Floor provider-type cache invalidation failed", exc_info=True)

        added = new_sites - old_sites
        removed = old_sites - new_sites
        if added or removed:
            logger.info(
                "Routing config reloaded: +%d/-%d call sites", len(added), len(removed),
            )
        else:
            logger.info("Routing config reloaded: %d call sites", len(new_sites))

        # Validate hardcoded call site IDs used by the route() wrapper
        for label, site_id in [
            ("_FREE_TIER_SITE", self._FREE_TIER_SITE),
            *((f"_PURPOSE_SITES[{k!r}]", v) for k, v in self._PURPOSE_SITES.items()),
        ]:
            if site_id not in new_config.call_sites:
                logger.error(
                    "route() wrapper references call site %r (%s) "
                    "which is missing from routing config",
                    site_id, label,
                )

    async def scan_dlq_orphans_after_reload(self) -> int:
        """Proactively expire DLQ items whose target_provider was removed.

        Thin async wrapper around ``DeadLetterQueue.scan_orphans_by_provider``
        that scopes the scan to the current (post-reload) provider set.
        Intended to be called immediately after ``reload_config()`` from
        async contexts (dashboard async routes, scheduled jobs).

        An item whose *call_site_id* was renamed or removed is not an orphan
        here: nothing replays dead letters, so it simply expires by its TTL.

        Returns:
            Count of orphans expired, or 0 if no DLQ is wired.
        """
        if self._dead_letter is None:
            return 0
        return await self._dead_letter.scan_orphans_by_provider(
            self.config.providers.keys(),
        )

    async def route_call(
        self,
        call_site_id: str,
        messages: list[dict],
        *,
        budget_override: bool = False,
        suppress_dead_letter: bool = False,
        chain_offset: int = 0,
        **kwargs,
    ) -> RoutingResult:
        """Route a call through the provider chain for the given call site.

        Thin tracing wrapper around ``_route_call_inner``: opens one ``llm`` span
        per logical call and populates it from the returned ``RoutingResult``
        (single source — no value drift vs ``cost_events``). Span capture is
        best-effort and a no-op when disabled; it NEVER alters routing behavior
        (``start_span`` swallows its own faults). ``cost_known`` is intentionally
        not on the span — it lives in ``cost_events`` / the cost_unknown event.

        An optional ``before_attempt`` callback is awaited before each delegate
        attempt, after rate admission or retry delay. A raised callback exits
        the route without retrying or persisting the request for replay.
        """
        # One routed call: its providers' egress scrubs share one salt.
        scope = ROUTE_CALL.set(uuid.uuid4().hex)
        try:
            return await self._route_call_traced(
                call_site_id, messages, budget_override=budget_override,
                suppress_dead_letter=suppress_dead_letter, chain_offset=chain_offset, **kwargs,
            )
        finally:
            ROUTE_CALL.reset(scope)

    async def _route_call_traced(
        self, call_site_id, messages, *, budget_override, suppress_dead_letter, chain_offset, **kwargs,
    ):
        with start_span(
            "llm.call", SpanKind.LLM, attributes={"call_site": call_site_id}
        ) as span:
            result = await self._route_call_inner(
                call_site_id,
                messages,
                budget_override=budget_override,
                suppress_dead_letter=suppress_dead_letter,
                chain_offset=chain_offset,
                **kwargs,
            )
            if result.success:
                span.set_llm_fields(
                    call_site=call_site_id,
                    provider=result.provider_used,
                    model_id=result.model_id,
                    input_tokens=result.input_tokens,
                    output_tokens=result.output_tokens,
                    cost_usd=result.cost_usd,
                    cost_known=result.cost_known,
                )
                span.set_attr("attempts", result.attempts)
                span.set_attr("fallback_used", result.fallback_used)
            elif result.attempts == 0:
                # Distinguish intentional non-execution (unknown site,
                # degradation shed, empty chain after filtering) from
                # failed logical exhaustion (all providers were in the
                # chain but all were skipped without any attempt, e.g.
                # missing API key, open breaker, budget spent). The
                # latter must surface as an error, not be silenced as
                # not_run.
                if result.failed_providers or result.deadline_exceeded:
                    span.set_status_error(
                        result.error or "all providers exhausted"
                    )
                    span.set_attr("attempts", result.attempts)
                else:
                    # Intentional non-execution: keep status 'ok';
                    # record why the call was not run.
                    span.set_attr("not_run", True)
                    span.set_attr("reason", result.error)
            else:
                # A real attempt that exhausted every provider in the chain.
                span.set_status_error(result.error or "all providers exhausted")
                span.set_attr("attempts", result.attempts)
            return result

    async def _route_call_inner(
        self,
        call_site_id: str,
        messages: list[dict],
        *,
        budget_override: bool = False,
        suppress_dead_letter: bool = False,
        chain_offset: int = 0,
        **kwargs,
    ) -> RoutingResult:
        """Route a call through the provider chain (the actual routing logic)."""
        with self._routing_lock:
            config = self.config
            delegate = self.delegate
            rate_gates = self._rate_gates
            breaker_bindings = {name: self.breakers.get(name) for name in config.providers}

        # 1. Check call site exists
        if call_site_id not in config.call_sites:
            return RoutingResult(
                success=False,
                call_site_id=call_site_id,
                error=f"{UNKNOWN_CALL_SITE_ERROR_PREFIX} {call_site_id}",
            )

        # 2. Check degradation
        if self.degradation.should_skip(call_site_id):
            return RoutingResult(
                success=False,
                call_site_id=call_site_id,
                error=f"Degradation level {self.degradation.current_level} skips {call_site_id}",
            )

        if kwargs.get("before_attempt") is not None and type(delegate) is not LiteLLMDelegate:
            raise BeforeAttemptUnavailable("Router delegate has no checked HTTP transport")

        site = config.call_sites[call_site_id]
        policy = config.retry_profiles.get(site.retry_profile)
        if policy is None:
            policy = config.retry_profiles["default"]

        # 3. Filter chain (and rotate for parallelization)
        chain = self._filter_chain(site, config)
        if not chain:
            return RoutingResult(
                success=False,
                call_site_id=call_site_id,
                error="No providers available in chain after filtering",
            )
        if chain_offset:
            n = chain_offset % len(chain)
            chain = chain[n:] + chain[:n]

        # 4. Check budget once (shared across providers)
        budget_status = BudgetStatus.UNDER_LIMIT
        if not budget_override:
            budget_status = await self.cost_tracker.check_budget()

        attempts = 0
        withheld = 0  # attempts the egress scrub refused for their content
        # Once the scrub withholds this call's text, every provider it covers
        # would withhold the same text: skip them without a rate-gate wait.
        text_withheld = False
        first_provider = chain[0]
        failed_providers: list[str] = []
        # The exhaustion MESSAGE splits the combined list above: providers
        # whose call actually failed vs providers passed over before any call.
        # `failed_providers` itself keeps the combined meaning — it feeds
        # `RoutingResult.failed_providers` and the event details, whose
        # consumers predate the split.
        called_failed: list[str] = []
        skipped: list[tuple[str, str]] = []
        unchecked: BeforeAttemptUnavailable | None = None

        # Aggregate wall-clock deadline across the whole chain walk (retries x
        # chain length). A GATE only — checked between providers/attempts, never
        # interrupts an in-flight call (the delegate's per-attempt timeout owns
        # that). None = no cap (today's behavior).
        route_start = time.monotonic()
        deadline = (
            (route_start + policy.max_total_s)
            if policy.max_total_s is not None
            else None
        )

        deadline_exceeded = False
        for provider_name in chain:
            # Out of aggregate budget — stop walking the chain. The primary
            # provider always gets a shot; later providers are gated.
            if deadline is not None and time.monotonic() >= deadline:
                deadline_exceeded = True
                break
            provider_cfg = config.providers[provider_name]

            # Skip providers with no API key — treat as down-by-config.
            # Same effect as a tripped CB: no LiteLLM call, no failure
            # record, no CB trip. Partial API-key configuration is the
            # normal install state on freshly-installed systems.
            if not provider_cfg.has_api_key:
                failed_providers.append(provider_name)
                skipped.append((provider_name, "no API key"))
                continue

            # Skip if circuit breaker is open
            cb = breaker_bindings[provider_name]
            if not cb.is_available():
                failed_providers.append(provider_name)
                skipped.append((provider_name, "breaker open"))
                continue

            # Skip a provider whose provider-side DAILY budget (rpd/tpd) is
            # spent — deselection, not a breaker trip (budget is not a
            # health signal), checked before the rate gate so we never sleep
            # for a provider we will not call. Limits come from the live
            # config, so a dashboard reload takes effect immediately.
            if self._daily_budget is not None and self._daily_budget.exhausted(
                provider_cfg
            ):
                failed_providers.append(provider_name)
                # `skipped` is what the journal renders, and the paid-budget
                # branch below already feeds it. Without this entry an
                # all-exhausted walk produced "0 attempted of N walkable" with
                # no provider named and no reason given — the one message this
                # codebase relies on to diagnose why nothing was called
                # (Codex P2, PR #1624).
                skipped.append((provider_name, "daily budget spent"))
                continue

            # Skip a provider under a rate-limit hold: it kept answering 429,
            # or a 429's headers said to stay away (daily_budget.py). Like the
            # budget check above it is deselection, not a breaker trip, and it
            # comes before the rate gate so we never sleep for a provider we
            # will not call.
            if self._daily_budget is not None and self._daily_budget.held(provider_cfg):
                failed_providers.append(provider_name)
                skipped.append((provider_name, "rate-limit hold"))
                continue

            # The egress scrub withheld this call's text at an earlier provider:
            # every provider it covers would withhold the same text, so skip
            # them before their rate gates.
            if text_withheld and scrubs_before_send(provider_cfg):
                failed_providers.append(provider_name)
                skipped.append((provider_name, "egress scrub withheld the text"))
                continue

            # Skip paid providers if budget exceeded (unless override)
            if (
                not provider_cfg.is_free
                and not budget_override
                and budget_status == BudgetStatus.EXCEEDED
            ):
                failed_providers.append(provider_name)
                skipped.append((provider_name, "budget exceeded"))
                continue

            # Rate gate — pace requests per provider RPM limit
            await rate_gates.acquire(provider_name)

            # RECHECK after the gate. The check above happened BEFORE a sleep
            # that can last seconds, and `acquire` queues concurrent callers —
            # so several can pass a not-yet-exhausted budget, queue, and each
            # resume into the delegate after an earlier one has already crossed
            # the limit. The first check is still worth having (it avoids
            # sleeping for a provider we will not call); it is simply not the
            # last word, because its answer can change while we wait
            # (Codex P2, PR #1624).
            if self._daily_budget is not None and self._daily_budget.exhausted(
                provider_cfg
            ):
                failed_providers.append(provider_name)
                # Same reason as the pre-gate branch: a provider deselected
                # here is a SKIP with a cause, not an anonymous failure.
                skipped.append((provider_name, "daily budget spent (after rate gate)"))
                continue
            # The same recheck for the hold: a caller queued at the gate can
            # resume after another caller's 429 has started one.
            if self._daily_budget is not None and self._daily_budget.held(provider_cfg):
                failed_providers.append(provider_name)
                skipped.append((provider_name, "rate-limit hold (after rate gate)"))
                continue

            # Try with retry (timed for activity tracking)
            t0 = time.monotonic()
            retirement_evidence: list[bool] = []
            stopped: list[Exception] = []
            try:
                result = await self._try_with_retry(
                    provider_name, provider_cfg.model_id, messages, policy,
                    deadline=deadline, delegate=delegate, retirement_evidence=retirement_evidence,
                    stopped=stopped, **kwargs,
                )
            except BeforeAttemptUnavailable as exc:
                unchecked = exc
                logger.info("Checked route %s skipped provider %s: %s", call_site_id, provider_name, exc)
                failed_providers.append(provider_name)
                skipped.append((provider_name, "no checked HTTP transport"))
                continue
            except _AuthorizationStopped as exc:
                raise exc.error from None
            latency_ms = (time.monotonic() - t0) * 1000
            attempts += 1

            # Count the visit against the provider's daily budget (requests/
            # tokens, undercount-biased — see daily_budget.py). On the
            # not-exhausted -> exhausted crossing, say so once.
            if self._daily_budget is not None:
                try:
                    crossed = self._daily_budget.record(provider_cfg, result)
                except Exception:
                    logger.warning(
                        "Daily budget record failed for %s", provider_name,
                        exc_info=True,
                    )
                else:
                    if crossed and self._event_bus:
                        # Own try/except: the call already succeeded and
                        # spent tokens — an emit failure must not fail it.
                        try:
                            budget_now = self._daily_budget.status(provider_cfg) or {}
                            spent = [
                                f"{label} {budget_now.get(used)}/{budget_now.get(limit)}"
                                for label, used, limit in (
                                    ("requests", "requests_used", "rpd_limit"),
                                    ("tokens", "tokens_used", "tpd_limit"),
                                )
                                if budget_now.get(limit) is not None
                            ]
                            blocked = budget_now.get("blocked_until")
                            await self._event_bus.emit(
                                Subsystem.ROUTING, Severity.WARNING,
                                "provider.budget_exhausted",
                                (
                                    f"{provider_name} daily quota spent (the provider "
                                    f"said so) — deselected until {blocked}"
                                    if blocked
                                    else f"{provider_name} daily budget spent — "
                                    f"deselected until the next UTC day "
                                    f"({', '.join(spent)})"
                                ),
                                provider=provider_name,
                                **budget_now,
                            )
                        except Exception:
                            logger.warning(
                                "budget_exhausted emit failed for %s",
                                provider_name, exc_info=True,
                            )

            # Record to activity tracker (fire-and-forget, never breaks caller).
            # An attempt the egress scrub refused never reached the provider and
            # says nothing about it; it would read as a failing provider in the
            # credit-exhaustion alert and the dashboard's error rates.
            if self._activity_tracker and not result.scrub_refused:
                try:
                    self._activity_tracker.record(
                        f"llm.{provider_name}",
                        latency_ms=latency_ms,
                        success=result.success,
                        error_message=(result.error or "")[:1024] if not result.success else None,
                    )
                except Exception:
                    logger.warning(
                        "Activity tracker record failed for llm.%s",
                        provider_name, exc_info=True,
                    )

            if result.success and stopped:
                # The provider answered a redirect. Account for that visit
                # without returning content or treating the local denial as a failure.
                raise stopped[0]
            if result.success:
                # Record cost — always record when cost is known positive,
                # AND when cost is unknown (so blind spending is visible).
                if result.cost_usd > 0 or not result.cost_known:
                    try:
                        await self.cost_tracker.record(
                            call_site_id, provider_name, result,
                            cost_known=result.cost_known,
                        )
                    except Exception:
                        logger.warning(
                            "Cost recording failed for %s/%s ($%.4f)",
                            call_site_id, provider_name, result.cost_usd, exc_info=True,
                        )
                # Alert on unknown-cost calls with real output
                if not result.cost_known and result.output_tokens > 0 and self._event_bus:
                    await self._event_bus.emit(
                        Subsystem.ROUTING, Severity.WARNING,
                        "provider.cost_unknown",
                        f"Call site {call_site_id}: {provider_name} returned "
                        f"{result.output_tokens} tokens but cost is unknown",
                        call_site=call_site_id,
                        provider=provider_name,
                    )
                cb.record_success()

                # Emit fallback event when primary provider was skipped
                if provider_name != first_provider and self._event_bus:
                    await self._event_bus.emit(
                        Subsystem.ROUTING, Severity.WARNING,
                        "provider.fallback",
                        f"Call site {call_site_id}: primary '{first_provider}' failed, "
                        f"using fallback '{provider_name}' (attempt {attempts}/{len(chain)})",
                        call_site=call_site_id,
                        provider=provider_name,
                        failed_providers=failed_providers,
                    )

                # Record last run for neural monitor
                if self.cost_tracker and self.cost_tracker.db:
                    await record_last_run(
                        self.cost_tracker.db, call_site_id,
                        provider=provider_name,
                        model_id=result.served_model or provider_cfg.model_id,
                        response_text=result.content,
                        input_tokens=result.input_tokens,
                        output_tokens=result.output_tokens,
                    )


                return RoutingResult(
                    success=True,
                    call_site_id=call_site_id,
                    provider_used=provider_name,
                    model_id=provider_cfg.model_id,
                    content=result.content,
                    attempts=attempts,
                    fallback_used=(provider_name != first_provider),
                    failed_providers=tuple(failed_providers),
                    input_tokens=result.input_tokens,
                    output_tokens=result.output_tokens,
                    cost_usd=result.cost_usd,
                    cost_known=result.cost_known,
                    served_model=result.served_model,
                )
            else:
                failed_providers.append(provider_name)
                called_failed.append(provider_name)
                if result.scrub_withheld is True:
                    withheld += 1
                    text_withheld = True
                category = classify_error(result.status_code, result.error or "")
                # RATE_LIMITED (429) and BAD_REQUEST (400/422) are NOT provider-
                # health signals: a 429 is expected backpressure (the rate gate
                # is the brake) and a 400/422 is our payload's fault. Tripping
                # the breaker on these would wrongly take a reachable provider
                # offline for every other call site — fail through to the next
                # chain member WITHOUT recording a breaker failure.
                # One 400/422 IS recorded: a body whose error type says the
                # prepaid balance is spent. `classify_error` returns
                # QUOTA_EXHAUSTED for it, so it never arrives here as BAD_REQUEST.
                if category not in (
                    ErrorCategory.RATE_LIMITED, ErrorCategory.BAD_REQUEST,
                ):
                    tripped = cb.record_failure(category, retirement=bool(retirement_evidence) and all(retirement_evidence))
                    # Late outcomes retain their old result identity, but must
                    # not publish current-health events for a replacement alias.
                    with self._routing_lock:
                        current = self.breakers._breakers.get(provider_name) is cb
                    if tripped and current and self._event_bus:
                        await self._event_bus.emit(
                            Subsystem.ROUTING, Severity.WARNING,
                            "breaker.tripped",
                            f"Circuit breaker tripped for {provider_name}",
                            provider=provider_name,
                            health_identity=provider_identity(provider_cfg),
                            incident_identity=cb._incident_identity,
                            call_site=call_site_id,
                        )

            if stopped:
                raise stopped[0]

        # All exhausted
        if unchecked is not None and attempts == 0:
            raise unchecked
        # AM-24: every ATTEMPTED provider withheld the text. A provider outside
        # the scrub that was skipped (breaker, budget, hold, no key) costs no
        # attempt, and its own alert reports that outage (owner, 2026-12-31).
        all_withheld = attempts > 0 and withheld == attempts
        if all_withheld:
            # Every provider tried refused this text at the egress scrub: the
            # providers are fine and the job is not down (owner ruling with
            # AM-20: a withheld call is logged and counted, not alerted). No
            # ERROR event and no failed last-run row, which would raise the
            # call-site-down alert until the next success.
            if self._event_bus:
                await self._event_bus.emit(
                    Subsystem.ROUTING, Severity.WARNING,
                    "scrub_withheld",
                    f"Egress scrub withheld the call for {call_site_id} ".ljust(MSG_GROUP_PREFIX_LEN)
                    + f"({attempts} attempted of {len(chain)} walkable"
                    f"{_exhaustion_clause(called_failed, skipped)})",
                    call_site=call_site_id,
                    attempts=attempts,
                )
        elif self._event_bus:
            # `attempts` alone is not readable. A provider skipped for an open
            # breaker, a missing key or an exceeded budget costs no attempt, so
            # "attempts: 2" on a seven-provider chain looks exactly like a
            # two-provider chain that was fully tried. Carrying the names AND
            # the chain length lets a reader reconcile the two — and makes the
            # aggregate-deadline `break` above legible, which is the one exit
            # that abandons the walk while recording nothing at all.
            #
            # THE NAMES GO IN THE MESSAGE, not only in the details. `emit()`
            # logs `subsystem=… event=… msg=…` and nothing else
            # (observability/events.py), so details reach the persisted event
            # and the dashboard but never `journalctl` — and the runbook for
            # this failure sends the reader to the systemd log. Details-only
            # would have left that surface byte-identical to the behaviour this
            # change exists to fix. The sibling `provider.fallback` event above
            # already names its providers in the message; this one now matches.
            # The Errors dashboard groups events by the first
            # MSG_GROUP_PREFIX_LEN characters of the message and keys manual
            # resolutions off that prefix — so the head (stable per call site)
            # is padded past the grouping window before the per-occurrence
            # diagnostics start. Without the pad, every breaker/key/budget
            # permutation of ONE recurring outage becomes its own group, and
            # a resolved group resurrects under a new key.
            await self._event_bus.emit(
                Subsystem.ROUTING, Severity.ERROR,
                "all_exhausted",
                f"All providers exhausted for {call_site_id} ".ljust(
                    MSG_GROUP_PREFIX_LEN
                )
                + f"({attempts} attempted of {len(chain)} walkable"
                f"{_exhaustion_clause(called_failed, skipped)})",
                call_site=call_site_id,
                attempts=attempts,
                failed_providers=tuple(failed_providers),
                # The WALKABLE chain: post-`_filter_chain`, so a `never_pays`
                # site does not count paid entries it was never going to try.
                # That is the only length `attempts` can be reconciled against,
                # and it is not necessarily the length a reader counts in
                # `model_routing.yaml`. As of 2026-09-07 the two AGREE on all
                # nine `never_pays` sites — the three that used to differ did so
                # because both Mistral rungs were `free: false`, and flipping
                # them to `free: true` made every never_pays chain fully
                # walkable. Do not read that agreement as an invariant: it is a
                # property of the current config, and adding one non-free
                # provider to a never_pays chain re-opens the gap.
                chain_size=len(chain),
            )

        # Record failure for neural monitor visibility
        if self.cost_tracker and self.cost_tracker.db and not all_withheld:
            await record_last_run(
                self.cost_tracker.db, call_site_id,
                provider="(exhausted)", model_id="",
                response_text=None, success=False,
            )

        dead_lettered = False
        if (
            self._dead_letter
            and not suppress_dead_letter
            and kwargs.get("before_attempt") is None
            and not all_withheld  # the same text would be withheld again (AM-24)
        ):
            try:
                await self._dead_letter.enqueue(
                    operation_type=f"chain_exhausted:{call_site_id}",
                    payload={
                        "call_site_id": call_site_id,
                        "messages": messages,
                    },
                    target_provider="all",
                    failure_reason="All providers exhausted",
                )
                dead_lettered = True
            except Exception:
                logger.error(
                    "Dead letter enqueue failed for chain exhaustion: %s",
                    call_site_id, exc_info=True,
                )

        return RoutingResult(
            success=False,
            call_site_id=call_site_id,
            attempts=attempts,
            # The success path has always returned this (see above); the
            # exhaustion path accumulated the same list and then dropped it, so
            # the one result whose reader most needs to know which providers
            # were involved was the only one that said nothing.
            failed_providers=tuple(failed_providers),
            error="All providers exhausted",
            dead_lettered=dead_lettered,
            deadline_exceeded=deadline_exceeded,
            scrub_withheld=all_withheld,
        )

    def _filter_chain(self, site, config: RoutingConfig | None = None) -> list[str]:
        """Filter chain based on never_pays constraint."""
        config = config or self.config
        if site.never_pays:
            return [p for p in site.chain if config.providers[p].is_free]
        return list(site.chain)

    async def _try_with_retry(
        self, provider: str, model_id: str, messages: list[dict], policy,
        *, deadline: float | None = None, delegate: CallDelegate | None = None,
        retirement_evidence: list[bool] | None = None,
        stopped: list[Exception] | None = None,
        before_attempt: Callable[[], Awaitable[None]] | None = None, **kwargs,
    ) -> CallResult:
        """Try calling a provider with retries. Returns last result."""
        # reached_provider=False: nothing was called yet. Unreachable at the
        # ledger today (attempt 0 always runs, so any escape has already been
        # overwritten by a real result, and status_code=None gates it anyway) —
        # set so the flag means the same thing at every site that builds a
        # result the provider never saw.
        last_result = CallResult(
            success=False, error="no attempts made", reached_provider=False
        )
        delegate = delegate or self.delegate
        max_attempts = policy.max_retries + 1

        async def authorize(check: Callable[[], Awaitable[None]]) -> None:
            remaining = None if deadline is None else deadline - time.monotonic()
            try:
                async with asyncio.timeout(remaining):
                    await check()
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError
            except TimeoutError:
                raise _AuthorizationStopped(BeforeAttemptTimeout()) from None
            except Exception as exc:
                raise _AuthorizationStopped(exc) from None

        if before_attempt is not None:
            kwargs["before_attempt"] = partial(authorize, before_attempt)
        for attempt in range(max_attempts):
            # Aggregate deadline: stop starting RETRIES once the budget is spent.
            # Attempt 0 always runs (the chain gate already admitted this
            # provider) — only same-provider retries are bounded, and never an
            # in-flight call.
            if attempt > 0 and deadline is not None and time.monotonic() >= deadline:
                return last_result
            try:
                result = await delegate.call(provider, model_id, messages, **kwargs)
            except BeforeAttemptAfterRedirect as exc:
                if stopped is None:
                    raise
                denial = exc.denial
                stopped.append(denial.error if isinstance(denial, _AuthorizationStopped) else denial)
                return CallResult(success=True, status_code=exc.status_code)
            except (_AuthorizationStopped, BeforeAttemptTimeout) as exc:
                if not attempt or stopped is None:
                    raise
                stopped.append(exc.error if isinstance(exc, _AuthorizationStopped) else exc)
                return last_result
            except BeforeAttemptUnavailable as exc:
                if not attempt:
                    raise
                logger.info("Checked retry skipped provider %s: %s", provider, exc)
                return last_result
            if result.success:
                return result

            if retirement_evidence is not None:
                retirement_evidence.append(retirement_failure(result, model_id))
            last_result = result
            category = classify_error(result.status_code, result.error or "")

            # Stop retrying THIS provider for:
            #  - PERMANENT: the error won't change on retry.
            #  - TIMEOUT: the provider hung past its timeout and won't un-hang
            #    on an immediate retry. Retrying just multiplies the timeout
            #    wall-clock (this is what produced the ~30-min dream-cycle
            #    hangs). Fail fast — route_call advances to the next provider,
            #    and the circuit breaker still records this failure.
            #  - RATE_LIMITED: a 429 won't clear on an immediate same-provider
            #    retry — fall through to the next chain member instead of
            #    burning more of this provider's rate quota.
            #  - BAD_REQUEST: a 400/422 is deterministic (our payload) — the
            #    same provider with the same payload fails identically.
            #  - NOT_ENTITLED: a 403 on account tier is deterministic — the
            #    same credential and model fail identically on every retry.
            #  - QUOTA_EXHAUSTED: an exhausted allowance is a BILLING state, not
            #    a timing one. Unlike a 429 it cannot clear inside a backoff
            #    window, and the limit is usually account-global rather than
            #    per-model — one OpenRouter key limit covers every openrouter
            #    entry in the chain — so retrying pays the same toll repeatedly
            #    within a single walk. MEASURED 2026-09-05 on this install:
            #    4.1-6.8s average per exposure (n=22) spent sleeping on a
            #    provider whose answer could not change.
            # Both were previously retried, which is the inversion this fixes:
            # RATE_LIMITED — the one 4xx that genuinely might clear — already
            # fails fast, while the two that certainly will not did not.
            if category in (
                ErrorCategory.PERMANENT, ErrorCategory.TIMEOUT,
                ErrorCategory.RATE_LIMITED, ErrorCategory.BAD_REQUEST,
                ErrorCategory.NOT_ENTITLED, ErrorCategory.QUOTA_EXHAUSTED,
            ):
                return result

            # Transient/degraded: retry with delay (skip delay on last attempt)
            if attempt < max_attempts - 1:
                delay = compute_delay(policy, attempt)
                if delay > 0:
                    await asyncio.sleep(delay)

        return last_result

    # ------------------------------------------------------------------
    # Convenience wrapper used by modules, triage, and enrichment code.
    # ------------------------------------------------------------------

    # Call-site used when callers pass tier="free" without a specific site.
    _FREE_TIER_SITE = "12_surplus_brainstorm"

    # Map purpose strings to specific call sites.
    # Aliases: bookmark_enrichment routes through the 33_skill_refiner chain
    # (no own chain in model_routing.yaml); outreach_email_triage is the
    # canonical ID (renamed from email_triage 2026-05-10).
    _PURPOSE_SITES: dict[str, str] = {
        "bookmark_enrichment": "33_skill_refiner",
        "outreach_email_triage": "outreach_email_triage",
    }

    async def route(
        self,
        prompt: str = "",
        *,
        tier: str = "free",
        purpose: str = "",
    ) -> str:
        """Convenience wrapper: send a prompt through an appropriate call site.

        Returns the LLM response text. Raises RuntimeError on failure.
        Used by modules (crypto_ops, prediction_markets, generalization),
        pipeline triage, and bookmark enrichment.

        Currently only tier="free" is supported. Raises ValueError for
        other tiers.
        """
        if purpose and purpose in self._PURPOSE_SITES:
            call_site_id = self._PURPOSE_SITES[purpose]
        else:
            if tier != "free":
                raise ValueError(f"route() only supports tier='free', got {tier!r}")
            call_site_id = self._FREE_TIER_SITE

        result = await self.route_call(
            call_site_id=call_site_id,
            messages=[{"role": "user", "content": prompt}],
        )
        if result.success:
            return result.content or ""
        raise RuntimeError(f"Routing failed for {call_site_id}: {result.error}")
