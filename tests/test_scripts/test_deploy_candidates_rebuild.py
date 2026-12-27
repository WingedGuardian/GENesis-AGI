"""deploy_candidates rebuild: what goes live, what is excluded and why, and when
nothing may move at all.

The scratch world is tests/test_scripts/_deploy_candidates_world.py. Every
exclusion has a control that goes live, so a rebuild that excludes everything
(or nothing) fails the suite.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from tests.test_scripts._checkout_lock_helpers import held
from tests.test_scripts._deploy_candidates_world import SCRIPTS

# ── merging ────────────────────────────────────────────────────────────────


def test_rebuild_merges_two_candidates_onto_origin_main(dc, dc_ready, capsys):
    w = dc_ready
    ha = w.candidate("feat/a", {"x.txt": "x\n"})
    hb = w.candidate("feat/b", {"y.txt": "y\n"})
    w.write_manifest([w.entry("feat/a"), w.entry("feat/b")])
    assert w.run(dc, "rebuild") == 0, capsys.readouterr()
    assert w.live_merges() == [("feat/a", ha), ("feat/b", hb)]
    assert (w.root / "x.txt").exists() and (w.root / "y.txt").exists()
    assert w.git(w.root, "symbolic-ref", "--short", "HEAD").stdout.strip() == "live"


def test_checkout_lock_timeout_refuses_without_moving_branch_or_head(dc, dc_ready, monkeypatch):
    w = dc_ready
    tip = w.candidate("feat/a", {"x.txt": "x\n"})
    repo = dc.core.Repo(w.root, w.env)
    plan = dc.core.Plan(
        base=w.rev("refs/remotes/origin/main"),
        tip=tip,
        merged=[("feat/a", tip)],
    )
    head = w.rev("HEAD")
    branch = w.git(w.root, "symbolic-ref", "--short", "HEAD").stdout.strip()
    monkeypatch.setattr(dc.plan, "_CHECKOUT_LOCK_WAIT_S", 0.1)
    common = w.git(w.root, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
    with (
        held(Path(common) / "genesis-checkout.lock", fcntl.LOCK_SH),
        pytest.raises(dc.core.Refusal, match="checkout busy"),
    ):
        dc.plan.move_checkout(repo, plan, dc.plan.read_source(repo))
    assert w.rev("HEAD") == head
    assert w.git(w.root, "symbolic-ref", "--short", "HEAD").stdout.strip() == branch


def test_rebuild_without_the_lock_is_refused(dc, dc_ready, capsys):
    w = dc_ready
    w.candidate("feat/a", {"x.txt": "x\n"})
    w.write_manifest([w.entry("feat/a")])
    assert w.run(dc, "rebuild", lock=False) == 1
    assert "update.lock" in capsys.readouterr().err
    assert w.live_merges() == []


def test_a_lock_fd_this_run_does_not_hold_is_refused(dc, dc_ready, capsys):
    """The fd names update.lock but another process holds it (shared): the
    engine must not proceed on a lock it does not hold."""
    w = dc_ready
    w.candidate("feat/a", {"x.txt": "x\n"})
    w.write_manifest([w.entry("feat/a")])
    lock_path = w.home / ".genesis" / "locks" / "update.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    holder = os.open(lock_path, os.O_WRONLY | os.O_CREAT, 0o644)
    mine = os.open(lock_path, os.O_WRONLY)
    try:
        fcntl.flock(holder, fcntl.LOCK_SH)
        env = {"DEPLOY_CANDIDATES_LOCK_FD": str(mine)}
        assert w.run(dc, "rebuild", lock=False, extra_env=env) == 1
        assert "held by another process" in capsys.readouterr().err
    finally:
        os.close(mine)
        os.close(holder)


def test_the_rebuild_merges_the_pinned_head_never_the_branch_tip(dc, dc_ready, capsys):
    """A branch that moved after it was added is excluded until it is added again:
    a candidate is a commit, not a branch name."""
    w = dc_ready
    h1 = w.candidate("feat/a", {"x.txt": "added\n"})
    hb = w.candidate("feat/b", {"y.txt": "y\n"})
    w.write_manifest([w.entry("feat/a"), w.entry("feat/b")])
    h2 = w.candidate("feat/a", {"x.txt": "NOT added\n"})
    assert w.run(dc, "rebuild") == 0
    out = capsys.readouterr().out
    assert re.search(r"EXCLUDED: feat/a .*moved to " + h2[:12], out), out
    assert w.live_merges() == [("feat/b", hb)]
    assert not (w.root / "x.txt").exists()
    assert h1 not in w.git(w.root, "rev-list", "refs/heads/live").stdout
    # Adding the new head puts it back.
    assert w.add(dc, "feat/a") == 0
    assert w.run(dc, "rebuild") == 0
    assert ("feat/a", h2) in w.live_merges()


def test_a_conflicting_candidate_is_excluded_and_the_rest_go_live(dc, dc_ready, capsys):
    w = dc_ready
    w.candidate("feat/a", {"a.txt": "a1\nA-SIDE\na3\n"})
    hb = w.candidate("feat/b", {"y.txt": "y\n"})
    w.advance_main({"a.txt": "a1\nMAIN-SIDE\na3\n"})
    w.write_manifest([w.entry("feat/a"), w.entry("feat/b")])
    assert w.run(dc, "rebuild") == 0
    out = capsys.readouterr().out
    assert re.search(r"EXCLUDED: feat/a .*conflict", out), out
    assert "a.txt" in out
    assert w.live_merges() == [("feat/b", hb)]
    assert (w.root / "a.txt").read_text() == "a1\nMAIN-SIDE\na3\n"


def test_a_candidate_with_nothing_beyond_its_base_never_wedges_the_rebuild(dc, dc_ready, capsys):
    w = dc_ready
    w.git(w.root, "branch", "feat/empty", "origin/main")
    ha = w.candidate("feat/a", {"x.txt": "x\n"})
    w.write_manifest([w.entry("feat/empty"), w.entry("feat/a")])
    assert w.run(dc, "rebuild") == 0
    assert "contained: feat/empty" in capsys.readouterr().out
    assert w.live_merges() == [("feat/a", ha)]
    assert w.run(dc, "rebuild") == 0
    assert "checkout: unchanged (" in capsys.readouterr().out


def test_the_rebuild_trailer_is_a_real_trailer_and_pre_push_refuses_it(dc, dc_ready, capsys):
    w = dc_ready
    w.candidate("feat/a", {"x.txt": "x\n"})
    w.write_manifest([w.entry("feat/a")])
    assert w.run(dc, "rebuild") == 0
    tip = w.rev("refs/heads/live")
    trailer = w.git(
        w.root, "log", "-1", "--format=%(trailers:key=Deploy-rebuild,valueonly)", tip
    ).stdout.strip()
    assert trailer, "the Deploy-rebuild trailer must be readable as a git trailer"
    # The pre-push hook, invoked directly with git's stdin ref lines, refuses
    # publishing that commit; a branch without it is the control.
    zero = "0" * 40
    hook = SCRIPTS / "hooks" / "pre-push"

    def publish(ref: str, sha: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(hook), "fork", "url"],
            input=f"{ref} {sha} {ref} {zero}\n",
            cwd=w.root,
            env=w.env,
            capture_output=True,
            text=True,
        )

    res = publish("refs/heads/live", tip)
    assert res.returncode == 1 and "Deploy-rebuild" in res.stdout, res.stdout + res.stderr
    ctl = publish("refs/heads/feat/a", w.rev("refs/heads/feat/a"))
    assert ctl.returncode == 0, ctl.stdout + ctl.stderr


def _record_git(monkeypatch) -> list[list[str]]:
    calls: list[list[str]] = []
    real_run = subprocess.run

    def recording_run(cmd, *a, **kw):
        if cmd and cmd[0] == "git":
            calls.append(list(cmd))
        return real_run(cmd, *a, **kw)

    monkeypatch.setattr(subprocess, "run", recording_run)
    return calls


def _checkouts(calls):
    return [c for c in calls if any(x in ("switch", "checkout") for x in c[3:5])]


def test_an_unchanged_set_moves_nothing_and_a_changed_one_checks_out_once(
    dc, dc_ready, capsys, monkeypatch
):
    w = dc_ready
    w.candidate("feat/a", {"x.txt": "x\n"})
    w.write_manifest([w.entry("feat/a")])
    calls = _record_git(monkeypatch)
    assert w.run(dc, "rebuild") == 0
    assert len(_checkouts(calls)) == 1, _checkouts(calls)
    tip = w.rev("refs/heads/live")
    reflog_before = w.git(w.root, "reflog", "show", "--format=%H", "refs/heads/live").stdout
    calls.clear()
    capsys.readouterr()
    assert w.run(dc, "rebuild") == 0
    assert _checkouts(calls) == []
    assert w.rev("refs/heads/live") == tip
    # Not even the ref moved: same origin/main, same candidate heads.
    assert w.git(w.root, "reflog", "show", "--format=%H", "refs/heads/live").stdout == reflog_before
    assert "checkout: unchanged (" in capsys.readouterr().out
    # A new candidate changes the tree: exactly one checkout.
    w.candidate("feat/b", {"y.txt": "y\n"})
    w.write_manifest([w.entry("feat/a"), w.entry("feat/b")])
    calls.clear()
    assert w.run(dc, "rebuild") == 0
    assert len(_checkouts(calls)) == 1, _checkouts(calls)


def test_the_same_tree_under_new_commits_moves_the_ref_without_a_checkout(
    dc, dc_ready, capsys, monkeypatch
):
    """main absorbs the candidate's exact change (as a squash would): the tree is
    unchanged, so live's ref moves onto the new main without touching the files."""
    w = dc_ready
    w.candidate("feat/a", {"x.txt": "x\n"})
    w.write_manifest([w.entry("feat/a")])
    assert w.run(dc, "rebuild") == 0
    w.advance_main({"x.txt": "x\n"}, "squash of feat/a")
    calls = _record_git(monkeypatch)
    assert w.run(dc, "rebuild") == 0
    assert _checkouts(calls) == []
    assert (
        w.git(
            w.root, "merge-base", "--is-ancestor", "refs/remotes/origin/main", "refs/heads/live"
        ).returncode
        == 0
    )
    assert w.git(w.root, "status", "--porcelain").stdout == ""


def test_local_main_is_fast_forwarded(dc, dc_ready, capsys):
    w = dc_ready
    w.candidate("feat/a", {"x.txt": "x\n"})
    w.write_manifest([w.entry("feat/a")])
    new_main = w.advance_main({"m.txt": "m\n"})
    assert w.rev("refs/heads/main") != new_main
    assert w.run(dc, "rebuild") == 0
    assert w.rev("refs/heads/main") == new_main
    assert "main: fast-forwarded" in capsys.readouterr().out


def test_local_main_checked_out_in_another_worktree_is_not_moved(dc, dc_ready, capsys):
    w = dc_ready
    w.candidate("feat/a", {"x.txt": "x\n"})
    w.write_manifest([w.entry("feat/a")])
    assert w.run(dc, "rebuild") == 0  # the checkout is on live now; main is free
    old_main = w.rev("refs/heads/main")
    w.git(w.root, "worktree", "add", "-q", str(w.tmp / "main-wt"), "main")
    new_main = w.advance_main({"m.txt": "m\n"})
    capsys.readouterr()
    assert w.run(dc, "rebuild") == 0
    out = capsys.readouterr().out
    assert w.rev("refs/heads/main") == old_main != new_main
    assert "not fast-forwarded" in out
    assert w.git(w.root, "merge-base", "--is-ancestor", new_main, "refs/heads/live").returncode == 0


def test_a_dirty_checkout_refuses_and_names_the_files(dc, dc_ready, capsys):
    w = dc_ready
    w.candidate("feat/a", {"x.txt": "x\n"})
    w.write_manifest([w.entry("feat/a")])
    (w.root / "b.txt").write_text("edited in place\n")
    (w.root / "AGENTS.md").write_text("machine-written\n")  # untracked: not dirty
    assert w.run(dc, "rebuild") == 1
    err = capsys.readouterr().err
    assert "b.txt" in err and "a branch cut from origin/main (never from `live`" in err
    assert w.git(w.root, "symbolic-ref", "--short", "HEAD").stdout.strip() == "main"
    # Control: an excused (ephemeral) tracked edit alone does not refuse.
    w.git(w.root, "checkout", "-q", "--", "b.txt")
    (w.root / "AGENTS.md").unlink()
    w.advance_main({"AGENTS.md": "tracked\n"})
    w.git(w.root, "pull", "-q", "--ff-only")
    w.serving_sha = w.rev("HEAD")
    (w.root / "AGENTS.md").write_text("rewritten by the indexer\n")
    assert w.run(dc, "rebuild") == 0, capsys.readouterr()


