"""update.sh installs the newest CI-green main commit, chosen before the backup (#4937).

These run the real ``green-pin`` and ``green-pin-apply`` blocks of scripts/update.sh
against scratch git repositories. The picker (scripts/wait_main_ci.py
``--newest-green``) is replaced by a stub whose exit code and output each test
sets; its own tests are test_wait_main_ci_newest_green.py. Owner rulings: gh not
logged in installs main's head with a loud warning, a logged-in read that failed
refuses, and the target is locked before the backup (merges during the backup are
not installed).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from tests.test_scripts._update_source import update_text

pytestmark = pytest.mark.skipif(sys.platform.startswith("win"), reason="bash")


def _block(name: str) -> str:
    text = update_text()
    begin = text.index(f"# BEGIN {name} (")
    return text[begin : text.index(f"# END {name}\n", begin)]


def _g(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def world(tmp_path):
    """origin's main is c1 -> c2 -> c3; the checkout is at c1 and has fetched nothing."""
    origin, work = tmp_path / "origin", tmp_path / "work"
    subprocess.run(["git", "init", "-q", "-b", "main", str(origin)], check=True)
    _g(origin, "config", "user.email", "t@example.org")
    _g(origin, "config", "user.name", "t")
    shas = []
    for i in range(3):
        _g(origin, "commit", "-q", "--allow-empty", "-m", f"c{i + 1}")
        shas.append(_g(origin, "rev-parse", "HEAD"))
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True)
    _g(work, "reset", "-q", "--hard", shas[0])
    _g(work, "update-ref", "refs/remotes/origin/main", shas[0])
    picker = tmp_path / "scripts"
    picker.mkdir()
    (picker / "wait_main_ci.py").write_text(
        "import os, sys\n"
        "with open(os.environ['PICKER_LOG'], 'a') as f:\n"
        "    f.write(' '.join(sys.argv[1:]) + '\\n')\n"
        "print(os.environ.get('PICKER_OUT', ''))\n"
        "print('picker says why', file=sys.stderr)\n"
        "sys.exit(int(os.environ.get('PICKER_RC', '0')))\n"
    )
    return {"tmp": tmp_path, "origin": origin, "work": work, "shas": shas, "scripts": picker}


def _env(world, **extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "GENESIS_"))}
    env.update(HOME=str(world["tmp"]), PICKER_LOG=str(world["tmp"] / "picker.log"))
    env.update({k: str(v) for k, v in extra.items()})
    return env


def _pick(world, *, post_merge=False, on_live=0, **extra):
    script = (
        "set -Eeuo pipefail\n"
        f'STATE_FILE="{world["tmp"] / "update_state.json"}"\n'
        f'GENESIS_ROOT="{world["work"]}"\nSCRIPT_DIR="{world["scripts"]}"\n'
        f"POST_MERGE={'true' if post_merge else 'false'}\nON_LIVE={on_live}\n"
        "UPDATE_REMOTE=origin\nDEPLOY_BRANCH=main\n"
        + _block("green-pin")
        + 'echo "PINNED=${UPDATE_PINNED_TARGET}"\necho "LEVER=${GENESIS_DEPLOY_UNGREEN-unset}"\n'
        + 'echo "DEGRADED=${GREEN_PIN_DEGRADED}"\n'
    )
    result = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, env=_env(world, **extra)
    )
    log = world["tmp"] / "picker.log"
    calls = log.read_text().splitlines() if log.exists() else []
    pinned = next(
        (ln.split("=", 1)[1] for ln in result.stdout.splitlines() if ln.startswith("PINNED=")), None
    )
    return result, calls, pinned


# --- the pick, before the backup ------------------------------------------------------


def test_a_green_commit_behind_head_is_pinned_and_its_lag_named(world):
    c1, c2, c3 = world["shas"]
    result, calls, pinned = _pick(world, PICKER_RC=0, PICKER_OUT=f"{c2} 1")
    assert result.returncode == 0, result.stderr
    assert pinned == c2
    assert calls == [f"--newest-green {c3} --remote origin -C {world['work']}"]
    assert "1 commit(s) ahead" in result.stdout
    assert c3[:12] in result.stdout
    assert "DEGRADED=\n" in result.stdout  # a checked install records nothing


