"""The launcher of the deferred database check (genesis.db.background_check)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from genesis.db import background_check

ROOT = Path(__file__).resolve().parents[2]


def _cp(rc: int = 0, out: str = "", err: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], rc, out, err)


@pytest.fixture()
def calls(monkeypatch, tmp_path):
    monkeypatch.setenv("GENESIS_ALERT_QUEUE_ROOT", str(tmp_path / "alerts"))
    alerts: list[dict] = []
    monkeypatch.setattr(
        "genesis.guardian.alert.queue.enqueue_alert",
        lambda root, **kw: alerts.append(kw) or True,
    )
    seen: list[list[str]] = []
    answers: list[subprocess.CompletedProcess] = []

    def run(cmd, **kw):
        seen.append(cmd)
        return answers.pop(0)

    monkeypatch.setattr(background_check.subprocess, "run", run)
    return seen, answers, alerts


def _served(tmp_path: Path, name: str = "genesis.db") -> Path:
    db = tmp_path / name
    db.parent.mkdir(parents=True, exist_ok=True)
    db.write_bytes(b"")
    return db


def _identity(db: Path) -> str:
    st = db.stat()
    return f"{st.st_dev}:{st.st_ino}"


def test_the_unit_runs_the_repo_script_with_this_python(tmp_path):
    db = _served(tmp_path)
    cmd = background_check.argv(db)
    assert cmd[:7] == [
        "systemd-run",
        "--user",
        "--unit=genesis-db-integrity-check",
        "--collect",
        "--quiet",
        # The server's working directory: relative paths resolve as there.
        "--same-dir",
        f"--description=Genesis database integrity check: {db.resolve()}",
    ]
    tail = cmd[cmd.index("--") + 1 :]
    script = ROOT / "scripts" / "db_integrity_check.sh"
    # Compared as sent: a $ in this checkout's own path goes over as $$.
    assert tail == [
        background_check._escaped(a)
        for a in [
            "/bin/bash",
            str(script),
            sys.executable,
            str(db.resolve()),
            # The file the server opened: the check reports on that file only.
            _identity(db),
        ]
    ]
    assert script.is_file()


def test_genesis_home_goes_over_when_set(monkeypatch, tmp_path):
    db = _served(tmp_path)
    monkeypatch.setenv("GENESIS_HOME", "/srv/gh")
    assert "--setenv=GENESIS_HOME=/srv/gh" in background_check.argv(db)
    monkeypatch.delenv("GENESIS_HOME")
    assert not any(
        a.startswith("--setenv=GENESIS_HOME=") for a in background_check.argv(db)
    )


def test_a_relative_path_reaches_the_unit_absolute(monkeypatch, tmp_path):
    # The unit runs in the user manager's working directory, not this one.
    monkeypatch.chdir(tmp_path)
    _served(tmp_path / "data")
    cmd = background_check.argv("data/genesis.db")
    want = str(tmp_path.resolve() / "data" / "genesis.db")
    assert cmd[-2] == background_check._escaped(want)
    assert f"--description=Genesis database integrity check: {want}" in cmd


def test_the_servers_locations_reach_the_unit_absolute(monkeypatch, tmp_path):
    """A relative GENESIS_HOME or SQLITE_TMPDIR, the alert queue this server
    drains and the secrets file it loaded all reach the unit as absolute
    values, so a marker, an alert or the bot is never looked up elsewhere."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GENESIS_HOME", "state")
    monkeypatch.setenv("SQLITE_TMPDIR", "spill")
    # The queue the server drains (the suite isolates it; relative here).
    monkeypatch.setattr("genesis.env.alert_queue_root", lambda: Path("state/alerts/queue"))
    monkeypatch.setenv("SECRETS_PATH", "conf/secrets.env")
    cmd = background_check.argv(_served(tmp_path))
    base = tmp_path.resolve()
    assert f"--setenv=GENESIS_HOME={base / 'state'}" in cmd
    assert f"--setenv=SQLITE_TMPDIR={base / 'spill'}" in cmd
    assert f"--setenv=GENESIS_ALERT_QUEUE_ROOT={base / 'state' / 'alerts' / 'queue'}" in cmd
    assert f"--setenv=SECRETS_PATH={base / 'conf' / 'secrets.env'}" in cmd


