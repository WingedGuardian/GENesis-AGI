"""Tests for LiteLLMDelegate — real LLM calls via litellm."""

from __future__ import annotations

import json
import os
from collections import Counter
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import yaml

from genesis.routing.litellm_delegate import (
    _DEFAULT_TIMEOUT_S,
    LiteLLMDelegate,
    _build_model_string,
    _resolve_api_key,
)
from genesis.routing.types import (
    BeforeAttemptAfterRedirect,
    BeforeAttemptUnavailable,
    ProviderConfig,
    RoutingConfig,
)


def _config(
    provider_type="groq",
    model_id="llama-3.3-70b-versatile",
    base_url=None,
    is_free=True,
) -> RoutingConfig:
    """Minimal config with one provider."""
    return RoutingConfig(
        providers={
            "test-provider": ProviderConfig(
                name="test-provider",
                provider_type=provider_type,
                model_id=model_id,
                is_free=is_free,
                rpm_limit=30,
                open_duration_s=120,
                base_url=base_url,
            ),
        },
        call_sites={},
        retry_profiles={},
    )


def _mock_response(content="Hello", prompt_tokens=10, completion_tokens=5, model=None):
    """Build a fake litellm response (``model`` = the served id, when given)."""
    usage = SimpleNamespace(prompt_tokens=prompt_tokens, completion_tokens=completion_tokens)
    message = SimpleNamespace(content=content)
    choice = SimpleNamespace(message=message)
    resp = SimpleNamespace(choices=[choice], usage=usage)
    if model is not None:
        resp.model = model
    return resp


_ROUTING_FILE = Path(__file__).resolve().parents[2] / "config" / "model_routing.yaml"
_STOCK_ROUTING = yaml.safe_load(_ROUTING_FILE.read_text(encoding="utf-8"))
_CHECKED_CALL_SITES = ("crag_grade", "judge")