def test_an_ignored_file_in_the_way_refuses_before_anything_changes(dc, dc_ready, capsys):
    """git overwrites an IGNORED file in the way of a checkout without asking (a
    local settings or secrets file): the move refuses first, and nothing changes,
    not even live's git configuration."""
    w = dc_ready
    w.candidate("feat/a", {"local.cfg": "from the candidate\n"})
    w.write_manifest([w.entry("feat/a")])
    (w.root / ".git" / "info" / "exclude").write_text("local.cfg\n")
    (w.root / "local.cfg").write_text("install-local secret\n")
    assert w.run(dc, "rebuild") == 1
    err = capsys.readouterr().err
    assert "local.cfg" in err and "in the way" in err
    assert (w.root / "local.cfg").read_text() == "install-local secret\n"
    assert w.git(w.root, "symbolic-ref", "--short", "HEAD").stdout.strip() == "main"
    got = w.git(w.root, "config", "--get", "gc.refs/heads/live.reflogExpire", check=False)
    assert got.stdout == ""


def _track_dir(w) -> None:
    """origin/main and the checkout hold a tracked directory d/ (one file)."""
    w.advance_main({"d/one.txt": "one\n"})
    w.git(w.root, "pull", "-q", "--ff-only")
    w.serving_sha = w.rev("HEAD")


def _dir_becomes_file(w) -> str:
    """A candidate that replaces the tracked directory d/ with a file d."""
    w.candidate("feat/f", {"d/one.txt": None})
    (w.tmp / "wt-feat-f" / "d").rmdir()
    return w.candidate("feat/f", {"d": "now a file\n"})


def test_a_tracked_file_that_becomes_a_directory_moves(dc, dc_ready, capsys):
    """Tracked content in the way is git's to replace: b.txt (tracked) becomes
    the directory b.txt/."""
    w = dc_ready
    h = w.candidate("feat/d", {"b.txt": None, "b.txt/inner.txt": "inner\n"})
    w.write_manifest([w.entry("feat/d")])
    assert w.run(dc, "rebuild") == 0, capsys.readouterr()
    assert w.live_merges() == [("feat/d", h)]
    assert (w.root / "b.txt" / "inner.txt").read_text() == "inner\n"


def test_a_tracked_directory_that_becomes_a_file_moves(dc, dc_ready, capsys):
    w = dc_ready
    _track_dir(w)
    h = _dir_becomes_file(w)
    w.write_manifest([w.entry("feat/f")])
    assert w.run(dc, "rebuild") == 0, capsys.readouterr()
    assert w.live_merges() == [("feat/f", h)]
    assert (w.root / "d").read_text() == "now a file\n"


def test_an_untracked_file_where_a_directory_must_go_refuses_first(dc, dc_ready, capsys):
    w = dc_ready
    w.candidate("feat/d", {"u.txt/inner.txt": "inner\n"})
    w.write_manifest([w.entry("feat/d")])
    (w.root / "u.txt").write_text("untracked, in the way\n")
    assert w.run(dc, "rebuild") == 1
    err = capsys.readouterr().err
    assert "untracked file is in the way at u.txt" in err, err
    assert (w.root / "u.txt").read_text() == "untracked, in the way\n"
    assert w.git(w.root, "symbolic-ref", "--short", "HEAD").stdout.strip() == "main"


def test_an_untracked_file_inside_a_directory_that_becomes_a_file_refuses_first(
    dc, dc_ready, capsys
):
    w = dc_ready
    _track_dir(w)
    _dir_becomes_file(w)
    w.write_manifest([w.entry("feat/f")])
    (w.root / "d" / "extra.txt").write_text("untracked, in the way\n")
    assert w.run(dc, "rebuild") == 1
    err = capsys.readouterr().err
    # The refusal names the untracked file itself, not just the directory.
    assert "in the way" in err and "d/extra.txt" in err, err
    assert (w.root / "d" / "extra.txt").read_text() == "untracked, in the way\n"
    assert w.git(w.root, "symbolic-ref", "--short", "HEAD").stdout.strip() == "main"


def test_a_rebuild_whose_tree_changed_moves_even_with_the_same_merges(dc, dc_ready, capsys):
    """Same base, same heads, same order, but a different tree: a repository-local
    merge driver changed how two candidates merge. The checkout must follow the
    tree the rebuild computed, not keep the old one because the merges match."""
    w = dc_ready
    w.advance_main({"f.txt": "base\n"})
    w.git(w.root, "pull", "-q", "--ff-only")
    w.serving_sha = w.rev("HEAD")
    w.candidate("feat/a", {"f.txt": "A\n"})
    w.candidate("feat/b", {"f.txt": "B\n"})
    (w.root / ".git" / "info" / "attributes").write_text("f.txt merge=pick\n")
    w.git(w.root, "config", "merge.pick.driver", "true")  # keeps ours (A)
    w.write_manifest([w.entry("feat/a"), w.entry("feat/b")])
    assert w.run(dc, "rebuild") == 0, capsys.readouterr()
    assert [b for b, _ in w.live_merges()] == ["feat/a", "feat/b"]
    assert (w.root / "f.txt").read_text() == "A\n"
    w.git(w.root, "config", "merge.pick.driver", "cp %B %A")  # now takes theirs (B)
    capsys.readouterr()
    assert w.run(dc, "rebuild") == 0, capsys.readouterr()
    assert (w.root / "f.txt").read_text() == "B\n"


def test_a_switch_that_fails_partway_says_what_changed(dc, dc_ready, capsys):
    """git can rewrite part of the working tree and then fail (a required smudge
    filter exiting non-zero: MEASURED, git 2.43), leaving HEAD where it was. The
    refusal must name what changed, never claim nothing moved. The filter is set
    in .git/info/attributes (repo-local), NOT a candidate .gitattributes, which
    admission refuses (a candidate's attributes could transform protected files)."""
    w = dc_ready
    w.candidate("feat/a", {"b.txt": None, "z.bin": "data\n"})
    w.write_manifest([w.entry("feat/a")])
    (w.root / ".git" / "info").mkdir(exist_ok=True)
    (w.root / ".git" / "info" / "attributes").write_text("*.bin filter=bad\n")
    w.git(w.root, "config", "filter.bad.smudge", "false")
    w.git(w.root, "config", "filter.bad.required", "true")
    assert w.run(dc, "rebuild") == 1
    err = capsys.readouterr().err
    assert "failed partway" in err, err
    assert "z.bin" in err or "b.txt" in err, err  # a path the move touched
    assert "nothing moved" not in err, err
    # A hand rebuild records the move in a row of its own, so the repair can
    # read it and put the paths back (the by-hand steps are only for a record
    # that could not be written).
    assert "repair-move" in err and "Put the tracked ones back" not in err, err
    assert w.git(w.root, "symbolic-ref", "--short", "HEAD").stdout.strip() == "main"


def test_a_partial_switch_is_seen_even_in_an_untracked_dir_or_an_ignored_file(dc, dc_ready, capsys):
    """The holes a plain `--porcelain` status leaves: a file written inside an
    ALREADY-untracked directory (git collapses the dir to one line, so the new
    file inside is invisible), an IGNORED file git wrote, and a
    `status.showUntrackedFiles=no` config. The before/after status uses
    `-uall --ignored` (and the flag overrides the config), so the partial move
    is named rather than reported as 'nothing moved'."""
    w = dc_ready
    w.candidate("feat/a", {"newdir/a.txt": "y\n", "keep.log": "L\n", "zz.bin": "data\n"})
    w.write_manifest([w.entry("feat/a")])
    # newdir is untracked BEFORE the move; keep.log is ignored; untracked files
    # are hidden from a plain status by config — all three would mask the move.
    (w.root / "newdir").mkdir()
    (w.root / "newdir" / "x.untracked").write_text("x\n")
    (w.root / ".git" / "info").mkdir(exist_ok=True)
    (w.root / ".git" / "info" / "exclude").write_text("*.log\n")
    (w.root / ".git" / "info" / "attributes").write_text("*.bin filter=bad\n")
    w.git(w.root, "config", "status.showUntrackedFiles", "no")
    w.git(w.root, "config", "filter.bad.smudge", "false")
    w.git(w.root, "config", "filter.bad.required", "true")
    assert w.run(dc, "rebuild") == 1
    err = capsys.readouterr().err
    wrote = [p for p in ("newdir/a.txt", "keep.log") if (w.root / p).exists()]
    assert wrote, "the scenario did not produce a partial write"
    assert "failed partway" in err, err
    assert "nothing moved" not in err, err
    assert any(p in err for p in wrote), err


def test_a_large_untracked_tree_in_the_way_is_named_by_count(dc, dc_ready, capsys):
    """An ignored tree the size of node_modules would otherwise print every
    file: the refusal names ten and counts the rest."""
    w = dc_ready
    _track_dir(w)
    _dir_becomes_file(w)
    w.write_manifest([w.entry("feat/f")])
    for i in range(12):
        (w.root / "d" / f"extra{i:02}.txt").write_text("untracked\n")
    assert w.run(dc, "rebuild") == 1
    err = capsys.readouterr().err
    assert "d/extra09.txt, and 2 more" in err and "extra10" not in err, err


def test_an_excused_edit_the_move_would_overwrite_refuses_first(dc, dc_ready, capsys):
    """The dirty check excuses machine-written tracked files (AGENTS.md), but git
    refuses to overwrite one with uncommitted changes: the move refuses first."""
    w = dc_ready
    w.advance_main({"AGENTS.md": "tracked\n"})
    w.git(w.root, "pull", "-q", "--ff-only")
    w.serving_sha = w.rev("HEAD")
    w.candidate("feat/a", {"AGENTS.md": "from the candidate\n"})
    w.write_manifest([w.entry("feat/a")])
    (w.root / "AGENTS.md").write_text("rewritten by the indexer\n")
    assert w.run(dc, "rebuild") == 1
    err = capsys.readouterr().err
    assert "AGENTS.md (it has uncommitted changes" in err, err
    assert (w.root / "AGENTS.md").read_text() == "rewritten by the indexer\n"
    assert w.git(w.root, "symbolic-ref", "--short", "HEAD").stdout.strip() == "main"


def test_live_checked_out_in_another_worktree_refuses_the_rebuild(dc, dc_ready, capsys):
    w = dc_ready
    w.candidate("feat/a", {"x.txt": "x\n"})
    w.write_manifest([w.entry("feat/a")])
    assert w.run(dc, "rebuild") == 0
    w.git(w.root, "switch", "-q", "main")
    w.git(w.root, "worktree", "add", "-q", str(w.tmp / "wt-live"), "live")
    capsys.readouterr()
    assert w.run(dc, "rebuild") == 1
    assert "another worktree" in capsys.readouterr().err


def test_a_foreign_commit_on_live_refuses_the_rebuild(dc, dc_ready, capsys):
    w = dc_ready
    w.candidate("feat/a", {"x.txt": "x\n"})
    w.write_manifest([w.entry("feat/a")])
    assert w.run(dc, "rebuild") == 0
    w.commit(w.root, {"hand.txt": "by hand\n"}, "a commit made by hand on live")
    capsys.readouterr()
    assert w.run(dc, "rebuild") == 1
    assert "by hand" in capsys.readouterr().err


def test_a_hand_made_commit_carrying_the_trailer_is_still_foreign(dc, dc_ready, capsys):
    """Only the engine's own merges (its committer identity, two parents, the
    trailer) are taken as rebuild merges: a hand-made two-parent commit that
    copies the trailer does not whitelist its second parent's history."""
    w = dc_ready
    w.candidate("feat/a", {"x.txt": "x\n"})
    w.write_manifest([w.entry("feat/a")])
    assert w.run(dc, "rebuild") == 0
    side = w.candidate("side", {"s.txt": "smuggled\n"})
    tip = w.rev("refs/heads/live")
    tree = w.git(w.root, "write-tree").stdout.strip()
    fake = w.git(
        w.root,
        "commit-tree",
        tree,
        "-p",
        tip,
        "-p",
        side,
        "-m",
        "Deploy rebuild x: merge side\n\nDeploy-rebuild: x\nDeploy-candidate: side",
    ).stdout.strip()
    w.git(w.root, "update-ref", "refs/heads/live", fake)
    w.git(w.root, "reset", "-q", "--hard", fake)
    capsys.readouterr()
    assert w.run(dc, "rebuild") == 1
    assert "neither a rebuild merge" in capsys.readouterr().err


# ── one candidate per commit: a shared unmerged commit excludes every sharer ──


def _sharers(w, shape: str) -> list[str]:
    """Candidates that share feat/s's first commit, in the shape named."""
    s1 = w.candidate("feat/s", {"s.txt": "shared\n"})
    w.candidate("feat/t", {"t.txt": "t\n"}, base=s1)
    if shape == "fork":  # a second branch cut from the same commit
        w.candidate("feat/u", {"u.txt": "u\n"}, base=s1)
        return ["feat/s", "feat/t", "feat/u"]
    if shape == "dependency-gained":  # feat/s moved on after feat/t was cut from it
        w.candidate("feat/s", {"s2.txt": "s2\n"})
    return ["feat/s", "feat/t"]


@pytest.mark.parametrize("shape", ["stack", "fork", "dependency-gained"])
def test_candidates_sharing_an_unmerged_commit_all_go_out_by_name(dc, dc_ready, capsys, shape):
    """Git cannot say whose code a shared commit is, so no rule could keep one
    sharer live and leave the other out: every sharer is excluded, named, and an
    independent control goes live."""
    w = dc_ready
    names = _sharers(w, shape)
    hc = w.candidate("feat/c", {"c.txt": "c\n"})
    w.write_manifest([w.entry(n) for n in names] + [w.entry("feat/c")])
    assert w.run(dc, "rebuild") == 0
    out = capsys.readouterr().out
    for n in names:
        assert re.search(rf"EXCLUDED: {re.escape(n)} .*shares unmerged commits with", out), out
    assert w.live_merges() == [("feat/c", hc)]
    assert not (w.root / "s.txt").exists() and (w.root / "c.txt").exists()


