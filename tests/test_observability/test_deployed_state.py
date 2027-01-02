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
from datetime import UTC, datetime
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
        "runtime_edits": "none",
    }

    def probe(argv, timeout):
        if not state["status_answers"]:
            return None
        head = state.get("status_head") or _g(repo, "rev-parse", "HEAD")
        lines = [
            f"serving: {state['serving'] or 'unknown (no unit in this test)'}",
            "server-state: active inactive",
            f"head: {head}",
            f"runtime-edits: {state['runtime_edits']}",
        ]
        if state["bracket"] is not None:
            lines.append(f"bracket: {state['bracket']}")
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
    # The reading's identity reads no real systemd and no real manifest.
    monkeypatch.setattr(ds, "_server_invocation", lambda: "inv-test", raising=False)
    monkeypatch.setattr(ds, "_manifest_path", lambda: home / "deploy_manifest.json", raising=False)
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
    server = ds.summary(r)["facts"]["server"]
    assert (server["commit_known"], server["in_step"], server["words"]) == (False, None, "commit unknown")
    assert r["verdict"]["server"] == "unknown"


@pytest.mark.parametrize(
    ("why", "in_step", "edits"),
    [
        ("HEAD's runtime files differ from the ones the server booted from (restart first)", False, "none"),
        ("since the boot, HEAD has held other runtime files (at abc), which the server imports lazily and may run (restart first)", False, "none"),
        ("uncommitted runtime edits: 1 paths: src/x.py", False, "1 paths: src/x.py"),
        ("uncommitted runtime edits: unreadable", None, "unreadable"),
        ("the server's MainPID is unreadable", None, "none"),
        ("the server's invocation id is unreadable", None, "none"),
        ("the ignored runtime overrides are unreadable", None, "none"),
        ("the scripts the server runs cannot be read at HEAD", None, "none"),
        ("cannot compare the runtime files HEAD has held since the boot with the boot commit's", None, "none"),
    ],
)
def test_only_an_established_difference_reads_out_of_step(repo, world, why, in_step, edits):
    """deploy_status.sh withholds its token for a difference AND for an input it
    could not read; only the first says the server does not run the checkout.
    Edits are judged from the script's runtime-edits field, not the bracket's prose."""
    world["serving"] = _g(repo, "rev-parse", "HEAD")
    world["runtime_edits"] = edits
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
    world["serving"] = _g(repo, "rev-parse", "HEAD")  # the running side is read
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
    assert ds.summary(r)["facts"]["not_on_main"]["running_only"] == 1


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
    assert ds.summary(r)["facts"]["not_on_main"]["n"] is None


def test_an_engine_that_does_not_answer_is_said_never_zero_candidates(repo, world):
    world["engine"] = None
    r = _read(repo, world)
    assert r["live"]["listed"] is None and r["live"]["reason"]
    assert ds.summary(r)["facts"]["listed"]["n"] is None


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
    assert ds.summary(r)["facts"]["not_on_main"]["running_only"] is None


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
    assert ds.summary(r)["facts"]["not_on_main"]["n"] == 1 and ds.summary(r)["detail_hidden"] is True


def test_a_collector_failure_is_an_error_never_a_green_reading(repo, world, monkeypatch):
    monkeypatch.setattr(ds, "_checkout", lambda repo_, now: 1 / 0)
    r = _read(repo, world)
    assert r == {"error": "collector failed: ZeroDivisionError"}
    assert ds.summary(r) == {"error": "collector failed: ZeroDivisionError", "detail_hidden": True}


# --- round 2: an unknown input is never shown as a known value ----------------------
#
# One test per member of the class "a card row stating more than its reading
# established" (M1-M15, L1). Each feeds the unknown input and asserts both the
# verdict and the words the card shows, which come from the reading's facts block.


def _fail_git(monkeypatch, match, rc=-1):
    """git fails (rc -1 timeout, -2 exec failure, 128 error) for the calls ``match`` picks."""
    real = ds._run_git

    def run(repo_, *args, timeout):
        if match(args):
            return rc, "", "timeout" if rc == -1 else "failed"
        return real(repo_, *args, timeout=timeout)

    monkeypatch.setattr(ds, "_run_git", run)


