"""End-to-end characterization corpus for ``git_push_guard.main()``'s pr-merge arm.

This is the *safety net* slice of the review-gate-core extraction. The extraction
will move the tangled fetch/decide/aggregate logic in ``main()`` behind a
``PrFacts`` snapshot + pure decision functions + one ``UNKNOWN -> BLOCK``
aggregator. That refactor must be **behaviour-preserving**, and this module is the
oracle that proves it: it drives the WHOLE merge arm end-to-end through ``main()``
and locks, per gate, the decision (block = exit 2 / allow = exit 0) *and* the
ordering between gates.

Why a NEW module rather than more helper tests: the decision *helpers*
(``_check_mergeable``, ``_check_codex_reviewed_head``, ``_check_pr_review_findings``
, ...) are already unit-locked in ``test_merge_review_gate.py`` /
``test_git_push_guard_codex_freshness.py``. What is NOT locked anywhere is
``main()``'s **aggregation** — the gate ORDERING (freshness before findings), the
``UNKNOWN -> BLOCK`` boundary at each gate, and the INDEPENDENCE of the override
sigils (``# ci-override`` / ``# stale-review-override`` / ``# review-override`` must
each waive only their own gate) — which is exactly what the extraction restructures.

Network-free by construction. Two injection mechanisms are combined, mirroring the
real code's (fragmented) fetch surface — itself the motivation for the extraction:
  * the granular ``_TEST_GH_*`` env seams for the gates that have them
    (head sha / codex reviews / CI rollup / base ref / default branch);
  * an in-process ``subprocess.run`` router for the three gates that have NO seam
    and shell out to gh directly (mergeable, review-body comments, inline comments).
"""

from __future__ import annotations

import importlib.util
import io
import json
import subprocess
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _no_session_markers(monkeypatch):
    """The gate reads who is present from these markers. A test that wants one sets
    it; otherwise the run must not inherit the markers of the session running
    pytest, or the verdicts depend on who runs the suite."""
    for var in ("GENESIS_CC_SESSION", "GENESIS_SESSION_SUPERVISED", "GENESIS_BUILDER_KEY"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture(autouse=True)
def _hermetic_pr_files(monkeypatch):
    """Hermetic default for the hook-surface override gate's changed-files read:
    without this, force-path tests hit a LIVE `gh api pulls/N/files` call —
    green locally (gh authenticated; PR "1" of the cwd repo answers) and red in
    CI (call fails -> fail-closed block). Tests override per-case."""
    monkeypatch.setenv(
        "_TEST_GH_PR_FILES", '{"filename": "src/benign.py", "previous_filename": null}'
    )

# Load the hook module directly from THIS worktree (mirrors the freshness suite),
# so the corpus locks the behaviour of the code under test in-tree.
_WORKTREE = Path(__file__).resolve().parent.parent.parent
_GUARD = _WORKTREE / "scripts" / "hooks" / "git_push_guard.py"
_spec = importlib.util.spec_from_file_location("git_push_guard", _GUARD)
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)

HEAD = "0cd13afeb51025af5dc7bd24df1ffa57cd2babab"
STALE = "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"
REPO = "owner/repo"


@pytest.fixture(autouse=True)
def _reset_merge_deadline():
    """Start and end every case with no ``_merge_deadline`` armed. Since #2904,
    ``main()`` disarms it on exit, so this no longer repairs a leak from this file;
    it stays because ``test_rework_gate`` imports it, and because a case that arms
    the deadline some other way would otherwise leak it. The router ignores
    timeouts; the reset only keeps each case hermetic."""
    _mod._merge_deadline = None
    yield
    _mod._merge_deadline = None


@pytest.fixture(autouse=True)
def _pin_canonical_public_repo(monkeypatch):
    """The scheduled-review gate is scoped to the configured PUBLIC repo, read from
    ``~/.genesis/config/genesis.yaml`` — which exists on a dev box but NOT in CI,
    so the gate's SCOPE is environment-dependent unless pinned. Fix the canonical
    public repo to the corpus's merge target (``REPO``) via the ``_TEST_CANONICAL_
    PUBLIC_REPO`` seam, so EVERY case deterministically ENGAGES the scheduled gate
    on every host. The off-public-repo NO-OP is exercised by its own case, which
    overrides this seam to a different repo.

    Also pin ``_TEST_REQUIRED_SCHEDULED_REVIEWS`` to the two-kind policy
    (code-review + leaks): the required-kinds are config-driven from the same
    ``genesis.yaml``, so without this pin the corpus (which asserts both-required
    behavior) would read the host's real local override and go non-deterministic.
    This is deliberately the EXPANDED policy an install declares, not the shipped
    default (``leaks`` alone, ``_DEFAULT_REQUIRED_SCHEDULED_REVIEW_KINDS``) — the
    corpus exists to characterize the multi-kind gate, and pinning the default
    would leave the second-kind paths unexercised. The default itself, and the
    advisory path, are covered by their own unit tests in
    test_git_push_guard_codex_freshness.py."""
    monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", REPO)
    monkeypatch.setenv("_TEST_REQUIRED_SCHEDULED_REVIEWS", "code-review,leaks")
    # (The required-CI-workflow identity pin — _TEST_REQUIRED_CI_WORKFLOWS=CI,
    # matching the _ci() fixture's workflowName — is the shared autouse fixture in
    # tests/test_hooks/conftest.py.)
    yield


# ── injection helpers ────────────────────────────────────────────────


def _reviews_jsonl(
    *commit_ids: str,
    login: str = "chatgpt-codex-connector[bot]",
    state: str | None = None,
) -> str:
    """gh .../reviews --jq '{login, commit_id, state}' shape — one JSON object per line.

    ``state`` mirrors the production injection contract (``_codex_reviews``: "missing
    ``state`` = active"); omit it (the default) and no ``state`` key is emitted, keeping
    every pre-existing case byte-identical. Pass ``"DISMISSED"`` to exercise the freshness
    gate's dismissed-review exclusion (a dismissed review vouches for no commit)."""
    rows = []
    for c in commit_ids:
        obj = {"login": login, "commit_id": c}
        if state is not None:
            obj["state"] = state
        rows.append(json.dumps(obj))
    return "\n".join(rows)


def _scheduled_marker(
    head: str = HEAD,
    *,
    login: str = "owner",
    author_association: str = "OWNER",
    kinds: tuple[str, ...] = ("code-review", "leaks"),
) -> str:
    """_TEST_GH_SCHEDULED_COMMENTS shape — one OWNER-authored comment/review row whose
    body carries one scheduled-review marker per ``kind`` naming ``head``. One JSON object
    per line. The default argument carries BOTH kinds this corpus pins as required
    (code-review + leaks), so every pre-existing case satisfies the gate;
    scheduled-gate cases pass explicit ``kinds``.

    ``login``/``author_association`` model the trust check: a row is accepted only when
    ``login == <repo owner>`` OR ``author_association == "OWNER"``. The repo owner here is
    ``owner`` (``REPO = "owner/repo"``), so the default satisfies BOTH arms."""
    markers = "\n".join(f"<!-- genesis-scheduled-review: head={head} kind={k} -->" for k in kinds)
    body = "Scheduled review complete.\nVERDICT: PASS\n" + markers
    return json.dumps({"login": login, "author_association": author_association, "body": body})


def _ci(conclusion: str = "SUCCESS") -> str:
    """_TEST_GH_CI_ROLLUP shape — a JSON array of check-runs. Carries the canonical
    ``workflowName`` ("CI", matching the pinned required-identity policy) so the
    default green rollup satisfies the required-workflow check like a real CI run."""
    return json.dumps(
        [{"name": "test", "workflowName": "CI", "conclusion": conclusion, "status": "COMPLETED"}]
    )


_INLINE_P1_LINE = json.dumps(
    {
        "id": 1,
        "reply_to": None,
        "login": "chatgpt-codex-connector[bot]",
        "type": "Bot",
        "body": "![P1 Badge](x) something is broken",
    }
)
# A review-BODY comment carrying a blocking [P1] marker (issues/N/comments). The code
# now fetches this endpoint with `--paginate --jq '.[] | {…}'`, so gh emits one compact
# JSON object per line (JSONL), NOT a JSON array — mirror that here.
_REVIEW_BODY_P1 = json.dumps(
    {"login": "chatgpt-codex-connector[bot]", "type": "Bot", "body": "[P1] real defect"}
)
# An inline P2 badge comment — warns but does NOT block.
_INLINE_P2_LINE = json.dumps(
    {
        "id": 2,
        "reply_to": None,
        "login": "chatgpt-codex-connector[bot]",
        "type": "Bot",
        "body": "![P2 Badge](x) a minor nit",
    }
)


def _compare_json(status: str = "ahead", files=None) -> str:
    """_TEST_GH_COMPARE shape — the compare-API payload the smart-delta gate reads."""
    return json.dumps({"status": status, "files": files or []})


# ── Codex's comment stream (the `_TEST_GH_CODEX_SIGNAL` GraphQL seam) ──
# #5028b-2: `# stale-review-override` stands only on Codex's clean verdict on an
# earlier commit, read from this stream. Values are synthetic.
EARLIER = "e" * 40  # an earlier commit of the PR, the one Codex's verdict names
VERDICT_AT = "2026-11-20T10:00:00Z"
CODEX_SLUG = "chatgpt-codex-connector"  # GraphQL names an App by its bare slug


def _codex_node(
    body: str,
    *,
    created: str = VERDICT_AT,
    edited: str | None = None,
    login: str = CODEX_SLUG,
    kind: str = "Bot",
    editor: str | None = None,
    edits: tuple = (),
) -> dict:
    """One comment node; ``edits`` are ``login`` or ``(login, deletedAt)``."""
    return {
        "createdAt": created,
        "lastEditedAt": edited,
        "body": body,
        "author": {"login": login, "__typename": kind},
        "editor": {"login": editor} if editor else None,
        "userContentEdits": {
            "totalCount": len(edits),
            "nodes": [
                {"editor": {"login": who}, "deletedAt": gone}
                for who, gone in (e if isinstance(e, tuple) else (e, None) for e in edits)
            ],
        },
    }


def _code_review_row(short: str, at: str, status: str = "✅ **Completed**") -> str:
    """One Code Review table row of the summary, completed at ``at`` (its own time)."""
    return (
        f'| 📝 **Code Review** | {status} <relative-time datetime="{at}">{at}'
        f"</relative-time> | `{short}` | PR opened |\n"
    )


def _state_node(
    sha: str = EARLIER,
    *,
    status: str = "completed",
    findings=False,
    edited: str = VERDICT_AT,
    row_at: str | None = "edited",
) -> dict:
    """Codex's summary with its hidden v1 state line, edited in place by Codex. As
    measured, a completed state carries its Code Review row naming the same commit,
    completed at ``row_at`` (default: the edit time); ``row_at=None`` leaves it out."""
    review = {"commit_sha": sha, "status": status}
    if findings is not None:
        review["has_any_findings"] = findings
    state = json.dumps({"code_review": review})
    table = (
        "| Review | Status | Commit | Review trigger |\n| --- | --- | --- | --- |\n"
        + _code_review_row(sha[:7], edited if row_at == "edited" else row_at)
        if status == "completed" and row_at is not None
        else ""
    )
    return _codex_node(
        "<!-- codex-pull-request-review-summary -->\n"
        f"<!-- codex-review-state:v1 {state} -->\n## Codex Review Summary\n" + table,
        created="2026-11-20T09:00:00Z",
        edited=edited,
        editor=CODEX_SLUG,
        edits=(CODEX_SLUG,),
    )


def _limit_node(created: str) -> dict:
    return _codex_node(
        "You have reached your Codex usage limits for code reviews.", created=created
    )


def _receipt_node(short: str, created: str) -> dict:
    return _codex_node(
        "<!-- codex-review-receipt:v1 -->\nCodex Review: Didn't find any major issues. "
        f"Swish!\n\n**Reviewed commit:** `{short}`",
        created=created,
    )


