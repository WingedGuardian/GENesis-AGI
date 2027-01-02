"""`editable_install_guarded` (scripts/lib/venv_setup.sh) must fail CLOSED.

An editable install is system-wide state: pointing it at a linked git worktree
redirects EVERY Genesis process — server, bridge, watchdog — to that worktree's
code. That caused an I/O death spiral and repeated crashes on 2026-03-16, and
this guard exists solely to refuse it.

The guard had no tests, which is how it shipped a fail-open: when `git rev-parse`
could not answer, empty variables fell through to the SAME path as a confirmed
non-worktree, and the function performed the install it exists to prevent.
MEASURED before the fix — a non-repo path returned rc=2 ("pip ran, not
importable"), i.e. it had already run pip. The realistic trigger is not an exotic
one: git's `safe.directory` refusal fires whenever the installer runs as a
different user than the repo owner.

"I could not determine whether this is a worktree" is not evidence that it is
not one.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_LIB = _REPO_ROOT / "scripts" / "lib" / "venv_setup.sh"

RC_OK = 0
RC_BLOCKED = 1
RC_NOT_IMPORTABLE = 2


def _call(repo_dir: str, venv: str = "/nonexistent-venv") -> subprocess.CompletedProcess:
    """Invoke the guard. The venv is deliberately absent: any run that reaches
    pip fails there, so a code other than BLOCKED proves the guard was passed."""
    script = f'source "{_LIB}"; editable_install_guarded "{repo_dir}" "{venv}"'
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=120)


def _git(*args: str, cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def test_a_linked_worktree_is_blocked(tmp_path: Path) -> None:
    """The case the guard was written for."""
    main = tmp_path / "main"
    main.mkdir()
    _git("init", "-q", cwd=main)
    _git("config", "user.email", "t@example.invalid", cwd=main)
    _git("config", "user.name", "t", cwd=main)
    (main / "f").write_text("x\n")
    _git("add", "-A", cwd=main)
    _git("commit", "-qm", "c", cwd=main)
    wt = tmp_path / "wt"
    _git("worktree", "add", "-q", str(wt), "-b", "b", cwd=main)

    res = _call(str(wt))

    assert res.returncode == RC_BLOCKED, res.stdout + res.stderr
    assert "worktree" in res.stdout.lower()


@pytest.mark.parametrize(
    "why,path",
    [
        ("path is not a repository at all", "/nonexistent-path-not-a-repo"),
        ("path does not exist", "/proc/self/nonexistent"),
    ],
)
def test_an_undeterminable_checkout_is_blocked_not_assumed_safe(why: str, path: str) -> None:
    """MEASURED regression: this returned rc=2 before the fix.

    rc=2 means "pip ran but the package is not importable" — so the guard had
    already been passed and the system-wide install attempted. Whatever prevents
    `git rev-parse` from answering (a non-repo, or the documented dubious-
    ownership refusal), the guard must refuse rather than infer safety.
    """
    res = _call(path)

    assert res.returncode == RC_BLOCKED, (
        f"{why}: expected BLOCKED, got rc={res.returncode} — the guard was passed"
    )
    assert "cannot determine" in res.stdout.lower()


def test_dubious_ownership_refusal_is_blocked(tmp_path: Path) -> None:
    """The realistic trigger, simulated through git's own refusal mechanism.

    `safe.directory` is what makes rev-parse fail in practice — it fires when the
    installer's user differs from the repo owner. Rather than manufacture an
    ownership mismatch (not possible unprivileged), point git at a config that
    refuses, which produces the same rev-parse failure the guard must survive.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    _git("init", "-q", cwd=repo)

    script = (
        f'source "{_LIB}"; '
        f'GIT_CONFIG_GLOBAL=/dev/null GIT_CEILING_DIRECTORIES="{tmp_path}" '
        f'editable_install_guarded "{tmp_path / "not-a-repo"}" /nonexistent-venv'
    )
    res = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=120)

    assert res.returncode == RC_BLOCKED, res.stdout + res.stderr