@pytest.mark.parametrize(
    ("rc", "absent_rc", "kind"),
    [
        (0, (1,), "value"),
        (1, (1,), "absent"),
        (1, (), "failed"),
        (128, (1,), "failed"),
        (-1, (1,), "failed"),
        (-2, (1,), "failed"),
    ],
)
def test_a_git_read_tells_a_value_absence_and_failure_apart(repo, monkeypatch, rc, absent_rc, kind):
    """rc 1 is "not there" only where git documents it (rev-parse -q --verify,
    symbolic-ref -q); any other rc, including the runner's -1 timeout and -2 exec
    failure, is a failed read with a reason."""
    monkeypatch.setattr(ds, "_run_git", lambda repo_, *a, timeout: (rc, "out\n" if rc == 0 else "", "err"))
    got = ds._git(repo, "rev-parse", "-q", "--verify", "x", absent_rc=absent_rc)
    assert (got.value is not None, got.absent, bool(got.failed)) == {
        "value": (True, False, False),
        "absent": (False, True, False),
        "failed": (False, False, True),
    }[kind]


def test_m1_unreadable_runtime_edits_leave_the_step_unknown(repo, world):
    world["serving"] = _g(repo, "rev-parse", "HEAD")
    world["runtime_edits"] = "unreadable"
    world["bracket"] = "unknown (uncommitted runtime edits: unreadable)"
    world["engine"] = _engine()
    r = _read(repo, world)
    assert r["serving"]["in_step"] is None
    assert r["verdict"]["server"] == "unknown"
    assert r["facts"]["server"]["words"] == "step unknown"  # the commit is known
    assert r["facts"]["line"].startswith("Server step unknown · ")


def test_a_serving_reason_survives_a_missing_bracket_line(repo, world):
    world["bracket"] = None
    r = _read(repo, world)
    assert r["serving"]["reason"] == "unknown (no unit in this test)"
    assert r["facts"]["server"]["words"] == "commit unknown"


def test_m2_an_unread_held_set_is_never_zero_on_live(repo, world):
    world["engine"] = _engine(
        listed=[
            {"branch": "feat/a", "head": "a" * 40, "in_checkout": False, "pr": 1},
            {"branch": "feat/b", "head": "b" * 40, "in_checkout": False, "pr": 2},
        ]
    )
    world["engine"]["live"]["holds"] = None
    r = _read(repo, world)
    assert r["verdict"]["live"] == "attention"
    held = r["facts"]["held"]
    assert (held["n"], held["unknown"]) == (None, 2)
    assert r["facts"]["live"]["words"] == "2 listed, ? on live, ? held but no longer listed"


@pytest.mark.parametrize(
    ("status", "reason"),
    [("unknown", "timed out after 5s"), ("deploying", None), ("not_deploy_root", None)],
)
def test_m4_m6_an_unread_edit_check_shows_no_file_count(repo, world, monkeypatch, status, reason):
    """deploy health reports count 0 for every state it did not read."""
    got = {"status": status, "count": 0, "paths": []}
    if reason:
        got["reason"] = reason
    monkeypatch.setattr(dh, "collect_main_checkout_dirty", lambda repo_: got)
    world["engine"] = _engine()
    r = _read(repo, world)
    assert r["verdict"]["dirty"] == "unknown"
    dirty = r["facts"]["dirty"]
    assert (dirty["n"], dirty["unknown"]) == (None, None)
    assert dirty["words"] == f"? tracked file(s) ({status})"
    assert dirty["reason"] == (reason or status)
    # M6: the overview line names the unread check instead of dropping it.
    assert " · edits ? · " in r["facts"]["line"]


def test_a_clean_tree_is_none_and_a_dirty_one_is_counted(repo, world, monkeypatch):
    """R10: clean answers the tracked-edit question only (untracked files are not
    checked), so it says "no tracked edits", never a bare "none"."""
    world["engine"] = _engine()
    r = _read(repo, world)
    assert r["facts"]["dirty"]["words"] == "no tracked edits" and "edit" not in r["facts"]["line"]
    monkeypatch.setattr(
        dh, "collect_main_checkout_dirty", lambda repo_: {"status": "dirty", "count": 3, "paths": []}
    )
    r = _read(repo, world)
    assert r["facts"]["dirty"]["words"] == "3 tracked file(s)"
    assert " · 3 edited file(s) · " in r["facts"]["line"]


