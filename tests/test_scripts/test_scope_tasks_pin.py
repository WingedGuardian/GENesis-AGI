"""scripts/lib/scope_tasks_pin.sh: pin a running scope's percent TasksMax before a reload.

systemd v244 through v259 stores a percent TasksMax in a transient unit's file as
a tenth of itself (``15%`` is written ``1.5%``; systemd issue 41009, fixed in
v260), so a daemon-reload cut a live session from 599 tasks to 60 (MEASURED
2026-12-29). Scopes Genesis launched with ``TasksMax=15%`` before the fix still
carry it; this helper writes an absolute drop-in for each before bootstrap.sh,
update.sh and the update rollback reload. A Genesis scope a reload already cut is
restored to the user manager's DefaultTasksMax, the limit a new session gets.

`systemctl` is shimmed on PATH, so these run on any install. The helper runs bare
under ``set -Eeuo pipefail`` with an ERR trap that exits 97, as update.sh runs, so
a slip inside it fails these tests; the call sites contain it (tested below).
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
LIB = ROOT / "scripts" / "lib" / "scope_tasks_pin.sh"
ROLLBACK = ROOT / "scripts" / "lib" / "update_rollback.sh"

_SHIM = """#!/usr/bin/env bash
echo "$*" >> "$SHIM_LOG"
echo "XDG=${XDG_RUNTIME_DIR-unset}" >> "$SHIM_LOG.env"
case "$*" in
    *"show -p DefaultTasksMax --value"*) printf '%s\\n' "${SHIM_DEFAULT-600}" ;;
    *"show -p ActiveState --value "*) printf '%s\\n' "${SHIM_STATE-active}" ;;
    *"show -p TasksMax --value "*) printf '%s\\n' "${SHIM_SHOW-599}" ;;
    *"set-property"*) exit "${SHIM_SET_RC:-0}" ;;
