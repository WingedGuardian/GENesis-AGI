"""deploy_code_only.sh on `live`, the integration branch the deploy manifest builds.

restart runs on it as it stands. pull and deploy never fast-forward it from
upstream (that would drop every candidate): they run the engine's rebuild under
the lock and marker they hold (#6003). pull then reports like a pull and does not
restart; deploy names what the rebuild left out of `live`, then restarts. A
refused rebuild passes the engine's reason through and changes nothing more. A
manifest that names another repository leaves the plain branch rule in force; one
that cannot be read refuses every mode but status. Driven against the real
script in the station fixture (#2978, PR C1a), with a stub engine in the
GENESIS_DEPLOY_CANDIDATES_ENGINE seam (the real one is tested in
test_deploy_candidates_*.py, and acts on the checkout it lives in).
"""

from __future__ import annotations

import json
import re
import shutil
import sys
import time
from pathlib import Path

import pytest

from tests.test_scripts._deploy_station import BUILD_CONFIG, PYPROJECT_UNMET, SCRIPT
from tests.test_scripts._deploy_station import advance_upstream as _advance_upstream
from tests.test_scripts._deploy_station import alerts as _alerts
from tests.test_scripts._deploy_station import assert_untouched as _assert_untouched
from tests.test_scripts._deploy_station import git as _git
from tests.test_scripts._deploy_station import inflight_report as _inflight_report
from tests.test_scripts._deploy_station import install_fixture as _install_fixture
from tests.test_scripts._deploy_station import last_reflog_time as _last_reflog_time
from tests.test_scripts._deploy_station import restarted as _restarted
from tests.test_scripts._deploy_station import run as _run

pytestmark = pytest.mark.skipif(sys.platform.startswith("win"), reason="bash-only")


def _on_live(st, manifest: object = "here") -> str:
    """Put the fixture checkout on `live` and write the deploy manifest:
    "here" binds it to this checkout, "elsewhere" to another repository, a str is
    written raw, None writes nothing. Returns HEAD."""
    _git(st["root"], "checkout", "-qb", "live")
    path = st["home"] / ".genesis" / "deploy_manifest.json"
    if manifest == "here":
        repo = (st["root"] / ".git").resolve()
        path.write_text(json.dumps({"version": 2, "repo": str(repo), "candidates": []}))
    elif manifest == "elsewhere":
        repo = (st["seed"] / ".git").resolve()
        path.write_text(json.dumps({"version": 2, "repo": str(repo), "candidates": []}))
    elif isinstance(manifest, str):
        path.write_text(manifest)
    return _git(st["root"], "rev-parse", "HEAD")


def test_restart_runs_on_live_as_it_stands(station):
    head = _on_live(station)
    _advance_upstream(station)
    r = _run(station, "restart")
    assert r.returncode == 0, r.stderr
    assert _restarted(station)
    assert _git(station["root"], "rev-parse", "HEAD") == head, "restart moved live"
    assert _git(station["root"], "symbolic-ref", "--short", "HEAD") == "live"
    assert f"Healthy — deployed {head}" in r.stdout


@pytest.mark.parametrize("manifest", ["elsewhere", None])
def test_a_live_branch_this_install_does_not_build_is_just_not_main(station, manifest):
    """A manifest naming another repository, or none at all: `live` is then an
    ordinary branch name, refused by the plain branch rule in every mode."""
    head = _on_live(station, manifest)
    r = _run(station, "restart")
    _assert_untouched(station, head, r)
    assert "is on 'live', not main" in r.stderr


@pytest.mark.parametrize("mode", ["restart", "deploy", "pull"])
@pytest.mark.parametrize("payload", ["{not json", json.dumps({"version": 2})])
def test_an_unreadable_manifest_on_live_refuses(station, mode, payload):
    head = _on_live(station, payload)
    r = _run(station, mode)
    _assert_untouched(station, head, r)
    assert "cannot tell whether" in r.stderr