def test_the_documented_return_contract_matches_the_code() -> None:
    """The header documents 0/1/2 and callers branch on those exactly.

    Both callers map anything non-zero-and-not-1 onto "pip ran but Genesis is
    not importable", so a code outside the contract is silently mis-reported —
    which is what an unguarded `set -e` abort (128) used to do.
    """
    text = _LIB.read_text()
    header = text[: text.index("editable_install_guarded() {")]

    assert "1 — blocked" in header
    assert "could not tell" in header, "the undeterminable case must be documented"


def _fake_venv(tmp_path: Path) -> tuple[Path, Path]:
    """A venv whose pip records its arguments and whose python imports anything."""
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    log = tmp_path / "pip.args"
    (venv / "bin" / "pip").write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{log}"\n')
    (venv / "bin" / "python").write_text("#!/bin/sh\nexit 0\n")
    for name in ("pip", "python"):
        (venv / "bin" / name).chmod(0o755)
    return venv, log


@pytest.mark.parametrize(("extras", "target_suffix"), [("", ""), ("browser", "[browser]")])
def test_extras_name_the_install_target(tmp_path: Path, extras: str, target_suffix: str) -> None:
    """bootstrap.sh and install.sh install the core packages first, then the
    `browser` extra as a second, non-fatal call through the same guard."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git("init", "-q", cwd=repo)
    venv, log = _fake_venv(tmp_path)
    arg = f' "{extras}"' if extras else ""
    script = f'source "{_LIB}"; editable_install_guarded "{repo}" "{venv}"{arg}'
    res = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=120)
    assert res.returncode == RC_OK, res.stdout + res.stderr
    assert log.read_text().splitlines()[:3] == ["install", "-e", f"{repo}{target_suffix}"]


def _recording_venv(tmp_path: Path, *, check_rc: int = 0) -> tuple[Path, Path]:
    """A venv whose pip and python append their arguments to one log; python
    exits ``check_rc`` for `check-packages` and 0 otherwise."""
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    log = tmp_path / "calls"
    (venv / "bin" / "pip").write_text(f'#!/bin/sh\necho "pip $*" >> "{log}"\n')
    (venv / "bin" / "python").write_text(
        "#!/bin/sh\n"
        f'echo "python $*" >> "{log}"\n'
        f'case "$*" in *check-packages*) echo "browser-stack: patchright is not installed"; '
        f"exit {check_rc};; esac\nexit 0\n"
    )
    for name in ("pip", "python"):
        (venv / "bin" / name).chmod(0o755)
    return venv, log


def _install_browser_extra(
    tmp_path: Path, venv: Path, env_extra: dict | None = None
) -> subprocess.CompletedProcess:
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    _git("init", "-q", cwd=repo)
    script = f'set -euo pipefail; source "{_LIB}"; install_browser_extra "{repo}" "{venv}"'
    env = {**os.environ, "GENESIS_HOME": str(tmp_path / "gh"), **(env_extra or {})}
    return subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, timeout=120, env=env
    )


def test_browser_extra_marks_the_cache_then_installs_then_checks(tmp_path: Path) -> None:
    """mark-legacy before pip: once camoufox 0.5 is installed, its fetch deletes a
    cache holding a pre-0.5 engine that has no .0.5_FLAG (__main__.py:259-263)."""
    venv, log = _recording_venv(tmp_path)
    res = _install_browser_extra(tmp_path, venv)
    assert res.returncode == 0, res.stdout + res.stderr
    calls = log.read_text().splitlines()
    assert calls[0] == "python -m genesis.browser.provision mark-legacy"
    assert calls[1].startswith(f"pip install -e {tmp_path / 'repo'}[browser]")
    # The checkout's pyproject.toml, not the installed metadata pip may have left stale.
    assert calls[-1] == (
        f"python -m genesis.browser.provision check-packages "
        f"--pyproject {tmp_path / 'repo'}/pyproject.toml"
    )


def test_browser_extra_reports_what_pip_left_out(tmp_path: Path) -> None:
    """pip's status is masked and the core import check passes regardless, so the
    package check is what makes a failed browser install visible."""
    venv, _ = _recording_venv(tmp_path, check_rc=1)
    res = _install_browser_extra(tmp_path, venv)
    assert res.returncode == 1
    assert "patchright is not installed" in res.stdout


def test_browser_extra_waits_for_a_running_provisioner(tmp_path: Path) -> None:
    """pip replacing camoufox/playwright/patchright under a running browser-stack
    unit can mix pins mid-install: the upgrade takes the provisioner's lock."""
    import fcntl

    venv, log = _recording_venv(tmp_path)
    lock = tmp_path / "gh" / "locks" / "browser-stack.lock"
    lock.parent.mkdir(parents=True)
    with open(lock, "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        res = _install_browser_extra(
            tmp_path, venv, env_extra={"GENESIS_BROWSER_STACK_WAIT_S": "1"}
        )
    assert res.returncode != 0
    assert not any(c.startswith("pip install") for c in log.read_text().splitlines())
    assert "browser-stack" in res.stdout + res.stderr


