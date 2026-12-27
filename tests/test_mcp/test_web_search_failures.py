"""Exercise web_search through the real response parsers and the adapter boundary."""

import asyncio
import json
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from genesis.mcp.health import web_tools
from genesis.providers.types import ProviderResult
from genesis.research.types import SearchResult
from genesis.web.search import WebSearcher


@pytest.fixture
async def transport(monkeypatch):
    monkeypatch.delenv("API_KEY_TINYFISH", raising=False)
    monkeypatch.setenv("API_KEY_BRAVE", "test-key")
    handler = AsyncMock()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with patch("genesis.web.search.httpx.AsyncClient", return_value=client):
            searcher = WebSearcher(
                searxng_url="https://searxng.test", brave_url="https://brave.test"
            )
        monkeypatch.setattr(web_tools, "_searcher", searcher)
        yield handler


@pytest.mark.parametrize(
    "body",
    [
        None,
        [],
        {"results": None},
        {"results": [None]},
        {"results": [{"score": None}]},
        {"results": [{"score": 10**400}]},
    ],
)
async def test_malformed_searxng_falls_through_to_brave(transport, body):
    transport.side_effect = [
        httpx.Response(200, content=json.dumps(body)),
        httpx.Response(200, json={"web": {"results": [{"title": "Found"}]}}),
    ]
    out = await web_tools._impl_web_search("weather")

    assert [call.args[0].url.host for call in transport.await_args_list] == [
        "searxng.test",
        "brave.test",
    ]
    assert out["backend_used"] == "brave"
    assert out["fallback_used"] is True
    assert out["results"][0]["title"] == "Found"
    assert out["error"] is None


@pytest.mark.parametrize(
    ("backend", "body"),
    [
        ("searxng", {"results": [["bad row"]]}),
        ("brave", {"web": None}),
        ("brave", {"web": []}),
        ("brave", {"web": {"results": [None]}}),
    ],
)
async def test_malformed_explicit_search_stays_exclusive(transport, backend, body):
    transport.return_value = httpx.Response(200, json=body)
    out = await web_tools._impl_web_search("weather", backend=backend)

    transport.assert_awaited_once()
    assert transport.await_args.args[0].url.host == f"{backend}.test"
    assert out["backend_used"] is None
    assert out["results"] == []
    assert f"{backend}:" in out["error"]
    assert "weather" not in out["error"]


async def test_cancellation_does_not_start_a_fallback(transport):
    transport.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await web_tools._impl_web_search("weather")
    transport.assert_awaited_once()


async def test_both_parsers_fail_without_echoing_response_details(transport, caplog):
    transport.side_effect = [
        httpx.Response(200, json={"results": [{"score": "bad score from provider"}]}),
        httpx.Response(200, json={"web": {"results": None}}),
    ]
    out = await web_tools._impl_web_search("weather")

    assert out["backend_used"] is None
    assert "searxng: ValueError" in out["error"]
    assert "brave: TypeError" in out["error"]
    assert "weather" not in out["error"]
    assert "bad score" not in out["error"]
    failures = [r.exc_info for r in caplog.records if r.name == "genesis.web.search" and r.exc_info]
    assert [info[0] for info in failures if info[2]] == [ValueError, TypeError]


@pytest.fixture(
    params=[
        ("tavily", "genesis.providers.tavily_adapter.TavilyAdapter.invoke"),
        ("exa", "genesis.providers.exa_adapter.ExaAdapter.invoke"),
        ("perplexity", "genesis.research.perplexity.PerplexityAdapter.invoke"),
    ],
)
def adapter(request, monkeypatch):
    backend, target = request.param
    monkeypatch.setenv(f"API_KEY_{backend.upper()}", "test-key")
    with patch(target) as invoke:
        yield backend, invoke


async def test_raised_adapter_failure_only_reports_the_type(adapter):
    backend, invoke = adapter
    invoke.side_effect = RuntimeError("https://provider.test/?q=weather: bad response")
    out = await web_tools._impl_web_search("weather", backend=backend)

    invoke.assert_awaited_once()
    assert out["backend_used"] is None
    assert out["backend_tried"] == backend
    assert out["error"] == f"{backend.title()} unavailable: RuntimeError"


async def test_malformed_adapter_success_logs_a_traceback(adapter, caplog):
    class BrokenResult:
        def __repr__(self):
            raise AttributeError("missing snippet")

    backend, invoke = adapter
    # Perplexity stringifies a list of results rather than reading a results key.
    data = {
        "tavily": {"results": None},
        "exa": {"results": [{"text": None}]},
        "perplexity": [BrokenResult()],
    }[backend]
    invoke.return_value = ProviderResult(success=True, data=data)
    out = await web_tools._impl_web_search("weather", backend=backend)

    invoke.assert_awaited_once()
    assert out["backend_used"] is None
    assert out["backend_tried"] == backend
    error_type = AttributeError if backend == "perplexity" else TypeError
    assert out["error"] == f"{backend.title()} unavailable: {error_type.__name__}"
    (warning,) = [r for r in caplog.records if r.name == web_tools.__name__ and r.exc_info]
    assert backend in warning.getMessage().lower()
    assert warning.exc_info[0] is error_type
    assert warning.exc_info[2] is not None


async def test_adapter_cancellation_propagates(adapter):
    backend, invoke = adapter
    invoke.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await web_tools._impl_web_search("weather", backend=backend)


async def test_successful_adapter_still_returns_results(adapter):
    backend, invoke = adapter
    data = (
        [SearchResult(title="Found", url="https://example.test", snippet="Sunny", source=backend)]
        if backend == "perplexity"
        else {"results": [{"title": "Found", "content": "Sunny", "text": "Sunny"}]}
    )
    invoke.return_value = ProviderResult(success=True, data=data)
    out = await web_tools._impl_web_search("weather", backend=backend)

    assert out["backend_used"] == backend
    assert out["error"] is None
    if backend == "perplexity":
        assert "Sunny" in out["answer"]
    else:
        assert out["results"][0]["snippet"] == "Sunny"
