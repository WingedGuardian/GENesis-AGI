"""The review ROUND rule: a round is a head that drew findings.

Owner rulings, 2026-10-01: any GitHub App reviewer's finding-bearing review opens
a round; only an explicit informational class (Codex P3, Devin 🔍, CodeRabbit
trivial/info and its nitpick section) does not; clean signals confirm a head and
never add one; evidence from before ``ROUND_RULE_CUTOVER_ISO`` keeps the old
Codex-only count.

Every test passes ``cutover`` explicitly, so none depends on the shipped date.
"""

from __future__ import annotations

import json
import random
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT / "scripts"))

import review_budget as rb  # noqa: E402
import review_findings as rf  # noqa: E402

H1, H2, H3, H4, H5 = ("1" * 40, "2" * 40, "3" * 40, "4" * 40, "5" * 40)
COMMITS = (H1, H2, H3, H4, H5)
CUT = "2026-06-01T00:00:00+00:00"
BEFORE = "2026-01-01T00:00:00Z"
AFTER = "2026-07-01T00:00:00Z"
LATER = "2026-07-02T00:00:00Z"

CODEX = rf.CODEX_LOGIN
DEVIN = "devin-ai-integration[bot]"
RABBIT = "coderabbitai[bot]"
STRANGER = "acme-reviewer[bot]"  # an App with no known format
GATE_FILE = "scripts/hooks/git_push_guard.py"

P1 = "**<sub><sub>![P1 Badge](https://img.shields.io/badge/P1-orange)</sub></sub>  Broken**"
P2 = "**<sub><sub>![P2 Badge](https://img.shields.io/badge/P2-yellow)</sub></sub>  Off by one**"
P3 = "**<sub><sub>![P3 Badge](https://img.shields.io/badge/P3-grey)</sub></sub>  Style**"
CR_MAJOR = "_🎯 Functional Correctness_ | _🟠 Major_ | _⚡ Quick win_\n\n**Wrong.**"
CR_TRIVIAL = "_🧹 Nitpick_ | _🔵 Trivial_\n\n**Rename.**"
CR_MINOR = "_⚠️ Potential issue_ | _🟡 Minor_\n\nbody"


def _devin(marker: str, fid: str = "BUG_0001") -> str:
    meta = json.dumps({"id": fid, "kind": "bug"})
    return f"<!-- devin-review-comment {meta} -->\n\n{marker} **Title**\n\nWhy.\n"


def _rv(login, head, *tops, when=AFTER, body="", state="COMMENTED"):
    return {
        "login": login,
        "commit_id": head,
        "state": state,
        "submitted_at": when,
        "body": body,
        "top_level": list(tops),
    }


def _cm(body, *, login=CODEX, kind="Bot", when=AFTER):
    return {"login": login, "type": kind, "body": body, "created_at": when}


def _ev(
    *,
    head=H5,
    reviews=(),
    comments=(),
    files=("src/x.py",),
    commits=COMMITS,
    cutover=CUT,
    templates=(),
):
    return rb.evaluate_evidence(
        current_head=head,
        commit_heads=commits,
        reviews=reviews,
        issue_comments=comments,
        changed_files=files,
        cutover=cutover,
        external_identity_templates=templates,
    )


def _count(**kw):
    got = _ev(**kw)
    assert got["status"] == "ok", got
    return got["count"]


# -- what opens a round ------------------------------------------------------


@pytest.mark.parametrize(
    "review, rounds",
    [
        (_rv(CODEX, H1), 0),  # a clean Codex review confirms, never advances
        (_rv(CODEX, H1, P3), 0),
        (_rv(CODEX, H1, P2), 1),
        (_rv(CODEX, H1, P1), 1),
        (_rv(CODEX, H1, "an unbadged Codex comment"), 1),  # drift counts
        (_rv(DEVIN, H1, _devin("🟡")), 1),
        (_rv(DEVIN, H1, _devin("🔴")), 1),
        (_rv(DEVIN, H1, _devin("🔍")), 0),
        (_rv(DEVIN, H1, "no metadata at all"), 1),  # drift counts
        (_rv(RABBIT, H1, CR_MAJOR), 1),
        (_rv(RABBIT, H1, CR_TRIVIAL), 0),
        (_rv(RABBIT, H1, "a comment with no header"), 1),  # drift counts
        (_rv(STRANGER, H1, "anything at all"), 1),  # unknown format: any comment
        (_rv(STRANGER, H1), 0),  # reply wrappers / body-only: no top-level comment
        (_rv("github-actions[bot]", H1, P1), 0),
        (_rv("github-advanced-security[bot]", H1, "## CodeQL / x"), 0),
        (_rv("a-maintainer", H1, P1), 0),  # humans never open a round
        (_rv(CODEX, H1, P2, state="DISMISSED"), 1),  # a dismissed round was still spent
    ],
)
def test_what_opens_a_round(review, rounds):
    assert _count(reviews=(review,)) == rounds


@pytest.mark.parametrize(
    "summary, rounds",
    [
        ("🧹 Nitpick comments (2)", 0),
        ("⚠️ Outside diff range comments (1)", 1),
        ("♻️ Duplicate comments (1)", 1),
        ("⚠️ Outside diff range comments (0)", 0),
    ],
)
def test_coderabbit_body_sections(summary, rounds):
    body = f"**Actionable comments posted: 0**\n<details>\n<summary>{summary}</summary>\n</details>"
    assert _count(reviews=(_rv(RABBIT, H1, body=body),)) == rounds


def test_two_reviewers_on_one_head_are_one_round():
    got = _ev(reviews=(_rv(CODEX, H1, P2, P2), _rv(DEVIN, H1, _devin("🟡"))))
    assert got["count"] == 1
    (only,) = got["rounds"]
    assert only["findings"] == 3 and set(only["reviewers"]) == {CODEX, DEVIN}


def test_a_late_review_stays_on_its_own_head():
    """Late attachment was dropped (owner, 2026-10-01): a review that lands after
    a newer head was reviewed still counts on the head it names."""
    got = _ev(reviews=(_rv(DEVIN, H2, _devin("🟡"), when=AFTER), _rv(CODEX, H1, P2, when=LATER)))
    assert got["count"] == 2


def test_a_force_pushed_away_finding_head_counts_and_sorts_first():
    gone = "f" * 40
    got = _ev(reviews=(_rv(CODEX, gone, P1), _rv(DEVIN, H2, _devin("🔴"))))
    assert got["count"] == 2
    assert [r["head"] for r in got["rounds"]] == [gone, H2]


# -- the Codex findings issue comment ----------------------------------------


def _bulb(*shas):
    links = "\n".join(f"https://github.com/o/r/blob/{s}/x.py#L1" for s in shas)
    return f"### 💡 Codex Review\n\n{links}\n{P1}\n"


def test_a_codex_findings_comment_is_a_round_on_its_permalink_head():
    got = _ev(comments=(_cm(_bulb(H3, H3)),))
    assert got["count"] == 1 and got["reviewed_heads"] == [H3]


@pytest.mark.parametrize("shas", [(), (H2, H3)])
def test_a_codex_findings_comment_without_one_head_is_unknown(shas):
    got = _ev(comments=(_cm(_bulb(*shas)),))
    assert got["status"] == "unknown"
    assert "codex_findings_comment_unbound" in got["errors"]


def test_a_codex_findings_comment_before_cutover_keeps_the_old_rule():
    assert _count(comments=(_cm(_bulb(H3), when=BEFORE),)) == 0


# -- inputs that must never read as fewer rounds -----------------------------


def test_a_pending_primary_review_keeps_its_old_rule_count():
    """The old rule counted every primary review, pending included."""
    assert _count(reviews=(_rv(CODEX, H1, when=None, state="PENDING"),)) == 1
    assert _count(reviews=(_rv(DEVIN, H1, _devin("🔴"), when=None, state="PENDING"),)) == 0


def test_a_review_without_a_commit_is_unknown():
    got = _ev(reviews=(_rv(DEVIN, None, _devin("🟡")),))
    assert got["status"] == "unknown" and "malformed_review_head" in got["errors"]


@pytest.mark.parametrize(
    "login, body",
    [
        (CODEX, "### 💡 Codex Review\n\nHere are some automated review suggestions."),
        (RABBIT, "**Actionable comments posted: 2**"),
        (DEVIN, "**Devin Review** found 1 potential issue."),
    ],
)
def test_findings_declared_but_deleted_are_unknown(login, body):
    got = _ev(reviews=(_rv(login, H1, body=body),))
    assert got["status"] == "unknown" and "review_findings_deleted" in got["errors"]


@pytest.mark.parametrize("when", ["not a time", "2026-07-01T00:00:00", 17])
def test_a_malformed_or_zoneless_review_time_is_unknown(when):
    got = _ev(reviews=(_rv(DEVIN, H1, _devin("🟡"), when=when),))
    assert got["status"] == "unknown" and "malformed_review_time" in got["errors"]


@pytest.mark.parametrize("tops", [None, "one string", [1]])
def test_unreadable_comments_on_a_counted_review_are_unknown(tops):
    review = _rv(DEVIN, H1)
    review["top_level"] = tops
    got = _ev(reviews=(review,))
    assert got["status"] == "unknown" and "review_comments_unreadable" in got["errors"]


def test_a_malformed_cutover_is_unknown():
    got = _ev(cutover="yesterday")
    assert got["status"] == "unknown" and "malformed_round_cutover" in got["errors"]


# -- clean signals and the cutover --------------------------------------------


def _clean(sha_prefix, when=AFTER):
    return _cm(
        f"Codex Review: Didn't find any major issues.\nReviewed commit: `{sha_prefix}`", when=when
    )


def test_a_clean_comment_after_cutover_confirms_without_counting():
    got = _ev(head=H3, comments=(_clean(H3[:10]),))
    assert got["count"] == 0 and got["current_head_reviewed"] is True


def test_an_unresolvable_clean_comment_after_cutover_is_ignored_before_it_is_unknown():
    gone = "abcdef1234"
    assert _ev(comments=(_clean(gone),))["status"] == "ok"
    before = _ev(comments=(_clean(gone, when=BEFORE),))
    assert before["status"] == "unknown" and "unresolved_review_head" in before["errors"]


def test_evidence_before_cutover_keeps_the_old_codex_only_count():
    got = _ev(
        reviews=(
            _rv(CODEX, H1, when=BEFORE),  # clean, but the old rule counted it
            _rv(DEVIN, H2, _devin("🔴"), when=BEFORE),  # not the primary: never counted
        ),
        comments=(_clean(H3[:10], when=BEFORE),),
    )
    assert got["reviewed_heads"] == [H1, H3]
    assert got["legacy_heads"] == 2
    assert all(r["legacy"] for r in got["rounds"])


def test_a_head_in_both_rules_counts_once():
    got = _ev(reviews=(_rv(CODEX, H1, when=BEFORE), _rv(DEVIN, H1, _devin("🟡"))))
    assert got["count"] == 1 and got["rounds"][0]["legacy"] is False


def _random_corpus(rng: random.Random, when_choices):
    reviews, comments = [], []
    for _ in range(rng.randint(0, 8)):
        login = rng.choice([CODEX, DEVIN, RABBIT, STRANGER, "a-maintainer"])
        tops = rng.choice([[], [P2], [P3], [_devin("🟡")], [_devin("🔍")], [CR_MAJOR], ["x"]])
        reviews.append(_rv(login, rng.choice(COMMITS), *tops, when=rng.choice(when_choices)))
    for _ in range(rng.randint(0, 3)):
        comments.append(_clean(rng.choice(COMMITS)[:10], when=rng.choice(when_choices)))
    return reviews, comments