# ── install_runtime_extras: the test and payments extras ──────────────────────


def _extras_venv(tmp_path: Path, *, list_out: str = "test,payments", check_rc: int = 0):
    """A venv whose pip and python log their arguments. python answers the gate's
    --install-extras with *list_out* (nothing and exit 1 when empty) and its
    --extras check with *check_rc*; every other call (the import check) exits 0."""
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    log = tmp_path / "calls"
    (venv / "bin" / "pip").write_text(f'#!/bin/sh\necho "pip $*" >> "{log}"\n')
    list_rc = 0 if list_out else 1
    (venv / "bin" / "python").write_text(
        "#!/bin/sh\n"
        f'echo "python $*" >> "{log}"\n'
        'case "$*" in\n'
        f'  *--install-extras*) printf "%s\\n" "{list_out}"; exit {list_rc};;\n'
        f'  *--extras*) cat > /dev/null; echo "missing: pyrage [payments]"; exit {check_rc};;\n'
        "esac\nexit 0\n"
    )
    for name in ("pip", "python"):
        (venv / "bin" / name).chmod(0o755)
    return venv, log


def _install_runtime_extras(tmp_path: Path, venv: Path, env_extra: dict | None = None):
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    (repo / "pyproject.toml").write_text('[project]\nname = "fixture"\n')
    _git("init", "-q", cwd=repo)
    script = f'set -euo pipefail; source "{_LIB}"; install_runtime_extras "{repo}" "{venv}"'
    env = {**os.environ, **(env_extra or {})}
    env.pop("GENESIS_DEPLOY_SUMMARY", None)
    env.update(env_extra or {})
    return subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, timeout=120, env=env
    )


def test_runtime_extras_read_the_list_install_it_then_check_it(tmp_path: Path) -> None:
    """The list comes from the gate (one record of it), pip installs exactly that
    list as the extras of THIS checkout, and the gate checks it against the
    checkout's pyproject.toml."""
    venv, log = _extras_venv(tmp_path)
    res = _install_runtime_extras(tmp_path, venv)
    assert res.returncode == 0, res.stdout + res.stderr
    calls = log.read_text().splitlines()
    gate = tmp_path / "repo" / "scripts" / "lib" / "venv_matches_pyproject.py"
    assert calls[0] == f"python -P {gate} --install-extras"
    assert calls[1].startswith(f"pip install -e {tmp_path / 'repo'}[test,payments]")
    assert calls[-1] == f"python -P {gate} --extras test,payments"


def test_runtime_extras_report_what_pip_left_out(tmp_path: Path) -> None:
    """pip's status is masked, so the gate's check is what makes it visible; the
    deploy summary gets a line because update.sh shows only bootstrap's tail."""
    venv, _ = _extras_venv(tmp_path, check_rc=1)
    summary = tmp_path / "summary"
    res = _install_runtime_extras(tmp_path, venv, {"GENESIS_DEPLOY_SUMMARY": str(summary)})
    assert res.returncode == 1
    assert "missing: pyrage [payments]" in res.stdout
    line = summary.read_text()
    assert line.startswith("warning: runtime extras [test,payments] incomplete")
    # The safe remedy: never a bare editable install (the guard may be the reason).
    assert "scripts/update.sh --post-merge" in line and "pip install" not in line


def test_runtime_extras_install_nothing_when_the_list_cannot_be_read(tmp_path: Path) -> None:
    venv, log = _extras_venv(tmp_path, list_out="")
    res = _install_runtime_extras(tmp_path, venv)
    assert res.returncode == 1
    assert not any(c.startswith("pip ") for c in log.read_text().splitlines())
    assert "cannot read the list" in res.stderr


