"""Past-terminal route friction (owner ruling 3f6ad6fb, 2026-11-25; plan PR3).

The guarantee is the merge check (tests/test_hooks/test_past_terminal_merge.py).
This file covers the friction in front of it, in the push guard:

- a ``git push`` whose destination is a past-terminal PR's head branch is denied,
  in every spelling (R-S1);
- ``gh pr update-branch N`` on a past-terminal PR is denied;
- an ``@codex`` mention on a confirmed past-terminal PR whose head moved off the
  terminal head is denied; at the terminal head it is unchanged (F-B3);
- an agent's delete or edit of a comment on any OPEN PR is denied (F-S2);
- unknown evidence keeps today's behaviour (R-S4); a dispatched session is denied
  the same way as a foreground one.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_hooks import test_merge_gate_characterization as ch

# The characterization module's autouse fixtures, re-exported so they apply here.
from tests.test_hooks.test_merge_gate_characterization import (  # noqa: F401
    _hermetic_pr_files,
    _pin_canonical_public_repo,
    _reset_merge_deadline,
)

G = ch._mod

T = "a" * 40  # the terminal head
MOVED = "b" * 40  # a head after it that changed a file
REPO = "example/repo"
PR_URL = f"https://github.com/{REPO}/pull/7"
# A resolved cwd for the command; the repo it resolves to comes from a seam.
HERE = str(Path(__file__).resolve().parent)
CTX = {"cwd": HERE}
_HOOKS = Path(__file__).resolve().parents[2] / "scripts" / "hooks"


def _budget(*, current: str, state: str = "past", status: str = "ok") -> dict:
    return {
        "status": status,
        "terminal_state": state,
        "terminal_head": T if state == "past" else None,
        "terminal_error": None,
        "current_head": current,
        "gate_surface": False,
        "approval_required": state == "past",
        "commits": [
            {"sha": T, "parents": ["c" * 40], "tree": "d" * 40},
            {"sha": MOVED, "parents": [T], "tree": "e" * 40},
        ],
    }


def _seams(monkeypatch, budget: dict, *, prs=None, states=None) -> None:
    monkeypatch.setenv("_TEST_TERMINAL_BUDGET", json.dumps(budget))
    monkeypatch.setattr(G._review_budget, "evaluate_pr", lambda *a, **k: dict(budget))
    monkeypatch.setenv(
        "_TEST_GH_BRANCH_PRS",
        json.dumps(
            {"feat": [{"number": 7, "url": PR_URL, "isCrossRepository": False}]}
            if prs is None
            else prs
        ),
    )
    monkeypatch.setenv("_TEST_GH_PR_STATE", json.dumps(states or {}))
    monkeypatch.setenv("_TEST_GH_DERIVED_REPO", REPO)


def _main(monkeypatch, command: str, cwd: str | None = HERE, *, dispatched=False) -> int:
    monkeypatch.delenv("CLAUDE_TOOL_INPUT", raising=False)
    if dispatched:
        monkeypatch.setenv("GENESIS_CC_SESSION", "1")
    else:
        monkeypatch.delenv("GENESIS_CC_SESSION", raising=False)
    payload = {"tool_input": {"command": command}}
    if cwd:
        payload["cwd"] = cwd
    monkeypatch.setattr(G, "read_payload", lambda: payload)
    return G.main()


def _git(cwd, *args) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    """A checkout on branch ``other`` with a ``feat`` branch and an ``origin`` whose
    URL names the PR's repo (the deny checks that). A deny returns before any network
    call; a test that lets the push through stubs the dry run (``_no_network``)."""
    work = tmp_path / "work"
    subprocess.run(["git", "init", "-q", "-b", "other", str(work)], check=True)
    _git(
        work,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.com",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "x",
    )
    _git(work, "remote", "add", "origin", f"https://github.com/{REPO}.git")
    _git(work, "branch", "feat")
    return work


# -- git push onto a past-terminal PR's head branch ----------------------------


@pytest.mark.parametrize(
    "spelling",
    [
        "git push origin feat",
        "git push origin HEAD:refs/heads/feat",
        "git push origin {sha}:feat",
        "git push origin other:refs/heads/feat",
        "git push origin --delete feat",
    ],
)
def test_a_push_onto_a_past_terminal_pr_branch_is_denied(monkeypatch, capsys, repo, spelling):
    _seams(monkeypatch, _budget(current=T))
    cmd = spelling.format(sha=_git(repo, "rev-parse", "HEAD"))
    assert _main(monkeypatch, cmd, str(repo)) == 2
    err = capsys.readouterr().err
    assert "PR #7, which is past its terminal review round" in err
    assert f"`! cd {shlex.quote(str(repo))} && {cmd}`" in err
    assert "merge at the terminal head" in err and "send the PR back" in err


def test_a_plain_re_push_of_the_current_branch_is_denied(monkeypatch, capsys, repo):
    _git(repo, "checkout", "-q", "feat")
    _seams(monkeypatch, _budget(current=T))
    assert _main(monkeypatch, "git push", str(repo)) == 2
    assert "PR #7, which is past its terminal review round" in capsys.readouterr().err


def test_a_dispatched_session_is_denied_the_same_way(monkeypatch, repo):
    _seams(monkeypatch, _budget(current=T))
    assert _main(monkeypatch, "git push origin feat", str(repo), dispatched=True) == 2


def _push_verdict(repo, cmd: str, cur: str = "other"):
    seg = G.analyze(cmd)[0]
    return G._past_terminal_push_deny(seg, cur, "origin", str(repo))


def test_the_destination_not_the_current_branch_is_judged(monkeypatch, repo):
    # Current branch `other` has no PR; the refspec lands on `feat`, which has one.
    _seams(monkeypatch, _budget(current=T))
    assert _push_verdict(repo, "git push origin HEAD:refs/heads/feat") is not None
    assert _push_verdict(repo, "git push origin other") is None


def test_a_dry_run_push_is_unaffected(monkeypatch, repo):
    _seams(monkeypatch, _budget(current=T))
    assert _push_verdict(repo, "git push --dry-run origin feat") is None


def test_a_push_to_a_branch_with_no_open_pr_is_unaffected(monkeypatch, repo):
    _seams(monkeypatch, _budget(current=T), prs={})
    assert _push_verdict(repo, "git push origin feat") is None


def test_below_terminal_a_push_is_unaffected(monkeypatch, repo):
    _seams(monkeypatch, _budget(current=T, state="below"))
    assert _push_verdict(repo, "git push origin feat") is None


def test_unknown_evidence_at_the_push_allows(monkeypatch, capsys, repo):
    """R-S4: an unreadable budget keeps today's behaviour at the push, even when
    the unreadable result carries a stale ``past`` (the status term decides)."""
    _seams(monkeypatch, _budget(current=T, status="unknown"))
    assert _push_verdict(repo, "git push origin feat") is None
    _no_network(monkeypatch)
    assert _main(monkeypatch, "git push origin feat", str(repo)) == 0
    assert "past its terminal review round" not in capsys.readouterr().err


def _no_network(monkeypatch) -> None:
    """The push arm's own probes that would reach the remote: the dry run and the
    remote-branch read. None is their documented "could not tell"."""
    monkeypatch.setattr(G, "_push_dry_run_verdict", lambda *a, **k: None)
    monkeypatch.setattr(G, "_remote_branch_sha", lambda *a, **k: None)


def _verdict(monkeypatch, capsys, cmd: str, cwd: str) -> tuple[int, str, str]:
    rc = _main(monkeypatch, cmd, cwd)
    got = capsys.readouterr()
    return rc, got.out, got.err


def test_below_terminal_a_push_keeps_its_old_verdict(monkeypatch, capsys, repo):
    """main(): a PR branch below terminal gets exactly the verdict a branch with no
    PR gets, so the lookup changes nothing there."""
    _no_network(monkeypatch)
    _seams(monkeypatch, _budget(current=T, state="below"), prs={})
    without = _verdict(monkeypatch, capsys, "git push origin feat", str(repo))
    _seams(monkeypatch, _budget(current=T, state="below"))
    with_pr = _verdict(monkeypatch, capsys, "git push origin feat", str(repo))
    assert with_pr == without
    assert with_pr[0] == 0 and "past its terminal" not in with_pr[2]


def test_a_pr_whose_repo_is_not_the_push_destination_is_ignored(monkeypatch, repo):
    """gh may resolve another repo than the one the push reaches; the PR's own URL
    must name the push destination, as `_open_pr_count_for_branch` requires."""
    elsewhere = {
        "feat": [
            {"number": 7, "url": "https://github.com/other/repo/pull/7", "isCrossRepository": False}
        ]
    }
    _seams(monkeypatch, _budget(current=T), prs=elsewhere)
    assert _push_verdict(repo, "git push origin feat") is None


def test_a_cross_repository_pr_on_the_same_branch_name_is_ignored(monkeypatch, repo):
    fork = {"feat": [{"number": 7, "url": PR_URL, "isCrossRepository": True}]}
    _seams(monkeypatch, _budget(current=T), prs=fork)
    assert _push_verdict(repo, "git push origin feat") is None


# -- gh pr update-branch -------------------------------------------------------


@pytest.mark.parametrize("dispatched", [False, True])
def test_update_branch_past_terminal_is_denied(monkeypatch, capsys, dispatched):
    _seams(monkeypatch, _budget(current=T))
    cmd = f"gh pr update-branch 7 --repo {REPO}"
    assert _main(monkeypatch, cmd, dispatched=dispatched) == 2
    err = capsys.readouterr().err
    assert "PR #7, which is past its terminal review round" in err
    assert f"`! cd {shlex.quote(HERE)} && {cmd}`" in err


def test_update_branch_below_terminal_is_unchanged(monkeypatch):
    _seams(monkeypatch, _budget(current=T, state="below"))
    assert _main(monkeypatch, f"gh pr update-branch 7 --repo {REPO}") == 0


# -- @codex on a confirmed past-terminal PR ------------------------------------

CODEX_ROUTES = [
    f'gh pr comment 7 --repo {REPO} --body "@codex review"',
    f'gh pr comment 7 --repo {REPO} --body "@codex please look again"',
    f'gh issue comment 7 --repo {REPO} --body "@codex review"',
    'gh api repos/{owner}/{repo}/issues/7/comments -f body="@codex review"',
    f'gh api repos/{REPO}/issues/7/comments -f "body=@Codex review"',
    f'gh pr review 7 --repo {REPO} --comment --body "@codex review"',
]


@pytest.mark.parametrize("cmd", CODEX_ROUTES)
@pytest.mark.parametrize("dispatched", [False, True])
def test_codex_off_the_terminal_head_is_denied(monkeypatch, capsys, cmd, dispatched):
    _seams(monkeypatch, _budget(current=MOVED))
    assert _main(monkeypatch, cmd, dispatched=dispatched) == 2
    err = capsys.readouterr().err
    assert "PR #7, which is past its terminal review round" in err
    assert "merge at the terminal head" in err


@pytest.mark.parametrize("cmd", CODEX_ROUTES[1:])
def test_codex_at_the_terminal_head_is_unchanged(monkeypatch, cmd):
    """F-B3: at the terminal head an @codex request opens no round, and Codex at
    the head is needed to merge."""
    _seams(monkeypatch, _budget(current=T))
    assert G._past_terminal_route_deny(G.analyze(cmd), cmd, CTX) is None


def test_the_review_request_ask_stays_at_the_terminal_head(monkeypatch):
    _seams(monkeypatch, _budget(current=T))
    cmd = CODEX_ROUTES[0]
    assert G._check_codex_round_escalation(G.analyze(cmd), cmd, CTX)[0] == "ask"


def test_the_review_request_ask_becomes_a_deny_off_the_terminal_head(monkeypatch):
    _seams(monkeypatch, _budget(current=MOVED))
    cmd = CODEX_ROUTES[0]
    decision, reason = G._check_codex_round_escalation(G.analyze(cmd), cmd, CTX)
    assert decision == "deny"
    assert "past its terminal review round" in reason


@pytest.mark.parametrize("cmd", CODEX_ROUTES[2:])
def test_codex_on_a_number_that_is_not_a_pr_is_unaffected(monkeypatch, cmd):
    """R-S3: an issue number reads as an unknown budget (GraphQL has no such PR)."""
    _seams(monkeypatch, {"status": "unknown", "errors": ["graphql_errors"]})
    assert G._past_terminal_route_deny(G.analyze(cmd), cmd, CTX) is None


def test_codex_below_terminal_is_unaffected(monkeypatch):
    _seams(monkeypatch, _budget(current=MOVED, state="below"))
    for cmd in CODEX_ROUTES[1:]:
        assert G._past_terminal_route_deny(G.analyze(cmd), cmd, CTX) is None


def test_a_comment_without_codex_is_unaffected(monkeypatch):
    _seams(monkeypatch, _budget(current=MOVED))
    cmd = f'gh issue comment 7 --repo {REPO} --body "Fixed in abc123"'
    assert G._past_terminal_route_deny(G.analyze(cmd), cmd, CTX) is None


# -- F-S2: deleting or editing a comment on an open PR -------------------------

REWRITES = [
    f"gh pr comment 7 --repo {REPO} --delete-last --yes",
    f'gh pr comment 7 --repo {REPO} --edit-last --body "x"',
    f'gh issue comment 7 --repo {REPO} --edit-last --body "x"',
    f"gh api -X DELETE repos/{REPO}/issues/comments/123",
    "gh api --method PATCH repos/{owner}/{repo}/issues/comments/123 -f body=x",
    f"gh api -X DELETE repos/{REPO}/pulls/comments/123",
]


@pytest.mark.parametrize("cmd", REWRITES)
@pytest.mark.parametrize("dispatched", [False, True])
def test_a_comment_rewrite_on_an_open_pr_is_denied(monkeypatch, capsys, cmd, dispatched):
    # Below terminal on purpose: F-S2 holds on ANY open PR.
    _seams(
        monkeypatch,
        _budget(current=T, state="below"),
        states={"pr:7": "OPEN", "comment:123": "OPEN"},
    )
    assert _main(monkeypatch, cmd, dispatched=dispatched) == 2
    err = capsys.readouterr().err
    assert "deletes or edits a comment on an open pull request" in err
    assert f"`! cd {shlex.quote(HERE)} && {cmd}`" in err


@pytest.mark.parametrize("cmd", REWRITES)
@pytest.mark.parametrize("state", ["CLOSED", "ISSUE", None])
def test_a_comment_rewrite_off_an_open_pr_is_unaffected(monkeypatch, cmd, state):
    """A closed PR, an issue, and an unreadable lookup (None) all allow: best
    effort, by owner ruling."""
    states = {} if state is None else {"pr:7": state, "comment:123": state}
    _seams(monkeypatch, _budget(current=T, state="below"), states=states)
    assert G._past_terminal_route_deny(G.analyze(cmd), cmd, CTX) is None


def test_a_get_of_a_comment_is_not_a_rewrite(monkeypatch):
    _seams(monkeypatch, _budget(current=T), states={"comment:123": "OPEN"})
    cmd = f"gh api repos/{REPO}/issues/comments/123"
    assert G._past_terminal_route_deny(G.analyze(cmd), cmd, CTX) is None


# -- F-S5: the stale-base advice past terminal ---------------------------------


def test_stale_base_advice_past_terminal_does_not_say_update(monkeypatch):
    monkeypatch.delenv("_TEST_STALE_BASE_NOTE", raising=False)
    monkeypatch.setenv("_TEST_GH_HEAD_SHA", T)
    monkeypatch.setenv("_TEST_GH_BASE_REF", "main")
    monkeypatch.setenv(
        "_TEST_GH_PR_CI_RUNS",
        json.dumps({"ci": [{"databaseId": 1, "createdAt": "2026-07-01T00:00:00Z"}]}),
    )
    monkeypatch.setattr(G, "_required_ci_workflows", lambda: ["ci"])
    monkeypatch.setenv("_TEST_GH_PR_FILES", '{"filename": "src/x.py", "previous_filename": null}')
    monkeypatch.setenv(
        "_TEST_GH_PATH_COMMITS_SINCE", json.dumps({"src/x.py": [{"sha": "f" * 40, "subject": "s"}]})
    )
    below = G._stale_base_note("7", repo=REPO, head=T)
    assert below and "gh pr update-branch 7" in below
    past = G._stale_base_note("7", repo=REPO, head=T, past_terminal=True)
    assert past and "send it back" in past
    assert "`! gh pr update-branch 7 --repo example/repo`" in past
    assert "If they may, update the branch" not in past
# -- review findings on b426a8ff8 ----------------------------------------------


def test_codex_review_at_the_terminal_head_still_asks_through_main(monkeypatch, capsys):
    """main(), F-B3: at the terminal head `@codex review` keeps the native ask."""
    _seams(monkeypatch, _budget(current=T))
    assert _main(monkeypatch, CODEX_ROUTES[0]) == 0
    assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["permissionDecision"] == "ask"


NUMBERLESS_CODEX = [
    'gh pr comment --body "@codex please look again"',
    'gh pr comment --body "@codex review"',
    'gh pr review --comment -b "@codex review"',
]


@pytest.mark.parametrize("cmd", NUMBERLESS_CODEX)
def test_codex_with_no_pr_number_resolves_the_current_branch_pr(monkeypatch, capsys, cmd):
    _seams(monkeypatch, _budget(current=MOVED))
    seen = []
    monkeypatch.setattr(
        G, "_resolve_pr_number", lambda c, repo=None, cwd=None: seen.append(cwd) or "7"
    )
    assert _main(monkeypatch, cmd) == 2
    assert "PR #7, which is past its terminal review round" in capsys.readouterr().err
    assert seen == [HERE]  # resolved in the command's own cwd


@pytest.mark.parametrize(
    "cmd",
    [
        'gh pr comment --body "@codex please look again"',
        'gh api repos/{owner}/{repo}/issues/7/comments -f body="@codex review"',
        "gh pr comment --delete-last --yes",
    ],
)
def test_with_no_resolved_cwd_and_no_repo_a_route_is_not_judged(monkeypatch, cmd):
    """Never the hook's own directory: with no cwd in the payload and no -R, the
    route keeps today's behaviour."""
    _seams(monkeypatch, _budget(current=MOVED), states={"pr:": "OPEN"})
    monkeypatch.setattr(G, "_resolve_pr_number", lambda *a, **k: pytest.fail("resolved"))
    monkeypatch.setattr(G, "_derive_repo_from_cwd", lambda *a, **k: pytest.fail("derived"))
    assert G._past_terminal_route_deny(G.analyze(cmd), cmd, {}) is None


