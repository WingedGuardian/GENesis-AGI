#!/usr/bin/env python3
"""Who reviews this repository, and how each reviewer's findings are read.

Stdlib-only, so every gate can import it. It keeps TRUST and ENFORCEMENT apart:

1. TRUST is narrow and named. ``CODEX_LOGIN`` is THE primary reviewer: the one
   merge freshness asks for, whose clean reviews confirm a head for the round
   counter (and, before its cutover, were the only rounds it counted), and
   whom ``@codex review`` summons. A stand-in under ``# substitute-review`` (the
   owner approves each use) is any Bot-typed App reviewer with a substantive
   review at the exact head, except the primary, a bot the PR's own workflow can
   drive, and a surface-only reviewer (``is_substitute_candidate``). No list
   confers trust: a list that did is what kept failing open (a second entry in a
   role the consumers assumed was Codex's alone inherited Codex's authority).
2. ENFORCEMENT is open and per reviewer. ``KNOWN_FORMATS`` says which parser reads
   a known login's findings; it grants nothing. Each known format is scored by its
   parser, and findings and verdicts are kept separate per reviewer login.
3. The per-reviewer SEVERITY PARSERS (Codex badges, CodeRabbit's header, Devin's
   marker), moved here from the merge gate so the round counter can read a
   finding with the same code the merge gate scores it with.
4. What opens a review ROUND (``is_finding`` and its siblings), read by
   ``review_budget``: any App reviewer's finding, where only an explicit
   informational class is excluded and unreadable drift counts.

All of it is code, not config, on purpose: it decides whose review satisfies the
merge gate, so it changes through a reviewed PR exactly like the hook code. A
config file would ADD write surfaces beyond the ones the hook code already has
(install overlays, the dashboard's config editor) and failure states (missing,
unreadable, malformed), for no benefit.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

#: THE primary reviewer (the Codex GitHub App). A named constant, not a list role:
#: the round counter's clean-comment match, the `@codex review` request gate and
#: every freshness message are Codex-specific.
CODEX_LOGIN = "chatgpt-codex-connector[bot]"
#: Bots a PR's own workflow can drive (a workflow posts as `github-actions[bot]`),
#: so their output is the PR author's, never a reviewer's: never trusted.
#: This covers the workflow GITHUB_TOKEN identity. A GitHub App whose private key
#: sits in repository secrets could likewise be driven by a PR's own workflow; if
#: such an App is ever installed, its login must be added here.
WORKFLOW_BOTS = frozenset({"github-actions[bot]"})


@dataclass(frozen=True)
class CheckRunReview:
    """A reviewer whose finished review shows as a GitHub check run at the head.

    A check run carries the App identity GitHub assigns (``app.id``, ``app.slug``),
    which no PR author can set, and one conclusion per outcome. So "this exact head
    was reviewed" reads from one field instead of from whichever comment shape the
    reviewer used this time (#4927)."""

    login: str
    check_name: str
    app_id: int
    app_slug: str


#: MEASURED 2026-12-08 for #4927. CodeRabbit posts one check run named
#: ``CodeRabbit`` per review attempt, from App 347564 (``coderabbitai``), with one
#: meaning per conclusion: ``success`` "Finished" is a finished review, findings or
#: none; ``neutral`` is "Review rate limited"; ``skipped`` is path filters, a
#: paused review or a base branch with reviews off. Over the heads of the 40 most
#: recently updated PRs: 21 success, 10 neutral, 8 skipped, 1 with no run. Over a
#: second, wider sample of the 60 most recently updated PRs, every one of the 32 heads with a
#: success also had a CodeRabbit review object or summary range at that exact head.
#: Only ``success`` counts: the findings themselves are still scored by the
#: inline and body scanners.
CHECK_RUN_REVIEWS = (
    CheckRunReview(
        login="coderabbitai[bot]", check_name="CodeRabbit", app_id=347564, app_slug="coderabbitai"
    ),
)
#: The parsers the merge gate's scanners implement, by the name a format binds to.
PARSERS = frozenset({"codex-badge", "coderabbit-header", "devin-marker", "codeql"})
# A GitHub APP's REST login: its lowercase slug plus the `[bot]` suffix. REQUIRED,
# not optional: a human account's login can never contain `[`, so the suffix is what
# proves a reviewer is an App. Without it a session's OWN account could stand in
# for the primary with its own review.
# Lowercase-only because App slugs are, and GitHub compares logins case-blind: a
# `CodeRabbitAI[bot]` entry would otherwise match nothing and silently do nothing.
# Bounded and anchored, so a login cannot put markup into gate output.
_LOGIN_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,38}\[bot\]$")


@dataclass(frozen=True)
class Reviewer:
    """One known review format. ``login`` is the REST login (``…[bot]``)."""

    login: str
    parser: str
    surface_only: bool = False


# Which parser reads each known reviewer's findings. This confers NO trust: the
# primary is CODEX_LOGIN, and stand-ins are decided by `is_substitute_candidate`.
# `surface_only` findings are shown, never counted or scored.
KNOWN_FORMATS: tuple[Reviewer, ...] = (
    Reviewer(login=CODEX_LOGIN, parser="codex-badge"),
    Reviewer(login="devin-ai-integration[bot]", parser="devin-marker"),
    Reviewer(login="coderabbitai[bot]", parser="coderabbit-header"),
    Reviewer(login="github-advanced-security[bot]", parser="codeql", surface_only=True),
)


