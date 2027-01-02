"""The BLOCKING ``rework`` gate (``_check_rework`` in git_push_guard.py).

Owner decision: a PR identified as a REBUILD of a PR that was sent back for rework
(labelled ``needs-rework`` or ``needs-architecture-session``) cannot merge unless
(1) the builder posted a ``## Rework acknowledgement`` on the old PR before opening
the new one, and (2) the new PR's body carries a complete ``## Rework`` section.
``# rework-override`` passes it and is logged. The gate checks FORM only.

What is tested here, each case its own test:

  * the two rebuild signals (a declaration, containment of a sent-back head), and
    the shapes that are NOT rebuilds (self-exclusion, a never-sent-back target);
  * every requirement's BLOCK path, each named in the detail;
  * the fail-direction table: a declared rebuild with an unreadable read BLOCKS, an
    undeclared PR with an unreadable read is ``could not check`` and never blocks,
    and the shared merge deadline's error is mapped and never propagates;
  * the override sigil on the real merge arm, and that the report row and the merge
    arm agree.

Network-free throughout via the ``_TEST_GH_*`` seams. The report and merge-arm
cases reuse the characterization corpus's harness (one guard module instance).
"""

from __future__ import annotations

import json
import time

import pytest

from tests.test_hooks import test_merge_gate_characterization as ch

# The characterization module's autouse fixtures, re-exported so they apply here:
# merge-deadline reset, the hermetic changed-files read, and the canonical-repo pin.
from tests.test_hooks.test_merge_gate_characterization import (  # noqa: F401
    _hermetic_pr_files,
    _pin_canonical_public_repo,
    _reset_merge_deadline,
)

G = ch._mod
HEAD = ch.HEAD
REPO = ch.REPO

OLD_HEAD = "1" * 40  # head of the sent-back PR #10
OTHER_HEAD = "2" * 40
CREATED = "2026-01-10T00:00:00Z"  # this PR (#20) was opened then
BEFORE = "2026-01-09T00:00:00Z"
AFTER = "2026-01-11T00:00:00Z"
#: The login that opened the rebuild (#20). No other row in the default seed uses it.
BUILDER = "builder"

_SECTION = (
    "## Rework\n"
    "Replaces: #10\n"
    "Split: none, one PR carries the whole rebuild\n"
    "Kept / deleted / reshaped as the spec asked: as specified\n"
    "Deviations: none\n"
    "Questions answered: the spec's two open questions, answered in the design notes\n"
)
_BODY = "Rebuild of the sent-back change.\n\n" + _SECTION + "\n## Testing\nUnit tests.\n"


def _sent_back(*rows: tuple[int, str, str]) -> str:
    return "\n".join(json.dumps({"number": n, "head": h, "state": s}) for n, h, s in rows)


def _spec(body: str = "## Rework spec\nKeep the core; delete the rest.") -> dict:
    """The maintainer's spec on the old PR, which a rebuild is built from."""
    return {"login": "maintainer", "association": "OWNER", "body": body, "created": BEFORE}


def _ack(
    created: str = BEFORE,
    *,
    login: str = "maintainer",
    association: str = "OWNER",
    updated: str | None = None,
    body: str = "## Rework acknowledgement\nI read the spec and will rebuild it.",
) -> dict:
    # The last edit. The gate judges by creation time; only an acknowledgement
    # credited because its author opened the rebuild must also be unedited since.
    row = {
        "login": login,
        "association": association,
        "body": body,
        "created": created,
        "updated": created if updated is None else updated,
    }
    return row


@pytest.fixture
def rebuild(monkeypatch):
    """Seed the canonical declared rebuild: #20 replaces sent-back #10, valid ack,
    full section, commits read at HEAD. Each test changes ONE thing."""

    def seed(
        *,
        body: str = _BODY,
        acks=None,
        sent_back: str | None = None,
        timeline: dict | None = None,
        commits: tuple[str, ...] = (HEAD,),
        spec: bool = True,
        author: str = BUILDER,
    ):
        monkeypatch.setenv("_TEST_GH_PR_BODY", body)
        monkeypatch.setenv("_TEST_GH_PR_CREATED_AT", CREATED)
        monkeypatch.setenv("_TEST_GH_PR_AUTHOR", author)
        monkeypatch.setenv(
            "_TEST_GH_REWORK_SENT_BACK",
            _sent_back((10, OLD_HEAD, "CLOSED")) if sent_back is None else sent_back,
        )
        if isinstance(acks, str):  # an error sentinel: the whole read fails
            rows = acks
        else:
            rows = ([_spec()] if spec else []) + ([_ack()] if acks is None else acks)
        monkeypatch.setenv("_TEST_GH_REWORK_ACK", json.dumps({"10": rows}))
        monkeypatch.setenv("_TEST_GH_REWORK_TIMELINE", json.dumps(timeline or {}))
        monkeypatch.setenv(
            "_TEST_GH_PR_COMMITS",
            "\n".join(json.dumps({"sha": c, "parents": 1}) for c in commits),
        )

    return seed


def _check(**kw):
    return G._check_rework("20", REPO, **kw)


# ── 1-15: classification and requirements ───────────────────────────


def test_01_not_a_rebuild_is_na(rebuild):
    rebuild(body="An ordinary change.\n", sent_back=_sent_back((10, OLD_HEAD, "OPEN")))
    state, msg = _check()
    assert state == G.REWORK_NA, msg


def test_02_declared_rebuild_with_ack_and_section_is_ok(rebuild):
    rebuild()
    state, msg = _check()
    assert state == G.REWORK_OK, msg
    assert "#10" in msg.splitlines()[0]


def test_03_missing_rework_heading_blocks(rebuild):
    rebuild(body="Replaces: #10\nSplit: x\nDeviations: none\nQuestions answered: y\n")
    state, msg = _check()
    assert state == G.REWORK_BLOCK
    assert "no `## Rework` heading" in msg


def test_04_missing_split_line_blocks(rebuild):
    rebuild(body=_BODY.replace("Split: none, one PR carries the whole rebuild\n", ""))
    state, msg = _check()
    assert state == G.REWORK_BLOCK
    assert "no `Split:` line" in msg


def test_05_empty_deviations_line_blocks(rebuild):
    rebuild(body=_BODY.replace("Deviations: none", "Deviations:"))
    state, msg = _check()
    assert state == G.REWORK_BLOCK
    assert "`Deviations:` line is empty" in msg


def test_06_no_ack_comment_blocks(rebuild):
    rebuild(acks=[{"login": "x", "association": "OWNER", "body": "LGTM", "created": BEFORE}])
    state, msg = _check()
    assert state == G.REWORK_BLOCK
    assert "PR #10 has no `## Rework acknowledgement` comment" in msg


def test_07_ack_created_after_this_pr_blocks(rebuild):
    rebuild(acks=[_ack(AFTER)])
    state, msg = _check()
    assert state == G.REWORK_BLOCK
    assert "created after this PR was opened" in msg


def test_08_ack_created_before_and_edited_after_counts_by_creation(rebuild):
    rebuild(acks=[_ack(BEFORE, updated=AFTER)])
    state, msg = _check()
    assert state == G.REWORK_OK, msg


def test_09_ack_from_a_non_maintainer_blocks(rebuild):
    rebuild(acks=[_ack(login="drive-by", association="NONE")])
    state, msg = _check()
    assert state == G.REWORK_BLOCK
    assert "not from a maintainer" in msg


def test_10_ack_from_the_allowlisted_bot_counts(rebuild):
    rebuild(acks=[_ack(login="devin-ai-integration[bot]", association="NONE")])
    state, msg = _check()
    assert state == G.REWORK_OK, msg


_CONTAINED_BODY = _BODY.replace("Replaces: #10", "Replaces: the earlier sent-back attempt")


def test_11_containment_only_with_ack_is_ok(rebuild):
    rebuild(body=_CONTAINED_BODY, commits=(OLD_HEAD, HEAD))
    assert not G._rework_declared_refs(_CONTAINED_BODY, "20", REPO), "fixture declares"
    state, msg = _check(head=HEAD)
    assert state == G.REWORK_OK, msg
    assert "#10" in msg


def test_11b_containment_only_without_ack_blocks(rebuild):
    rebuild(body=_CONTAINED_BODY, commits=(OLD_HEAD, HEAD), acks=[])
    state, msg = _check(head=HEAD)
    assert state == G.REWORK_BLOCK
    assert "PR #10 has no `## Rework acknowledgement`" in msg


def test_12_self_exclusion_a_sent_back_pr_is_not_its_own_rebuild(rebuild, monkeypatch):
    # #20 is itself labelled needs-rework, and its commits contain its own head.
    rebuild(body="Fixes the findings.\n", sent_back=_sent_back((20, HEAD, "OPEN")))
    state, msg = _check(head=HEAD)
    assert state == G.REWORK_NA, msg


