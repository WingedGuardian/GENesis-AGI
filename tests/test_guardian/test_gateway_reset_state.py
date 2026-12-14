"""The gateway's reset-state verb and an open Guardian approval question.

A Guardian approval question now lives in the Guardian's state file across
checks (`open_gate`), and an owner's Deny holds for the outage
(`denied_incident`). reset-state rewrites that file, so it must not race a
running Guardian check, and when it does reset it clears the question with
the outage it belonged to.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

_GATEWAY = Path(__file__).resolve().parents[2] / "scripts" / "guardian-gateway.sh"


def _fake_systemctl(
    bindir: Path, unit_state: str, timer_active: bool = True, stop_fails: bool = False,
    show_rc: int = 0, timer_rc: int | None = None, start_fails: bool = False,
) -> Path:
    """A systemctl stub that answers like systemd 255 for a Type=oneshot unit:
    a running check reads "activating" (never "active"), and `is-active`
    prints the state and exits 3 for anything but "active". Every call is
    logged so a test can see the timer stopped and started again."""
    bindir.mkdir(parents=True, exist_ok=True)
    log = bindir / "systemctl.log"
    script = bindir / "systemctl"
    script.write_text(
        "#!/bin/bash\n"
        f'echo "$*" >> "{log}"\n'
        'case "$*" in\n'
        f'  *"show -p ActiveState --value genesis-guardian.service"*) echo "{unit_state}"; exit {show_rc};;\n'
        f'  *"is-active"*genesis-guardian.service*) echo "{unit_state}";'
        f' [ "{unit_state}" = active ] && exit 0 || exit 3;;\n'
        f'  *"is-active --quiet genesis-guardian.timer"*) exit {timer_rc if timer_rc is not None else (0 if timer_active else 3)};;\n'
        f'  *"stop genesis-guardian.timer"*) {"exit 1" if stop_fails else "exit 0"};;\n'
        f'  *"start genesis-guardian.timer"*) {"exit 1" if start_fails else "exit 0"};;\n'
        "esac\n"
        "exit 0\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return log


def _run(home: Path, bindir: Path) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "HOME": str(home),
        "SSH_ORIGINAL_COMMAND": "reset-state",
        "PATH": f"{bindir}:{os.environ['PATH']}",
    }
    env.pop("GUARDIAN_STATE_DIR", None)  # never the real state dir
    return subprocess.run(
        ["bash", str(_GATEWAY)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def _state_file(home: Path, **extra) -> Path:
    sdir = home / ".local" / "state" / "genesis-guardian"
    sdir.mkdir(parents=True)
    path = sdir / "state.json"
    data = {
        "current_state": "confirmed_dead",
        "first_failure_at": "2026-12-14T06:00:00+00:00",
        "open_gate": {
            "stage": "gate1",
            "incident": "2026-12-14T06:00:00+00:00",
            "nonce": "0123456789ab",
            "message_id": 77,
        },
        "denied_incident": "2026-12-14T06:00:00+00:00",
        "denied_signals": ["http"],
        **extra,
    }
    path.write_text(json.dumps(data))
    return path


def test_reset_state_refuses_while_a_guardian_check_runs(tmp_path):
    path = _state_file(tmp_path)
    before = path.read_text()
    log = _fake_systemctl(tmp_path / "bin", unit_state="activating")

    result = _run(tmp_path, tmp_path / "bin")

    assert result.returncode != 0
    assert json.loads(result.stderr.strip().splitlines()[-1])["busy"] is True
    assert path.read_text() == before  # nothing rewritten
    calls = log.read_text().splitlines()
    assert "--user stop genesis-guardian.timer" in calls
    assert calls[-1] == "--user start genesis-guardian.timer"  # timer back up


def test_reset_state_refuses_while_a_question_is_open(tmp_path):
    """The gateway judges the question itself, under the stopped timer: a
    check that opened one after the watchdog read status must not lose it."""
    path = _state_file(tmp_path, denied_incident=None)
    before = path.read_text()
    _fake_systemctl(tmp_path / "bin", unit_state="inactive")

    result = _run(tmp_path, tmp_path / "bin")

    assert result.returncode != 0
    assert json.loads(result.stderr.strip().splitlines()[-1])["held"] is True
    assert path.read_text() == before


def test_reset_state_refuses_while_the_owners_deny_holds_this_outage(tmp_path):
    path = _state_file(tmp_path, open_gate=None)
    before = path.read_text()
    _fake_systemctl(tmp_path / "bin", unit_state="inactive")

    result = _run(tmp_path, tmp_path / "bin")

    assert result.returncode != 0
    assert json.loads(result.stderr.strip().splitlines()[-1])["held"] is True
    assert path.read_text() == before


def test_reset_state_never_starts_a_timer_someone_stopped(tmp_path):
    _state_file(tmp_path, open_gate=None, denied_incident=None)
    log = _fake_systemctl(tmp_path / "bin", unit_state="inactive", timer_active=False)

    result = _run(tmp_path, tmp_path / "bin")

    assert result.returncode == 0, result.stderr
    calls = log.read_text().splitlines()
    assert "--user stop genesis-guardian.timer" not in calls
    assert "--user start genesis-guardian.timer" not in calls


def test_reset_state_clears_a_deny_left_from_an_earlier_outage(tmp_path):
    path = _state_file(tmp_path, open_gate=None,
                       denied_incident="2026-12-13T01:00:00+00:00")
    log = _fake_systemctl(tmp_path / "bin", unit_state="inactive")

    result = _run(tmp_path, tmp_path / "bin")

    assert result.returncode == 0, result.stderr
    assert log.read_text().splitlines()[-1] == "--user start genesis-guardian.timer"
    data = json.loads(path.read_text())
    assert data["current_state"] == "healthy"
    assert data["first_failure_at"] is None
    assert data["open_gate"] is None
    assert data["denied_incident"] is None
    assert data["denied_signals"] is None


def test_reset_state_on_an_older_state_file_adds_no_surprises(tmp_path):
    """A state file from a Guardian without the question fields resets as today."""
    sdir = tmp_path / ".local" / "state" / "genesis-guardian"
    sdir.mkdir(parents=True)
    path = sdir / "state.json"
    path.write_text(json.dumps({"current_state": "recovered", "first_failure_at": "x"}))
    _fake_systemctl(tmp_path / "bin", unit_state="inactive")

    result = _run(tmp_path, tmp_path / "bin")

    assert result.returncode == 0, result.stderr
    data = json.loads(path.read_text())
    assert data["current_state"] == "healthy"
    assert data.get("open_gate") is None


def test_reset_state_refuses_when_the_timer_cannot_be_stopped(tmp_path):
    """With the timer still armed a check could start mid-reset: refuse as busy."""
    path = _state_file(tmp_path, open_gate=None, denied_incident=None)
    before = path.read_text()
    log = _fake_systemctl(tmp_path / "bin", unit_state="inactive", stop_fails=True)

    result = _run(tmp_path, tmp_path / "bin")

    assert result.returncode != 0
    assert json.loads(result.stderr.strip().splitlines()[-1])["busy"] is True
    assert path.read_text() == before
    assert "--user start genesis-guardian.timer" not in log.read_text().splitlines()


def _refused_untouched(tmp_path, **stub):
    """An unreadable systemd answer refuses as a plain failure (not busy), so
    the watchdog escalates it instead of retrying forever."""
    path = _state_file(tmp_path, open_gate=None, denied_incident=None)
    before = path.read_text()
    log = _fake_systemctl(tmp_path / "bin", **stub)
    result = _run(tmp_path, tmp_path / "bin")
    assert result.returncode != 0
    refusal = json.loads(result.stderr.strip().splitlines()[-1])
    assert refusal["ok"] is False and "busy" not in refusal
    assert path.read_text() == before
    return log.read_text().splitlines()


def test_reset_state_refuses_when_the_check_state_cannot_be_read(tmp_path):
    """A failed `show` is not an idle Guardian: a check may be running."""
    _refused_untouched(tmp_path, unit_state="", show_rc=1)


def test_reset_state_refuses_when_the_check_state_reads_empty(tmp_path):
    _refused_untouched(tmp_path, unit_state="")


def test_reset_state_refuses_when_the_timer_state_cannot_be_read(tmp_path):
    """systemd 255: is-active exits 0 active, 3 inactive, 4 no such unit, and 1
    when the user bus is unreachable. Only 0/3/4 are answers."""
    calls = _refused_untouched(tmp_path, unit_state="inactive", timer_rc=1)
    assert "--user stop genesis-guardian.timer" not in calls
    assert "--user start genesis-guardian.timer" not in calls


def test_reset_state_refuses_when_the_hold_check_cannot_run(tmp_path):
    """A crash in the hold check is not "no question held": with a python3 that
    fails on its first call only, the reset must not go ahead."""
    path = _state_file(tmp_path, open_gate=None, denied_incident=None)
    before = path.read_text()
    bindir = tmp_path / "bin"
    _fake_systemctl(bindir, unit_state="inactive")
    real = subprocess.run(["bash", "-c", "command -v python3"], capture_output=True,
                          text=True, check=True).stdout.strip()
    marker = bindir / "py_first_call_done"
    shim = bindir / "python3"
    shim.write_text(
        "#!/bin/bash\n"
        f'if [ ! -e "{marker}" ]; then touch "{marker}"; exit 1; fi\n'
        f'exec "{real}" "$@"\n'
    )
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR)

    result = _run(tmp_path, bindir)

    assert result.returncode != 0
    refusal = json.loads(result.stderr.strip().splitlines()[-1])
    assert refusal["ok"] is False and "held" not in refusal
    assert path.read_text() == before


def test_a_failed_timer_restart_never_turns_a_done_reset_into_a_failure(tmp_path):
    """Under set -e the EXIT trap's restart must not set the exit status: the
    reset is written and reported ok, the restart failure only logged."""
    path = _state_file(tmp_path, open_gate=None, denied_incident=None)
    _fake_systemctl(tmp_path / "bin", unit_state="inactive", start_fails=True)

    result = _run(tmp_path, tmp_path / "bin")

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip().splitlines()[-1])["ok"] is True
    assert json.loads(path.read_text())["current_state"] == "healthy"
    assert "could not restart" in result.stderr


def test_the_writer_never_writes_over_a_hold_the_first_check_missed(tmp_path):
    """The process that rewrites the file judges the hold too: with the first
    hold check made to report not held, the write still refuses."""
    path = _state_file(tmp_path, denied_incident=None)  # a question is open
    before = path.read_text()
    bindir = tmp_path / "bin"
    _fake_systemctl(bindir, unit_state="inactive")
    real = subprocess.run(["bash", "-c", "command -v python3"], capture_output=True,
                          text=True, check=True).stdout.strip()
    marker = bindir / "py_first_call_done"
    shim = bindir / "python3"
    shim.write_text(
        "#!/bin/bash\n"
        f'if [ ! -e "{marker}" ]; then touch "{marker}"; exit 0; fi\n'
        f'exec "{real}" "$@"\n'
    )
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR)

    result = _run(tmp_path, bindir)

    assert result.returncode != 0
    assert json.loads(result.stderr.strip().splitlines()[-1])["held"] is True
    assert path.read_text() == before
