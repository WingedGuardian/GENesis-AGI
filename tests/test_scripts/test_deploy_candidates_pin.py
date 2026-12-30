"""deploy_candidates rebuild --to <commit>: move a candidate-free `live` to one
named commit and no further (#5949, spec R-4 with AM-7 and AM-9, A-7).

The scratch world is tests/test_scripts/_deploy_candidates_world.py. Each refusal
asserts that nothing moved: HEAD, the `live` ref and the manifest are unchanged.
"""

from __future__ import annotations

import fcntl
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_scripts._checkout_lock_helpers import held


def _live_on_base(w, dc) -> None:
    """A candidate-free `live` built on the scratch base, the checkout on it."""
    w.write_manifest([])
    assert w.run(dc, "rebuild") == 0
    assert w.git(w.root, "symbolic-ref", "--short", "HEAD").stdout.strip() == "live"


def _snapshot(w) -> tuple:
    return (
        w.rev("HEAD"),
        w.git(w.root, "symbolic-ref", "--short", "HEAD").stdout.strip(),
        w.git(w.root, "rev-parse", "-q", "--verify", "refs/heads/live", check=False).stdout,
        w.manifest_path.read_text() if w.manifest_path.exists() else None,
    )


def test_rebuild_to_moves_live_to_the_named_commit_not_the_tip(dc, dc_ready, capsys):
    w = dc_ready
    _live_on_base(w, dc)
    m1 = w.advance_main({"m1.txt": "1\n"})
    m2 = w.advance_main({"m2.txt": "2\n"})
    assert w.run(dc, "rebuild", "--to", m1) == 0, capsys.readouterr()
    assert w.rev("HEAD") == m1 == w.rev("refs/heads/live")
    assert w.rev("refs/remotes/origin/main") == m2
    assert "base: " + m1[:12] + " (--to)" in capsys.readouterr().out


def test_rebuild_to_accepts_the_equals_spelling(dc, dc_ready, capsys):
    w = dc_ready
    _live_on_base(w, dc)
    m1 = w.advance_main({"m1.txt": "1\n"})
    w.advance_main({"m2.txt": "2\n"})
    assert w.run(dc, "rebuild", f"--to={m1}") == 0, capsys.readouterr()
    assert w.rev("HEAD") == m1


def test_the_literals_the_timer_reads_are_pinned(dc):
    """PR3's timer matches these texts on stderr; a reworded constant would
    silently turn its `candidates` and wait handling off."""
    assert dc.core.CANDIDATES_PRESENT == "candidates present"
    assert dc.gate.SERVING_UNKNOWN == "the serving commit is unknown"


def test_the_rule_is_on_the_refusal_list(dc):
    """AM-8: a candidate cannot change the rule that decides where `live` moves."""
    assert dc.gate.path_refusal("scripts/lib/pin_target.py") is not None


def test_a_missing_manifest_refuses_under_to(dc, dc_ready, capsys):
    w = dc_ready
    m1 = w.advance_main({"m1.txt": "1\n"})
    assert not w.manifest_path.exists()
    assert w.run(dc, "rebuild", "--to", m1) == 1
    assert "manifest" in capsys.readouterr().err


def test_a_listed_candidate_refuses_before_any_fetch(dc, dc_ready, capsys):
    w = dc_ready
    _live_on_base(w, dc)
    w.candidate("feat/a", {"x.txt": "x\n"})
    w.write_manifest([w.entry("feat/a")])
    fetched_before = w.rev("refs/remotes/origin/main")
    m1 = w.advance_main({"m1.txt": "1\n"})
    before = _snapshot(w)
    capsys.readouterr()
    assert w.run(dc, "rebuild", "--to", m1) == 1
    assert "ERROR: candidates present: feat/a" in capsys.readouterr().err
    assert _snapshot(w) == before
    assert w.rev("refs/remotes/origin/main") == fetched_before  # no fetch ran


