"""`gh pr create` needs an independent review of the branch: the hook, run for real.

Every case runs the script as the harness does (stdin payload, exit code, stderr), in a
real git repository with a real linked worktree. The transcripts are synthetic but carry
the fields Claude Code writes (measured on 2.1.299).
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.conftest import private_module

ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / "scripts" / "hooks" / "pr_open_review_gate.py"
PUBLIC = "acme/widgets"
# This install's own repositories besides the public one (genesis.yaml
# companion_repos). A create on one stays out of scope; a create on a repository
# proven not Genesis's is gated as the public repo's is (spec AM-3).
OWN = "acme/widgets,acme/elsewhere,acme/other,me/fork,other/repo"
CREATE = 'gh pr create --title "t" --body "b"'
SIGIL = "# pr-review-waived"
#: What a refusal names instead of the sigil (the gate's ``_OWNER_DECISIONS``).
WAIVER = "PR-review waiver"


def _git(cwd, *args):
    subprocess.run(
        ["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        check=True,
        capture_output=True,
    )


@pytest.fixture(autouse=True)
def _no_session_markers(monkeypatch):
    """The hook reads its own environment, which pytest inherits from the session
    running it: a Genesis session would otherwise change these verdicts."""
    for var in ("GENESIS_CC_SESSION", "GENESIS_SESSION_SUPERVISED", "GENESIS_BUILDER_KEY"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def box(tmp_path):
    """A main checkout, a linked worktree on feat/x, and an empty session."""
    main = tmp_path / "genesis"
    main.mkdir()
    _git(main, "init", "-q", "-b", "main")
    _git(main, "remote", "add", "origin", f"https://github.com/{PUBLIC}.git")
    _git(main, "commit", "-q", "--allow-empty", "-m", "base")
    wt = tmp_path / "worktrees" / "gate-work"
    _git(main, "worktree", "add", "-q", "-b", "feat/x", str(wt))
    transcript = tmp_path / "sessions" / "s1.jsonl"
    transcript.parent.mkdir()
    transcript.write_text('{"type":"user"}\n')

    class Box:
        pass

    b = Box()
    b.main, b.wt, b.transcript, b.tmp = main, wt, transcript, tmp_path
    b.overrides = tmp_path / "overrides"
    return b


def _agent(
    box,
    agent_type="genesis-architect",
    prompt="Review the staged diff.",
    branch="feat/x",
    cwd=None,
    stop="end_turn",
    model="claude-opus-5-5",
    trailer=None,
    name="agent-a1",
    text="x",
):
    agents = box.transcript.with_suffix("") / "subagents"
    agents.mkdir(parents=True, exist_ok=True)
    (agents / f"{name}.meta.json").write_text(json.dumps({"agentType": agent_type}))
    lines = [
        {
            "type": "user",
            "cwd": str(cwd if cwd is not None else box.tmp / "elsewhere"),
            "gitBranch": branch,
            "message": {"role": "user", "content": prompt},
        },
        {
            "type": "assistant",
            "message": {
                "stop_reason": stop,
                "model": model,
                "content": [{"type": "text", "text": text}],
            },
        },
    ]
    if trailer:
        lines.append(trailer)
    (agents / f"{name}.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))


def _run(
    box,
    cmd=CREATE,
    cwd=None,
    *,
    public=PUBLIC,
    dispatched=False,
    transcript="default",
    extra_env=None,
    session_id="s1",
):
    env = {
        **os.environ,
        "_TEST_CANONICAL_PUBLIC_REPO": public,
        "_TEST_COMPANION_REPOS": OWN,
        "GENESIS_MERGE_OVERRIDE_DIR": str(box.overrides),
    }
    env.pop("GENESIS_CC_SESSION", None)
    env.pop("GH_REPO", None)
    env.pop("GH_HOST", None)
    if dispatched:
        env["GENESIS_CC_SESSION"] = "1"
    env.update(extra_env or {})
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": cmd},
        "cwd": str(cwd if cwd is not None else box.wt),
        "session_id": session_id,
    }
    if transcript == "default":
        payload["transcript_path"] = str(box.transcript)
    elif transcript is not None:
        payload["transcript_path"] = transcript
    return subprocess.run(
        [sys.executable, str(HOOK)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        cwd=box.tmp,
    )


def _rows(box):
    return [
        json.loads(ln) for f in box.overrides.glob("*.jsonl") for ln in f.read_text().splitlines()
    ]


class TestEvidence:
    def test_no_review_refuses_and_names_the_branch_and_the_fix(self, box):
        done = _run(box)
        assert done.returncode == 2
        assert "feat/x" in done.stderr and "/deep-review" in done.stderr and WAIVER in done.stderr
        assert SIGIL not in done.stderr  # the remedy names the decision, not its syntax

    @pytest.mark.parametrize(
        "agent_type",
        [
            "genesis-architect",
            "genesis-security-reviewer",
            "feature-dev:code-reviewer",
            "pr-review-toolkit:code-reviewer",
        ],
    )
    def test_a_finished_reviewer_on_the_branch_passes(self, box, agent_type):
        _agent(box, agent_type=agent_type)
        assert _run(box).returncode == 0

    @pytest.mark.parametrize(
        "agent_type", ["general-purpose", "Explore", "Plan", "fork", "workflow-subagent"]
    )
    def test_other_agents_do_not_count(self, box, agent_type):
        _agent(box, agent_type=agent_type)
        assert _run(box).returncode == 2

    def test_the_builtin_code_review_counts_by_its_recipe_header(self, box):
        _agent(
            box,
            agent_type="general-purpose",
            prompt="`low effort → 1 diff pass → no verify → ≤4 findings`\n\n## Turn 1",
        )
        assert _run(box).returncode == 0

    def test_a_builder_that_mentions_the_recipe_later_does_not_count(self, box):
        _agent(box, agent_type="general-purpose", prompt="Build it. Then note `low effort → x`")
        assert _run(box).returncode == 2

    def test_an_old_reviewer_format_on_an_unrelated_record_does_not_break_the_scan(self, box):
        _agent(box, name="agent-good")
        _agent(box, name="agent-bad")
        agents = box.transcript.with_suffix("") / "subagents"
        (agents / "agent-bad.jsonl").write_text("not json\n")
        # Newest first, so the bad record is the one actually reached first.
        good, bad = agents / "agent-good.meta.json", agents / "agent-bad.meta.json"
        os.utime(good, (1_000, 1_000))
        os.utime(bad, (2_000, 2_000))
        assert _run(box).returncode == 0


class TestTiedToTheBranch:
    def test_a_review_of_another_branch_does_not_count(self, box):
        _agent(box, branch="feat/other")
        assert _run(box).returncode == 2

    def test_the_prompt_naming_the_branch_ties_it(self, box):
        _agent(box, branch="main", prompt="Review the staged diff on feat/x please.")
        assert _run(box).returncode == 0

    def test_the_prompt_naming_the_worktree_ties_it(self, box):
        _agent(box, branch="main", prompt=f"Review {box.wt} now.")
        assert _run(box).returncode == 0

    @pytest.mark.parametrize(
        "text", ["see feat/xy", "see feat/x-other", "see prefeat/x", "see feat/x/other"]
    )
    def test_a_longer_word_containing_the_branch_does_not_tie_it(self, box, text):
        _agent(box, branch="main", prompt=f"Review {text}.")
        assert _run(box).returncode == 2

    def test_running_in_the_worktree_ties_it(self, box):
        _agent(box, branch="main", cwd=box.wt)
        assert _run(box).returncode == 0

    def test_the_main_checkout_ties_nothing(self, box):
        # Every session starts in the main checkout, so a reviewer there says nothing
        # about which branch it read. Its directory name is no signal either.
        _agent(box, branch="main", cwd=box.main, prompt=f"Review something in {box.main}.")
        assert _run(box, f"{CREATE} --head feat/x", cwd=box.main).returncode == 2

    @pytest.mark.parametrize("via", ["cwd", "prompt"])
    def test_the_main_checkout_ties_nothing_for_its_own_branch(self, box, via):
        _git(box.main, "switch", "-q", "-c", "feat/m")
        if via == "cwd":
            _agent(box, branch="elsewhere", cwd=box.main)
        else:
            _agent(box, branch="elsewhere", prompt=f"Review {box.main}/a.py.")
        assert _run(box, cwd=box.main).returncode == 2

    def test_a_path_inside_the_worktree_names_it(self, box):
        _agent(box, branch="main", prompt=f"Review {box.wt}/a.py.")
        assert _run(box).returncode == 0

    def test_a_worktree_named_with_a_plain_word_needs_a_path(self, box):
        wt = box.tmp / "worktrees" / "review"
        _git(box.main, "worktree", "add", "-q", "-b", "feat/y", str(wt))
        _agent(box, branch="main", prompt="Please review this change.")
        assert _run(box, cwd=wt).returncode == 2
        _agent(box, branch="main", prompt=f"Please read {wt}/a.py.")
        assert _run(box, cwd=wt).returncode == 0

    def test_an_explicit_head_is_the_branch_judged(self, box):
        _agent(box, branch="feat/other")
        assert _run(box, f"{CREATE} --head feat/other").returncode == 0
        assert _run(box, f"{CREATE} --head me:feat/other").returncode == 0
        assert _run(box, f"{CREATE} --head feat/third").returncode == 2

    def test_a_worktree_directory_does_not_vouch_for_an_explicit_other_head(self, box):
        _agent(box, branch="main", cwd=box.wt)
        assert _run(box, f"{CREATE} --head feat/third").returncode == 2

    def test_a_prompt_naming_this_worktree_does_not_vouch_for_an_explicit_other_head(self, box):
        _agent(box, branch="main", prompt=f"Review {box.wt} now.")
        assert _run(box, f"{CREATE} --head feat/third").returncode == 2

    def test_an_explicit_head_of_this_very_branch_keeps_the_worktree_tie(self, box):
        _agent(box, branch="main", prompt=f"Review {box.wt} now.")
        assert _run(box, f"{CREATE} --head feat/x").returncode == 0
        _agent(box, branch="main", cwd=box.wt, prompt="Review the diff.")
        assert _run(box, f"{CREATE} --head feat/x").returncode == 0

    def test_a_cd_into_the_worktree_is_followed(self, box):
        _agent(box)
        assert _run(box, f"cd {box.wt} && {CREATE}", cwd=box.main).returncode == 0
        _agent(box, branch="feat/other")
        assert _run(box, f"cd {box.wt} && {CREATE}", cwd=box.main).returncode == 2


class TestFinished:
    @pytest.mark.parametrize("stop", ["tool_use", None, "max_tokens"])
    def test_a_run_that_did_not_end_normally_does_not_count(self, box, stop):
        _agent(box, stop=stop)
        assert _run(box).returncode == 2

    def test_a_usage_limit_ending_does_not_count(self, box):
        _agent(box, model="<synthetic>")
        assert _run(box).returncode == 2

    def test_a_line_after_the_final_turn_is_read_past(self, box):
        _agent(box, trailer={"type": "attachment", "attachment": {}})
        assert _run(box).returncode == 0

    def test_a_tool_call_after_end_of_text_means_still_running(self, box):
        _agent(
            box,
            trailer={
                "type": "assistant",
                "message": {"stop_reason": "tool_use", "model": "m", "content": []},
            },
        )
        assert _run(box).returncode == 2


class TestScope:
    def test_no_declared_public_repo_is_out_of_scope(self, box):
        assert _run(box, public="").returncode == 0

    def test_a_checkout_of_another_repo_is_out_of_scope(self, box):
        assert _run(box, public="acme/other").returncode == 0

    def test_explicit_repo_decides(self, box):
        assert _run(box, f"{CREATE} --repo acme/elsewhere").returncode == 0
        assert _run(box, f"{CREATE} --repo {PUBLIC}", cwd=box.tmp).returncode == 2
        assert _run(box, f"{CREATE} -R {PUBLIC.upper()}").returncode == 2

    def test_the_last_repo_flag_wins_as_it_does_in_gh(self, box):
        assert _run(box, f"{CREATE} --repo acme/elsewhere --repo {PUBLIC}").returncode == 2
        assert _run(box, f"{CREATE} --repo {PUBLIC} --repo acme/elsewhere").returncode == 0

    def test_a_remote_other_than_origin_counts(self, box):
        _git(box.main, "remote", "set-url", "origin", "https://github.com/me/fork.git")
        assert _run(box).returncode == 0
        _git(box.main, "remote", "add", "upstream", f"https://github.com/{PUBLIC}.git")
        assert _run(box).returncode == 2

    @pytest.mark.parametrize(
        "cmd",
        [
            "git status",
            "gh pr create --help",
            f"{CREATE} --dry-run",
            "gh pr view 1",
            "gh issue create --title t --body b",
            f"echo '{CREATE}'",
        ],
    )
    def test_other_commands_pass(self, box, cmd):
        assert _run(box, cmd).returncode == 0


class TestOtherRepositories:
    """AM-3: a create on a repository proven not Genesis's (a profile README, a
    scratch repo) needs a review as the public repo's does; Genesis's own
    repositories, a same-named fork and anything unprovable stay out of scope."""

    STRANGER = "someone/profile"

    def test_an_other_repo_named_by_repo_is_gated(self, box):
        r = _run(box, f"{CREATE} --repo {self.STRANGER}")
        assert r.returncode == 2 and "could not verify" not in r.stderr, r.stderr

    def test_an_other_repo_is_allowed_after_a_review(self, box):
        _agent(box)
        assert _run(box, f"{CREATE} --repo {self.STRANGER}").returncode == 0

    def test_an_other_checkout_is_gated(self, box):
        _git(box.main, "remote", "set-url", "origin", f"https://github.com/{self.STRANGER}.git")
        assert _run(box).returncode == 2

    def test_an_other_repo_in_gh_repo_is_gated(self, box):
        env = {"GH_REPO": self.STRANGER}
        assert _run(box, cwd=box.tmp, extra_env=env).returncode == 2

    def test_a_stored_default_on_an_other_repo_is_gated(self, box):
        _git(box.main, "config", "remote.origin.gh-resolved", self.STRANGER)
        assert _run(box).returncode == 2

    def test_a_hostless_repo_on_an_enterprise_host_stays_out_of_scope(self, box):
        env = {"GH_HOST": "ghe.example.com"}
        cmd = f"{CREATE} --repo {self.STRANGER}"
        assert _run(box, cmd, cwd=box.tmp, extra_env=env).returncode == 0
        env = {"GH_HOST": "ghe.example.com", "GH_REPO": self.STRANGER}
        assert _run(box, cwd=box.tmp, extra_env=env).returncode == 0

    def test_an_inline_gh_host_does_not_refuse_an_enterprise_checkout(self, box):
        _git(box.main, "remote", "set-url", "origin", "https://ghe.example.com/corp/app.git")
        assert _run(box, f"GH_HOST=ghe.example.com {CREATE}", cwd=box.main).returncode == 0
        cmd = f"GH_HOST=ghe.example.com {CREATE} --repo https://ghe.example.com/corp/app"
        assert _run(box, cmd, cwd=box.main).returncode == 0

    def test_an_inline_gh_host_does_not_refuse_a_reviewed_public_create(self, box):
        _agent(box)
        assert _run(box, f"GH_HOST=github.com {CREATE}").returncode == 0
        assert _run(box, f"GH_HOST=github.com {CREATE} --repo {PUBLIC}").returncode == 0

    @pytest.mark.parametrize(
        "cmd",
        [
            "gh pr create --title t --body-file - <<'EOF'\nSet GH_HOST=ghe.example.com first.\nEOF",
            'gh pr create --title "t" --body "GH_HOST=x is how to target GHE"',
        ],
    )
    def test_gh_host_text_in_a_body_is_not_an_assignment(self, box, cmd):
        _agent(box)
        assert _run(box, cmd).returncode == 0

    def test_a_hostless_repo_with_gh_host_github_is_still_gated(self, box):
        env = {"GH_HOST": "github.com"}
        cmd = f"{CREATE} --repo {self.STRANGER}"
        assert _run(box, cmd, cwd=box.tmp, extra_env=env).returncode == 2

    def test_a_companion_repo_stays_out_of_scope(self, box):
        assert _run(box, f"{CREATE} --repo acme/elsewhere", cwd=box.tmp).returncode == 0

    def test_a_same_named_repo_under_another_owner_stays_out_of_scope(self, box):
        # AM-4: the name match that makes a fork `public` for the classifier does
        # not widen this gate, which names the public repo exactly.
        assert _run(box, f"{CREATE} --repo someone/widgets", cwd=box.tmp).returncode == 0

    def test_an_unprovable_repo_stays_out_of_scope(self, box):
        # A malformed companion list makes every class `unknown`: today's scope.
        env = {"_TEST_COMPANION_REPOS": "$X"}
        cmd = f"{CREATE} --repo {self.STRANGER}"
        assert _run(box, cmd, cwd=box.tmp, extra_env=env).returncode == 0

    def test_a_cd_that_may_not_run_into_an_other_checkout_cannot_be_verified(self, box):
        # If the conditional `cd` is skipped, gh runs in the public worktree, whose
        # branch nobody reviewed: a review of the scratch checkout's branch must not
        # let it through.
        scratch = box.tmp / "scratch"
        scratch.mkdir()
        _git(scratch, "init", "-q", "-b", "feat/s")
        _git(scratch, "remote", "add", "origin", f"https://github.com/{self.STRANGER}.git")
        _git(scratch, "commit", "-q", "--allow-empty", "-m", "base")
        _agent(box, branch="feat/s", cwd=scratch)
        cmd = f"test -f {box.tmp}/nonexistent && cd {scratch}; {CREATE}"
        r = _run(box, cmd, cwd=box.wt)
        assert r.returncode == 2 and "may not have run" in r.stderr, r.stderr

    def test_a_cd_that_may_not_run_out_of_an_other_checkout_cannot_be_verified(self, box):
        # The mirror: started in an unreviewed scratch checkout, a skipped `cd` into
        # the reviewed public worktree leaves gh opening a PR from the scratch branch.
        scratch = box.tmp / "scratch"
        scratch.mkdir()
        _git(scratch, "init", "-q", "-b", "feat/s")
        _git(scratch, "remote", "add", "origin", f"https://github.com/{self.STRANGER}.git")
        _git(scratch, "commit", "-q", "--allow-empty", "-m", "base")
        _agent(box)  # feat/x, the public worktree's branch
        cmd = f"test -f {box.tmp}/nonexistent && cd {box.wt}; {CREATE}"
        r = _run(box, cmd, cwd=scratch)
        assert r.returncode == 2 and "may not have run" in r.stderr, r.stderr

    def test_a_cd_that_may_not_run_between_public_worktrees_cannot_be_verified(self, box):
        other = box.tmp / "worktrees" / "unreviewed"
        _git(box.main, "worktree", "add", "-q", "-b", "feat/y", str(other))
        _agent(box)  # feat/x only
        cmd = f"test -f {box.tmp}/nonexistent && cd {box.wt}; {CREATE}"
        r = _run(box, cmd, cwd=other)
        assert r.returncode == 2 and "may not have run" in r.stderr, r.stderr

    def test_an_opening_cd_then_a_skippable_one_cannot_be_verified(self, box):
        # gh lands in the opening cd's unreviewed worktree if the second cd is skipped.
        other = box.tmp / "worktrees" / "unreviewed"
        _git(box.main, "worktree", "add", "-q", "-b", "feat/y", str(other))
        _agent(box)  # feat/x only
        cmd = f"cd {other}; test -f {box.tmp}/nonexistent && cd {box.wt}; {CREATE}"
        r = _run(box, cmd, cwd=box.tmp)
        assert r.returncode == 2 and "may not have run" in r.stderr, r.stderr

    def test_two_skippable_cds_cannot_be_verified(self, box):
        other = box.tmp / "worktrees" / "unreviewed"
        _git(box.main, "worktree", "add", "-q", "-b", "feat/y", str(other))
        _agent(box)
        cmd = f"test -f {box.tmp}/a || cd {other}; test -f {box.tmp}/b && cd {box.wt}; {CREATE}"
        r = _run(box, cmd, cwd=box.tmp)
        assert r.returncode == 2 and "may not have run" in r.stderr, r.stderr

    def test_a_repeated_skippable_cd_cannot_be_verified(self, box):
        # A repeated `cd` text is looked up at its first occurrence, which would put the
        # directory before it outside any repo; with both conditional cds skipped gh
        # runs in the unreviewed worktree.
        other = box.tmp / "worktrees" / "unreviewed"
        _git(box.main, "worktree", "add", "-q", "-b", "feat/y", str(other))
        _agent(box)
        t = box.tmp
        cmd = (
            f"true; cd {t}; cd {box.wt}; cd {t}; cd {other}; "
            f"test -f {t}/n && cd {t}; test -f {t}/m && cd {box.wt}; {CREATE}"
        )
        r = _run(box, cmd, cwd=t)
        assert r.returncode == 2 and "could not verify" in r.stderr, r.stderr

    def test_a_relative_cd_after_a_skippable_one_cannot_be_verified(self, box):
        _agent(box)
        cmd = f"test -f {box.tmp}/n && cd {box.tmp}/worktrees; test -f {box.tmp}/m && cd gate-work; {CREATE}"
        r = _run(box, cmd, cwd=box.tmp)
        assert r.returncode == 2 and "could not verify" in r.stderr, r.stderr

    def test_a_second_opening_cd_may_not_run(self, box):
        # `cd /missing && cd <reviewed>; gh pr create`: the first cd fails, the second
        # is skipped, and gh runs in the unreviewed worktree.
        other = box.tmp / "worktrees" / "unreviewed"
        _git(box.main, "worktree", "add", "-q", "-b", "feat/y", str(other))
        _agent(box)
        cmd = f"cd {box.tmp}/missing && cd {box.wt}; {CREATE}"
        r = _run(box, cmd, cwd=other)
        assert r.returncode == 2 and "could not verify" in r.stderr, r.stderr

    def test_an_or_chained_opening_cd_may_not_run(self, box):
        other = box.tmp / "worktrees" / "unreviewed"
        _git(box.main, "worktree", "add", "-q", "-b", "feat/y", str(other))
        _agent(box)
        cmd = f"cd {other} || cd {box.wt}; {CREATE}"
        r = _run(box, cmd, cwd=box.tmp)
        assert r.returncode == 2 and "may not have run" in r.stderr, r.stderr

    def test_a_named_repo_does_not_pin_the_head_through_a_skippable_cd(self, box):
        # #5971: --repo pins the target only; gh opens the branch it was left on.
        other = box.tmp / "worktrees" / "unreviewed"
        _git(box.main, "worktree", "add", "-q", "-b", "feat/y", str(other))
        _agent(box)
        cmd = f"test -f {box.tmp}/nonexistent && cd {box.wt}; {CREATE} --repo {PUBLIC}"
        r = _run(box, cmd, cwd=other)
        assert r.returncode == 2 and "--head" in r.stderr, r.stderr

    def test_a_named_repo_and_head_pass_through_a_skippable_cd(self, box):
        other = box.tmp / "worktrees" / "unreviewed"
        _git(box.main, "worktree", "add", "-q", "-b", "feat/y", str(other))
        _agent(box)
        cmd = (
            f"test -f {box.tmp}/nonexistent && cd {box.wt}; "
            f"{CREATE} --repo {PUBLIC} --head feat/x"
        )
        r = _run(box, cmd, cwd=other)
        assert r.returncode == 0, r.stderr

    def test_a_cd_after_the_create_does_not_count(self, box):
        _agent(box)
        assert _run(box, f"{CREATE} --repo {PUBLIC} && cd {box.tmp}").returncode == 0
        assert _run(box, f"{CREATE}; cd {box.tmp}; echo done").returncode == 0

    def test_a_cd_that_may_not_run_from_outside_any_repo_still_passes(self, box):
        _agent(box)
        cmd = f"test -f {box.tmp}/nonexistent && cd {box.wt}; {CREATE}"
        assert _run(box, cmd, cwd=box.tmp).returncode == 0

    def test_a_dispatched_create_on_an_other_repo_cannot_be_waived(self, box):
        cmd = f"{CREATE} --repo {self.STRANGER}  {SIGIL}"
        r = _run(box, cmd, cwd=box.tmp, dispatched=True)
        assert r.returncode == 2


class TestUnreadableCommand:
    CMD = "gh pr \\\ncreate --title t --body b"

    def test_this_hook_defers_on_a_command_the_parser_cannot_read(self, box):
        assert _run(box, self.CMD).returncode == 0

    def test_the_push_guard_refuses_that_command(self, box):
        # The deferral above is only sound if this holds: otherwise the shape opens a PR
        # past both hooks.
        env = {**os.environ, "_TEST_CANONICAL_PUBLIC_REPO": PUBLIC, "_TEST_COMPANION_REPOS": OWN}
        env.pop("GENESIS_CC_SESSION", None)
        payload = {"tool_name": "Bash", "tool_input": {"command": self.CMD}, "cwd": str(box.wt)}
        done = subprocess.run(
            [sys.executable, str(HOOK.parent / "git_push_guard.py")],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
            cwd=box.wt,
        )
        assert done.returncode == 2, done.stderr


class TestOverride:
    def test_it_lets_the_pr_open_and_is_logged_with_no_command_text(self, box):
        done = _run(box, f'gh pr create --title "secret-looking" --body "b" {SIGIL}')
        assert done.returncode == 0
        rows = _rows(box)
        assert [r["sigil"] for r in rows] == ["pr-review-waived"]
        assert rows[0]["outcome"] == "allowed" and "secret-looking" not in json.dumps(rows)
        assert len(rows[0]["head"]) == 40  # which commit the yes covered

    def test_it_works_on_the_required_first_push_shape(self, box):
        assert _run(box, f"git push -u origin HEAD && {CREATE} {SIGIL}").returncode == 0

    def test_that_shape_still_qualifies_for_the_push_guard(self, box):
        guard = private_module("git_push_guard_for_pr_open_gate", HOOK.parent / "git_push_guard.py")
        (box.wt / "body.md").write_text("b")
        cmd = f'git push -u origin HEAD && gh pr create --title "t" --body-file body.md {SIGIL}'
        segs, blind = guard.analyze_checked(cmd)
        assert blind is None
        assert guard._push_then_pr_create(segs, segs[0], cmd, str(box.wt)) is segs[1]

    def test_it_is_not_needed_and_not_logged_when_reviewed(self, box):
        _agent(box)
        assert _run(box, f"{CREATE} {SIGIL}").returncode == 0
        assert _rows(box) == []

    def test_the_word_inside_a_quoted_value_waives_nothing(self, box):
        assert _run(box, f'gh pr create --title "{SIGIL}" --body "b"').returncode == 2

    def test_on_another_segment_it_waives_nothing(self, box):
        assert _run(box, f"{CREATE} && echo ok {SIGIL}").returncode == 2

    def test_a_dispatched_session_cannot_use_it(self, box):
        done = _run(box, f"{CREATE} {SIGIL}", dispatched=True)
        assert done.returncode == 2 and "dispatched" in done.stderr
        assert _rows(box) == []

    def test_a_detached_builder_cannot_use_it(self, box):
        """A builder carries GENESIS_BUILDER_KEY and no GENESIS_CC_SESSION (so it can
        push), and nobody attends it: no owner was there to say yes."""
        done = _run(box, f"{CREATE} {SIGIL}", extra_env={"GENESIS_BUILDER_KEY": "b1"})
        assert done.returncode == 2 and "detached builder" in done.stderr
        assert _rows(box) == []

    def test_an_owner_attended_conversation_can_use_it(self, box):
        """A channel chat the owner is in (owner ruling 8aaa436e): same rule as merge."""
        done = _run(
            box,
            f"{CREATE} {SIGIL}",
            dispatched=True,
            extra_env={"GENESIS_SESSION_SUPERVISED": "1"},
        )
        assert done.returncode == 0, done.stderr
        assert [r["session"] for r in _rows(box)] == ["attended"]

    def test_the_row_carries_the_payload_session_id(self, box, monkeypatch):
        for var in ("GENESIS_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
            monkeypatch.delenv(var, raising=False)
        sid = "5f1c2e3a-0b4d-4c5e-9f60-7a8b9c0d1e2f"
        assert _run(box, f"{CREATE} {SIGIL}", session_id=sid).returncode == 0
        assert [r["session_id"] for r in _rows(box)] == [sid]

    def test_a_dispatched_session_with_a_review_passes(self, box):
        _agent(box)
        assert _run(box, dispatched=True).returncode == 0


class TestCouldNotVerify:
    @pytest.mark.parametrize(
        "transcript", [None, "", "/nonexistent/s.jsonl", "/tmp/not-a-transcript.txt"]
    )
    def test_unreadable_session_records_block_and_say_so(self, box, transcript):
        done = _run(box, transcript=transcript)
        assert done.returncode == 2 and "could not verify" in done.stderr

    def test_the_override_is_the_repair_path(self, box):
        assert _run(box, f"{CREATE} {SIGIL}", transcript=None).returncode == 0

    def test_an_unresolvable_directory_blocks_and_says_so(self, box):
        done = _run(box, f'cd "$UNSET_DIR" && {CREATE}')
        assert done.returncode == 2 and "could not verify" in done.stderr

    def test_an_unresolvable_directory_blocks_when_the_repo_is_named_too(self, box):
        done = _run(box, f'cd "$UNSET_DIR" && {CREATE} --repo {PUBLIC}')
        assert done.returncode == 2 and "could not verify" in done.stderr

    def test_an_unresolvable_directory_is_still_out_of_scope_with_no_public_repo(self, box):
        assert _run(box, f'cd "$UNSET_DIR" && {CREATE}', public="").returncode == 0

    def test_an_expanded_head_blocks_and_says_so(self, box):
        done = _run(box, f'{CREATE} --head "$BRANCH"')
        assert done.returncode == 2 and "could not verify" in done.stderr

    def test_a_detached_head_blocks_and_says_so(self, box):
        _git(box.wt, "checkout", "-q", "--detach")
        done = _run(box)
        assert done.returncode == 2 and "could not verify" in done.stderr


class TestFlagValuesAreNotFlags:
    """A flag's value is the caller's text, so it can spell anything."""

    @pytest.mark.parametrize(
        "extra",
        [
            '--title "-Rother/repo"',
            '-t "-Rother/repo"',
            '--reviewer "-Rother/repo"',
            '--title "--repo=other/repo"',
            "--title --dry-run",
            "--body --dry-run",
            '--title "--head=feat/reviewed"',
        ],
    )
    def test_they_change_nothing(self, box, extra):
        _agent(box, branch="feat/reviewed")
        done = _run(box, f"gh pr create --body b {extra}")
        assert done.returncode == 2
        assert "feat/x" in done.stderr

    def test_a_glued_head_is_the_head(self, box):
        _agent(box, branch="feat/reviewed")
        assert _run(box, f"{CREATE} -Hfeat/reviewed").returncode == 0
        assert _run(box, f"{CREATE} -Hfeat/other").returncode == 2

    def test_a_real_dry_run_still_passes(self, box):
        assert _run(box, f"{CREATE} --dry-run").returncode == 0

    def test_an_unknown_option_cannot_be_judged(self, box):
        _agent(box)
        done = _run(box, f"{CREATE} --brand-new-flag x")
        assert done.returncode == 2 and "could not verify" in done.stderr

    def test_the_new_spelling_of_create_is_gated(self, box):
        assert _run(box, 'gh pr new --title "t" --body "b"').returncode == 2


class TestRepoSpellings:
    @pytest.mark.parametrize(
        "repo",
        [
            f"https://github.com/{PUBLIC}.git",
            f"https://github.com/{PUBLIC}",
            f"git@github.com:{PUBLIC}.git",
            f"ssh://git@github.com/{PUBLIC}",
            f"github.com/{PUBLIC}",
            PUBLIC,
        ],
    )
    def test_each_names_the_public_repo_from_anywhere(self, box, repo):
        assert _run(box, f"{CREATE} --repo {repo}", cwd=box.tmp).returncode == 2

    @pytest.mark.parametrize(
        "repo", ["ghe.example.com/acme/widgets", "acme/other", "https://github.com/acme/other"]
    )
    def test_others_are_out_of_scope(self, box, repo):
        assert _run(box, f"{CREATE} --repo {repo}").returncode == 0

    @pytest.mark.parametrize(
        "cmd",
        [
            f'{CREATE} --repo "$R"',
            f'{CREATE} --repo "$OWNER/other"',
            f'{CREATE} --repo "$HOST/acme/other"',
            f"GH_REPO=other/repo {CREATE}",
            f"export GH_REPO=other/repo && {CREATE}",
        ],
    )
    def test_a_selector_this_cannot_read_cannot_be_judged(self, box, cmd):
        done = _run(box, cmd)
        assert done.returncode == 2 and "could not verify" in done.stderr


class TestGitFailure:
    def _shim(self, box, body):
        bin_dir = box.tmp / "bin"
        bin_dir.mkdir()
        shim = bin_dir / "git"
        shim.write_text(f"#!/bin/sh\n{body}\n")
        shim.chmod(0o755)
        return {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}

    def _run_env(self, box, extra):
        env = {
            **os.environ,
            **extra,
            "_TEST_CANONICAL_PUBLIC_REPO": PUBLIC,
            "_TEST_COMPANION_REPOS": OWN,
        }
        env.pop("GENESIS_CC_SESSION", None)
        env.pop("GH_REPO", None)
        payload = {
            "tool_name": "Bash",
            "tool_input": {"command": CREATE},
            "cwd": str(box.wt),
            "transcript_path": str(box.transcript),
        }
        return subprocess.run(
            [sys.executable, str(HOOK)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
            cwd=box.tmp,
        )

    def test_git_that_hangs_cannot_be_judged(self, box):
        done = self._run_env(box, self._shim(box, "exec sleep 60"))
        assert done.returncode == 2 and "could not verify" in done.stderr

    def test_a_directory_git_says_is_no_repo_is_out_of_scope(self, box):
        plain = box.tmp / "plain"
        plain.mkdir()
        assert _run(box, cwd=plain).returncode == 0


class TestEarlierSteps:
    @pytest.mark.parametrize(
        "step", ["git switch feat/other", "git checkout feat/other", "pushd /tmp"]
    )
    def test_a_step_that_moves_the_branch_cannot_be_judged(self, box, step):
        _agent(box)
        done = _run(box, f"{step} && {CREATE}")
        assert done.returncode == 2 and "could not verify" in done.stderr

    def test_naming_the_head_resolves_it(self, box):
        _agent(box, branch="feat/other")
        assert _run(box, f"git switch feat/other && {CREATE} --head feat/other").returncode == 0


class TestFormatDrift:
    def _meta(self, box, payload):
        agents = box.transcript.with_suffix("") / "subagents"
        agents.mkdir(parents=True, exist_ok=True)
        (agents / "agent-a1.meta.json").write_text(payload)

    @pytest.mark.parametrize(
        "payload", ['{"renamed": "genesis-architect"}', '{"agentType": ["x"]}', "not json"]
    )
    def test_records_with_no_readable_type_cannot_be_judged(self, box, payload):
        self._meta(box, payload)
        done = _run(box)
        assert done.returncode == 2 and "could not verify" in done.stderr

    def test_a_typed_record_of_another_kind_is_simply_no_review(self, box):
        _agent(box, agent_type="Explore")
        done = _run(box)
        assert done.returncode == 2 and "no independent review" in done.stderr

    def test_a_prompt_block_with_null_text_does_not_cost_the_reviewer_its_tie(self, box):
        _agent(box, branch="main", prompt=[{"text": None}, {"text": f"Review {box.wt} now."}])
        assert _run(box).returncode == 0


class TestLoggedOnlyWhenItLetsTheCommandThrough:
    def test_a_later_create_that_refuses_logs_nothing(self, box):
        done = _run(box, f"{CREATE} {SIGIL}\n{CREATE}")
        assert done.returncode == 2
        assert _rows(box) == []


class TestDryRunValue:
    @pytest.mark.parametrize("value", ["false", "0", "FALSE", "f"])
    def test_a_false_value_is_a_real_create(self, box, value):
        assert _run(box, f"{CREATE} --dry-run={value}").returncode == 2

    @pytest.mark.parametrize("value", ["true", "1", "T"])
    def test_a_true_value_creates_nothing(self, box, value):
        assert _run(box, f"{CREATE} --dry-run={value}").returncode == 0


class TestShortBranchNames:
    def test_a_bare_word_branch_is_not_tied_by_a_prompt_using_the_word(self, box):
        _git(box.wt, "branch", "fix")
        _agent(box, branch="main", prompt="Review how to fix the voice repo.")
        assert _run(box, f"{CREATE} --head fix").returncode == 2

    def test_a_bare_word_branch_is_still_tied_by_the_branch_field(self, box):
        _agent(box, branch="fix")
        assert _run(box, f"{CREATE} --head fix").returncode == 0


class TestOddFiles:
    def test_a_fifo_cannot_hang_the_scan(self, box):
        _agent(box, name="agent-good")
        agents = box.transcript.with_suffix("") / "subagents"
        for name in ("agent-fifo.meta.json", "agent-fifo2.jsonl"):
            os.mkfifo(agents / name)
        (agents / "agent-fifo2.meta.json").write_text(
            json.dumps({"agentType": "genesis-architect"})
        )
        os.utime(agents / "agent-good.meta.json", (1_000, 1_000))
        assert _run(box).returncode == 0


def _could_not_verify(done):
    return done.returncode == 2 and "could not verify" in done.stderr


class TestOutOfScopeIsAPositiveAnswer:
    @pytest.mark.parametrize(
        "cmd",
        [
            f"git worktree add -b feat/z ../zz && cd ../zz && {CREATE}",
            f"git clone https://github.com/{PUBLIC} ../w && cd ../w && {CREATE}",
            f"mkdir -p sub && cd sub && {CREATE}",
        ],
    )
    def test_a_directory_an_earlier_step_has_yet_to_make_cannot_be_judged(self, box, cmd):
        assert _could_not_verify(_run(box, cmd))

    @pytest.mark.parametrize("step", ["git init -q", f"gh repo clone {PUBLIC} ."])
    def test_a_repository_an_earlier_step_makes_here_cannot_be_judged(self, box, step):
        empty = box.tmp / "empty"
        empty.mkdir()
        assert _could_not_verify(_run(box, f"{step} && {CREATE}", cwd=empty))

    def test_a_remote_an_earlier_step_adds_cannot_be_judged(self, box):
        bare = box.tmp / "bare"
        bare.mkdir()
        _git(bare, "init", "-q")
        cmd = f"git remote add origin https://github.com/{PUBLIC} && {CREATE}"
        assert _could_not_verify(_run(box, cmd, cwd=bare))

    def test_a_corrupt_config_cannot_be_judged(self, box):
        (box.main / ".git" / "config").write_text("[remote\n not a config")
        assert _could_not_verify(_run(box, cwd=box.main))

    def test_a_repository_with_no_remote_is_out_of_scope(self, box):
        bare = box.tmp / "bare"
        bare.mkdir()
        _git(bare, "init", "-q")
        assert _run(box, cwd=bare).returncode == 0

    def test_a_plain_directory_is_out_of_scope(self, box):
        plain = box.tmp / "plain"
        plain.mkdir()
        assert _run(box, cwd=plain).returncode == 0

    @pytest.mark.parametrize(
        "repo",
        [
            f"www.github.com/{PUBLIC}",
            f"https://www.github.com/{PUBLIC}",
            f"ssh.github.com/{PUBLIC}",
            f"ssh://git@ssh.github.com:443/{PUBLIC}.git",
        ],
    )
    def test_each_github_host_names_the_public_repo(self, box, repo):
        assert _run(box, f"{CREATE} --repo {repo}", cwd=box.tmp).returncode == 2

    @pytest.mark.parametrize(
        "repo", [f"github.com.example.org/{PUBLIC}", f"notgithub.com/{PUBLIC}"]
    )
    def test_a_look_alike_host_named_explicitly_is_out_of_scope(self, box, repo):
        assert _run(box, f"{CREATE} --repo {repo}").returncode == 0

    @pytest.mark.parametrize(
        ("url", "code"),
        [
            (f"git@ssh.github.com:{PUBLIC}.git", 2),
            (f"ssh://git@ssh.github.com:443/{PUBLIC}.git", 2),
            (f"git@github.com:{PUBLIC}.git", 2),
            (f"https://github.example.org/{PUBLIC}.git", 2),
            (f"git@gh-work:{PUBLIC}.git", 2),
            ("https://github.example.org/acme/elsewhere.git", 0),
        ],
    )
    def test_each_remote_spelling(self, box, url, code):
        _git(box.main, "remote", "set-url", "origin", url)
        assert _run(box).returncode == code

    def test_a_second_remote_can_name_it(self, box):
        _git(box.main, "remote", "set-url", "origin", "https://github.com/me/fork.git")
        _git(box.main, "remote", "add", "upstream", f"https://github.com/{PUBLIC}.git")
        assert _run(box).returncode == 2

    def test_gh_repo_in_the_environment_decides(self, box):
        assert _run(box, cwd=box.tmp, extra_env={"GH_REPO": PUBLIC}).returncode == 2
        assert _run(box, extra_env={"GH_REPO": "acme/elsewhere"}).returncode == 0


class TestSpellings:
    @pytest.mark.parametrize(
        "cmd",
        [
            "g''h pr create --title t --body b",
            "gh pr cr''eate --title t --body b",
            'sh -c "gh pr cr""eate --title t"',
        ],
    )
    def test_a_word_split_by_quotes_is_still_a_create(self, box, cmd):
        assert _run(box, cmd).returncode == 2

    def test_a_command_with_a_stray_apostrophe_is_still_judged(self, box):
        cmd = f"{CREATE} --head feat/x # don't"
        assert _run(box, cmd).returncode == 2
        _agent(box)
        assert _run(box, cmd).returncode == 0

    @pytest.mark.parametrize(
        "opts", [f"-dR{PUBLIC}", f"-dR {PUBLIC}", f"-wR{PUBLIC}", f"-dR={PUBLIC}", f"-zR{PUBLIC}"]
    )
    def test_a_repo_inside_a_short_cluster_is_read(self, box, opts):
        assert _run(box, f"{CREATE} {opts}", cwd=box.tmp).returncode == 2

    def test_a_cluster_naming_another_repo_is_out_of_scope(self, box):
        assert _run(box, f"{CREATE} -dRacme/elsewhere").returncode == 0

    def test_a_head_inside_a_cluster_is_read(self, box):
        _agent(box, branch="feat/other")
        assert _run(box, f"{CREATE} -dHfeat/other").returncode == 0
        assert _run(box, f"{CREATE} -dH feat/third").returncode == 2

    def test_a_value_glued_to_a_value_flag_is_not_a_cluster(self, box):
        # `-tR...` is a title, so this names no other repo.
        assert _run(box, "gh pr create -tRacme/elsewhere --body b").returncode == 2

    def test_a_flag_after_a_cluster_is_not_taken_as_its_value(self, box):
        _agent(box, branch="feat/other")
        assert _run(box, f"{CREATE} -dw --head feat/other").returncode == 0

    def test_the_same_create_twice_cannot_be_judged(self, box):
        other = box.tmp / "worktrees" / "second-work"
        _git(box.main, "worktree", "add", "-q", "-b", "feat/two", str(other))
        _agent(box)
        cmd = f"cd {box.wt} && {CREATE}; cd {other} && {CREATE}"
        assert _could_not_verify(_run(box, cmd))

    def test_a_title_mentioning_the_variable_does_not_set_it(self, box):
        _agent(box)
        assert _run(box, 'gh pr create --title "docs: GH_REPO=x is read" --body b').returncode == 0


class TestStepsBeforeTheCreate:
    @pytest.mark.parametrize(
        "step",
        [
            "gh pr checkout 5",
            "git branch -m feat/other",
            "git stash branch foo",
            "git bisect start",
            "git worktree add ../q",
            "git switch -c feat/q",
            "git checkout feat/q",
            "git remote add up x",
        ],
    )
    def test_a_step_that_may_move_the_branch_cannot_be_judged(self, box, step):
        _agent(box)
        assert _could_not_verify(_run(box, f"{step} && {CREATE}"))
        assert _run(box, f"{step} && {CREATE} --head feat/x").returncode == 0

    @pytest.mark.parametrize(
        "step",
        [
            "git add -A",
            "git commit -m x",
            "git push -u origin HEAD",
            "git status",
            "git pull",
            "git rev-parse HEAD",
            "gh pr list",
            "ruff check .",
            "cat > f <<'EOF'\nThe body says git is fine\nEOF\n",
        ],
    )
    def test_a_step_that_leaves_the_branch_alone_keeps_the_tie(self, box, step):
        _agent(box)
        joiner = "" if step.endswith("\n") else " && "
        assert _run(box, f"{step}{joiner}{CREATE}").returncode == 0


class TestRecordFormat:
    def _rewrite(self, box, first=None, final=None):
        path = box.transcript.with_suffix("") / "subagents" / "agent-a1.jsonl"
        lines = [json.loads(x) for x in path.read_text().splitlines()]
        if first:
            first(lines[0])
        if final:
            final(lines[-1]["message"])
        path.write_text("".join(json.dumps(x) + "\n" for x in lines))

    def test_a_record_that_is_not_json_says_could_not_verify(self, box):
        _agent(box)
        path = box.transcript.with_suffix("") / "subagents" / "agent-a1.jsonl"
        path.write_text("not json\n")
        assert _could_not_verify(_run(box))

    def test_renamed_branch_and_directory_fields_say_could_not_verify(self, box):
        _agent(box)

        def rename(line):
            line["branch"] = line.pop("gitBranch")
            line["dir"] = line.pop("cwd")

        self._rewrite(box, first=rename)
        assert _could_not_verify(_run(box))

    def test_a_renamed_stop_reason_says_could_not_verify(self, box):
        _agent(box)
        self._rewrite(box, final=lambda m: m.update(stopReason=m.pop("stop_reason")))
        assert _could_not_verify(_run(box))

    def test_one_good_record_settles_it_whatever_the_others_are(self, box):
        _agent(box, name="agent-good")
        _agent(box, name="agent-odd")
        path = box.transcript.with_suffix("") / "subagents" / "agent-odd.jsonl"
        path.write_text("not json\n")
        assert _run(box).returncode == 0

    def test_a_reviewer_still_running_is_no_review_not_drift(self, box):
        _agent(box, stop=None)
        done = _run(box)
        assert done.returncode == 2 and "no independent review" in done.stderr

    def test_a_reviewer_of_something_else_is_no_review_not_drift(self, box):
        _agent(box, branch="feat/other")
        done = _run(box)
        assert done.returncode == 2 and "no independent review" in done.stderr

    def test_a_long_run_is_still_read_from_its_end(self, box):
        _agent(box)
        path = box.transcript.with_suffix("") / "subagents" / "agent-a1.jsonl"
        first, final = path.read_text().splitlines()
        filler = json.dumps({"type": "user", "pad": "x" * (5 * 1024 * 1024)})
        path.write_text(f"{first}\n{filler}\n{final}\n")
        assert _run(box).returncode == 0

    @pytest.mark.parametrize(
        "agent_type",
        [
            "genesis-architect",
            "genesis-security-reviewer",
            "feature-dev:code-reviewer",
            "pr-review-toolkit:code-reviewer",
            "pr-review-toolkit:silent-failure-hunter",
            "pr-review-toolkit:pr-test-analyzer",
            "pr-review-toolkit:type-design-analyzer",
            "pr-review-toolkit:comment-analyzer",
        ],
    )
    def test_each_reviewer_type_counts(self, box, agent_type):
        _agent(box, agent_type=agent_type)
        assert _run(box).returncode == 0


class TestConfigThatDeclaresNothing:
    def _home(self, box, *, config):
        home = box.tmp / "home"
        (home / ".genesis" / "config").mkdir(parents=True)
        if config:
            (home / ".genesis" / "config" / "genesis.yaml").write_text("github: {publc_repo: x}\n")
        return {"HOME": str(home)}

    def test_it_tells_the_session_the_check_is_off(self, box):
        done = _run(box, public="", extra_env=self._home(box, config=True))
        assert done.returncode == 0
        note = json.loads(done.stdout)["hookSpecificOutput"]
        assert "OFF" in note["additionalContext"] and "permissionDecision" not in note

    def test_a_clone_with_no_config_stays_quiet(self, box):
        done = _run(box, public="", extra_env=self._home(box, config=False))
        assert done.returncode == 0 and done.stdout == ""


class TestRemotesAndBooleans:
    def test_a_remote_named_in_global_config_with_no_url_is_no_remote(self, box):
        cfg = box.tmp / "gitconfig"
        cfg.write_text('[remote "origin"]\n\tprune = true\n')
        bare = box.tmp / "bare"
        bare.mkdir()
        _git(bare, "init", "-q")
        env = {"GIT_CONFIG_GLOBAL": str(cfg)}
        assert _run(box, cwd=bare, extra_env=env).returncode == 0
        step = f"git remote add origin https://github.com/{PUBLIC} && {CREATE}"
        assert _could_not_verify(_run(box, step, cwd=bare, extra_env=env))

    def test_a_boolean_short_with_a_value_is_not_an_unknown_option(self, box):
        _agent(box)
        assert _run(box, f"{CREATE} -d=true").returncode == 0


class TestSecurityReview:
    @pytest.mark.parametrize("tail", ["?x=1", "#f", ".git?x=1"])
    def test_a_url_with_a_query_or_fragment_cannot_be_judged(self, box, tail):
        repo = f"https://github.com/{PUBLIC}{tail}"
        assert _could_not_verify(_run(box, f"{CREATE} -R '{repo}'", cwd=box.tmp))

    @pytest.mark.parametrize(
        "step",
        [
            f"git remote set-url origin git@github.com:{PUBLIC}.git",
            f"git remote add upstream https://github.com/{PUBLIC}.git",
            f"git config remote.origin.url git@github.com:{PUBLIC}.git",
            f"gh repo set-default {PUBLIC}",
        ],
    )
    def test_a_step_that_retargets_a_checkout_of_another_repo_cannot_be_judged(self, box, step):
        _git(box.main, "remote", "set-url", "origin", "https://github.com/me/fork.git")
        assert _could_not_verify(_run(box, f"{step} && {CREATE}"))

    def test_moving_the_branch_in_another_repo_stays_out_of_scope(self, box):
        _git(box.main, "remote", "set-url", "origin", "https://github.com/me/fork.git")
        assert _run(box, f"git switch -c feat/q && {CREATE}").returncode == 0

    def test_a_command_with_too_many_creates_cannot_be_judged(self, box):
        _agent(box)
        many = "; ".join(f"gh pr create -t t{i} -b b -R {PUBLIC}" for i in range(21))
        assert _could_not_verify(_run(box, many))

    def test_the_most_creates_allowed_are_still_judged(self, box):
        _agent(box)
        some = "; ".join(f"gh pr create -t t{i} -b b -R {PUBLIC}" for i in range(20))
        assert _run(box, some).returncode == 0

    def test_a_waiver_with_an_explicit_head_names_no_commit(self, box):
        assert _run(box, f"{CREATE} --head feat/other {SIGIL}").returncode == 0
        assert _rows(box)[0].get("head") in (None, "")

    @pytest.mark.parametrize(
        "cmd",
        [
            "gh pr c\\\nreate --title t --body b",
            "gh pr $(echo create) --title t --body b",
            'gh pr "$SUB" --title t --body b create',
            'eval "gh pr create --title t --body b"',
            "gh pr create --title t --body " + "x" * 50_000,
        ],
    )
    def test_each_form_left_to_the_push_guard_is_refused_by_it(self, box, cmd):
        env = {**os.environ, "_TEST_CANONICAL_PUBLIC_REPO": PUBLIC, "_TEST_COMPANION_REPOS": OWN}
        env.pop("GENESIS_CC_SESSION", None)
        payload = {
            "tool_name": "Bash",
            "tool_input": {"command": cmd},
            "cwd": str(box.wt),
            "session_id": "s1",
            "transcript_path": str(box.transcript),
        }
        gate = _run(box, cmd).returncode
        done = subprocess.run(
            [sys.executable, str(HOOK.with_name("git_push_guard.py"))],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
            cwd=box.tmp,
        )
        assert gate == 2 or done.returncode == 2, (gate, done.returncode, done.stdout[:200])


class TestThirdReview:
    @pytest.mark.parametrize(
        "cmd",
        [
            "pushd {pub} && {c}",
            "builtin cd {pub} && {c}",
            "command cd {pub} && {c}",
            "if cd {pub}; then {c}; fi",
            "for d in {pub}; do cd $d; {c}; done",
            "! cd {pub} ; {c}",
            "time cd {pub} ; {c}",
            "env -C {pub} {c}",
            "env --chdir={pub} {c}",
        ],
    )
    def test_a_directory_change_it_cannot_follow_cannot_be_judged(self, box, cmd):
        _git(box.main, "remote", "set-url", "origin", "https://github.com/acme/elsewhere.git")
        pub = box.tmp / "pub"
        pub.mkdir()
        _git(pub, "init", "-q")
        _git(pub, "remote", "add", "origin", f"https://github.com/{PUBLIC}.git")
        assert _could_not_verify(_run(box, cmd.format(pub=pub, c=CREATE)))

    def test_a_plain_cd_is_still_followed(self, box):
        _git(box.main, "remote", "set-url", "origin", "https://github.com/acme/elsewhere.git")
        plain = box.tmp / "plain"
        plain.mkdir()
        assert _run(box, f"cd {plain} && {CREATE}").returncode == 0

    @pytest.mark.parametrize(
        "cmd",
        [
            f"env 'GH_REPO={PUBLIC}' {CREATE}",
            f'export "GH_REPO={PUBLIC}"; {CREATE}',
            f"unset GH_REPO; {CREATE}",
            f"env -u GH_REPO {CREATE}",
        ],
    )
    def test_each_way_of_changing_the_variable_cannot_be_judged(self, box, cmd):
        assert _could_not_verify(_run(box, cmd, extra_env={"GH_REPO": "acme/elsewhere"}))

    @pytest.mark.parametrize(
        "step",
        [
            "git branch --show-current",
            "git branch",
            "git remote -v",
            "git remote",
            "git config user.name",
            "git config --get user.name",
        ],
    )
    def test_a_git_step_that_only_reads_changes_nothing(self, box, step):
        _agent(box)
        assert _run(box, f"{step} && {CREATE}").returncode == 0
        _git(box.main, "remote", "set-url", "origin", "https://github.com/acme/elsewhere.git")
        assert _run(box, f"{step} && {CREATE}").returncode == 0

    @pytest.mark.parametrize(
        "cmd",
        [
            f'{CREATE} -H "$B"',
            f"{CREATE} --future",
            f"GH_REPO=x/y {CREATE}",
            f"git branch -m feat/z && {CREATE}",
        ],
    )
    def test_a_structural_refusal_does_not_send_the_session_to_a_review(self, box, cmd):
        _agent(box)
        done = _run(box, cmd)
        assert _could_not_verify(done) and "/deep-review" not in done.stderr
        assert WAIVER in done.stderr and SIGIL not in done.stderr

    def test_a_no_review_refusal_names_the_write_tool(self, box):
        assert "Write tool" in _run(box).stderr

    def test_too_many_creates_offers_no_override_it_will_not_honour(self, box):
        # One per line: SIGIL starts a comment, so after "; " bash would run
        # only the first create.
        many = "\n".join(f"gh pr create -t t{i} -b b -R {PUBLIC} {SIGIL}" for i in range(21))
        done = _run(box, many)
        assert _could_not_verify(done) and "pr-review-waived" not in done.stderr

    def test_a_reviewer_in_a_subdirectory_of_the_worktree_ties_it(self, box):
        sub = box.wt / "src"
        sub.mkdir()
        _agent(box, branch="main", cwd=sub)
        assert _run(box).returncode == 0

    def test_a_directory_sharing_a_prefix_with_the_worktree_does_not(self, box):
        _agent(box, branch="main", cwd=f"{box.wt}-other")
        assert _run(box).returncode == 2

    def test_an_explicit_head_finds_the_worktree_holding_it(self, box):
        _agent(box, branch="main", cwd=box.wt)
        assert _run(box, f"{CREATE} -H feat/x", cwd=box.main).returncode == 0

    def test_an_explicit_head_held_by_the_main_checkout_ties_nothing(self, box):
        _agent(box, branch="elsewhere", cwd=box.main)
        assert _run(box, f"{CREATE} -H main", cwd=box.wt).returncode == 2

    @pytest.mark.parametrize("repo", ["{x/y,acme/widgets}", "acme/wid*", "~/x"])
    def test_a_selector_the_shell_will_rewrite_cannot_be_judged(self, box, repo):
        assert _could_not_verify(_run(box, f"{CREATE} -R {repo}"))

    def test_a_payload_with_no_directory_cannot_be_judged(self, box):
        env = {**os.environ, "_TEST_CANONICAL_PUBLIC_REPO": PUBLIC, "_TEST_COMPANION_REPOS": OWN}
        env.pop("GH_REPO", None)
        payload = {
            "tool_name": "Bash",
            "tool_input": {"command": CREATE},
            "transcript_path": str(box.transcript),
        }
        done = subprocess.run(
            [sys.executable, str(HOOK)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
            cwd=box.wt,
        )
        assert _could_not_verify(done)

    def test_null_branch_and_directory_fields_say_could_not_verify(self, box):
        _agent(box)
        path = box.transcript.with_suffix("") / "subagents" / "agent-a1.jsonl"
        lines = [json.loads(x) for x in path.read_text().splitlines()]
        lines[0]["gitBranch"] = lines[0]["cwd"] = None
        path.write_text("".join(json.dumps(x) + "\n" for x in lines))
        assert _could_not_verify(_run(box))


class TestDirectoryWithANamedRepo:
    def test_an_untracked_move_still_leaves_the_branch_unknown(self, box):
        _agent(box)
        assert _could_not_verify(_run(box, f"pushd {box.main} && {CREATE} -R {PUBLIC}"))

    def test_naming_the_head_as_well_settles_it(self, box):
        _agent(box)
        assert _run(box, f"pushd {box.main} && {CREATE} -R {PUBLIC} -H feat/x").returncode == 0


class TestRefusalsSayWhatWorks:
    def test_unreadable_records_send_the_session_to_a_review(self, box):
        _agent(box)
        path = box.transcript.with_suffix("") / "subagents" / "agent-a1.jsonl"
        path.write_text("not json\n")
        done = _run(box)
        assert _could_not_verify(done)
        assert "/deep-review" in done.stderr and "A review alone" not in done.stderr
        _agent(box, name="agent-good")
        assert _run(box).returncode == 0

    @pytest.mark.parametrize(
        "cmd",
        [
            'gh pr create --title "fix env scrub" --body "run git -C foo status"',
            'gh pr create --title "env loader honours --chdir" --body b',
        ],
    )
    def test_a_title_mentioning_env_and_a_flag_is_not_a_directory_change(self, box, cmd):
        _agent(box)
        assert _run(box, cmd).returncode == 0

    def test_no_directory_with_a_named_repo_still_cannot_be_judged(self, box):
        env = {**os.environ, "_TEST_CANONICAL_PUBLIC_REPO": PUBLIC, "_TEST_COMPANION_REPOS": OWN}
        env.pop("GH_REPO", None)
        payload = {
            "tool_name": "Bash",
            "tool_input": {"command": f"{CREATE} -R {PUBLIC}"},
            "transcript_path": str(box.transcript),
        }
        done = subprocess.run(
            [sys.executable, str(HOOK)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
            cwd=box.wt,
        )
        assert _could_not_verify(done)


class TestPromptTiesAreWholeWords:
    @pytest.mark.parametrize(
        "text",
        [
            "archive/feat/x",
            "../feat/x",
            "x.feat/x",
            "feat/x.py",
            "feat/x.bak",
            "feat/x+1",
        ],
    )
    def test_text_that_only_contains_the_branch_does_not_tie_it(self, box, text):
        _agent(box, branch="main", prompt=f"Review {text} please.")
        assert _run(box).returncode == 2

    @pytest.mark.parametrize(
        "text",
        [
            "feat/x",
            "`feat/x`",
            "'feat/x',",
            "feat/x.",
            "origin/feat/x",
            "refs/heads/feat/x",
            "main...feat/x",
            "origin/main..origin/feat/x",
            "feat/x~1",
        ],
    )
    def test_each_way_of_naming_the_branch_ties_it(self, box, text):
        _agent(box, branch="main", prompt=f"Review {text} now")
        assert _run(box).returncode == 0

    def test_a_longer_version_does_not_tie_the_shorter_branch(self, box):
        _git(box.main, "branch", "release/1.2")
        _agent(box, branch="main", prompt="Review release/1.2.1 please.")
        assert _run(box, f"{CREATE} --head release/1.2").returncode == 2

    @pytest.mark.parametrize(
        "text",
        [
            "/other/gate-work/a.py",
            "/other/gate-work",
            "~/other/gate-work",
            "gate-work.bak",
            "pre/gate-work",
            "../gate-work",
        ],
    )
    def test_another_directory_of_the_same_name_does_not_tie_the_worktree(self, box, text):
        _agent(box, branch="main", prompt=f"Review {text} please.")
        assert _run(box).returncode == 2

    def test_a_relative_path_ending_in_this_checkout_ties_it(self, box):
        _agent(box, branch="main", prompt="Review worktrees/gate-work/a.py please.")
        assert _run(box).returncode == 0

    @pytest.mark.parametrize("text", ["/review", "src/genesis/review.py", "/elsewhere/review"])
    def test_a_path_that_only_contains_a_plain_word_name_does_not_tie_it(self, box, text):
        wt = box.tmp / "worktrees" / "review"
        _git(box.main, "worktree", "add", "-q", "-b", "feat/y", str(wt))
        _agent(box, branch="main", prompt=f"Read {text} please.")
        assert _run(box, cwd=wt).returncode == 2


class TestAReusedWorktree:
    def test_a_review_of_the_branch_it_held_before_does_not_carry_over(self, box):
        _agent(box, branch="feat/old", cwd=box.wt)
        assert _run(box).returncode == 2

    def test_a_session_on_the_default_branch_still_ties_a_reviewer_run_there(self, box):
        _agent(box, branch="main", cwd=box.wt)
        assert _run(box).returncode == 0


class TestOneFlagTable:
    @pytest.mark.parametrize(
        "cmd",
        [
            "gh --title --repo=acme/elsewhere pr create --body b",
            "gh --body --repo=acme/elsewhere pr create --title t",
            "gh -t --repo=acme/elsewhere pr create --body b",
            "gh -tRacme/elsewhere pr create --body b",
            "gh -t -Racme/elsewhere pr create --body b",
            "gh pr --title --repo=acme/elsewhere create --body b",
            "gh pr -tRacme/elsewhere create --body b",
        ],
    )
    def test_a_value_taken_before_the_command_path_is_not_a_repo(self, box, cmd):
        assert _run(box, cmd).returncode == 2

    @pytest.mark.parametrize(
        "cmd",
        [
            "gh --head feat/x pr create --title t --body b",
            "gh -Hfeat/x pr create --title t --body b",
            "gh pr --head=feat/x create --title t --body b",
        ],
    )
    def test_a_head_named_before_the_command_path_is_read(self, box, cmd):
        _agent(box, branch="feat/x")
        assert _run(box, cmd).returncode == 0

    def test_dry_run_before_the_command_path_is_read(self, box):
        assert _run(box, "gh --dry-run pr create --title t --body b").returncode == 0

    @pytest.mark.parametrize(
        "cmd",
        [
            f"{CREATE} --brand-new --repo=acme/elsewhere",
            "gh --future -Racme/elsewhere pr create --title t --body b",
        ],
    )
    def test_an_unknown_option_cannot_be_trusted_about_the_repo_after_it(self, box, cmd):
        assert _could_not_verify(_run(box, cmd))

    @pytest.mark.parametrize(
        "cmd",
        [
            "gh pr create $ARGS --title t --body b",
            'gh pr create "${A[@]}" --title t --body b',
            "gh pr create $(cat args) --title t --body b",
            "gh $G pr create --title t --body b",
        ],
    )
    def test_a_word_a_create_takes_no_operand_for_cannot_be_judged(self, box, cmd):
        _agent(box)
        done = _run(box, cmd)
        assert done.returncode == 2

    def test_a_body_the_parser_split_into_loose_words_is_still_judged(self, box):
        _agent(box)
        cmd = "gh pr create --title t --body \"$(cat <<'EOF'\nA `quoted` word: it's fine\nEOF\n)\""
        assert _run(box, cmd).returncode == 0

    def test_a_create_with_only_known_options_is_judged(self, box):
        _agent(box)
        cmd = f"{CREATE} --base main --draft --label x --reviewer y --body-file f"
        assert _run(box, cmd).returncode == 0


class TestWhereGhWillSendIt:
    def _remote(self, box, name, repo, default=None):
        _git(box.main, "remote", "add", name, f"https://github.com/{repo}.git")
        if default:
            _git(box.main, "config", f"remote.{name}.gh-resolved", default)

    def test_a_stored_default_on_a_fork_is_out_of_scope(self, box):
        _git(box.main, "remote", "set-url", "origin", "https://github.com/me/fork.git")
        _git(box.main, "config", "remote.origin.gh-resolved", "base")
        self._remote(box, "upstream", PUBLIC)
        assert _run(box).returncode == 0

    def test_a_stored_default_naming_a_fork_from_the_public_remote_is_out_of_scope(self, box):
        _git(box.main, "config", "remote.origin.gh-resolved", "me/fork")
        assert _run(box).returncode == 0

    def test_a_stored_default_naming_the_public_repo_is_in_scope(self, box):
        _git(box.main, "remote", "set-url", "origin", "https://github.com/me/fork.git")
        _git(box.main, "config", "remote.origin.gh-resolved", PUBLIC)
        assert _run(box).returncode == 2

    def test_a_stored_base_on_the_public_remote_is_in_scope(self, box):
        _git(box.main, "config", "remote.origin.gh-resolved", "base")
        self._remote(box, "fork", "me/fork")
        assert _run(box).returncode == 2

    def test_no_stored_default_still_asks_whether_any_remote_names_it(self, box):
        _git(box.main, "remote", "set-url", "origin", "https://github.com/me/fork.git")
        self._remote(box, "upstream", PUBLIC)
        assert _run(box).returncode == 2

    def test_a_default_on_a_host_gh_may_skip_leaves_it_to_the_remotes(self, box):
        _git(box.main, "remote", "set-url", "origin", "https://ghe.example.org/me/fork.git")
        _git(box.main, "config", "remote.origin.gh-resolved", "base")
        self._remote(box, "upstream", PUBLIC)
        assert _run(box).returncode == 2

    def test_a_default_set_earlier_in_the_command_cannot_be_trusted(self, box):
        _git(box.main, "remote", "set-url", "origin", "https://github.com/me/fork.git")
        _git(box.main, "config", "remote.origin.gh-resolved", "base")
        assert _could_not_verify(_run(box, f"gh repo set-default {PUBLIC} && {CREATE}"))


class TestACdThatMayNotHaveRun:
    @pytest.mark.parametrize(
        "cmd",
        [
            "cat > f <<'EOF'\ncd {plain}\nEOF\n{c}",
            "false && cd {plain}; {c}",
            '[ -n "" ] && cd {plain}; {c}',
        ],
    )
    def test_it_cannot_put_a_create_out_of_scope(self, box, cmd):
        plain = box.tmp / "plain"
        plain.mkdir()
        assert _could_not_verify(_run(box, cmd.format(plain=plain, c=CREATE)))

    def test_a_cd_that_opens_the_command_still_can(self, box):
        plain = box.tmp / "plain"
        plain.mkdir()
        assert _run(box, f"cd {plain} && {CREATE}").returncode == 0

    def test_it_does_not_matter_when_the_repo_is_named(self, box):
        plain = box.tmp / "plain"
        plain.mkdir()
        assert _run(box, f"false && cd {plain}; {CREATE} --repo acme/elsewhere").returncode == 0


class TestSecondModelNotes:
    def test_a_waiver_tells_the_session_on_a_channel_it_can_read(self, box):
        done = _run(box, f"{CREATE} {SIGIL}")
        assert done.returncode == 0
        note = json.loads(done.stdout)["hookSpecificOutput"]["additionalContext"]
        assert "unreviewed" in note and "permissionDecision" not in done.stdout

    def test_the_superpowers_reviewer_counts(self, box):
        _agent(box, agent_type="superpowers:code-reviewer")
        assert _run(box).returncode == 0

    def test_a_refusal_for_an_unresolved_directory_names_the_write_tool(self, box):
        _agent(box)
        done = _run(box, 'cd "$W" && gh pr create --title t --body b')
        assert _could_not_verify(done) and "Write tool" in done.stderr


class TestFixReviewNotes:
    def test_a_push_url_does_not_decide_the_stored_default(self, box):
        _git(box.main, "remote", "set-url", "--push", "origin", "git@github.com:me/fork.git")
        _git(box.main, "config", "remote.origin.gh-resolved", "base")
        assert _run(box).returncode == 2

    def test_a_push_url_alone_does_not_put_it_in_scope(self, box):
        _git(box.main, "remote", "set-url", "origin", "https://github.com/me/fork.git")
        _git(box.main, "remote", "set-url", "--push", "origin", f"git@github.com:{PUBLIC}.git")
        assert _run(box).returncode == 0

    def test_an_empty_stored_default_is_none(self, box):
        _git(box.main, "config", "remote.origin.gh-resolved", "")
        assert _run(box).returncode == 2

    def test_a_loose_expansion_in_a_heredoc_body_is_text(self, box):
        _agent(box)
        cmd = (
            "gh pr create --title t --body \"$(cat <<'EOF'\n"
            '`auth` is "set" and it\'s $ok `here\nEOF\n)"'
        )
        assert _run(box, cmd).returncode == 0

    def test_the_reused_worktree_refusal_says_how_to_clear_it(self, box):
        _agent(box, branch="feat/old", cwd=box.wt)
        assert "another feature branch" in _run(box).stderr

    @pytest.mark.parametrize(
        "text", ["gate-work/a.py", "./gate-work/a.py", "**feat/x**", "feat/x@{u}"]
    )
    def test_these_namings_tie_it(self, box, text):
        _agent(box, branch="main", prompt=f"Review {text} now")
        assert _run(box).returncode == 0

    def test_origin_head_names_the_default_branch(self, box):
        _git(box.main, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        _git(box.main, "switch", "-q", "-c", "feat/m")
        _agent(box, branch="main", cwd=box.wt)
        assert _run(box).returncode == 0
        _agent(box, branch="feat/m", cwd=box.wt)
        assert _run(box).returncode == 2


class TestLastSurvivors:
    def test_a_bare_hyphenated_worktree_name_ties_it(self, box):
        _agent(box, branch="main", prompt="Review gate-work now.")
        assert _run(box).returncode == 0

    def test_an_expansion_shaped_word_is_text_only_where_a_heredoc_can_split_a_body(self):
        spec = importlib.util.spec_from_file_location("gate_under_test", HOOK)
        gate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gate)
        argv = ["gh", "pr", "create", "--title", "t", "`auth_env`"]
        assert gate._create_flags(argv).unknown is True
        assert gate._create_flags(argv, has_heredoc=True).unknown is False


class TestABlockDiscardsTheWholeCommand:
    def test_a_refused_compound_says_so(self, box):
        done = _run(box, f"echo hi > note.txt && {CREATE}")
        assert done.returncode == 2 and "ENTIRE command was discarded" in done.stderr

    def test_a_refused_create_alone_does_not(self, box):
        done = _run(box)
        assert done.returncode == 2 and "ENTIRE command was discarded" not in done.stderr


# --- The spec check (spec-is-the-contract, PR 4) ---------------------------------------

DEPART = "# departure-approved"
#: What the CONTRADICTS refusal names instead of the sigil. Only that refusal says it
#: this way: the could-not-verify refusal says "their spec-departure approval", so a
#: pin on this still tells the two apart, as the old sigil pin did.
DEPART_DECISION = "the owner's spec-departure approval"
SPECS = Path(os.environ.get("HOME", "~")).expanduser() / ".genesis" / "output" / "specs"
NAMED = "Review the diff against the spec ~/.genesis/output/specs/x-design.md and the plan."
#: A re-review that names the branch: only such a run replaces a CONTRADICTS (AM-23).
HERE = NAMED + " The branch is feat/x."
BOTH = NAMED.replace(".md", ".md and ~/.genesis/output/specs/x-design.approved.analysis.md", 1)
CONTRA = (
    'Contradicts: R-1 "the gate" — it reads a file instead; consequence: a new effect\n'
    "Spec check: CONTRADICTS x-design.md"
)


def _srun(box, cmd=CREATE, **kw):
    env = {"GENESIS_HOME": str(SPECS.parents[1]), **(kw.pop("extra_env", None) or {})}
    return _run(box, cmd, extra_env=env, **kw)


def _ended(box, name, at):
    path = box.transcript.with_suffix("") / "subagents" / f"{name}.jsonl"
    os.utime(path, (at, at))


def _body_file(box, text, name="body.md"):
    path = box.tmp / name
    path.write_text(text)
    return f'gh pr create --title "t" --body-file {path}'


class TestSpecCheck:
    def test_a_contradicts_verdict_refuses_and_names_the_marker(self, box):
        _agent(box, prompt=NAMED, text=CONTRA)
        done = _srun(box)
        assert done.returncode == 2 and DEPART_DECISION in done.stderr
        assert 'Contradicts: R-1 "the gate"' in done.stderr
        assert "worktree path in its prompt" in done.stderr

    @pytest.mark.parametrize(
        "runs",
        [
            [("a1", CONTRA), ("a2", "Spec check: NOT GIVEN")],
            [("a1", CONTRA), ("a2", "Spec check: CLEAN y-design.md")],
            [("a1", "DONE_WITH_CONCERNS")],
        ],
        ids=["then-not-given", "then-other-spec", "spec-named-no-verdict"],
    )
    def test_each_form_refuses(self, box, runs):
        for i, (name, text) in enumerate(runs):
            _agent(box, prompt=NAMED, text=text, name=f"agent-{name}")
            _ended(box, f"agent-{name}", 1_000_000 + i)
        assert _srun(box).returncode == 2

    def test_a_bold_verdict_is_read(self, box):
        # The prompt names no spec, so only the parsed verdict can refuse.
        _agent(box, prompt="Review the branch.", text="**Spec Check: CONTRADICTS x-design.md**")
        assert _srun(box).returncode == 2
        # Only a parsed bold CLEAN opens: unparsed, AM-28 would read it as malformed.
        _agent(box, prompt=HERE, text="**Spec Check: CLEAN x-design.md**", name="agent-a2")
        _ended(box, "agent-a1", 1_000_000)
        _ended(box, "agent-a2", 1_000_001)
        done = _srun(box, _body_file(box, "Spec: x-design.md\n"))
        assert done.returncode == 0, done.stderr

    def test_a_body_naming_a_spec_needs_its_verdict(self, box):
        _agent(box, text="All good.")  # names no spec, prints no verdict
        assert _srun(box, _body_file(box, "What.\n")).returncode == 0
        done = _srun(box, _body_file(box, "What.\nSpec: x-design.md\n"))
        assert done.returncode == 2 and "Spec: x-design.md" in done.stderr

    def test_backticks_around_the_name_are_stripped(self, box):
        _agent(box, prompt=NAMED, text="Spec check: CONTRADICTS `x-design.md`")
        assert _srun(box).returncode == 2
        # The name must match the body's plain one: only a stripped name clears it.
        _agent(box, prompt=HERE, text="Spec check: CLEAN `x-design.md`.", name="agent-a2")
        _ended(box, "agent-a1", 1_000_000)
        _ended(box, "agent-a2", 1_000_001)
        done = _srun(box, _body_file(box, "Spec: x-design.md\n"))
        assert done.returncode == 0, done.stderr

    def test_a_clean_verdict_with_differs_lines_opens(self, box):
        _agent(
            box, prompt=NAMED, text='Differs: R-2 "names" — renamed\nSpec check: CLEAN x-design.md'
        )
        done = _srun(box, _body_file(box, "Spec: x-design.md\n"))
        assert done.returncode == 0, done.stderr

    def test_every_contradicts_line_is_printed_uncut(self, box):
        long = "Contradicts: R-3 " + "y" * 3000
        text = "\n".join(
            [
                long,
                "- Contradicts: R-4 two",
                "**Contradicts: R-5 three**",
                "Spec check: CONTRADICTS x-design.md",
            ]
        )
        _agent(box, prompt=NAMED, text=text)
        done = _srun(box)
        assert done.returncode == 2
        for line in (long, "- Contradicts: R-4 two", "**Contradicts: R-5 three**"):
            assert line in done.stderr

    @pytest.mark.parametrize(
        "cmd",
        [
            'gh pr create --title "t" --body "$BODY"',
            'echo x > f.md && gh pr create --title "t" --body-file f.md',
        ],
        ids=["expanded-body", "written-earlier"],
    )
    def test_an_unreadable_body_refuses_only_with_a_spec_named_review(self, box, cmd):
        _agent(box, text="All good.", name="agent-plain")
        assert _srun(box, cmd).returncode == 0  # today's answer
        _agent(box, prompt=NAMED, text="Spec check: CLEAN x-design.md", name="agent-spec")
        done = _srun(box, cmd)
        assert done.returncode == 2 and "--body-file" in done.stderr

    def test_a_quoted_heredoc_body_is_read(self, box):
        _agent(box, text="All good.")
        cmd = "gh pr create --title t -F - <<'EOF'\nWhat.\nSpec: x-design.md\nEOF"
        done = _srun(box, cmd)
        assert done.returncode == 2 and "Spec: x-design.md" in done.stderr

    @pytest.mark.parametrize(
        "runs",
        [
            [("a1", CONTRA, NAMED), ("a2", "Spec check: CLEAN x-design.md", HERE)],
            [("a1", "DONE", NAMED), ("a2", "Spec check: CLEAN x-design.md", NAMED)],
            [
                ("a1", CONTRA, NAMED),
                ("a2", "Spec check: CLEAN ~/.genesis/output/specs/x-design.md", HERE),
            ],
            [("a1", "DONE", NAMED), ("a2", "Spec check: NOT GIVEN x-design.md", "Review.")],
            [("a1", "DONE", BOTH), ("a2", "Spec check: CLEAN x-design.md", BOTH)],
        ],
        ids=[
            "newer-clean",
            "unreadable-then-clean",
            "normalized-name",
            "not-given-names-it",
            "verdict-clears-its-prompt",
        ],
    )
    def test_each_form_opens(self, box, runs):
        for i, (name, text, prompt) in enumerate(runs):
            _agent(box, prompt=prompt, text=text, name=f"agent-{name}")
            _ended(box, f"agent-{name}", 1_000_000 + i)
        done = _srun(box)
        assert done.returncode == 0, done.stderr

    def test_a_verdict_from_another_reviewer_type_is_not_read(self, box):
        _agent(box, agent_type="feature-dev:code-reviewer", prompt=NAMED, text=CONTRA)
        assert _srun(box).returncode == 0

    def test_the_marker_opens_a_departure_once_and_logs_one_row(self, box):
        _agent(box, prompt=NAMED, text=CONTRA)
        done = _srun(box, f"{CREATE} {DEPART}")
        assert done.returncode == 0, done.stderr
        rows = _rows(box)
        assert [r["sigil"] for r in rows] == ["departure-approved"]
        assert rows[0]["outcome"] == "allowed"

    def test_the_marker_is_refused_in_a_dispatched_session(self, box):
        _agent(box, prompt=NAMED, text=CONTRA)
        assert _srun(box, f"{CREATE} {DEPART}", dispatched=True).returncode == 2

    def test_the_marker_is_refused_for_a_detached_builder(self, box):
        _agent(box, prompt=NAMED, text=CONTRA)
        done = _srun(box, f"{CREATE} {DEPART}", extra_env={"GENESIS_BUILDER_KEY": "b1"})
        assert done.returncode == 2 and "detached builder" in done.stderr

    def test_the_marker_is_allowed_in_an_owner_attended_conversation(self, box, monkeypatch):
        for var in ("GENESIS_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
            monkeypatch.delenv(var, raising=False)
        sid = "5f1c2e3a-0b4d-4c5e-9f60-7a8b9c0d1e2f"
        _agent(box, prompt=NAMED, text=CONTRA)
        done = _srun(
            box,
            f"{CREATE} {DEPART}",
            dispatched=True,
            extra_env={"GENESIS_SESSION_SUPERVISED": "1"},
            session_id=sid,
        )
        assert done.returncode == 0, done.stderr
        assert [(r["session"], r["session_id"]) for r in _rows(box)] == [("attended", sid)]

    def test_the_marker_without_a_departure_logs_nothing(self, box):
        _agent(box, prompt=NAMED, text="Spec check: CLEAN x-design.md")
        assert _srun(box, f"{CREATE} {DEPART}").returncode == 0
        assert _rows(box) == []

    def test_a_waived_review_still_owes_its_spec(self, box):
        done = _srun(box, f"{_body_file(box, 'Spec: x-design.md\n')} {SIGIL}")
        assert done.returncode == 2 and "Spec: x-design.md" in done.stderr

    def test_a_clean_from_a_run_not_naming_this_branch_leaves_a_contradicts(self, box):
        _agent(box, prompt=NAMED, text=CONTRA, name="agent-a1")
        _agent(box, prompt=NAMED, text="Spec check: CLEAN x-design.md", name="agent-a2")
        _ended(box, "agent-a1", 1_000_000)
        _ended(box, "agent-a2", 1_000_001)
        assert _srun(box).returncode == 2

    @pytest.mark.parametrize(
        "cmd",
        [
            'gh pr create --title "t" --fill',
            'gh pr create --title "t" --body "a`b`"',
            'gh pr create --title "t" --body-file /nonexistent/body.md',
        ],
        ids=["fill", "backtick-body", "missing-file"],
    )
    def test_each_unreadable_body_form(self, box, cmd):
        _agent(box, text="All good.", name="agent-plain")
        assert _srun(box, cmd).returncode == 0  # today's answer
        _agent(box, prompt=NAMED, text="Spec check: CLEAN x-design.md", name="agent-spec")
        done = _srun(box, cmd)
        assert done.returncode == 2 and "--body-file" in done.stderr

    BOGUS = 'gh pr create --title "t" --body "b" --bogus-flag x'

    def _bogus_with_spec(self, box):
        return _body_file(box, "Spec: x-design.md\n").replace(
            "--body-file", "--bogus-flag x --body-file"
        )

    def test_an_unjudgeable_create_is_not_held_by_an_unrelated_review(self, box):
        """AM-30: with no Spec: line, a CONTRADICTS elsewhere in the session does not hold it."""
        _agent(box, prompt=NAMED, text=CONTRA)
        assert _srun(box, f"{self.BOGUS} {SIGIL}").returncode == 0
        _agent(box, prompt=NAMED, text="DONE", name="agent-a2")
        assert _srun(box, f"{self.BOGUS} {SIGIL}").returncode == 0

    def test_an_unjudgeable_create_whose_spec_contradicts_needs_the_departure_yes(self, box):
        _agent(box, prompt=NAMED, text=CONTRA)
        cmd = self._bogus_with_spec(box)
        done = _srun(box, f"{cmd} {SIGIL}")
        assert done.returncode == 2 and DEPART_DECISION in done.stderr
        done = _srun(box, f"{cmd} {SIGIL} departure-approved")
        assert done.returncode == 0, done.stderr
        labels = sorted((r["sigil"], r["waived"]) for r in _rows(box))
        assert labels == [
            ("departure-approved", "spec-departure"),
            ("pr-review-waived", "pr-open-review"),
        ]

    @pytest.mark.parametrize(
        ("prompt", "says"),
        [
            (NAMED, "could not verify the spec check"),
            ("Review.", "no finished `genesis-architect`"),
        ],
        ids=["spec-named-run", "no-run-names-it"],
    )
    def test_an_unjudgeable_create_whose_spec_has_no_verdict_is_refused(self, box, prompt, says):
        _agent(box, prompt=prompt, text="DONE")
        done = _srun(box, f"{self._bogus_with_spec(box)} {SIGIL} departure-approved")
        assert done.returncode == 2 and "Spec: x-design.md" in done.stderr
        assert says in done.stderr

    def test_a_verdict_written_mid_message_is_unverifiable(self, box):
        """AM-31 (from AM-28): only the last line is a verdict, and a misplaced one refuses."""
        _agent(box, prompt="Review.", text="Spec check: CONTRADICTS x-design.md\nthen more text")
        done = _srun(box)
        assert done.returncode == 2 and "could not verify the spec check" in done.stderr

    def test_a_malformed_verdict_line_is_unverifiable(self, box):
        """AM-28: a review whose last line tries a verdict and fails is not silently dropped."""
        _agent(box, prompt="Review the branch.", text="Spec check: CONTRADICTS")
        done = _srun(box)
        assert done.returncode == 2 and "could not verify the spec check" in done.stderr
        _agent(box, prompt="Review the branch.", text="Spec check: NOT GIVEN", name="agent-a2")
        _ended(box, "agent-a1", 1_000_000)
        _ended(box, "agent-a2", 1_000_001)
        assert _srun(box).returncode == 0

    # #5229: one session building two specs. A body that names its spec owes that
    # spec's verdict only; another spec's contradiction is not this create's.
    NAMED_Y = NAMED.replace("x-design", "y-design")
    CONTRA_Y = CONTRA.replace("x-design", "y-design")

    def _two_specs(self, box):
        _agent(box, prompt=self.NAMED_Y, text=self.CONTRA_Y, name="agent-y")
        _agent(box, prompt=NAMED, text="Spec check: CLEAN x-design.md", name="agent-x")
        _ended(box, "agent-y", 1_000_000)
        _ended(box, "agent-x", 1_000_001)

    def test_another_specs_contradiction_does_not_hold_a_create_naming_its_own(self, box):
        self._two_specs(box)
        done = _srun(box, _body_file(box, "What.\n\nSpec: x-design.md\n"))
        assert done.returncode == 0, done.stderr

    def test_a_create_naming_the_contradicted_spec_is_still_held(self, box):
        self._two_specs(box)
        done = _srun(box, _body_file(box, "What.\n\nSpec: y-design.md\n"))
        assert done.returncode == 2 and DEPART_DECISION in done.stderr
        assert 'Contradicts: R-1 "the gate"' in done.stderr

    def test_a_create_naming_no_spec_is_held_by_any_contradiction(self, box):
        """Leaving the `Spec:` line out must not dodge a contradiction about this branch."""
        self._two_specs(box)
        done = _srun(box, _body_file(box, "What.\n"))
        assert done.returncode == 2 and DEPART_DECISION in done.stderr

    def test_an_unverified_name_holds_only_its_own_spec(self, box):
        """A review that named another spec's report and printed no verdict leaves that
        spec unverified, not this one; one that named this spec's report holds it."""
        folder = "~/.genesis/output/specs"
        _agent(
            box, prompt=f"Review against {folder}/y-design.analysis.md", text="DONE", name="agent-y"
        )
        _agent(box, prompt=NAMED, text="Spec check: CLEAN x-design.md", name="agent-x")
        _ended(box, "agent-y", 1_000_000)
        _ended(box, "agent-x", 1_000_001)
        assert _srun(box, _body_file(box, "Spec: x-design.md\n")).returncode == 0
        _agent(
            box,
            prompt=f"Review against {folder}/x-design.approved.analysis.md",
            text="DONE",
            name="agent-r",
        )
        _ended(box, "agent-r", 1_000_002)
        done = _srun(box, _body_file(box, "Spec: x-design.md\n"))
        assert done.returncode == 2 and "could not verify the spec check" in done.stderr
        assert "x-design.approved.analysis.md" in done.stderr, done.stderr
        assert "y-design" not in done.stderr, done.stderr

    def test_a_malformed_review_naming_this_branch_and_no_spec_names_the_remedy(self, box):
        """The malformed form of D2's hold: its first refusal ends with D2's sentence."""
        _agent(box, prompt=NAMED, text="Spec check: CLEAN x-design.md", name="agent-x")
        _agent(box, prompt="Review the branch feat/x.", text="Spec check: oops", name="agent-m")
        _ended(box, "agent-x", 1_000_000)
        _ended(box, "agent-m", 1_000_001)
        done = _srun(box, _body_file(box, "Spec: x-design.md\n"))
        assert done.returncode == 2 and "only a newer review whose prompt names" in done.stderr

    @pytest.mark.parametrize(
        "body", ["Spec: x-design.md, y-design.md\n", "Spec: x-design.md\nSpec: y-design.md\n"]
    )
    def test_a_body_naming_two_specs_owes_both(self, box, body):
        """A body that declares both X and Y owes Y's contradiction too."""
        self._two_specs(box)
        done = _srun(box, _body_file(box, body))
        assert done.returncode == 2 and 'Contradicts: R-1 "the gate"' in done.stderr

    @pytest.mark.parametrize(
        "body",
        [
            "Spec: x-design.md (analysis: x-design.approved.analysis.md)\n",
            "Spec: x-design.md; plan ~/.claude/plans/foo.md\n",
        ],
        ids=["report", "plan"],
    )
    def test_a_report_or_plan_on_the_spec_line_is_not_owed(self, box, body):
        """AM-1: a further `.md` word is owed only when it is a reviewed spec or a spec
        file, and not a report of a spec already named. The report sits in the spec
        folder, as an approved report does."""
        self._two_specs(box)
        home = box.tmp / "gh"
        (home / "output" / "specs").mkdir(parents=True)
        (home / "output" / "specs" / "x-design.approved.analysis.md").write_text("# r\n")
        done = _srun(box, _body_file(box, body), extra_env={"GENESIS_HOME": str(home)})
        assert done.returncode == 0, done.stderr

    def test_an_unreviewed_spec_file_on_the_spec_line_is_owed(self, box):
        """AM-1: a further word naming a file in the spec folder is owed even unreviewed."""
        self._two_specs(box)
        home = box.tmp / "gh"
        (home / "output" / "specs").mkdir(parents=True)
        (home / "output" / "specs" / "z-design.md").write_text("# z\n")
        cmd = _body_file(box, "Spec: x-design.md, z-design.md\n")
        assert _srun(box, cmd).returncode == 0
        done = _srun(box, cmd, extra_env={"GENESIS_HOME": str(home)})
        assert done.returncode == 2 and "Spec: z-design.md" in done.stderr

    def test_a_malformed_review_of_another_spec_does_not_hold_this_one(self, box):
        """A malformed verdict line from a run whose prompt names spec Y holds a create
        naming Y (or none), never one naming X. Y's malformed run is the newest: an older
        one is already cleared by any newer valid verdict, which would test nothing."""
        _agent(box, prompt=self.NAMED_Y, text="Spec check: CONTRADICTS", name="agent-y")
        _agent(box, prompt=NAMED, text="Spec check: CLEAN x-design.md", name="agent-x")
        _ended(box, "agent-x", 1_000_000)
        _ended(box, "agent-y", 1_000_001)
        assert _srun(box, _body_file(box, "Spec: x-design.md\n")).returncode == 0
        for body in ("Spec: y-design.md\n", "What.\n"):
            done = _srun(box, _body_file(box, body))
            assert done.returncode == 2 and "could not verify the spec check" in done.stderr

    def test_a_malformed_review_naming_no_spec_holds_every_create(self, box):
        _agent(box, prompt="Review the branch.", text="Spec check: CONTRADICTS", name="agent-m")
        _agent(box, prompt=NAMED, text="Spec check: CLEAN x-design.md", name="agent-x")
        _ended(box, "agent-x", 1_000_000)
        _ended(box, "agent-m", 1_000_001)
        done = _srun(box, _body_file(box, "Spec: x-design.md\n"))
        assert done.returncode == 2 and "could not verify the spec check" in done.stderr

    @pytest.mark.parametrize(
        "body", ["Spec: x-design.md, y-design.md\n", "Spec: x-design.md\nSpec: y-design.md\n"]
    )
    def test_an_unverified_spec_named_second_still_holds(self, box, body):
        """AM-3, PR #5248 round 1: a name a newer run left unverified is a reviewed name,
        so naming it after a CLEAN spec owes it as naming it first does (no file needed)."""
        folder = "~/.genesis/output/specs"
        _agent(box, prompt=f"Review against {folder}/y-design.md", text="DONE", name="agent-y")
        _agent(box, prompt=NAMED, text="Spec check: CLEAN x-design.md", name="agent-x")
        _ended(box, "agent-x", 1_000_000)
        _ended(box, "agent-y", 1_000_001)
        done = _srun(box, _body_file(box, body))
        assert done.returncode == 2 and "could not verify the spec check" in done.stderr
        assert "y-design.md" in done.stderr, done.stderr

    def test_a_reviewed_sibling_spec_shaped_like_a_report_is_owed(self, box):
        """AM-3: a reviewed spec named `<X stem>.v2.md` on the Spec line is owed, not read
        as X's report."""
        v2 = NAMED.replace("x-design.md", "x-design.v2.md")
        contra = CONTRA.replace("x-design.md", "x-design.v2.md")
        _agent(box, prompt=v2, text=contra, name="agent-v")
        _agent(box, prompt=NAMED, text="Spec check: CLEAN x-design.md", name="agent-x")
        _ended(box, "agent-v", 1_000_000)
        _ended(box, "agent-x", 1_000_001)
        done = _srun(box, _body_file(box, "Spec: x-design.md, x-design.v2.md\n"))
        assert done.returncode == 2 and 'Contradicts: R-1 "the gate"' in done.stderr

    def test_a_contradiction_recorded_under_a_report_name_holds_its_spec(self, box):
        """AM-3: a CONTRADICTS naming X's report is X's family, as its could-not-verify is."""
        contra = CONTRA.replace("CONTRADICTS x-design.md", "CONTRADICTS x-design.analysis.md")
        _agent(box, prompt=BOTH, text=contra, name="agent-r")
        _agent(box, prompt=NAMED, text="Spec check: CLEAN x-design.md", name="agent-x")
        _ended(box, "agent-r", 1_000_000)
        _ended(box, "agent-x", 1_000_001)
        done = _srun(box, _body_file(box, "Spec: x-design.md\n"))
        assert done.returncode == 2 and 'Contradicts: R-1 "the gate"' in done.stderr

    def test_a_body_naming_no_spec_owes_what_a_branch_naming_review_left(self, box):
        """AM-2: an unverified name from a review naming this branch holds a no-spec
        create too, though a newer review not naming the branch printed a verdict."""
        _agent(box, prompt=HERE, text="DONE", name="agent-h")
        _agent(box, prompt=NAMED, text="Spec check: CLEAN x-design.md", name="agent-x")
        _ended(box, "agent-h", 1_000_000)
        _ended(box, "agent-x", 1_000_001)
        done = _srun(box, _body_file(box, "What.\n"))
        assert done.returncode == 2 and "only a newer review whose prompt names" in done.stderr

    def test_an_unreadable_body_owes_what_a_branch_naming_review_left(self, box):
        """AM-2: a malformed line from a review naming this branch holds a create whose
        body cannot be read, though a newer non-naming review printed a valid verdict and
        no run named a spec (so the unreadable-body refusal would not fire)."""
        _agent(box, prompt="Review the branch feat/x.", text="Spec check: oops", name="agent-m")
        _agent(box, prompt="Review the diff.", text="Spec check: NOT GIVEN", name="agent-n")
        _ended(box, "agent-m", 1_000_000)
        _ended(box, "agent-n", 1_000_001)
        done = _srun(box, 'gh pr create --title "t" --body "$BODY"')
        assert done.returncode == 2 and "only a newer review whose prompt names" in done.stderr

    def test_naming_another_spec_does_not_set_aside_a_contradiction_about_this_branch(self, box):
        """A CONTRADICTS from a review that named this branch holds the create even when
        the body names a different, CLEAN spec (a copied or mistaken Spec: line)."""
        _agent(box, prompt=HERE, text=CONTRA, name="agent-x")
        _agent(box, prompt=self.NAMED_Y, text="Spec check: CLEAN y-design.md", name="agent-y")
        _ended(box, "agent-x", 1_000_000)
        _ended(box, "agent-y", 1_000_001)
        done = _srun(box, _body_file(box, "Spec: y-design.md\n"))
        assert done.returncode == 2 and DEPART_DECISION in done.stderr
        assert 'Contradicts: R-1 "the gate"' in done.stderr

    def test_a_later_review_not_naming_the_branch_does_not_drop_its_contradiction(self, box):
        _agent(box, prompt=HERE, text=CONTRA, name="agent-x1")
        _agent(box, prompt=NAMED, text=CONTRA, name="agent-x2")
        _agent(box, prompt=self.NAMED_Y, text="Spec check: CLEAN y-design.md", name="agent-y")
        for i, name in enumerate(("agent-x1", "agent-x2", "agent-y")):
            _ended(box, name, 1_000_000 + i)
        done = _srun(box, _body_file(box, "Spec: y-design.md\n"))
        assert done.returncode == 2 and DEPART_DECISION in done.stderr

    def test_a_malformed_review_naming_this_branch_holds_any_named_spec(self, box):
        _agent(box, prompt=HERE, text="Spec check: CONTRADICTS", name="agent-x")
        _agent(box, prompt=self.NAMED_Y, text="Spec check: CLEAN y-design.md", name="agent-y")
        _ended(box, "agent-x", 1_000_000)
        _ended(box, "agent-y", 1_000_001)
        done = _srun(box, _body_file(box, "Spec: y-design.md\n"))
        assert done.returncode == 2 and "could not verify the spec check" in done.stderr
        assert "only a newer review whose prompt names this branch" in done.stderr

    def test_only_a_review_naming_this_branch_clears_what_one_left(self, box):
        """Inside the set of reviews naming this branch, a newer review that does not
        name it clears nothing (a stated over-hold, owner 2026-12-01); one naming it does."""
        _agent(box, prompt=HERE, text="DONE", name="agent-x1")
        _ended(box, "agent-x1", 1_000_000)
        # The first refusal already names the remedy that clears it (spec D5).
        done = _srun(box, _body_file(box, "Spec: x-design.md\n"))
        assert done.returncode == 2 and "only a newer review whose prompt names" in done.stderr
        _agent(box, prompt=NAMED, text="Spec check: CLEAN x-design.md", name="agent-x2")
        _ended(box, "agent-x2", 1_000_001)
        done = _srun(box, _body_file(box, "Spec: x-design.md\n"))
        assert done.returncode == 2 and "only a newer review whose prompt names" in done.stderr
        _agent(box, prompt=HERE, text="Spec check: CLEAN x-design.md", name="agent-x3")
        _ended(box, "agent-x3", 1_000_002)
        assert _srun(box, _body_file(box, "Spec: x-design.md\n")).returncode == 0

    def test_a_review_naming_a_branch_the_here_test_skips_is_a_stated_residual(self, box):
        """Residual (spec D7): a branch name with no `/` or `-` (`wip`) does not count as
        naming the branch, so its CONTRADICTS is set aside for a body naming another
        CLEAN spec. Pinned so a change to the `here` test shows up here."""
        wt = box.tmp / "worktrees" / "wip"
        _git(box.main, "worktree", "add", "-q", "-b", "wip", str(wt))
        _agent(
            box,
            prompt=NAMED + " The branch is wip.",
            text=CONTRA,
            branch="wip",
            cwd=wt,
            name="agent-x",
        )
        _agent(
            box,
            prompt=self.NAMED_Y,
            text="Spec check: CLEAN y-design.md",
            branch="wip",
            cwd=wt,
            name="agent-y",
        )
        _ended(box, "agent-x", 1_000_000)
        _ended(box, "agent-y", 1_000_001)
        done = _srun(box, _body_file(box, "Spec: y-design.md\n"), cwd=wt)
        assert done.returncode == 0, done.stderr

    def test_a_contradiction_tied_only_by_the_session_branch_is_a_stated_residual(self, box):
        """Residual (spec D7): a CONTRADICTS from a run that did not name this branch is
        set aside when the body names another spec whose verdict is CLEAN. Here Y's run is
        tied only through its directory (the session on the base branch, cwd in the
        worktree), D7's second tie path; the session-branch tie is pinned above."""
        _agent(
            box, prompt=self.NAMED_Y, text=self.CONTRA_Y, branch="main", cwd=box.wt, name="agent-y"
        )
        _agent(box, prompt=NAMED, text="Spec check: CLEAN x-design.md", name="agent-x")
        _ended(box, "agent-y", 1_000_000)
        _ended(box, "agent-x", 1_000_001)
        assert _srun(box, _body_file(box, "What.\n")).returncode == 2  # the run is tied
        done = _srun(box, _body_file(box, "Spec: x-design.md\n"))
        assert done.returncode == 0, done.stderr

    @pytest.mark.parametrize(
        "line",
        [
            "**Spec:** x-design.md",
            "**Spec**: x-design.md",
            "- Spec: x-design.md",
            "spec: x-design.md",
            "* Spec: x-design.md",
            "> Spec: x-design.md",
        ],
    )
    def test_common_spec_label_forms_are_read(self, box, line):
        """AM-29."""
        _agent(box, text="All good.")
        done = _srun(box, _body_file(box, f"What.\n{line}\n"))
        assert done.returncode == 2 and "Spec: x-design.md" in done.stderr

    def test_a_spec_path_with_a_line_number_in_a_prompt_is_named(self, box):
        """W3: the linear prompt scan still finds `<folder>/x-design.md:12`."""
        _agent(box, prompt="See ~/.genesis/output/specs/x-design.md:12 for the rule.", text="DONE")
        assert _srun(box).returncode == 2

    def test_a_slice_spec_line_is_not_a_spec(self, box):
        _agent(box, text="All good.")
        assert _srun(box, _body_file(box, "Spec: skill-split T-2\n")).returncode == 0

    def test_a_bare_spec_line_counts_only_when_that_spec_exists(self, box):
        _agent(box, text="All good.")
        home = box.tmp / "gh"
        env = {"GENESIS_HOME": str(home)}
        cmd = _body_file(box, "Spec: x-design\n")
        assert _srun(box, cmd, extra_env=env).returncode == 0
        (home / "output" / "specs").mkdir(parents=True)
        (home / "output" / "specs" / "x-design.md").write_text("# x\n")
        done = _srun(box, cmd, extra_env=env)
        assert done.returncode == 2 and "Spec: x-design.md" in done.stderr

    @pytest.mark.parametrize(
        ("before", "opens"),
        [
            ("git push -u origin HEAD && ", True),
            ("git -C . push -u origin HEAD && ", False),
            ("git commit -q -m x && ", False),
            ("git push --receive-pack=x ../r.git HEAD && ", False),
            ("git push --exec=x ../r.git HEAD && ", False),
            ("git push --set-upstream origin HEAD && ", True),
            ("git push -u -- origin HEAD && ", False),
            ("git push --force-with-lease -u origin HEAD && ", False),
            ("git push ../r.git {--exec=x,HEAD} && ", False),
            ("git push -u origin $X && ", False),
            ('git push -u origin "$(echo --exec=x)" && ', False),
            ("git push ext::sh HEAD && ", False),
        ],
        ids=[
            "first-push-shape",
            "push-with-option-first",
            "other-git-step",
            "receive-pack",
            "exec",
            "set-upstream",
            "double-dash",
            "unlisted-flag",
            "brace-expansion",
            "variable",
            "substitution",
            "ext-transport",
        ],
    )
    def test_a_plain_push_before_the_create_leaves_the_body_readable(self, box, before, opens):
        """#5215: the push guard's own first push, joined to the create, leaves the body
        readable (pr_body_reader._trusted_push); any other earlier git step does not."""
        _agent(box, prompt=NAMED, text="Spec check: CLEAN x-design.md")
        done = _srun(box, before + _body_file(box, "Spec: x-design.md\n"))
        if opens:
            assert done.returncode == 0, done.stderr
            # The body really is read after the push: a spec with no verdict refuses.
            done = _srun(box, before + _body_file(box, "Spec: y-design.md\n", name="b2.md"))
            assert done.returncode == 2 and "Spec: y-design.md" in done.stderr
        else:
            assert done.returncode == 2 and "could not read the PR body" in done.stderr

    def test_a_verdict_name_without_md_counts_only_when_that_spec_exists(self, box):
        """AM-35: reviewers drop the `.md` (2 of 4 measured runs)."""
        home = box.tmp / "gh"
        env = {"GENESIS_HOME": str(home)}
        for text in ("Spec check: CLEAN x-design", "Spec check: CONTRADICTS `x-design`"):
            _agent(box, prompt="Review.", text=text)
            done = _srun(box, extra_env=env)
            assert done.returncode == 2 and "could not verify the spec check" in done.stderr
        (home / "output" / "specs").mkdir(parents=True)
        (home / "output" / "specs" / "x-design.md").write_text("# x\n")
        done = _srun(box, extra_env=env)
        assert done.returncode == 2 and DEPART_DECISION in done.stderr
        assert _srun(box, f"{CREATE} {DEPART}", extra_env=env).returncode == 0
        _agent(box, prompt=HERE, text="Spec check: CLEAN x-design", name="agent-a2")
        _ended(box, "agent-a1", 1_000_000)
        _ended(box, "agent-a2", 1_000_001)
        done = _srun(box, _body_file(box, "Spec: x-design.md\n"), extra_env=env)
        assert done.returncode == 0, done.stderr

    @pytest.mark.parametrize(
        "spelling",
        [
            "@~/.genesis/output/specs/x-design.md",
            "**~/.genesis/output/specs/x-design.md**",
            "~/.genesis/output/specs/x-design.md#s6",
        ],
    )
    def test_a_spec_path_inside_a_marked_up_word_is_named(self, box, spelling):
        """SF-1: the scan finds the folder anywhere in a word."""
        _agent(box, prompt=f"Review against {spelling} please.", text="DONE")
        assert _srun(box).returncode == 2

    def test_the_first_spec_naming_line_counts_not_the_first_spec_line(self, box):
        """SF-2: an earlier `Spec: none` does not hide the real line."""
        _agent(box, text="All good.")
        done = _srun(box, _body_file(box, "Spec: none\nSpec: x-design.md\n"))
        assert done.returncode == 2 and "Spec: x-design.md" in done.stderr

    def test_an_unjudgeable_create_takes_the_newest_verdict(self, box):
        """SF-3: in the fallback a newer CLEAN replaces an older CONTRADICTS (AM-30)."""
        _agent(box, prompt=NAMED, text=CONTRA, name="agent-a1")
        _agent(box, prompt=NAMED, text="Spec check: CLEAN x-design.md", name="agent-a2")
        _ended(box, "agent-a1", 1_000_000)
        _ended(box, "agent-a2", 1_000_001)
        done = _srun(box, f"{self._bogus_with_spec(box)} {SIGIL}")
        assert done.returncode == 0, done.stderr

    def test_an_unjudgeable_create_whose_spec_is_clean_gives_todays_answer(self, box):
        """L-6: a CLEAN for the body's spec leaves the review waiver as the way through."""
        _agent(box, prompt=NAMED, text="Spec check: CLEAN x-design.md")
        assert _srun(box, f"{self._bogus_with_spec(box)} {SIGIL}").returncode == 0

    def test_an_unjudgeable_create_with_an_unreadable_body(self, box):
        """AM-33: refused when a spec-named run exists, today's answer otherwise."""
        cmd = f'gh pr create --title "t" --body "$BODY" --bogus-flag x {SIGIL}'
        _agent(box, text="All good.", name="agent-plain")
        assert _srun(box, cmd).returncode == 0
        _agent(box, prompt=NAMED, text="Spec check: CLEAN x-design.md", name="agent-spec")
        done = _srun(box, cmd)
        assert done.returncode == 2 and "could not read the PR body" in done.stderr

    def test_an_unjudgeable_create_does_not_take_a_clean_a_newer_run_left_unverified(self, box):
        """AM-34: a newer run naming the spec with no valid verdict holds an older CLEAN."""
        _agent(box, prompt=NAMED, text="Spec check: CLEAN x-design.md", name="agent-a1")
        _agent(box, prompt=NAMED, text="Spec check: CONTRADICTS", name="agent-a2")
        _ended(box, "agent-a1", 1_000_000)
        _ended(box, "agent-a2", 1_000_001)
        cmd = f"{self._bogus_with_spec(box)} {SIGIL}"
        done = _srun(box, cmd)
        assert done.returncode == 2 and "could not verify the spec check" in done.stderr
        _agent(box, prompt=NAMED, text="Spec check: CLEAN x-design.md", name="agent-a3")
        _ended(box, "agent-a3", 1_000_002)
        assert _srun(box, cmd).returncode == 0

    def test_an_unjudgeable_create_is_not_held_by_an_unrelated_malformed_line(self, box):
        """AM-34: the fallback reads every run, so a malformed line naming no spec does not hold."""
        _agent(box, prompt=NAMED, text="Spec check: CLEAN x-design.md", name="agent-a1")
        _agent(box, prompt="Review the branch.", text="Spec check: CONTRADICTS", name="agent-a2")
        _ended(box, "agent-a1", 1_000_000)
        _ended(box, "agent-a2", 1_000_001)
        done = _srun(box, f"{self._bogus_with_spec(box)} {SIGIL}")
        assert done.returncode == 0, done.stderr

    @pytest.mark.parametrize(
        "flags",
        ["-db 'Spec: x-design.md'", "'-dbSpec: x-design.md'", "-dF {path}", "-dF{path}"],
        ids=["cluster", "cluster-glued", "cluster-file", "cluster-file-glued"],
    )
    def test_a_body_inside_a_short_option_cluster_is_read(self, box, flags):
        """Round 1: gh reads `-db x` as `-d -b x`, so the body's Spec: line is read there too."""
        _agent(box, text="All good.")
        path = box.tmp / "body.md"
        path.write_text("Spec: x-design.md\n")
        flags = flags.format(path=path)
        done = _srun(box, f'gh pr create --title "t" {flags}')
        assert done.returncode == 2 and "Spec: x-design.md" in done.stderr