@pytest.mark.asyncio
@pytest.mark.parametrize(("site", "alias", "mode"), [
    (site, alias, mode)
    for site in _CHECKED_CALL_SITES
    for alias in _STOCK_ROUTING["call_sites"][site]["chain"]
    for mode in ("once", "deny")
] + [("crag_grade", "openrouter-haiku", mode) for mode in ("retry", "redirect", "cross-origin", "endpoint")])
async def test_checked_delegate_authorizes_each_http_request(monkeypatch, site, alias, mode):
    import httpx

    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    for key in ("OPENROUTER_API_BASE", "GROQ_API_BASE", "MISTRAL_API_BASE", "DEEPSEEK_API_BASE", "GEMINI_API_BASE"):
        monkeypatch.delenv(key, raising=False)
    from litellm.llms.custom_httpx.aiohttp_transport import LiteLLMAiohttpTransport
    from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler

    counts = Counter()
    stock = _STOCK_ROUTING["providers"][alias]
    model = stock["model"]

    async def authorize():
        counts["guard"] += 1
        if mode == "deny" or (mode != "once" and counts["guard"] == 2):
            raise PermissionError("fixture revoked")

    async def send(request):
        counts["transport"] += 1
        if mode == "retry":
            raise httpx.ConnectError("fixture", request=request)
        if mode == "redirect":
            return httpx.Response(307, headers={"location": "/redirected"})
        if mode == "cross-origin":
            return httpx.Response(307, headers={"location": "https://fixture.invalid/redirected"})
        body = json.loads(request.content)
        if stock["type"] == "google":
            assert model in request.url.path
            assert body["contents"][0]["parts"][0]["text"] == "invented fixture"
            return httpx.Response(200, json={
                "modelVersion": model,
                "candidates": [{"content": {"role": "model", "parts": [{"text": "fixture response"}]},
                                "finishReason": "STOP", "index": 0}],
                "usageMetadata": {"promptTokenCount": 2, "candidatesTokenCount": 3, "totalTokenCount": 5},
            })
        assert body["model"] == model
        assert body["messages"][0]["content"] == "invented fixture"
        response = {
            "id": "fixture", "model": model, "object": "chat.completion",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "fixture response"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
        }
        if stock["type"] == "groq":
            response["service_tier"] = "on_demand"
        return httpx.Response(200, json=response)

    def create_client(self, *args, event_hooks=None, **kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(send), event_hooks=event_hooks, follow_redirects=True)

    def reject_network(*args, **kwargs):
        counts["unexpected_network"] += 1
        raise AssertionError("checked calls must use the recording transport")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", reject_network)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", reject_network)
    monkeypatch.setattr(LiteLLMAiohttpTransport, "handle_async_request", reject_network)
    monkeypatch.setattr(AsyncHTTPHandler, "create_client", create_client)
    monkeypatch.setattr("genesis.routing.litellm_delegate._resolve_api_key", lambda _: "fixture-key")
    base = "https://fixture.invalid" if mode == "endpoint" else stock.get("base_url")
    config = _config(provider_type=stock["type"], model_id=model, base_url=base)
    config.providers["test-provider"] = replace(config.providers["test-provider"], params=stock.get("params"))
    delegate = LiteLLMDelegate(config)
    options = {"max_tokens": 150} if site == "judge" else {}
    call = delegate.call(
        "test-provider", model, [{"role": "user", "content": "invented fixture"}],
        before_attempt=authorize, timeout=3, temperature=0.0, **options,
    )
    if mode == "once":
        result = await call
        assert result.success and result.content == "fixture response"
        assert result.served_model and result.served_model.endswith(model)
        assert (result.input_tokens, result.output_tokens) == (2, 3)
    elif mode in ("redirect", "cross-origin"):
        with pytest.raises(BeforeAttemptAfterRedirect) as stopped:
            await call
        denial = PermissionError if mode == "redirect" else BeforeAttemptUnavailable
        assert isinstance(stopped.value.denial, denial)
        assert stopped.value.status_code == 307
    elif mode == "endpoint":
        with pytest.raises(BeforeAttemptUnavailable):
            await call
    else:
        with pytest.raises(PermissionError, match="fixture revoked"):
            await call
    assert counts["guard"] == {"endpoint": 0, "retry": 2, "redirect": 2}.get(mode, 1)
    assert counts["transport"] == (0 if mode in ("deny", "endpoint") else 1)
    assert counts["unexpected_network"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("source", [
    "provider", "caller", "global_fallbacks", "global_alias", "adapter", "model", "pair",
    "sdk_version", "resolver", "provider_body", "caller_body", "malformed_body",
    "sdk_observer", "sdk_payload_logging", "sdk_debug", "sdk_verbose", "tls_disabled",
])
async def test_checked_delegate_rejects_unverified_dispatch_before_sdk(monkeypatch, source):
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    import litellm

    config = _config(provider_type="openai" if source == "adapter" else "groq", model_id="openai/gpt-oss-120b")
    provider = replace(config.providers["test-provider"], params=_STOCK_ROUTING["providers"]["groq-free"]["params"])
    config.providers["test-provider"] = provider
    sdk = AsyncMock()
    monkeypatch.setattr(litellm, "acompletion", sdk)
    kwargs = {}
    if source == "provider":
        config.providers["test-provider"] = replace(provider, params={"fallbacks": []})
    elif source == "provider_body":
        config.providers["test-provider"] = replace(provider, params={"extra_body": {"reasoning_effort": "high"}})
    elif source == "caller":
        kwargs["custom_llm_provider"] = "groq"
    elif source == "caller_body":
        kwargs["extra_body"] = {"reasoning_effort": "high"}
    elif source == "malformed_body":
        kwargs["extra_body"] = ["non-mapping fixture"]
    elif source == "global_fallbacks":
        monkeypatch.setattr(litellm, "model_fallbacks", [])
    elif source == "global_alias":
        monkeypatch.setattr(litellm, "model_alias_map", {_build_model_string(provider): provider.model_id})
    elif source == "model":
        config.providers["test-provider"] = replace(provider, model_id="unqualified-model")
    elif source == "pair":
        config.providers["test-provider"] = replace(provider, provider_type="mistral")
    elif source == "sdk_version":
        monkeypatch.setattr("litellm._version.version", "unverified-version")
    elif source == "resolver":
        monkeypatch.setattr(litellm, "get_llm_provider", lambda **_kwargs: (provider.model_id, "other", None, None))
    elif source == "sdk_observer":
        monkeypatch.setattr(litellm, "callbacks", [object()])
    elif source == "sdk_payload_logging":
        monkeypatch.setenv("LITELLM_PRINT_STANDARD_LOGGING_PAYLOAD", "0")
    elif source == "sdk_debug":
        monkeypatch.setattr("litellm._logging._is_debugging_on", lambda: True)
    elif source == "sdk_verbose":
        monkeypatch.setattr(litellm, "set_verbose", True)
    elif source == "tls_disabled":
        monkeypatch.setenv("SSL_VERIFY", "false")

    with pytest.raises(BeforeAttemptUnavailable):
        await LiteLLMDelegate(config).call(
            "test-provider", provider.model_id, [{"role": "user", "content": "fixture"}],
            before_attempt=AsyncMock(), **kwargs,
        )

    sdk.assert_not_awaited()


def _install_litellm_exceptions(mock_litellm):
    """Install real exception classes on a MagicMock'd litellm so the delegate's
    ``except litellm.X`` chain evaluates. An un-set Mock attribute used in an
    ``except`` clause raises ``TypeError: catching classes that do not inherit
    from BaseException``.

    These stand-ins are deliberately SYNTHETIC: the real litellm classes
    require ``(message, llm_provider, model)``, while every caller here
    constructs them with one positional string. That is fine for tests about
    which STATUS a handler returns.

    It is NOT fine for a test about an attribute litellm SYNTHESIZES.
    ``APIConnectionError.__init__`` hardcodes ``status_code = 500``, and a
    stand-in has no such attribute — so a transport test built on one
    exercises behaviour production does not have. Those tests install the real
    class over this one (see ``_real_api_connection_error``); PR #1624 shipped
    a transport fix that was green against a stand-in and dead on the real
    path."""
    for _name in (
        "RateLimitError", "AuthenticationError", "NotFoundError", "Timeout",
        "ServiceUnavailableError", "BadRequestError", "UnprocessableEntityError",
        "APIConnectionError",
    ):
        setattr(mock_litellm, _name, type(_name, (Exception,), {}))


def _real_api_connection_error(mock_litellm, message):
    """Put the REAL ``litellm.APIConnectionError`` on the mock and return an
    instance of it, constructed the way litellm constructs it.

    The delegate catches by type, so the class it sees and the class raised
    must be the same real one — a stand-in would fall through to the generic
    handler and silently test a different branch.
    """
    import litellm as real_litellm

    mock_litellm.APIConnectionError = real_litellm.APIConnectionError
    return real_litellm.APIConnectionError(
        message=message, llm_provider="test-provider", model="llama-3.3-70b-versatile"
    )


def _real_bad_request_error(mock_litellm, message, status, cls_name="BadRequestError"):
    """Put the REAL ``litellm.BadRequestError`` on the mock and return an
    instance of it (or of the named subclass), built with a response of the
    given HTTP status, or with no response when ``status`` is None.

    The real class is required for the same reason as above: the status is an
    attribute litellm SYNTHESIZES. It copies the response's status onto the
    exception and falls back to 400 without one, and a stand-in has neither.
    """
    import httpx
    import litellm as real_litellm

    mock_litellm.BadRequestError = real_litellm.BadRequestError
    response = None
    if status is not None:
        response = httpx.Response(
            status,
            request=httpx.Request("POST", "https://example.invalid/v1/chat/completions"),
        )
    return getattr(real_litellm, cls_name)(
        message=message, model="llama-3.3-70b-versatile",
        llm_provider="test-provider", response=response,
    )


# An exhausted prepaid balance, in the shape a live install recorded it.
# SYNTHETIC: the request id is all zeroes; nothing is copied from a real reply.
_BALANCE_BODY = {
    "error": {
        "message": "Insufficient Balance (request_id: 00000000-0000-0000-0000-000000000000)",
        "type": "insufficient_balance_error",
        "param": None,
        "code": "invalid_request_error",
    }
}
# An ordinary client error from the same vendor family: same `code`, no balance.
_INVALID_REQUEST_BODY = {
    "error": {
        "message": "Invalid value for 'messages'",
        "type": "invalid_request_error",
        "param": None,
        "code": "invalid_request_error",
    }
}
# A payment error whose body does NOT say `invalid_request_error`.
_PAYMENT_REQUIRED_BODY = {
    "error": {"message": "Payment Required", "type": "payment_required", "code": 402}
}


# ── Model string construction ──────────────────────────────────────────────


@pytest.mark.parametrize(
    ("provider_type", "model_id", "expected"),
    [
        ("groq", "llama-3.3-70b-versatile", "groq/llama-3.3-70b-versatile"),
        ("google", "gemini-2.5-flash", "gemini/gemini-2.5-flash"),
        ("openai", "gpt-5-nano", "gpt-5-nano"),  # no prefix
        ("ollama", "qwen2.5:3b", "ollama/qwen2.5:3b"),
        ("lmstudio", "TBD", "openai/TBD"),
        ("openrouter", "best-free", "openrouter/best-free"),
        ("mistral", "mistral-large-latest", "mistral/mistral-large-latest"),
    ],
)
def test_build_model_string(provider_type, model_id, expected):
    cfg = ProviderConfig(
        name="p", provider_type=provider_type, model_id=model_id,
        is_free=True, rpm_limit=None, open_duration_s=120,
    )
    assert _build_model_string(cfg) == expected


# ── API key resolution ─────────────────────────────────────────────────────


def test_resolve_api_key_primary_pattern():
    with patch.dict(os.environ, {"API_KEY_GROQ": "grok-key-123"}, clear=False):
        assert _resolve_api_key("groq") == "grok-key-123"


def test_resolve_api_key_secondary_pattern():
    with patch.dict(os.environ, {"GROQ_API_KEY": "secondary-key"}, clear=False):
        key = _resolve_api_key("groq")
        # Could match either pattern depending on what's set
        assert key is not None


def test_resolve_api_key_ignores_placeholders():
    with patch.dict(os.environ, {"API_KEY_GROQ": "None"}, clear=False):
        # Should skip "None" placeholder
        result = _resolve_api_key("groq")
        # Result depends on whether other patterns match
        assert result is None or result != "None"


def test_resolve_api_key_not_found():
    env = {k: v for k, v in os.environ.items() if "MISSING_PROVIDER" not in k}
    with patch.dict(os.environ, env, clear=True):
        assert _resolve_api_key("missing_provider") is None


# ── Successful call ────────────────────────────────────────────────────────


async def test_call_success():
    config = _config(is_free=False)
    delegate = LiteLLMDelegate(config)
    mock_resp = _mock_response(
        content="Test output", prompt_tokens=15, completion_tokens=8,
        model="llama-3.3-70b-versatile",
    )

    with patch("genesis.routing.litellm_delegate.litellm") as mock_litellm:
        mock_litellm.acompletion = AsyncMock(return_value=mock_resp)
        mock_litellm.completion_cost.return_value = 0.0003

        result = await delegate.call(
            "test-provider", "llama-3.3-70b-versatile",
            [{"role": "user", "content": "Hello"}],
        )

    assert result.success is True
    assert result.content == "Test output"
    assert result.input_tokens == 15
    assert result.output_tokens == 8
    assert result.cost_usd == 0.0003
    assert result.served_model == "llama-3.3-70b-versatile"


async def test_free_provider_always_zero_cost():
    """Free providers should always report cost=0.0 without calling litellm.completion_cost."""
    config = _config(is_free=True)
    delegate = LiteLLMDelegate(config)
    mock_resp = _mock_response(content="Free output", prompt_tokens=10, completion_tokens=5)

    with patch("genesis.routing.litellm_delegate.litellm") as mock_litellm:
        mock_litellm.acompletion = AsyncMock(return_value=mock_resp)

        result = await delegate.call(
            "test-provider", "llama-3.3-70b-versatile",
            [{"role": "user", "content": "Hello"}],
        )

    assert result.success is True
    assert result.cost_usd == 0.0
    assert result.cost_known is True
    # completion_cost should never be called for free providers
    mock_litellm.completion_cost.assert_not_called()


async def test_call_passes_model_string():
    config = _config(provider_type="google", model_id="gemini-2.5-flash")
    delegate = LiteLLMDelegate(config)
    mock_resp = _mock_response()

    with patch("genesis.routing.litellm_delegate.litellm") as mock_litellm:
        mock_litellm.acompletion = AsyncMock(return_value=mock_resp)
        mock_litellm.completion_cost.return_value = 0.0

        await delegate.call(
            "test-provider", "gemini-2.5-flash",
            [{"role": "user", "content": "Hi"}],
        )

        call_args = mock_litellm.acompletion.call_args
        assert call_args.kwargs["model"] == "gemini/gemini-2.5-flash"


async def test_call_passes_base_url():
    config = _config(
        provider_type="lmstudio", model_id="TBD",
        base_url="http://${LM_STUDIO_HOST:-localhost:1234}/v1",
    )
    delegate = LiteLLMDelegate(config)
    mock_resp = _mock_response()

    with patch("genesis.routing.litellm_delegate.litellm") as mock_litellm:
        mock_litellm.acompletion = AsyncMock(return_value=mock_resp)
        mock_litellm.completion_cost.return_value = 0.0

        await delegate.call(
            "test-provider", "TBD",
            [{"role": "user", "content": "Hi"}],
        )

        call_args = mock_litellm.acompletion.call_args
        assert call_args.kwargs["api_base"] == "http://${LM_STUDIO_HOST:-localhost:1234}/v1"


async def test_call_passes_api_key():
    config = _config()
    delegate = LiteLLMDelegate(config)
    mock_resp = _mock_response()

    with (
        patch.dict(os.environ, {"API_KEY_GROQ": "test-key-xyz"}, clear=False),
        patch("genesis.routing.litellm_delegate.litellm") as mock_litellm,
    ):
        mock_litellm.acompletion = AsyncMock(return_value=mock_resp)
        mock_litellm.completion_cost.return_value = 0.0

        await delegate.call(
            "test-provider", "llama-3.3-70b-versatile",
            [{"role": "user", "content": "Hi"}],
        )

        call_args = mock_litellm.acompletion.call_args
        assert call_args.kwargs["api_key"] == "test-key-xyz"


# ── Timeout default ───────────────────────────────────────────────────────


async def test_call_passes_default_timeout():
    """acompletion should receive timeout=_DEFAULT_TIMEOUT_S by default."""
    config = _config()
    delegate = LiteLLMDelegate(config)
    mock_resp = _mock_response()

    with patch("genesis.routing.litellm_delegate.litellm") as mock_litellm:
        mock_litellm.acompletion = AsyncMock(return_value=mock_resp)
        mock_litellm.completion_cost.return_value = 0.0

        await delegate.call(
            "test-provider", "llama-3.3-70b-versatile",
            [{"role": "user", "content": "Hi"}],
        )

        call_kwargs = mock_litellm.acompletion.call_args.kwargs
        assert call_kwargs["timeout"] == _DEFAULT_TIMEOUT_S


async def test_call_allows_timeout_override():
    """Caller-supplied timeout should override the default."""
    config = _config()
    delegate = LiteLLMDelegate(config)
    mock_resp = _mock_response()

    with patch("genesis.routing.litellm_delegate.litellm") as mock_litellm:
        mock_litellm.acompletion = AsyncMock(return_value=mock_resp)
        mock_litellm.completion_cost.return_value = 0.0

        await delegate.call(
            "test-provider", "llama-3.3-70b-versatile",
            [{"role": "user", "content": "Hi"}],
            timeout=300,
        )

        call_kwargs = mock_litellm.acompletion.call_args.kwargs
        assert call_kwargs["timeout"] == 300


async def test_call_hard_timeout_cancels_hung_provider():
    """A provider that hangs past the timeout must be hard-cancelled and
    returned as a 408 — not allowed to run unbounded.

    litellm's own ``timeout`` param has been observed NOT to fire (PR #582;
    production hangs of ~361s on a 120s timeout because litellm retries
    internally). A hard ``asyncio.wait_for`` cap guarantees the ceiling.
    """
    import asyncio
    import time as _t

    config = _config()
    delegate = LiteLLMDelegate(config)

    async def _hang(*args, **kwargs):
        await asyncio.sleep(2.0)  # longer than the 0.2s cap below
        return _mock_response()

    with patch("genesis.routing.litellm_delegate.litellm") as mock_litellm:
        _install_litellm_exceptions(mock_litellm)
        mock_litellm.acompletion = _hang

        start = _t.monotonic()
        result = await delegate.call(
            "test-provider", "llama-3.3-70b-versatile",
            [{"role": "user", "content": "Hi"}],
            timeout=0.2,
        )
        elapsed = _t.monotonic() - start

    assert result.success is False
    assert result.status_code == 408
    # Cancelled promptly at the cap — did not wait the full 2s hang
    assert elapsed < 1.5


# ── Error classification ───────────────────────────────────────────────────


async def test_call_rate_limit_error():
    config = _config()
    delegate = LiteLLMDelegate(config)

    with patch("genesis.routing.litellm_delegate.litellm") as mock_litellm:
        _install_litellm_exceptions(mock_litellm)
        mock_litellm.acompletion = AsyncMock(
            side_effect=mock_litellm.RateLimitError("rate limited"),
        )

        result = await delegate.call(
            "test-provider", "llama-3.3-70b-versatile",
            [{"role": "user", "content": "Hi"}],
        )

    assert result.success is False
    assert result.status_code == 429


async def test_call_auth_error():
    config = _config()
    delegate = LiteLLMDelegate(config)

    with patch("genesis.routing.litellm_delegate.litellm") as mock_litellm:
        _install_litellm_exceptions(mock_litellm)
        mock_litellm.acompletion = AsyncMock(
            side_effect=mock_litellm.AuthenticationError("bad key"),
        )

        result = await delegate.call(
            "test-provider", "llama-3.3-70b-versatile",
            [{"role": "user", "content": "Hi"}],
        )

    assert result.success is False
    assert result.status_code == 401


async def test_call_timeout_error():
    config = _config()
    delegate = LiteLLMDelegate(config)

    with patch("genesis.routing.litellm_delegate.litellm") as mock_litellm:
        _install_litellm_exceptions(mock_litellm)
        mock_litellm.acompletion = AsyncMock(
            side_effect=mock_litellm.Timeout("timed out"),
        )

        result = await delegate.call(
            "test-provider", "llama-3.3-70b-versatile",
            [{"role": "user", "content": "Hi"}],
        )

    assert result.success is False
    assert result.status_code == 408


async def test_call_generic_error():
    config = _config()
    delegate = LiteLLMDelegate(config)

    with patch("genesis.routing.litellm_delegate.litellm") as mock_litellm:
        _install_litellm_exceptions(mock_litellm)
        mock_litellm.acompletion = AsyncMock(
            side_effect=RuntimeError("something broke"),
        )

        result = await delegate.call(
            "test-provider", "llama-3.3-70b-versatile",
            [{"role": "user", "content": "Hi"}],
        )

    assert result.success is False
    assert result.status_code == 500
    assert "something broke" in result.error


async def test_call_bad_request_error():
    """litellm.BadRequestError (and its ContextWindowExceeded / ContentPolicy
    subclasses) must map to status 400 so the router classifies it BAD_REQUEST
    and fails fast without same-provider retries or a breaker trip."""
    config = _config()
    delegate = LiteLLMDelegate(config)

    with patch("genesis.routing.litellm_delegate.litellm") as mock_litellm:
        _install_litellm_exceptions(mock_litellm)
        mock_litellm.acompletion = AsyncMock(
            side_effect=mock_litellm.BadRequestError("context window exceeded"),
        )

        result = await delegate.call(
            "test-provider", "llama-3.3-70b-versatile",
            [{"role": "user", "content": "Hi"}],
        )

    assert result.success is False
    assert result.status_code == 400


async def test_call_bad_request_error_keeps_a_real_402():
    """A ``BadRequestError`` that carries HTTP 402 is reported as 402.

    litellm raises ``BadRequestError`` for a response whose body says
    ``invalid_request_error`` whatever its HTTP status, and keeps that status
    on the exception. Reporting it as 400 hid a payment error from the router's
    existing 402 path.
    """
    import json

    from genesis.routing.retry import classify_error
    from genesis.routing.types import ErrorCategory

    delegate = LiteLLMDelegate(_config())

    with patch("genesis.routing.litellm_delegate.litellm") as mock_litellm:
        _install_litellm_exceptions(mock_litellm)
        mock_litellm.acompletion = AsyncMock(
            side_effect=_real_bad_request_error(
                mock_litellm, json.dumps(_BALANCE_BODY), 402,
            ),
        )
        result = await delegate.call(
            "test-provider", "llama-3.3-70b-versatile",
            [{"role": "user", "content": "Hi"}],
        )

    assert result.success is False
    assert result.status_code == 402
    assert classify_error(result.status_code, result.error) == ErrorCategory.QUOTA_EXHAUSTED


@pytest.mark.parametrize(
    ("cls_name", "status"),
    [
        ("BadRequestError", 400),
        ("BadRequestError", 403),
        ("BadRequestError", 413),
        ("BadRequestError", 429),
        ("BadRequestError", 500),
        ("BadRequestError", None),
        ("ContextWindowExceededError", None),
        ("ContentPolicyViolationError", None),
    ],
    ids=[
        "wire-400", "wire-403", "wire-413", "wire-429", "wire-500", "no-response",
        "context-window", "content-policy",
    ],
)
async def test_call_bad_request_error_other_statuses_stay_400(cls_name, status):
    """Control: 402 is the ONLY status carried through.

    Every other ``BadRequestError`` keeps the 400 it always had, so nothing but
    a payment error changes category: a wrapped 429 or 500 does not start
    tripping breakers, and a context overflow stays a payload fault.
    """
    delegate = LiteLLMDelegate(_config())

    with patch("genesis.routing.litellm_delegate.litellm") as mock_litellm:
        _install_litellm_exceptions(mock_litellm)
        error = _real_bad_request_error(mock_litellm, "request rejected", status, cls_name)
        # Guard the fixture: the exception really carries the status under test.
        assert error.status_code == (400 if status is None else status)
        mock_litellm.acompletion = AsyncMock(side_effect=error)
        result = await delegate.call(
            "test-provider", "llama-3.3-70b-versatile",
            [{"role": "user", "content": "Hi"}],
        )

    assert result.success is False
    assert result.status_code == 400


@pytest.mark.parametrize(
    ("wire_status", "body", "expected_status", "expected_category"),
    [
        (402, _BALANCE_BODY, 402, "quota_exhausted"),
        (400, _BALANCE_BODY, 400, "quota_exhausted"),
        (400, _INVALID_REQUEST_BODY, 400, "bad_request"),
        (402, _PAYMENT_REQUIRED_BODY, 402, "quota_exhausted"),
    ],
    ids=["balance-at-402", "balance-at-400", "invalid-request-at-400", "payment-at-402"],
)
async def test_installed_litellm_balance_body_reaches_the_quota_path(
    loopback_vendor, monkeypatch, wire_status, body, expected_status, expected_category,
):
    """CONTRACT with the INSTALLED litellm, over real HTTP on loopback.

    The balance fix leans on two things litellm does, and an upgrade can change
    either: it embeds the vendor's JSON body in ``str(exception)`` (the
    classifier reads the error type from it), and it keeps the wire status on a
    ``BadRequestError`` (the delegate reads 402 from it). The real delegate and
    the real classifier are joined here, so a change in either shows up as a
    balance error that no longer reaches the quota path.
    """
    from genesis.routing.retry import classify_error

    # Keeps a first litellm import in this process off the network.
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    base_url, reply = loopback_vendor
    reply["status"], reply["body"] = wire_status, body
    delegate = LiteLLMDelegate(_config(
        provider_type="deepseek", model_id="deepseek-chat", base_url=base_url, is_free=False,
    ))

    with patch(
        "genesis.routing.litellm_delegate._resolve_api_key", return_value="local-test-only",
    ):
        result = await delegate.call(
            "test-provider", "deepseek-chat", [{"role": "user", "content": "Hi"}], timeout=10,
        )

    # Guard the fixture: the request really went to the loopback endpoint.
    assert reply["hits"] == 1
    assert result.success is False
    assert result.status_code == expected_status
    assert classify_error(result.status_code, result.error or "").value == expected_category


async def test_call_unprocessable_entity_error():
    """litellm.UnprocessableEntityError must map to status 422 (→ BAD_REQUEST)."""
    config = _config()
    delegate = LiteLLMDelegate(config)

    with patch("genesis.routing.litellm_delegate.litellm") as mock_litellm:
        _install_litellm_exceptions(mock_litellm)
        mock_litellm.acompletion = AsyncMock(
            side_effect=mock_litellm.UnprocessableEntityError("unprocessable"),
        )

        result = await delegate.call(
            "test-provider", "llama-3.3-70b-versatile",
            [{"role": "user", "content": "Hi"}],
        )

    assert result.success is False
    assert result.status_code == 422


def test_litellm_badrequest_subclasses_are_stable():
    """Regression guard against a litellm upgrade: the delegate catches
    litellm.BadRequestError to map context-overflow + content-policy errors to
    400. That relies on these being BadRequestError subclasses — assert it
    against the INSTALLED litellm so a hierarchy change fails loudly here."""
    import litellm
    assert issubclass(litellm.ContextWindowExceededError, litellm.BadRequestError)
    assert issubclass(litellm.ContentPolicyViolationError, litellm.BadRequestError)


# ── Cost extraction fallback ───────────────────────────────────────────────


async def test_call_cost_extraction_fallback():
    """Graceful-degrade path: when completion_cost raises on a paid provider that
    has NO model_profiles entry (cfg.profile is unset here), cost_usd stays 0.0
    and cost_known False. The profile-PRESENT path is covered by
    test_call_cost_profile_fallback_when_litellm_unknown."""
    config = _config(is_free=False)
    delegate = LiteLLMDelegate(config)
    mock_resp = _mock_response()

    with patch("genesis.routing.litellm_delegate.litellm") as mock_litellm:
        mock_litellm.acompletion = AsyncMock(return_value=mock_resp)
        mock_litellm.completion_cost.side_effect = Exception("unknown model")

        result = await delegate.call(
            "test-provider", "llama-3.3-70b-versatile",
            [{"role": "user", "content": "Hi"}],
        )

    assert result.success is True
    assert result.cost_usd == 0.0
    assert result.cost_known is False


async def test_call_cost_profile_fallback_when_litellm_unknown():
    """When litellm.completion_cost raises (aggregator model not in litellm's DB)
    but the provider has a model_profiles entry, cost is computed from the
    profile's cost_per_mtok and cost_known is True — closing the blind-spend gap
    (ROUTE-03 / ROUT-03). Visibility only; never gates routing or budget.
    """
    from types import SimpleNamespace

    class _FakeRegistry:
        def get(self, name):
            if name == "glm-5.1":
                return SimpleNamespace(cost_per_mtok_in=0.80, cost_per_mtok_out=2.56)
            return None

    config = RoutingConfig(
        providers={
            "glm51": ProviderConfig(
                name="glm51", provider_type="zenmux", model_id="z-ai/glm-5.1",
                is_free=False, rpm_limit=None, open_duration_s=120, profile="glm-5.1",
            ),
        },
        call_sites={},
        retry_profiles={},
    )
    delegate = LiteLLMDelegate(config, profile_registry=_FakeRegistry())
    # 1M in + 1M out → cost = 1*0.80 + 1*2.56 = 3.36 (clean arithmetic).
    mock_resp = _mock_response(prompt_tokens=1_000_000, completion_tokens=1_000_000)

    with patch("genesis.routing.litellm_delegate.litellm") as mock_litellm:
        mock_litellm.acompletion = AsyncMock(return_value=mock_resp)
        mock_litellm.completion_cost.side_effect = Exception("This model isn't mapped yet")

        result = await delegate.call(
            "glm51", "z-ai/glm-5.1", [{"role": "user", "content": "Hi"}],
        )

    assert result.success is True
    assert result.cost_known is True
    assert result.cost_usd == pytest.approx(3.36)


async def test_call_cost_profile_fallback_missing_profile_stays_unknown():
    """Paid provider whose profile is absent from the registry → graceful
    degrade: cost 0.0, cost_known False (logged, not silent)."""
    from types import SimpleNamespace  # noqa: F401

    class _EmptyRegistry:
        def get(self, name):
            return None

    config = _config(is_free=False)
    delegate = LiteLLMDelegate(config, profile_registry=_EmptyRegistry())
    mock_resp = _mock_response()

    with patch("genesis.routing.litellm_delegate.litellm") as mock_litellm:
        mock_litellm.acompletion = AsyncMock(return_value=mock_resp)
        mock_litellm.completion_cost.side_effect = Exception("unknown model")

        result = await delegate.call(
            "test-provider", "llama-3.3-70b-versatile",
            [{"role": "user", "content": "Hi"}],
        )

    assert result.success is True
    assert result.cost_usd == 0.0
    assert result.cost_known is False


# ── Paid calls never recorded as a known $0 (#6261) ──────────────────────────


class _OneProfile:
    """A profile registry holding one entry priced at 0.80 / 2.56 per MTok."""

    def get(self, name):
        if name == "paid-profile":
            return SimpleNamespace(cost_per_mtok_in=0.80, cost_per_mtok_out=2.56)
        return None


def _paid_config(profile="paid-profile"):
    return RoutingConfig(
        providers={
            "paid": ProviderConfig(
                name="paid", provider_type="openrouter", model_id="vendor/model",
                is_free=False, rpm_limit=None, open_duration_s=120, profile=profile,
            ),
        },
        call_sites={},
        retry_profiles={},
    )


async def _paid_call(*, completion_cost=0.0, reported=None, profile="paid-profile",
                     prompt_tokens=1_000_000, completion_tokens=1_000_000, content="Hello"):
    delegate = LiteLLMDelegate(_paid_config(profile), profile_registry=_OneProfile())
    resp = _mock_response(
        content=content, prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
    )
    if reported is not None:
        resp._hidden_params = {
            "additional_headers": {"llm_provider-x-litellm-response-cost": reported},
        }
    with patch("genesis.routing.litellm_delegate.litellm") as mock_litellm:
        mock_litellm.acompletion = AsyncMock(return_value=resp)
        mock_litellm.completion_cost.return_value = completion_cost
        result = await delegate.call("paid", "vendor/model", [{"role": "user", "content": "Hi"}])
        return result, mock_litellm.completion_cost


async def test_a_paid_call_litellm_prices_at_zero_falls_back_to_its_profile():
    """litellm returning 0.0 (no exception) for a paid model that used tokens is
    a missing price, not a free call: the profile prices it (1M in + 1M out at
    0.80 / 2.56 = 3.36), so the spend reaches cost_events and the budget gate."""
    result, _ = await _paid_call(completion_cost=0.0)
    assert result.cost_known is True
    assert result.cost_usd == pytest.approx(3.36)


async def test_a_zero_priced_paid_call_with_no_profile_is_marked_unknown():
    """With no profile to fall back on, the cost is unknown, not a known $0, so
    the router still writes its cost_events row and warns."""
    result, _ = await _paid_call(completion_cost=0.0, profile="missing")
    assert result.cost_usd == 0.0
    assert result.cost_known is False


def _reported_response(cost, *, byok=None, upstream=None):
    resp = _mock_response()
    resp._hidden_params = {"additional_headers": {"llm_provider-x-litellm-response-cost": cost}}
    if byok is not None:
        resp.usage.is_byok = byok
    if upstream is not None:
        resp.usage.cost_details = {"upstream_inference_cost": upstream}
    return resp


@pytest.mark.parametrize(
    ("byok", "upstream", "expected"),
    [
        (True, 0.02, 0.0201),  # bring-your-own-key: OpenRouter's fee plus the upstream bill
        (None, 0.02, 0.0001),  # not marked BYOK: the upstream figure is not added
        (False, 0.02, 0.0001),
        # BYOK with no usable upstream figure: the fee alone is not the price
        (True, "0.02", None),
        (True, -1.0, None),
        (True, None, None),
        (True, 0, None),  # an upstream bill of 0 on a BYOK call is not a usable figure
    ],
)
def test_a_byok_call_adds_the_upstream_bill(byok, upstream, expected):
    from genesis.routing.litellm_delegate import _provider_reported_cost

    reported = _provider_reported_cost(_reported_response(0.0001, byok=byok, upstream=upstream))
    if expected is None:
        assert reported is None
    else:
        assert reported == pytest.approx(expected)


async def test_a_byok_call_without_its_upstream_bill_is_priced_from_the_profile():
    """OpenRouter's fee alone is a small share of a BYOK call: without the
    upstream figure the call is priced the normal way, not at the fee."""
    delegate = LiteLLMDelegate(_paid_config(), profile_registry=_OneProfile())
    resp = _mock_response(prompt_tokens=1_000_000, completion_tokens=1_000_000)
    resp._hidden_params = {"additional_headers": {"llm_provider-x-litellm-response-cost": 0.0001}}
    resp.usage.is_byok = True
    with patch("genesis.routing.litellm_delegate.litellm") as mock_litellm:
        mock_litellm.acompletion = AsyncMock(return_value=resp)
        mock_litellm.completion_cost.return_value = 0.0
        result = await delegate.call("paid", "vendor/model", [{"role": "user", "content": "Hi"}])
    assert result.cost_known is True
    assert result.cost_usd == pytest.approx(3.36)


async def test_a_cost_warning_leaves_the_failure_log_slot_free():
    """An unpriceable call's warning has its own throttle, so the provider's next
    real failure warning is not silenced."""
    import genesis.routing.litellm_delegate as mod

    mod._last_cost_log.clear()
    mod._last_failure_log.clear()
    await _paid_call(completion_cost=0.0, profile="missing")
    assert "paid" in mod._last_cost_log
    assert "paid" not in mod._last_failure_log


def test_litellm_keeps_the_byok_upstream_bill_where_the_delegate_reads_it():
    """Contract with the installed litellm: an OpenRouter bring-your-own-key
    response keeps ``usage.is_byok`` and ``usage.cost_details`` on the parsed
    response, and the delegate sums OpenRouter's fee with the upstream bill."""
    from unittest.mock import MagicMock

    import httpx
    from litellm.llms.openrouter.chat.transformation import OpenrouterConfig
    from litellm.types.utils import ModelResponse

    from genesis.routing.litellm_delegate import _provider_reported_cost

    body = {
        "id": "x", "object": "chat.completion", "created": 1, "model": "vendor/model",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15,
                  "cost": 0.0001, "is_byok": True,
                  "cost_details": {"upstream_inference_cost": 0.0234}},
    }
    raw = httpx.Response(200, json=body, request=httpx.Request("POST", "http://localhost/x"))
    response = OpenrouterConfig().transform_response(
        model="vendor/model", raw_response=raw, model_response=ModelResponse(),
        logging_obj=MagicMock(), request_data={}, messages=[], optional_params={},
        litellm_params={}, encoding=None, api_key="k",
    )
    assert _provider_reported_cost(response) == pytest.approx(0.0235)