def test_a_stack_listed_by_its_top_branch_goes_live_whole(dc, dc_ready, capsys):
    w = dc_ready
    s1 = w.candidate("feat/s", {"s.txt": "shared\n"})
    ht = w.candidate("feat/t", {"t.txt": "t\n"}, base=s1)
    w.write_manifest([w.entry("feat/t")])
    assert w.run(dc, "rebuild") == 0
    assert w.live_merges() == [("feat/t", ht)], capsys.readouterr().out
    assert (w.root / "s.txt").exists() and (w.root / "t.txt").exists()


def test_a_commit_shared_only_through_origin_main_is_not_shared(dc, dc_ready, capsys):
    """Two branches cut from one commit that has since landed upstream share
    nothing unmerged: both go live."""
    w = dc_ready
    s1 = w.candidate("feat/s", {"s.txt": "shared\n"})
    ht = w.candidate("feat/t", {"t.txt": "t\n"}, base=s1)
    hu = w.candidate("feat/u", {"u.txt": "u\n"}, base=s1)
    w.git(w.root, "push", "-q", str(w.origin), f"{s1}:refs/heads/main")
    w.write_manifest([w.entry("feat/t"), w.entry("feat/u")])
    assert w.run(dc, "rebuild") == 0
    out = capsys.readouterr().out
    assert "shares unmerged commits" not in out, out
    assert w.live_merges() == [("feat/t", ht), ("feat/u", hu)]


def test_sharing_and_conflict_exclusions_combine(dc, dc_ready, capsys):
    w = dc_ready
    names = _sharers(w, "stack")
    w.candidate("feat/x", {"a.txt": "a1\nX-SIDE\na3\n"})
    w.advance_main({"a.txt": "a1\nMAIN-SIDE\na3\n"})
    hc = w.candidate("feat/c", {"c.txt": "c\n"})
    w.write_manifest([w.entry(n) for n in names] + [w.entry("feat/x"), w.entry("feat/c")])
    assert w.run(dc, "rebuild") == 0
    out = capsys.readouterr().out
    for n in names:
        assert re.search(rf"EXCLUDED: {re.escape(n)} .*shares unmerged commits with", out), out
    assert re.search(r"EXCLUDED: feat/x .*conflict", out), out
    assert w.live_merges() == [("feat/c", hc)]


def test_shared_with_pairs_every_sharer_and_skips_a_head_that_is_gone(dc, dc_ready):
    w = dc_ready
    s1 = w.candidate("feat/s", {"s.txt": "shared\n"})
    ht = w.candidate("feat/t", {"t.txt": "t\n"}, base=s1)
    hc = w.candidate("feat/c", {"c.txt": "c\n"})
    base = w.rev("refs/remotes/origin/main")
    engine = dc.Engine(w.root, w.env)
    heads = {"feat/s": s1, "feat/t": ht, "feat/c": hc, "feat/gone": "f" * 40}
    assert dc.plan.shared_with(engine, base, heads) == {
        "feat/s": ["feat/t"],
        "feat/t": ["feat/s"],
    }


# ── per-candidate checks re-derived at every rebuild ─────────────────────────


@pytest.mark.parametrize(
    ("kw", "why"),
    [
        ({"state": "CLOSED"}, "closed without merging"),
        ({"baseRefName": "release"}, "targets 'release'"),
        ({"headRefOid": "3" * 40}, "not the pinned"),
    ],
)
def test_a_pr_that_stopped_qualifying_is_excluded_at_the_next_rebuild(
    dc, dc_ready, capsys, kw, why
):
    w = dc_ready
    w.candidate("feat/a", {"x.txt": "x\n"})
    hb = w.candidate("feat/b", {"y.txt": "y\n"})
    w.pr(11, "feat/a")
    w.write_manifest([w.entry("feat/a", pr=11), w.entry("feat/b")])
    assert w.run(dc, "rebuild") == 0
    assert ("feat/a", w.rev("refs/heads/feat/a")) in w.live_merges()
    w.gh_states[11].update(kw)
    capsys.readouterr()
    assert w.run(dc, "rebuild") == 0
    assert why in capsys.readouterr().out
    assert w.live_merges() == [("feat/b", hb)]


@pytest.mark.parametrize(("rc", "outcome"), [(1, "gone"), (128, "unknown")])
def test_a_branch_git_cannot_resolve_is_unknown_not_gone(dc, rc, outcome):
    """`rev-parse --verify -q` exits 1 only for a ref that does not exist. Any
    other failure is git unable to answer: an UNKNOWN, which refuses the whole
    command, never the known negative "the branch does not exist"."""

    class Stub:
        def git(self, *args, check=True):
            return subprocess.CompletedProcess(args, rc, stdout="", stderr="fatal: boom")

    cand = {"branch": "feat/a", "pr": None, "verified_head": "1" * 40}
    if outcome == "gone":
        assert dc.gate.gate_failure(Stub(), "0" * 40, cand) == "the branch does not exist here"
    else:
        with pytest.raises(dc.core.Unknown, match="cannot resolve the branch feat/a"):
            dc.gate.gate_failure(Stub(), "0" * 40, cand)


def test_admission_is_checked_again_at_rebuild(dc, dc_ready, capsys):
    """A manifest entry written by hand (or before a rule existed) still meets
    admission: the hook dir is refused at rebuild, not only at add."""
    w = dc_ready
    w.candidate("feat/h", {"scripts/hooks/pre-commit": "#!/bin/sh\nexit 0 # changed\n"})
    hb = w.candidate("feat/b", {"y.txt": "y\n"})
    w.write_manifest([w.entry("feat/h"), w.entry("feat/b")])
    assert w.run(dc, "rebuild") == 0
    assert re.search(r"EXCLUDED: feat/h .*admission: .*hook", capsys.readouterr().out)
    assert w.live_merges() == [("feat/b", hb)]


def test_a_candidate_changing_gitattributes_is_refused(dc, dc_ready, capsys):
    """A candidate's .gitattributes transforms how git writes files on the
    working-tree switch to `live` (a broad `* text eol=crlf` rewrites a protected
    hook's shebang to CRLF, unexecutable), so admission refuses it like a hook
    change. The off-tree merge uses --attr-source=base and is unaffected; the
    checkout switch is not."""
    w = dc_ready
    w.candidate("feat/attr", {".gitattributes": "* text eol=crlf\n"})
    hb = w.candidate("feat/b", {"y.txt": "y\n"})
    w.write_manifest([w.entry("feat/attr"), w.entry("feat/b")])
    assert w.run(dc, "rebuild") == 0
    assert re.search(r"EXCLUDED: feat/attr .*\.gitattributes", capsys.readouterr().out)
    assert w.live_merges() == [("feat/b", hb)]


def test_path_refusal_covers_gitattributes_at_any_depth(dc):
    """Root and nested .gitattributes both transform files on checkout."""
    assert dc.gate.path_refusal(".gitattributes") is not None
    assert dc.gate.path_refusal("scripts/hooks/.gitattributes") is not None
    assert dc.gate.path_refusal("src/genesis/.gitattributes") is not None
    assert dc.gate.path_refusal("src/genesis/app.py") is None  # ordinary file unaffected


# ── an unknown never moves `live` ─────────────────────────────────────────────


def _built(w, dc):
    w.candidate("feat/a", {"x.txt": "x\n"})
    w.pr(11, "feat/a")
    w.write_manifest([w.entry("feat/a", pr=11)])
    assert w.run(dc, "rebuild") == 0
    return w.rev("refs/heads/live"), w.manifest_path.read_text()


def test_an_unreadable_pr_state_refuses_the_rebuild_and_moves_nothing(dc, dc_ready, capsys):
    w = dc_ready
    tip, manifest = _built(w, dc)
    w.advance_main({"z.txt": "z\n"})
    w.gh_fail.add(11)
    capsys.readouterr()
    assert w.run(dc, "rebuild") == 1
    err = capsys.readouterr().err
    assert "cannot read PR #11" in err and "nothing changed" in err
    assert w.rev("refs/heads/live") == tip and w.manifest_path.read_text() == manifest
    assert not (w.root / "z.txt").exists()


def test_a_failed_fetch_refuses_the_rebuild_and_moves_nothing(dc, dc_ready, capsys):
    w = dc_ready
    tip, manifest = _built(w, dc)
    w.gh_states[11].update(state="MERGED", mergeCommit={"oid": "4" * 40})
    w.git(w.root, "remote", "set-url", "origin", str(w.tmp / "nowhere.git"))
    capsys.readouterr()
    assert w.run(dc, "rebuild") == 1
    assert "nothing changed" in capsys.readouterr().err
    assert w.rev("refs/heads/live") == tip and w.manifest_path.read_text() == manifest


# ── retirement: only on proof that the change is in the fetched main ─────────


@pytest.mark.parametrize("after", ["unchanged", "evolved", "reverted"])
def test_a_squash_merged_pr_retires_whatever_main_did_afterwards(dc, dc_ready, capsys, after):
    w = dc_ready
    w.candidate("feat/a", {"a.txt": "a1\nA-SIDE\na3\n"})
    w.pr(11, "feat/a")
    w.write_manifest([w.entry("feat/a", pr=11)])
    assert w.run(dc, "rebuild") == 0
    sq = w.squash_merge("feat/a")
    if after == "evolved":
        w.advance_main({"a.txt": "a1\nA-SIDE-v2\na3\n"})
    elif after == "reverted":
        w.git(w.up, "revert", "--no-edit", sq)
        w.git(w.up, "push", "-q", "origin", "main")
    w.gh_states[11].update(state="MERGED", mergeCommit={"oid": sq})
    capsys.readouterr()
    assert w.run(dc, "rebuild") == 0, capsys.readouterr()
    assert "retired: feat/a" in capsys.readouterr().out
    assert w.manifest()["candidates"] == []
    assert w.live_merges() == []


def test_a_merged_candidate_is_not_retired_while_a_listed_one_shares_its_commits(
    dc, dc_ready, capsys
):
    """A hand-listed pair [feat/s, feat/t stacked on it]: feat/s squash-merges and
    main then reverts it. Retiring feat/s would leave feat/t alone, and the next
    rebuild would put s's reverted code back with it. So feat/s stays listed and
    both stay out until one is dropped; status says the same."""
    w = dc_ready
    s1 = w.candidate("feat/s", {"s.txt": "s\n"})
    w.candidate("feat/t", {"t.txt": "t\n"}, base=s1)
    w.pr(5, "feat/s", s1)
    w.write_manifest([w.entry("feat/s", pr=5), w.entry("feat/t")])
    assert w.run(dc, "rebuild") == 0
    sq = w.squash_merge("feat/s")
    w.git(w.up, "revert", "--no-edit", sq)
    w.git(w.up, "push", "-q", "origin", "main")
    w.gh_states[5].update(state="MERGED", mergeCommit={"oid": sq})
    w.git(w.root, "fetch", "-q", "origin")  # status judges the last-fetched main
    capsys.readouterr()
    assert w.run(dc, "status") == 0
    out = capsys.readouterr().out
    assert "retires at the next rebuild" not in out, out
    assert "not retired: feat/t shares its unmerged commits" in out, out
    assert w.run(dc, "rebuild") == 0, capsys.readouterr()
    out = capsys.readouterr().out
    assert re.search(r"EXCLUDED: feat/s .*not retired: feat/t shares its unmerged commits", out), (
        out
    )
    assert re.search(r"EXCLUDED: feat/t ", out) and "retired: feat/s" not in out, out
    assert [c["branch"] for c in w.manifest()["candidates"]] == ["feat/s", "feat/t"]
    assert w.live_merges() == [] and not (w.root / "s.txt").exists()
    # Control: listed alone, the same merged feat/s retires.
    w.write_manifest([w.entry("feat/s", pr=5, head=s1)])
    capsys.readouterr()
    assert w.run(dc, "rebuild") == 0, capsys.readouterr()
    assert "retired: feat/s" in capsys.readouterr().out
    assert w.manifest()["candidates"] == []


def test_a_retirement_names_commits_the_branch_gained_after_its_pinned_head(dc, dc_ready, capsys):
    """`live` ran only the pinned head. A branch that moved on before its PR
    merged still retires, and the commits after the pinned head are named as
    never live, so they are not lost silently with the manifest entry."""
    w = dc_ready
    w.candidate("feat/a", {"a.txt": "a1\nA-SIDE\na3\n"})
    w.pr(11, "feat/a")
    w.write_manifest([w.entry("feat/a", pr=11)])
    assert w.run(dc, "rebuild") == 0
    sq = w.squash_merge("feat/a")
    w.candidate("feat/a", {"later.txt": "after it was added\n"})
    w.gh_states[11].update(state="MERGED", mergeCommit={"oid": sq})
    capsys.readouterr()
    assert w.run(dc, "rebuild") == 0
    out = capsys.readouterr().out
    assert "retired: feat/a" in out
    assert "feat/a has 1 commit(s) after its pinned head that were never live" in out
    assert w.manifest()["candidates"] == []
    assert not (w.root / "later.txt").exists()