def test_13_declared_replacement_of_a_never_sent_back_pr_is_na(rebuild):
    rebuild(
        body="**Replaces #10 and #11.**\n",
        sent_back=_sent_back((30, OTHER_HEAD, "OPEN")),
        timeline={
            "10": [{"event": "labeled", "label": "documentation"}],
            "11": [],
        },
    )
    state, msg = _check(head=HEAD)
    assert state == G.REWORK_NA, msg


def test_14_timeline_only_sent_back_pr_counts_when_declared(rebuild):
    # Label since removed: #10 is not in the current list, but its timeline holds it.
    rebuild(
        sent_back="",
        timeline={"10": [{"event": "labeled", "label": "needs-rework"}]},
    )
    state, msg = _check()
    assert state == G.REWORK_OK, msg
    assert "#10" in msg.splitlines()[0]


def test_14b_timeline_only_sent_back_but_later_merged_is_na(rebuild):
    rebuild(
        sent_back="",
        timeline={
            "10": [
                {"event": "labeled", "label": "needs-rework"},
                {"event": "merged", "label": None},
            ]
        },
    )
    state, msg = _check()
    assert state == G.REWORK_NA, msg


def test_15_url_form_declaration_is_detected(rebuild, monkeypatch):
    """With no ``repo`` given, a URL counts when it names the repo gh resolves."""
    monkeypatch.setenv("_TEST_GH_DERIVED_REPO", "o/r")
    body = _BODY.replace("Replaces: #10", "Replaces: see below") + (
        "\nSupersedes: https://github.com/o/r/pull/10\n"
    )
    assert G._rework_declared_refs(body, "20", None) == {10}
    rebuild(body=body)
    state, msg = G._check_rework("20", None)
    assert state == G.REWORK_OK, msg


def test_15b_url_into_another_repo_is_not_a_declaration(rebuild):
    body = "Supersedes: https://github.com/someone/else/pull/10\n"
    assert G._rework_declared_refs(body, "20", "o/r") == set()


def test_15b2_url_with_no_resolvable_repo_yields_no_refs(monkeypatch):
    """No ``repo`` and none resolvable from the cwd: a URL could name any repo, so it
    adds no reference. At the gate it is still a declaration that cannot be
    verified, and blocks (test_27)."""
    monkeypatch.setenv("_TEST_GH_DERIVED_REPO", "")
    body = "Supersedes: https://github.com/other/project/pull/10\n"
    assert G._rework_declared_refs(body, "20", None) == set()


def test_15b3_url_into_another_repo_with_derived_repo_is_not_a_declaration(monkeypatch):
    monkeypatch.setenv("_TEST_GH_DERIVED_REPO", "owner/project")
    body = "Supersedes: https://github.com/other/project/pull/10\nReplaces: #11\n"
    assert G._rework_declared_refs(body, "20", None) == {11}


def test_15d_a_long_whitespace_run_after_a_reference_is_linear():
    """Review finding: overlapping whitespace separators backtracked quadratically."""
    body = "Replaces: #10" + " " * 60000 + "x"
    started = time.monotonic()
    assert G._rework_declared_refs(body, "20", "o/r") == {10}
    assert time.monotonic() - started < 1.0


@pytest.mark.parametrize(
    "line, refs",
    [
        # Structured fields declare (owner ruling: never prose).
        ("Replaces: #10", {10}),
        ("replaces: #10", {10}),
        ("Supersedes: #10, #11", {10, 11}),
        ("- Replaces: #10 / #11", {10, 11}),
        ("**Replaces:** #1930 and #1931.", {1930, 1931}),
        ("__Supersedes__: `#10`", {10}),
        ("Replaces: https://github.com/o/r/pull/10 and #11", {10, 11}),
        ("Replaces: #2893 in part (absorbs #2819 and #2832)", {2893, 2819, 2832}),
        ("  Replaces: #10", {10}),
        ("## Rework\nReplaces: #10\nSplit: x", {10}),
        # Prose never declares, however it is phrased (review findings).
        ("This PR never supersedes #11", set()),
        ("Replaces #10", set()),
        ("**Replaces #10**, **#11**", set()),
        ("Replaces the configuration concern in #2892", set()),
        ("This replaces the cache. Follow-up to #10", set()),
        ("Not replacing anything. Replaces nothing in #10", set()),
        # A field on another line is not reached from prose; indented code is not a field.
        ("replaces the cache\n#10 is unrelated", set()),
        ("    Replaces: #10", set()),
        ("Replaces: none", set()),
    ],
)
def test_15c_declaration_shapes(line, refs, monkeypatch):
    monkeypatch.setenv("_TEST_GH_DERIVED_REPO", "o/r")
    assert G._rework_declared_refs(line, "20", None) == refs


# ── 16-18: the fail-direction table ──────────────────────────────────


def test_16_unreadable_sent_back_list_without_declaration_is_could_not_check(
    rebuild, monkeypatch, capsys
):
    rebuild(body="An ordinary change.\n", sent_back="__error__")
    state, msg = _check()
    assert state == G.REWORK_UNCHECKED, msg
    # And on the report: the row says so, and the verdict is untouched.
    ch._report_env(monkeypatch, scheduled=ch._scheduled_marker(HEAD))
    monkeypatch.setenv("_TEST_GH_REWORK_SENT_BACK", "__error__")
    rc = G.check_pr_report("20", repo=REPO)
    out = capsys.readouterr().out
    row = next(ln for ln in out.splitlines() if ln.startswith("rework"))
    assert "could not check" in row, row
    assert rc == 0, out


def test_17_declared_with_unreadable_ack_comments_blocks(rebuild):
    rebuild(acks="__error__")
    state, msg = _check()
    assert state == G.REWORK_BLOCK
    assert "could not verify" in msg and "PR #10's comments" in msg


def test_17b_declared_with_unreadable_timeline_blocks(rebuild):
    rebuild(sent_back="", timeline={})  # #10 unseeded → its timeline is unreadable
    state, msg = _check()
    assert state == G.REWORK_BLOCK
    assert "could not verify" in msg and "timeline" in msg


def _no_subprocess(monkeypatch):
    calls: list = []

    def refuse(*a, **k):  # noqa: ANN002, ANN003
        calls.append(a)
        raise AssertionError("a gh call started after the deadline passed")

    monkeypatch.setattr(G.subprocess, "run", refuse)
    return calls


@pytest.mark.parametrize(
    "body, expected",
    [(_BODY, "block"), ("An ordinary change.\n", "could-not-check")],
    ids=["declared-blocks", "undeclared-could-not-check"],
)
def test_18_deadline_error_inside_a_read_is_mapped_and_never_propagates(
    rebuild, monkeypatch, body, expected
):
    rebuild(body=body)
    # The sent-back list goes to gh: no seam, and the deadline is already spent,
    # so `_gh_timeout` raises its RuntimeError before any process starts.
    monkeypatch.delenv("_TEST_GH_REWORK_SENT_BACK")
    calls = _no_subprocess(monkeypatch)
    G._merge_deadline = time.monotonic() - 1
    state, msg = _check()  # must not raise
    assert state == expected, msg
    assert "deadline" in msg
    assert calls == []


def test_18b_a_body_read_early_on_the_merge_path_decides_declared_after_the_deadline(
    rebuild, monkeypatch
):
    """Review finding: the rework gate runs LAST in the merge arm, so a fresh body
    read there can fail on a spent deadline and make a DECLARED rebuild look
    undeclared (advisory → merges). The body the earlier gates read while budget
    was left is kept for the invocation, and decides `declared`."""
    rebuild()
    monkeypatch.delenv("_TEST_GH_PR_BODY")
    monkeypatch.delenv("_TEST_GH_REWORK_SENT_BACK")
    G._MERGE_READ_CACHE.clear()
    import subprocess as _sp

    monkeypatch.setattr(
        G.subprocess,
        "run",
        lambda *a, **k: _sp.CompletedProcess(args=[], returncode=0, stdout=_BODY, stderr=""),
    )
    G._merge_deadline = time.monotonic() + 60  # an earlier gate reads with budget left
    assert G._pr_body_text("20", REPO) == _BODY
    calls = _no_subprocess(monkeypatch)
    G._merge_deadline = time.monotonic() - 1  # spent by the time `rework` runs
    try:
        state, msg = _check()
    finally:
        G._MERGE_READ_CACHE.clear()
    assert state == G.REWORK_BLOCK, msg
    assert "deadline" in msg
    assert calls == []


def test_18c_the_read_cache_is_off_on_the_report_path(monkeypatch):
    monkeypatch.delenv("_TEST_GH_PR_BODY")
    G._MERGE_READ_CACHE.clear()
    import subprocess as _sp

    monkeypatch.setattr(
        G.subprocess,
        "run",
        lambda *a, **k: _sp.CompletedProcess(args=[], returncode=0, stdout="b", stderr=""),
    )
    G._merge_deadline = None
    G._pr_body_text("20", REPO)
    assert G._MERGE_READ_CACHE == {}


