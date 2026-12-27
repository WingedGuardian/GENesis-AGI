"""The four type skills keep their every-step rules where a compaction keeps them.

After a compaction Claude Code re-attaches each invoked skill cut to its first
20,000 characters, counting its path line and a 100-character marker, so the
smallest body budget measured was 19,761 characters. Each of the four type
skills therefore opens with a "Rules at every step" block: verbatim quotes of
rules from further down the same file, each pointing at the section it comes
from. This test keeps every quote identical to its source, every block inside
the kept head, and every block in its place, so an edit that would let a rule
fall out of the head, or let a quote drift from its rule, fails CI.

The checker is pure functions over text; the mutation tests below feed it
synthetic files, so each failure case stays guarded after this file changes.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SKILLS_DIR = REPO / ".claude" / "skills"

BLOCK_TITLE = "Rules at every step"

# skill -> (heading that must follow the block, the block heading's level).
PLACES = {
    "genesis-development": ("On-Load Mindset", 2),
    "build-session": ("Where your session ENDS", 3),
    "closing-session": ("Why this session type exists", 2),
    "validating-merges": ("Running under Codex", 2),
}

# Limits in UTF-16 code units (the client is JavaScript, and closing-session
# holds astral characters). The block must END within the first 18,000 units of
# the body (frontmatter removed, then leading whitespace): 18,000 leaves 1,761
# of margin under the smallest measured kept head (19,761). An item is at most
# 700 units and a block at most 9,000.
END_LIMIT = 18_000
ITEM_LIMIT = 700
BLOCK_LIMIT = 9_000

_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*?)[ \t]*$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
# A quote starts a sentence: at the start of its section's text, or after
# whitespace that follows a sentence end, a list dash, a table cell or a code
# fence. It ends on a sentence closer, followed by whitespace or the section's
# end. So a quote cannot be cut inside a word ("non-blocking" quoted as
# "blocking") or cut off its lead-in ("**Never** merge red" or "**Never, in
# standing mode:** merge" quoted as "merge red"), either of which could reverse
# a rule; that is why neither a bare `**` nor a colon counts as a start. The set
# was measured on the four skills' 115 quotes. Known gap: a cut right after an
# abbreviation such as "e.g." still reads as a sentence start.
_STARTS_AFTER = (
    (".", "!", "?", "-", "|", "```", "⚠")
    + tuple(p + "**" for p in ".!?")
    + tuple(p + c for p in ".!?" for c in '")')
)
_ENDS_ON = (".", ":", "!", "?", ".**", ":**", "!**", "?**", ".)", "?)", '."')
_FIX_QUOTE = (
    "Fix: copy the edited sentence into this quote word for word, or re-point it"
    " at the section that now holds it."
)
_FIX_SIZE = (
    "Fix: shorten the block by re-pointing or removing an item, or ask the owner."
    " A quote may stop at its rule's first sentence only where the spec's"
    ' "Known limits" names it.'
)


def u16(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def norm(text: str) -> str:
    return " ".join(text.split())


def body_of(text: str) -> str:
    """Remove frontmatter (a first `---` line through the next `---` line),
    then leading whitespace. With no leading `---`, nothing is removed:
    closing-session has `---` rules in its body."""
    lines = text.split("\n")
    if lines and lines[0].rstrip() == "---":
        for i in range(1, len(lines)):
            if lines[i].rstrip() == "---":
                text = "\n".join(lines[i + 1 :])
                break
    return text.lstrip()


def headings(lines: list[str]) -> list[tuple[int, int, str]]:
    """(line index, level, text) of each ATX heading outside fenced code."""
    out = []
    fence: tuple[str, int] | None = None
    for i, line in enumerate(lines):
        m = _FENCE.match(line)
        if fence is None:
            if m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
                fence = (m.group(1)[0], len(m.group(1)))
                continue
        else:
            if (
                m
                and m.group(1)[0] == fence[0]
                and len(m.group(1)) >= fence[1]
                and not m.group(2).strip()
            ):
                fence = None
            continue
        h = _HEADING.match(line)
        if h:
            text = re.sub(r"[ \t]+#+$", "", h.group(2)).strip()
            out.append((i, len(h.group(1)), text))
    return out


def section_end(hs: list[tuple[int, int, str]], k: int, n_lines: int) -> int:
    """Line index where heading k's section ends: the next heading of the same
    or a higher level, else the end of the file."""
    start, level, _ = hs[k]
    for i, lvl, _t in hs[k + 1 :]:
        if lvl <= level:
            return i
    return n_lines


def parse_item(line: str) -> tuple[str, list[str]] | None:
    """`- "<quote>" (see "<prefix>")` or `(see "<a>"; "<b>")` -> (quote, prefixes)."""
    if not (line.startswith('- "') and line.endswith('")')):
        return None
    cut = line.rfind('" (see "')
    if cut == -1:
        return None
    quote = line[3:cut]
    prefixes = line[cut + len('" (see "') : -2].split('"; "')
    if not quote or not all(prefixes):
        return None
    return quote, prefixes


def _at_boundary(section: str, quote: str) -> bool:
    if not quote.endswith(_ENDS_ON):
        return False
    pos = section.find(quote)
    while pos != -1:
        before, after = section[:pos], section[pos + len(quote) :]
        starts = pos == 0 or (before[-1].isspace() and before.rstrip().endswith(_STARTS_AFTER))
        ends = not after or after[0].isspace()
        if starts and ends:
            return True
        pos = section.find(quote, pos + 1)
    return False


def check_skill(text: str, place: str, level: int, path: str) -> list[str]:
    """Every way the file breaks the block contract, as messages for the next
    editor. An empty list means the file passes."""
    body = body_of(text)
    lines = body.split("\n")
    hs = headings(lines)
    own = [k for k, (_i, _l, t) in enumerate(hs) if t == BLOCK_TITLE]
    if len(own) != 1:
        return [
            f'{path}: wants exactly one "{BLOCK_TITLE}" heading, found {len(own)}.'
            " The block keeps this skill's every-step rules inside the head a"
            " compaction keeps; restore it (one block) before its place heading."
        ]
    k = own[0]
    start, lvl, _ = hs[k]
    end = section_end(hs, k, len(lines))
    # Line numbers in messages are the FILE's, so the editor can jump to them.
    offset = text[: len(text) - len(body)].count("\n")
    errors = []
    if lvl != level:
        errors.append(
            f"{path}:{start + offset + 1}: the block heading is level {lvl}, wants {level}."
        )
    nxt = [h for h in hs if h[0] >= end]
    if not nxt or not nxt[0][2].startswith(place):
        found = nxt[0][2] if nxt else "end of file"
        errors.append(
            f'{path}:{start + offset + 1}: the block must sit right before "{place}";'
            f' the next heading is "{found}". Move the block back to its place.'
        )

    # Structure: heading, a one-paragraph preamble, then the list and nothing else.
    block_lines = lines[start:end]
    while block_lines and not block_lines[-1].strip():
        block_lines.pop()
    i = 1
    while i < len(block_lines) and not block_lines[i].strip():
        i += 1
    preamble = i
    while i < len(block_lines) and block_lines[i].strip() and not block_lines[i].startswith("- "):
        i += 1
    if i == preamble:
        errors.append(f"{path}:{start + offset + 1}: the block has no preamble paragraph.")
    while i < len(block_lines) and not block_lines[i].strip():
        i += 1
    items = []
    for j in range(i, len(block_lines)):
        line = block_lines[j]
        lineno = start + j + offset + 1
        parsed = parse_item(line)
        if parsed is None:
            errors.append(
                f'{path}:{lineno}: not an item of the form - "<quote>" (see "<heading>"):'
                f" {line[:80]!r}. Every line of the list quotes a rule and names its section."
            )
            continue
        items.append((lineno, line, *parsed))
    if not items:
        errors.append(
            f"{path}:{start + offset + 1}: the block lists no rules. The list belongs"
            " directly under the block's preamble."
        )

    # Sizes.
    block_text = "\n".join(block_lines)
    if u16(block_text) > BLOCK_LIMIT:
        errors.append(
            f"{path}:{start + offset + 1}: the block is {u16(block_text)} UTF-16 units;"
            f" the limit is {BLOCK_LIMIT}. {_FIX_SIZE}"
        )
    block_end = sum(len(x) + 1 for x in lines[:start]) + len(block_text)
    if u16(body[:block_end]) > END_LIMIT:
        errors.append(
            f"{path}:{start + offset + 1}: the block ends at {u16(body[:block_end])} UTF-16"
            f" units of the body; it must end within {END_LIMIT}, or a compaction cuts"
            f" it off. Shorten the text above the block or the block itself. {_FIX_SIZE}"
        )

    # Quotes. The block's own lines are blanked first, so a pointer at a section
    # that holds the block cannot match the quote against itself.
    searched = lines[:start] + [""] * (end - start) + lines[end:]
    for lineno, line, quote, prefixes in items:
        if u16(line) > ITEM_LIMIT:
            errors.append(
                f"{path}:{lineno}: the item is {u16(line)} UTF-16 units; the limit is {ITEM_LIMIT}. {_FIX_SIZE}"
            )
        q = norm(quote)
        best = (0, "", "")
        matched = False
        for prefix in prefixes:
            hits = [m for m, h in enumerate(hs) if h[2].startswith(prefix)]
            if len(hits) != 1:
                errors.append(
                    f'{path}:{lineno}: the pointer "{prefix}" starts {len(hits)} headings;'
                    " it must start exactly one. Lengthen it until it names one heading."
                )
                continue
            m = hits[0]
            sec_start, sec_end = hs[m][0] + 1, section_end(hs, m, len(lines))
            section = norm("\n".join(searched[sec_start:sec_end]))
            if q in section and _at_boundary(section, q):
                matched = True
                break
            k_best = next((n for n in range(len(q), 0, -1) if q[:n] in section), 0)
            if k_best >= best[0]:
                best = (k_best, hs[m][2], q[k_best : k_best + 60])
        if matched:
            continue
        if best[1]:
            where = (
                f'it is not a whole sentence span of "{best[1]}"'
                if best[0] == len(q)
                else f'it diverges from "{best[1]}" at: {best[2]!r}'
            )
            errors.append(
                f"{path}:{lineno}: the quote no longer matches its rule; {where}. {_FIX_QUOTE}"
            )
    return errors


def check_path(path: Path, place: str, level: int) -> list[str]:
    """check_skill on a file; a missing file fails, never skips."""
    if not path.is_file():
        return [f"{path}: the skill file is missing, so its rules block cannot be checked."]
    try:
        rel = str(path.relative_to(REPO))
    except ValueError:
        rel = str(path)
    return check_skill(path.read_text(encoding="utf-8"), place, level, rel)


# ── the real skills ──────────────────────────────────────────────────────


@pytest.mark.parametrize("skill", sorted(PLACES))
def test_skill_keeps_its_rules_block(skill):
    place, level = PLACES[skill]
    errors = check_path(SKILLS_DIR / skill / "SKILL.md", place, level)
    assert not errors, "\n".join(errors)


@pytest.mark.parametrize("skill", sorted(PLACES))
def test_block_lies_inside_the_smallest_kept_head(skill):
    """A-3's replay: the first 19,761 characters of the body hold the whole block."""
    body = body_of((SKILLS_DIR / skill / "SKILL.md").read_text(encoding="utf-8"))
    head = body[:19_761]
    lines = body.split("\n")
    hs = headings(lines)
    (k,) = [k for k, h in enumerate(hs) if h[2] == BLOCK_TITLE]
    block = "\n".join(lines[hs[k][0] : section_end(hs, k, len(lines))]).rstrip()
    assert block in head


