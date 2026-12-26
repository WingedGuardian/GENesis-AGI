"""An outside contributor's fork PR needs no scheduled leaks review.

WHY. The leaks review stops the OWNER's private data (install addresses, home
paths, personal context) reaching the public repo. An outsider's own text cannot
hold it, so asking for the review on their PR costs a scan and protects nothing
(owner ruling, 2026-10-05). CI's mechanical leak-detector still runs on every PR.

WHAT KEEPS IT NARROW. The exemption holds only while the PR is WHOLLY theirs:
opened by a human non-maintainer, from a fork, at this head, every commit authored
by them (committer them or web-flow), and no edit of ours to the title or body.
The moment one of our sessions touches the PR -- a fix commit (whose identity is
linked to no account), a body or title edit -- the review is required again. And
an exemption never overrules a leaks review that ran and objected.

Every row below fails one condition and must BLOCK; the happy-path row and the
controls prove the passes are earned. Network-free via the _TEST_GH_* seams.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import time
from pathlib import Path

import pytest

_WORKTREE = Path(__file__).resolve().parent.parent.parent
_HOOKS_DIR = _WORKTREE / "scripts" / "hooks"
_spec = importlib.util.spec_from_file_location("git_push_guard", _HOOKS_DIR / "git_push_guard.py")
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)

HEAD = "0cd13afeb51025af5dc7bd24df1ffa57cd2babab"
EARLIER = "1111111111111111111111111111111111111111"
#: Heads a force-push replaced (``HeadRefForcePushedEvent.beforeCommit``).
BEFORE = "2222222222222222222222222222222222222222"
BEFORE2 = "3333333333333333333333333333333333333333"
WHO = "outsider"


def _facts(**over):
    facts = {
        "headRefOid": HEAD,
        "baseRefName": "main",
        "isCrossRepository": True,
        "authorAssociation": "CONTRIBUTOR",
        "author": {"__typename": "User", "login": WHO},
        "userContentEdits": {"totalCount": 0, "nodes": []},
        "timelineItems": {"filteredCount": 0, "nodes": []},
        "forcePushes": {"filteredCount": 0, "nodes": []},
        "headMoves": {"filteredCount": 0},
        "reopens": {"filteredCount": 0},
    }
    facts.update(over)
    return json.dumps(facts)


def _push(oid=BEFORE, actor=WHO):
    """One force-push event: who pushed, and the head it replaced."""
    return {
        "actor": {"login": actor} if actor else None,
        "beforeCommit": {"oid": oid} if oid else None,
    }


def _pushes(*events):
    return {"filteredCount": len(events), "nodes": list(events)}


def _replaced(*rows, total=None, message="fix the thing"):
    """One replaced head's commits ahead of the base: rows are (sha, author, committer)."""
    commits = [{"sha": sha, "author": a, "committer": c, "message": message} for sha, a, c in rows]
    return {"total_commits": len(commits) if total is None else total, "commits": commits}


def _theirs(sha="a" * 40):
    return _replaced((sha, WHO, WHO))


def _edits(*editors):
    """A userContentEdits connection; each editor is (typename, login), or None."""
    nodes = [
        {"editor": None if e is None else {"__typename": e[0], "login": e[1]}} for e in editors
    ]
    return {"totalCount": len(nodes), "nodes": nodes}


def _commits(*rows, message="fix the thing"):
    rows = rows or ((HEAD, WHO, WHO),)
    return "\n".join(
        json.dumps({"sha": sha, "parents": 1, "author": a, "committer": c, "message": message})
        for sha, a, c in rows
    )


def _rollup(conclusion="SUCCESS", name="leak-detector", head=HEAD):
    return json.dumps(
        {
            "headRefOid": head,
            "statusCheckRollup": [{"name": name, "workflowName": "CI", "conclusion": conclusion}],
        }
    )


def _marker(kind="leaks", head=HEAD, body="scheduled review done. VERDICT: PASS"):
    return json.dumps(
        {
            "login": "owner",
            "author_association": "OWNER",
            "body": f"{body}\n<!-- genesis-scheduled-review: head={head} kind={kind} -->",
        }
    )