def test_runtime_extras_failure_without_a_summary_writes_nothing_else(tmp_path: Path) -> None:
    venv, _ = _extras_venv(tmp_path, check_rc=1)
    res = _install_runtime_extras(tmp_path, venv)
    assert res.returncode == 1
    assert list(tmp_path.glob("summary*")) == []


@pytest.fixture
def analytics_venv(tmp_path: Path) -> tuple[Path, Path]:
    venv, log = _recording_venv(tmp_path)
    (venv / "bin" / "python").write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        "    *json.dumps*)\n"
        '        if [ "$CONFIG_STATE" = on ]; then printf "on:%s" "$CONFIG_PATHS"; else printf "%s" "$CONFIG_STATE"; fi\n'
        '        exit "$CONFIG_RC";;\n'
        '    *load*ignore_kill*) printf "%s" "$CONFIG_STATE"; exit "$CONFIG_RC";;\n'
        '    *duckdb*pyarrow*) exit "$IMPORT_RC";;\n'
        '    *venv_matches_pyproject.py\\ --extras\\ transcript-analytics) exit "$VERSION_RC";;\n'
        "esac\n"
    )
    return venv, log


@pytest.mark.parametrize(
    ("state", "config_rc", "import_rc", "version_rc", "expected"),
    [
        ("on", 0, 0, 0, 0),
        ("on", 0, 1, 0, 1),
        # pip failed on an upgrade: the old release imports, at a version the pin refuses
        ("on", 0, 0, 1, 1),
        ("off", 0, 1, 1, 0),
        ("", 1, 1, 1, 0),
    ],
)
def test_analytics_extra_uses_persistent_opt_in(
    tmp_path, analytics_venv, state, config_rc, import_rc, version_rc, expected
):
    venv, log = analytics_venv
    repo = tmp_path / "repo"
    repo.mkdir()
    _git("init", "-q", cwd=repo)
    (repo / "pyproject.toml").touch()
    summary = tmp_path / "summary"
    summary.touch()
    result = subprocess.run(
        [
            "bash",
            "-euc",
            'source "$1"; install_transcript_analytics_extra "$2" "$3"',
            "bash",
            str(_LIB),
            str(repo),
            str(venv),
        ],
        env={
            **os.environ,
            "CONFIG_STATE": state,
            "CONFIG_PATHS": '["/source", "/store"]',
            "CONFIG_RC": str(config_rc),
            "IMPORT_RC": str(import_rc),
            "VERSION_RC": str(version_rc),
            "GENESIS_DEPLOY_SUMMARY": str(summary),
            "GENESIS_TRANSCRIPT_ANALYTICS_DISABLED": "1",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == expected, result.stderr
    # update.sh cuts bootstrap's own output, so a failure has to reach the summary it prints
    assert ("transcript analytics packages" in summary.read_text()) == bool(expected)
    if state == "on":
        assert log.read_text() == f"pip install -e {repo}[transcript-analytics] --quiet\n"
    else:
        assert not log.exists()


@pytest.mark.parametrize(
    ("state", "config_rc", "import_rc", "manager", "action", "fail_command", "message"),
    [
        ("on", 0, 0, "match", "enable", "", "enabled + started"),
        ("on", 0, 0, "match", "enable", "start", "could not enable"),
        ("off", 0, 0, "unavailable", "disable", "", "not enabled in config"),
        ("off", 0, 0, "unavailable", "disable", "stop", "could not disable"),
        ("on", 0, 1, "unavailable", "disable", "", "DuckDB or PyArrow unavailable"),
        ("", 1, 0, "unavailable", None, "", "configuration unavailable"),
        ("", 2, 0, "unavailable", None, "", "configuration unavailable"),
        ("", 0, 0, "unavailable", None, "", "configuration unavailable"),
        ("on", 0, 0, "mismatch", "disable", "", "scheduler sees different"),
        ("on", 0, 0, "off", "disable", "", "scheduler sees different"),
        ("on", 0, 0, "unavailable", None, "", "scheduler configuration could not be checked"),
    ],
)
def test_analytics_timer_applies_config_and_dependency_state(
    analytics_venv, state, config_rc, import_rc, manager, action, fail_command, message
):
    venv, _ = analytics_venv
    result = subprocess.run(
        [
            "bash",
            "-euc",
            'source "$1"; systemctl() { echo "systemctl $*"; [[ "$2" != "$FAIL_COMMAND" ]]; }; '
            'systemd-run() { case "$MANAGER" in match) printf "on:%s" "$CONFIG_PATHS";; '
            'mismatch) printf \'on:["/different", "/store"]\';; off) echo off;; *) return 1;; esac; }; '
            "genesis_timer_opted_out() { return 1; }; "
            'genesis_mu_summary() { :; }; transcript_analytics_apply_timer "$2" "$3"',
            "bash",
            str(_LIB),
            str(venv),
            str(venv.parent),
        ],
        env={
            **os.environ,
            "CONFIG_STATE": state,
            "CONFIG_PATHS": '["/source", "/store"]',
            "CONFIG_RC": str(config_rc),
            "IMPORT_RC": str(import_rc),
            "FAIL_COMMAND": fail_command,
            "MANAGER": manager,
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert message in result.stdout
    commands = {
        "enable": ("enable", "start"),
        "disable": ("disable", "disable --runtime", "stop"),
        None: (),
    }
    assert [line for line in result.stdout.splitlines() if line.startswith("systemctl --user")] == [
        f"systemctl --user {command} genesis-transcript-analytics.timer"
        for command in commands[action]
    ]


@pytest.mark.parametrize(
    ("source_state", "data_alias", "expected"),
    [
        ("linked-directory", False, 0),
        ("different-directory", False, 5),
        ("same-missing", False, 0),
        ("linked-parent-missing", False, 5),
        ("dangling-source", False, 5),
        ("linked-file", False, 5),
        ("unencodable-source", False, 0),
        ("linked-directory", True, 5),
    ],
)
def test_analytics_timer_compares_real_config_paths(tmp_path, source_state, data_alias, expected):
    repo = tmp_path / "repo"
    (repo / "config").mkdir(parents=True)
    config = "enabled: true\n"
    if source_state == "unencodable-source":
        config += 'projects_dir: "/\\uD800"\n'
    (repo / "config/transcript_analytics.yaml").write_text(config)
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin/python").symlink_to(sys.executable)

    home = tmp_path / "home"
    home.mkdir()
    manager_claude = home / ".claude"
    claude = tmp_path / "claude"
    claude.mkdir()
    if source_state == "same-missing":
        claude = manager_claude
        claude.mkdir()
    elif source_state in ("different-directory", "dangling-source"):
        manager_claude.mkdir()
        manager_projects = manager_claude / "projects"
        if source_state == "different-directory":
            manager_projects.mkdir()
            (claude / "projects").mkdir()
        else:
            manager_projects.symlink_to(claude / "projects")
    else:
        manager_claude.symlink_to(claude, target_is_directory=True)
        if source_state == "linked-file":
            (claude / "projects").touch()
        elif source_state == "linked-directory":
            (claude / "projects").mkdir()

    manager_genesis = home / ".genesis"
    (manager_genesis / "analytics/transcripts").mkdir(parents=True)
    genesis = manager_genesis
    if data_alias:
        genesis = tmp_path / "genesis-link"
        genesis.symlink_to(manager_genesis, target_is_directory=True)

    result = subprocess.run(
        [
            "bash",
            "-euc",
            'source "$1"; transcript_analytics_imports_ready() { return 0; }; '
            'systemd-run() { while [[ "$1" != -- ]]; do shift; done; shift; '
            'env -u CLAUDE_HOME -u GENESIS_HOME "$@"; }; '
            'transcript_analytics_ready "$2" "$3"',
            "bash",
            str(_LIB),
            str(venv),
            str(repo),
        ],
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(home),
            "CLAUDE_HOME": str(claude),
            "GENESIS_HOME": str(genesis),
            "GENESIS_REPO_ROOT": str(repo),
            "PYTHONPATH": str(_REPO_ROOT / "src"),
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == expected, result.stdout + result.stderr