def test_status_still_answers_on_live(station):
    _on_live(station, "{not json")
    r = _run(station, "status")
    assert r.returncode == 0, r.stderr
    assert "bracket:" in r.stdout


def test_main_ignores_a_broken_manifest(station):
    """The manifest is consulted only on `live`: main deploys as before."""
    (station["home"] / ".genesis" / "deploy_manifest.json").write_text("{not json")
    head = _git(station["root"], "rev-parse", "HEAD")
    r = _run(station, "restart")
    assert r.returncode == 0, r.stderr
    assert f"Healthy — deployed {head}" in r.stdout


# ── pull and deploy on `live`: the engine's rebuild (#6003) ─────────────────

# The engine's contract as deploy_code_only.sh relies on it: argv, the inherited
# update.lock fd (held, the same open file), the deploy marker held by the
# caller, EPHEMERAL_DIRTY_RE passed in, no DEPLOY_CANDIDATES_OWN_STATE_PID (a
# hand run: the engine writes and clears its own move row). It also records
# whether genesis-server was stopped when the rebuild ran, and AGENTS.md's
# content then. STUB_MODE: "move" (default) commits on `live` like a rebuild
# that changed files, "unchanged" moves nothing, "refuse" refuses on stderr and
# exits 1, "hand-row" writes its move row and exits 1 without moving (killed
# mid-move), "fail-moved" moves and then exits 1, "unmet" moves to a tree whose
# pyproject.toml the venv does not satisfy. `live-shaped` prints a base and
# exits 0, or refuses with STUB_SHAPE=bad.
_STUB_ENGINE = r"""
import fcntl, json, os, subprocess, sys
root = os.environ["GENESIS_DEPLOY_ROOT"]
mode = os.environ.get("STUB_MODE", "move")
home = os.environ["HOME"]
if sys.argv[1] == "live-shaped":
    with open(os.environ["STUB_LOG"], "a") as fh:
        fh.write(json.dumps({"argv": sys.argv[1:]}) + "\n")
    if os.environ.get("STUB_SHAPE") == "bad":
        print(f"{sys.argv[2]} is not a rebuild's tip: stub", file=sys.stderr)
        sys.exit(1)
    print("0" * 40)
    sys.exit(0)
fd = os.environ.get("DEPLOY_CANDIDATES_LOCK_FD", "")
lock = "unpassed"
if fd.isdigit():
    try:
        a = os.fstat(int(fd))
        b = os.stat(os.path.join(home, ".genesis", "locks", "update.lock"))
        lock = "other-file"
        if (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino):
            fcntl.flock(int(fd), fcntl.LOCK_EX | fcntl.LOCK_NB)
            lock = "held"
    except OSError as exc:
        lock = f"bad: {exc}"
calls = os.environ["STUB_CALLS"]
stopped = os.path.exists(calls) and "stop genesis-server" in open(calls).read()
with open(os.environ["STUB_LOG"], "a") as fh:
    fh.write(json.dumps({
        "argv": sys.argv[1:],
        "lock": lock,
        "marker": os.path.exists(os.path.join(home, ".genesis", "update_in_progress.pid")),
        "re": bool(os.environ.get("DEPLOY_CANDIDATES_EPHEMERAL_RE")),
        "own": os.environ.get("DEPLOY_CANDIDATES_OWN_STATE_PID"),
        "stopped": stopped,
        "agents": open(os.path.join(root, "AGENTS.md")).read(),
    }) + "\n")


def git(*args):
    return subprocess.run(
        ["git", "-C", root, "-c", "user.email=t@local", "-c", "user.name=t", *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


if mode == "refuse":
    if os.environ.get("STUB_TOUCH"):
        with open(os.path.join(root, "AGENTS.md"), "w") as fh:
            fh.write(os.environ["STUB_TOUCH"])
    print("ERROR: this install is not ready to run candidates on `live`; nothing changed:\n"
          "  - stub readiness refusal", file=sys.stderr)
    sys.exit(1)
print("deploy_candidates rebuild 20261223T000000Z")
print("  base: origin/main 0123456789ab")
print("  live:     feat/kept (89abcdef0123)")
print("  EXCLUDED: feat/gone — PR #8 is CLOSED")
print("  retiring: feat/merged")
if mode == "hand-row":
    with open(os.path.join(home, ".genesis", "update_state.json"), "w") as fh:
        json.dump({"phase": "merging", "writer": "deploy_candidates", "pid": os.getpid()}, fh)
    print("ERROR: unexpected OSError: stub killed mid-move", file=sys.stderr)
    sys.exit(1)
if mode == "unchanged":
    print("  checkout: unchanged (0123456789ab): same origin/main, same candidate heads.")
else:
    files = {"src/genesis/_rebuilt.py": "# rebuilt\n"}
    if mode == "unmet":
        files["pyproject.toml"] = os.environ["STUB_PYPROJECT"]
    for name, body in files.items():
        path = os.path.join(root, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(body)
        git("add", name)
    git("commit", "-q", "-m", "Merge feat/kept into live")
    print("  retired: feat/merged — PR #7 is in origin/main")
print("  The server was not restarted: it runs what it loaded until it does. Next step, when no")
print("  validation holds the lock: scripts/deploy_code_only.sh restart (launch it detached).")
sys.exit(1 if mode == "fail-moved" else 0)
"""


