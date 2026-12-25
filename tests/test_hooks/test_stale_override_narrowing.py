"""``# stale-review-override`` stands only on Codex's clean verdict on an EARLIER commit.

#5028b-2. The sigil used to waive Codex freshness outright and drop the
``--match-head-commit`` binding. Now the normal freshness check runs first; when it
blocks, the override stands only when Codex's newest word on the PR is a clean
verdict on an earlier commit of it, and the merge is bound to the head either way.
A refused override with ``# substitute-review`` beside it falls through to the
substitute (owner ruling 2026-12-14). The base waiver is unchanged.

Driven end to end through ``main()`` with the characterization corpus's seams and
router. Every value is synthetic.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from tests.test_hooks import test_merge_gate_characterization as ch
from tests.test_hooks import test_owner_decision_remedies as od

# The corpus's autouse fixtures, re-exported so they apply here.
from tests.test_hooks.test_merge_gate_characterization import (  # noqa: F401
    _hermetic_pr_files,
    _no_session_markers,
    _pin_canonical_public_repo,
    _reset_merge_deadline,
)

G = ch._mod
HEAD = ch.HEAD
REPO = ch.REPO
C1, C2, C3, C4 = ("1" * 40, "2" * 40, "3" * 40, "4" * 40)
COMMITS = (C1, C2, C3, C4, HEAD)
T = ch.VERDICT_AT  # the clean verdict's time
BEFORE = "2026-11-20T09:30:00Z"
AFTER = "2026-11-20T10:30:00Z"
STALE = "# stale-review-override"
CODEX_REST = "chatgpt-codex-connector[bot]"


def _rev(commit: str, submitted: str | None, *, state: str = "COMMENTED", body="findings"):
    """One Codex review record for the reviews seam."""
    row = {"login": CODEX_REST, "commit_id": commit, "state": state, "body": body}
    if submitted is not None:
        row["submitted_at"] = submitted
    return json.dumps(row)


def _row_node(short: str, *, status: str = "✅ **Completed**", edited: str = T) -> dict:
    """An older-format summary: no state line, a Code Review table row."""
    return ch._codex_node(
        "<!-- codex-pull-request-review-summary -->\n\n## Codex Review Summary\n\n"
        "| Review | Status | Commit | Review trigger |\n| --- | --- | --- | --- |\n"
        f'| 📝 **Code Review** | {status} <relative-time datetime="{edited}">'
        f"{edited}</relative-time> | `{short}` | PR opened |\n",
        created="2026-11-20T08:00:00Z",
        edited=edited,
        editor=ch.CODEX_SLUG,
        edits=(ch.CODEX_SLUG,),
    )


def _merge(
    mp,
    *nodes,
    reviews: str = "",
    commits=COMMITS,
    base_changes=(),
    moves=(),
    prefix: dict | None = None,
    trailer: str = STALE,
    match: str | None = HEAD,
    compare: str | None = None,
    **kw,
) -> int:
    mp.setenv(
        "_TEST_GH_CODEX_SIGNAL", ch._codex_signal(*nodes, base_changes=base_changes, moves=moves)
    )
    if commits is None:  # the read goes to the router (the hook conftest pins a default)
        mp.delenv("_TEST_GH_PR_COMMITS", raising=False)
    else:
        mp.setenv(
            "_TEST_GH_PR_COMMITS",
            commits if isinstance(commits, str) else ch._commits_jsonl(*commits),
        )
    if prefix is not None:
        mp.setenv("_TEST_GH_COMMIT_AT_PREFIX", json.dumps(prefix))
    if compare is not None:
        mp.setenv("_TEST_GH_COMPARE", compare)
    return ch._run(mp, ch._merge_cmd(match=match, trailer=trailer), reviews=reviews, **kw)


def _log_rows() -> dict[str, dict]:
    import os

    log_dir = Path(os.environ["GENESIS_MERGE_OVERRIDE_DIR"])
    rows = [
        json.loads(line)
        for f in sorted(log_dir.glob("*.jsonl"))
        for line in f.read_text().splitlines()
        if line.strip()
    ]
    return {r["sigil"]: r for r in rows}


_COMPARE = json.dumps({"status": "ahead", "ahead_by": 2, "files": 5})


# ── replays of the audited shapes ─────────────────────────────────────


def test_r1_a_clean_verdict_on_an_earlier_commit_stands_and_is_bound(monkeypatch, capsys):
    """#4764's shape: Codex said completed, no findings, on an earlier commit."""
    rc = _merge(monkeypatch, ch._state_node(C3), compare=_COMPARE)
    err = capsys.readouterr().err
    assert rc == 0, err
    assert f"its clean verdict on {C3[:12]}, an earlier commit of this PR" in err
    assert "unreviewed since that verdict: 2 commit(s), 5 file(s)" in err
    assert f"git log {C3[:12]}..{HEAD[:12]} --oneline" in err
    row = _log_rows()["stale-review-override"]
    assert row["waived"] == f"codex-freshness:earlier-{C3[:12]}+base-invariant"
    assert row["outcome"] == "allowed"