def test_a_merge_left_on_live_with_an_empty_manifest_refuses(dc, dc_ready, capsys):
    """`drop --no-rebuild` leaves the candidate's merge on `live` with nothing in
    the manifest (AM-9): `--to` must refuse, never remove that code unattended."""
    w = dc_ready
    w.candidate("feat/a", {"x.txt": "x\n"})
    w.write_manifest([w.entry("feat/a")])
    assert w.run(dc, "rebuild") == 0
    assert w.live_merges() == [("feat/a", w.rev("refs/heads/feat/a"))]
    assert w.run(dc, "drop", "feat/a", "--no-rebuild") == 0
    assert w.manifest()["candidates"] == []
    m1 = w.advance_main({"m1.txt": "1\n"})
    before = _snapshot(w)
    capsys.readouterr()
    assert w.run(dc, "rebuild", "--to", m1) == 1
    assert "candidates present: feat/a" in capsys.readouterr().err
    assert _snapshot(w) == before


def test_a_target_the_checkout_already_holds_is_nothing_to_do(dc, dc_ready, capsys):
    """`live` is held at m1 while main's tip is m2: --to m1 (held) and --to the
    older base are nothing to do; neither moves to the tip."""
    w = dc_ready
    _live_on_base(w, dc)
    base = w.rev("HEAD")
    m1 = w.advance_main({"m1.txt": "1\n"})
    w.advance_main({"m2.txt": "2\n"})
    assert w.run(dc, "rebuild", "--to", m1) == 0, capsys.readouterr()
    before = _snapshot(w)
    assert before[0] == m1
    for target in (m1, base):
        capsys.readouterr()
        assert w.run(dc, "rebuild", "--to", target) == 0
        assert "already holds" in capsys.readouterr().out
        assert _snapshot(w) == before


def test_main_commits_between_the_target_and_a_newer_live_are_not_foreign(dc, dc_ready, capsys):
    """D3: refuse_foreign judges against the fetched tip. With `live` at m2 and the
    checkout on an older `main`, --to m1 moves; m2 is main's, never foreign."""
    w = dc_ready
    _live_on_base(w, dc)
    base = w.rev("HEAD")
    m1 = w.advance_main({"m1.txt": "1\n"})
    m2 = w.advance_main({"m2.txt": "2\n"})
    assert w.run(dc, "rebuild") == 0
    assert w.rev("refs/heads/live") == m2
    w.git(w.root, "switch", "-q", "main")
    w.git(w.root, "reset", "-q", "--hard", base)
    capsys.readouterr()
    assert w.run(dc, "rebuild", "--to", m1) == 0, capsys.readouterr()
    assert w.rev("HEAD") == m1


def test_on_main_an_old_live_ref_never_moves_the_checkout_back(dc, dc_ready, capsys):
    """On `main`, what the checkout holds is HEAD (D3), not the base an old
    `live` ref sits on: a target between the two is nothing to do, never a move
    back to `live` at that target."""
    w = dc_ready
    _live_on_base(w, dc)
    m1 = w.advance_main({"m1.txt": "1\n"})
    m2 = w.advance_main({"m2.txt": "2\n"})
    w.git(w.root, "switch", "-q", "main")
    w.git(w.root, "fetch", "-q", "origin")
    w.git(w.root, "merge", "-q", "--ff-only", "origin/main")
    assert w.rev("HEAD") == m2
    before = _snapshot(w)
    capsys.readouterr()
    assert w.run(dc, "rebuild", "--to", m1) == 0
    assert "already holds" in capsys.readouterr().out
    assert _snapshot(w) == before


def test_a_target_off_the_line_of_a_hand_commit_on_live_refuses(dc, dc_ready, capsys):
    w = dc_ready
    _live_on_base(w, dc)
    w.commit(w.root, {"hand.txt": "h\n"}, "a hand commit on live")
    m1 = w.advance_main({"m1.txt": "1\n"})
    before = _snapshot(w)
    capsys.readouterr()
    assert w.run(dc, "rebuild", "--to", m1) == 1
    assert "not on the line" in capsys.readouterr().err
    assert _snapshot(w) == before


def test_a_target_not_on_the_fetched_tips_line_refuses(dc, dc_ready, capsys):
    w = dc_ready
    _live_on_base(w, dc)
    side = w.candidate("feat/side", {"s.txt": "s\n"})
    w.advance_main({"m1.txt": "1\n"})
    before = _snapshot(w)
    capsys.readouterr()
    assert w.run(dc, "rebuild", "--to", side) == 1
    assert "fetched main tip" in capsys.readouterr().err
    assert _snapshot(w) == before


# ── the waits: 200 under --to, unchanged without it (AM-7) ────────────────────