def _codex_signal(*nodes: dict, base_changes: tuple = (), moves: tuple = ()) -> str:
    """The GraphQL answer `_codex_signal_evidence` reads."""
    return json.dumps(
        {
            "data": {
                "repository": {
                    "pullRequest": {
                        "comments": {"totalCount": len(nodes), "nodes": list(nodes)},
                        "timelineItems": {
                            "filteredCount": len(moves),
                            "nodes": [{"__typename": m} for m in moves[:1]],
                        },
                        "baseChanges": {
                            "filteredCount": len(base_changes),
                            "nodes": [{"createdAt": t} for t in base_changes],
                        },
                    }
                }
            }
        }
    )


def _commits_jsonl(*shas: str) -> str:
    """The `_TEST_GH_PR_COMMITS` seam, oldest first."""
    return "\n".join(
        json.dumps({"sha": s, "parents": 1, "author": "owner", "committer": "owner",
                    "message": f"commit {s[:7]}"})
        for s in shas
    )


def _seed_clean_earlier(mp, *, verdict: str = EARLIER, commits: tuple = (STALE, EARLIER, HEAD)):
    """Codex's newest word is a clean verdict on ``verdict``, an earlier commit of the
    PR than the head: `# stale-review-override` stands on it (#5028b-2)."""
    mp.setenv("_TEST_GH_CODEX_SIGNAL", _codex_signal(_state_node(verdict)))
    mp.setenv("_TEST_GH_PR_COMMITS", _commits_jsonl(*commits))


def _proc(rc: int, out: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=out, stderr="")


def _router(
    *,
    mergeable: str = "MERGEABLE",
    mergeable_rc: int = 0,
    inline_lines: str = "",
    review_lines: str = "",
    calls: list | None = None,
):
    """A ``subprocess.run`` stand-in for the three un-seamed gh calls on the merge
    path (mergeable / inline / review-body). Everything else (git config/rev-parse,
    any gh call we do not model) returns a clean no-op — correct because an explicit
    ``--repo`` avoids cwd/PR derivation and CI/base/freshness read their env seams.

    ``calls`` (when given) records ``(endpoint_label, argv_str)`` per modelled call in
    FETCH ORDER. Assertions live in the TEST, not here: a wrong-repo/wrong-PR call must
    surface as a test failure, but asserting inside ``run`` would be SWALLOWED by the
    production fail-closed/fail-open ``try/except`` around each gh call (Codex #1399).
    So a test asserts on the recorded log — that every fetch targeted the gated PR/repo,
    or that findings are NOT fetched when an earlier gate blocks."""

    def run(argv, **kwargs):  # noqa: ANN001 - subprocess.run signature
        parts = [str(a) for a in argv]
        joined = " ".join(parts)

        def _rec(label: str):
            if calls is not None:
                # record argv PARTS (not the joined string) so tests can pin the PR as
                # an exact token / path segment, not a superstring (Codex #1399 NOTE).
                calls.append((label, tuple(parts)))

        # gh pr view <pr> --repo <repo> --json mergeable --jq .mergeable
        if "mergeable" in joined:
            _rec("mergeable")
            return _proc(mergeable_rc, mergeable)
        # gh api repos/<repo>/pulls/<pr>/comments → INLINE findings (one json obj/line)
        if any("/pulls/" in a and a.endswith("/comments") for a in parts):
            _rec("inline")
            return _proc(0, inline_lines)
        # gh api repos/<repo>/issues/<pr>/comments → REVIEW-BODY findings (one json obj/line)
        if any("/issues/" in a and a.endswith("/comments") for a in parts):
            _rec("review-body")
            return _proc(0, review_lines)
        return _proc(0, "")

    return run


def _merge_cmd(
    *,
    pr: str = "100",
    repo: str | None = REPO,
    admin: bool = True,
    match: str | None = HEAD,
    body: str | None = None,
    trailer: str = "",
) -> str:
    parts = ["gh", "pr", "merge", pr]
    if repo is not None:
        parts += ["--repo", repo]
    parts.append("--squash")
    if admin:
        parts.append("--admin")
    if match is not None:
        parts += ["--match-head-commit", match]
    if body is not None:
        parts += ["--body", body]
    cmd = " ".join(parts)
    if trailer:
        cmd += " " + trailer
    return cmd


# Pin-receipt fixtures. `_PIN_FORWARD` moves the pin ahead of `_PIN_BASE`, which is
# the only condition under which the gate demands receipts.
_PIN_BASE = 'CC_VERSION="${CC_VERSION:-2.1.218}"\nNODE_MAJOR="${NODE_MAJOR:-22}"\n'
_PIN_FORWARD = 'CC_VERSION="${CC_VERSION:-2.1.246}"\nNODE_MAJOR="${NODE_MAJOR:-22}"\n'
_PIN_RECEIPTS_BODY = (
    "CC-Gate-Changelog: read (2.1.218, 2.1.246] in full from CHANGELOG.md, 2026-08-28\n"
    "CC-Gate-Soak: 2.1.246 on container 2026-08-25..2026-08-27, "
    "check_cc_running_versions.sh clean, sign-off recorded\n"
    # Kept, but no longer load-bearing: it dated from when the E2E reader (§8.12)
    # blocked on a body with no declaration, so a pin case would have failed for an
    # unrelated missing line. That reader is advisory since 2026-09-06 and can no
    # longer steal this allow. The line stays because these cases assert an ALLOW
    # and a body that answers every body-reading gate keeps the subject unambiguous.
    "E2E: none — pin bump only, no runtime surface to verify\n"
)


def _run(
    monkeypatch,
    command: str,
    *,
    head: str = HEAD,
    reviews: str | None = None,
    ci: str | None = None,
    base: str = "main",
    default: str = "main",
    compare: str | None = None,
    scheduled: str | None = None,
    head_pin: str | None = None,
    base_pin: str | None = None,
    pr_body: str | None = None,
    # E2E obligation (§8.12): the conftest pins a POST-cutoff default, so a case
    # only passes this to exercise the pre-convention exemption.
    created_at: str | None = None,
    router=None,
) -> int:
    """Drive ``main()`` in-process: granular seams via env, un-seamed gh via the
    router, command via the real stdin payload contract."""
    monkeypatch.delenv("CLAUDE_TOOL_INPUT", raising=False)  # force the stdin path
    monkeypatch.setenv("_TEST_GH_HEAD_SHA", head)
    monkeypatch.setenv(
        "_TEST_GH_CODEX_REVIEWS", _reviews_jsonl(HEAD) if reviews is None else reviews
    )
    monkeypatch.setenv("_TEST_GH_CI_ROLLUP", _ci() if ci is None else ci)
    monkeypatch.setenv("_TEST_GH_BASE_REF", base)
    monkeypatch.setenv("_TEST_GH_DEFAULT_BRANCH", default)
    monkeypatch.setenv("_TEST_GH_CODEX_COMMENTS", "")  # clean comments are diagnostic only
    # Default: a valid OWNER-authored scheduled-review marker AT head, so every
    # pre-existing case stays behaviour-identical (mirrors the default codex review
    # above). Scheduled-gate cases pass an explicit ``scheduled=`` to override.
    monkeypatch.setenv(
        "_TEST_GH_SCHEDULED_COMMENTS", _scheduled_marker(head) if scheduled is None else scheduled
    )
    if compare is not None:
        monkeypatch.setenv("_TEST_GH_COMPARE", compare)  # smart-delta seam (opt-in)
    # Pin-receipt seams, all opt-in. Left UNSET by default so every pre-existing
    # case keeps its exact behaviour: with no seam the read falls to the router,
    # which does not model it, and the gate takes its documented PLUMBING path
    # (NOTE, no block). Pin cases pass these explicitly.
    for seam, value in (
        ("_TEST_GH_HEAD_PIN_FILE", head_pin),
        ("_TEST_GH_BASE_PIN_FILE", base_pin),
        ("_TEST_GH_PR_BODY", pr_body),
        ("_TEST_GH_PR_CREATED_AT", created_at),
    ):
        if value is not None:
            monkeypatch.setenv(seam, value)
    # A case that injects a HEAD pin is describing a PR that EDITS the pin, so its
    # changed-file list has to say so. The pin gate now asks that list first — a PR
    # whose diff does not include the pin file cannot have moved it, which is what
    # stops a stale PR being judged against a base tip that moved underneath it. The
    # module-wide hermetic default (`src/benign.py` alone) is the opposite claim, and
    # leaving it in place made these cases assert a pin bump while declaring the pin
    # untouched — so the gate correctly skipped, and the cases silently stopped
    # testing the thing they are named for.
    if head_pin is not None:
        monkeypatch.setenv(
            "_TEST_GH_PR_FILES",
            json.dumps({"filename": _mod._PIN_FILE_PATH, "previous_filename": None}),
        )
    monkeypatch.setattr(_mod.subprocess, "run", router or _router())
    payload = json.dumps(
        {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}}
    )
    monkeypatch.setattr("sys.stdin", io.StringIO(payload))
    return _mod.main()


# ── the corpus ───────────────────────────────────────────────────────
# Each case is (id, thunk, expected_rc, expected_stderr_substr). The thunk closes
# over `monkeypatch` (bound in the test) and returns main()'s exit code. Blocks are
# exit 2 with a distinguishing message; allows/no-op are exit 0.