def test_r1_unbound_or_bound_elsewhere_is_refused(monkeypatch, capsys):
    assert _merge(monkeypatch, ch._state_node(C3), match=None) == 2
    assert "Codex clean-earlier-verified" in capsys.readouterr().err
    assert _merge(monkeypatch, ch._state_node(C3), match=C4) == 2


def test_r2_a_clean_receipt_on_an_earlier_commit_stands(monkeypatch, capsys):
    """#3576's shape: a receipt and a summary at an earlier commit. The receipt is
    the newest word, so one prefix lookup resolves it."""
    nodes = (ch._state_node(C3, edited=BEFORE), ch._receipt_node(C3[:10], T))
    rc = _merge(monkeypatch, *nodes, prefix={C3[:10]: C3})
    err = capsys.readouterr().err
    assert rc == 0, err
    assert f"its clean verdict on {C3[:12]}, an earlier commit of this PR" in err


def test_r3_a_usage_limit_reply_refuses_and_names_the_routes(monkeypatch, capsys):
    """#4836's shape: the summary failed at the head, then two usage-limit replies."""
    nodes = (
        ch._state_node(HEAD, status="failed", edited=T),
        ch._limit_node("2026-11-20T10:00:02Z"),
        ch._limit_node("2026-11-20T10:05:00Z"),
    )
    rc = _merge(monkeypatch, *nodes)
    err = capsys.readouterr().err
    assert rc == 2
    assert "the stale-review override did not stand in for a current Codex review" in err
    assert "did not stand in: Codex's newest word on this PR is a usage-limit reply" in err
    assert "get the owner's substitute-review approval" in err
    assert "in place of this override: get the owner's CLI-review approval" in err
    # The only sigil spelled is the typed one, in its refusal line.
    for line in err.splitlines():
        if od.SIGIL_RX.search(line):
            assert line.startswith("'# stale-review-override' did not stand in: "), line


_MOVED = ("HeadRefForcePushedEvent",)


def test_r5_a_full_head_id_stands_despite_a_head_force_push(monkeypatch, capsys):
    """#4828's shape (owner ruling 2026-12-14): Codex's clean verdict names the head
    by its full id, but a head force-push makes the at-head check refuse every clean
    signal. The override stands on the full id, bound to the head."""
    nodes = (
        ch._receipt_node(HEAD[:10], "2026-11-20T09:59:58Z"),
        ch._state_node(HEAD, edited=T),
    )
    rc = _merge(monkeypatch, *nodes, moves=_MOVED, prefix={HEAD[:10]: HEAD})
    err = capsys.readouterr().err
    assert rc == 0, err
    assert f"names head {HEAD[:12]} by its full commit id" in err
    assert "unreviewed since that verdict" not in err
    row = _log_rows()["stale-review-override"]
    assert row["waived"] == f"codex-freshness:at-head-{HEAD[:12]}+base-invariant"
    assert _merge(monkeypatch, *nodes, moves=_MOVED, match=None) == 2
    assert "Codex clean-full-head-verified" in capsys.readouterr().err


def test_r5_a_full_head_id_stands_with_no_history_move(monkeypatch, capsys):
    """The ruling has no history condition: a state line naming the full head is
    something the at-head check never reads, so it blocks ("no Codex review found"),
    and the override stands on the full id, bound to the head."""
    rc = _merge(monkeypatch, ch._state_node(HEAD))
    err = capsys.readouterr().err
    assert rc == 0, err
    assert "no Codex review found" not in err
    assert (
        f"names head {HEAD[:12]} by its full commit id; the at-head check did not accept it" in err
    )
    assert "head history" not in err
    assert _merge(monkeypatch, ch._state_node(HEAD), match=None) == 2
    assert "Codex clean-full-head-verified" in capsys.readouterr().err


