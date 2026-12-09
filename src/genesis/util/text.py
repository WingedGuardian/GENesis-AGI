"""Shorten display text without cutting a word (or a sentence) in half.

For text shown to a reader (an injected context block, a prompt section, a
dashboard line), where a raw ``text[:n]`` slice leaves fragments such as
"nothing leaves Gen". Not for byte-bounded transports: lengths here are
counted in characters.
"""

from __future__ import annotations

import re

ELLIPSIS = "…"

#: Stripped from the end of a cut so the marker follows a word, not a comma or
#: a dangling dash. Closing brackets and quotes are kept: they close something.
#: The marker itself is in the set, so re-clipping already-clipped text (a
#: joined summary of clipped parts) never shows "……".
_TRAILING = ".,;:!?-–—/\\([{" + ELLIPSIS

_SENTENCE_END = re.compile(r"(?<=[.!?])\s")


def clip_words(text: str, n: int) -> str:
    """``text`` shortened to at most ``n`` characters, ending on a whole word.

    Unchanged when it already fits. Otherwise it is cut at the last whitespace
    that leaves room for the marker, trailing punctuation and whitespace are
    stripped, and ``…`` is appended, so a cut is always visible and the result
    (marker included) never exceeds ``n``. A first word longer than the room
    is the one case cut mid-word, still with the marker.
    """
    if len(text) <= n:
        return text
    if n <= 0:
        return ""
    room = n - len(ELLIPSIS)
    head = text[:room]
    if not text[room].isspace():
        # The cut falls inside a word: back up to the last boundary.
        for i in range(len(head) - 1, -1, -1):
            if head[i].isspace():
                head = head[:i]
                break
    kept = head.rstrip().rstrip(_TRAILING).rstrip()
    if not kept:
        # Nothing but one long word (or separators) fits: hard cut, from the
        # first non-whitespace character so a leading newline cannot break a
        # markdown bullet.
        kept = text.lstrip()[:room] or text[:room]
    return kept + ELLIPSIS


#: A bare list marker ("1.", "2)", "a.") that only looks like a sentence end.
_LIST_MARKER = re.compile(r"^\(?(\d{1,3}|[A-Za-z])[.)]$")


def clip_sentences(text: str, n: int) -> str:
    """``text`` shortened to at most ``n`` characters, ending on a whole sentence.

    Unchanged when it already fits. Otherwise it is cut after the last sentence
    end (``.``, ``!`` or ``?`` followed by whitespace) that fits, skipping ends
    that are only a bare list marker such as ``1.``. When no sentence end fits,
    falls back to :func:`clip_words`.
    """
    if len(text) <= n:
        return text
    for match in reversed(list(_SENTENCE_END.finditer(text, 0, n + 1))):
        head = text[: match.start()].rstrip()
        if head and not _LIST_MARKER.match(head.rsplit(None, 1)[-1]):
            return head
    return clip_words(text, n)


def first_sentence(text: str) -> str:
    """The first sentence of ``text``, with its terminator.

    A sentence ends at ``.``, ``!`` or ``?`` followed by whitespace, so a dot
    inside a token (``v3.0``, ``file.py``) does not end it. Text with no such
    end is returned whole (stripped).
    """
    return _SENTENCE_END.split(text.strip(), maxsplit=1)[0]
