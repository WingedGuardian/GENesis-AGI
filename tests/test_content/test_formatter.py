"""Tests for genesis.content.formatter."""

import pytest

from genesis.content.formatter import ContentFormatter, strip_markdown
from genesis.content.types import FormatTarget


class TestContentFormatter:
    def setup_method(self):
        self.fmt = ContentFormatter()

    def test_short_text_no_truncation(self):
        result = self.fmt.format("Hello", FormatTarget.TELEGRAM)
        assert result.text == "Hello"
        assert not result.truncated

    def test_long_text_truncated(self):
        text = "x" * 5000
        result = self.fmt.format(text, FormatTarget.TELEGRAM)
        assert result.truncated
        assert len(result.text) <= 4096
        assert result.text.endswith("...")

    def test_twitter_strips_markdown(self):
        result = self.fmt.format("**bold** text", FormatTarget.TWITTER)
        assert "**" not in result.text
        assert "bold text" in result.text

    def test_twitter_truncation(self):
        text = "a" * 300
        result = self.fmt.format(text, FormatTarget.TWITTER)
        assert result.truncated
        assert len(result.text) <= 280

    def test_original_length_tracked(self):
        result = self.fmt.format("hello", FormatTarget.GENERIC)
        assert result.original_length == 5

    def test_telegram_keeps_markdown(self):
        result = self.fmt.format("**bold**", FormatTarget.TELEGRAM)
        assert "**bold**" in result.text


class TestSplitLong:
    def setup_method(self):
        self.fmt = ContentFormatter()

    def test_short_no_split(self):
        parts = self.fmt.split_long("Hello", FormatTarget.TELEGRAM)
        assert len(parts) == 1

    def test_paragraph_split(self):
        # Create text > 4096 with clear paragraph breaks
        para = "x" * 2000
        text = f"{para}\n\n{para}\n\n{para}"
        parts = self.fmt.split_long(text, FormatTarget.TELEGRAM)
        assert len(parts) >= 2
        for p in parts:
            assert len(p.text) <= 4096

    def test_all_content_preserved(self):
        para = "word " * 400  # ~2000 chars
        text = f"{para.strip()}\n\n{para.strip()}\n\n{para.strip()}"
        parts = self.fmt.split_long(text, FormatTarget.TELEGRAM)
        recombined = "\n\n".join(p.text for p in parts)
        # All words should still be present
        assert recombined.count("word") == text.count("word")


class TestStripMarkdown:
    def test_bold(self):
        assert strip_markdown("**bold**") == "bold"

    def test_italic(self):
        assert strip_markdown("*italic*") == "italic"

    def test_inline_code(self):
        assert strip_markdown("`code`") == "code"

    def test_link(self):
        assert strip_markdown("[text](http://url)") == "text"

    def test_header(self):
        assert strip_markdown("## Header").strip() == "Header"

    def test_plain_unchanged(self):
        assert strip_markdown("plain text") == "plain text"

    def test_image(self):
        assert strip_markdown("![alt](http://url/x.png)") == "alt"

    def test_strikethrough(self):
        assert strip_markdown("~~struck~~") == "struck"

    def test_link_url_with_one_level_of_parentheses(self):
        text = "see [Foo](https://example.org/wiki/Foo_(bar)) now"
        assert strip_markdown(text) == "see Foo now"

    def test_link_text_never_spans_an_opening_bracket(self):
        # The text class excludes "[", so a stray bracket before a link stays
        # put and only the link itself is stripped.
        assert strip_markdown("[a [b](http://u)") == "[a b"

    def test_unclosed_links_are_left_alone(self):
        # The shapes a polynomial-time pattern rescans from every start: each
        # opening is unmatched, so nothing is stripped.
        assert strip_markdown("[a](" * 50) == "[a](" * 50
        assert strip_markdown("![(](" * 50) == "![(](" * 50

    @pytest.mark.parametrize("pump", ["[a](", "![(](", "[a](x(", "![a]((("])
    def test_unclosed_links_take_linear_time(self, pump):
        # The quadratic patterns took over 10s at this size; the linear ones
        # take tens of milliseconds, so the bound has a wide margin.
        import time

        text = pump * 50_000
        start = time.perf_counter()
        assert strip_markdown(text) == text
        assert time.perf_counter() - start < 2.0
class TestTruncationNeverSplitsADashPair:
    """Two hyphens are ONE piece of punctuation, so a cut must not land between
    them. On a chunked platform a split pair leaves a trailing hyphen on one
    message and a leading one on the next. This is independent of the scrubber:
    an author can type the pair directly.
    """

    def test_cut_landing_mid_pair_backs_off(self):
        from genesis.content.formatter import ContentFormatter
        from genesis.content.limits import get_limits
        from genesis.content.types import FormatTarget

        target = FormatTarget.DISCORD
        limits = get_limits(target)
        cut_at = limits.max_length - len(limits.truncation_suffix)
        # Place the pair so the naive cut falls exactly between its hyphens.
        text = "a" * (cut_at - 1) + "--" + "z" * 50

        out = ContentFormatter().format(text, target).text
        body = out[: -len(limits.truncation_suffix)]
        assert not body.endswith("-"), "truncation split a dash pair"

    def test_control_oversized_text_is_still_truncated(self):
        """Without this, a change that stopped truncating would pass above."""
        from genesis.content.formatter import ContentFormatter
        from genesis.content.limits import get_limits
        from genesis.content.types import FormatTarget

        target = FormatTarget.DISCORD
        limits = get_limits(target)
        out = ContentFormatter().format("b" * (limits.max_length + 500), target)
        assert out.truncated is True
        assert len(out.text) <= limits.max_length

    def test_control_text_under_the_limit_is_untouched(self):
        from genesis.content.formatter import ContentFormatter
        from genesis.content.types import FormatTarget

        text = "a short message--with an earned dash."
        out = ContentFormatter().format(text, FormatTarget.DISCORD)
        assert out.text == text
        assert out.truncated is False