@pytest.mark.parametrize("pinned", [True, False])
def test_a_failed_fetch_is_a_wait_only_under_to(dc, dc_ready, capsys, pinned):
    w = dc_ready
    _live_on_base(w, dc)
    m1 = w.advance_main({"m1.txt": "1\n"})
    w.git(w.root, "remote", "set-url", "origin", str(w.tmp / "gone.git"))
    argv = ["rebuild", "--to", m1] if pinned else ["rebuild"]
    assert w.run(dc, *argv) == (200 if pinned else 1)
    assert "could not be established" in capsys.readouterr().err


@pytest.mark.parametrize("pinned", [True, False])
def test_a_serving_commit_unknown_is_a_wait_only_under_to(dc, dc_ready, capsys, pinned):
    w = dc_ready
    _live_on_base(w, dc)
    m1 = w.advance_main({"m1.txt": "1\n"})
    w.serving_sha = None  # the world's stub: "genesis-server is not running"
    before = _snapshot(w)
    argv = ["rebuild", "--to", m1] if pinned else ["rebuild"]
    assert w.run(dc, *argv) == (200 if pinned else 1)
    err = capsys.readouterr().err
    assert dc.gate.SERVING_UNKNOWN in err
    assert _snapshot(w) == before


def test_serving_unknown_with_another_readiness_failure_stays_a_refusal(
    dc, dc_ready, capsys, monkeypatch
):
    w = dc_ready
    _live_on_base(w, dc)
    m1 = w.advance_main({"m1.txt": "1\n"})
    w.serving_sha = None
    monkeypatch.setattr(dc.gate, "kit_status", lambda repo: {"state": "missing", "differs": []})
    assert w.run(dc, "rebuild", "--to", m1) == 1
    err = capsys.readouterr().err
    assert dc.gate.SERVING_UNKNOWN in err