def test_18d_commit_list_read_at_another_head_blocks_a_declared_rebuild(rebuild):
    rebuild(sent_back=_sent_back((10, OLD_HEAD, "CLOSED"), (30, OTHER_HEAD, "OPEN")))
    state, msg = _check(head="f" * 40)
    assert state == G.REWORK_BLOCK
    assert "verified head" in msg


def test_18e_a_saturated_sent_back_list_is_could_not_check(monkeypatch, rebuild):
    rebuild(body="An ordinary change.\n")
    monkeypatch.delenv("_TEST_GH_REWORK_SENT_BACK")
    import subprocess as _sp

    many = "\n".join(
        json.dumps({"number": n, "head": "a" * 40, "state": "OPEN"}) for n in range(1000, 1500)
    )
    monkeypatch.setattr(
        G.subprocess,
        "run",
        lambda *a, **k: _sp.CompletedProcess(args=[], returncode=0, stdout=many, stderr=""),
    )
    state, msg = _check()
    assert state == G.REWORK_UNCHECKED, msg
    assert "500-row limit" in msg


def test_18f_unreadable_created_at_blocks_a_rebuild(rebuild, monkeypatch):
    rebuild()
    monkeypatch.delenv("_TEST_GH_PR_CREATED_AT")
    monkeypatch.setattr(
        G.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError("no gh"))
    )
    state, msg = _check()
    assert state == G.REWORK_BLOCK
    assert "creation time could not be read" in msg


def test_18g_a_declared_ref_in_the_merged_set_is_not_sent_back(rebuild):
    rebuild(sent_back=_sent_back((10, OLD_HEAD, "MERGED")))
    state, msg = _check()
    assert state == G.REWORK_NA, msg


def test_18h_crlf_body_parses(rebuild):
    rebuild(body=_BODY.replace("\n", "\r\n"))
    state, msg = _check()
    assert state == G.REWORK_OK, msg


# ── 19-20: the merge arm, the override, and report/merge agreement ───


def _seed_merge(monkeypatch, *, acks):
    monkeypatch.setenv("_TEST_GH_PR_AUTHOR", BUILDER)
    monkeypatch.setenv("_TEST_GH_REWORK_SENT_BACK", _sent_back((10, OLD_HEAD, "CLOSED")))
    monkeypatch.setenv("_TEST_GH_REWORK_ACK", json.dumps({"10": [_spec(), *acks]}))
    monkeypatch.setenv("_TEST_GH_REWORK_TIMELINE", "{}")
    monkeypatch.setenv("_TEST_GH_PR_COMMITS", json.dumps({"sha": HEAD, "parents": 1}))


def test_19_rework_override_passes_the_merge_arm_and_is_logged(monkeypatch, tmp_path, capsys):
    log = tmp_path / "merge_overrides"
    monkeypatch.setenv("GENESIS_MERGE_OVERRIDE_DIR", str(log))
    _seed_merge(monkeypatch, acks=[])  # blocked rebuild: no acknowledgement
    blocked = ch._run(monkeypatch, ch._merge_cmd(pr="20"), pr_body=_BODY, created_at=CREATED)
    assert blocked == 2, capsys.readouterr().err
    rc = ch._run(
        monkeypatch,
        ch._merge_cmd(pr="20", trailer="# rework-override"),
        pr_body=_BODY,
        created_at=CREATED,
    )
    err = capsys.readouterr().err
    assert rc == 0, err
    rows = [
        json.loads(line)
        for f in sorted(log.glob("*.jsonl"))
        for line in f.read_text().splitlines()
        if line.strip()
    ]
    row = next(r for r in rows if r["sigil"] == "rework-override")
    assert row["waived"] == "rework-contract"
    assert row["pr"] == "20"
    assert row["outcome"] == "allowed"


@pytest.mark.parametrize(
    "acks, report_state, merge_rc",
    [([], "BLOCK", 2), ([_ack()], "ok", 0)],
    ids=["blocked-rebuild", "complete-rebuild"],
)
def test_20_report_and_merge_arm_agree(monkeypatch, capsys, acks, report_state, merge_rc):
    _seed_merge(monkeypatch, acks=acks)
    rc = ch._run(monkeypatch, ch._merge_cmd(pr="20"), pr_body=_BODY, created_at=CREATED)
    err = capsys.readouterr().err
    assert rc == merge_rc, err
    if merge_rc == 2:
        assert "rework contract unmet" in err

    # The report, under the same rework seams and every other gate green.
    monkeypatch.setattr(G.subprocess, "run", ch._router())
    ch._report_env(monkeypatch, scheduled=ch._scheduled_marker(HEAD))
    _seed_merge(monkeypatch, acks=acks)
    report_rc = G.check_pr_report("20", repo=REPO)
    out = capsys.readouterr().out
    row = next(ln for ln in out.splitlines() if ln.startswith("rework"))
    assert row.startswith("rework         : " + report_state), row
    assert (report_rc != 0) == (merge_rc != 0), out


def test_21_a_value_written_under_its_field_counts():
    """A bullet list under `Deviations:` is a value, not an empty field."""
    section = (
        "## Rework\nReplaces: #10\nSplit: PR 1 of 2\nKept / deleted / reshaped as the spec asked: as specified\nDeviations:\n"
        "- the slice check moved to enable, because the CLI owns the unit lifecycle\n"
        "Questions answered:\n  - none were delegated\n"
    )
    assert G._rework_section_problems(section) == []


def test_21b_a_field_followed_directly_by_the_next_field_is_still_empty():
    section = "## Rework\nReplaces: #10\nSplit: x\nKept / deleted / reshaped as the spec asked: as specified\nDeviations:\n\nQuestions answered: y\n"
    assert G._rework_section_problems(section) == ["the `## Rework` section's `Deviations:` line is empty"]


def test_21c_another_label_line_does_not_fill_an_empty_field():
    """Review finding: `Testing: pytest` under an empty `Deviations:` filled it."""
    section = (
        "## Rework\nReplaces: #10\nSplit: x\nKept / deleted / reshaped as the spec asked: as specified\nDeviations:\nTesting: pytest\n"
        "Questions answered: y\n"
    )
    assert G._rework_section_problems(section) == ["the `## Rework` section's `Deviations:` line is empty"]


def test_21c2_the_templates_kept_line_does_not_fill_an_empty_split():
    section = (
        "## Rework\nReplaces: #10\nSplit:\n"
        "Kept / deleted / reshaped as the spec asked: all kept\n"
        "Deviations: none\nQuestions answered: y\n"
    )
    assert G._rework_section_problems(section) == ["the `## Rework` section's `Split:` line is empty"]


def test_21d_an_unindented_plain_value_under_a_field_still_counts():
    section = "## Rework\nReplaces: #10\nSplit: x\nKept / deleted / reshaped as the spec asked: as specified\nDeviations:\nnone\nQuestions answered: y\n"
    assert G._rework_section_problems(section) == []


def test_21e_the_bot_allowlist_comes_from_the_reviewer_registry(monkeypatch):
    """No login is hard-coded: the registry's devin-marker logins are the allowlist,
    and an unimportable registry allows no bot."""
    assert G._rework_ack_bot_logins() == G.enforced_logins()["devin-marker"]

    def _broken():
        raise RuntimeError("unimportable")

    monkeypatch.setattr(G, "enforced_logins", _broken)
    assert G._rework_ack_bot_logins() == frozenset()


def test_22_a_heading_with_trailing_text_is_the_section():
    section = _SECTION.replace("## Rework\n", "## Rework (replaces #10)\n")
    assert G._rework_section_problems(section) == []


def test_22b_the_acknowledgement_heading_is_not_the_section():
    body = "## Rework acknowledgement\nReplaces: #10\nSplit: x\nDeviations: none\nQuestions answered: y\n"
    assert G._rework_section_problems(body) == ["the PR body has no `## Rework` heading"]


def test_23_a_referenced_issue_is_not_a_sent_back_pr(rebuild):
    """Review finding: the timeline endpoint serves issues too, so a labelled ISSUE
    must not make the PR that names it a rebuild."""
    body = _BODY.replace("Replaces: #10", "Replaces: #30")
    rebuild(body=body, timeline={"30": "__issue__"})
    state, msg = G._check_rework("20", REPO)
    assert state == G.REWORK_NA, msg


def test_24_merged_dominates_a_duplicate_label_row(monkeypatch):
    """Review finding: a PR merged between the two label reads arrives CLOSED then
    MERGED, and must not be treated as sent back."""
    monkeypatch.setenv(
        "_TEST_GH_REWORK_SENT_BACK",
        "\n".join(
            json.dumps(r)
            for r in (
                {"number": 10, "head": OLD_HEAD, "state": "CLOSED"},
                {"number": 10, "head": OLD_HEAD, "state": "MERGED"},
            )
        ),
    )
    sent_back, merged, why = G._rework_sent_back(REPO)
    assert why == ""
    assert 10 not in sent_back
    assert merged == {10}