def _validate(formats: tuple[Reviewer, ...]) -> None:
    """Raise ValueError when ``formats`` breaks an invariant.

    Run at import, so an edit that breaks one fails loudly there, and the merge
    gate's soft import turns that into a merge gate that blocks.
    """
    codex = [r for r in formats if r.login == CODEX_LOGIN]
    if not codex or codex[0].parser != "codex-badge":
        raise ValueError("the primary must be listed with the codex-badge parser")
    logins = [r.login for r in formats]
    if len(set(logins)) != len(logins):
        raise ValueError("a reviewer login is listed twice")
    for r in formats:
        if r.login in WORKFLOW_BOTS:
            raise ValueError(f"{r.login}: a workflow bot is never a reviewer")
        if not _LOGIN_RE.fullmatch(r.login):
            raise ValueError(f"{r.login!r} is not a GitHub App REST login")
        if r.parser not in PARSERS:
            raise ValueError(f"{r.login}: unregistered parser {r.parser!r}")
        if (r.parser == "codeql") != r.surface_only:
            # CodeQL, and only CodeQL, is surface-only: nothing scores its findings,
            # and the scanner has no display-only mode for the scored parsers, so
            # `surface_only` on one of them would silently still score.
            raise ValueError(f"{r.login}: surface_only goes with parser 'codeql', and only there")


_validate(KNOWN_FORMATS)


def primary_reviewer_login() -> str:
    """THE primary reviewer's REST login: the one merge freshness asks for."""
    return CODEX_LOGIN


def enforced_logins() -> dict[str, frozenset[str]]:
    """``{parser: logins}`` — which parser the merge gate reads each known login's
    findings with."""
    by_parser: dict[str, set[str]] = {}
    for reviewer in KNOWN_FORMATS:
        by_parser.setdefault(reviewer.parser, set()).add(reviewer.login)
    return {parser: frozenset(logins) for parser, logins in by_parser.items()}


def surface_only_logins() -> frozenset[str]:
    """Known reviewers whose findings are shown, never counted (CodeQL)."""
    return frozenset(r.login for r in KNOWN_FORMATS if r.surface_only)


def is_substitute_candidate(login: str, user_type: str) -> bool:
    """Whether a review by ``login`` may stand in for the primary's under
    ``# substitute-review`` (which the owner still approves per use).

    Any Bot-typed GitHub App qualifies — a new reviewer needs no list entry —
    except the primary itself, a bot the PR's own workflow can drive, and a
    surface-only reviewer, whose findings nothing scores.
    """
    return (
        user_type == "Bot"
        and isinstance(login, str)
        and _LOGIN_RE.fullmatch(login) is not None
        and login != CODEX_LOGIN
        and login not in WORKFLOW_BOTS
        and login not in surface_only_logins()
    )


# ── Per-reviewer severity parsers (moved from the merge gate, unchanged) ──────
# Codex posts its actual P1/P2 findings ONLY as inline review comments, each
# opening with a severity badge.
INLINE_P1_RE = re.compile(r"!\[P1 Badge\]")
INLINE_P2_RE = re.compile(r"!\[P2 Badge\]")

# The documented ladder. An unrecognised level is NON-BLOCKING (surfaced with a
# canary) — a severity name this set has not seen must not silently start
# blocking every PR the moment the vendor adds one.
CR_SEVERITIES = frozenset({"critical", "major", "minor", "trivial", "info"})

# ONE header field: an italic span carrying no interior underscore. Anchored
# whole (`^…$`) so a field is recognised only as a complete span, never as a
# substring found somewhere inside one.
#
# The 64-char bound is deliberately double the observed ceiling, not tight to
# it. MEASURED across 124 real findings, the longest category field is
# `📐 Maintainability & Code Quality` at EXACTLY 32 characters — so a 32-char
# bound sits precisely on live data, and a vendor renaming one category one
# character longer would push a genuine Critical into the non-blocking path.
# The bound is a sanity check against runaway prose, not a filter doing real
# work, so it costs nothing to give it real headroom.
#
# TWO delimiters (#2992). Through 2026-10-05 CodeRabbit wrote each field in
# italics (`_⚠️ Potential issue_ | _🟠 Major_`); from 2026-10-06 in bold
# (`**🩺 Stability & Availability** | **🟠 Major** | **⚡ Quick win**`). MEASURED
# over this repo's 976 top-level CodeRabbit inline comments to 2026-10-07: 961
# italic headers, the last on 10-05; 15 bold, the first on 10-06. Group 1 is the
# italic text, group 2 the bold; read a match
# through :func:`cr_header_fields`, never by group number.
CR_HEADER_FIELD_RE = re.compile(r"^(?:_([^_\n]{1,64})_|\*\*([^*\n]{1,64})\*\*)$")

# THIRD layout, in two steps. MEASURED over all 1,162 top-level CodeRabbit inline
# comments in this repo to 2026-10-31: from 2026-10-17 the body opens with
# `<!-- coderabbit-ai-generated:v1 -->` ahead of the bold-pipe header (28), and
# from 2026-10-25 the header draws the level's icon as HTML and joins its fields
# with a middle dot (63 of 63):
# `**<picture><img src="…/major-16.svg" …></picture> Major** · **Category** · **Effort**`.
# The comment line ended the header search, the icon pushed the first field past
# the 64-character bound, and the dot is not a `|`, so all 91 fell to the
# unknown-format canary and no Major or Critical among them (1 Critical, 21 Major)
# reached the always-fix floor. A lone comment line is skipped (cr_severity), the
# icon is removed before a line is read, and `_cr_field_chunks` splits.
_CR_MIDDLE_DOT = "\u00b7"
#: Every real middle-dot header has three fields (level, category, effort).
_CR_MIDDLE_DOT_MIN_FIELDS = 3
#: CodeRabbit's own marker comment; the only comment line skipped before a header.
_CR_MARKER_PREFIX = "<!-- coderabbit-"