def test_r5_a_receipt_id_longer_than_40_hex_is_no_full_id(monkeypatch, capsys):
    """41+ hex names no commit: the receipt yields no id at all (no prefix of it)."""
    event = G.codex_comment_event(
        "Codex Review: Didn't find any major issues.\n**Reviewed commit:** `" + HEAD + "0`"
    )
    assert event["kind"] == "unclassified"
    rc = _merge(monkeypatch, ch._receipt_node(HEAD + "0", T), moves=_MOVED)
    assert rc == 2


def test_r5_a_clean_receipt_naming_the_full_head_stands(monkeypatch, capsys):
    rc = _merge(monkeypatch, ch._receipt_node(HEAD, T), moves=_MOVED)
    assert rc == 0, capsys.readouterr().err


def test_r5_a_full_id_one_character_off_the_head_is_refused(monkeypatch, capsys):
    near = HEAD[:-1] + ("0" if HEAD[-1] != "0" else "1")
    rc = _merge(monkeypatch, ch._state_node(near), moves=_MOVED)
    assert rc == 2
    assert f"({near[:12]}) is not one of this PR's commits" in capsys.readouterr().err


def test_r5_an_abbreviated_head_id_is_still_refused(monkeypatch, capsys):
    rc = _merge(monkeypatch, ch._receipt_node(HEAD[:10], T), moves=_MOVED, prefix={HEAD[:10]: HEAD})
    assert rc == 2
    assert "names the head by an abbreviated id" in capsys.readouterr().err


def test_r4_codex_current_needs_no_stand_in(monkeypatch, capsys):
    """#4828's shape: Codex reviewed the head; the sigil waived only the base."""
    rc = _merge(monkeypatch, ch._state_node(HEAD), reviews=_rev(HEAD, T))
    err = capsys.readouterr().err
    assert rc == 0, err
    assert "stands under" not in err
    assert _log_rows()["stale-review-override"]["waived"] == "base-invariant"


# ── edge cases ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "nodes,reviews,want",
    [
        # E1 / E1b: a limit reply after the verdict refuses; one before it does not.
        ((ch._state_node(C3), ch._limit_node("2026-11-20T10:00:01Z")), "", "usage-limit reply"),
        ((ch._limit_node("2026-11-20T09:59:59Z"), ch._state_node(C3)), "", None),
        # E2: a receipt on C3, then the summary running at a later commit.
        (
            (ch._receipt_node(C3[:10], T), ch._state_node(HEAD, status="running", edited=AFTER)),
            "",
            "a review running on",
        ),
        # E3 (a) a review after S in the list; (b) one before S, before T;
        # (c) one before S but submitted after T; (d) one with no submission time.
        ((ch._state_node(C3),), _rev(C4, BEFORE), "a later commit than that verdict's"),
        ((ch._state_node(C3),), _rev(C2, BEFORE), None),
        ((ch._state_node(C3),), _rev(C2, AFTER), "at or after that verdict"),
        ((ch._state_node(C3),), _rev(C2, None), "including a review with no submission time"),
        # E4: a dismissed review at S refuses; E4b: a reply wrapper after T is none.
        (
            (ch._state_node(C3),),
            _rev(C3, BEFORE, state="DISMISSED"),
            "the commit that verdict names",
        ),
        ((ch._state_node(C3),), _rev(C4, AFTER, body=""), None),
        # E18: a tie between clean and a limit reply goes to the limit reply.
        ((ch._state_node(C3), ch._limit_node(T)), "", "usage-limit reply"),
        # E19: no state line: a Completed row stands, any other row does not.
        ((_row_node(C3[:7]),), "", None),
        ((_row_node(C3[:7], status="🔄 **Running**"),), "", "no completed Code Review row"),
        # E20: completed WITH findings is not clean.
        ((ch._state_node(C3, findings=True),), "", "reported findings"),
        ((ch._state_node(C3, findings=None),), "", "no clean findings flag"),
        # No Codex verdict at all.
        ((), "", "Codex has posted no verdict on this PR"),
    ],
    ids=[
        "E1-limit-after",
        "E1b-limit-before",
        "E2-running-later",
        "E3a-review-after-S",
        "E3b-review-before",
        "E3c-review-after-T",
        "E3d-no-submitted-at",
        "E4-dismissed-at-S",
        "E4b-wrapper",
        "E18-tie",
        "E19-row",
        "E19-other-row",
        "E20-findings",
        "E20-no-flag",
        "no-verdict",
    ],
)
def test_the_newest_word_rule(monkeypatch, capsys, nodes, reviews, want):
    rc = _merge(monkeypatch, *nodes, reviews=reviews, prefix={C3[:10]: C3, C3[:7]: C3})
    err = capsys.readouterr().err
    if want is None:
        assert rc == 0, err
        assert "stands under '# stale-review-override'" in err
    else:
        assert rc == 2, err
        assert want in err, err


