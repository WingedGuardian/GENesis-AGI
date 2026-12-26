"""contributor_comment.py: every refusal posts nothing; an allowed body posts once."""

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import contributor_comment as cc  # noqa: E402

HEAD = "abcdef1234567890abcdef1234567890abcdef12"
SLUG = "Example/Fixture"


@pytest.fixture
def env(tmp_path, monkeypatch):
    filer = cc.filer

    class OwnedPath(type(Path())):
        @classmethod
        def home(cls):
            return cls(tmp_path)

    monkeypatch.setattr(filer, "Path", OwnedPath)
    monkeypatch.setattr(filer, "privacy_scan", lambda title, text: [])
    state = SimpleNamespace(
        calls=[], posts=[], existing=[], pr_state="OPEN", head=HEAD, post_rc=0, tmp=tmp_path
    )

    def response(data, code=0):
        return subprocess.CompletedProcess([], code, json.dumps(data), "")

    def run(argv):
        argv = list(argv)
        state.calls.append(argv)
        if argv[:3] == ["gh", "repo", "view"]:
            if "viewerPermission" in argv:
                return response({"viewerPermission": "WRITE"})
            return response({"isFork": False, "nameWithOwner": SLUG})
        if argv[:3] == ["gh", "pr", "view"]:
            return response({"state": state.pr_state, "headRefOid": state.head})
        target = f"repos/{SLUG}/issues/7"
        if argv == ["gh", "api", target]:
            return response({"number": 7, "html_url": f"https://github.com/{SLUG}/pull/7"})
        if any(str(a).startswith(target + "/comments") for a in argv):
            if "POST" not in argv:
                return response([state.existing])
            body = Path(argv[argv.index("-F") + 1].removeprefix("body=@")).read_text()
            state.posts.append(body)
            if state.post_rc:
                return response({}, state.post_rc)
            posted = {
                "id": 42,
                "body": body,
                "html_url": f"https://github.com/{SLUG}/pull/7#issuecomment-42",
            }
            state.existing.append(posted)
            return response(posted)
        raise AssertionError(f"unexpected command: {argv!r}")

    def main(body, *extra, head=HEAD[:9]):
        f = tmp_path / "draft.md"
        f.write_text(body)
        return cc.main(
            ["post", "--pr", "7", "--head", head, "--body-file", str(f), *extra],
            run=lambda argv: state.run(argv),
        )

    state.run = run
    state.main = main
    return state


GOOD = "Thanks for this! The change to the parser is what we wanted.\n"


@pytest.mark.parametrize(
    "body, rule",
    [
        ("Thanks! @codex review this please.", "R1"),
        ("cc @CodeRabbitAI for a look.", "R1"),
        ("Please rebase onto current main.", "R2"),
        ("Then force-push the branch.", "R2"),
        ("Run git push --force afterwards.", "R2"),
        ("Use --force-with-lease when you push.", "R2"),
        ("Please squash your commits.", "R2"),
        ("Amend the last commit.", "R2"),
        ("Don't worry, rebase onto main.", "R2"),  # the negation is in the previous clause
        ("This branch needs a rebase onto main.", "R2"),
        ("Could you do a rebase?", "R2"),
        ("Please do a force-push after that.", "R2"),
        ("Your rebase onto main fixes it.", "R2"),
        ("Don't forget to rebase onto main.", "R2"),
        ("Don't hesitate to force-push.", "R2"),
        ("Not only rebase but also squash.", "R2"),
        ("Run git push origin my-branch --force afterwards.", "R2"),
        ("Then git push -u origin HEAD -f to update.", "R2"),
        ("A quick re-base would fix it.", "R2"),
        ("Then force‑push the branch.", "R2"),
        ("It isn't hard to rebase onto main.", "R2"),
        ("It's not hard to rebase onto main.", "R2"),
        ("Please do not merge but rebase.", "R2"),
        ("Instead of merging main rebase it.", "R2"),
        ("Don't merge – rebase onto main.", "R2"),
        ("Don't push yet (rebase first and then git push --force).", "R2"),
        ("Why not rebase onto main?", "R2"),
        ("Why not squash these commits?", "R2"),
        ("Why don't you rebase onto main?", "R2"),
        ("Don't push yet (merge main first and then git push --force).", "R2"),
        ("Don't push yet (wait for CI and then git push -f).", "R2"),
        ("Push again (with --force) once CI is green.", "R2"),
        ("Please push your fix (using -f).", "R2"),
        ("Never push to main directly, use git push origin +HEAD.", "R2"),
        ("The project owner decided this.", "R4"),
        ("The owner is going to decide.", "R4"),
        ("This needs a floor-accept from us.", "R3"),
        ("Add # review-override to the body.", "R3"),
        ("The owner decided to keep it.", "R4"),
        ("This is what the owner wants.", "R4"),
        ("That is the owner's call.", "R4"),
        ("The owner rejected this approach.", "R4"),
        ("The owner declined this approach.", "R4"),
        ("The owner will reject this.", "R4"),
        ("The owner refuses this.", "R4"),
        ("The owner would veto that.", "R4"),
    ],
)
def test_each_rule_refuses_before_any_network(env, body, rule, capsys):
    assert env.main(body) == 2
    assert env.calls == [] and env.posts == []
    assert rule in capsys.readouterr().err