def test_at_the_cutover_instant_every_count_is_the_old_count():
    """The grandfathering contract, as a property over random evidence: when all of
    it predates the cutover, the count is exactly the old rule's (every head the
    primary reviewed, by review object or clean comment)."""
    rng = random.Random(20261001)
    for _ in range(200):
        reviews, comments = _random_corpus(rng, [BEFORE])
        old = {r["commit_id"] for r in reviews if r["login"] == CODEX}
        old |= {
            next(h for h in COMMITS if h.startswith(c["body"].rsplit("`", 2)[1])) for c in comments
        }
        got = _ev(reviews=reviews, comments=comments)
        assert got["status"] == "ok", got
        assert set(got["reviewed_heads"]) == old


def test_adding_evidence_never_lowers_the_count_and_clean_evidence_never_changes_it():
    rng = random.Random(7)
    for _ in range(200):
        reviews, comments = _random_corpus(rng, [BEFORE, AFTER, LATER])
        base = _count(reviews=reviews, comments=comments)
        extra, _ = _random_corpus(rng, [AFTER, LATER])
        for item in extra:
            assert _count(reviews=[*reviews, item], comments=comments) >= base
        clean = _rv(rng.choice([DEVIN, RABBIT, STRANGER]), rng.choice(COMMITS), when=LATER)
        assert _count(reviews=[*reviews, clean], comments=comments) == base


# -- round state, trend, and the gate lane's one confirmation ----------------


def test_round_state_and_trend():
    assert _ev()["round_state"] == "none"
    open_ = _ev(head=H2, reviews=(_rv(CODEX, H1, P2), _rv(CODEX, H2, P2, P2)))
    assert open_["round_state"] == "open" and open_["trend"] == "rising"
    done = _ev(head=H3, reviews=(_rv(CODEX, H1, P2, P2), _rv(CODEX, H2, P2)))
    assert done["round_state"] == "complete" and done["trend"] == "falling"


def _gate(head, *extra_reviews, comments=()):
    rounds = (_rv(CODEX, H1, P2), _rv(DEVIN, H2, _devin("🟡")))
    return _ev(head=head, reviews=(*rounds, *extra_reviews), comments=comments, files=(GATE_FILE,))


def test_the_gate_lanes_confirmation_is_granted_once():
    first = _gate(H3)
    assert first["count"] == 2 and first["confirmation_exempt"] is True
    assert first["commit_approval_required"] is False


def test_a_requested_confirmation_spends_it_for_later_heads():
    marker = _cm(rb.confirmation_marker(H3), login="a-maintainer", kind="User")
    at_h3 = _gate(H3, comments=(marker,))
    assert at_h3["confirmation_requested"] is True and at_h3["confirmation_exempt"] is False
    assert at_h3["commit_approval_required"] is False  # the fix may still land
    at_h4 = _gate(H4, comments=(marker,))
    assert at_h4["confirmation_exempt"] is False and at_h4["commit_approval_required"] is True


def test_an_older_clean_review_does_not_spend_it():
    got = _gate(H3, _rv(CODEX, H1))
    assert got["confirmation_exempt"] is True


# -- the shipped cutover constant ---------------------------------------------


def test_the_shipped_cutover_is_a_real_moment_at_or_before_now():
    """An inert far-future placeholder would leave the new rule switched off; a
    date before this change was written would move open PRs retroactively."""
    ok, when = rb._parse_time(rb.ROUND_RULE_CUTOVER_ISO)
    assert ok and when is not None
    assert when >= datetime(2026, 10, 1, tzinfo=UTC)
    assert when <= datetime.now(UTC)


# -- the GraphQL read ----------------------------------------------------------


def _node(head, *, tops=(), replies=(), body="", when=AFTER, more=False, state="COMMENTED"):
    return {
        "state": state,
        "submittedAt": when,
        "body": body,
        "author": {"login": "devin-ai-integration", "__typename": "Bot"},
        "commit": {"oid": head},
        "comments": {
            "pageInfo": {"hasNextPage": more},
            "nodes": [{"replyTo": None, "body": b} for b in tops]
            + [{"replyTo": {"id": "x"}, "body": b} for b in replies],
        },
    }


def test_graphql_rows_keep_only_top_level_comments():
    rows, _ = rb._graphql_rows("reviews", [_node(H1, tops=["a"], replies=["b"])])
    assert rows[0]["top_level"] == ["a"]
    assert rows[0]["login"] == DEVIN and rows[0]["submitted_at"] == AFTER


def test_graphql_review_comments_past_one_page_are_truncated():
    with pytest.raises(rb._Truncated):
        rb._graphql_rows("reviews", [_node(H1, more=True)])


def test_graphql_submitted_review_without_a_time_is_malformed():
    with pytest.raises(ValueError):
        rb._graphql_rows("reviews", [_node(H1, when=None)])
    rows, _ = rb._graphql_rows("reviews", [_node(H1, when=None, state="PENDING")])
    assert rows[0]["state"] == "PENDING"


def test_the_reread_ignores_prose_edits_but_not_new_findings():
    """CodeRabbit marks its comments "Addressed" right after a push, which is when
    sessions commit; comparing raw bodies would read that as `unknown`."""
    first = [rb._graphql_rows("reviews", [_node(H1, tops=[_devin("🟡")])])[0][0]]
    edited = [dict(first[0], top_level=[_devin("🟡") + "\n✅ Addressed in abc"])]
    withdrawn = [dict(first[0], top_level=[_devin("🔍")])]
    assert rb._review_digest(first, rf) == rb._review_digest(edited, rf)
    assert rb._review_digest(first, rf) != rb._review_digest(withdrawn, rf)


# -- the `--check-pr` rounds row ----------------------------------------------


@pytest.fixture
def guard():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "git_push_guard_rounds", _ROOT / "scripts" / "hooks" / "git_push_guard.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_row_reports_an_open_rising_terminal_round(guard):
    got = _ev(
        head=H2,
        reviews=(
            _rv(CODEX, H1, P2),
            _rv(DEVIN, H2, _devin("🟡"), _devin("🔴", "B2")),
            _rv(CODEX, H2),  # Codex has seen this head too: no confirmation left
        ),
        files=(GATE_FILE,),
    )
    row = guard._format_rounds(got)
    assert row.startswith("2 (gate lane, terminal at 2)")
    assert f"open at {H2[:10]} ({DEVIN})" in row
    assert "findings per round 1→2 (RISING)" in row
    assert "TERMINAL: a clean review merges" in row


def test_the_row_names_grandfathered_heads_and_a_complete_round(guard):
    got = _ev(head=H3, reviews=(_rv(CODEX, H1, when=BEFORE),))
    row = guard._format_rounds(got)
    assert row.startswith("1 (ordinary lane, terminal at 4)")
    assert "complete" in row and "1 head(s) counted by the pre-cutover rule" in row
    assert "TERMINAL" not in row


def test_the_row_reads_the_evaluator_when_unpinned(guard, monkeypatch):
    monkeypatch.delenv("_TEST_ROUNDS_ROW", raising=False)
    seen = {}

    def fake(repo, pr, **kw):
        seen["args"] = (repo, pr)
        return {"status": "unknown", "errors": ["lookup_budget_exhausted"]}

    monkeypatch.setattr(guard._review_budget, "evaluate_pr", fake)
    assert guard._rounds_row("7", "o/r") == "unreadable (lookup_budget_exhausted)"
    assert seen["args"] == ("o/r", "7")
    monkeypatch.setattr(guard._review_budget, "evaluate_pr", lambda *a, **k: 1 / 0)
    assert guard._rounds_row("7", "o/r") == "unreadable (lookup failed)"


# -- fixes from the fresh-context audit (2026-10-01) ----------------------------


def test_a_rereview_of_the_round_head_itself_does_not_spend_it():
    got = _gate(H3, _rv(DEVIN, H2, when=LATER), _rv(CODEX, H2, when=LATER))
    assert got["confirmation_exempt"] is True


def test_a_deleted_author_identity_report_still_counts_before_cutover():
    """Legacy equivalence: main matched the identity template on every comment
    body, including one whose author was deleted."""
    template = "external report head={head}"
    deleted = {
        "login": None,
        "type": None,
        "body": f"external report head={H2}",
        "created_at": BEFORE,
    }
    got = _ev(comments=(deleted,), templates=(template,))
    assert got["reviewed_heads"] == [H2]


def test_an_unresolvable_identity_report_after_cutover_is_ignored_before_it_is_unknown():
    template = "external report head={head}"
    gone = "a" * 40  # force-pushed out of the PR
    after = _ev(comments=(_cm(f"external report head={gone}"),), templates=(template,))
    assert after["status"] == "ok" and after["count"] == 0
    assert after["current_head_reviewed"] is False
    before = _ev(
        comments=(_cm(f"external report head={gone}", when=BEFORE),), templates=(template,)
    )
    assert before["status"] == "unknown" and "unresolved_review_head" in before["errors"]


def test_a_stale_findings_module_is_unknown_not_a_traceback(monkeypatch):
    monkeypatch.delattr(rf, "is_finding")
    got = _ev(reviews=(_rv(DEVIN, H1, _devin("🟡")),))
    assert got["status"] == "unknown" and "review_findings_unimportable" in got["errors"]


def test_the_row_does_not_call_a_budgeted_confirmation_terminal(guard):
    row = guard._format_rounds(_gate(H3))
    assert "one exact-head confirmation request still budgeted" in row
    assert "TERMINAL" not in row


# -- the spent rule's shape after the fix-code audit (2026-10-01) ---------------
# Heads still in the PR: commit-list position. Heads a force-push removed: time,
# against the newest round's FIRST event.

T1, T2, T3, T4 = (f"2026-07-0{d}T00:00:00Z" for d in (2, 3, 4, 5))


def _rounds_h1_h3(*extra, head=H4, comments=()):
    rounds = (_rv(CODEX, H1, P2, when=T1), _rv(DEVIN, H3, _devin("🟡"), when=T2))
    return _ev(head=head, reviews=(*rounds, *extra), comments=comments, files=(GATE_FILE,))


def test_a_late_clean_review_of_an_older_live_head_does_not_spend_it():
    """Reviewers run at different speeds: Codex finishing H2 after Devin's H3
    round is not a confirmation after round two."""
    got = _rounds_h1_h3(_rv(CODEX, H2, when=T3))
    assert got["confirmation_exempt"] is True and got["commit_approval_required"] is False


# -- the marker rule (owner ruling 2026-10-01, after round 1 of #2720) ---------
# The confirmation is spent once a marker exists for a head other than the
# current one. No ordering of reviews by commit position or time is consulted.


def _marker(sha, when=AFTER):
    return _cm(rb.confirmation_marker(sha), login="a-maintainer", kind="User", when=when)


def test_a_marker_for_a_force_pushed_away_head_spends_it():
    got = _gate(H3, comments=(_marker("f" * 40),))
    assert got["confirmation_exempt"] is False and got["commit_approval_required"] is True


def test_no_free_confirmation_on_a_head_that_is_itself_a_round():
    got = _gate(H2)  # round two drew findings on the current head: fix it first
    assert got["count"] == 2 and got["confirmation_exempt"] is False
    assert got["approval_required"] is True


def test_a_clean_review_without_a_marker_does_not_spend_it():
    """The documented residual: an owner-approved UNMARKED request at round two that
    comes back clean leaves one marked confirmation still free."""
    got = _gate(H4, _rv(CODEX, H3))
    assert got["confirmation_exempt"] is True


def test_spent_never_reads_ordering():
    """Devin 🔴 / Codex P2 on #2720: reviews landing out of order, or a head later
    in the commit list, must not change whether the confirmation was used."""
    late = _rounds_h1_h3(_rv(CODEX, H2, when=T4), _rv(CODEX, "f" * 40, when=T4))
    assert late["confirmation_exempt"] is True


def test_a_bundled_coderabbit_comment_counts_its_major_behind_a_trivial():
    bundled = CR_TRIVIAL + "\n\n" + CR_MAJOR
    assert rf.is_finding(RABBIT, bundled) is True
    assert rf.is_finding(RABBIT, CR_TRIVIAL + "\n\n" + CR_TRIVIAL) is False
    assert _count(reviews=(_rv(RABBIT, H1, bundled),)) == 1