def test_a_read_past_the_budget_needs_the_departure_yes(box):
    """AM-25 and AM-27: a spent budget refuses with the spec check, the review waiver does not
    clear it, and the departure yes is logged as spec-unverified."""
    runner = (
        "import sys; sys.path.insert(0, sys.argv[1]); import pr_open_review_gate as g; "
        "g._BUDGET_S = -1.0; from hook_input import run_guard; run_guard(g.main, 'pr_open_review_gate')"
    )

    def run(cmd):
        env = {
            **os.environ,
            "_TEST_CANONICAL_PUBLIC_REPO": PUBLIC,
            "_TEST_COMPANION_REPOS": OWN,
            "GENESIS_MERGE_OVERRIDE_DIR": str(box.overrides),
        }
        env.pop("GENESIS_CC_SESSION", None)
        payload = {
            "tool_name": "Bash",
            "tool_input": {"command": cmd},
            "cwd": str(box.wt),
            "session_id": "s1",
            "transcript_path": str(box.transcript),
        }
        return subprocess.run(
            [sys.executable, "-c", runner, str(HOOK.parent)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
            cwd=box.tmp,
        )

    done = run(f"{CREATE} {SIGIL}")
    assert done.returncode == 2 and "could not verify the spec check" in done.stderr
    done = run(f"{CREATE} {SIGIL} departure-approved")
    assert done.returncode == 0, done.stderr
    labels = sorted((r["sigil"], r["waived"]) for r in _rows(box))
    assert labels == [
        ("departure-approved", "spec-unverified"),
        ("pr-review-waived", "pr-open-review"),
    ]


def test_a_read_that_blocks_past_the_budget_is_stopped(box):
    """SF-5 (W3): the alarm ends a blocked read as AM-25, not as a hung hook."""
    _agent(box)
    runner = (
        "import sys, time; sys.path.insert(0, sys.argv[1]); import pr_open_review_gate as g; "
        "real = g._first_line\n"
        "def slow(path):\n    time.sleep(30)\n    return real(path)\n"
        "g._first_line = slow; g._BUDGET_S = 0.5\n"
        "from hook_input import run_guard; run_guard(g.main, 'pr_open_review_gate')"
    )
    env = {
        **os.environ,
        "_TEST_CANONICAL_PUBLIC_REPO": PUBLIC,
        "_TEST_COMPANION_REPOS": OWN,
        "GENESIS_MERGE_OVERRIDE_DIR": str(box.overrides),
    }
    env.pop("GENESIS_CC_SESSION", None)
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": f"{CREATE} {SIGIL}"},
        "cwd": str(box.wt),
        "session_id": "s1",
        "transcript_path": str(box.transcript),
    }
    started = time.monotonic()
    done = subprocess.run(
        [sys.executable, "-c", runner, str(HOOK.parent)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        cwd=box.tmp,
    )
    assert time.monotonic() - started < 15, "the alarm did not stop the blocked read"
    assert done.returncode == 2 and "could not verify the spec check" in done.stderr


# --- #5215: the push guard's required first-push shape keeps the body readable ---

PUSHED = 'git push -u origin HEAD && gh pr create --title "t" --body-file body.md'


def test_a_first_push_create_with_the_matching_spec_line_opens(box):
    """The push guard requires a first push to open its PR in the same command; the
    plain push before the create must not make its body file unreadable."""
    _agent(box, prompt=NAMED, text="Spec check: CLEAN x-design.md")
    (box.wt / "body.md").write_text("What.\n\nSpec: x-design.md\n")
    done = _srun(box, PUSHED)
    assert done.returncode == 0, done.stderr


def test_a_first_push_create_naming_another_spec_is_refused(box):
    _agent(box, prompt=NAMED, text="Spec check: CLEAN x-design.md")
    (box.wt / "body.md").write_text("What.\n\nSpec: y-design.md\n")
    done = _srun(box, PUSHED)
    assert done.returncode == 2, done.stderr
    assert "could not read the PR body" not in done.stderr, done.stderr


def test_a_push_to_another_remote_leaves_the_body_unread(box):
    _agent(box, prompt=NAMED, text="Spec check: CLEAN x-design.md")
    (box.wt / "body.md").write_text("What.\n\nSpec: x-design.md\n")
    done = _srun(box, PUSHED.replace("origin HEAD", "upstream HEAD"))
    assert done.returncode == 2 and "could not read the PR body" in done.stderr, done.stderr


# --- #5240: a review whose prompt names another branch or worktree does not tie ---

#: The remedy a refusal prints when this create has a checkout (D6).
FIRST = "as the first worktree path in the reviewer's prompt"
CLEAN_X = "Spec check: CLEAN x-design.md"


def _add_wt(box, name, branch=None, *, under_main=False, detached=False):
    """Another linked worktree, under ``<main>/.claude/worktrees`` when asked."""
    root = box.main / ".claude" / "worktrees" if under_main else box.tmp / "worktrees"
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    if detached:
        _git(box.main, "worktree", "add", "-q", "--detach", str(path))
    else:
        _git(box.main, "worktree", "add", "-q", "-b", branch, str(path))
    return path


def _ref(box, ref):
    _git(box.main, "update-ref", ref, "HEAD")


def _clear_agents(box):
    shutil.rmtree(box.transcript.with_suffix("") / "subagents", ignore_errors=True)


def _note(done):
    """The note the hook printed for the session on an allowed create, or ''."""
    if not done.stdout.strip():
        return ""
    return json.loads(done.stdout)["hookSpecificOutput"]["additionalContext"]


class TestAnotherWorktreeOrBranchUnties:
    def test_a_review_naming_another_worktree_does_not_count(self, box):
        other = _add_wt(box, "other-work", "feat/z")
        _agent(box, prompt=f"Review {other} please.")
        done = _run(box)
        assert done.returncode == 2
        assert f"`{box.wt}` {FIRST}" in done.stderr, done.stderr
        _agent(box, prompt=f"Review {box.wt} please.", name="agent-a2")
        assert _run(box).returncode == 0  # the review the refusal asked for clears it

    @pytest.mark.parametrize("spelling", ["feat/z", "origin/feat/z", "refs/heads/feat/z"])
    def test_a_review_naming_only_another_branch_does_not_count(self, box, spelling):
        _git(box.main, "branch", "feat/z")
        _ref(box, "refs/remotes/origin/feat/z")
        _agent(box, prompt=f"Review {spelling} please.")
        assert _run(box).returncode == 2

    def test_the_first_worktree_path_decides_in_either_order(self, box):
        other = _add_wt(box, "other-work", "feat/z")
        for seed in ("0", "1"):
            for first, second, code in ((box.wt, other, 0), (other, box.wt, 2)):
                _clear_agents(box)
                _agent(box, branch="main", prompt=f"Review {first}/a.py, then {second}/b.py.")
                done = _run(box, extra_env={"PYTHONHASHSEED": seed})
                assert done.returncode == code, (first, seed, done.stderr)

    def test_a_stacked_child_review_naming_this_branch_second_does_not_count(self, box):
        other = _add_wt(box, "other-work", "feat/z")
        _agent(box, prompt=f"Review {other}/a.py; it is stacked on feat/x.")
        assert _run(box).returncode == 2

    def test_a_first_path_in_this_checkout_ties_whatever_branch_follows(self, box):
        _git(box.main, "branch", "feat/z")
        _agent(box, branch="main", prompt=f"Review {box.wt}/a.py; feat/z is its parent.")
        assert _run(box).returncode == 0

    def test_no_path_naming_this_branch_and_another_ties(self, box):
        _git(box.main, "branch", "feat/z")
        _agent(box, branch="main", prompt="Review feat/z against feat/x.")
        assert _run(box).returncode == 0

    def test_a_bare_name_of_this_worktree_ties_beside_another_branch(self, box):
        _git(box.main, "branch", "feat/z")
        _agent(box, branch="main", prompt="Review gate-work against feat/z.")
        assert _run(box).returncode == 0

    def test_a_relative_path_to_this_worktree_ties_beside_another_branch(self, box):
        _git(box.main, "branch", "feat/z")
        _agent(box, branch="main", prompt="Review worktrees/gate-work/a.py and feat/z.")
        assert _run(box).returncode == 0

    def test_a_bare_name_first_does_not_outrank_another_worktrees_path(self, box):
        other = _add_wt(box, "other-work", "feat/z")
        _agent(box, prompt=f"Review gate-work, then {other}/a.py.")
        assert _run(box).returncode == 2

    @pytest.mark.parametrize(
        "word",
        ["{main}/a.py", "main", "origin/main", "origin/HEAD", "pr/5234", "dev", "origin/dev"],
    )
    def test_names_that_are_not_another_branch_still_tie(self, box, word):
        _git(box.main, "branch", "dev")
        for ref in ("refs/remotes/origin/main", "refs/remotes/origin/dev", "refs/remotes/pr/5234"):
            _ref(box, ref)
        _git(box.main, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        _agent(box, prompt=f"Review {word.format(main=box.main)} please.")
        assert _run(box).returncode == 0

    def test_a_review_naming_nothing_ties_as_today(self, box):
        _agent(box)
        assert _run(box).returncode == 0

    def test_the_directory_tie_does_not_hold_against_another_worktree(self, box):
        other = _add_wt(box, "other-work", "feat/z")
        _agent(box, branch="main", cwd=box.wt, prompt=f"Review {other} please.")
        assert _run(box).returncode == 2

    def test_a_relative_path_into_another_worktree_unties(self, box):
        _add_wt(box, "other-work", "feat/z", under_main=True)
        _agent(box, prompt="Review .claude/worktrees/other-work/a.py please.")
        assert _run(box).returncode == 2

    def test_a_bare_other_worktree_name_still_ties(self, box):
        _add_wt(box, "other-work", "feat/z")
        _agent(box, prompt="Review other-work please.")
        assert _run(box).returncode == 0

    def test_a_detached_worktree_first_ties_only_when_this_branch_is_named(self, box):
        det = _add_wt(box, "tooling-1", detached=True)
        _agent(box, branch="main", prompt=f"In {det}, review feat/x.")
        assert _run(box).returncode == 0
        _clear_agents(box)
        _agent(box, prompt=f"In {det}, review the diff; see {box.wt}/a.py.")
        assert _run(box).returncode == 2

    def test_with_no_checkout_another_worktree_unties_and_the_branch_ties(self, box):
        _git(box.main, "branch", "feat/q")
        _agent(box, branch="feat/q", prompt=f"Review {box.wt}/a.py please.")
        assert _run(box, f"{CREATE} --head feat/q", cwd=box.main).returncode == 2
        _clear_agents(box)
        _agent(box, branch="main", prompt="Review feat/q please.")
        assert _run(box, f"{CREATE} --head feat/q", cwd=box.main).returncode == 0

    def test_a_short_head_with_a_prompt_naming_only_another_branch_does_not_tie(self, box):
        _git(box.main, "branch", "fix")
        _git(box.main, "branch", "feat/z")
        _agent(box, branch="fix", prompt="Review feat/z please.")
        assert _run(box, f"{CREATE} --head fix").returncode == 2

    def test_a_reaped_worktree_path_unties_only_with_a_checkout(self, box):
        gone = box.main / ".claude" / "worktrees" / "gone-work"
        _agent(box, prompt=f"Review {gone}/a.py please.")
        assert _run(box).returncode == 2
        _clear_agents(box)
        _git(box.main, "branch", "feat/q")
        _agent(box, branch="feat/q", prompt=f"Review {gone}/a.py please.")
        assert _run(box, f"{CREATE} --head feat/q", cwd=box.main).returncode == 0


class TestTheBaseBranch:
    def _trunk(self, box):
        _git(box.main, "branch", "-m", "main", "trunk-x")
        _ref(box, "refs/remotes/origin/trunk-x")

    def test_the_base_branch_is_not_another_branch(self, box):
        self._trunk(box)
        _agent(box, prompt="Review the diff against origin/trunk-x.")
        assert _run(box).returncode == 0

    def test_an_unknown_base_turns_the_branch_half_off_and_leaves_paths_on(self, box):
        self._trunk(box)
        _git(box.main, "switch", "-q", "--detach")
        _agent(box, prompt="Review the diff against origin/trunk-x.")
        assert _run(box).returncode == 0
        other = _add_wt(box, "other-work", "feat/z")
        _clear_agents(box)
        _agent(box, prompt=f"Review {other} please.")
        assert _run(box).returncode == 2


class TestUntiedRunsHoldButNeverClear:
    """D5, D9, D11: a run another worktree unties keeps its holds and clears nothing."""

    def _other(self, box):
        return _add_wt(box, "other-work", "feat/z")

    def _review(self, box):
        _agent(box, agent_type="feature-dev:code-reviewer", name="agent-rev")

    def test_an_untied_contradiction_still_holds(self, box):
        other = self._other(box)
        self._review(box)
        _agent(box, prompt=f"Review {other}. " + NAMED, text=CONTRA)
        done = _srun(box, _body_file(box, "What.\n"))
        assert done.returncode == 2 and DEPART_DECISION in done.stderr

    def test_an_untied_clean_neither_clears_nor_counts_as_the_review(self, box):
        other = self._other(box)
        untied = f"Review {other}/a.py, stacked on feat/x. " + NAMED
        _agent(box, prompt=NAMED, text=CONTRA, name="agent-a1")
        _agent(box, prompt=untied, text=CLEAN_X, name="agent-a2")
        _ended(box, "agent-a1", 1_000_000)
        _ended(box, "agent-a2", 1_000_001)
        done = _srun(box, _body_file(box, "Spec: x-design.md\n"))
        assert done.returncode == 2 and DEPART_DECISION in done.stderr, done.stderr
        _clear_agents(box)
        _agent(box, prompt=untied, text=CLEAN_X)
        done = _srun(box, _body_file(box, "What.\n"))
        assert done.returncode == 2 and "no independent review" in done.stderr, done.stderr

    def test_an_untied_clean_is_not_the_verdict_a_spec_line_needs(self, box):
        other = self._other(box)
        self._review(box)
        _agent(box, prompt=f"Review {other}/a.py. " + NAMED, text=CLEAN_X)
        done = _srun(box, _body_file(box, "Spec: x-design.md\n"))
        assert done.returncode == 2 and "no finished `genesis-architect`" in done.stderr

    def test_in_time_order_a_tied_review_clears_an_untied_hold_and_an_untied_one_does_not(
        self, box
    ):
        other = self._other(box)
        untied = f"Review {other}/a.py, stacked on feat/x. " + NAMED
        _agent(box, prompt=untied, text=CONTRA, name="agent-a1")
        _agent(box, prompt=f"Review {box.wt}/a.py. " + NAMED, text=CLEAN_X, name="agent-a2")
        _ended(box, "agent-a1", 1_000_000)
        _ended(box, "agent-a2", 1_000_001)
        assert _srun(box, _body_file(box, "Spec: x-design.md\n")).returncode == 0
        _agent(box, prompt=untied, text=CONTRA, name="agent-a3")
        _agent(box, prompt=untied, text=CLEAN_X, name="agent-a4")
        _ended(box, "agent-a3", 1_000_002)
        _ended(box, "agent-a4", 1_000_003)
        done = _srun(box, _body_file(box, "Spec: x-design.md\n"))
        assert done.returncode == 2 and DEPART_DECISION in done.stderr, done.stderr

    def test_an_untied_contradiction_replaces_an_older_tied_clean(self, box):
        other = self._other(box)
        _agent(box, prompt=NAMED, text=CLEAN_X, name="agent-a1")
        _agent(box, prompt=f"Review {other}. " + NAMED, text=CONTRA, name="agent-a2")
        _ended(box, "agent-a1", 1_000_000)
        _ended(box, "agent-a2", 1_000_001)
        done = _srun(box, _body_file(box, "Spec: x-design.md\n"))
        assert done.returncode == 2 and DEPART_DECISION in done.stderr, done.stderr

    def test_an_untied_unverified_name_clears_only_on_a_tied_verdict(self, box):
        other = self._other(box)
        untied = f"Review {other}/a.py, stacked on feat/x. " + NAMED
        _agent(box, prompt=untied, text="DONE", name="agent-a1")
        _agent(box, prompt=untied, text=CLEAN_X, name="agent-a2")
        _ended(box, "agent-a1", 1_000_000)
        _ended(box, "agent-a2", 1_000_001)
        self._review(box)
        done = _srun(box, _body_file(box, "Spec: x-design.md\n"))
        assert done.returncode == 2 and "could not verify the spec check" in done.stderr
        _agent(box, prompt=f"Review {box.wt}. " + NAMED, text=CLEAN_X, name="agent-a3")
        _ended(box, "agent-a3", 1_000_002)
        assert _srun(box, _body_file(box, "Spec: x-design.md\n")).returncode == 0

    def test_an_untied_malformed_line_clears_only_on_a_tied_verdict(self, box):
        other = self._other(box)
        untied = f"Review {other}/a.py on feat/x."
        _agent(box, prompt=untied, text="Spec check: oops", name="agent-a1")
        _agent(box, prompt=untied, text="Spec check: NOT GIVEN", name="agent-a2")
        _ended(box, "agent-a1", 1_000_000)
        _ended(box, "agent-a2", 1_000_001)
        self._review(box)
        done = _srun(box, _body_file(box, "What.\n"))
        assert done.returncode == 2 and "does not end on a valid verdict" in done.stderr
        # It names feat/x, so only a newer review naming it clears it (#5229), tied (#5240).
        _agent(box, prompt=f"Review {box.wt}.", text="Spec check: NOT GIVEN", name="agent-a3")
        _ended(box, "agent-a3", 1_000_002)
        assert _srun(box, _body_file(box, "What.\n")).returncode == 0

    def test_a_branch_naming_hold_from_an_untied_run_still_holds(self, box):
        """D9: the hold reading still counts a run that names this branch anywhere."""
        other = self._other(box)
        _agent(
            box,
            prompt=f"Review {other}/a.py on feat/x. " + NAMED.replace("x-design", "y-design"),
            text=CONTRA.replace("x-design", "y-design"),
            name="agent-y",
        )
        _agent(box, prompt=NAMED, text=CLEAN_X, name="agent-x")
        _ended(box, "agent-y", 1_000_000)
        _ended(box, "agent-x", 1_000_001)
        done = _srun(box, _body_file(box, "Spec: x-design.md\n"))
        assert done.returncode == 2 and DEPART_DECISION in done.stderr, done.stderr

    def test_that_branch_naming_hold_clears_on_a_newer_review_of_this_worktree(self, box):
        other = self._other(box)
        named_y = NAMED.replace("x-design", "y-design")
        _agent(
            box,
            prompt=f"Review {other}/a.py on feat/x. " + named_y,
            text=CONTRA.replace("x-design", "y-design"),
            name="agent-y1",
        )
        _agent(
            box,
            prompt=f"Review {box.wt}/a.py. " + named_y,
            text="Spec check: CLEAN y-design.md",
            name="agent-y2",
        )
        _agent(box, prompt=NAMED, text=CLEAN_X, name="agent-x")
        for i, name in enumerate(("agent-y1", "agent-y2", "agent-x")):
            _ended(box, name, 1_000_000 + i)
        assert _srun(box, _body_file(box, "Spec: x-design.md\n")).returncode == 0

    def test_a_third_branch_run_naming_this_branch_second_keeps_its_holds(self, box):
        """D5: today's tie, not the new one, decides what a run holds."""
        other = self._other(box)
        prompt = f"Review {other}/a.py, stacked on feat/x. " + NAMED
        self._review(box)
        _agent(box, branch="feat/third", prompt=prompt, text=CONTRA, name="agent-a1")
        done = _srun(box, _body_file(box, "What.\n"))
        assert done.returncode == 2 and DEPART_DECISION in done.stderr, done.stderr
        _clear_agents(box)
        self._review(box)
        _agent(
            box,
            branch="feat/third",
            prompt=prompt,
            text="Spec check: NOT GIVEN x-design.md",
            name="agent-a1",
        )
        done = _srun(box, 'gh pr create --title "t" --body "$(cat b.md)"')
        assert done.returncode == 2 and "could not read the PR body" in done.stderr, done.stderr


def test_a_clean_naming_this_worktree_with_a_double_slash_clears_a_contradiction(box):
    """CodeRabbit 4814018579 (AM-3): `here` reads this worktree's path normalised."""
    spelled = str(box.wt).replace("/worktrees/", "//worktrees/")
    _agent(box, prompt=NAMED, text=CONTRA, name="agent-a1")
    _agent(box, prompt=f"Review {spelled}/a.py. " + NAMED, text=CLEAN_X, name="agent-a2")
    _ended(box, "agent-a1", 1_000_000)
    _ended(box, "agent-a2", 1_000_001)
    done = _srun(box, _body_file(box, "Spec: x-design.md\n"))
    assert done.returncode == 0, done.stderr


def test_a_clean_naming_this_worktree_through_dot_dot_keeps_a_contradiction(box):
    """AM-5: a `..` can climb out of one path joined to another, so where it leads never
    ties; a CLEAN naming this worktree only that way does not clear the hold."""
    spelled = f"{box.wt.parent}/other-x/../{box.wt.name}"
    _agent(box, prompt=NAMED, text=CONTRA, name="agent-a1")
    _agent(box, prompt=f"Review {spelled}/a.py. " + NAMED, text=CLEAN_X, name="agent-a2")
    _ended(box, "agent-a1", 1_000_000)
    _ended(box, "agent-a2", 1_000_001)
    done = _srun(box, _body_file(box, "Spec: x-design.md\n"))
    assert done.returncode == 2 and DEPART_DECISION in done.stderr, done.stderr
    assert 'Contradicts: R-1 "the gate"' in done.stderr


def test_an_error_in_the_branch_naming_check_keeps_the_runs_contradiction(box, monkeypatch):
    """The `here` reading must not raise past the record: that would drop its CONTRADICTS."""
    gate = private_module("pr_open_review_gate_here_error", HOOK)

    def boom(*_args):
        raise ValueError("boom")

    monkeypatch.setattr(gate, "_branch_named", boom)
    _agent(box, prompt=NAMED, text=CONTRA)
    state = gate.spec_check_state(str(box.transcript), "feat/x", str(box.wt), "gate-work")
    assert state.verdicts["x-design.md"][0] == "CONTRADICTS"


class TestTheOtherNamesRead:
    """D4 and D13: the worktree and ref lists, read once per directory."""

    def _shim(self, box, case=""):
        real = shutil.which("git")
        bin_dir = box.tmp / "bin"
        bin_dir.mkdir(exist_ok=True)
        log = box.tmp / "git.log"
        shim = bin_dir / "git"
        shim.write_text(
            f'#!/bin/sh\necho "$*" >> "{log}"\ncase "$*" in\n{case}\nesac\nexec "{real}" "$@"\n'
        )
        shim.chmod(0o755)
        return {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}, log

    def test_a_failed_ref_read_ties_as_today_and_says_so(self, box):
        env, _log = self._shim(box, "*for-each-ref*) exit 1;;")
        _git(box.main, "branch", "feat/z")
        _agent(box, prompt="Review feat/z please.")
        done = _run(box, extra_env=env)
        assert done.returncode == 0, done.stderr
        assert "did not run" in _note(done)
        _clear_agents(box)
        done = _run(box, extra_env=env)
        assert done.returncode == 2 and "did not run" in done.stderr

    def test_an_unparsable_worktree_list_ties_as_today_and_says_so(self, box):
        env, _log = self._shim(
            box, "*'worktree list'*) printf 'junk\\n\\nworktree /x\\n'; exit 0;;"
        )
        other = _add_wt(box, "other-work", "feat/z")
        _agent(box, prompt=f"Review {other} please.")
        done = _run(box, extra_env=env)
        assert done.returncode == 0, done.stderr
        assert "did not run" in _note(done)

    def test_a_listing_that_hangs_still_cannot_be_judged(self, box):
        """F2: the shared listing keeps today's failure for the --head lookup."""
        env, _log = self._shim(box, "*'worktree list'*) exec sleep 30;;")
        _add_wt(box, "other-work", "feat/z")
        _agent(box, branch="feat/z")
        done = _run(box, f"{CREATE} --head feat/z", extra_env=env)
        assert done.returncode == 2 and "could not verify" in done.stderr, done.stderr

    def test_a_ref_name_that_is_not_utf8_does_not_crash_the_check(self, box):
        """W3: git's output is bytes; a fetched fork can carry any ref name."""
        subprocess.run(
            [b"git", b"-C", bytes(box.main), b"update-ref", b"refs/remotes/origin/f\xffx", b"HEAD"],
            check=True,
            capture_output=True,
        )
        _agent(box)
        done = _run(box)
        assert done.returncode == 0, done.stderr

    def test_two_creates_in_one_directory_read_once_and_are_judged_apart(self, box):
        env, log = self._shim(box)
        _add_wt(box, "other-work", "feat/z")
        _agent(box, branch="feat/x", name="agent-x")
        _agent(box, branch="feat/z", prompt="Review feat/x please.", name="agent-z")
        cmd = f"{CREATE} --head feat/x && {CREATE} --head feat/z"
        done = _run(box, cmd, extra_env=env)
        assert done.returncode == 2 and "feat/z" in done.stderr, done.stderr
        assert sum("for-each-ref" in ln for ln in log.read_text().splitlines()) == 1


def _driver(box, runner, cmd):
    env = {
        **os.environ,
        "_TEST_CANONICAL_PUBLIC_REPO": PUBLIC,
        "_TEST_COMPANION_REPOS": OWN,
        "GENESIS_MERGE_OVERRIDE_DIR": str(box.overrides),
    }
    env.pop("GENESIS_CC_SESSION", None)
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": cmd},
        "cwd": str(box.wt),
        "session_id": "s1",
        "transcript_path": str(box.transcript),
    }
    return subprocess.run(
        [sys.executable, "-c", runner, str(HOOK.parent)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        cwd=box.tmp,
        timeout=120,  # a hook that never ends fails here, not after the suite's timeout
    )


def test_a_budget_spent_inside_the_ref_read_cannot_be_judged(box):
    """AM-25 holds inside the new read: a spent budget is never a failed read."""
    _agent(box)
    runner = (
        "import sys; sys.path.insert(0, sys.argv[1]); import pr_open_review_gate as g; "
        "real = g._git_run\n"
        "def run(cwd, *args):\n"
        "    if 'for-each-ref' in args:\n"
        "        raise g._BudgetSpent('the check ran past the hook\\'s time budget')\n"
        "    return real(cwd, *args)\n"
        "g._git_run = run\n"
        "from hook_input import run_guard; run_guard(g.main, 'pr_open_review_gate')"
    )
    done = _driver(box, runner, CREATE)
    assert done.returncode == 2 and "could not verify the spec check" in done.stderr, done.stderr


def test_the_budget_alarm_firing_inside_the_ref_read_cannot_be_judged(box):
    """D4: the real alarm, landing while the new read blocks, ends as AM-25 (the #5241
    shape), never as a failed read that ties as before. Either the read's own re-raise or
    the `_time_left()` after its catch carries the spent budget; this pins the outcome."""
    _agent(box)
    runner = (
        "import sys, time; sys.path.insert(0, sys.argv[1]); import pr_open_review_gate as g; "
        "real = g._git_run\n"
        "def run(cwd, *args):\n"
        "    if 'for-each-ref' in args:\n"
        "        print('REACHED-THE-REF-READ', file=sys.stderr, flush=True)\n"
        "        time.sleep(30)\n"
        "    return real(cwd, *args)\n"
        "g._git_run = run; g._BUDGET_S = 3.0\n"
        "from hook_input import run_guard; run_guard(g.main, 'pr_open_review_gate')"
    )
    started = time.monotonic()
    done = _driver(box, runner, CREATE)
    assert time.monotonic() - started < 15, "the alarm did not stop the blocked read"
    assert "REACHED-THE-REF-READ" in done.stderr, "the budget ran out before the read"
    assert done.returncode == 2 and "could not verify the spec check" in done.stderr, done.stderr
    assert "time budget" in done.stderr, done.stderr


class TestRemedyTexts:
    """D6 with AM-1: each refusal names the way out the new rule allows."""

    def test_a_head_held_by_another_worktree_names_that_worktree(self, box):
        other = _add_wt(box, "other-work", "feat/z")
        done = _run(box, f"{CREATE} --head feat/z")
        assert done.returncode == 2 and f"`{other}` {FIRST}" in done.stderr, done.stderr
        _agent(box, branch="main", prompt=f"Review {other}/a.py please.")
        assert _run(box, f"{CREATE} --head feat/z").returncode == 0

    def test_no_checkout_and_a_distinctive_head_names_the_branch(self, box):
        _git(box.main, "branch", "feat/q")
        done = _run(box, f"{CREATE} --head feat/q", cwd=box.main)
        assert done.returncode == 2
        assert "`feat/q`" in done.stderr and "no other worktree's path" in done.stderr

    def test_no_checkout_and_a_short_head_names_the_session(self, box):
        _git(box.main, "branch", "fix")
        done = _run(box, f"{CREATE} --head fix", cwd=box.main)
        assert done.returncode == 2 and "from a session on `fix`" in done.stderr, done.stderr

    def test_a_create_that_cannot_be_judged_keeps_todays_text(self, box):
        done = _run(box, f"{CREATE} --bogus-option")
        assert done.returncode == 2 and "could not verify" in done.stderr
        assert FIRST not in done.stderr and "no other worktree's path" not in done.stderr

    def test_the_departure_refusal_names_the_held_spec_and_the_path(self, box):
        _agent(box, prompt=NAMED, text=CONTRA)
        done = _srun(box, _body_file(box, "What.\n"))
        assert done.returncode == 2 and DEPART_DECISION in done.stderr
        assert "(x-design.md)" in done.stderr and f"`{box.wt}` {FIRST}" in done.stderr

    def test_with_no_review_able_to_clear_it_only_the_owners_yes_is_offered(self, box):
        """AM-1: no checkout and a short head, so no review replaces a CONTRADICTS."""
        _git(box.main, "branch", "fix")
        _agent(box, branch="fix", prompt=NAMED, text=CONTRA)
        done = _srun(box, f"{_body_file(box, 'What.')} --head fix", cwd=box.main)
        assert done.returncode == 2 and DEPART_DECISION in done.stderr, done.stderr
        assert "run `genesis-architect` again" not in done.stderr

    def test_the_no_verdict_refusal_names_the_path(self, box):
        _agent(box, agent_type="feature-dev:code-reviewer")
        done = _srun(box, _body_file(box, "Spec: x-design.md\n"))
        assert done.returncode == 2 and "no finished `genesis-architect`" in done.stderr
        assert f"`{box.wt}` {FIRST}" in done.stderr, done.stderr

    def test_the_unverified_and_malformed_refusals_name_the_path(self, box):
        _agent(box, prompt=NAMED, text="DONE")
        done = _srun(box, _body_file(box, "Spec: x-design.md\n"))
        assert "could not verify the spec check" in done.stderr
        assert f"`{box.wt}` {FIRST}" in done.stderr, done.stderr
        _clear_agents(box)
        _agent(box, prompt="Review the diff.", text="Spec check: oops")
        done = _srun(box, _body_file(box, "What.\n"))
        assert "does not end on a valid verdict" in done.stderr
        assert f"`{box.wt}` {FIRST}" in done.stderr, done.stderr

    def test_the_here_only_hold_names_the_path(self, box):
        _agent(box, prompt="Review the branch feat/x.", text="Spec check: oops", name="agent-m")
        _agent(box, prompt=NAMED, text=CLEAN_X, name="agent-x")
        _ended(box, "agent-m", 1_000_000)
        _ended(box, "agent-x", 1_000_001)
        done = _srun(box, _body_file(box, "Spec: x-design.md\n"))
        assert done.returncode == 2 and f"`{box.wt}` {FIRST}" in done.stderr, done.stderr


def test_a_tie_module_that_cannot_load_blocks(tmp_path):
    """D12: the sibling module is imported where a failed import degrades to a block."""
    hooks = tmp_path / "hooks"
    shutil.copytree(HOOK.parent, hooks, ignore=shutil.ignore_patterns("__pycache__"))
    (hooks / "pr_review_tie.py").write_text('raise RuntimeError("poisoned sibling")\n')
    done = subprocess.run(
        [sys.executable, str(hooks / HOOK.name)],
        input=json.dumps({"tool_name": "Bash", "tool_input": {"command": CREATE}}),
        capture_output=True,
        text=True,
        cwd=tmp_path,
    )
    assert done.returncode == 2 and "DEGRADED" in done.stderr, done.stderr


# --- #4921: a finished run whose final line has no stop_reason ------------------------

_RUN_END = "2026-12-15T10:00:00.000Z"


def _null_run(box, name="agent-n1", model="claude-opus-5-5", later=None, **kw):
    """A run whose final assistant line has ``stop_reason: null``, every record timed.
    ``later`` appends records after it (a resume's user record, say)."""
    _agent(box, name=name, stop=None, model=model, **kw)
    path = box.transcript.with_suffix("") / "subagents" / f"{name}.jsonl"
    lines = [json.loads(x) for x in path.read_text().splitlines()]
    for line in lines:
        line["timestamp"] = _RUN_END
    lines.extend(later or [])
    path.write_text("".join(json.dumps(x) + "\n" for x in lines))
    return name[len("agent-") :]


def _notice(agent_id, status="completed", at="2026-12-15T10:00:01.000Z", op="enqueue"):
    return {
        "type": "queue-operation",
        "operation": op,
        "timestamp": at,
        "content": (
            f"<task-notification>\n<task-id>{agent_id}</task-id>\n"
            f"<tool-use-id>toolu_x</tool-use-id>\n<status>{status}</status>\n"
            f"<summary>Agent finished</summary>\n<result>done</result>\n</task-notification>"
        ),
    }


def _parent(box, *records):
    with box.transcript.open("a") as f:
        for record in records:
            f.write(json.dumps(record) + "\n")


class TestNullStopReason:
    def test_a_newer_completed_notice_counts_the_run(self, box):
        _parent(box, _notice(_null_run(box)))
        assert _run(box).returncode == 0

    def test_no_notice_is_still_no_review(self, box):
        _null_run(box)
        done = _run(box)
        assert done.returncode == 2 and "no independent review" in done.stderr

    @pytest.mark.parametrize("status", ["killed", "failed", "stopped"])
    def test_a_run_that_did_not_complete_is_no_review(self, box, status):
        _parent(box, _notice(_null_run(box), status=status))
        assert _run(box).returncode == 2

    def test_a_resumed_run_does_not_count_on_its_old_notice(self, box):
        resumed = {"type": "user", "timestamp": "2026-12-15T10:05:00.000Z",
                   "message": {"role": "user", "content": "one more thing"}}
        _parent(box, _notice(_null_run(box, later=[resumed])))
        assert _run(box).returncode == 2

    def test_a_usage_limited_run_never_counts(self, box):
        _parent(box, _notice(_null_run(box, model="<synthetic>")))
        assert _run(box).returncode == 2

    def test_a_late_remove_record_is_not_a_notice(self, box):
        agent_id = _null_run(box)
        _parent(box, _notice(agent_id, op="remove", at="2026-12-15T11:00:00.000Z"))
        assert _run(box).returncode == 2

    def test_quoted_notices_are_not_notices(self, box):
        agent_id = _null_run(box)
        text = _notice(agent_id)["content"]
        quoted_by_model = {"type": "assistant", "timestamp": "2026-12-15T10:00:02.000Z",
                           "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}
        in_a_tool_result = {"type": "user", "timestamp": "2026-12-15T10:00:03.000Z",
                            "message": {"role": "user", "content": [
                                {"type": "tool_result", "content": text}]}}
        other = _notice("zz", at="2026-12-15T10:00:04.000Z")
        other["content"] = other["content"].replace("<result>done", f"<result>{text}")
        _parent(box, quoted_by_model, in_a_tool_result, other)
        assert _run(box).returncode == 2

    def test_a_renamed_key_is_still_the_format_tripwire_not_a_notice_lookup(self, box):
        agent_id = _null_run(box)
        path = box.transcript.with_suffix("") / "subagents" / "agent-n1.jsonl"
        lines = [json.loads(x) for x in path.read_text().splitlines()]
        lines[-1]["message"]["stopReason"] = lines[-1]["message"].pop("stop_reason")
        path.write_text("".join(json.dumps(x) + "\n" for x in lines))
        _parent(box, _notice(agent_id))
        assert _could_not_verify(_run(box))

    def test_an_untimed_run_does_not_count(self, box):
        _agent(box, name="agent-n1", stop=None)  # no timestamps at all
        _parent(box, _notice("n1"))
        assert _run(box).returncode == 2

    @pytest.mark.parametrize(
        "later",
        [
            {"type": "user", "timestamp": "not-a-time"},
            {"type": "user", "timestamp": "2026-12-15T10:05:00.000"},  # naive
            {"type": "user"},  # missing
            {"type": "user", "timestamp": 1765792800},  # not a string
            {"type": "fork-context-ref", "timestamp": "not-a-time"},
        ],
    )
    def test_a_later_record_with_no_readable_time_leaves_the_run_unfinished(self, box, later):
        """CodeRabbit on #5856: skipping it would leave the cutoff before a resume."""
        _parent(box, _notice(_null_run(box, later=[later])))
        assert _run(box).returncode == 2

    def test_a_later_line_that_does_not_parse_leaves_the_run_unfinished(self, box):
        agent_id = _null_run(box)
        path = box.transcript.with_suffix("") / "subagents" / f"agent-{agent_id}.jsonl"
        with path.open("a") as f:
            f.write('{"type": "user", "timest\n')
        _parent(box, _notice(agent_id))
        assert _run(box).returncode == 2

    def test_an_untimed_fork_context_ref_still_lets_the_run_count(self, box):
        """The one record type Claude Code writes with no timestamp key."""
        _parent(box, _notice(_null_run(box, later=[{"type": "fork-context-ref"}])))
        assert _run(box).returncode == 0

    def test_an_offset_stamp_reads_like_a_z_stamp(self, box):
        later = {"type": "user", "timestamp": "2026-12-15T10:00:00.500+00:00"}
        _parent(box, _notice(_null_run(box, later=[later])))
        assert _run(box).returncode == 0

    def test_a_notice_at_exactly_the_runs_last_record_counts(self, box):
        _parent(box, _notice(_null_run(box), at=_RUN_END))
        assert _run(box).returncode == 0

    def test_a_newer_killed_notice_outranks_an_older_completed_one(self, box):
        agent_id = _null_run(box)
        _parent(box, _notice(agent_id), _notice(agent_id, "killed", at="2026-12-15T10:00:05.000Z"))
        assert _run(box).returncode == 2

    def test_a_late_written_old_record_does_not_end_the_scan_early(self, box):
        """S1: an attachment stamped 19 min before the run lands after its notice."""
        agent_id = _null_run(box)
        late = {"type": "attachment", "timestamp": "2026-12-15T09:41:00.000Z"}
        _parent(box, _notice(agent_id), late)
        assert _run(box).returncode == 0

    def test_a_notice_with_no_timezone_does_not_count(self, box):
        _parent(box, _notice(_null_run(box), at="2026-12-15T10:00:01.000"))
        assert _run(box).returncode == 2

    @pytest.mark.parametrize("stop", ["tool_use", "stop_sequence"])
    def test_other_stop_reasons_stay_unfinished_whatever_the_notice(self, box, stop):
        agent_id = _null_run(box)
        path = box.transcript.with_suffix("") / "subagents" / "agent-n1.jsonl"
        lines = [json.loads(x) for x in path.read_text().splitlines()]
        lines[-1]["message"]["stop_reason"] = stop
        path.write_text("".join(json.dumps(x) + "\n" for x in lines))
        _parent(box, _notice(agent_id))
        assert _run(box).returncode == 2

    def test_a_counted_spec_review_is_read_for_its_verdict(self, box):
        _agent(box, text="All good.", name="agent-plain")
        agent_id = _null_run(box, prompt=NAMED, text=CONTRA, name="agent-spec")
        assert _srun(box).returncode == 0  # unfinished: its verdict is not read
        _parent(box, _notice(agent_id))
        done = _srun(box)
        assert done.returncode == 2 and 'Contradicts: R-1 "the gate"' in done.stderr


def _gate():
    spec = importlib.util.spec_from_file_location("gate_under_test_4921", HOOK)
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    return gate


@pytest.mark.parametrize("line", ["null", "[1, 2]", "3", '"text"'])
def test_a_tail_line_that_is_not_a_record_has_no_newest_time(tmp_path, line):
    gate = _gate()
    run = tmp_path / "agent-n1.jsonl"
    run.write_text(json.dumps({"type": "user", "timestamp": _RUN_END}) + "\n" + line + "\n")
    assert gate._newest_record(run) is None


def test_the_cut_first_line_of_a_long_run_is_not_read(tmp_path, monkeypatch):
    """Past the tail window the read starts mid-line; that fragment is dropped, not judged."""
    gate = _gate()
    run = tmp_path / "agent-n1.jsonl"
    record = json.dumps({"type": "user", "timestamp": _RUN_END, "x": "y" * 200})
    run.write_text((record + "\n") * 20)
    monkeypatch.setattr(gate, "_TAIL_MAX", 1000)  # lands inside a record
    assert gate._newest_record(run) == gate._when(_RUN_END)


def test_a_notice_scan_skips_a_line_that_is_not_a_record(tmp_path):
    gate = _gate()
    parent = tmp_path / "p.jsonl"
    stray = json.dumps(["queue-operation", "task-notification"])
    parent.write_text(json.dumps(_notice("n1")) + "\n" + stray + "\n")
    assert gate._NoticeScan(parent).notice("n1", gate._when(_RUN_END))[1] == "completed"


def test_the_notice_scan_stops_at_its_byte_cap(tmp_path, monkeypatch):
    """Past the cap the run reads as unfinished: one more review, never a wrong pass."""
    gate = _gate()
    parent = tmp_path / "p.jsonl"
    filler = json.dumps({"type": "user", "timestamp": "2026-12-15T10:00:02.000Z", "x": "y" * 500})
    parent.write_text(json.dumps(_notice("n1")) + "\n" + (filler + "\n") * 400)
    monkeypatch.setattr(gate, "_NOTICE_CHUNK", 4096)
    cutoff = gate._when(_RUN_END)
    monkeypatch.setattr(gate, "_NOTICE_SCAN_MAX", 8192)
    assert gate._NoticeScan(parent).notice("n1", cutoff) is None
    monkeypatch.setattr(gate, "_NOTICE_SCAN_MAX", 10**9)
    assert gate._NoticeScan(parent).notice("n1", cutoff)[1] == "completed"


def test_the_notice_scan_stops_once_it_is_past_the_cutoff(tmp_path, monkeypatch):
    """Records older than the run cannot hold its notice, so the scan stops there and
    leaves the rest of a large parent unread."""
    gate = _gate()
    parent = tmp_path / "p.jsonl"
    old = json.dumps({"type": "user", "timestamp": "2026-12-14T10:00:00.000Z", "x": "y" * 500})
    parent.write_text(json.dumps(_notice("n1", at="2026-12-14T09:00:00.000Z")) + "\n"
                      + (old + "\n") * 400)
    monkeypatch.setattr(gate, "_NOTICE_CHUNK", 4096)
    scan = gate._NoticeScan(parent)
    assert scan.notice("n1", gate._when(_RUN_END)) is None
    assert scan.scanned <= 4096 and not scan.done


def test_a_notice_line_longer_than_a_chunk_is_read_whole(tmp_path, monkeypatch):
    """A line straddling chunk edges is carried, not cut, so its notice still reads."""
    gate = _gate()
    parent = tmp_path / "p.jsonl"
    notice = _notice("n1")
    notice["content"] = notice["content"].replace("<result>done", "<result>" + "z" * 5000)
    filler = json.dumps({"type": "user", "timestamp": "2026-12-15T10:00:02.000Z"})
    parent.write_text((filler + "\n") * 50 + json.dumps(notice) + "\n" + (filler + "\n") * 50)
    monkeypatch.setattr(gate, "_NOTICE_CHUNK", 1000)
    assert gate._NoticeScan(parent).notice("n1", gate._when(_RUN_END))[1] == "completed"


def test_an_out_of_range_stamp_reads_as_unfinished_not_an_error(tmp_path, monkeypatch):
    """A run stamped year 1 makes the scan's stop margin overflow while it looks for a
    notice that is not there: that reads as unfinished, never as an escaped error."""
    gate = _gate()
    run = tmp_path / "agent-n1.jsonl"
    run.write_text(json.dumps({"type": "assistant", "timestamp": "0001-01-01T00:00:00.000Z",
                               "message": {"stop_reason": None, "model": "m"}}) + "\n")
    parent = tmp_path / "p.jsonl"
    filler = json.dumps({"type": "user", "timestamp": "2026-12-15T10:00:02.000Z"})
    parent.write_text((filler + "\n") * 50)
    monkeypatch.setattr(gate, "_NOTICE_CHUNK", 200)
    assert gate._run_ended(run, {"stop_reason": None, "model": "m"}, str(parent)) is False


class _BudgetSpentOnImport:
    """A finder that raises the gate's budget error when the classifier is imported."""

    def __init__(self, exc):
        self.exc = exc

    def find_spec(self, name, path=None, target=None):
        if name == "repo_scope":
            raise self.exc
        return None


def test_a_spent_budget_during_the_classifier_import_is_not_read_as_out(monkeypatch):
    gate = _gate()
    monkeypatch.delitem(sys.modules, "repo_scope", raising=False)
    finder = _BudgetSpentOnImport(gate._BudgetSpent("the check ran past the hook's time budget"))
    monkeypatch.setattr(sys, "meta_path", [finder, *sys.meta_path])
    with pytest.raises(gate._BudgetSpent):
        gate._other_scope(["someone/profile"])


def test_an_unimportable_classifier_still_reads_as_out(monkeypatch):
    gate = _gate()
    monkeypatch.delitem(sys.modules, "repo_scope", raising=False)
    monkeypatch.setattr(sys, "meta_path", [_BudgetSpentOnImport(ImportError("x")), *sys.meta_path])
    assert gate._other_scope(["someone/profile"]) == "out"


def test_no_classifier_read_starts_after_the_budget_is_spent(monkeypatch):
    """The alarm fires once; a later config read would have no deadline at all."""
    gate = _gate()
    reads = []
    fake = type(sys)("repo_scope")
    fake.classify_slug = lambda slug: reads.append(slug) or "unknown"
    monkeypatch.setitem(sys.modules, "repo_scope", fake)
    monkeypatch.setattr(gate, "_deadline", time.monotonic() - 1)
    with pytest.raises(gate._BudgetSpent):
        gate._other_scope(["a/one", "b/two"])
    assert reads == []


def test_a_create_that_starts_past_the_budget_reads_nothing(monkeypatch):
    """A later create in one command may start after the budget is spent."""
    gate = _gate()
    monkeypatch.setattr(gate, "_deadline", time.monotonic() - 1)

    class Guard:
        def _effective_cwd(self, *_a, **_k):
            pytest.fail("a directory was read after the budget was spent")

    seg = type("Seg", (), {"argv": ["gh", "pr", "create"], "raw": "gh pr create"})()
    needs_yes, _head, why, *_rest = gate._judge(Guard(), [seg], seg, "gh pr create", {}, "o/r")
    assert needs_yes and "time budget" in why