@pytest.mark.parametrize(
    "cmd",
    [
        'gh pr comment "$N" --delete-last --yes',
        'gh issue comment 7 -R "$R" --edit-last --body x',
        'gh pr update-branch "$N"',
        'gh pr review "$N" --comment -b "@codex review"',
    ],
)
def test_an_unresolvable_target_is_no_match(monkeypatch, cmd):
    """A target the guard cannot read is not judged against the current branch's
    PR: best effort, by owner ruling."""
    _seams(monkeypatch, _budget(current=MOVED), states={"pr:": "OPEN", "pr:7": "OPEN"})
    monkeypatch.setattr(G, "_resolve_pr_number", lambda *a, **k: "7")
    assert G._past_terminal_route_deny(G.analyze(cmd), cmd, CTX) is None


def test_an_absolute_api_url_is_read_as_its_path(monkeypatch, capsys):
    _seams(monkeypatch, _budget(current=MOVED), states={"comment:123": "OPEN"})
    delete = f"gh api -X DELETE https://api.github.com/repos/{REPO}/issues/comments/123"
    assert _main(monkeypatch, delete) == 2
    assert "deletes or edits a comment" in capsys.readouterr().err
    codex = f'gh api https://api.github.com/repos/{REPO}/issues/7/comments -f "body=@codex review"'
    assert _main(monkeypatch, codex) == 2
    assert "past its terminal review round" in capsys.readouterr().err