def test_the_trend_ignores_a_force_pushed_round_it_cannot_place():
    got = _ev(reviews=(_rv(CODEX, "f" * 40, P2, P2, P2), _rv(DEVIN, H1, _devin("🟡"))))
    assert got["count"] == 2 and got["trend"] is None


def test_the_fix_commit_after_a_clean_marked_confirmation_asks():
    """Fix-code audit, round 2 of #2720: the confirmed head's own confirmation is
    spent once the primary reviewed it, so the next fix commit asks."""
    got = _gate(H3, _rv(CODEX, H3), comments=(_marker(H3),))
    assert got["confirmation_exempt"] is False and got["commit_approval_required"] is True


def test_a_coderabbit_source_footer_is_not_a_header():
    trivial = CR_TRIVIAL + "\n\n_Source: Linters/SAST tools_"
    assert rf.is_finding(RABBIT, trivial) is False
    assert rf.is_finding(RABBIT, CR_MAJOR + "\n\n_Source: Learnings_") is True


def test_an_unreadable_entry_after_a_trivial_one_still_counts():
    """Only the `_Source:` footer is skipped; a later entry whose header has no
    readable severity is drift, and drift counts."""
    assert rf.is_finding(RABBIT, CR_TRIVIAL + "\n\n_⚠️ Potential issue_\n\n**Wrong.**") is True


# -- reflection keys: what a round reflection must answer for ----------------
#
# A round reflection names every finding of the open round by an immutable key
# (`c<comment id>`, `r<review id>/<k>`, `i<issue comment id>`). The keys ride on
# the same evaluation as the count, and must never change the count.


def _keyed(rv, review_id, comment_ids):
    return dict(rv, id=review_id, top_level_ids=list(comment_ids))


def test_an_open_round_keys_each_finding_by_its_comment_id():
    got = _ev(
        head=H2,
        reviews=(
            _keyed(_rv(CODEX, H1, P2), 10, [100]),
            _keyed(_rv(CODEX, H2, P2, P3, P1), 11, [111, 112, 113]),
        ),
    )
    assert got["round_state"] == "open"
    # The P3 is informational: it opens no round and owes no disposition.
    assert got["open_keys"] == ["c111", "c113"]
    assert got["reflection_keys"] == "ok"
    assert got["rounds"][-1]["reviews"] == [
        {
            "id": 11,
            "login": CODEX,
            "submitted_at": AFTER,
            "finding_keys": ["c111", "c113"],
            # Parallel to the keys: the P2 is below the floor, the P1 at it.
            "blocking": [False, True],
            # No comment path was given, so nothing is shown about the diff.
            "off_diff": [None, None],
        }
    ]


def test_body_findings_and_a_codex_findings_comment_have_keys():
    body = (
        "**Actionable comments posted: 0**\n<details>\n"
        "<summary>⚠️ Outside diff range comments (2)</summary>\n</details>"
    )
    rabbit = _keyed(_rv(RABBIT, H5, body=body), 20, [])
    bulb = dict(_cm(_bulb(H5)), id=30)
    got = _ev(reviews=(rabbit,), comments=(bulb,))
    assert got["open_keys"] == ["r20:2", "i30"]
    assert got["reflection_keys"] == "ok"
    flags = {k: b for f in got["findings"] for k, b in zip(f["keys"], f["blocking"], strict=True)}
    # The merge gate never scores a body finding, so it is never at the floor;
    # a findings comment carries its own badge.
    assert flags == {"r20:2": False, "i30": True}


def test_a_missing_id_makes_the_keys_unknown_and_never_the_count():
    keyed = _ev(head=H2, reviews=(_keyed(_rv(DEVIN, H2, _devin("🟡")), 40, [400]),))
    bare = _ev(head=H2, reviews=(_rv(DEVIN, H2, _devin("🟡")),))
    assert keyed["reflection_keys"] == "ok" and keyed["open_keys"] == ["c400"]
    assert bare["status"] == "ok" and bare["count"] == keyed["count"] == 1
    assert bare["reflection_keys"] == "unknown" and bare["open_keys"] == []


def test_a_complete_round_owes_nothing_and_a_late_review_stays_on_its_head():
    """Stated residual: no late attachment. A finding submitted on H1 after H2
    was pushed belongs to H1's round, which is complete, so nothing is owed."""
    got = _ev(
        head=H2,
        reviews=(
            _keyed(_rv(CODEX, H1, P2), 10, [100]),
            _keyed(_rv(DEVIN, H1, _devin("🟡"), when=LATER), 41, [410]),
        ),
    )
    assert got["round_state"] == "complete"
    assert got["open_keys"] == [] and got["reflection_keys"] == "ok"


def test_a_legacy_round_at_head_cannot_be_keyed():
    got = _ev(head=H2, reviews=(_keyed(_rv(CODEX, H2, P2, when=BEFORE), 10, [100]),))
    assert got["round_state"] == "open"
    assert got["reflection_keys"] == "unknown"


def test_who_reported_and_who_is_expected():
    """Round 1 expects nobody (the reader waits the whole window); later rounds
    expect every reviewer of an earlier head. A clean review and a Codex clean
    comment both report."""
    first = _ev(head=H1, reviews=(_keyed(_rv(DEVIN, H1, _devin("🟡")), 40, [400]),))
    assert first["expected_reviewers"] == []
    assert first["reviewers_reported"] == [DEVIN]
    later = _ev(
        head=H2,
        reviews=(
            _keyed(_rv(DEVIN, H1, _devin("🟡")), 40, [400]),
            _keyed(_rv(RABBIT, H1), 50, []),
            _keyed(_rv(RABBIT, H2), 51, []),
        ),
        comments=(_clean(H2[:10]),),
    )
    assert later["expected_reviewers"] == [RABBIT, DEVIN]
    assert later["reviewers_reported"] == [CODEX, RABBIT]


def test_ids_never_change_any_existing_field():
    """B1a-1's acceptance as a property: the same evidence with and without ids
    evaluates identically outside the new reflection fields."""
    new = {"open_keys", "reflection_keys", "rounds", "findings", "late_state"}
    rng = random.Random(20261007)
    for _ in range(200):
        reviews, comments = _random_corpus(rng, [BEFORE, AFTER, LATER])
        keyed = [
            dict(
                r,
                id=1000 + i,
                top_level_ids=[5000 + 10 * i + j for j in range(len(r["top_level"]))],
            )
            for i, r in enumerate(reviews)
        ]
        plain = _ev(reviews=reviews, comments=comments)
        withids = _ev(reviews=keyed, comments=comments)
        assert {k: v for k, v in plain.items() if k not in new} == {
            k: v for k, v in withids.items() if k not in new
        }
        strip = [{k: v for k, v in r.items() if k != "reviews"} for r in withids.get("rounds", [])]
        assert strip == [
            {k: v for k, v in r.items() if k != "reviews"} for r in plain.get("rounds", [])
        ]


def test_unknown_carries_the_reflection_fields():
    got = rb._unknown("x")
    assert got["open_keys"] == [] and got["reflection_keys"] == "unknown"
    assert got["reviewers_reported"] == [] and got["expected_reviewers"] == []


@pytest.mark.parametrize(
    "raw, want",
    [
        ("6030876162", 6030876162),
        (6030876162, 6030876162),
        (None, None),
        ("", None),
        ("-1", None),
        ("12a", None),
        ("١٢", None),
        (True, None),
        (0, None),
    ],
)
def test_node_ids_come_from_full_database_id(raw, want):
    """`fullDatabaseId` is a BigInt sent as a string; ids already pass 2**31."""
    node = {} if raw is None else {"fullDatabaseId": raw}
    assert rb._node_id(node) == want


def test_the_query_never_asks_for_the_deprecated_database_id():
    """`databaseId` on reviews and review comments is deprecated (schema
    introspection, 2026-10-07). If GitHub removes it, a query naming it errors
    and every PR's budget goes unknown."""
    query = rb._graphql_query(list(rb._GRAPHQL_CONNECTIONS))
    assert "fullDatabaseId" in query
    assert " databaseId" not in query and "{databaseId" not in query


def test_graphql_rows_carry_ids_parallel_to_top_level():
    node = _node(H1, tops=["a", "b"], replies=["r"])
    node["fullDatabaseId"] = "7"
    node["comments"]["nodes"][0]["fullDatabaseId"] = "71"
    rows, _ = rb._graphql_rows("reviews", [node])
    assert rows[0]["id"] == 7
    assert rows[0]["top_level"] == ["a", "b"] and rows[0]["top_level_ids"] == [71, None]
    comment = {
        "fullDatabaseId": "9",
        "body": "x",
        "createdAt": AFTER,
        "author": {"login": "chatgpt-codex-connector", "__typename": "Bot"},
    }
    assert rb._graphql_rows("comments", [comment])[0][0]["id"] == 9


def test_the_reread_never_compares_ids():
    """A comment deleted and reposted between the two reads changes only its
    id; comparing ids would make that `unknown`, a path the count never had."""
    first = rb._graphql_rows("reviews", [_node(H1, tops=[_devin("🟡")])])[0]
    first[0].update(id=7, top_level_ids=[400])
    reposted = [dict(first[0], id=8, top_level_ids=[401])]
    assert rb._review_digest(first, rf) == rb._review_digest(reposted, rf)


def test_a_mixed_old_and_new_round_at_head_has_partial_keys():
    """A pre-cutover Codex P1 and a post-cutover Devin finding on one head: only
    Devin's is keyed, so the keys must not read as complete."""
    got = _ev(
        head=H2,
        reviews=(
            _keyed(_rv(CODEX, H2, P1, when=BEFORE), 10, [100]),
            _keyed(_rv(DEVIN, H2, _devin("🟡")), 40, [400]),
        ),
    )
    assert got["round_state"] == "open" and got["open_keys"] == ["c400"]
    assert got["reflection_keys"] == "unknown"


@pytest.mark.parametrize(
    "extra, reports",
    [
        (_rv(CODEX, H2, state="PENDING"), False),  # pending: not a report
        (_rv("a-maintainer", H2), False),  # a human never reports
        (_rv("github-actions[bot]", H2), False),  # nor a workflow bot
        (_rv(RABBIT, H2, when=BEFORE), True),  # before cutover still reports
    ],
)
def test_what_counts_as_reporting_on_the_head(extra, reports):
    got = _ev(head=H2, reviews=(extra,))
    assert (extra["login"] in got["reviewers_reported"]) is reports


def test_a_codex_findings_comment_reports_on_its_head():
    got = _ev(head=H5, comments=(dict(_cm(_bulb(H5)), id=30),))
    assert got["reviewers_reported"] == [CODEX]


def test_a_review_counted_twice_keys_its_findings_once():
    row = _keyed(_rv(DEVIN, H2, _devin("🟡")), 40, [400])
    got = _ev(head=H2, reviews=(row, dict(row)))
    assert got["open_keys"] == ["c400"]


def test_an_absurdly_long_id_is_none_not_a_crash():
    assert rb._node_id({"fullDatabaseId": "9" * 5000}) is None


def test_a_clean_pre_cutover_primary_review_at_head_makes_keys_unknown():
    """Accepted, fail-closed: the old rule never read findings, so a head the
    primary reviewed before the cutover cannot be told clean from unkeyed."""
    got = _ev(
        head=H2,
        reviews=(
            _keyed(_rv(CODEX, H2, when=BEFORE), 10, []),
            _keyed(_rv(DEVIN, H2, _devin("🟡")), 40, [400]),
        ),
    )
    assert got["open_keys"] == ["c400"] and got["reflection_keys"] == "unknown"


def test_a_clean_review_of_an_earlier_head_makes_its_reviewer_expected():
    """Deliberate: a reviewer that reviewed an earlier push, even clean, is
    expected again, though that head was never a round."""
    got = _ev(
        head=H2,
        reviews=(_rv(RABBIT, H1), _keyed(_rv(DEVIN, H2, _devin("🟡")), 40, [400])),
    )
    assert got["count"] == 1
    assert got["expected_reviewers"] == [RABBIT]