@pytest.fixture(autouse=True)
def _base(monkeypatch):
    monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", "acme/pub")
    monkeypatch.setenv("_TEST_REQUIRED_SCHEDULED_REVIEWS", "leaks")
    monkeypatch.setenv("_TEST_GH_SCHEDULED_COMMENTS", "")
    monkeypatch.setenv("_TEST_GH_ROLLUP_WITH_HEAD", _rollup())
    monkeypatch.setenv("_TEST_GH_OUTSIDE_PR", _facts())
    monkeypatch.setenv("_TEST_GH_PR_COMMITS", _commits())
    # A readable file list touching no CI-defining path: the exemption needs one
    # (see _fork_ci_edit).
    monkeypatch.setenv(
        "_TEST_GH_PR_FILES", json.dumps({"filename": "src/x.py", "previous_filename": None})
    )


def _gate(exempt_out=None):
    return _mod._check_scheduled_claude_reviewed_head(
        "7", head_sha=HEAD, repo="acme/pub", exempt_out=exempt_out
    )


class TestExempt:
    def test_wholly_outside_fork_pr_needs_no_leaks_review(self, capsys):
        exempt: list = []
        assert _gate(exempt_out=exempt) is None
        assert exempt == [("leaks", WHO)]
        assert "outside contribution by outsider" in capsys.readouterr().err

    def test_web_flow_committer_is_theirs(self, monkeypatch):
        """GitHub commits the contributor's web edits (and Update branch) as web-flow."""
        monkeypatch.setenv(
            "_TEST_GH_PR_COMMITS", _commits((EARLIER, WHO, "web-flow"), (HEAD, WHO, WHO))
        )
        assert _gate() is None

    def test_logins_compare_case_insensitively(self, monkeypatch):
        """GitHub logins are case-insensitive; the PR and commit spellings may differ."""
        monkeypatch.setenv(
            "_TEST_GH_OUTSIDE_PR", _facts(author={"__typename": "User", "login": "OutSider"})
        )
        monkeypatch.setenv("_TEST_GH_PR_COMMITS", _commits((HEAD, "outsider", "OUTSIDER")))
        assert _gate() is None

    def test_their_own_title_rename_and_body_edit_keep_it(self, monkeypatch):
        monkeypatch.setenv(
            "_TEST_GH_OUTSIDE_PR",
            _facts(
                userContentEdits=_edits(("User", WHO)),
                timelineItems={"filteredCount": 1, "nodes": [{"actor": {"login": WHO}}]},
            ),
        )
        assert _gate() is None

    @pytest.mark.parametrize("assoc", ["NONE", "FIRST_TIME_CONTRIBUTOR", "contributor"])
    def test_any_non_maintainer_association_qualifies(self, monkeypatch, assoc):
        monkeypatch.setenv("_TEST_GH_OUTSIDE_PR", _facts(authorAssociation=assoc))
        assert _gate() is None

    def test_review_bot_body_edits_keep_it(self, monkeypatch):
        """Review apps write summaries and badges into the body (MEASURED on an
        outside PR: CodeRabbit and Devin edits beside the author's)."""
        monkeypatch.setenv(
            "_TEST_GH_OUTSIDE_PR",
            _facts(
                userContentEdits=_edits(
                    ("Bot", "coderabbitai"), ("Bot", "devin-ai-integration"), ("User", WHO)
                )
            ),
        )
        assert _gate() is None


