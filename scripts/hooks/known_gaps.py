"""Whether a PR body states its known gaps: one reading for every reader.

The build skill, AGENTS.md and the PR template ask a PR body for a `## Known gaps`
section listing each point the change does not build as written, with the reason,
or saying `None.`. The merge gate reports whether the body has one (an advisory
row of `--check-pr`, never a block). This module is that reading, so nothing else
re-derives it.

The body is read AS IT RENDERS: the caller passes a CommonMark parse function (the
merge gate passes the parser its rework row uses, through its per-report parse
memo, so one body is parsed once), and this module walks the block tokens. A
line reader once stood here and misread a heading inside a list item, a nested
heading and a comment opener in inline code, each a construct only a parser
knows (owner decision 3f25da1f). This module loads no parser itself.

Rules:
  * A section is an ATX heading of level 2 to 6 at the top level of the body (not
    inside a list item or a quote) whose text starts with "Known gaps" (any case;
    trailing words allowed and not read as content). A setext heading never opens one.
  * It ends at the next top-level heading of the same or a higher level (a deeper
    heading groups entries inside it, even one that also says "Known gaps"; its own
    text is not an entry), at a top-level paragraph line that starts with a body
    label the tooling and the PR conventions write (`LABEL` below: `Ledger:`, `E2E:`,
    `Main-fix:`, `CC-Gate-*:`, a bare `Closes #N`, ...), or at the end. So an entry
    is best written as a bullet: a bullet that starts with a label is an entry.
  * Entries are the visible text inside the section: paragraphs, list items and
    quotes, and HTML blocks with their comments and tags removed. Code blocks are
    not entries. A text counts only if, with invisible format characters removed,
    it holds a letter or a digit; so `---`, an empty bullet or a bare tag is not text.
  * Any section with text decides: an empty heading before a filled one does not
    hide it.

Kinds: ``stated`` (some text other than `None.`), ``none`` (every text is exactly
`None` or `None.` once its emphasis is rendered; `n/a` or `No known gaps` read as
entries, owner 2026-12-28), ``empty`` (a heading, no text), ``missing`` (no
heading), ``unchecked`` (the body or the parser was unavailable, or the parser
raised). The text for each kind is fixed: it never echoes body text, and it never
contains the word that makes the queue sweep count a row as blocking.
"""

from __future__ import annotations

import html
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
    "with the reason, one bullet each, under a `## Known gaps` heading, or write `None.` there.\n"
    'Detail: build-session, "State known gaps in the PR body, with the reason";\n'
    'AGENTS.md, "Say what you knowingly built differently, and why".'
)

# GitHub refuses a PR body longer than this, so the cut never shortens a real body;
# it bounds the parse of a body that did not come from GitHub.
MAX_BODY_CHARS = 65_536

_SECTION = re.compile(r"known\s+gaps\b", re.IGNORECASE)
# A body label that closes the section when a top-level paragraph line starts with
# it: the trailers the tooling writes, `Main-fix:` (the gate asks a main-repair PR
# for it), the `CC-Gate-*:` pin receipts, and a bare closing or pointer line. Case
# matters except where another reader ignores it: `ledger:`/`followup:` (the repo
# pulse worker) and GitHub's closing keywords.
LABEL = re.compile(
    r"(?:Opened-by-session(?:-correction)?|(?i:ledger|follow-?up)|E2E|Spec|Spec check"
    r"|Amended|Departures|Shape|PR-shape|Replaces|Supersedes|Split|Outcome|Review lane"
    r"|Skip list|Skip-added|Collected-drop|Main-fix|CC-Gate-[A-Za-z-]+)[ \t]*:"
    r"|(?i:clos(?:e|es|ed)|fix(?:es|ed)?|resolv(?:e|es|ed)|refs|part of)(?:[ \t]*:)?[ \t]+"
    r"(?:[\w.-]+/[\w.-]+)?#\d+(?!\d)"
    r"(?:[ \t]*(?:[,;][ \t]*)?(?:and[ \t]+)?(?:[\w.-]+/[\w.-]+)?#\d+(?!\d))*"
    r"[ \t]*\.?$"
)
# A label line is short; a longer line is text and never reaches LABEL.
_LABEL_MAX = 500
_COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
# A tag holds `<` or `>` only inside a quoted attribute value, which is read
# whole (#6254). Outside quotes a `<` stops the scan, and every quantifier is
# possessive, so one line of unmatched `<` or quotes is read once, not once per
# opener. An attribute quote left open on the line never closes the tag.
_TAG = re.compile(r"""<(?:[^<>"'\n]++|"[^"\n]*+"|'[^'\n]*+')*+>""")
_NONE = re.compile(r"none\.?", re.IGNORECASE)


def _inline_text(inline) -> str:
    """The rendered text of an inline token; a soft or hard break is a newline."""
    out = []
    for child in inline.children or []:
        if child.type in ("text", "code_inline"):
            out.append(child.content)
        elif child.type in ("softbreak", "hardbreak"):
            out.append("\n")
    return "".join(out)


def _text(line: str) -> str:
    """The line without invisible format characters; empty unless it holds a
    letter or a digit."""
    line = "".join(c for c in line if unicodedata.category(c) != "Cf").replace("\xa0", " ")
    return line.strip() if any(c.isalnum() for c in line) else ""


def _heading_text(tokens, i: int) -> str:
    return _inline_text(tokens[i + 1]) if i + 1 < len(tokens) else ""


def state(body: str | None, parse: Callable[[str], list] | None) -> tuple[str, str]:
    """(kind, fixed text) for a PR body. See the module docstring for the rules."""
    if body is None or parse is None:
        return "unchecked", TEXT["unchecked"]
    try:
        tokens = parse(body[:MAX_BODY_CHARS].replace("\r\n", "\n").replace("\r", "\n"))
    except Exception:  # noqa: BLE001 - an unreadable body is reported, never passed
        return "unchecked", TEXT["unchecked"]
    headed = False
    texts: list[str] = []
    level = 0  # the open section's heading level; 0 when no section is open
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.type == "heading_open" and tok.level == 0:
            n = int(tok.tag[1:])
            if level and n > level:
                i += 3  # a sub-heading groups entries; its text is not one
                continue
            level = 0
            heading = _text(_heading_text(tokens, i))
            if tok.markup.startswith("#") and 2 <= n <= 6 and _SECTION.match(heading):
                headed, level = True, n
            i += 3
            continue
        if level and tok.type == "inline":
            top = i > 0 and tokens[i - 1].type == "paragraph_open" and tokens[i - 1].level == 0
            for line in _inline_text(tok).split("\n"):
                if top and len(line) <= _LABEL_MAX and LABEL.match(line.strip()):
                    level = 0
                    break
                if text := _text(line):
                    texts.append(text)
        elif level and tok.type == "html_block":
            # Entities decoded after the tags go, as the browser shows them, so
            # `&nbsp;` alone is no text and `N&#111;ne.` is None.
            for line in html.unescape(_TAG.sub("", _COMMENT.sub("", tok.content))).split("\n"):
                if text := _text(line):
                    texts.append(text)
        i += 1
    if texts:
        kind = "none" if all(_NONE.fullmatch(t) for t in texts) else "stated"
    else:
        kind = "empty" if headed else "missing"
    return kind, TEXT[kind]
