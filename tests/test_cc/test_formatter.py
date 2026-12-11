"""Tests for ResponseFormatter."""

import pytest

from genesis.cc.formatter import ResponseFormatter
from genesis.cc.types import ChannelType

fmt = ResponseFormatter()


def test_terminal_passthrough():
    result = fmt.format("Hello **world**", channel=ChannelType.TERMINAL)
    assert result == ["Hello **world**"]


def test_web_passthrough():
    result = fmt.format("# Title\n\nBody", channel=ChannelType.WEB)
    assert result == ["# Title\n\nBody"]


def test_telegram_split_long():
    text = "a" * 5000
    result = fmt.format(text, channel=ChannelType.TELEGRAM)
    assert len(result) == 2
    assert len(result[0]) <= 4096
    assert len(result[1]) <= 4096


def test_telegram_preserves_code_blocks():
    text = "Before\n```python\nprint('hi')\n```\nAfter"
    result = fmt.format(text, channel=ChannelType.TELEGRAM)
    assert len(result) == 1
    assert "```python" in result[0]


def test_telegram_split_respects_code_blocks():
    text = "A" * 4000 + "\n```\ncode\n```\n" + "B" * 100
    result = fmt.format(text, channel=ChannelType.TELEGRAM)
    for chunk in result:
        if "```" in chunk:
            assert chunk.count("```") % 2 == 0


def test_format_question_with_options():
    content = {"text": "Which vehicle?", "options": ["2022 Civic", "2019 RAV4"]}
    result = fmt.format_question(content, channel=ChannelType.TELEGRAM)
    assert "1." in result[0]
    assert "2022 Civic" in result[0]
    assert "2019 RAV4" in result[0]


def test_whatsapp_formatting():
    text = "This is **bold** and *italic*"
    result = fmt.format(text, channel=ChannelType.WHATSAPP)
    assert len(result) >= 1


def test_short_text_no_split():
    result = fmt.format("short", channel=ChannelType.TELEGRAM)
    assert result == ["short"]


def test_format_question_with_context():
    content = {"text": "What next?", "context": "Vehicle research", "options": []}
    result = fmt.format_question(content, channel=ChannelType.TERMINAL)
    assert "[Vehicle research]" in result[0]
    assert "What next?" in result[0]


def _code(length: int, width: int = 40) -> str:
    line = "x" * (width - 1) + "\n"
    return (line * (length // width + 1))[:length]


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(f"```\n{_code(4959)}\n```", id="block-at-offset-0"),
        pytest.param(f"```\n{_code(12800)}\n```", id="long-block-at-offset-0"),
        pytest.param(f"Intro\n```\n{_code(9000)}\n```", id="long-block-after-prose"),
        pytest.param(f"```\n{'x' * 9000}\n```", id="block-without-newlines"),
        pytest.param("A" * 3900 + "\n```\n" + "c\n" * 90 + "```" + "B" * 500, id="block-ends-just-before-limit"),
        pytest.param("```\n" + "x" * 4084 + "\n```" + "B" * 500, id="closing-fence-at-the-reserved-room"),
        pytest.param("```\n" + "x" * 4085 + "\n```" + "B" * 500, id="closing-fence-across-the-limit"),
        pytest.param("A" * 4094 + "```\ncode\n```", id="opening-fence-across-the-limit"),
        pytest.param("a" * 100 + "\n```\ncode\n```\n", id="block-that-fits"),
    ],
)
def test_split_parts_have_balanced_fences(text):
    parts = fmt.format(text, channel=ChannelType.TELEGRAM)
    for part in parts:
        assert len(part) <= 4096
        assert part.count("```") % 2 == 0
    # nothing is lost apart from the added fences and line breaks
    strip = lambda value: value.replace("```", "").replace("\n", "")  # noqa: E731
    assert strip("".join(parts)) == strip(text)



@pytest.mark.parametrize(
    ("text", "max_len"),
    [
        ("```\nx\n```", 8),
        ("```python\n" + "x" * 20 + "\n```", 8),
        ("```\nx\n```", 4),
        ("```\nx\n```", 1),
        ("plain text", 0),
    ],
)
def test_split_refuses_a_limit_too_small_to_progress(text, max_len):
    with pytest.raises(ValueError, match="max_len"):
        fmt._split_preserving_code(text, max_len)


def test_split_small_limit_that_still_progresses():
    parts = fmt._split_preserving_code("```\n" + "x" * 20 + "\n```", 9)
    assert all(len(part) <= 9 and part.count("```") % 2 == 0 for part in parts)
    assert "".join(parts).count("x") == 20
    assert fmt._split_preserving_code("abcdef", 1) == list("abcdef")