esac
"""
_LOGGER = """#!/usr/bin/env bash
echo "$*" >> "$SHIM_LOG.journal"
exit "${SHIM_LOGGER_RC:-0}"
"""
_STRICT = "set -Eeuo pipefail; trap 'exit 97' ERR; "


@pytest.fixture()
def shim(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "systemctl").write_text(_SHIM)
    (bindir / "systemctl").chmod(0o755)
    (bindir / "logger").write_text(_LOGGER)
    (bindir / "logger").chmod(0o755)
    transient = tmp_path / "transient"
    transient.mkdir()
    log = tmp_path / "systemctl.log"

    def env(**extra):
        return {
            "PATH": f"{bindir}:/usr/bin:/bin",
            "HOME": str(tmp_path),
            "SHIM_LOG": str(log),
            "GENESIS_SCOPE_PIN_TRANSIENT_DIR": str(transient),
            "XDG_RUNTIME_DIR": str(tmp_path / "run"),
            **extra,
        }

    class Shim:
        dir = transient

        @staticmethod
        def bash(script, **extra):
            return subprocess.run(
                ["bash", "-c", _STRICT + script + "; echo rc=$?"],
                env=env(**extra),
                capture_output=True,
                text=True,
                timeout=30,
            )

        @staticmethod
        def calls():
            return log.read_text().splitlines() if log.exists() else []

        @staticmethod
        def pins():
            return [c for c in Shim.calls() if "set-property" in c]

        @staticmethod
        def journal():
            p = Path(f"{log}.journal")
            return p.read_text().splitlines() if p.exists() else []

        @staticmethod
        def env_lines():
            p = Path(f"{log}.env")
            return p.read_text().splitlines() if p.exists() else []

    return Shim


def _pin(shim, **extra):
    r = shim.bash(f'. "{LIB}"; scope_tasks_pin', **extra)
    assert r.returncode == 0 and r.stdout.strip().endswith("rc=0"), (
        r.returncode,
        r.stdout,
        r.stderr,
    )
    return r


def _scope(
    transient: Path, name: str, tasks: str, dropin: str | None = None, desc: str = "x"
) -> None:
    (transient / name).write_text(
        f"[Unit]\nDescription={desc}\n\n[Scope]\nTasksMax={tasks}\nSlice=s.slice\n"
    )
    if dropin is not None:
        (transient / f"{name}.d").mkdir()
        (transient / f"{name}.d" / "50-TasksMax.conf").write_text(f"[Scope]\nTasksMax={dropin}\n")


def test_a_percent_scope_is_pinned_to_its_current_number(shim):
    _scope(shim.dir, "run-u5.scope", "1.5%")
    r = _pin(shim)
    assert shim.pins() == ["--user set-property --runtime run-u5.scope TasksMax=599"]
    assert "Pinned the task limit of 1 running scope(s)" in r.stdout


def test_each_pin_leaves_a_journal_line(shim):
    """update.sh keeps only bootstrap's last 10 lines (`| tail -10`), so the stdout
    line is lost on the update that delivers the fix; the journal keeps a record."""
    _scope(shim.dir, "genesis-slot-5-g.scope", "1.5%")
    _scope(shim.dir, "run-u6.scope", "1.5%", dropin="60")  # already pinned: no line
    _pin(shim, SHIM_SHOW="60")
    assert shim.journal() == [
        "-t genesis-scope-pin pinned genesis-slot-5-g.scope TasksMax 60 -> 600"
    ]


def test_a_failing_journal_never_fails_the_caller(shim):
    _scope(shim.dir, "genesis-slot-5-h.scope", "1.5%")
    r = _pin(shim, SHIM_SHOW="60", SHIM_LOGGER_RC="1")
    assert shim.pins() and r.stdout.strip().endswith("rc=0")


@pytest.mark.parametrize(
    ("name", "desc"),
    [
        ("genesis-slot-14-a.scope", "x"),  # slots and peer scopes: by unit name
        ("run-u7.scope", "Genesis CC session"),  # background sessions: by description
    ],
)
def test_a_genesis_scope_already_cut_is_restored_to_the_default(shim, name, desc):
    _scope(shim.dir, name, "1.5%", desc=desc)
    _pin(shim, SHIM_SHOW="60")
    assert shim.pins() == [f"--user set-property --runtime {name} TasksMax=600"]


def test_another_scope_already_cut_keeps_its_number(shim):
    _scope(shim.dir, "run-u8.scope", "1.5%")
    _pin(shim, SHIM_SHOW="60")
    assert shim.pins() == ["--user set-property --runtime run-u8.scope TasksMax=60"]


@pytest.mark.parametrize(
    ("default", "show", "expected"),
    [
        ("infinity", "60", "infinity"),  # the default is no limit: so is the restore
        ("", "60", "60"),  # unreadable default: keep what it has
        ("garbage", "60", "60"),
        ("400", "599", "599"),  # the larger of the two, never a cut
    ],
)
def test_the_restore_target_is_the_larger_of_default_and_current(shim, default, show, expected):
    _scope(shim.dir, "genesis-slot-3-b.scope", "1.5%")
    _pin(shim, SHIM_DEFAULT=default, SHIM_SHOW=show)
    assert shim.pins() == [
        f"--user set-property --runtime genesis-slot-3-b.scope TasksMax={expected}"
    ]


@pytest.mark.parametrize(
    ("name", "tasks", "dropin", "show"),
    [
        ("run-u1.scope", "infinity", None, "599"),  # nothing to protect
        ("run-u1.scope", "600", None, "599"),  # already absolute
        ("run-u1.scope", "1.5%", "599", "599"),  # pinned before at its number
        ("genesis-slot-2-c.scope", "1.5%", "600", "600"),  # pinned before at the default
    ],
)
def test_a_scope_that_is_safe_is_left_alone(shim, name, tasks, dropin, show):
    _scope(shim.dir, name, tasks, dropin)
    r = _pin(shim, SHIM_SHOW=show)
    assert shim.pins() == []
    assert r.stdout.strip() == "rc=0"


def test_a_genesis_scope_pinned_while_cut_is_restored(shim):
    # The stopgap pinner (or an older copy of this helper) froze it at 60.
    _scope(shim.dir, "genesis-slot-14-d.scope", "1.5%", dropin="60")
    _pin(shim, SHIM_SHOW="60")
    assert shim.pins() == ["--user set-property --runtime genesis-slot-14-d.scope TasksMax=600"]


@pytest.mark.parametrize("state", ["inactive", "failed", ""])
def test_a_scope_that_is_not_running_is_skipped(shim, state):
    # systemctl reports the default limit (600) for a unit that no longer exists.
    _scope(shim.dir, "genesis-slot-9-e.scope", "1.5%")
    _pin(shim, SHIM_STATE=state, SHIM_SHOW="600")
    assert shim.pins() == []


@pytest.mark.parametrize("show", ["infinity", "", "garbage"])
def test_an_unreadable_current_limit_is_not_guessed(shim, show):
    _scope(shim.dir, "run-u2.scope", "1.5%")
    r = _pin(shim, SHIM_SHOW=show)
    assert shim.pins() == [] and r.stdout.strip() == "rc=0"


def test_a_failed_pin_never_fails_the_caller(shim):
    _scope(shim.dir, "run-u3.scope", "15%")
    r = _pin(shim, SHIM_SET_RC="1")
    assert r.stdout.strip() == "rc=0"
    assert shim.pins() and shim.journal() == []  # no record of a pin systemd refused


def test_no_transient_directory_is_a_no_op(shim, tmp_path):
    r = _pin(shim, GENESIS_SCOPE_PIN_TRANSIENT_DIR=str(tmp_path / "absent"))
    assert r.stdout.strip() == "rc=0"
    assert shim.calls() == []


def test_the_user_manager_is_reached_without_a_runtime_dir(shim):
    # bootstrap.sh pins long before it exports XDG_RUNTIME_DIR; without it
    # `systemctl --user` cannot reach the user manager (MEASURED).
    _scope(shim.dir, "run-u4.scope", "1.5%")
    r = shim.bash(
        f'unset XDG_RUNTIME_DIR; . "{LIB}"; scope_tasks_pin; echo "after=${{XDG_RUNTIME_DIR-unset}}"'
    )
    assert r.returncode == 0, r.stderr
    assert shim.env_lines() and set(shim.env_lines()) == {f"XDG=/run/user/{os.getuid()}"}
    assert "after=unset" in r.stdout  # seeded for its own calls, not leaked to the caller


# ── Call sites ───────────────────────────────────────────────────────────────

_CONTAINED = "( scope_tasks_pin ) || true"


def _code(path: Path) -> list[str]:
    return path.read_text().splitlines()


def _is_code(line: str) -> bool:
    return bool(line.strip()) and not line.lstrip().startswith("#")


@pytest.mark.parametrize("script", ["scripts/bootstrap.sh", "scripts/update.sh"])
def test_every_call_is_contained(script):
    """Called bare, an unset-variable slip inside the helper ends update.sh even
    under `|| true` (MEASURED, bash 5.2 with set -Eeuo pipefail); a subshell
    contains it."""
    calls = [
        ln.strip()
        for ln in _code(ROOT / script)
        if re.search(r"\bscope_tasks_pin\b", ln) and _is_code(ln)
    ]
    calls = [c for c in calls if not c.startswith((". ", "source "))]
    assert calls and all(c == _CONTAINED for c in calls), calls


def test_each_reload_in_update_sh_is_preceded_by_a_pin():
    lines = _code(ROOT / "scripts" / "update.sh")
    reloads = [i for i, ln in enumerate(lines) if "--user daemon-reload" in ln and _is_code(ln)]
    assert reloads, "update.sh no longer reloads: drop this check"
    for i in reloads:
        assert lines[i - 1].strip() == _CONTAINED, (i + 1, lines[i - 1])


def _user_reloading_functions() -> dict[str, str]:
    """Every function defined in a scripts/lib shell file that runs a user-manager
    reload. Over-approximate on purpose: any function of such a file counts."""
    names: dict[str, str] = {}
    for f in sorted((ROOT / "scripts" / "lib").glob("*.sh")):
        lines = _code(f)
        if not any("systemctl --user daemon-reload" in ln and _is_code(ln) for ln in lines):
            continue
        for ln in lines:
            m = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*\(\)\s*\{", ln)
            if m:
                names[m.group(1)] = f.name
    return names


def test_bootstrap_pins_before_anything_it_runs_can_reload():
    """update.sh runs the NEW bootstrap.sh after taking the new code, so on the
    update that delivers the fix this pin is the one that protects running
    sessions: it must come before bootstrap's first reload, its own or a library's."""
    lines = _code(ROOT / "scripts" / "bootstrap.sh")
    pin_at = next(i for i, ln in enumerate(lines) if ln.strip() == _CONTAINED)
    funcs = _user_reloading_functions()
    assert "memory_resilience_apply" in funcs, "the scan no longer finds the known reloader"
    pattern = re.compile(r"\b(" + "|".join(map(re.escape, funcs)) + r")\b")
    early = [
        (i + 1, ln.strip())
        for i, ln in enumerate(lines[:pin_at])
        if _is_code(ln) and ("daemon-reload" in ln or pattern.search(ln))
    ]
    assert early == [], early
    later = [i for i, ln in enumerate(lines) if _is_code(ln) and pattern.search(ln)]
    assert later and min(later) > pin_at


# ── The update rollback ──────────────────────────────────────────────────────


def _rollback_block() -> str:
    text = ROLLBACK.read_text()
    m = re.search(r"# BEGIN rollback-scope-pin.*?\n(.*?)\n\s*# END rollback-scope-pin", text, re.S)
    assert m, "rollback-scope-pin markers missing from update_rollback.sh"
    return m.group(1)


def test_the_rollback_pins_right_before_its_reload():
    lines = _code(ROLLBACK)
    end = next(i for i, ln in enumerate(lines) if "# END rollback-scope-pin" in ln)
    reloads = [i for i, ln in enumerate(lines) if "--user daemon-reload" in ln and _is_code(ln)]
    assert reloads == [end + 1], (end + 1, [r + 1 for r in reloads])


def _run_block(shim, script_dir: Path):
    return shim.bash(f'SCRIPT_DIR="{script_dir}"\n{_rollback_block()}\necho done')


def test_the_rollback_loads_the_helper_from_its_own_lib(shim):
    """A failed update runs the merged rollback under the update.sh that launched
    it, which on the delivering update never loaded the helper."""
    _scope(shim.dir, "genesis-slot-1-f.scope", "1.5%")
    r = _run_block(shim, ROOT / "scripts")
    assert r.returncode == 0 and "done" in r.stdout, r.stderr
    assert shim.pins() == ["--user set-property --runtime genesis-slot-1-f.scope TasksMax=600"]


@pytest.mark.parametrize(
    "content", [None, "scope_tasks_pin() { echo broken\n", "exit 3\n", "false\n"]
)
def test_a_missing_or_broken_helper_never_stops_the_rollback(shim, tmp_path, content):
    lib = tmp_path / "staged" / "lib"
    lib.mkdir(parents=True)
    if content is not None:
        (lib / "scope_tasks_pin.sh").write_text(content)
    r = _run_block(shim, tmp_path / "staged")
    assert r.returncode == 0 and r.stdout.strip().endswith("rc=0") and "done" in r.stdout, (
        r.stdout,
        r.stderr,
    )