def test_m8_a_running_side_unread_is_a_lower_bound_in_the_card_and_the_line(repo, world, monkeypatch):
    world["serving"] = _g(repo, "rev-parse", "HEAD")
    world["engine"] = _engine()
    _commit(repo, "c.txt", "on disk only")
    real = ds._log

    def failing(repo_, rng):
        return None if rng.endswith(world["serving"]) else real(repo_, rng)

    monkeypatch.setattr(ds, "_log", failing)
    r = _read(repo, world)
    assert r["verdict"]["not_on_main"] == "attention"
    fact = r["facts"]["not_on_main"]
    assert (fact["n"], fact["unknown"]) == (1, None)
    assert fact["words"] == "≥1 commit(s) (running side unread)"
    assert "≥1 commit(s) not on origin/main (running side unread)" in r["facts"]["line"]


def test_m9_a_hold_whose_commits_cannot_be_listed_never_labels_a_local_commit(repo, world, monkeypatch):
    world["engine"] = _engine(holds=[{"branch": "feat/a", "head": "a" * 40}])
    sha = _commit(repo, "c.txt", "something on disk")
    _fail_git(monkeypatch, lambda args: args[0] == "rev-list" and args[-1].endswith("a" * 40))
    r = _read(repo, world)
    assert [c["sources"] for c in r["not_on_main"] if c["sha"] == sha] == [
        ["unlabelled (feat/a's commits unreadable)"]
    ]


def test_m9_a_hold_with_no_usable_head_never_labels_a_local_commit(repo, world):
    world["engine"] = _engine(holds=[{"branch": "feat/a"}])
    sha = _commit(repo, "c.txt", "something on disk")
    r = _read(repo, world)
    assert [c["sources"] for c in r["not_on_main"] if c["sha"] == sha] == [
        ["unlabelled (feat/a's commits unreadable)"]
    ]


@pytest.mark.parametrize("rc", [-1, -2, 128])
def test_m10_a_live_ref_that_cannot_be_read_is_not_no_live_branch(repo, world, monkeypatch, rc):
    world["engine"] = _engine()
    _fail_git(monkeypatch, lambda args: args[:1] == ("rev-parse",) and args[-1].startswith("refs/heads/live"), rc)
    r = _read(repo, world)
    assert r["live"]["branch_tip"] is None and r["live"]["branch_tip_reason"]
    assert r["verdict"]["live"] == "unknown"
    assert r["facts"]["live"]["branch_exists"] is None
    assert r["facts"]["live"]["words"] == "0 listed, 0 on live · whether a live branch exists is unknown"


def _on_live(repo):
    _g(repo, "checkout", "-q", "-b", "live")


def test_m11_an_unreadable_current_branch_is_not_off_live(repo, world, monkeypatch):
    _on_live(repo)
    (world["home"] / "guardian_remote.yaml").write_text("host: example.invalid\n")
    monkeypatch.setattr(dh, "collect_host_gateway", lambda *a, **k: {"status": "ok"})
    world["engine"] = _engine()
    _fail_git(monkeypatch, lambda args: args[0] == "symbolic-ref")
    r = _read(repo, world)
    assert r["checkout"]["branch"] is None and r["checkout"]["branch_reason"]
    assert r["live"]["checked_out"] is None
    assert r["facts"]["checkout"]["on_live"] is None
    # Whether to compare local main, and the Guardian up to live's base, is unknown.
    assert r["checkout"]["main_vs_origin"] == {"behind": None, "ahead": None}
    assert r["verdict"]["behind"] == "unknown"
    assert r["host_guardian"]["status"] == "unknown"
    assert r["verdict"]["host_guardian"] == "unknown"
    assert r["verdict"]["live"] == "unknown"
    assert r["facts"]["live"]["words"] == (
        "0 listed, 0 on live · a live branch exists; whether it is checked out is unknown"
    )


def test_a_detached_head_is_no_branch_not_an_unknown_one(repo, world):
    _g(repo, "checkout", "-q", "--detach")
    world["engine"] = _engine()
    r = _read(repo, world)
    assert r["checkout"]["branch"] is None and r["checkout"].get("branch_reason") is None
    assert r["facts"]["checkout"]["on_live"] is False