def _stub(st, mode: str = "move", **extra: str) -> dict:
    engine = st["tmp"] / "stub_engine.py"
    engine.write_text(_STUB_ENGINE)
    return {
        **st["env"],
        "GENESIS_DEPLOY_CANDIDATES_ENGINE": str(engine),
        "STUB_LOG": str(st["tmp"] / "engine.log"),
        "STUB_CALLS": str(st["calls"]),
        "STUB_MODE": mode,
        "STUB_PYPROJECT": PYPROJECT_UNMET,
        **extra,
    }


def _engine_calls(st, cmd: str = "rebuild") -> list[dict]:
    log = st["tmp"] / "engine.log"
    if not log.exists():
        return []
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    return [r for r in rows if r["argv"][0] == cmd]


def _booted_before_the_rebuild(st) -> dict:
    """The server booted after every move so far and a whole second before the
    rebuild's commit, so the reflog names its boot commit (the old tip) rather
    than the rebuild's, or nothing (a move in the boot's own second)."""
    boot = _last_reflog_time(st["root"]) + 1
    while time.time() < boot + 1:
        time.sleep(0.05)
    return {"BOOTED_AT": str(boot)}


def _left_out_summary(stdout: str) -> str:
    """The script's own summary of what the rebuild left out of `live` (the
    engine's pass-through output says it too; this is the script's restatement)."""
    start = stdout.index("Left out of live by this rebuild:")
    return stdout[start : start + 400]


def _systemctl(st) -> list[str]:
    return st["calls"].read_text().splitlines() if st["calls"].exists() else []


def _backup_root(st) -> Path:
    roots = sorted((st["home"] / ".genesis" / "premerge-backups").iterdir())
    assert len(roots) == 1, roots
    return roots[0]


def test_pull_on_live_rebuilds_reports_and_does_not_restart(station):
    old = _on_live(station)
    _advance_upstream(station)
    r = _run(station, "pull", env=_stub(station, **_booted_before_the_rebuild(station)))
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert not _restarted(station), "pull on live must never restart"
    calls = _engine_calls(station)
    assert [c["argv"] for c in calls] == [
        ["rebuild", "--expect-branch", "live", "--expect-head", old]
    ]
    assert calls[0]["lock"] == "held", "the engine runs under this run's update.lock"
    assert calls[0]["marker"], "the deploy marker is held across the rebuild"
    assert calls[0]["re"] and calls[0]["own"] is None
    assert not calls[0]["stopped"], "pull never stops the server"
    new = _git(station["root"], "rev-parse", "HEAD")
    assert new != old
    assert _git(station["root"], "symbolic-ref", "--short", "HEAD") == "live"
    assert [c["argv"] for c in _engine_calls(station, "live-shaped")] == [["live-shaped", new]]
    # The pull's own report: what the running server has not loaded, and the step.
    assert "PENDING" in r.stdout and "src/genesis/_rebuilt.py" in r.stdout
    assert (
        "Next step, once no validation holds the lock: scripts/deploy_code_only.sh restart"
        in r.stdout
    )
    assert f"Rebuilt — live at {new} (no restart)." in r.stdout
    assert not station["marker"].exists()
    assert not _alerts(station)