def _strip_icon_markup(line: str) -> str:
    """``line`` without ``<picture>…</picture>`` spans or bare ``<img …>`` tags.

    Plain ``str.find`` scanning rather than a regex: this runs on third-party text
    on a hook path, where a backtracking pattern turned quadratic once already
    (``cr_header_shaped``). Each step jumps to the next ``<picture`` or ``<img``,
    so other ``<`` characters cost nothing. An unclosed span is left in place, so
    the field reads only if it still fits the field bound, and then only the
    level word after it.
    """
    if "<picture" not in line and "<img" not in line:
        return line
    out: list[str] = []
    i = 0
    # Each next position is cached and searched again only once the scan has passed
    # it; -1 (none left) is never searched again. So every character is scanned a
    # bounded number of times and the strip stays linear.
    pic, img = line.find("<picture"), line.find("<img")
    while True:
        if 0 <= pic < i:
            pic = line.find("<picture", i)
        if 0 <= img < i:
            img = line.find("<img", i)
        j = min(pic, img) if pic >= 0 and img >= 0 else max(pic, img)
        if j < 0:
            out.append(line[i:])
            break
        out.append(line[i:j])
        if j == pic:
            end, close = line.find("</picture>", j), len("</picture>")
        else:
            end, close = line.find(">", j), 1
        if end < 0:
            out.append(line[j:])
            break
        i = end + close
    return "".join(out)


def is_cr_marker_line(line: str) -> bool:
    """Whether a stripped ``line`` is CodeRabbit's marker comment and nothing else
    (``<!-- coderabbit-ai-generated:v1 -->``).

    The third layout opens with it, ahead of the header. Only CodeRabbit's own
    marker is skipped, and only when it is the whole line: any other comment, or
    text beside this one, ends the header search exactly as it did before.
    """
    return (
        line.startswith(_CR_MARKER_PREFIX)
        and line.endswith("-->")
        and len(line) >= 7
        and line.find("-->", 4) == len(line) - 3
    )


# A line that LOOKS like an attempted severity header — field markers and a
# field separator — used only to tell "not a header" apart from "a header this
# code failed to parse". Conflating those two makes an unparsed finding print
# as "below Major", a false statement about a level that was never read.
def _cr_field_chunks(line: str) -> list[str]:
    """A header line split into its fields, icons removed.

    ``|`` splits whenever the line has one, so a pipe header whose field holds a
    middle dot (`**Security · Privacy** | **🟠 Major** | …`) reads exactly as it
    always did. Only a line with no ``|`` splits on the middle dot, and only into
    three or more fields, the shape every real third-layout header has: a
    shorter split is prose and is returned whole, so it is not a header.
    """
    line = _strip_icon_markup(line)
    if "|" in line:
        return line.split("|")
    chunks = line.split(_CR_MIDDLE_DOT)
    return chunks if len(chunks) >= _CR_MIDDLE_DOT_MIN_FIELDS else [line]


def cr_header_shaped(line: str) -> bool:
    """Whether ``line`` LOOKS like a header: opens and closes with one field
    delimiter and has a field separator between (``|``, or the third layout's
    middle dot, see ``_cr_field_chunks``). Linear on purpose: the regex form
    (``^_.*\\|.*_$``) is quadratic on a long pipe-heavy line of third-party text,
    on a hook path (MEASURED: 3.4 s on a 60k-character line)."""
    chunks = _cr_field_chunks(line)
    if len(chunks) < 2:
        return False
    line = _strip_icon_markup(line)
    if len(line) > 2 and line.startswith("_") and line.endswith("_"):
        return True  # the italic shape, exactly as the regex it replaced read it
    # Bold: the FIRST field must itself be a complete bold span. A bold TITLE that
    # holds a pipe (`**Prefer `str | None` here.**`) opens and closes with `**`
    # too, and reading it as an unreadable header would count a Trivial's round.
    first = chunks[0].strip()
    m = CR_HEADER_FIELD_RE.match(first)
    return line.endswith("**") and m is not None and m.group(2) is not None


def cr_header_fields(line: str, *, skip_partial: bool = False) -> list[str] | None:
    """The text of each header field on ``line`` (``_cr_field_chunks``), or None.

    A field is a COMPLETE italic or bold span (``CR_HEADER_FIELD_RE``). With
    ``skip_partial`` a chunk that is not one is dropped (the review-body reader,
    whose header can share a line with prose); without it, any such chunk means
    the line is not a header. A BOLD field counts only on a line with a field
    separator: CodeRabbit's finding TITLE is a lone bold line, and reading it as a
    one-field header would make every finding's title an unreadable header. Every
    real bold header has three or more fields. The price: a bold header of ONE
    field (never observed) reads as no header rather than as unknown format. An
    italic field keeps its old reading, alone or not; a line with a ``|`` splits
    only on ``|``, so every pipe header, italic or bold, parses exactly as before.
    """
    chunks = _cr_field_chunks(line)
    fields: list[str] = []
    for chunk in chunks:
        m = CR_HEADER_FIELD_RE.match(chunk.strip())
        if m is None or (m.group(2) is not None and len(chunks) < 2):
            if skip_partial:
                continue
            return None
        fields.append(m.group(1) if m.group(1) is not None else m.group(2))
    return fields


