"""ToolProvider adapter for Crawl4AI, the local browser (Playwright) crawler.

The browser backend is not available in this version: the adapter reports
itself unavailable and refuses every crawl without starting a browser or
touching the network. It stays registered so the provider list shows it.
"""

from __future__ import annotations

import time

from genesis.providers.types import (
    CostTier,
    ProviderCapability,
    ProviderCategory,
    ProviderResult,
    ProviderStatus,
)

NOT_AVAILABLE = "the browser backend (crawl4ai) is not available in this version"


class Crawl4AIAdapter:
    """Crawl4AI: local JS-rendered web crawling to Markdown (not available in this version)."""

    name = "crawl4ai"
    capability = ProviderCapability(
        content_types=("web_page", "markdown"),
        categories=(ProviderCategory.WEB,),
        cost_tier=CostTier.FREE,
        description="Crawl4AI: local Playwright-based crawl to Markdown (not available in this version)",
    )

    async def check_health(self) -> ProviderStatus:
        return ProviderStatus.UNAVAILABLE

    async def invoke(self, request: dict) -> ProviderResult:
        """Refuse the crawl, in the failure shape every other error uses."""
        start = time.monotonic()
        return ProviderResult(
            success=False,
            error=NOT_AVAILABLE,
            latency_ms=round((time.monotonic() - start) * 1000, 2),
            provider_name=self.name,
        )