# Cases are defined as callables taking (monkeypatch) so per-case seam/router knobs
# stay local and readable.
_CASES: list[tuple[str, object, int, str]] = [
    # ── happy path: every merge gate green → no block (exit 0) ──
    (
        "happy_path_all_gates_green_allows",
        lambda mp: _run(mp, _merge_cmd()),
        0,
        "",
    ),
    # ── mergeable gate — the fail-CLOSED allowlist (the flagship invariant) ──
    (
        "mergeable_UNKNOWN_blocks",
        lambda mp: _run(mp, _merge_cmd(), router=_router(mergeable="UNKNOWN")),
        2,
        "mergeable status",
    ),
    (
        "mergeable_query_failed_None_blocks",
        lambda mp: _run(mp, _merge_cmd(), router=_router(mergeable="", mergeable_rc=1)),
        2,
        "mergeable status",
    ),
    (
        "mergeable_CONFLICTING_blocks",
        lambda mp: _run(mp, _merge_cmd(), router=_router(mergeable="CONFLICTING")),
        2,
        "merge conflicts",
    ),
    (
        # Part B diagnostics: the CONFLICTING block must NAME the CI consequence —
        # a conflicting branch suppresses pull_request CI until the base branch is merged in.
        "mergeable_CONFLICTING_explains_ci_suppression",
        lambda mp: _run(mp, _merge_cmd(), router=_router(mergeable="CONFLICTING")),
        2,
        "pull_request CI",
    ),
    (
        "mergeable_novel_state_blocks",
        lambda mp: _run(mp, _merge_cmd(), router=_router(mergeable="SOME_FUTURE_STATE")),
        2,
        "mergeable status",
    ),
    # ── CI gate — red blocks; red + conscious # ci-override continues ──
    (
        "ci_red_blocks",
        lambda mp: _run(mp, _merge_cmd(), ci=_ci("FAILURE")),
        2,
        "CI is RED",
    ),
    (
        # Found by the defect corpus: this rung did not notice a conclusion GitHub
        # adds later being ignored. The sibling job is what would vouch for the merge:
        # alone, the unknown check leaves the required workflow unproven, which blocks
        # for a different reason.
        "ci_unrecognized_conclusion_blocks",
        lambda mp: _run(
            mp,
            _merge_cmd(),
            ci=json.dumps(
                [
                    json.loads(_ci())[0],
                    {
                        "name": "a-new-check",
                        "workflowName": "CI",
                        "conclusion": "SOME_FUTURE_CONCLUSION",
                        "status": "COMPLETED",
                    },
                ]
            ),
        ),
        2,
        "CI is RED",
    ),
    (
        "ci_red_with_ci_override_continues",
        lambda mp: _run(mp, _merge_cmd(trailer="# ci-override"), ci=_ci("FAILURE")),
        0,
        "consciously accepted",
    ),
    # ── base-branch invariant ──
    (
        "base_not_default_blocks",
        lambda mp: _run(mp, _merge_cmd(), base="stacked-feature", default="main"),
        2,
        "base branch is not the repo default",
    ),
    # ── Codex freshness ──
    (
        "no_codex_review_blocks",
        lambda mp: _run(mp, _merge_cmd(), reviews=""),
        2,
        "has not reviewed the current head",
    ),
    (
        "stale_codex_review_blocks",
        lambda mp: _run(mp, _merge_cmd(), reviews=_reviews_jsonl(STALE)),
        2,
        "has not reviewed the current head",
    ),
    # ── TOCTOU binding to the verified head ──
    (
        "fresh_review_but_no_match_head_blocks",
        lambda mp: _run(mp, _merge_cmd(match=None)),
        2,
        "bound to the Codex-verified head",
    ),
    (
        "shadow_body_flag_blocks",
        lambda mp: _run(mp, _merge_cmd(body="squash message")),
        2,
        "shadow the",
    ),
    (
        "match_head_mismatch_blocks",
        lambda mp: _run(mp, _merge_cmd(match=STALE)),
        2,
        "does not equal",
    ),
    # ── inline P1 findings block (freshness already clean) ──
    (
        "inline_P1_finding_blocks",
        lambda mp: _run(mp, _merge_cmd(), router=_router(inline_lines=_INLINE_P1_LINE)),
        2,
        "inline review gate did not pass",
    ),
    # ── ORDERING: freshness runs BEFORE the finding scans. With BOTH a missing
    #    review AND a would-be inline P1, the block message must be the FRESHNESS
    #    one — proving the extraction can't reorder these gates. ──
    (
        "freshness_precedes_findings_ordering",
        lambda mp: _run(
            mp,
            _merge_cmd(),
            reviews="",
            router=_router(inline_lines=_INLINE_P1_LINE),
        ),
        2,
        "has not reviewed the current head",
    ),
    # ── merge argv gates (pre-fetch) ──
    (
        "merge_without_admin_blocks",
        lambda mp: _run(mp, "gh pr merge 100 --repo owner/repo --squash"),
        2,
        "without --admin",
    ),
    (
        "merge_unresolvable_repo_blocks",
        lambda mp: _run(
            mp, "gh pr merge 100 --repo $X --squash --admin --match-head-commit " + HEAD
        ),
        2,
        "cannot determine which repository",
    ),
    (
        "compound_double_merge_blocks",
        lambda mp: _run(
            mp,
            "gh pr merge 1 --repo owner/repo --admin && gh pr merge 2 --repo owner/repo --admin",
        ),
        2,
        "multiple publish/merge operations",
    ),
    # ── review-body findings block (F2 — the 2nd scanner; ordered AFTER binding,
    #    BEFORE the inline scan — a reorder the extraction could make undetected) ──
    (
        "review_body_P1_finding_blocks",
        lambda mp: _run(mp, _merge_cmd(), router=_router(review_lines=_REVIEW_BODY_P1)),
        2,
        "review-body gate did not pass",
    ),
    # ── override-sigil INDEPENDENCE (F3 — highest-risk gap: the extraction's
    #    unified force-plumbing must NOT collapse the two sigils into one) ──
    (
        # `# stale-review-override` waives freshness only on Codex's clean verdict on an
        # earlier commit (#5028b-2), and the merge is bound to the head.
        "stale_override_stands_on_a_clean_earlier_verdict_allows",
        lambda mp: (
            _seed_clean_earlier(mp),
            _run(mp, _merge_cmd(trailer="# stale-review-override"), reviews=""),
        )[1],
        0,
        "stands under '# stale-review-override'",
    ),
    (
        "stale_override_unbound_blocks",
        lambda mp: (
            _seed_clean_earlier(mp),
            _run(mp, _merge_cmd(match=None, trailer="# stale-review-override"), reviews=""),
        )[1],
        2,
        "Codex clean-earlier-verified",
    ),
    (
        # No Codex verdict at all: the override does not stand in.
        "stale_override_without_a_codex_verdict_blocks",
        lambda mp: (
            mp.setenv("_TEST_GH_CODEX_SIGNAL", _codex_signal()),
            _run(mp, _merge_cmd(trailer="# stale-review-override"), reviews=""),
        )[1],
        2,
        "did not stand in: Codex has posted no verdict on this PR",
    ),
    (
        # `# review-override` waives the finding scans → a review-body P1 allows
        # (freshness + binding still satisfied by a fresh review + match-head).
        "review_override_waives_findings_allows",
        lambda mp: _run(
            mp,
            _merge_cmd(trailer="# review-override"),
            router=_router(review_lines=_REVIEW_BODY_P1),
        ),
        0,
        "",
    ),
    (
        # THE CROSS (most important): the FINDINGS sigil must NOT waive freshness —
        # a no-review PR still blocks on freshness. Locks the #1366-hardened boundary.
        "review_override_does_NOT_waive_freshness_blocks",
        lambda mp: _run(mp, _merge_cmd(trailer="# review-override"), reviews=""),
        2,
        "has not reviewed the current head",
    ),
    # ── smart-delta: a STALE review whose delta is review-trivial ALLOWS, still
    #    bound to head (F4 — a positive-evidence allow inside the fail-closed gate) ──
    (
        "smart_delta_trivial_stale_review_allows",
        lambda mp: _run(
            mp, _merge_cmd(), reviews=_reviews_jsonl(STALE), compare=_compare_json("identical")
        ),
        0,
        "review-trivial",
    ),
    # ── inline P2 warns but does NOT block (F5) ──
    (
        "inline_P2_finding_warns_but_allows",
        lambda mp: _run(mp, _merge_cmd(), router=_router(inline_lines=_INLINE_P2_LINE)),
        0,
        "[P2]",
    ),
    # ── Codex #1399 hardening: coverage the round-1/2 reviews missed ──
    # (Codex-P1) stale-override must NOT waive the FINDINGS scans — the symmetric half
    # of the review-override cross above: it waives freshness+base, but a review-body
    # P1 still blocks.
    (
        "stale_override_does_NOT_waive_findings_blocks",
        lambda mp: (
            _seed_clean_earlier(mp),
            _run(
                mp,
                _merge_cmd(trailer="# stale-review-override"),
                reviews="",
                router=_router(review_lines=_REVIEW_BODY_P1),
            ),
        )[1],
        2,
        "review-body gate did not pass",
    ),
    # (Codex-P2) CI-"unknown" is a deliberately fail-OPEN gate — a read we could NOT
    # complete (empty stdout / malformed JSON) must ALLOW, so a transient API hiccup
    # can't wedge merges. This is DISTINCT from "absent" (a readable empty rollup =
    # zero checks = CI genuinely did not run), which fail-CLOSES on the canonical repo
    # (below). NOTE: CI is not the ONLY fail-open path — the review-body and inline
    # finding SCANS also fail open on an unreadable read (git_push_guard.py
    # _scan_unreadable, non-strict). That scanner-unreadable path is a distinct axis
    # carried to Slice 3 (PrFacts decision level, follow-up 086bd8e3), not exercised here.
    (
        "ci_empty_string_unknown_fails_open_allows",
        lambda mp: _run(mp, _merge_cmd(), ci=""),
        0,
        "",
    ),
    (
        "ci_malformed_unknown_fails_open_allows",
        lambda mp: _run(mp, _merge_cmd(), ci="not-json"),
        0,
        "",
    ),
    # ── CI "absent" (readable empty rollup) — CI never ran. On the CANONICAL repo
    # (where CI always runs) this fail-CLOSES: a conflicting branch or a dropped
    # pull_request trigger leaves an empty check set, and merging it would be an
    # UN-CI'd merge. Waivable by the same conscious `# ci-override`. Off the canonical
    # repo (a repo that may legitimately have no CI) it stays fail-OPEN. ──
    (
        "ci_absent_on_canonical_blocks",
        lambda mp: _run(mp, _merge_cmd(), ci="[]"),
        2,
        "No CI checks",
    ),
    (
        "ci_absent_with_ci_override_continues",
        lambda mp: _run(mp, _merge_cmd(trailer="# ci-override"), ci="[]"),
        0,
        "consciously accepted",
    ),
    (
        "ci_absent_off_canonical_fails_open_allows",
        lambda mp: (
            mp.setenv("_TEST_CANONICAL_PUBLIC_REPO", "owner/some-other-public-repo"),
            _run(mp, _merge_cmd(), ci="[]"),
        )[1],
        0,
        "",
    ),
    # ── CI "incomplete" (partial rollup) — the #1484-P2 residual, now enforced: the
    # checks that ARE present are green, but a REQUIRED workflow (default "CI", from
    # merge_gate.required_ci_workflows) never contributed a verdict — e.g. a lone green
    # CodeQL after a workflow-specific trigger drop. Canonical-scoped like "absent",
    # waivable by the same conscious `# ci-override`. ──
    (
        "ci_incomplete_missing_required_workflow_blocks",
        lambda mp: _run(
            mp,
            _merge_cmd(),
            ci=json.dumps(
                [
                    {
                        "name": "Analyze (python)",
                        "workflowName": "CodeQL",
                        "conclusion": "SUCCESS",
                        "status": "COMPLETED",
                    }
                ]
            ),
        ),
        2,
        "required CI workflow",
    ),
    (
        "ci_incomplete_with_ci_override_continues",
        lambda mp: _run(
            mp,
            _merge_cmd(trailer="# ci-override"),
            ci=json.dumps(
                [
                    {
                        "name": "Analyze (python)",
                        "workflowName": "CodeQL",
                        "conclusion": "SUCCESS",
                        "status": "COMPLETED",
                    }
                ]
            ),
        ),
        0,
        "consciously accepted",
    ),
    (
        "ci_incomplete_off_canonical_fails_open_allows",
        lambda mp: (
            mp.setenv("_TEST_CANONICAL_PUBLIC_REPO", "owner/some-other-public-repo"),
            _run(
                mp,
                _merge_cmd(),
                ci=json.dumps(
                    [
                        {
                            "name": "Analyze (python)",
                            "workflowName": "CodeQL",
                            "conclusion": "SUCCESS",
                            "status": "COMPLETED",
                        }
                    ]
                ),
            ),
        )[1],
        0,
        "",
    ),
    # (Codex-P1) smart-delta NEGATIVE control: the trivial-stale allow must stay BOUND
    # to head — the same trivial delta with NO --match-head-commit blocks (a refactor
    # that dropped verified_head on this path would selectively disengage TOCTOU).
    (
        "smart_delta_trivial_unbound_blocks",
        lambda mp: _run(
            mp,
            _merge_cmd(match=None),
            reviews=_reviews_jsonl(STALE),
            compare=_compare_json("identical"),
        ),
        2,
        "bound to the Codex-verified head",
    ),
    # #4933: `# review-override` no longer waives a floor finding the scan can see.
    (
        "inline_override_leaves_P1_blocking",
        lambda mp: _run(
            mp,
            _merge_cmd(trailer="# review-override"),
            router=_router(inline_lines=_INLINE_P1_LINE),
        ),
        2,
        "always-fix floor",
    ),
    # (follow-up 535648be) numberless merge + explicit --repo → fail CLOSED (can't
    # resolve the PR; a cwd-branch number gated against a named repo = the wrong-PR class).
    (
        "pr_num_None_fail_closed_blocks",
        lambda mp: _run(mp, "gh pr merge --repo owner/repo --squash --admin"),
        2,
        "cannot resolve which PR",
    ),
    # ── Codex #1399 round-2 batch (2026-08-18): complete the sigil-independence
    #    matrix + the dismissed-review freshness state. Each locks CURRENT behaviour;
    #    the one-line source mutation that flips it is noted per case (verify-RED). ──
    #
    # (Codex-P1 3788128906) stale-override × INLINE P1: the INLINE half of
    # `stale_override_does_NOT_waive_findings_blocks` (which uses the review-BODY scan).
    # The two scanners are wired independently, so a refactor could route stale_override
    # into only ONE of them. `# stale-review-override` waives freshness+base (verified_head
    # → None, binding skipped), the review-body scan is clean, but the inline P1 still
    # BLOCKS. verify-RED: pass `force=stale_override` at the inline call site → allows.
    (
        "stale_override_does_NOT_waive_inline_findings_blocks",
        lambda mp: (
            _seed_clean_earlier(mp),
            _run(
                mp,
                _merge_cmd(trailer="# stale-review-override"),
                reviews="",
                router=_router(inline_lines=_INLINE_P1_LINE),
            ),
        )[1],
        2,
        "inline review gate did not pass",
    ),
    # (Codex-P1 3788128908) `# ci-override` is scoped to the CI gate ALONE — it must not
    # act as a global force. The existing `ci_red_with_ci_override_continues` case has
    # every downstream gate green, so it can't tell "CI-scoped" from "global force". These
    # three bound the consequential downstream gates: with red CI + `# ci-override`, an
    # inline P1 / a review-body P1 / a missing review must EACH still block. (base-mismatch
    # and stale-review combos are document-accepted siblings → Slice 3.) verify-RED for the
    # two findings cases: `force_override = merge_seg.override or ci_override` → they allow.
    (
        "ci_override_does_NOT_waive_inline_findings_blocks",
        lambda mp: _run(
            mp,
            _merge_cmd(trailer="# ci-override"),
            ci=_ci("FAILURE"),
            router=_router(inline_lines=_INLINE_P1_LINE),
        ),
        2,
        "inline review gate did not pass",
    ),
    (
        "ci_override_does_NOT_waive_review_body_findings_blocks",
        lambda mp: _run(
            mp,
            _merge_cmd(trailer="# ci-override"),
            ci=_ci("FAILURE"),
            router=_router(review_lines=_REVIEW_BODY_P1),
        ),
        2,
        "review-body gate did not pass",
    ),
    (
        # ci_override must not waive FRESHNESS either (freshness reads stale_override, not
        # ci_override). verify-RED: `force=ci_override or stale_override` on the freshness
        # check → this allows.
        "ci_override_does_NOT_waive_freshness_blocks",
        lambda mp: _run(
            mp,
            _merge_cmd(trailer="# ci-override"),
            ci=_ci("FAILURE"),
            reviews="",
        ),
        2,
        "has not reviewed the current head",
    ),
    # (Codex-P1 3788128914) a DISMISSED review AT the current head does NOT satisfy
    # freshness — a dismissed review vouches for no commit (_codex_review_commit_ids skips
    # DISMISSED, :1024). Distinct from the absent/stale cases: the sha MATCHES head, only
    # the state disqualifies it. verify-RED: drop the `!= "DISMISSED"` filter → allows.
    (
        "dismissed_review_at_head_blocks",
        lambda mp: _run(mp, _merge_cmd(), reviews=_reviews_jsonl(HEAD, state="DISMISSED")),
        2,
        "has not reviewed the current head",
    ),
    # ── Scheduled Claude review gate (owner-authored marker at HEAD) ──
    # An owner marker naming the CURRENT head → the gate is satisfied → merge allowed.
    (
        "scheduled_review_at_head_allows",
        lambda mp: _run(mp, _merge_cmd(), scheduled=_scheduled_marker(HEAD)),
        0,
        "",
    ),
    # A marker naming a STALE sha does NOT vouch for the current head → block.
    (
        "scheduled_review_stale_sha_blocks",
        lambda mp: _run(mp, _merge_cmd(), scheduled=_scheduled_marker(STALE)),
        2,
        "scheduled Claude review(s) missing",
    ),
    # No scheduled review at all (didn't run / rate-limited) → fail-closed block.
    (
        "scheduled_review_absent_blocks",
        lambda mp: _run(mp, _merge_cmd(), scheduled=""),
        2,
        "scheduled Claude review(s) missing",
    ),
    # SCOPE: the gate is scoped to the configured PUBLIC repo only. Same absent-marker
    # scenario as above, but the merge targets a repo OTHER than the canonical public
    # one → the gate NO-OPS and the merge is ALLOWED (the required routines run only on
    # the public repo, so they cannot be required elsewhere). Verify-RED: without the
    # scope guard this blocks exactly like ``scheduled_review_absent_blocks``.
    (
        "scheduled_review_absent_off_public_repo_allows",
        lambda mp: (
            mp.setenv("_TEST_CANONICAL_PUBLIC_REPO", "owner/some-other-public-repo"),
            _run(mp, _merge_cmd(), scheduled=""),
        )[1],
        0,
        "",
    ),
    # SCOPE, converse: an UNDETERMINABLE canonical repo (empty seam → None) fails CLOSED
    # — the gate ENGAGES rather than silently disarming, so an absent marker still blocks.
    (
        "scheduled_review_absent_uncertain_scope_blocks",
        lambda mp: (
            mp.setenv("_TEST_CANONICAL_PUBLIC_REPO", ""),
            _run(mp, _merge_cmd(), scheduled=""),
        )[1],
        2,
        "scheduled Claude review(s) missing",
    ),
    # A marker from a NON-owner author (login != owner, association != OWNER) is NOT
    # trusted → treated as absent → block.
    (
        "scheduled_review_non_owner_author_blocks",
        lambda mp: _run(
            mp,
            _merge_cmd(),
            scheduled=_scheduled_marker(HEAD, login="randouser", author_association="CONTRIBUTOR"),
        ),
        2,
        "scheduled Claude review(s) missing",
    ),
    # Owner-login match is case-INSENSITIVE (GitHub logins are canonically cased, but
    # fold both sides as defense-in-depth): a marker whose login differs only in case
    # from the repo owner, with a non-OWNER association, is still trusted → allows.
    (
        "scheduled_review_owner_login_case_insensitive_allows",
        lambda mp: _run(
            mp,
            _merge_cmd(),
            scheduled=_scheduled_marker(HEAD, login="OWNER", author_association="NONE"),
        ),
        0,
        "",
    ),
    # BOTH required kinds must be present at head: a marker for only code-review (leaks
    # routine did not run) blocks, naming the missing kind.
    (
        "scheduled_review_only_code_review_blocks_missing_leaks",
        lambda mp: _run(
            mp, _merge_cmd(), scheduled=_scheduled_marker(HEAD, kinds=("code-review",))
        ),
        2,
        "leaks",
    ),
    # ...and only leaks (code-review routine did not run) blocks too.
    (
        "scheduled_review_only_leaks_blocks_missing_code_review",
        lambda mp: _run(mp, _merge_cmd(), scheduled=_scheduled_marker(HEAD, kinds=("leaks",))),
        2,
        "code-review",
    ),
    # A status-suffixed value (`head=<sha>/failed`, `kind=leaks/failed`) must NOT be
    # captured as a clean prefix — the value has to be terminated by whitespace or the
    # marker-block end, else a failed/corrupt routine output would satisfy the gate.
    (
        "scheduled_review_suffixed_head_blocks",
        lambda mp: _run(
            mp,
            _merge_cmd(),
            scheduled=json.dumps(
                {
                    "login": "owner",
                    "author_association": "OWNER",
                    "body": (
                        f"<!-- genesis-scheduled-review: head={HEAD}/failed kind=code-review -->\n"
                        f"<!-- genesis-scheduled-review: head={HEAD} kind=leaks -->"
                    ),
                }
            ),
        ),
        2,
        "code-review",  # the suffixed code-review head is not captured → missing
    ),
    (
        "scheduled_review_suffixed_kind_blocks",
        lambda mp: _run(
            mp,
            _merge_cmd(),
            scheduled=json.dumps(
                {
                    "login": "owner",
                    "author_association": "OWNER",
                    "body": (
                        f"<!-- genesis-scheduled-review: head={HEAD} kind=leaks/failed -->\n"
                        f"<!-- genesis-scheduled-review: head={HEAD} kind=code-review -->"
                    ),
                }
            ),
        ),
        2,
        "leaks",  # the suffixed leaks kind is not captured → missing
    ),
    # A DISMISSED owner review no longer vouches — its marker (even for all kinds at head)
    # is ignored, so the gate blocks (mirrors the Codex-freshness dismissed handling).
    (
        "scheduled_review_dismissed_blocks",
        lambda mp: _run(
            mp,
            _merge_cmd(),
            scheduled=json.dumps(
                {
                    "login": "owner",
                    "author_association": "OWNER",
                    "state": "DISMISSED",
                    "body": (
                        f"<!-- genesis-scheduled-review: head={HEAD} kind=code-review -->\n"
                        f"<!-- genesis-scheduled-review: head={HEAD} kind=leaks -->"
                    ),
                }
            ),
        ),
        2,
        "scheduled Claude review(s) missing",
    ),
    # A PENDING review is an unpublished DRAFT — its marker (even for all kinds at head)
    # must NOT satisfy the gate (a producer that created but never submitted the review).
    (
        "scheduled_review_pending_draft_blocks",
        lambda mp: _run(
            mp,
            _merge_cmd(),
            scheduled=json.dumps(
                {
                    "login": "owner",
                    "author_association": "OWNER",
                    "state": "PENDING",
                    "body": (
                        f"<!-- genesis-scheduled-review: head={HEAD} kind=code-review -->\n"
                        f"<!-- genesis-scheduled-review: head={HEAD} kind=leaks -->"
                    ),
                }
            ),
        ),
        2,
        "scheduled Claude review(s) missing",
    ),
    # The marker means "ran CLEAN": a review whose body carries a blocking finding
    # ([P1]/HARD BLOCK/### ERROR) is rejected even with both markers at head → block.
    (
        "scheduled_review_with_blocking_finding_blocks",
        lambda mp: _run(
            mp,
            _merge_cmd(),
            scheduled=json.dumps(
                {
                    "login": "owner",
                    "author_association": "OWNER",
                    "body": (
                        "### ERROR\n[P1] null deref in foo()\n"
                        f"<!-- genesis-scheduled-review: head={HEAD} kind=code-review -->\n"
                        f"<!-- genesis-scheduled-review: head={HEAD} kind=leaks -->"
                    ),
                }
            ),
        ),
        2,
        "scheduled Claude review(s) missing",
    ),
    # Clean-wins: a body that MENTIONS a blocking token but also carries a clean verdict
    # (VERDICT: PASS) is treated as clean → the markers count → allow. (Same rule as the
    # bot finding scanners.)
    (
        "scheduled_review_blocking_mention_but_clean_verdict_allows",
        lambda mp: _run(
            mp,
            _merge_cmd(),
            scheduled=json.dumps(
                {
                    "login": "owner",
                    "author_association": "OWNER",
                    "body": (
                        "Scanned for [P1] issues — VERDICT: PASS\n"
                        f"<!-- genesis-scheduled-review: head={HEAD} kind=code-review -->\n"
                        f"<!-- genesis-scheduled-review: head={HEAD} kind=leaks -->"
                    ),
                }
            ),
        ),
        0,
        "",
    ),
    # The # scheduled-review-override sigil consciously waives the gate → an absent
    # scheduled review still merges.
    (
        "scheduled_override_waives_absent_review_allows",
        lambda mp: _run(mp, _merge_cmd(trailer="# scheduled-review-override"), scheduled=""),
        0,
        "",
    ),
    # ── sigil INDEPENDENCE: the scheduled sigil and the stale sigil are separate ──
    # # stale-review-override waives Codex freshness+base, NOT the scheduled gate: an
    # absent scheduled review still blocks even with a fresh-review waiver.
    (
        "stale_override_does_NOT_waive_scheduled_blocks",
        lambda mp: (
            _seed_clean_earlier(mp),
            _run(
                mp,
                _merge_cmd(trailer="# stale-review-override"),
                reviews="",
                scheduled="",
            ),
        )[1],
        2,
        "scheduled Claude review(s) missing",
    ),
    # # scheduled-review-override waives ONLY the scheduled gate, NOT Codex freshness:
    # a no-review PR still blocks on freshness (which runs first).
    (
        "scheduled_override_does_NOT_waive_freshness_blocks",
        lambda mp: _run(mp, _merge_cmd(trailer="# scheduled-review-override"), reviews=""),
        2,
        "has not reviewed the current head",
    ),
    # ── pin-receipt gate — BEHAVIOURAL, driven through main() ─────────────
    # The wiring tests beside the checker assert only that the call site appears
    # in the SOURCE TEXT. That cannot detect a DEAD gate: change `if should_block:`
    # to `if False:` and each of them still passes, because the substring is still
    # present. These drive the real merge arm, so the gate has to actually decide.
    (
        "pin_forward_without_receipts_blocks_through_main",
        lambda mp: _run(
            mp, _merge_cmd(), head_pin=_PIN_FORWARD, base_pin=_PIN_BASE, pr_body="no receipts"
        ),
        2,
        "missing 2 required gate receipt(s)",
    ),
    (
        "pin_forward_with_both_receipts_allows_through_main",
        lambda mp: _run(
            mp,
            _merge_cmd(),
            head_pin=_PIN_FORWARD,
            base_pin=_PIN_BASE,
            pr_body=_PIN_RECEIPTS_BODY,
        ),
        0,
        "",
    ),
    # ── E2E obligation (§8.12) — ADVISORY, never blocking ───────────────────
    # These drive the REAL merge command through the hook, which is the only
    # thing that proves a verdict: MEASURED on the blocking version, replacing
    # the enforcement branch with `if False:` left the call in place and all 147
    # tests stayed green. A grep proves a call exists; only an exit code proves
    # what it DOES. The exit code these now assert is 0 — the owner reversed the
    # hard-fail on 2026-09-06 because the block never made the JUDGMENT
    # deterministic (an LLM decides either way; a block only guarantees a
    # sentence exists, not that it is true) while taxing every merge on an n=2
    # justification. The obligation lives in the per-merge row instead.
    (
        "e2e_declaration_absent_is_advisory_not_blocking",
        lambda mp: _run(mp, _merge_cmd(), pr_body="A body that never decided.\n"),
        0,
        "no post-merge E2E decision",  # the NOTE still fires, on a passing merge
    ),
    (
        "e2e_none_with_reason_allows_merge",
        lambda mp: _run(
            mp, _merge_cmd(), pr_body="E2E: none — docs only, no runtime surface\n"
        ),
        0,
        "",
    ),
    (
        "e2e_plan_allows_merge",
        lambda mp: _run(
            mp, _merge_cmd(), pr_body="E2E: restart the server and curl the health endpoint\n"
        ),
        0,
        "",
    ),
    (
        "e2e_bare_none_is_advisory_not_blocking",
        lambda mp: _run(mp, _merge_cmd(), pr_body="E2E: none\n"),
        0,
        "no post-merge E2E decision",
    ),
    (
        "e2e_pre_cutoff_pr_is_exempt_at_merge",
        lambda mp: _run(
            mp, _merge_cmd(), pr_body="an old body, no declaration\n", created_at="2020-01-01T00:00:00Z"
        ),
        0,
        "",
    ),
    # "Advisory" has to mean the merge arm CONTINUES INTO the blocking gates, not
    # merely that it exits 0 when everything downstream is already green — which is
    # all the five cases above can prove, since they run with every other gate
    # passing. The blocking version `return 2`'d here, so every later check was
    # skipped for exactly this population; if a future edit "tidies" the advisory
    # branch with an early `return 0`, Codex-at-head freshness, the TOCTOU head
    # binding and both finding scans go silently unenforced on every PR that lacks
    # an E2E line, and the cases above stay green. This is the same shape as the
    # `if False:` mutation measured on the blocking version (see the comment above),
    # one gate further on. So: undeclared body AND a stale Codex review — the
    # DOWNSTREAM gate must still be the thing that decides. (Kimi P2, 2026-09-06.)
    (
        "e2e_advisory_does_not_short_circuit_downstream_gates",
        lambda mp: _run(
            mp,
            _merge_cmd(),
            pr_body="A body that never decided.\n",
            reviews=_reviews_jsonl(STALE),
        ),
        2,
        "has not reviewed the current head",
    ),
    # The case above pins only the FIRST downstream gate. An early return placed
    # after freshness would still bypass everything later while it stayed green.
    #
    # COUNT THE GATES FROM THE CODE, NOT FROM THIS COMMENT. As of 2026-09-06 the
    # merge arm runs FIVE gates after the E2E advisory: Codex freshness
    # (git_push_guard.py:6761), the TOCTOU head binding (:6785), the review-body
    # scan (:6797), the inline scan (:6814), and the scheduled-Claude review
    # (:6855). There is one case below for each.
    #
    # An earlier revision of this comment said "one case per remaining gate" while
    # covering four of the five — the scheduled-review gate was unpinned, and a
    # `return 0` before :6845 left the entire suite green with every required
    # scheduled review unenforced for exactly this population. Three consecutive
    # review rounds each added the gates the previous reviewer named and each
    # stopped one short; what broke the run was enumerating the arm from the
    # source instead of from the last finding. If you add a gate to that arm, add
    # a case here and update the list above — the list is load-bearing.
    #
    # Each case leaves everything upstream of the gate under test clean, so that
    # gate is the only thing that can produce the block.
    (
        "e2e_advisory_still_reaches_head_binding",
        lambda mp: _run(
            mp,
            _merge_cmd(match=None),
            pr_body="A body that never decided.\n",
        ),
        2,
        "bound to the Codex-verified head",
    ),
    (
        "e2e_advisory_still_reaches_review_body_scan",
        lambda mp: _run(
            mp,
            _merge_cmd(),
            pr_body="A body that never decided.\n",
            router=_router(review_lines=_REVIEW_BODY_P1),
        ),
        2,
        "review-body gate did not pass",
    ),
    (
        "e2e_advisory_still_reaches_inline_scan",
        lambda mp: _run(
            mp,
            _merge_cmd(),
            pr_body="A body that never decided.\n",
            router=_router(inline_lines=_INLINE_P1_LINE),
        ),
        2,
        "inline review gate did not pass",
    ),
    (
        "e2e_advisory_still_reaches_scheduled_review",
        lambda mp: _run(
            mp,
            _merge_cmd(),
            pr_body="A body that never decided.\n",
            scheduled="",
        ),
        2,
        "scheduled Claude review(s) missing",
    ),
    # ── SAME CLASS, PRE-EXISTING MEMBERS: the `# ci-override` paths ────────────
    # The E2E advisory is not the only "print a NOTE and continue" path in the
    # merge arm — the CI gate has two, and their ids say `_continues` while
    # nothing checked that anything continues: both asserted exit 0 with every
    # downstream gate green, which is the shape this file's own comment above
    # calls insufficient ("only an exit code proves what it DOES"). MEASURED
    # 2026-09-06: a `return 0` after the CI-absent NOTE left 699 tests green.
    # Covered here rather than filed, because "fix the class" means the
    # population and not just the member this PR happened to touch — the whole
    # point of the round that found it. One downstream gate each is enough to
    # catch an early return; the per-gate enumeration above belongs to the path
    # this PR actually changes.
    (
        "ci_absent_override_still_reaches_inline_scan",
        lambda mp: _run(
            mp,
            _merge_cmd(trailer="# ci-override"),
            ci="[]",
            router=_router(inline_lines=_INLINE_P1_LINE),
        ),
        2,
        "inline review gate did not pass",
    ),
    (
        "ci_incomplete_override_still_reaches_inline_scan",
        lambda mp: _run(
            mp,
            _merge_cmd(trailer="# ci-override"),
            ci=json.dumps(
                [
                    {
                        "name": "Analyze (python)",
                        "workflowName": "CodeQL",
                        "conclusion": "SUCCESS",
                        "status": "COMPLETED",
                    }
                ]
            ),
            router=_router(inline_lines=_INLINE_P1_LINE),
        ),
        2,
        "inline review gate did not pass",
    ),
    (
        "pin_unchanged_allows_through_main",
        lambda mp: _run(
            mp,
            _merge_cmd(),
            head_pin=_PIN_BASE,
            base_pin=_PIN_BASE,
            # "no receipts" is the point of THIS case (an unchanged pin needs none);
            # the E2E line is present only so the allow is not stolen by a different
            # body-reading gate (§8.12).
            pr_body="no receipts\nE2E: none — unchanged pin, no runtime surface\n",
        ),
        0,
        "",
    ),
    (
        "pin_file_deleted_at_head_blocks_through_main",
        lambda mp: _run(
            mp, _merge_cmd(), head_pin="__absent__", base_pin=_PIN_BASE, pr_body="deletes the pin"
        ),
        2,
        "ABSENT at the PR head",
    ),
    (
        "pin_gate_is_waived_by_no_override_sigil",
        lambda mp: _run(
            mp,
            _merge_cmd(trailer="# ci-override review-override scheduled-review-override"),
            head_pin=_PIN_FORWARD,
            base_pin=_PIN_BASE,
            pr_body="no receipts",
        ),
        2,
        "missing 2 required gate receipt(s)",
    ),
]