async def test_the_provider_reported_cost_wins():
    """OpenRouter reports what it billed on every response; that amount is
    recorded as is and litellm's price map is not consulted."""
    result, completion_cost = await _paid_call(completion_cost=0.0, reported=0.0123)
    assert result.cost_known is True
    assert result.cost_usd == pytest.approx(0.0123)
    completion_cost.assert_not_called()


@pytest.mark.parametrize("bad", ["0.5", -1.0, float("nan"), float("inf"), True])
async def test_an_unusable_reported_cost_is_ignored(bad):
    """A reported cost that is not a finite number of 0 or more is not a price:
    the normal path runs (here litellm's 0.0, so the profile)."""
    result, _ = await _paid_call(completion_cost=0.0, reported=bad)
    assert result.cost_known is True
    assert result.cost_usd == pytest.approx(3.36)


async def test_a_paid_call_with_no_tokens_records_a_known_zero():
    """No tokens used means nothing to price: litellm's 0.0 stands as known,
    even with no profile to fall back on."""
    result, _ = await _paid_call(
        completion_cost=0.0, profile="missing", prompt_tokens=0, completion_tokens=0, content="",
    )
    assert result.cost_usd == 0.0
    assert result.cost_known is True


async def test_a_reported_zero_for_a_call_with_tokens_is_not_believed():
    """A reported $0 for a paid call that used tokens is not taken as the bill
    (a bring-your-own-key route may report only the aggregator's share): the
    call is priced the normal way, here from its profile."""
    result, _ = await _paid_call(completion_cost=0.0, reported=0.0)
    assert result.cost_known is True
    assert result.cost_usd == pytest.approx(3.36)