GRAPHQL = "gh api graphql -f query='mutation {{ {name}(input: {{id: \"IC_x\"}}) {{ clientMutationId }} }}'"


@pytest.mark.parametrize(
    "name",
    [
        "deleteIssueComment",
        "updateIssueComment",
        "minimizeComment",
        "deletePullRequestReviewComment",
        "updatePullRequestReviewComment",
    ],
)
def test_graphql_comment_rewrites_are_denied_while_an_open_pr_exists(monkeypatch, capsys, name):
    cmd = GRAPHQL.format(name=name)
    _seams(monkeypatch, _budget(current=T, state="below"), states={"repo:": "OPEN"})
    assert _main(monkeypatch, cmd) == 2
    assert "deletes or edits a comment" in capsys.readouterr().err
    _seams(monkeypatch, _budget(current=T, state="below"), states={})
    assert G._past_terminal_route_deny(G.analyze(cmd), cmd, CTX) is None


def test_a_graphql_read_is_not_a_rewrite(monkeypatch):
    cmd = "gh api graphql -f query='query { viewer { login } }'"
    _seams(monkeypatch, _budget(current=T), states={"repo:": "OPEN"})
    assert G._past_terminal_route_deny(G.analyze(cmd), cmd, CTX) is None
# -- round 1 findings on #5065 -------------------------------------------------