def test_25_a_timeline_only_rebuild_of_an_open_pr_gets_the_note(rebuild, monkeypatch):
    """Review finding: a PR whose label was removed is found through its timeline,
    and its OPEN state must still produce the close-it note."""
    body = _BODY.replace("Replaces: #10", "Replaces: #31")
    rebuild(
        body=body,
        timeline={"31": {"state": "OPEN", "events": [{"event": "labeled", "label": "needs-rework"}]}},
    )
    monkeypatch.setenv(
        "_TEST_GH_REWORK_ACK", json.dumps({"31": [_spec(), _ack(created=BEFORE)]})
    )
    state, msg = G._check_rework("20", REPO)
    assert state == G.REWORK_OK, msg
    assert "PR #31 is still open" in msg


def test_26_a_replaces_value_on_the_line_below_declares(rebuild):
    """Review finding B1: the section check accepts a value written under its
    field, so the declaration reader must read it too."""
    body = (
        "## Rework\n- Replaces:\n  - #10\n- Split: none\n- Deviations: none\n"
        "- Questions answered: all\n"
    )
    assert G._rework_declared_refs(body, "20", REPO) == {10}
    rebuild(body=body, acks=[])
    state, msg = _check()
    assert state == G.REWORK_BLOCK
    assert "PR #10 has no `## Rework acknowledgement`" in msg


def test_27_an_unresolvable_declared_url_blocks(rebuild, monkeypatch):
    """Review finding S1: a declared URL whose repository cannot be resolved makes
    the PR a declared rebuild that cannot be verified, never an undeclared one."""
    monkeypatch.setenv("_TEST_GH_DERIVED_REPO", "")
    rebuild(body=_BODY.replace("Replaces: #10", "Replaces: https://github.com/o/r/pull/10"))
    state, msg = G._check_rework("20", None)
    assert state == G.REWORK_BLOCK
    assert "could not verify" in msg
# ── 28-35: round-1 review findings (rendered text, exact heading, bounds) ──


_FENCED = "Docs example:\n```\nReplaces: #10\n```\n"


def test_28_a_fenced_declaration_is_not_a_declaration(rebuild):
    """Review finding (Codex, Devin, GLM): a quoted template in a fence blocked an
    ordinary PR as a rebuild of the PR it named."""
    assert G._rework_declared_refs(_FENCED, "20", REPO) == set()
    assert G._rework_declared_refs("~~~~\nReplaces: #10\n~~~~\n", "20", REPO) == set()
    rebuild(body=_FENCED)
    state, msg = _check()
    assert state == G.REWORK_NA, msg


def test_28b_an_unclosed_fence_hides_the_rest_of_the_body():
    assert G._rework_declared_refs("```\nReplaces: #10\n", "20", REPO) == set()


def test_28c_a_fenced_section_does_not_satisfy_the_check():
    body = "```\n" + _SECTION + "```\n"
    assert G._rework_section_problems(body) == ["the PR body has no `## Rework` heading"]


def test_29_an_html_comment_neither_declares_nor_fills_a_field():
    """Review finding (Codex): an unfilled template comment counted as a value."""
    assert G._rework_declared_refs("<!-- Replaces: #10 -->\n", "20", REPO) == set()
    section = _SECTION.replace(
        "Split: none, one PR carries the whole rebuild", "Split:\n<!-- one line per PR -->"
    )
    assert G._rework_section_problems(section) == [
        "the `## Rework` section's `Split:` line is empty"
    ]


def test_30_a_level_three_heading_ends_the_section():
    """Review finding (Devin, GLM): a later subsection filled a missing field."""
    kept = [ln for ln in _SECTION.splitlines() if not ln.startswith("Questions answered")]
    body = "\n".join(kept) + "\n### Notes\nQuestions answered: unrelated\n"
    assert G._rework_section_problems(body) == [
        "the `## Rework` section has no `Questions answered:` line"
    ]


def test_31_a_hyphenated_acknowledgement_heading_is_not_the_section():
    body = _SECTION.replace("## Rework\n", "## Rework-acknowledgement\n")
    assert G._rework_section_problems(body) == ["the PR body has no `## Rework` heading"]


@pytest.mark.parametrize(
    "body",
    [
        "## Rework acknowledgement needed\nPlease acknowledge first.",
        "## Rework acknowledgements outstanding",
        "```\n## Rework acknowledgement\n```",
    ],
)
def test_32_only_the_exact_heading_is_an_acknowledgement(rebuild, body):
    """Review finding (Codex): a prefix match accepted an instruction heading."""
    rebuild(acks=[_ack(body=body)])
    state, msg = _check()
    assert state == G.REWORK_BLOCK
    assert "PR #10 has no `## Rework acknowledgement` comment" in msg


def test_32b_the_heading_is_matched_after_a_leading_comment_and_extra_spaces(rebuild):
    rebuild(acks=[_ack(body="<!-- bot -->\n##  Rework   Acknowledgement \nRead it.")])
    state, msg = _check()
    assert state == G.REWORK_OK, msg


def test_33_a_host_qualified_report_repo_still_matches_a_url():
    """Review finding (Codex): `-R github.com/o/r` silently ignored a URL that the
    merge arm, which normalizes, would have counted."""
    body = "Replaces: https://github.com/o/r/pull/7\n"
    assert G._rework_declarations(body, "20", "github.com/o/r") == ({7}, [])
    assert G._rework_declarations(body, "20", "https://github.com/O/R") == ({7}, [])


def test_33b_an_unnormalizable_repo_cannot_check_a_url():
    refs, problems = G._rework_declarations(
        "Replaces: https://github.com/o/r/pull/7\n", "20", "ghe.example/o/r"
    )
    assert refs == set()
    assert problems


def test_34_too_many_declared_prs_block_without_reading_them(rebuild, monkeypatch):
    """Review finding (Codex): each declared PR costs reads on a path with no shared
    deadline, so the count is bounded."""
    n = G._REWORK_MAX_DECLARED + 1
    refs = " ".join(f"#{100 + i}" for i in range(n))
    rebuild(body=_BODY.replace("Replaces: #10", f"Replaces: {refs}"))
    monkeypatch.setattr(G, "_rework_timeline", lambda *a: pytest.fail("read a timeline"))
    state, msg = _check()
    assert state == G.REWORK_BLOCK
    assert f"declares {n} replaced PRs" in msg


def test_35_the_first_unverifiable_reference_stops_the_reads(rebuild, monkeypatch):
    calls = []

    def timeline(num, repo):
        calls.append(num)
        return None, f"PR #{num} timeline could not be read", ""

    rebuild(body=_BODY.replace("Replaces: #10", "Replaces: #40 #41 #42"))
    monkeypatch.setattr(G, "_rework_timeline", timeline)
    state, msg = _check()
    assert state == G.REWORK_BLOCK
    assert calls == [40]
# ── 36-40: round-2 review findings ──


@pytest.mark.parametrize(
    "body",
    [
        "Example:\n\n    Replaces: #10\n",
        "\tReplaces: #10\n",
        "## Notes\n    Replaces: #10\n",
    ],
)
def test_36_indented_code_does_not_declare(body):
    """Review finding (Codex r2): an indented code block renders as code, so a
    quoted template there is not a declaration."""
    assert G._rework_declared_refs(body, "20", REPO) == set()


def test_36b_indented_fields_under_the_heading_do_not_fill_the_section():
    body = "## Rework\n" + "".join(f"    {ln}\n" for ln in _SECTION.splitlines()[1:])
    assert len(G._rework_section_problems(body)) == len(G._REWORK_FIELDS)


def test_36c_a_value_indented_under_a_list_item_is_still_read():
    body = (
        "## Rework\n- Replaces:\n    - #10\n- Split: none\n"
        "- Kept / deleted / reshaped as the spec asked: as specified\n- Deviations: none\n"
        "- Questions answered: all\n"
    )
    assert G._rework_declared_refs(body, "20", REPO) == {10}
    assert G._rework_section_problems(body) == []


def test_36d_an_indented_acknowledgement_is_code(rebuild):
    rebuild(acks=[_ack(body="    ## Rework acknowledgement\nRead it.")])
    state, msg = _check()
    assert state == G.REWORK_BLOCK
    assert "PR #10 has no `## Rework acknowledgement` comment" in msg


def test_37_a_containment_rebuild_blocks_when_a_later_read_raises(rebuild, monkeypatch):
    """Review finding (Codex r2, P1): a rebuild found by containment alone declared
    nothing, so a deadline error in the acknowledgement read came back advisory."""
    rebuild(body="An ordinary change.\n", commits=(OLD_HEAD, HEAD))

    def boom(num, repo):
        raise RuntimeError("merge-gate deadline exceeded")

    monkeypatch.setattr(G, "_rework_ack_comments", boom)
    state, msg = _check()
    assert state == G.REWORK_BLOCK, msg
    assert "could not verify" in msg


def test_38_a_host_qualified_repo_reaches_the_api_normalized(rebuild, monkeypatch):
    """Review finding (Codex r2): `-R github.com/o/r` built REST paths such as
    `repos/github.com/o/r/...`."""
    seen = []
    real = G._rework_ack_comments

    def spy(num, repo):
        seen.append(repo)
        return real(num, repo)

    monkeypatch.setattr(G, "_rework_ack_comments", spy)
    rebuild()
    state, msg = G._check_rework("20", "github.com/" + REPO)
    assert state == G.REWORK_OK, msg
    assert seen == [REPO]


