"""The dashboard's deployed-state reading (genesis.observability.snapshots.deployed_state).

Real git repositories; only the status script and the engine's ``list --json``
are stubbed (each has its own contract tests). What the card must get right: every
commit this machine holds or runs that origin/main does not, labelled with the
candidate and PR it came from; the server's step with the checkout as the status
script judges it; and never a green value for something it could not read.
"""

from __future__ import annotations

import importlib
import json
import os
import subprocess
from pathlib import Path

import pytest

ds = importlib.import_module("genesis.observability.snapshots.deployed_state")
dh = importlib.import_module("genesis.observability.snapshots.deploy_health")

REBUILD = "deploy-candidates@localhost.invalid"


def _g(repo: Path, *args: str, email: str = "t@example.org") -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": email,
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": email,
    }
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env
    ).stdout.strip()


def _commit(repo: Path, name: str, msg: str, *, email: str = "t@example.org") -> str:
    (repo / name).write_text(msg + "\n")
    _g(repo, "add", name)
    _g(repo, "commit", "-q", "-m", msg, email=email)
    return _g(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    """main at c1 -> c2, origin/main at c2 (as fetched), a scripts/ dir with the
    engine core the collector loads by path."""
    root = tmp_path / "genesis"
    root.mkdir()
    _g(root, "init", "-q", "-b", "main")
    _commit(root, "a.txt", "c1")
    c2 = _commit(root, "b.txt", "c2")
    _g(root, "update-ref", "refs/remotes/origin/main", c2)
    _g(root, "remote", "add", "origin", "https://example.invalid/repo.git")
    scripts = root / "scripts"
    scripts.mkdir()
    real = Path(__file__).resolve().parents[2] / "scripts" / "deploy_candidates_core.py"
    (scripts / "deploy_candidates_core.py").write_text(real.read_text())
    return root


@pytest.fixture
def world(repo, monkeypatch, tmp_path):
    """Stubs for the status script and the engine; tests set what they report."""
    state = {
        "serving": None,
        "bracket": "unknown (the boot commit is unknown: test)",
        "engine": None,
        "status_rc": 0,
        "status_answers": True,
        "detail": [],
    }

    def probe(argv, timeout):
        if not state["status_answers"]:
            return None
        head = _g(repo, "rev-parse", "HEAD")
        lines = [
            f"serving: {state['serving'] or 'unknown (no unit in this test)'}",
            "server-state: active inactive",
            f"head: {head}",
            f"bracket: {state['bracket']}",
        ]
        lines += [f"  {d}" for d in state["detail"]]
        return state["status_rc"], "\n".join(lines) + "\n"

    monkeypatch.setattr(dh, "_run_probe", probe)
    monkeypatch.setattr(dh, "_observe_engine", lambda repo_, timeout: state["engine"])
    monkeypatch.setattr(
        dh,
        "collect_main_checkout_dirty",
        lambda repo_: {"status": "clean", "count": 0, "paths": []},
    )
    home = tmp_path / "home"
    home.mkdir()
    state["home"] = home
    return state


def _engine(listed=(), holds=(), tip=None):
    return {
        "version": 1,
        "manifest": {"state": "ok", "reason": None},
        "base": None,
        "listed": [dict(c) for c in listed],
        "live": {"tip": tip, "holds": [dict(h) for h in holds], "reason": None},
    }


def _read(repo, world):
    return ds.collect(repo, world["home"])


# --- the server ------------------------------------------------------------------


def test_everything_equal_reads_in_step_with_nothing_not_on_main(repo, world):
    world["serving"] = _g(repo, "rev-parse", "HEAD")
    world["bracket"] = "b1-0123456789abcdef01234567"
    world["engine"] = _engine()
    r = _read(repo, world)
    assert r["serving"]["in_step"] is True
    assert r["serving"]["commit"] == world["serving"]
    assert r["not_on_main"] == []
    assert (r["checkout"]["behind"], r["checkout"]["ahead"]) == (0, 0)


def test_a_server_behind_the_checkout_is_not_in_step_with_the_scripts_own_reason(repo, world):
    world["serving"] = _g(repo, "rev-parse", "HEAD~1")
    world["bracket"] = (
        "unknown (HEAD's runtime files differ from the ones the server booted from (restart first))"
    )
    world["detail"] = ["PENDING: the running server has not loaded these changes."]
    r = _read(repo, world)
    assert r["serving"]["in_step"] is False
    assert r["serving"]["not_in_step_because"].startswith("HEAD's runtime files differ")
    assert r["serving"]["detail"] == ["PENDING: the running server has not loaded these changes."]


def test_a_status_script_that_does_not_answer_is_unknown_never_in_step(repo, world):
    world["status_answers"] = False
    r = _read(repo, world)
    assert (r["serving"]["commit"], r["serving"]["in_step"]) == (None, None)
    assert r["serving"]["reason"]
    assert ds.summary(r)["serving"] == {"known": False, "in_step": None}
    assert r["verdict"]["server"] == "unknown"


@pytest.mark.parametrize(
    ("why", "in_step"),
    [
        ("HEAD's runtime files differ from the ones the server booted from (restart first)", False),
        ("since the boot, HEAD has held other runtime files (at abc), which the server imports lazily and may run (restart first)", False),
        ("uncommitted runtime edits: src/x.py", False),
        ("the server's MainPID is unreadable", None),
        ("the server's invocation id is unreadable", None),
        ("the ignored runtime overrides are unreadable", None),
        ("the scripts the server runs cannot be read at HEAD", None),
        ("cannot compare the runtime files HEAD has held since the boot with the boot commit's", None),
    ],
)
def test_only_an_established_difference_reads_out_of_step(repo, world, why, in_step):
    """deploy_status.sh withholds its token for a difference AND for an input it
    could not read; only the first says the server does not run the checkout."""
    world["serving"] = _g(repo, "rev-parse", "HEAD")
    world["bracket"] = f"unknown ({why})"
    world["engine"] = _engine()
    r = _read(repo, world)
    assert r["serving"]["in_step"] is in_step
    assert r["verdict"]["server"] == ("attention" if in_step is False else "unknown")


def test_a_candidate_re_pinned_since_the_rebuild_is_not_shown_on_live(repo, world):
    """live holds the branch at its old head; the manifest pins a new one."""
    world["engine"] = _engine(
        listed=[{"branch": "feat/a", "head": "b" * 40, "in_checkout": False, "pr": 3}],
        holds=[{"branch": "feat/a", "head": "a" * 40}],
    )
    r = _read(repo, world)
    assert r["live"]["listed"][0]["held"] is False
    assert r["live"]["held_unlisted"] == []


def test_an_unknown_serving_commit_is_unknown_even_with_a_token_like_bracket(repo, world):
    world["serving"] = None
    world["bracket"] = "b1-0123456789abcdef01234567"
    r = _read(repo, world)
    assert r["serving"]["in_step"] is None


# --- commits not on origin/main ---------------------------------------------------


def test_a_local_commit_on_main_is_listed_on_disk_as_a_local_commit(repo, world):
    world["engine"] = _engine()
    sha = _commit(repo, "c.txt", "local fix not pushed")
    r = _read(repo, world)
    assert r["not_on_main"] == [
        {
            "sha": sha,
            "subject": "local fix not pushed",
            "where": "disk",
            "sources": ["local commit"],
        }
    ]
    assert r["checkout"]["ahead"] == 1


def test_a_commit_only_the_running_server_has_is_listed_as_running(repo, world):
    world["engine"] = _engine()
    gone = _commit(repo, "c.txt", "tried then reset")
    _g(repo, "reset", "-q", "--hard", "HEAD~1")
    world["serving"] = gone
    r = _read(repo, world)
    assert [(c["sha"], c["where"]) for c in r["not_on_main"]] == [(gone, "running")]
    assert ds.summary(r)["running_not_on_disk"] == 1


def test_live_commits_carry_their_candidate_and_pr_and_the_rebuild_merge_its_own_label(repo, world):
    base = _g(repo, "rev-parse", "HEAD")
    _g(repo, "checkout", "-q", "-b", "feat/a")
    cand = _commit(repo, "c.txt", "candidate work")
    _g(repo, "checkout", "-q", "-b", "live", base)
    _g(
        repo,
        "merge",
        "-q",
        "--no-ff",
        "-m",
        "rebuild: feat/a\n\nDeploy-rebuild: 1",
        "feat/a",
        email=REBUILD,
    )
    merge = _g(repo, "rev-parse", "HEAD")
    world["engine"] = _engine(
        listed=[{"branch": "feat/a", "head": cand, "in_checkout": True, "pr": 42}],
        holds=[{"branch": "feat/a", "head": cand}],
        tip=merge,
    )
    world["serving"] = merge
    r = _read(repo, world)
    by_sha = {c["sha"]: c for c in r["not_on_main"]}
    assert by_sha[cand]["sources"] == ["feat/a (PR #42)"]
    assert by_sha[merge]["sources"] == ["live rebuild merge"]
    assert {c["where"] for c in r["not_on_main"]} == {"both"}
    assert r["live"]["listed"] == [
        {"branch": "feat/a", "pr": 42, "head": cand, "held": True, "content_in_main": False}
    ]
    assert r["live"]["checked_out"] is True
    assert r["checkout"]["branch"] == "live"
    assert r["checkout"]["main_vs_origin"] == {"behind": 0, "ahead": 0}


def test_a_commit_in_two_stacked_candidates_carries_both_labels(repo, world):
    base = _g(repo, "rev-parse", "HEAD")
    _g(repo, "checkout", "-q", "-b", "feat/a")
    first = _commit(repo, "c.txt", "lower")
    _g(repo, "checkout", "-q", "-b", "feat/b")
    _commit(repo, "d.txt", "upper")
    upper = _g(repo, "rev-parse", "HEAD")
    _g(repo, "checkout", "-q", "main")
    _g(repo, "reset", "-q", "--hard", base)
    _g(repo, "merge", "-q", "--ff-only", "feat/b")
    world["engine"] = _engine(
        holds=[{"branch": "feat/a", "head": first}, {"branch": "feat/b", "head": upper}]
    )
    r = _read(repo, world)
    by_sha = {c["sha"]: c["sources"] for c in r["not_on_main"]}
    assert by_sha[first] == ["feat/a", "feat/b"]
    assert by_sha[upper] == ["feat/b"]


def test_a_squash_merged_candidate_reads_as_content_already_in_main(repo, world):
    base = _g(repo, "rev-parse", "HEAD")
    _g(repo, "checkout", "-q", "-b", "feat/done")
    done = _commit(repo, "c.txt", "merged upstream as a squash")
    _g(repo, "checkout", "-q", "-b", "feat/open", base)
    open_ = _commit(repo, "d.txt", "still open")
    _g(repo, "checkout", "-q", "main")
    (repo / "c.txt").write_text("merged upstream as a squash\n")
    _g(repo, "add", "c.txt")
    _g(repo, "commit", "-q", "-m", "squash of feat/done")
    _g(repo, "update-ref", "refs/remotes/origin/main", _g(repo, "rev-parse", "HEAD"))
    world["engine"] = _engine(
        listed=[
            {"branch": "feat/done", "head": done, "in_checkout": False, "pr": 1},
            {"branch": "feat/open", "head": open_, "in_checkout": False, "pr": None},
        ]
    )
    r = _read(repo, world)
    assert {c["branch"]: c["content_in_main"] for c in r["live"]["listed"]} == {
        "feat/done": True,
        "feat/open": False,
    }
    assert {c["branch"]: c["held"] for c in r["live"]["listed"]} == {
        "feat/done": False,
        "feat/open": False,
    }


def test_a_leftover_live_branch_already_in_main_is_reported(repo, world):
    _g(repo, "branch", "live", "HEAD~1")
    world["engine"] = _engine()
    r = _read(repo, world)
    assert r["live"]["branch_tip"] == _g(repo, "rev-parse", "HEAD~1")
    assert (r["live"]["checked_out"], r["live"]["branch_in_origin_main"]) == (False, True)


def test_no_origin_main_is_said_never_an_empty_list(repo, world):
    _g(repo, "update-ref", "-d", "refs/remotes/origin/main")
    r = _read(repo, world)
    assert r["not_on_main"] is None and r["not_on_main_reason"]
    assert ds.summary(r)["not_on_main"] is None


def test_an_engine_that_does_not_answer_is_said_never_zero_candidates(repo, world):
    world["engine"] = None
    r = _read(repo, world)
    assert r["live"]["listed"] is None and r["live"]["reason"]
    assert ds.summary(r)["live"]["listed"] is None


def test_behind_counts_commits_origin_main_has_that_the_checkout_lacks(repo, world):
    _g(repo, "reset", "-q", "--hard", "HEAD~1")
    world["engine"] = _engine()
    r = _read(repo, world)
    assert (r["checkout"]["behind"], r["checkout"]["ahead"]) == (1, 0)


# --- how fresh origin/main is --------------------------------------------------------


def test_origin_read_time_takes_the_newer_of_the_reflog_and_a_fetch_head_naming_main(repo, world):
    git_dir = Path(_g(repo, "rev-parse", "--absolute-git-dir"))
    fetch_head = git_dir / "FETCH_HEAD"
    fetch_head.write_text("abc\t\tbranch 'main' of https://example.invalid/repo\n")
    os.utime(fetch_head, (2_000_000_000, 2_000_000_000))
    world["engine"] = _engine()
    r = _read(repo, world)
    assert r["checkout"]["origin_read_at"].startswith("2033-05-18")
    fetch_head.write_text("abc\t\tbranch 'other' of https://example.invalid/repo\n")
    os.utime(fetch_head, (2_000_000_000, 2_000_000_000))
    r = _read(repo, world)
    assert not (r["checkout"]["origin_read_at"] or "").startswith("2033")


def test_a_fetch_of_another_remotes_main_is_not_a_read_of_origin(repo, world):
    git_dir = Path(_g(repo, "rev-parse", "--absolute-git-dir"))
    fetch_head = git_dir / "FETCH_HEAD"
    fetch_head.write_text("abc\t\tbranch 'main' of https://example.invalid/private\n")
    os.utime(fetch_head, (2_000_000_000, 2_000_000_000))
    world["engine"] = _engine()
    r = _read(repo, world)
    assert not (r["checkout"]["origin_read_at"] or "").startswith("2033")


# --- what any caller may read -------------------------------------------------------


# --- the verdict per row: ok only for what the reading established ---------------------


def test_everything_in_step_reads_ok_on_every_row(repo, world):
    world["serving"] = _g(repo, "rev-parse", "HEAD")
    world["bracket"] = "b1-0123456789abcdef01234567"
    world["engine"] = _engine()
    r = _read(repo, world)
    assert r["verdict"] == dict.fromkeys(
        ("server", "not_on_main", "behind", "live", "dirty", "host_guardian"), "ok"
    )
    assert ds.summary(r)["verdict"] == r["verdict"]


@pytest.mark.parametrize("state", ["error", "foreign"])
def test_a_manifest_the_engine_cannot_read_is_unknown_never_ok(repo, world, state):
    world["engine"] = _engine()
    world["engine"]["manifest"] = {"state": state, "reason": "unreadable"}
    assert _read(repo, world)["verdict"]["live"] == "unknown"


def test_an_engine_that_does_not_answer_is_unknown_never_ok(repo, world):
    world["engine"] = None
    assert _read(repo, world)["verdict"]["live"] == "unknown"


def test_what_live_holds_unread_is_unknown_and_labels_say_so(repo, world):
    world["engine"] = _engine(listed=[{"branch": "feat/a", "head": "a" * 40, "in_checkout": False, "pr": 1}])
    world["engine"]["live"]["holds"] = None
    sha = _commit(repo, "c.txt", "something on disk")
    r = _read(repo, world)
    assert r["live"]["held_unlisted"] is None
    assert r["live"]["listed"][0]["held"] is None
    assert r["verdict"]["live"] == "attention"  # one candidate is listed either way
    assert [c["sources"] for c in r["not_on_main"] if c["sha"] == sha] == [
        ["unlabelled (what live holds is unreadable)"]
    ]
    world["engine"]["listed"] = []
    assert _read(repo, world)["verdict"]["live"] == "unknown"


def test_a_candidate_held_but_no_longer_listed_needs_attention(repo, world):
    world["engine"] = _engine(holds=[{"branch": "feat/gone", "head": "a" * 40}])
    r = _read(repo, world)
    assert r["live"]["held_unlisted"] == ["feat/gone"]
    assert r["verdict"]["live"] == "attention"


def test_a_running_side_that_cannot_be_read_is_unknown_never_none(repo, world, monkeypatch):
    world["serving"] = _g(repo, "rev-parse", "HEAD")
    world["engine"] = _engine()
    real = ds._log

    def failing(repo_, rng):
        return None if rng.endswith(world["serving"]) else real(repo_, rng)

    monkeypatch.setattr(ds, "_log", failing)
    r = _read(repo, world)
    assert r["running_reason"]
    assert r["verdict"]["not_on_main"] == "unknown"
    assert ds.summary(r)["running_not_on_disk"] is None


def test_a_serving_commit_not_in_this_clone_is_unknown_never_ok(repo, world):
    world["serving"] = "f" * 40
    world["engine"] = _engine()
    r = _read(repo, world)
    assert r["running_reason"] and r["verdict"]["not_on_main"] == "unknown"


def test_a_guardian_configured_but_unread_is_unknown(repo, world, monkeypatch):
    (world["home"] / "guardian_remote.yaml").write_text("host: example.invalid\n")
    monkeypatch.setattr(dh, "collect_host_gateway", lambda *a, **k: {"status": "no_data"})
    world["engine"] = _engine()
    assert _read(repo, world)["verdict"]["host_guardian"] == "unknown"


def test_no_guardian_on_the_install_is_ok_and_says_so(repo, world):
    world["engine"] = _engine()
    r = _read(repo, world)
    assert r["host_guardian"] == {"status": "not_installed"}
    assert r["verdict"]["host_guardian"] == "ok"


@pytest.mark.parametrize(("status", "verdict"), [("dirty", "attention"), ("unknown", "unknown"), ("not_deploy_root", "unknown")])
def test_edits_are_ok_only_when_the_tree_is_read_clean(repo, world, monkeypatch, status, verdict):
    monkeypatch.setattr(dh, "collect_main_checkout_dirty", lambda repo_: {"status": status, "count": 1, "paths": []})
    world["engine"] = _engine()
    assert _read(repo, world)["verdict"]["dirty"] == verdict


def test_a_leftover_live_branch_not_in_main_needs_attention(repo, world):
    _g(repo, "checkout", "-q", "-b", "live")
    _commit(repo, "c.txt", "only on live")
    _g(repo, "checkout", "-q", "main")
    world["engine"] = _engine()
    r = _read(repo, world)
    assert r["live"]["branch_in_origin_main"] is False
    assert r["verdict"]["live"] == "attention"


def test_the_summary_carries_no_names_subjects_or_paths(repo, world):
    world["serving"] = _g(repo, "rev-parse", "HEAD")
    world["bracket"] = "b1-0123456789abcdef01234567"
    world["detail"] = ["secret-detail-line"]
    _commit(repo, "c.txt", "secret-subject-line")
    _g(repo, "branch", "live", "HEAD")
    world["engine"] = _engine(
        listed=[
            {
                "branch": "feat/secret-branch",
                "head": _g(repo, "rev-parse", "HEAD"),
                "in_checkout": True,
                "pr": 9,
            }
        ],
        holds=[{"branch": "feat/secret-branch", "head": _g(repo, "rev-parse", "HEAD")}],
    )
    monkey = dh.collect_main_checkout_dirty
    try:
        dh.collect_main_checkout_dirty = lambda repo_: {
            "status": "dirty",
            "count": 1,
            "paths": ["secret/path.py"],
        }
        r = _read(repo, world)
    finally:
        dh.collect_main_checkout_dirty = monkey
    text = json.dumps(ds.summary(r))
    for leak in (
        "secret-subject-line",
        "secret-branch",
        "secret/path.py",
        "secret-detail-line",
        world["serving"],
    ):
        assert leak not in text, leak
    assert ds.summary(r)["not_on_main"] == 1 and ds.summary(r)["detail_hidden"] is True


def test_a_collector_failure_is_an_error_never_a_green_reading(repo, world, monkeypatch):
    monkeypatch.setattr(ds, "_checkout", lambda repo_, now: 1 / 0)
    r = _read(repo, world)
    assert r == {"error": "collector failed: ZeroDivisionError"}
    assert ds.summary(r) == {"error": "collector failed: ZeroDivisionError", "detail_hidden": True}
