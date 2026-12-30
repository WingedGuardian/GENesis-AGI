"""LiteLLM-based CallDelegate — routes LLM calls via litellm.acompletion()."""

from __future__ import annotations

import asyncio
import importlib
import logging
import os
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from copy import deepcopy
from types import ModuleType

from genesis.routing.retry import daily_quota_reset_s, rate_limit_hold_s
from genesis.routing.types import (
    BeforeAttemptAfterRedirect,
    BeforeAttemptTimeout,
    BeforeAttemptUnavailable,
    CallResult,
    ProviderConfig,
    RoutingConfig,
)

logger = logging.getLogger(__name__)

# Rate-limit failure logging to avoid flooding when providers are permanently
# broken.  Log the first failure per provider, then suppress for 5 minutes.
_FAILURE_LOG_INTERVAL_S = 300
_last_failure_log: dict[str, float] = {}

# Default timeout for litellm.acompletion() calls (seconds).  Prevents
# indefinite hangs when a provider accepts TCP but stalls on response.
# litellm's own default is ambiguous (600s in completion(), 6000s global
# constant) and clearly failed to fire during a 20-minute production hang
# (deepseek-v4-pro via OpenRouter, 2026-06-08).  120s is generous for all
# Genesis call sites (max observed: ~1500 input / ~8K output tokens).
# Callers can override via kwargs if a specific call site needs longer.
_DEFAULT_TIMEOUT_S = 120

# LiteLLM can choose a different client from the model name after resolving the
# provider prefix. Verify new model pairs or SDK versions with a recording client.
_CHECKED_SDK_VERSION = "1.100.4"
_CHECKED_MODEL_OPTIONS = {
    ("openrouter", "~anthropic/claude-haiku-latest"): {
        "additional_drop_params": ["temperature", "top_p", "top_k"],
        "extra_body": {"reasoning": {"effort": "none"}},
    },
    ("openrouter", "deepseek/deepseek-v4.1-flash-1017"): {"extra_body": {"provider": {"ignore": ["deepinfra"]}}},
    ("openrouter", "deepseek/deepseek-v4-pro"): {},
    ("deepseek", "deepseek-flash"): {},
    ("mistral", "mistral-small-latest"): {},
    ("groq", "openai/gpt-oss-120b"): {"extra_body": {"reasoning_effort": "low"}},
    ("groq", "qwen/qwen3.8-27b"): {},
    ("google", "gemini-4-helium"): {"thinkingConfig": {"thinkingBudget": 0}},
}
_CHECKED_SCALAR_OPTIONS = frozenset({"max_tokens", "temperature", "timeout"})
_CHECKED_PROVIDER_HOSTS = {
    "openrouter": "openrouter.ai",
    "deepseek": "api.deepseek.com",
    "mistral": "api.mistral.ai",
    "groq": "api.groq.com",
    "google": "generativelanguage.googleapis.com",
}
_SDK_OBSERVERS = (
    "callbacks", "input_callback", "success_callback", "failure_callback",
    "_async_input_callback", "_async_success_callback", "_async_failure_callback",
    "pre_call_rules", "post_call_rules",
)


class _RejectedRequest(Exception):
    """Carry a local denial past LiteLLM's provider error handling."""


def _should_log_failure(provider: str) -> bool:
    now = time.monotonic()
    last = _last_failure_log.get(provider)
    # Log the FIRST failure per provider unconditionally (last is None means
    # we've never seen this provider). Previously used 0.0 as the "never
    # seen" sentinel, which silently suppressed the first failure when
    # process uptime was under _FAILURE_LOG_INTERVAL_S (e.g., fresh CI
    # runners): time.monotonic() is system-wide, not process-relative, so
    # the check `now - 0 >= 300` was False until 5 minutes of uptime had
    # elapsed. That broke the intended "log first failure, suppress for
    # 5 minutes" semantics on short-lived processes.
    if last is None or now - last >= _FAILURE_LOG_INTERVAL_S:
        _last_failure_log[provider] = now
        return True
    return False

