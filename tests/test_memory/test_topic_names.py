"""topic_names.normalize: the one spelling a topic name is stored and matched under."""

from __future__ import annotations

import pytest

from genesis.memory.topic_names import normalize


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("PR\u202f1", "pr 1"),  # narrow no-break space: identical to a plain space after NFKC
        ("\uff27\uff2c\uff2d", "glm"),  # fullwidth letters fold under NFKC
        ("Claude", "claude"),
        ("STRASSE", "strasse"),
        ("Straße", "strasse"),  # casefold, not lower
        ("  the   other\tmachine \n", "the other machine"),
        ("/resume", "resume"),
        ("main()", "main"),
        ("scripts/hooks/", "scripts/hooks"),
        ("`create_all_tables`", "create_all_tables"),  # backtick (Sk) is stripped
        ("\u201cquoted\u201d", "quoted"),
        ("( main )", "main"),
        ("\u25c6 needs action", "needs action"),  # a decorative symbol (So) is stripped
        ("glm-5.3", "glm-5.3"),  # inner punctuation kept
        ("pr 1", "pr 1"),
        ("cc", "cc"),  # no alias expansion
        ("c++", "c++"),  # Sm at the edge is kept
        ("~/.profile", "~/.profile"),
        ("$PPID", "$ppid"),  # Sc at the edge is kept
        ("...", ""),
        ("#1379", ""),  # a bare number once stripped is not a topic name
        ("2026", ""),
        ("12 34", ""),
        ("pr #1379", "pr #1379"),  # a number inside a name is kept
        ("glm-5", "glm-5"),
    ],
)
def test_normalize(raw: str, expected: str) -> None:
    assert normalize(raw) == expected


def test_narrow_space_and_plain_space_are_one_name() -> None:
    assert normalize("PR\u202f1") == normalize("pr 1")