def test_m12_an_unreadable_local_main_leaves_behind_unknown(repo, world, monkeypatch):
    _on_live(repo)
    world["engine"] = _engine()
    _fail_git(monkeypatch, lambda args: args[:1] == ("rev-parse",) and args[-1].startswith("refs/heads/main"), 128)
    r = _read(repo, world)
    assert r["checkout"]["main_vs_origin"] == {"behind": None, "ahead": None}
    assert r["verdict"]["behind"] == "unknown"
    assert r["facts"]["behind"]["words"] == "0 commit(s) · local main: ? ahead, ? behind"


def _freeze_clock(monkeypatch, at: datetime) -> None:
    """One clock for the collector's ``now`` (review 832: no wall-clock dependence)."""

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return at if tz is None else at.astimezone(tz)

    monkeypatch.setattr(ds, "datetime", Frozen)


def test_m13_the_origin_read_age_is_an_upper_bound_rounded_up(repo, world, monkeypatch):
    at = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
    _freeze_clock(monkeypatch, at)
    monkeypatch.setattr(ds, "_origin_read_at", lambda repo_: at.timestamp() - 89.4)
    world["engine"] = _engine()
    r = _read(repo, world)
    assert r["checkout"]["origin_read_age_s"] == 90
    # Relative to the reading, whose own time the page shows: never "ago", which
    # a reading kept or shown later would overstate as fresh.
    assert r["facts"]["origin_read"]["words"] == "origin/main read at most 2 min before this reading"
    assert r["facts"]["line"].endswith(" · origin/main read at most 2 min before this reading")
    assert "ago" not in json.dumps(r["facts"])


def test_m14_an_unknown_origin_read_time_is_said(repo, world, monkeypatch):
    monkeypatch.setattr(ds, "_origin_read_at", lambda repo_: None)
    world["engine"] = _engine()
    r = _read(repo, world)
    assert r["facts"]["origin_read"]["words"] == "origin/main read time unknown"
    assert r["facts"]["line"].endswith(" · origin/main read time unknown")


def test_l1_a_hold_with_no_head_leaves_its_candidate_unknown(repo, world):
    world["engine"] = _engine(
        listed=[
            {"branch": "feat/a", "head": "a" * 40, "in_checkout": False, "pr": 1},
            {"branch": "feat/b", "head": "b" * 40, "in_checkout": False, "pr": 2},
        ],
        holds=[{"branch": "feat/a", "head": "a" * 40}, {"branch": "feat/b"}],
    )
    r = _read(repo, world)
    assert {c["branch"]: c["held"] for c in r["live"]["listed"]} == {"feat/a": True, "feat/b": None}
    assert r["live"]["held_unlisted"] == []
    held = r["facts"]["held"]
    assert (held["n"], held["unknown"]) == (1, 1)
    assert r["facts"]["live"]["words"] == "2 listed, 1 on live, 1 unknown"


def test_l1_an_unattributed_hold_leaves_every_unmatched_candidate_unknown(repo, world):
    """A rebuild merge with no Candidate: line is reported as branch "?"."""
    world["engine"] = _engine(
        listed=[
            {"branch": "feat/a", "head": "a" * 40, "in_checkout": False, "pr": 1},
            {"branch": "feat/b", "head": "b" * 40, "in_checkout": False, "pr": 2},
        ],
        holds=[{"branch": "feat/a", "head": "a" * 40}, {"branch": "?", "head": "c" * 40}],
    )
    r = _read(repo, world)
    assert {c["branch"]: c["held"] for c in r["live"]["listed"]} == {"feat/a": True, "feat/b": None}
    assert r["live"]["held_unlisted"] is None
    assert r["verdict"]["live"] == "attention"
    assert r["facts"]["live"]["words"] == "2 listed, 1 on live, 1 unknown, ? held but no longer listed"


def test_a_failed_origin_read_is_not_said_to_be_absent(repo, world, monkeypatch):
    world["engine"] = _engine()
    _fail_git(monkeypatch, lambda args: args[:1] == ("rev-parse",) and "origin/main" in args[-1])
    r = _read(repo, world)
    assert r["not_on_main"] is None
    assert "does not resolve" not in r["not_on_main_reason"]
    assert r["facts"]["not_on_main"]["words"] == "? commit(s)"