# Maps our config 'type' field to LiteLLM model prefix.
# See https://docs.litellm.ai/docs/providers
_TYPE_TO_PREFIX: dict[str, str] = {
    "groq": "groq",
    "mistral": "mistral",
    "google": "gemini",
    "openai": "",
    "openrouter": "openrouter",
    "ollama": "ollama",
    "lmstudio": "openai",  # OpenAI-compatible with base_url
    "qwen": "openai",  # Alibaba — use OpenAI-compatible endpoint
    "glm": "openai",  # Zhipu — use OpenAI-compatible endpoint
    "zenmux": "openai",  # ZenMux — OpenAI-compatible aggregator
    "minimax": "openai",  # MiniMax — OpenAI-compatible with base_url
    "deepseek": "deepseek",  # DeepSeek — native LiteLLM support
    "xai": "xai",  # xAI/Grok — native LiteLLM support
    "cerebras": "cerebras",  # Cerebras — native LiteLLM support
    "github": "github",  # GitHub Models — native LiteLLM support (Azure-backed)
    "sambanova": "sambanova",  # SambaNova — native LiteLLM support
    "nvidia_nim": "nvidia_nim",  # NVIDIA NIM API Catalog — native LiteLLM support
}


# ── Custom model costs ──────────────────────────────────────────────────
# Models not yet in LiteLLM's built-in cost database.  Injected at import
# time so litellm.completion_cost() returns a real value instead of raising.
# Prices are per-token (NOT per million tokens).
# Source: https://openrouter.ai/deepseek (checked 2026-06-02)
_CUSTOM_MODEL_COSTS: dict[str, dict] = {
    # DeepSeek V4 Pro via OpenRouter — $0.435/$0.87 per MTok
    "openrouter/deepseek/deepseek-v4-pro": {
        "input_cost_per_token": 4.35e-7,
        "output_cost_per_token": 8.7e-7,
        "max_input_tokens": 131072,
        "max_output_tokens": 131072,
        "mode": "chat",
        "litellm_provider": "openrouter",
    },
    # DeepSeek V4 Flash via OpenRouter — $0.0983/$0.1966 per MTok
    "openrouter/deepseek/deepseek-v4-flash": {
        "input_cost_per_token": 9.83e-8,
        "output_cost_per_token": 1.966e-7,
        "max_input_tokens": 1048576,
        "max_output_tokens": 1048576,
        "mode": "chat",
        "litellm_provider": "openrouter",
    },
    # (NIM DeepSeek is free — is_free short-circuits cost lookup — so no NIM
    # cost entry is needed; the retired deepseek-v4-pro NIM entry was removed
    # with the pro->flash-0731 repoint, 2026-08.)
    # Response-model keys — OpenRouter's response.model omits the
    # provider prefix. Register these so litellm.completion_cost() can
    # look up costs even when it infers from response.model directly.
    # Assumption: litellm has no built-in cost entry for deepseek-v4-*
    # as of 2026-06-05 (litellm 1.78.7). Re-verify on litellm upgrades.
    "deepseek/deepseek-v4-pro": {
        "input_cost_per_token": 4.35e-7,
        "output_cost_per_token": 8.7e-7,
        "max_input_tokens": 131072,
        "max_output_tokens": 131072,
        "mode": "chat",
        "litellm_provider": "openrouter",
    },
    "deepseek/deepseek-v4-flash": {
        "input_cost_per_token": 9.83e-8,
        "output_cost_per_token": 1.966e-7,
        "max_input_tokens": 1048576,
        "max_output_tokens": 1048576,
        "mode": "chat",
        "litellm_provider": "openrouter",
    },
}


# litellm is imported on first use, not at module load. It takes several
# seconds to import, and everything that only reads routing config or builds a
# router (the SessionStart floor check, every standalone MCP server before it
# answers `initialize`) imports this module without ever making a call (#3558).
def _litellm() -> ModuleType:
    """Return the litellm module, importing it and registering custom costs once.

    A ``litellm`` already bound at module level (a test's ``patch``) is returned
    as-is. The cost registration is idempotent, so a racing second import is
    harmless.
    """
    mod = globals().get("litellm")
    if mod is None:
        mod = importlib.import_module("litellm")
        for _model, _cost in _CUSTOM_MODEL_COSTS.items():
            if _model not in mod.model_cost:
                mod.model_cost[_model] = _cost
        globals()["litellm"] = mod
    return mod


def warm() -> None:
    """Import litellm now. The server calls this at init so its first call is not slow."""
    _litellm()


async def _litellm_async() -> ModuleType:
    """``_litellm`` for the event loop: the first import runs in a worker thread."""
    mod = globals().get("litellm")
    if mod is not None:
        return mod
    return await asyncio.to_thread(_litellm)


def __getattr__(name: str) -> ModuleType:
    # Keeps ``litellm_delegate.litellm`` (and patching it) working before first use.
    if name == "litellm":
        return _litellm()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# Module-level cache for the cost-fallback profile registry: loaded ONCE and
