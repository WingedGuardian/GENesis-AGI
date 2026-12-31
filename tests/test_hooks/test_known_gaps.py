"""Whether a PR body states its known gaps: the reader, and the merge gate's row.

`known_gaps.state` is the one reading of "this body has a `## Known gaps` section
with something under it". The merge gate's `--check-pr` prints it as an advisory
`known-gaps` row and never counts it toward the verdict. The rule mirrors the
build skill and the PR template: a heading whose only content is the template's
comment is no section.

What no test here can do: tell whether the reasons a builder writes are true.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from tests.test_hooks.test_merge_gate_characterization import (  # noqa: F401 - autouse fixtures
    HEAD,
    REPO,
    _hermetic_pr_files,
    _mod,
    _no_session_markers,
    _pin_canonical_public_repo,
    _report_env,
    _reset_merge_deadline,
    _scheduled_marker,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location(
    "known_gaps", REPO_ROOT / "scripts" / "hooks" / "known_gaps.py"
)
known_gaps = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(known_gaps)
TEMPLATE = REPO_ROOT / ".github" / "PULL_REQUEST_TEMPLATE.md"


@pytest.fixture(scope="module")
def parse():
    md = _mod._rework_markdown()
    assert md is not None, "the CommonMark parser must load in the test tree"
    return md.parse


def _kind(body, parse):
    return known_gaps.state(body, parse)[0]


@pytest.mark.parametrize(
    ("body", "kind"),
    [
        ("## Known gaps\n\n- the retry cap is fixed at 3: the spec left it open\n", "stated"),
        ("## Known gaps\n\nNone.\n", "none"),
        ("## Known gaps\n\nNone\n", "none"),
        ("## Known gaps\n- **None**\n", "none"),
        ("## Known gaps\n\n_None._\n", "none"),
        ("Summary only.\n", "missing"),
        ("", "missing"),
        ("## Known gaps\n\n<!-- list them -->\n\n## Testing\n\nran it\n", "empty"),
        ("## Known gaps\n\n---\n\n## Testing\n", "empty"),
        ("## Known gaps\n\n- \n\n## Testing\n", "empty"),
        ("## Known gaps\n\n\u200b\n", "empty"),
        ("## Known gaps\nNone.\u200b\n", "none"),
        ("## Known gaps\n\n<details>\n\n## Testing\n", "empty"),
        ("## Known gaps\n\n## Known gaps\n\nNone.\n", "none"),
        ("## Known gaps\n<!-- x -->\n## Known gaps\n- a gap, with its reason\n", "stated"),
        ("## Known gaps and limits\n\n- a gap\n", "stated"),
        ("### Known Gaps\nNone.\n", "none"),
        ("## Known\xa0gaps\nNone.\n", "none"),
        # a no-break space after the hashes is not an ATX heading: it renders as text
        ("## Known gaps\n##\xa0Testing\n- ran it\n", "stated"),
        ("```\n## Known gaps\nNone.\n```\n", "missing"),
        ("## Known gaps\n\n```\nsomething\n```\n", "empty"),
        ("Known gaps\n----------\nNone.\n", "missing"),
        ("> ## Known gaps\n> None.\n", "missing"),
        ("## Known gaps\r\n\r\nNone.\r\n", "none"),
        ("## Known gaps\n\nNone.\n- one more, with its reason\n", "stated"),
        ("## Known gapsmith\nNone.\n", "missing"),
        ("# Known gaps\nNone.\n", "missing"),
        ("## Known gaps\n### Parser\n- a gap, with its reason\n## Testing\n", "stated"),
        ("## Known gaps\n### Parser\n## Testing\n- ran it\n", "empty"),
        ("### Known gaps\n## Testing\n- ran it\n", "empty"),
        ("## Known gaps\n<!-- list them -->\n\nOpened-by-session: 1234abcd\n", "empty"),
        ("## Known gaps\nNone.\n\nLedger: 0123456789abcdef0123456789abcdef\n", "none"),
        ("## Known gaps\nNone.\nE2E: none — docs only\nOpened-by-session: 1234abcd\n", "none"),
        ("## Known gaps\n\nn/a\n", "stated"),
        ("## Known gaps\n\nSplit: PR 1 of 2\n", "empty"),
        ("## Known gaps\n- Spec: item 3 not built, because Z\n", "stated"),
        ("## Known gaps\n\nNo known gaps.\n", "stated"),
        ("## Known gaps\n\n    None.\n", "empty"),
        ("## Known gaps\n\n<!--\nlist them\n-->\n", "empty"),
        ("## Known gaps\n\n<!--\nlist them\n-->\nNone.\n", "none"),
        ("## Known gaps\n> None.\n", "none"),
    ],
)
def test_state_reads_the_section_as_the_convention_defines_it(body, kind, parse):
    assert _kind(body, parse) == kind


# The members of the classes the round-1 review and its class audit found: each
# reads the body as GitHub renders it.
@pytest.mark.parametrize(
    ("body", "kind"),
    [
        # a heading inside a list item or a quote is not a section
        ("- Notes:\n  ## Known gaps\n  None.\n", "missing"),
        ("- Notes:\n   ## Known gaps\n   None.\n", "missing"),
        ("1. Notes:\n   ## Known gaps\n   None.\n", "missing"),
        ("- x\n\n  ## Known gaps\n\n  None.\n", "missing"),
        ("* x\n  ### Known gaps\n  - gap\n", "missing"),
        # ... and does not end one
        ("## Known gaps\n-\n  ## Notes\n- a real gap, with reason\n", "stated"),
        # a deeper heading that also says "Known gaps" groups entries, never reopens
        ("## Known gaps\n### Known gaps in parser\n### Runtime\n- entry\n", "stated"),
        ("## Known gaps\n### Known gaps\n### Runtime\n- e\n", "stated"),
        ("## Known gaps\n#### Known gaps\n### Other\n- e\n", "stated"),
        ("### Known gaps\n## Known gaps\n- gap\n", "stated"),
        ("## Known gaps ##\nNone.\n", "none"),
        ("## Known gaps\n##\n- gap\n", "empty"),
        # a comment opener that is not a comment hides nothing
        ("Use `<!--` to open.\n\n## Known gaps\n\nNone.\n", "none"),
        ("Use ``<!--`` to open.\n\n## Known gaps\n\nNone.\n", "none"),
        ('<a title="<!--">x</a>\n\n## Known gaps\n\nNone.\n', "none"),
        ("    <!-- example\n\n## Known gaps\n\nNone.\n", "none"),
        ("a \\<!-- b\n\n## Known gaps\n\nNone.\n", "none"),
        ("> ```\n> <!--\n> ```\n\n## Known gaps\n\nNone.\n", "none"),
        # a real comment still hides, and a raw HTML block is not a heading
        ("<!-- template\n## Known gaps\nNone.\n", "missing"),
        ("<pre>\n## Known gaps\nNone.\n</pre>\n", "missing"),
        # only `None` and `None.` read as none
        ("## Known gaps\n\nNone...\n", "stated"),
        ("## Known gaps\n\nNone .\n", "stated"),
        ("## Known gaps\n\nN_o_n_e\n", "stated"),
        ("## Known gaps\n\n*None.*\n", "none"),
        # body labels the tooling writes end the section
        ("## Known gaps\n\nMain-fix: 12345\n", "empty"),
        ("## Known gaps\nNone.\nMain-fix: 12345\n", "none"),
        ("## Known gaps\n\nCC-Gate-Soak: 2.1.246 ok\n", "empty"),
        ("## Known gaps\n\nNone.\n\nCloses #6000\n", "none"),
        ("## Known gaps\nNone.\nfixes #123\n", "none"),
        ("## Known gaps\nNone.\nRefs owner/repo#12\n", "none"),
        ("## Known gaps\n\nledger: 0123456789abcdef0123456789abcdef\n", "empty"),
        ("## Known gaps\n\nfollowup: 0123456789abcdef0123456789abcdef\n", "empty"),
        # ... but prose that merely starts like one is an entry
        ("## Known gaps\n\nCloses #12 is not built here, because Z\n", "stated"),
        ("## Known gaps\n\nspec: item 3 not built, because Z\n", "stated"),
        # every GitHub closing keyword, with a colon or a list of issues
        ("## Known gaps\nNone.\nFixed #12\n", "none"),
        ("## Known gaps\nNone.\nClose #12\n", "none"),
        ("## Known gaps\nNone.\nCloses: #12\n", "none"),
        ("## Known gaps\nNone.\nCloses #1, #2\n", "none"),
        ("## Known gaps\nNone.\nResolved owner/repo#3 and #4\n", "none"),
        # HTML blocks are read for their text, comments and tags removed
        ("## Known gaps\n\n<div>a gap, because Z</div>\n", "stated"),
        ("## Known gaps\n\n<div>None.</div>\n", "none"),
        ("## Known gaps\n\n<div>&nbsp;</div>\n", "empty"),
        ("## Known gaps\n\n<div>N&#111;ne.</div>\n", "none"),
        ("## Known gaps\n\n<div>a &lt;b&gt; gap</div>\n", "stated"),
        # the heading must START with "Known gaps"; format characters in it are ignored
        ("## Our known gaps\nNone.\n", "missing"),
        ("## Known\u200b gaps\nNone.\n", "none"),
        # inline code is text; punctuation alone is not
        ("## Known gaps\n\n- `RETRY_CAP`\n", "stated"),
        ("## Known gaps\n\n...\n", "empty"),
    ],
)
def test_state_reads_the_body_as_it_renders(body, kind, parse):
    assert _kind(body, parse) == kind


@pytest.mark.parametrize(
    ("body", "kind"),
    [
        # a `<` or `>` inside a quoted attribute value is part of the tag (#6254)
        ('## Known gaps\n\n<div title="a<b">None.</div>\n', "none"),
        ('## Known gaps\n\n<div title="a<b"></div>\n', "empty"),
        ("## Known gaps\n\n<div title='a<b'>None.</div>\n", "none"),
        ('## Known gaps\n\n<div title="x>y">None.</div>\n', "none"),
        # an attribute quote left open never closes the tag, so its text stays
        ("## Known gaps\n\n<div don't>x</div>\n", "stated"),
        # a tag is read on one line, as before: a quoted value split over lines is
        # text (a stated limit; it keeps the scan linear)
        ('## Known gaps\n\n<div title="a\nb">None.</div>\n', "stated"),
    ],
)
def test_a_tag_is_read_with_its_quoted_attributes(body, kind, parse):
    assert _kind(body, parse) == kind


def test_the_label_pattern_runs_in_linear_time():
    """A closing-keyword line with many issue numbers once backtracked
    exponentially; run it in a child so a regression fails instead of hanging."""
    import subprocess
    import sys

    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); import known_gaps as k; "
        "k.LABEL.match('Closes ' + '#1 ' * 2000 + 'x'); "
        "k.LABEL.match('Closes ' + '#123/4' * 2000 + ' x'); "
        "k._TAG.sub('', '<' * 200000); "
        # quote-aware tags (#6254): quotes and `<` in every arrangement stay linear
        "k._TAG.sub('', '<\"' * 100000); "
        "k._TAG.sub('', \"<a '\" * 50000); "
        "k._TAG.sub('', '<a b=\"' + '<' * 200000); "
        "k._TAG.sub('', '<a \"x\"' * 30000); "
        "k._TAG.sub('', '<\"\\'\"' * 60000)"
    )
    subprocess.run(
        [sys.executable, "-c", code, str(REPO_ROOT / "scripts" / "hooks")], check=True, timeout=20
    )


def test_the_parser_sees_at_most_githubs_body_limit(parse):
    seen = []

    def recording(text):
        seen.append(len(text))
        return parse(text)

    body = "## Known gaps\n\nNone.\n\n## Testing\n\n" + "x " * known_gaps.MAX_BODY_CHARS
    assert _kind(body, recording) == "none"
    assert seen == [known_gaps.MAX_BODY_CHARS]


TRAILER_LABELS = (
    "Opened-by-session",
    "Opened-by-session-correction",
    "Ledger",
    "Follow-up",
    "E2E",
    "Spec",
    "Spec check",
    "Amended",
    "Departures",
    "Shape",
    "Replaces",
    "Split",
    "Outcome",
    "Review lane",
    "Skip list",
    "Main-fix",
    "CC-Gate-Soak",
    "CC-Gate-Changelog",
    "Supersedes",
    "PR-shape",
    "Skip-added",
    "Collected-drop",
)


@pytest.mark.parametrize("label", TRAILER_LABELS)
def test_each_trailer_label_ends_the_section_and_its_bullet_is_an_entry(label, parse):
    assert _kind(f"## Known gaps\n\n{label}: x\n", parse) == "empty"
    assert _kind(f"## Known gaps\n\n- {label}: x\n", parse) == "stated"


def test_the_untouched_pr_template_reads_as_a_heading_with_nothing_under_it(parse):
    assert "## Known gaps" in TEMPLATE.read_text(encoding="utf-8")
    assert _kind(TEMPLATE.read_text(encoding="utf-8"), parse) == "empty"


def test_a_reader_error_inside_the_guard_is_reported_not_raised(monkeypatch):
    def boom(*_a, **_kw):
        raise RuntimeError("body read blew up")

    monkeypatch.setattr(_mod, "_pr_body_text", boom)
    assert _mod._check_known_gaps("100", "owner/repo") == (
        True,
        "advisory — could not check the PR body",
    )


def test_an_unreadable_body_or_parser_is_unchecked_never_ok(parse):
    assert _kind(None, parse) == "unchecked"
    assert _kind("## Known gaps\nNone.\n", None) == "unchecked"

    def broken(_body, **_kw):
        raise RuntimeError("parser blew up")

    assert _kind("## Known gaps\nNone.\n", broken) == "unchecked"


def test_every_text_is_fixed_and_never_reads_as_a_block():
    """The queue sweep counts any row containing the word BLOCK as blocking, so no
    text this module can return may contain it, in any case; and none echoes body
    text, since every text comes from one table."""
    texts = {known_gaps.state(b, r)[1] for b, r in [(None, None)]} | set(known_gaps.TEXT.values())
    assert set(known_gaps.TEXT) == {"stated", "none", "empty", "missing", "unchecked"}
    for text in texts:
        assert "block" not in text.lower(), text
    assert "block" not in known_gaps.REMEDY.lower()


def test_state_returns_only_the_fixed_text_for_its_kind(parse):
    for body in ("## Known gaps\n- secret: hunter2\n", "## Known gaps\nNone.\n", "plain\n"):
        kind, text = known_gaps.state(body, parse)
        assert text == known_gaps.TEXT[kind]


def _row(out: str) -> str:
    return next(ln for ln in out.splitlines() if ln.startswith("known-gaps"))


def test_report_row_is_advisory_with_its_remedy_and_never_flips_the_verdict(monkeypatch, capsys):
    _report_env(monkeypatch, scheduled=_scheduled_marker(HEAD))
    monkeypatch.setenv("_TEST_GH_PR_BODY", "E2E: none — docs only\n")
    rc = _mod.check_pr_report("100", repo=REPO)
    out = capsys.readouterr().out
    row = _row(out)
    assert row.startswith("known-gaps     : advisory"), row
    assert "BLOCK" not in row
    assert "write `None.`" in out, "the remedy tail must reach the operator"
    assert rc == 0
    lines = out.splitlines()
    e2e = next(i for i, ln in enumerate(lines) if ln.startswith("e2e-plan"))
    between = lines[e2e + 1 : lines.index(row)]
    assert all(ln.startswith("  ") for ln in between), (
        "the row sits right after e2e-plan and its detail"
    )


def test_report_row_is_ok_when_the_body_says_none(monkeypatch, capsys):
    _report_env(monkeypatch, scheduled=_scheduled_marker(HEAD))
    monkeypatch.setenv("_TEST_GH_PR_BODY", "E2E: none — docs only\n\n## Known gaps\n\nNone.\n")
    rc = _mod.check_pr_report("100", repo=REPO)
    assert _row(capsys.readouterr().out) == "known-gaps     : ok (None.)"
    assert rc == 0


@pytest.mark.parametrize("cause", ["body", "parser", "module"])
def test_report_row_says_could_not_check_and_never_ok(monkeypatch, capsys, cause):
    _report_env(monkeypatch, scheduled=_scheduled_marker(HEAD))
    monkeypatch.setenv("_TEST_GH_PR_BODY", "E2E: none — docs only\n\n## Known gaps\nNone.\n")
    if cause == "body":
        monkeypatch.setattr(_mod, "_pr_body_text", lambda n, repo=None: None)
    elif cause == "parser":
        monkeypatch.setattr(_mod, "_rework_markdown", lambda: None)
    else:
        monkeypatch.setitem(__import__("sys").modules, "known_gaps", None)
    rc = _mod.check_pr_report("100", repo=REPO)
    row = _row(capsys.readouterr().out)
    assert row == "known-gaps     : advisory — could not check the PR body", row
    assert rc == 0


def test_every_remedy_line_fits_the_guards_detail_line_cap():
    """The guard cuts a detail line longer than its cap in the middle, which once
    removed the `None.` instruction from this remedy."""
    for line in known_gaps.REMEDY.split("\n"):
        assert len(line) <= _mod._GATE_TEXT_MAX_CHARS, line