def test_a_serving_commit_read_that_fails_is_not_said_to_be_missing(repo, world, monkeypatch):
    world["serving"] = "f" * 40
    world["engine"] = _engine()
    _fail_git(monkeypatch, lambda args: args[:1] == ("rev-parse",) and args[-1].startswith("f" * 40))
    r = _read(repo, world)
    assert r["running_reason"] and "not in this checkout" not in r["running_reason"]
    assert r["verdict"]["not_on_main"] == "unknown"


def test_listed_runtime_edits_say_so_rather_than_that_the_server_is_out_of_step():
    """Review of round 2: listed runtime edits establish that the checkout holds
    uncommitted files, not what a server restarted since runs."""
    reading = {
        "serving": {
            "commit": "a" * 40,
            "in_step": False,
            "not_in_step_because": "uncommitted runtime edits: 1 paths: src/x.py",
        },
        "not_on_main": [],
    }
    f = ds.facts(reading)
    assert f["server"]["words"] == "the checkout has uncommitted runtime edits"
    assert f["line"].startswith("Server: the checkout has uncommitted runtime edits")


def test_no_commits_on_disk_with_the_running_side_unread_is_said_plainly():
    f = ds.facts({"serving": {}, "not_on_main": [], "running_reason": "the serving commit is unknown"})
    assert f["not_on_main"]["words"] == "0 commit(s) read (running side unread)"
    assert "0 commit(s) on disk not on origin/main (running side unread)" in f["line"]


# --- round 3: a reading is one moment, and no row states more than it read ----------
#
# One test per member of the round-3 class audit (R1-R12) and each review finding.

MOVED = "what this card describes changed while it was read"


def _identities(monkeypatch, *values):
    """ds.identity answers these in order (two reads per collect: before and after)."""
    seq = iter(values)
    monkeypatch.setattr(ds, "identity", lambda repo_, home_: next(seq), raising=False)


def _count_collects(monkeypatch) -> list:
    calls: list = []
    real = ds._collect

    def counted(repo_, home_):
        calls.append(1)
        return real(repo_, home_)

    monkeypatch.setattr(ds, "_collect", counted)
    return calls


def _in_step(repo, world):
    world["serving"] = _g(repo, "rev-parse", "HEAD")
    world["bracket"] = "b1-0123456789abcdef01234567"
    world["engine"] = _engine()


def test_r2_a_status_head_other_than_the_checkouts_leaves_the_step_unknown(repo, world):
    """The status script judged the server against commit A; the checkout now
    holds B. "In step" with A says nothing about B (review 808)."""
    _in_step(repo, world)
    world["status_head"] = world["serving"]
    _commit(repo, "c.txt", "pulled after the status read")
    r = _read(repo, world)
    assert r["serving"]["in_step"] is None
    assert r["verdict"]["server"] == "unknown"
    assert r["facts"]["server"]["reason"] == MOVED
    assert r["facts"]["server"]["words"] == "step unknown"


def test_the_identity_moving_once_is_read_again_and_settled(repo, world, monkeypatch):
    _in_step(repo, world)
    _identities(monkeypatch, ("a",), ("b",), ("b",), ("b",))
    calls = _count_collects(monkeypatch)
    r = _read(repo, world)
    assert len(calls) == 2
    assert (r["settled"], r["identity"]) == (True, ("b",))
    assert r["serving"]["in_step"] is True and r["verdict"]["server"] == "ok"
    assert r["facts"]["reading"] == {"settled": True, "words": None}