async def test_a_reported_zero_for_a_call_with_no_tokens_stands():
    result, completion_cost = await _paid_call(
        completion_cost=0.0, reported=0.0, prompt_tokens=0, completion_tokens=0, content="",
    )
    assert (result.cost_usd, result.cost_known) == (0.0, True)
    completion_cost.assert_not_called()


async def test_a_large_reported_cost_is_recorded_as_billed():
    """A bill far above the profile estimate is still the bill: for a spend
    limit, recording too much is the safe failure, recording too little is not."""
    result, _ = await _paid_call(reported=3.36 * 50)
    assert result.cost_known is True
    assert result.cost_usd == pytest.approx(3.36 * 50)


async def test_a_negative_report_is_never_recorded():
    """Even where a reported $0 would stand (no tokens, no content), a negative
    report is not a price."""
    result, _ = await _paid_call(
        reported=-1.0, prompt_tokens=0, completion_tokens=0, content="",
    )
    assert result.cost_usd == 0.0


class _ZeroRates:
    def get(self, name):
        return SimpleNamespace(cost_per_mtok_in=0.0, cost_per_mtok_out=0.0)


async def test_a_zero_rate_profile_does_not_make_a_paid_call_free():
    """A profile with no rates is not a price: the call's cost is unknown."""
    delegate = LiteLLMDelegate(_paid_config(), profile_registry=_ZeroRates())
    with patch("genesis.routing.litellm_delegate.litellm") as mock_litellm:
        mock_litellm.acompletion = AsyncMock(return_value=_mock_response())
        mock_litellm.completion_cost.return_value = 0.0
        result = await delegate.call("paid", "vendor/model", [{"role": "user", "content": "Hi"}])
    assert result.cost_known is False