# ── the checker, against synthetic files ─────────────────────────────────

_RULE = "**Never merge red.** A red check blocks the merge, whoever wrote it."
_OTHER = "Deploys run detached: a session's background job dies with it."


def _skill(
    *,
    items: list[str] | None = None,
    block_heading: str = "## Rules at every step",
    pad: int = 0,
    after_block: str = "",
    place: str = "## Place",
    extra: str = "",
) -> str:
    items = [f'- "{_RULE}" (see "Merging")'] if items is None else items
    block = "\n".join([block_heading, "", "These hold at every step.", "", *items])
    return "\n".join(
        [
            "---",
            "name: demo",
            "---",
            "",
            "# Demo skill",
            "",
            "x" * pad,
            "",
            block,
            "",
            after_block,
            place,
            "",
            "Placed.",
            "",
            "## Merging",
            "",
            f"Some context first. {_RULE} More after.",
            "",
            "## Deploys",
            "",
            _OTHER,
            "",
            extra,
        ]
    )


def _check(text: str) -> list[str]:
    return check_skill(text, "Place", 2, "demo/SKILL.md")


def test_synthetic_baseline_passes():
    assert _check(_skill()) == []


def test_multi_pointer_matches_in_either_section():
    assert _check(_skill(items=[f'- "{_OTHER}" (see "Merging"; "Deploys")'])) == []