@pytest.mark.parametrize(
    "body",
    [
        "No need to rebase: merge main into your branch.",
        "Please don't rebase or force-push a pushed branch.",
        "Merge main in rather than rebasing.",
        "The rebase carried over a stale line.",
        "Mail me at someone@codex.example if needed.",
        "The owner field in the payload is optional.",
        "Read contributor_comment.py: it posts once.",
        "See the spec amendment AM-2.",
        "We squash-merge on landing.",
        "You shouldn't rebase a pushed branch.",
        "As you asked, the owner field is optional.",
        "Merge main into your branch and push again.",
    ],
)
def test_allowed_bodies_pass_the_rules(body):
    assert cc.refusals(body) == []


def test_all_rules_are_reported_together():
    found = cc.refusals("@codex: rebase it; the owner decided; add floor-accept.")
    assert [p[:2] for p in found] == ["R1", "R2", "R3", "R4"]


@pytest.mark.parametrize(
    ("body", "named"),
    [
        ("Then git push https://user:SECRETVALUE@example.invalid/repo --force now.", "force-push"),
        ("Run git push origin +SECRETVALUE afterwards.", "force-push"),
        ("Use --force-with-lease when you push.", "force-push"),
        ("A quick re-base would fix it.", "rebase"),
        ("Please squash your commits.", "squash"),
        ("Amend the last commit.", "amend"),
    ],
)
def test_rewrite_refusal_names_the_operation_never_the_draft_text(env, body, named, capsys):
    assert env.main(body) == 2
    err = capsys.readouterr().err
    assert f"({named})" in err
    assert "SECRETVALUE" not in err and "example.invalid" not in err


def test_sigil_list_is_the_push_guards_closed_list():
    sys.path.insert(0, str(ROOT / "scripts" / "hooks"))
    import git_push_guard

    expected = git_push_guard._OWNER_ONLY_MERGE_SIGILS + git_push_guard._OWNER_ONLY_PR_OPEN_SIGILS
    assert cc._owner_only_sigils() == tuple(expected)


def test_sigil_list_load_failure_refuses(env, monkeypatch, capsys):
    def broken():
        raise ImportError("gone")

    monkeypatch.setattr(cc, "_owner_only_sigils", broken)
    assert env.main(GOOD) == 2
    assert env.posts == [] and "R3 could not load" in capsys.readouterr().err


@pytest.mark.parametrize("head", ["abc12", "not-hex-1234", HEAD + "0"])
def test_invalid_head_refuses_before_any_network(env, head):
    assert env.main(GOOD, head=head) == 2
    assert env.calls == []


def test_closed_pr_refuses(env, capsys):
    env.pr_state = "CLOSED"
    assert env.main(GOOD) == 2
    assert env.posts == [] and "not OPEN" in capsys.readouterr().err


def test_moved_head_refuses(env, capsys):
    env.head = "0" * 40
    assert env.main(GOOD) == 2
    assert env.posts == [] and "Review the new head" in capsys.readouterr().err


@pytest.mark.parametrize(
    "reply",
    [
        {},
        {"state": None, "headRefOid": HEAD},
        [],
        "rc=1",
        OSError("gh missing"),
        subprocess.TimeoutExpired(["gh"], 120),
    ],
)
def test_odd_pr_reads_refuse(env, monkeypatch, reply):
    real = env.run

    def run(argv):
        if list(argv)[:3] == ["gh", "pr", "view"]:
            env.calls.append(list(argv))
            if isinstance(reply, BaseException):
                raise reply
            if reply == "rc=1":
                return subprocess.CompletedProcess([], 1, "", "boom")
            return subprocess.CompletedProcess([], 0, json.dumps(reply), "")
        return real(argv)

    env.run = run
    assert env.main(GOOD) == 2
    assert env.posts == []


def test_delegated_refusal_propagates(env, monkeypatch):
    def refuse(title, text):
        raise cc.filer.Refused("blocked")

    monkeypatch.setattr(cc.filer, "privacy_scan", refuse)
    assert env.main(GOOD) == 2
    assert env.posts == []


def test_dry_run_preview_only_after_the_delegated_checks_pass(env, monkeypatch, capsys):
    monkeypatch.setattr(
        cc.filer, "privacy_scan", lambda t, x: (_ for _ in ()).throw(cc.filer.Refused("no"))
    )
    assert env.main(GOOD, "--dry-run") == 2
    assert "would post" not in capsys.readouterr().out


def test_allowed_body_posts_once_with_the_head_stamp(env):
    assert env.main(GOOD) == 0
    assert env.posts == [GOOD + f"\nReviewed at head `{HEAD[:7]}`.\n"]


def test_stamp_is_skipped_when_the_body_names_the_head(env):
    body = f"Reviewed at {HEAD[:7]}: looks good.\n"
    assert env.main(body) == 0
    assert env.posts == [body]


def test_dry_run_posts_nothing(env, capsys):
    assert env.main(GOOD, "--dry-run") == 0
    assert env.posts == []
    assert "would post to Example/Fixture#7" in capsys.readouterr().out


def test_duplicate_exit_code_propagates(env):
    assert env.main(GOOD) == 0
    assert env.main(GOOD) == 3
    assert len(env.posts) == 1


def test_indeterminate_exit_code_propagates(env):
    env.post_rc = 1
    assert env.main(GOOD) == 4
    assert len(env.posts) == 1


def test_temp_body_is_removed(env, tmp_path, monkeypatch):
    made = []
    real = cc.tempfile.mkstemp

    def spy(*a, **k):
        fd, path = real(*a, dir=tmp_path, **k)
        made.append(path)
        return fd, path

    monkeypatch.setattr(cc.tempfile, "mkstemp", spy)
    assert env.main(GOOD) == 0
    assert made and not Path(made[0]).exists()