def test_pull_on_live_names_retired_and_excluded_candidates(station):
    _on_live(station)
    r = _run(station, "pull", env=_stub(station))
    assert r.returncode == 0, (r.stdout, r.stderr)
    summary = _left_out_summary(r.stdout)
    assert "feat/merged" in summary and "feat/gone — PR #8 is CLOSED" in summary
    # The engine saves the manifest after its move: "retiring", never "retired".
    assert "retiring: feat/merged" in summary and "retired:" not in summary
    assert "feat/kept" not in summary


def test_deploy_on_live_stops_rebuilds_names_what_left_then_restarts(station):
    old = _on_live(station)
    r = _run(station, "deploy", env=_stub(station, **_booted_before_the_rebuild(station)))
    assert r.returncode == 0, (r.stdout, r.stderr)
    calls = _engine_calls(station)
    assert [c["argv"][0] for c in calls] == ["rebuild"]
    assert calls[0]["stopped"], "deploy on live stops the server before the rebuild, as on main"
    new = _git(station["root"], "rev-parse", "HEAD")
    assert new != old
    assert _restarted(station)
    assert f"Healthy — deployed {new}" in r.stdout
    summary_at = r.stdout.index("Left out of live by this rebuild:")
    assert summary_at < r.stdout.index("Restarting genesis-server")
    assert "feat/merged" in _left_out_summary(r.stdout)
    # The engine's "next step: restart" is answered by the script itself.
    assert "this deploy restarts genesis-server now" in r.stdout
    assert not _alerts(station)


def test_the_default_mode_on_live_is_the_deploy(station):
    _on_live(station)
    r = _run(station, env=_stub(station, **_booted_before_the_rebuild(station)))
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert _engine_calls(station) and _restarted(station)


def test_deploy_on_live_stops_and_restarts_even_when_nothing_changes(station):
    """No shortcut on live: whether the rebuild changes what the server loads is
    known only after it, and the server is stopped before it."""
    head = _on_live(station)
    r = _run(station, "deploy", env=_stub(station, "unchanged"))
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert _git(station["root"], "rev-parse", "HEAD") == head
    assert _engine_calls(station)[0]["stopped"]
    assert _restarted(station)
    assert f"Healthy — deployed {head}" in r.stdout


@pytest.mark.parametrize("mode", ["deploy", "pull"])
def test_a_refused_rebuild_passes_the_reason_through_and_changes_nothing(station, mode):
    head = _on_live(station)
    r = _run(station, mode, env=_stub(station, "refuse"))
    _assert_untouched(station, head, r)
    assert "stub readiness refusal" in r.stderr
    assert "nothing else was done" in r.stderr
    lines = _systemctl(station)
    stops = [i for i, c in enumerate(lines) if " stop genesis-server" in c]
    starts = [i for i, c in enumerate(lines) if " start genesis-server" in c]
    if mode == "deploy":
        # Stopped before the rebuild, started again on the unchanged tree.
        assert stops and starts and stops[0] < starts[-1]
        assert "Starting genesis-server again on the unchanged tree" in r.stdout
    else:
        assert not stops and not starts