def test_39_a_mixed_case_url_still_declares():
    """Review finding (Codex r2): scheme and host are case-insensitive."""
    body = "Replaces: HTTPS://GitHub.com/o/r/pull/10\n"
    assert G._rework_declared_refs(body, "20", "o/r") == {10}
# ── 40-52: the body is read as CommonMark (markdown-it-py), class audit cases ──

from pathlib import Path  # noqa: E402

_TEMPLATE = (
    Path(__file__).resolve().parents[2] / ".github" / "PULL_REQUEST_TEMPLATE.md"
).read_text()


def test_40_the_repo_pr_template_does_not_hide_the_section(rebuild):
    """Class audit (P1): the template's indented HTML comment once swallowed the
    rest of the body, so a real rebuild read as n/a."""
    body = _TEMPLATE + "\n" + _SECTION
    assert G._rework_declared_refs(body, "20", REPO) == {10}
    assert G._rework_section_problems(body) == []
    rebuild(body=body, acks=[])
    state, msg = _check()
    assert state == G.REWORK_BLOCK
    assert "PR #10 has no `## Rework acknowledgement`" in msg


@pytest.mark.parametrize(
    "body",
    [
        "Strips `<!--` markers.\n\nReplaces: #10\n",
        "<!--\n```\n-->\nReplaces: #10\n",
        "```x``` is inline\n\nReplaces: #10\n",
        "1. Replaces: #10\n",
    ],
)
def test_41_rendered_declarations_are_read(body):
    """Class audit: a stray `<!--` in a code span, a fence inside a comment, an
    inline triple-backtick span, and an ordered list item all render the field."""
    assert G._rework_declared_refs(body, "20", REPO) == {10}


@pytest.mark.parametrize(
    "body",
    [
        "> quoted\nReplaces: #10\n",
        "> Replaces: #10\n",
        "- a\n\n\t\t\tReplaces: #10\n",
        "<div>\nReplaces: #10\n</div>\n",
    ],
)
def test_42_quoted_or_code_or_html_text_does_not_declare(body):
    """Class audit: a lazy blockquote continuation, a quote, code nested in a list
    item, and a raw HTML block are not the author's field."""
    assert G._rework_declared_refs(body, "20", REPO) == set()


def test_43_prose_after_the_last_field_is_not_a_value():
    body = _SECTION.replace("Replaces: #10", "Replaces: #30") + "\nThis also touches #10.\n"
    assert G._rework_declared_refs(body, "20", REPO) == {30}


def test_43b_later_prose_does_not_fill_an_empty_last_field():
    body = (
        _SECTION.replace(
            "Questions answered: the spec's two open questions, answered in the design notes",
            "Questions answered:",
        )
        + "\nThanks for reviewing.\n"
    )
    assert G._rework_section_problems(body) == [
        "the `## Rework` section's `Questions answered:` line is empty"
    ]


def test_44_an_unbulleted_url_under_the_field_is_its_value():
    body = _SECTION.replace("Replaces: #10", "Replaces:\nhttps://github.com/o/r/pull/10")
    assert G._rework_declared_refs(body, "20", "o/r") == {10}
    assert G._rework_section_problems(body) == []


def test_44b_a_list_directly_under_a_top_level_field_is_its_value():
    body = _SECTION.replace("Replaces: #10", "Replaces:\n\n- #10\n- #11\n")
    assert G._rework_declared_refs(body, "20", REPO) == {10, 11}


def test_45_setext_headings_are_headings():
    """Class audit: a setext `Rework` heading is the section, and a setext
    subsection ends it."""
    section = _SECTION.replace("## Rework\n", "Rework\n------\n")
    assert G._rework_section_problems(section) == []
    kept = [ln for ln in _SECTION.splitlines() if not ln.startswith("Deviations")]
    body = "\n".join(kept) + "\n\nNotes\n-----\nDeviations: from notes\n"
    assert G._rework_section_problems(body) == ["the `## Rework` section has no `Deviations:` line"]


def test_45b_a_quote_under_a_field_is_not_its_value():
    body = _SECTION.replace("Replaces: #10", "Replaces: #30\n\n> earlier draft said #10\n")
    assert 10 not in G._rework_declared_refs(body, "20", REPO)


@pytest.mark.parametrize(
    "body, is_ack",
    [
        ("## Rework acknowledgement ##\nRead it.", True),
        ("Rework acknowledgement\n----------------------\nRead it.", True),
        ("> ## Rework acknowledgement\nquoting the builder", False),
        ("Rework acknowledgement\n======================\nRead it.", False),
    ],
)
def test_46_acknowledgement_heading_forms(body, is_ack):
    assert G._rework_is_ack(body) is is_ack


@pytest.mark.parametrize(
    "value, refs",
    [
        ("other/repo#10", set()),
        ("https://example.com/doc#10", set()),
        ("see issue#10", set()),
        ("http://github.com/o/r/pull/10", {10}),
        ("#10, #11", {10, 11}),
    ],
)
def test_47_only_standalone_and_this_repo_references_count(value, refs):
    """Class audit: `#N` inside another token named another repository's PR or a
    URL fragment; `http://` URLs were missed."""
    assert G._rework_declared_refs(f"Replaces: {value}\n", "20", "o/r") == refs


@pytest.mark.parametrize("repo", ["o/r", "github.com/o/r", "https://github.com/o/r.git", "o/r.git"])
def test_48_report_repositories_normalize_for_rest_paths(repo):
    assert G._rework_repo(repo) == "o/r"
    assert G._rework_declarations("Replaces: https://github.com/o/r/pull/7\n", "20", repo) == (
        {7},
        [],
    )


def test_49_a_404_is_an_issue_only_when_the_issue_endpoint_says_so(monkeypatch):
    """Class audit: any 404 on the PR endpoint read as "an issue", so a wrong repo
    spelling made a declared reference "not sent back"."""
    import subprocess as sp

    def fake(argv, **kw):
        path = argv[2]
        if "/pulls/" in path:
            return sp.CompletedProcess(argv, 1, "", "gh: Not Found (HTTP 404)")
        return sp.CompletedProcess(argv, 1, "", "gh: Not Found (HTTP 404)")

    monkeypatch.delenv("_TEST_GH_REWORK_TIMELINE", raising=False)
    monkeypatch.setattr(G.subprocess, "run", fake)
    was, why, _state = G._rework_timeline(10, "o/r")
    assert was is None and why

    def fake_issue(argv, **kw):
        if "/pulls/" in argv[2]:
            return sp.CompletedProcess(argv, 1, "", "gh: Not Found (HTTP 404)")
        return sp.CompletedProcess(argv, 0, "false\n", "")

    monkeypatch.setattr(G.subprocess, "run", fake_issue)
    assert G._rework_timeline(10, "o/r")[0] is False


def test_50_a_lagging_commit_list_still_proves_containment(rebuild):
    """Class audit: a commit list read at another head that already contains a
    sent-back head was discarded as could-not-check."""
    rebuild(body="An ordinary change.\n", commits=(OLD_HEAD, "c" * 40))
    state, msg = _check(head=HEAD)
    assert state == G.REWORK_BLOCK, msg
    assert "#10" in msg


def test_51_no_parser_reads_the_body_as_unreadable(rebuild, monkeypatch):
    """Without markdown-it-py an undeclared PR is could-not-check (advisory), and a
    rebuild found by containment still blocks."""
    monkeypatch.setattr(G, "_rework_markdown", lambda: None)
    rebuild(body=_BODY, commits=(HEAD,))
    state, msg = _check()
    assert state == G.REWORK_UNCHECKED, msg
    assert "markdown-it-py" in msg
    rebuild(body=_BODY, commits=(OLD_HEAD, HEAD))
    state, msg = _check()
    assert state == G.REWORK_BLOCK, msg
# ── 52-56: round-3 review findings (the gate matches AGENTS.md's contract) ──


def test_52_a_rebuild_of_a_pr_with_no_rework_spec_blocks(rebuild):
    """Review finding (Codex r3, P1): a needs-architecture-session PR with no posted
    `## Rework spec` has an undecided design; its rebuild must not pass."""
    rebuild(spec=False)
    state, msg = _check()
    assert state == G.REWORK_BLOCK
    assert "PR #10 has no maintainer `## Rework spec` comment" in msg


@pytest.mark.parametrize(
    "row",
    [
        {
            "login": "devin-ai-integration[bot]",
            "association": "NONE",
            "body": "## Rework spec\nmine",
            "created": BEFORE,
        },
        {
            "login": "drive-by",
            "association": "NONE",
            "body": "## Rework spec\nmine",
            "created": BEFORE,
        },
        {
            "login": "maintainer",
            "association": "OWNER",
            "body": "## Rework spec draft\nlater",
            "created": BEFORE,
        },
    ],
)
def test_52b_only_a_maintainer_spec_heading_counts(rebuild, row):
    rebuild(spec=False, acks=[row, _ack()])
    state, msg = _check()
    assert state == G.REWORK_BLOCK
    assert "no maintainer `## Rework spec`" in msg