DEVIN_META_PREFIX = "<!-- devin-review-comment "

DEVIN_MARKERS: dict[str, str] = {
    "🔴": "floor",  # severe bug
    "🟥": "floor",  # critical security
    "🟡": "minor",  # non-severe bug
    "🟨": "minor",  # security warning
    "🔍": "analysis",  # informational — asserts no defect
}


def cr_severity(body: str) -> tuple[str | None, bool]:
    """Severity read from a CodeRabbit finding's header LINE. -> (level, header_seen)

    Anchored to the header rather than searched for anywhere in the body, because
    a review-bot comment is a CODE-BEARING DOCUMENT: it quotes the diff and embeds
    ```suggestion``` blocks. `_` is simultaneously CodeRabbit's severity delimiter,
    markdown emphasis, AND the snake_case separator, so a body-wide search for a
    `_`-delimited severity word matches ordinary source. MEASURED against this
    repo, a whole-body search matched `MAX_CRITICAL_ERRORS`, `def is_major_bump`,
    the prose NEGATION `_not critical_`, the path `runtime_critical_path.py` —
    152 such tokens — and, self-demonstratingly, this feature's own test fixture
    `_CR_MAJOR_BODY`. A *Minor* finding quoting any one of them would have blocked
    the merge and been reported as "Critical/Major": worse than the blindness it
    replaces, since issue #1642 warns that poor precision trains reflex overrides.

    Every field must be a COMPLETE italic or bold span, so a line is accepted as a header
    only if it is entirely one. Severity is read as the field's LAST word, never
    by position — one observed finding omits the severity field entirely, and a
    positional read would take the effort field ("Heavy lift") for a severity.
    The emoji is deliberately not matched: only Minor and Major were ever observed
    across 104 findings, so the emoji for Critical, Trivial and Info is unknown
    here and guessing it would silently miss the most severe level.

    `header_seen` separates "a CodeRabbit finding whose level we do not recognise"
    from "a comment with no severity header at all". Neither blocks; only the
    first is a canary worth printing. A line that LOOKS like a header but does
    not fully parse counts as SEEN — reporting it as "below Major" would be a
    false statement about a level this code never actually read.

    The header is the first non-blank line, except that CodeRabbit's own marker
    comment ahead of it is skipped (``is_cr_marker_line``); a line's icon markup
    is removed and its fields split as ``_cr_field_chunks`` describes.
    """
    for line in body.split("\n"):
        stripped = line.strip()
        if not stripped or is_cr_marker_line(stripped):
            continue  # the third layout opens with a marker comment
        fields = cr_header_fields(stripped)
        if fields is None:
            # Header-SHAPED but unparseable is a canary, not a clean miss.
            return None, cr_header_shaped(stripped)
        hits = []
        for text in fields:
            words = text.split()
            if words and words[-1].casefold() in CR_SEVERITIES:
                hits.append(words[-1].casefold())
        if len(set(hits)) == 1 and hits:
            # Exactly one DISTINCT level — including the unanimous-duplicate
            # case (`_Business Critical_ | _🔴 Critical_`), where demoting a
            # real Critical to the non-blocking canary would be the worse read.
            return hits[0], True
        if len(hits) > 1:
            # Two severity-looking fields (`_Business Critical_ | _🟡 Minor_`)
            # is a format this code cannot adjudicate. First-match-wins read
            # that example as Critical — a false block; last-match-wins would
            # hide a real Major behind a decorative trailing field. Neither
            # guess is safe, so it is reported as unknown, the canary path
            # (Codex P2, PR #1677).
            return None, True
        return None, True  # a header, but no field names a level we know
    return None, False


# CodeRabbit bundles SEVERAL findings into ONE inline comment, separated by a
# markdown rule, when they land near each other in the diff. Each segment is
# its own finding with its own severity.
# At most THREE leading spaces: CommonMark reads a 4+-space-indented rule as
# CODE, and CodeRabbit quotes markdown as indented code blocks — an indented
# `---` inside quoted code must not become a finding boundary (Codex P2, #1677).
CR_FINDING_SPLIT_RE = re.compile(r"^ {0,3}-{3,}\s*$", re.M)


#: An opening or closing code fence: three-or-more backticks/tildes, then an
#: optional info string. Captured separately because CommonMark's CLOSING rule
#: depends on both — same character, at least as long, and no info string.
CR_FENCE_RE = re.compile(r"^(`{3,}|~{3,})(.*)$")


def cr_markup_mask(body: str) -> list[bool]:
    """Per line: True when it sits inside a fenced block OR a ``<details>`` section.

    The union, for callers that treat both as quoted content. A caller that must
    keep ``<details>`` VISIBLE — the outside-diff parser, whose findings are
    nested two levels deep inside them by construction — takes the fence half
    alone from ``cr_masks``. Both halves come from one implementation on
    purpose: fence tracking is subtle (CommonMark close rules, the four-backtick
    suggestion case, the unclosed-fence recovery), and a second copy of it is
    how #1677 would come back on a surface nobody re-reads.
    """
    fence_mask, details_mask = cr_masks(body)
    return [f or d for f, d in zip(fence_mask, details_mask, strict=True)]