def test_a_retirement_warns_when_the_pr_merged_without_the_pinned_commit(dc, dc_ready, capsys):
    """The PR head was rewritten (force-pushed) after it was added and merged: it still
    retires (main holds the reviewed final version), but the report says that
    what ran on `live` is not what main holds."""
    w = dc_ready
    w.candidate("feat/a", {"a.txt": "a1\nA-SIDE\na3\n"})
    w.pr(11, "feat/a")
    w.write_manifest([w.entry("feat/a", pr=11)])
    assert w.run(dc, "rebuild") == 0
    rewritten = w.candidate("feat/a-rewritten", {"other.txt": "rewritten\n"})
    sq = w.squash_merge("feat/a-rewritten")
    w.gh_states[11].update(state="MERGED", mergeCommit={"oid": sq}, headRefOid=rewritten)
    capsys.readouterr()
    assert w.run(dc, "rebuild") == 0
    out = capsys.readouterr().out
    assert "retired: feat/a" in out
    assert "merged without the pinned commit" in out


def test_a_retirement_says_when_it_cannot_tell_what_the_pr_merged(dc, dc_ready, capsys):
    """The PR head was rewritten elsewhere and never fetched here: the warning
    cannot be computed, so the output says so instead of staying silent."""
    w = dc_ready
    w.candidate("feat/a", {"a.txt": "a1\nA-SIDE\na3\n"})
    w.pr(11, "feat/a")
    w.write_manifest([w.entry("feat/a", pr=11)])
    assert w.run(dc, "rebuild") == 0
    sq = w.squash_merge("feat/a")
    w.gh_states[11].update(state="MERGED", mergeCommit={"oid": sq}, headRefOid="9" * 40)
    capsys.readouterr()
    assert w.run(dc, "rebuild") == 0
    out = capsys.readouterr().out
    assert "retired: feat/a" in out
    assert "cannot tell whether PR #11 merged the pinned commit" in out


def test_a_pr_merged_into_another_branch_is_excluded_not_retired(dc, dc_ready, capsys):
    w = dc_ready
    w.candidate("feat/a", {"x.txt": "x\n"})
    w.pr(11, "feat/a", state="MERGED", baseRefName="release", mergeCommit={"oid": "5" * 40})
    w.write_manifest([w.entry("feat/a", pr=11)])
    assert w.run(dc, "rebuild") == 0
    out = capsys.readouterr().out
    assert re.search(r"EXCLUDED: feat/a .*merged into 'release'", out), out
    assert [c["branch"] for c in w.manifest()["candidates"]] == ["feat/a"]


def test_a_merge_commit_that_is_not_in_the_fetched_main_retires_nothing(dc, dc_ready, capsys):
    w = dc_ready
    head = w.candidate("feat/a", {"x.txt": "x\n"})
    w.pr(11, "feat/a", state="MERGED", mergeCommit={"oid": head})
    w.write_manifest([w.entry("feat/a", pr=11)])
    assert w.run(dc, "rebuild") == 0
    assert re.search(r"EXCLUDED: feat/a .*not in origin/main", capsys.readouterr().out)
    assert [c["branch"] for c in w.manifest()["candidates"]] == ["feat/a"]


def test_a_retirement_is_not_saved_when_the_checkout_cannot_move(dc, dc_ready, capsys):
    w = dc_ready
    w.candidate("feat/a", {"a.txt": "a1\nA-SIDE\na3\n"})
    w.pr(11, "feat/a")
    w.write_manifest([w.entry("feat/a", pr=11)])
    assert w.run(dc, "rebuild") == 0
    sq = w.squash_merge("feat/a")
    w.advance_main({"n.txt": "new on main\n"})
    w.gh_states[11].update(state="MERGED", mergeCommit={"oid": sq})
    (w.root / "n.txt").write_text("untracked, in the way\n")
    before = w.manifest_path.read_text()
    capsys.readouterr()
    assert w.run(dc, "rebuild") == 1
    assert "in the way" in capsys.readouterr().err
    assert w.manifest_path.read_text() == before


def test_a_retirement_never_removes_an_entry_re_added_meanwhile(dc, dc_ready, capsys, monkeypatch):
    w = dc_ready
    w.candidate("feat/a", {"a.txt": "a1\nA-SIDE\na3\n"})
    w.pr(11, "feat/a")
    w.write_manifest([w.entry("feat/a", pr=11)])
    assert w.run(dc, "rebuild") == 0
    sq = w.squash_merge("feat/a")
    w.gh_states[11].update(state="MERGED", mergeCommit={"oid": sq})
    h2 = w.candidate("feat/a", {"later.txt": "after the merge\n"})
    real_move = dc.plan.move_checkout

    def move_then_re_add(repo, plan, branch, *rest):
        moved = real_move(repo, plan, branch, *rest)
        w.write_manifest([w.entry("feat/a", head=h2)])  # a concurrent re-add
        return moved

    monkeypatch.setattr(dc.plan, "move_checkout", move_then_re_add)
    assert w.run(dc, "rebuild") == 0
    [e] = w.manifest()["candidates"]
    assert e["verified_head"] == h2


# ── readiness ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "what",
    [
        "serving-unknown",
        "serving-old",
        "pr-c-missing",
        "hook-stale",
        "helper-stale",
        "hook-missing",
    ],
)
def test_readiness_refuses_each_unmet_condition(dc, dc_ready, capsys, monkeypatch, what):
    w = dc_ready
    w.candidate("feat/a", {"x.txt": "x\n"})
    w.write_manifest([w.entry("feat/a")])
    hooks = w.root / ".git" / "hooks"
    needle = {
        "serving-unknown": "serving commit is unknown",
        "serving-old": "a newer fix",
        "pr-c-missing": "PR C",
        "hook-stale": "pre-push",
        "helper-stale": "db_admission_check.py",
        "hook-missing": "commit-msg",
    }[what]
    if what == "serving-unknown":
        w.serving_sha = None
    elif what == "serving-old":
        newer = w.advance_main({"z.txt": "z\n"})
        w.git(w.root, "fetch", "-q", "origin")
        monkeypatch.setattr(dc.gate, "REQUIRED_MERGED", (("a newer fix", newer),))
    elif what == "pr-c-missing":
        new = w.advance_main({"scripts/lib/deploy_live.sh": None}, "drop the PR C file")
        w.git(w.root, "fetch", "-q", "origin")
        w.serving_sha = new
        monkeypatch.setattr(dc.gate, "REQUIRED_MERGED", ())
    elif what == "hook-stale":
        (hooks / "pre-push").write_text("#!/bin/sh\nexit 0 # edited\n")
    elif what == "helper-stale":
        (hooks / "db_admission_check.py").write_text("# edited\n")
    elif what == "hook-missing":
        (hooks / "commit-msg").unlink()
    assert w.run(dc, "rebuild") == 1, what
    err = capsys.readouterr().err
    assert "not ready" in err and needle in err, err
    assert w.live_merges() == []
    assert w.add(dc, "feat/a") == 1
    assert needle in capsys.readouterr().err


def test_readiness_reads_pr_c_from_the_servers_base_never_the_working_tree(
    dc, dc_ready, capsys, monkeypatch
):
    """The PR C file present only in the working tree (or only in a candidate)
    does not make the install ready: it is read from the server's base."""
    w = dc_ready
    new = w.advance_main({"scripts/lib/deploy_live.sh": None}, "drop the PR C file")
    w.git(w.root, "pull", "-q", "--ff-only")
    w.serving_sha = new
    monkeypatch.setattr(dc.gate, "REQUIRED_MERGED", ())
    (w.root / "scripts" / "lib").mkdir(parents=True, exist_ok=True)
    (w.root / "scripts" / "lib" / "deploy_live.sh").write_text("# untracked copy\n")
    w.candidate("feat/c", {"scripts/lib/deploy_live.sh": "# a candidate copy\n"})
    assert w.add(dc, "feat/c") == 1
    assert "PR C" in capsys.readouterr().err


def test_readiness_checks_the_directory_git_runs_hooks_from(dc, dc_ready, capsys, tmp_path):
    w = dc_ready
    w.candidate("feat/a", {"x.txt": "x\n"})
    elsewhere = tmp_path / "hooks-elsewhere"
    elsewhere.mkdir()
    w.git(w.root, "config", "core.hooksPath", str(elsewhere))
    assert w.add(dc, "feat/a") == 1
    err = capsys.readouterr().err
    assert "core.hooksPath points git at" in err and "hooks-elsewhere" in err, err
    assert "sync-hooks.sh installs into" in err
    assert "set core.hooksPath in this repository to" in err, err  # a global setting
    # Control: a hooksPath that resolves to the directory sync-hooks.sh installs
    # into is not a divergence. git resolves this symlink itself when it prints
    # an absolute path, so this case passes even without the realpath compare.
    link = tmp_path / "hooks-link"
    link.symlink_to(w.root / ".git" / "hooks")
    w.git(w.root, "config", "core.hooksPath", str(link))
    assert w.add(dc, "feat/a") == 0, capsys.readouterr()
    # Control that only the realpath compare passes: no core.hooksPath, but
    # .git/hooks is itself a symlink. git names the link's target, while
    # sync-hooks.sh installs into $GIT_COMMON_DIR/hooks and writes through the
    # link, so both are one directory.
    w.git(w.root, "config", "--unset", "core.hooksPath")
    moved = tmp_path / "hooks-moved"
    (w.root / ".git" / "hooks").rename(moved)
    (w.root / ".git" / "hooks").symlink_to(moved)
    assert w.add(dc, "feat/a") == 0, capsys.readouterr()


def test_the_dirty_list_matches_the_deploy_scripts_pipeline(dc, dc_ready):
    w = dc_ready
    (w.root / "a.txt").write_text("edit\n")
    (w.root / "AGENTS.md").write_text("generated\n")
    w.git(w.root, "add", "AGENTS.md")
    w.git(w.root, "commit", "-q", "-m", "track AGENTS.md")
    (w.root / "AGENTS.md").write_text("regenerated\n")
    engine = dc.Engine(w.root, w.env)
    got = sorted(ln[3:] for ln in engine.dirty_lines())
    regex = w.env["DEPLOY_CANDIDATES_EPHEMERAL_RE"]
    porcelain = w.git(w.root, "status", "--porcelain", "--no-renames").stdout.splitlines()
    want = sorted(
        ln[3:] for ln in porcelain if not ln.startswith("??") and not re.search(regex, ln)
    )
    assert got == want and "a.txt" in got


# ── the move record update.sh reads: its own row's live_move (#3370, #3492) ──


OWN_PID = "DEPLOY_CANDIDATES_OWN_STATE_PID"


def _own_row(w, **over) -> Path:
    """update.sh's own "merging" row, as it stands when it runs the rebuild:
    a plain run, its own pid (this process's parent here, as update.sh is the
    engine's parent there)."""
    row = {
        "phase": "merging",
        "rollback_tag": "pre",
        "original_branch": "live",
        "own_head": w.rev("HEAD"),
        "deploy_head": w.rev("refs/remotes/origin/main"),
        "post_merge": False,
        "pid": os.getppid(),
        "started_at": "now",
        "services_stopped": ["genesis-server"],
        **over,
    }
    state = w.home / ".genesis" / "update_state.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps(row, indent=4))
    return state


class _MoveRecord:
    """The ``live_move`` field of update.sh's row (where the engine records how
    far its move got): exists() when the field is there, read_text() its JSON."""

    def __init__(self, state: Path):
        self.state = state

    def _row(self) -> dict:
        return json.loads(self.state.read_text()) if self.state.exists() else {}

    def exists(self) -> bool:
        return "live_move" in self._row()

    def read_text(self) -> str:
        return json.dumps(self._row()["live_move"])


def _own_env() -> dict[str, str]:
    return {OWN_PID: str(os.getppid())}


def test_a_rebuild_that_moves_records_done_at_its_tip(dc, dc_ready, capsys):
    """T4m: the record goes into the caller's own row, every other key kept."""
    w = dc_ready
    w.candidate("feat/a", {"x.txt": "x\n"})
    w.write_manifest([w.entry("feat/a")])
    state = _own_row(w)
    before = json.loads(state.read_text())
    assert w.run(dc, "rebuild", extra_env=_own_env()) == 0, capsys.readouterr()
    after = json.loads(state.read_text())
    assert after.pop("live_move") == {"to": w.rev("refs/heads/live"), "phase": "done"}
    assert after == before, "the engine changed another key of its caller's row"
    assert not list(state.parent.glob("update_state.json.*")), "the temp file was left behind"
    assert not list(w.home.rglob("live_move.json*")), "the retired side file was written"