def test_the_identity_moving_twice_leaves_every_moved_fact_unknown(repo, world, monkeypatch):
    _in_step(repo, world)
    world["engine"] = _engine(listed=[{"branch": "feat/a", "head": "a" * 40, "in_checkout": False, "pr": 1}])
    _identities(monkeypatch, ("a",), ("b",), ("c",), ("d",))
    calls = _count_collects(monkeypatch)
    r = _read(repo, world)
    assert len(calls) == 2
    assert r["settled"] is False
    assert r["serving"]["in_step"] is None and r["facts"]["server"]["reason"] == MOVED
    assert (r["checkout"]["behind"], r["checkout"]["ahead"]) == (None, None)
    assert r["not_on_main"] is None and r["not_on_main_reason"] == MOVED
    assert r["live"]["listed"] is None and r["live"]["held_unlisted"] is None
    for row in ("server", "not_on_main", "behind", "live"):
        assert r["verdict"][row] == "unknown", row
    assert r["facts"]["behind"]["reason"] == MOVED
    assert r["facts"]["live"]["words"].startswith("? listed, ? on live")
    # The edit check and the server's commit were read across the move too.
    assert r["dirty"] == {"status": "unknown", "reason": MOVED}
    assert r["verdict"]["dirty"] == "unknown" and r["facts"]["dirty"]["reason"] == MOVED
    assert r["serving"]["commit"] is None and r["facts"]["server"]["commit_known"] is False
    assert r["facts"]["reading"] == {"settled": False, "words": MOVED}
    assert ds.summary(r)["facts"]["reading"]["words"] == MOVED


def test_an_unreadable_identity_is_said_and_leaves_the_rows_as_read(repo, world, monkeypatch):
    """With no identity the reading cannot be checked for a move; the status head
    comparison still guards the server row."""
    _in_step(repo, world)
    _identities(monkeypatch, None, None)
    r = _read(repo, world)
    assert (r["settled"], r["identity"]) == (None, None)
    assert r["serving"]["in_step"] is True
    # ...and the page says the reading was not checked (review LOW 4).
    assert r["facts"]["reading"] == {"settled": None, "words": "not checked for changes while it was read"}


def test_an_identity_stops_at_its_first_unreadable_part(repo, tmp_path, monkeypatch):
    """A wedged git must not also cost the systemd probe's bound under the lock."""

    def no_systemd():
        raise AssertionError("systemd asked after git failed")

    monkeypatch.setattr(ds, "_run_git", lambda *a, **k: (128, "", "fatal: not a git repository"))
    monkeypatch.setattr(ds, "_server_invocation", no_systemd)
    assert ds.identity(repo, tmp_path) is None


