"""Tests for the Codex review-freshness merge gate in git_push_guard.

The finding scanners (_check_pr_review_findings / _check_inline_review_findings)
catch UNRESOLVED findings but not a merge whose head was never reviewed, or was
reviewed at an EARLIER commit (Codex reviewed A, code B pushed after). This gate
requires Codex's latest review ``commit_id`` (the full 40-char oid GitHub records
the review against) to EXACTLY equal the PR's current ``headRefOid``.

Network-free via the _TEST_GH_* env-injection seams (mirrors _pr_ci_status'
_TEST_GH_CI_ROLLUP).
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _hermetic_pr_files(monkeypatch):
    """Hermetic default for the hook-surface override gate's changed-files read:
    without this, force-path tests hit a LIVE `gh api pulls/N/files` call —
    green locally (gh authenticated; PR "1" of the cwd repo answers) and red in
    CI (call fails -> fail-closed block). Tests override per-case."""
    monkeypatch.setenv(
        "_TEST_GH_PR_FILES", '{"filename": "src/benign.py", "previous_filename": null}'
    )

_WORKTREE = Path(__file__).resolve().parent.parent.parent
_HOOKS_DIR = _WORKTREE / "scripts" / "hooks"
_spec = importlib.util.spec_from_file_location("git_push_guard", _HOOKS_DIR / "git_push_guard.py")
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)

HEAD = "0cd13afeb51025af5dc7bd24df1ffa57cd2babab"
STALE = "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"


def _lookup(monkeypatch, mapping):
    monkeypatch.setenv("_TEST_GH_COMMIT_AT_PREFIX", json.dumps(mapping))


def _resolving(*shas):
    return {sha[:n]: sha for sha in shas for n in (7, 10)}


@pytest.fixture(autouse=True)
def _hermetic_codex_comments(monkeypatch):
    """Default: NO Codex issue-comments, so the clean-comment freshness fallback in
    ``_check_codex_reviewed_head`` is network-free unless a test opts in. Tests override
    with their own ``monkeypatch.setenv("_TEST_GH_CODEX_COMMENTS", …)`` (later wins).
    (The required-CI-workflow seam pin these green rollup fixtures rely on is the
    shared autouse fixture in tests/test_hooks/conftest.py.)"""
    monkeypatch.setenv("_TEST_GH_CODEX_COMMENTS", "")


def _reviews_jsonl(*commit_ids, login="chatgpt-codex-connector[bot]"):
    """One JSON object per line, in the shape of the reviews seam. These records
    carry no ``body`` key, so they are never read as thread-reply wrappers; the
    production read always projects ``body`` (#5069), and wrapper cases add it."""
    return "\n".join(json.dumps({"login": login, "commit_id": cid}) for cid in commit_ids)


EARLIER = "e" * 40  # a commit between STALE and HEAD, Codex's clean verdict's
BEFORE_VERDICT = "2026-09-29T00:00:00Z"  # before SPOKE, the clean verdict's time


def _seed_clean_earlier(monkeypatch, *, verdict=EARLIER, head=HEAD):
    """#5028b-2: Codex reviewed STALE (a review object, submitted before the
    verdict), then its summary said `completed`, no findings, on ``verdict``, an
    earlier commit of the PR than ``head``. Under `# stale-review-override` that
    verdict stands in for a current review. Returns the reviews seam value."""
    monkeypatch.setenv("_TEST_GH_CODEX_SIGNAL", _signal(_state_node(verdict)))
    monkeypatch.setenv(
        "_TEST_GH_PR_COMMITS",
        "\n".join(json.dumps({"sha": s, "parents": 1}) for s in (STALE, verdict, head)),
    )
    return json.dumps(
        {"login": "chatgpt-codex-connector[bot]", "commit_id": STALE, "submitted_at": BEFORE_VERDICT}
    )


def _scheduled_marker(head=HEAD, *, login="owner", author_association="OWNER"):
    """_TEST_GH_SCHEDULED_COMMENTS shape — one OWNER-authored row carrying a marker for
    EVERY required kind (code-review + leaks) naming ``head``, so the scheduled gate is
    satisfied and these freshness/binding cases exercise their own target
    (author_association=OWNER satisfies the trust check regardless of derived repo owner)."""
    markers = "\n".join(
        f"<!-- genesis-scheduled-review: head={head} kind={k} -->" for k in ("code-review", "leaks")
    )
    body = "Scheduled review complete.\nVERDICT: PASS\n" + markers
    return json.dumps({"login": login, "author_association": author_association, "body": body})


class TestReviewedCommitParsing:
    def test_parses_commit_id(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", _reviews_jsonl(HEAD))
        assert _mod._latest_codex_reviewed_sha("1") == HEAD

    def test_latest_review_wins(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", _reviews_jsonl("a" * 40, "b" * 40))
        assert _mod._latest_codex_reviewed_sha("1") == "b" * 40

    def test_uppercase_normalized(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", _reviews_jsonl(HEAD.upper()))
        assert _mod._latest_codex_reviewed_sha("1") == HEAD  # lowercased

    def test_none_when_not_codex(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", _reviews_jsonl(HEAD, login="human"))
        assert _mod._latest_codex_reviewed_sha("1") is None

    def test_none_when_empty(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", "")
        assert _mod._latest_codex_reviewed_sha("1") is None


class TestFreshnessGate:
    def test_current_review_passes(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", _reviews_jsonl(HEAD))
        block, msg, _head = _mod._check_codex_reviewed_head("1")
        assert block is False and msg == ""

    def test_no_review_blocks(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", "")
        block, msg, _head = _mod._check_codex_reviewed_head("1")
        assert block is True and "no codex review" in msg.lower()

    def test_stale_review_blocks(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", _reviews_jsonl(STALE))
        block, msg, _head = _mod._check_codex_reviewed_head("1")
        assert block is True and "stale" in msg.lower()

    def test_prefix_no_longer_passes(self, monkeypatch):
        # A stale review whose oid merely shares a PREFIX with head must NOT pass
        # (the security fix: exact identity, not startswith).
        near = HEAD[:12] + "0" * 28  # same 12-char prefix, different full oid
        monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", _reviews_jsonl(near))
        block, _, _head = _mod._check_codex_reviewed_head("1")
        assert block is True

    def test_force_override_no_longer_bypasses_without_a_clean_verdict(self, monkeypatch):
        """#5028b-2: with no review and no clean Codex verdict, the override is refused."""
        monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", "")
        monkeypatch.setenv("_TEST_GH_CODEX_SIGNAL", _signal())
        block, msg, _head = _mod._check_codex_reviewed_head("1", force=True)
        assert block is True
        assert "'# stale-review-override' did not stand in: Codex has posted no verdict" in msg

    def test_head_unresolvable_fails_closed(self, monkeypatch):
        # Enforcement gate: an unreadable head is treated as unverifiable → BLOCK
        # (fail-closed, like _check_mergeable's UNKNOWN), not waved through.
        monkeypatch.setenv("_TEST_GH_HEAD_SHA", "")  # empty → None
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", _reviews_jsonl(HEAD))
        block, msg, _head = _mod._check_codex_reviewed_head("1")
        assert block is True and "head" in msg.lower()

    def test_pass_returns_verified_head(self, monkeypatch):
        # The caller binds the merge to this oid via --match-head-commit (TOCTOU).
        monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", _reviews_jsonl(HEAD))
        block, _, head = _mod._check_codex_reviewed_head("1")
        assert block is False and head == HEAD

    def test_force_returns_the_verified_head(self, monkeypatch):
        # #5028b-2: forced (# stale-review-override) on a NON-hook PR still runs the
        # freshness check; Codex current at the head passes and the head is returned
        # so the merge is bound to it. (The benign non-hook default from
        # _hermetic_pr_files makes the hook-surface evidence gate a no-op.)
        monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", _reviews_jsonl(HEAD))
        block, _, head = _mod._check_codex_reviewed_head("1", force=True)
        assert block is False and head == HEAD

    def test_force_hook_surface_fresh_review_still_demands_evidence(self, monkeypatch, tmp_path):
        # SECURITY LOCK — Codex #9 dispositioned FALSE-POSITIVE (2026-08-26). A fresh
        # at-head Codex review must NOT skip the hook-surface evidence gate: the same
        # # stale-review-override ALSO waives _check_base_is_default, and the evidence
        # identity binds the BASE tip — which a head-only review provably cannot vouch
        # for (a hook PR retargeted to a non-default base). So a hook-surface forced
        # merge WITH a current review but NO recorded evidence still BLOCKS. Regression
        # guard: a reverted "skip evidence when fresh" attempt opened a base-binding
        # bypass; on that buggy code this test would have returned block=False.
        monkeypatch.setenv("GENESIS_OVERRIDE_REVIEW_EVIDENCE_DIR", str(tmp_path))  # no evidence file
        monkeypatch.setenv(
            "_TEST_GH_PR_FILES",
            '{"filename": "scripts/hooks/git_push_guard.py", "previous_filename": null}',
        )
        monkeypatch.setenv("_TEST_GH_BASE_OID", STALE)  # hermetic base tip (no network)
        monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", _reviews_jsonl(HEAD))  # FRESH review at head
        block, _, head = _mod._check_codex_reviewed_head("1", force=True)
        assert block is True and head is None


class TestMergeMatchHead:
    def test_separate_value(self):
        argv = ["gh", "pr", "merge", "5", "--squash", "--admin", "--match-head-commit", HEAD]
        assert _mod._merge_match_head(argv) == HEAD

    def test_equals_form(self):
        argv = ["gh", "pr", "merge", "5", f"--match-head-commit={HEAD}"]
        assert _mod._merge_match_head(argv) == HEAD

    def test_absent(self):
        assert _mod._merge_match_head(["gh", "pr", "merge", "5", "--admin"]) is None

    def test_suggested_cmd_preserves_repo(self):
        # Dropping --repo retargets a copied merge to the cwd repo (Codex P1 r3).
        cmd = _mod._suggested_merge_cmd("5", HEAD, "octo/voice")
        assert "--repo octo/voice" in cmd
        assert cmd.endswith(f"--match-head-commit {HEAD}")
        assert "gh pr merge 5 " in cmd

    def test_suggested_cmd_no_repo_when_cwd(self):
        cmd = _mod._suggested_merge_cmd("5", HEAD, None)
        assert "--repo" not in cmd
        assert cmd == f"gh pr merge 5 --squash --admin --match-head-commit {HEAD}"

    def test_shadowed_as_body_value_is_ignored(self):
        # `--body --match-head-commit=<sha>` — gh takes the sha as BODY TEXT (no
        # binding); the scan must NOT read it as an active binding (Codex P1 r3).
        argv = [
            "gh",
            "pr",
            "merge",
            "5",
            "--body",
            f"--match-head-commit={HEAD}",
            "--squash",
            "--admin",
        ]
        assert _mod._merge_match_head(argv) is None

    def test_shadowed_as_short_flag_value_is_ignored(self):
        for vflag in ("-b", "-F", "-t", "-A", "--body-file", "--subject", "--author-email"):
            argv = ["gh", "pr", "merge", "5", vflag, f"--match-head-commit={HEAD}", "--admin"]
            assert _mod._merge_match_head(argv) is None, vflag

    def test_real_binding_after_a_body_value(self):
        # --body consumes 'msg'; the real --match-head-commit still parses.
        argv = ["gh", "pr", "merge", "5", "--body", "msg", "--match-head-commit", HEAD, "--admin"]
        assert _mod._merge_match_head(argv) == HEAD

    def test_double_dash_ends_options(self):
        argv = ["gh", "pr", "merge", "5", "--", f"--match-head-commit={HEAD}"]
        assert _mod._merge_match_head(argv) is None

    def test_glued_body_containing_flag_is_ignored(self):
        argv = ["gh", "pr", "merge", "5", f"--body=--match-head-commit={HEAD}", "--admin"]
        assert _mod._merge_match_head(argv) is None

    def test_short_cluster_swallows_next_token(self):
        # -db = -d(bool) + -b(value); gh's -b swallows the following
        # --match-head-commit as BODY text (merges UNBOUND) — must NOT be read as
        # a binding (audit round 4).
        for cluster in ("-db", "-dt", "-dA", "-sb", "-mb"):
            argv = [
                "gh",
                "pr",
                "merge",
                "5",
                "--repo",
                "o/r",
                cluster,
                f"--match-head-commit={HEAD}",
                "--admin",
            ]
            assert _mod._merge_match_head(argv) is None, cluster

    def test_bool_cluster_then_real_binding(self):
        # -ds = two booleans; the real --match-head-commit still binds.
        argv = ["gh", "pr", "merge", "5", "-ds", "--match-head-commit", HEAD]
        assert _mod._merge_match_head(argv) == HEAD

    def test_glued_short_body_is_ignored(self):
        argv = ["gh", "pr", "merge", "5", f"-b--match-head-commit={HEAD}", "--admin"]
        assert _mod._merge_match_head(argv) is None


class TestMergeShadowFlag:
    def test_detects_content_flags(self):
        for vflag in (
            "--body",
            "-b",
            "--body-file",
            "-F",
            "--subject",
            "-t",
            "--author-email",
            "-A",
        ):
            assert _mod._merge_has_shadow_flag(["gh", "pr", "merge", "5", vflag, "x"]), vflag
        assert _mod._merge_has_shadow_flag(["gh", "pr", "merge", "5", "--body=x"])

    def test_clean_merge_has_no_shadow(self):
        argv = [
            "gh",
            "pr",
            "merge",
            "5",
            "--repo",
            "o/r",
            "--squash",
            "--admin",
            "--match-head-commit",
            HEAD,
        ]
        assert _mod._merge_has_shadow_flag(argv) is False

    def test_detects_shadow_inside_cluster(self):
        for cluster in ("-db", "-dt", "-dA", "-sb", "-b"):
            assert _mod._merge_has_shadow_flag(["gh", "pr", "merge", "5", cluster, "x"]), cluster

    def test_repo_cluster_not_shadow(self):
        # -R / -dR are --repo (allowed); the value-short stops cluster scanning.
        assert _mod._merge_has_shadow_flag(["gh", "pr", "merge", "5", "-dR", "o/r"]) is False
        assert _mod._merge_has_shadow_flag(["gh", "pr", "merge", "5", "-R", "o/r"]) is False


class TestMergeMatchHeadRepeat:
    def test_repeated_flag_last_wins(self):
        # gh pflag semantics: the LAST repeated string-flag value is the one gh
        # enforces — the hook must validate that same value, else
        # `--match-head-commit <verified> --match-head-commit <other>` passes the
        # hook at <verified> while gh merges at <other> (Codex P1, round 2).
        argv = ["gh", "pr", "merge", "5", "--match-head-commit", HEAD, "--match-head-commit", STALE]
        assert _mod._merge_match_head(argv) == STALE
        argv = [
            "gh",
            "pr",
            "merge",
            "5",
            "--match-head-commit",
            STALE,
            f"--match-head-commit={HEAD}",
        ]
        assert _mod._merge_match_head(argv) == HEAD


class TestPrBaseRef:
    """_pr_base_ref reads the PR's baseRefName (seam _TEST_GH_BASE_REF)."""

    def test_reads_seam(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_BASE_REF", "main")
        assert _mod._pr_base_ref("1") == "main"

    def test_strips_whitespace(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_BASE_REF", "  release-1.2\n")
        assert _mod._pr_base_ref("1") == "release-1.2"

    def test_empty_is_none(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_BASE_REF", "")
        assert _mod._pr_base_ref("1") is None


class TestRepoDefaultBranch:
    """_repo_default_branch reads defaultBranchRef.name (seam _TEST_GH_DEFAULT_BRANCH)."""

    def test_reads_seam(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_DEFAULT_BRANCH", "main")
        assert _mod._repo_default_branch() == "main"

    def test_empty_is_none(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_DEFAULT_BRANCH", "")
        assert _mod._repo_default_branch() is None


class TestCheckBaseIsDefault:
    """Base-retarget guard: block unless base == default; fail-CLOSED on unreadable;
    force waives. Head-pinning can't catch a base change (the head never moves)."""

    def _set(self, monkeypatch, base, default):
        monkeypatch.setenv("_TEST_GH_BASE_REF", base)
        monkeypatch.setenv("_TEST_GH_DEFAULT_BRANCH", default)

    def test_base_equals_default_passes(self, monkeypatch):
        self._set(monkeypatch, "main", "main")
        block, msg = _mod._check_base_is_default("1")
        assert block is False and msg == ""

    def test_base_differs_blocks(self, monkeypatch):
        self._set(monkeypatch, "release-1.2", "main")
        block, msg = _mod._check_base_is_default("1")
        assert block is True and "not the default branch" in msg

    def test_base_unreadable_fails_closed(self, monkeypatch):
        self._set(monkeypatch, "", "main")
        block, msg = _mod._check_base_is_default("1")
        assert block is True and "could not confirm" in msg.lower()

    def test_default_unreadable_fails_closed(self, monkeypatch):
        self._set(monkeypatch, "main", "")
        block, _ = _mod._check_base_is_default("1")
        assert block is True

    def test_force_waives(self, monkeypatch):
        self._set(monkeypatch, "release-1.2", "main")  # would otherwise block
        block, _ = _mod._check_base_is_default("1", force=True)
        assert block is False


class TestDeriveRepoFromCwd:
    """_derive_repo_from_cwd resolves the OWNER/REPO gh targets in a dir
    (seam _TEST_GH_DERIVED_REPO), normalized; None when unresolvable."""

    def test_reads_seam(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_DERIVED_REPO", "owner/repo")
        assert _mod._derive_repo_from_cwd("/x") == "owner/repo"

    def test_normalizes_url_form(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_DERIVED_REPO", "github.com/owner/repo")
        assert _mod._derive_repo_from_cwd("/x") == "owner/repo"

    def test_empty_is_none(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_DERIVED_REPO", "")
        assert _mod._derive_repo_from_cwd("/x") is None

    def test_unnormalizable_is_none(self, monkeypatch):
        # A shell-variable / enterprise-host value can't be gated → None → caller
        # fails closed.
        monkeypatch.setenv("_TEST_GH_DERIVED_REPO", "$VAR")
        assert _mod._derive_repo_from_cwd("/x") is None


def _reviews_jsonl_state(*entries, login="chatgpt-codex-connector[bot]"):
    """One JSON object per line with an explicit state: entries are (commit_id, state)."""
    return "\n".join(
        json.dumps({"login": login, "commit_id": cid, "state": state}) for cid, state in entries
    )


def _compare_json(status="ahead", files=None):
    return json.dumps({"status": status, "files": files or []})


def _code_file(path="src/module_a.py", additions=80, deletions=0, has_patch=True, **kw):
    f = {
        "filename": path,
        "additions": additions,
        "deletions": deletions,
        "status": kw.get("status", "modified"),
        "has_patch": has_patch,
    }
    if "previous_filename" in kw:
        f["previous_filename"] = kw["previous_filename"]
    return f


class TestDismissedAndMalformedReviews:
    """DISMISSED must not vouch for a commit; malformed NDJSON must not crash."""

    def test_dismissed_latest_falls_back_to_earlier(self, monkeypatch):
        # Latest Codex review at HEAD is DISMISSED → the earlier (stale) one governs.
        monkeypatch.setenv(
            "_TEST_GH_CODEX_REVIEWS",
            _reviews_jsonl_state((STALE, "COMMENTED"), (HEAD, "DISMISSED")),
        )
        assert _mod._latest_codex_reviewed_sha("5") == STALE

    def test_all_dismissed_is_absent(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", _reviews_jsonl_state((HEAD, "DISMISSED")))
        assert _mod._latest_codex_reviewed_sha("5") is None

    def test_missing_state_counts_as_active(self, monkeypatch):
        # Backward-compat: pre-existing seam entries carry no state.
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", _reviews_jsonl(HEAD))
        assert _mod._latest_codex_reviewed_sha("5") == HEAD

    def test_non_dict_json_line_makes_the_read_unreadable(self, monkeypatch):
        # A valid-JSON non-object line (`null`) must not raise AttributeError, and
        # is not skipped either: a record the read cannot parse makes the whole
        # read unreadable (None), so a dropped review can never pass as absent.
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", "null\n" + _reviews_jsonl(HEAD))
        assert _mod._latest_codex_reviewed_sha("5") is None


class TestPostReviewDeltaClassify:
    """_classify_post_review_delta over the _TEST_GH_COMPARE seam."""

    def _lvl(self, monkeypatch, payload):
        monkeypatch.setenv("_TEST_GH_COMPARE", payload)
        return _mod._classify_post_review_delta(STALE, HEAD, None)

    def test_identical_is_inline(self, monkeypatch):
        assert self._lvl(monkeypatch, _compare_json("identical")) == "inline"

    def test_behind_fails_closed(self, monkeypatch):
        # Codex P1 #1373: `behind` (head is an ANCESTOR of the reviewed commit) does
        # NOT make head a content-subset — if the reviewed commit deleted code and the
        # PR reset to its parent, head carries code Codex never approved. Must NOT be
        # inline; it falls to the not-ahead/diverged branch → None → block.
        assert self._lvl(monkeypatch, _compare_json("behind")) is None
        assert self._lvl(monkeypatch, _compare_json("behind", [_code_file()])) is None

    def test_ahead_substantial(self, monkeypatch):
        assert self._lvl(monkeypatch, _compare_json("ahead", [_code_file()])) == "substantial"

    def test_ahead_trivial_is_inline(self, monkeypatch):
        assert self._lvl(monkeypatch, _compare_json("ahead", [_code_file(additions=3)])) == "inline"

    def test_malformed_filename_fails_closed_not_trivial(self, monkeypatch):
        # Codex P2 (round 5): a compare record with a missing/null/empty `filename`
        # must FAIL CLOSED (unclassifiable → None → block), never be silently skipped
        # so an empty delta reads as review-trivial. Pre-fix, classify_compare_
        # substantiality([{filename: None}]) returns "inline" (verified) → a hook-surface
        # delta could merge on a stale review. Fail closed instead.
        assert self._lvl(monkeypatch, _compare_json("ahead", [{"filename": None}])) is None
        assert self._lvl(monkeypatch, _compare_json("ahead", [{"filename": ""}])) is None
        assert self._lvl(monkeypatch, _compare_json("ahead", [{}])) is None  # key absent

    def test_malformed_previous_filename_fails_closed(self, monkeypatch):
        # A present-but-non-string `previous_filename` is also fail-closed (a rename
        # record we cannot fully read must not be assumed trivial).
        payload = _compare_json("ahead", [{"filename": "src/a.py", "previous_filename": 123}])
        assert self._lvl(monkeypatch, payload) is None

    def test_malformed_record_never_reads_as_inline_even_with_a_hook_file(self, monkeypatch):
        # The exact fail-open Codex named: a malformed record alongside real files must
        # never let the delta classify "inline". Fails closed (None) on the bad record
        # before triviality is granted.
        payload = _compare_json(
            "ahead", [{"filename": None}, {"filename": "scripts/hooks/git_push_guard.py"}]
        )
        assert self._lvl(monkeypatch, payload) != "inline"

    def test_diverged_substantial_still_classifies(self, monkeypatch):
        # A rebase/force-push rewrite must NOT be assumed trivial.
        assert self._lvl(monkeypatch, _compare_json("diverged", [_code_file()])) == "substantial"

    def test_docs_only_delta_is_inline(self, monkeypatch):
        docs = [_code_file(path="README.md", additions=200)]
        assert self._lvl(monkeypatch, _compare_json("ahead", docs)) == "inline"

    def test_truncated_compare_is_substantial(self, monkeypatch):
        files = [_code_file(path=f"docs/f{i}.md", additions=1) for i in range(300)]
        assert self._lvl(monkeypatch, _compare_json("ahead", files)) == "substantial"

    def test_unknown_status_fails_closed(self, monkeypatch):
        # Codex P2 #1373: a MISSING/unknown status (`{status:null,files:[]}` from a
        # truncated compare) must fail CLOSED (None → caller blocks), NOT fall
        # through to file classification where empty files would read "inline" and
        # let a STALE review bind the merge on an unverified delta.
        import json as _json

        assert self._lvl(monkeypatch, _json.dumps({"status": None, "files": []})) is None
        assert self._lvl(monkeypatch, _json.dumps({"files": []})) is None  # status absent
        assert self._lvl(monkeypatch, _json.dumps({"status": "weird", "files": []})) is None

    def test_non_dict_payload_unclassifiable(self, monkeypatch):
        assert self._lvl(monkeypatch, "null") is None

    def test_files_not_list_unclassifiable(self, monkeypatch):
        assert self._lvl(monkeypatch, json.dumps({"status": "ahead", "files": "oops"})) is None


class TestSmartDeltaFreshness:
    """Stale review + delta classification inside _check_codex_reviewed_head."""

    def _setup_stale(self, monkeypatch, compare_payload):
        monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", _reviews_jsonl(STALE))
        monkeypatch.setenv("_TEST_GH_COMPARE", compare_payload)

    def test_stale_trivial_delta_allows_and_binds_head(self, monkeypatch):
        self._setup_stale(monkeypatch, _compare_json("ahead", [_code_file(additions=3)]))
        block, msg, verified = _mod._check_codex_reviewed_head("5")
        assert block is False
        # TOCTOU: the triviality claim is about exactly this head — merge must bind to it.
        assert verified == HEAD

    def test_stale_substantial_delta_blocks(self, monkeypatch):
        self._setup_stale(monkeypatch, _compare_json("ahead", [_code_file()]))
        block, msg, verified = _mod._check_codex_reviewed_head("5")
        assert block is True and verified is None
        assert "SUBSTANTIAL" in msg
        assert "the owner's stale-review override" in msg

    def test_stale_unclassifiable_delta_blocks(self, monkeypatch):
        # Triviality is an exception granted only on positive evidence — an
        # unclassifiable compare (fail direction of a fail-CLOSED gate) blocks.
        self._setup_stale(monkeypatch, "null")
        block, msg, _ = _mod._check_codex_reviewed_head("5")
        assert block is True
        assert "could not be classified" in msg

    def test_absent_review_still_blocks(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", "")
        monkeypatch.setenv("_TEST_GH_COMPARE", _compare_json("identical"))
        block, msg, _ = _mod._check_codex_reviewed_head("5")
        assert block is True  # absent is not narrowed by smart-delta
        assert "the owner's stale-review override" in msg


class TestContributionFetchLivePath:
    """The PRODUCTION query, with the env seam DELETED.

    Every other test in this file reaches `_pr_contribution` through
    `_TEST_GH_CONTRIBUTION`, which short-circuits before `subprocess.run` — so
    the jq filter, the returncode check, the empty-stdout refusal and the shape
    guards had no coverage at all. That is the seam-hides-the-query shape: the
    merge-base field these tests depend on is REQUESTED here and nowhere else,
    and a wrong field name would leave every seamed test green while the feature
    silently never fired.
    """

    def _run(self, monkeypatch, *, rc=0, stdout=""):
        monkeypatch.delenv("_TEST_GH_CONTRIBUTION", raising=False)
        calls = []

        def fake(cmd, **kwargs):
            calls.append(cmd)
            return __import__("subprocess").CompletedProcess(cmd, rc, stdout=stdout, stderr="")

        monkeypatch.setattr(_mod.subprocess, "run", fake)
        got = _mod._pr_contribution("b" * 40, "t" * 40, "o/r")
        return got, calls

    def test_the_query_requests_the_merge_base_and_blob_sha(self, monkeypatch):
        payload = json.dumps(
            {"mb": "m" * 40, "status": "ahead", "files": [{"filename": "a.py", "sha": "s"}]}
        )
        got, calls = self._run(monkeypatch, stdout=payload)
        assert got == ("m" * 40, "ahead", [{"filename": "a.py", "sha": "s"}])
        argv = " ".join(calls[0])
        assert "compare/" + "b" * 40 + "..." + "t" * 40 in argv
        for field in ("merge_base_commit.sha", ".status", "filename", "sha"):
            assert field in argv, f"the production jq no longer requests {field!r}"

    @pytest.mark.parametrize(
        ("label", "rc", "stdout"),
        [
            ("non-zero returncode", 1, '{"mb": "m", "status": "ahead", "files": []}'),
            ("empty stdout on exit 0", 0, ""),
            ("whitespace-only stdout", 0, "   \n"),
            ("valid JSON, wrong shape", 0, "[]"),
            ("files not a list", 0, '{"mb": "m", "status": "ahead", "files": "oops"}'),
            ("merge base missing", 0, '{"status": "ahead", "files": []}'),
            ("merge base empty", 0, '{"mb": "", "status": "ahead", "files": []}'),
            ("status missing", 0, '{"mb": "m", "files": []}'),
            ("unparseable JSON", 0, "{not json"),
        ],
    )
    def test_every_degraded_response_is_unreadable(self, monkeypatch, label, rc, stdout):
        # An exit-0 with no payload is NOT an empty diff. Reading it as one would
        # manufacture positive evidence of "unchanged" from a degraded response.
        got, _calls = self._run(monkeypatch, rc=rc, stdout=stdout)
        assert got is None, f"{label} must be unreadable, not an empty contribution"


def _contrib(name, sha, *, additions=5, deletions=0, status="modified"):
    return {
        "filename": name,
        "sha": sha,
        "additions": additions,
        "deletions": deletions,
        "status": status,
        "previous_filename": None,
        "has_patch": True,
    }


class TestBaseAdvanceRefinement:
    """A branch that merges its BASE to catch up acquires every commit the base
    contributed. The raw ``reviewed...head`` compare cannot tell that from a
    force-push and reports all of it as unreviewed — so the gate demanded a fresh
    review of code already reviewed on its own PR.

    MEASURED on live PR #1847: the raw range showed 28 files / 7 commits, of
    which the branch's own contribution changed in 3. #1690 made catching up
    MANDATORY for every branch carrying a changelog entry, so this went from
    incidental to systematic — 15 PRs, 4 of them previously Codex-clean.

    The refinement asks whether the PR's OWN contribution over its base changed,
    comparing by blob sha. It NARROWS a gate, so every cell below that is not a
    proven base-advance must still block."""

    BASE = "ba5e" * 10

    MB = "17b0" * 10  # merge base, IDENTICAL on both sides unless a case moves it

    def _setup(self, monkeypatch, before, after, *, raw=None, mb_before=None, mb_after=None,
               moved=None, moved_status="ahead"):
        monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", _reviews_jsonl(STALE))
        # Raw range reads SUBSTANTIAL unless a case says otherwise — that is the
        # verdict the refinement exists to re-judge.
        monkeypatch.setenv(
            "_TEST_GH_COMPARE", raw if raw is not None else _compare_json("ahead", [_code_file()])
        )
        monkeypatch.setenv("_TEST_GH_BASE_OID", self.BASE)
        mb_b = mb_before or self.MB
        mb_a = mb_after or self.MB
        seam = {
            f"{self.BASE[:12]}..{STALE[:12]}": {"mb": mb_b, "status": "ahead", "files": before},
            f"{self.BASE[:12]}..{HEAD[:12]}": {"mb": mb_a, "status": "ahead", "files": after},
        }
        if mb_b != mb_a:
            # What the BASE itself changed across the move. Absent unless a case
            # supplies it, so a moved base with no answer fails closed.
            seam[f"{mb_b[:12]}..{mb_a[:12]}"] = {
                "mb": mb_b,
                "status": moved_status,
                "files": moved or [],
            }
        monkeypatch.setenv("_TEST_GH_CONTRIBUTION", json.dumps(seam))

    def test_pure_base_advance_allows_and_binds_head(self, monkeypatch, capsys):
        same = [_contrib("src/genesis/a.py", "blob1"), _contrib("README.md", "blob2")]
        self._setup(monkeypatch, same, list(same))
        block, _msg, verified = _mod._check_codex_reviewed_head("5")
        assert block is False
        # TOCTOU: the claim is about exactly this head, so the merge still binds to it.
        assert verified == HEAD
        err = capsys.readouterr().err
        assert "base-advance" in err, "the operator must be told WHY a stale review was allowed"

    def test_a_real_branch_change_still_blocks(self, monkeypatch):
        before = [_contrib("src/genesis/a.py", "blob1")]
        after = [_contrib("src/genesis/a.py", "blob2", additions=200)]
        self._setup(monkeypatch, before, after)
        block, msg, verified = _mod._check_codex_reviewed_head("5")
        assert block is True and verified is None
        assert "SUBSTANTIAL" in msg

    def test_ANY_changed_contribution_blocks_however_small(self, monkeypatch):
        """The refinement's only finding is "the two contributions are IDENTICAL".

        A one-line difference on one non-hook file is the smallest possible
        residual, and it still blocks. This pins the rule that replaced an
        earlier version which SIZED the residual through the shared
        substantiality classifier — see the shrinking-contribution test below for
        the fail-open that sizing produced.
        """
        before = [_contrib("src/genesis/a.py", "b1", additions=1)]
        after = [_contrib("src/genesis/a.py", "b2", additions=1)]
        self._setup(monkeypatch, before, after)
        block, _msg, _v = _mod._check_codex_reviewed_head("5")
        assert block is True

    def test_a_SHRUNKEN_contribution_is_not_review_trivial(self, monkeypatch):
        """Codex P1 (#1849): base-relative records cannot SIZE a reviewed...head delta.

        Codex reviewed a 100-line addition to this file; head trims it back to 3
        lines. The real ``reviewed...head`` delta is a ~97-line removal of code
        Codex approved — the same failure the ``behind`` note in
        `_classify_post_review_delta` describes (a head can carry the reviewed
        commit's removals unreviewed), arriving by a different route.

        MEASURED on this code before the fix: before=100 additions / after=3
        additions returned "inline" and allowed the stale review. The GROWING
        direction (3 -> 100) correctly returned "substantial", so the leak was
        one-directional — the side anyone would think to test was the sound one.
        """
        before = [_contrib("src/genesis/a.py", "blob1", additions=100)]
        after = [_contrib("src/genesis/a.py", "blob2", additions=3)]
        self._setup(monkeypatch, before, after)
        block, _msg, _v = _mod._check_codex_reviewed_head("5")
        assert block is True, "a contribution that SHRANK since the review is not trivial"

    def test_a_file_dropped_from_the_contribution_counts_as_changed(self, monkeypatch):
        # The PR used to touch this file and no longer does. It has no record on
        # the `after` side; dropping it silently would let a removal read as
        # "nothing changed".
        before = [_contrib("src/genesis/a.py", "blob1", additions=200)]
        self._setup(monkeypatch, before, [])
        block, _msg, _v = _mod._check_codex_reviewed_head("5")
        assert block is True

    def test_an_unreadable_contribution_blocks(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", _reviews_jsonl(STALE))
        monkeypatch.setenv("_TEST_GH_COMPARE", _compare_json("ahead", [_code_file()]))
        monkeypatch.setenv("_TEST_GH_BASE_OID", self.BASE)
        monkeypatch.setenv("_TEST_GH_CONTRIBUTION", "{}")  # neither side resolves
        block, msg, _v = _mod._check_codex_reviewed_head("5")
        assert block is True
        assert "SUBSTANTIAL" in msg

    def test_an_unclassifiable_raw_delta_is_NOT_rescued(self, monkeypatch):
        # Only a DEFINITE "substantial" is re-judged. A None raw verdict is the
        # fail-closed state — rescuing it with a second read that could itself be
        # degraded would turn two unknowns into an allow.
        same = [_contrib("README.md", "blob1")]
        self._setup(monkeypatch, same, list(same), raw="null")
        block, msg, _v = _mod._check_codex_reviewed_head("5")
        assert block is True
        assert "could not be classified" in msg

    def test_an_absent_base_sha_blocks(self, monkeypatch):
        # Isolates the `if base_sha:` guard. The contribution seam is deliberately
        # keyed for the EMPTY base too, and with identical content on both sides —
        # so a build that proceeds without a base would find "nothing changed" and
        # ALLOW. Without this seeding the downstream None catches it anyway and the
        # guard's removal survives, which is how a sibling layer hides a missing test.
        same = [_contrib("README.md", "blob1")]
        self._setup(monkeypatch, same, list(same))
        monkeypatch.setenv("_TEST_GH_BASE_OID", "")  # base tip unreadable
        monkeypatch.setenv(
            "_TEST_GH_CONTRIBUTION",
            json.dumps({f"..{STALE[:12]}": same, f"..{HEAD[:12]}": list(same)}),
        )
        block, _msg, _v = _mod._check_codex_reviewed_head("5")
        assert block is True, "no base tip means no base-advance claim can be made"

    @pytest.mark.parametrize(
        ("label", "before", "after"),
        [
            ("sha absent on both sides", [{"filename": "src/a.py"}], [{"filename": "src/a.py"}]),
            (
                "sha null on both sides",
                [{"filename": "src/a.py", "sha": None}],
                [{"filename": "src/a.py", "sha": None}],
            ),
            (
                # The two duplicates carry the SAME sha deliberately. With
                # differing shas, last-write-wins would leave the two sides
                # unequal and the block would happen via `changed` instead —
                # the duplicate guard would never be observed (MEASURED: with
                # differing shas, deleting the guard leaves this file green).
                "duplicate filename in one contribution",
                [{"filename": "src/a.py", "sha": "x"}, {"filename": "src/a.py", "sha": "x"}],
                [{"filename": "src/a.py", "sha": "x"}],
            ),
            (
                # previous_filename is OPTIONAL, but a present-and-unreadable one
                # is an identity that cannot be compared honestly — the rename
                # source is half of what a renamed record means. Unreadable on
                # BOTH sides on purpose: differing values would land in `changed`
                # and block for that reason instead, leaving the validation
                # untested (the shape that makes a guard test vacuous).
                "previous_filename present but empty on both sides",
                [{"filename": "src/a.py", "sha": "x", "previous_filename": ""}],
                [{"filename": "src/a.py", "sha": "x", "previous_filename": ""}],
            ),
            (
                "previous_filename present but not a string on both sides",
                [{"filename": "src/a.py", "sha": "x", "previous_filename": 7}],
                [{"filename": "src/a.py", "sha": "x", "previous_filename": 7}],
            ),
        ],
    )
    def test_an_unreadable_file_identity_withdraws_the_claim(
        self, monkeypatch, label, before, after
    ):
        # MEASURED on this code before the identity check: two ABSENT shas compared
        # EQUAL, so a genuinely modified file dropped out of the changed set and read
        # as a base-advance — a stale review allowed on changed code, the one outcome
        # this refinement must never produce. Triviality is an exception granted on
        # POSITIVE evidence; an identity that cannot be read is not it.
        self._setup(monkeypatch, before, after)
        block, _msg, _v = _mod._check_codex_reviewed_head("5")
        assert block is True, f"{label}: must not claim a base-advance on unreadable identity"

    # ── The merge base MOVES when a branch catches up, and a blob sha is only
    #    the RIGHT-hand side of the diff. These pin the left-hand side.

    def test_a_base_change_to_a_file_the_branch_touches_blocks(self, monkeypatch):
        """The `--ours` revert: identical tip blobs, genuinely different diff.

        Branch edits F; base edits F; the catch-up merge resolves `--ours`,
        discarding what the base contributed. Every tip blob is unchanged, so a
        comparison of blobs alone reads it as a pure base-advance and ALLOWS a
        stale review over a silent revert Codex never saw. Resolving a catch-up
        conflict this way is routine, and #1690 made catch-up merges mandatory.
        """
        same = [_contrib("src/genesis/F.py", "blobX")]
        self._setup(
            monkeypatch, same, list(same),
            mb_before="1111" * 10, mb_after="2222" * 10,
            moved=[_contrib("src/genesis/F.py", "base-side")],  # the base touched F too
        )
        block, _msg, _v = _mod._check_codex_reviewed_head("5")
        assert block is True, "a base change to a file the branch touches is not a base-advance"

    def test_a_base_change_elsewhere_is_still_a_base_advance(self, monkeypatch):
        # The control that keeps the feature meaningful: the base moving in files
        # the branch does not touch is exactly what this refinement exists to allow.
        same = [_contrib("src/genesis/F.py", "blobX")]
        self._setup(
            monkeypatch, same, list(same),
            mb_before="1111" * 10, mb_after="2222" * 10,
            moved=[_contrib("docs/unrelated.md", "other")],
        )
        block, _msg, verified = _mod._check_codex_reviewed_head("5")
        assert block is False and verified == HEAD

    def test_a_moved_base_with_an_unreadable_move_blocks(self, monkeypatch):
        same = [_contrib("src/genesis/F.py", "blobX")]
        # No seam entry for the mb..mb range -> unreadable -> the claim is withdrawn.
        self._setup(monkeypatch, same, list(same),
                    mb_before="1111" * 10, mb_after="2222" * 10)
        monkeypatch.setenv(
            "_TEST_GH_CONTRIBUTION",
            json.dumps({
                f"{self.BASE[:12]}..{STALE[:12]}": {
                    "mb": "1111" * 10, "status": "ahead", "files": same,
                },
                f"{self.BASE[:12]}..{HEAD[:12]}": {
                    "mb": "2222" * 10, "status": "ahead", "files": list(same),
                },
            }),
        )
        block, _msg, _v = _mod._check_codex_reviewed_head("5")
        assert block is True

    def test_a_hook_surface_path_is_never_rescued_even_when_unchanged(self, monkeypatch):
        """Identical blob AND status on a guard file — still no rescue.

        This refinement RECONSTRUCTS "what changed" from two base-relative
        snapshots plus a synthetic identity, where the raw path diffs the two
        commits directly. GitHub's compare record carries no MODE, so a
        content-preserving `chmod +x` on a guard keeps its blob and status,
        never enters `changed`, and never reaches the hook-surface teeth — which
        the raw path WOULD have caught. That is a regression the refinement
        introduces, so the enforcement surface is declined outright.
        """
        same = [_contrib("scripts/hooks/git_push_guard.py", "sameblob")]
        self._setup(monkeypatch, same, list(same))
        block, _msg, _v = _mod._check_codex_reviewed_head("5")
        assert block is True

    def test_a_base_rename_of_a_file_the_branch_touches_blocks(self, monkeypatch):
        # Rename SOURCES count. The base renamed F -> F2; the branch still
        # contributes to F. Folding only `filename` would put F2 in moved_names
        # and miss F entirely — the one place in this feature that did not fold
        # `previous_filename`, where every sibling helper does.
        same = [_contrib("src/genesis/F.py", "blobX")]
        moved = [_contrib("src/genesis/F2.py", "renamed", status="renamed")]
        moved[0]["previous_filename"] = "src/genesis/F.py"
        self._setup(
            monkeypatch, same, list(same),
            mb_before="1111" * 10, mb_after="2222" * 10, moved=moved,
        )
        block, _msg, _v = _mod._check_codex_reviewed_head("5")
        assert block is True

    def test_a_REROUTED_rename_source_counts_as_changed(self, monkeypatch):
        """Codex P1 (#1849): a rename has two endpoints; the record names one.

        The compare record reports only the rename DESTINATION as ``filename``,
        and the blob is the destination's bytes. So a contribution that renames
        ``A -> B`` and one that renames ``D -> B`` present the same filename, the
        same blob and the same ``renamed`` status — while deleting DIFFERENT
        files. The base never moves here, so nothing downstream can catch it:
        this pins the IDENTITY itself.

        MEASURED on this code before ``previous_filename`` joined the identity:
        the two compared equal, the file left the changed set, and the branch's
        rerouted rename read as a pure base-advance.
        """
        before = [_contrib("src/genesis/B.py", "sameblob", status="renamed")]
        before[0]["previous_filename"] = "src/genesis/A.py"
        after = [_contrib("src/genesis/B.py", "sameblob", status="renamed")]
        after[0]["previous_filename"] = "src/genesis/D.py"
        self._setup(monkeypatch, before, after)
        block, _msg, _v = _mod._check_codex_reviewed_head("5")
        assert block is True, "the branch renamed a DIFFERENT file to the same destination"

    def test_a_base_change_to_the_branchs_rename_SOURCE_blocks(self, monkeypatch):
        """Codex P1 (#1849): the overlap test needs the branch's rename sources too.

        The branch renames ``A -> B``, so it DELETES ``A`` — ``A`` is a path this
        branch changes. The base then modifies ``A``. Merging discards the base's
        edit, which is the same ``--ours`` shape the moved-base check exists for,
        arriving through the rename door.

        The branch's touched set held only the DESTINATION ``B``, so
        ``{A} & {B}`` was empty and the collision was invisible; the identity
        cannot catch it either, because the rename is byte-identical on both
        sides. With sources folded in, ``{A} & {A, B}`` collides.
        """
        same = [_contrib("src/genesis/B.py", "sameblob", status="renamed")]
        same[0]["previous_filename"] = "src/genesis/A.py"
        self._setup(
            monkeypatch, same, [dict(same[0])],
            mb_before="1111" * 10, mb_after="2222" * 10,
            moved=[_contrib("src/genesis/A.py", "abase", additions=80)],
        )
        block, _msg, _v = _mod._check_codex_reviewed_head("5")
        assert block is True, "the base edited the very file the branch renames away"

    def test_an_IDENTICAL_rename_with_the_base_elsewhere_is_still_rescued(self, monkeypatch):
        # The control for the two tests above: folding rename sources into the
        # identity and the touched set must not make every rename unrescuable.
        # Same source, same destination, same blob, base moved in an unrelated
        # file -> still a pure base-advance.
        same = [_contrib("src/genesis/B.py", "sameblob", status="renamed")]
        same[0]["previous_filename"] = "src/genesis/A.py"
        self._setup(
            monkeypatch, same, [dict(same[0])],
            mb_before="1111" * 10, mb_after="2222" * 10,
            moved=[_contrib("docs/unrelated.md", "other")],
        )
        block, _msg, verified = _mod._check_codex_reviewed_head("5")
        assert block is False and verified == HEAD

    def test_a_BASE_change_to_the_hook_surface_is_never_rescued(self, monkeypatch):
        # The base advanced by touching a guard; the branch touches nothing
        # hook-related. `moved_names & touched` is therefore EMPTY, so the
        # overlap test passes it through and the `| moved_names` half of the
        # hook-surface scan is the only thing that blocks it. Without that half
        # this returns "inline".
        same = [_contrib("src/genesis/a.py", "blobX")]
        self._setup(
            monkeypatch, same, list(same),
            mb_before="1111" * 10, mb_after="2222" * 10,
            moved=[_contrib("scripts/hooks/git_push_guard.py", "hookblob")],
        )
        block, _msg, _v = _mod._check_codex_reviewed_head("5")
        assert block is True, "the base moved the enforcement surface — never rescued"

    def test_a_base_advance_reporting_ZERO_files_is_a_degraded_read(self, monkeypatch):
        """A base that MOVED must have changed something.

        `_pr_contribution`'s jq is ``.files[]?``, and ``?`` swallows a MISSING or
        null ``files`` key — so a degraded response arrives as ``[]``, which is
        indistinguishable from a real empty diff and used to leave `moved_names`
        empty, pass the overlap test, and rescue the review.

        It is also self-contradictory: this refinement runs only when the RAW
        range read `substantial`, and an empty compare `files` classifies
        `inline`, so a base that advanced while changing nothing could not have
        produced the verdict that got us here.

        Distinct from `test_a_base_that_moved_BACKWARDS_is_not_an_advance`, which
        also passes ``moved=[]`` but blocks on ``status != "ahead"`` and so
        cannot observe this guard.
        """
        same = [_contrib("src/genesis/a.py", "blobX")]
        self._setup(
            monkeypatch, same, list(same),
            mb_before="1111" * 10, mb_after="2222" * 10,
            moved=[], moved_status="ahead",
        )
        block, _msg, _v = _mod._check_codex_reviewed_head("5")
        assert block is True, "an advance that changed no files is a degraded read"

    def test_a_base_that_moved_BACKWARDS_is_not_an_advance(self, monkeypatch):
        # MEASURED against live GitHub: a three-dot compare of a base that moved
        # backwards reports status "behind" with ZERO files — so the overlap test
        # finds nothing and would wave the claim through. "The base advanced" only
        # means something if it actually advanced.
        same = [_contrib("src/genesis/F.py", "blobX")]
        self._setup(
            monkeypatch, same, list(same),
            mb_before="1111" * 10, mb_after="2222" * 10,
            moved=[], moved_status="behind",
        )
        block, _msg, _v = _mod._check_codex_reviewed_head("5")
        assert block is True

    def test_two_empty_contributions_are_not_evidence_of_unchanged(self, monkeypatch):
        # The sibling path already fails closed on an empty `files` (Codex P2,
        # #1373). A narrowing built on the same shape must not read it the other way.
        self._setup(monkeypatch, [], [])
        block, _msg, _v = _mod._check_codex_reviewed_head("5")
        assert block is True

    def test_a_truncated_contribution_blocks(self, monkeypatch):
        # GitHub caps compare `files` at 300. The cap must be tested on the
        # FETCHED list — a changed SUBSET is always under it, so checking there
        # tests nothing while the invisible remainder could hold the real change.
        wide = [_contrib(f"src/genesis/f{i}.py", "same") for i in range(300)]
        self._setup(monkeypatch, wide, list(wide))
        block, _msg, _v = _mod._check_codex_reviewed_head("5")
        assert block is True

    def test_a_status_change_with_an_identical_blob_still_counts_as_changed(
        self, monkeypatch
    ):
        """Blob sha encodes bytes, not mode — so identity folds in `status`.

        Anchored on a NON-hook path on purpose: a hook path would block one layer
        earlier (the surface is never rescued), so it would pass with the identity
        broken and prove nothing. The line counts are deliberately irrelevant now
        — any changed contribution blocks — so this observes the identity alone.
        """
        before = [_contrib("src/genesis/big.py", "sameblob", additions=5,
                           status="modified")]
        after = [_contrib("src/genesis/big.py", "sameblob", additions=5,
                          status="changed")]
        self._setup(monkeypatch, before, after)
        block, _msg, _v = _mod._check_codex_reviewed_head("5")
        assert block is True

    def test_identical_filenames_with_differing_blobs_are_changed(self, monkeypatch):
        # The reason this compares blob SHAs and not additions/deletions: an edit
        # preserving both counts would otherwise read as unchanged.
        before = [_contrib("src/genesis/a.py", "blob1", additions=200, deletions=200)]
        after = [_contrib("src/genesis/a.py", "blob2", additions=200, deletions=200)]
        self._setup(monkeypatch, before, after)
        block, _msg, _v = _mod._check_codex_reviewed_head("5")
        assert block is True


class TestMainLevelIntegration:
    """main()-level wiring: TOCTOU binding enforcement + sigil decoupling.

    These run the REAL _check_codex_reviewed_head / _check_base_is_default via
    the _TEST_GH_* seams (only _check_mergeable and the two advisory scanners
    are stubbed), so the `if verified_head:` binding block and the sigil routing
    in main() are actually exercised — previously zero tests reached them
    (architect SHOULD-FIX on #1366: delete the binding block and nothing went red).
    """

    def _drive(self, monkeypatch, command, *, reviews=None, compare=None):
        monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)
        monkeypatch.setenv(
            "_TEST_GH_CODEX_REVIEWS", _reviews_jsonl(HEAD) if reviews is None else reviews
        )
        if compare is not None:
            monkeypatch.setenv("_TEST_GH_COMPARE", compare)
        monkeypatch.setenv("_TEST_GH_BASE_REF", "main")
        monkeypatch.setenv("_TEST_GH_DEFAULT_BRANCH", "main")
        monkeypatch.setenv(
            "_TEST_GH_CI_ROLLUP",
            json.dumps([{"name": "t", "workflowName": "CI", "conclusion": "SUCCESS"}]),
        )
        # A valid OWNER scheduled-review marker AT head, so the scheduled-review merge
        # gate is satisfied and these cases keep exercising the freshness/binding wiring
        # they target (not the new gate).
        monkeypatch.setenv("_TEST_GH_SCHEDULED_COMMENTS", _scheduled_marker(HEAD))
        monkeypatch.setattr(_mod, "_check_mergeable", lambda n, repo=None: "MERGEABLE")
        monkeypatch.setattr(
            _mod, "_check_pr_review_findings", lambda n, force=False, repo=None: (False, "")
        )
        monkeypatch.setattr(
            _mod, "_check_inline_review_findings", lambda n, force=False, repo=None, uncounted_out=None, head=None: (False, "")
        )
        monkeypatch.setattr(
            _mod,
            "read_payload",
            lambda: {
                "hook_event_name": "PreToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": command},
            },
        )
        return _mod.main()

    # ── the shared merge deadline is per-invocation state (#2904) ──
    def test_main_disarms_the_merge_deadline_it_armed(self, monkeypatch, capsys):
        """#2904: main() armed `_merge_deadline` and never reset it, so an in-process
        caller (every test that drives main()) leaked a deadline into the next test.
        Once it expired, `_gh_timeout` raised and a later direct call such as
        `_commit_at_prefix` returned None, which failed only in full-file runs slow
        enough to pass the 45 s budget."""
        monkeypatch.setattr(_mod, "_merge_deadline", None)
        seen = {}
        real = _mod._run_merge_and_push_gates

        def spy():
            rc = real()
            seen["armed"] = _mod._merge_deadline
            return rc

        monkeypatch.setattr(_mod, "_run_merge_and_push_gates", spy)
        self._drive(monkeypatch, "gh pr merge 5 --squash --admin")
        assert seen["armed"] is not None, "fixture never reached the arming merge path"
        assert _mod._merge_deadline is None

    def test_main_disarms_the_deadline_even_when_the_gates_raise(self, monkeypatch):
        monkeypatch.setattr(_mod, "_merge_deadline", None)

        def crash():
            _mod._merge_deadline = _mod.time.monotonic() + 45
            raise RuntimeError("gate crashed")

        monkeypatch.setattr(_mod, "_run_merge_and_push_gates", crash)
        monkeypatch.setattr(_mod, "_flush_overrides", lambda outcome: None)
        with pytest.raises(RuntimeError):
            _mod.main()
        assert _mod._merge_deadline is None

    def test_a_failing_override_flush_cannot_skip_the_disarm(self, monkeypatch):
        monkeypatch.setattr(_mod, "_merge_deadline", None)

        def arm():
            _mod._merge_deadline = _mod.time.monotonic() + 45
            return 0

        def flush(outcome):
            raise OSError("override log unwritable")

        monkeypatch.setattr(_mod, "_run_merge_and_push_gates", arm)
        monkeypatch.setattr(_mod, "_flush_overrides", flush)
        with pytest.raises(OSError):
            _mod.main()
        assert _mod._merge_deadline is None

    # ── TOCTOU binding (fresh review at HEAD → binding REQUIRED) ──
    def test_unbound_merge_blocks(self, monkeypatch, capsys):
        rc = self._drive(monkeypatch, "gh pr merge 5 --squash --admin")
        assert rc == 2
        assert "must be bound" in capsys.readouterr().err

    def test_bound_merge_passes(self, monkeypatch):
        rc = self._drive(monkeypatch, f"gh pr merge 5 --squash --admin --match-head-commit {HEAD}")
        assert rc == 0

    def test_shadow_flag_blocks(self, monkeypatch, capsys):
        rc = self._drive(
            monkeypatch,
            f"gh pr merge 5 --squash --admin --body x --match-head-commit {HEAD}",
        )
        assert rc == 2
        assert "shadow" in capsys.readouterr().err.lower()

    def test_mismatched_binding_blocks(self, monkeypatch, capsys):
        rc = self._drive(monkeypatch, f"gh pr merge 5 --squash --admin --match-head-commit {STALE}")
        assert rc == 2
        assert "does not" in capsys.readouterr().err

    # ── Sigil decoupling (stale review + substantial delta) ──
    def _stale_substantial(self):
        return dict(
            reviews=_reviews_jsonl(STALE),
            compare=_compare_json("ahead", [_code_file()]),
        )

    def test_review_override_does_not_waive_freshness(self, monkeypatch, capsys):
        rc = self._drive(
            monkeypatch,
            "gh pr merge 5 --squash --admin  # review-override",
            **self._stale_substantial(),
        )
        assert rc == 2  # the P1-findings sigil must NOT waive the freshness gate
        assert "STALE" in capsys.readouterr().err

    def test_stale_review_override_stands_on_a_clean_earlier_verdict(self, monkeypatch):
        """#5028b-2: the override waives freshness only on Codex's clean verdict on an
        earlier commit, and the merge is bound to the head."""
        reviews = _seed_clean_earlier(monkeypatch)
        stale = dict(self._stale_substantial(), reviews=reviews)
        rc = self._drive(
            monkeypatch,
            f"gh pr merge 5 --squash --admin --match-head-commit {HEAD}  # stale-review-override",
            **stale,
        )
        assert rc == 0
        rc = self._drive(
            monkeypatch, "gh pr merge 5 --squash --admin  # stale-review-override", **stale
        )
        assert rc == 2  # bound: an unbound merge is refused

    def test_stale_review_override_without_a_clean_earlier_verdict_blocks(self, monkeypatch):
        rc = self._drive(
            monkeypatch,
            f"gh pr merge 5 --squash --admin --match-head-commit {HEAD}  # stale-review-override",
            **self._stale_substantial(),
        )
        assert rc == 2

    def test_no_sigil_stale_substantial_blocks(self, monkeypatch):
        rc = self._drive(monkeypatch, "gh pr merge 5 --squash --admin", **self._stale_substantial())
        assert rc == 2

    # ── Smart-delta through main(): stale + trivial → allowed but still bound ──
    def test_stale_trivial_requires_binding(self, monkeypatch, capsys):
        rc = self._drive(
            monkeypatch,
            "gh pr merge 5 --squash --admin",
            reviews=_reviews_jsonl(STALE),
            compare=_compare_json("ahead", [_code_file(additions=3)]),
        )
        assert rc == 2  # allowed by smart-delta, but the merge must bind to HEAD
        assert "must be bound" in capsys.readouterr().err

    def test_stale_trivial_bound_passes(self, monkeypatch):
        rc = self._drive(
            monkeypatch,
            f"gh pr merge 5 --squash --admin --match-head-commit {HEAD}",
            reviews=_reviews_jsonl(STALE),
            compare=_compare_json("ahead", [_code_file(additions=3)]),
        )
        assert rc == 0


class TestStaleSigilDoesNotWaiveScanners:
    """The reverse decoupling direction: # stale-review-override must NOT feed the
    finding scanners' force — a stale-sigil merge with an unresolved P1 still blocks.
    (Architect F5 on this patch: the forward direction alone left a regression that
    routes stale_override into the scanners undetected.)"""

    def test_stale_sigil_p1_findings_still_block(self, monkeypatch, capsys):
        monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)
        # The override stands on a clean earlier verdict (#5028b-2), so the merge
        # reaches the finding scanner this test is about.
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", _seed_clean_earlier(monkeypatch))
        monkeypatch.setenv("_TEST_GH_COMPARE", _compare_json("ahead", [_code_file()]))
        monkeypatch.setenv("_TEST_GH_BASE_REF", "main")
        monkeypatch.setenv("_TEST_GH_DEFAULT_BRANCH", "main")
        monkeypatch.setenv(
            "_TEST_GH_CI_ROLLUP",
            json.dumps([{"name": "t", "workflowName": "CI", "conclusion": "SUCCESS"}]),
        )
        # Scheduled review satisfied at head → the stale-override merge reaches the
        # finding scanner this test is about (not the new scheduled gate).
        monkeypatch.setenv("_TEST_GH_SCHEDULED_COMMENTS", _scheduled_marker(HEAD))
        monkeypatch.setattr(_mod, "_check_mergeable", lambda n, repo=None: "MERGEABLE")
        # Scanner stub blocks UNLESS its own force (i.e. # review-override) is set.
        monkeypatch.setattr(
            _mod,
            "_check_pr_review_findings",
            lambda n, force=False, repo=None: (not force, "" if force else "P1 unresolved"),
        )
        monkeypatch.setattr(
            _mod, "_check_inline_review_findings", lambda n, force=False, repo=None, uncounted_out=None, head=None: (False, "")
        )
        monkeypatch.setattr(
            _mod,
            "read_payload",
            lambda: {
                "hook_event_name": "PreToolUse",
                "tool_name": "Bash",
                "tool_input": {
                    "command": f"gh pr merge 5 --squash --admin --match-head-commit {HEAD}"
                    "  # stale-review-override"
                },
            },
        )
        rc = _mod.main()
        assert rc == 2  # freshness waived, but the P1 findings gate still blocks
        err = capsys.readouterr().err
        assert "review-body gate did not pass" in err
        assert "did not stand in" not in err  # the override did stand in


class TestCheckPrRepoArg:
    """--check-pr accepts every normal gh repo spelling (Codex P2 on #1366)."""

    def test_separate_long(self):
        assert _mod._parse_check_pr_repo(["--repo", "octo/voice"]) == "octo/voice"

    def test_separate_short(self):
        assert _mod._parse_check_pr_repo(["-R", "octo/voice"]) == "octo/voice"

    def test_equals_long(self):
        assert _mod._parse_check_pr_repo(["--repo=octo/voice"]) == "octo/voice"

    def test_equals_short(self):
        assert _mod._parse_check_pr_repo(["-R=octo/voice"]) == "octo/voice"

    def test_absent(self):
        assert _mod._parse_check_pr_repo([]) is None

    def test_glued_short(self):
        # pflag shorthand `-Rowner/repo` — enforcement accepts it; the report must too
        # (architect F3: unrecognized → silently checked the CWD repo).
        assert _mod._parse_check_pr_repo(["-Rocto/voice"]) == "octo/voice"

    def test_explicit_empty_value_rejected(self):
        # Codex P2 #1373: an EXPLICITLY empty repo value must be distinguishable from
        # "no option" (None → cwd repo) so the caller can reject it rather than
        # silently report the WRONG same-numbered PR.
        for argv in (["--repo"], ["--repo="], ["-R"], ["-R="]):
            assert _mod._parse_check_pr_repo(argv) is _mod._CHECK_PR_REPO_EMPTY, argv

    def test_no_option_is_none(self):
        assert _mod._parse_check_pr_repo(["--squash", "--admin"]) is None


class TestCheckPrReportFreshnessLabel:
    """Codex P2 #1373: the canonical report must not print 'ok (current)' when the
    review is STALE-but-trivial — the structured stdout would mislead consumers."""

    def _run_report(self, monkeypatch, capsys, reviews, compare):
        monkeypatch.setattr(_mod, "_merge_deadline", None)
        monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", reviews)
        monkeypatch.setenv("_TEST_GH_COMPARE", compare)
        monkeypatch.setattr(_mod, "_check_mergeable", lambda n, repo=None: "MERGEABLE")
        monkeypatch.setattr(_mod, "_pr_ci_status", lambda n, repo=None: ("green", []))
        monkeypatch.setattr(_mod, "_check_base_is_default", lambda n, repo=None: (False, ""))
        monkeypatch.setattr(
            _mod, "_check_pr_review_findings", lambda n, repo=None, force=False: (False, "")
        )
        monkeypatch.setattr(
            _mod, "_check_inline_review_findings", lambda n, repo=None, force=False, uncounted_out=None, head=None: (False, "")
        )
        _mod.check_pr_report("5")
        return capsys.readouterr().out

    def test_stale_trivial_labeled_stale(self, monkeypatch, capsys):
        out = self._run_report(
            monkeypatch,
            capsys,
            reviews=_reviews_jsonl(STALE),
            compare=_compare_json("ahead", [_code_file(additions=3)]),
        )
        assert "codex-at-head" in out
        assert (
            f"codex-at-head  : ok (STALE review of {STALE[:12]}, delta since is trivial)"
            in out
        )
        assert "ok (current)" not in out

    def test_current_labeled_current(self, monkeypatch, capsys):
        out = self._run_report(
            monkeypatch,
            capsys,
            reviews=_reviews_jsonl(HEAD),
            compare=_compare_json("identical"),
        )
        assert "codex-at-head  : ok (current)" in out

    def test_the_scheduled_row_renders_its_per_cause_tail(self, monkeypatch, capsys):
        """The canonical report printed only line 0 of the scheduled-review message.

        Line 0 is the summary, and its `present: none` clause is the exact string an
        operator was measured acting wrongly on — read as "nothing was posted", waited,
        while the marker sat in the thread. Every per-cause bullet lives on lines 1+, so
        printing line 0 alone made the entire diagnosis invisible on the one surface
        where the mistake is actually made. The sibling `pin-receipts` row already
        rendered its tail; this asserts the scheduled row does too.
        """
        monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", "acme/pub")
        monkeypatch.setenv("_TEST_REQUIRED_SCHEDULED_REVIEWS", "leaks")
        monkeypatch.setenv(
            "_TEST_GH_SCHEDULED_COMMENTS",
            json.dumps(
                {
                    "login": "drive-by",
                    "author_association": "CONTRIBUTOR",
                    "body": f"<!-- genesis-scheduled-review: head={HEAD} kind=leaks -->",
                }
            ),
        )
        out = self._run_report(
            monkeypatch,
            capsys,
            reviews=_reviews_jsonl(HEAD),
            compare=_compare_json("identical"),
        )
        assert "scheduled-claude: BLOCK" in out
        assert "drive-by" in out, (
            "the per-cause bullet never reached the canonical report, so the whole "
            f"diagnosis is invisible where the operator reads it:\n{out}"
        )


class TestMergeDeadline:
    """Codex P1 #1373: _gh_timeout bounds the AGGREGATE merge-path gh time under the
    hook's ~60s wall-clock via a shared deadline, so per-call caps can't sum past it."""

    def test_no_deadline_returns_cap(self, monkeypatch):
        monkeypatch.setattr(_mod, "_merge_deadline", None)
        assert _mod._gh_timeout(8) == 8
        assert _mod._gh_timeout(6) == 6

    @pytest.mark.parametrize(
        "offset",
        [3.0],
        ids=["remaining-time"],
    )
    def test_deadline_clamps_without_granting_post_deadline_work(self, monkeypatch, offset):
        import time as _t

        monkeypatch.setattr(_mod, "_merge_deadline", _t.monotonic() + offset)
        timeout = _mod._gh_timeout(8)
        assert 0 < timeout <= 3.5

    def test_expired_deadline_refuses_to_start_another_probe(self, monkeypatch):
        import time as _t

        monkeypatch.setattr(_mod, "_merge_deadline", _t.monotonic() - 5.0)
        with pytest.raises(RuntimeError, match="aggregate review-gate deadline expired"):
            _mod._gh_timeout(8)

    def test_budget_under_wallclock(self):
        # The documented worst-case pre-binding aggregate must leave headroom under 60s.
        assert _mod._MERGE_GATE_BUDGET_S <= 50


class TestReportFreshnessUnreadable:
    """Codex P2 #1373: a failed relabel re-read must not read as 'ok (current)'."""

    def test_failed_reread_labeled_unverified(self, monkeypatch, capsys):
        monkeypatch.setattr(_mod, "_check_mergeable", lambda n, repo=None: "MERGEABLE")
        monkeypatch.setattr(_mod, "_pr_ci_status", lambda n, repo=None: ("green", []))
        monkeypatch.setattr(_mod, "_check_base_is_default", lambda n, repo=None: (False, ""))
        monkeypatch.setattr(
            _mod, "_check_pr_review_findings", lambda n, repo=None, force=False: (False, "")
        )
        monkeypatch.setattr(
            _mod, "_check_inline_review_findings", lambda n, repo=None, force=False, uncounted_out=None, head=None: (False, "")
        )
        # freshness gate passes (allowed), but the relabel re-reads fail (None)
        monkeypatch.setattr(
            _mod, "_check_codex_reviewed_head", lambda n, repo=None: (False, "", HEAD)
        )
        monkeypatch.setattr(_mod, "_latest_codex_review", lambda n, repo=None: None)
        monkeypatch.setattr(_mod, "_pr_head_sha", lambda n, repo=None: None)
        _mod.check_pr_report("5")
        out = capsys.readouterr().out
        assert "unverified" in out
        assert "ok (current)" not in out


class TestReportFreshnessHeadMovement:
    def _stub_other_gates(self, monkeypatch):
        monkeypatch.setattr(_mod, "_check_mergeable", lambda n, repo=None: "MERGEABLE")
        monkeypatch.setattr(_mod, "_pr_ci_status", lambda n, repo=None: ("green", []))
        monkeypatch.setattr(_mod, "_check_base_is_default", lambda n, repo=None: (False, ""))
        monkeypatch.setattr(_mod, "_check_pin_receipts", lambda n, repo=None: (False, "ok"))
        monkeypatch.setattr(_mod, "_check_e2e_plan", lambda n, repo=None: (False, "ok"))
        monkeypatch.setattr(_mod, "_scheduled_gate_applies", lambda repo: False)
        monkeypatch.setattr(
            _mod, "_check_pr_review_findings", lambda n, repo=None, force=False: (False, "")
        )
        monkeypatch.setattr(
            _mod,
            "_check_inline_review_findings",
            lambda n, repo=None, force=False, uncounted_out=None, head=None: (False, ""),
        )

        def pass_head(n, repo=None):
            _mod._FRESHNESS_PASS.update(head=HEAD, reason="current")
            return False, "", HEAD

        monkeypatch.setattr(_mod, "_check_codex_reviewed_head", pass_head)

    def test_moved_head_is_reported_without_relabeling_or_unbinding(
        self, monkeypatch, capsys
    ):
        monkeypatch.setattr(_mod, "_merge_deadline", None)
        self._stub_other_gates(monkeypatch)
        moved = "1" * 40
        monkeypatch.setattr(_mod, "_pr_head_sha", lambda n, repo=None: moved)
        result = _mod.check_pr_report("5")
        out = capsys.readouterr().out
        assert result == 0
        assert f"HEAD MOVED to {moved[:12]}" in out
        assert f"bound to {HEAD[:12]}" in out
        assert f"--match-head-commit {HEAD}" in out

    def test_unreadable_moved_head_read_is_named_without_changing_verdict(
        self, monkeypatch, capsys
    ):
        monkeypatch.setattr(_mod, "_merge_deadline", None)
        self._stub_other_gates(monkeypatch)
        monkeypatch.setattr(_mod, "_pr_head_sha", lambda n, repo=None: None)
        result = _mod.check_pr_report("5")
        out = capsys.readouterr().out
        assert result == 0
        assert "current head could not be re-read" in out
        assert "verified at " + HEAD[:12] in out


class TestCleanCommentFreshness:
    """_check_codex_reviewed_head — a clean Codex comment satisfies freshness ONLY when
    its abbreviated id RESOLVES repo-wide to exactly the head, and
    no Codex review object sits at the head (#2418). A prefix that merely MATCHES the
    head binds nothing (#2487), so every test in this class that leaves the PR commit
    lookup empty (the conftest default) still blocks — the resolution is what vouches.
    The signal is still read on the block path, to explain the block."""

    def test_no_review_object_and_clean_comment_at_head_still_blocks(self, monkeypatch):
        """A clean comment naming the head, whose id cannot be bound, blocks and
        the block says what it saw and why."""
        monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", "")
        monkeypatch.setenv("_TEST_GH_CODEX_SIGNAL", _signal(_clean_node(HEAD[:10])))
        block, msg, head = _mod._check_codex_reviewed_head("1")
        assert block is True and head is None
        assert "no codex review" in msg.lower()
        # The block explains itself, and names the route that does work.
        assert f"clean comment naming commit {HEAD[:10]} was read but not accepted" in msg
        assert "does not resolve uniquely to the head" in msg
        assert "substitute-review approval" in msg

    def test_stale_review_object_and_clean_comment_at_head_still_blocks(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", _reviews_jsonl(STALE))
        monkeypatch.setenv("_TEST_GH_CODEX_SIGNAL", _signal(_clean_node(HEAD[:10])))
        # A stale review with a SUBSTANTIAL delta blocks; a clean comment that cannot
        # be bound must not rescue it. (Stub the delta classifier so the block is the
        # freshness one.)
        monkeypatch.setattr(_mod, "_classify_post_review_delta", lambda r, h, repo: "substantial")
        monkeypatch.setattr(_mod, "_pr_base_sha", lambda n, repo=None: None)
        block, msg, head = _mod._check_codex_reviewed_head("1")
        assert block is True and head is None
        assert "STALE" in msg and "was read but not accepted" in msg

    def test_a_different_head_sharing_the_comments_prefix_blocks(self, monkeypatch):
        """The defect replay: the comment names a PREFIX, and a head is chosen by
        the PR author, so a different commit that shares the prefix must not be
        treated as reviewed. The prior code allowed exactly this case."""
        other_head = HEAD[:10] + ("0" if HEAD[10] != "0" else "1") + HEAD[11:]
        assert other_head != HEAD and other_head.startswith(HEAD[:10])  # guard the fixture
        monkeypatch.setenv("_TEST_GH_HEAD_SHA", other_head)
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", _reviews_jsonl(HEAD))  # reviewed HEAD, not other
        monkeypatch.setenv("_TEST_GH_CODEX_SIGNAL", _signal(_clean_node(HEAD[:10])))
        # The repo-wide resolver reports the shared prefix as ambiguous (HTTP 422).
        _lookup(monkeypatch, {HEAD[:10]: None})
        monkeypatch.setattr(_mod, "_classify_post_review_delta", lambda r, h, repo: "substantial")
        monkeypatch.setattr(_mod, "_pr_base_sha", lambda n, repo=None: None)
        block, msg, head = _mod._check_codex_reviewed_head("1")
        assert block is True and head is None
        assert "does not resolve uniquely to the head" in msg

    def test_full_review_object_at_head_still_allows_with_a_clean_comment_present(
        self, monkeypatch
    ):
        # Control arm: the exact-identity path is untouched by the change.
        monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", _reviews_jsonl(HEAD))
        monkeypatch.setenv("_TEST_GH_CODEX_SIGNAL", _signal(_clean_node(HEAD[:10])))
        block, _, head = _mod._check_codex_reviewed_head("1")
        assert block is False and head == HEAD

    def test_clean_comment_for_different_sha_still_blocks(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", "")
        monkeypatch.setenv("_TEST_GH_CODEX_SIGNAL", _signal(_clean_node(STALE[:10])))  # not head
        _lookup(monkeypatch, _resolving(STALE, HEAD))
        block, msg, _ = _mod._check_codex_reviewed_head("1")
        assert block is True and "no codex review" in msg.lower()
        # A comment naming a DIFFERENT commit is reported for what it is: it names an
        # older commit, so it does not vouch for this head.
        assert "does not resolve uniquely to the head" in msg

    def test_clean_marker_without_sha_still_blocks(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", "")
        monkeypatch.setenv(
            "_TEST_GH_CODEX_SIGNAL",
            _signal(_node("Codex Review: Didn't find any major issues. Swish!")),
        )
        _lookup(monkeypatch, _resolving(STALE, HEAD))
        block, msg, _ = _mod._check_codex_reviewed_head("1")
        assert block is True  # fail-closed: marker alone never vouches
        assert "was read but not accepted" not in msg  # nothing bindable was said

    def test_findings_comment_with_sha_still_blocks(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", "")
        body = f"### 💡 Codex Review\n![P1 Badge](x) bug\n\n**Reviewed commit:** `{HEAD[:10]}`"
        monkeypatch.setenv("_TEST_GH_CODEX_SIGNAL", _signal(_node(body)))
        _lookup(monkeypatch, _resolving(STALE, HEAD))
        block, _, _ = _mod._check_codex_reviewed_head("1")
        assert block is True

    def test_spoofed_author_clean_comment_still_blocks(self, monkeypatch):
        monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", "")
        monkeypatch.setenv(
            "_TEST_GH_CODEX_SIGNAL", _signal(_clean_node(HEAD[:10], login="attacker", kind="User"))
        )
        # The lookup WOULD bind the prefix, so only the author check refuses it.
        _lookup(monkeypatch, _resolving(STALE, HEAD))
        block, msg, _ = _mod._check_codex_reviewed_head("1")
        assert block is True
        # A non-Codex author's comment is not even reported.
        assert "was read but not accepted" not in msg

    def test_current_review_object_does_not_need_comment(self, monkeypatch):
        # Fast path: a review object at head allows without any comment.
        monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", _reviews_jsonl(HEAD))
        monkeypatch.setenv("_TEST_GH_CODEX_SIGNAL", "")  # none needed
        block, _, head = _mod._check_codex_reviewed_head("1")
        assert block is False and head == HEAD

    def test_report_does_not_credit_a_clean_comment(self, monkeypatch, capsys):
        # The report and the gate share one verdict: the row BLOCKS, it never reads
        # "ok (clean comment at head)".
        monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", "")
        monkeypatch.setenv("_TEST_GH_CODEX_SIGNAL", _signal(_clean_node(HEAD[:10])))
        # Stub the other gates so the report runs; we only assert the codex-at-head label.
        monkeypatch.setattr(_mod, "_check_mergeable", lambda n, repo=None: "MERGEABLE")
        monkeypatch.setattr(_mod, "_pr_ci_status", lambda n, repo=None: ("green", []))
        monkeypatch.setattr(_mod, "_check_base_is_default", lambda n, repo=None: (False, ""))
        monkeypatch.setattr(
            _mod, "_check_pr_review_findings", lambda n, repo=None, force=False: (False, "")
        )
        monkeypatch.setattr(
            _mod, "_check_inline_review_findings", lambda n, repo=None, force=False, uncounted_out=None, head=None: (False, "")
        )
        monkeypatch.setattr(
            _mod, "_substitute_reviewers_at_head", lambda n, h, repo=None: ([], [])
        )
        _mod.check_pr_report("1")
        out = capsys.readouterr().out
        assert "clean comment at head" not in out
        assert "codex-at-head  : BLOCK" in out


class TestRequiredScheduledReviewKinds:
    """The config lever: default = leaks alone (the only kind with a producer), which is
    also the irreducible kind; local config (or the _TEST_ seam) may EXPAND the set.
    Fails CLOSED to the default on any unreadable/malformed config, and says so when the
    key was visibly declared."""

    def test_default_is_leaks_only_when_unconfigured(self, monkeypatch, tmp_path):
        monkeypatch.delenv("_TEST_REQUIRED_SCHEDULED_REVIEWS", raising=False)
        monkeypatch.setenv("HOME", str(tmp_path))  # no genesis.yaml -> default
        assert _mod._required_scheduled_review_kinds() == ("leaks",)

    def test_config_can_expand_to_include_code_review(self, monkeypatch, tmp_path):
        # An install that stands a code-review producer up re-arms the kind.
        self._write_cfg(
            tmp_path,
            monkeypatch,
            "merge_gate:\n  required_scheduled_reviews: [code-review, leaks]\n",
        )
        assert _mod._required_scheduled_review_kinds() == ("code-review", "leaks")

    def test_env_seam_relaxes_to_leaks_only(self, monkeypatch):
        monkeypatch.setenv("_TEST_REQUIRED_SCHEDULED_REVIEWS", "leaks")
        assert _mod._required_scheduled_review_kinds() == ("leaks",)

    def test_leaks_is_irreducible(self, monkeypatch):
        # config omits leaks -> still forced in (secret scanner never removable)
        monkeypatch.setenv("_TEST_REQUIRED_SCHEDULED_REVIEWS", "code-review")
        assert _mod._required_scheduled_review_kinds() == ("code-review", "leaks")

    def test_default_never_drops_the_irreducible_kind(self):
        # The shipped default and the irreducible floor must not drift apart: whatever
        # the default is, it cannot be missing a kind no config may waive.
        assert set(_mod._IRREDUCIBLE_REQUIRED_SCHEDULED_REVIEW_KINDS) <= set(
            _mod._DEFAULT_REQUIRED_SCHEDULED_REVIEW_KINDS
        )

    def test_code_review_stays_a_known_kind(self):
        # Advisory, not deleted: config must still be able to name it (and a marker
        # carrying kind=code-review must still parse as a known kind, not as garbage).
        assert "code-review" in _mod._KNOWN_SCHEDULED_REVIEW_KINDS

    def test_empty_config_is_leaks_only(self, monkeypatch):
        monkeypatch.setenv("_TEST_REQUIRED_SCHEDULED_REVIEWS", "")
        assert _mod._required_scheduled_review_kinds() == ("leaks",)

    def test_kinds_are_lowercased(self, monkeypatch):
        # mis-cased config must normalize to the lowercase marker grammar, else it
        # names a kind no real marker can satisfy and silently wedges the gate.
        monkeypatch.setenv("_TEST_REQUIRED_SCHEDULED_REVIEWS", "Code-Review,LEAKS")
        assert _mod._required_scheduled_review_kinds() == ("code-review", "leaks")

    def test_env_unknown_kind_fails_closed(self, monkeypatch):
        monkeypatch.setenv("_TEST_REQUIRED_SCHEDULED_REVIEWS", "bogus")
        assert _mod._required_scheduled_review_kinds() == ("leaks",)

    @staticmethod
    def _write_cfg(tmp_path, monkeypatch, body):
        monkeypatch.delenv("_TEST_REQUIRED_SCHEDULED_REVIEWS", raising=False)
        cfgdir = tmp_path / ".genesis" / "config"
        cfgdir.mkdir(parents=True)
        (cfgdir / "genesis.yaml").write_text(body)
        monkeypatch.setenv("HOME", str(tmp_path))

    def test_config_wrong_type_element_fails_closed(self, monkeypatch, tmp_path):
        self._write_cfg(tmp_path, monkeypatch, "merge_gate:\n  required_scheduled_reviews: [123]\n")
        assert _mod._required_scheduled_review_kinds() == ("leaks",)

    def test_config_blank_element_fails_closed(self, monkeypatch, tmp_path):
        self._write_cfg(tmp_path, monkeypatch, "merge_gate:\n  required_scheduled_reviews: [' ']\n")
        assert _mod._required_scheduled_review_kinds() == ("leaks",)

    def test_config_unknown_kind_fails_closed(self, monkeypatch, tmp_path):
        self._write_cfg(tmp_path, monkeypatch, "merge_gate:\n  required_scheduled_reviews: [foo]\n")
        assert _mod._required_scheduled_review_kinds() == ("leaks",)

    def test_a_discarded_declared_value_is_announced(self, monkeypatch, tmp_path, capsys):
        # The default is MINIMAL, so falling back to it can NARROW a policy the operator
        # declared. That substitution must never be silent.
        self._write_cfg(tmp_path, monkeypatch, "merge_gate:\n  required_scheduled_reviews: [foo]\n")
        _mod._required_scheduled_review_kinds()
        err = capsys.readouterr().err
        assert "required_scheduled_reviews" in err and "DEFAULT required set" in err

    def test_an_absent_key_is_silent(self, monkeypatch, tmp_path, capsys):
        # The normal install declared nothing, so there is no substitution to report.
        self._write_cfg(tmp_path, monkeypatch, "github:\n  user: someone\n")
        _mod._required_scheduled_review_kinds()
        assert "required_scheduled_reviews" not in capsys.readouterr().err

    def test_a_flow_style_declaration_is_announced(self, monkeypatch, tmp_path, capsys):
        # A line scan for `^\s*required_scheduled_reviews\s*:` never sees the key here,
        # so the declaration is only visible in the PARSED structure.
        self._write_cfg(
            tmp_path, monkeypatch, 'merge_gate: {"required_scheduled_reviews": [foo]}\n'
        )
        assert _mod._required_scheduled_review_kinds() == ("leaks",)
        assert "DEFAULT required set" in capsys.readouterr().err

    def test_the_key_name_inside_an_unrelated_scalar_is_not_a_declaration(
        self, monkeypatch, tmp_path, capsys
    ):
        # Converse of the above: the text is there, the KEY is not. Announcing a
        # substitution for a policy nobody declared is the same class of lie.
        self._write_cfg(
            tmp_path,
            monkeypatch,
            "notes: |\n  required_scheduled_reviews: [code-review, leaks]\n",
        )
        assert _mod._required_scheduled_review_kinds() == ("leaks",)
        assert "required_scheduled_reviews" not in capsys.readouterr().err

    def test_config_empty_list_is_leaks_only(self, monkeypatch, tmp_path):
        self._write_cfg(tmp_path, monkeypatch, "merge_gate:\n  required_scheduled_reviews: []\n")
        assert _mod._required_scheduled_review_kinds() == ("leaks",)

    def test_duplicate_key_fails_closed(self, monkeypatch, tmp_path):
        # A badly-merged file with two merge_gate blocks: yaml.safe_load would silently
        # keep the LAST value, so the line scan rejects the file and the default stands.
        body = (
            "merge_gate:\n  required_scheduled_reviews: [code-review, leaks]\n"
            "merge_gate:\n  required_scheduled_reviews: [leaks]\n"
        )
        self._write_cfg(tmp_path, monkeypatch, body)
        assert _mod._required_scheduled_review_kinds() == ("leaks",)

    def test_reads_config_file(self, monkeypatch, tmp_path):
        monkeypatch.delenv("_TEST_REQUIRED_SCHEDULED_REVIEWS", raising=False)
        cfgdir = tmp_path / ".genesis" / "config"
        cfgdir.mkdir(parents=True)
        (cfgdir / "genesis.yaml").write_text("merge_gate:\n  required_scheduled_reviews: [leaks]\n")
        monkeypatch.setenv("HOME", str(tmp_path))
        assert _mod._required_scheduled_review_kinds() == ("leaks",)

    def test_malformed_config_fails_closed_to_default(self, monkeypatch, tmp_path):
        monkeypatch.delenv("_TEST_REQUIRED_SCHEDULED_REVIEWS", raising=False)
        cfgdir = tmp_path / ".genesis" / "config"
        cfgdir.mkdir(parents=True)
        (cfgdir / "genesis.yaml").write_text("merge_gate: [unterminated\n")
        monkeypatch.setenv("HOME", str(tmp_path))
        assert _mod._required_scheduled_review_kinds() == ("leaks",)


class TestScheduledGateUsesRequiredKinds:
    """The gate consumes _required_scheduled_review_kinds(): a relaxed (advisory)
    code-review no longer blocks, the default still requires it, and leaks blocks even
    when config tries to omit it."""

    @staticmethod
    def _marker(*kinds, head=HEAD):
        body = "scheduled review done.\nVERDICT: PASS\n" + "\n".join(
            f"<!-- genesis-scheduled-review: head={head} kind={k} -->" for k in kinds
        )
        return json.dumps({"login": "owner", "author_association": "OWNER", "body": body})

    def _setup(self, monkeypatch, present_kinds, required_env):
        monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", "acme/pub")
        monkeypatch.setenv("_TEST_GH_SCHEDULED_COMMENTS", self._marker(*present_kinds))
        monkeypatch.setenv("_TEST_REQUIRED_SCHEDULED_REVIEWS", required_env)

    def test_relaxed_leaks_only_passes_without_code_review(self, monkeypatch):
        self._setup(monkeypatch, ["leaks"], "leaks")
        assert (
            _mod._check_scheduled_claude_reviewed_head("1", head_sha=HEAD, repo="acme/pub") is None
        )

    def test_default_blocks_when_code_review_missing(self, monkeypatch):
        self._setup(monkeypatch, ["leaks"], "code-review,leaks")
        msg = _mod._check_scheduled_claude_reviewed_head("1", head_sha=HEAD, repo="acme/pub")
        assert msg and "code-review" in msg

    def test_leaks_irreducible_blocks_even_if_config_omits_it(self, monkeypatch):
        self._setup(monkeypatch, ["code-review"], "code-review")  # config omits leaks
        msg = _mod._check_scheduled_claude_reviewed_head("1", head_sha=HEAD, repo="acme/pub")
        assert msg and "leaks" in msg


OTHER_HEAD = "1111111111111111111111111111111111111111"


class TestScheduledGateBlockMessageBranchesOnCause:
    """The block message is an INVENTORY: every marker block found is listed under the
    kind it names, with its status, and nothing is subtracted from anything.

    HISTORY. This class was written when the message PARTITIONED the missing kinds by
    cause and let one cause per kind win. Across six review rounds every finding on
    that shape was the same defect: the winning cause hid a fact the operator needed.
    The tests below were rewritten from "the winning branch says X and not Y" to "the
    row for X is present"; the reasoning is kept where a test's meaning changed. The
    one conditional that survives is a count: a kind with no OWNER-authored block at
    any head gets the in-flight note, because that is the only state in which waiting
    can help.

    Original framing, still true of the facts even though nothing "branches" now:

    * markers exist for OTHER heads -> a routine ran, then a push moved the head. Waiting
      is unlikely to help; re-review the current head and post the marker by hand.
    * no marker at ANY head -> nothing has run. On a freshly-opened PR a routine may
      still be in flight, and WAITING IS THE CORRECT ACTION.

    An earlier draft asserted an unconditional "waiting will not clear this". That was
    false in the second case and steered the operator toward the override sigil — i.e.
    toward waiving the IRREDUCIBLE leak gate — in the one situation where patience was
    the right answer.

    Each test asserts what its branch ADVISES *and* that it does not carry the other
    branch's advice, so a reworded regression that flips the guidance fails instead of
    sliding through on surviving substrings.
    """

    @staticmethod
    def _marker_at(head, prose="scheduled review done.\nVERDICT: PASS"):
        body = f"{prose}\n<!-- genesis-scheduled-review: head={head} kind=leaks -->"
        return json.dumps({"login": "owner", "author_association": "OWNER", "body": body})

    def _block_msg(self, monkeypatch, comments):
        monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", "acme/pub")
        monkeypatch.setenv("_TEST_GH_SCHEDULED_COMMENTS", comments)
        monkeypatch.setenv("_TEST_REQUIRED_SCHEDULED_REVIEWS", "leaks")
        msg = _mod._check_scheduled_claude_reviewed_head("1", head_sha=HEAD, repo="acme/pub")
        assert msg, "a head without the required marker must block"
        return msg

    # -- branch 1: a marker exists, but for an earlier head ---------------------
    def test_stale_marker_lists_the_older_head_as_a_row(self, monkeypatch):
        """Was: asserts the advice "unlikely to clear this / re-run". The inventory
        carries no advice; the fact it replaces it with is the accepted-elsewhere row."""
        msg = self._block_msg(monkeypatch, self._marker_at(OTHER_HEAD))
        assert f"accepted at a DIFFERENT head ({OTHER_HEAD[:12]})" in msg
        assert "none of which counts at the current head" in msg

    def test_stale_marker_does_not_tell_the_operator_to_wait(self, monkeypatch):
        """The failure this branch exists to prevent: advice-to-wait on a pushed head."""
        msg = self._block_msg(monkeypatch, self._marker_at(OTHER_HEAD)).lower()
        assert "may still be in flight" not in msg
        assert "waiting is the right move" not in msg

    def test_stale_marker_names_the_head_that_was_actually_reviewed(self, monkeypatch):
        """Evidence, not assertion — the operator sees which commit DID get reviewed."""
        msg = self._block_msg(monkeypatch, self._marker_at(OTHER_HEAD))
        assert OTHER_HEAD[:12] in msg

    # -- branch 2: nothing has ever posted --------------------------------------
    def test_no_marker_anywhere_says_waiting_may_be_correct(self, monkeypatch):
        msg = self._block_msg(monkeypatch, "").lower()
        assert "may still be in flight" in msg
        assert "waiting is the right move" in msg

    def test_no_marker_anywhere_does_not_claim_waiting_is_futile(self, monkeypatch):
        """Regression guard for the overcorrection this class documents."""
        msg = self._block_msg(monkeypatch, "").lower()
        assert "unlikely to clear this" not in msg
        assert "will not clear" not in msg

    # -- branch 3: a marker IS at this head, but was refused as not-clean -------
    # MEASURED on PR #1521 (2026-08-28): an owner marker at the exact head, body
    # "...not a hard block.", was refused by the HARD\\s+BLOCK pattern (which is
    # negation-blind) with no clean phrase to override — and the gate reported
    # "present: none", identical to nobody having posted anything.
    REFUSED_PROSE = "Reviewed the diff. The config value is not a hard block."

    def test_refused_marker_says_a_marker_is_present_at_this_head(self, monkeypatch):
        msg = self._block_msg(monkeypatch, self._marker_at(HEAD, self.REFUSED_PROSE))
        assert "IS present at THIS head" in msg
        assert "REFUSED" in msg

    def test_refused_marker_states_the_cause_without_the_verdict_incantation(self, monkeypatch):
        """INVERTED from its previous form, which asserted the two verdict strings VERBATIM.

        A gate that prints the exact line that makes it pass is explaining how to get
        past itself: the refused body may carry a REAL finding, and "append this string"
        launders it. The rule that decides "refused" is documented in the dev skill; the
        message states the cause and stops.
        """
        msg = self._block_msg(monkeypatch, self._marker_at(HEAD, self.REFUSED_PROSE))
        assert "REFUSED: the scan found something" in msg
        assert "VERDICT: PASS" not in msg
        assert "PII/Secrets/Wording: CLEAN" not in msg

    def test_refused_marker_does_not_give_the_other_branches_advice(self, monkeypatch):
        """The failure this branch exists to prevent: being told to wait, or to re-post
        the identical comment, when the body's WORDING is what refused it."""
        msg = self._block_msg(monkeypatch, self._marker_at(HEAD, self.REFUSED_PROSE)).lower()
        assert "may still be in flight" not in msg
        assert "waiting is the right move" not in msg
        assert "different head" not in msg

    def test_a_clean_verdict_line_makes_the_same_marker_pass(self, monkeypatch):
        """The remedy the message prescribes must actually work — end to end."""
        prose = self.REFUSED_PROSE + "\n\nVERDICT: PASS"
        monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", "acme/pub")
        monkeypatch.setenv("_TEST_GH_SCHEDULED_COMMENTS", self._marker_at(HEAD, prose))
        monkeypatch.setenv("_TEST_REQUIRED_SCHEDULED_REVIEWS", "leaks")
        assert (
            _mod._check_scheduled_claude_reviewed_head("1", head_sha=HEAD, repo="acme/pub") is None
        )

    def test_a_refused_marker_never_satisfies_the_gate(self, monkeypatch):
        """The diagnostic must not have widened what passes: refused still blocks."""
        msg = self._block_msg(monkeypatch, self._marker_at(HEAD, self.REFUSED_PROSE))
        assert msg, "a refused marker must still BLOCK, not merely warn"

    # -- misroutes: states that fell into the WRONG branch ----------------------
    # Each of these reproduced a real misdiagnosis: the branch logic consulted only part
    # of what had been read, so the operator got another branch's advice. That is the
    # exact defect class this change exists to remove, one hop away from where it started.

    @staticmethod
    def _marker_kind(head, kind, prose="scheduled review done.\nVERDICT: PASS"):
        body = f"{prose}\n<!-- genesis-scheduled-review: head={head} kind={kind} -->"
        return json.dumps({"login": "owner", "author_association": "OWNER", "body": body})

    def test_refused_marker_at_a_stale_head_is_not_reported_as_nothing_ran(self, monkeypatch):
        """A REFUSED marker at an earlier head still proves a routine ran on this PR.

        Counting only ACCEPTED markers when looking for other heads sent this state down
        the "nothing has run — wait for it" path: wrong claim AND wrong advice.
        """
        msg = self._block_msg(monkeypatch, self._marker_at(OTHER_HEAD, self.REFUSED_PROSE))
        assert f"REFUSED at a DIFFERENT head ({OTHER_HEAD[:12]})" in msg
        assert "may still be in flight" not in msg.lower()

    def test_partial_acceptance_does_not_contradict_the_present_line(self, monkeypatch):
        """With >1 required kind, one satisfied kind must not yield 'no marker at ANY head'.

        The header lists `present: code-review` — a blanket "no marker at ANY head" on the
        next line contradicts it. Fires on the SHIPPED DEFAULT required set, not an edge.
        """
        monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", "acme/pub")
        monkeypatch.setenv("_TEST_GH_SCHEDULED_COMMENTS", self._marker_kind(HEAD, "code-review"))
        monkeypatch.setenv("_TEST_REQUIRED_SCHEDULED_REVIEWS", "code-review,leaks")
        msg = _mod._check_scheduled_claude_reviewed_head("1", head_sha=HEAD, repo="acme/pub")
        assert msg and "present: code-review" in msg
        assert "leaks — no marker block found" in msg, "must be scoped to the MISSING kind"
        assert "code-review —" not in msg, "a satisfied kind gets no row at all"

    def test_refused_marker_for_an_already_satisfied_kind_does_not_hijack_the_message(
        self, monkeypatch
    ):
        """A refused marker whose kind is NOT missing must not drive the message.

        leaks is satisfied at HEAD; a second, refused leaks marker also sits at HEAD;
        code-review is what is actually missing. The message must be about code-review.

        REWRITTEN: the satisfying marker now carries an explicit verdict line. As first
        written it was a PLAIN clean marker beside a refused one at the same head, and
        the test asserted the plain one won -- which is the laundering defect
        `TestARefusalAtHeadIsNotLaunderedByAPlainRepost` closes, in the other order. A
        refusal at a head is cleared by a stated verdict, not by whichever row happens
        to be clean; with the verdict present, leaks is genuinely satisfied and the
        original intent of this test (no hijack by a satisfied kind) is preserved.
        """
        # Order matters now: the owner's LATEST decisive statement governs, so the
        # refused prose comes first and the explicit verdict clears it.
        comments = "\n".join(
            [
                self._marker_kind(HEAD, "leaks", self.REFUSED_PROSE),
                self._marker_kind(HEAD, "leaks", "scheduled review done.\nVERDICT: PASS"),
            ]
        )
        monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", "acme/pub")
        monkeypatch.setenv("_TEST_GH_SCHEDULED_COMMENTS", comments)
        monkeypatch.setenv("_TEST_REQUIRED_SCHEDULED_REVIEWS", "code-review,leaks")
        msg = _mod._check_scheduled_claude_reviewed_head("1", head_sha=HEAD, repo="acme/pub")
        assert msg and "code-review" in msg
        assert "REFUSED" not in msg, "the refused kind is already satisfied — not the cause"
        assert "code-review — no marker block found" in msg

    def test_mixed_causes_report_every_missing_kind_not_just_one(self, monkeypatch):
        """Two missing kinds failing for DIFFERENT reasons must BOTH get guidance.

        The regression this guards: picking a single winning cause for the whole block
        explained one kind and left the other with no guidance at all. Three successive
        review findings on this function were that same shape (a decision made from part
        of what had been read), which is why the causes are now a total PARTITION over
        the missing kinds rather than a precedence chain.
        """
        comments = "\n".join(
            [
                self._marker_kind(HEAD, "code-review", self.REFUSED_PROSE),
                self._marker_kind(OTHER_HEAD, "leaks"),
            ]
        )
        monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", "acme/pub")
        monkeypatch.setenv("_TEST_GH_SCHEDULED_COMMENTS", comments)
        monkeypatch.setenv("_TEST_REQUIRED_SCHEDULED_REVIEWS", "code-review,leaks")
        msg = _mod._check_scheduled_claude_reviewed_head("1", head_sha=HEAD, repo="acme/pub")
        assert msg
        # code-review: refused AT this head. The row states the cause; no incantation.
        assert "code-review — 1 marker block(s) found" in msg
        assert "IS present at THIS head but was REFUSED" in msg
        # leaks: accepted at an EARLIER head, named.
        assert "leaks — 1 marker block(s) found" in msg
        assert f"accepted at a DIFFERENT head ({OTHER_HEAD[:12]})" in msg
        # Neither kind may be silently dropped: one bullet per MISSING kind.
        assert msg.count("  * ") == 2, "one bullet per missing kind, both present"

    def test_three_way_split_reports_all_three_causes(self, monkeypatch):
        """The full partition: refused here, present elsewhere, and absent — at once."""
        third = "2" * 40
        comments = "\n".join(
            [
                self._marker_kind(HEAD, "code-review", self.REFUSED_PROSE),
                self._marker_kind(third, "leaks"),
            ]
        )
        monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", "acme/pub")
        monkeypatch.setenv("_TEST_GH_SCHEDULED_COMMENTS", comments)
        # A third required kind nothing has ever posted for.
        monkeypatch.setenv("_TEST_REQUIRED_SCHEDULED_REVIEWS", "code-review,leaks")
        msg = _mod._check_scheduled_claude_reviewed_head("1", head_sha=HEAD, repo="acme/pub")
        assert msg and msg.count("  * ") == 2
        assert "code-review — 1 marker block(s) found" in msg
        assert "IS present at THIS head but was REFUSED" in msg
        assert f"accepted at a DIFFERENT head ({third[:12]})" in msg

    # -- shared: what ALL branches must still carry -----------------------------
    @pytest.mark.parametrize("which", ["stale", "empty", "refused"])
    def test_every_branch_gives_the_full_head_and_marker_grammar(self, monkeypatch, which):
        """Route 1 is unusable without the FULL 40-hex head; the summary line shows 12."""
        comments = {
            "stale": self._marker_at(OTHER_HEAD),
            "empty": "",
            "refused": self._marker_at(HEAD, self.REFUSED_PROSE),
        }[which]
        msg = self._block_msg(monkeypatch, comments)
        assert f"head={HEAD}" in msg, "the full 40-hex head must be quoted verbatim"
        assert "genesis-scheduled-review" in msg
        assert "kind=" in msg
        assert "scheduled-review override" in msg
        assert "leaks" in msg


SHORT_HEAD = HEAD[:8]


class TestAnUnusableMarkerIsNotReportedAsAbsent:
    """A marker BLOCK that is present but does not parse must not read as "nobody
    posted anything".

    MEASURED on a live PR, 2026-08-29. A leaks marker was posted whose machine
    field carried an ABBREVIATED head (8 hex, not 40). ``_SCHEDULED_REVIEW_HEAD_RE``
    requires the full 40, so the block matched, the head did not, and the marker was
    dropped before it reached EITHER map. The gate then printed ``present: none`` and
    routed the kind into ABSENT -- whose advice is that a routine "may still be in
    flight, and waiting IS the right move". No amount of waiting could clear it; the
    marker needed re-posting. The advice was not merely unhelpful, it was the exact
    opposite of the remedy.

    The partition this extends already documents THREE causes and calls itself total.
    It is total over markers that PARSE. The parse discards a block before the
    partition can see it, which is the same "decided from part of what had been read"
    shape the function's own comment says three prior findings had -- one level up,
    in the scan rather than in the branching.

    Every test here asserts what its branch advises AND that it does not carry the
    absent-branch advice, matching the convention above: a reworded regression that
    flips the guidance fails instead of sliding through on surviving substrings.
    """

    @staticmethod
    def _row(body, *, login="owner", author_association="OWNER", state=None):
        row = {"login": login, "author_association": author_association, "body": body}
        if state is not None:
            row["state"] = state
        return json.dumps(row)

    def _block_msg(self, monkeypatch, comments):
        monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", "acme/pub")
        monkeypatch.setenv("_TEST_GH_SCHEDULED_COMMENTS", comments)
        monkeypatch.setenv("_TEST_REQUIRED_SCHEDULED_REVIEWS", "leaks")
        msg = _mod._check_scheduled_claude_reviewed_head("1", head_sha=HEAD, repo="acme/pub")
        assert msg, "a head without an ACCEPTED marker must still block"
        return msg

    def test_an_abbreviated_head_is_reported_rather_than_treated_as_absent(self, monkeypatch):
        """The measured case: the operator did post one, and needs to know.

        Asserts the SUBSTANCE rather than a keyword. The first version matched on the
        word "unusable" and broke when the wording changed, even though the behaviour
        it cared about was intact -- a test that fails on a synonym is measuring the
        sentence, not the property. What has to hold is that the malformed value is
        shown and that the message actively denies the reading it used to give.
        """
        body = f"scan done.\n<!-- genesis-scheduled-review: head={SHORT_HEAD} kind=leaks -->"
        msg = self._block_msg(monkeypatch, self._row(body))
        assert f"'{SHORT_HEAD}'" in msg, "the offending value must be quoted back"
        assert "none of which counts at the current head" in msg, (
            "the report must state that a block was FOUND, which is the reading that "
            "used to be replaced by 'nothing was posted, wait'"
        )
        assert "may still be in flight" not in msg.lower(), (
            "an owner block exists, so the routine has evidently run; waiting cannot help"
        )

    def test_an_abbreviated_head_does_not_advise_waiting(self, monkeypatch):
        """The failure this exists to prevent -- and the one that actually happened."""
        body = f"scan done.\n<!-- genesis-scheduled-review: head={SHORT_HEAD} kind=leaks -->"
        msg = self._block_msg(monkeypatch, self._row(body)).lower()
        assert "may still be in flight" not in msg
        assert "waiting is the right move" not in msg

    def test_the_offending_value_is_quoted_so_the_typo_is_visible(self, monkeypatch):
        """Naming the cause without showing the value leaves the operator guessing
        which of several markers on a long thread is the broken one.

        Asserts the QUOTED form. A bare `SHORT_HEAD in msg` passes on the unfixed
        code, because the abbreviated head is by construction a PREFIX of the full
        head the closing grammar line already prints — so the substring is present
        whether or not this branch exists. Verify-RED caught it: this test went green
        before the fix was written.
        """
        body = f"scan done.\n<!-- genesis-scheduled-review: head={SHORT_HEAD} kind=leaks -->"
        msg = self._block_msg(monkeypatch, self._row(body))
        assert f"'{SHORT_HEAD}'" in msg, (
            "the malformed head must be quoted, so it is distinguishable from the "
            f"full head this message also prints: {msg}"
        )

    def test_a_marker_with_no_kind_is_reported_but_claims_no_kind(self, monkeypatch):
        """Reported, yes. Attributed to a required review, no.

        REWRITTEN, and worth saying why rather than quietly relaxing it. The first
        version asserted this block produced an "unusable" bullet AND suppressed the
        waiting guidance. Both were wrong, and review caught it: a block naming no
        kind cannot be credited to any particular review, so attaching it to `leaks`
        would have told the owner to post a leak marker on the strength of a block
        that never mentioned leaks -- and a hand-written marker satisfies the one
        gate this repository calls irreducible.

        The corrected behaviour reports the block as UNSCOPED and leaves every
        unidentified kind in its own true state. Here nothing else has been posted
        for `leaks`, so its true state is absent, and absent legitimately carries the
        in-flight guidance. The assertion that used to forbid that wording was
        encoding the bug.
        """
        body = f"scan done.\n<!-- genesis-scheduled-review: head={HEAD} -->"
        msg = self._block_msg(monkeypatch, self._row(body)).lower()
        assert "unscoped" in msg, "a block that names no kind must still be reported"
        assert "leaks — a marker block is present" not in msg, (
            "the kindless block was credited to leaks; following that guidance would "
            "satisfy the irreducible gate with no leak review behind it"
        )

    def test_a_marker_from_a_non_owner_is_reported_not_silently_dropped(self, monkeypatch):
        """Untrusted is the CORRECT verdict; silent is not. Someone posted a marker.

        Asserts the AUTHOR is named, not merely that the word "owner" appears: the
        block message's closing grammar line already says "by the repo OWNER" on every
        path, so `"owner" in msg` is true whether or not this branch exists. That is
        the assertion-also-true-on-the-success-path shape, and it was the first draft
        of this very test.

        REWRITTEN, and the reason is recorded rather than the line quietly relaxed.
        This test used to ALSO assert the waiting guidance was suppressed. That is the
        same defect a sibling test on this class had already been rewritten to remove:
        `test_a_marker_with_no_kind_is_reported_but_claims_no_kind` records that a block
        which cannot be credited "leaves every unidentified kind in its own true state",
        and that "absent legitimately carries the in-flight guidance. The assertion that
        used to forbid that wording was encoding the bug." An untrusted block is that
        same shape reached by a different route — it says who posted it, and nothing
        whatever about whether a review has run. On a PUBLIC repository the old
        behaviour meant one comment from any account deleted the guidance a freshly
        opened PR needs, which is the branch that exists to stop an operator reaching
        for an override on the irreducible gate.
        """
        body = f"scan done.\n<!-- genesis-scheduled-review: head={HEAD} kind=leaks -->"
        msg = self._block_msg(
            monkeypatch, self._row(body, login="drive-by", author_association="CONTRIBUTOR")
        )
        assert "drive-by" in msg, "the untrusted author must be named"
        assert "may still be in flight" in msg.lower(), (
            "an untrusted block consumed the kind's true state; nothing trustworthy has "
            f"run for leaks, so the waiting guidance must survive:\n{msg}"
        )

    def test_a_marker_in_a_dismissed_review_is_reported(self, monkeypatch):
        """Corrected twice, and the second correction is the honest one.

        First form: waiting guidance suppressed (the dismissed block "won"). Then
        rewritten to keep the guidance, on the argument that a dismissed review says
        nothing about whether anything ran. That argument was wrong: it is an OWNER-
        authored review at this head, which is direct evidence the owner's routine ran.
        The inventory lists the dismissed block; the in-flight note is keyed on owner
        evidence, so it is correctly absent here and correctly present for a stranger's
        block (test below).
        """
        body = f"scan done.\n<!-- genesis-scheduled-review: head={HEAD} kind=leaks -->"
        msg = self._block_msg(monkeypatch, self._row(body, state="DISMISSED")).lower()
        assert "dismissed" in msg
        assert "may still be in flight" not in msg, (
            "an OWNER's dismissed review is evidence the owner's routine already ran at "
            f"this head; waiting for it cannot help:\n{msg}"
        )

    def test_a_GENUINELY_absent_marker_still_advises_waiting(self, monkeypatch):
        """CONTROL. Without this, an implementation that called EVERYTHING unusable
        would pass every assertion above while destroying the one case where patience
        is the correct answer -- the exact regression the three-way partition was
        built to prevent."""
        msg = self._block_msg(monkeypatch, "").lower()
        assert "may still be in flight" in msg
        assert "waiting is the right move" in msg

    def test_prose_mentioning_the_marker_without_one_is_still_absent(self, monkeypatch):
        """CONTROL. A comment that TALKS about markers is not a marker; only a real
        block counts, or every review conversation would read as an unusable marker."""
        msg = self._block_msg(
            monkeypatch, self._row("I will post the genesis-scheduled-review marker shortly.")
        ).lower()
        assert "may still be in flight" in msg


BLOCKING_PROSE = "[P1] a real finding that has not been resolved"


class TestAnUnusableMarkerRemedyMatchesItsCause:
    """Naming a marker unusable is only half the job; the REMEDY has to match WHY.

    The first version of this feature had one remedy -- "re-post the marker" -- and
    applied it to every cause. That is right for exactly one of them. For the rest it
    tells the owner to hand-write an attestation for a review that never ran, never
    finished, or ran and BLOCKED. Following it would satisfy the gate the repository
    calls irreducible without the scan behind it ever happening. A diagnostic that
    makes the message more informative and the outcome less safe is a bad trade, and
    that is what review found here.

    So the causes split in two:
      GRAMMAR ONLY -- the owner posted it, the body is clean, only the marker text is
        malformed. A trusted clean review really did happen. Re-post it.
      NO TRUSTED CLEAN REVIEW -- posted by someone else, carried by a dismissed
        review, or carrying a blocking finding. Minting a marker here would be a lie.
        Run the review; resolve the finding.
    """

    BLOCKING = BLOCKING_PROSE

    @staticmethod
    def _row(body, *, login="owner", author_association="OWNER", state=None):
        row = {"login": login, "author_association": author_association, "body": body}
        if state is not None:
            row["state"] = state
        return json.dumps(row)

    @staticmethod
    def _marker(head=HEAD, kind="leaks"):
        parts = [f"head={head}"] if head else []
        if kind:
            parts.append(f"kind={kind}")
        return "<!-- genesis-scheduled-review: " + " ".join(parts) + " -->"

    def _msg(self, monkeypatch, comments, required="leaks", repo="acme/pub"):
        monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", "acme/pub")
        monkeypatch.setenv("_TEST_GH_SCHEDULED_COMMENTS", comments)
        monkeypatch.setenv("_TEST_REQUIRED_SCHEDULED_REVIEWS", required)
        msg = _mod._check_scheduled_claude_reviewed_head("1", head_sha=HEAD, repo=repo)
        assert msg, "a head without an ACCEPTED marker must still block"
        return msg

    # ---- P1: a block naming no kind must not claim a required one ----------
    def test_a_kindless_block_does_not_claim_the_irreducible_kind(self, monkeypatch):
        """Otherwise the guidance invites minting a leak attestation that nothing ran."""
        body = "scan done.\n" + self._marker(kind=None)
        msg = self._msg(monkeypatch, self._row(body), required="code-review,leaks")
        assert "unscoped" in msg.lower() or "does not say which" in msg.lower(), msg
        assert "leaks — a marker block IS present" not in msg, (
            "a block naming no kind was attributed to leaks; following that guidance "
            "would satisfy the irreducible gate with no leak review"
        )

    # ---- P1: untrusted causes must not be answered with "re-post it" -------
    def test_a_non_owner_marker_is_not_answered_by_minting_one(self, monkeypatch):
        body = "scan done.\n" + self._marker()
        msg = self._msg(
            monkeypatch, self._row(body, login="drive-by", author_association="CONTRIBUTOR")
        )
        assert "drive-by" in msg, "the untrusted author must be named"
        assert "--emit-marker" not in msg, (
            "the emitter mints an attestation and performs no review; offering it here "
            "turns an untrusted marker into a passing gate"
        )

    def test_a_dismissed_review_is_not_answered_by_minting_one(self, monkeypatch):
        body = "scan done.\n" + self._marker()
        msg = self._msg(monkeypatch, self._row(body, state="DISMISSED"))
        assert "dismissed" in msg.lower()
        assert "--emit-marker" not in msg

    def test_a_blocking_body_with_a_malformed_marker_keeps_its_verdict(self, monkeypatch):
        """The sharpest case: a real finding, plus a typo, must not become a typo."""
        body = f"{self.BLOCKING}\n" + self._marker(head=HEAD[:8])
        msg = self._msg(monkeypatch, self._row(body))
        assert "blocking" in msg.lower(), msg
        assert "--emit-marker" not in msg, (
            "re-posting a clean marker over an unresolved blocking finding makes the "
            "gate pass while the finding stands"
        )

    # ---- THE INVARIANT that makes this whole class impossible --------------
    @pytest.mark.parametrize(
        "label,row_kwargs,body_prefix,marker_kwargs",
        [
            ("grammar only", {}, "scan done, all clean.", {"head": HEAD[:8]}),
            ("non-owner", {"login": "drive-by", "author_association": "CONTRIBUTOR"}, "x.", {}),
            ("dismissed", {"state": "DISMISSED"}, "x.", {}),
            ("blocking body", {}, BLOCKING_PROSE, {"head": HEAD[:8]}),
            ("no kind", {}, "x.", {"kind": None}),
            ("wrong kind", {}, "x.", {"head": HEAD[:8], "kind": "code-review"}),
        ],
    )
    def test_no_cause_is_ever_answered_with_a_way_to_mint_a_marker(
        self, monkeypatch, label, row_kwargs, body_prefix, marker_kwargs
    ):
        """The structural guarantee, replacing a remedy that kept being wrong.

        Six of six blocker-class findings on the first version of this feature were
        in its ADVICE and none in its observations, because the advice had to know
        whether a trusted clean review existed and each branch decided that for
        itself. A gate that explains how to write its own attestation is a gate
        explaining how to get past itself.

        So the message reports and prescribes nothing, and this asserts it for EVERY
        cause rather than for the ones review happened to reach. A future branch that
        reintroduces advice fails here instead of shipping and being found later.
        """
        body = body_prefix + "\n" + self._marker(**marker_kwargs)
        msg = self._msg(monkeypatch, self._row(body, **row_kwargs))
        assert "--emit-marker" not in msg, f"{label}: offered a way to mint a marker"
        assert "re-post" not in msg.lower(), f"{label}: prescribed a remedy"

    def test_the_report_still_names_the_cause(self, monkeypatch):
        """CONTROL. Removing the advice must not remove the diagnosis -- an
        implementation that said nothing at all would satisfy every assertion above
        while restoring the exact silence this change was written to end."""
        body = "scan done, all clean.\n" + self._marker(head=HEAD[:8])
        msg = self._msg(monkeypatch, self._row(body))
        assert f"'{HEAD[:8]}'" in msg, "the malformed value must still be quoted"
        assert "could not be counted" in msg
        assert "none of which counts at the current head" in msg

    def test_a_block_naming_an_unrequired_kind_is_still_reported(self, monkeypatch):
        """A near-miss kind is the case that narrowing to named kinds broke: it
        matched the grammar, so it was not malformed-by-field, but it belonged to no
        required review, so it fell out of every group and the message went back to
        claiming nothing had been posted."""
        body = "scan done.\n" + self._marker(head=HEAD[:8], kind="code-review")
        msg = self._msg(monkeypatch, self._row(body), required="leaks")
        assert "unscoped" in msg.lower(), msg
        assert f"'{HEAD[:8]}'" in msg

    # ---- P2: a pending review is in-flight, not unusable -------------------
    def test_a_pending_review_at_head_is_listed_as_unpublished(self, monkeypatch):
        """REWRITTEN from "keeps the waiting guidance". A draft naming the current
        head used to be dropped so the generic in-flight note would stand in for it;
        the inventory lists it as its own row, which says the same thing precisely:
        unpublished, current head, counts once submitted."""
        body = "scan done.\n" + self._marker()
        msg = self._msg(monkeypatch, self._row(body, state="PENDING"))
        assert "PENDING (unpublished) review naming the current head" in msg, msg

    # ---- a current malformed marker is shown BESIDE stale history ----------
    def test_a_current_unusable_marker_is_shown_beside_stale_history(self, monkeypatch):
        """RENAMED from "...outranks a stale valid one". It never asserted the stale
        row was hidden, only that the current typo was shown -- and under the inventory
        both are shown. The name said precedence; the assertion never did."""
        rows = "\n".join(
            [
                self._row("older run.\n" + self._marker(head=OTHER_HEAD)),
                self._row("current run.\n" + self._marker(head=HEAD[:8])),
            ]
        )
        msg = self._msg(monkeypatch, rows)
        assert f"'{HEAD[:8]}'" in msg, "the malformed CURRENT marker must be shown"
        assert OTHER_HEAD[:12] in msg, "and so must the stale history -- nothing outranks"

    # ---- P2: show the detail that belongs to THIS group -------------------
    def test_the_detail_shown_belongs_to_the_kind_being_explained(self, monkeypatch):
        """Truncating the global list first hid the one value that mattered."""
        noise = [
            self._row(f"run {i}.\n" + self._marker(head=HEAD[:8], kind="code-review"))
            for i in range(4)
        ]
        rows = "\n".join([*noise, self._row("leaks run.\n" + self._marker(head=HEAD[:6]))])
        msg = self._msg(monkeypatch, rows, required="leaks")
        assert f"'{HEAD[:6]}'" in msg, (
            "the leaks bullet showed four unrelated code-review reasons and hid its own"
        )


class TestEveryMarkerFormIsAccountedFor:
    """The remaining shape of this feature's defects: a marker form the
    classification does not cover falls back to "nothing was posted".

    That fallback is the original bug. Each case below is a form that reached it
    by a different route -- one parsed too well to be called malformed, one was
    dropped for its review state, one was filtered against the wrong set. They are
    fixed together because they are one class; fixing the reported subset would
    leave the unreported one for the next round.
    """

    @staticmethod
    def _row(body, **kw):
        row = {"login": "owner", "author_association": "OWNER", "body": body}
        row.update(kw)
        return json.dumps(row)

    @staticmethod
    def _marker(head=HEAD, kind="leaks"):
        parts = ([f"head={head}"] if head else []) + ([f"kind={kind}"] if kind else [])
        return "<!-- genesis-scheduled-review: " + " ".join(parts) + " -->"

    def _msg(self, monkeypatch, comments, required="leaks"):
        monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", "acme/pub")
        monkeypatch.setenv("_TEST_GH_SCHEDULED_COMMENTS", comments)
        monkeypatch.setenv("_TEST_REQUIRED_SCHEDULED_REVIEWS", required)
        return _mod._check_scheduled_claude_reviewed_head("1", head_sha=HEAD, repo="acme/pub")

    def test_a_wellformed_marker_naming_an_unknown_kind_is_visible(self, monkeypatch):
        """Parses perfectly, names a review nothing knows about (a singular typo).

        It went into the accepted map under its own key, matched no required kind,
        and so vanished -- the message said no marker existed at any head while the
        block sat plainly in the thread. Being well-formed was exactly why it hid.
        """
        msg = self._msg(monkeypatch, self._row("scan done.\n" + self._marker(kind="leak")))
        assert msg, "an unknown kind satisfies nothing, so this must still block"
        assert "leak" in msg and "not a known scheduled" in msg, msg

    def test_an_unknown_kind_is_NOT_attributed_to_the_kind_it_resembles(self, monkeypatch):
        """DELIBERATELY not taken from review, and the reason is a prior finding.

        Review asked that a near-miss kind also stop the required review from
        advising that waiting may help. Doing that means deciding the block was
        MEANT for that review -- and an earlier finding on this same PR was that an
        unattributable block must never claim a required kind, precisely because a
        claimed kind steers the reader toward posting a marker for a review nothing
        vouches for. The two cannot both be satisfied without guessing intent.

        Resolved toward the side with the security consequence: report both facts
        and let the reader join them. The message says a block naming an unknown
        review exists, and separately that the required review has no marker. Both
        are true; neither asserts what the author meant.
        """
        msg = self._msg(monkeypatch, self._row("scan done.\n" + self._marker(kind="leak")))
        assert "not a known scheduled" in msg, "the block must be visible"
        assert "leaks — no marker block found" in msg, (
            "attributing the near-miss to the required kind is the guess a prior "
            "finding forbade; the required kind's own state is that none was posted"
        )

    def test_a_duplicate_for_an_ALREADY_SATISFIED_kind_is_not_called_unscoped(
        self, monkeypatch
    ):
        """The bullet contradicted the summary line two rows above it."""
        rows = "\n".join(
            [
                self._row("clean run.\nVERDICT: PASS\n" + self._marker(kind="leaks")),
                self._row("dup.\n" + self._marker(head=HEAD[:8], kind="leaks")),
            ]
        )
        msg = self._msg(monkeypatch, rows, required="code-review,leaks")
        assert msg, "code-review is still missing, so this blocks"
        assert "present: leaks" in msg, "leaks IS satisfied and the summary says so"
        assert "unscoped" not in msg.lower(), (
            "a duplicate for a SATISFIED required kind was reported as naming no "
            f"required kind, contradicting the summary line above it:\n{msg}"
        )

    def test_a_pending_review_with_a_STALE_marker_does_not_advise_waiting(
        self, monkeypatch
    ):
        """Submitting a draft cannot help when its marker names an older commit."""
        msg = self._msg(
            monkeypatch,
            self._row("draft.\n" + self._marker(head=OTHER_HEAD), state="PENDING"),
        )
        assert msg
        assert "may still be in flight" not in msg.lower(), (
            "waiting was advised for a draft that is stale whenever it is submitted"
        )

    def test_a_pending_review_at_the_CURRENT_head_is_listed_as_unpublished(self, monkeypatch):
        """Was the CONTROL asserting the generic in-flight note. REWRITTEN: this was
        the last silent drop in the scan -- a current-head draft was `continue`d so the
        generic note would cover it, which contradicts an inventory that promises to
        list every block. The row is the precise form of "in flight": it names the
        draft, the head, and that submission is what makes it count. The stale-draft
        test above still discriminates: its row says submission would NOT help."""
        msg = self._msg(
            monkeypatch, self._row("draft.\n" + self._marker(head=HEAD), state="PENDING")
        )
        assert msg
        assert "PENDING (unpublished) review naming the current head" in msg, msg
        assert "once submitted it is read like any other block" in msg, msg
        assert "may still be in flight" not in msg.lower(), (
            "the generic note beside the specific row would say the same thing twice"
        )

    def test_a_block_with_BOTH_fields_malformed_reports_both(self, monkeypatch):
        """`head=abc kind=leaks/failed`: the old if/else reported the short sha only and
        hid the suffix saying the run FAILED -- one repair cycle per hidden field."""
        msg = self._msg(
            monkeypatch,
            self._row("run failed.\n<!-- genesis-scheduled-review: head=abc kind=leaks/failed -->"),
        )
        assert msg
        assert "'abc'" in msg and "'leaks/failed'" in msg, msg
        assert "did NOT complete cleanly" in msg, msg


class TestTheReportReadsEveryFieldPermissively:
    """One class behind several defects: the GATE's strict grammar was reused to answer
    a REPORTING question, so a REFUSED value became indistinguishable from an ABSENT
    one and the message asserted things that were false.

    This change had already solved that once -- on the head axis, with a permissive
    second read used only for the message. It did not generalise, and every remaining
    field reproduced the defect on its own axis:

      * head  -- had the permissive read, but still called a wrong-CASE 40-hex head
                 "not a full 40-hex commit sha", sending the operator to recount 40
                 characters and find nothing wrong
      * kind  -- had no permissive read, so `kind=leaks/failed` (a form the strict
                 grammar's own comment anticipates) was reported as carrying no kind
                 field at all, and the kind then fell to "waiting IS the right move"
                 for a routine that had run AND FAILED
      * trust -- the fixable/not-fixable flag was computed at every call site and then
                 discarded, so an UNTRUSTED block could suppress trusted evidence

    Each test asserts the honest statement AND denies the false one, so a regression
    that drops the permissive read fails instead of sliding through on a substring.
    """

    @staticmethod
    def _row(body, *, login="owner", author_association="OWNER", **kw):
        row = {"login": login, "author_association": author_association, "body": body}
        row.update(kw)
        return json.dumps(row)

    @staticmethod
    def _marker(head=HEAD, kind="leaks"):
        parts = ([f"head={head}"] if head else []) + ([f"kind={kind}"] if kind else [])
        return "<!-- genesis-scheduled-review: " + " ".join(parts) + " -->"

    def _msg(self, monkeypatch, comments, required="leaks"):
        monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", "acme/pub")
        monkeypatch.setenv("_TEST_GH_SCHEDULED_COMMENTS", comments)
        monkeypatch.setenv("_TEST_REQUIRED_SCHEDULED_REVIEWS", required)
        return _mod._check_scheduled_claude_reviewed_head("1", head_sha=HEAD, repo="acme/pub")

    def test_a_status_suffixed_kind_is_not_reported_as_a_missing_field(self, monkeypatch):
        """`kind=leaks/failed` is refused by the gate -- correctly -- but it IS there.

        The strict expression's own comment names this exact form as the thing the
        whitespace terminator exists to reject, so it is an anticipated shape rather
        than a hypothetical. Reporting it as "carries no kind= field" is simply false.
        """
        msg = self._msg(monkeypatch, self._row("run failed.\n" + self._marker(kind="leaks/failed")))
        assert msg, "a failed run satisfies nothing, so this must still block"
        assert "'leaks/failed'" in msg, f"the value the operator wrote must be quoted:\n{msg}"
        assert "carries no kind= field" not in msg, (
            f"the block DOES carry a kind= field; the gate merely refused it:\n{msg}"
        )

    def test_a_status_suffixed_value_says_what_the_suffix_MEANS(self, monkeypatch):
        """Naming only the grammar problem is an instruction to strip the suffix.

        A reader who follows "its kind is not a bare review name" produces a
        well-formed marker attesting to a run that reported its own FAILURE, on the
        gate this repository calls irreducible. The message must therefore say what
        the suffix means, not merely that the grammar refused it.

        Both fields reach this branch by different routes and both are asserted here:
        fixing only the one a review happened to name is how this class recurs.
        """
        for value, mk in (
            ("leaks/failed", lambda: self._marker(kind="leaks/failed")),
            (f"{HEAD}/failed", lambda: self._marker(head=f"{HEAD}/failed")),
        ):
            msg = self._msg(monkeypatch, self._row("run failed.\n" + mk()))
            assert msg, value
            assert f"'{value}'" in msg, f"{value}: the operator's own text must be quoted:\n{msg}"
            assert "did NOT complete cleanly" in msg, (
                f"{value}: the message named the grammar problem only, which reads as "
                f"'strip the suffix' and yields a marker vouching for a failed run:\n{msg}"
            )

    def test_a_refused_value_is_credited_to_no_review(self, monkeypatch):
        """CONTROL for the reverted attribution, and it is the load-bearing one.

        An earlier revision read `leaks/failed` as naming `leaks`, on the reasoning
        that it says so unambiguously. That let a FAILED run occupy the kind and, via
        the state rule, suppress the bullet reporting a real review on an earlier
        commit — so a failed run outranked history that an untrusted stranger's marker
        was not allowed to outrank. A value the strict grammar refuses now names
        nothing, and `leaks` keeps its own true state.

        Asserted for a value whose stem IS a real kind (`leaks/failed`), because that
        is the one an attributing implementation would credit; a near-miss stem would
        pass on both implementations and prove nothing.
        """
        msg = self._msg(monkeypatch, self._row("run failed.\n" + self._marker(kind="leaks/failed")))
        assert msg
        assert "'leaks/failed'" in msg, f"the block must still be REPORTED:\n{msg}"
        assert "may still be in flight" in msg.lower(), (
            "a refused value was credited to the review it names; leaks has no usable "
            f"marker and must keep its own state:\n{msg}"
        )

    def test_an_uppercase_head_is_reported_as_case_not_as_length(self, monkeypatch):
        """40 uppercase hex IS full length. Telling that operator it is not sends them
        to count characters, find 40, and learn nothing about the real cause."""
        msg = self._msg(monkeypatch, self._row("scan done.\n" + self._marker(head=HEAD.upper())))
        assert msg
        assert "lowercase" in msg, f"the real cause is case, and must be named:\n{msg}"
        assert "is not a full 40-hex commit sha" not in msg, (
            f"the head IS full length; only its case is wrong:\n{msg}"
        )

    def test_an_untrusted_block_does_not_erase_the_older_head_evidence(self, monkeypatch):
        """On a PUBLIC repo any account can post a marker naming the current head.

        Doing so used to delete the "a routine ran on an older commit" bullet -- the
        one fact telling the operator a review had ever happened. The verdict never
        moved (an untrusted marker satisfies nothing); the report an operator acts on
        did, and it lost the actionable half.
        """
        rows = "\n".join(
            [
                self._row("older run.\n" + self._marker(head=OTHER_HEAD)),
                self._row(
                    "scan done.\n" + self._marker(head=HEAD),
                    login="drive-by",
                    author_association="CONTRIBUTOR",
                ),
            ]
        )
        msg = self._msg(monkeypatch, rows)
        assert msg
        assert "drive-by" in msg, f"the untrusted block must still be reported:\n{msg}"
        assert OTHER_HEAD[:12] in msg, (
            f"an untrusted commenter erased the trusted older-head evidence:\n{msg}"
        )

    def test_a_dismissed_review_does_not_erase_the_older_head_evidence(self, monkeypatch):
        """Same mechanism, reached by review STATE rather than by authorship -- which
        is why it is fixed on the flag both share rather than at either site."""
        rows = "\n".join(
            [
                self._row("older run.\n" + self._marker(head=OTHER_HEAD)),
                self._row("scan done.\n" + self._marker(head=HEAD), state="DISMISSED"),
            ]
        )
        msg = self._msg(monkeypatch, rows)
        assert msg
        assert "dismissed" in msg.lower(), f"the dismissed block must be reported:\n{msg}"
        assert OTHER_HEAD[:12] in msg, (
            f"a dismissed review erased the trusted older-head evidence:\n{msg}"
        )

    def test_an_untrusted_block_does_not_erase_the_ABSENT_guidance(self, monkeypatch):
        """The same rule on its OTHER consuming branch, and the reason it is one rule.

        Gating only the history branch left this one open: on a freshly-opened PR where
        the routine genuinely has not run, a single comment from any account deleted
        "nothing has run yet, waiting is right" — the branch whose whole purpose is to
        stop an operator reaching for an override on the irreducible gate. On a public
        repository the trigger is one comment from anybody.
        """
        msg = self._msg(
            monkeypatch,
            self._row(
                self._marker(head=HEAD), login="drive-by", author_association="CONTRIBUTOR"
            ),
        )
        assert msg
        assert "drive-by" in msg, f"the untrusted block must still be reported:\n{msg}"
        assert "may still be in flight" in msg.lower(), (
            "an untrusted comment consumed the kind's true state and deleted the "
            f"waiting guidance a fresh PR needs:\n{msg}"
        )

    def test_every_block_for_a_kind_is_listed_and_nothing_outranks_anything(self, monkeypatch):
        """The inventory invariant, on the scenario that ended the previous design.

        A REFUSED marker at an older head — its body carries a real [P1] — and the
        owner's truncated marker at the current head. Under the partition, the typo
        "won" and the [P1] vanished; the message then told the operator their sha was
        short, and the layout handed them the full current head to fix it with. Doing
        so mints a clean attestation at head while a leak finding stands unresolved on
        the older commit. Both rows must be present; the count must say two.
        """
        rows = "\n".join(
            [
                self._row("[P1] a real leak finding\n" + self._marker(head=OTHER_HEAD)),
                self._row("scan done.\n" + self._marker(head=HEAD[:8])),
            ]
        )
        msg = self._msg(monkeypatch, rows)
        assert msg
        assert "leaks — 2 marker block(s) found" in msg, msg
        assert f"REFUSED at a DIFFERENT head ({OTHER_HEAD[:12]})" in msg, msg
        assert f"'{HEAD[:8]}'" in msg, msg

    def test_an_empty_field_value_is_not_reported_as_a_missing_field(self, monkeypatch):
        """`head=` with no value is the single most likely producer fault (an
        uninterpolated variable). It was reported as "carries no head= field", which
        is the REFUSED-vs-ABSENT confusion this file forbids, at the empty-value cell."""
        for block, needle in (
            ("<!-- genesis-scheduled-review: head= kind=leaks -->", "head= field is present but EMPTY"),
            (f"<!-- genesis-scheduled-review: head={HEAD} kind= -->", "kind= field is present but EMPTY"),
        ):
            msg = self._msg(monkeypatch, self._row("scan.\n" + block))
            assert msg, block
            assert needle in msg, f"{block}\n{msg}"
            assert "carries no" not in msg, f"the field IS present:\n{msg}"
class TestARefusalAtHeadIsNotLaunderedByAPlainRepost:
    """PRE-EXISTING gate defect on the irreducible review, surfaced by adversarial review.

    `not_clean` was computed PER ROW and each row chose its own map. So a second
    owner comment at the same head — same marker, ordinary prose, no verdict line —
    landed in `accepted` while the first row's [P1] sat in `rejected`, and the gate
    PASSED. Nothing about the finding had changed; the head was identical.

    The documented remedy for a refusal caused by prose is to re-post ending with an
    EXPLICIT clean-verdict line, and that must keep working (control below). So the
    rule is: at a head where this kind was refused, a later marker counts only if its
    body carries an explicit clean verdict. A plain re-post is not an override; a
    stated verdict is.
    """

    @staticmethod
    def _row(body):
        return json.dumps({"login": "owner", "author_association": "OWNER", "body": body})

    @staticmethod
    def _marker(head=HEAD):
        return f"<!-- genesis-scheduled-review: head={head} kind=leaks -->"

    def _gate(self, monkeypatch, rows):
        monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", "acme/pub")
        monkeypatch.setenv("_TEST_GH_SCHEDULED_COMMENTS", "\n".join(rows))
        monkeypatch.setenv("_TEST_REQUIRED_SCHEDULED_REVIEWS", "leaks")
        return _mod._check_scheduled_claude_reviewed_head("1", head_sha=HEAD, repo="acme/pub")

    def test_a_plain_repost_does_not_override_a_refusal_at_the_same_head(self, monkeypatch):
        msg = self._gate(
            monkeypatch,
            [
                self._row("[P1] a real leak finding\n" + self._marker()),
                self._row("scan done.\n" + self._marker()),
            ],
        )
        assert msg, "a [P1] at this head was laundered by a plain re-post of the marker"
        assert "IS present at THIS head but was REFUSED" in msg, msg

    def test_order_does_not_matter(self, monkeypatch):
        """The refusal may arrive AFTER the plain marker (a routine posting its finding
        late); the outcome must be the same."""
        msg = self._gate(
            monkeypatch,
            [
                self._row("scan done.\n" + self._marker()),
                self._row("[P1] a real leak finding\n" + self._marker()),
            ],
        )
        assert msg, "a later [P1] at this head was ignored because a plain marker came first"

    def test_an_explicit_clean_verdict_still_overrides(self, monkeypatch):
        """CONTROL: the documented remedy. Without it, an implementation that made every
        refusal permanent would pass the tests above while breaking the one documented
        way to clear a prose-tripped refusal."""
        msg = self._gate(
            monkeypatch,
            [
                self._row("The config value is not a hard block.\n" + self._marker()),
                self._row("Re-reviewed.\nVERDICT: PASS\n" + self._marker()),
            ],
        )
        assert msg is None, f"an explicit verdict line must still clear a refusal:\n{msg}"

    def test_a_refusal_at_another_head_does_not_taint_this_one(self, monkeypatch):
        """CONTROL: scoping. A [P1] on an OLDER commit is exactly what a new commit
        fixes; a clean marker at the NEW head must count."""
        msg = self._gate(
            monkeypatch,
            [
                self._row("[P1] finding on the old commit\n" + self._marker(head=OTHER_HEAD)),
                self._row("scan done.\nVERDICT: PASS\n" + self._marker()),
            ],
        )
        assert msg is None, f"a refusal at a different head must not block this one:\n{msg}"

    # ---- the rule is CHRONOLOGICAL: the owner's latest decisive statement governs ----
    def test_a_LATER_refusal_overrides_an_earlier_clean_verdict(self, monkeypatch):
        """A clean verdict, then a re-run that posts a [P1] at the same head. The
        newer finding is unresolved; a set-based reconcile that let any explicit
        clean verdict win regardless of order passed the gate here."""
        msg = self._gate(
            monkeypatch,
            [
                self._row("Re-reviewed.\nVERDICT: PASS\n" + self._marker()),
                self._row("[P1] a finding the re-run found\n" + self._marker()),
            ],
        )
        assert msg, "a later [P1] at this head was overridden by an EARLIER clean verdict"
        assert "IS present at THIS head but was REFUSED" in msg, msg

    def test_a_plain_repost_after_a_clean_verdict_is_still_accepted(self, monkeypatch):
        """CONTROL for chronology: plain rows are not decisive in either direction."""
        msg = self._gate(
            monkeypatch,
            [
                self._row("VERDICT: PASS\n" + self._marker()),
                self._row("scan done.\n" + self._marker()),
            ],
        )
        assert msg is None, msg

    def test_every_row_for_the_pair_stays_in_the_inventory(self, monkeypatch):
        """The verdict picks one statement; the report still lists all of them. A
        plain re-post that lost to a refusal, and a refusal that lost to a later
        verdict, must both be visible -- or the operator thinks a post never arrived."""
        msg = self._gate(
            monkeypatch,
            [
                self._row("[P1] a real leak finding\n" + self._marker()),
                self._row("scan done.\n" + self._marker()),
            ],
        )
        assert msg
        assert "leaks — 2 marker block(s) found" in msg, msg
        assert "a plain re-post at this head" in msg, msg


class TestNamingProblemsKeepTheBodyVerdict:
    @staticmethod
    def _row(body):
        return json.dumps({"login": "owner", "author_association": "OWNER", "body": body})

    def _msg(self, monkeypatch, body):
        monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", "acme/pub")
        monkeypatch.setenv("_TEST_GH_SCHEDULED_COMMENTS", self._row(body))
        monkeypatch.setenv("_TEST_REQUIRED_SCHEDULED_REVIEWS", "leaks")
        return _mod._check_scheduled_claude_reviewed_head("1", head_sha=HEAD, repo="acme/pub") or ""

    def test_an_unknown_kind_with_a_blocking_body_says_so(self, monkeypatch):
        """Reporting only the typo invites a corrected marker over an unresolved finding
        -- the malformed-field branch already keeps the verdict; this branch did not."""
        msg = self._msg(monkeypatch, f"[P1] a finding\n<!-- genesis-scheduled-review: head={HEAD} kind=leak -->")
        assert "not a known scheduled" in msg, msg
        assert "carrying a blocking finding" in msg, msg

    def test_an_uppercase_kind_is_diagnosed_as_case(self, monkeypatch):
        msg = self._msg(monkeypatch, f"scan.\n<!-- genesis-scheduled-review: head={HEAD} kind=LEAKS -->")
        assert "'LEAKS'" in msg and "not lowercase" in msg, msg
        assert "not a bare review name" not in msg, msg


class TestChronologyComesFromTimestampsNotFetchOrder:
    """Issue comments and review bodies are fetched from two endpoints and concatenated,
    so fetch order is not time order. With timestamps present, a review posted AFTER a
    comment must be read after it even though it arrives first in the list."""

    @staticmethod
    def _rows(p1_at, pass_at):
        m = f"<!-- genesis-scheduled-review: head={HEAD} kind=leaks -->"
        return "\n".join(
            [
                json.dumps({"login": "owner", "author_association": "OWNER",
                            "body": "[P1] found on re-run\n" + m, "created_at": p1_at}),
                json.dumps({"login": "owner", "author_association": "OWNER",
                            "body": "VERDICT: PASS\n" + m, "created_at": pass_at}),
            ]
        )

    def _gate(self, monkeypatch, rows):
        monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", "acme/pub")
        monkeypatch.setenv("_TEST_GH_SCHEDULED_COMMENTS", rows)
        monkeypatch.setenv("_TEST_REQUIRED_SCHEDULED_REVIEWS", "leaks")
        return _mod._check_scheduled_claude_reviewed_head("1", head_sha=HEAD, repo="acme/pub")

    def test_a_later_refusal_wins_even_when_it_is_listed_first(self, monkeypatch):
        msg = self._gate(monkeypatch, self._rows("2026-01-02T00:00:00Z", "2026-01-01T00:00:00Z"))
        assert msg, "the refusal is the later statement by timestamp and must govern"

    def test_the_reverse_order_passes(self, monkeypatch):
        """CONTROL: same rows, timestamps swapped -> the verdict is later and clears it."""
        assert self._gate(monkeypatch, self._rows("2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z")) is None

    def test_an_EDITED_older_comment_is_ordered_by_its_edit(self, monkeypatch):
        """Issue comments are editable. An owner can add a [P1] to an OLD comment after
        posting a later verdict; ordering by creation would let the verdict win over a
        finding that was in fact written after it. Rows carry `stamp` = last modification."""
        m = f"<!-- genesis-scheduled-review: head={HEAD} kind=leaks -->"
        rows = "\n".join(
            [
                json.dumps({"login": "owner", "author_association": "OWNER",
                            "body": "[P1] added on edit\n" + m,
                            "created_at": "2026-01-01T00:00:00Z", "stamp": "2026-01-03T00:00:00Z"}),
                json.dumps({"login": "owner", "author_association": "OWNER",
                            "body": "VERDICT: PASS\n" + m,
                            "created_at": "2026-01-02T00:00:00Z", "stamp": "2026-01-02T00:00:00Z"}),
            ]
        )
        assert self._gate(monkeypatch, rows), "an edited-in finding was ordered by creation and lost"

    def test_duplicate_statements_each_get_a_row(self, monkeypatch):
        """Two accepted owner markers for the same stale (head, kind) are two blocks;
        the verdict maps are sets and collapsed them into one row."""
        m = f"<!-- genesis-scheduled-review: head={OTHER_HEAD} kind=leaks -->"
        rows = "\n".join([json.dumps({"login": "owner", "author_association": "OWNER", "body": f"run {i}.\n" + m}) for i in range(2)])
        msg = self._gate(monkeypatch, rows)
        assert msg
        assert "leaks — 2 marker block(s) found" in msg, msg


class TestTiedTimestampsFailClosed:
    """Sorting is stable, so tied stamps keep fetch order (issue comments before
    reviews), which is not event order. Contradictory decisive statements that tie on
    a REAL timestamp are refused; rows without a stamp keep list order and cannot tie."""

    @staticmethod
    def _rows(p1_stamp, pass_stamp):
        m = f"<!-- genesis-scheduled-review: head={HEAD} kind=leaks -->"
        return "\n".join([
            json.dumps({"login": "owner", "author_association": "OWNER", "body": "[P1] found\n" + m, "stamp": p1_stamp}),
            json.dumps({"login": "owner", "author_association": "OWNER", "body": "VERDICT: PASS\n" + m, "stamp": pass_stamp, "state": "APPROVED"}),
        ])

    def _gate(self, monkeypatch, rows):
        monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", "acme/pub")
        monkeypatch.setenv("_TEST_GH_SCHEDULED_COMMENTS", rows)
        monkeypatch.setenv("_TEST_REQUIRED_SCHEDULED_REVIEWS", "leaks")
        return _mod._check_scheduled_claude_reviewed_head("1", head_sha=HEAD, repo="acme/pub")

    def test_a_tie_between_a_finding_and_a_verdict_is_refused(self, monkeypatch):
        T = "2026-01-01T00:00:00Z"
        assert self._gate(monkeypatch, self._rows(T, T)), "tied stamps resolved by fetch order and passed"

    def test_the_tie_is_reported_as_a_tie_not_as_supersession(self, monkeypatch):
        """Failing closed is right; describing it wrongly is not. On a tie the verdict IS
        present and NEITHER statement is later, so the ordinary refusal wording ("no
        clean-verdict line overrides it", "superseded by a LATER blocking finding") states
        two things that are false about this thread."""
        T = "2026-01-01T00:00:00Z"
        msg = self._gate(monkeypatch, self._rows(T, T))
        assert msg
        assert "SAME timestamp" in msg, msg
        assert "which came last cannot be established" in msg, msg
        assert "leaks — 2 marker block(s) found" in msg, "both blocks must still be rows"
        assert "an explicit clean verdict at this head" in msg, msg
        assert "a blocking finding at this head" in msg, msg
        assert "superseded by a LATER" not in msg, msg
        assert "no clean-verdict line overrides it" not in msg, msg

    def test_a_later_verdict_by_one_second_still_clears(self, monkeypatch):
        """CONTROL: the tie rule must not swallow a genuinely later verdict."""
        assert self._gate(monkeypatch, self._rows("2026-01-01T00:00:00Z", "2026-01-01T00:00:01Z")) is None

    def test_unstamped_rows_keep_list_order_and_do_not_tie(self, monkeypatch):
        """CONTROL for the seam: no stamps, [P1] then PASS in list order -> clears."""
        m = f"<!-- genesis-scheduled-review: head={HEAD} kind=leaks -->"
        rows = "\n".join([
            json.dumps({"login": "owner", "author_association": "OWNER", "body": "[P1] found\n" + m}),
            json.dumps({"login": "owner", "author_association": "OWNER", "body": "VERDICT: PASS\n" + m}),
        ])
        assert self._gate(monkeypatch, rows) is None


class TestEveryStatementIsCountedAndEveryUnscopedRowShown:
    @staticmethod
    def _row(body, **kw):
        d = {"login": "owner", "author_association": "OWNER", "body": body}
        d.update(kw)
        return json.dumps(d)

    def _msg(self, monkeypatch, rows):
        monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", "acme/pub")
        monkeypatch.setenv("_TEST_GH_SCHEDULED_COMMENTS", rows)
        monkeypatch.setenv("_TEST_REQUIRED_SCHEDULED_REVIEWS", "leaks")
        return _mod._check_scheduled_claude_reviewed_head("1", head_sha=HEAD, repo="acme/pub") or ""

    def test_two_refusals_a_verdict_and_a_plain_repost_at_a_stale_head_are_four_blocks(self, monkeypatch):
        m = f"<!-- genesis-scheduled-review: head={OTHER_HEAD} kind=leaks -->"
        rows = "\n".join([self._row("[P1] a\n" + m), self._row("[P1] b\n" + m), self._row("VERDICT: PASS\n" + m), self._row("scan.\n" + m)])
        msg = self._msg(monkeypatch, rows)
        assert "leaks — 4 marker block(s) found" in msg, msg
        assert msg.count("a refusal at this head, superseded") == 2, msg
        assert msg.count("a plain re-post at this head") == 1, msg

    def test_more_than_six_unscoped_blocks_are_all_listed(self, monkeypatch):
        rows = "\n".join(self._row(f"x{i}.\n<!-- genesis-scheduled-review: head={HEAD} kind=bogus{i} -->") for i in range(8))
        msg = self._msg(monkeypatch, rows)
        assert "more)" not in msg, msg
        assert all(f"kind='bogus{i}'" in msg for i in range(8)), msg


SPOKE = "2026-09-30T00:36:00Z"


def _node(
    body,
    *,
    login="chatgpt-codex-connector",
    kind="Bot",
    editor=None,
    created=SPOKE,
    edits=(),
):
    """One comment node of the clean-signal GraphQL read (GraphQL names an App by its
    bare slug, without REST's `[bot]` suffix)."""
    return {
        "createdAt": created,
        "body": body,
        "author": {"login": login, "__typename": kind},
        "editor": {"login": editor} if editor else None,
        "userContentEdits": {
            "totalCount": len(edits),
            "nodes": [
                {
                    "editor": {"login": login} if login else None,
                    "deletedAt": deleted_at,
                }
                for edit in edits
                for login, deleted_at in (
                    edit if isinstance(edit, tuple) else (edit, None),
                )
            ],
        },
    }


def _clean_node(short, **kw):
    body = (
        "Codex Review: Didn't find any major issues. Swish!\n\n"
        f"**Reviewed commit:** `{short}`\n\n<details>info</details>"
    )
    return _node(body, **kw)


def _summary_node(short, *, status="✅ **Completed**", review="📝 **Code Review**",
                  completed=SPOKE, editor="chatgpt-codex-connector",
                  edits=("chatgpt-codex-connector",), **kw):
    """Codex's PR summary comment, the real shape measured 2026-09-29 (Codex itself
    edits it in place, so its editor is Codex)."""
    body = (
        "<!-- codex-pull-request-review-summary -->\n\n## Codex Review Summary\n\n"
        "| Review | Status | Commit | Review trigger |\n| --- | --- | --- | --- |\n"
        f"| {review} | {status} <relative-time datetime=\"{completed}\">"
        f"{completed}</relative-time> | `{short}` | PR opened |\n"
    )
    return _node(body, editor=editor, edits=edits, **kw)


def _state_node(sha, *, status="completed", findings=False, edited=SPOKE):
    """Codex's summary carrying its hidden v1 state line (#5028b-2), last edited at
    ``edited``."""
    state = json.dumps(
        {"code_review": {"commit_sha": sha, "status": status, "has_any_findings": findings}}
    )
    node = _node(
        "<!-- codex-pull-request-review-summary -->\n"
        f"<!-- codex-review-state:v1 {state} -->\n## Codex Review Summary\n",
        editor="chatgpt-codex-connector",
        edits=("chatgpt-codex-connector",),
    )
    node["lastEditedAt"] = edited
    return node


def _findings_node(sha):
    """The #1833 shape: findings filed as an ISSUE comment, no review object."""
    body = (
        "### 💡 Codex Review\n\n"
        f"https://github.com/o/r/blob/{sha}/scripts/x.ps1#L161\n"
        "**<sub><sub>![P1 Badge](https://img.shields.io/badge/P1-orange)</sub></sub> Keep it alive**"
    )
    return _node(body)


def _signal(*nodes, moves=(), base_changes=(), timeline_total=37):
    """The GraphQL response shape, as GitHub really sends it: on a filtered
    ``timelineItems`` connection ``totalCount`` counts the WHOLE timeline, while
    ``filteredCount`` and the (first: 1) ``nodes`` reflect the type filter (MEASURED
    2026-09-30, #2619: 7 vs 0). The default total is deliberately non-zero so a
    reader of the wrong field fails. ``moves`` names the head-history events;
    ``base_changes`` the base changes' ``createdAt`` times."""
    return json.dumps(
        {
            "data": {
                "repository": {
                    "pullRequest": {
                        "comments": {"totalCount": len(nodes), "nodes": list(nodes)},
                        "timelineItems": {
                            "totalCount": timeline_total,
                            "filteredCount": len(moves),
                            "nodes": [{"__typename": m} for m in moves[:1]],
                        },
                        "baseChanges": {
                            "totalCount": timeline_total,
                            "filteredCount": len(base_changes),
                            "nodes": [{"createdAt": t} for t in base_changes],
                        },
                    }
                }
            }
        }
    )


class TestCleanSignalAtHead:
    """#2418: Codex posts NO review object when it finds nothing, so its word on a clean
    head is a comment. It counts only when the abbreviated id resolves repo-wide to
    exactly the head, nothing Codex filed carries findings for the head, no Codex
    comment has a foreign edit, and no head history move or base change came after it."""

    @pytest.fixture(autouse=True)
    def _fresh_pass_reason(self):
        _mod._FRESHNESS_PASS.clear()
        yield
        _mod._FRESHNESS_PASS.clear()

    def _setup(
        self, monkeypatch, *nodes, reviews="", resolves=(STALE, HEAD), moves=(), base_changes=()
    ):
        monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", reviews)
        monkeypatch.setenv(
            "_TEST_GH_CODEX_SIGNAL", _signal(*nodes, moves=moves, base_changes=base_changes)
        )
        _lookup(monkeypatch, _resolving(*resolves))

    def test_commit_at_prefix_reads_the_mapping_seam(self, monkeypatch):
        _lookup(monkeypatch, {HEAD[:7]: HEAD.upper()})
        assert _mod._commit_at_prefix(HEAD[:7]) == HEAD

    @pytest.mark.parametrize(
        ("raw", "short"),
        [
            (json.dumps({"0cd13af": None}), HEAD[:7]),
            (json.dumps({"other": HEAD}), HEAD[:7]),
            ("", HEAD[:7]),
            ("not json", HEAD[:7]),
            (json.dumps({HEAD[:7]: "not-a-full-sha"}), HEAD[:7]),
        ],
    )
    def test_commit_at_prefix_mapping_failures_return_none(self, monkeypatch, raw, short):
        monkeypatch.setenv("_TEST_GH_COMMIT_AT_PREFIX", raw)
        assert _mod._commit_at_prefix(short) is None

    @pytest.mark.parametrize("short", ["abcdef", "ghijklmn"])
    def test_commit_at_prefix_rejects_invalid_short_without_call(self, monkeypatch, short):
        monkeypatch.delenv("_TEST_GH_COMMIT_AT_PREFIX", raising=False)
        monkeypatch.setattr(
            _mod.subprocess, "run", lambda *args, **kwargs: pytest.fail("unexpected gh call")
        )
        assert _mod._commit_at_prefix(short) is None

    def test_commit_at_prefix_live_path_handles_errors_and_valid_result(self, monkeypatch):
        monkeypatch.delenv("_TEST_GH_COMMIT_AT_PREFIX", raising=False)
        responses = iter(
            [
                subprocess.CompletedProcess([], 1, "", "No commit found for SHA"),
                TimeoutError("timed out"),
                subprocess.CompletedProcess([], 0, HEAD.upper() + "\n", ""),
            ]
        )
        calls = []

        def fake_run(args, **kwargs):
            calls.append((args, kwargs))
            result = next(responses)
            if isinstance(result, Exception):
                raise result
            return result

        monkeypatch.setattr(_mod.subprocess, "run", fake_run)
        assert _mod._commit_at_prefix(HEAD[:10]) is None
        assert _mod._commit_at_prefix(HEAD[:10]) is None
        assert _mod._commit_at_prefix(HEAD[:10]) == HEAD
        assert all(
            any(f"commits/{HEAD[:10]}" in argument for argument in args)
            for args, _ in calls
        )
        assert all(call[1]["timeout"] == _mod._gh_timeout(6) for call in calls)

    def test_clean_comment_resolving_to_head_allows_and_binds_the_head(self, monkeypatch):
        self._setup(monkeypatch, _clean_node(HEAD[:10]))
        block, _, head = _mod._check_codex_reviewed_head("1")
        assert block is False and head == HEAD

    def test_prefix_not_matching_head_is_never_looked_up(self, monkeypatch):
        self._setup(monkeypatch, _summary_node(STALE[:7]))
        monkeypatch.setattr(
            _mod,
            "_commit_at_prefix",
            lambda *args, **kwargs: pytest.fail("non-head prefix was looked up"),
        )
        assert _mod._check_codex_reviewed_head("1")[0] is True

    def test_completed_summary_row_resolving_to_head_allows(self, monkeypatch):
        """The PR-open case #2418 names: a summary row is the only signal."""
        self._setup(monkeypatch, _summary_node(HEAD[:7]))
        block, _, head = _mod._check_codex_reviewed_head("1")
        assert block is False and head == HEAD

    def test_clean_signal_rescues_a_stale_review_object(self, monkeypatch):
        """Codex found issues on an older head, then re-reviewed the fix clean."""
        self._setup(monkeypatch, _clean_node(HEAD[:10]), reviews=_reviews_jsonl(STALE))
        monkeypatch.setattr(_mod, "_classify_post_review_delta", lambda r, h, repo: "substantial")
        monkeypatch.setattr(_mod, "_pr_base_sha", lambda n, repo=None: None)
        block, _, head = _mod._check_codex_reviewed_head("1")
        assert block is False and head == HEAD

    def test_findings_filed_as_an_issue_comment_veto_the_signal(self, monkeypatch):
        """The #1833 defect replay: a P1 filed as a 💡 issue comment at the head, no
        review object, summary still reads Completed. The signal must NOT count."""
        self._setup(monkeypatch, _summary_node(HEAD[:7]), _findings_node(HEAD))
        assert _mod._check_codex_reviewed_head("1")[0] is True

    def test_findings_on_an_older_commit_still_veto(self, monkeypatch):
        """No gate scores the 💡 issue-comment channel yet, so a clean signal on a later
        head must not walk past findings filed there on an earlier one."""
        self._setup(monkeypatch, _findings_node(STALE), _clean_node(HEAD[:10]))
        assert _mod._check_codex_reviewed_head("1")[0] is True

    @pytest.mark.parametrize(
        "event",
        [
            "HeadRefForcePushedEvent",
            "HeadRefDeletedEvent",
            "HeadRefRestoredEvent",
        ],
    )
    def test_any_head_history_move_voids_the_signal_for_good(self, monkeypatch, event):
        """Each event can replace the head history a clean signal reviewed."""
        self._setup(monkeypatch, _clean_node(HEAD[:10]), moves=(event,))
        block, msg, _ = _mod._check_codex_reviewed_head("1")
        assert block is True and "cannot clear this block" in msg
        self._setup(monkeypatch, _summary_node(HEAD[:7]), moves=(event, event, event))
        assert _mod._check_codex_reviewed_head("1")[0] is True

    def test_the_query_asks_for_head_history_and_base_change_times(self):
        for event in (
            "HEAD_REF_FORCE_PUSHED_EVENT",
            "HEAD_REF_DELETED_EVENT",
            "HEAD_REF_RESTORED_EVENT",
            "BASE_REF_CHANGED_EVENT",
        ):
            assert event in _mod._CODEX_SIGNAL_QUERY
        assert "BASE_REF_FORCE_PUSHED_EVENT" not in _mod._CODEX_SIGNAL_QUERY
        assert "BaseRefChangedEvent { createdAt }" in _mod._CODEX_SIGNAL_QUERY
        # lastEditedAt times the summary Codex edits in place (#5028b-2).
        assert "nodes { createdAt lastEditedAt body" in _mod._CODEX_SIGNAL_QUERY

    # A base change at T: Codex's clean comment counts only when it answers a
    # `@codex review` made at or after T + 30 min (#5553's shape).
    _T = "2026-12-12T22:12:02Z"

    def _request(self, at):
        return _node("@codex review", login="WingedGuardian", kind="User", created=at)

    def test_a_clean_answer_to_a_request_after_the_cooldown_counts(self, monkeypatch):
        self._setup(
            monkeypatch,
            self._request("2026-12-12T22:42:02Z"),
            _clean_node(HEAD[:10], created="2026-12-12T22:44:00Z"),
            base_changes=("2026-12-12T04:54:24Z", self._T),
        )
        block, _, head = _mod._check_codex_reviewed_head("1")
        assert block is False and head == HEAD

    def test_a_request_inside_the_cooldown_refuses_and_says_when(self, monkeypatch):
        """#5553 as it stands: the request came 37 s after the retarget."""
        self._setup(
            monkeypatch,
            self._request("2026-12-12T22:12:39Z"),
            _clean_node(HEAD[:10], created="2026-12-12T22:14:16Z"),
            base_changes=("2026-12-12T04:54:24Z", self._T),
        )
        block, msg, _ = _mod._check_codex_reviewed_head("1")
        assert block is True
        assert "2026-12-12 22:42:02 UTC" in msg
        assert "cannot clear this block" not in msg
        # The time survives the report's per-line cap on a short line of its own.
        rendered = _mod._sanitize_gate_text(msg).split("\n")
        assert any(
            "Earliest '@codex review' that can count: 2026-12-12 22:42:02 UTC" in line
            for line in rendered
        )
        reason_line = next(line for line in rendered if "the base changed" in line)
        assert "omitted" not in reason_line and "(time below)" in reason_line
        assert len(reason_line) <= _mod._GATE_TEXT_MAX_CHARS

    def _assert_base_change_refusal(self):
        block, msg, _ = _mod._check_codex_reviewed_head("1")
        assert block is True
        assert "the base changed; only an answer to a later" in msg
        assert "cannot clear this block" not in msg

    def test_a_clean_comment_before_the_request_does_not_count(self, monkeypatch):
        self._setup(
            monkeypatch,
            _clean_node(HEAD[:10], created="2026-12-12T22:50:00Z"),
            self._request("2026-12-12T22:55:00Z"),
            base_changes=(self._T,),
        )
        self._assert_base_change_refusal()

    def test_a_request_exactly_at_the_cooldown_end_counts(self, monkeypatch):
        self._setup(
            monkeypatch,
            self._request("2026-12-12T22:42:02Z"),
            _clean_node(HEAD[:10], created="2026-12-12T22:42:03Z"),
            base_changes=(self._T,),
        )
        assert _mod._check_codex_reviewed_head("1")[0] is False

    def test_a_clean_comment_without_a_time_does_not_count(self, monkeypatch):
        self._setup(
            monkeypatch,
            self._request("2026-12-12T22:50:00Z"),
            _clean_node(HEAD[:10], created=None),
            base_changes=(self._T,),
        )
        self._assert_base_change_refusal()

    def test_the_newest_base_change_decides(self, monkeypatch):
        """A request after an OLD retarget's cool-down, but inside the newest one's."""
        self._setup(
            monkeypatch,
            self._request("2026-12-12T22:20:00Z"),
            _clean_node(HEAD[:10], created="2026-12-12T22:25:00Z"),
            base_changes=("2026-12-12T04:54:24Z", self._T),
        )
        assert _mod._check_codex_reviewed_head("1")[0] is True

    def test_a_request_at_the_same_second_as_the_clean_comment_fails_closed(self, monkeypatch):
        self._setup(
            monkeypatch,
            self._request("2026-12-12T22:50:00Z"),
            _clean_node(HEAD[:10], created="2026-12-12T22:50:00Z"),
            base_changes=(self._T,),
        )
        assert _mod._check_codex_reviewed_head("1")[0] is True

    def test_the_summary_row_never_counts_after_a_base_change(self, monkeypatch):
        """Codex edits the summary in place, so its time proves nothing."""
        self._setup(
            monkeypatch,
            self._request("2026-12-12T22:50:00Z"),
            _summary_node(HEAD[:7], created="2026-12-12T23:00:00Z"),
            base_changes=(self._T,),
        )
        self._assert_base_change_refusal()

    def test_codex_itself_cannot_be_the_request(self, monkeypatch):
        codex_request = _node("@codex review", created="2026-12-12T22:50:00Z")
        self._setup(
            monkeypatch,
            codex_request,
            _clean_node(HEAD[:10], created="2026-12-12T22:55:00Z"),
            base_changes=(self._T,),
        )
        assert _mod._check_codex_reviewed_head("1")[0] is True

    @pytest.mark.parametrize(
        "based",
        [
            {"filteredCount": 2, "nodes": [{"createdAt": "2026-12-12T22:12:02Z"}]},
            {"filteredCount": 1, "nodes": [{"createdAt": "not a time"}]},
            {"filteredCount": 1, "nodes": [{}]},
            {"filteredCount": None, "nodes": []},
        ],
    )
    def test_an_unreadable_base_change_read_blocks(self, monkeypatch, based):
        self._setup(monkeypatch, _clean_node(HEAD[:10]))
        raw = json.loads(_signal(_clean_node(HEAD[:10])))
        raw["data"]["repository"]["pullRequest"]["baseChanges"] = based
        monkeypatch.setenv("_TEST_GH_CODEX_SIGNAL", json.dumps(raw))
        assert _mod._check_codex_reviewed_head("1")[0] is True

    def test_the_whole_timeline_total_is_not_a_force_push_count(self, monkeypatch):
        """Regression: the first version read ``totalCount``, which counts the WHOLE
        timeline, so the signal was refused on nearly every real PR."""
        monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", "")
        _lookup(monkeypatch, _resolving(STALE, HEAD))
        monkeypatch.setenv(
            "_TEST_GH_CODEX_SIGNAL", _signal(_summary_node(HEAD[:7]), timeline_total=500)
        )
        assert _mod._check_codex_reviewed_head("1")[0] is False

    # FALSY non-integers on purpose: each would read as "no history moved" if the
    # type check were weakened, so each would open the gate.
    @pytest.mark.parametrize("count", [None, 0.0, False, "", [], -1])
    def test_an_unreadable_history_count_blocks(self, monkeypatch, count):
        self._setup(monkeypatch, _summary_node(HEAD[:7]))
        raw = json.loads(_signal(_summary_node(HEAD[:7])))
        raw["data"]["repository"]["pullRequest"]["timelineItems"]["filteredCount"] = count
        monkeypatch.setenv("_TEST_GH_CODEX_SIGNAL", json.dumps(raw))
        assert _mod._check_codex_reviewed_head("1")[0] is True

    @pytest.mark.parametrize(
        ("count", "nodes"),
        [(0, [{"__typename": "HeadRefForcePushedEvent"}]), (2, []), (0, None)],
    )
    def test_disagreeing_or_missing_readings_block(self, monkeypatch, count, nodes):
        """If the count ever stopped honouring the type filter, or the nodes went
        missing, the two readings disagree and neither is trusted."""
        self._setup(monkeypatch, _summary_node(HEAD[:7]))
        raw = json.loads(_signal(_summary_node(HEAD[:7])))
        raw["data"]["repository"]["pullRequest"]["timelineItems"].update(
            filteredCount=count, nodes=nodes
        )
        monkeypatch.setenv("_TEST_GH_CODEX_SIGNAL", json.dumps(raw))
        assert _mod._check_codex_reviewed_head("1")[0] is True

    def test_findings_naming_no_commit_veto(self, monkeypatch):
        body = "### 💡 Codex Review\n![P2 Badge](x) something"
        self._setup(monkeypatch, _clean_node(HEAD[:10]), _node(body))
        assert _mod._check_codex_reviewed_head("1")[0] is True

    def test_a_comment_edited_by_someone_else_does_not_speak_for_codex(self, monkeypatch):
        """An edit keeps the original author, so the author proves nothing about the body."""
        self._setup(monkeypatch, _clean_node(HEAD[:10], editor="someone"))
        block, msg, _ = _mod._check_codex_reviewed_head("1")
        assert block is True
        assert "edited by someone" in msg
        assert "cannot clear this block" in msg

    def test_hidden_human_edit_permanently_vetoes_summary(self, monkeypatch):
        self._setup(
            monkeypatch,
            _summary_node(
                HEAD[:7],
                edits=("chatgpt-codex-connector", "mallory", "chatgpt-codex-connector"),
            ),
        )
        block, msg, _ = _mod._check_codex_reviewed_head("1")
        assert block is True
        assert "edited by mallory" in msg
        assert "cannot clear this block" in msg

    def test_deleted_revision_permanently_vetoes_signal(self, monkeypatch):
        self._setup(
            monkeypatch,
            _summary_node(
                HEAD[:7],
                edits=(("chatgpt-codex-connector", "2026-01-01T00:00:00Z"),),
            ),
        )
        block, msg, _ = _mod._check_codex_reviewed_head("1")
        assert block is True
        assert "edit revision deleted" in msg

    def test_ghost_editor_permanently_vetoes_signal(self, monkeypatch):
        self._setup(monkeypatch, _summary_node(HEAD[:7], edits=(None,)))
        block, msg, _ = _mod._check_codex_reviewed_head("1")
        assert block is True
        assert "unknown account" in msg
        assert "cannot clear this block" in msg

    def test_foreign_only_clean_comment_keeps_permanent_refusal_note(self, monkeypatch):
        self._setup(
            monkeypatch,
            _summary_node(HEAD[:7], edits=("mallory",)),
        )
        block, msg, _ = _mod._check_codex_reviewed_head("1")
        assert block is True
        assert "summary by Codex was read but not accepted" in msg
        assert "edited by mallory" in msg
        assert "cannot clear this block" in msg

    def test_foreign_findings_comment_vetoes_clean_summary(self, monkeypatch):
        edited_findings = _node(
            _findings_node(HEAD)["body"],
            editor="chatgpt-codex-connector",
            edits=("mallory",),
        )
        self._setup(monkeypatch, edited_findings, _summary_node(HEAD[:7]))
        block, msg, _ = _mod._check_codex_reviewed_head("1")
        assert block is True
        assert "edited by mallory" in msg
        assert "cannot clear this block" in msg

    def test_truncated_user_content_edits_fail_closed(self, monkeypatch):
        self._setup(monkeypatch, _summary_node(HEAD[:7]))
        raw = json.loads(_signal(_summary_node(HEAD[:7])))
        comment = raw["data"]["repository"]["pullRequest"]["comments"]["nodes"][0]
        comment["userContentEdits"]["totalCount"] = 60
        monkeypatch.setenv("_TEST_GH_CODEX_SIGNAL", json.dumps(raw))
        assert _mod._check_codex_reviewed_head("1")[0] is True

    def test_a_non_codex_comments_truncated_edits_do_not_block(self, monkeypatch):
        human_truncated = _node(
            "Human comment", login="alice", kind="User", edits=("alice",) * 50
        )
        human_truncated["userContentEdits"]["totalCount"] = 60
        human_missing = _node("Another human comment", login="bob", kind="User")
        del human_missing["userContentEdits"]
        self._setup(
            monkeypatch,
            human_truncated,
            human_missing,
            _summary_node(HEAD[:7]),
        )
        block, _, head = _mod._check_codex_reviewed_head("1")
        assert block is False and head == HEAD

    def test_codex_only_clean_summary_edits_are_accepted(self, monkeypatch):
        self._setup(monkeypatch, _summary_node(HEAD[:7]))
        block, _, head = _mod._check_codex_reviewed_head("1")
        assert block is False and head == HEAD

    def test_base_advance_pass_records_its_reason(self, monkeypatch):
        self._setup(monkeypatch, reviews=_reviews_jsonl(STALE))
        monkeypatch.setattr(
            _mod, "_classify_post_review_delta", lambda reviewed, head, repo: "substantial"
        )
        monkeypatch.setattr(_mod, "_pr_base_sha", lambda n, repo=None: "a" * 40)
        monkeypatch.setattr(
            _mod,
            "_classify_base_advance_delta",
            lambda reviewed, head, base, repo: "inline",
        )
        block, _, head = _mod._check_codex_reviewed_head("1")
        assert block is False and head == HEAD
        assert _mod._FRESHNESS_PASS["head"] == HEAD
        assert (
            _mod._FRESHNESS_PASS["reason"]
            == f"STALE review of {STALE[:12]}, base-advance delta inline"
        )

    def test_an_ambiguous_prefix_repo_wide_blocks(self, monkeypatch):
        """A repo-wide 422 on an ambiguous prefix refuses the signal."""
        self._setup(monkeypatch, _clean_node(HEAD[:10]), resolves=())
        _lookup(monkeypatch, {HEAD[:10]: None})
        block, _, head = _mod._check_codex_reviewed_head("1")
        assert block is True and head is None

    def test_a_signal_for_an_older_pr_commit_blocks(self, monkeypatch):
        self._setup(monkeypatch, _summary_node(STALE[:7]))
        assert _mod._check_codex_reviewed_head("1")[0] is True

    def test_a_prefix_resolving_to_another_commit_blocks(self, monkeypatch):
        self._setup(monkeypatch, _clean_node(HEAD[:10]), resolves=())
        _lookup(monkeypatch, {HEAD[:10]: STALE})
        assert _mod._check_codex_reviewed_head("1")[0] is True

    def test_an_unreadable_lookup_blocks(self, monkeypatch):
        self._setup(monkeypatch, _clean_node(HEAD[:10]))
        monkeypatch.setattr(_mod, "_commit_at_prefix", lambda short, repo=None: None)
        assert _mod._check_codex_reviewed_head("1")[0] is True

    def test_unreadable_or_truncated_signal_evidence_blocks(self, monkeypatch):
        self._setup(monkeypatch, _clean_node(HEAD[:10]))
        monkeypatch.setenv("_TEST_GH_CODEX_SIGNAL", "not json")
        assert _mod._check_codex_reviewed_head("1")[0] is True
        truncated = json.loads(_signal(_clean_node(HEAD[:10])))
        truncated["data"]["repository"]["pullRequest"]["comments"]["totalCount"] = 150
        monkeypatch.setenv("_TEST_GH_CODEX_SIGNAL", json.dumps(truncated))
        assert _mod._check_codex_reviewed_head("1")[0] is True
        no_timeline = json.loads(_signal(_clean_node(HEAD[:10])))
        del no_timeline["data"]["repository"]["pullRequest"]["timelineItems"]
        monkeypatch.setenv("_TEST_GH_CODEX_SIGNAL", json.dumps(no_timeline))
        assert _mod._check_codex_reviewed_head("1")[0] is True, "unseen force-pushes"

    def test_any_codex_review_object_at_head_means_completed_is_not_clean(self, monkeypatch):
        self._setup(
            monkeypatch,
            _summary_node(HEAD[:7]),
            reviews=_reviews_jsonl_state((HEAD, "DISMISSED")),
        )
        assert _mod._check_codex_reviewed_head("1")[0] is True

    @pytest.mark.parametrize(
        ("status", "review"),
        [
            ("🔄 **Running** since", "📝 **Code Review**"),
            ("⚠️ **Failed**", "📝 **Code Review**"),
            ("✅ **Completed**", "🔒 **Security Review**"),
        ],
    )
    def test_only_a_completed_code_review_row_counts(self, monkeypatch, status, review):
        self._setup(monkeypatch, _summary_node(HEAD[:7], status=status, review=review))
        assert _mod._check_codex_reviewed_head("1")[0] is True

    def test_a_signal_not_authored_by_the_codex_bot_blocks(self, monkeypatch):
        self._setup(
            monkeypatch,
            _clean_node(HEAD[:10], login="attacker", kind="User"),
            _summary_node(HEAD[:7], kind="User"),
        )
        assert _mod._check_codex_reviewed_head("1")[0] is True

    def test_report_labels_a_clean_signal_pass_honestly(self, monkeypatch, capsys):
        """The report states the gate's OWN pass reason, never 'current' (no review
        object is at head) nor 'freshness label unverified'."""
        monkeypatch.setattr(_mod, "_merge_deadline", None)
        self._setup(monkeypatch, _summary_node(HEAD[:7]))
        monkeypatch.setattr(_mod, "_check_mergeable", lambda n, repo=None: "MERGEABLE")
        monkeypatch.setattr(_mod, "_pr_ci_status", lambda n, repo=None: ("green", []))
        monkeypatch.setattr(_mod, "_check_base_is_default", lambda n, repo=None: (False, ""))
        monkeypatch.setattr(
            _mod, "_check_pr_review_findings", lambda n, repo=None, force=False: (False, "")
        )
        monkeypatch.setattr(
            _mod,
            "_check_inline_review_findings",
            lambda n, repo=None, force=False, uncounted_out=None, head=None: (False, ""),
        )
        _mod.check_pr_report("1")
        out = capsys.readouterr().out
        assert "codex-at-head  : ok (clean signal at head: summary)" in out

    @pytest.mark.parametrize(
        ("extra", "moves", "reason"),
        [
            ((), ("HeadRefRestoredEvent",), "history moved"),
            (("findings",), (), "findings comment sits on this PR"),
        ],
    )
    def test_a_permanent_refusal_says_a_clean_rereview_cannot_help(
        self, monkeypatch, extra, moves, reason
    ):
        """When no later clean signal can count, the block must not send the reader
        to re-request a finding-free review: it names what can clear the block."""
        nodes = [_summary_node(HEAD[:7])]
        if "findings" in extra:
            nodes.append(_findings_node(STALE))
        self._setup(monkeypatch, *nodes, moves=moves)
        block, msg, _ = _mod._check_codex_reviewed_head("1")
        assert block is True
        assert f"summary naming commit {HEAD[:7]} was read but not accepted" in msg
        assert reason in msg
        assert "cannot clear this block" in msg and "substitute-review approval" in msg

    def test_a_signal_for_an_older_commit_is_explained_but_not_permanent(self, monkeypatch):
        self._setup(monkeypatch, _summary_node(STALE[:7]))
        block, msg, _ = _mod._check_codex_reviewed_head("1")
        assert block is True
        assert "does not resolve uniquely to the head" in msg
        assert "cannot clear this block" not in msg

    def test_an_unreadable_review_list_is_named(self, monkeypatch):
        self._setup(monkeypatch, _summary_node(HEAD[:7]))
        monkeypatch.setattr(_mod, "_codex_reviews", lambda n, repo=None: None)
        why: dict = {}
        assert _mod._codex_clean_signal_at_head("1", HEAD, why=why) is None
        assert why["reason"] == "Codex's reviews on this PR could not be read"
        assert not why.get("permanent")

    def test_a_review_object_at_the_head_is_named(self, monkeypatch):
        review = {"login": "chatgpt-codex-connector[bot]", "commit_id": HEAD, "state": "DISMISSED"}
        self._setup(monkeypatch, _summary_node(HEAD[:7]), reviews=json.dumps(review))
        why: dict = {}
        assert _mod._codex_clean_signal_at_head("1", HEAD, why=why) is None
        assert "review object" in why["reason"] and not why.get("permanent")

    def test_no_clean_signal_means_no_note(self, monkeypatch):
        self._setup(monkeypatch)
        block, msg, _ = _mod._check_codex_reviewed_head("1")
        assert block is True and "was read but not accepted" not in msg

    def test_an_accepted_signal_leaves_no_refusal_behind(self, monkeypatch):
        """A refusal recorded for one candidate must not survive a later candidate
        that is accepted."""
        why: dict = {}
        self._setup(monkeypatch, _summary_node(STALE[:7]), _clean_node(HEAD[:10]))
        assert _mod._codex_clean_signal_at_head("1", HEAD, why=why) == "comment"
        assert why == {}

    def test_report_never_reuses_a_pass_reason_from_another_head(self, monkeypatch, capsys):
        """A push landing between the gate and the report's re-read must not inherit
        the old head's pass reason."""
        monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", "")
        _mod._FRESHNESS_PASS.update(reason="clean signal at head: summary", head=STALE)
        monkeypatch.setattr(
            _mod, "_check_codex_reviewed_head", lambda n, repo=None: (False, "", HEAD)
        )
        monkeypatch.setattr(_mod, "_check_mergeable", lambda n, repo=None: "MERGEABLE")
        monkeypatch.setattr(_mod, "_pr_ci_status", lambda n, repo=None: ("green", []))
        monkeypatch.setattr(_mod, "_check_base_is_default", lambda n, repo=None: (False, ""))
        monkeypatch.setattr(
            _mod, "_check_pr_review_findings", lambda n, repo=None, force=False: (False, "")
        )
        monkeypatch.setattr(
            _mod,
            "_check_inline_review_findings",
            lambda n, repo=None, force=False, uncounted_out=None, head=None: (False, ""),
        )
        _mod.check_pr_report("1")
        out = capsys.readouterr().out
        assert "clean signal at head" not in out


class TestDeadlineIsolationAcrossTests:
    """#2904, the part main() cannot fix: a gate called DIRECTLY arms the deadline
    outside main(). The hook-test conftest disarms every guard copy the test module
    holds, before and after each test. The two `_n_` tests run in definition order
    (pytest keeps class order and no reordering plugin is installed); run alone,
    the second passes trivially, which is why the first exists."""

    def test_the_conftest_finds_this_files_unregistered_guard_copy(self, request):
        import sys

        from tests.test_hooks.conftest import _push_guard_instances

        assert _mod in _push_guard_instances(request.module)
        assert sys.modules.get("git_push_guard") is not _mod, (
            "this file's copy is unregistered, so a sys.modules lookup could not find it"
        )

    def test_1_a_gate_outside_main_leaves_the_deadline_armed(self):
        _mod._merge_deadline = _mod.time.monotonic() + 45  # what a direct gate call does

    def test_2_the_next_test_starts_disarmed(self):
        assert _mod._merge_deadline is None


_CODEX = "chatgpt-codex-connector[bot]"


def _review(commit_id, *, state="COMMENTED", body=""):
    """A REST review record as the guard's projection reads it, body included."""
    return json.dumps({"login": _CODEX, "commit_id": commit_id, "state": state, "body": body})


_REAL_BODY = "### 💡 Codex Review\n\nSuggestions below.\n\n**Reviewed commit:** `0cd13afeb5`"


class TestReplyWrapperIsNoReview:
    """#5069: a Codex answer inside a review thread is recorded by GitHub as a review
    object at the then-current head, with an empty body and no top-level comment.
    Nobody reviewed that head, so it must not satisfy freshness. The test is the one
    ``review_budget`` already applies (``review_findings.is_reply_wrapper``); the
    guard's REST read carries no comment list, and an absent list reads as empty
    there too, so a COMMENTED review with a blank body is a wrapper."""

    @pytest.fixture(autouse=True)
    def _fresh_pass_reason(self):
        _mod._FRESHNESS_PASS.clear()
        yield
        _mod._FRESHNESS_PASS.clear()

    def _head(self, monkeypatch, *records):
        monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", "\n".join(records))

    @pytest.mark.parametrize("state", ["COMMENTED", "", "SOMETHING_NEW"])
    @pytest.mark.parametrize("body", ["", "  \n", None])
    def test_a_wrapper_alone_at_head_blocks(self, monkeypatch, state, body):
        self._head(monkeypatch, _review(HEAD, state=state, body=body))
        block, msg, verified = _mod._check_codex_reviewed_head("1")
        assert block is True and verified is None
        assert "no codex review" in msg.lower()

    def test_a_wrapper_does_not_hide_the_stale_real_review(self, monkeypatch):
        self._head(monkeypatch, _review(STALE, body=_REAL_BODY), _review(HEAD))
        monkeypatch.setattr(_mod, "_classify_post_review_delta", lambda r, h, repo: "substantial")
        monkeypatch.setattr(_mod, "_pr_base_sha", lambda n, repo=None: None)
        block, msg, _ = _mod._check_codex_reviewed_head("1")
        assert block is True
        assert f"it reviewed {STALE[:12]}" in msg

    def test_a_real_review_at_head_passes(self, monkeypatch):
        self._head(monkeypatch, _review(HEAD, body=_REAL_BODY))
        assert _mod._check_codex_reviewed_head("1") == (False, "", HEAD)
        assert _mod._FRESHNESS_PASS.get("reason") == "current"

    @pytest.mark.parametrize("sep", ["\u0085", "\u2028", "\u2029"])
    def test_a_real_review_whose_body_holds_a_line_separator_still_counts(
        self, monkeypatch, sep
    ):
        """Codex 4728176387: gh emits these separators literally inside the JSON
        string; splitting the JSONL on them dropped the whole review."""
        record = json.dumps(
            {"login": _CODEX, "commit_id": HEAD, "state": "COMMENTED",
             "body": f"{_REAL_BODY}{sep}tail"},
            ensure_ascii=False,
        )
        assert sep in record
        self._head(monkeypatch, record)
        assert _mod._check_codex_reviewed_head("1") == (False, "", HEAD)

    @pytest.mark.parametrize("bad", ['{"login": "x", "commit_id"', "[1, 2]"])
    def test_a_record_that_does_not_parse_makes_the_read_unreadable(self, monkeypatch, bad):
        """CodeRabbit 4728192393: a skipped record could drop a dismissed review and
        lift its veto; an unparseable line makes the whole read unknown instead."""
        self._head(monkeypatch, _review(HEAD, state="DISMISSED"), bad)
        assert _mod._codex_reviews("1") is None

    @pytest.mark.parametrize("state", ["APPROVED", "CHANGES_REQUESTED"])
    def test_an_empty_body_verdict_still_counts(self, monkeypatch, state):
        """The issue's wrong fix: an approval with no text is still a review."""
        self._head(monkeypatch, _review(HEAD, state=state, body=""))
        assert _mod._check_codex_reviewed_head("1") == (False, "", HEAD)

    def test_a_record_without_a_body_field_is_not_read_as_a_wrapper(self, monkeypatch):
        """The seam and older projections omit the body; absence is not blankness."""
        self._head(monkeypatch, json.dumps({"login": _CODEX, "commit_id": HEAD}))
        assert _mod._check_codex_reviewed_head("1")[0] is False

    def test_the_clean_comment_still_counts_beside_a_wrapper(self, monkeypatch):
        """The wrapper is no review object for the clean signal's veto either: the
        clean comment naming the head is what vouches, and the label says so."""
        self._head(monkeypatch, _review(HEAD))
        monkeypatch.setenv("_TEST_GH_CODEX_SIGNAL", _signal(_clean_node(HEAD[:10])))
        _lookup(monkeypatch, _resolving(STALE, HEAD))
        assert _mod._check_codex_reviewed_head("1") == (False, "", HEAD)
        assert _mod._FRESHNESS_PASS.get("reason") == "clean signal at head: comment"

    def test_a_dismissed_blank_review_still_vetoes_the_clean_comment(self, monkeypatch):
        self._head(monkeypatch, _review(HEAD, state="DISMISSED"))
        monkeypatch.setenv("_TEST_GH_CODEX_SIGNAL", _signal(_clean_node(HEAD[:10])))
        _lookup(monkeypatch, _resolving(STALE, HEAD))
        assert _mod._check_codex_reviewed_head("1")[0] is True

    def test_check_pr_reports_the_wrapper_as_a_block(self, monkeypatch, capsys):
        monkeypatch.setattr(_mod, "_merge_deadline", None)
        self._head(monkeypatch, _review(HEAD))
        monkeypatch.setattr(_mod, "_check_mergeable", lambda n, repo=None: "MERGEABLE")
        monkeypatch.setattr(_mod, "_pr_ci_status", lambda n, repo=None: ("green", []))
        monkeypatch.setattr(_mod, "_check_base_is_default", lambda n, repo=None: (False, ""))
        monkeypatch.setattr(
            _mod, "_check_pr_review_findings", lambda n, repo=None, force=False: (False, "")
        )
        monkeypatch.setattr(
            _mod,
            "_check_inline_review_findings",
            lambda n, repo=None, force=False, uncounted_out=None, head=None: (False, ""),
        )
        monkeypatch.setattr(_mod, "_substitute_reviewers_at_head", lambda n, h, repo=None: ([], []))
        _mod.check_pr_report("1")
        out = capsys.readouterr().out
        assert "codex-at-head  : BLOCK" in out
        assert "codex-at-head  : ok" not in out

    def test_the_merge_arm_blocks_a_wrapper_at_head(self, monkeypatch, capsys):
        rc = TestMainLevelIntegration._drive(
            self,
            monkeypatch,
            f"gh pr merge 5 --squash --admin --match-head-commit {HEAD}",
            reviews=_review(HEAD),
        )
        assert rc == 2
        assert "no codex review" in capsys.readouterr().err.lower()

    def test_the_merge_arm_still_passes_a_real_review(self, monkeypatch):
        rc = TestMainLevelIntegration._drive(
            self,
            monkeypatch,
            f"gh pr merge 5 --squash --admin --match-head-commit {HEAD}",
            reviews=_review(HEAD, body=_REAL_BODY),
        )
        assert rc == 0


class TestScheduledRowsLineSeparators:
    """#5163: ``gh --jq`` emits U+0085, U+2028 and U+2029 literally inside strings, so a
    split on every line ending cut an owner's comment into fragments that were dropped,
    and a later refusal could vanish behind an earlier clean verdict."""

    @pytest.mark.parametrize("sep", ["\u0085", " ", " "])
    def test_a_body_holding_a_line_separator_stays_one_row(self, monkeypatch, sep):
        body = f"Scheduled review: refused.{sep}leaks finding at head"
        raw = "\n".join(
            [
                _scheduled_marker(HEAD),
                json.dumps(
                    {"login": "owner", "author_association": "OWNER", "body": body},
                    ensure_ascii=False,
                ),
            ]
        )
        monkeypatch.setenv("_TEST_GH_SCHEDULED_COMMENTS", raw)
        rows = _mod._scheduled_review_rows("1")
        assert rows is not None and len(rows) == 2
        assert rows[1]["body"] == body

    @pytest.mark.parametrize("bad", ['{"login": "owner", "body"', "[1, 2]", "null"])
    def test_a_record_that_does_not_parse_makes_the_read_unreadable(self, monkeypatch, bad):
        monkeypatch.setenv("_TEST_GH_SCHEDULED_COMMENTS", _scheduled_marker(HEAD) + "\n" + bad)
        assert _mod._scheduled_review_rows("1") is None


class TestCodexSignalGraphqlFlags:
    """#5552: explicit owner/name must go via ``-f`` so all-digit logins are not coerced
    to Int, while the ``{owner}/{repo}`` fallback keeps ``-F`` for gh placeholder substitution."""

    def test_explicit_repo_sends_owner_and_name_with_f_and_number_with_F(self, monkeypatch):
        monkeypatch.delenv("_TEST_GH_CODEX_SIGNAL", raising=False)
        seen = []

        def fake_run(argv, **kwargs):
            seen.append(argv)
            return subprocess.CompletedProcess(argv, 0, stdout=_signal(_clean_node(HEAD[:10])), stderr="")

        monkeypatch.setattr(_mod.subprocess, "run", fake_run)
        result = _mod._codex_signal_evidence("42", repo="12345/my-repo")
        assert result is not None
        assert seen == [
            [
                "gh", "api", "graphql",
                "-f", f"query={_mod._CODEX_SIGNAL_QUERY}",
                "-f", "owner=12345",
                "-f", "name=my-repo",
                "-F", "number=42",
            ]
        ]

    def test_missing_repo_keeps_F_for_gh_placeholder_substitution(self, monkeypatch):
        monkeypatch.delenv("_TEST_GH_CODEX_SIGNAL", raising=False)
        seen = []

        def fake_run(argv, **kwargs):
            seen.append(argv)
            return subprocess.CompletedProcess(argv, 0, stdout=_signal(_clean_node(HEAD[:10])), stderr="")

        monkeypatch.setattr(_mod.subprocess, "run", fake_run)
        result = _mod._codex_signal_evidence("42")
        assert result is not None
        assert seen == [
            [
                "gh", "api", "graphql",
                "-f", f"query={_mod._CODEX_SIGNAL_QUERY}",
                "-F", "owner={owner}",
                "-F", "name={repo}",
                "-F", "number=42",
            ]
        ]

# A base change at _RETARGET; a review counts again from _READY (30 minutes on).
_RETARGET = "2026-12-12T22:12:02Z"
_READY = "2026-12-12T22:42:02Z"
_DEVIN = "devin-ai-integration[bot]"
_CODERABBIT = "coderabbitai[bot]"
_NO_REVIEW = object()  # _substitute: no review record at all


def _base_changes(*times, count=None):
    """The ``_BASE_CHANGES_QUERY`` answer: one node per base change."""
    return json.dumps(
        {
            "data": {
                "repository": {
                    "pullRequest": {
                        "timelineItems": {
                            "filteredCount": len(times) if count is None else count,
                            "nodes": [{"createdAt": t} for t in times],
                        }
                    }
                }
            }
        }
    )


def _timed_review(commit_id, submitted_at, *, login=_CODEX, body=_REAL_BODY):
    """A review record carrying ``submitted_at`` (omitted when None)."""
    record = {"login": login, "commit_id": commit_id, "body": body}
    if submitted_at is not None:
        record["submitted_at"] = submitted_at
    return json.dumps(record)


def _coderabbit_run(completed_at=None):
    """CodeRabbit's finished run at HEAD for PR 1 (see test_check_run_substitute)."""
    run = {
        "url": "https://api.github.com/repos/o/r/check-runs/1",
        "name": "CodeRabbit",
        "head_sha": HEAD,
        "status": "completed",
        "conclusion": "success",
        "app": {"id": 347564, "slug": "coderabbitai"},
        "output": {"title": "Finished"},
        "details_url": "https://app.coderabbit.ai/change-stack/o/r/pull/1?scope=x",
    }
    if completed_at is not None:
        run["completed_at"] = completed_at
    return json.dumps({"total_count": 1, "check_runs": [run]})


class TestReviewObjectAfterBaseChange:
    """A Codex review OBJECT names a commit, not the base it was computed against, so
    after a retarget it vouches for the current diff only when it was submitted at or
    after the newest base change plus the cool-down (owner ruling 2026-12-13). The
    same rule binds every arm that accepts a review object, and the substitute."""

    @pytest.fixture(autouse=True)
    def _fresh_pass_reason(self):
        _mod._FRESHNESS_PASS.clear()
        yield
        _mod._FRESHNESS_PASS.clear()

    def _setup(self, monkeypatch, *reviews, base_changes=(_RETARGET,)):
        monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)
        monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", "\n".join(reviews))
        monkeypatch.setenv("_TEST_GH_BASE_CHANGES", _base_changes(*base_changes))

    @staticmethod
    def _trivial_delta(monkeypatch):
        monkeypatch.setattr(_mod, "_classify_post_review_delta", lambda r, h, repo: "inline")

    @staticmethod
    def _base_advance(monkeypatch):
        monkeypatch.setattr(_mod, "_classify_post_review_delta", lambda r, h, repo: "substantial")
        monkeypatch.setattr(_mod, "_pr_base_sha", lambda n, repo=None: "ba5e" * 10)
        monkeypatch.setattr(_mod, "_classify_base_advance_delta", lambda r, h, b, repo: "inline")

    def _arm(self, monkeypatch, arm):
        if arm == "trivial":
            self._trivial_delta(monkeypatch)
        elif arm == "base-advance":
            self._base_advance(monkeypatch)

    # -- arm 1: the review at head --------------------------------------------------

    def test_a_review_at_head_from_before_the_cooldown_refuses_with_the_remedy(self, monkeypatch):
        self._setup(monkeypatch, _timed_review(HEAD, "2026-12-12T22:20:00Z"))
        block, msg, verified = _mod._check_codex_reviewed_head("1")
        assert block is True and verified is None
        assert "2026-12-12 22:20:00 UTC" in msg
        assert "2026-12-12 22:42:02 UTC" in msg
        assert "To clear it: push an empty commit, then comment '@codex review'." in msg
        # A review object at the head refuses the narrowed override whatever Codex's
        # verdict names (#5028b-2, rule (d)), so this refusal never offers it.
        assert "stale-review override" not in msg
        assert not msg.endswith("\n")

    # -- the remedy names only what the reader can do (PR #5746 round 1) --------

    def _early_messages(self, monkeypatch):
        """Both early refusals: the review at head, and a stale review on a
        trivial delta."""
        self._setup(monkeypatch, _timed_review(HEAD, "2026-12-12T22:20:00Z"))
        at_head = _mod._check_codex_reviewed_head_core("12345")[1]
        self._setup(monkeypatch, _timed_review(STALE, "2026-12-12T22:20:00Z"))
        self._trivial_delta(monkeypatch)
        stale = _mod._check_codex_reviewed_head_core("12345")[1]
        return {"at-head": at_head, "stale": stale}

    def test_below_terminal_the_agent_route_and_its_time_are_printed(self, monkeypatch):
        for name, msg in self._early_messages(monkeypatch).items():
            assert "To clear it:" in msg, name
            assert "Earliest '@codex review' that can count: 2026-12-12 22:42:02 UTC" in msg, name

    def test_past_terminal_it_is_the_owners_call_and_no_countdown(self, monkeypatch):
        monkeypatch.setenv(
            "_TEST_TERMINAL_BUDGET",
            '{"status": "ok", "terminal_state": "past", "terminal_head": "' + STALE + '"}',
        )
        for name, msg in self._early_messages(monkeypatch).items():
            assert "past its terminal review round" in msg and "The owner decides" in msg, name
            assert "To clear it:" not in msg and "Earliest '@codex review'" not in msg, name

    def test_a_dispatched_session_is_told_to_hand_back(self, monkeypatch):
        monkeypatch.setenv("GENESIS_CC_SESSION", "1")
        msgs = self._early_messages(monkeypatch)
        for name, msg in msgs.items():
            assert "This session can neither push nor request a review." in msg, name
            assert "To clear it:" not in msg, name
            assert "Earliest '@codex review' that can count for them:" in msg, name
        # Only the stale arm can stand on the narrowed override, so only it offers it,
        # and after a base change only on a verdict answering a post-cool-down request.
        assert "stale-review override" not in msgs["at-head"]
        assert (
            "If Codex's newest word here is a clean verdict on an earlier commit, answering "
            "a post-cool-down '@codex review', to merge on it: leave the PR for the owner; "
            "it needs their stale-review override"
        ) in msgs["stale"]

    @pytest.mark.parametrize(
        "budget",
        [
            '{"status": "ok", "terminal_state": "below", "terminal_head": null}',
            '{"status": "ok", "terminal_state": "past", "terminal_head": "x"}',
            '{"status": "unknown"}',
            "dispatched",
        ],
    )
    def test_every_line_of_every_state_fits_the_report_cap(self, monkeypatch, budget):
        if budget == "dispatched":
            monkeypatch.setenv("GENESIS_CC_SESSION", "1")
        else:
            monkeypatch.setenv("_TEST_TERMINAL_BUDGET", budget)
        for name, msg in self._early_messages(monkeypatch).items():
            longest = max(msg.split("\n"), key=len)
            assert len(longest) <= _mod._GATE_TEXT_MAX_CHARS, (name, longest)

    @pytest.mark.parametrize("state", ["past", "dispatched"])
    def test_a_refused_clean_comment_adds_no_countdown_when_no_request_can_follow(
        self, monkeypatch, state
    ):
        if state == "dispatched":
            monkeypatch.setenv("GENESIS_CC_SESSION", "1")
        else:
            monkeypatch.setenv(
                "_TEST_TERMINAL_BUDGET",
                '{"status": "ok", "terminal_state": "past", "terminal_head": "x"}',
            )
        self._setup(monkeypatch, _timed_review(STALE, "2026-12-12T22:20:00Z"))
        self._trivial_delta(monkeypatch)
        monkeypatch.setenv(
            "_TEST_GH_CODEX_SIGNAL",
            _signal(
                _clean_node(HEAD[:10], created="2026-12-12T22:14:16Z"),
                base_changes=(_RETARGET,),
            ),
        )
        msg = _mod._check_codex_reviewed_head_core("12345")[1]
        assert "was read but not accepted" in msg
        assert "Earliest '@codex review' that can count: " not in msg

    def test_an_unreadable_budget_says_so(self, monkeypatch):
        monkeypatch.setenv("_TEST_TERMINAL_BUDGET", '{"status": "unknown"}')
        for name, msg in self._early_messages(monkeypatch).items():
            assert "review budget could not be read" in msg, name

    def test_no_early_refusal_prints_sigil_syntax(self, monkeypatch):
        for name, msg in self._early_messages(monkeypatch).items():
            assert "# stale-review-override" not in msg, name
        monkeypatch.setenv("_TEST_GH_BASE_CHANGES", "not json")
        self._setup(monkeypatch, _timed_review(HEAD, "2026-12-12T22:20:00Z"))
        monkeypatch.setenv("_TEST_GH_BASE_CHANGES", "not json")
        msg = _mod._check_codex_reviewed_head_core("12345")[1]
        assert "could not be read in full" in msg and "# stale-review-override" not in msg

    # -- the stale-review override offer (#5028b-2 merged with #5746) ---------------

    _NARROWED = "If Codex's newest word here is a clean verdict on an earlier commit, to merge on it"
    # A base-change route adds rule (e)'s condition.
    _NARROWED_BASE = (
        "If Codex's newest word here is a clean verdict on an earlier commit, answering a "
        "post-cool-down '@codex review', to merge on it"
    )

    def _base_change_refusals(self, monkeypatch, *, stale_typed=False):
        """Every base-change refusal of a review object: early and unreadable, at the
        head and on a stale review with a trivial delta."""
        out = {}
        for arm, reviewed in (("at-head", HEAD), ("stale", STALE)):
            for state, raw in (("early", _base_changes(_RETARGET)), ("unreadable", "not json")):
                self._setup(monkeypatch, _timed_review(reviewed, "2026-12-12T22:20:00Z"))
                monkeypatch.setenv("_TEST_GH_BASE_CHANGES", raw)
                self._trivial_delta(monkeypatch)
                out[f"{arm}/{state}"] = _mod._check_codex_reviewed_head_core(
                    "12345", stale_typed=stale_typed
                )[1]
        return out

    def test_base_change_refusals_offer_the_override_only_where_it_can_stand(self, monkeypatch):
        """The stale arm offers the override in its narrowed sense; the at-head arm,
        where a review object at the head always refuses it, does not offer it."""
        msgs = self._base_change_refusals(monkeypatch)
        for name, msg in msgs.items():
            assert "To merge without a current Codex review" not in msg, name
            assert "\n\n" not in msg, name
            if name.startswith("stale/"):
                assert f"{self._NARROWED_BASE}: get the owner's stale-review override" in msg, name
            else:
                assert "stale-review override" not in msg, name

    def test_under_the_typed_sigil_no_base_change_refusal_offers_the_override(
        self, monkeypatch
    ):
        for name, msg in self._base_change_refusals(monkeypatch, stale_typed=True).items():
            assert "stale-review override" not in msg, name

    @pytest.mark.parametrize("reviewed", [HEAD, STALE], ids=["at-head", "stale"])
    @pytest.mark.parametrize("raw", [_base_changes(_RETARGET), "not json"], ids=["early", "unreadable"])
    def test_a_refused_override_is_never_offered_in_the_same_message(
        self, monkeypatch, reviewed, raw
    ):
        """The typed sigil's refusal follows the core's message, so that message must
        not offer the very sigil the refusal then says did not stand in."""
        self._setup(monkeypatch, _timed_review(reviewed, "2026-12-12T22:20:00Z"))
        monkeypatch.setenv("_TEST_GH_BASE_CHANGES", raw)
        monkeypatch.setenv("_TEST_GH_CODEX_SIGNAL", _signal())
        self._trivial_delta(monkeypatch)
        block, msg, verified = _mod._check_codex_reviewed_head("1", force=True)
        assert block is True and verified is None
        assert "'# stale-review-override' did not stand in" in msg
        assert "stale-review override" not in msg

    @pytest.mark.parametrize("submitted", [_READY, "2026-12-13T01:00:00Z"])
    def test_a_review_at_head_from_the_cooldown_end_on_passes(self, monkeypatch, submitted):
        self._setup(monkeypatch, _timed_review(HEAD, submitted))
        assert _mod._check_codex_reviewed_head("1") == (False, "", HEAD)
        assert _mod._FRESHNESS_PASS == {"head": HEAD, "reason": "current, after base change"}

    def test_a_review_at_head_with_no_time_refuses(self, monkeypatch):
        self._setup(monkeypatch, _timed_review(HEAD, None))
        block, msg, _ = _mod._check_codex_reviewed_head("1")
        assert block is True
        assert "no readable time" in msg

    def test_the_newest_base_change_decides(self, monkeypatch):
        """After an OLD retarget's cool-down, inside the newest one's."""
        self._setup(
            monkeypatch,
            _timed_review(HEAD, "2026-12-12T22:30:00Z"),
            base_changes=("2026-12-12T04:54:24Z", _RETARGET),
        )
        assert _mod._check_codex_reviewed_head("1")[0] is True

    def test_a_refused_review_at_head_does_not_fall_to_the_clean_signal(self, monkeypatch):
        """The owner kept the clean-signal veto: a review object at head still bars a
        clean comment there, so the block sends the reader to move the head."""
        self._setup(monkeypatch, _timed_review(HEAD, "2026-12-12T22:20:00Z"))
        monkeypatch.setattr(
            _mod,
            "_codex_clean_signal_at_head",
            lambda *a, **k: pytest.fail("the clean-signal path was consulted"),
        )
        assert _mod._check_codex_reviewed_head("1")[0] is True

    # -- arms 2 and 3: a stale review with an inline delta ---------------------------

    @pytest.mark.parametrize("arm", ["trivial", "base-advance"])
    @pytest.mark.parametrize("submitted", ["2026-12-12T22:20:00Z", None])
    def test_a_stale_review_from_before_the_cooldown_refuses(self, monkeypatch, arm, submitted):
        self._setup(monkeypatch, _timed_review(STALE, submitted))
        self._arm(monkeypatch, arm)
        block, msg, verified = _mod._check_codex_reviewed_head("1")
        assert block is True and verified is None
        assert f"it reviewed {STALE[:12]}" in msg
        assert "2026-12-12 22:42:02 UTC" in msg
        assert "newest base change" in msg

    @pytest.mark.parametrize(
        ("arm", "reason"),
        [
            ("trivial", f"STALE review of {STALE[:12]}, delta since is trivial, after base change"),
            (
                "base-advance",
                f"STALE review of {STALE[:12]}, base-advance delta inline, after base change",
            ),
        ],
    )
    def test_a_stale_review_from_the_cooldown_end_on_passes(self, monkeypatch, arm, reason):
        self._setup(monkeypatch, _timed_review(STALE, _READY))
        self._arm(monkeypatch, arm)
        assert _mod._check_codex_reviewed_head("1") == (False, "", HEAD)
        assert _mod._FRESHNESS_PASS["reason"] == reason

    # -- no base change, and when the history is read -------------------------------

    @pytest.mark.parametrize("arm", ["head", "trivial", "base-advance"])
    def test_no_base_change_leaves_every_arm_as_it_was(self, monkeypatch, arm):
        """An untimed review passes, as it did before the rule existed."""
        self._setup(
            monkeypatch, _timed_review(HEAD if arm == "head" else STALE, None), base_changes=()
        )
        self._arm(monkeypatch, arm)
        assert _mod._check_codex_reviewed_head("1") == (False, "", HEAD)
        assert "after base change" not in _mod._FRESHNESS_PASS["reason"]

    @pytest.mark.parametrize("case", ["no-review", "stale-substantial"])
    def test_no_base_change_read_when_no_arm_accepts(self, monkeypatch, case):
        if case == "no-review":
            self._setup(monkeypatch)
        else:
            self._setup(monkeypatch, _timed_review(STALE, _READY))
            monkeypatch.setattr(
                _mod, "_classify_post_review_delta", lambda r, h, repo: "substantial"
            )
            monkeypatch.setattr(_mod, "_pr_base_sha", lambda n, repo=None: None)
        monkeypatch.setattr(
            _mod,
            "_base_change_ready_at",
            lambda *a, **k: pytest.fail("the base-change history was read"),
        )
        assert _mod._check_codex_reviewed_head("1")[0] is True

    @pytest.mark.parametrize(
        "raw",
        [
            pytest.param("not json", id="garbage"),
            pytest.param("null", id="null"),
            pytest.param(json.dumps({"errors": [{"message": "x"}]}), id="errors"),
            pytest.param(_base_changes(_RETARGET, count=2), id="count-past-the-page"),
            pytest.param(_base_changes(count=1), id="count-without-nodes"),
            pytest.param(_base_changes(_RETARGET, count="1"), id="count-not-an-int"),
            pytest.param(_base_changes("not a time"), id="bad-time"),
        ],
    )
    @pytest.mark.parametrize("arm", ["head", "trivial"])
    def test_an_unreadable_base_change_history_blocks_an_accepted_review(
        self, monkeypatch, raw, arm
    ):
        self._setup(monkeypatch, _timed_review(HEAD if arm == "head" else STALE, _READY))
        self._arm(monkeypatch, arm)
        monkeypatch.setenv("_TEST_GH_BASE_CHANGES", raw)
        block, msg, verified = _mod._check_codex_reviewed_head("1")
        assert block is True and verified is None
        assert "base-change history could not be read" in msg

    # -- the reader -----------------------------------------------------------------

    def test_the_reader_returns_the_newest_change_plus_the_cooldown(self, monkeypatch):
        monkeypatch.setenv(
            "_TEST_GH_BASE_CHANGES", _base_changes("2026-12-12T04:54:24Z", _RETARGET)
        )
        assert _mod._base_change_ready_at("1") == _mod._github_time(_READY)
        monkeypatch.setenv("_TEST_GH_BASE_CHANGES", _base_changes())
        assert _mod._base_change_ready_at("1") is None

    @pytest.mark.parametrize(
        ("repo", "flags"),
        [
            ("12345/my-repo", ["-f", "owner=12345", "-f", "name=my-repo"]),
            (None, ["-F", "owner={owner}", "-F", "name={repo}"]),
        ],
    )
    def test_the_live_read_is_one_memoised_graphql_call(self, monkeypatch, repo, flags):
        monkeypatch.delenv("_TEST_GH_BASE_CHANGES", raising=False)
        seen = []

        def fake_run(argv, **kwargs):
            seen.append(argv)
            return subprocess.CompletedProcess(argv, 0, stdout=_base_changes(_RETARGET), stderr="")

        monkeypatch.setattr(_mod.subprocess, "run", fake_run)
        first = _mod._base_change_ready_at("42", repo=repo)
        assert first == _mod._github_time(_READY)
        assert _mod._base_change_ready_at("42", repo=repo) == first
        assert seen == [
            [
                "gh",
                "api",
                "graphql",
                "-f",
                f"query={_mod._BASE_CHANGES_QUERY}",
                *flags,
                "-F",
                "number=42",
            ]
        ]

    def test_a_failed_live_read_is_unreadable_and_not_memoised(self, monkeypatch):
        monkeypatch.delenv("_TEST_GH_BASE_CHANGES", raising=False)
        answers = iter(
            [
                subprocess.CompletedProcess([], 1, "", "boom"),
                subprocess.CompletedProcess([], 0, _base_changes(), ""),
            ]
        )
        monkeypatch.setattr(_mod.subprocess, "run", lambda argv, **kw: next(answers))
        assert _mod._base_change_ready_at("7") == _mod._BASE_CHANGES_UNREADABLE
        assert _mod._base_change_ready_at("7") is None

    def test_the_query_reads_only_base_changes_with_their_times(self):
        q = _mod._BASE_CHANGES_QUERY
        assert "BASE_REF_CHANGED_EVENT" in q and "last: 50" in q
        assert "filteredCount" in q and "BaseRefChangedEvent { createdAt }" in q
        assert "comments" not in q

    def test_the_review_record_carries_its_submitted_time(self, monkeypatch):
        monkeypatch.setenv(
            "_TEST_GH_CODEX_REVIEWS",
            _timed_review(STALE, "2026-12-12T22:20:00Z") + "\n" + _timed_review(HEAD, None),
        )
        assert _mod._latest_codex_review("1") == (HEAD, None)
        assert _mod._codex_reviews("1")[0]["submitted_at"] == _mod._github_time(
            "2026-12-12T22:20:00Z"
        )

    # -- the substitute ---------------------------------------------------------------

    def _substitute(self, monkeypatch, *, review_at=_NO_REVIEW, run_completed=None, runs=True):
        """``review_at``: a time, None for an untimed record, or no record at all."""
        reviews = (
            []
            if review_at is _NO_REVIEW
            else [_timed_review(HEAD, review_at, login=_DEVIN, body="Devin Review found 0 issues")]
        )
        self._setup(monkeypatch, *reviews)
        if runs:
            monkeypatch.setenv("_TEST_GH_CHECK_RUNS", _coderabbit_run(run_completed))

    def test_a_substitute_review_from_before_the_cooldown_is_not_counted(self, monkeypatch):
        self._substitute(monkeypatch, review_at="2026-12-12T22:20:00Z", runs=False)
        assert _mod._substitute_reviewers_at_head("1", HEAD) == ([], [])
        out: list = []
        block, msg, _ = _mod._check_codex_reviewed_head("1", substitute=True, substitute_out=out)
        assert block is True and not out
        assert "Not counted" in msg and _DEVIN in msg and "2026-12-12 22:42:02 UTC" in msg

    def test_a_substitute_review_from_the_cooldown_end_on_counts(self, monkeypatch):
        self._substitute(monkeypatch, review_at=_READY, runs=False)
        assert _mod._substitute_reviewers_at_head("1", HEAD) == ([_DEVIN], [])
        out: list = []
        block, _msg, verified = _mod._check_codex_reviewed_head(
            "1", substitute=True, substitute_out=out
        )
        assert block is False and verified == HEAD and out[0]["reviewers"] == [_DEVIN]

    @pytest.mark.parametrize("completed", ["2026-12-12T22:20:00Z", None])
    def test_a_check_run_finished_before_the_cooldown_is_not_counted(self, monkeypatch, completed):
        self._substitute(monkeypatch, run_completed=completed)
        assert _mod._substitute_reviewers_at_head("1", HEAD) == ([], [])
        assert _mod._SUBSTITUTE_EARLY == [_CODERABBIT]

    def test_a_check_run_finished_from_the_cooldown_end_on_counts(self, monkeypatch):
        self._substitute(monkeypatch, run_completed=_READY)
        assert _mod._substitute_reviewers_at_head("1", HEAD) == ([_CODERABBIT], [])

    def test_with_no_base_change_an_untimed_substitute_still_counts(self, monkeypatch):
        """Both an untimed review object and an untimed check run, as before the rule."""
        self._substitute(monkeypatch, review_at=None, run_completed=None)
        monkeypatch.setenv("_TEST_GH_BASE_CHANGES", _base_changes())
        assert _mod._substitute_reviewers_at_head("1", HEAD) == ([_DEVIN, _CODERABBIT], [])

    def test_an_unreadable_base_change_history_makes_the_substitute_unreadable(self, monkeypatch):
        self._substitute(monkeypatch, review_at=_READY)
        monkeypatch.setenv("_TEST_GH_BASE_CHANGES", "not json")
        assert _mod._substitute_reviewers_at_head("1", HEAD) is None
        block, msg, _ = _mod._check_codex_reviewed_head("1", substitute=True, substitute_out=[])
        assert block is True and "could not be evaluated" in msg

    def test_an_unreadable_history_found_through_a_check_run_is_unreadable_too(self, monkeypatch):
        self._substitute(monkeypatch, run_completed=_READY)
        monkeypatch.setenv("_TEST_GH_BASE_CHANGES", "not json")
        assert _mod._substitute_reviewers_at_head("1", HEAD) is None

    @pytest.mark.parametrize("elsewhere", [False, True])
    def test_the_history_is_not_read_when_nothing_at_head_would_count(
        self, monkeypatch, elsewhere
    ):
        reviews = (
            [_timed_review(STALE, _READY, login=_DEVIN, body="Devin Review found 0 issues")]
            if elsewhere
            else []
        )
        self._setup(monkeypatch, *reviews)
        monkeypatch.setattr(
            _mod,
            "_base_change_ready_at",
            lambda *a, **k: pytest.fail("the base-change history was read"),
        )
        expected = ([], [(_DEVIN, STALE)] if elsewhere else [])
        assert _mod._substitute_reviewers_at_head("1", HEAD) == expected

    # -- the --check-pr row -------------------------------------------------------------

    @pytest.mark.parametrize(
        ("kind", "login"),
        [("review", _DEVIN), ("check-run", _CODERABBIT)],
    )
    def test_the_row_says_a_review_was_set_aside_not_that_nobody_reviewed(
        self, monkeypatch, kind, login
    ):
        if kind == "review":
            self._substitute(monkeypatch, review_at="2026-12-12T22:20:00Z", runs=False)
        else:
            self._substitute(monkeypatch, run_completed="2026-12-12T22:20:00Z")
        note = _mod._substitute_available_note("1")
        assert note == (
            " — before the base-change cool-down ended (2026-12-12 22:42:02 UTC), "
            f"{login} reviewed this head"
        )

    def test_the_row_says_the_history_was_unreadable(self, monkeypatch):
        self._substitute(monkeypatch, review_at=_READY, runs=False)
        monkeypatch.setenv("_TEST_GH_BASE_CHANGES", "not json")
        assert _mod._substitute_available_note("1") == (
            " — substitute not ruled out: base-change history unreadable"
        )

    def test_the_row_is_unchanged_with_no_base_change(self, monkeypatch):
        self._substitute(monkeypatch, runs=False)
        monkeypatch.setenv("_TEST_GH_BASE_CHANGES", _base_changes())
        assert _mod._substitute_available_note("1") == ""

    # -- every new line survives the report's per-line cap --------------------------

    def _messages(self, monkeypatch):
        """Each new block message, by name."""
        got = {}
        self._setup(monkeypatch, _timed_review(HEAD, "2026-12-12T22:20:00Z"))
        got["arm1-early"] = _mod._check_codex_reviewed_head_core("12345")[1]
        self._setup(monkeypatch, _timed_review(STALE, "2026-12-12T22:20:00Z"))
        self._trivial_delta(monkeypatch)
        got["stale-early"] = _mod._check_codex_reviewed_head_core("12345")[1]
        monkeypatch.setenv("_TEST_GH_BASE_CHANGES", "not json")
        got["unreadable"] = _mod._check_codex_reviewed_head_core("12345")[1]
        self._substitute(monkeypatch, review_at="2026-12-12T22:20:00Z", runs=False)
        got["substitute-early"] = _mod._check_codex_reviewed_head(
            "1", substitute=True, substitute_out=[]
        )[1]
        return got

    def test_every_time_sha_and_remedy_line_survives_the_report_cap(self, monkeypatch):
        msgs = self._messages(monkeypatch)
        # The lines this change added (the substitute message keeps its older lines).
        facts = ("UTC", HEAD[:12], STALE[:12], "@codex review", "empty commit", "Retry")
        for name, msg in msgs.items():
            if name == "substitute-early":
                msg = "\n".join(x for x in msg.split("\n") if x.startswith("Not counted"))
            assert msg, name
            kept = _mod._sanitize_gate_text(msg).split("\n")
            carrying = [line for line in msg.split("\n") if any(f in line for f in facts)]
            assert carrying, name
            for line in carrying:
                assert len(line) <= _mod._GATE_TEXT_MAX_CHARS, (name, len(line), line)
                assert line in kept, (name, line)
        assert "Earliest '@codex review' that can count: 2026-12-12 22:42:02 UTC" in (
            msgs["arm1-early"].split("\n")
        )
        assert "Earliest '@codex review' that can count: 2026-12-12 22:42:02 UTC" in (
            msgs["stale-early"].split("\n")
        )

    def test_a_refused_clean_comment_does_not_print_the_time_twice(self, monkeypatch):
        self._setup(monkeypatch, _timed_review(STALE, "2026-12-12T22:20:00Z"))
        self._trivial_delta(monkeypatch)
        monkeypatch.setenv(
            "_TEST_GH_CODEX_SIGNAL",
            _signal(
                _clean_node(HEAD[:10], created="2026-12-12T22:14:16Z"),
                base_changes=(_RETARGET,),
            ),
        )
        block, msg, _ = _mod._check_codex_reviewed_head_core("12345")
        assert block is True
        assert "was read but not accepted" in msg
        lines = msg.split("\n")
        assert lines.count("Earliest '@codex review' that can count: 2026-12-12 22:42:02 UTC") == 1

    def test_two_readings_of_the_base_that_disagree_print_both_times(self, monkeypatch):
        # The review-object read saw a later retarget than the clean-signal read.
        self._setup(
            monkeypatch,
            _timed_review(STALE, "2026-12-12T22:20:00Z"),
            base_changes=(_RETARGET, "2026-12-12T22:30:00Z"),
        )
        self._trivial_delta(monkeypatch)
        monkeypatch.setenv(
            "_TEST_GH_CODEX_SIGNAL",
            _signal(
                _clean_node(HEAD[:10], created="2026-12-12T22:14:16Z"),
                base_changes=(_RETARGET,),
            ),
        )
        lines = _mod._check_codex_reviewed_head_core("12345")[1].split("\n")
        assert "Earliest '@codex review' that can count: 2026-12-12 22:42:02 UTC" in lines
        assert "Earliest '@codex review' that can count: 2026-12-12 23:00:00 UTC" in lines