def test_the_owner_command_keeps_the_directory_of_a_push(monkeypatch, capsys, repo, tmp_path):
    """Devin 4703792023: a deny aborts the whole Bash call, so a `cd` before the
    push never ran; the bang command must name the push's own directory."""
    _seams(monkeypatch, _budget(current=T))
    cmd = f"cd {repo} && git push origin feat"
    assert _main(monkeypatch, cmd, str(tmp_path)) == 2
    assert f"`! cd {shlex.quote(str(repo))} && git push origin feat`" in capsys.readouterr().err


def test_the_owner_command_applies_a_relative_git_c_once(monkeypatch, capsys, repo):
    """Codex 4704296845: the bang command reruns the command AS TYPED from the
    shell's own directory (before `-C`), so its relative `-C` applies once."""
    _seams(monkeypatch, _budget(current=T))
    cmd = f"git -C {repo.name} push origin feat"
    assert _main(monkeypatch, cmd, str(repo.parent)) == 2
    err = capsys.readouterr().err
    assert f"`! cd {shlex.quote(str(repo.parent))} && git -C {repo.name} push origin feat`" in err
    assert f"cd {shlex.quote(str(repo))} " not in err


def test_the_owner_command_keeps_the_command_text_as_typed(monkeypatch, capsys, repo):
    # Round-2 audit: re-quoting tokens would turn a `# note` or `"$B"` into literal text.
    _seams(monkeypatch, _budget(current=T))
    cmd = f'git -C {repo.name} push origin "feat" # note'
    assert _main(monkeypatch, cmd, str(repo.parent)) == 2
    assert f'&& {cmd}`' in capsys.readouterr().err


def test_the_owner_command_keeps_the_directory_of_a_gh_route(monkeypatch, capsys, tmp_path):
    _seams(monkeypatch, _budget(current=MOVED))
    target = tmp_path / "other checkout"
    target.mkdir()
    cmd = f"cd '{target}' && gh issue comment 7 --repo {REPO} --body '@codex review'"
    assert _main(monkeypatch, cmd) == 2
    err = capsys.readouterr().err
    assert f"`! cd {shlex.quote(str(target))} && gh issue comment 7 --repo {REPO}" in err


def test_the_review_request_deny_keeps_the_directory(monkeypatch, tmp_path):
    _seams(monkeypatch, _budget(current=MOVED))
    cmd = f"cd {tmp_path} && {CODEX_ROUTES[0]}"
    decision, reason = G._check_codex_round_escalation(G.analyze(cmd), cmd, CTX)
    assert decision == "deny"
    assert f"`! cd {shlex.quote(str(tmp_path))} && {CODEX_ROUTES[0]}`" in reason


# Codex 4704023791 and Devin 4703792118: the delivery-marker command compose prints.


def _marker_cmd(tmp_path) -> str:
    body = tmp_path / "pr-7-marker.md"
    body.write_text("<!-- genesis-delivery-check: ... -->\n@codex review is quoted here\n")
    return f"gh api repos/{REPO}/issues/7/comments -F body=@{body}"