async def test_fractional_token_counts_are_priced_not_truncated():
    result, _ = await _paid_call(completion_cost=0.0, prompt_tokens=0.4, completion_tokens=0)
    assert result.cost_known is True
    assert result.cost_usd == pytest.approx(0.4 / 1_000_000 * 0.80)


async def test_a_negative_litellm_price_is_never_recorded():
    result, _ = await _paid_call(completion_cost=-1.0, prompt_tokens=0, completion_tokens=0)
    assert result.cost_usd >= 0


async def test_a_pricing_fault_never_fails_a_billed_call():
    """An unexpected error while pricing leaves the successful call successful,
    with its cost unknown, so the router does not retry and pay again."""
    delegate = LiteLLMDelegate(_paid_config(), profile_registry=_OneProfile())
    fault = patch.object(LiteLLMDelegate, "_price_paid_call", side_effect=RuntimeError("boom"))
    with patch("genesis.routing.litellm_delegate.litellm") as mock_litellm, fault:
        mock_litellm.acompletion = AsyncMock(return_value=_mock_response())
        result = await delegate.call("paid", "vendor/model", [{"role": "user", "content": "Hi"}])
    assert result.success is True
    assert result.cost_known is False


@pytest.mark.parametrize("bad", [True, "0.1", None])
async def test_a_non_number_from_litellm_is_not_a_price(bad):
    """litellm returning something that is not a number is not a price: the
    profile prices the call."""
    result, _ = await _paid_call(completion_cost=bad)
    assert result.cost_known is True
    assert result.cost_usd == pytest.approx(3.36)