def test_a_huge_body_count_is_one_key_not_a_billion():
    """Round 1 of #3040: the count comes from reviewer text, so it must never
    size anything. One key per review carries it."""
    body = (
        "**Actionable comments posted: 0**\n<details>\n"
        "<summary>⚠️ Outside diff range comments (999999999)</summary>\n</details>"
    )
    got = _ev(reviews=(_keyed(_rv(RABBIT, H5, body=body), 20, []),))
    assert got["open_keys"] == ["r20:999999999"]


# Devin's body-delivered finding in the shape PR #5787 showed (#5789): the
# "found N" line, the body-findings marker, one metadata tag, no inline comment.
_DEVIN_BODY_FINDING = (
    "**Devin Review** found 1 potential issue.\n\n"
    f"<!-- devin-review-body-findings {'ab' * 32} 1 -->\n"
    "<details><summary>🐛 1 issue in files not directly in the diff</summary>\n\n"
    f"{_devin('🐛')}\n</details>\n"
)


def test_a_devin_body_finding_is_a_readable_round_not_a_deletion():
    got = _ev(reviews=(_keyed(_rv(DEVIN, H5, body=_DEVIN_BODY_FINDING), 30, []),))
    assert got["status"] == "ok", got
    assert got["count"] == 1
    assert got["open_keys"] == ["r30:1"]


def _devin_found(found: int) -> str:
    return _DEVIN_BODY_FINDING.replace("found 1 potential issue", f"found {found} potential issues")


def test_deleted_devin_inline_findings_beside_a_body_finding_are_unknown():
    """Found 3, one delivered in the body, and neither inline comment survives:
    the body finding must not hide the deletion (#5789 review, round 1)."""
    got = _ev(reviews=(_keyed(_rv(DEVIN, H5, body=_devin_found(3)), 30, []),))
    assert got["status"] == "unknown" and "review_findings_deleted" in got["errors"]


def test_a_devin_body_with_two_counts_and_no_inline_comment_is_unknown():
    """Two "found" lines state no single inline count, so a deletion cannot be
    ruled out: it reads as it did before body findings counted."""
    body = "**Devin Review** found 2 potential issues.\n" + _DEVIN_BODY_FINDING
    got = _ev(reviews=(_keyed(_rv(DEVIN, H5, body=body), 30, []),))
    assert got["status"] == "unknown" and "review_findings_deleted" in got["errors"]


def test_echoed_devin_tags_without_a_marker_do_not_hide_a_deletion():
    """No body-findings marker: the tags still count as a body finding, but they
    are not subtracted from "found N", so N with no inline comment is deleted."""
    body = "**Devin Review** found 1 potential issue.\n\n" + _devin("🐛")
    got = _ev(reviews=(_keyed(_rv(DEVIN, H5, body=body), 30, []),))
    assert got["status"] == "unknown" and "review_findings_deleted" in got["errors"]


def test_a_coderabbit_body_only_review_stays_readable():
    """CodeRabbit is not read through the Devin deletion checks: a posted count
    with only body findings left reads as it always did."""
    body = (
        "**Actionable comments posted: 1**\n<details>\n"
        "<summary>⚠️ Outside diff range comments (2)</summary>\n</details>"
    )
    got = _ev(reviews=(_keyed(_rv(RABBIT, H5, body=body), 20, []),))
    assert got["status"] == "ok", got
    assert got["open_keys"] == ["r20:2"]


def test_a_partial_devin_deletion_beside_a_body_finding_stays_readable():
    """One of the two inline comments survives: partial deletion is not caught,
    as for every reviewer (see the deletion branch in `evaluate_evidence`)."""
    review = _keyed(_rv(DEVIN, H5, _devin("🟡"), body=_devin_found(3)), 30, [300])
    got = _ev(reviews=(review,))
    assert got["status"] == "ok", got
    assert got["count"] == 1
    assert got["open_keys"] == ["c300", "r30:1"]


def test_a_huge_devin_body_count_is_one_key_not_a_billion():
    """An inline comment survives, so the marker (which disagrees with the zero
    tags) cannot read as a deletion; the body count is still one key."""
    body = (
        "**Devin Review** found 999999999 potential issues.\n"
        f"<!-- devin-review-body-findings {'ab' * 32} 999999999 -->"
    )
    got = _ev(reviews=(_keyed(_rv(DEVIN, H5, _devin("🟡"), body=body), 31, [310]),))
    assert got["open_keys"] == ["c310", "r31:999999999"]


def _devin_marked(found: int, marker: int, tags: int) -> str:
    return (
        f"**Devin Review** found {found} potential issues.\n\n"
        f"<!-- devin-review-body-findings {'ab' * 32} {marker} -->\n<details>\n\n"
        + "\n".join(_devin("🐛", f"BUG_body_{i}") for i in range(tags))
        + "\n</details>\n"
    )


@pytest.mark.parametrize(
    "found, marker, tags",
    [
        pytest.param(3, 999, 1, id="planted-marker"),
        # Found 1, marker 1: read alone it says "no inline comment"; the second
        # tag makes the body inconsistent, so that reading is not trusted.
        pytest.param(1, 1, 2, id="marker-tag-mismatch"),
    ],
)
def test_a_devin_marker_that_disagrees_with_its_tags_cannot_hide_a_deletion(found, marker, tags):
    """#5814 review: a marker quoted from a reviewed file must not explain away
    deleted inline comments; one that disagrees with the tags is not trusted."""
    body = _devin_marked(found, marker, tags)
    got = _ev(reviews=(_keyed(_rv(DEVIN, H5, body=body), 30, []),))
    assert got["status"] == "unknown" and "review_findings_deleted" in got["errors"]


def test_an_inconsistent_devin_marker_beside_a_surviving_comment_stays_readable():
    """Partial deletion stays uncaught, as for every reviewer: with an inline
    comment left the review is a readable round, its body count the larger."""
    body = _devin_marked(3, 999, 1)
    got = _ev(reviews=(_keyed(_rv(DEVIN, H5, _devin("🟡"), body=body), 30, [300]),))
    assert got["status"] == "ok", got
    assert got["open_keys"] == ["c300", "r30:999"]


def test_a_huge_coderabbit_body_count_reads_instead_of_raising():
    """A section count past int()'s 4,300-digit limit saturates: the round still
    counts, and its body key is unknown rather than the lookup raising."""
    body = (
        "**Actionable comments posted: 0**\n<details>\n"
        f"<summary>⚠️ Outside diff range comments ({'9' * 5000})</summary>\n</details>"
    )
    got = _ev(reviews=(_keyed(_rv(RABBIT, H5, body=body), 20, []),))
    assert got["status"] == "ok", got
    assert got["count"] == 1


def test_a_changed_body_count_changes_the_key():
    def body(n):
        return (
            "**Actionable comments posted: 0**\n<details>\n"
            f"<summary>♻️ Duplicate comments ({n})</summary>\n</details>"
        )

    one = _ev(reviews=(_keyed(_rv(RABBIT, H5, body=body(1)), 20, []),))
    two = _ev(reviews=(_keyed(_rv(RABBIT, H5, body=body(2)), 20, []),))
    assert one["open_keys"] == ["r20:1"] and two["open_keys"] == ["r20:2"]


_TEMPLATE = "external report head={head}"
_GONE = "f" * 40  # a commit a force-push removed from the PR


@pytest.mark.parametrize(
    "branch, reviews, comments, templates, reporters",
    [
        ("review after cutover", (_rv(DEVIN, H2),), (), (), [DEVIN]),
        ("review before cutover", (_rv(DEVIN, H2, when=BEFORE),), (), (), [DEVIN]),
        ("primary review", (_rv(CODEX, H2),), (), (), [CODEX]),
        ("pending primary review", (_rv(CODEX, H2, state="PENDING"),), (), (), []),
        ("human review", (_rv("a-maintainer", H2),), (), (), []),
        ("workflow bot review", (_rv("github-actions[bot]", H2),), (), (), []),
        ("codeql review", (_rv("github-advanced-security[bot]", H2),), (), (), []),
        ("codex clean comment", (), (_clean(H2[:10]),), (), [CODEX]),
        (
            "human posting codex clean text",
            (),
            (_cm(_clean(H2[:10])["body"], login="a-person", kind="User"),),
            (),
            [],
        ),
        ("codex findings comment after cutover", (), (_cm(_bulb(H2)),), (), [CODEX]),
        ("codex findings comment before cutover", (), (_cm(_bulb(H2), when=BEFORE),), (), [CODEX]),
        (
            "findings comment citing two commits, before cutover",
            (),
            (_cm(_bulb(H2, H3), when=BEFORE),),
            (),
            [],
        ),
        (
            "another bot posting a codex-style findings comment",
            (),
            (_cm(_bulb(H2), login=DEVIN),),
            (),
            [],
        ),
        (
            "identity template",
            (),
            (_cm("external report head=" + H2, login="a-person", kind="User"),),
            (_TEMPLATE,),
            ["identity:0"],
        ),
        (
            "identity template, deleted author",
            (),
            (
                {
                    "login": None,
                    "type": None,
                    "body": "external report head=" + H2,
                    "created_at": AFTER,
                },
            ),
            (_TEMPLATE,),
            ["identity:0"],
        ),
        (
            "second identity template",
            (),
            (_cm("second report head=" + H2, login="a-person", kind="User"),),
            (_TEMPLATE, "second report head={head}"),
            ["identity:1"],
        ),
        (
            "identity on a removed commit after cutover",
            (),
            (_cm("external report head=" + _GONE, login="a-person", kind="User"),),
            (_TEMPLATE,),
            [],
        ),
    ],
)
def test_every_evidence_branch_reports_exactly_its_reviewer(
    branch, reviews, comments, templates, reporters
):
    """Class B of #3040's round 1: each branch that recognises a reviewer's
    evidence on a head reports exactly that reviewer, and nobody else."""
    got = _ev(head=H2, reviews=reviews, comments=comments, templates=templates)
    assert got["status"] == "ok", (branch, got["errors"])
    assert got["reviewers_reported"] == reporters, branch
    assert got["expected_reviewers"] == [], branch


def test_two_maximal_body_sections_never_crash_the_lookup():
    """Round 1 of #3040, fix-code audit: a sum of two 4,300-digit counts passes
    int() and overflows str(). The key goes unknown; the count is untouched."""
    nines = "9" * 4300
    body = (
        "**Actionable comments posted: 0**\n"
        f"<details>\n<summary>⚠️ Outside diff range comments ({nines})</summary>\n</details>\n"
        f"<details>\n<summary>♻️ Duplicate comments ({nines})</summary>\n</details>"
    )
    got = _ev(reviews=(_keyed(_rv(RABBIT, H5, body=body), 20, []),))
    assert got["status"] == "ok" and got["count"] == 1
    assert got["reflection_keys"] == "unknown" and got["open_keys"] == []


# -- late reviews: a round advances only on the newest reviewed head ---------
#
# Owner ruling 2026-10-12: every review MARKS the head it reviewed, clean or
# not. A finding review on head X opens a round only if X has no round yet and
# no strict descendant of X was marked before it arrived; otherwise it is a late
# review of an earlier round and is listed in ``findings`` with its round.

T1, T2, T3, T4 = (
    "2026-07-01T00:00:00Z",
    "2026-07-01T01:00:00Z",
    "2026-07-01T02:00:00Z",
    "2026-07-01T03:00:00Z",
)


def _z(when):
    """A fixture time as the budget emits it: normalised ISO-8601."""
    return when.replace("Z", "+00:00")


def _dag(*heads, extra=None):
    """A linear PR history over ``heads``; ``extra`` maps a sha to its parents."""
    extra = extra or {}
    rows = []
    for i, h in enumerate(heads):
        parents = extra.get(h, [heads[i - 1]] if i else [])
        rows.append({"sha": h, "parents": parents})
    return rows