# ── #5787: an event timed by its own time, never its container's last edit ──
LIMIT_AT = "2026-11-20T10:05:00Z"  # after the verdict T
OTHER_ROW_EDIT = "2026-11-20T10:10:00Z"  # Codex later edits ANOTHER row of the summary


def test_5787_an_edit_to_another_row_does_not_lift_an_old_verdict(monkeypatch, capsys):
    """Devin's scenario: a clean verdict at T, then a usage-limit reply, then Codex
    updates only the Security Review row, which moves the summary's lastEditedAt.
    The Code Review row keeps its own time T, so the reply is the newest word."""
    summary = ch._state_node(C3, edited=OTHER_ROW_EDIT, row_at=T)
    rc = _merge(monkeypatch, summary, ch._limit_node(LIMIT_AT))
    err = capsys.readouterr().err
    assert rc == 2, err
    assert "did not stand in: Codex's newest word on this PR is a usage-limit reply" in err


def test_5787_a_state_line_with_no_row_of_its_own_never_outranks_a_reply(monkeypatch, capsys):
    """No Code Review row names the state's commit, so it has no time of its own: it
    ranks at the summary's creation, and any later limit reply refuses."""
    summary = ch._state_node(C3, edited=OTHER_ROW_EDIT, row_at=None)
    assert _merge(monkeypatch, summary, ch._limit_node(LIMIT_AT)) == 2
    assert "a usage-limit reply" in capsys.readouterr().err


def test_5787_an_older_format_row_is_timed_by_its_own_datetime(monkeypatch, capsys):
    """The summary-row verdict (no state line) takes its row's datetime too."""
    summary = ch._codex_node(
        "<!-- codex-pull-request-review-summary -->\n"
        "| Review | Status | Commit | Review trigger |\n| --- | --- | --- | --- |\n"
        + ch._code_review_row(C3[:7], T),
        created="2026-11-20T09:00:00Z",
        edited=OTHER_ROW_EDIT,
        editor=ch.CODEX_SLUG,
        edits=(ch.CODEX_SLUG,),
    )
    rc = _merge(monkeypatch, summary, ch._limit_node(LIMIT_AT), prefix={C3[:7]: C3})
    assert rc == 2
    assert "a usage-limit reply" in capsys.readouterr().err


def test_5787_a_not_completed_state_keeps_its_last_edit_not_an_old_row(monkeypatch, capsys):
    """A running state line whose summary still holds an older Completed row for the
    same commit must not borrow that row's time: it keeps the summary's last edit
    (the latest it can have been said), so it outranks an older clean receipt."""
    summary = ch._state_node(C3, status="running", edited="2026-11-20T10:30:00Z")
    summary["body"] += (
        "| Review | Status | Commit | Review trigger |\n| --- | --- | --- | --- |\n"
        + ch._code_review_row(C3[:7], "2026-11-20T09:00:30Z")
    )
    rc = _merge(monkeypatch, summary, ch._receipt_node(C3[:10], T), prefix={C3[:10]: C3})
    err = capsys.readouterr().err
    assert rc == 2, err
    assert "did not stand in: Codex's newest word on this PR is a review running on" in err
    assert "row_time" not in G.codex_comment_event(summary["body"])


def test_5787_a_verdict_after_the_reply_still_stands(monkeypatch, capsys):
    """Legitimate: the limit reply came first, then Codex completed the review (its
    row time after the reply), then edited another row. The override stands."""
    summary = ch._state_node(C3, edited=OTHER_ROW_EDIT, row_at="2026-11-20T10:07:00Z")
    rc = _merge(monkeypatch, summary, ch._limit_node(LIMIT_AT))
    err = capsys.readouterr().err
    assert rc == 0, err
    assert f"its clean verdict on {C3[:12]}, an earlier commit of this PR" in err