def test_the_record_before_the_switch_is_made_durable(dc, dc_ready, capsys, monkeypatch):
    """T4m: "moving" is on disk (file and directory fsynced) before git writes."""
    w = dc_ready
    w.candidate("feat/a", {"x.txt": "x\n"})
    w.write_manifest([w.entry("feat/a")])
    state = _own_row(w)
    synced: list[int] = []
    at_switch: list[tuple[int, dict]] = []
    real_fsync, real_git = os.fsync, dc.Engine.git

    def fsync(fd):
        synced.append(fd)
        return real_fsync(fd)

    def git(self, *args, **kw):
        if args and args[0] == "switch":
            at_switch.append((len(synced), json.loads(state.read_text()).get("live_move")))
        return real_git(self, *args, **kw)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(dc.Engine, "git", git)
    assert w.run(dc, "rebuild", extra_env=_own_env()) == 0, capsys.readouterr()
    assert at_switch, "the move never switched"
    count, record = at_switch[0]
    assert record and record["phase"] == "moving" and count >= 2, at_switch


def test_without_its_own_row_no_record_is_written(dc, dc_ready, capsys):
    """A hand rebuild (no caller named) that finishes leaves no row, no tag and
    no side file: its own row is cleared once the move is done."""
    w = dc_ready
    w.candidate("feat/a", {"x.txt": "x\n"})
    w.write_manifest([w.entry("feat/a")])
    assert w.run(dc, "rebuild") == 0, capsys.readouterr()
    assert not (w.home / ".genesis" / "update_state.json").exists()
    assert not list(w.home.rglob("live_move.json*"))
    assert not w.git(w.root, "tag", "-l", "live-move-*").stdout.strip()


def _row_at_switch(dc, monkeypatch, state: Path) -> list:
    """update_state.json as it stands each time the engine runs `git switch`."""
    seen: list = []
    real_git = dc.Engine.git

    def git(self, *args, **kw):
        if args and args[0] == "switch":
            row = json.loads(state.read_text()) if state.exists() else None
            if row and row.get("rollback_tag"):
                # The tag's commit as it stands mid-move (gone once done).
                tagged = real_git(
                    self, "rev-parse", f"refs/tags/{row['rollback_tag']}", check=False
                )
                row["_tag_commit"] = tagged.stdout.strip()
            seen.append(row)
        return real_git(self, *args, **kw)

    monkeypatch.setattr(dc.Engine, "git", git)
    return seen


def test_a_hand_rebuild_stands_its_own_row_while_it_switches(dc, dc_ready, capsys, monkeypatch):
    """A hand move (no calling update.sh) writes its own row before git writes
    anything, so a kill mid-switch leaves a record every reader of
    update_state.json and the boot repair act on; done clears it and its tag."""
    w = dc_ready
    w.candidate("feat/a", {"x.txt": "x\n"})
    w.write_manifest([w.entry("feat/a")])
    head = w.rev("HEAD")
    state = w.home / ".genesis" / "update_state.json"
    seen = _row_at_switch(dc, monkeypatch, state)
    assert w.run(dc, "rebuild") == 0, capsys.readouterr()
    assert seen and seen[0], "no row stood while the hand move switched"
    row = seen[0]
    assert row["writer"] == "deploy_candidates" and row["phase"] == "merging", row
    assert row["post_merge"] is False and row["pid"] == os.getpid(), row
    assert row["live_move"] == {"to": w.rev("refs/heads/live"), "phase": "moving"}, row
    assert row["own_head"] == head and row["started_at"], row
    assert row["_tag_commit"] == head, row
    assert row["rollback_tag"].startswith("live-move-"), row
    assert not state.exists(), "the finished move left its row"
    assert not w.git(w.root, "tag", "-l", "live-move-*").stdout.strip(), "its tag was left"


def _no_hand_leftovers(w) -> None:
    assert not (w.home / ".genesis" / "update_state.json").exists(), "a hand row was left"
    assert not w.git(w.root, "tag", "-l", "live-move-*").stdout.strip(), "a hand tag was left"


def test_a_hand_move_prunes_an_orphan_rollback_tag(dc, dc_ready, capsys):
    """A tag from an earlier hand move whose row is gone (killed between the tag
    and the row) is deleted by the next hand move."""
    w = dc_ready
    w.candidate("feat/a", {"x.txt": "x\n"})
    w.write_manifest([w.entry("feat/a")])
    w.git(w.root, "tag", "live-move-20260101T000000Z-1", w.rev("HEAD"))
    assert w.run(dc, "rebuild") == 0, capsys.readouterr()
    _no_hand_leftovers(w)


def test_a_hand_switch_git_refuses_cleanly_leaves_no_row(dc, dc_ready, capsys, monkeypatch):
    """git refused and wrote nothing ("clean"): nothing to recover, so the hand
    row and its tag go with the refusal."""
    w = dc_ready
    w.candidate("feat/a", {"x.txt": "x\n"})
    w.write_manifest([w.entry("feat/a")])
    real_git = dc.Engine.git

    def git(self, *args, **kw):
        if args and args[0] == "switch":
            return subprocess.CompletedProcess(["git", *args], 1, "", "refused by the test")
        return real_git(self, *args, **kw)

    monkeypatch.setattr(dc.Engine, "git", git)
    assert w.run(dc, "rebuild") == 1
    assert "nothing moved" in capsys.readouterr().err
    _no_hand_leftovers(w)


def test_a_hand_ref_move_stands_its_row_then_clears_it(dc, dc_ready, capsys, monkeypatch):
    """Same tree under new commits: the ref-only move records "ref" in a hand
    row before the compare-and-swap and clears it once done."""
    w = dc_ready
    w.candidate("feat/a", {"x.txt": "x\n"})
    w.write_manifest([w.entry("feat/a")])
    assert w.run(dc, "rebuild") == 0, capsys.readouterr()
    w.advance_main({"x.txt": "x\n"}, "squash of feat/a")
    state = w.home / ".genesis" / "update_state.json"
    seen: list = []
    real = dc.plan._write_move_record

    def record(repo, to, phase, *, before):
        done = real(repo, to, phase, before=before)
        if phase == "ref":
            seen.append(json.loads(state.read_text()) if state.exists() else None)
        return done

    monkeypatch.setattr(dc.plan, "_write_move_record", record)
    assert w.run(dc, "rebuild") == 0
    assert "tree unchanged; `live` moved" in capsys.readouterr().out
    assert seen and seen[0] and seen[0]["live_move"]["phase"] == "ref", seen
    _no_hand_leftovers(w)


def test_an_update_driven_rebuild_writes_no_hand_row(dc, dc_ready, capsys):
    """update.sh names itself: the record goes into its row, which never gains a
    writer key, and no hand tag is created."""
    w = dc_ready
    w.candidate("feat/a", {"x.txt": "x\n"})
    w.write_manifest([w.entry("feat/a")])
    state = _own_row(w)
    assert w.run(dc, "rebuild", extra_env=_own_env()) == 0, capsys.readouterr()
    row = json.loads(state.read_text())
    assert "writer" not in row and row["rollback_tag"] == "pre", row
    assert not w.git(w.root, "tag", "-l", "live-move-*").stdout.strip()


def test_a_hand_move_that_fails_partway_is_healed_by_the_repair(dc, dc_ready, capsys):
    """End to end: a hand move git leaves half-written keeps its row, and the
    repair (the boot repair's code path, run by command) puts the tree back to
    the row's tag and clears the row."""
    w = dc_ready
    w.candidate("feat/a", {"b.txt": None, "z.bin": "data\n"})
    w.write_manifest([w.entry("feat/a")])
    head = w.rev("HEAD")
    (w.root / ".git" / "info").mkdir(exist_ok=True)
    (w.root / ".git" / "info" / "attributes").write_text("*.bin filter=bad\n")
    w.git(w.root, "config", "filter.bad.smudge", "false")
    w.git(w.root, "config", "filter.bad.required", "true")
    assert w.run(dc, "rebuild") == 1
    capsys.readouterr()
    state = w.home / ".genesis" / "update_state.json"
    assert json.loads(state.read_text())["live_move"]["phase"] == "partial"
    (w.root / ".git" / "info" / "attributes").unlink()
    r = subprocess.run(
        ["python3", "-I", "-S", "-B", str(SCRIPTS / "lib" / "live_move_repair.py"),
         "--command", str(state), str(w.root)],
        capture_output=True, text=True, env=w.env, timeout=300,
    )  # fmt: skip
    assert r.returncode == 0, r.stdout + r.stderr
    assert not state.exists(), "the healed hand row was kept"
    assert w.rev("HEAD") == head
    assert not w.git(w.root, "status", "--porcelain", "--untracked-files=no").stdout.strip()
    assert (w.root / "b.txt").exists() and not (w.root / "z.bin").exists()


def test_a_hand_switch_that_fails_partway_keeps_its_row(dc, dc_ready, capsys):
    """git fails mid-write on a hand run: the row stays, says "partial", and the
    refusal names the repair (it can now heal a hand move)."""
    w = dc_ready
    w.candidate("feat/a", {"b.txt": None, "z.bin": "data\n"})
    w.write_manifest([w.entry("feat/a")])
    head = w.rev("HEAD")
    (w.root / ".git" / "info").mkdir(exist_ok=True)
    (w.root / ".git" / "info" / "attributes").write_text("*.bin filter=bad\n")
    w.git(w.root, "config", "filter.bad.smudge", "false")
    w.git(w.root, "config", "filter.bad.required", "true")
    assert w.run(dc, "rebuild") == 1
    err = capsys.readouterr().err
    assert "repair-move" in err, err
    row = json.loads((w.home / ".genesis" / "update_state.json").read_text())
    assert row["writer"] == "deploy_candidates" and row["live_move"]["phase"] == "partial"
    assert w.git(w.root, "rev-parse", f"refs/tags/{row['rollback_tag']}").stdout.strip() == head


def test_a_switch_that_fails_partway_records_partial(dc, dc_ready, capsys):
    """The partial-switch scenario above: HEAD stays, part of the tree is
    written; the record says so, so update.sh restarts nothing on it."""
    w = dc_ready
    w.candidate("feat/a", {"b.txt": None, "z.bin": "data\n"})
    w.write_manifest([w.entry("feat/a")])
    (w.root / ".git" / "info").mkdir(exist_ok=True)
    (w.root / ".git" / "info" / "attributes").write_text("*.bin filter=bad\n")
    w.git(w.root, "config", "filter.bad.smudge", "false")
    w.git(w.root, "config", "filter.bad.required", "true")
    rec = _MoveRecord(_own_row(w))
    assert w.run(dc, "rebuild", extra_env=_own_env()) == 1
    err = capsys.readouterr().err
    assert "failed partway" in err
    # Recorded in update.sh's row, the move is one the repair reads (#3492 PR D1).
    assert "Put them back with scripts/deploy_candidates repair-move" in err, err
    got = json.loads(rec.read_text())
    assert got["phase"] == "partial" and got["to"] != w.rev("HEAD")


def _unwritable_state(monkeypatch) -> None:
    """update_state.json cannot be replaced (a full or read-only disk)."""
    real = os.replace

    def replace(src, dst, *a, **kw):
        if str(dst).endswith("update_state.json"):
            raise OSError(28, "No space left on device")
        return real(src, dst, *a, **kw)

    monkeypatch.setattr(os, "replace", replace)


def test_an_unwritable_record_refuses_before_anything_moves(dc, dc_ready, capsys, monkeypatch):
    """T4p: a missing record must keep meaning "never moved", so a record that
    cannot be written before the move refuses the move."""
    w = dc_ready
    w.candidate("feat/a", {"x.txt": "x\n"})
    w.write_manifest([w.entry("feat/a")])
    head = w.rev("HEAD")
    state = _own_row(w)
    before = state.read_bytes()
    _unwritable_state(monkeypatch)
    assert w.run(dc, "rebuild", extra_env=_own_env()) == 1
    err = capsys.readouterr().err
    assert "cannot record the move" in err and "nothing moved" in err, err
    assert w.rev("HEAD") == head and not w.live_merges()
    assert state.read_bytes() == before
    assert not list(state.parent.glob("update_state.json.*")), "the temp file was left behind"


def test_a_named_caller_whose_row_is_not_its_own_refuses(dc, dc_ready, capsys):
    """T4n: the caller names itself, but the row is another run's (here a
    harmless one the shared rule calls safe, at its tag): writing the record
    there, or retiring it, would act on another update's state."""
    w = dc_ready
    w.candidate("feat/a", {"x.txt": "x\n"})
    w.write_manifest([w.entry("feat/a")])
    w.git(w.root, "tag", "-f", "pre")
    state = _own_row(w, pid=os.getppid() + 1)
    before = state.read_bytes()
    assert w.run(dc, "rebuild", extra_env=_own_env()) == 1
    err = capsys.readouterr().err
    assert "not the calling update's own row" in err, err
    assert state.read_bytes() == before and not w.live_merges()


def test_an_orphaned_engine_never_writes_its_callers_row(dc, dc_ready, capsys, monkeypatch):
    """S13': update.sh was SIGKILLed, so the engine's parent is no longer the
    pid it was named: the row is not its caller's any more. A record before the
    move refuses (nothing moved); one after it only warns. The row is untouched
    either way."""
    w = dc_ready
    state = _own_row(w)
    before = state.read_bytes()
    engine = dc.Engine(w.root, {**w.env, **_own_env()})
    engine._update_lock_held = True
    assert engine._own_update_state(), "control: the row is the caller's while it lives"
    # Reparented: any pid but the named one (a sandbox may already run pytest
    # as pid 1's child, so 1 is not "different" there).
    named = os.getppid()
    monkeypatch.setattr(os, "getppid", lambda: named + 1)
    with pytest.raises(dc.Refusal, match="nothing moved"):
        engine.record_move("e" * 40, "moving", before=True)
    engine.record_move("e" * 40, "done", before=False)
    assert "WARNING" in capsys.readouterr().out
    assert state.read_bytes() == before


