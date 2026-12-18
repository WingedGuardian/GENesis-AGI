"""Tests for issue #3923: long challenge pages and offset paging."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from genesis.mcp.health.web_tools import (
    _impl_web_fetch,
    _is_challenge_response,
)
from genesis.web.types import FetchResult

# A 200-status challenge page longer than 500 characters. "Just a moment"
# carries a second signal (checking your browser / cf-ray), as a real
# interstitial does; a long page merely quoting the phrase has none (below).
LONG_CHALLENGE = (
    "Just a moment... Checking your browser before you access this site. "
    "Cloudflare Ray ID: 12345. " + "x" * 600
)
# A legitimate long page that merely mentions "captcha".
LONG_CAPTCHA_PAGE = "This page discusses a captcha in passing. " + "y" * 600
# A legitimate long page that merely quotes an interstitial phrase.
LONG_QUOTED_JUST_A_MOMENT = (
    "This essay quotes the interstitial title 'Just a moment...' and "
    "explains at length why automated readers meet it. " + "y" * 600
)
LONG_QUOTED_ATTENTION_REQUIRED = (
    "Attention required! cried the error page this long essay keeps "
    "quoting while it explains bot walls to its readers. " + "y" * 600
)


class TestIsChallengeResponse:
    def test_long_200_body_with_strong_marker_is_challenge(self):
        assert _is_challenge_response(LONG_CHALLENGE, 200) is True

    def test_long_200_body_mentioning_weak_word_is_not_challenge(self):
        assert _is_challenge_response(LONG_CAPTCHA_PAGE, 200) is False

    def test_long_200_body_merely_quoting_just_a_moment_is_not_challenge(self):
        assert _is_challenge_response(LONG_QUOTED_JUST_A_MOMENT, 200) is False

    def test_long_200_body_merely_quoting_attention_required_is_not_challenge(self):
        assert _is_challenge_response(LONG_QUOTED_ATTENTION_REQUIRED, 200) is False

    def test_short_just_a_moment_is_challenge(self):
        assert _is_challenge_response("Just a moment...", 200) is True

    def test_long_200_body_with_attention_and_second_signal_is_challenge(self):
        body = "Attention required. Checking your browser. Ray ID: 9. " + "x" * 600
        assert _is_challenge_response(body, 200) is True

    def test_long_raw_html_just_a_moment_is_challenge(self):
        body = (
            "<html><head><title>Just a moment</title></head><body>"
            + "<div><span>x</span></div>" * 80
            + "</body></html>"
        )
        assert len(body) > 500
        assert _is_challenge_response(body, 200) is True

    def test_long_cf_chl_alone_is_challenge(self):
        assert _is_challenge_response("cf-chl token " + "x" * 600, 200) is True

    def test_short_body_with_weak_marker_is_challenge(self):
        assert _is_challenge_response("please solve the captcha", 200) is True

    def test_long_plain_body_is_not_challenge(self):
        assert _is_challenge_response("z" * 600, 200) is False

    def test_status_codes_still_catch(self):
        assert _is_challenge_response("", 403) is True
        assert _is_challenge_response("", 429) is True
        assert _is_challenge_response("", 503) is True


def _fetch_result(text: str, status_code: int = 200) -> FetchResult:
    return FetchResult(
        url="https://example.com",
        text=text,
        title="",
        status_code=status_code,
        client="scrapling",
    )


class TestLongChallengePage:
    @pytest.mark.asyncio
    async def test_200_challenge_over_500_chars_escalates(self):
        """A TinyFish block result (200 status, long challenge text) must not
        short-circuit the auto chain; the WebFetcher result is returned."""
        # Mirrors the real TinyFish adapter: a block carries soft_block.
        block_result = {
            "url": "https://example.com",
            "title": "",
            "content": LONG_CHALLENGE,
            "backend_used": "tinyfish",
            "status_code": 200,
            "truncated": False,
            "total_chars": len(LONG_CHALLENGE),
            "error": None,
            "latency_ms": 1.0,
            "soft_block": True,
        }
        with (
            patch("genesis.mcp.health.web_tools._try_tinyfish_fetch") as tf,
            patch("genesis.mcp.health.web_tools._get_fetcher") as gf,
        ):
            tf.return_value = block_result
            gf.return_value.fetch = AsyncMock(return_value=_fetch_result("real content"))
            result = await _impl_web_fetch("https://example.com", "auto", 50000)
        assert result["backend_used"] == "scrapling"
        assert result["content"] == "real content"
        assert result.get("soft_block") is None

    @pytest.mark.asyncio
    async def test_tinyfish_block_then_scrapling_error_escalates_to_ladder(self):
        """A TinyFish block escalates to Scrapling; if that rung errors out
        with nothing usable, the auto chain keeps walking to Ladder instead
        of returning the empty error as the final answer."""
        block_result = {
            "url": "https://example.com",
            "title": "",
            "content": LONG_CHALLENGE,
            "backend_used": "tinyfish",
            "status_code": 200,
            "truncated": False,
            "total_chars": len(LONG_CHALLENGE),
            "error": None,
            "latency_ms": 1.0,
            "soft_block": True,
        }
        ladder_result = {
            "url": "https://example.com",
            "title": "",
            "content": "ladder content",
            "backend_used": "ladder",
            "status_code": 200,
            "truncated": False,
            "total_chars": len("ladder content"),
            "error": None,
            "latency_ms": 1.0,
        }
        errored = FetchResult(
            url="https://example.com",
            text="",
            title="",
            status_code=0,
            error="connection failed",
            client="scrapling",
        )
        with (
            patch("genesis.mcp.health.web_tools._try_tinyfish_fetch") as tf,
            patch("genesis.mcp.health.web_tools._get_fetcher") as gf,
            patch("genesis.mcp.health.web_tools._try_ladder_fetch") as lf,
        ):
            tf.return_value = block_result
            gf.return_value.fetch = AsyncMock(return_value=errored)
            lf.return_value = ladder_result
            result = await _impl_web_fetch("https://example.com", "auto", 50000)
        assert result["backend_used"] == "ladder"
        assert result["content"] == "ladder content"
        assert result.get("soft_block") is None

    @pytest.mark.asyncio
    async def test_firecrawl_challenge_past_the_window_still_blocks(self, monkeypatch):
        """Firecrawl classifies its FULL markdown (like TinyFish), so a
        challenge marker past the caller's offset window still soft-blocks
        instead of being returned as clean windowed text."""
        monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-test")
        markdown = "x" * 600 + " cf-chl token"

        async def fake_scrape(url):
            return {
                "markdown": markdown,
                "metadata": {"title": "T", "sourceURL": url, "statusCode": 200},
            }

        import genesis.providers.firecrawl_client as fc

        monkeypatch.setattr(fc, "scrape", fake_scrape)
        result = await _impl_web_fetch(
            "https://example.com", "firecrawl", max_chars=100,
        )
        assert result["soft_block"] is True
        assert "anti-bot" in (result.get("error") or "")
        assert result["content"] == "x" * 100
        assert result["total_chars"] == len(markdown)

    @pytest.mark.asyncio
    async def test_all_rungs_block_returns_soft_block(self):
        block_result = {
            "url": "https://example.com",
            "title": "",
            "content": LONG_CHALLENGE,
            "backend_used": "tinyfish",
            "status_code": 200,
            "truncated": False,
            "total_chars": len(LONG_CHALLENGE),
            "error": None,
            "latency_ms": 1.0,
            "soft_block": True,
        }
        with (
            patch("genesis.mcp.health.web_tools._try_tinyfish_fetch") as tf,
            patch("genesis.mcp.health.web_tools._get_fetcher") as gf,
            patch("genesis.mcp.health.web_tools._try_ladder_fetch") as lf,
            patch("genesis.mcp.health.web_tools._try_crawl4ai") as cf,
        ):
            tf.return_value = block_result
            gf.return_value.fetch = AsyncMock(return_value=_fetch_result(LONG_CHALLENGE))
            lf.return_value = block_result
            cf.return_value = block_result
            result = await _impl_web_fetch("https://example.com", "auto", 50000)
        assert result["soft_block"] is True
        assert "anti-bot" in (result.get("error") or "")

    @pytest.mark.asyncio
    async def test_long_page_mentioning_captcha_does_not_escalate(self):
        plain_result = {
            "url": "https://example.com",
            "title": "",
            "content": LONG_CAPTCHA_PAGE,
            "backend_used": "tinyfish",
            "status_code": 200,
            "truncated": False,
            "total_chars": len(LONG_CAPTCHA_PAGE),
            "error": None,
            "latency_ms": 1.0,
        }
        with patch("genesis.mcp.health.web_tools._try_tinyfish_fetch") as tf:
            tf.return_value = plain_result
            result = await _impl_web_fetch("https://example.com", "auto", 50000)
        assert result["backend_used"] == "tinyfish"
        assert result["content"] == LONG_CAPTCHA_PAGE
        assert result.get("soft_block") is None

    @pytest.mark.asyncio
    async def test_long_page_quoting_just_a_moment_does_not_escalate(self):
        plain_result = {
            "url": "https://example.com",
            "title": "",
            "content": LONG_QUOTED_JUST_A_MOMENT,
            "backend_used": "tinyfish",
            "status_code": 200,
            "truncated": False,
            "total_chars": len(LONG_QUOTED_JUST_A_MOMENT),
            "error": None,
            "latency_ms": 1.0,
        }
        with patch("genesis.mcp.health.web_tools._try_tinyfish_fetch") as tf:
            tf.return_value = plain_result
            result = await _impl_web_fetch("https://example.com", "auto", 50000)
        assert result["backend_used"] == "tinyfish"
        assert result["content"] == LONG_QUOTED_JUST_A_MOMENT
        assert result.get("soft_block") is None


class TestOffsetPaging:
    @pytest.mark.asyncio
    async def test_truncated_fetch_reports_total_chars(self, monkeypatch):
        monkeypatch.setenv("API_KEY_TINYFISH", "k")

        async def fake_fetch(urls):
            return {"results": [{
                "url": "https://example.com", "title": "T",
                "text": "z" * 1000, "latency_ms": 1,
            }]}

        import genesis.providers.tinyfish_client as tc
        monkeypatch.setattr(tc, "fetch", fake_fetch)

        result = await _impl_web_fetch("https://example.com", "tinyfish", max_chars=100)
        assert result["total_chars"] == 1000
        assert result["truncated"] is True
        assert result["content"] == "z" * 100
        assert result["status_code"] == 200

    @pytest.mark.asyncio
    async def test_offset_returns_remainder(self, monkeypatch):
        monkeypatch.setenv("API_KEY_TINYFISH", "k")

        async def fake_fetch(urls):
            return {"results": [{
                "url": "https://example.com", "title": "T",
                "text": "z" * 1000, "latency_ms": 1,
            }]}

        import genesis.providers.tinyfish_client as tc
        monkeypatch.setattr(tc, "fetch", fake_fetch)

        result = await _impl_web_fetch(
            "https://example.com", "tinyfish", max_chars=100, offset=100,
        )
        assert result["total_chars"] == 1000
        assert result["content"] == "z" * 100
        assert result["truncated"] is True

    @pytest.mark.asyncio
    async def test_offset_beyond_total_returns_empty(self, monkeypatch):
        monkeypatch.setenv("API_KEY_TINYFISH", "k")

        async def fake_fetch(urls):
            return {"results": [{
                "url": "https://example.com", "title": "T",
                "text": "z" * 50, "latency_ms": 1,
            }]}

        import genesis.providers.tinyfish_client as tc
        monkeypatch.setattr(tc, "fetch", fake_fetch)

        result = await _impl_web_fetch(
            "https://example.com", "tinyfish", max_chars=10, offset=500,
        )
        assert result["total_chars"] == 50
        assert result["content"] == ""
        assert result["truncated"] is False


class TestBatchPaging:
    @pytest.mark.asyncio
    async def test_batch_reports_total_chars_and_offset(self, monkeypatch):
        monkeypatch.setenv("API_KEY_TINYFISH", "k")

        async def fake_fetch(urls):
            return {"results": [{
                "url": "https://a.com", "title": "T",
                "text": "z" * 300,
            }], "errors": []}

        import genesis.providers.tinyfish_client as tc
        monkeypatch.setattr(tc, "fetch", fake_fetch)

        from genesis.mcp.health.web_tools import _impl_web_fetch_multi

        out = await _impl_web_fetch_multi(["https://a.com"], max_chars=100)
        item = out["results"][0]
        assert item["total_chars"] == 300
        assert item["truncated"] is True
        assert item["text"] == "z" * 100

        out2 = await _impl_web_fetch_multi(
            ["https://a.com"], max_chars=100, offset=100,
        )
        item2 = out2["results"][0]
        assert item2["total_chars"] == 300
        assert item2["text"] == "z" * 100


class TestCodexReviewRegressions:
    def test_unterminated_tag_openers_stay_linear(self):
        import time

        from genesis.mcp.health.web_tools import _markup_ratio

        payload = "Just a moment " + "<" * 80_000
        start = time.monotonic()
        assert _markup_ratio(payload) == 0.0
        assert _is_challenge_response(payload, 200) is False
        assert time.monotonic() - start < 1.0

    @pytest.mark.asyncio
    async def test_short_window_on_long_captcha_article_stays_clean_tinyfish(self, monkeypatch):
        monkeypatch.setenv("API_KEY_TINYFISH", "k")

        async def fake_fetch(urls):
            return {
                "results": [
                    {
                        "url": "https://example.com",
                        "title": "Article",
                        "text": LONG_CAPTCHA_PAGE,
                        "latency_ms": 1,
                    }
                ]
            }

        import genesis.providers.tinyfish_client as tc

        monkeypatch.setattr(tc, "fetch", fake_fetch)

        explicit = await _impl_web_fetch("https://example.com", "tinyfish", max_chars=100)
        assert explicit["error"] is None
        assert explicit.get("soft_block") is None
        assert explicit["content"] == LONG_CAPTCHA_PAGE[:100]
        assert explicit["total_chars"] == len(LONG_CAPTCHA_PAGE)
        assert explicit["truncated"] is True

        auto = await _impl_web_fetch("https://example.com", "auto", max_chars=100)
        assert auto["backend_used"] == "tinyfish"
        assert auto["error"] is None
        assert auto.get("soft_block") is None
        assert auto["content"] == LONG_CAPTCHA_PAGE[:100]

    @pytest.mark.asyncio
    async def test_short_window_on_long_captcha_article_stays_clean_firecrawl(self, monkeypatch):
        monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-test")

        async def fake_scrape(url):
            return {
                "markdown": LONG_CAPTCHA_PAGE,
                "metadata": {"title": "Article", "sourceURL": url, "statusCode": 200},
            }

        import genesis.providers.firecrawl_client as fc

        monkeypatch.setattr(fc, "scrape", fake_scrape)

        result = await _impl_web_fetch("https://example.com", "firecrawl", max_chars=100)
        assert result["error"] is None
        assert result.get("soft_block") is None
        assert result["content"] == LONG_CAPTCHA_PAGE[:100]
        assert result["total_chars"] == len(LONG_CAPTCHA_PAGE)

    @pytest.mark.asyncio
    async def test_webfetcher_wrapped_text_windows_unwrapped_page_and_restores_boundary(self):
        from genesis.mcp.health.web_tools import _unwrap_web_fetch_boundary
        from genesis.security import ContentSanitizer, ContentSource

        sanitizer = ContentSanitizer()
        page = "".join(f"{i % 10}" for i in range(1000))

        async def fake_fetch(url, max_chars=50000, client=None):
            sliced = page[:max_chars]
            return FetchResult(
                url=url,
                text=sanitizer.wrap_content(sliced, ContentSource.WEB_FETCH),
                title="Page",
                status_code=200,
                truncated=len(page) > max_chars,
                client=client or "scrapling",
                total_chars=len(page),
            )

        with patch("genesis.mcp.health.web_tools._get_fetcher") as gf:
            gf.return_value.fetch = AsyncMock(side_effect=fake_fetch)

            full = await _impl_web_fetch("https://example.com", "scrapling", max_chars=1000)
            inner_full, wrapped_full = _unwrap_web_fetch_boundary(full["content"])
            assert wrapped_full is True
            assert inner_full == page
            assert full["truncated"] is False
            assert full["total_chars"] == 1000

            head = await _impl_web_fetch("https://example.com", "scrapling", max_chars=100)
            inner_head, wrapped_head = _unwrap_web_fetch_boundary(head["content"])
            assert wrapped_head is True
            assert inner_head == page[:100]
            assert head["truncated"] is True
            assert head["total_chars"] == 1000

            mid = await _impl_web_fetch(
                "https://example.com", "scrapling", max_chars=100, offset=100
            )
            inner_mid, wrapped_mid = _unwrap_web_fetch_boundary(mid["content"])
            assert wrapped_mid is True
            assert inner_mid == page[100:200]
            assert mid["truncated"] is True
            assert mid["total_chars"] == 1000

    @pytest.mark.asyncio
    async def test_webfetcher_classifies_full_text_before_max_chars_truncation(self):
        """A clean long page mentioning 'just a moment' early in the body must
        stay clean when WebFetcher truncates to max_chars=100."""
        from unittest.mock import MagicMock

        from genesis.web.fetch import WebFetcher

        fetcher = WebFetcher(max_chars=50_000)
        resp = MagicMock()
        resp.status_code = 200
        resp.text = LONG_QUOTED_JUST_A_MOMENT
        resp.headers = {"content-type": "text/plain"}
        resp.raise_for_status = MagicMock()
        mock_client = MagicMock()
        mock_client.get = AsyncMock(return_value=resp)
        fetcher._client = mock_client

        with (
            patch("genesis.web.fetch._HAS_SCRAPLING", False),
            patch("genesis.mcp.health.web_tools._get_fetcher", return_value=fetcher),
            patch("genesis.mcp.health.web_tools._try_tinyfish_fetch", new=AsyncMock(return_value=None)),
            patch("genesis.mcp.health.web_tools._try_ladder_fetch", new=AsyncMock()) as ladder_mock,
            patch("genesis.mcp.health.web_tools._try_crawl4ai", new=AsyncMock()) as crawl_mock,
        ):
            out_httpx = await _impl_web_fetch("https://example.com", "httpx", max_chars=100)
            assert out_httpx["error"] is None
            assert out_httpx.get("soft_block") is None
            assert out_httpx["total_chars"] == len(LONG_QUOTED_JUST_A_MOMENT)
            assert out_httpx["truncated"] is True

            out_auto = await _impl_web_fetch("https://example.com", "auto", max_chars=100)
            assert out_auto["error"] is None
            assert out_auto.get("soft_block") is None
            assert ladder_mock.await_count == 0
            assert crawl_mock.await_count == 0