def test_a_green_head_is_pinned_and_says_so(world):
    c3 = world["shas"][2]
    result, _, pinned = _pick(world, PICKER_RC=0, PICKER_OUT=f"{c3} 0")
    assert (result.returncode, pinned) == (0, c3)
    assert "ahead" not in result.stdout


@pytest.mark.parametrize(
    ("rc", "says", "degraded"),
    [
        (4, "no run of main's CI passed", "ci:no_green_run"),
        (5, "cannot be read on this install", "ci:unchecked"),
    ],
)
def test_ci_not_readable_here_installs_head_with_a_loud_warning(world, rc, says, degraded):
    """Loud in the log AND in the history row (degraded subsystems), so an
    unchecked install never reads as a clean success."""
    c3 = world["shas"][2]
    result, _, pinned = _pick(world, PICKER_RC=rc)
    assert (result.returncode, pinned) == (0, c3)
    assert "WARNING" in result.stdout and "may not have passed" in result.stdout
    assert says in result.stdout
    assert f"DEGRADED={degraded}\n" in result.stdout


@pytest.mark.parametrize("rc", [1, 2, 3, 7, 127])
def test_any_other_picker_answer_refuses_before_anything_changes(world, rc):
    """Exit 3, which a supervising session hands to the operator (never a retry
    or a repair session that might use the lever)."""
    result, _, pinned = _pick(world, PICKER_RC=rc, PICKER_OUT="garbage")
    assert result.returncode == 3
    assert pinned is None
    assert "Nothing was changed" in result.stdout
    assert "GENESIS_DEPLOY_UNGREEN=1" in result.stdout


@pytest.mark.parametrize(
    "out", ["", "zzz 1", "abc", "{c2}", "{c2} x", "{c2} 1 extra", "{c2} 1\nunexpected output"]
)
def test_a_found_answer_that_is_not_a_commit_and_a_count_refuses(world, out):
    c2 = world["shas"][1]
    result, _, pinned = _pick(world, PICKER_RC=0, PICKER_OUT=out.format(c2=c2))
    assert (result.returncode, pinned) == (1, None)


def test_the_one_run_lever_installs_head_without_asking_ci_and_is_spent(world):
    c3 = world["shas"][2]
    result, calls, pinned = _pick(world, GENESIS_DEPLOY_UNGREEN=1, PICKER_RC=3)
    assert (result.returncode, pinned, calls) == (0, c3, [])
    assert "GENESIS_DEPLOY_UNGREEN=1" in result.stdout
    assert "LEVER=unset" in result.stdout
    assert "DEGRADED=ci:override\n" in result.stdout


def test_a_supervised_update_session_cannot_use_the_lever(world):
    """Installing a commit whose CI has not passed is the operator's decision: in a
    supervised session the lever refuses with exit 3 (the tiers stop for the
    operator) before anything changes, and the picker is never asked."""
    result, calls, pinned = _pick(world, GENESIS_DEPLOY_UNGREEN=1, GENESIS_UPDATE_TIER=1)
    assert (result.returncode, pinned, calls) == (3, None, [])
    assert "supervised update session" in result.stdout


def test_the_lever_is_spent_even_when_the_pick_does_not_run(world):
    result, _, _ = _pick(world, post_merge=True, GENESIS_DEPLOY_UNGREEN=1)
    assert "LEVER=unset" in result.stdout


@pytest.mark.parametrize(("post_merge", "on_live"), [(True, 0), (False, 1)])
def test_post_merge_and_live_pick_nothing(world, post_merge, on_live):
    result, calls, pinned = _pick(world, post_merge=post_merge, on_live=on_live, PICKER_RC=3)
    assert (result.returncode, pinned, calls) == (0, "", [])
    assert _g(world["work"], "rev-parse", "refs/remotes/origin/main") == world["shas"][0]


