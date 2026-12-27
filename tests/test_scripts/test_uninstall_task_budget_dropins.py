"""uninstall.sh removes the task-budget drop-ins only when Genesis wrote them.

The two files under /etc/systemd/system apply to every user, and
``pid_budget_apply`` keeps one an operator edited. Uninstall must do the same:
remove a stamped file or a body Genesis shipped unstamped, and keep and name
anything else. The shipped block is extracted from ``scripts/uninstall.sh`` and
run against a scratch root.
"""

from __future__ import annotations

import re
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
UNINSTALL = REPO / "scripts" / "uninstall.sh"
MANAGED_UNITS = REPO / "scripts" / "lib" / "managed_units.py"
MEMRES = REPO / "scripts" / "lib" / "memory_resilience.sh"

USER_REL = "systemd/system/user-.slice.d/90-genesis-tasksmax.conf"
SESSION_REL = "systemd/system/session-.scope.d/90-genesis-tasksmax.conf"


def _block() -> str:
    text = UNINSTALL.read_text()
    start = text.index("# BEGIN task-budget-dropins")
    end = text.index("# END task-budget-dropins")
    return text[start:end]


def _stamp(body: str) -> str:
    out = subprocess.run(
        ["python3", "-I", "-S", str(MANAGED_UNITS), "stamp"],
        input=body + "\n",
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout


@pytest.fixture()
def run(tmp_path):
    """Run the shipped block from a script whose directory holds lib/managed_units.py.

    ``sudo`` always fails (the fallbacks without it are what a test can check),
    and ``systemctl`` records its calls.
    """
    scripts = tmp_path / "scripts"
    (scripts / "lib").mkdir(parents=True)
    shutil.copy(MANAGED_UNITS, scripts / "lib" / "managed_units.py")
    fakebin = tmp_path / "bin"
    fakebin.mkdir()
    (fakebin / "sudo").write_text("#!/bin/sh\nexit 1\n")
    calls = shlex.quote(str(tmp_path / "systemctl.calls"))
    (fakebin / "systemctl").write_text(f'#!/bin/sh\necho "$@" >> {calls}\n')
    for tool in ("sudo", "systemctl"):
        (fakebin / tool).chmod(0o755)
    etc = tmp_path / "etc"
    script = scripts / "block.sh"
    script.write_text(
        "#!/usr/bin/env bash\nset -euo pipefail\n"
        'ok() { echo "OK: $*"; }\nwarn() { echo "WARN: $*"; }\nREMOVED=()\n'
        + _block()
        + '\necho "REMOVED=${REMOVED[*]:-}"\n'
    )

    def _run() -> tuple[str, list[str]]:
        proc = subprocess.run(
            ["bash", str(script)],
            capture_output=True,
            text=True,
            env={
                "PATH": f"{fakebin}:/usr/bin:/bin",
                "MEMRES_ETC_ROOT": str(etc),
                "HOME": str(tmp_path),
            },
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        calls = tmp_path / "systemctl.calls"
        return proc.stdout, calls.read_text().splitlines() if calls.exists() else []

    return etc, _run


def _put(etc: Path, rel: str, content: str) -> Path:
    path = etc / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def test_a_stamped_drop_in_is_removed_and_the_manager_reloaded(run):
    etc, go = run
    user = _put(etc, USER_REL, _stamp("[Slice]\nTasksMax=80%"))
    session = _put(etc, SESSION_REL, _stamp("[Scope]\nTasksMax=12%"))
    out, calls = go()
    assert not user.exists() and not session.exists()
    assert "WARN" not in out
    assert calls == ["daemon-reload"]


@pytest.mark.parametrize(
    ("rel", "body"),
    [
        (USER_REL, "[Slice]\nTasksMax=80%\n"),
        (USER_REL, "[Slice]\nTasksMax=60%\n"),
        (SESSION_REL, "[Scope]\nTasksMax=12%\n"),
    ],
)
def test_an_unstamped_body_genesis_shipped_is_removed(run, rel, body):
    etc, go = run
    path = _put(etc, rel, body)
    go()
    assert not path.exists()


def test_a_hand_edited_drop_in_is_kept_and_named(run):
    etc, go = run
    edited = _put(etc, USER_REL, "[Slice]\nTasksMax=95%\n")
    stamped = _put(etc, SESSION_REL, _stamp("[Scope]\nTasksMax=12%"))
    out, calls = go()
    assert edited.read_text() == "[Slice]\nTasksMax=95%\n"
    assert not stamped.exists()
    assert (
        f"WARN: Kept, not written by Genesis (edited by hand, a symlink, or unreadable): {edited}."
        in out
    )
    assert str(edited) not in out.split("REMOVED=")[1]
    assert calls == ["daemon-reload"]  # for the one that was removed


def test_a_stamped_file_edited_afterwards_is_kept(run):
    etc, go = run
    path = _put(etc, USER_REL, _stamp("[Slice]\nTasksMax=80%").replace("80%", "95%"))
    out, calls = go()
    assert path.exists()
    assert "Kept, not written by Genesis" in out
    assert calls == []  # nothing was removed, so nothing is reloaded


def test_a_symlink_is_kept(run, tmp_path):
    etc, go = run
    target = tmp_path / "elsewhere.conf"
    target.write_text(_stamp("[Slice]\nTasksMax=80%"))
    link = etc / USER_REL
    link.parent.mkdir(parents=True)
    link.symlink_to(target)
    out, _ = go()
    assert link.is_symlink() and target.exists()
    assert "Kept, not written by Genesis" in out


def test_nothing_installed_does_nothing(run):
    _, go = run
    out, calls = go()
    assert "WARN" not in out and "OK" not in out and calls == []


def test_the_unstamped_bodies_match_the_ones_pid_budget_apply_writes():
    """uninstall.sh spells the bodies out (it cannot source the library that
    holds them). Every body the library can have written unstamped must be in
    uninstall's list, and uninstall must list nothing else."""
    lib = MEMRES.read_text()
    shipped = set()
    for name in (
        "_MEMRES_TASKSMAX_CONF",
        "_MEMRES_TASKSMAX_CONF_V1",
        "_MEMRES_SESSION_TASKSMAX_CONF",
    ):
        match = re.search(rf"^{name}=(\$'[^']*')$", lib, re.M)
        assert match, name
        shipped.add(match.group(1))
    case_line = next(
        line
        for line in _block().splitlines()
        if "TasksMax=" in line and line.rstrip().endswith(";;")
    )
    listed = set(re.findall(r"\$'[^']*'", case_line))
    assert listed == shipped