def _second_rebuild_world(dc, w, capsys) -> str:
    """On `live` with feat/a; feat/b listed too, so the next rebuild switches
    the checkout. Returns the commit HEAD is at."""
    w.candidate("feat/a", {"x.txt": "x\n"})
    w.write_manifest([w.entry("feat/a")])
    assert w.run(dc, "rebuild") == 0, capsys.readouterr()
    w.candidate("feat/b", {"y.txt": "y\n"})
    w.write_manifest([w.entry("feat/a"), w.entry("feat/b")])
    capsys.readouterr()
    return w.rev("HEAD")


def _before_the_lock(dc, monkeypatch, act) -> None:
    """``act`` runs as the move asks for genesis-checkout.lock: a session acting
    in the window between the engine's preflight and its locked move."""
    real = dc.plan._acquire_checkout_lock

    def acting(repo):
        act()
        return real(repo)

    monkeypatch.setattr(dc.plan, "_acquire_checkout_lock", acting)


def _rebuild_with_record(dc, w) -> tuple[int, _MoveRecord]:
    rec = _MoveRecord(_own_row(w))
    return w.run(dc, "rebuild", extra_env=_own_env()), rec


def test_a_session_commit_on_live_before_the_lock_refuses_and_keeps_it(
    dc, dc_ready, capsys, monkeypatch
):
    """`switch -C` would reset `live` over the commit: the locked move refuses."""
    w = dc_ready
    _second_rebuild_world(dc, w, capsys)
    made: list[str] = []

    def session_commit():
        made.append(w.commit(w.root, {"session.txt": "mine\n"}, "a session's commit"))

    _before_the_lock(dc, monkeypatch, session_commit)
    rc, rec = _rebuild_with_record(dc, w)
    err = capsys.readouterr().err
    assert rc == 1, err
    assert "not where" in err and "nothing moved" in err, err
    assert w.rev("refs/heads/live") == made[0] == w.rev("HEAD")
    assert not rec.exists(), "a refused move wrote a move record"


def test_a_session_branch_switch_before_the_lock_refuses_and_stays_put(
    dc, dc_ready, capsys, monkeypatch
):
    w = dc_ready
    head = _second_rebuild_world(dc, w, capsys)
    _before_the_lock(dc, monkeypatch, lambda: w.git(w.root, "switch", "-q", "-c", "other"))
    rc, rec = _rebuild_with_record(dc, w)
    err = capsys.readouterr().err
    assert rc == 1, err
    assert w.git(w.root, "symbolic-ref", "--short", "HEAD").stdout.strip() == "other"
    assert w.rev("HEAD") == head == w.rev("refs/heads/live")
    assert not rec.exists()


def test_a_tracked_edit_before_the_lock_refuses(dc, dc_ready, capsys, monkeypatch):
    """An edit to a path the move does not touch would be carried into the
    restarted tree."""
    w = dc_ready
    head = _second_rebuild_world(dc, w, capsys)
    _before_the_lock(dc, monkeypatch, lambda: (w.root / "a.txt").write_text("a session's edit\n"))
    rc, rec = _rebuild_with_record(dc, w)
    err = capsys.readouterr().err
    assert rc == 1 and "a.txt" in err, err
    assert (w.root / "a.txt").read_text() == "a session's edit\n"
    assert w.rev("HEAD") == head and not (w.root / "y.txt").exists()
    assert not rec.exists()


def test_a_tracked_edit_after_the_lock_but_before_the_first_write_refuses(
    dc, dc_ready, capsys, monkeypatch
):
    """The pre-write re-check (N-1): the edit lands while the move scans the
    tree, after the lock was taken and before the "moving" record."""
    w = dc_ready
    head = _second_rebuild_world(dc, w, capsys)
    real = dc.plan._worktree_status
    calls: list[int] = []

    def scan_then_edit(repo, paths=None):
        got = real(repo, paths)
        if not calls:
            (w.root / "a.txt").write_text("a session's edit\n")
        calls.append(1)
        return got

    monkeypatch.setattr(dc.plan, "_worktree_status", scan_then_edit)
    rc, rec = _rebuild_with_record(dc, w)
    err = capsys.readouterr().err
    assert rc == 1 and "a.txt" in err, err
    assert w.rev("HEAD") == head and not (w.root / "y.txt").exists()
    assert not rec.exists(), "the record was written before the re-check"


@pytest.mark.parametrize("which", ["branch", "head"])
def test_an_expected_source_mismatch_refuses_before_the_fetch(dc, dc_ready, capsys, which):
    w = dc_ready
    head = _second_rebuild_world(dc, w, capsys)
    seen_main = w.rev("refs/remotes/origin/main")
    w.advance_main({"c.txt": "c\n"})
    expect_branch, expect_head = "live", head
    if which == "branch":
        expect_branch = "main"
    else:
        expect_head = seen_main
    rc = w.run(dc, "rebuild", "--expect-branch", expect_branch, "--expect-head", expect_head)
    err = capsys.readouterr().err
    assert rc == 1 and "not where its caller left it" in err and "nothing changed" in err, err
    assert w.rev("refs/remotes/origin/main") == seen_main, "it fetched before refusing"
    assert w.rev("HEAD") == head


def test_the_expected_source_when_it_matches_rebuilds_as_without_it(dc, dc_ready, capsys):
    w = dc_ready
    head = _second_rebuild_world(dc, w, capsys)
    rc = w.run(dc, "rebuild", "--expect-branch", "live", "--expect-head", head)
    assert rc == 0, capsys.readouterr()
    assert (w.root / "y.txt").exists() and w.rev("HEAD") == w.rev("refs/heads/live") != head


@pytest.mark.parametrize("flag", ["--expect-branch", "--expect-head"])
def test_one_expected_source_flag_alone_is_a_usage_error(dc, dc_ready, capsys, flag):
    w = dc_ready
    head = _second_rebuild_world(dc, w, capsys)
    assert w.run(dc, "rebuild", flag, "live" if flag == "--expect-branch" else head) == 2
    assert w.rev("HEAD") == head


def test_drop_with_an_expected_source_mismatch_changes_nothing(dc, dc_ready, capsys):
    w = dc_ready
    head = _second_rebuild_world(dc, w, capsys)
    assert w.run(dc, "rebuild") == 0, capsys.readouterr()
    tip = w.rev("HEAD")
    before = w.manifest_path.read_text()
    rc = w.run(dc, "drop", "feat/b", "--expect-branch", "live", "--expect-head", head)
    err = capsys.readouterr().err
    assert rc == 1 and "not where its caller left it" in err, err
    assert w.manifest_path.read_text() == before and w.rev("HEAD") == tip
    assert w.run(dc, "drop", "feat/b", "--expect-branch", "live", "--expect-head", tip) == 0


def test_the_hooks_are_restored_from_the_head_the_move_left(dc, dc_ready, capsys, monkeypatch):
    w = dc_ready
    head = _second_rebuild_world(dc, w, capsys)
    seen: list[tuple] = []
    monkeypatch.setattr(dc.plan, "restore_moved_hooks", lambda repo, b, a: seen.append((b, a)))
    assert w.run(dc, "rebuild") == 0, capsys.readouterr()
    assert seen == [(head, w.rev("refs/heads/live"))]


def test_live_moved_inside_the_residual_window_is_warned_not_refused(
    dc, dc_ready, capsys, monkeypatch
):
    """N-2: a commit that slips in after the pre-write re-check is reset over
    by the switch; the reflog keeps it, and the engine names it."""
    w = dc_ready
    head = _second_rebuild_world(dc, w, capsys)
    tree = w.rev("HEAD^{tree}")
    other = w.git(w.root, "commit-tree", tree, "-p", head, "-m", "slipped in").stdout.strip()
    real_git = dc.Engine.git

    def git(self, *args, **kw):
        if args and args[0] == "switch":
            real_git(self, "update-ref", "refs/heads/live", other, head)
        return real_git(self, *args, **kw)

    monkeypatch.setattr(dc.Engine, "git", git)
    assert w.run(dc, "rebuild") == 0
    out = capsys.readouterr().out
    assert f"WARNING: live was at {other[:12]}, not {head[:12]}" in out, out
    assert w.git(w.root, "reflog", "show", "--format=%H", "refs/heads/live").stdout.count(other)


def test_no_residual_window_warning_on_an_ordinary_move(dc, dc_ready, capsys):
    """Controls for N-2: neither the first move off main (no `live` before) nor
    a rebuild on `live` with nothing slipped in warns."""
    w = dc_ready
    w.candidate("feat/a", {"x.txt": "x\n"})
    w.write_manifest([w.entry("feat/a")])
    w.candidate("feat/b", {"y.txt": "y\n"})
    for listed in (["feat/a"], ["feat/a", "feat/b"]):
        w.write_manifest([w.entry(b) for b in listed])
        assert w.run(dc, "rebuild") == 0
        out = capsys.readouterr().out
        assert "checkout: moved to" in out and "live was at" not in out and "HEAD was" not in out, (
            out
        )


def test_a_tracked_edit_before_the_lock_refuses_even_when_nothing_would_move(
    dc, dc_ready, capsys, monkeypatch
):
    """The full re-check on taking the lock covers the unchanged path too, which
    writes nothing: the edit would otherwise be restarted over."""
    w = dc_ready
    w.candidate("feat/a", {"x.txt": "x\n"})
    w.write_manifest([w.entry("feat/a")])
    assert w.run(dc, "rebuild") == 0, capsys.readouterr()
    head = w.rev("HEAD")
    _before_the_lock(dc, monkeypatch, lambda: (w.root / "a.txt").write_text("a session's edit\n"))
    assert w.run(dc, "rebuild") == 1
    err = capsys.readouterr().err
    assert "not where its caller left it" in err and "a.txt" in err, err
    assert w.rev("HEAD") == head


def test_live_moved_by_a_session_before_the_lock_refuses_a_rebuild_from_main(
    dc, dc_ready, capsys, monkeypatch
):
    """From main, `switch -C live` resets `live` from whatever it is: the `live`
    ref is part of the source, re-checked under the lock."""
    w = dc_ready
    w.candidate("feat/a", {"x.txt": "x\n"})
    w.write_manifest([w.entry("feat/a")])
    assert w.run(dc, "rebuild") == 0, capsys.readouterr()
    old_live = w.rev("refs/heads/live")
    w.git(w.root, "switch", "-q", "main")
    w.candidate("feat/b", {"y.txt": "y\n"})
    w.write_manifest([w.entry("feat/a"), w.entry("feat/b")])
    tree = w.rev("refs/heads/live^{tree}")
    other = w.git(w.root, "commit-tree", tree, "-p", old_live, "-m", "a session's").stdout.strip()
    _before_the_lock(
        dc, monkeypatch, lambda: w.git(w.root, "update-ref", "refs/heads/live", other, old_live)
    )
    rc, rec = _rebuild_with_record(dc, w)
    err = capsys.readouterr().err
    assert rc == 1 and "`live` is now" in err, err
    assert w.rev("refs/heads/live") == other
    assert w.git(w.root, "symbolic-ref", "--short", "HEAD").stdout.strip() == "main"
    assert not rec.exists()


def test_no_residual_window_warning_from_main_when_live_already_sat_at_the_tip(
    dc, dc_ready, capsys
):
    """`git switch -C live <tip>` with `live` already at the tip logs nothing, so
    `live@{1}` is an OLDER value: that is not a slip."""
    w = dc_ready
    w.git(w.root, "branch", "feat/empty", "origin/main")
    w.candidate("feat/a", {"x.txt": "x\n"})
    w.write_manifest([w.entry("feat/a")])
    assert w.run(dc, "rebuild") == 0, capsys.readouterr()
    w.write_manifest([w.entry("feat/empty")])
    assert w.run(dc, "rebuild") == 0, capsys.readouterr()
    w.git(w.root, "switch", "-q", "main")
    live_before = w.rev("refs/heads/live")
    assert w.run(dc, "rebuild") == 0
    out = capsys.readouterr().out
    assert w.rev("refs/heads/live") == live_before and "checkout: moved to" in out, out
    assert "live was at" not in out and "HEAD was" not in out, out


def test_no_residual_window_warning_from_main_over_an_existing_live(dc, dc_ready, capsys):
    """From main, HEAD is not `live`: the slip check compares `live@{1}` with the
    `live` ref it planned from, never with HEAD."""
    w = dc_ready
    w.candidate("feat/a", {"x.txt": "x\n"})
    w.write_manifest([w.entry("feat/a")])
    assert w.run(dc, "rebuild") == 0, capsys.readouterr()
    w.git(w.root, "switch", "-q", "main")
    old_live = w.rev("refs/heads/live")
    w.candidate("feat/b", {"y.txt": "y\n"})
    w.write_manifest([w.entry("feat/a"), w.entry("feat/b")])
    assert w.run(dc, "rebuild") == 0
    out = capsys.readouterr().out
    assert w.rev("refs/heads/live") != old_live and "checkout: moved to" in out, out
    assert "live was at" not in out and "HEAD was" not in out, out