# Only `# ci-override` waives red CI. Found by the defect corpus: nothing failed when
# `# review-override` also waived it. From the guard's own list, so a new sigil is
# covered the day it is added.
_CASES += [
    (
        f"ci_red_with_{sigil}_still_blocks",
        lambda mp, sigil=sigil: _run(mp, _merge_cmd(trailer=f"# {sigil}"), ci=_ci("FAILURE")),
        2,
        "CI is RED",
    )
    for sigil in _mod._KNOWN_SIGILS
    if sigil != "ci-override"
]


@pytest.mark.parametrize(
    "case_id,thunk,expected_rc,expected_msg", _CASES, ids=[c[0] for c in _CASES]
)
def test_merge_gate_aggregation(case_id, thunk, expected_rc, expected_msg, monkeypatch, capsys):
    rc = thunk(monkeypatch)
    err = capsys.readouterr().err
    assert rc == expected_rc, f"{case_id}: expected exit {expected_rc}, got {rc}. stderr:\n{err}"
    if expected_msg:
        assert expected_msg in err, f"{case_id}: {expected_msg!r} not in stderr:\n{err}"


def test_merge_arm_advisory_follows_the_flag_not_the_message_text(monkeypatch, capsys):
    """The merge arm decides from the RETURNED FLAG, never from the message prose.

    Behavioural lock. The equivalent assertion in test_e2e_plan_gate.py was a
    negative grep for the literal `e2e_msg.startswith`, which pins a variable
    SPELLING: MEASURED 2026-09-06 that renaming the local and reinstating the
    re-derivation left that lock green while the forbidden behaviour was back.
    A name is the cheapest thing in a refactor to change.

    Here the classifier is made to return `declared` under a label that does NOT
    start with "ok"/"n/a". Any arm that re-derives severity from the text emits
    the undeclared NOTE on a PR the report calls declared — the exact
    report/enforcement divergence — and this test fails however it is spelled."""
    monkeypatch.setattr(_mod, "_check_e2e_plan", lambda *a, **k: (False, "declared (plan)"))
    rc = _run(monkeypatch, _merge_cmd())
    err = capsys.readouterr().err
    assert rc == 0, f"a declared PR must not be blocked. stderr:\n{err}"
    assert "no post-merge E2E decision" not in err, (
        "the merge arm emitted the UNDECLARED advisory for a declaration the "
        "classifier reported as present — it is reading the message text, not "
        f"the returned flag. stderr:\n{err}"
    )


