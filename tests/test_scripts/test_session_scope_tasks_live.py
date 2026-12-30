"""Real systemd: a session scope's transient unit file must carry no TasksMax.

systemd v244 through v259 writes a percent TasksMax into a transient unit's file
as a tenth of itself (``15%`` -> ``1.5%``; systemd issue 41009, fixed in v260),
and the next ``systemctl --user daemon-reload`` re-reads that file, cutting a live
session from 599 tasks to 60 (MEASURED 2026-12-29). The shimmed launcher tests
check the argv; these start each real launcher's scope and read the file systemd
actually wrote, from inside the scope.

They need a reachable user manager: CI's ubuntu runner has one (systemd 255, which
has the bug); the local test sandbox hides it, and they skip there. No reload is
run, and each scope ends with its one command.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SLOT_EXEC = ROOT / "scripts" / "slot_exec.sh"

# Prints the transient unit file of the scope this shell runs in.
_READ_OWN_UNIT = (
    'u=$(head -n1 /proc/self/cgroup); u=${u##*/}; cat "/run/user/$(id -u)/systemd/transient/$u"'
)


def _user_bus() -> dict[str, str]:
    run = f"/run/user/{os.getuid()}"
    env = dict(os.environ)
    env.setdefault("XDG_RUNTIME_DIR", run)
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={run}/bus")
    return env


@pytest.fixture()
def user_manager():
    if shutil.which("systemd-run") is None:
        pytest.skip("no systemd-run")
    probe = ["systemd-run", "--user", "--scope", "--collect", "-q", "true"]
    if subprocess.run(probe, capture_output=True, timeout=60, env=_user_bus()).returncode:
        pytest.skip("no user systemd manager to start a transient scope")
    return _user_bus()


def _unit_file(argv: list[str], env: dict[str, str]) -> str:
    r = subprocess.run(argv, capture_output=True, text=True, timeout=60, env=env)
    assert r.returncode == 0, (argv, r.stdout, r.stderr)
    assert "[Scope]" in r.stdout, r.stdout  # the instrument read a transient scope file
    return r.stdout


def _invoker_argv(*extra_props: str) -> list[str]:
    from genesis.cc import invoker

    argv = invoker._scope_argv("sh", "-c", _READ_OWN_UNIT)
    cut = argv.index("--")
    for prop in extra_props:
        argv[cut:cut] = ["-p", prop]
        cut += 2
    return argv


@pytest.mark.user_manager  # runs the real systemd-run, for a self-contained transient scope
def test_the_instrument_sees_a_percent_task_cap(user_manager):
    """Control arm: the same reader, with the percentage the bug came from, sees it
    (as `1.5%` on systemd v244-v259). A reader that saw nothing would make the two
    tests below pass vacuously."""
    text = _unit_file(_invoker_argv("TasksMax=15%"), user_manager)
    assert re.search(r"^TasksMax=[0-9.]+%$", text, re.M), text


@pytest.mark.user_manager
def test_a_background_session_scope_writes_no_task_cap(user_manager):
    text = _unit_file(_invoker_argv(), user_manager)
    assert re.search(r"^MemoryMax=", text, re.M), text  # the launcher's own properties
    assert not re.search(r"^TasksMax", text, re.M), text


@pytest.mark.user_manager
def test_a_slot_scope_writes_no_task_cap(user_manager, tmp_path):
    neutral = tmp_path / "cgroup-neutral"
    neutral.write_text("0::/user.slice/user-1000.slice/session-1.scope\n")
    env = {**user_manager, "SLOT_EXEC_CGROUP_FILE": str(neutral)}
    text = _unit_file(["bash", str(SLOT_EXEC), "9", "--", "sh", "-c", _READ_OWN_UNIT], env)
    assert "Description=Genesis genesis-slot 9" in text, text  # the slot's scope, not a fallback
    assert not re.search(r"^TasksMax", text, re.M), text