@pytest.mark.parametrize("state", ["below", "past"])
@pytest.mark.parametrize("dispatched", [False, True])
def test_the_delivery_marker_post_is_allowed_and_raises_no_ask(
    monkeypatch, capsys, tmp_path, state, dispatched
):
    _seams(monkeypatch, _budget(current=MOVED, state=state))
    assert _main(monkeypatch, _marker_cmd(tmp_path), dispatched=dispatched) == 0
    got = capsys.readouterr()
    assert "permissionDecision" not in got.out, got.out
    assert "BLOCKED" not in got.err


def test_an_opaque_body_file_field_is_no_codex_match(monkeypatch, tmp_path):
    """A typed `-F body=@file` is a file the guard does not read, even when its name
    starts `codex`; a raw `-f body=@codex ...` is visible text and still matches."""
    _seams(monkeypatch, _budget(current=MOVED))
    opaque = f"gh api repos/{REPO}/issues/7/comments -F body=@codex.md"
    assert G._past_terminal_route_deny(G.analyze(opaque), opaque, CTX) is None
    raw = f"gh api repos/{REPO}/issues/7/comments -f body=@codex.md"
    assert G._past_terminal_route_deny(G.analyze(raw), raw, CTX) is not None


# Devin 4703792173: no empty-commit allowance for a review request.

E1 = "e" * 40  # an empty commit on top of T


def _empty_on_terminal() -> dict:
    budget = _budget(current=E1)
    budget["commits"] = [
        {"sha": T, "parents": ["c" * 40], "tree": "d" * 40},
        {"sha": E1, "parents": [T], "tree": "d" * 40},
    ]
    return budget


@pytest.mark.parametrize("cmd", CODEX_ROUTES)
def test_codex_at_an_empty_commit_on_the_terminal_head_is_denied(monkeypatch, cmd):
    budget = _empty_on_terminal()
    assert G._check_past_terminal("7", REPO, E1, budget=budget)[0] is False  # the merge passes
    _seams(monkeypatch, budget)
    assert _main(monkeypatch, cmd) == 2


# CodeRabbit 4703812706: an explicit false is unset.


def test_an_explicit_false_rewrite_flag_is_unset(monkeypatch):
    _seams(monkeypatch, _budget(current=T, state="below"), states={"pr:7": "OPEN"})
    off = f"gh pr comment 7 --repo {REPO} --edit-last=false --body x"
    assert G._past_terminal_route_deny(G.analyze(off), off, CTX) is None
    on = f"gh pr comment 7 --repo {REPO} --delete-last=true --yes"
    assert G._past_terminal_route_deny(G.analyze(on), on, CTX) is not None


def test_one_false_rewrite_flag_never_cancels_the_other(monkeypatch):
    """CodeRabbit 4704275877: gh_bool keeps the last value it reads, so the flags
    are judged one at a time."""
    _seams(monkeypatch, _budget(current=T, state="below"), states={"pr:7": "OPEN"})
    cmd = f"gh pr comment 7 --repo {REPO} --edit-last --delete-last=false --body x"
    assert G._past_terminal_route_deny(G.analyze(cmd), cmd, CTX) is not None


# CodeRabbit 4703812712: only a mutation's code, never a read or a string.


@pytest.mark.parametrize(
    "query",
    [
        'query { search(query: "deleteIssueComment", type: ISSUE, first: 1) { issueCount } }',
        "query { viewer { login } } # deleteIssueComment",
        'mutation { addComment(input: {subjectId: "x", body: "updateIssueComment"}) { clientMutationId } }',
    ],
)
def test_graphql_names_in_a_read_a_string_or_a_comment_are_no_match(monkeypatch, query):
    cmd = f"gh api graphql -f query='{query}'"
    _seams(monkeypatch, _budget(current=T), states={"repo:": "OPEN"})
    assert G._past_terminal_route_deny(G.analyze(cmd), cmd, CTX) is None


# GLM P2: deleting or editing a whole review.

REVIEW_REWRITES = [
    f"gh api -X PUT repos/{REPO}/pulls/7/reviews/99 -f body=x",
    "gh api --method PATCH repos/{owner}/{repo}/pulls/7/reviews/99 -f body=x",
    GRAPHQL.format(name="updatePullRequestReview"),
]


@pytest.mark.parametrize(
    "cmd",
    [
        f"gh api -X DELETE repos/{REPO}/pulls/7/reviews/99",
        GRAPHQL.format(name="deletePullRequestReview"),
    ],
)
def test_deleting_a_pending_review_is_not_denied(monkeypatch, cmd):
    # GitHub deletes only a pending review, which counts no round: nothing to protect.
    _seams(monkeypatch, _budget(current=T, state="below"), states={"pr:7": "OPEN", "repo:": "OPEN"})
    assert G._past_terminal_route_deny(G.analyze(cmd), cmd, CTX) is None


@pytest.mark.parametrize("cmd", REVIEW_REWRITES)
def test_a_review_delete_or_edit_on_an_open_pr_is_denied(monkeypatch, capsys, cmd):
    _seams(monkeypatch, _budget(current=T, state="below"), states={"pr:7": "OPEN", "repo:": "OPEN"})
    assert _main(monkeypatch, cmd) == 2
    assert "deletes or edits a comment" in capsys.readouterr().err


@pytest.mark.parametrize("cmd", REVIEW_REWRITES)
def test_a_review_delete_or_edit_off_an_open_pr_is_unaffected(monkeypatch, cmd):
    _seams(monkeypatch, _budget(current=T, state="below"), states={"pr:7": "CLOSED"})
    assert G._past_terminal_route_deny(G.analyze(cmd), cmd, CTX) is None


def test_reading_a_review_is_not_a_rewrite(monkeypatch):
    _seams(monkeypatch, _budget(current=T), states={"pr:7": "OPEN"})
    cmd = f"gh api repos/{REPO}/pulls/7/reviews/99"
    assert G._past_terminal_route_deny(G.analyze(cmd), cmd, CTX) is None


# GLM P3: a full --limit window is a truncated read.