@pytest.mark.parametrize(
    ("case", "text", "expect"),
    [
        ("block ends past 18,000", _skill(pad=18_000), "must end within 18000"),
        (
            "pointer names no heading",
            _skill(items=[f'- "{_RULE}" (see "Nowhere")']),
            "starts 0 headings",
        ),
        (
            "pointer names two headings",
            _skill(items=[f'- "{_RULE}" (see "Merg")'], extra="## Merging again\n"),
            "starts 2 headings",
        ),
        (
            "pointer names a # line inside a fence",
            _skill(
                items=[f'- "{_RULE}" (see "Fenced")'], extra="```\n## Fenced\n" + _RULE + "\n```\n"
            ),
            "starts 0 headings",
        ),
        (
            "block exceeds 9,000",
            _skill(items=[f'- "{_RULE}" (see "Merging")'] * 140),
            "the limit is 9000",
        ),
        ("item lacks a pointer", _skill(items=[f'- "{_RULE}"']), "not an item of the form"),
        (
            "one word of a quote changes",
            _skill(items=[f'- "{_RULE.replace("blocks", "stops")}" (see "Merging")']),
            "diverges from",
        ),
        (
            "quote pointed at the wrong section",
            _skill(items=[f'- "{_RULE}" (see "Deploys")']),
            "diverges from",
        ),
        (
            "block in the wrong place",
            _skill(after_block="## Intruder\n\nText.\n"),
            'must sit right before "Place"',
        ),
        ("block heading duplicated", _skill(extra="## Rules at every step\n"), "found 2"),
        (
            "list moved away from its heading",
            _skill(items=[], extra=f'- "{_RULE}" (see "Merging")\n'),
            "lists no rules",
        ),
        ("block deleted", _skill(block_heading="## Something else"), "found 0"),
    ],
)
def test_each_break_fails(case, text, expect):
    errors = _check(text)
    assert any(expect in e for e in errors), f"{case}: {errors}"