@pytest.mark.parametrize("mode", ["deploy", "pull"])
def test_a_rebuild_killed_mid_move_alerts_even_with_head_unchanged(station, mode):
    """The engine's own move row still standing means the move began: HEAD alone
    cannot say the tree is unwritten."""
    head = _on_live(station)
    r = _run(station, mode, env=_stub(station, "hand-row"))
    assert r.returncode == 1
    assert _git(station["root"], "rev-parse", "HEAD") == head
    assert "repair-move" in r.stderr
    assert "refused" not in r.stderr.split("ERROR:")[-1]
    assert _alerts(station), "a rebuild that began moving and failed pages"


def test_a_rebuild_that_fails_after_moving_alerts(station):
    head = _on_live(station)
    r = _run(station, "pull", env=_stub(station, "fail-moved"))
    assert r.returncode == 1
    assert _git(station["root"], "rev-parse", "HEAD") != head
    assert not _restarted(station)
    assert _alerts(station), "a rebuild that moved live and then failed pages"


@pytest.mark.parametrize("mode", ["deploy", "pull"])
def test_a_tip_that_is_not_live_shaped_fails(station, mode):
    _on_live(station)
    r = _run(station, mode, env=_stub(station, STUB_SHAPE="bad"))
    assert r.returncode == 1
    assert "not a rebuild's tip" in r.stderr
    assert not _restarted(station)
    assert _alerts(station)


def test_deploy_on_live_refuses_server_sessions_before_the_rebuild(station):
    """deploy's session refusal is the last step before its stop, so it comes
    before the rebuild and changes nothing."""
    head = _on_live(station)
    item = {
        "id": "11111111-2222-4333-8444-555555555555",
        "kind": "direct_session",
        "label": "direct_session (observe)",
        "started_at": time.time() - 120,
    }
    stub = _stub(station)
    env = {
        **_inflight_report(station, [item]),
        **{k: v for k, v in stub.items() if k.startswith(("GENESIS_DEPLOY_CANDIDATES", "STUB_"))},
    }
    r = _run(station, "deploy", env=env)
    _assert_untouched(station, head, r)
    assert _engine_calls(station) == [], "the rebuild ran before the session refusal"
    assert not any(" stop genesis-server" in c for c in _systemctl(station))
    assert "--allow-killing" in r.stderr


@pytest.mark.parametrize("mode", ["deploy", "pull"])
def test_an_edited_agents_md_is_backed_up_and_reset_before_the_rebuild(station, mode):
    _on_live(station)
    (station["root"] / "AGENTS.md").write_text("install-local stats\n")
    r = _run(station, mode, env=_stub(station))
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert _engine_calls(station)[0]["agents"] == "stats\n", "the rebuild saw the local edit"
    assert (_backup_root(station) / "AGENTS.md" / "current").read_text() == "install-local stats\n"
    assert "NOT put back" in r.stdout and "by hand" in r.stdout


def test_an_agents_md_edit_made_during_the_stop_is_backed_up_and_reset(station):
    root = station["root"]
    _on_live(station)
    env = _stub(station, ON_STOP=f'printf "written during stop\\n" > "{root}/AGENTS.md"')
    r = _run(station, "deploy", env=env)
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert _engine_calls(station)[0]["agents"] == "stats\n"
    late = _backup_root(station) / "late" / "AGENTS.md" / "current"
    assert late.read_text() == "written during stop\n"
    assert r.stdout.index("Stopping genesis-server") < r.stdout.index(
        "Backed up local edits made during the stop to AGENTS.md"
    )


def test_a_refusal_names_update_sh_for_an_edited_install_local_file(station):
    """The three install-local files are never reset here: when the rebuild
    would overwrite one, the engine refuses (git cannot switch over it), and the
    script names update.sh, which carries it across."""
    _on_live(station)
    root = station["root"]
    (root / ".serena").mkdir()
    (root / ".serena" / "project.yml").write_text("tracked: 1\n")
    _git(root, "add", ".serena/project.yml")
    _git(root, "-c", "user.email=t@local", "-c", "user.name=t", "commit", "-qm", "serena")
    head = _git(root, "rev-parse", "HEAD")
    (root / ".serena" / "project.yml").write_text("local: 1\n")
    r = _run(station, "pull", env=_stub(station, "refuse"))
    _assert_untouched(station, head, r)
    assert ".serena/project.yml is edited locally" in r.stderr
    assert "scripts/update.sh" in r.stderr
    assert (root / ".serena" / "project.yml").read_text() == "local: 1\n"