@pytest.mark.parametrize(
    "saved, expected",
    [
        ({"ci_degraded": "ci:unchecked"}, "ci:unchecked"),
        ({"ci_degraded": "ci:no_green_run"}, "ci:no_green_run"),
        ({"ci_degraded": "ci:override"}, "ci:override"),
        ({"ci_degraded": ""}, ""),
        ({"ci_degraded": "ci:unchecked,backup:x"}, ""),
        ({}, ""),
        (None, ""),
    ],
)
def test_post_merge_keeps_the_ci_record_of_the_run_it_finishes(world, saved, expected):
    """A conflicted update finishes in --post-merge, which picks nothing; the record
    that its commit's CI was not checked comes from the state the first run wrote."""
    if saved is not None:
        (world["tmp"] / "update_state.json").write_text(json.dumps(saved))
    result, calls, _ = _pick(world, post_merge=True)
    assert result.returncode == 0, result.stderr
    assert calls == []
    assert f"DEGRADED={expected}\n" in result.stdout


def test_the_state_file_carries_the_ci_record(tmp_path):
    text = update_text()
    start = text.index("_write_state() {")
    func = text[start : text.index("\n}\n", start) + 3]
    state = tmp_path / "update_state.json"
    script = (
        "set -Eeuo pipefail\n"
        f'HOME="{tmp_path}"\nSTATE_FILE="{state}"\nSTARTED_AT=t\nWERE_RUNNING=()\n'
        'GREEN_PIN_DEGRADED="ci:unchecked"\n' + func + '_write_state fetching\n'
    )
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    saved = json.loads(state.read_text())
    assert saved["ci_degraded"] == "ci:unchecked"
    assert saved["phase"] == "fetching" and saved["services_stopped"] == []


def test_the_fetch_uses_a_private_ref_and_leaves_none_behind(world):
    c1, c2, _ = world["shas"]
    _pick(world, PICKER_RC=0, PICKER_OUT=f"{c2} 1")
    refs = _g(world["work"], "for-each-ref", "--format=%(refname)", "refs/genesis/")
    assert refs == ""
    # The shared tracking ref is the post-backup fetch's to move, not this one's.
    assert _g(world["work"], "rev-parse", "refs/remotes/origin/main") == c1


def test_a_failed_fetch_refuses_before_asking_ci(world):
    _g(world["work"], "remote", "set-url", "origin", str(world["tmp"] / "gone"))
    result, calls, pinned = _pick(world, PICKER_RC=0, PICKER_OUT="x 0")
    assert (result.returncode, pinned, calls) == (1, None, [])
    assert "Nothing was changed" in result.stdout


# --- the pin, applied after the backup's fetch ------------------------------------------


def _apply(world, deploy_head, pinned):
    script = (
        "set -Eeuo pipefail\n"
        f'GENESIS_ROOT="{world["work"]}"\nUPDATE_REMOTE=origin\nDEPLOY_BRANCH=main\n'
        f'DEPLOY_HEAD="{deploy_head}"\nUPDATE_PINNED_TARGET="{pinned}"\n'
        'ROLLBACK_TAG=pre-update-test\ngit -C "$GENESIS_ROOT" tag "$ROLLBACK_TAG"\n'
        "_clear_deploy_state() { echo CLEARED; }\n"
        + _block("green-pin-apply")
        + 'echo "DEPLOY_HEAD=$DEPLOY_HEAD"\n'
    )
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=_env(world))
    head = next(
        (ln.split("=", 1)[1] for ln in result.stdout.splitlines() if ln.startswith("DEPLOY_HEAD=")),
        None,
    )
    tags = _g(world["work"], "tag", "-l", "pre-update-test")
    return result, head, tags


def test_main_moving_during_the_backup_still_installs_the_chosen_commit(world):
    _, c2, c3 = world["shas"]
    _g(world["work"], "fetch", "-q", "origin")
    result, head, tags = _apply(world, c3, c2)
    assert (result.returncode, head, tags) == (0, c2, "pre-update-test")
    assert "chosen before the backup" in result.stdout


def test_a_pin_equal_to_the_fetched_head_changes_nothing(world):
    c3 = world["shas"][2]
    _g(world["work"], "fetch", "-q", "origin")
    result, head, _ = _apply(world, c3, c3)
    assert (result.returncode, head) == (0, c3)
    assert "chosen before the backup" not in result.stdout


def test_no_pin_changes_nothing(world):
    """--post-merge and `live` pick nothing; the fetch block is theirs as before."""
    c3 = world["shas"][2]
    result, head, _ = _apply(world, c3, "")
    assert (result.returncode, head) == (0, c3)


