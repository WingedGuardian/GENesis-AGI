"""Whether a PR body states its known gaps: one reading for every reader.

The build skill, AGENTS.md and the PR template ask a PR body for a `## Known gaps`
section listing each point the change does not build as written, with the reason,
or saying `None.`. The merge gate reports whether the body has one (an advisory
row of `--check-pr`, never a block). This module is that reading, so nothing else
re-derives it.

Rules:
  * What is visible comes from the caller's ``readable`` (the shared body scanner,
    ``readable_body``): HTML comments and fenced blocks are dropped, so a heading or
    a line inside either does not count. This module loads no scanner itself.
  * A section is a visible line matching an ATX heading of level 2 to 6 whose text
    starts with "Known gaps" (any case; trailing words on the heading line allowed
    and not read as content). It ends at the next ATX heading of the same or a higher
    level (a deeper sub-heading groups entries inside it; its own text is not an
    entry), at a trailer line the tooling and the PR conventions put at the end of a
    body (`Opened-by-session:`, `Ledger:`, `Follow-up:`, `E2E:`, `Spec:`, `Spec check:`,
    `Amended:`, `Departures:`, `Shape:`, `Replaces:`, `Split:`, `Outcome:`, `Review lane:`,
    `Skip list:`), or at the end. So an entry is best written as a bullet: a bare line
    that starts with one of those labels ends the section. A setext heading, or one
    inside a quote or a list item, is not a section.
  * A line under it is text only if, with HTML tags and invisible format characters
    removed, it still holds a letter or a digit; so a lone `---`, an empty bullet
    or a bare tag is not text.
  * Any section with text decides: an empty heading before a filled one does not
    hide it.

Kinds: ``stated`` (some text other than `None.`), ``none`` (all the text is `None`,
bullet and emphasis stripped; other phrasings such as `n/a` or `No known gaps` read
as entries, owner 2026-12-28), ``empty`` (a heading, no text), ``missing`` (no
heading), ``unchecked`` (the body or the scanner was unavailable, or the scanner
raised). The text for each kind is fixed: it never echoes body text, and it never
contains the word that makes the queue sweep count a row as blocking.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable

TEXT = {
    "stated": "ok (stated)",
    "none": "ok (None.)",
    "empty": "advisory — the ## Known gaps heading has nothing under it",
    "missing": "advisory — the PR body has no ## Known gaps section",
    "unchecked": "advisory — could not check the PR body",
}
# One instruction per line, each under the guard's 200-character detail-line cap
# (`_GATE_TEXT_MAX_CHARS`), which cuts a longer line in its middle.
REMEDY = (
    "List each point of the linked issue or spec that this PR does not build as written,\n"
    "with the reason, under a `## Known gaps` heading, or write `None.` there.\n"
    'Detail: build-session, "State known gaps in the PR body, with the reason";\n'
    'AGENTS.md, "Say what you knowingly built differently, and why".'
)

_SPACE = r"[ \t\xa0]"  # a space, a tab or a no-break space
_SECTION = re.compile(rf"^ {{0,3}}(#{{2,6}}){_SPACE}+known{_SPACE}+gaps\b", re.IGNORECASE)
_ATX = re.compile(rf"^ {{0,3}}(#{{1,6}})(?:{_SPACE}|$)")
_TRAILER = re.compile(
    r"^(?:Opened-by-session(?:-correction)?|Ledger|Follow-up|E2E|Spec|Spec check|Amended"
    r"|Departures|Shape|Replaces|Split|Outcome|Review lane|Skip list)[ \t]*:"
)
_TAG = re.compile(r"<[^>\n]*>")
_DECORATION = re.compile(r"^(?:[-*+]|\d+[.)])\s+|[*_`~]")


def _text(line: str) -> str:
    """The line with tags and invisible format characters removed; empty unless it
    still holds a letter or a digit."""
    line = _TAG.sub("", line)
    line = "".join(c for c in line if unicodedata.category(c) != "Cf").replace("\xa0", " ")
    return line.strip() if any(c.isalnum() for c in line) else ""


def _is_none(text: str) -> bool:
    return _DECORATION.sub("", text).strip().rstrip(".").strip().lower() == "none"


def state(body: str | None, readable: Callable[..., str] | None) -> tuple[str, str]:
    """(kind, fixed text) for a PR body. See the module docstring for the rules."""
    if body is None or readable is None:
        return "unchecked", TEXT["unchecked"]
    try:
        visible = readable(body.replace("\r\n", "\n").replace("\r", "\n"))
    except Exception:  # noqa: BLE001 - an unreadable body is reported, never passed
        return "unchecked", TEXT["unchecked"]
    headed = False
    texts: list[str] = []
    level = 0  # the open section's heading level; 0 when no section is open
    for line in visible.split("\n"):
        if section := _SECTION.match(line):
            headed, level = True, len(section.group(1))
            continue
        if heading := _ATX.match(line):
            if len(heading.group(1)) <= level:
                level = 0
            continue
        if _TRAILER.match(line.strip()):
            level = 0
            continue
        if level and (text := _text(line)):
            texts.append(text)
    if texts:
        kind = "none" if all(_is_none(t) for t in texts) else "stated"
    else:
        kind = "empty" if headed else "missing"
    return kind, TEXT[kind]