def test_deploy_on_live_with_an_unmet_venv_restarts_through_the_health_check_and_alerts(station):
    """Only the rebuild can name its pyproject.toml, and the server is already
    stopped: it goes through the normal restart and health window (deploy never
    leaves it down), and ONE alert of its own names update.sh --post-merge."""
    _on_live(station)
    r = _run(station, "deploy", env=_stub(station, "unmet"))
    assert r.returncode == 1, (r.stdout, r.stderr)
    assert _restarted(station), "the venv mismatch skipped the health-checked restart"
    assert "Healthy — deployed" in r.stdout, "the health window did not run"
    assert not any(" start genesis-server" in c for c in _systemctl(station))
    sent = _alerts(station)
    assert len(sent) == 1, [p.read_text() for p in sent]
    body = sent[0].read_text()
    assert "does not match its pyproject.toml" in body and "update.sh --post-merge" in body
    assert "not the commit this run checked" not in body
    assert "Converge by hand" not in body


def test_pull_on_live_with_an_unmet_venv_fails_and_names_update_sh_as_the_next_step(station):
    """The tree moved onto code the venv cannot run: the report and the alert,
    then a non-zero exit (main refuses the same mismatch with exit 1)."""
    _on_live(station)
    r = _run(station, "pull", env=_stub(station, "unmet", **_booted_before_the_rebuild(station)))
    assert r.returncode == 1, (r.stdout, r.stderr)
    assert not _restarted(station)
    assert (
        "Next step, once no validation holds the lock: scripts/update.sh --post-merge" in r.stdout
    )
    assert (
        "Next step, once no validation holds the lock: scripts/deploy_code_only.sh restart"
        not in r.stdout
    )
    # The engine's own advice is printed, and answered.
    engine_says = (
        "validation holds the lock: scripts/deploy_code_only.sh restart (launch it detached)."
    )
    assert engine_says in r.stdout
    answer = "The engine's next step above does not apply: the venv must match the rebuilt pyproject.toml first"
    assert r.stdout.index(engine_says) < r.stdout.index(answer)
    sent = _alerts(station)
    assert len(sent) == 1, [p.read_text() for p in sent]
    alert = json.loads(sent[0].read_text())
    assert alert["severity"] == "critical"
    assert "does not match its pyproject.toml" in sent[0].read_text()


_PYPROJECT_FUTURE_PYTHON = (
    BUILD_CONFIG
    + '[project]\nname = "fixture"\nrequires-python = ">=3.99"\ndependencies = ["packaging"]\n'
)


@pytest.mark.parametrize("mode", ["deploy", "pull"])
def test_a_rebuilt_requires_python_this_venv_cannot_run_is_not_sent_to_a_reinstall(station, mode):
    _on_live(station)
    _install_fixture(station["site"], station["root"], requires_python=">=3.99")
    env = _stub(
        station,
        "unmet",
        STUB_PYPROJECT=_PYPROJECT_FUTURE_PYTHON,
        **_booted_before_the_rebuild(station),
    )
    r = _run(station, mode, env=env)
    assert r.returncode == 1, (r.stdout, r.stderr)
    assert "needs a Python version (its requires-python)" in r.stderr
    sent = _alerts(station)
    assert len(sent) == 1, [p.read_text() for p in sent]
    body = sent[0].read_text()
    assert "requires-python" in body and "--post-merge" not in body
    if mode == "pull":
        assert "Next step, once no validation holds the lock: scripts/update.sh" not in r.stdout
        assert "a venv on a Python that satisfies" in r.stdout