def test_a_finding_on_an_ancestor_after_a_descendant_was_reviewed_opens_no_round():
    reviews = (
        _rv(CODEX, H1, when=T1, body="Looks good."),
        _rv(CODEX, H2, when=T2, body="Looks good."),  # the newer head is reviewed (clean)
        _keyed(_rv(DEVIN, H1, _devin("🟡"), when=T3), 7, [70]),
    )
    late = _ev(head=H2, reviews=reviews, commits=_dag(H1, H2))
    assert late["status"] == "ok" and late["count"] == 0
    assert late["rounds"] == [] and late["open_keys"] == []
    assert late["findings"] == [
        {
            "head": H1,
            "submitted_at": _z(T3),
            "login": DEVIN,
            "keys": ["c70"],
            "blocking": [False],  # Devin's yellow marker is below the floor
            "off_diff": [None],
            "round_head": None,
            "late": True,
        }
    ]
    # Without the commit graph nothing is known to be late: the old count.
    assert _ev(head=H2, reviews=reviews, commits=(H1, H2))["count"] == 1


def test_a_late_review_of_a_head_with_no_round_joins_the_round_it_descends_from():
    got = _ev(
        head=H3,
        commits=_dag(H1, H2, H3),
        reviews=(
            _keyed(_rv(CODEX, H1, P2, when=T1), 1, [10]),  # round 1 at H1
            _rv(CODEX, H3, when=T2, body="Looks good."),  # H3 reviewed clean
            _keyed(_rv(DEVIN, H2, _devin("🟡"), when=T3), 2, [20]),  # late, on H2
        ),
    )
    assert got["count"] == 1 and [r["head"] for r in got["rounds"]] == [H1]
    assert [(f["head"], f["round_head"], f["keys"]) for f in got["findings"]] == [
        (H1, H1, ["c10"]),
        (H2, H1, ["c20"]),
    ]
    # The late review is not one of the round's own reviews.
    assert [s["id"] for s in got["rounds"][0]["reviews"]] == [1]


def test_the_owners_case_a_review_on_the_round_head_after_the_fix_joins_that_round():
    """A review on round head H lands after the fix is pushed but before the
    new head is reviewed: it is part of the round at H, never a round of its own."""
    got = _ev(
        head=H2,
        commits=_dag(H1, H2),
        reviews=(
            _keyed(_rv(CODEX, H1, P2, when=T1), 1, [10]),
            _keyed(_rv(DEVIN, H1, _devin("🟡"), when=T2), 2, [20]),
        ),
    )
    assert got["count"] == 1 and got["round_state"] == "complete"
    assert got["open_keys"] == []  # the round completed: the open-round reader drops them
    assert [(f["head"], f["round_head"], f["keys"]) for f in got["findings"]] == [
        (H1, H1, ["c10"]),
        (H1, H1, ["c20"]),
    ]
    assert got["late_state"] == "ok"


def test_a_clean_review_then_a_finding_on_the_same_head_still_opens_a_round():
    """Revision 3 of the plan wrote "not an ancestor-or-equal of a marked head",
    which would have suppressed this; only a STRICT descendant makes it late."""
    got = _ev(
        head=H2,
        commits=_dag(H1, H2),
        reviews=(
            _rv(CODEX, H2, when=T1, body="Looks good."),
            _rv(DEVIN, H2, _devin("🟡"), when=T2),
        ),
    )
    assert got["count"] == 1 and got["round_state"] == "open"


def test_a_descendant_marked_at_the_same_instant_does_not_make_a_review_late():
    got = _ev(
        head=H2,
        commits=_dag(H1, H2),
        reviews=(
            _rv(CODEX, H2, when=T2, body="Looks good."),
            _rv(DEVIN, H1, _devin("🟡"), when=T2),
        ),
    )
    assert got["count"] == 1


@pytest.mark.parametrize("tops", [[], None])
@pytest.mark.parametrize("body", ["", "   \n", None])
def test_a_reply_wrapper_marks_nothing(body, tops):
    """GitHub records a reply inside a thread as an empty review on the head it
    names; nobody reviewed that head, so it cannot make a later review late."""
    # Before the cutover, where a row without a comment list is still read.
    wrapper = {**_rv(DEVIN, H2, when=BEFORE, body="x"), "top_level": tops, "body": body}
    got = _ev(
        head=H2,
        commits=_dag(H1, H2),
        reviews=(wrapper, _rv(DEVIN, H1, _devin("🟡"), when=T2)),
    )
    assert got["count"] == 1
    assert [m["head"] for m in got["marks"]] == [H1]  # the finding review itself


def test_a_force_pushed_head_is_never_late():
    gone = "f" * 40
    got = _ev(
        head=H2,
        commits=_dag(H1, H2),
        reviews=(
            _rv(CODEX, H2, when=T1, body="Looks good."),
            _rv(DEVIN, gone, _devin("🟡"), when=T2),
        ),
    )
    assert got["count"] == 1 and got["rounds"][0]["head"] == gone


def test_ancestry_runs_through_a_merges_second_parent():
    """A merge whose first parent is not the reviewed side still descends from
    it (MEASURED on #3001, #3002 and #3004: the PR line was parent 2)."""
    side, merge = H2, H3
    reviews = (
        _rv(CODEX, merge, when=T1, body="Looks good."),
        _rv(DEVIN, side, _devin("🟡"), when=T2),
    )
    both = _dag(H1, side, merge, extra={side: [], merge: [H1, side]})
    assert _ev(head=merge, commits=both, reviews=reviews)["count"] == 0
    # The first parent alone would not reach it.
    first_only = _dag(H1, side, merge, extra={side: [], merge: [H1]})
    assert _ev(head=merge, commits=first_only, reviews=reviews)["count"] == 1


def test_every_kind_of_review_signal_marks_its_head():
    """Reviews, Codex clean and findings comments mark; a pending review, a
    human, a workflow bot and the identity template (text anyone can post) do not."""
    templates = ("Reviewed by acme at {head}",)
    got = _ev(
        head=H4,
        commits=_dag(H1, H2, H3, H4),
        templates=templates,
        reviews=(
            _rv(CODEX, H1, when=T1, body="Looks good."),
            _rv(RABBIT, H2, CR_MAJOR, when=T1),
            _rv(CODEX, H3, when=T1, state="PENDING", body="x"),  # pending: not a review yet
            _rv("a-maintainer", H4, P2, when=T1, body="x"),  # a human never marks
            _rv("github-actions[bot]", H4, P2, when=T1, body="x"),  # nor a workflow bot
        ),
        comments=(
            _clean(H3[:10], when=T2),
            _cm(f"Reviewed by acme at {H4}", login="someone", kind="User", when=T3),
        ),
    )
    assert [(m["head"], m["at"]) for m in got["marks"]] == [
        (H1, _z(T1)),
        (H2, _z(T1)),
        (H3, _z(T2)),
    ]


def test_a_codex_findings_comment_is_a_mark_and_can_be_late():
    body = f"### 💡 Codex Review\n\n{P2}\n\nhttps://github.com/o/r/blob/{H1}/x.py#L1"
    got = _ev(
        head=H2,
        commits=_dag(H1, H2),
        reviews=(_rv(CODEX, H2, when=T2, body="Looks good."),),
        comments=(_cm(body, when=T3),),
    )
    assert got["status"] == "ok", got
    assert got["count"] == 0
    assert [f["head"] for f in got["findings"]] == [H1]
    assert (H1, _z(T3)) in [(m["head"], m["at"]) for m in got["marks"]]


def test_late_state_tracks_unkeyable_findings_outside_the_open_round_only():
    unkeyed_late = _ev(
        head=H2,
        commits=_dag(H1, H2),
        reviews=(_rv(CODEX, H1, P2, when=T1), _keyed(_rv(CODEX, H2, P2, when=T2), 2, [20])),
    )
    assert unkeyed_late["reflection_keys"] == "ok"  # the open round is keyed
    assert unkeyed_late["late_state"] == "unknown"  # the earlier round is not
    unkeyed_open = _ev(
        head=H2,
        commits=_dag(H1, H2),
        reviews=(_keyed(_rv(CODEX, H1, P2, when=T1), 1, [10]), _rv(CODEX, H2, P2, when=T2)),
    )
    assert unkeyed_open["reflection_keys"] == "unknown"
    assert unkeyed_open["late_state"] == "ok"


def test_the_commit_graph_only_ever_lowers_the_count_and_never_moves_the_open_round():
    """As a property over random evidence: with ancestry known, a review can only
    become late, so the count can only fall; and the current head has no
    descendant in the graph, so an open round is untouched."""
    rng = random.Random(20261013)
    times = [T1, T2, T3, T4]
    fell = 0
    for _ in range(400):
        reviews, comments = _random_corpus(rng, times)
        bare = _ev(reviews=reviews, comments=comments)
        dag = _ev(reviews=reviews, comments=comments, commits=_dag(*COMMITS))
        assert bare["status"] == dag["status"]
        if bare["status"] != "ok":
            continue
        assert dag["count"] <= bare["count"]
        assert set(dag["reviewed_heads"]) <= set(bare["reviewed_heads"])
        fell += dag["count"] < bare["count"]
        if bare["round_state"] == "open":
            for field in ("round_state", "open_keys", "reflection_keys"):
                assert dag[field] == bare[field], field
    assert fell  # the corpus does exercise late reviews


def test_unknown_carries_the_late_fields():
    got = rb._unknown("x")
    assert got["findings"] == [] and got["marks"] == [] and got["commits"] == []
    assert got["late_state"] == "unknown"


@pytest.mark.parametrize("parents", [["nope"], "x", [None]])
def test_malformed_parents_are_unknown(parents):
    bad = [{"sha": H1, "parents": parents}, {"sha": H2, "parents": [H1]}]
    assert _ev(head=H2, commits=bad)["errors"] == ["malformed_pr_commit"]


def test_a_late_review_of_a_round_head_stays_in_that_round():
    """The first finding review on a head decides it: a later, late one on the
    same head joins the round, it never re-decides it away."""
    got = _ev(
        head=H2,
        commits=_dag(H1, H2),
        reviews=(
            _keyed(_rv(CODEX, H1, P2, when=T1), 1, [10]),
            _rv(RABBIT, H2, when=T2, body="Looks good."),
            _keyed(_rv(DEVIN, H1, _devin("🟡"), when=T3), 2, [20]),
        ),
    )
    assert got["count"] == 1 and got["reviewed_heads"] == [H1]
    assert [s["id"] for s in got["rounds"][0]["reviews"]] == [1, 2]
    assert [f["round_head"] for f in got["findings"]] == [H1, H1]


def test_ancestry_reaches_a_second_parent_deeper_in_the_history():
    """The walk follows every parent at every step, not only at the first."""
    root, side, merge, tip = H1, H2, H3, H4
    commits = _dag(root, side, merge, tip, extra={side: [], merge: [root, side], tip: [merge]})
    reviews = (
        _rv(CODEX, tip, when=T1, body="Looks good."),
        _rv(DEVIN, side, _devin("🟡"), when=T2),
    )
    assert _ev(head=tip, commits=commits, reviews=reviews)["count"] == 0


def test_a_late_review_of_a_legacy_round_head_joins_that_round():
    """A head the old rule counted (the primary reviewed it before the cutover)
    is a round: a late review of it joins it exactly as without the graph."""
    reviews = (
        _rv(CODEX, H1, when=BEFORE, body="x"),  # legacy round at H1
        _rv(CODEX, H2, when=T1, body="Looks good."),
        _keyed(_rv(DEVIN, H1, _devin("🟡"), when=T2), 2, [20]),
    )
    dag = _ev(head=H2, reviews=reviews, commits=_dag(H1, H2))
    bare = _ev(head=H2, reviews=reviews, commits=(H1, H2))
    assert dag["rounds"] == bare["rounds"] and dag["count"] == bare["count"] == 1
    assert dag["rounds"][0]["legacy"] is False and dag["rounds"][0]["findings"] == 1
    assert [f["round_head"] for f in dag["findings"]] == [H1]