def test_findings_not_fetched_when_freshness_blocks(monkeypatch):
    """Fetch-order / TOCTOU (Codex #1399): when the freshness gate blocks, NEITHER
    finding endpoint is queried. Locks the ordering as a FETCH property (not merely a
    returned-error priority) — a refactor that fetched findings before confirming a
    current review would let a review published mid-fetch pass freshness with its own
    P1 comments unscanned. Proven via the router's call log."""
    calls: list = []
    rc = _run(
        monkeypatch,
        _merge_cmd(),
        reviews="",  # no current review → freshness blocks
        router=_router(inline_lines=_INLINE_P1_LINE, review_lines=_REVIEW_BODY_P1, calls=calls),
    )
    assert rc == 2
    labels = [label for label, _argv in calls]
    assert "inline" not in labels and "review-body" not in labels, (
        f"findings were fetched despite a freshness block (TOCTOU risk): {labels}"
    )


def test_merge_fetches_target_the_gated_pr_and_repo(monkeypatch):
    """Repo/PR threading (Codex #1399): on a clean merge, all three un-seamed fetches
    (mergeable + both finding scanners) run AND every one targets the gated PR+repo.
    A refactor that dropped ``--repo`` from mergeability, or emitted a finding endpoint
    for the wrong PR/repo (the 2026-07-26 wrong-repo class), would still receive these
    fixtures — so the assertion is on the recorded call log, outside the production
    try/except that would otherwise swallow an in-router assert."""
    calls: list = []
    rc = _run(monkeypatch, _merge_cmd(), router=_router(calls=calls))
    assert rc == 0
    labels = [label for label, _parts in calls]
    assert set(labels) >= {
        "mergeable",
        "inline",
        "review-body",
    }, f"a merge fetch was skipped: {labels}"
    # Pin the PR as an exact argv token (mergeable) / path segment (the api scanners),
    # never a loose substring — so a mis-thread to PR 1000 or repo owner/repo-fork fails.
    pr = "100"
    for label, parts in calls:
        if label == "mergeable":
            ok = pr in parts and REPO in parts
        elif label == "inline":
            ok = f"repos/{REPO}/pulls/{pr}/comments" in parts
        else:  # review-body
            ok = f"repos/{REPO}/issues/{pr}/comments" in parts
        assert ok, f"{label} fetch off-target: {parts}"


