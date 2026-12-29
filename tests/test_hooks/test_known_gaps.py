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
def readable():
    mod = _mod._load_e2e_declaration()
    assert mod is not None, "the shared body scanner must load in the test tree"
    return mod.readable_body


def _kind(body, readable):
    return known_gaps.state(body, readable)[0]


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
        ("## Known gaps\n##\xa0Testing\n- ran it\n", "empty"),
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
    ],
)
def test_state_reads_the_section_as_the_convention_defines_it(body, kind, readable):
    assert _kind(body, readable) == kind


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
)


@pytest.mark.parametrize("label", TRAILER_LABELS)
def test_each_trailer_label_ends_the_section_and_its_bullet_is_an_entry(label, readable):
    assert _kind(f"## Known gaps\n\n{label}: x\n", readable) == "empty"
    assert _kind(f"## Known gaps\n\n- {label}: x\n", readable) == "stated"


def test_the_untouched_pr_template_reads_as_a_heading_with_nothing_under_it(readable):
    assert "## Known gaps" in TEMPLATE.read_text(encoding="utf-8")
    assert _kind(TEMPLATE.read_text(encoding="utf-8"), readable) == "empty"


def test_a_reader_error_inside_the_guard_is_reported_not_raised(monkeypatch):
    def boom(*_a, **_kw):
        raise RuntimeError("body read blew up")

    monkeypatch.setattr(_mod, "_pr_body_text", boom)
    assert _mod._check_known_gaps("100", "owner/repo") == (
        True,
        "advisory — could not check the PR body",
    )


def test_an_unreadable_body_or_scanner_is_unchecked_never_ok(readable):
    assert _kind(None, readable) == "unchecked"
    assert _kind("## Known gaps\nNone.\n", None) == "unchecked"

    def broken(_body, **_kw):
        raise RuntimeError("scanner blew up")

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


def test_state_returns_only_the_fixed_text_for_its_kind(readable):
    for body in ("## Known gaps\n- secret: hunter2\n", "## Known gaps\nNone.\n", "plain\n"):
        kind, text = known_gaps.state(body, readable)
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


@pytest.mark.parametrize("cause", ["body", "scanner", "module"])
def test_report_row_says_could_not_check_and_never_ok(monkeypatch, capsys, cause):
    _report_env(monkeypatch, scheduled=_scheduled_marker(HEAD))
    monkeypatch.setenv("_TEST_GH_PR_BODY", "E2E: none — docs only\n\n## Known gaps\nNone.\n")
    if cause == "body":
        monkeypatch.setattr(_mod, "_pr_body_text", lambda n, repo=None: None)
    elif cause == "scanner":
        monkeypatch.setattr(_mod, "_load_e2e_declaration", lambda: None)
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