def test_a_full_pr_list_window_is_unknown(monkeypatch, repo):
    _seams(monkeypatch, _budget(current=T))
    monkeypatch.setattr(G, "_PR_LIST_WINDOW", 1)
    assert _push_verdict(repo, "git push origin feat") is None


# -- #5155: F-S2 for curl/wget, interpreter inline code and carriers -------------

C = f"repos/{REPO}/pulls/comments/123"
CU = f"https://api.github.com/{C}"
GQL_URL = "https://api.github.com/graphql"
GQL_DOC = 'mutation{deleteIssueComment(input:{id:"IC_x"}){clientMutationId}}'
GQL_JSON = shlex.quote(json.dumps({"query": GQL_DOC}))

# Spec A-1 (REST): a delete or edit of comment 123 through each route.
OTHER_REST_REWRITES = [
    f"curl -s -X DELETE -H 'Authorization: token t' {CU}",
    f"curl -X PATCH -d '{{\"body\":\"x\"}}' {CU}",
    f"curl -sXDELETE {CU}",
    f"curl -sX DELETE {CU}",
    f"curl --url {CU} -X DELETE",
    f"curl --request delete {CU}",
    f"curl -X DELETE api.github.com/{C}",
    f"/usr/bin/curl -X DELETE {CU}",
    f"wget --method=DELETE {CU}",
    f"wget --method DELETE {CU}",
    f"wget --meth=DELETE {CU}",
    f"eval 'gh api -X DELETE {C}'",
    f"find . -maxdepth 0 -exec gh api -X DELETE {C} \\;",
    f"su u -c 'gh api -X DELETE {C}'",
    f"systemd-run --user gh api -X DELETE {C}",
    f"python3 -c 'import os; os.system(\"gh api -X DELETE {C}\")'",
    f"python3 -c 'import requests; requests.delete(\"{CU}\")'",
    # AM-4: after a method flag, any case counts, as gh reads it.
    f"find . -maxdepth 0 -exec gh api -X delete {C} \\;",
    f"python3 -c \"import os; os.system('gh api --method=Delete {C}')\"",
    # An option's value spelled like an option must not hide the DELETE curl sends
    # (security review W1; MEASURED, curl 8.5.0 sends DELETE for each).
    f"curl -X DELETE -H -XGET {CU}",
    f"curl -X DELETE -A --request GET {CU}",
    f"wget --method=DELETE --header --method=GET {CU}",
    # AM-3: an unresolved verb is read as a carrier (a stated limit on R-11).
    f"\"$G\" commit -m 'curl -X DELETE {C}'",
]
PY_REQUESTS_DELETE = f"python3 -c 'import requests; requests.delete(\"{CU}\")'"
# Spec A-1's GraphQL rows: by owner ruling (spec AM-7) these routes judge no GraphQL
# mutation, after the A-6 replay found that arm refusing an ordinary document write.
# Each stays ALLOWED even while a PR is open; the gh route still refuses its own.
OTHER_GRAPHQL_RESIDUALS = [
    f"curl -X POST -d {GQL_JSON} {GQL_URL}",
    'curl -d "{\\"query\\": \\"mutation{deleteIssueComment(input:{id:1}){clientMutationId}}\\"}" '
    + GQL_URL,
    f"curl --json {GQL_JSON} {GQL_URL}",
    f"curl -sd {GQL_JSON} {GQL_URL}",
    # curl takes an unambiguous prefix of a long option (MEASURED, curl 8.5.0).
    f"curl --jso {GQL_JSON} {GQL_URL}",
    f"curl --data-ra {GQL_JSON} {GQL_URL}",
    f"curl --data-bin {GQL_JSON} {GQL_URL}",
    # curl joins several --json values with nothing between them (security review W2).
    "curl --json '{\"query\":\"mutation{dele' --json 'teIssueComment(input:{id:1}){clientMutationId}}\"}' "
    + GQL_URL,
    f"wget --method=POST --body-data={GQL_JSON} {GQL_URL}",
    f"eval \"gh api graphql -f query='{GQL_DOC}'\"",
    "python3 -c " + shlex.quote(f"import requests; requests.post('{GQL_URL}', json={{'query': '{GQL_DOC}'}})"),
]


@pytest.mark.parametrize(
    ("cmd", "opened"),
    [(c, "comment:123") for c in OTHER_REST_REWRITES],
)
@pytest.mark.parametrize("dispatched", [False, True])
def test_an_other_route_rewrite_on_an_open_pr_is_denied(
    monkeypatch, capsys, cmd, opened, dispatched
):
    # Only the lookup the route should make reports OPEN, so a refusal proves it.
    _seams(monkeypatch, _budget(current=T, state="below"), states={opened: "OPEN"})
    assert _main(monkeypatch, cmd, dispatched=dispatched) == 2
    err = capsys.readouterr().err
    assert "deletes or edits a comment on an open pull request" in err
    assert f"`! cd {shlex.quote(HERE)} && {cmd}`" in err


@pytest.mark.parametrize("cmd", OTHER_REST_REWRITES)
@pytest.mark.parametrize("state", ["CLOSED", "ISSUE", None])
def test_an_other_route_rewrite_off_an_open_pr_is_unaffected(monkeypatch, cmd, state):
    """A closed PR, an issue, and a failed lookup all allow (D5, best effort)."""
    states = {} if state is None else {"comment:123": state}
    _seams(monkeypatch, _budget(current=T, state="below"), states=states)
    assert G._past_terminal_route_deny(G.analyze(cmd), cmd, CTX) is None


