"""Tests for Crawl4AIAdapter: the browser backend is not available in this version."""

from __future__ import annotations

import sys
from unittest.mock import MagicMock, patch

import pytest

from genesis.providers.crawl4ai_adapter import Crawl4AIAdapter
from genesis.providers.protocol import ToolProvider
from genesis.providers.types import (
    CostTier,
    ProviderCategory,
    ProviderResult,
    ProviderStatus,
)


@pytest.fixture
def adapter():
    return Crawl4AIAdapter()


class TestProtocol:
    def test_implements_tool_provider(self, adapter):
        assert isinstance(adapter, ToolProvider)

    def test_name(self, adapter):
        assert adapter.name == "crawl4ai"

    def test_capability_categories(self, adapter):
        assert ProviderCategory.WEB in adapter.capability.categories

    def test_capability_content_types(self, adapter):
        assert "web_page" in adapter.capability.content_types
        assert "markdown" in adapter.capability.content_types

    def test_capability_cost_tier(self, adapter):
        assert adapter.capability.cost_tier == CostTier.FREE


class TestNotAvailable:
    @pytest.mark.asyncio
    async def test_health_reports_unavailable_even_when_installed(self, adapter):
        with patch.dict(sys.modules, {"crawl4ai": MagicMock()}):
            status = await adapter.check_health()
        assert status == ProviderStatus.UNAVAILABLE

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "request_",
        [
            {"url": "https://example.com/"},
            {"url": "http://127.0.0.1:5000/"},
            {"url": "file:///etc/passwd"},
            {},
        ],
    )
    async def test_every_crawl_is_refused_without_a_browser_or_a_lookup(
        self, adapter, request_, monkeypatch
    ):
        from genesis.web import egress

        lookups: list[str] = []

        async def resolve(host, port):
            lookups.append(host)
            return []

        monkeypatch.setattr(egress, "_resolve", resolve)
        fake = MagicMock()
        with patch.dict(sys.modules, {"crawl4ai": fake}):
            result = await adapter.invoke(request_)
        assert isinstance(result, ProviderResult)
        assert result.success is False
        assert result.error == "the browser backend (crawl4ai) is not available in this version"
        assert result.data is None
        assert result.provider_name == "crawl4ai"
        assert result.latency_ms >= 0
        fake.AsyncWebCrawler.assert_not_called()
        assert lookups == []
