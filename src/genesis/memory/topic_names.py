"""The one spelling a topic name is stored and matched under (topic-lookup spec D-2).

``normalize`` applies, in order: Unicode NFKC (so a narrow no-break space, or
fullwidth letters, read as their plain forms), casefold, collapse whitespace
runs to one space, then strip punctuation and whitespace at both ends.

"Punctuation" at the ends means Unicode categories P* (``/resume`` -> ``resume``,
``main()`` -> ``main``, quotes), plus Sk and So: the markdown backtick is Sk, so
a code-quoted name loses its backticks, and So holds decorative marks and emoji.
Sm and Sc are kept,
because at a name's edge they carry meaning: ``c++``, ``~/.profile``, ``$PPID``.
Inner punctuation is always kept (``glm-5.3``). A name that is only digits once
stripped (``#1379``) normalises to ``""``: it is not a topic name.

No alias expansion: ``entity_registry.norm`` merges spellings a topic name must
keep apart, so ``cc`` stays ``cc``.
"""

from __future__ import annotations

import unicodedata

_EDGE_SYMBOLS = frozenset({"Sk", "So"})


def _is_edge(ch: str) -> bool:
    category = unicodedata.category(ch)
    return ch.isspace() or category[0] == "P" or category in _EDGE_SYMBOLS


def normalize(name: str) -> str:
    text = " ".join(unicodedata.normalize("NFKC", name).casefold().split())
    start, end = 0, len(text)
    while start < end and _is_edge(text[start]):
        start += 1
    while end > start and _is_edge(text[end - 1]):
        end -= 1
    text = text[start:end]
    # A bare number (``#1379`` once its ``#`` is stripped) names an issue, PR or
    # count, never a topic (spec D-4 keeps PR and issue anchors out), so it
    # normalises to nothing and callers skip it.
    return "" if text.replace(" ", "").isdigit() else text