def test_a_pin_no_longer_on_mains_line_refuses_and_deletes_the_tag(world):
    """main was rewritten during the backup: the chosen commit is not under the new head."""
    _, c2, c3 = world["shas"]
    _g(world["origin"], "reset", "-q", "--hard", world["shas"][0])
    _g(world["origin"], "commit", "-q", "--allow-empty", "-m", "rewritten")
    new_head = _g(world["origin"], "rev-parse", "HEAD")
    _g(world["work"], "fetch", "-q", "origin")
    _g(world["work"], "fetch", "-q", str(world["origin"]), c2)
    result, head, tags = _apply(world, new_head, c2)
    assert result.returncode == 1
    assert (head, tags) == (None, "")
    assert "CLEARED" in result.stdout and "nothing changed" in result.stdout


def test_a_pin_the_checkout_already_contains_says_so(world):
    """The first update after this ships runs the old, unpinned update.sh, so HEAD
    can be ahead of the newest green commit: nothing new to merge, said plainly."""
    c1, c2, c3 = world["shas"]
    _g(world["work"], "fetch", "-q", "origin")
    _g(world["work"], "reset", "-q", "--hard", c3)
    result, head, _ = _apply(world, c3, c2)
    assert (result.returncode, head) == (0, c2)
    assert "already contains" in result.stdout


# --- where the blocks sit -----------------------------------------------------------------


def test_the_pick_runs_before_the_backup_and_the_pin_is_applied_before_the_target_line():
    text = update_text()
    pick = text.index("# BEGIN green-pin (")
    backup = text.index('"$GENESIS_ROOT/scripts/backup.sh" >"$_backup_log"')
    tag = text.index('git -C "$GENESIS_ROOT" tag "$ROLLBACK_TAG"')
    read_head = text.index('"$_run_ref^{commit}"')
    apply_ = text.index("# BEGIN green-pin-apply (")
    target = text.index(
        'echo "  Deploy target: $UPDATE_REMOTE/$DEPLOY_BRANCH at ${DEPLOY_HEAD:0:12}"'
    )
    collisions = text.index('genesis_range_collisions "$GENESIS_ROOT" HEAD "$DEPLOY_HEAD"')
    assert pick < backup < tag < read_head < apply_ < target < collisions
    # The pick sits after the remote is chosen and the live checks have run.
    assert text.index("# END live-shape") < pick


def test_the_backup_degraded_record_starts_from_the_pick_and_appends():
    """PRE_UPDATE_DEGRADED goes into every history row; it starts from the pick's
    note, and a degraded backup adds to it rather than replacing it."""
    text = update_text()
    assert 'PRE_UPDATE_DEGRADED="${GREEN_PIN_DEGRADED:-}"' in text
    assert 'PRE_UPDATE_DEGRADED="backup:' not in text
    assert 'PRE_UPDATE_DEGRADED="${_backup_gate' not in text
    assert text.count('PRE_UPDATE_DEGRADED="${PRE_UPDATE_DEGRADED:+$PRE_UPDATE_DEGRADED,}') == 2


def test_supervised_updates_never_use_the_lever_and_stop_on_exit_3(updates_sandbox):
    from genesis.dashboard.routes import updates

    assert "GENESIS_DEPLOY_UNGREEN" in updates._TIER1_PROMPT
    assert "GENESIS_DEPLOY_UNGREEN" in updates._TIER2_PROMPT
    step = updates._TIER1_PROMPT.split("4. If exit 3", 1)[1].split("5. If exit 1", 1)[0]
    assert "commit to install" in step and "do not escalate" in step
    retry = updates._TIER1_PROMPT.split("5. If exit 1", 1)[1].split("6. If exit 4", 1)[0]
    assert "exits 3, 4 or 5" in retry, "a retried exit 3 stops like the first one"
    tier2 = updates._TIER2_PROMPT.split("If update.sh EXITS 3:", 1)[1].split("If update.sh EXITS 4:", 1)[0]
    assert "GENESIS_DEPLOY_UNGREEN" in tier2 and "escalation_file" in tier2