# Spec A-2, plus the AM residuals: none of these is judged a comment rewrite, so
# each is allowed with EVERY lookup reporting an open PR.
OTHER_ROUTE_NON_REWRITES = [
    f"curl -s {CU}",
    f"curl -X POST https://api.github.com/repos/{REPO}/pulls/7/comments/123/replies -d '{{\"body\":\"x\"}}'",
    f"curl -d @q.json {GQL_URL}",
    f"curl -X DELETE https://example.com/x --next {CU}",
    f"curl -X DELETE https://example.com/x -: {CU}",
    f"curl -X DELETE https://example.com/{C}",
    f"curl -oX {CU}",
    f"curl -X DELETE {CU}/reactions/9",
    "eval 'gh api -X DELETE repos/a/b/issues/comments/123/reactions/9'",
    "python3 -c 'print(\"pulls/comments/1 DELETE\")'",
    f"python3 -c 'print(\"{C} DELETE\")'",
    f"git commit -m 'curl -X DELETE {C}'",
    "python -m pytest tests/test_hooks -k delete_comment -q",
    "echo 123 | xargs -I{} gh api -X DELETE repos/a/b/pulls/comments/{}",
    f'u={C}; gh api -X DELETE "$u"',
    f"watch -n 5 'gh api {C}'",
    "find scripts -name '*.py' -exec grep -n 'mutation.*deleteIssueComment' {} +",
    "find scripts/hooks -name '*.py' -exec grep -n 'graphql\\|mutation\\|deleteIssueComment' {} +",
    "find docs -exec grep -n 'curl.*mutation.*deleteIssueComment' {} +",
    # A heredoc body line of prose arrives as a segment with an unresolved verb.
    "cat > notes.md <<'EOF'\n"
    "review`, /replies and mutation names (deleteIssueComment) on graphql are refused\n"
    "EOF",
    # The A-6 shape (AM-7): a document line naming a runner, graphql, a mutation and
    # a rewrite name, which the dropped GraphQL arm refused.
    "cat >> review.txt <<'EOF'\n"
    "review`, curl and gh api graphql mutation names (deleteIssueComment) are refused\n"
    "EOF",
    f"python3 -c 'print(\"curl delete {C}\")'",
    f"curl -d 'query={GQL_DOC}' {GQL_URL}",
    f"curl -d '{GQL_DOC}' {GQL_URL}",
    f"curl -d {shlex.quote(json.dumps({'query': 'query{viewer{login}}'}))} {GQL_URL}",
    f"curl -d {GQL_JSON} https://example.com/graphql",
]


@pytest.mark.parametrize("cmd", OTHER_ROUTE_NON_REWRITES + OTHER_GRAPHQL_RESIDUALS)
def test_an_other_route_that_rewrites_no_comment_is_allowed(monkeypatch, cmd):
    _seams(
        monkeypatch,
        _budget(current=T, state="below"),
        states={"comment:123": "OPEN", "comment:1": "OPEN", "repo:": "OPEN"},
    )
    assert G._past_terminal_route_deny(G.analyze(cmd), cmd, CTX) is None


def test_an_other_route_lookup_keeps_the_deadline_reserve(monkeypatch):
    """AM-2/AM-4: a lookup starts only with room for itself (16 s) plus 15 s for
    the later gates; with less, a new route makes no lookup and allows."""
    _seams(monkeypatch, _budget(current=T, state="below"), states={"comment:123": "OPEN"})
    cmd = OTHER_REST_REWRITES[0]
    monkeypatch.setattr(G, "_merge_deadline", G.time.monotonic() + 40)
    assert G._past_terminal_route_deny(G.analyze(cmd), cmd, CTX) is not None
    monkeypatch.setattr(G, "_merge_deadline", G.time.monotonic() + 25)
    monkeypatch.setattr(G, "_pr_is_open", lambda *a, **k: pytest.fail("looked up"))
    assert G._past_terminal_route_deny(G.analyze(cmd), cmd, CTX) is None


def test_a_long_heredoc_resolves_no_cwd(monkeypatch):
    """The cwd re-parses the whole command, so it is resolved only for a lookup:
    resolved per carrier segment, a 300-line heredoc took 21 s in the hook
    (MEASURED 2026-11-29), and a hook killed at its timeout skips every later gate."""
    _seams(monkeypatch, _budget(current=T, state="below"), states={"comment:123": "OPEN"})
    body = "\n".join(f"`item{i}` and $HOME are described here" for i in range(400))
    cmd = f"cat > notes.md <<'EOF'\n{body}\nEOF"
    calls = []
    real = G._effective_cwd
    monkeypatch.setattr(G, "_effective_cwd", lambda *a, **k: calls.append(1) or real(*a, **k))
    assert G._past_terminal_route_deny(G.analyze(cmd), cmd, CTX) is None
    assert calls == []


def test_the_cwd_walk_runs_once_per_command(monkeypatch):
    """#5212: every gh segment resolves its directory, so the walk over earlier
    segments must run once per command, not once per segment. Re-walked per
    segment, a 50-line heredoc made about 2,500 helper calls (MEASURED), and so
    does caching ``split_segments`` alone; a 300-line one took 22-45 s in the
    hook, past the point where a killed hook skips every later gate."""
    _seams(monkeypatch, _budget(current=T, state="below"), states={})
    body = "\n".join(f"gh pr view {7001 + i}" for i in range(50))
    cmd = f"cat > /dev/null <<'EOF'\n{body}\nEOF"
    # A text no other test uses, so the one-entry cache starts cold; cleared too,
    # in case this test runs twice in one process (a rerun).
    getattr(G._cwd_walk_table, "cache_clear", lambda: None)()
    n = len(G.split_segments(cmd))
    calls ={"split_segments": 0, "raw_sets_repo_env": 0, "_cd_target": 0}
    for name in calls:
        real = getattr(G, name)

        def counted(*a, _real=real, _name=name, **k):
            calls[_name] += 1
            return _real(*a, **k)

        monkeypatch.setattr(G, name, counted)
    segs = G.analyze(cmd)
    G._api_merge_deny(segs, cmd, CTX)
    G._past_terminal_route_deny(segs, cmd, CTX)
    assert n > 50
    assert calls["split_segments"] == 1, calls
    assert calls["raw_sets_repo_env"] <= n, calls
    assert calls["_cd_target"] <= n, calls
    # The walk did run over the whole command (not skipped before any segment).
    assert calls["_cd_target"] >= 50, calls


