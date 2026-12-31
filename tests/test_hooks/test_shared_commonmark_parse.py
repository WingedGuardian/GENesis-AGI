"""One CommonMark parse per distinct text, per `--check-pr` report and per rework check.

The `rework` row reads a PR body through several readers (declarations, the
section's fields, the section's problems) and the `known-gaps` row reads it once
more; each used to parse the same text again. markdown-it is super-linear on some
hostile inputs (3.0 on repeated link-reference lines, 4.0 on repeated comment
openers), so the report and the merge arm now parse each distinct text once,
inside a block that keeps nothing after it closes.
"""

from __future__ import annotations

import collections

import pytest
from markdown_it import MarkdownIt

from tests.test_hooks.test_known_gaps import known_gaps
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
from tests.test_hooks.test_rework_gate import _BODY, rebuild  # noqa: F401 - fixture


@pytest.fixture
def parses(monkeypatch):
    """Every text MarkdownIt.parse is called with, in order."""
    seen: list[str] = []
    real = MarkdownIt.parse

    def recording(self, src, env=None):
        seen.append(src)
        return real(self, src, env)

    monkeypatch.setattr(MarkdownIt, "parse", recording)
    return seen


def _once_each(seen: list[str]) -> None:
    repeats = {t[:40]: n for t, n in collections.Counter(seen).items() if n > 1}
    assert not repeats, f"parsed more than once: {repeats}"


def test_a_report_parses_each_text_once(monkeypatch, capsys, parses):
    _report_env(monkeypatch, scheduled=_scheduled_marker(HEAD))
    body = "E2E: none — docs only\n\n## Known gaps\n\nNone.\n"
    monkeypatch.setenv("_TEST_GH_PR_BODY", body)
    _mod.check_pr_report("100", repo=REPO)
    out = capsys.readouterr().out
    assert "known-gaps     : ok (None.)" in out
    assert body in parses, "the body is parsed by the report"
    _once_each(parses)


def test_a_rebuild_check_parses_each_text_once(rebuild, parses):  # noqa: F811
    rebuild()
    state, msg = _mod._check_rework("20", REPO)
    assert state == _mod.REWORK_OK, msg
    assert sum(1 for t in parses if "## Rework\n" in t) == 1, "the body, once"
    _once_each(parses)


def test_outside_a_block_nothing_is_kept(parses):
    _mod._rework_blocks("## Heading\n\ntext\n")
    _mod._rework_blocks("## Heading\n\ntext\n")
    assert len(parses) == 2


def test_a_nested_block_reuses_the_outer_one_and_the_outer_closes_clean(parses):
    with _mod._reuse_commonmark_parses():
        _mod._rework_blocks("x\n")
        with _mod._reuse_commonmark_parses():
            _mod._rework_blocks("x\n")
        _mod._rework_blocks("x\n")
    assert len(parses) == 1
    _mod._rework_blocks("x\n")
    assert len(parses) == 2, "the memo is gone once the outer block closes"


def test_a_shared_parse_gives_the_rework_row_the_same_blocks(rebuild):  # noqa: F811
    rebuild()
    plain = _mod._rework_blocks(_BODY)
    with _mod._reuse_commonmark_parses():
        first = _mod._rework_blocks(_BODY)
        second = _mod._rework_blocks(_BODY)
    assert plain == first == second


def test_a_rebuild_report_shares_one_body_parse_across_both_rows(
    monkeypatch,
    capsys,
    rebuild,  # noqa: F811 - the imported fixture
    parses,
):
    """The case the memo is for: on a rebuild, the rework row's readers and the
    known-gaps row all read one body inside the report, and it is parsed once."""
    _report_env(monkeypatch, scheduled=_scheduled_marker(HEAD))
    body = _BODY + "\n## Known gaps\n\nNone.\n"
    rebuild(body=body)
    _mod.check_pr_report("20", repo=REPO)
    out = capsys.readouterr().out
    assert "known-gaps     : ok (None.)" in out
    assert next(ln for ln in out.splitlines() if ln.startswith("rework")).startswith(
        "rework         : ok"
    ), out
    assert parses.count(body) == 1, "the body, once, for both rows"
    _once_each(parses)


def test_a_shared_parse_gives_the_known_gaps_row_the_same_reading():
    md = _mod._rework_markdown()
    body = _BODY + "\n## Known gaps\n\n- a gap, with its reason\n"
    plain = known_gaps.state(body, md.parse)
    with _mod._reuse_commonmark_parses():
        _mod._rework_blocks(body)
        shared = known_gaps.state(body, lambda text: _mod._commonmark_parse(md, text))
    assert plain == shared == ("stated", known_gaps.TEXT["stated"])


def test_a_body_with_a_lone_carriage_return_is_still_parsed_once(monkeypatch, capsys, parses):
    """Both rows fold a lone CR the same way, so they share one memo key."""
    _report_env(monkeypatch, scheduled=_scheduled_marker(HEAD))
    monkeypatch.setenv("_TEST_GH_PR_BODY", "E2E: none — docs only\r## Known gaps\r\rNone.\r")
    _mod.check_pr_report("100", repo=REPO)
    assert "known-gaps     : ok (None.)" in capsys.readouterr().out
    bodies = [t for t in parses if "## Known gaps" in t]
    assert len(bodies) == 1, f"one parse of the body, not one per normalization: {bodies}"