async def test_an_infinite_litellm_price_falls_back_to_the_profile():
    result, _ = await _paid_call(completion_cost=float("inf"))
    assert result.cost_known is True
    assert result.cost_usd == pytest.approx(3.36)


@pytest.mark.parametrize("tokens", [-5, "lots", float("inf")])
async def test_bad_token_counts_give_an_unknown_cost_not_a_failed_call(tokens):
    """Token counts a provider got wrong neither crash a successful, billed call
    nor produce a negative cost."""
    result, _ = await _paid_call(completion_cost=0.0, prompt_tokens=tokens)
    assert result.success is True
    assert result.cost_known is False


async def test_a_paid_response_without_usage_is_not_a_known_zero():
    """No usage object means the tokens are unknown, not zero: litellm's $0 is
    not trusted and, with nothing to price from, the cost is unknown."""
    delegate = LiteLLMDelegate(_paid_config(), profile_registry=_OneProfile())
    resp = _mock_response()
    resp.usage = None
    with patch("genesis.routing.litellm_delegate.litellm") as mock_litellm:
        mock_litellm.acompletion = AsyncMock(return_value=resp)
        mock_litellm.completion_cost.return_value = 0.0
        result = await delegate.call("paid", "vendor/model", [{"role": "user", "content": "Hi"}])
    assert result.cost_known is False