def test_e5_e6_a_prefix_that_does_not_resolve_or_resolves_elsewhere(monkeypatch, capsys):
    receipt = ch._receipt_node(C3[:10], T)
    assert _merge(monkeypatch, receipt, prefix={C3[:10]: None}) == 2
    assert "does not resolve uniquely" in capsys.readouterr().err
    assert _merge(monkeypatch, receipt, prefix={C3[:10]: "9" * 40}) == 2
    assert "is not one of this PR's commits" in capsys.readouterr().err


def test_e7_e8_a_foreign_edit_or_a_findings_comment_refuses_for_good(monkeypatch, capsys):
    edited = ch._state_node(C3)
    edited["editor"] = {"login": "someone"}
    assert _merge(monkeypatch, edited) == 2
    assert "an account other than Codex" in capsys.readouterr().err
    findings = ch._codex_node("### 💡 Codex Review\n![P1 Badge](x) broken", created=BEFORE)
    assert _merge(monkeypatch, findings, ch._state_node(C3)) == 2
    assert "a Codex findings comment sits on this PR" in capsys.readouterr().err


def test_e9_a_history_move_vetoes_only_a_dropped_verdict(monkeypatch, capsys):
    """D13: no history veto on this route; a rewrite that dropped S refuses by (c)."""
    moves = ("HeadRefForcePushedEvent",)
    assert _merge(monkeypatch, ch._state_node(C3), moves=moves) == 0, capsys.readouterr().err
    rc = _merge(monkeypatch, ch._state_node(C3), moves=moves, commits=(C1, C4, HEAD))
    assert rc == 2
    assert "is not one of this PR's commits" in capsys.readouterr().err


def test_e10_after_a_base_change_only_an_answer_to_a_later_request_counts(monkeypatch, capsys):
    change = "2026-11-20T08:00:00Z"
    # The verdict predates the change.
    assert _merge(monkeypatch, ch._state_node(C3), base_changes=(change,)) == 2
    err = capsys.readouterr().err
    assert "the base changed after that verdict" in err
    assert "Earliest '@codex review' that can count: 2026-11-20 08:30:00 UTC" in err
    # A receipt answering a request made after the cool-down stands.
    ask = ch._codex_node(
        "@codex review", created="2026-11-20T08:31:00Z", login="owner", kind="User"
    )
    nodes = (ask, ch._receipt_node(C3[:10], T))
    rc = _merge(monkeypatch, *nodes, base_changes=(change,), prefix={C3[:10]: C3})
    assert rc == 0, capsys.readouterr().err
    # The summary alone, even after the request, never counts after a base change.
    assert _merge(monkeypatch, ask, ch._state_node(C3), base_changes=(change,)) == 2


@pytest.mark.parametrize(
    "setup,want",
    [
        (lambda mp: {"nodes": (), "signal": ""}, "Codex's comments on this PR could not be read"),
        (lambda mp: {"reviews": "not json"}, "Codex's reviews on this PR could not be read"),
        (lambda mp: {"commits": "__error__"}, "this PR's commit list could not be read"),
        (
            lambda mp: {"commits": tuple(f"{i:040x}" for i in range(1, 251)) + (C3, HEAD)},
            "(it has at least 250 commits, GitHub's cap)",
        ),
        (lambda mp: {"commits": (C1, C3)}, "the branch moved during the check"),
        (
            lambda mp: {"nodes": (ch._state_node(C3, edited="not a time"),)},
            "a time that does not parse",
        ),
        (
            lambda mp: {
                "nodes": (
                    dict(
                        ch._state_node(C3),
                        body=(
                            "<!-- codex-pull-request-review-summary -->\n"
                            "<!-- codex-review-state:v1 {not json} -->"
                        ),
                    ),
                )
            },
            "Codex's summary state (present but unreadable) could not be read",
        ),
    ],
    ids=["signal", "reviews", "commits", "commit-cap", "head-absent", "time", "state-line"],
)
def test_e11_every_unreadable_input_is_could_not_check(monkeypatch, capsys, setup, want):
    opts = setup(monkeypatch)
    signal = opts.pop("signal", None)
    nodes = opts.pop("nodes", (ch._state_node(C3),))
    if signal is not None:
        monkeypatch.setattr(G, "_codex_signal_evidence", lambda *a, **k: None)
    rc = _merge(monkeypatch, *nodes, **opts)
    err = capsys.readouterr().err
    assert rc == 2, err
    assert want in err, err


