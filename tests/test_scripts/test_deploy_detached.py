"""scripts/deploy_detached.sh: launch update.sh or deploy_code_only.sh detached.

The script runs from a throwaway checkout (a copy of the launcher and the
server_sessions helper in a fresh `git init`), with fake `systemd-run`,
`systemctl` and `loginctl` first on PATH. No test reaches the real user manager:
each shim records the argv it was given, one NUL-separated file per call.

What is pinned:
  * the payload is a closed list: only the two deploy scripts, only their
    documented flags, and free-text values checked against a pattern. Nothing a
    caller types reaches a shell: the launch argv carries no `bash -c` and every
    value arrives as its own argv element;
  * only variables SET in the caller are forwarded (systemd-run --setenv=NAME
    sets an unset NAME to empty; MEASURED on systemd 255);
  * the preflight refusals: a linked worktree, no linger, no noninteractive
    sudo (update only), a supervised update session taking a template, a
    log path systemd would rewrite, and a server-launched caller asking for an
    update or --allow-killing;
  * the verify step reads the ExecStopPost trailer first, then is-active.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_LAUNCHER = _REPO / "scripts" / "deploy_detached.sh"
_SESSIONS = _REPO / "scripts" / "lib" / "server_sessions.py"
_CHECKOUT = _REPO / "scripts" / "lib" / "deploy_checkout.sh"

_SYSTEMD_RUN = r"""#!/bin/bash
n=$(ls "$SHIM_CALLS" | wc -l)
printf '%s\0' systemd-run "$@" > "$SHIM_CALLS/$(printf '%03d' "$n")"
for a in "$@"; do
  [ "$a" = sudo ] && exit "${SHIM_SUDO_RC:-0}"
done
log=""
unit=""
prev=""
for a in "$@"; do
  [ "$prev" = --unit ] && unit="$a"
  prev="$a"
  case "$a" in StandardOutput=append:*) log="${a#StandardOutput=append:}" ;; esac
done
[ -n "${SHIM_OUTPUT:-}" ] && [ -n "$log" ] && printf '%s\n' "$SHIM_OUTPUT" >> "$log"
[ -n "${SHIM_TRAILER:-}" ] && [ -n "$log" ] && printf '%s\n' "${SHIM_TRAILER//@UNIT@/$unit}" >> "$log"
if [ -n "${SHIM_TRAILER_LATE:-}" ] && [ -n "$log" ]; then
  # Written after the launcher's first reads, as ExecStopPost does while the
  # unit reads `deactivating`.
  ( sleep 1; printf '%s\n' "${SHIM_TRAILER_LATE//@UNIT@/$unit}" >> "$log" ) >/dev/null 2>&1 &
fi
exit "${SHIM_LAUNCH_RC:-0}"
"""

_SYSTEMCTL = r"""#!/bin/bash
n=$(ls "$SHIM_CALLS" | wc -l)
printf '%s\0' systemctl "$@" > "$SHIM_CALLS/$(printf '%03d' "$n")"
[ "$1" = --user ] || exit 9
case "$2" in
  show) [ -z "${SHIM_SHOW_RC:-}" ] || exit "$SHIM_SHOW_RC"; echo "${SHIM_MAINPID:-0}" ;;
  is-active) echo "${SHIM_ACTIVE:-active}"; [ "${SHIM_ACTIVE:-active}" = active ] ;;
  list-units) printf '%s' "${SHIM_DEPLOY_UNITS:-}" ;;
  *) exit 9 ;;