def test_round_head_is_chosen_by_ancestry_not_by_list_order():
    """GitHub lists a PR's commits by date. A late review joins the round head
    nearest it in the commit graph even when the list puts the older one later."""
    # Ancestry H1 -> H2 -> H3 -> H4, but the list (by date) puts H2 before H1.
    commits = [
        {"sha": H2, "parents": [H1]},
        {"sha": H1, "parents": []},
        {"sha": H3, "parents": [H2]},
        {"sha": H4, "parents": [H3]},
    ]
    got = _ev(
        head=H4,
        commits=commits,
        reviews=(
            _rv(CODEX, H1, P2, when=T1),
            _rv(CODEX, H2, P2, when=T2),
            _rv(CODEX, H4, when=T3, body="Looks good."),
            _rv(DEVIN, H3, _devin("🟡"), when=T4),
        ),
    )
    assert got["count"] == 2
    assert [f["round_head"] for f in got["findings"]] == [H1, H2, H2]


def test_a_clean_review_before_the_cutover_still_marks_its_head():
    """Owner ruling: ANY review marks the head it reviewed, whenever it landed.
    A finding on an ancestor of a head reviewed before the cutover is late."""
    got = _ev(
        head=H2,
        commits=_dag(H1, H2),
        reviews=(
            _rv(DEVIN, H2, when=BEFORE, body="No issues found."),
            _rv(DEVIN, H1, _devin("🟡"), when=T1),
        ),
    )
    assert got["count"] == 0
    assert [f["round_head"] for f in got["findings"]] == [None]


def test_commits_say_when_ancestry_is_unknown():
    """A bare SHA carries no ancestry: emitted as None, never as a root's []."""
    bare = _ev(head=H2, commits=(H1, H2))
    assert [c["parents"] for c in bare["commits"]] == [None, None]
    dag = _ev(head=H2, commits=_dag(H1, H2))
    assert [c["parents"] for c in dag["commits"]] == [[], [H1]]


@pytest.mark.parametrize("listed", ["a1-first", "a2-first"])
def test_a_merge_of_two_round_lines_has_no_round_head_whatever_the_list_order(listed):
    """A late review on a merge whose two parent lines both opened a round has
    no newest round ancestor; the date-ordered list must not pick one."""
    base, a1, a2, merge, tip = H1, H2, H3, H4, H5
    rows = {
        base: {"sha": base, "parents": []},
        a1: {"sha": a1, "parents": [base]},
        a2: {"sha": a2, "parents": [base]},
        merge: {"sha": merge, "parents": [a1, a2]},
        tip: {"sha": tip, "parents": [merge]},
    }
    order = [base, a1, a2] if listed == "a1-first" else [base, a2, a1]
    got = _ev(
        head=tip,
        commits=[rows[s] for s in (*order, merge, tip)],
        reviews=(
            _rv(CODEX, a1, P2, when=T1),
            _rv(CODEX, a2, P2, when=T1),
            _rv(CODEX, tip, when=T2, body="Looks good."),
            _rv(DEVIN, merge, _devin("🟡"), when=T3),
        ),
    )
    assert got["count"] == 2
    assert [f["round_head"] for f in got["findings"] if f["head"] == merge] == [None]


@pytest.mark.parametrize("state", ["APPROVED", "CHANGES_REQUESTED", "DISMISSED"])
def test_a_bodyless_approval_still_marks_its_head(state):
    """Only a COMMENTED review can be a reply wrapper: an approval with no text
    is a review of the head, so a later finding on its ancestor is late."""
    got = _ev(
        head=H2,
        commits=_dag(H1, H2),
        reviews=(
            _rv(RABBIT, H2, when=T1, state=state),  # no body, no comment
            _rv(DEVIN, H1, _devin("🟡"), when=T2),
        ),
    )
    assert got["count"] == 0
    assert (H2, _z(T1)) in [(m["head"], m["at"]) for m in got["marks"]]


@pytest.mark.parametrize("state", [None, "SOMETHING_NEW"])
def test_a_bodyless_review_of_unknown_state_marks_nothing(state):
    """A state that is not certainly a review reads as a wrapper: marking less
    can only raise the count, never lower it."""
    row = {**_rv(RABBIT, H2, when=T1), "state": state}
    got = _ev(
        head=H2,
        commits=_dag(H1, H2),
        reviews=(row, _rv(DEVIN, H1, _devin("🟡"), when=T2)),
    )
    assert got["count"] == 1


@pytest.mark.parametrize("edited, late", [(None, True), (T4, False)])
def test_an_edited_comment_marks_at_its_edit_time(edited, late):
    """A comment mark takes the edit time: a clean comment on a descendant that
    was edited after an ancestor finding arrived cannot make that finding late."""
    clean = {**_clean(H2[:10], when=T1), "updated_at": edited}
    got = _ev(
        head=H2,
        commits=_dag(H1, H2),
        comments=(clean,),
        reviews=(_rv(DEVIN, H1, _devin("🟡"), when=T2),),
    )
    assert got["count"] == (0 if late else 1)
    assert [m["at"] for m in got["marks"] if m["head"] == H2] == [_z(edited or T1)]


def test_a_malformed_comment_edit_time_is_unknown():
    clean = {**_clean(H2[:10], when=T1), "updated_at": "not a time"}
    assert _ev(head=H2, commits=_dag(H1, H2), comments=(clean,))["status"] == "unknown"


def test_an_edit_time_before_the_comment_never_back_dates_its_mark():
    clean = {**_clean(H2[:10], when=T3), "updated_at": T1}
    got = _ev(head=H2, commits=_dag(H1, H2), comments=(clean,))
    assert [m["at"] for m in got["marks"]] == [_z(T3)]


# -- the producer states its own decisions: `late` per finding, `opened_at` per round
# (issue #3301; the rework of #3324). A reader must never re-derive either: a late
# review on a head that already is a round IS listed in that round's ``reviews``, so
# list membership cannot tell an opening review from a late one.


def test_a_late_review_on_a_head_that_already_is_a_round_is_flagged_late():
    """#3324 round 2: the first review on H1 opens its round; after a descendant
    was reviewed, a second review on H1 is late, yet it still joins H1's round."""
    got = _ev(
        head=H2,
        commits=_dag(H1, H2),
        reviews=(
            _keyed(_rv(CODEX, H1, P2, when=T1), 1, [10]),
            _rv(RABBIT, H2, when=T2, body="Looks good."),
            _keyed(_rv(DEVIN, H1, _devin("🟡"), when=T3), 2, [20]),
        ),
    )
    assert [(f["keys"], f["late"]) for f in got["findings"]] == [(["c10"], False), (["c20"], True)]
    assert got["count"] == 1 and [s["id"] for s in got["rounds"][0]["reviews"]] == [1, 2]
    assert got["rounds"][0]["opened_at"] == _z(T1)
    assert all("late" not in s for s in got["rounds"][0]["reviews"])


def test_a_late_review_of_an_ancestor_is_late_and_joins_the_older_round():
    got = _ev(
        head=H3,
        commits=_dag(H1, H2, H3),
        reviews=(
            _rv(CODEX, H1, P2, when=T1),
            _rv(CODEX, H3, when=T2, body="Looks good."),
            _rv(DEVIN, H2, _devin("🟡"), when=T3),
        ),
    )
    assert [(f["head"], f["round_head"], f["late"]) for f in got["findings"]] == [
        (H1, H1, False),
        (H2, H1, True),
    ]


def test_a_late_codex_findings_comment_is_flagged_late():
    body = f"### 💡 Codex Review\n\n{P2}\n\nhttps://github.com/o/r/blob/{H1}/x.py#L1"
    got = _ev(
        head=H2,
        commits=_dag(H1, H2),
        reviews=(_rv(CODEX, H2, when=T2, body="Looks good."),),
        comments=(_cm(body, when=T3),),
    )
    assert [(f["head"], f["round_head"], f["late"]) for f in got["findings"]] == [(H1, None, True)]


def test_a_review_on_a_force_pushed_head_is_never_late():
    gone = "f" * 40
    got = _ev(
        head=H2,
        commits=_dag(H1, H2),
        reviews=(
            _rv(CODEX, H2, when=T1, body="Looks good."),
            _rv(DEVIN, gone, _devin("🟡"), when=T2),
        ),
    )
    assert [f["late"] for f in got["findings"]] == [False]
    assert got["rounds"][0]["opened_at"] == _z(T2)


def test_a_descendant_marked_at_the_same_instant_leaves_the_review_on_time():
    got = _ev(
        head=H2,
        commits=_dag(H1, H2),
        reviews=(
            _rv(CODEX, H2, when=T2, body="Looks good."),
            _rv(DEVIN, H1, _devin("🟡"), when=T2),
        ),
    )
    assert [f["late"] for f in got["findings"]] == [False]


def test_late_keys_never_enter_the_open_rounds_keys():
    """The current head has no descendant in the PR, so a review on it is never
    late: whatever is late belongs to an earlier round."""
    got = _ev(
        head=H2,
        commits=_dag(H1, H2),
        reviews=(
            _keyed(_rv(CODEX, H1, P2, when=T1), 1, [10]),
            _keyed(_rv(CODEX, H2, P2, when=T2), 2, [20]),
            _keyed(_rv(DEVIN, H1, _devin("🟡"), when=T3), 3, [30]),
        ),
    )
    assert got["round_state"] == "open" and got["open_keys"] == ["c20"]
    late = [k for f in got["findings"] if f["late"] for k in f["keys"]]
    assert late == ["c30"] and not set(late) & set(got["open_keys"])


def test_opened_at_of_a_round_is_its_opening_reviews_time():
    got = _ev(
        head=H2,
        commits=_dag(H1, H2),
        reviews=(_rv(DEVIN, H1, _devin("🟡"), when=T2), _rv(CODEX, H1, P2, when=T1)),
    )
    assert [(r["head"], r["opened_at"]) for r in got["rounds"]] == [(H1, _z(T1))]


@pytest.mark.parametrize(
    "legacy_evidence",
    ["primary review", "clean comment", "identity template"],
)
def test_a_legacy_round_opens_at_its_old_rule_evidence_not_at_a_later_finding(legacy_evidence):
    """The three ways the old rule counted a head, each before the cutover."""
    template = "external report head={head}"
    reviews = [_rv(DEVIN, H1, _devin("🟡"), when=T1)]
    comments = []
    if legacy_evidence == "primary review":
        reviews.append(_rv(CODEX, H1, when=BEFORE, body="x"))
    elif legacy_evidence == "clean comment":
        comments.append(_clean(H1[:10], when=BEFORE))
    else:
        comments.append(
            _cm(f"external report head={H1}", login="someone", kind="User", when=BEFORE)
        )
    got = _ev(
        head=H2, commits=_dag(H1, H2), reviews=reviews, comments=comments, templates=(template,)
    )
    assert got["status"] == "ok", got
    assert [(r["head"], r["opened_at"]) for r in got["rounds"]] == [(H1, _z(BEFORE))]


@pytest.mark.parametrize("earliest_first", [True, False])
def test_a_legacy_round_opens_at_its_earliest_legacy_evidence(earliest_first):
    """Reviews are read before comments, so both orders of the earlier and the
    later evidence are exercised: neither the first nor the last one seen wins."""
    earlier = "2025-12-01T00:00:00Z"
    review_when, comment_when = (earlier, BEFORE) if earliest_first else (BEFORE, earlier)
    got = _ev(
        head=H2,
        commits=_dag(H1, H2),
        reviews=(_rv(CODEX, H1, when=review_when, body="x"),),
        comments=(_clean(H1[:10], when=comment_when),),
    )
    assert got["rounds"][0]["opened_at"] == _z(earlier)