def cr_masks(body: str, bq_depths: list[int] | None = None) -> tuple[list[bool], list[bool]]:
    """``(fence_mask, details_mask)`` per line — the two kept SEPARATE.

    Per line: True when it sits inside a fenced block or a ``<details>`` section.

    Shared by the splitter and the title extractor because they MUST agree about
    what is quoted content. They did not: the title extractor skipped fences while
    the splitter cut across them, so a horizontal rule inside a ```suggestion```
    manufactured a finding out of quoted markdown — which the title extractor then
    could only name by its severity header.

    MEASURED before the fix, on a body CodeRabbit plausibly emits (a Minor whose
    suggestion edits a markdown file containing a rule and an italic two-field
    line): one Minor finding split into two, the second reading as a MAJOR, and a
    non-blocking review blocking the merge on the strength of quoted code.

    Fence lines and the ``<details>`` tags themselves count as markup — they are
    never finding content. ``<details>`` is tracked only OUTSIDE a fence, matching
    how a markdown renderer reads it.
    """
    lines = body.split("\n")
    # Fence and <details> contributions are tracked as SEPARATE masks and OR'd
    # at the end, because each has an unclosed-construct recovery that clears
    # its own contribution — and clearing a single combined mask would also
    # unmask the OTHER construct's quoted content, silently re-opening the
    # fence bug whenever a fence sits inside an unclosed <details>.
    fence_mask = [False] * len(lines)
    details_mask = [False] * len(lines)
    fence_char: str | None = None
    fence_len = 0
    fence_opened_at: int | None = None
    # The blockquote depth the OPEN fence was opened at. A renderer scopes a
    # fence to its container, so only a delimiter in the SAME container can
    # close it; `bq_depths` is None for callers reading text that never had a
    # quote prefix stripped, and every depth is then 0, which is exactly the
    # previous behaviour.
    fence_bq = 0
    details_depth = 0
    details_opened_at: int | None = None
    for idx, line in enumerate(lines):
        depth = bq_depths[idx] if bq_depths is not None and idx < len(bq_depths) else 0
        stripped = line.strip()
        # CommonMark gives fence DELIMITERS at most three leading spaces; a
        # 4+-space-indented backtick run is code CONTENT. Stripping first and
        # matching meant an indented ```` line inside a four-backtick
        # suggestion closed the outer fence (Codex P2, #1677).
        indent = len(line) - len(line.lstrip(" \t"))
        fence = CR_FENCE_RE.match(stripped) if indent <= 3 else None
        if fence:
            run, info = fence.group(1), fence.group(2).strip()
            if fence_char is None:
                fence_char, fence_len, fence_opened_at = run[0], len(run), idx
                fence_bq = depth
            elif depth == fence_bq and run[0] == fence_char and len(run) >= fence_len and not info:
                # CommonMark: a closing fence uses the SAME character, is at
                # least as long as the opener, and carries NO info string.
                # Toggling on any fence line broke on CodeRabbit's own output:
                # it wraps a suggestion in FOUR backticks precisely when the
                # suggested markdown contains a three-backtick fence, so the
                # inner ```md closed the outer block and everything after it —
                # a quoted `---` and a Major-shaped header — was read as real
                # findings, blocking a merge on the strength of quoted content
                # (Codex P2, PR #1677).
                fence_char, fence_len, fence_opened_at = None, 0, None
            fence_mask[idx] = True
            continue
        if fence_char is not None:
            fence_mask[idx] = True
            continue
        low = stripped.casefold()
        if low.startswith("<details"):
            # Nesting is a DEPTH, not a boolean: valid nested <details> meant
            # the INNER close unmasked the rest of the outer collapsed section,
            # so a quoted rule + severity header there manufactured a blocking
            # finding out of collapsed content (Codex P2, PR #1677).
            if details_depth == 0:
                details_opened_at = idx
            details_depth += 1
            details_mask[idx] = True
            continue
        if low.startswith("</details"):
            details_depth = max(0, details_depth - 1)
            if details_depth == 0:
                details_opened_at = None
            details_mask[idx] = True
            continue
        details_mask[idx] = details_depth > 0
    if fence_opened_at is not None:
        # An UNCLOSED fence. CommonMark says it runs to the end of the document,
        # and masking to the end is therefore "correct" — but this mask decides
        # what the merge gate is allowed to SEE, and hiding every finding after a
        # stray backtick run is the fail-OPEN direction: a real Critical goes
        # unreported and the merge proceeds. A phantom finding, the other error,
        # blocks loudly and gets looked at. So a fence that never closes is
        # treated as ordinary content from the line it opened on.
        for i in range(fence_opened_at, len(lines)):
            fence_mask[i] = False
    if details_opened_at is not None:
        # An UNCLOSED <details> gets the same recovery for the same reason: a
        # stray tag must not hide a later genuine Major from the gate. Only the
        # details CONTRIBUTION is cleared — quoted fenced content inside the
        # section stays masked via fence_mask. A complete inner section between
        # the unclosed opener and end-of-body is unmasked too; that is the
        # phantom-finding direction, which blocks loudly, and is accepted for
        # the same reason the fence recovery accepts it (Codex P2, PR #1677).
        for i in range(details_opened_at, len(lines)):
            details_mask[i] = False
    return fence_mask, details_mask


