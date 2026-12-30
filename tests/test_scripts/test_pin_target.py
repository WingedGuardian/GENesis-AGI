"""scripts/lib/pin_target.py: the one rule for moving a checkout to a named commit.

Both locked commands call it under `--to` (deploy_code_only.sh pull through its
command line, deploy_candidates rebuild through ``decide``). Driven against a
scratch repository: main is c0..c3, `side` forks from c1, and the fetched tip is c3.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.conftest import private_module

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "lib" / "pin_target.py"

pytestmark = pytest.mark.skipif(sys.platform.startswith("win"), reason="git + POSIX paths")


def _git(repo: Path, *args: str) -> str:
    # No inherited GIT_DIR / GIT_WORK_TREE: they would point setup at another
    # repository than the scratch one (as _runner already guards its reads).
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env
    ).stdout.strip()


def _commit(repo: Path, msg: str) -> str:
    _git(
        repo,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.invalid",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        msg,
    )
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture()
def repo(tmp_path):
    root = tmp_path / "repo"
    subprocess.run(
        ["git", "init", "-q", "-b", "main", str(root)],
        check=True,
        env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
    )
    c = [_commit(root, f"c{i}") for i in range(4)]
    _git(root, "checkout", "-q", "-b", "side", c[1])
    side = _commit(root, "side")
    _git(root, "checkout", "-q", "main")
    return {"root": root, "c": c, "side": side}


@pytest.fixture()
def pin():
    return private_module("_test_pin_target", SCRIPT)


def _runner(root: Path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}

    def run(*args: str) -> tuple[int, str]:
        p = subprocess.run(["git", "-C", str(root), *args], env=env, capture_output=True, text=True)
        return p.returncode, p.stdout

    return run


def _cli(root: Path, tip: str, to: str, held: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "PYTHON"))}
    return subprocess.run(
        [sys.executable, "-I", "-S", str(SCRIPT), str(root), tip, to, held],
        env=env,
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize(
    ("to", "held", "verdict"),
    [
        (3, 1, "move"),  # the fetched tip itself
        (2, 1, "move"),  # an ancestor of the tip, past what the checkout holds
        (1, 1, "noop"),  # what the checkout already holds
        (0, 1, "noop"),  # older than what it holds: never a move back
        (3, 3, "noop"),
    ],
)
def test_decide_on_the_line(repo, pin, to, held, verdict):
    c = repo["c"]
    got, reason = pin.decide(_runner(repo["root"]), c[3], c[to], c[held])
    assert got == verdict, reason
    assert reason


def test_a_commit_off_the_fetched_tips_line_is_refused(repo, pin):
    c = repo["c"]
    got, reason = pin.decide(_runner(repo["root"]), c[3], repo["side"], c[1])
    assert got == "refuse"
    assert "fetched" in reason


def test_a_checkout_off_the_line_refuses_instead_of_moving(repo, pin):
    # B carries a commit main does not have (a local commit on main, a hand commit
    # on live): the target is on the tip's line but not on B's, so a move would
    # drop B's commit. Refuse; never guess.
    c = repo["c"]
    got, reason = pin.decide(_runner(repo["root"]), c[3], c[2], repo["side"])
    assert got == "refuse"
    assert "holds" in reason


@pytest.mark.parametrize(
    "bad", ["abc1234", "G" * 40, "A" * 40, "", "0" * 39, "--git-dir=x", "0" * 40 + "\n"]
)
def test_a_target_that_is_not_a_full_lowercase_id_is_refused_before_git(repo, pin, bad):
    c = repo["c"]
    calls: list[tuple[str, ...]] = []
    real = _runner(repo["root"])

    def recording(*args: str) -> tuple[int, str]:
        calls.append(args)
        return real(*args)

    got, reason = pin.decide(recording, c[3], bad, c[1])
    assert got == "refuse" and "40-character" in reason
    assert calls == [], "a malformed target reached git's argv"


def test_an_unknown_commit_is_refused(repo, pin):
    c = repo["c"]
    got, reason = pin.decide(_runner(repo["root"]), c[3], "1" * 40, c[1])
    assert got == "refuse"
    assert "not a commit" in reason


def test_git_unable_to_answer_raises(repo, pin):
    def broken(*_args: str) -> tuple[int, str]:
        return 128, ""

    with pytest.raises(pin.GitError):
        pin.decide(broken, repo["c"][3], repo["c"][2], repo["c"][1])


def test_cli_prints_verdict_and_reason(repo):
    c = repo["c"]
    p = _cli(repo["root"], c[3], c[2], c[1])
    assert p.returncode == 0, p.stderr
    verdict, reason = p.stdout.rstrip("\n").split("\t", 1)
    assert verdict == "move" and reason


def test_cli_exits_2_when_git_cannot_answer(tmp_path, repo):
    c = repo["c"]
    p = _cli(tmp_path / "not-a-repo", c[3], c[2], c[1])
    assert p.returncode == 2
    assert p.stdout == ""