def test_a_primary_reply_wrapper_before_the_cutover_is_legacy_evidence():
    """The old rule counted every primary review, including the empty record
    GitHub makes for a reply in a thread, so its time can open a legacy round
    even though it marks nothing."""
    wrapper = {**_rv(CODEX, H1, when=BEFORE), "top_level": [], "body": ""}
    got = _ev(head=H2, commits=_dag(H1, H2), reviews=(wrapper,))
    assert [(r["head"], r["legacy"], r["opened_at"]) for r in got["rounds"]] == [
        (H1, True, _z(BEFORE))
    ]
    assert got["marks"] == []


def test_a_non_primary_review_before_the_cutover_makes_no_legacy_opening():
    """#3324 round 2 (c4273455013): only the primary's pre-cutover evidence made
    a head a legacy round, so a Devin review before the cutover is just a mark."""
    got = _ev(
        head=H2,
        commits=_dag(H1, H2),
        reviews=(
            _rv(DEVIN, H1, when=BEFORE, body="No issues found."),
            _rv(DEVIN, H1, _devin("🟡"), when=T1),
        ),
    )
    assert [(r["head"], r["legacy"], r["opened_at"]) for r in got["rounds"]] == [
        (H1, False, _z(T1))
    ]


def test_a_legacy_round_known_only_from_a_pending_review_has_no_opening_time():
    """A pending review carries no time. The old rule placed it before the
    cutover, so a later finding's time would be a wrong opening: unknown."""
    pending = {**_rv(CODEX, H1, state="PENDING", body="x"), "submitted_at": None}
    got = _ev(
        head=H2,
        commits=_dag(H1, H2),
        reviews=(pending, _rv(DEVIN, H1, _devin("🟡"), when=T1)),
    )
    assert got["status"] == "ok", got
    assert [(r["head"], r["opened_at"]) for r in got["rounds"]] == [(H1, None)]
    assert [f["late"] for f in got["findings"]] == [False]


def _legacy_by_input(reviews, comments):
    """Heads the old rule counted, read from the INPUT (as in the cutover test
    above), never from ``rounds[].legacy``, which means legacy-and-not-found."""
    heads = {r["commit_id"] for r in reviews if r["login"] == CODEX and r["submitted_at"] == BEFORE}
    heads |= {
        next(h for h in COMMITS if h.startswith(c["body"].rsplit("`", 2)[1]))
        for c in comments
        if c["created_at"] == BEFORE
    }
    return heads


def test_a_head_is_a_round_exactly_when_it_is_legacy_or_one_review_on_it_was_on_time():
    """The producer's two new fields against its own round decision, as a property
    over random evidence WITH a commit graph (bare SHAs know no ancestry, so
    nothing could be late and the property would hold vacuously)."""
    rng = random.Random(20261014)
    times = [BEFORE, T1, T2, T3, T4]
    seen_late = 0
    for _ in range(400):
        reviews, comments = _random_corpus(rng, times)
        got = _ev(reviews=reviews, comments=comments, commits=_dag(*COMMITS))
        if got["status"] != "ok":
            continue
        legacy = _legacy_by_input(reviews, comments)
        rounds = {r["head"]: r for r in got["rounds"]}
        by_head: dict[str, list] = {}
        for f in got["findings"]:
            by_head.setdefault(f["head"], []).append(f)
        for head in set(rounds) | set(by_head):
            on_time = any(not f["late"] for f in by_head.get(head, []))
            assert (head in rounds) == (head in legacy or on_time), (head, got)
            # Once a review on a head is late, every later one is late too.
            flags = [
                f["late"] for f in sorted(by_head.get(head, []), key=lambda f: f["submitted_at"])
            ]
            assert flags == sorted(flags), (head, flags)
        for head, r in rounds.items():
            if head in legacy:
                assert r["opened_at"] == _z(BEFORE), r
            else:
                assert r["opened_at"] == min(f["submitted_at"] for f in by_head[head]), r
        seen_late += sum(f["late"] for f in got["findings"])
    assert seen_late  # the corpus does exercise late reviews


def test_late_and_opened_at_never_depend_on_review_ids():
    rng = random.Random(20261015)
    for _ in range(200):
        reviews, comments = _random_corpus(rng, [BEFORE, T1, T2, T3])
        keyed = [
            dict(r, id=1000 + i, top_level_ids=list(range(len(r["top_level"]))))
            for i, r in enumerate(reviews)
        ]
        plain = _ev(reviews=reviews, comments=comments, commits=_dag(*COMMITS))
        withids = _ev(reviews=keyed, comments=comments, commits=_dag(*COMMITS))
        assert [f["late"] for f in plain.get("findings", [])] == [
            f["late"] for f in withids.get("findings", [])
        ]
        assert [r["opened_at"] for r in plain.get("rounds", [])] == [
            r["opened_at"] for r in withids.get("rounds", [])
        ]


# -- round 1 of #3347: `late` costs one lookup per review, and a legacy round with
# any untimed evidence has no knowable opening time


class _CountingTime(datetime):
    """A datetime that counts its ``<`` comparisons, so cost is measured as
    work done rather than by a wall clock that varies by machine."""

    compared = 0

    def __lt__(self, other):
        type(self).compared += 1
        return super().__lt__(other)


_REAL_PARSE_TIME = rb._parse_time


def _comparisons(monkeypatch, n):
    real = _REAL_PARSE_TIME

    def counting(raw):
        ok, when = real(raw)
        if when is None:
            return ok, when
        return ok, _CountingTime.fromisoformat(when.isoformat())

    monkeypatch.setattr(rb, "_parse_time", counting)
    # n finding reviews on H1, none late: a descendant (H2) is marked only after
    # them. That is the worst case for a scan, which cannot stop early.
    reviews = [_rv(CODEX, H1, P2, when=T1) for _ in range(n)]
    reviews.append(_rv(CODEX, H2, when=T2, body="Looks good."))
    _CountingTime.compared = 0
    got = _ev(head=H2, commits=_dag(H1, H2), reviews=reviews)
    assert got["status"] == "ok" and len(got["findings"]) == n
    assert not any(f["late"] for f in got["findings"])
    return _CountingTime.compared


def test_late_costs_linear_work_in_the_number_of_reviews(monkeypatch):
    """Codex c4276204979: re-checking every mark for every review made this
    quadratic (about n squared comparisons, x4 per doubling of n). Linear work
    roughly doubles; the absolute bound only rules out a quadratic count."""
    small, large = _comparisons(monkeypatch, 400), _comparisons(monkeypatch, 800)
    assert large < 20 * 800, large
    assert large < 3 * small, (small, large)


def _ancestors_from(commits):
    parents = {c["sha"]: c["parents"] or [] for c in commits}

    def ancestors(sha):
        seen, stack = set(), list(parents.get(sha, []))
        while stack:
            node = stack.pop()
            if node in seen or node not in parents:
                continue
            seen.add(node)
            stack.extend(parents.get(node, []))
        return seen

    return ancestors


def test_late_equals_a_brute_force_recomputation_from_the_output():
    """`late` read back from the output's own marks and commit graph: a review is
    late iff some strict descendant of its head was marked strictly before it."""
    rng = random.Random(20261016)
    times = [BEFORE, T1, T2, T3, T4]
    # A line, and a history with a side branch merged back in (H3 branches off
    # H1, H4 merges H2 and H3), so ancestry through a second parent is covered.
    graphs = [_dag(*COMMITS), _dag(*COMMITS, extra={H3: [H1], H4: [H2, H3]})]
    seen_late = 0
    for i in range(800):
        reviews, comments = _random_corpus(rng, times)
        got = _ev(reviews=reviews, comments=comments, commits=graphs[i % 2])
        if got["status"] != "ok":
            continue
        ancestors = _ancestors_from(got["commits"])
        marks = [
            (m["head"], datetime.fromisoformat(m["at"]))
            for m in got["marks"]
            if m["at"] is not None
        ]
        for f in got["findings"]:
            at = datetime.fromisoformat(f["submitted_at"])
            want = any(m_at < at and f["head"] in ancestors(m_head) for m_head, m_at in marks)
            assert f["late"] == want, (f, got["marks"])
            seen_late += want
    assert seen_late


def test_only_a_strict_descendant_marked_strictly_before_makes_a_review_late():
    commits = _dag(H1, H2, H3)

    def late(*marks):
        reviews = [_rv(RABBIT, sha, when=at, body="Looks good.") for sha, at in marks]
        reviews.append(_rv(DEVIN, H1, _devin("🟡"), when=T2))
        return [f["late"] for f in _ev(head=H3, commits=commits, reviews=reviews)["findings"]]

    assert late((H2, T1), (H3, T3)) == [True]  # one descendant was marked before it
    assert late((H3, T3)) == [False]  # the only descendant mark came after it
    assert late((H1, T1)) == [False]  # a mark on its own head never counts


@pytest.mark.parametrize("timed_source", ["primary review", "clean comment", "identity template"])
def test_a_legacy_round_with_any_untimed_evidence_has_no_opening_time(timed_source):
    """Codex c4276204998: a pending review may be the head's earliest evidence,
    so a minimum over the timed evidence alone would be a made-up boundary."""
    template = "external report head={head}"
    pending = {**_rv(CODEX, H1, state="PENDING", body="x"), "submitted_at": None}
    reviews, comments = [pending, _rv(DEVIN, H1, _devin("🟡"), when=T1)], []
    if timed_source == "primary review":
        reviews.append(_rv(CODEX, H1, when=BEFORE, body="x"))
    elif timed_source == "clean comment":
        comments.append(_clean(H1[:10], when=BEFORE))
    else:
        comments.append(
            _cm(f"external report head={H1}", login="someone", kind="User", when=BEFORE)
        )
    got = _ev(
        head=H2, commits=_dag(H1, H2), reviews=reviews, comments=comments, templates=(template,)
    )
    assert got["status"] == "ok", got
    assert [(r["head"], r["opened_at"]) for r in got["rounds"]] == [(H1, None)]


def test_an_untimed_legacy_comment_also_leaves_the_opening_time_unknown():
    got = _ev(
        head=H2,
        commits=_dag(H1, H2),
        reviews=(_rv(CODEX, H1, when=BEFORE, body="x"),),
        comments=(_clean(H1[:10], when=None),),
    )
    assert got["status"] == "ok", got
    assert [(r["head"], r["opened_at"]) for r in got["rounds"]] == [(H1, None)]


def test_untimed_legacy_evidence_changes_nothing_but_the_opening_time():
    pending = {**_rv(CODEX, H1, state="PENDING", body="x"), "submitted_at": None}
    base = [_rv(CODEX, H1, when=BEFORE, body="x"), _rv(DEVIN, H1, _devin("🟡"), when=T1)]
    without = _ev(head=H2, commits=_dag(H1, H2), reviews=base)
    with_pending = _ev(head=H2, commits=_dag(H1, H2), reviews=[pending, *base])
    assert without["rounds"][0]["opened_at"] == _z(BEFORE)
    assert with_pending["rounds"][0]["opened_at"] is None

    def without_opened_at(result):
        return {
            **result,
            "rounds": [{k: v for k, v in r.items() if k != "opened_at"} for r in result["rounds"]],
        }

    assert without_opened_at(with_pending) == without_opened_at(without)


# -- the open round is found by the head's identity, never by list order (#3302)


def _permuted(order):
    """A parent graph H1 -> H2 with head H2, both heads rounds (c1 on H1 at T1,
    c2 on H2 at T2), the commit list in ``order``. GitHub lists commits by date,
    so a rebase or cherry-pick can list the head before its parent."""
    rows = {H1: {"sha": H1, "parents": []}, H2: {"sha": H2, "parents": [H1]}}
    return _ev(
        head=H2,
        commits=[rows[sha] for sha in order],
        reviews=(
            _keyed(_rv(CODEX, H1, P2, when=T1), 1, [1]),
            _keyed(_rv(DEVIN, H2, _devin("🟡"), when=T2), 2, [2]),
        ),
    )