def test_e12_a_spent_budget_refuses_the_narrowing_and_only_degrades_the_note(monkeypatch, capsys):
    real_earlier, real_range = G._codex_clean_earlier, G._unreviewed_range

    def spent(fn):
        def run(*a, **k):
            G._merge_deadline = time.monotonic() - 1
            return fn(*a, **k)

        return run

    # Before the narrowing: its commit read cannot start, so it refuses.
    monkeypatch.setattr(G, "_codex_clean_earlier", spent(real_earlier))
    rc = _merge(monkeypatch, ch._state_node(C3), commits=None)
    assert rc == 2
    assert "this PR's commit list could not be read" in capsys.readouterr().err
    # Before the NOTE's compare: the merge stands, the count is unavailable.
    monkeypatch.setattr(G, "_codex_clean_earlier", real_earlier)
    monkeypatch.setattr(G, "_unreviewed_range", spent(real_range))
    rc = _merge(monkeypatch, ch._state_node(C3))
    err = capsys.readouterr().err
    assert rc == 0, err
    assert "unreviewed since that verdict: count not available" in err


class TestHookSurface:
    @pytest.fixture(autouse=True)
    def _surface(self, monkeypatch, tmp_path):
        self.dir = tmp_path / "evidence"
        monkeypatch.setenv("GENESIS_OVERRIDE_REVIEW_EVIDENCE_DIR", str(self.dir))
        monkeypatch.setenv("_TEST_GH_BASE_OID", "b" * 40)
        monkeypatch.setenv(
            "_TEST_GH_PR_FILES",
            json.dumps({"filename": "scripts/hooks/git_push_guard.py", "previous_filename": None}),
        )

    def _evidence(self):
        self.dir.mkdir()
        body = f"reviewer: a fallback reviewer. head {HEAD[:12]}. " + "finding: none. " * 20
        (self.dir / f"owner_repo__100__{'b' * 12}__{HEAD}.txt").write_text(body)

    def test_e13_no_evidence_refuses_before_any_codex_read(self, monkeypatch, capsys):
        seen: list[str] = []
        base = ch._router()

        def router(argv, **kw):
            seen.append(" ".join(map(str, argv)))
            return base(argv, **kw)

        monkeypatch.setattr(G, "_codex_signal_evidence", lambda *a, **k: seen.append("graphql"))
        rc = _merge(monkeypatch, ch._state_node(C3), router=router)
        assert rc == 2
        assert "is NOT sufficient by itself here" in capsys.readouterr().err
        assert "graphql" not in seen

    def test_e13_evidence_and_a_clean_earlier_verdict_stand_bound(self, monkeypatch, capsys):
        self._evidence()
        assert _merge(monkeypatch, ch._state_node(C3)) == 0, capsys.readouterr().err
        assert _merge(monkeypatch, ch._state_node(C3), match=None) == 2
        assert "Codex clean-earlier-verified" in capsys.readouterr().err

    def test_e13_a_head_that_moves_after_the_evidence_refuses(self, monkeypatch, capsys):
        self._evidence()
        moved: list[bool] = []
        real_check = G._hook_surface_override_check

        def check(*a, **k):  # a push lands right after the evidence check read HEAD
            result = real_check(*a, **k)
            moved.append(True)
            return result

        monkeypatch.setattr(G, "_hook_surface_override_check", check)
        monkeypatch.setattr(G, "_pr_head_sha", lambda *a, **k: C4 if moved else HEAD)
        rc = _merge(monkeypatch, ch._state_node(C3))
        assert rc == 2
        assert f"the head moved while the override was checked ({HEAD[:12]} then" in (
            capsys.readouterr().err
        )

    def test_gap_fix_a_refused_override_with_evidence_falls_through_at_the_evidence_head(
        self, monkeypatch, capsys
    ):
        """Evidence at the head, the override refused (a usage-limit reply), Devin's
        review at that same head: the substitute stands in, bound to it."""
        self._evidence()
        rc = _merge(
            monkeypatch,
            ch._limit_node(T),
            reviews=ch._devin_at(),
            trailer=STALE + " substitute-review",
        )
        err = capsys.readouterr().err
        assert rc == 0, err
        assert "stands in for Codex under '# substitute-review'" in err

    def test_gap_fix_a_head_that_moves_before_the_substitute_read_refuses(
        self, monkeypatch, capsys
    ):
        """The evidence names HEAD; a push lands after the stale override was judged and
        before the substitute's own head read. The substitute is not tried."""
        self._evidence()
        moved: list[bool] = []
        real_freshness = G._stale_override_freshness

        def freshness(*a, **k):
            result = real_freshness(*a, **k)
            moved.append(True)
            return result

        monkeypatch.setattr(G, "_stale_override_freshness", freshness)
        monkeypatch.setattr(G, "_pr_head_sha", lambda *a, **k: C4 if moved else HEAD)
        rc = _merge(
            monkeypatch,
            ch._limit_node(T),
            reviews=ch._devin_at(C4),
            trailer=STALE + " substitute-review",
            match=C4,
        )
        err = capsys.readouterr().err
        assert rc == 2
        assert (
            f"The substitute review was not tried: the head moved ({HEAD[:12]} then {C4[:12]})"
            in err
        ), err