def cr_findings(body: str) -> list[str]:
    """Split one CodeRabbit comment into its individual findings.

    ONE GitHub comment is not one finding. CodeRabbit bundles several into a
    single inline comment, separated by a markdown rule, when they land near
    each other in the diff. Reading only the first is the ORIGINAL BUG of this
    feature reincarnated one level down — read, then silently dropped.

    MEASURED on live PR #1647, comment id 3925021846: one comment carrying two
    distinct Major findings. Before this split, `cr_severity` returned the
    first and the second existed nowhere in the gate's output. The dangerous
    ordering is Minor-then-Major: the comment scored as `minor`, landed in the
    advisory list, and printed "below Major, NOT counted" — a false claim about
    a Major that was never seen at all.

    A segment carrying no header is folded into the previous one rather than
    treated as a finding: a rule inside prose is not a finding boundary, and
    splitting on it would invent findings that do not exist. That fold is not
    sufficient on its own — it only catches a rule whose following segment has no
    header, and quoted markdown routinely supplies one. Rules inside fenced or
    ``<details>`` content are therefore not boundaries at all (see
    ``cr_markup_mask``).
    """
    lines = body.split("\n")
    markup = cr_markup_mask(body)
    parts: list[str] = []
    current: list[str] = []
    for line, is_markup in zip(lines, markup, strict=True):
        if not is_markup and CR_FINDING_SPLIT_RE.match(line):
            parts.append("\n".join(current))
            current = []
            continue
        current.append(line)
    parts.append("\n".join(current))
    out: list[str] = []
    for part in parts:
        if not part.strip():
            continue
        _, header_seen = cr_severity(part)
        if header_seen or not out:
            out.append(part)
        else:
            out[-1] = out[-1] + "\n---\n" + part
    return out or [body]


def cr_levels(body: str) -> list[str | None]:
    """The level the merge gate reads for each finding in one CodeRabbit comment:
    the first header of each ``cr_findings`` segment, None where it is unreadable."""
    return [cr_severity(segment)[0] for segment in cr_findings(body)]


def devin_finding(body: str) -> tuple[str | None, str | None]:
    """``(finding_id, severity_class)`` for a Devin inline comment.

    ``severity_class`` is a value of ``DEVIN_MARKERS`` ("floor" / "minor" /
    "analysis"), or None when the comment is not in the recognised shape — no
    leading metadata tag, unparseable metadata, or a marker outside the closed
    set. None is FORMAT DRIFT: the caller surfaces it and never scores it.

    ``finding_id`` is Devin's own id from the metadata, used to count a finding
    ONCE however many times it was posted (measured: Devin sometimes posts one
    finding twice, as two comments with one id). None when the metadata could
    not be read.

    Linear, no regex: this runs on a hook path whose deadline is a security
    boundary, over third-party text, so a scan that can backtrack is a
    fail-open waiting for a long enough body. `find`/`split` cannot.
    """
    text = body.lstrip()
    if not text.startswith(DEVIN_META_PREFIX):
        return None, None
    end = text.find("-->", len(DEVIN_META_PREFIX))
    if end < 0:
        return None, None
    finding_id: str | None = None
    try:
        meta = json.loads(text[len(DEVIN_META_PREFIX) : end])
    except Exception:
        meta = None
    if isinstance(meta, dict) and isinstance(meta.get("id"), str) and meta["id"]:
        finding_id = meta["id"]
    rest = text[end + 3 :].split(None, 1)
    marker = rest[0] if rest else ""
    if finding_id is None:
        # Unreadable metadata is drift even when the marker looks familiar: the
        # id is what dedup and reply-grouping rest on, and scoring a finding we
        # cannot identify would let one post count twice.
        return None, None
    return finding_id, DEVIN_MARKERS.get(marker)