# shared across all delegate constructions. The production delegate is built once
# at startup, but the standalone/MCP, eval, and test paths build many — don't
# re-read the YAML (or re-warn) each time. Injected registries (tests) bypass it.
_PROFILE_REGISTRY = None
_PROFILE_REGISTRY_LOADED = False


def _load_profile_registry():
    """Load (once, cached) the model-profile registry for the cost-visibility
    fallback. Defensive: a missing/unreadable file caches None (cost stays
    "unknown"), never a delegate-construction failure."""
    global _PROFILE_REGISTRY, _PROFILE_REGISTRY_LOADED
    if _PROFILE_REGISTRY_LOADED:
        return _PROFILE_REGISTRY
    try:
        from genesis.env import repo_root
        from genesis.routing.model_profiles import ModelProfileRegistry

        registry = ModelProfileRegistry(repo_root() / "config" / "model_profiles.yaml")
        registry.load()
        _PROFILE_REGISTRY = registry
    except Exception:
        logger.warning("Could not load model_profiles for cost fallback", exc_info=True)
        _PROFILE_REGISTRY = None
    _PROFILE_REGISTRY_LOADED = True
    return _PROFILE_REGISTRY


class LiteLLMDelegate:
    """CallDelegate implementation using litellm.acompletion().

    Resolves API keys from environment variables loaded from secrets.env
    at startup via python-dotenv.
    """

    def __init__(self, config: RoutingConfig, *, profile_registry: object = None) -> None:
        self._config = config
        # Model-profile registry for the cost fallback (ROUTE-03 / ROUT-03):
        # when litellm.completion_cost can't price an aggregator model (the
        # OpenAI-compat-prefixed glm/minimax/qwen strings raise "model isn't
        # mapped yet"), compute cost from the provider's profile cost_per_mtok
        # instead of silently recording $0. Injected in tests; self-loaded from
        # config/model_profiles.yaml in production. Visibility ONLY — never
        # gates routing or budget ("cost tracking is observability, not control").
        self._profiles = (
            profile_registry if profile_registry is not None else _load_profile_registry()
        )

    def for_config(self, config: RoutingConfig) -> LiteLLMDelegate:
        """Bind a new delegate without mutating one held by in-flight requests."""
        return type(self)(config, profile_registry=self._profiles)

    def _cost_from_profile(self, cfg, usage) -> tuple[float, bool]:
        """Fallback cost from model_profiles cost_per_mtok when litellm can't
        price the model. Returns ``(cost_usd, cost_known)``."""
        if not getattr(cfg, "profile", None) or usage is None or self._profiles is None:
            return 0.0, False
        profile = self._profiles.get(cfg.profile)
        if profile is None:
            return 0.0, False
        in_tok = getattr(usage, "prompt_tokens", 0) or 0
        out_tok = getattr(usage, "completion_tokens", 0) or 0
        cost = (
            (in_tok / 1_000_000) * profile.cost_per_mtok_in
            + (out_tok / 1_000_000) * profile.cost_per_mtok_out
        )
        return cost, True

    async def call(
        self, provider: str, model_id: str, messages: list[dict], *,
        before_attempt: Callable[[], Awaitable[None]] | None = None, **kwargs,
    ) -> CallResult:
        """Call a provider via litellm. Returns CallResult."""
        try:
            litellm = await _litellm_async()
        except Exception as e:
            # A broken install used to fail at import, before any router
            # existed; now it surfaces here, so keep the CallResult contract.
            # 400 classifies BAD_REQUEST: fail fast down the chain without
            # tripping a provider's breaker for a local defect. Not cached, so
            # a repaired install recovers on the next call.
            if _should_log_failure(provider):
                logger.error("litellm could not be imported", exc_info=True)
            return CallResult(
                success=False,
                error=f"litellm could not be imported: {e}",
                status_code=400,
                reached_provider=False,
            )
        cfg = self._config.providers[provider]
        model_string = _build_model_string(cfg)
        api_key = _resolve_api_key(cfg.provider_type)

        call_kwargs = {**kwargs}
        if before_attempt is not None and any(
            value is not None and not isinstance(value, dict)
            for value in (kwargs.get("extra_body"), (cfg.params or {}).get("extra_body"))
        ):
            raise BeforeAttemptUnavailable("Checked SDK request body settings must be a mapping")
        # Per-provider extra litellm kwargs (e.g. Groq gpt-oss reasoning
        # controls) applied as DEFAULTS — explicit caller kwargs win.
        # extra_body is deep-merged so provider- and caller-level bodies
        # don't clobber each other.
        if cfg.params:
            for _k, _v in cfg.params.items():
                if _k == "extra_body" and isinstance(_v, dict):
                    call_kwargs["extra_body"] = {**_v, **(call_kwargs.get("extra_body") or {})}
                else:
                    call_kwargs.setdefault(_k, _v)
        if before_attempt is not None:
            call_kwargs = _checked_dispatch_options(litellm, cfg, model_string, call_kwargs)
        if "timeout" not in call_kwargs:
            call_kwargs["timeout"] = _DEFAULT_TIMEOUT_S
        # Genesis's router owns retry + provider fallback. litellm must make
        # exactly ONE attempt — its internal retries stack on top of the
        # per-attempt timeout (observed: 3 retries × 120s ≈ 361s on a 120s
        # timeout, PR #582). Caller can still override.
        call_kwargs.setdefault("num_retries", 0)
        if api_key:
            call_kwargs["api_key"] = api_key
        if cfg.base_url:
            call_kwargs["api_base"] = cfg.base_url
        if cfg.keep_alive is not None and cfg.provider_type == "ollama":
            call_kwargs["keep_alive"] = cfg.keep_alive

        # Hard wall-clock ceiling around the whole call. litellm's own
        # ``timeout`` param has been observed not to fire (PR #582); this
        # asyncio.wait_for cap guarantees the call is cancelled even if
        # litellm/httpx ignore it. Belt-and-suspenders with num_retries=0.
        hard_timeout = call_kwargs["timeout"]
        handler = None
        rejections: list[Exception] = []
        checking = False
        redirect_status = None
        if before_attempt is not None:
            from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler, get_ssl_verify

            if get_ssl_verify() is False:
                raise BeforeAttemptUnavailable("Checked provider requests require TLS verification")

            async def authorize_request(request) -> None:
                nonlocal checking
                if rejections:
                    raise _RejectedRequest
                try:
                    checking = True
                    url = request.url
                    if (
                        url.scheme != "https" or url.host != _CHECKED_PROVIDER_HOSTS[cfg.provider_type]
                        or url.port not in (None, 443) or url.userinfo
                    ):
                        raise BeforeAttemptUnavailable("SDK selected an unverified provider endpoint")
                    await before_attempt()
                except Exception as exc:
                    rejections.append(exc)
                    raise _RejectedRequest from None
                checking = False

            async def observe_redirect(response) -> None:
                nonlocal redirect_status
                if response.has_redirect_location:
                    redirect_status = response.status_code

            # HTTPX calls the hook again on redirects. LiteLLM's connection
            # retry copies the same hooks onto its replacement client.
            handler = AsyncHTTPHandler(
                timeout=hard_timeout, event_hooks={"request": [authorize_request], "response": [observe_redirect]},
            )
            call_kwargs.update(client=handler, num_retries=0, caching=False, _skip_responses_api_bridge=True)
        try:
            try:
                response = await asyncio.wait_for(
                    litellm.acompletion(model=model_string, messages=messages, drop_params=True, **call_kwargs),
                    timeout=hard_timeout,
                )
            except Exception:
                if rejections:
                    raise _RejectedRequest from None
                raise
            if rejections:
                raise _RejectedRequest
            content = response.choices[0].message.content
            usage = getattr(response, "usage", None)
            # Extract provider-level prompt cache info when available
            cache_read = 0
            if usage:
                details = getattr(usage, "prompt_tokens_details", None)
                if details:
                    cache_read = getattr(details, "cached_tokens", 0) or 0
            if cfg.is_free:
                cost = 0.0
                cost_known = True
            else:
                cost_known = True
                try:
                    cost = litellm.completion_cost(
                        completion_response=response, model=model_string,
                    )
                except Exception:
                    # litellm can't price this model (aggregator strings not in
                    # its DB). Fall back to the provider's model_profiles cost so
                    # spend stays visible, not silently $0 (ROUTE-03 / ROUT-03).
                    cost, cost_known = self._cost_from_profile(cfg, usage)
                    if cost_known:
                        logger.debug(
                            "litellm couldn't price %s/%s; used model_profiles "
                            "fallback: $%.6f", provider, model_string, cost,
                        )
                    elif _should_log_failure(provider):
                        logger.warning(
                            "Cost calculation failed for %s/%s — recording as $0.00",
                            provider, model_string, exc_info=True,
                        )
            return CallResult(
                success=True,
                content=content,
                input_tokens=usage.prompt_tokens if usage else 0,
                output_tokens=usage.completion_tokens if usage else 0,
                cache_read_tokens=cache_read,
                cost_usd=cost,
                cost_known=cost_known,
                served_model=(
                    response.model if isinstance(getattr(response, "model", None), str) else None
                ),
            )
        except _RejectedRequest:
            if redirect_status is not None:
                raise BeforeAttemptAfterRedirect(rejections[0], redirect_status) from None
            raise rejections[0] from None
        except TimeoutError:
            if checking:
                if redirect_status is not None:
                    raise BeforeAttemptAfterRedirect(BeforeAttemptTimeout(), redirect_status) from None
                raise BeforeAttemptTimeout from None
            # Hard wall-clock cap fired — the provider hung past hard_timeout.
            # Returned as 408 so the router classifies it TIMEOUT and fails
            # fast to the next provider (no same-provider retry).
            if _should_log_failure(provider):
                logger.warning(
                    "Provider %s hard-timed out after %ss (asyncio.wait_for cap)",
                    provider, hard_timeout,
                )
            return CallResult(
                success=False,
                error=f"litellm call exceeded hard timeout of {hard_timeout}s",
                status_code=408,
            )
        except litellm.RateLimitError as e:
            if _should_log_failure(provider):
                logger.warning("Provider %s rate-limited: %s", provider, e)
            try:
                reset_s = daily_quota_reset_s(str(e))
            except Exception:
                # Best-effort read of the body: a parse defect must leave the
                # 429 handled as before, never escape the delegate.
                logger.warning("daily-quota parse failed for %s", provider, exc_info=True)
                reset_s = None
            # The response headers may say how long to stay away (Retry-After)
            # or that the account's limit is zero. litellm carries them on the
            # exception; a provider type that sets none reads as no headers.
            try:
                hold_s = rate_limit_hold_s(getattr(e, "litellm_response_headers", None))
            except Exception:
                logger.warning("rate-limit header read failed for %s", provider, exc_info=True)
                hold_s = None
            return CallResult(
                success=False,
                error=str(e),
                status_code=429,
                retry_after_s=reset_s,
                daily_quota_exhausted=reset_s is not None,
                rate_limit_hold_s=hold_s,
            )
        except litellm.AuthenticationError as e:
            if _should_log_failure(provider):
                logger.warning("Provider %s auth failed: %s", provider, e)
            return CallResult(success=False, error=str(e), status_code=401)
        except litellm.NotFoundError as e:
            if _should_log_failure(provider):
                logger.warning("Provider %s model not found: %s", provider, e)
            return CallResult(success=False, error=str(e), status_code=404)
        except litellm.Timeout as e:
            if _should_log_failure(provider):
                logger.warning("Provider %s timed out: %s", provider, e)
            return CallResult(success=False, error=str(e), status_code=408)
        except litellm.ServiceUnavailableError as e:
            if _should_log_failure(provider):
                logger.warning("Provider %s unavailable: %s", provider, e)
            return CallResult(success=False, error=str(e), status_code=503)
        except litellm.APIConnectionError as e:
            # A TRANSPORT failure: DNS, refused socket, TLS. The vendor never
            # saw the request, so nothing that meters a provider's allowance
            # may count it.
            #
            # CAUGHT BY TYPE, and the status attribute is exactly why. MEASURED
            # on litellm 1.78.7: `APIConnectionError.__init__` HARDCODES
            # `self.status_code = 500`, so `getattr(e, "status_code", None)`
            # returns 500 on a connection error that never reached anyone —
            # indistinguishable from a 500 the provider really served. An
            # earlier version of this fix keyed on the status being absent and
            # was therefore dead on the real path; only a mocked `acompletion`
            # raising a bare OSError, which skips litellm's own exception
            # normalization, made it look like it worked (Codex P2, PR #1624).
            #
            # Placed AFTER `litellm.Timeout`, which is not a subclass of this
            # and keeps its own 408; 500 is preserved here so the router's
            # error classification is unchanged.
            if _should_log_failure(provider):
                logger.warning("Provider %s unreachable: %s", provider, e)
            return CallResult(
                success=False, error=str(e), status_code=500,
                reached_provider=False,
            )
        except litellm.BadRequestError as e:
            # 400-family: context-window-exceeded, content-policy, malformed
            # request. ContextWindowExceededError + ContentPolicyViolationError
            # subclass BadRequestError, so this catches them too. Deterministic:
            # the router classifies BAD_REQUEST, fails fast to the next provider,
            # and does NOT trip the breaker (it's our payload, not the provider).
            #
            # One status is carried through instead of flattened: 402. litellm
            # raises BadRequestError for a response whose body says
            # "invalid_request_error" whatever its HTTP status, and keeps the
            # real status on the exception (MEASURED on litellm 1.100.4, over
            # loopback). A vendor that reports an empty balance as 402 with
            # that code in the body would otherwise reach the router as a 400.
            # Only 402: every other status on this exception is still reported
            # as 400, so no other class of error changes category here.
            status = 402 if getattr(e, "status_code", None) == 402 else 400
            if _should_log_failure(provider):
                logger.warning(
                    "Provider %s bad request (status %s): %s", provider, status, e,
                )
            return CallResult(success=False, error=str(e), status_code=status)
        except litellm.UnprocessableEntityError as e:
            if _should_log_failure(provider):
                logger.warning("Provider %s unprocessable request: %s", provider, e)
            return CallResult(success=False, error=str(e), status_code=422)
        except Exception as e:
            raw_status = getattr(e, "status_code", None)
            status = raw_status if raw_status is not None else 500
            if _should_log_failure(provider):
                logger.exception("Unexpected error calling %s", provider)
            # A statusless exception — DNS, socket, TLS — means we never got a
            # response, and synthesizing 500 makes it indistinguishable from a
            # server error the provider actually returned. Keep the
            # distinction on the result rather than losing it here, so a
            # consumer that must not spend a provider's allowance on requests
            # the vendor never saw can tell them apart (Codex P2, PR #1624).
            return CallResult(
                success=False,
                error=str(e),
                status_code=status,
                # An exception that carried no status at all did not come back
                # from a server. This is NOT the transport test — litellm
                # normalizes transport failures into APIConnectionError above,
                # with a synthesized status, so they never arrive here. This
                # only keeps an unclassified statusless exception from being
                # metered on the strength of a 500 this code invented.
                reached_provider=raw_status is not None,
            )
        finally:
            if handler is not None:
                with suppress(Exception):
                    await handler.close()