esac
"""

_LOGINCTL = r"""#!/bin/bash
echo "Linger=${SHIM_LINGER:-yes}"
"""


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture()
def station(tmp_path: Path) -> dict:
    repo = tmp_path / "repo"
    (repo / "scripts" / "lib").mkdir(parents=True)
    shutil.copy2(_LAUNCHER, repo / "scripts" / "deploy_detached.sh")
    shutil.copy2(_SESSIONS, repo / "scripts" / "lib" / "server_sessions.py")
    shutil.copy2(_CHECKOUT, repo / "scripts" / "lib" / "deploy_checkout.sh")
    for name in ("update.sh", "deploy_code_only.sh"):
        p = repo / "scripts" / name
        p.write_text("#!/bin/bash\nexit 0\n")
        p.chmod(0o755)
    _git(repo, "init", "-q")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in (
        ("systemd-run", _SYSTEMD_RUN),
        ("systemctl", _SYSTEMCTL),
        ("loginctl", _LOGINCTL),
    ):
        (bindir / name).write_text(body)
        (bindir / name).chmod(0o755)
    calls = tmp_path / "calls"
    calls.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    env = {
        "PATH": f"{bindir}:/usr/bin:/bin",
        "HOME": str(home),
        "SHIM_CALLS": str(calls),
        "XDG_RUNTIME_DIR": str(tmp_path / "run"),
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/nonexistent",
        "GENESIS_DEPLOY_DETACHED_SETTLE": "0",
    }
    return {"repo": repo, "calls": calls, "home": home, "env": env, "tmp": tmp_path}


def _run(
    st: dict, *args: str, script: Path | None = None, **env: str
) -> subprocess.CompletedProcess:
    full_env = {**st["env"], **env}
    launcher = script or st["repo"] / "scripts" / "deploy_detached.sh"
    return subprocess.run(
        ["bash", str(launcher), *args], env=full_env, capture_output=True, text=True, timeout=60
    )


def _calls(st: dict) -> list[list[str]]:
    return [
        [a.decode() for a in p.read_bytes().split(b"\0")[:-1]]
        for p in sorted(st["calls"].iterdir())
    ]


def _launch(st: dict) -> list[str]:
    """The one systemd-run call that launched the deploy (not the sudo probe)."""
    launches = [c for c in _calls(st) if c[0] == "systemd-run" and "sudo" not in c]
    assert len(launches) == 1, launches
    return launches[0]


def _no_launch(st: dict) -> None:
    assert not [c for c in _calls(st) if c[0] == "systemd-run" and "sudo" not in c]


# --- the launch itself -----------------------------------------------------


def test_update_launches_the_script_itself_with_no_shell(station):
    r = _run(station, "update", "--post-merge")
    assert r.returncode == 0, r.stderr
    argv = _launch(station)
    payload = argv[argv.index("--") + 1 :]
    assert payload == [str(station["repo"] / "scripts" / "update.sh"), "--post-merge"]
    assert "bash" not in argv and "-c" not in argv
    assert "--user" in argv and "--collect" in argv
    unit = argv[argv.index("--unit") + 1]
    assert unit.startswith("genesis-deploy-update-")
    assert f"--working-directory={station['repo']}" in argv
    log = next(a for a in argv if a.startswith("StandardOutput=append:")).split(":", 1)[1]
    assert f"StandardError=append:{log}" in argv
    assert log.startswith(str(station["home"] / "tmp") + "/")
    post = next(a for a in argv if a.startswith("ExecStopPost="))
    assert f"[deploy-detached] unit={unit} " in post and "$EXIT_STATUS" in post and log in post
    assert unit in r.stdout and log in r.stdout


def test_code_only_defaults_to_deploy_and_passes_values_as_separate_words(station):
    r = _run(station, "code-only", "--wait", "60", "--allow-killing", "123@456,abc-1")
    assert r.returncode == 0, r.stderr
    argv = _launch(station)
    payload = argv[argv.index("--") + 1 :]
    assert payload == [
        str(station["repo"] / "scripts" / "deploy_code_only.sh"),
        "deploy",
        "--wait",
        "60",
        "--allow-killing",
        "123@456,abc-1",
    ]
    assert argv[argv.index("--unit") + 1].startswith("genesis-deploy-code-only-")


def test_take_template_values_reach_update_sh_verbatim(station):
    r = _run(
        station,
        "update",
        "--take-template",
        "genesis-server.service",
        "--take-template",
        "/etc/systemd/journald.conf.d/genesis.conf",
        "--take-template",
        "etc:*",
    )
    assert r.returncode == 0, r.stderr
    payload = _launch(station)
    payload = payload[payload.index("--") + 1 :]
    assert payload[1:] == [
        "--take-template",
        "genesis-server.service",
        "--take-template",
        "/etc/systemd/journald.conf.d/genesis.conf",
        "--take-template",
        "etc:*",
    ]


def test_only_variables_set_in_the_caller_are_forwarded(station):
    env = dict(station["env"])
    r = subprocess.run(
        ["bash", str(station["repo"] / "scripts" / "deploy_detached.sh"), "update"],
        env={**env, "SSH_AUTH_SOCK": "/run/agent.sock", "GENESIS_SYNC_PRIVATE_PATTERNS": ""},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r.returncode == 0, r.stderr
    argv = _launch(station)
    setenv = [a for a in argv if a.startswith("--setenv=")]
    assert "--setenv=PATH" in setenv
    assert "--setenv=SSH_AUTH_SOCK" in setenv
    # Set but empty: forwarded as it is, so bootstrap sees what the caller had.
    assert "--setenv=GENESIS_SYNC_PRIVATE_PATTERNS" in setenv
    # Unset: never named, because --setenv=NAME would hand the unit NAME="".
    assert not [a for a in setenv if a.startswith("--setenv=GENESIS_HOME")]


def test_the_ci_lever_is_forwarded_when_set(station):
    """GENESIS_DEPLOY_UNGREEN=1 is the operator's one-run choice; the detached unit
    must see it, or the update it launches still applies the CI check."""
    r = _run(station, "update", GENESIS_DEPLOY_UNGREEN="1")
    assert r.returncode == 0, r.stderr
    assert "--setenv=GENESIS_DEPLOY_UNGREEN" in _launch(station)


def test_genesis_home_is_forwarded_when_set(station):
    r = _run(station, "code-only", GENESIS_HOME=str(station["tmp"] / "gh"))
    assert r.returncode == 0, r.stderr
    assert "--setenv=GENESIS_HOME" in _launch(station)


# --- refusals: nothing is launched ------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["bogus"],
        ["update", "--bogus"],
        ["update", "--post-merge", "extra"],
        ["update", "--take-template"],
        ["update", "--take-template", "--post-merge"],
        ["update", "--take-template", "$(touch pwned)"],
        ["update", "--take-template", "a;b"],
        ["update", "--take-template", "x y"],
        ["update", "--take-template", "/etc/../root/x"],
        ["update", "--take-template", "%h.service"],
        ["code-only", "pull"],
        ["code-only", "status"],
        ["code-only", "deploy", "restart"],
        ["code-only", "--wait", "soon"],
        ["code-only", "--wait"],
        ["code-only", "--allow-killing", "a;b"],
        ["code-only", "--allow-killing", "$HOME"],
        ["code-only", "--allow-killing"],
    ],
)
def test_anything_outside_the_closed_list_is_refused(station, args):
    r = _run(station, *args)
    assert r.returncode == 2, (args, r.stdout, r.stderr)
    _no_launch(station)
    assert not (station["tmp"] / "repo" / "pwned").exists()


def test_a_supervised_update_session_cannot_take_a_template(station):
    for args in (["--take-templates"], ["--take-template", "genesis-server.service"]):
        r = _run(station, "update", *args, GENESIS_UPDATE_TIER="1")
        assert r.returncode == 1 and "supervised update" in r.stderr, r.stderr
    _no_launch(station)
    r = _run(station, "update", "--post-merge", GENESIS_UPDATE_TIER="1")
    assert r.returncode == 0, r.stderr


def test_a_supervised_update_session_cannot_launch_the_ci_lever(station):
    """The unit does not receive GENESIS_UPDATE_TIER, so update.sh's own refusal
    would not see a supervised caller: the launcher refuses first."""
    r = _run(station, "update", GENESIS_UPDATE_TIER="1", GENESIS_DEPLOY_UNGREEN="1")
    assert r.returncode == 1 and "GENESIS_DEPLOY_UNGREEN" in r.stderr, r.stderr
    _no_launch(station)
    r = _run(station, "update", GENESIS_UPDATE_TIER="1")
    assert r.returncode == 0, r.stderr


def test_a_linked_worktree_is_refused(station):
    repo = station["repo"]
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-qm", "x")
    linked = station["tmp"] / "linked"
    _git(repo, "worktree", "add", "-q", str(linked))
    r = _run(station, "update", script=linked / "scripts" / "deploy_detached.sh")
    assert r.returncode == 1 and "linked worktree" in r.stderr, r.stderr
    # A caller's GIT_DIR naming the primary repository must not make the
    # linked worktree pass for it.
    r = _run(station, "update", script=linked / "scripts" / "deploy_detached.sh", GIT_DIR=str(repo / ".git"))
    assert r.returncode == 1 and "linked worktree" in r.stderr, r.stderr
    _no_launch(station)


def test_no_linger_is_refused(station):
    r = _run(station, "update", SHIM_LINGER="no")
    assert r.returncode == 1 and "linger" in r.stderr.lower(), r.stderr
    _no_launch(station)


def test_the_sudo_probe_runs_with_the_environment_the_deploy_gets(station):
    r = _run(station, "update", SSH_AUTH_SOCK="/run/agent.sock")
    assert r.returncode == 0, r.stderr
    probe = next(c for c in _calls(station) if c[0] == "systemd-run" and "sudo" in c)
    launch = [a for a in _launch(station) if a.startswith("--setenv=")]
    assert [a for a in probe if a.startswith("--setenv=")] == launch


def test_update_needs_noninteractive_sudo_but_code_only_does_not(station):
    r = _run(station, "update", SHIM_SUDO_RC="1")
    assert r.returncode == 1 and "sudo" in r.stderr, r.stderr
    _no_launch(station)
    r = _run(station, "code-only", SHIM_SUDO_RC="1")
    assert r.returncode == 0, r.stderr
    assert not [
        c
        for c in _calls(station)
        if "sudo" in c and c[0] == "systemd-run" and "code-only" in " ".join(c)
    ]


def test_a_log_path_systemd_or_the_shell_would_rewrite_is_refused(station):
    odd = station["tmp"] / "home with$x"
    odd.mkdir()
    r = _run(station, "update", HOME=str(odd))
    assert r.returncode == 1 and "log path" in r.stderr, r.stderr
    _no_launch(station)


def test_an_active_deploy_unit_is_reported_but_does_not_refuse(station):
    r = _run(
        station,
        "update",
        SHIM_DEPLOY_UNITS="genesis-deploy-manual.service loaded active running x\n",
    )
    assert r.returncode == 0, r.stderr
    assert "genesis-deploy-manual.service" in r.stdout + r.stderr
    _launch(station)


# --- verify ----------------------------------------------------------------


@pytest.mark.parametrize("state", ["activating", "deactivating", "reloading"])
def test_a_unit_still_starting_or_ending_is_reported_running(station, state):
    """A unit in any of these states ran; exit 1 would tell the caller nothing ran."""
    r = _run(station, "update", SHIM_ACTIVE=state)
    assert r.returncode == 0, r.stderr
    assert f"is running (is-active: {state})" in r.stdout


def test_usage_shows_both_modes(station):
    r = _run(station, "bogus")
    assert r.returncode == 2
    assert "deploy_detached.sh update" in r.stderr and "deploy_detached.sh code-only" in r.stderr


def test_a_launch_that_never_started_is_a_failure(station):
    r = _run(station, "update", SHIM_ACTIVE="inactive")
    assert r.returncode == 1 and "did not start" in r.stderr, r.stderr


@pytest.mark.parametrize("status", ["1", "2", "5", "TERM"])
def test_a_fast_nonzero_finish_exits_3_and_prints_the_deploys_own_status(station, status):
    """The deploy's 1 and 2 would read as "refused" and "usage", so a deploy that
    ran and failed is always 3, with its own status printed beside it."""
    tail = f"result=exit-code code=exited status={status}"
    r = _run(station, "update", SHIM_ACTIVE="inactive", SHIM_TRAILER=f"[deploy-detached] unit=@UNIT@ {tail}")
    assert r.returncode == 3, r.stderr
    assert tail in r.stdout and f"deploy-status={status}" in r.stdout


def test_a_unit_ending_during_the_check_is_not_reported_as_not_started(station):
    tail = "result=success code=exited status=0"
    r = _run(station, "update", SHIM_ACTIVE="deactivating", SHIM_TRAILER_LATE=f"[deploy-detached] unit=@UNIT@ {tail}")
    assert r.returncode == 0, r.stderr
    assert "did not start" not in r.stderr and tail in r.stdout


def test_a_fast_clean_finish_exits_zero(station):
    tail = "result=success code=exited status=0"
    r = _run(station, "code-only", SHIM_ACTIVE="inactive", SHIM_TRAILER=f"[deploy-detached] unit=@UNIT@ {tail}")
    assert r.returncode == 0, r.stderr
    assert tail in r.stdout


def test_a_trailer_shaped_line_from_the_deploy_is_not_read_as_the_end(station):
    """Only this launch's unit-tagged line counts; deploy output that starts
    with the tag (or a trailer from another launch) is just output."""
    r = _run(station, "update", SHIM_OUTPUT="[deploy-detached] unit=genesis-deploy-update-1 result=success code=exited status=0")
    assert r.returncode == 0, r.stderr
    assert "is running" in r.stdout and "finished already" not in r.stdout


def test_a_missing_or_non_executable_script_is_refused_before_launch(station):
    (station["repo"] / "scripts" / "update.sh").chmod(0o644)
    r = _run(station, "update")
    assert r.returncode == 1 and "not executable" in r.stderr, r.stderr
    _no_launch(station)


def test_systemd_run_failing_is_a_failure(station):
    r = _run(station, "update", SHIM_LAUNCH_RC="1")
    assert r.returncode == 1, r.stderr


# --- the server-launched caller ---------------------------------------------


def _as_server_session(station: dict, *args: str) -> subprocess.CompletedProcess:
    """Run the launcher below a process named `claude` whose parent is this test
    process, and tell the systemctl shim that this test process is genesis-server.
    That is the real tree a session the server launched sits in, read from the
    real /proc by server_sessions.py."""
    claude = station["tmp"] / "claude"
    claude.write_text('#!/bin/bash\nexec -a claude bash "$@"\n')
    claude.chmod(0o755)
    env = {**station["env"], "SHIM_MAINPID": str(os.getpid())}
    return subprocess.run(
        [str(claude), str(station["repo"] / "scripts" / "deploy_detached.sh"), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_a_server_launched_session_cannot_launch_an_update(station):
    r = _as_server_session(station, "update")
    assert r.returncode == 1 and "genesis-server launched" in r.stderr, (r.stdout, r.stderr)
    _no_launch(station)


def test_a_server_launched_session_cannot_pass_allow_killing(station):
    r = _as_server_session(station, "code-only", "--allow-killing", "all")
    assert r.returncode == 1 and "genesis-server launched" in r.stderr, (r.stdout, r.stderr)
    _no_launch(station)


def test_a_server_launched_session_may_launch_a_plain_code_only_deploy(station):
    r = _as_server_session(station, "code-only")
    assert r.returncode == 0, (r.stdout, r.stderr)
    _launch(station)


def test_an_unreadable_mainpid_warns_and_continues(station):
    r = _run(station, "update", SHIM_SHOW_RC="1")
    assert r.returncode == 0, r.stderr
    assert "WARNING" in r.stderr and "MainPID" in r.stderr
    _launch(station)


def test_an_unlistable_proc_warns_and_continues(station):
    r = _run(station, "update", SHIM_MAINPID="4242", GENESIS_DEPLOY_PROC_ROOT=str(station["tmp"] / "no-proc"))
    assert r.returncode == 0, r.stderr
    assert "WARNING" in r.stderr and "could not list processes" in r.stderr
    _launch(station)


def test_a_checkout_path_systemd_would_rewrite_is_refused(station):
    odd = station["tmp"] / "re$po"
    shutil.copytree(station["repo"], odd, symlinks=True)
    r = _run(station, "update", script=odd / "scripts" / "deploy_detached.sh")
    assert r.returncode == 1 and "checkout path" in r.stderr, r.stderr
    _no_launch(station)


def test_allow_killing_items_match_what_deploy_code_only_accepts():
    """The launcher copies the item shape from lib/server_session_refusal.sh; a
    drift would refuse what deploy_code_only.sh accepts, or the reverse."""
    import re

    launcher = re.search(r"item='([^']+)'", _LAUNCHER.read_text()).group(1)
    refusal = (_REPO / "scripts" / "lib" / "server_session_refusal.sh").read_text()
    assert re.search(r"_ak_item='([^']+)'", refusal).group(1) == launcher


def test_an_ordinary_caller_is_not_mistaken_for_a_server_session(station):
    r = _run(station, "update", SHIM_MAINPID=str(os.getpid()))
    assert r.returncode == 0, r.stderr
    _launch(station)