def test_53_the_kept_deleted_reshaped_line_is_required(rebuild):
    """Review finding (Codex r3): the report template's fifth line went unchecked."""
    rebuild(body=_BODY.replace("Kept / deleted / reshaped as the spec asked: as specified\n", ""))
    state, msg = _check()
    assert state == G.REWORK_BLOCK
    assert "no `Kept / deleted / reshaped as the spec asked:` line" in msg


def test_54_a_devin_aside_line_before_the_heading_is_accepted(rebuild):
    """Review finding (Codex r3): AGENTS.md puts `(aside)` first on a Devin-built
    PR's comments, so the acknowledgement heading sits on the second block."""
    rebuild(
        acks=[_ack(body="(aside)\n\n## Rework acknowledgement\nI read the spec.")],
    )
    state, msg = _check()
    assert state == G.REWORK_OK, msg
    assert G._rework_is_ack("(aside)\n## Rework acknowledgement\nok")
    # Any leading plain paragraph is skipped now, not only `(aside)` (#6074).
    assert G._rework_is_ack("(aside) note\n\n## Rework acknowledgement\nok")


def test_55_a_label_led_bullet_under_a_field_is_its_value():
    """Review finding (Codex r3): `- Storage: SQLite, because ...` under
    `Questions answered:` was read as a new field, leaving the field empty."""
    body = _SECTION.replace(
        "Questions answered: the spec's two open questions, answered in the design notes",
        "Questions answered:\n\n- Storage: SQLite, because it is already the store\n",
    )
    assert G._rework_section_problems(body) == []


def test_56_a_top_level_field_with_a_value_does_not_absorb_the_next_list():
    body = "Replaces: #10\n\n- Closes #200\n"
    assert G._rework_declared_refs(body, "20", REPO) == {10}


# ── 57-59: Codex round 4 ──────────────────────────────────────────


def test_57_a_spec_posted_after_this_pr_opened_blocks(rebuild):
    late = {**_spec(), "created": AFTER}
    rebuild(spec=False, acks=[late, _ack()])
    state, msg = _check()
    assert state == G.REWORK_BLOCK, msg
    assert "posted after this PR was opened" in msg


def test_57b_an_earlier_spec_still_counts_beside_a_later_amendment(rebuild):
    amended = {**_spec("## Rework spec\nAmended: keep the core only."), "created": AFTER}
    rebuild(acks=[_ack(), amended])
    state, msg = _check()
    assert state == G.REWORK_OK, msg


def test_58_an_acknowledgement_older_than_every_spec_blocks(rebuild):
    early = "2026-01-08T00:00:00Z"
    rebuild(acks=[_ack(early)])
    state, msg = _check()
    assert state == G.REWORK_BLOCK, msg
    assert "predates its `## Rework spec`" in msg


@pytest.mark.parametrize("heading", ["## Rework spec", "## Rework Spec (copy)"])
def test_59_a_spec_heading_is_not_the_rework_report(rebuild, heading):
    rebuild(body=_BODY.replace("## Rework\n", heading + "\n"))
    state, msg = _check()
    assert state == G.REWORK_BLOCK, msg
    assert "no `## Rework` heading" in msg


def test_59b_a_rework_heading_with_more_text_still_counts(rebuild):
    rebuild(body=_BODY.replace("## Rework\n", "## Rework specifics for #10\n"))
    state, msg = _check()
    assert state == G.REWORK_OK, msg


# ── 60-62: qualified spec and acknowledgement headings ────────────────


@pytest.mark.parametrize(
    "heading",
    [
        "## Rework spec (amended, decision-complete) \u2014 replaces the round-1 handling",
        "## Rework spec (amended, decision-complete), 2026-10-05",
        "## Rework spec: v2",
        "## REWORK SPEC",
    ],
)
def test_60_a_qualified_spec_heading_counts(rebuild, heading):
    spec = _spec(heading + "\nKeep the core; delete the rest.")
    rebuild(spec=False, acks=[spec, _ack()])
    state, msg = _check()
    assert state == G.REWORK_OK, msg


@pytest.mark.parametrize(
    "heading",
    [
        "## Rework acknowledgment",
        "## Rework acknowledgement (builder, 2026-10-06)",
        "## Rework acknowledgement: split as specified",
    ],
)
def test_61_a_qualified_or_us_spelled_acknowledgement_counts(rebuild, heading):
    rebuild(acks=[_ack(body=heading + "\nI read the spec and will rebuild it.")])
    state, msg = _check()
    assert state == G.REWORK_OK, msg


@pytest.mark.parametrize(
    ("heading", "kind"),
    [
        ("## Rework spec draft", "rework spec"),
        ("## Rework specification ideas", "rework spec"),
        ("## Rework spec:", "rework spec"),
        ("## Rework spec -", "rework spec"),
        ("## Rework spec ()", "rework spec"),
        ("## Rework spec ,,,", "rework spec"),
        ("## Rework acknowledgement needed", "rework acknowledgement"),
        ("## Rework acknowledgments pending", "rework acknowledgement"),
        ("## Rework acknowledgement:", "rework acknowledgement"),
    ],
)
def test_62_a_bare_word_or_wordless_qualifier_does_not_count(heading, kind):
    assert not G._rework_heading_comment(heading + "\nbody", kind)


@pytest.mark.parametrize(
    ("heading", "kind"),
    [
        ("## Rework spec (final; no open questions)", "rework spec"),
        ("## Rework spec (draft)", "rework spec"),
        ("## Rework acknowledgement (split as specified; no deviations)",
         "rework acknowledgement"),
        ("## Rework acknowledgement \u2014 do not retain the old split",
         "rework acknowledgement"),
    ],
)
def test_62b_the_qualifier_is_form_only_its_meaning_is_not_judged(heading, kind):
    """A word list cannot tell a draft from a decision (it blocked the first
    and third headings here and passed "(proposed)"). The row checks form; the
    closing session judges whether a spec is decision-complete."""
    assert G._rework_heading_comment(heading + "\nbody", kind)


@pytest.mark.parametrize(
    "body",
    [
        "(aside)\n\n## Rework acknowledgement (builder)\nI read the spec.",
        "Rework acknowledgement (builder)\n---\nI read the spec.",
        "## Rework acknowledgement \u2010 split as specified\nI read the spec.",
    ],
)
def test_63_qualified_ack_under_aside_setext_or_another_dash_counts(body):
    assert G._rework_heading_comment(body, "rework acknowledgement")


# ── 64+: #6074, a greeting-first spec and the builder's own acknowledgement ──

_GREETING_SPEC = (
    "Thanks for the work on this, and sorry for the long wait.\n\n"
    "## Rework spec\nKeep the core; delete the rest."
)


@pytest.mark.parametrize(
    "body",
    [
        "Hi, thanks for this.\n\n## Rework spec\nx",
        "Hi.\n\nA second paragraph.\n\n## Rework spec\nx",
        "(aside)\n\nThanks.\n\n## Rework spec\nx",
        "Thanks.\n\nRework spec\n-----------\nx",
        "<!-- note -->\nHi.\n\n## Rework spec\nx",
        "| a | b |\n|---|---|\n\n## Rework spec\nx",
    ],
    ids=["one-para", "two-paras", "aside-then-para", "setext", "comment-then-para", "table"],
)
def test_64_plain_paragraphs_before_the_heading_are_skipped(body):
    assert G._rework_heading_comment(body, "rework spec")


@pytest.mark.parametrize(
    "body",
    [
        "- item\n\n## Rework spec\nx",
        "> quoted\n\n## Rework spec\nx",
        "```\ncode\n```\n\n## Rework spec\nx",
        "    indented code\n\n## Rework spec\nx",
        "<div>raw</div>\n\n## Rework spec\nx",
        "Hi.\n\n***\n\n## Rework spec\nx",
        "# Title\n\n## Rework spec\nx",
        "### Notes\n\n## Rework spec\nx",
        "Hi.\n\n- ## Rework spec\nx",
        "- ## Rework spec\nx",
        "- Hi\n\n  ## Rework spec\n  x",
        "Hi.\n\n# Rework spec\nx",
    ],
    ids=[
        "list", "quote", "fence", "indented-code", "raw-html", "rule", "h1-first",
        "h3-first", "heading-in-list-after-para", "heading-in-list", "heading-in-item",
        "level-one",
    ],
)
def test_65_anything_but_a_plain_paragraph_before_the_heading_is_not_read(body):
    assert not G._rework_heading_comment(body, "rework spec")