def test_a_failed_reset_on_a_live_pull_alerts(station):
    """Past the backup the excused file is being reset: a failure there is not a
    refusal, as on main."""
    _on_live(station)
    root = station["root"]
    (root / "AGENTS.md").write_text("install-local stats\n")
    real_git = shutil.which("git")
    assert real_git is not None
    shim = station["shims"] / "git"
    shim.write_text(
        "#!/bin/bash\n"
        'args=("$@")\n'
        "for ((i = 0; i < ${#args[@]}; i++)); do\n"
        '  if [[ "${args[i]}" == checkout && "${args[i+1]:-}" == HEAD '
        '&& "${args[i+2]:-}" == -- && "${args[i+3]:-}" == AGENTS.md ]]; then\n'
        '    echo "forced reset failure" >&2\n'
        "    exit 1\n"
        "  fi\n"
        "done\n"
        f'exec "{real_git}" "$@"\n'
    )
    shim.chmod(0o755)
    r = _run(station, "pull", env=_stub(station))
    assert r.returncode == 1, (r.stdout, r.stderr)
    assert "could not reset AGENTS.md" in r.stderr
    assert _engine_calls(station) == []
    assert _alerts(station), "a reset that failed partway pages, as on main"


@pytest.mark.parametrize("staged", [False, True])
def test_a_refused_rebuild_puts_the_reset_file_back(station, staged):
    """A refused rebuild moved nothing, so the excused edit it reset goes back,
    in the tree and, when it was staged, in the index; its backup stays."""
    head = _on_live(station)
    root = station["root"]
    (root / "AGENTS.md").write_text("install-local stats\n")
    if staged:
        _git(root, "add", "AGENTS.md")
    r = _run(station, "pull", env=_stub(station, "refuse"))
    _assert_untouched(station, head, r)
    assert (root / "AGENTS.md").read_text() == "install-local stats\n", "the reset was not undone"
    cached = _git(root, "diff", "--cached", "--name-only")
    assert ("AGENTS.md" in cached) == staged
    backup = _backup_root(station)
    assert (backup / "AGENTS.md" / "current").read_text() == "install-local stats\n"
    assert "put back" in r.stderr and "NOT put back" not in r.stderr


def test_a_file_rewritten_during_a_refused_rebuild_is_not_overwritten(station):
    """A writer that changed the reset file while the engine ran (no lock of
    this run held it) keeps its content: the older backup is not put over it."""
    head = _on_live(station)
    root = station["root"]
    (root / "AGENTS.md").write_text("install-local stats\n")
    r = _run(station, "pull", env=_stub(station, "refuse", STUB_TOUCH="indexer wrote this\n"))
    _assert_untouched(station, head, r)
    assert (root / "AGENTS.md").read_text() == "indexer wrote this\n"
    assert "changed again after its reset" in r.stderr
    assert "NOT put back" in r.stderr


def test_a_refused_deploy_rebuild_puts_back_the_edit_made_during_the_stop(station):
    head = _on_live(station)
    root = station["root"]
    (root / "AGENTS.md").write_text("install-local stats\n")
    env = _stub(station, "refuse", ON_STOP=f'printf "written during stop\\n" > "{root}/AGENTS.md"')
    r = _run(station, "deploy", env=env)
    _assert_untouched(station, head, r)
    assert (root / "AGENTS.md").read_text() == "written during stop\n"