def test_a_forwarded_location_names_the_directory_the_server_uses(monkeypatch, tmp_path):
    """The kernel resolves link/.. through the link's target, as the server's own
    genesis_home() does; a lexical normalisation would name another directory."""
    (tmp_path / "real" / "nested").mkdir(parents=True)
    (tmp_path / "real" / "state").mkdir()
    (tmp_path / "launch").mkdir()
    (tmp_path / "launch" / "link").symlink_to(tmp_path / "real" / "nested")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GENESIS_HOME", "launch/link/../state")
    sent = next(
        a.split("=", 2)[2]
        for a in background_check.argv(_served(tmp_path))
        if a.startswith("--setenv=GENESIS_HOME=")
    )
    assert Path(sent).is_absolute()
    assert Path(sent).resolve() == (tmp_path / "real" / "state").resolve()


def test_a_literal_dollar_reaches_the_unit_unexpanded(monkeypatch, tmp_path):
    """systemd expands ${VAR} and $$ in a service's command arguments
    (systemd-run --expand-environment, on by default), so every argument after
    the -- carries a literal $ as $$; the description is stored as written."""
    db = _served(tmp_path / "a${HOME}b$$c")
    monkeypatch.setattr(background_check, "_SCRIPT", tmp_path / "s$x" / "check.sh")
    monkeypatch.setattr(background_check.sys, "executable", "/v${X}/bin/python")
    cmd = background_check.argv(db)
    raw = str(db.resolve())
    assert cmd[cmd.index("--") + 1 :] == [
        "/bin/bash",
        str(tmp_path / "s$$x" / "check.sh"),
        "/v$${X}/bin/python",
        raw.replace("$", "$$"),
        _identity(db),
    ]
    assert f"--description=Genesis database integrity check: {raw}" in cmd


def test_a_database_the_server_cannot_stat_is_alerted_not_launched(calls, tmp_path):
    seen, answers, alerts = calls
    answers.append(_show("inactive"))
    assert background_check.start(tmp_path / "gone.db") is False
    assert not any(c and c[0] == "systemd-run" for c in seen)
    assert len(alerts) == 1


def _show(state: str, db: str = "/d.db") -> subprocess.CompletedProcess:
    return _cp(0, f"ActiveState={state}\nDescription=Genesis database integrity check: {db}\n")


def test_starts_the_unit_when_none_runs(calls, tmp_path):
    seen, answers, alerts = calls
    answers += [_show("inactive"), _cp(0)]
    assert background_check.start(_served(tmp_path)) is True
    assert seen[0][:3] == ["systemctl", "--user", "show"]
    assert seen[1][0] == "systemd-run"
    assert alerts == []


@pytest.mark.parametrize("state", ["active", "activating"])
def test_a_check_still_running_is_not_started_again(calls, state):
    seen, answers, alerts = calls
    answers.append(_show(state))
    assert background_check.start("/d.db") is True
    assert [c[:3] for c in seen] == [["systemctl", "--user", "show"]]
    assert alerts == []


def test_a_running_check_of_another_database_is_alerted_not_accepted(calls):
    seen, answers, alerts = calls
    answers.append(_show("active", db="/other/genesis.db"))
    assert background_check.start("/d.db") is False
    assert [c[:3] for c in seen] == [["systemctl", "--user", "show"]]
    assert len(alerts) == 1
    assert "another database" in alerts[0]["body"]
    assert "/other/genesis.db" in alerts[0]["body"]


def test_a_failed_launch_alerts_once_and_never_raises(calls, tmp_path):
    seen, answers, alerts = calls
    answers += [_show("inactive"), _cp(1, err="Failed to connect to bus")]
    assert background_check.start(_served(tmp_path)) is False
    assert len(alerts) == 1
    assert "Failed to connect to bus" in alerts[0]["body"]
    assert alerts[0]["dedupe_key"] == "genesis-server:db-background-check-launch"


def test_a_missing_systemctl_alerts_and_never_raises(calls, monkeypatch):
    _seen, _answers, alerts = calls

    def boom(cmd, **kw):
        raise FileNotFoundError("systemctl")

    monkeypatch.setattr(background_check.subprocess, "run", boom)
    assert background_check.start("/d.db") is False
    assert len(alerts) == 1


def test_the_user_bus_is_set_for_systemd_run(monkeypatch, calls, tmp_path):
    seen, answers, _alerts = calls
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
    env_seen: list[dict] = []

    def run(cmd, **kw):
        env_seen.append(kw["env"])
        return _show("inactive") if len(env_seen) == 1 else _cp(0)

    monkeypatch.setattr(background_check.subprocess, "run", run)
    background_check.start(_served(tmp_path))
    assert env_seen[1]["XDG_RUNTIME_DIR"].startswith("/run/user/")
    assert env_seen[1]["DBUS_SESSION_BUS_ADDRESS"].endswith("/bus")