def test_the_identity_moves_with_every_part_it_names(repo, tmp_path, monkeypatch):
    """HEAD, origin/main, live, main, the server's invocation, an update's files,
    the manifest and the host's state file."""
    home = tmp_path / "home-identity"
    home.mkdir()
    invocation = {"id": "inv-1"}
    monkeypatch.setattr(ds, "_server_invocation", lambda: invocation["id"])
    monkeypatch.setattr(ds, "_manifest_path", lambda: home / "deploy_manifest.json")
    seen = [ds.identity(repo, home)]
    assert seen[0] is not None and seen[0] == ds.identity(repo, home)

    def moved():
        now = ds.identity(repo, home)
        assert now is not None and now not in seen
        seen.append(now)

    _commit(repo, "c.txt", "new head")
    moved()
    _g(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    moved()
    _g(repo, "branch", "live", "HEAD~1")
    moved()
    _g(repo, "checkout", "-q", "-b", "other")
    _g(repo, "update-ref", "refs/heads/main", "HEAD~2")
    moved()
    invocation["id"] = "inv-2"
    moved()
    (home / "update_in_progress.pid").write_text("1")
    moved()
    (home / "deploy_manifest.json").write_text("{}")
    moved()
    (home / dh._HOST_STATE_FILE).write_text("{}")
    moved()
    invocation["id"] = None  # systemd cannot be asked: no identity at all
    assert ds.identity(repo, home) is None


@pytest.mark.parametrize("state", ["error", "foreign"])
def test_r1_an_unreadable_manifest_lists_nothing_as_read(repo, world, state):
    """The engine reports an unreadable manifest as listed=[] while live still
    holds its branches: that is not "0 listed" nor "held but no longer listed"
    (review 815)."""
    world["engine"] = _engine(holds=[{"branch": "feat/x", "head": "a" * 40}])
    world["engine"]["manifest"] = {"state": state, "reason": "the manifest could not be read"}
    r = _read(repo, world)
    words = r["facts"]["live"]["words"]
    assert words == "? listed, ? on live", words
    assert r["live"]["listed"] is None and r["live"]["held_unlisted"] is None
    assert r["verdict"]["live"] == "unknown"
    assert r["facts"]["live"]["reason"] == "the manifest could not be read"
    facts = ds.summary(r)["facts"]
    assert (facts["held"]["n"], facts["held_unlisted"]["n"], facts["listed"]["n"]) == (None, None, None)


def test_r8_a_re_pinned_branch_keeps_its_label_without_the_new_pr(repo, world):
    """live holds feat/a's old head; the manifest pins a new head from another PR
    (review 820): the old commits are feat/a's, not that PR's."""
    base = _g(repo, "rev-parse", "HEAD")
    _g(repo, "checkout", "-q", "-b", "feat/a")
    old = _commit(repo, "c.txt", "old pin")
    _g(repo, "checkout", "-q", "main")
    _g(repo, "merge", "-q", "--ff-only", "feat/a")
    world["engine"] = _engine(
        listed=[{"branch": "feat/a", "head": "b" * 40, "in_checkout": False, "pr": 7}],
        holds=[{"branch": "feat/a", "head": old}],
    )
    r = _read(repo, world)
    assert base != old
    assert [c["sources"] for c in r["not_on_main"] if c["sha"] == old] == [["feat/a"]]


def test_813_a_failed_count_read_keeps_its_reason_in_the_detail_only(repo, world, monkeypatch):
    world["engine"] = _engine()
    _fail_git(monkeypatch, lambda args: args[:2] == ("rev-list", "--left-right"))
    r = _read(repo, world)
    assert r["facts"]["behind"]["n"] is None
    assert "git rev-list timed out" in (r["facts"]["behind"]["reason"] or "")
    assert ds.summary(r)["facts"]["behind"]["reason"] is None


def test_r7_a_detour_says_the_server_may_run_other_files_never_that_it_does_not_run():
    """deploy_status.sh: the server "imports lazily and may run" what HEAD held
    since the boot; HEAD's files may equal the boot's."""
    why = (
        "since the boot, HEAD has held other runtime files (at abc), which the server"
        " imports lazily and may run (restart first)"
    )
    f = ds.facts({"serving": {"commit": "a" * 40, "in_step": False, "not_in_step_because": why}, "not_on_main": []})
    assert "does not run" not in f["server"]["words"] and "may run" in f["server"]["words"]
    assert f["line"].startswith("Server may run")


def test_r9_with_the_running_side_unread_a_commit_is_not_labelled_plainly_on_disk(repo, world):
    world["engine"] = _engine()
    sha = _commit(repo, "c.txt", "local")
    r = _read(repo, world)  # the serving commit is unknown in this world
    assert r["running_reason"]
    assert [c["where"] for c in r["not_on_main"] if c["sha"] == sha] == ["disk_running_unread"]


@pytest.mark.parametrize(
    ("gateway", "words"),
    [
        ({"status": "ok", "checked_at": "2026-12-31T08:00:00+00:00", "age_hours": 3.5}, "in step (host report 3.5 h before this reading)"),
        ({"status": "ok", "checked_at": None, "age_hours": None}, "in step (host report age unknown)"),
        ({"status": "drift", "checked_at": "2026-12-31T08:00:00+00:00", "age_hours": 0.2}, "behind (a full update installs it) (host report 0.2 h before this reading)"),
        # A host clock ahead of the container's gives a negative age: not an age.
        ({"status": "ok", "checked_at": "2026-12-31T08:00:00+00:00", "age_hours": -0.4}, "in step (host report age unknown)"),
    ],
)
def test_r11_the_host_row_states_the_age_of_the_hosts_report(gateway, words):
    f = ds.facts({"serving": {}, "not_on_main": [], "host_guardian": gateway})
    assert f["host_guardian"]["words"] == words


def test_r12_a_capped_edited_file_list_says_how_many_more(repo, world, monkeypatch):
    monkeypatch.setattr(
        dh,
        "collect_main_checkout_dirty",
        lambda repo_: {"status": "dirty", "count": 23, "paths": ["f"] * 20, "paths_omitted": 3},
    )
    world["engine"] = _engine()
    r = _read(repo, world)
    assert r["facts"]["dirty"]["omitted_words"] == "and 3 more"