def _checked_dispatch_options(litellm: ModuleType, cfg: ProviderConfig, model: str, options: dict) -> dict:
    from litellm._logging import _is_debugging_on
    from litellm._version import version

    verified = _CHECKED_MODEL_OPTIONS.get((cfg.provider_type, cfg.model_id))
    settings = {key: value for key, value in options.items() if key not in _CHECKED_SCALAR_OPTIONS}
    if (
        version != _CHECKED_SDK_VERSION
        or verified is None
        or settings != verified
        or litellm.model_fallbacks is not None
        or litellm.model_alias_map
        or any(getattr(litellm, name, None) for name in _SDK_OBSERVERS)
        or os.environ.get("LITELLM_PRINT_STANDARD_LOGGING_PAYLOAD")
        or litellm.set_verbose
        or _is_debugging_on()
    ):
        raise BeforeAttemptUnavailable("Model or dispatch configuration has no checked HTTP transport")

    try:
        _, provider, _, _ = litellm.get_llm_provider(model=model, api_base=cfg.base_url)
    except Exception:
        raise BeforeAttemptUnavailable("Could not verify the SDK provider for the checked model") from None
    if provider != _TYPE_TO_PREFIX[cfg.provider_type]:
        raise BeforeAttemptUnavailable("SDK selected a different provider for the checked model")

    # Use the verified body through dispatch, detached from mutable route config.
    return {**{key: value for key, value in options.items() if key in _CHECKED_SCALAR_OPTIONS}, **deepcopy(verified)}


def _build_model_string(cfg: ProviderConfig) -> str:
    """Build the litellm model string from provider config."""
    prefix = _TYPE_TO_PREFIX.get(cfg.provider_type, "")
    if prefix:
        return f"{prefix}/{cfg.model_id}"
    return cfg.model_id


def api_key_env_names(provider_type: str) -> tuple[str, str, str]:
    """Return the environment variable names checked for a provider API key."""
    service = provider_type.upper()
    return (
        f"API_KEY_{service}",
        f"{service}_API_KEY",
        f"{service}_API_TOKEN",
    )


def _resolve_api_key(provider_type: str) -> str | None:
    """Resolve API key from environment variables.

    Checks three naming patterns for flexibility:
    API_KEY_{SERVICE}, {SERVICE}_API_KEY, {SERVICE}_API_TOKEN
    """
    for name in api_key_env_names(provider_type):
        val = os.environ.get(name)
        if val and val not in ("None", "NA", ""):
            return val
    return None