def test_e14_a_stacked_pr_with_codex_current_waives_only_the_base(monkeypatch, capsys):
    rc = _merge(monkeypatch, reviews=_rev(HEAD, T), base="stacked/x")
    assert rc == 0, capsys.readouterr().err
    assert _log_rows()["stale-review-override"]["waived"] == "base-invariant"


@pytest.mark.parametrize("base", ["main", "stacked/x"], ids=["default", "stacked"])
def test_e15_a_refused_override_falls_through_to_a_substitute(monkeypatch, capsys, base):
    rc = _merge(
        monkeypatch,
        ch._limit_node(T),
        reviews=ch._devin_at(),
        trailer=STALE + " substitute-review",
        base=base,
    )
    err = capsys.readouterr().err
    assert rc == 0, err
    assert "stands in for Codex under '# substitute-review'" in err
    rows = _log_rows()
    assert rows["substitute-review"]["waived"] == "codex-freshness:used"
    assert rows["stale-review-override"]["waived"] == "base-invariant"


def test_e15c_a_refused_override_with_no_substitute_beside_it_blocks(monkeypatch, capsys):
    assert _merge(monkeypatch, ch._limit_node(T), reviews=ch._devin_at()) == 2
    assert "did not stand in" in capsys.readouterr().err


def test_e15_the_hook_surface_evidence_block_is_never_passed_to_a_substitute(
    monkeypatch, capsys, tmp_path
):
    """A block before the freshness half was judged stays a block: the evidence
    vouches for the base the override waives, and a substitute does not."""
    monkeypatch.setenv("GENESIS_OVERRIDE_REVIEW_EVIDENCE_DIR", str(tmp_path / "none"))
    monkeypatch.setenv("_TEST_GH_BASE_OID", "b" * 40)
    monkeypatch.setenv(
        "_TEST_GH_PR_FILES",
        json.dumps({"filename": "scripts/hooks/git_push_guard.py", "previous_filename": None}),
    )
    rc = _merge(
        monkeypatch, ch._limit_node(T), reviews=ch._devin_at(), trailer=STALE + " substitute-review"
    )
    err = capsys.readouterr().err
    assert rc == 2
    assert "is NOT sufficient by itself here" in err and "stands in for Codex" not in err


def test_e16_e17_the_up_front_refusals_are_unchanged(monkeypatch, capsys):
    rc = _merge(monkeypatch, ch._state_node(C3), trailer=STALE + " cli-review=x.md")
    assert rc == 2
    assert "were both given; use one route" in capsys.readouterr().err
    monkeypatch.setenv("GENESIS_CC_SESSION", "1")
    assert _merge(monkeypatch, ch._state_node(C3)) == 2
    assert "no owner is present in this session" in capsys.readouterr().err


@pytest.mark.parametrize(
    "base,default,routes,absent",
    [
        (
            "main",
            "main",
            [
                "AT THIS HEAD in Codex's place: get the owner's substitute-review approval",
                "in place of this override: get the owner's CLI-review approval",
            ],
            ["cannot carry this PR"],
        ),
        (
            "stacked/x",
            "main",
            [
                "beside this override (which still waives the base): get the owner's "
                "substitute-review approval",
                "A CLI review does not waive a non-default base, so it cannot carry this PR.",
            ],
            ["CLI-review approval"],
        ),
        (
            "",
            "main",
            ["in place of this override, if the PR targets the default branch: get the owner's"],
            [],
        ),
    ],
    ids=["default-base", "stacked", "base-unreadable"],
)
def test_e21_the_routes_fit_the_base(monkeypatch, capsys, base, default, routes, absent):
    rc = _merge(monkeypatch, ch._limit_node(T), base=base, default=default)
    err = capsys.readouterr().err
    assert rc == 2
    for text in routes:
        assert text in err, err
    for text in absent:
        assert text not in err, err