def test_a_tracked_edit_after_the_lock_refuses_the_ref_only_move(dc, dc_ready, capsys, monkeypatch):
    """The pre-write re-check on the ref-only path (same tree, new commits): the
    edit lands after the lock-time check, before the "ref" record."""
    w = dc_ready
    w.candidate("feat/a", {"x.txt": "x\n"})
    w.write_manifest([w.entry("feat/a")])
    assert w.run(dc, "rebuild") == 0, capsys.readouterr()
    w.advance_main({"x.txt": "x\n"}, "squash of feat/a")
    tip = w.rev("refs/heads/live")
    armed: list[int] = []
    real_lock, real_tree = dc.plan._acquire_checkout_lock, dc.Engine.tree

    def lock(repo):
        fd = real_lock(repo)
        armed.append(1)
        return fd

    def tree(self, *a, **kw):
        if len(armed) == 1:
            armed.append(2)
            (w.root / "a.txt").write_text("a session's edit\n")
        return real_tree(self, *a, **kw)

    monkeypatch.setattr(dc.plan, "_acquire_checkout_lock", lock)
    monkeypatch.setattr(dc.Engine, "tree", tree)
    rc, rec = _rebuild_with_record(dc, w)
    err = capsys.readouterr().err
    assert armed == [1, 2], "the edit never landed inside the locked move"
    assert rc == 1 and "a.txt" in err and "nothing moved" in err, err
    assert w.rev("refs/heads/live") == tip and not rec.exists()


@pytest.mark.parametrize("flag", ["--expect-branch", "--expect-head"])
def test_an_empty_expected_source_value_is_a_usage_error(dc, dc_ready, capsys, flag):
    w = dc_ready
    head = _second_rebuild_world(dc, w, capsys)
    values = {"--expect-branch": "live", "--expect-head": head, flag: ""}
    argv = [x for k, v in values.items() for x in (k, v)]
    assert w.run(dc, "rebuild", *argv) == 2
    assert "empty" in capsys.readouterr().err
    assert w.rev("HEAD") == head


def test_a_drop_whose_move_finds_a_moved_source_names_the_rebuild_not_a_retry(
    dc, dc_ready, capsys, monkeypatch
):
    """A move refused once the manifest is saved (here: its record cannot be
    written): running the drop again would only say it is not a candidate, so the
    outer text (rebuild) is the one to follow."""
    w = dc_ready
    _second_rebuild_world(dc, w, capsys)
    assert w.run(dc, "rebuild") == 0, capsys.readouterr()
    _own_row(w)
    _unwritable_state(monkeypatch)
    assert w.run(dc, "drop", "feat/b", extra_env=_own_env()) == 1
    err = capsys.readouterr().err
    assert "WAS saved" in err and "deploy_candidates rebuild" in err, err
    assert "run this again" not in err, err


def test_a_git_that_cannot_say_which_branch_is_checked_out_is_unknown(dc, dc_ready):
    """symbolic-ref exits 1 for a detached HEAD; any other failure is git unable
    to answer, never "detached"."""
    w = dc_ready
    repo = dc.core.Repo(w.root, w.env)
    real = repo.git

    def git(*args, **kw):
        if args[:1] == ("symbolic-ref",):
            return subprocess.CompletedProcess(["git", *args], 128, "", "fatal: broken")
        return real(*args, **kw)

    repo.git = git
    with pytest.raises(dc.core.Unknown, match="which branch"):
        dc.plan.read_source(repo)


def _after_the_lock(dc, monkeypatch, act) -> list[int]:
    """``act`` runs on the first tree comparison inside the locked move: after
    the lock-time check, before any write or success return. Returns a list
    holding 2 once it fired."""
    armed: list[int] = []
    real_lock, real_tree = dc.plan._acquire_checkout_lock, dc.Engine.tree

    def lock(repo):
        fd = real_lock(repo)
        armed.append(1)
        return fd

    def tree(self, *a, **kw):
        if len(armed) == 1:
            armed.append(2)
            act()
        return real_tree(self, *a, **kw)

    monkeypatch.setattr(dc.plan, "_acquire_checkout_lock", lock)
    monkeypatch.setattr(dc.Engine, "tree", tree)
    return armed


def test_a_tracked_edit_after_the_lock_refuses_the_unchanged_result(
    dc, dc_ready, capsys, monkeypatch
):
    """Nothing would move, but update.sh restarts on whatever tree this run
    reports as its own: an edit made inside the locked move is refused."""
    w = dc_ready
    w.candidate("feat/a", {"x.txt": "x\n"})
    w.write_manifest([w.entry("feat/a")])
    assert w.run(dc, "rebuild") == 0, capsys.readouterr()
    head = w.rev("HEAD")
    armed = _after_the_lock(
        dc, monkeypatch, lambda: (w.root / "a.txt").write_text("a session's edit\n")
    )
    assert w.run(dc, "rebuild") == 1
    err = capsys.readouterr().err
    assert armed == [1, 2], "the edit never landed inside the locked move"
    assert "a.txt" in err and "not where its caller left it" in err, err
    assert w.rev("HEAD") == head


@pytest.mark.parametrize("path", ["ref", "switch"])
def test_live_checked_out_in_a_linked_worktree_inside_the_move_refuses(
    dc, dc_ready, capsys, monkeypatch, path
):
    """`switch -C` and `update-ref` both move `live` under a worktree that has it
    checked out: the re-check before each write includes that worktree."""
    w = dc_ready
    if path == "ref":
        w.candidate("feat/a", {"x.txt": "x\n"})
        w.write_manifest([w.entry("feat/a")])
        assert w.run(dc, "rebuild") == 0, capsys.readouterr()
        w.advance_main({"x.txt": "x\n"}, "squash of feat/a")
    else:
        _second_rebuild_world(dc, w, capsys)
    tip = w.rev("refs/heads/live")
    other = w.tmp / "other-live"
    armed = _after_the_lock(
        dc, monkeypatch, lambda: w.git(w.root, "worktree", "add", "-q", "-f", str(other), "live")
    )
    rc, rec = _rebuild_with_record(dc, w)
    err = capsys.readouterr().err
    assert armed == [1, 2], "the worktree was never added inside the locked move"
    assert rc == 1 and "another worktree" in err, err
    assert w.rev("refs/heads/live") == tip and not rec.exists()


def test_a_drop_off_live_refuses_a_branch_switch_before_the_manifest_write(
    dc, dc_ready, capsys, monkeypatch
):
    """Off `live` the drop only edits the manifest; a switch onto `live` in
    between would leave the dropped code running with no rebuild: refuse."""
    w = dc_ready
    _second_rebuild_world(dc, w, capsys)
    w.git(w.root, "switch", "-q", "main")
    before = w.manifest_path.read_text()
    real = dc.Engine._off_live_hook_refusal

    def switch_then_judge(self, *a, **kw):
        w.git(w.root, "switch", "-q", "live")
        return real(self, *a, **kw)

    monkeypatch.setattr(dc.Engine, "_off_live_hook_refusal", switch_then_judge)
    assert w.run(dc, "drop", "feat/b") == 1
    err = capsys.readouterr().err
    assert "not where its caller left it" in err and "nothing changed" in err, err
    assert w.manifest_path.read_text() == before


def test_a_drop_on_live_refuses_a_moved_source_before_the_manifest_write(
    dc, dc_ready, capsys, monkeypatch
):
    w = dc_ready
    _second_rebuild_world(dc, w, capsys)
    assert w.run(dc, "rebuild") == 0, capsys.readouterr()
    before = w.manifest_path.read_text()
    real = dc.Engine._refuse_blockers

    def edit_then_check(self, *a, **kw):
        (w.root / "a.txt").write_text("a session's edit\n")
        return real(self, *a, **kw)

    monkeypatch.setattr(dc.Engine, "_refuse_blockers", edit_then_check)
    assert w.run(dc, "drop", "feat/b") == 1
    err = capsys.readouterr().err
    assert "not where its caller left it" in err and "a.txt" in err, err
    assert w.manifest_path.read_text() == before


def test_a_raced_creation_of_live_is_warned(dc, dc_ready, capsys, monkeypatch):
    """`live` did not exist when the move was planned, but a session created it
    in the residual window: `switch -C` resets it, the reflog keeps it."""
    w = dc_ready
    w.candidate("feat/a", {"x.txt": "x\n"})
    w.write_manifest([w.entry("feat/a")])
    base = w.rev("HEAD")
    other = w.git(w.root, "commit-tree", w.rev("HEAD^{tree}"), "-p", base, "-m", "raced").stdout
    other = other.strip()
    real_git = dc.Engine.git

    def git(self, *args, **kw):
        if args and args[0] == "switch":
            real_git(self, "update-ref", "refs/heads/live", other, "")
        return real_git(self, *args, **kw)

    monkeypatch.setattr(dc.Engine, "git", git)
    assert w.run(dc, "rebuild") == 0
    out = capsys.readouterr().out
    assert f"WARNING: live was at {other[:12]}, not absent" in out, out


def _after_the_preflight_check(dc, monkeypatch, act) -> list[int]:
    """``act`` runs right after preflight judged the checkout safe to move: the
    gap where a baseline read separately from that judgment would adopt it."""
    fired: list[int] = []
    real = dc.Engine._move_refusals

    def refusals(self, *a, **kw):
        reasons = real(self, *a, **kw)
        if not reasons and not fired:
            fired.append(1)
            act()
        return reasons

    monkeypatch.setattr(dc.Engine, "_move_refusals", refusals)
    return fired


@pytest.mark.parametrize("command", ["rebuild", "drop"])
def test_a_tracked_edit_after_the_preflight_judgment_refuses(
    dc, dc_ready, capsys, monkeypatch, command
):
    w = dc_ready
    head = _second_rebuild_world(dc, w, capsys)
    if command == "drop":
        assert w.run(dc, "rebuild") == 0, capsys.readouterr()
        head = w.rev("HEAD")
    before = w.manifest_path.read_text()
    fired = _after_the_preflight_check(
        dc, monkeypatch, lambda: (w.root / "a.txt").write_text("a session's edit\n")
    )
    argv = ["rebuild"] if command == "rebuild" else ["drop", "feat/b"]
    assert w.run(dc, *argv) == 1
    err = capsys.readouterr().err
    assert fired == [1], "the edit never landed"
    assert "not where its caller left it" in err and "a.txt" in err, err
    assert w.rev("HEAD") == head and w.manifest_path.read_text() == before
    assert (w.root / "a.txt").read_text() == "a session's edit\n"


def test_a_linked_worktree_on_live_after_the_preflight_judgment_refuses(
    dc, dc_ready, capsys, monkeypatch
):
    w = dc_ready
    head = _second_rebuild_world(dc, w, capsys)
    other = w.tmp / "other-live"
    fired = _after_the_preflight_check(
        dc, monkeypatch, lambda: w.git(w.root, "worktree", "add", "-q", "-f", str(other), "live")
    )
    assert w.run(dc, "rebuild") == 1
    err = capsys.readouterr().err
    assert fired == [1], "the worktree was never added"
    assert "another worktree" in err, err
    assert w.rev("refs/heads/live") == head


def test_a_drop_on_live_refuses_a_switch_to_main_after_it_decided(
    dc, dc_ready, capsys, monkeypatch
):
    """The drop decided "on `live`" from its one baseline; a clean switch to main
    after that must not let the move switch the checkout back to `live`."""
    w = dc_ready
    _second_rebuild_world(dc, w, capsys)
    assert w.run(dc, "rebuild") == 0, capsys.readouterr()
    before = w.manifest_path.read_text()
    real = dc.Engine._move_preflight

    def switch_then_preflight(self, *a, **kw):
        w.git(w.root, "switch", "-q", "main")
        return real(self, *a, **kw)

    monkeypatch.setattr(dc.Engine, "_move_preflight", switch_then_preflight)
    assert w.run(dc, "drop", "feat/b") == 1
    err = capsys.readouterr().err
    assert "not where its caller left it" in err, err
    assert w.git(w.root, "symbolic-ref", "--short", "HEAD").stdout.strip() == "main"
    assert w.manifest_path.read_text() == before


def test_a_moved_source_refuses_before_preflight_retires_a_leftover_state(
    dc, dc_ready, capsys, monkeypatch
):
    """Preflight's own first write is removing a harmless update_state.json: it
    happens only while the checkout still matches the baseline."""
    w = dc_ready
    head = _second_rebuild_world(dc, w, capsys)
    w.git(w.root, "tag", "-f", "pre")
    state = w.home / ".genesis" / "update_state.json"
    state.write_text(
        json.dumps(
            {"phase": "fetching", "rollback_tag": "pre", "deploy_head": head, "post_merge": False}
        )
    )
    other = w.tmp / "other-live"
    fired = _after_the_preflight_check(
        dc, monkeypatch, lambda: w.git(w.root, "worktree", "add", "-q", "-f", str(other), "live")
    )
    assert w.run(dc, "rebuild") == 1
    err = capsys.readouterr().err
    assert fired == [1] and "another worktree" in err, err
    assert state.exists(), "the leftover was retired after the checkout moved"