def test_e3_stale_override_gates_positional_pr_not_flag_value(monkeypatch):
    """E3 (2026-08-19) — wrong-PR resolution. gh parses ``gh pr merge --subject 123 5``
    as subject="123" + PR **5** (the trailing positional), but the old
    ``_extract_pr_number`` returned **123** (the ``--subject`` VALUE) → every gate
    then checked the WRONG PR. The shadow-flag belt now refuses ``--subject`` on
    EVERY merge, so the witness uses ``--match-head-commit 123``: another value flag
    whose value the resolver must skip, and one the belt allows. Under
    ``# stale-review-override`` (which waives freshness and the binding, so ``123``
    binds nothing) the command flows into the finding scanners. An inline P1 seeded
    on PR 5 (the true gh target) must BLOCK, and the scan must target PR 5, never
    123. A resolver reading the value → 123 → clean scan → exit 0. Proven on the
    router's call log (assert in the TEST frame, Codex #1399). Since #5028b-2 no
    sigil drops the binding, so the witness is `--match-head-commit <HEAD> 5` with
    Codex current at the head: the resolver must still skip the flag's value."""
    calls: list = []

    def router(argv, **kwargs):  # noqa: ANN001 - subprocess.run signature
        parts = [str(a) for a in argv]
        if "mergeable" in " ".join(parts):
            return _proc(0, "MERGEABLE")
        if any("/pulls/" in a and a.endswith("/comments") for a in parts):
            calls.append(("inline", tuple(parts)))
            # P1 lives only on the TRUE target (PR 5); the wrong PR (123) sees nothing.
            hit = f"repos/{REPO}/pulls/5/comments" in parts
            return _proc(0, _INLINE_P1_LINE if hit else "")
        if any("/issues/" in a and a.endswith("/comments") for a in parts):
            calls.append(("review-body", tuple(parts)))
            return _proc(0, "")  # no review-body comments (JSONL: empty output)
        return _proc(0, "")

    cmd = (
        f"gh pr merge --match-head-commit {HEAD} 5 --repo owner/repo --squash --admin"
        "  # stale-review-override"
    )
    rc = _run(monkeypatch, cmd, router=router)
    assert rc == 2, f"expected a block on PR 5's inline P1, got exit {rc}"
    inline = [parts for label, parts in calls if label == "inline"]
    assert inline, "inline findings were never fetched"
    assert all(f"repos/{REPO}/pulls/5/comments" in parts for parts in inline), inline
    assert not any(f"repos/{REPO}/pulls/123/comments" in parts for parts in inline), (
        f"findings scanned the WRONG PR (123, the --subject value): {inline}"
    )


def _report_env(monkeypatch, *, scheduled: str, head: str = HEAD):
    """Seed every OTHER gate green so ``check_pr_report`` isolates the scheduled line.
    The scheduled gate itself runs for real against the ``scheduled`` seam."""
    monkeypatch.setenv("_TEST_GH_HEAD_SHA", head)
    monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", _reviews_jsonl(head))
    monkeypatch.setenv("_TEST_GH_CODEX_COMMENTS", "")
    monkeypatch.setenv("_TEST_GH_SCHEDULED_COMMENTS", scheduled)
    # The BLOCKING `rework` row: an empty sent-back list makes it n/a (green).
    monkeypatch.setenv("_TEST_GH_REWORK_SENT_BACK", "")
    monkeypatch.setattr(_mod, "_check_mergeable", lambda n, repo=None: "MERGEABLE")
    monkeypatch.setattr(_mod, "_pr_ci_status", lambda n, repo=None: ("green", []))
    monkeypatch.setattr(_mod, "_check_base_is_default", lambda n, repo=None: (False, ""))
    monkeypatch.setattr(
        _mod, "_check_pr_review_findings", lambda n, repo=None, force=False: (False, "")
    )
    monkeypatch.setattr(
        _mod, "_check_inline_review_findings", lambda n, repo=None, force=False, uncounted_out=None, head=None: (False, "")
    )


def test_check_pr_report_includes_scheduled_line_ok(monkeypatch, capsys):
    """The canonical report prints a ``scheduled-claude`` line and PASSES when an
    owner marker names the current head (shares the enforcement function, strict mode)."""
    _report_env(monkeypatch, scheduled=_scheduled_marker(HEAD))
    rc = _mod.check_pr_report("100", repo=REPO)
    out = capsys.readouterr().out
    assert "scheduled-claude:" in out
    sched_line = next(ln for ln in out.splitlines() if ln.startswith("scheduled-claude"))
    assert "ok (at head)" in sched_line
    assert rc == 0


def test_check_pr_report_names_an_outside_contribution_exemption(monkeypatch, capsys):
    """An outside fork PR with no leaks marker PASSES, and the row says the review
    was not required -- never 'ok (at head)', which would claim a review ran."""
    _report_env(monkeypatch, scheduled="")
    monkeypatch.setenv("_TEST_REQUIRED_SCHEDULED_REVIEWS", "leaks")  # the shipped default
    monkeypatch.setenv(
        "_TEST_GH_OUTSIDE_PR",
        json.dumps(
            {
                "headRefOid": HEAD,
                "baseRefName": "main",
                "isCrossRepository": True,
                "authorAssociation": "FIRST_TIME_CONTRIBUTOR",
                "author": {"__typename": "User", "login": "outsider"},
                "userContentEdits": {"totalCount": 0, "nodes": []},
                "timelineItems": {"filteredCount": 0, "nodes": []},
                "forcePushes": {"filteredCount": 0, "nodes": []},
                "headMoves": {"filteredCount": 0},
                "reopens": {"filteredCount": 0},
            }
        ),
    )
    monkeypatch.setenv(
        "_TEST_GH_PR_COMMITS",
        json.dumps(
            {
                "sha": HEAD,
                "parents": 1,
                "author": "outsider",
                "committer": "outsider",
                "message": "fix",
            }
        ),
    )
    monkeypatch.setenv(
        "_TEST_GH_ROLLUP_WITH_HEAD",
        json.dumps(
            {
                "headRefOid": HEAD,
                "statusCheckRollup": [
                    {"name": "leak-detector", "workflowName": "CI", "conclusion": "SUCCESS"}
                ],
            }
        ),
    )
    rc = _mod.check_pr_report("100", repo=REPO)
    out = capsys.readouterr().out
    sched_line = next(ln for ln in out.splitlines() if ln.startswith("scheduled-claude"))
    assert "leaks not required: outside contribution by outsider" in sched_line
    assert "at head" not in sched_line
    assert rc == 0, out


@pytest.mark.parametrize(
    "result, shown",
    [
        (
            {"status": "ok", "count": 5, "gate_surface": False, "rounds": [], "legacy_heads": 0},
            "PAST TERMINAL",
        ),
        ({"status": "unknown", "errors": ["graphql_unreadable"]}, "unreadable (graphql_unreadable)"),
    ],
)
def test_the_rounds_row_is_advisory_and_never_moves_the_verdict(monkeypatch, capsys, result, shown):
    """The ``rounds`` row itself only displays. Since owner rulings 3f6ad6fb and
    cc17ee20 (2026-11-25) the budget's BLOCKING half is the ``terminal-head`` row:
    an unreadable budget, or a past-terminal one with no placeable terminal head,
    blocks there, and that is the report's only failure."""
    _report_env(monkeypatch, scheduled=_scheduled_marker(HEAD))
    monkeypatch.delenv("_TEST_ROUNDS_ROW", raising=False)
    monkeypatch.setattr(_mod._review_budget, "evaluate_pr", lambda *a, **k: result)
    monkeypatch.setenv("_TEST_TERMINAL_BUDGET", json.dumps(result))
    rc = _mod.check_pr_report("100", repo=REPO)
    out = capsys.readouterr().out
    row = next(ln for ln in out.splitlines() if ln.startswith("rounds"))
    assert shown in row
    assert "BLOCK" not in row
    term = next(ln for ln in out.splitlines() if ln.startswith("terminal-head"))
    assert term.startswith("terminal-head  : BLOCK"), out
    assert "1 gate(s) would block" in out
    assert rc == 1, out


@pytest.mark.parametrize("note_behaviour", ["fires", "silent", "raises"])
def test_the_no_change_note_is_wired_and_never_moves_the_verdict(
    monkeypatch, capsys, note_behaviour
):
    """The report hands the rounds row's budget to ``_no_change_note`` and prints
    what it returns. Firing, silent or raising, the verdict stays green."""
    _report_env(monkeypatch, scheduled=_scheduled_marker(HEAD))
    # `terminal_state` because the terminal-head row reads this budget too, and an
    # ok budget that does not place the PR against its terminal round blocks there.
    budget = {"status": "ok", "current_head": HEAD, "terminal_state": "below"}
    seen = {}

    def fake_rounds(pr_num, repo=None, budget_out=None, read_out=None):
        for out in (budget_out, read_out):
            if out is not None:
                out.append(budget)
        return "x"

    def fake_note(pr_num, repo, got):
        seen["budget"] = got
        if note_behaviour == "raises":
            raise RuntimeError("boom")
        return "NOTE: PR #100 — wired" if note_behaviour == "fires" else None

    monkeypatch.setattr(_mod, "_rounds_row", fake_rounds)
    monkeypatch.setattr(_mod, "_no_change_note", fake_note)
    rc = _mod.check_pr_report("100", repo=REPO)
    out = capsys.readouterr().out
    assert seen["budget"] is budget
    assert ("NOTE: PR #100 — wired" in out) is (note_behaviour == "fires")
    assert rc == 0, out


@pytest.mark.parametrize("row_behaviour", ["partial", "ok", "raises"])
def test_the_delivery_row_blocks_unless_ok(monkeypatch, capsys, row_behaviour):
    """#5029: the delivery row is BLOCKING. A settled read leaves the verdict and the
    merge-with line as a report with a passing row prints them; anything else, a read
    that raises included, is a failure that names the owner's decision in words."""
    _report_env(monkeypatch, scheduled=_scheduled_marker(HEAD))
    rc_pinned = _mod.check_pr_report("100", repo=REPO)
    pinned = capsys.readouterr().out
    monkeypatch.delenv("_TEST_DELIVERY_ROW", raising=False)
    monkeypatch.setattr(_mod, "_scheduled_gate_applies", lambda repo: True)

    def fake_text(pr_num, repo, head):
        if row_behaviour == "raises":
            raise RuntimeError("boom")
        return ("DELIVERS at head", True) if row_behaviour == "ok" else ("PARTIAL at head", False)

    monkeypatch.setattr(_mod, "_delivery_row_text", fake_text)
    rc = _mod.check_pr_report("100", repo=REPO)
    out = capsys.readouterr().out
    row = next(ln for ln in out.splitlines() if ln.startswith("delivery"))
    shown = {
        "raises": "BLOCK — could not check",
        "ok": "ok (DELIVERS",
        "partial": "BLOCK — PARTIAL",
    }
    assert shown[row_behaviour] in row
    assert rc_pinned == 0, pinned
    if row_behaviour == "ok":
        assert rc == 0, out
        merge_with = [ln for ln in out.splitlines() if ln.startswith("merge-with")]
        assert merge_with, out  # else the comparison below compares nothing
        assert merge_with == [ln for ln in pinned.splitlines() if ln.startswith("merge-with")]
    else:
        assert rc != 0, out
        assert "get the owner's delivery-read waiver" in out, out
        assert "# delivery-override" not in out, out  # the decision in words, never the sigil


