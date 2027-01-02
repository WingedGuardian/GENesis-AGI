"""deploy_code_only.sh deploy|pull install the newest CI-green main commit (#4937 part 2).

Without `--to`, a pull that has something to merge asks the shared picker
(`scripts/wait_main_ci.py --newest-green`) for the newest commit on the fetched
tip's line whose own CI run passed, and moves there under #6226's pin rule. The
exit codes follow update.sh's (owner rulings, #4937 Q1): 4 (no passing run found)
or 5 (CI not readable here) take the tip with a warning; anything else refuses,
nothing changed. GENESIS_DEPLOY_UNGREEN=1 takes the tip for one run and is refused
in a supervised update session. The picker is stubbed through the
GENESIS_DEPLOY_CI_PICKER seam; the real one answers 5 against the fixture's local
upstream, which is what every other station test sees.
"""

from __future__ import annotations

import sys

import pytest

from tests.test_scripts._deploy_station import advance_upstream as _advance_upstream
from tests.test_scripts._deploy_station import assert_untouched as _assert_untouched
from tests.test_scripts._deploy_station import commit as _commit
from tests.test_scripts._deploy_station import git as _git
from tests.test_scripts._deploy_station import restarted as _restarted
from tests.test_scripts._deploy_station import run as _run

pytestmark = pytest.mark.skipif(sys.platform.startswith("win"), reason="bash-only")

_STUB = (
    "import os, sys\n"
    "fds = []\n"
    "for n in os.listdir('/proc/self/fd'):\n"
    "    try:\n"
    "        fds.append(os.readlink(f'/proc/self/fd/{n}'))\n"
    "    except OSError:\n"
    "        pass\n"
    "with open(os.environ['PICK_LOG'] + '.env', 'a') as f:\n"
    "    f.write(os.environ.get('GENESIS_DEPLOY_UNGREEN', 'unset') + ' '\n"
    "            + ('lock' if any(p.endswith('update.lock') for p in fds) else 'nolock') + '\\n')\n"
    "with open(os.environ['PICK_LOG'], 'a') as f:\n"
    "    f.write(' '.join(sys.argv[1:]) + '\\n')\n"
    "print(os.environ.get('PICK_OUT', ''))\n"
    "print('picker says why', file=sys.stderr)\n"
    "sys.exit(int(os.environ.get('PICK_RC', '0')))\n"
)


def _head(st) -> str:
    return _git(st["root"], "rev-parse", "HEAD")


def _pick(st, *args, rc=0, out="", **extra):
    stub = st["tmp"] / "picker.py"
    stub.write_text(_STUB)
    log = st["tmp"] / "picker.log"
    env = {
        **st["env"],
        "GENESIS_DEPLOY_CI_PICKER": str(stub),
        "PICK_LOG": str(log),
        "PICK_RC": str(rc),
        "PICK_OUT": out,
        **{k: str(v) for k, v in extra.items()},
    }
    r = _run(st, *args, env=env)
    calls = log.read_text().splitlines() if log.exists() else []
    return r, calls


@pytest.mark.parametrize("mode", ["pull", "deploy"])
def test_a_green_commit_behind_the_tip_is_installed_not_the_tip(station, mode):
    a1 = _advance_upstream(station, "first")
    a2 = _advance_upstream(station, "second")
    # Any value but 1 is not the lever, and the run still unsets it for what it starts.
    r, calls = _pick(station, mode, out=f"{a1} 1", GENESIS_DEPLOY_UNGREEN=0)
    assert r.returncode == 0, r.stdout + r.stderr
    assert _head(station) == a1 != a2
    assert calls == [f"--newest-green {a2} --remote origin -C {station['root']}"]
    # The picker never holds the deploy lock, and the lever never reaches it.
    assert (station["tmp"] / "picker.log.env").read_text().split() == ["unset", "nolock"]
    assert f"Install target: {a1[:12]}" in r.stdout and "1 commit(s) ahead" in r.stdout
    assert _restarted(station) is (mode == "deploy")


def test_a_green_tip_is_installed_as_today(station):
    a1 = _advance_upstream(station, "first")
    r, calls = _pick(station, "pull", out=f"{a1} 0")
    assert r.returncode == 0, r.stderr
    assert _head(station) == a1
    assert calls == [f"--newest-green {a1} --remote origin -C {station['root']}"]
    assert "the fetched tip (its CI passed)" in r.stdout


def test_nothing_to_merge_never_asks_ci(station):
    """A deploy already at the tip installs nothing, so a GitHub outage must not
    refuse it: the picker is not run."""
    head = _head(station)
    r, calls = _pick(station, "deploy", rc=3)
    assert r.returncode == 0, r.stdout + r.stderr
    assert calls == [] and _head(station) == head


def test_no_newer_green_commit_merges_nothing_and_says_the_tip_is_untested(station):
    head = _head(station)
    _advance_upstream(station, "first")
    tip = _advance_upstream(station, "second")
    r, _ = _pick(station, "pull", out=f"{head} 2")
    assert r.returncode == 0, r.stdout + r.stderr
    assert _head(station) == head
    assert "Nothing newer than HEAD" in r.stdout and tip[:12] in r.stdout
    assert "Already at the upstream tip" not in r.stdout
    # Not an early exit (as an explicit --to's nothing-to-do is): the pull finishes.
    assert "Pulled — tree at" in r.stdout