@pytest.mark.parametrize("association", ["CONTRIBUTOR", "NONE", "FIRST_TIME_CONTRIBUTOR"])
def test_66_a1_the_6042_shape_passes_with_no_override(rebuild, association):
    """A-1: #5941/#6042's structure and timeline, synthetic logins. A maintainer's
    send-back opens with a greeting, the contributor who will build acknowledges it,
    then opens the rebuild. The login's case differs, as GitHub logins may."""
    spec = _spec(_GREETING_SPEC)
    ack = _ack(
        "2026-01-09T12:00:00Z", login="Example-Contributor", association=association
    )
    rebuild(acks=[spec, ack], spec=False, author="example-contributor")
    state, msg = _check()
    assert state == G.REWORK_OK, msg


def test_67_another_non_maintainers_acknowledgement_still_blocks(rebuild):
    rebuild(acks=[_ack(login="drive-by", association="CONTRIBUTOR")], author="builder")
    state, msg = _check()
    assert state == G.REWORK_BLOCK
    assert "or this PR's author" in msg


def test_68_an_unreadable_author_with_only_a_non_maintainer_ack_cannot_verify(rebuild):
    rebuild(acks=[_ack(login="builder", association="CONTRIBUTOR")], author="")
    state, msg = _check()
    assert state == G.REWORK_BLOCK
    assert (
        "could not verify — this PR's author could not be read, so PR #10's "
        "acknowledgement from builder cannot be credited"
    ) in msg


def test_69_an_in_time_maintainer_ack_needs_no_author_read(rebuild):
    """The author is read only when a maintainer's or bot's acknowledgement does not
    already satisfy the rules, so an unreadable author changes nothing here."""
    rebuild(
        acks=[_ack(), _ack(login="builder", association="CONTRIBUTOR")],
        author="__error__",
    )
    state, msg = _check()
    assert state == G.REWORK_OK, msg


def test_70_a_late_maintainer_ack_and_the_builders_with_the_author_unreadable(rebuild):
    """SF-4: the maintainer's acknowledgement is too late and the builder's cannot be
    credited, so the answer is could-not-verify, never "open a fresh PR"."""
    rebuild(
        acks=[_ack(AFTER), _ack(login="builder", association="CONTRIBUTOR")],
        author="",
    )
    state, msg = _check()
    assert state == G.REWORK_BLOCK
    assert "this PR's author could not be read" in msg
    assert "open a fresh PR after posting it" not in msg.split("Remedy:")[0]


@pytest.mark.parametrize(
    "created, expected",
    [
        ("2026-01-08T00:00:00Z", "predates its `## Rework spec`"),
        (AFTER, "was created after this PR was opened"),
    ],
    ids=["before-the-spec", "after-the-rebuild"],
)
def test_71_the_builders_ack_keeps_the_time_rules(rebuild, created, expected):
    rebuild(acks=[_ack(created, login="builder", association="CONTRIBUTOR")])
    state, msg = _check()
    assert state == G.REWORK_BLOCK
    assert expected in msg


def test_72_a_takeover_credits_the_rebuilds_author_not_the_old_prs(rebuild):
    old_author = _ack(login="original-author", association="CONTRIBUTOR")
    rebuild(acks=[old_author], author="taker")
    assert _check()[0] == G.REWORK_BLOCK
    rebuild(acks=[old_author, _ack(login="taker", association="CONTRIBUTOR")], author="taker")
    state, msg = _check()
    assert state == G.REWORK_OK, msg


def test_73_the_builders_ack_after_a_greeting_counts_too(rebuild):
    ack = _ack(
        login="builder",
        association="CONTRIBUTOR",
        body="Thanks for the spec.\n\n## Rework acknowledgement\nI read it.",
    )
    rebuild(acks=[ack])
    state, msg = _check()
    assert state == G.REWORK_OK, msg


def test_74_format_gap_a_paragraph_then_a_real_heading_reads_as_a_spec():
    """Stated residual (owner-accepted): a maintainer comment that explains the
    format in a paragraph and then shows a real heading is read. Examples belong
    in a fenced code section, which is never read."""
    explaining = "The spec uses this heading:\n\n## Rework spec\nthen the body."
    assert G._rework_heading_comment(explaining, "rework spec")
    fenced = "The spec uses this heading:\n\n```\n## Rework spec\n```\n"
    assert not G._rework_heading_comment(fenced, "rework spec")


# ── 75+: the advisory `rework-spec` row on the sent-back PR itself ────


def _row_report(monkeypatch, capsys, *, sent_back, comments, pr="10"):
    monkeypatch.setattr(G.subprocess, "run", ch._router())
    ch._report_env(monkeypatch, scheduled=ch._scheduled_marker(HEAD))
    monkeypatch.setenv("_TEST_GH_PR_BODY", "The original change.\n")
    monkeypatch.setenv("_TEST_GH_PR_CREATED_AT", BEFORE)
    monkeypatch.setenv("_TEST_GH_REWORK_SENT_BACK", sent_back)
    monkeypatch.setenv("_TEST_GH_REWORK_ACK", json.dumps({pr: comments}))
    monkeypatch.setenv("_TEST_GH_REWORK_TIMELINE", "{}")
    monkeypatch.setenv("_TEST_GH_PR_COMMITS", json.dumps({"sha": HEAD, "parents": 1}))
    rc = G.check_pr_report(pr, repo=REPO)
    out = capsys.readouterr().out
    lines = out.splitlines()
    names = [ln.split(":", 1)[0].strip() for ln in lines if not ln.startswith(" ")]
    row = next(ln for ln in lines if ln.startswith("rework-spec"))
    i = lines.index(row)
    detail = []
    for ln in lines[i + 1 :]:
        if not ln.startswith("  "):
            break
        detail.append(ln)
    return rc, row, detail, names, out


def _labelled(label: str | None = "needs-rework", num: int = 10) -> str:
    row = {"number": num, "head": OLD_HEAD, "state": "OPEN"}
    if label:
        row["label"] = label
    return json.dumps(row)


def test_75_the_row_is_n_a_on_a_pr_that_was_not_sent_back(monkeypatch, capsys):
    rc, row, detail, names, _ = _row_report(monkeypatch, capsys, sent_back="", comments=[])
    assert row == "rework-spec    : n/a (not sent back)"
    assert detail == []
    assert names.index("rework-spec") == names.index("rework") + 1


def test_76_a_greeting_first_spec_is_read_and_no_ack_yet(monkeypatch, capsys):
    _, row, detail, _, _ = _row_report(
        monkeypatch, capsys, sent_back=_labelled(), comments=[_spec(_GREETING_SPEC)]
    )
    assert row == (
        "rework-spec    : ok (spec read, posted 2026-01-09; acknowledgement: none yet)"
    )
    joined = " ".join(d.strip() for d in detail)
    assert "the rebuild's own author" in joined, detail
    # The report bounds each detail line and cuts a long one in the middle.
    assert not any("omitted" in d for d in detail), detail


def test_77_the_row_names_the_acknowledgement_it_sees(monkeypatch, capsys):
    ack = _ack("2026-01-09T12:00:00Z", login="builder", association="CONTRIBUTOR")
    _, row, _, _, _ = _row_report(
        monkeypatch, capsys, sent_back=_labelled(), comments=[_spec(), ack]
    )
    assert row == (
        "rework-spec    : ok (spec read, posted 2026-01-09; "
        "acknowledgement: builder (CONTRIBUTOR))"
    )


def test_78_an_ack_before_the_spec_is_named_as_such(monkeypatch, capsys):
    ack = _ack("2026-01-08T00:00:00Z", login="builder", association="CONTRIBUTOR")
    _, row, _, _, _ = _row_report(
        monkeypatch, capsys, sent_back=_labelled(), comments=[_spec(), ack]
    )
    assert "acknowledgement: builder (CONTRIBUTOR) predates the spec" in row, row


def test_79_an_unread_spec_is_advisory_and_counted(monkeypatch, capsys):
    unread = _spec("- see below\n\n## Rework spec\nKeep the core.")
    rc_unread, row, detail, _, out = _row_report(
        monkeypatch, capsys, sent_back=_labelled(), comments=[unread]
    )
    assert row == (
        "rework-spec    : advisory — no maintainer `## Rework spec` comment the gate reads"
    )
    joined = " ".join(d.strip() for d in detail)
    assert "1 maintainer comment(s) carry a `## Rework spec` heading" in joined, detail
    assert "first posted 2026-01-09" in joined, detail
    rc_clean, _, _, _, _ = _row_report(monkeypatch, capsys, sent_back="", comments=[])
    assert rc_unread == rc_clean, out


def test_80_a_fenced_example_is_not_counted_as_an_unread_spec(monkeypatch, capsys):
    example = _spec("Format:\n\n```\n## Rework spec\n```\n")
    _, row, detail, _, _ = _row_report(
        monkeypatch, capsys, sent_back=_labelled(), comments=[example]
    )
    assert row.startswith("rework-spec    : advisory"), row
    assert not any("not read" in d for d in detail), detail


def test_81_an_architecture_pending_pr_is_ok_with_no_spec(monkeypatch, capsys):
    _, row, _, _, _ = _row_report(
        monkeypatch, capsys, sent_back=_labelled("needs-architecture-session"), comments=[]
    )
    assert row == "rework-spec    : ok (architecture decision pending; no spec yet)"