class TestNotExempt:
    """Each row breaks exactly one condition; each must still BLOCK on leaks."""

    @pytest.mark.parametrize(
        "over",
        [
            pytest.param({"isCrossRepository": False}, id="same-repo-branch"),
            pytest.param({"authorAssociation": "COLLABORATOR"}, id="collaborator"),
            pytest.param({"authorAssociation": "MEMBER"}, id="member"),
            pytest.param({"authorAssociation": "OWNER"}, id="owner"),
            pytest.param({"authorAssociation": ""}, id="association-blank"),
            pytest.param({"author": {"__typename": "Bot", "login": WHO}}, id="bot-author"),
            pytest.param({"author": None}, id="author-deleted"),
            pytest.param({"headRefOid": EARLIER}, id="head-moved"),
            pytest.param(
                {"userContentEdits": _edits(("User", "maintainer"))}, id="body-edited-by-us"
            ),
            pytest.param(
                {"userContentEdits": _edits(("Bot", "coderabbitai"), ("User", "maintainer"))},
                id="our-edit-hidden-behind-a-later-bot-edit",
            ),
            pytest.param({"userContentEdits": _edits(None)}, id="editor-deleted"),
            pytest.param(
                {"userContentEdits": {"totalCount": 101, "nodes": []}}, id="edits-truncated"
            ),
            pytest.param({"userContentEdits": None}, id="edits-unreadable"),
            pytest.param(
                {
                    "timelineItems": {
                        "filteredCount": 1,
                        "nodes": [{"actor": {"login": "maintainer"}}],
                    }
                },
                id="title-renamed-by-us",
            ),
            pytest.param(
                {"timelineItems": {"filteredCount": 101, "nodes": []}}, id="renames-truncated"
            ),
            pytest.param({"timelineItems": None}, id="renames-unreadable"),
            pytest.param(
                {"userContentEdits": _edits(("Bot", "some-other-app"))}, id="unknown-app-edit"
            ),
            pytest.param(
                {"userContentEdits": _edits(("User", "coderabbitai"))},
                id="user-account-named-like-a-review-app",
            ),
            pytest.param(
                {"timelineItems": {"filteredCount": 1, "nodes": [{"actor": None}]}},
                id="title-renamed-by-deleted-account",
            ),
            pytest.param(
                {
                    "timelineItems": {
                        "filteredCount": 1,
                        "nodes": [{"actor": {"login": "coderabbitai"}}],
                    }
                },
                id="title-renamed-by-a-bot",
            ),
            pytest.param({"author": {"__typename": "Mannequin", "login": WHO}}, id="mannequin"),
            # A rewrite can fold a commit of ours into one the contributor authored
            # and committed, invisible in the current commit list (Codex P1). The
            # replaced heads are checked in TestForcePushedBranch; these rows are
            # the reads that cannot be trusted at all.
            pytest.param(
                {"forcePushes": {"filteredCount": 1, "nodes": []}},
                id="force-push-count-mismatch",
            ),
            pytest.param({"forcePushes": {"filteredCount": 0}}, id="force-push-nodes-missing"),
            pytest.param({"forcePushes": None}, id="force-push-history-unreadable"),
            pytest.param({"headMoves": {"filteredCount": 1}}, id="head-branch-deleted-or-restored"),
            pytest.param({"headMoves": None}, id="head-move-history-unreadable"),
            # A count that is a boolean equals 0 or 1 in Python; it is not a count.
            pytest.param({"headMoves": {"filteredCount": False}}, id="head-move-count-a-boolean"),
            pytest.param(
                {"forcePushes": {"filteredCount": False, "nodes": []}},
                id="force-push-count-a-boolean",
            ),
            # Closed and reopened: what the branch held meanwhile is unrecorded.
            pytest.param({"reopens": {"filteredCount": 1}}, id="reopened"),
            pytest.param({"reopens": None}, id="reopen-history-unreadable"),
            pytest.param({"reopens": {}}, id="reopen-count-missing"),
            pytest.param({"reopens": {"filteredCount": False}}, id="reopen-count-a-boolean"),
        ],
    )
    def test_pr_fact_breaks_the_exemption(self, monkeypatch, over):
        monkeypatch.setenv("_TEST_GH_OUTSIDE_PR", _facts(**over))
        msg = _gate()
        assert msg and "leaks" in msg

    @pytest.mark.parametrize(
        "rows",
        [
            pytest.param(((EARLIER, None, None), (HEAD, WHO, WHO)), id="unlinked-commit-ours"),
            pytest.param(((HEAD, "maintainer", "maintainer"),), id="commit-by-maintainer"),
            pytest.param(((HEAD, WHO, "maintainer"),), id="rebased-by-us"),
            pytest.param(((HEAD, "maintainer", WHO),), id="our-commit-they-applied"),
            pytest.param(((HEAD, None, WHO),), id="unlinked-author-they-applied"),
            pytest.param(((EARLIER, WHO, WHO),), id="head-not-among-commits"),
        ],
    )
    def test_commit_breaks_the_exemption(self, monkeypatch, rows):
        monkeypatch.setenv("_TEST_GH_PR_COMMITS", _commits(*rows))
        msg = _gate()
        assert msg and "leaks" in msg

    @pytest.mark.parametrize(
        "message",
        [
            pytest.param(
                "fix\n\nCo-authored-by: maintainer <m@example.com>", id="co-author-trailer"
            ),
            pytest.param(
                "fix\n\nco-authored-by: maintainer <m@example.com>", id="co-author-lowercase"
            ),
            pytest.param(None, id="message-unread"),
        ],
    )
    def test_commit_message_breaks_the_exemption(self, monkeypatch, message):
        """A committed review suggestion arrives as the contributor's commit with
        web-flow as committer; only its Co-authored-by trailer names our text."""
        monkeypatch.setenv(
            "_TEST_GH_PR_COMMITS", _commits((HEAD, WHO, "web-flow"), message=message)
        )
        assert "leaks" in (_gate() or "")

    @pytest.mark.parametrize(
        "rollup",
        [
            pytest.param(_rollup("FAILURE"), id="leak-detector-failed"),
            pytest.param(_rollup(None), id="leak-detector-running"),
            pytest.param(_rollup(name="lint"), id="leak-detector-absent"),
            pytest.param(_rollup(head=EARLIER), id="rollup-for-another-head"),
            pytest.param("", id="rollup-unreadable"),
        ],
    )
    def test_leak_detector_not_green_breaks_the_exemption(self, monkeypatch, rollup):
        monkeypatch.setenv("_TEST_GH_ROLLUP_WITH_HEAD", rollup)
        assert "leaks" in (_gate() or "")

    def test_failed_pr_read_blocks(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_OUTSIDE_PR", "__error__")
        assert "leaks" in (_gate() or "")

    def test_failed_commit_read_blocks(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_PR_COMMITS", "__error__")
        assert "leaks" in (_gate() or "")

    def test_saturated_commit_read_blocks(self, monkeypatch):
        rows = [(f"{i:040x}", WHO, WHO) for i in range(_mod._PR_COMMITS_CAP - 1)]
        monkeypatch.setenv("_TEST_GH_PR_COMMITS", _commits(*rows, (HEAD, WHO, WHO)))
        assert "leaks" in (_gate() or "")


class TestNeverOverrulesAFinding:
    """A leaks review that RAN and objected is never waved through as 'not required'."""

    def test_refused_marker_at_head_blocks(self, monkeypatch):
        monkeypatch.setenv(
            "_TEST_GH_SCHEDULED_COMMENTS", _marker(body="### ERROR\n[P1] leaked an address")
        )
        assert "leaks" in (_gate() or "")

    def test_refused_marker_at_an_earlier_head_blocks(self, monkeypatch):
        monkeypatch.setenv(
            "_TEST_GH_SCHEDULED_COMMENTS",
            _marker(head=EARLIER, body="### ERROR\n[P1] leaked an address"),
        )
        assert "leaks" in (_gate() or "")

    def test_blocking_residue_blocks(self, monkeypatch):
        """A [P1] body under a short sha is uncreditable residue; it still denies."""
        monkeypatch.setenv(
            "_TEST_GH_SCHEDULED_COMMENTS",
            _marker(head=HEAD[:12], body="### ERROR\n[P1] leaked an address"),
        )
        assert "leaks" in (_gate() or "")


class TestScope:
    def test_other_configured_kinds_stay_required(self, monkeypatch):
        """Only leaks is exempt: an install's code-review requirement still binds,
        and the inventory says leaks is not the outstanding kind."""
        monkeypatch.setenv("_TEST_REQUIRED_SCHEDULED_REVIEWS", "code-review,leaks")
        msg = _gate()
        assert msg and "missing at head" in msg
        first = msg.splitlines()[0]
        assert "code-review" in first.split("(required")[0]
        assert "leaks" not in first.split("(required")[0]
        assert "leaks is not required: an outside contribution by outsider" in msg

    def test_pr_with_its_marker_reads_nothing(self, monkeypatch):
        """CONTROL: a present marker passes without consulting the exemption at all."""
        monkeypatch.setenv("_TEST_GH_SCHEDULED_COMMENTS", _marker())

        def no_read(*args, **kwargs):
            raise AssertionError("the exemption was consulted on a PR that has its marker")

        monkeypatch.setattr(_mod, "_outside_contribution", no_read)
        exempt: list = []
        assert _gate(exempt_out=exempt) is None
        assert exempt == []

    def test_off_public_repo_is_untouched(self):
        assert (
            _mod._check_scheduled_claude_reviewed_head("7", head_sha=HEAD, repo="acme/other")
            is None
        )


class TestBlockMessageSaysWhy:
    """A fork PR the exemption could not clear says which condition failed, so a
    session can tell a failed read from a real disqualification."""

    def test_disqualified_fork_pr_names_the_reason(self, monkeypatch):
        monkeypatch.setenv(
            "_TEST_GH_OUTSIDE_PR", _facts(userContentEdits=_edits(("User", "maintainer")))
        )
        msg = _gate() or ""
        assert "exemption for an outside contribution not applied" in msg
        assert "edited by maintainer" in msg

    def test_unreadable_facts_say_so(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_OUTSIDE_PR", "__error__")
        assert "could not be read" in (_gate() or "")

    def test_maintainer_pr_message_is_unchanged(self, monkeypatch):
        """CONTROL: a same-repo PR's block message gains no exemption line."""
        monkeypatch.setenv("_TEST_GH_OUTSIDE_PR", _facts(isCrossRepository=False))
        msg = _gate() or ""
        assert "leaks" in msg and "exemption" not in msg and "outside contribution" not in msg


class TestForcePushedBranch:
    """A force-pushed branch keeps the exemption when no commit that another account
    COMMITTED sat on any head this pull request's recorded force-pushes replaced.

    A commit we put on a contributor's branch carries our committer (or web-flow
    with our author), and it can leave the branch tip only through a force-push,
    whose replaced head still holds it. So every replaced head is read, and its
    commits ahead of the base must all be committed by the contributor.
    """

    def _arm(self, monkeypatch, heads, *events):
        monkeypatch.setenv("_TEST_GH_OUTSIDE_PR", _facts(forcePushes=_pushes(*events)))
        monkeypatch.setenv("_TEST_GH_REPLACED_HEADS", json.dumps(heads))

    def test_a_force_pushed_branch_of_their_own_commits_is_exempt(self, monkeypatch, capsys):
        self._arm(monkeypatch, {BEFORE: _theirs()}, _push())
        exempt: list = []
        assert _gate(exempt_out=exempt) is None
        assert exempt == [("leaks", WHO)]
        assert "never force-pushed" not in capsys.readouterr().err

    def test_every_replaced_head_is_read(self, monkeypatch):
        """Two force-pushes: the second replaced head holding our commit decides."""
        ours = _replaced(("b" * 40, "maintainer", "maintainer"))
        self._arm(monkeypatch, {BEFORE: _theirs(), BEFORE2: ours}, _push(), _push(BEFORE2))
        assert "committed by another account" in (_gate() or "")

    def test_the_first_replaced_head_is_read_as_well_as_the_last(self, monkeypatch):
        """The mirror: our commit sits on the FIRST replaced head, theirs on the last."""
        ours = _replaced(("b" * 40, "maintainer", "maintainer"))
        self._arm(monkeypatch, {BEFORE: ours, BEFORE2: _theirs()}, _push(), _push(BEFORE2))
        assert "committed by another account" in (_gate() or "")

    def _count_reads(self, monkeypatch) -> list[str]:
        """Record each replaced head the gate reads, through the real reader."""
        read: list[str] = []
        real = _mod._replaced_head_commits

        def counting(oid, base, repo):
            read.append(oid)
            return real(oid, base, repo)

        monkeypatch.setattr(_mod, "_replaced_head_commits", counting)
        return read

    def test_a_copied_commit_they_committed_keeps_the_exemption(self, monkeypatch):
        """Owner's choice, 2026-12-23: the rule for a REPLACED head is who committed.
        A commit authored by someone else that the contributor committed (a copy of
        a main commit carried by their own rebase) is not one we put there."""
        self._arm(monkeypatch, {BEFORE: _replaced(("b" * 40, "maintainer", WHO))}, _push())
        assert _gate() is None

    def test_their_own_web_commit_keeps_the_exemption(self, monkeypatch):
        self._arm(monkeypatch, {BEFORE: _replaced(("b" * 40, WHO, "web-flow"))}, _push())
        assert _gate() is None

    def test_a_replaced_head_already_in_the_base_is_fine(self, monkeypatch):
        self._arm(monkeypatch, {BEFORE: _replaced()}, _push())
        assert _gate() is None

    def test_the_same_replaced_head_twice_is_read_once(self, monkeypatch):
        self._arm(monkeypatch, {BEFORE: _theirs()}, _push(), _push())
        read = self._count_reads(monkeypatch)
        assert _gate() is None
        assert read == [BEFORE]

    def test_two_replaced_heads_are_two_reads(self, monkeypatch):
        """CONTROL for the count above: distinct heads are each read, in order."""
        self._arm(monkeypatch, {BEFORE: _theirs(), BEFORE2: _theirs()}, _push(), _push(BEFORE2))
        read = self._count_reads(monkeypatch)
        assert _gate() is None
        assert read == [BEFORE, BEFORE2]

    def test_as_many_force_pushes_as_the_cap_are_read(self, monkeypatch):
        oids = [f"{n:040x}" for n in range(1, _mod._OUTSIDE_FORCE_PUSH_MAX + 1)]
        self._arm(monkeypatch, {o: _theirs() for o in oids}, *[_push(o) for o in oids])
        assert _gate() is None

    @pytest.mark.parametrize(
        ("head", "reason"),
        [
            pytest.param(
                _replaced(("b" * 40, "maintainer", "maintainer")),
                "committed by another account",
                id="our-commit",
            ),
            pytest.param(
                _replaced(("b" * 40, "maintainer", "web-flow")),
                "committed by another account",
                id="our-web-commit-or-update-branch",
            ),
            pytest.param(
                _replaced(("b" * 40, WHO, None)),
                "committed by another account",
                id="unlinked-committer",
            ),
            pytest.param(
                _replaced(("b" * 40, None, "web-flow")),
                "committed by another account",
                id="web-flow-with-unlinked-author",
            ),
            pytest.param(
                _replaced(
                    ("b" * 40, WHO, "web-flow"),
                    message="fix\n\nCo-authored-by: maintainer <m@example.com>",
                ),
                "names a co-author",
                id="co-author-trailer",
            ),
            pytest.param(
                _replaced(("b" * 40, WHO, WHO), message=None),
                "names a co-author",
                id="message-unread",
            ),
            pytest.param(
                _replaced(("b" * 40, WHO, WHO), total=3),
                "could not be read in full",
                id="compare-incomplete",
            ),
            pytest.param("__error__", "could not be read", id="compare-unreadable"),
            pytest.param({"commits": []}, "could not be read", id="compare-no-total"),
            pytest.param(
                {"total_commits": True, "commits": _theirs()["commits"]},
                "could not be read",
                id="compare-total-is-a-boolean",
            ),
            pytest.param(
                {"total_commits": 1, "commits": [{"author": WHO, "committer": WHO}]},
                "could not be read",
                id="compare-row-without-sha",
            ),
        ],
    )
    def test_a_replaced_head_breaks_the_exemption(self, monkeypatch, head, reason):
        self._arm(monkeypatch, {BEFORE: head}, _push())
        msg = _gate() or ""
        assert "exemption for an outside contribution not applied" in msg
        assert reason in msg

    def test_a_replaced_head_the_seam_does_not_hold_is_unreadable(self, monkeypatch):
        self._arm(monkeypatch, {}, _push())
        assert "could not be read" in (_gate() or "")

    @pytest.mark.parametrize(
        ("event", "reason"),
        [
            pytest.param(_push(actor="maintainer"), "by another account", id="pushed-by-us"),
            pytest.param(_push(actor=None), "by another account", id="pusher-unknown"),
            pytest.param(_push(oid=None), "no longer recorded", id="replaced-head-gone"),
            pytest.param(_push(oid="2222222"), "no longer recorded", id="replaced-head-short"),
            pytest.param("not-an-event", "by another account", id="malformed-event"),
        ],
    )
    def test_a_force_push_event_breaks_the_exemption(self, monkeypatch, event, reason):
        self._arm(monkeypatch, {BEFORE: _theirs()}, event)
        msg = _gate() or ""
        assert "exemption for an outside contribution not applied" in msg
        assert reason in msg

    def test_a_reopened_pull_request_is_not_exempt_and_reads_nothing(self, monkeypatch):
        """While a pull request is closed its branch can take a commit of ours and
        have it folded away, with no event this check can rely on. So a reopened
        one keeps the leaks review, whatever its recorded force-pushes look like,
        and no replaced head is read for it."""
        monkeypatch.setenv(
            "_TEST_GH_OUTSIDE_PR",
            _facts(forcePushes=_pushes(_push()), reopens={"filteredCount": 1}),
        )
        monkeypatch.setenv("_TEST_GH_REPLACED_HEADS", json.dumps({BEFORE: _theirs()}))
        read = self._count_reads(monkeypatch)
        msg = _gate() or ""
        assert "exemption for an outside contribution not applied" in msg
        assert "closed and reopened" in msg
        assert read == []

    def test_more_force_pushes_than_the_cap_are_not_read(self, monkeypatch):
        oids = [f"{n:040x}" for n in range(1, _mod._OUTSIDE_FORCE_PUSH_MAX + 2)]
        self._arm(monkeypatch, {o: _theirs() for o in oids}, *[_push(o) for o in oids])
        msg = _gate() or ""
        assert f"force-pushed {len(oids)} times" in msg

    @pytest.mark.parametrize("base", [None, "", "main branch", "a..b", "-x", "refs/heads/$(x)"])
    def test_an_unusable_base_name_breaks_the_exemption(self, monkeypatch, base):
        monkeypatch.setenv(
            "_TEST_GH_OUTSIDE_PR", _facts(forcePushes=_pushes(_push()), baseRefName=base)
        )
        monkeypatch.setenv("_TEST_GH_REPLACED_HEADS", json.dumps({BEFORE: _theirs()}))
        assert "base branch" in (_gate() or "")

    def test_a_branch_never_force_pushed_reads_no_replaced_head(self, monkeypatch):
        """CONTROL: with no force-push the new read is never made."""
        monkeypatch.setenv("_TEST_GH_REPLACED_HEADS", "__error__")
        read = self._count_reads(monkeypatch)
        assert _gate() is None
        assert read == []

    def test_a_branch_never_force_pushed_needs_no_base_name(self, monkeypatch):
        """The base name is only used to read a replaced head; with none to read,
        an unusable one is not a reason to refuse."""
        monkeypatch.setenv("_TEST_GH_OUTSIDE_PR", _facts(baseRefName=None))
        assert _gate() is None


class TestReplacedHeadNetworkRead:
    """The reader's real path, which the seam above steps around: the command it
    runs, and what each way of failing does. Every failure is "unreadable"."""

    REPO = "acme/widgets"

    def _run(self, monkeypatch, fake):
        monkeypatch.delenv("_TEST_GH_REPLACED_HEADS", raising=False)
        monkeypatch.setattr(_mod.subprocess, "run", fake)
        return _mod._replaced_head_commits(BEFORE, "main", self.REPO)

    def test_it_reads_the_compare_of_the_base_and_the_replaced_head(self, monkeypatch):
        calls: list = []

        def fake(args, *, capture_output, text, timeout):
            calls.append((args, capture_output, text, timeout))
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(_theirs()), stderr="")

        rows, why = self._run(monkeypatch, fake)
        assert why == ""
        assert rows == [
            {"sha": "a" * 40, "author": WHO, "committer": WHO, "message": "fix the thing"}
        ]
        ((args, capture_output, text, timeout),) = calls
        assert args[:3] == ["gh", "api", f"repos/{self.REPO}/compare/main...{BEFORE}"]
        assert args[3] == "--jq" and len(args) == 5
        # Each field the checks read comes from the place GitHub puts it: the
        # account logins, not the names inside the git commit object.
        for field in (
            "total_commits: .total_commits",
            "sha: .sha",
            "author: .author.login",
            "committer: .committer.login",
            "message: .commit.message",
        ):
            assert field in args[4], field
        assert capture_output is True and text is True and 0 < timeout <= 6

    @pytest.mark.parametrize(
        "outcome",
        [
            subprocess.CompletedProcess([], 1, stdout="", stderr="HTTP 404"),
            # A failed call is unreadable even when it printed a well-formed answer.
            subprocess.CompletedProcess([], 1, stdout=json.dumps(_theirs()), stderr=""),
            subprocess.CompletedProcess([], 0, stdout="not json", stderr=""),
            subprocess.TimeoutExpired(cmd="gh", timeout=6),
            OSError("gh is not installed"),
        ],
        ids=[
            "non-zero-exit",
            "non-zero-exit-with-a-full-answer",
            "unparseable-output",
            "timeout",
            "gh-missing",
        ],
    )
    def test_a_failed_read_is_unreadable(self, monkeypatch, outcome):
        def fake(args, *, capture_output, text, timeout):
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        rows, why = self._run(monkeypatch, fake)
        assert rows is None
        assert "could not be read" in why

    def test_a_spent_deadline_is_unreadable_and_starts_no_process(self, monkeypatch):
        """The real clamp, with the merge deadline already past: it raises its own
        error type before the call, and the reader turns that into "unreadable"."""
        started: list = []

        def fake(args, *, capture_output, text, timeout):
            started.append(args)
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(_theirs()), stderr="")

        monkeypatch.setattr(_mod, "_merge_deadline", time.monotonic() - 1)
        rows, why = self._run(monkeypatch, fake)
        assert rows is None
        assert "could not be read" in why
        assert started == []