def test_the_engine_gets_the_branch_name_when_a_tag_shares_it(station):
    """`symbolic-ref --short` prints heads/live when a tag is also named live; the
    engine builds refs/heads/<name> from what it is given (Codex P2 on #6016)."""
    root = station["root"]
    _on_live(station)
    _git(root, "tag", "live")
    r = _run(station, "pull", env=_stub(station))
    assert r.returncode == 0, (r.stdout, r.stderr)
    argv = _engine_calls(station)[0]["argv"]
    assert argv[argv.index("--expect-branch") + 1] == "live"


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
@pytest.mark.parametrize("mode", ["deploy", "pull"])
def test_a_hidden_edit_to_an_excused_file_refuses_before_anything(station, mode, flag):
    """An edit git status cannot see is neither backed up nor reset: refused by
    name with main's remedy, before the stop (CodeRabbit on #6016)."""
    head = _on_live(station)
    root = station["root"]
    (root / "AGENTS.md").write_text("hidden stats\n")
    _git(root, "update-index", flag, "AGENTS.md")
    r = _run(station, mode, env=_stub(station))
    _assert_untouched(station, head, r)
    assert "hidden by assume-unchanged or skip-worktree" in r.stderr
    assert _engine_calls(station) == []
    assert not any(" stop genesis-server" in c for c in _systemctl(station))
    assert (root / "AGENTS.md").read_text() == "hidden stats\n"


def test_a_partial_move_frees_update_lock_before_the_exit_trap_starts_the_server(station):
    """The boot repair takes update.lock to heal the engine's move row; held by
    this shell, it waits out its boot budget and refuses, and the start fails."""
    _on_live(station)
    lock = station["home"] / ".genesis" / "locks" / "update.lock"
    seen = station["tmp"] / "lock_at_start"
    probe = f'if flock -n "{lock}" true; then echo free; else echo held; fi > "{seen}"'
    r = _run(station, "deploy", env=_stub(station, "hand-row", ON_START=probe))
    assert r.returncode == 1
    assert seen.read_text().strip() == "free"
    assert "repair-move" in r.stderr


def test_an_inherited_pending_next_step_changes_nothing(station):
    _on_live(station)
    env = _stub(station, _PENDING_NEXT="rm -rf /", **_booted_before_the_rebuild(station))
    r = _run(station, "pull", env=env)
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert "rm -rf" not in r.stdout
    assert (
        "Next step, once no validation holds the lock: scripts/deploy_code_only.sh restart"
        in r.stdout
    )


def test_restart_on_live_never_runs_the_engine(station):
    head = _on_live(station)
    r = _run(station, "restart", env=_stub(station))
    assert r.returncode == 0, r.stderr
    assert _engine_calls(station) == []
    assert _git(station["root"], "rev-parse", "HEAD") == head


@pytest.mark.parametrize("mode", ["deploy", "pull"])
def test_main_never_runs_the_engine(station, mode):
    _advance_upstream(station)
    r = _run(station, mode, env=_stub(station))
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert _engine_calls(station) == []
    assert "Merged " in r.stdout


def test_the_engine_must_live_in_the_checkout_it_rebuilds(station):
    """The engine acts on the checkout it lives in: run from another checkout
    than GENESIS_DEPLOY_ROOT names (as here: this repository's script, the
    station's fixture), with no engine named, the script refuses instead of
    rebuilding the wrong one."""
    head = _on_live(station)
    r = _run(station, "pull")
    _assert_untouched(station, head, r)
    assert "acts on the checkout it lives in" in r.stderr


def test_the_engine_seam_is_honoured_only_beside_the_root_seam():
    """GENESIS_DEPLOY_CANDIDATES_ENGINE is test-only in shape: read only when
    GENESIS_DEPLOY_ROOT is set too. (Static: run without the root seam, the
    script targets its own checkout, which a test can never let it rebuild.)"""
    text = SCRIPT.read_text()
    reads = re.findall(r"^.*GENESIS_DEPLOY_CANDIDATES_ENGINE.*$", text, re.M)
    code = [ln for ln in reads if not ln.lstrip().startswith("#")]
    assert len(code) == 2, code  # the guard's test and its one assignment
    guarded = re.search(
        r'if \[ -n "\$\{GENESIS_DEPLOY_ROOT:-\}" \] && \[ -n "\$\{GENESIS_DEPLOY_CANDIDATES_ENGINE:-\}" \]; then\n'
        r'\s*_ENGINE="\$GENESIS_DEPLOY_CANDIDATES_ENGINE"',
        text,
    )
    assert guarded, "the engine seam must sit under the GENESIS_DEPLOY_ROOT seam"