def test_82_both_labels_and_no_spec_is_still_advisory(monkeypatch, capsys):
    both = _labelled("needs-architecture-session") + "\n" + _labelled("needs-rework")
    _, row, _, _, _ = _row_report(monkeypatch, capsys, sent_back=both, comments=[])
    assert row.startswith("rework-spec    : advisory"), row


@pytest.mark.parametrize(
    "sent_back, comments, expected",
    [
        ("__error__", [], "could not check — "),
        (None, "__error__", "could not check — "),
    ],
    ids=["list-unreadable", "comments-unreadable"],
)
def test_83_unreadable_reads_say_could_not_check(monkeypatch, capsys, sent_back, comments, expected):
    _, row, _, _, _ = _row_report(
        monkeypatch,
        capsys,
        sent_back=_labelled() if sent_back is None else sent_back,
        comments=comments,
    )
    assert row.startswith("rework-spec    : " + expected), row


def test_84_a_crash_in_the_row_is_reported_and_never_changes_the_exit_code(
    monkeypatch, capsys
):
    def boom(*_a, **_k):
        raise RuntimeError("synthetic")

    rc_ok, _, _, _, _ = _row_report(
        monkeypatch, capsys, sent_back=_labelled(), comments=[_spec()]
    )
    monkeypatch.setattr(G, "_rework_spec_times", boom)
    rc, row, _, _, _ = _row_report(
        monkeypatch, capsys, sent_back=_labelled(), comments=[_spec()]
    )
    assert row == "rework-spec    : could not check — the row raised RuntimeError"
    assert rc == rc_ok


@pytest.mark.parametrize(
    "sent_back, comments",
    [
        ("", []),
        (_labelled(), [_spec(_GREETING_SPEC)]),
        (_labelled(), [_spec("- x\n\n## Rework spec\ny")]),
        (_labelled("needs-architecture-session"), []),
        ("__error__", []),
    ],
)
def test_85_the_row_never_says_block(monkeypatch, capsys, sent_back, comments):
    """The queue sweep counts a row value starting `BLOCK — ` as blocking, and a
    reader skimming the report would too: this row never blocks, so it never says so."""
    _, row, detail, _, _ = _row_report(
        monkeypatch, capsys, sent_back=sent_back, comments=comments
    )
    assert "block" not in (row + "\n".join(detail)).lower(), (row, detail)


def test_86_a_spent_deadline_on_the_author_read_is_named(rebuild, monkeypatch):
    """Review finding (SF-2): the author read must let an expired merge deadline
    reach the wrapper, as the comment read does, so the row names the deadline
    rather than an unreadable author."""
    rebuild(acks=[_ack(login="builder", association="CONTRIBUTOR")])
    monkeypatch.delenv("_TEST_GH_PR_AUTHOR")
    calls = _no_subprocess(monkeypatch)
    G._merge_deadline = time.monotonic() - 1
    state, msg = _check()
    assert state == G.REWORK_BLOCK
    assert "the merge-gate deadline passed while reading this PR's author" in msg
    assert calls == []


def test_87_an_unread_architecture_decision_is_advisory(monkeypatch, capsys):
    """Review finding (SF-1): on an architecture PR the owner's decision is the
    spec, so one posted in a form the gate cannot read is not "no spec yet"."""
    unread = _spec("Decision:\n\n- keep A\n\n## Rework spec\nKeep A.")
    _, row, detail, _, _ = _row_report(
        monkeypatch, capsys, sent_back=_labelled("needs-architecture-session"),
        comments=[unread],
    )
    assert row.startswith("rework-spec    : advisory"), row
    assert any("maintainer comment(s)" in d for d in detail), detail


def test_88_the_row_names_a_maintainers_acknowledgement_first(monkeypatch, capsys):
    """Review note: a drive-by acknowledgement posted first is not the one shown
    when a maintainer's exists."""
    drive_by = _ack("2026-01-09T06:00:00Z", login="drive-by", association="NONE")
    owner = _ack("2026-01-09T12:00:00Z")
    _, row, _, _, _ = _row_report(
        monkeypatch, capsys, sent_back=_labelled(), comments=[_spec(), drive_by, owner]
    )
    assert "acknowledgement: maintainer (OWNER))" in row, row


def test_89_a_deleted_author_identifies_nobody(rebuild):
    """Security review: GitHub shows every deleted account as `ghost`, so a deleted
    rebuild author would match any other deleted account's acknowledgement."""
    rebuild(acks=[_ack(login="ghost", association="NONE")], author="ghost")
    state, msg = _check()
    assert state == G.REWORK_BLOCK
    assert "this PR's author could not be read" in msg


def test_90_a_comment_that_never_says_rework_is_not_parsed(monkeypatch):
    """Security review: anyone can comment on a public PR and the parser is
    super-linear on some hostile bodies, so a comment with no "rework" in it is
    answered without a parse."""
    calls = []
    real = G._rework_markdown

    def counting():
        calls.append(1)
        return real()

    monkeypatch.setattr(G, "_rework_markdown", counting)
    assert not G._rework_heading_comment("<!-- " * 2000, "rework spec")
    assert not G._rework_has_spec_heading("<!-- " * 2000)
    assert calls == []
    assert G._rework_heading_comment("Hi.\n\n## REWORK spec\nx", "rework spec")
    assert calls


@pytest.mark.parametrize(
    "updated",
    [AFTER, "", None],
    ids=["edited-after-the-rebuild-opened", "edit-time-empty", "edit-time-missing"],
)
def test_91_an_author_ack_edited_after_the_rebuild_opened_blocks(rebuild, updated):
    """Owner ruling (2027-01-02): an acknowledgement credited only because its author
    opened the rebuild counts as it stood when the rebuild opened. An edit time that
    does not parse counts as an edit after."""
    ack = _ack(login="builder", association="CONTRIBUTOR", updated=AFTER)
    if updated is None:
        del ack["updated"]
    else:
        ack["updated"] = updated
    rebuild(acks=[ack])
    state, msg = _check()
    assert state == G.REWORK_BLOCK
    assert "by this PR's author was edited after this PR was opened" in msg


def test_92_an_author_ack_edited_before_the_rebuild_opened_counts(rebuild):
    ack = _ack(BEFORE, login="builder", association="CONTRIBUTOR", updated=CREATED)
    rebuild(acks=[ack])
    state, msg = _check()
    assert state == G.REWORK_OK, msg


def test_93_a_maintainers_ack_edited_after_still_counts_by_creation(rebuild):
    rebuild(acks=[_ack(updated=AFTER)])
    state, msg = _check()
    assert state == G.REWORK_OK, msg


def test_94_a_late_unedited_author_ack_still_gets_the_time_message(rebuild):
    rebuild(acks=[_ack(AFTER, login="builder", association="CONTRIBUTOR")])
    state, msg = _check()
    assert state == G.REWORK_BLOCK
    assert "was created after this PR was opened" in msg


@pytest.mark.parametrize("updated", ["garbage", "2026-01-09T12:00:00"], ids=["garbage", "naive"])
def test_95_an_unreadable_edit_time_counts_as_an_edit_after(rebuild, updated):
    rebuild(acks=[_ack(login="builder", association="CONTRIBUTOR", updated=updated)])
    state, msg = _check()
    assert state == G.REWORK_BLOCK
    assert "or its edit time could not be read" in msg


def test_96_one_unedited_author_ack_is_enough(rebuild):
    edited = _ack(login="builder", association="CONTRIBUTOR", updated=AFTER)
    clean = _ack(login="builder", association="CONTRIBUTOR")
    rebuild(acks=[edited, clean])
    state, msg = _check()
    assert state == G.REWORK_OK, msg


def test_97_the_comment_read_asks_github_for_the_edit_time(monkeypatch):
    """The seam bypasses the command, so pin the field the edit rule reads: without
    it every real author acknowledgement would read as edited."""
    seen = []

    def fake_run(argv, **_kw):
        seen.append(argv)
        raise RuntimeError("stop after recording the command")

    monkeypatch.delenv("_TEST_GH_REWORK_ACK")
    monkeypatch.setattr(G.subprocess, "run", fake_run)
    rows, _why = G._rework_ack_comments(10, REPO)
    assert rows is None
    jq = seen[0][seen[0].index("--jq") + 1]
    assert "updated: .updated_at" in jq
    assert "created: .created_at" in jq


def test_98_a_read_spec_with_no_readable_time_is_not_ok(monkeypatch, capsys):
    """Second-model review: the rework row refuses every rebuild against a spec
    whose posting time does not parse, so the row must not call it ok."""
    spec = _spec(_GREETING_SPEC)
    spec["created"] = "not a time"
    _, row, _, _, _ = _row_report(monkeypatch, capsys, sent_back=_labelled(), comments=[spec])
    assert row == (
        "rework-spec    : could not check — a spec is read, but its posting time "
        "could not be read"
    )