def test_check_pr_report_scheduled_absent_fails_verdict(monkeypatch, capsys):
    """An absent scheduled review is a FAILURE line and flips the report's verdict —
    the report must not diverge from the always-fail-closed enforcement gate."""
    _report_env(monkeypatch, scheduled="")
    rc = _mod.check_pr_report("100", repo=REPO)
    out = capsys.readouterr().out
    sched_line = next(ln for ln in out.splitlines() if ln.startswith("scheduled-claude"))
    assert "BLOCK" in sched_line
    assert rc == 1


def test_check_pr_report_e2e_row_is_advisory_and_never_flips_the_verdict(monkeypatch, capsys):
    """The `e2e-plan` row reports, and NEVER counts toward the report's verdict.

    Until this existed, the ONLY reference to `e2e-plan` anywhere in tests/ was a
    source-string grep asserting the label appears in the file. MEASURED
    2026-09-06: re-adding `failures += 1 if undeclared else 0` to the report arm —
    the report blocking a PR the merge arm allows, which is precisely the
    divergence the arm's own comment forbids — left the whole suite green.

    Locks three things no grep can: the row is labelled `advisory`, the remedy
    tail is rendered under it, and the verdict stays 0."""
    _report_env(monkeypatch, scheduled=_scheduled_marker(HEAD))
    monkeypatch.setenv("_TEST_GH_PR_BODY", "A body that never decided.\n")
    monkeypatch.setenv("_TEST_GH_PR_CREATED_AT", "2099-01-01T00:00:00Z")
    rc = _mod.check_pr_report("100", repo=REPO)
    out = capsys.readouterr().out
    e2e_line = next(ln for ln in out.splitlines() if ln.startswith("e2e-plan"))
    assert "advisory" in e2e_line, e2e_line
    assert "BLOCK" not in e2e_line, "an advisory row must not wear the blocking label"
    assert "E2E: none —" in out, (
        "the remedy tail must reach the operator — an advisory minus its remedy "
        "is the strongest argument for ignoring it"
    )
    assert rc == 0, (
        "an undeclared E2E flipped the report's verdict while the merge arm allows "
        "it — report and enforcement disagreeing is the one thing this report rests "
        "on not doing"
    )


def test_check_pr_report_ci_absent_fails_verdict_on_canonical(monkeypatch, capsys):
    """A readable-empty CI rollup ("absent") on the canonical repo is a FAILURE line and
    flips the report's verdict — the report must not say "all gates pass" while the
    enforcement arm would block an un-CI'd merge (report/gate never disagree)."""
    _report_env(monkeypatch, scheduled=_scheduled_marker(HEAD))
    monkeypatch.setattr(_mod, "_pr_ci_status", lambda n, repo=None: ("absent", []))
    monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", REPO)
    rc = _mod.check_pr_report("100", repo=REPO)
    out = capsys.readouterr().out
    ci_line = next(ln for ln in out.splitlines() if ln.startswith("ci "))
    assert "absent" in ci_line
    assert "no ci checks" in out.lower()  # the BLOCK hint line
    assert rc == 1


def test_check_pr_report_ci_absent_off_canonical_does_not_fail(monkeypatch, capsys):
    """Off the canonical repo, "absent" stays fail-OPEN — the report does NOT count it
    as a failure (a repo that legitimately has no CI must not be false-blocked)."""
    _report_env(monkeypatch, scheduled=_scheduled_marker(HEAD))
    monkeypatch.setattr(_mod, "_pr_ci_status", lambda n, repo=None: ("absent", []))
    monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", "owner/some-other-public-repo")
    rc = _mod.check_pr_report("100", repo=REPO)
    out = capsys.readouterr().out
    assert "no ci checks" not in out.lower()
    assert rc == 0


def test_check_pr_report_ci_incomplete_fails_verdict_on_canonical(monkeypatch, capsys):
    """A partial rollup missing a required workflow ("incomplete") on the canonical repo
    is a FAILURE line and flips the report's verdict — the report must not say green
    while the enforcement arm would block (report/gate never disagree)."""
    _report_env(monkeypatch, scheduled=_scheduled_marker(HEAD))
    monkeypatch.setattr(_mod, "_pr_ci_status", lambda n, repo=None: ("incomplete", ["CI"]))
    monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", REPO)
    rc = _mod.check_pr_report("100", repo=REPO)
    out = capsys.readouterr().out
    ci_line = next(ln for ln in out.splitlines() if ln.startswith("ci "))
    assert "incomplete" in ci_line
    assert "CI" in ci_line  # the missing workflow is named via problem_checks
    assert "required ci workflow" in out.lower()  # the BLOCK hint line
    assert rc == 1


def test_check_pr_report_ci_incomplete_off_canonical_does_not_fail(monkeypatch, capsys):
    """Off the canonical repo, "incomplete" stays fail-OPEN — another repo's CI may
    legitimately be named differently (or not exist), so the report must not count it."""
    _report_env(monkeypatch, scheduled=_scheduled_marker(HEAD))
    monkeypatch.setattr(_mod, "_pr_ci_status", lambda n, repo=None: ("incomplete", ["CI"]))
    monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", "owner/some-other-public-repo")
    rc = _mod.check_pr_report("100", repo=REPO)
    out = capsys.readouterr().out
    assert "required ci workflow" not in out.lower()
    assert rc == 0


def test_check_pr_report_no_merge_with_when_scheduled_blocks(monkeypatch, capsys):
    """The actionable ``merge-with`` command must NOT be printed when a later gate (the
    scheduled review) would block — otherwise the report suggests a mergeable PR that is
    not. (Codex P2: merge-with was emitted right after codex-at-head, before this gate.)"""
    _report_env(monkeypatch, scheduled="")  # scheduled gate blocks
    rc = _mod.check_pr_report("100", repo=REPO)
    out = capsys.readouterr().out
    assert "merge-with" not in out, "merge-with printed despite a blocking scheduled gate"
    assert rc == 1


def test_check_pr_report_prints_merge_with_when_all_pass(monkeypatch, capsys):
    """When EVERY gate passes, the report prints the bound merge-with command."""
    _report_env(monkeypatch, scheduled=_scheduled_marker(HEAD))
    rc = _mod.check_pr_report("100", repo=REPO)
    out = capsys.readouterr().out
    assert "merge-with" in out
    assert "--match-head-commit" in out
    assert rc == 0


def test_check_pr_report_scheduled_na_off_public_repo(monkeypatch, capsys):
    """Off the public repo the report prints an honest ``n/a`` for the scheduled line
    (not a misleading ``ok``) and the gate does NOT count as a failure — even with NO
    marker present, since the gate is out of scope there."""
    monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", "owner/some-other-public-repo")
    _report_env(monkeypatch, scheduled="")  # no marker at all
    rc = _mod.check_pr_report("100", repo=REPO)
    out = capsys.readouterr().out
    sched_line = next(ln for ln in out.splitlines() if ln.startswith("scheduled-claude"))
    assert "n/a" in sched_line and "public repo" in sched_line
    assert "BLOCK" not in sched_line
    assert rc == 0  # scheduled no-op does not fail the verdict off the public repo


# ── scope helpers (unit) ─────────────────────────────────────────────
def test_scheduled_gate_applies_matches_public_repo(monkeypatch):
    """The gate ENGAGES iff the merge target IS the canonical public repo."""
    monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", "owner/public")
    assert _mod._scheduled_gate_applies("owner/public") is True
    assert _mod._scheduled_gate_applies("OWNER/PUBLIC") is True  # case-insensitive
    assert _mod._scheduled_gate_applies("https://github.com/owner/public") is True  # normalized
    assert _mod._scheduled_gate_applies("owner/other") is False  # a different repo no-ops


def test_scheduled_gate_applies_fails_closed_on_uncertainty(monkeypatch):
    """Undeterminable canonical repo (None) or unknown target → ENGAGE (never silently
    disarm the gate on the repo it protects)."""
    monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", "")  # → None
    assert _mod._scheduled_gate_applies("owner/anything") is True
    monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", "owner/public")
    assert _mod._scheduled_gate_applies(None) is True
    assert _mod._scheduled_gate_applies("") is True


def test_canonical_public_repo_seam(monkeypatch):
    """The seam yields a normalized owner/repo, or None when empty (the fail-closed
    branch)."""
    monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", "WingedGuardian/GENesis-AGI")
    assert _mod._canonical_public_repo() == "WingedGuardian/GENesis-AGI"
    monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", "")
    assert _mod._canonical_public_repo() is None


def test_canonical_public_repo_reads_genesis_yaml(monkeypatch, tmp_path):
    """Direct coverage of the config-file read path (not the seam): the canonical
    repo is the declared github.user/public_repo, and a missing file fails closed
    to None."""
    monkeypatch.delenv("_TEST_CANONICAL_PUBLIC_REPO", raising=False)
    cfg = tmp_path / "genesis.yaml"
    cfg.write_text("github:\n  user: WingedGuardian\n  public_repo: GENesis-AGI\n")
    monkeypatch.setattr(_mod.os.path, "expanduser", lambda p: str(cfg))
    assert _mod._canonical_public_repo() == "WingedGuardian/GENesis-AGI"
    # Missing/unreadable config → None (fail-closed → gate engages).
    monkeypatch.setattr(_mod.os.path, "expanduser", lambda p: str(tmp_path / "absent.yaml"))
    assert _mod._canonical_public_repo() is None
    # A github section missing the keys → None too.
    cfg.write_text("github:\n  user: WingedGuardian\n")  # no public_repo
    monkeypatch.setattr(_mod.os.path, "expanduser", lambda p: str(cfg))
    assert _mod._canonical_public_repo() is None


def test_enforcement_surfaces_note_on_off_public_repo_no_op(monkeypatch, capsys):
    """Provision-or-surface: when the scheduled gate no-ops because the merge targets
    a repo other than the canonical public one, the ENFORCEMENT path emits an advisory
    stderr NOTE (naming both repos) rather than silently disarming — so a drifted
    genesis.yaml is visible. The merge still proceeds (exit 0)."""
    monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", "owner/some-other-public-repo")
    rc = _run(monkeypatch, _merge_cmd(), scheduled="")  # no marker, but off-repo → allow
    err = capsys.readouterr().err
    assert rc == 0
    assert "scheduled-review gate n/a" in err
    assert "owner/some-other-public-repo" in err  # names the canonical public repo


# ── the Codex stand-in: `# substitute-review` (owner standing order, 2026-09-24) ──
# Driven through main() because the load-bearing properties live in the merge ARM,
# not in the helper: the owner approves IN CONVERSATION and the sigil records it,
# so the gate shows NO permission prompt (ruling f7e8d2ed, 2026-09-24); a
# dispatched session is REFUSED; every later hard block still applies; the merge
# stays bound to the substitute-verified head; and the override log marks a row
# whose stand-in was actually used.

_DEVIN = "devin-ai-integration[bot]"


def _devin_at(head: str = HEAD, *, has_body: bool = True) -> str:
    # `has_body` is explicit: the reader defaults an ABSENT field to True, so a
    # fixture that omitted it could never show the requirement is enforced.
    return json.dumps(
        {"login": _DEVIN, "commit_id": head, "state": "COMMENTED", "has_body": has_body}
    )


def _asked(out: str) -> bool:
    return '"permissionDecision": "ask"' in out or '"permissionDecision":"ask"' in out


def test_substitute_review_proceeds_with_a_note_and_no_prompt(monkeypatch, capsys):
    """Owner ruling f7e8d2ed: approval is given in chat, the sigil records it."""
    rc = _run(
        monkeypatch,
        _merge_cmd(trailer="# substitute-review"),
        reviews=_devin_at(),
    )
    captured = capsys.readouterr()
    assert rc == 0
    assert not _asked(captured.out), "the stand-in still raised a permission prompt"
    assert "devin-ai-integration[bot]" in captured.err and HEAD[:12] in captured.err
    assert "stands in for Codex" in captured.err
    assert "format unknown" not in captured.err  # a known format reads as before


def test_an_unknown_format_stand_in_is_named_as_unscored_at_merge(monkeypatch, capsys):
    """Informed consent: the merge NOTE says when nothing scores the stand-in's
    findings yet."""
    rc = _run(
        monkeypatch,
        _merge_cmd(trailer="# substitute-review"),
        reviews=json.dumps(
            {"login": "acme-review[bot]", "commit_id": HEAD, "state": "COMMENTED", "has_body": True}
        ),
    )
    captured = capsys.readouterr()
    assert rc == 0, captured.err
    assert (
        f"{HEAD[:12]}; acme-review[bot] (format unknown: its findings are not scored yet) "
        f"reviewed that exact head"
    ) in captured.err