@pytest.mark.parametrize("pinned", [True, False])
def test_a_busy_checkout_is_a_wait_only_under_to(dc, dc_ready, capsys, monkeypatch, pinned):
    w = dc_ready
    _live_on_base(w, dc)
    m1 = w.advance_main({"m1.txt": "1\n"})
    monkeypatch.setattr(dc.plan, "_CHECKOUT_LOCK_WAIT_S", 0.1)
    common = w.git(w.root, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
    argv = ["rebuild", "--to", m1] if pinned else ["rebuild"]
    with held(Path(common) / "genesis-checkout.lock", fcntl.LOCK_SH):
        rc = w.run(dc, *argv)
    assert rc == (200 if pinned else 1)
    assert "checkout busy" in capsys.readouterr().err


@pytest.mark.parametrize("pinned", [True, False])
def test_a_held_deploy_marker_is_a_wait_only_under_to(dc, dc_ready, pinned):
    w = dc_ready
    _live_on_base(w, dc)
    m1 = w.advance_main({"m1.txt": "1\n"})
    w.install_engine()
    # Blocks on its stdin until cleanup, so the marker's pid stays live however
    # long the test takes (a fixed sleep could expire mid-test).
    holder = subprocess.Popen(["cat"], stdin=subprocess.PIPE)
    try:
        (w.home / ".genesis" / "update_in_progress.pid").write_text(f"{holder.pid}\n")
        argv = ["rebuild", "--to", m1] if pinned else ["rebuild"]
        res = w.plain_shell(*argv, "--wait", "0")
    finally:
        holder.stdin.close()
        holder.kill()
        holder.wait()
    assert res.returncode == (200 if pinned else 1), res.stderr
    assert "holds the deploy marker" in res.stderr


# ── usage ─────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("bad", ["abc1234", "z" * 40, "0" * 39])
def test_a_target_that_is_not_a_full_id_is_usage(dc, dc_ready, capsys, bad):
    w = dc_ready
    _live_on_base(w, dc)
    before = _snapshot(w)
    assert w.run(dc, "rebuild", "--to", bad) == 2
    assert "--to" in capsys.readouterr().err
    assert _snapshot(w) == before


def test_an_uppercase_id_is_read_as_its_lowercase(dc, dc_ready, capsys):
    w = dc_ready
    _live_on_base(w, dc)
    m1 = w.advance_main({"m1.txt": "1\n"})
    w.advance_main({"m2.txt": "2\n"})
    assert w.run(dc, "rebuild", "--to", m1.upper()) == 0, capsys.readouterr()
    assert w.rev("HEAD") == m1


def test_to_given_twice_is_usage(dc, dc_ready, capsys):
    w = dc_ready
    _live_on_base(w, dc)
    m1 = w.advance_main({"m1.txt": "1\n"})
    assert w.run(dc, "rebuild", "--to", m1, "--to", m1) == 2
    assert "once" in capsys.readouterr().err


def test_an_abbreviated_to_is_refused(dc, dc_ready, capsys):
    w = dc_ready
    _live_on_base(w, dc)
    m1 = w.advance_main({"m1.txt": "1\n"})
    before = _snapshot(w)
    assert w.run(dc, "rebuild", "--t", m1) == 2
    assert "spell --to in full" in capsys.readouterr().err
    assert _snapshot(w) == before


def test_existing_abbreviations_still_parse(dc, dc_ready, capsys):
    """D3: without --to nothing changes, so the abbreviations argparse accepts
    today (--expect-b / --expect-h) keep working."""
    w = dc_ready
    _live_on_base(w, dc)
    head = w.rev("HEAD")
    assert w.run(dc, "rebuild", "--expect-b", "live", "--expect-h", head) == 0, capsys.readouterr()


@pytest.mark.parametrize(
    ("argv", "says"),
    [
        (("--to", "abc1234"), "40-character"),
        (("--to", "z" * 40), "40-character"),
        (("--to", "--wait"), "40-character"),
        (("--to", "0" * 40, "--to", "1" * 40), "once"),
    ],
)
def test_the_shell_entry_refuses_a_malformed_to_before_the_lock(dc_world, argv, says):
    w = dc_world
    w.install_engine()
    lock = w.home / ".genesis" / "locks" / "update.lock"
    res = w.plain_shell("rebuild", *argv)
    assert res.returncode == 2, res.stderr
    assert says in res.stderr
    assert not lock.exists(), "the lock was taken before --to was checked"


def test_to_belongs_to_rebuild(dc, dc_ready, capsys):
    w = dc_ready
    _live_on_base(w, dc)
    assert w.run(dc, "drop", "feat/x", "--to", "0" * 40) == 2


def test_an_inherited_die_rc_cannot_turn_the_entrys_refusal_into_success(dc_world):
    w = dc_world
    w.install_engine()
    res = w.plain_shell("rebuild", "--wait", "x", extra_env=["_DIE_RC=0"])
    assert res.returncode == 1, res.stderr
    assert "whole number of seconds" in res.stderr


def test_a_failure_after_the_move_started_is_never_a_wait(dc, dc_ready, capsys, monkeypatch):
    """The switch fails and HEAD cannot then be read: the checkout may have
    changed, so this exits 1 even under --to (never a 200 the timer would retry),
    and the message does not claim nothing changed."""
    w = dc_ready
    _live_on_base(w, dc)
    m1 = w.advance_main({"m1.txt": "1\n"})
    real_git = dc.core.Repo.git
    real_resolve = dc.core.Repo.resolve
    switched = []

    def git(self, *args, **kw):
        if args[:1] == ("switch",):
            switched.append(args)
            return subprocess.CompletedProcess(["git", *args], 1, "", "post-checkout hook failed")
        return real_git(self, *args, **kw)

    def resolve(self, ref):
        if switched and ref == "HEAD":
            raise dc.core.Unknown("git cannot tell what HEAD names")
        return real_resolve(self, ref)

    monkeypatch.setattr(dc.core.Repo, "git", git)
    monkeypatch.setattr(dc.core.Repo, "resolve", resolve)
    assert w.run(dc, "rebuild", "--to", m1) == 1
    assert switched, "the switch was never reached"
    err = capsys.readouterr().err
    assert "move had started" in err and "nothing changed" not in err


def test_without_to_a_post_move_failure_keeps_its_old_message(dc, dc_ready, capsys, monkeypatch):
    """D3: without --to nothing changes, including the text callers match on
    (the Guardian's drop reads "nothing changed")."""
    w = dc_ready
    _live_on_base(w, dc)
    w.advance_main({"m1.txt": "1\n"})
    real_git = dc.core.Repo.git
    real_resolve = dc.core.Repo.resolve
    switched = []

    def git(self, *args, **kw):
        if args[:1] == ("switch",):
            switched.append(args)
            return subprocess.CompletedProcess(["git", *args], 1, "", "post-checkout hook failed")
        return real_git(self, *args, **kw)

    def resolve(self, ref):
        if switched and ref == "HEAD":
            raise dc.core.Unknown("git cannot tell what HEAD names")
        return real_resolve(self, ref)

    monkeypatch.setattr(dc.core.Repo, "git", git)
    monkeypatch.setattr(dc.core.Repo, "resolve", resolve)
    assert w.run(dc, "rebuild") == 1
    assert switched, "the switch was never reached"
    err = capsys.readouterr().err
    assert "nothing changed" in err and "move had started" not in err


def test_an_unreadable_live_refuses_under_to_never_a_wait(dc, dc_ready, capsys, monkeypatch):
    """D3: a `live` whose history cannot be read is refused (exit 1), never a 200
    wait the timer would retry silently."""
    w = dc_ready
    _live_on_base(w, dc)
    m1 = w.advance_main({"m1.txt": "1\n"})
    before = _snapshot(w)
    real_resolve = dc.core.Repo.resolve

    def resolve(self, ref):
        # Only the candidate check's own read (the preflight's earlier reads
        # refuse too under --to, AM-10: test_a_local_read_failing_under_to_refuses_never_waits).
        caller = sys._getframe(1).f_code.co_name
        if ref == dc.core.LIVE_REF and caller == "_refuse_candidates_present":
            raise dc.core.Unknown("git cannot tell what refs/heads/live names")
        return real_resolve(self, ref)

    monkeypatch.setattr(dc.core.Repo, "resolve", resolve)
    capsys.readouterr()
    assert w.run(dc, "rebuild", "--to", m1) == 1
    assert "carries candidate merges is not known" in capsys.readouterr().err
    monkeypatch.undo()
    assert _snapshot(w) == before


# (caller, ref) pairs: a real git read failing, keyed by the function asking.
_LOCAL_READS = [
    ("read_source", "HEAD"),  # before the fetch: the command's baseline
    ("read_source", "refs/heads/live"),  # before the fetch: `live`'s history
    ("cmd_rebuild", "refs/remotes/origin/main"),  # after the fetch: what it fetched
    ("_pin", "HEAD"),  # after the fetch: the pin rule's input (AM-10)
]


@pytest.mark.parametrize(("caller", "ref"), _LOCAL_READS)
def test_a_local_read_failing_under_to_refuses_never_waits(dc, dc_ready, capsys, monkeypatch, caller, ref):
    """AM-10: under --to only the rebuild's own fetch is a wait (200); any local
    read git cannot answer, before or after the fetch, is a refusal, exit 1."""
    w = dc_ready
    _live_on_base(w, dc)
    m1 = w.advance_main({"m1.txt": "1\n"})
    before = _snapshot(w)
    real_resolve = dc.core.Repo.resolve
    hit = []

    def resolve(self, name):
        if sys._getframe(1).f_code.co_name == caller and name == ref:
            hit.append(name)
            raise dc.core.Unknown(f"git cannot tell what {name} names")
        return real_resolve(self, name)

    monkeypatch.setattr(dc.core.Repo, "resolve", resolve)
    capsys.readouterr()
    assert w.run(dc, "rebuild", "--to", m1) == 1
    assert hit, f"{caller} never read {ref}"
    assert "under --to this is a refusal, not a wait" in capsys.readouterr().err
    monkeypatch.undo()
    assert _snapshot(w) == before


def test_without_to_a_failing_local_read_keeps_its_old_message(dc, dc_ready, capsys, monkeypatch):
    """Without --to nothing changes, the message included."""
    w = dc_ready
    _live_on_base(w, dc)
    real_resolve = dc.core.Repo.resolve

    def resolve(self, name):
        if sys._getframe(1).f_code.co_name == "read_source" and name == "HEAD":
            raise dc.core.Unknown("git cannot tell what HEAD names")
        return real_resolve(self, name)

    monkeypatch.setattr(dc.core.Repo, "resolve", resolve)
    capsys.readouterr()
    assert w.run(dc, "rebuild") == 1
    err = capsys.readouterr().err
    assert "could not be established" in err and "refusal, not a wait" not in err