@pytest.mark.parametrize(("raises", "traceback"), [(True, True), (False, False)])
async def test_the_unpriced_warning_says_why(caplog, raises, traceback):
    """With no profile, the warning names the cause, carries litellm's exception
    when there was one, and never claims a traceback when there was none."""
    import genesis.routing.litellm_delegate as mod

    mod._last_cost_log.clear()
    delegate = LiteLLMDelegate(_paid_config("missing"), profile_registry=_OneProfile())
    with patch("genesis.routing.litellm_delegate.litellm") as mock_litellm:
        mock_litellm.acompletion = AsyncMock(return_value=_mock_response())
        if raises:
            mock_litellm.completion_cost.side_effect = ValueError("not mapped")
        else:
            mock_litellm.completion_cost.return_value = 0.0
        with caplog.at_level("WARNING", logger="genesis.routing.litellm_delegate"):
            await delegate.call("paid", "vendor/model", [{"role": "user", "content": "Hi"}])
    records = [r for r in caplog.records if "No price for paid" in r.getMessage()]
    assert len(records) == 1
    assert ("litellm raised" in records[0].getMessage()) is raises
    assert (records[0].exc_info is not None and records[0].exc_info[0] is ValueError) is traceback


def test_litellm_puts_the_openrouter_bill_where_the_delegate_reads_it():
    """Contract with the installed litellm: its OpenRouter response transform
    stores the body's ``usage.cost`` under the key ``_provider_reported_cost``
    reads. A litellm upgrade that moves it fails here instead of silently
    falling back to profile prices."""
    import httpx
    from litellm.llms.openrouter.chat.transformation import OpenrouterConfig
    from litellm.types.utils import ModelResponse

    from genesis.routing.litellm_delegate import _provider_reported_cost

    body = {
        "id": "x", "object": "chat.completion", "created": 1, "model": "vendor/model",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15,
                  "cost": 0.0234},
    }
    raw = httpx.Response(200, json=body, request=httpx.Request("POST", "http://localhost/x"))
    from unittest.mock import MagicMock

    response = OpenrouterConfig().transform_response(
        model="vendor/model", raw_response=raw, model_response=ModelResponse(),
        logging_obj=MagicMock(), request_data={}, messages=[], optional_params={},
        litellm_params={}, encoding=None, api_key="k",
    )
    assert _provider_reported_cost(response) == pytest.approx(0.0234)


async def test_a_nonzero_litellm_price_is_kept():
    """When litellm prices the call, that price is used, not the profile."""
    result, _ = await _paid_call(completion_cost=0.42)
    assert result.cost_known is True
    assert result.cost_usd == pytest.approx(0.42)


# ── Provider failure logging ──────────────────────────────────────────────


async def test_auth_error_logs_warning():
    """Auth errors must produce a log entry (not be silently swallowed)."""
    import genesis.routing.litellm_delegate as mod
    mod._last_failure_log.clear()  # Reset rate limiter for test isolation

    config = _config()
    delegate = LiteLLMDelegate(config)

    with (
        patch("genesis.routing.litellm_delegate.litellm") as mock_litellm,
        patch("genesis.routing.litellm_delegate.logger") as mock_logger,
    ):
        _install_litellm_exceptions(mock_litellm)
        mock_litellm.acompletion = AsyncMock(
            side_effect=mock_litellm.AuthenticationError("bad key"),
        )

        await delegate.call(
            "test-provider", "llama-3.3-70b-versatile",
            [{"role": "user", "content": "Hi"}],
        )

    mock_logger.warning.assert_called_once()
    args = mock_logger.warning.call_args[0]
    assert "auth failed" in args[0]


async def test_rate_limit_logs_warning():
    import genesis.routing.litellm_delegate as mod
    mod._last_failure_log.clear()  # Reset rate limiter for test isolation

    config = _config()
    delegate = LiteLLMDelegate(config)

    with (
        patch("genesis.routing.litellm_delegate.litellm") as mock_litellm,
        patch("genesis.routing.litellm_delegate.logger") as mock_logger,
    ):
        _install_litellm_exceptions(mock_litellm)
        mock_litellm.acompletion = AsyncMock(
            side_effect=mock_litellm.RateLimitError("rate limited"),
        )

        await delegate.call(
            "test-provider", "llama-3.3-70b-versatile",
            [{"role": "user", "content": "Hi"}],
        )

    mock_logger.warning.assert_called_once()
    args = mock_logger.warning.call_args[0]
    assert "rate-limited" in args[0]


def test_should_log_failure_first_call_regardless_of_monotonic_value():
    """Regression: first _should_log_failure call must log even when
    time.monotonic() returns a small value (e.g., fresh CI runner with
    system uptime < _FAILURE_LOG_INTERVAL_S).

    Previously `_last_failure_log.get(provider, 0.0)` meant the check
    `now - 0.0 >= 300` was False on fresh systems, silently suppressing
    the first failure log. Fixed by using None as the "never seen" sentinel
    (commit cf71db2). This test proves the invariant independently of host
    uptime.
    """
    import genesis.routing.litellm_delegate as mod

    mod._last_failure_log.clear()

    with patch("genesis.routing.litellm_delegate.time.monotonic", return_value=10.0):
        # now=10.0, no entry for "fresh-provider" → last is None → must log
        assert mod._should_log_failure("fresh-provider") is True
        # Second call at same "time" — now entry exists, interval not elapsed → suppress
        assert mod._should_log_failure("fresh-provider") is False

    # After the interval elapses, should log again
    with patch(
        "genesis.routing.litellm_delegate.time.monotonic",
        return_value=10.0 + mod._FAILURE_LOG_INTERVAL_S + 1.0,
    ):
        assert mod._should_log_failure("fresh-provider") is True


async def test_failure_logging_rate_limited():
    """Second failure within 5 minutes should NOT log."""
    import genesis.routing.litellm_delegate as mod
    mod._last_failure_log.clear()

    config = _config()
    delegate = LiteLLMDelegate(config)

    with (
        patch("genesis.routing.litellm_delegate.litellm") as mock_litellm,
        patch("genesis.routing.litellm_delegate.logger") as mock_logger,
    ):
        _install_litellm_exceptions(mock_litellm)
        mock_litellm.acompletion = AsyncMock(
            side_effect=mock_litellm.AuthenticationError("bad key"),
        )

        # First call — should log
        await delegate.call("test-provider", "m", [{"role": "user", "content": "a"}])
        assert mock_logger.warning.call_count == 1

        # Second call — should be suppressed
        await delegate.call("test-provider", "m", [{"role": "user", "content": "b"}])
        assert mock_logger.warning.call_count == 1  # Still 1, not 2


# ── Per-provider params (extra litellm kwargs) ─────────────────────────────


def _config_with_params(params) -> RoutingConfig:
    """Single-provider config carrying a per-provider ``params`` block."""
    return RoutingConfig(
        providers={
            "test-provider": ProviderConfig(
                name="test-provider",
                provider_type="groq",
                model_id="openai/gpt-oss-20b",
                is_free=True,
                rpm_limit=30,
                open_duration_s=120,
                params=params,
            ),
        },
        call_sites={},
        retry_profiles={},
    )