def test_no_newer_green_commit_still_deploys_the_tree_it_holds(station):
    head = _head(station)
    _advance_upstream(station, "first")
    r, _ = _pick(station, "deploy", out=f"{head} 1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert _head(station) == head
    # Not an early exit: the deploy reaches its restart decision, as at the tip.
    assert "Nothing to deploy" in r.stdout or _restarted(station), r.stdout


@pytest.mark.parametrize("rc", [4, 5])
def test_no_green_run_or_ci_unreadable_here_takes_the_tip_with_a_warning(station, rc):
    tip = _advance_upstream(station, "first")
    r, _ = _pick(station, "pull", rc=rc)
    assert r.returncode == 0, r.stderr
    assert _head(station) == tip
    assert "WARNING" in r.stdout and "may not have passed" in r.stdout


@pytest.mark.parametrize("rc", [3, 1, 2, 7])
def test_any_other_picker_answer_refuses_before_anything_changes(station, rc):
    head = _head(station)
    _advance_upstream(station, "first")
    r, _ = _pick(station, "deploy", rc=rc)
    _assert_untouched(station, head, r)
    assert "GENESIS_DEPLOY_UNGREEN=1" in r.stderr


@pytest.mark.parametrize(
    "out", ["", "abc 1", f"{'a' * 40}", f"{'a' * 40} x", f"{'a' * 40} 1 extra"]
)
def test_a_found_answer_that_is_not_a_commit_and_a_count_refuses(station, out):
    head = _head(station)
    _advance_upstream(station, "first")
    r, _ = _pick(station, "pull", out=out)
    _assert_untouched(station, head, r)


# "1\nunexpected output": a valid first line followed by more output (review 5118289099).
@pytest.mark.parametrize("tail", ["x", "1 extra", "-1", "1\nunexpected output"])
def test_a_real_commit_with_a_malformed_count_refuses(station, tail):
    """The pin rule accepts the commit itself, so only the shape check stands
    between a garbled answer and the install."""
    head = _head(station)
    a1 = _advance_upstream(station, "first")
    _advance_upstream(station, "second")
    r, _ = _pick(station, "pull", out=f"{a1} {tail}")
    _assert_untouched(station, head, r)
    assert "not a commit and a count" in r.stderr


def test_a_diverged_checkout_refuses_before_asking_ci(station):
    """The checkout's own commit is not on the tip's line: refused as today, never
    turned into "nothing newer has passed" by an old green commit."""
    _commit(station["root"], "a local commit on main", {"docs/local.md": "l\n"})
    head = _head(station)
    _advance_upstream(station, "first")
    r, calls = _pick(station, "deploy", out=f"{head} 0")
    _assert_untouched(station, head, r)
    assert "diverged" in r.stderr and calls == []


def test_the_one_run_lever_takes_the_tip_without_asking_ci(station):
    tip = _advance_upstream(station, "first")
    r, calls = _pick(station, "pull", rc=3, GENESIS_DEPLOY_UNGREEN=1)
    assert r.returncode == 0, r.stderr
    assert _head(station) == tip and calls == []
    assert "GENESIS_DEPLOY_UNGREEN=1" in r.stdout


def test_a_supervised_update_session_cannot_use_the_lever(station):
    head = _head(station)
    _advance_upstream(station, "first")
    r, calls = _pick(station, "deploy", GENESIS_DEPLOY_UNGREEN=1, GENESIS_UPDATE_TIER=1)
    _assert_untouched(station, head, r)
    assert "supervised update session" in r.stderr and calls == []


def test_a_missing_picker_refuses_only_a_pull_that_would_merge(station):
    env = {**station["env"], "GENESIS_DEPLOY_CI_PICKER": str(station["tmp"] / "absent.py")}
    head = _head(station)
    r = _run(station, "pull", env=env)
    assert r.returncode == 0, r.stderr  # nothing to merge: never needed
    _advance_upstream(station, "first")
    r = _run(station, "pull", env=env)
    _assert_untouched(station, head, r)
    assert "wait_main_ci.py is missing" in r.stderr


def test_an_explicit_to_never_asks_ci(station):
    a1 = _advance_upstream(station, "first")
    _advance_upstream(station, "second")
    r, calls = _pick(station, "pull", "--to", a1, rc=3)
    assert r.returncode == 0, r.stderr
    assert _head(station) == a1 and calls == []


def test_the_real_picker_reads_ci_only_on_github(station):
    """Without the seam the frozen copy of wait_main_ci.py runs isolated; the
    fixture's upstream is not on GitHub, so it answers 5: the tip, with a warning."""
    tip = _advance_upstream(station, "first")
    r = _run(station, "pull")
    assert r.returncode == 0, r.stderr
    assert _head(station) == tip
    assert "not on GitHub" in r.stderr and "may not have passed" in r.stdout