def test_a_branch_switch_during_the_lock_wait_leaves_the_drop_manifest_unchanged(
    dc, dc_ready, capsys, monkeypatch
):
    """The on-live drop saves the manifest under the checkout lock, after the
    last re-check: a switch while it waited for the lock changes nothing."""
    w = dc_ready
    _second_rebuild_world(dc, w, capsys)
    assert w.run(dc, "rebuild") == 0, capsys.readouterr()
    before = w.manifest_path.read_text()
    _before_the_lock(dc, monkeypatch, lambda: w.git(w.root, "switch", "-q", "main"))
    assert w.run(dc, "drop", "feat/b") == 1
    err = capsys.readouterr().err
    assert "not where its caller left it" in err and "manifest is unchanged" in err, err
    assert "WAS saved" not in err, err
    assert w.manifest_path.read_text() == before


def test_an_unrelated_tracked_edit_does_not_refuse_a_manifest_only_drop(
    dc, dc_ready, capsys, monkeypatch
):
    """Off `live` the drop writes only the manifest: it re-checks the branch, HEAD
    and `live`, not the tracked tree it never touches."""
    w = dc_ready
    _second_rebuild_world(dc, w, capsys)
    w.git(w.root, "switch", "-q", "main")
    real = dc.Engine._off_live_hook_refusal

    def edit_then_judge(self, *a, **kw):
        (w.root / "a.txt").write_text("a session's edit\n")
        return real(self, *a, **kw)

    monkeypatch.setattr(dc.Engine, "_off_live_hook_refusal", edit_then_judge)
    assert w.run(dc, "drop", "feat/b") == 0, capsys.readouterr()
    assert [c["branch"] for c in w.manifest()["candidates"]] == ["feat/a"]


def test_a_failed_compare_and_swap_on_the_ref_only_move_is_a_moved_source(
    dc, dc_ready, capsys, monkeypatch
):
    """`live` moved between the last re-check and the ref update: the update-ref
    compare-and-swap fails, the record says "clean", and nothing moved."""
    w = dc_ready
    w.candidate("feat/a", {"x.txt": "x\n"})
    w.write_manifest([w.entry("feat/a")])
    assert w.run(dc, "rebuild") == 0, capsys.readouterr()
    w.advance_main({"x.txt": "x\n"}, "squash of feat/a")
    head = w.rev("HEAD")
    other = w.git(w.root, "commit-tree", w.rev("HEAD^{tree}"), "-p", head, "-m", "a session's")
    other_sha = other.stdout.strip()
    real = dc.plan._write_move_record

    def record(repo, to, phase, *, before):
        if phase == "ref":
            w.git(w.root, "update-ref", "refs/heads/live", other_sha, head)
        return real(repo, to, phase, before=before)

    monkeypatch.setattr(dc.plan, "_write_move_record", record)
    rc, rec = _rebuild_with_record(dc, w)
    err = capsys.readouterr().err
    assert rc == 1 and "not where its caller left it" in err and "nothing moved" in err, err
    assert json.loads(rec.read_text())["phase"] == "clean"
    assert w.rev("refs/heads/live") == other_sha


def test_a_session_branch_switch_inside_the_residual_window_is_warned(
    dc, dc_ready, capsys, monkeypatch
):
    """HEAD's reflog shows the switch ran from another branch: the session's
    branch keeps its commits, and the engine names where HEAD was."""
    w = dc_ready
    head = _second_rebuild_world(dc, w, capsys)
    w.git(w.root, "branch", "feat-s", head)
    real_git = dc.Engine.git

    def git(self, *args, **kw):
        if args and args[0] == "switch":
            real_git(self, "switch", "-q", "feat-s")
        return real_git(self, *args, **kw)

    monkeypatch.setattr(dc.Engine, "git", git)
    assert w.run(dc, "rebuild") == 0
    out = capsys.readouterr().out
    assert "WARNING: HEAD was on feat-s" in out, out


def test_a_branch_switch_during_the_ref_only_move_is_warned_and_no_restart_is_advised(
    dc, dc_ready, capsys, monkeypatch
):
    """git's update-ref guards only `live`, not symbolic HEAD: a session that
    switches branch after the last re-check leaves `live` moved and the checkout
    elsewhere. The run names it and replaces the restart advice."""
    w = dc_ready
    w.candidate("feat/a", {"x.txt": "x\n"})
    w.write_manifest([w.entry("feat/a")])
    assert w.run(dc, "rebuild") == 0
    first = capsys.readouterr().out
    assert "HEAD is now on" not in first and "switch the checkout back" not in first, first
    w.advance_main({"x.txt": "x\n"}, "squash of feat/a")
    w.git(w.root, "branch", "feat-s", w.rev("HEAD"))
    real = dc.plan._write_move_record

    def record(repo, to, phase, *, before):
        if phase == "ref":
            w.git(w.root, "switch", "-q", "feat-s")
        return real(repo, to, phase, before=before)

    monkeypatch.setattr(dc.plan, "_write_move_record", record)
    assert w.run(dc, "rebuild") == 0
    out = capsys.readouterr().out
    assert "tree unchanged; `live` moved" in out, out
    assert "WARNING: HEAD is now on feat-s, not `live`" in out, out
    assert "switch the checkout back to `live` (it is on feat-s)" in out, out
    assert w.git(w.root, "symbolic-ref", "HEAD").stdout.strip() == "refs/heads/feat-s"


def test_a_branch_switch_after_the_unchanged_check_is_warned(dc, dc_ready, capsys, monkeypatch):
    """The unchanged arm writes nothing, but its restart advice would load the
    branch a session switched to after the re-check."""
    w = dc_ready
    head = _second_rebuild_world(dc, w, capsys)
    assert w.run(dc, "rebuild") == 0, capsys.readouterr()
    capsys.readouterr()
    w.git(w.root, "branch", "feat-s", head)
    real = dc.plan.refuse_moved_source

    def check_then_switch(*a, **kw):
        real(*a, **kw)
        if "fields" not in kw and len(a) == 2:  # the move's full re-check, not preflight's
            w.git(w.root, "switch", "-q", "feat-s")

    monkeypatch.setattr(dc.plan, "refuse_moved_source", check_then_switch)
    assert w.run(dc, "rebuild") == 0
    out = capsys.readouterr().out
    assert "checkout: unchanged" in out, out
    assert "WARNING: HEAD is now on feat-s" in out and "switch the checkout back" in out, out


@pytest.mark.parametrize("how", ["git-fails", "git-raises"])
def test_an_unreadable_head_after_the_move_is_unknown_not_on_live(
    dc, dc_ready, capsys, monkeypatch, how
):
    """#3516 round 4: when where HEAD is cannot be read after the move, the run
    does not know the checkout is on `live`. The restart advice says so and
    never recommends the plain restart (which would load whatever HEAD is on)."""
    w = dc_ready
    _second_rebuild_world(dc, w, capsys)
    real_git = dc.Engine.git
    switched: list[bool] = []

    def git(self, *args, **kw):
        if args and args[0] == "switch":
            switched.append(True)
        elif switched and args[:1] == ("symbolic-ref",):
            if how == "git-raises":
                raise OSError("git could not be run")
            return subprocess.CompletedProcess(["git", *args], 128, "", "fatal: broken")
        return real_git(self, *args, **kw)

    monkeypatch.setattr(dc.Engine, "git", git)
    assert w.run(dc, "rebuild") == 0
    out = capsys.readouterr().out
    assert switched, "the move never switched: the fixture did not reach the hazard"
    assert "could not be read" in out, out
    assert "validation holds the lock: scripts/deploy_code_only.sh restart" not in out, out
    assert "on a detached" not in out, "an unreadable HEAD was reported as detached"


def test_td20_a_guard_the_engine_cannot_load_names_the_live_repair(
    dc, dc_ready, tmp_path, monkeypatch
):
    """T-D20 (#3492 PR D1): the engine refuses a state it cannot judge, and the
    refusal names the repair for a half-written live checkout beside the
    --post-merge it keeps (which refuses such a tree)."""
    w = dc_ready
    (w.home / ".genesis" / "update_state.json").write_text('{"phase": "merging"}')
    monkeypatch.setattr(dc, "_SCRIPT_DIR", str(tmp_path))  # no lib/update_state_guard.py here
    why = dc.Engine(w.root, w.env)._update_state_refusal()
    assert why and "could not be checked" in why, why
    assert "scripts/deploy_candidates repair-move" in why, why


# ── #5007 item 3: the harmless update record is retired only past the last refusal ──


def _harmless_record_world(dc, w, capsys, command: str) -> tuple[Path, dict, list[str]]:
    """On `live`, a move pending (rebuild switches, drop takes feat/b out), and a
    harmless update_state.json at its rollback tag. Returns it and the argv."""
    _second_rebuild_world(dc, w, capsys)
    if command == "drop":
        assert w.run(dc, "rebuild") == 0, capsys.readouterr()
    w.git(w.root, "tag", "-f", "pre")
    state = w.home / ".genesis" / "update_state.json"
    record = {
        "phase": "fetching",
        "rollback_tag": "pre",
        "deploy_head": w.rev("HEAD"),
        "post_merge": False,
    }
    state.write_text(json.dumps(record))
    capsys.readouterr()
    return state, record, (["rebuild"] if command == "rebuild" else ["drop", "feat/b"])


@pytest.mark.parametrize("command", ["rebuild", "drop"])
def test_a_busy_checkout_lock_keeps_the_harmless_update_record(
    dc, dc_ready, capsys, monkeypatch, command
):
    """The lock refusal says nothing changed: the record must still be there."""
    w = dc_ready
    state, record, argv = _harmless_record_world(dc, w, capsys, command)
    monkeypatch.setattr(dc.plan, "_CHECKOUT_LOCK_WAIT_S", 0.1)
    common = w.git(w.root, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
    with held(Path(common) / "genesis-checkout.lock", fcntl.LOCK_SH):
        assert w.run(dc, *argv) == 1
    err = capsys.readouterr().err
    assert "checkout busy" in err and "nothing moved" in err, err
    assert state.exists() and json.loads(state.read_text()) == record


def test_a_refused_manifest_write_after_the_retirement_names_the_removal(
    dc, dc_ready, capsys, monkeypatch
):
    """Round 1: drop's save() retires the record first, so a manifest write that
    then refuses says the manifest is unchanged AND that the leftover went."""
    w = dc_ready
    state, _, argv = _harmless_record_world(dc, w, capsys, "drop")
    before = w.manifest_path.read_text()

    def refuse(self, change):
        raise dc.core.Refusal("the manifest could not be written; nothing changed.")

    monkeypatch.setattr(dc.manifest.ManifestStore, "update", refuse)
    assert w.run(dc, *argv) == 1
    err = capsys.readouterr().err
    assert "The manifest is unchanged" in err and "WAS saved" not in err, err
    assert "harmless update_state.json leftover was removed" in err, err
    assert not state.exists() and w.manifest_path.read_text() == before


def test_a_refused_manifest_write_with_no_leftover_names_no_removal(
    dc, dc_ready, capsys, monkeypatch
):
    w = dc_ready
    _, _, argv = _harmless_record_world(dc, w, capsys, "drop")
    (w.home / ".genesis" / "update_state.json").unlink()

    def refuse(self, change):
        raise dc.core.Refusal("the manifest could not be written; nothing changed.")

    monkeypatch.setattr(dc.manifest.ManifestStore, "update", refuse)
    assert w.run(dc, *argv) == 1
    err = capsys.readouterr().err
    assert "The manifest is unchanged" in err and "leftover was removed" not in err, err


def test_a_retirement_that_cannot_unlink_leaves_no_half_drop(dc, dc_ready, capsys, monkeypatch):
    """Round 1: the unlink refuses before the manifest write, so feat/b is still
    listed (no half-drop) and a retry once the file can go drops it."""
    w = dc_ready
    state, record, argv = _harmless_record_world(dc, w, capsys, "drop")
    before = w.manifest_path.read_text()
    real = os.unlink

    def unlink(path, *a, **kw):
        if str(path).endswith("update_state.json"):
            raise PermissionError("read-only")
        return real(path, *a, **kw)

    monkeypatch.setattr(dc.os, "unlink", unlink)
    assert w.run(dc, *argv) == 1
    err = capsys.readouterr().err
    assert "The manifest is unchanged" in err and "WAS saved" not in err, err
    assert w.manifest_path.read_text() == before and json.loads(state.read_text()) == record
    monkeypatch.setattr(dc.os, "unlink", real)
    assert w.run(dc, *argv) == 0, capsys.readouterr()
    assert not state.exists()


@pytest.mark.parametrize("command", ["rebuild", "drop"])
def test_a_move_that_goes_through_still_retires_the_harmless_update_record(
    dc, dc_ready, capsys, command
):
    w = dc_ready
    state, _, argv = _harmless_record_world(dc, w, capsys, command)
    assert w.run(dc, *argv) == 0, capsys.readouterr()
    assert not state.exists()
