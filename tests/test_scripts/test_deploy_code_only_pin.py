"""scripts/deploy_code_only.sh pull --to <commit>: pull exactly the named commit
(#5949, spec R-4 with AM-7, A-7).

Same station as test_deploy_code_only.py: a bare upstream, the root checkout on
main, and shims for systemctl. Each refusal asserts HEAD did not move.
"""

from __future__ import annotations

import fcntl
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.test_scripts._checkout_lock_helpers import held
from tests.test_scripts._deploy_station import advance_upstream as _advance_upstream
from tests.test_scripts._deploy_station import commit as _commit
from tests.test_scripts._deploy_station import exec_file as _exec
from tests.test_scripts._deploy_station import git as _git
from tests.test_scripts._deploy_station import restarted as _restarted
from tests.test_scripts._deploy_station import run as _run

pytestmark = pytest.mark.skipif(sys.platform.startswith("win"), reason="bash-only")


def _head(st) -> str:
    return _git(st["root"], "rev-parse", "HEAD")


def test_pull_to_moves_to_the_named_commit_not_the_tip(station):
    a1 = _advance_upstream(station, "first", {"docs/a.md": "a\n"})
    a2 = _advance_upstream(station, "second", {"docs/b.md": "b\n"})
    r = _run(station, "pull", "--to", a1)
    assert r.returncode == 0, r.stderr
    assert _head(station) == a1 != a2
    assert not _restarted(station)


def test_pull_to_accepts_the_equals_spelling_and_uppercase(station):
    a1 = _advance_upstream(station, "first", {"docs/a.md": "a\n"})
    _advance_upstream(station, "second", {"docs/b.md": "b\n"})
    r = _run(station, "pull", f"--to={a1.upper()}")
    assert r.returncode == 0, r.stderr
    assert _head(station) == a1


def test_pull_to_a_commit_already_held_is_nothing_to_do(station):
    head = _head(station)
    _advance_upstream(station, "first", {"docs/a.md": "a\n"})
    r = _run(station, "pull", "--to", head)
    assert r.returncode == 0, r.stderr
    assert "nothing to do" in r.stdout
    assert "Already at the upstream tip" not in r.stdout, "a held target is not the tip"
    assert _head(station) == head


def test_pull_to_refuses_a_target_off_the_line_of_a_local_commit(station):
    _commit(station["root"], "a local commit on main", {"docs/local.md": "l\n"})
    head = _head(station)
    a1 = _advance_upstream(station, "first", {"docs/a.md": "a\n"})
    r = _run(station, "pull", "--to", a1)
    assert r.returncode == 1, r.stderr
    assert "not on the line" in r.stderr
    assert _head(station) == head


def test_pull_to_refuses_a_commit_it_does_not_have(station):
    head = _head(station)
    _advance_upstream(station, "first", {"docs/a.md": "a\n"})
    r = _run(station, "pull", "--to", "1" * 40)
    assert r.returncode == 1, r.stderr
    assert "not a commit" in r.stderr
    assert _head(station) == head


@pytest.mark.parametrize(
    ("argv", "says"),
    [
        (("pull", "--to", "abc1234"), "full 40-character"),
        (("pull", "--to", "z" * 40), "full 40-character"),
        (("deploy", "--to", "0" * 40), "belongs to pull"),
        (("pull", "--to", "0" * 40, "--to", "0" * 40), "once"),
    ],
)
def test_a_bad_to_dies_before_the_lock(station, argv, says):
    head = _head(station)
    lock = station["home"] / ".genesis" / "locks" / "update.lock"
    r = _run(station, *argv)
    assert r.returncode == 1 and says in r.stderr, r.stderr
    assert _head(station) == head
    assert not lock.exists(), "the lock was taken before the argument was checked"


# ── the waits: 200 under --to (AM-7) ──────────────────────────────────────────


def test_a_live_deploy_marker_is_a_wait_under_to(station):
    a1 = _advance_upstream(station, "first", {"docs/a.md": "a\n"})
    head = _head(station)
    # Blocks on its stdin until cleanup, so the marker's pid stays live however
    # long the test takes (a fixed sleep could expire mid-test).
    holder = subprocess.Popen(["cat"], stdin=subprocess.PIPE)
    try:
        station["marker"].write_text(f"{holder.pid}\n")
        r = _run(station, "pull", "--to", a1)
    finally:
        holder.stdin.close()
        holder.kill()
        holder.wait()
    assert r.returncode == 200, r.stderr
    assert "live deploy" in r.stderr
    assert _head(station) == head


def test_a_busy_checkout_is_a_wait_under_to(station):
    a1 = _advance_upstream(station, "first", {"src/genesis/mod.py": "x = 1\n"})
    head = _head(station)
    common = _git(station["root"], "rev-parse", "--path-format=absolute", "--git-common-dir")
    with held(Path(common) / "genesis-checkout.lock", fcntl.LOCK_SH):
        r = _run(
            station,
            "pull",
            "--to",
            a1,
            env={**station["env"], "GENESIS_CHECKOUT_LOCK_WAIT_S": "1"},
            timeout=10,
        )
    assert r.returncode == 200, r.stderr
    assert "checkout busy" in r.stderr
    assert _head(station) == head


def test_a_failed_fetch_is_a_wait_under_to(station):
    a1 = _advance_upstream(station, "first", {"docs/a.md": "a\n"})
    head = _head(station)
    real_git = subprocess.run(
        ["bash", "-c", "command -v git"], capture_output=True, text=True, check=True
    )
    _exec(
        station["shims"] / "git",
        '#!/bin/bash\nfor a in "$@"; do [ "$a" = fetch ] && exec sleep 60; done\n'
        f'exec "{real_git.stdout.strip()}" "$@"\n',
    )
    t0 = time.monotonic()
    r = _run(
        station, "pull", "--to", a1, env={**station["env"], "GENESIS_DEPLOY_FETCH_TIMEOUT": "2"}
    )
    assert time.monotonic() - t0 < 30
    assert r.returncode == 200, r.stderr
    assert "fetch failed or timed out" in r.stderr
    assert _head(station) == head


def test_an_inherited_die_rc_cannot_turn_a_refusal_into_success(station):
    head = _head(station)
    r = _run(station, "pull", "--to", "abc1234", env={**station["env"], "_DIE_RC": "0"})
    assert r.returncode == 1, r.stderr
    assert _head(station) == head


def test_pull_to_refuses_a_commit_off_the_fetched_tips_line(station):
    head = _head(station)
    _git(station["root"], "checkout", "-q", "-b", "side")
    side = _commit(station["root"], "a side commit", {"docs/side.md": "s\n"})
    _git(station["root"], "checkout", "-q", "main")
    _advance_upstream(station, "first", {"docs/a.md": "a\n"})
    r = _run(station, "pull", "--to", side)
    assert r.returncode == 1, r.stderr
    assert "fetched main tip" in r.stderr
    assert _head(station) == head