# ── What opens a review ROUND (read by scripts/review_budget.py) ──────────────
# A round is a head that drew findings. Only an EXPLICIT informational class is
# excluded: Codex P3, Devin 🔍, CodeRabbit trivial/info and its nitpick section
# (owner rulings 2026-09-29 and 2026-10-01). A comment a known parser cannot read
# still counts, and so does any top-level comment from a reviewer with no known
# format: a round counter that undercounts on drift fails open. MEASURED
# 2026-10-01 over 368 PRs: 0 unreadable Codex, Devin or CodeRabbit comments.
INLINE_P3_RE = re.compile(r"!\[P3 Badge\]")
CR_INFORMATIONAL = frozenset({"trivial", "info"})
# CodeRabbit's source footer (`_Source: Linters/SAST tools_`, plural too) is not
# a severity header. MEASURED 2026-11-12: 1 of 14 footers in 553 comments was
# plural, which the singular pattern read as a finding (#4460).
_CR_SOURCE_FOOTER_RE = re.compile(r"_Sources?: [^_]+_")
# CodeRabbit puts findings it could not anchor inline into its review BODY. The
# nitpick section is informational; these two carry findings. Bounded prefix for
# the section's emoji, so the scan stays linear on a third-party body.
_CR_BODY_FINDINGS_RE = re.compile(
    r"<summary>[^<\n]{0,40}?(?:Outside diff range|Duplicate) comments \((\d+)\)</summary>"
)
# Devin, too, can deliver findings in its review BODY with no inline comment
# (#5789, PR #5787): a `devin-review-body-findings <hash> <N>` marker, then one
# `devin-review-comment` metadata tag per finding. Its heading says "not directly
# in the diff", but #5787's finding sat inside the diff, so these are not treated
# as off-diff. The hash is bounded and holds no space, and the count is a plain
# digit run, so the scan stays linear on a third-party body.
_DEVIN_BODY_FINDINGS_RE = re.compile(r"<!-- devin-review-body-findings [^\s>]{1,200} ([0-9]+) -->")
# A count written with more digits than this saturates rather than reaching
# int(): a run past 4,300 digits makes int() raise, and the round counter
# already bounds the count before formatting it (`review_budget._round_source`).
_BODY_COUNT_MAX_DIGITS = 12
# What each known format writes in a review body when it posted findings. A
# review that declares findings but has no top-level comment left had them
# DELETED, and must not read as a clean review. MEASURED 2026-10-01 over 368 PRs:
# 1,088 reviews declare findings, every one with ≥1 top-level comment.
_DECLARES_FINDINGS = {
    "codex-badge": re.compile(r"\A\s*### 💡 Codex Review"),
    "coderabbit-header": re.compile(r"\*\*Actionable comments posted: [1-9]\d*\*\*"),
    # The group is the count `stated_inline_count` reads; `declares_findings`
    # only searches, so it changes nothing there.
    "devin-marker": re.compile(r"\*\*Devin Review\*\* found ([1-9]\d*) (?:new )?potential issues?"),
}
# Codex sometimes posts findings as an ISSUE comment ("💡 Codex Review" with P1/P2
# badges and permalinks) rather than a review. It names no `Reviewed commit:`;
# its head is the one full SHA in its permalinks. MEASURED 2026-10-01: 2 such
# comments in 368 PRs, each with exactly one distinct SHA.
_BLOB_SHA_RE = re.compile(r"/blob/([0-9a-f]{40})/")


def is_app_login(login: object) -> bool:
    """Whether ``login`` is a GitHub App's REST login (``…[bot]``)."""
    return isinstance(login, str) and _LOGIN_RE.fullmatch(login) is not None


def is_reply_wrapper(state: object, body: object, top_level: object) -> bool:
    """Whether a review record is the wrapper GitHub makes for a reply in a thread.

    Such a record names the head at reply time, but nobody reviewed that head. It
    has no body and no top-level comment. A record with no comment list at all
    reads the same way, which can only make a head count as reviewed less often.
    Any state other than APPROVED, CHANGES_REQUESTED or DISMISSED can be a
    wrapper (COMMENTED, PENDING, a missing or unknown state): an approval, a
    change request or a dismissed review with no text is still a review of the
    head, and a blank PENDING review vouches for no head. The round counter (``review_budget``) and the
    merge gate's Codex freshness check both read this one definition.
    """
    return (
        state not in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED")
        and (top_level is None or (isinstance(top_level, list) and not top_level))
        and (body is None or (isinstance(body, str) and not body.strip()))
    )


def _format_of(login: str) -> Reviewer | None:
    return next((r for r in KNOWN_FORMATS if r.login == login), None)


def is_finding(login: str, body: str) -> bool:
    """Whether one TOP-LEVEL inline comment by ``login`` is a finding for round
    counting. Unknown formats and unreadable comments count; only an explicit
    informational class does not."""
    fmt = _format_of(login)
    if fmt is None:
        return True
    if fmt.surface_only:
        return False
    if fmt.parser == "codex-badge":
        if INLINE_P1_RE.search(body) or INLINE_P2_RE.search(body):
            return True
        return INLINE_P3_RE.search(body) is None
    if fmt.parser == "devin-marker":
        return devin_finding(body)[1] != "analysis"
    # CodeRabbit can bundle several findings into one comment. The merge gate
    # splits it at a markdown rule (`cr_findings`) and reads each segment's first
    # header, and a segment above Trivial/Info counts. So does any other header
    # line that is not informational or that cannot be read: a Trivial header
    # ahead of a Major one with no rule between them must not hide the Major from
    # a counter that must never undercount (owner ruling, #4491). That scan reads
    # EVERY line, quoted ones included. The gate's fence and `<details>` mask is
    # not CommonMark (#1722): a whole-line inline span such as ```x``` opens it
    # and hides the rule and the Major after it, so a counter that trusted the
    # mask would undercount where it never did before (owner ruling, #4569). A
    # header quoted in fenced code therefore opens a round, which overcounts, the
    # direction a round counter may err in. A source footer line is not a header,
    # and a comment with no header at all counts.
    if any(level not in CR_INFORMATIONAL for level in cr_levels(body)):
        return True
    for line in body.split("\n"):
        if not line.strip():
            continue
        level, seen = cr_severity(line)
        footer = _CR_SOURCE_FOOTER_RE.fullmatch(line.strip())
        if seen and not footer and level not in CR_INFORMATIONAL:
            return True
    return False