def test_one_comment_named_many_times_is_looked_up_once(monkeypatch):
    """Lookups are remembered for one command, so repeated mentions of a comment
    cannot spend the shared deadline (pre-PR review: 60 lines made 28 lookups)."""
    _seams(monkeypatch, _budget(current=T, state="below"), states={})
    body = "\n".join(f"curl -X DELETE {CU}" for _ in range(60))
    cmd = f"cat > notes.md <<'EOF'\n{body}\nEOF"
    calls = []
    monkeypatch.setattr(G, "_pr_is_open", lambda *a, **k: calls.append(a) or False)
    assert G._past_terminal_route_deny(G.analyze(cmd), cmd, CTX) is None
    assert len(calls) == 1


PLACEHOLDER_DELETE = "eval 'gh api -X DELETE repos/{owner}/{repo}/issues/comments/5'"


@pytest.mark.parametrize(
    "cmd",
    [
        PLACEHOLDER_DELETE,
        "curl -X DELETE https://api.github.com/repos/{owner}/{repo}/pulls/comments/123",
        "python3 -c 'import os; os.system(\"gh api -X DELETE repos/:owner/:repo/issues/comments/5\")'",
    ],
)
def test_a_placeholder_path_is_not_judged_on_these_routes(monkeypatch, cmd):
    """Only literal paths are looked up: a placeholder's repo depends on where gh
    runs (curl never fills one), and resolving that per segment was quadratic. A
    stated residual (#5206); the gh route still judges its own placeholders."""
    _seams(monkeypatch, _budget(current=T, state="below"), states={})
    monkeypatch.setattr(G, "_pr_is_open", lambda *a, **k: pytest.fail("looked up"))
    assert G._past_terminal_route_deny(G.analyze(cmd), cmd, CTX) is None


def test_a_dense_heredoc_resolves_no_cwd_while_looking_up(monkeypatch):
    """Lookups need no directory: the command is re-parsed only for a refusal,
    never per segment (a per-segment re-parse drained the deadline, MEASURED)."""
    _seams(monkeypatch, _budget(current=T, state="below"), states={})
    body = "\n".join(f"curl -X DELETE https://api.github.com/repos/o/r/pulls/comments/{i}" for i in range(200))
    cmd = f"cat > notes.md <<'EOF'\n{body}\nEOF"
    monkeypatch.setattr(G, "_effective_cwd", lambda *a, **k: pytest.fail("re-parsed"))
    monkeypatch.setattr(G, "_pr_is_open", lambda *a, **k: False)
    assert G._past_terminal_route_deny(G.analyze(cmd), cmd, CTX) is None


def test_a_decided_refusal_survives_a_cwd_failure(monkeypatch):
    """The cwd only shapes the message, so its failure must not turn a refusal
    into an allow (pre-PR review N-1, MEASURED)."""
    _seams(monkeypatch, _budget(current=T, state="below"), states={"comment:123": "OPEN"})

    def boom(*a, **k):
        raise RuntimeError("cwd")

    monkeypatch.setattr(G, "_effective_cwd", boom)
    cmd = OTHER_REST_REWRITES[0]
    assert "deletes or edits a comment" in (G._past_terminal_route_deny(G.analyze(cmd), cmd, CTX) or "")


def test_a_reader_defect_is_reported_once_per_command(monkeypatch, capsys):
    _seams(monkeypatch, _budget(current=T, state="below"), states={})

    def boom(*a, **k):
        raise RuntimeError("reader defect")

    monkeypatch.setattr(G, "_bg_inline_code", boom)
    cmd = f"{PY_REQUESTS_DELETE}; {PY_REQUESTS_DELETE}; {PY_REQUESTS_DELETE}"
    assert G._past_terminal_route_deny(G.analyze(cmd), cmd, CTX) is None
    assert capsys.readouterr().err.count("reader failed") == 1


def test_an_other_route_reader_that_raises_allows(monkeypatch, capsys):
    """D5: nothing is refused because it cannot be read, a reader defect included,
    and the defect is reported, never silent."""
    _seams(monkeypatch, _budget(current=T, state="below"), states={"comment:123": "OPEN"})

    def boom(*a, **k):
        raise RuntimeError("reader defect")

    monkeypatch.setattr(G, "_bg_inline_code", boom)
    cmd = PY_REQUESTS_DELETE
    assert G._past_terminal_route_deny(G.analyze(cmd), cmd, CTX) is None
    assert "reader failed, not judged: RuntimeError('reader defect')" in capsys.readouterr().err


def test_a_builder_guard_import_failure_leaves_the_gh_route_refused(tmp_path):
    """D4 / A-3: with builder_guard unimportable the hook still loads, the gh
    route is still refused, and the new routes are inert (allowed)."""
    hooks = tmp_path / "hooks"
    shutil.copytree(_HOOKS, hooks, ignore=shutil.ignore_patterns("__pycache__"))
    (hooks / "builder_guard.py").write_text("raise ImportError('broken on purpose')\n")
    env = {
        **os.environ,
        "_TEST_GH_PR_STATE": json.dumps({"comment:123": "OPEN", "repo:": "OPEN"}),
        "_TEST_TERMINAL_BUDGET": json.dumps(_budget(current=T, state="below")),
        "_TEST_GH_DERIVED_REPO": REPO,
        "_TEST_GH_PR_FILES": '{"filename": "src/benign.py", "previous_filename": null}',
    }
    env.pop("GENESIS_CC_SESSION", None)
    env.pop("GENESIS_BUILDER_KEY", None)

    def run(cmd: str) -> subprocess.CompletedProcess:
        payload = json.dumps({"tool_input": {"command": cmd}, "cwd": str(tmp_path)})
        return subprocess.run(
            [sys.executable, str(hooks / "git_push_guard.py")],
            input=payload, capture_output=True, text=True, env=env, timeout=120,
        )

    gh = run(f"gh api -X DELETE {C}")
    assert gh.returncode == 2 and "deletes or edits a comment" in gh.stderr, gh.stderr[-400:]
    curl = run(f"curl -X DELETE {CU}")
    assert "deletes or edits a comment" not in curl.stderr, curl.stderr[-400:]
    assert curl.returncode != 2, curl.stderr[-400:]
    # Guard the guard: the same curl command IS refused by an intact copy.
    (hooks / "builder_guard.py").write_text((_HOOKS / "builder_guard.py").read_text())
    assert run(f"curl -X DELETE {CU}").returncode == 2