def test_substitute_review_is_refused_in_a_dispatched_session(monkeypatch, capsys):
    monkeypatch.setenv("GENESIS_CC_SESSION", "1")
    rc = _run(
        monkeypatch,
        _merge_cmd(trailer="# substitute-review"),
        reviews=_devin_at(),
    )
    captured = capsys.readouterr()
    assert rc == 2, "an unattended session merged on a substitute nobody approved"
    assert not _asked(captured.out)
    assert "dispatched session" in captured.err


_OWNER_ONLY = (
    "# ci-override",
    "# stale-review-override",
    "# review-override",
    "# scheduled-review-override",
    "# substitute-review",
    "# rework-override",
    "# delivery-override",
    "# main-batch-override",
    "# floor-accept=4242",
)


@pytest.mark.parametrize("trailer", _OWNER_ONLY)
def test_every_owner_only_sigil_is_refused_with_no_owner_present(monkeypatch, capsys, trailer):
    """Each of these records the owner's yes for one PR. A dispatched session has
    nobody who could have given it, and a merge cannot be undone."""
    monkeypatch.setenv("GENESIS_CC_SESSION", "1")
    monkeypatch.delenv("GENESIS_SESSION_SUPERVISED", raising=False)
    rc = _run(monkeypatch, _merge_cmd(trailer=trailer), reviews=_devin_at())
    captured = capsys.readouterr()
    assert rc == 2, f"{trailer} merged in a session with no owner present"
    assert not _asked(captured.out)
    assert f"'{trailer.split('=')[0]}'" in captured.err
    assert "no owner is present in this session" in captured.err


def test_an_owner_attended_conversation_may_use_an_owner_only_sigil(monkeypatch, capsys):
    """A channel conversation carries the dispatched marker AND the supervised one:
    the owner is present, so the yes recorded by the sigil can be real (owner
    ruling 2026-12-12)."""
    monkeypatch.setenv("GENESIS_CC_SESSION", "1")
    monkeypatch.setenv("GENESIS_SESSION_SUPERVISED", "1")
    rc = _run(monkeypatch, _merge_cmd(trailer="# substitute-review"), reviews=_devin_at())
    captured = capsys.readouterr()
    assert rc == 0, captured.err
    assert "stands in for Codex" in captured.err


def test_a_detached_slot_builder_is_refused_an_owner_only_sigil(monkeypatch, capsys):
    """The slot door's detached builder carries GENESIS_BUILDER_KEY and no
    GENESIS_CC_SESSION (it must still push its PR); nobody attends it."""
    monkeypatch.delenv("GENESIS_CC_SESSION", raising=False)
    monkeypatch.setenv("GENESIS_BUILDER_KEY", "b-123")
    rc = _run(monkeypatch, _merge_cmd(trailer="# stale-review-override"), reviews=_devin_at())
    captured = capsys.readouterr()
    assert rc == 2, "a detached builder used an override nobody approved"
    assert "'# stale-review-override'" in captured.err


def test_a_refused_owner_only_sigil_is_logged_blocked_and_dispatched(
    monkeypatch, capsys, tmp_path
):
    """The attempt itself is the signal the override log exists to keep."""
    log_dir = tmp_path / "overrides"
    monkeypatch.setenv("GENESIS_MERGE_OVERRIDE_DIR", str(log_dir))
    monkeypatch.setenv("GENESIS_CC_SESSION", "1")
    monkeypatch.delenv("GENESIS_SESSION_SUPERVISED", raising=False)
    rc = _run(monkeypatch, _merge_cmd(trailer="# ci-override"), reviews=_devin_at())
    assert rc == 2
    rows = [
        json.loads(line)
        for f in sorted(log_dir.iterdir())
        for line in f.read_text().splitlines()
        if line.strip()
    ]
    assert [(r["sigil"], r["outcome"], r["session"]) for r in rows] == [
        ("ci-override", "blocked", "dispatched")
    ]


def test_a_plain_merge_in_a_dispatched_session_is_not_refused_by_this_rule(monkeypatch, capsys):
    """The refusal is about the sigil, never the merge: with no sigil the gates
    decide as before."""
    monkeypatch.setenv("GENESIS_CC_SESSION", "1")
    _run(monkeypatch, _merge_cmd(), reviews=_devin_at())
    assert "no owner is present in this session" not in capsys.readouterr().err


def test_substitute_review_without_a_review_at_head_still_blocks(monkeypatch, capsys):
    rc = _run(
        monkeypatch,
        _merge_cmd(trailer="# substitute-review"),
        reviews=_devin_at(STALE),
    )
    err = capsys.readouterr().err
    assert rc == 2
    assert "no other reviewer's review at head" in err


def test_a_body_less_record_at_head_does_not_substitute(monkeypatch, capsys):
    """An empty-body record is the wrapper GitHub creates for a thread reply."""
    rc = _run(
        monkeypatch,
        _merge_cmd(trailer="# substitute-review"),
        reviews=_devin_at(has_body=False),
    )
    captured = capsys.readouterr()
    assert rc == 2, "a thread-reply wrapper stood in for a review of the head"
    assert not _asked(captured.out)
    assert "no other reviewer's review at head" in captured.err


def test_without_the_sigil_a_substitute_review_changes_nothing(monkeypatch, capsys):
    rc = _run(monkeypatch, _merge_cmd(), reviews=_devin_at())
    captured = capsys.readouterr()
    assert rc == 2, "a Devin review at head satisfied freshness with no sigil and no ask"
    assert "substitute-review approval" in captured.err  # the block names the route


def test_stale_refused_falls_through_to_substitute(monkeypatch, capsys):
    """Owner ruling 2026-12-14 (Q1, replacing 2026-09-24's "stale wins"): when the
    stale override's freshness half does not stand, `# substitute-review` beside it
    is tried; the merge is bound to the substitute's head."""
    monkeypatch.setenv("_TEST_GH_CODEX_SIGNAL", _codex_signal(_limit_node(VERDICT_AT)))
    rc = _run(
        monkeypatch,
        _merge_cmd(trailer="# stale-review-override substitute-review"),
        reviews=_devin_at(),
    )
    captured = capsys.readouterr()
    assert rc == 0, captured.err
    assert not _asked(captured.out)
    assert "stands in for Codex under '# substitute-review'" in captured.err


def test_the_sigil_is_inert_when_codex_reviewed_the_head(monkeypatch, capsys):
    rows = "\n".join([_reviews_jsonl(HEAD), _devin_at()])
    rc = _run(monkeypatch, _merge_cmd(trailer="# substitute-review"), reviews=rows)
    captured = capsys.readouterr()  # ONE read: a second one returns empty streams
    assert rc == 0
    assert not _asked(captured.out), "the owner was asked about a substitute Codex made unnecessary"
    assert "stands in for Codex" not in captured.err, "a stand-in was used though Codex is current"


def test_a_substitute_never_waives_a_later_hard_block(monkeypatch, capsys):
    """The stand-in answers the freshness check only: an unresolved P1 still BLOCKS."""
    rc = _run(
        monkeypatch,
        _merge_cmd(trailer="# substitute-review"),
        reviews=_devin_at(),
        router=_router(inline_lines=_INLINE_P1_LINE),
    )
    captured = capsys.readouterr()
    assert rc == 2
    assert not _asked(captured.out)
    # Both halves, or a broken stand-in would pass this too (the freshness gate
    # also returns 2): the stand-in ENGAGED, and the P1 is what blocked.
    assert "stands in for Codex" in captured.err, captured.err
    assert "inline review gate did not pass" in captured.err, captured.err


def test_a_substitute_merge_stays_bound_to_the_substitute_head(monkeypatch, capsys):
    rc = _run(
        monkeypatch,
        _merge_cmd(match=None, trailer="# substitute-review"),
        reviews=_devin_at(),
    )
    err = capsys.readouterr().err
    assert rc == 2, "an unbound merge proceeded on a substitute review"
    assert "devin-ai-integration[bot]-verified" in err


def test_the_override_log_records_a_substitute_merge(monkeypatch, capsys):
    import os as _os

    log_dir = Path(_os.environ["GENESIS_MERGE_OVERRIDE_DIR"])
    _run(monkeypatch, _merge_cmd(trailer="# substitute-review"), reviews=_devin_at())
    rows = [
        json.loads(line)
        for f in sorted(log_dir.glob("*.jsonl"))
        for line in f.read_text().splitlines()
        if line.strip()
    ]
    subs = [r for r in rows if r.get("sigil") == "substitute-review"]
    assert subs, f"no override row for the substitute merge: {rows}"
    assert subs[0].get("outcome") == "allowed"
    # A stand-in that was actually USED is marked, so the log separates it from
    # a sigil that was merely present (Codex current, or stale-override beside it).
    assert subs[0].get("waived") == "codex-freshness:used", subs[0]


def test_a_substitute_behind_a_refused_stale_override_is_marked_used(monkeypatch, capsys):
    """Q1 (2026-12-14): the stale override was refused, the substitute stood in, so
    the substitute row is `used` and the stale row records only the base."""
    import os as _os

    log_dir = Path(_os.environ["GENESIS_MERGE_OVERRIDE_DIR"])
    monkeypatch.setenv("_TEST_GH_CODEX_SIGNAL", _codex_signal(_limit_node(VERDICT_AT)))
    _run(
        monkeypatch,
        _merge_cmd(trailer="# stale-review-override substitute-review"),
        reviews=_devin_at(),
    )
    rows = [
        json.loads(line)
        for f in sorted(log_dir.glob("*.jsonl"))
        for line in f.read_text().splitlines()
        if line.strip()
    ]
    by_sigil = {r.get("sigil"): r for r in rows}
    assert by_sigil["substitute-review"].get("waived") == "codex-freshness:used", rows
    assert by_sigil["stale-review-override"].get("waived") == "base-invariant", rows


def test_an_unused_substitute_sigil_is_not_marked_used(monkeypatch, capsys):
    """The stale override stood on an earlier clean verdict: the substitute was not
    used, and its row keeps the class label."""
    import os as _os

    log_dir = Path(_os.environ["GENESIS_MERGE_OVERRIDE_DIR"])
    _seed_clean_earlier(monkeypatch)
    _run(
        monkeypatch,
        _merge_cmd(trailer="# stale-review-override substitute-review"),
        reviews=_devin_at(),
    )
    rows = [
        json.loads(line)
        for f in sorted(log_dir.glob("*.jsonl"))
        for line in f.read_text().splitlines()
        if line.strip()
    ]
    subs = [r for r in rows if r.get("sigil") == "substitute-review"]
    assert subs and subs[0].get("waived") == "codex-freshness", subs
    stale = [r for r in rows if r.get("sigil") == "stale-review-override"]
    assert stale[0].get("waived") == f"codex-freshness:earlier-{EARLIER[:12]}+base-invariant"


def test_every_logged_sigil_records_what_it_waived(monkeypatch, capsys):
    """The whole sigil table, driven through main(). `waived` is stored only when
    it fits the log's closed shape, so a label that does not fit is written as an
    empty field on EVERY row, and no test that calls the writer directly can see
    it. This one reads the rows the live table actually produced."""
    import os as _os

    log_dir = Path(_os.environ["GENESIS_MERGE_OVERRIDE_DIR"])
    sigils = (
        "ci-override",
        "stale-review-override",
        "review-override",
        "scheduled-review-override",
        "substitute-review",
    )
    _run(
        monkeypatch,
        _merge_cmd(match=None, trailer="# " + " ".join(sigils)),
        reviews=_devin_at(),
    )
    rows = [
        json.loads(line)
        for f in sorted(log_dir.glob("*.jsonl"))
        for line in f.read_text().splitlines()
        if line.strip()
    ]
    by_sigil = {r.get("sigil"): r for r in rows}
    assert set(by_sigil) == set(sigils), f"rows written: {sorted(by_sigil)}"
    empty = sorted(s for s, r in by_sigil.items() if not r.get("waived"))
    assert not empty, f"these sigils logged an empty waived field: {empty}"