def test_item_over_700_fails():
    # A quote is a whole sentence of its section, so the section carries it too.
    long_rule = "Always " + "check " * 120 + "first."
    text = _skill(items=[f'- "{long_rule}" (see "Merging")'], extra="")
    text = text.replace("More after.", "More after. " + long_rule)
    errors = _check(text)
    assert any("the limit is 700" in e for e in errors), errors


def test_astral_characters_count_as_two_units():
    """699 code points holding two astral characters are 701 UTF-16 units."""
    astral = chr(0x1F600)
    fixed = len('- "') + len('" (see "Merging")')
    rule = "Mind " + astral * 2 + " " + "z" * (699 - fixed - 5 - 2 - 1 - 1) + "."
    line = f'- "{rule}" (see "Merging")'
    assert len(line) == 699 and u16(line) == 701
    text = _skill(items=[line]).replace("More after.", "More after. " + rule)
    errors = _check(text)
    assert any("701 UTF-16 units" in e for e in errors), errors


def test_a_missing_file_fails(tmp_path):
    errors = check_path(tmp_path / "SKILL.md", "Place", 2)
    assert len(errors) == 1 and "is missing" in errors[0], errors


def test_a_quote_cut_mid_sentence_fails():
    """Dropping a sentence's front can reverse its rule ("never X unless Y" -> "X")."""
    cut = _RULE.split("A red check ", 1)[1]
    errors = _check(_skill(items=[f'- "{cut}" (see "Merging")']))
    assert any("not a whole sentence span" in e for e in errors), errors


def test_a_quote_cannot_match_the_block_itself():
    """A pointer at the block's own heading must not find the quote in the
    block's own line: its lines are blanked before the search, so the quote
    diverges at once (unblanked, it would be found and fail only the
    sentence-boundary check, with the other message)."""
    text = _skill(items=[f'- "{_OTHER}" (see "Rules at every step")'])
    errors = _check(text)
    assert any("diverges from" in e for e in errors), errors
    assert not any("whole sentence span" in e for e in errors), errors


def test_a_bold_word_cut_off_the_front_fails():
    """ "**Never** merge red" quoted as "merge red" reverses the rule."""
    text = _skill(extra="## Bold\n\n**Never** merge red.\n")
    errors = _check(text.replace(f'- "{_RULE}" (see "Merging")', '- "merge red." (see "Bold")'))
    assert any("not a whole sentence span" in e for e in errors), errors


@pytest.mark.parametrize(
    ("source", "quote"),
    [
        # cut inside a hyphenated word: the rule reverses
        (
            "Only non-blocking findings may be waived by reply.",
            "blocking findings may be waived by reply.",
        ),
        # cut off a bold lead-in ending in a colon: the rule reverses
        ("**Never, in standing mode:** close a record or merge.", "close a record or merge."),
        # cut inside a number at the front, and at the end
        ("Keep under 1.5 GB of temp.", "5 GB of temp."),
        ("Keep temp under 1.5 GB at most.", "Keep temp under 1."),
    ],
)
def test_a_cut_inside_a_word_or_lead_in_fails(source, quote):
    text = _skill(extra=f"## Cut\n\n{source}\n")
    errors = _check(text.replace(f'- "{_RULE}" (see "Merging")', f'- "{quote}" (see "Cut")'))
    assert any("not a whole sentence span" in e for e in errors), errors


def test_a_whole_sentence_after_a_table_cell_or_fence_passes():
    """Sentence starts the real quotes rely on: a table cell and a closing fence."""
    rule_a = "Records not created in-session are lost."
    rule_b = "This is the ONLY status read."
    extra = f'## Table\n\n| "later" | {rule_a} |\n\n## Fence\n\n```\ncmd\n```\n{rule_b}\n'
    items = [f'- "{rule_a}" (see "Table")', f'- "{rule_b}" (see "Fence")']
    assert _check(_skill(items=items, extra=extra)) == []


def test_frontmatter_rule_keeps_a_body_rule_line():
    text = "# Title\n\n---\n\nAfter a rule.\n"
    assert body_of(text) == text