def is_blocking(login: str, body: str) -> bool | None:
    """Whether one finding comment by ``login`` is at the always-fix floor:
    Codex P1, a Devin severe marker (🔴 🟥), or a CodeRabbit Critical or Major
    header as the merge gate reads it (``cr_levels``). False when it is
    readable and below the floor; None when its level cannot be read (an
    unknown format, a comment with no badge or marker, a segment whose first
    header is unreadable). Like the gate, it reads only the first header of each
    segment, so a Major after a Minor with no rule between them reads False
    (#4550). MEASURED 2026-11-11: 0 of 557 finding comments over 180 PRs read
    None, re-measured 2026-11-13 with this reader: 0 of 523. ``review_budget``
    states it per finding key, for the past-round-4 rules to read."""
    # Method for the figures above: every top-level inline comment on the open
    # and 100 latest merged PRs that ``is_finding`` counts (2026-11-11), and the
    # top-level CodeRabbit comments among the 3,000 newest review comments
    # (2026-11-13), read with this function (REST pulls/<n>/comments).
    fmt = _format_of(login)
    if fmt is None or fmt.surface_only:
        return None
    if fmt.parser == "codex-badge":
        if INLINE_P1_RE.search(body):
            return True
        if INLINE_P2_RE.search(body) or INLINE_P3_RE.search(body):
            return False
        return None
    if fmt.parser == "devin-marker":
        level = devin_finding(body)[1]
        return None if level is None else level == "floor"
    levels = cr_levels(body)
    if any(level in ("critical", "major") for level in levels):
        return True
    return None if any(level is None for level in levels) else False


def body_finding_count(login: str, body: str) -> int:
    """Findings a known reviewer delivered in its review BODY: CodeRabbit's
    outside-diff and duplicate sections, and Devin's body findings. Zero for
    every other format.

    For Devin (``_devin_body_counts``) the count is its body-findings marker
    sum when that equals its metadata tag count (Devin's real shape: one tag
    per body finding), the tag count when there is no marker, and the larger of
    the two when they disagree: an over-count only opens a round, never hides
    one."""
    fmt = _format_of(login)
    if fmt is None:
        return 0
    if fmt.parser == "devin-marker":
        marked, tags = _devin_body_counts(body)
        return tags if marked is None else max(marked, tags)
    if fmt.parser != "coderabbit-header":
        return 0
    return sum(_bounded_count(m.group(1)) for m in _CR_BODY_FINDINGS_RE.finditer(body))


def _devin_body_counts(body: str) -> tuple[int | None, int]:
    """``(marker sum or None with no marker, metadata tag count)`` of a Devin
    body, read outside fenced code blocks (``cr_masks``' fence half), so text
    quoted in a fence counts as neither. The ``<details>`` half is not used:
    Devin's real tags sit inside a ``<details>`` section. A marker or tag
    quoted elsewhere (inline code, a blockquote) still reads; the consistency
    rule in ``stated_inline_count`` is what keeps that from hiding a deletion."""
    fence_mask, _ = cr_masks(body)
    visible = "\n".join(
        "" if masked else line for line, masked in zip(body.split("\n"), fence_mask, strict=True)
    )
    markers = [m.group(1) for m in _DEVIN_BODY_FINDINGS_RE.finditer(visible)]
    marked = sum(_bounded_count(digits) for digits in markers) if markers else None
    return marked, visible.count(DEVIN_META_PREFIX)


def _bounded_count(digits: str) -> int:
    """A reviewer-written digit run as an int, saturating instead of reaching
    int() past ``_BODY_COUNT_MAX_DIGITS`` (int() raises past 4,300 digits)."""
    if len(digits) > _BODY_COUNT_MAX_DIGITS:
        return 10**_BODY_COUNT_MAX_DIGITS
    return int(digits)


def stated_inline_count(login: str, body: str) -> int | None:
    """How many INLINE comments a Devin review body says it posted: its one
    "found N" count less the findings its body-findings markers say it
    delivered in the body itself (#5789).

    The marker is trusted only when its sum equals the body's metadata tag
    count (Devin's real shape, #5787: marker 1, one tag). A marker that
    disagrees with the tags, such as one quoted from a reviewed file, makes the
    body inconsistent and this None, so a planted large count cannot explain
    away a deleted inline comment. With no marker nothing is subtracted:
    tags alone still count as body findings (``body_finding_count``), but
    quoted tags must not explain away a deletion either.

    None also when the body states no single count, and for every other
    reviewer: CodeRabbit's count is not read here (its own body sections and
    posted count are separate, and left as they are).

    The round counter reads a positive value, or a None from a Devin body that
    declares findings and has body findings, with no surviving top-level
    comment as deleted findings; with some comment surviving it stays a
    readable round (partial deletion is not caught, as for every reviewer).
    The merge gate's ``[possibly deleted]`` note compares a non-None value
    with the comments present."""
    fmt = _format_of(login)
    if fmt is None or fmt.parser != "devin-marker":
        return None
    counts = _DECLARES_FINDINGS["devin-marker"].findall(body)
    if len(counts) != 1:
        return None
    marked, tags = _devin_body_counts(body)
    if marked is not None and marked != tags:
        return None
    return max(0, _bounded_count(counts[0]) - (marked or 0))


def declares_findings(login: str, body: str) -> bool:
    """Whether a known reviewer's review body says it posted findings."""
    fmt = _format_of(login)
    pattern = _DECLARES_FINDINGS.get(fmt.parser) if fmt else None
    return bool(pattern and pattern.search(body))


def codex_comment_finding_head(body: str) -> tuple[bool, str | None]:
    """``(is_findings_comment, head)`` for an issue comment by the primary.

    ``head`` is None when the comment carries P1/P2 findings but not exactly one
    distinct permalink SHA, so the caller can refuse rather than guess.
    """
    if not (INLINE_P1_RE.search(body) or INLINE_P2_RE.search(body)):
        return False, None
    shas = set(_BLOB_SHA_RE.findall(body))
    return True, (shas.pop() if len(shas) == 1 else None)