async def test_call_applies_provider_params_extra_body():
    """A provider config with params={"extra_body": {...}} must pass that
    extra_body through to litellm.acompletion (Groq gpt-oss reasoning
    controls — keeps the reasoning field out of `content`)."""
    config = _config_with_params({"extra_body": {"include_reasoning": False}})
    delegate = LiteLLMDelegate(config)
    mock_resp = _mock_response()

    with patch("genesis.routing.litellm_delegate.litellm") as mock_litellm:
        mock_litellm.acompletion = AsyncMock(return_value=mock_resp)
        mock_litellm.completion_cost.return_value = 0.0

        await delegate.call(
            "test-provider", "openai/gpt-oss-20b",
            [{"role": "user", "content": "Hi"}],
        )

        call_kwargs = mock_litellm.acompletion.call_args.kwargs
        assert call_kwargs["extra_body"] == {"include_reasoning": False}


async def test_call_provider_params_extra_body_deep_merges_caller_wins():
    """When BOTH the provider config and the caller supply extra_body, the two
    bodies deep-merge (union of keys) rather than one clobbering the other, and
    on a key collision the explicit caller value wins (provider params are
    defaults)."""
    config = _config_with_params(
        {"extra_body": {"include_reasoning": False, "reasoning_effort": "low"}},
    )
    delegate = LiteLLMDelegate(config)
    mock_resp = _mock_response()

    with patch("genesis.routing.litellm_delegate.litellm") as mock_litellm:
        mock_litellm.acompletion = AsyncMock(return_value=mock_resp)
        mock_litellm.completion_cost.return_value = 0.0

        await delegate.call(
            "test-provider", "openai/gpt-oss-20b",
            [{"role": "user", "content": "Hi"}],
            # Caller overrides reasoning_effort and adds a new key.
            extra_body={"reasoning_effort": "high", "caller_key": 1},
        )

        body = mock_litellm.acompletion.call_args.kwargs["extra_body"]
        # Provider-only key preserved (deep merge, no clobber)
        assert body["include_reasoning"] is False
        # Caller wins on the collided key
        assert body["reasoning_effort"] == "high"
        # Caller-only key carried through
        assert body["caller_key"] == 1


async def test_call_no_params_passes_no_extra_body():
    """A provider WITHOUT a params block must not inject an extra_body kwarg."""
    config = _config()  # no params
    delegate = LiteLLMDelegate(config)
    mock_resp = _mock_response()

    with patch("genesis.routing.litellm_delegate.litellm") as mock_litellm:
        mock_litellm.acompletion = AsyncMock(return_value=mock_resp)
        mock_litellm.completion_cost.return_value = 0.0

        await delegate.call(
            "test-provider", "llama-3.3-70b-versatile",
            [{"role": "user", "content": "Hi"}],
        )

        assert "extra_body" not in mock_litellm.acompletion.call_args.kwargs


async def test_a_statusless_exception_is_marked_as_never_reaching_the_provider():
    """DNS, socket and TLS failures carry no HTTP status, and this delegate
    reports them as a SYNTHESIZED 500 — indistinguishable by status alone
    from a server error the provider really returned.

    Anything that spends a provider's allowance has to tell those apart, so
    the distinction lives on the result rather than being inferred downstream.
    Driven through the REAL delegate: asserting it on a hand-built CallResult
    would test the fixture, and the mutation that deletes this flag from the
    delegate would survive. (Codex P2, PR #1624.)
    """
    config = _config(is_free=True)
    delegate = LiteLLMDelegate(config)

    with patch("genesis.routing.litellm_delegate.litellm") as mock_litellm:
        _install_litellm_exceptions(mock_litellm)
        mock_litellm.acompletion = AsyncMock(
            side_effect=OSError("[Errno -2] Name or service not known"),
        )
        result = await delegate.call(
            "test-provider",
            "llama-3.3-70b-versatile",
            [{"role": "user", "content": "Hello"}],
        )

    assert result.success is False
    assert result.status_code == 500, "the synthesized status is unchanged"
    assert result.reached_provider is False, (
        "a transport failure was reported as having reached the provider, so a "
        "budget ledger would spend the vendor's allowance on a request it never saw"
    )


async def test_an_exception_carrying_a_real_status_still_counts_as_reached():
    """CONTROL, and it is what keeps the flag honest: a provider that really
    answered 503 DID receive the request. A delegate that marked everything
    unreached would pass the test above and make the flag useless.
    """
    config = _config(is_free=True)
    delegate = LiteLLMDelegate(config)
    boom = RuntimeError("upstream is unwell")
    boom.status_code = 503

    with patch("genesis.routing.litellm_delegate.litellm") as mock_litellm:
        _install_litellm_exceptions(mock_litellm)
        mock_litellm.acompletion = AsyncMock(side_effect=boom)
        result = await delegate.call(
            "test-provider",
            "llama-3.3-70b-versatile",
            [{"role": "user", "content": "Hello"}],
        )

    assert result.success is False
    assert result.status_code == 503
    assert result.reached_provider is True, (
        "a real server error was marked unreached, which would stop the ledger "
        "counting requests the provider actually served"
    )


async def test_a_real_litellm_connection_error_is_marked_as_never_reached():
    """THE production transport path, and the one the first fix missed.

    litellm does not let a socket error through as a socket error: it
    normalizes every DNS/TLS/refused-connection failure into
    `APIConnectionError`, whose constructor HARDCODES `status_code = 500`
    (MEASURED, litellm 1.78.7). So on the real path the exception always
    carries a status, and any test keyed on the status being ABSENT is
    testing a branch production never takes -- which is precisely how the
    previous version of this fix passed its tests and failed in production.

    Raised here as the real class, constructed the way litellm constructs it.
    """
    config = _config(is_free=True)
    delegate = LiteLLMDelegate(config)

    with patch("genesis.routing.litellm_delegate.litellm") as mock_litellm:
        _install_litellm_exceptions(mock_litellm)
        boom = _real_api_connection_error(
            mock_litellm, "[Errno -2] Name or service not known"
        )
        mock_litellm.acompletion = AsyncMock(side_effect=boom)
        result = await delegate.call(
            "test-provider",
            "llama-3.3-70b-versatile",
            [{"role": "user", "content": "Hello"}],
        )

    assert result.success is False
    assert result.status_code == 500, (
        "the router classifies on this status; it must keep its 500"
    )
    assert getattr(boom, "status_code", None) == 500, (
        "REGRESSION CANARY: litellm no longer synthesizes 500 on "
        "APIConnectionError. That is the premise this handler exists for -- "
        "re-read the delegate's transport branch before changing this"
    )
    assert result.reached_provider is False, (
        "a real litellm transport failure was reported as having reached the "
        "provider, so the daily ledger spends the vendor's allowance on a "
        "request it never saw -- the exact defect this PR closes"
    )


async def test_a_timeout_is_not_swallowed_by_the_transport_handler():
    """CONTROL on handler ORDER. `litellm.Timeout` is not a subclass of
    `APIConnectionError`, so the new clause must not capture it: a timeout
    keeps its own 408, which `_NOT_USAGE_STATUSES` already excludes.
    """
    config = _config(is_free=True)
    delegate = LiteLLMDelegate(config)

    with patch("genesis.routing.litellm_delegate.litellm") as mock_litellm:
        _install_litellm_exceptions(mock_litellm)
        # The REAL APIConnectionError is installed so the new clause is the
        # real one; Timeout stays the stand-in this file already raises. That
        # is the pairing under test: does the real transport clause capture a
        # timeout it must not?
        _real_api_connection_error(mock_litellm, "unused")
        mock_litellm.acompletion = AsyncMock(
            side_effect=mock_litellm.Timeout("took too long")
        )
        result = await delegate.call(
            "test-provider", "llama-3.3-70b-versatile",
            [{"role": "user", "content": "Hello"}],
        )

    assert result.status_code == 408, (
        "the transport handler swallowed a timeout and relabelled it 500"
    )