@pytest.mark.parametrize("order", [(H1, H2), (H2, H1)])
def test_the_open_round_is_the_heads_own_whatever_the_commit_order(order):
    got = _permuted(order)
    assert got["status"] == "ok" and got["count"] == 2
    assert got["round_state"] == "open"
    assert got["open_keys"] == ["c2"] and got["reflection_keys"] == "ok"
    # The rounds list keeps its order for output stability; nothing reads it.
    assert [r["head"] for r in got["rounds"]] == list(order)


def test_an_unkeyed_open_round_finding_never_makes_late_debt_unknown_under_any_order():
    """The open round's own findings are judged by ``reflection_keys``; only a
    finding outside it may make ``late_state`` unknown, whatever the list order."""
    rows = {H1: {"sha": H1, "parents": []}, H2: {"sha": H2, "parents": [H1]}}
    for order in ((H1, H2), (H2, H1)):
        got = _ev(
            head=H2,
            commits=[rows[sha] for sha in order],
            reviews=(
                _keyed(_rv(CODEX, H1, P2, when=T1), 1, [1]),
                _rv(DEVIN, H2, _devin("🟡"), when=T2),  # no ids: unkeyable
            ),
        )
        assert got["round_state"] == "open", order
        assert got["reflection_keys"] == "unknown", order
        assert got["late_state"] == "ok", order


def test_shuffling_the_commit_list_never_moves_the_open_round():
    """As a property: the open round, its keys and the count read the head's
    identity, so any permutation of the commit list leaves them unchanged."""
    rng = random.Random(3302)
    opened = 0
    for _ in range(300):
        reviews, comments = _random_corpus(rng, [T1, T2, T3, T4])
        reviews = [
            _keyed(r, i, [i * 10 + j for j in range(len(r["top_level"]))])
            for i, r in enumerate(reviews, 1)
        ]
        head = rng.choice(COMMITS)
        dag = _dag(*COMMITS)
        base = _ev(head=head, reviews=reviews, comments=comments, commits=dag)
        shuffled = list(dag)
        rng.shuffle(shuffled)
        got = _ev(head=head, reviews=reviews, comments=comments, commits=shuffled)
        assert got["status"] == base["status"]
        if base["status"] != "ok":
            continue
        for field in ("round_state", "open_keys", "reflection_keys", "count", "late_state"):
            assert got[field] == base[field], field
        opened += base["round_state"] == "open"
    assert opened  # the corpus does produce open rounds


def test_the_row_names_the_open_round_by_the_head_under_a_permuted_list(guard):
    row = guard._format_rounds(_permuted((H2, H1)))
    assert f"open at {H2[:10]} ({DEVIN})" in row


# -- budget facts for the past-round-4 readers -------------------------------


@pytest.mark.parametrize(
    "login, body, want",
    [
        (CODEX, P1, True),
        (CODEX, P2, False),
        (CODEX, "no badge here", None),
        (DEVIN, _devin("🔴"), True),
        (DEVIN, _devin("🟡"), False),
        (DEVIN, _devin("🟥"), True),
        (DEVIN, "no metadata at all", None),  # unreadable, never "below the floor"
        (RABBIT, CR_MAJOR, True),
        (RABBIT, "_⚠️ Potential issue_ | _🔴 Critical_\n\nbody", True),
        (RABBIT, CR_MINOR, False),
        # Each finding segment decides: a Major after a Minor is at the floor.
        (RABBIT, CR_MINOR + "\n\n---\n\n" + CR_MAJOR, True),
        # A source footer is not a severity header, in either number.
        (RABBIT, CR_MINOR + "\n\n_Source: Linters/SAST tools_", False),
        (RABBIT, CR_MINOR + "\n\n_Sources: Coding guidelines, Learnings_", False),
        # A segment whose header level cannot be read makes the comment unreadable;
        # a later header line inside the same segment is not read, as in the gate.
        (RABBIT, CR_MINOR + "\n\n---\n\n_⚠️ Potential issue_ | _🟣 Severe_", None),
        (RABBIT, CR_MINOR + "\n\n_⚠️ Potential issue_ | _🟣 Severe_", False),
        (RABBIT, "no header", None),
        (STRANGER, P1, None),
    ],
)
def test_is_blocking_reads_the_floor(login, body, want):
    assert rf.is_blocking(login, body) is want


def _pathed(rv, review_id, comment_ids, paths):
    return dict(_keyed(rv, review_id, comment_ids), top_level_paths=list(paths))


@pytest.mark.parametrize(
    "paths, files, off, scored",
    [
        # In the diff.
        (["src/x.py", "src/x.py"], ("src/x.py",), [False, False], [False, True]),
        # A floor comment whose file left the diff: the merge gate would not score it.
        (["src/x.py", "other.py"], ("src/x.py",), [False, True], [False, False]),
        # No path: nothing is shown either way.
        (["other.py", None], ("src/x.py",), [True, None], [False, True]),
        # An empty file set proves nothing.
        (["other.py", "other.py"], (), [None, None], [False, True]),
        # A renamed file's earlier path is in the diff.
        (
            ["old.py", "old.py"],
            ({"filename": "new.py", "previous_filename": "old.py"},),
            [False, False],
            [False, True],
        ),
        # A path that is not a non-empty string is no path.
        ([["other.py"], 5], ("src/x.py",), [None, None], [False, True]),
        (["", {"a": 1}], ("src/x.py",), [None, None], [False, True]),
    ],
)
def test_each_finding_says_whether_its_file_is_still_in_the_diff(paths, files, off, scored):
    """``off_diff`` is a fact beside the level, never a change to it: the level
    is what the reviewer wrote, and the file set moves with every push."""
    got = _ev(
        head=H2,
        reviews=(_pathed(_rv(CODEX, H2, P2, P1), 11, [111, 113], paths),),
        files=files,
    )
    assert got["status"] == "ok", got
    for entry in (got["rounds"][-1]["reviews"][0], got["findings"][0]):
        assert entry["blocking"] == [False, True]  # the P2 and the P1, as written
        assert entry["off_diff"] == off
        # The merge gate's reading: at the floor and not provably off the diff.
        merged = zip(entry["blocking"], entry["off_diff"], strict=True)
        assert [b is True and o is not True for b, o in merged] == scored


def test_body_and_comment_keys_say_nothing_about_the_diff():
    body = (
        "**Actionable comments posted: 0**\n<details>\n"
        "<summary>⚠️ Outside diff range comments (2)</summary>\n</details>"
    )
    rabbit = _keyed(_rv(RABBIT, H5, body=body), 20, [])
    bulb = dict(_cm(_bulb(H5)), id=30)
    got = _ev(reviews=(rabbit,), comments=(bulb,))
    assert [f["off_diff"] for f in got["findings"]] == [[None], [None]]


def test_a_reviewer_list_too_old_to_know_the_floor_reads_unknown(monkeypatch):
    """Version skew between the two sibling modules: the count is unchanged and
    every flag reads unknown, never "below the floor"."""
    review = _pathed(_rv(CODEX, H5, P1), 11, [111], ["src/x.py"])
    bulb = dict(_cm(_bulb(H4)), id=30)
    base = _ev(reviews=(review,), comments=(bulb,))
    monkeypatch.delattr(rf, "is_blocking")
    got = _ev(reviews=(review,), comments=(bulb,))
    assert got["status"] == "ok" and got["count"] == base["count"] == 2
    assert [f["blocking"] for f in base["findings"]] == [[True], [True]]
    assert [f["blocking"] for f in got["findings"]] == [[None], [None]]


def test_an_unreadable_level_outside_the_diff_stays_unreadable():
    """Where a comment sits never changes its level: unknown stays unknown."""
    got = _ev(
        head=H2,
        reviews=(_pathed(_rv(CODEX, H2, "an unbadged Codex comment"), 11, [111], ["other.py"]),),
    )
    assert got["findings"][0]["blocking"] == [None]
    assert got["findings"][0]["off_diff"] == [True]


def test_commit_rows_carry_their_tree_and_commit_time():
    tree = "a" * 40
    rows = [
        {"sha": H1, "parents": [], "tree": tree, "committed_at": "2026-07-01T10:00:00Z"},
        {"sha": H2, "parents": [H1], "tree": "not a tree", "committed_at": "yesterday"},
        H3,
    ]
    got = _ev(head=H3, commits=rows)
    assert got["status"] == "ok", got
    # A time with no offset cannot be placed, so it is not a time.
    naive = _ev(
        head=H1, commits=[{"sha": H1, "parents": [], "committed_at": "2026-07-01T10:00:00"}]
    )
    assert naive["status"] == "ok" and naive["commits"][0]["committed_at"] is None
    assert got["commits"] == [
        {
            "sha": H1,
            "parents": [],
            "tree": tree,
            "committed_at": "2026-07-01T10:00:00+00:00",
        },
        # Unreadable facts are None: they decide nothing here.
        {"sha": H2, "parents": [H1], "tree": None, "committed_at": None},
        {"sha": H3, "parents": None, "tree": None, "committed_at": None},
    ]


def test_the_new_inputs_never_change_any_existing_field():
    """As a property: the same evidence with and without comment paths, commit
    trees and commit times evaluates identically outside ``commits`` and the
    ``off_diff`` flags, and the ``blocking`` flags are the same too."""

    new = ("blocking", "off_diff")

    def strip(result):
        out = {k: v for k, v in result.items() if k not in ("commits", "rounds", "findings")}
        out["rounds"] = [
            dict(r, reviews=[{k: v for k, v in s.items() if k not in new} for s in r["reviews"]])
            for r in result["rounds"]
        ]
        out["findings"] = [{k: v for k, v in f.items() if k not in new} for f in result["findings"]]
        out["commits"] = [{"sha": c["sha"], "parents": c["parents"]} for c in result["commits"]]
        return out

    rng = random.Random(4133)
    off_diff = 0
    for _ in range(300):
        reviews, comments = _random_corpus(rng, [T1, T2, T3, T4])
        reviews = [
            _keyed(r, i, [i * 10 + j for j in range(len(r["top_level"]))])
            for i, r in enumerate(reviews, 1)
        ]
        pathed = [
            dict(
                r,
                top_level_paths=[
                    rng.choice(["src/x.py", "other.py", None]) for _ in r["top_level"]
                ],
            )
            for r in reviews
        ]
        head = rng.choice(COMMITS)
        plain_dag = _dag(*COMMITS)
        rich_dag = [
            dict(row, tree=f"{i:040x}", committed_at=rng.choice([T1, T2, None]))
            for i, row in enumerate(plain_dag, 1)
        ]
        base = _ev(head=head, reviews=reviews, comments=comments, commits=plain_dag)
        got = _ev(head=head, reviews=pathed, comments=comments, commits=rich_dag)
        assert got["status"] == base["status"]
        if base["status"] != "ok":
            continue
        assert strip(got) == strip(base)
        # The level never depends on the new inputs.
        assert [f["blocking"] for f in got["findings"]] == [f["blocking"] for f in base["findings"]]
        off_diff += any(True in f["off_diff"] for f in got["findings"])
    assert off_diff  # the corpus does place some findings off the diff


def test_a_path_belongs_to_its_own_comment_not_its_position_among_findings():
    """An informational comment before a finding has a path too; the flag reads
    the path of the comment it was computed from."""
    got = _ev(
        head=H2,
        reviews=(_pathed(_rv(CODEX, H2, P3, P1), 11, [111, 112], ["other.py", "src/x.py"]),),
    )
    assert got["findings"][0]["keys"] == ["c112"]
    assert got["findings"][0]["off_diff"] == [False]
    swapped = _ev(
        head=H2,
        reviews=(_pathed(_rv(CODEX, H2, P3, P1), 11, [111, 112], ["src/x.py", "other.py"]),),
    )
    assert swapped["findings"][0]["off_diff"] == [True]