def test_e24_the_commit_list_is_read_once_per_merge(monkeypatch, capsys):
    calls: list[str] = []
    base = ch._router()
    rows = ch._commits_jsonl(*COMMITS)

    def router(argv, **kw):
        if any("/pulls/100/commits" in str(a) for a in argv):
            calls.append("commits")
            return ch._proc(0, rows)
        return base(argv, **kw)

    real_rework = G._check_rework

    def rework(*a, **k):  # a later consumer of the same list on the same merge
        assert G._pr_commit_rows("100", REPO)[0] is not None
        return real_rework(*a, **k)

    monkeypatch.setattr(G, "_check_rework", rework)
    rc = _merge(monkeypatch, ch._state_node(C3), commits=None, router=router)
    assert rc == 0, capsys.readouterr().err
    assert calls == ["commits"]
    # main clears it on entry and keeps nothing once the deadline is disarmed.
    G._MERGE_COMMITS_CACHE[("x", "1")] = []
    _merge(monkeypatch, ch._state_node(C3), commits=None, router=router)
    assert ("x", "1") not in G._MERGE_COMMITS_CACHE
    # The report path never arms the deadline, so it never caches.
    G._MERGE_COMMITS_CACHE.clear()
    monkeypatch.setattr(G.subprocess, "run", router)
    assert G._pr_commit_rows("100", REPO)[0] is not None
    assert G._MERGE_COMMITS_CACHE == {}


def test_e25_under_the_typed_sigil_the_core_does_not_offer_the_override(monkeypatch):
    monkeypatch.setattr(G.subprocess, "run", ch._router())
    monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)
    monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", "")
    monkeypatch.setenv("_TEST_GH_CODEX_SIGNAL", ch._codex_signal())
    typed = G._check_codex_reviewed_head_core("100", repo=REPO, stale_typed=True)[1]
    plain = G._check_codex_reviewed_head_core("100", repo=REPO)[1]
    assert "stale-review override" not in typed
    assert (
        "If Codex's newest word here is a clean verdict on an earlier commit, to merge on it: "
        "get the owner's stale-review override" in plain
    )


@pytest.mark.parametrize("broken", ["head", "tree"])
def test_d10_a_retry_block_no_longer_offers_the_stale_override(monkeypatch, broken):
    """With no head to judge (unreadable, or a broken hook tree) the override cannot
    stand, so the core's block says only "Retry." on every surface."""
    monkeypatch.setattr(G.subprocess, "run", ch._router())
    monkeypatch.setenv("_TEST_GH_HEAD_SHA", "" if broken == "head" else HEAD)
    if broken == "tree":
        monkeypatch.setattr(G, "_REVIEW_FINDINGS_ERROR", "ImportError: broken")
    msg = G._check_codex_reviewed_head_core("100", repo=REPO)[1]
    assert msg.endswith("Retry."), msg
    assert "stale-review override" not in msg


# ── the shared classifier ────────────────────────────────────────────────


@pytest.mark.parametrize(
    "body,kind",
    [
        (
            '<!-- codex-review-state:v1 {"code_review": {"commit_sha": "a", "status": "x"}} -->',
            "state",
        ),
        ("<!-- codex-review-state:v1 {nope} -->", "state-unparsed"),
        ("<!-- codex-pull-request-review-summary -->\nno table", "summary-other"),
        ("### 💡 Codex Review\n![P2 Badge](x)", "findings"),
        ("Codex Review: Didn't find any major issues.\n**Reviewed commit:** `abcdef1`", "receipt"),
        ("<!-- codex-review-receipt:v1 -->\n**Reviewed commit:** `abcdef1`", "unclassified"),
        ("To use Codex here, [create an environment](x).", "task-reply"),
        ("You have reached your Codex usage limits for code reviews.", "bounce:usage-limit"),
        ("Codex Review: Something went wrong. Try again.", "bounce:error"),
        ("Hello.", "unclassified"),
    ],
)
def test_one_classifier_names_every_codex_comment(body, kind):
    assert G.codex_comment_event(body)["kind"] == kind


def test_the_summary_is_timed_by_its_last_edit():
    created, edited = object(), object()
    assert G.codex_event_time({"kind": "state"}, created, edited) is edited
    assert G.codex_event_time({"kind": "state"}, created, None) is created
    assert G.codex_event_time({"kind": "receipt"}, created, edited) is created
