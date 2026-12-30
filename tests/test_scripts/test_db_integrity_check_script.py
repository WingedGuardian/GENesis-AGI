"""scripts/db_integrity_check.sh, the deferred database check, run for real on
scratch SQLite files with a stub systemctl, and the contain step it shares with
backup.sh (scripts/lib/db_contain.sh)."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform.startswith("win"), reason="bash-only")

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "db_integrity_check.sh"
CONTAIN = ROOT / "scripts" / "lib" / "db_contain.sh"


@pytest.fixture()
def world(tmp_path):
    home = tmp_path / "home"
    alerts = tmp_path / "alerts"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "systemctl.calls"
    # A stop listed in stop.fail exits 1. With stop.writes_record present, a
    # stop of the server writes a clean-stop record, as its clean exit does.
    fail = tmp_path / "stop.fail"
    writes_record = tmp_path / "stop.writes_record"
    record_at_bridge = tmp_path / "record_at_bridge_stop"
    lock_at_server = tmp_path / "lock_at_server_stop"
    states = tmp_path / "show.states"
    lock_at_end = tmp_path / "lock_when_old_server_gone"
    stub = bin_dir / "systemctl"
    stub.write_text(
        "#!/bin/sh\n"
        f'echo "$*" >> "{calls}"\n'
        f'if [ -f "{writes_record}" ] && [ "$*" = "--user stop genesis-server.service" ]; then\n'
        '    mkdir -p "$GENESIS_HOME" && echo "{}" > "$GENESIS_HOME/db_clean_stop.json"\n'
        "fi\n"
        # With show.states present, `show` follows a server whose stop was
        # canceled by a restart: one invocation id, and ActiveState read line
        # by line from show.states (the last line repeats). When it first
        # reads inactive, record whether the quarantine lock is still held.
        f'if [ -f "{states}" ]; then\n'
        '    case "$*" in\n'
        '        *"-p InvocationID"*) echo inv-old; exit 0 ;;\n'
        '        *"-p ActiveState"*)\n'
        f'            n=$(cat "{states}.n" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "{states}.n"\n'
        f'            st=$(sed -n "${{n}}p" "{states}"); [ -n "$st" ] || st=$(tail -n 1 "{states}")\n'
        f'            if [ "$st" = inactive ] && [ ! -f "{lock_at_end}" ]; then\n'
        '                if flock -n -s "$GENESIS_HOME/db_quarantine.lock" true 2>/dev/null; then echo free; else echo held; fi'
        f' > "{lock_at_end}"\n'
        '            fi\n'
        '            [ "$st" = UNREADABLE ] && exit 1\n'
        '            echo "$st"; exit 0 ;;\n'
        '    esac\n'
        "fi\n"
        # Whether the quarantine lock is held when the server is stopped.
        'if [ "$*" = "--user stop genesis-server.service" ]; then\n'
        '    if flock -n -s "$GENESIS_HOME/db_quarantine.lock" true 2>/dev/null; then echo free; else echo held; fi'
        f' > "{lock_at_server}"\n'
        "fi\n"
        # Whether the record still exists when the bridge is stopped.
        'if [ "$*" = "--user stop genesis-bridge.service" ]; then\n'
        f'    if [ -e "$GENESIS_HOME/db_clean_stop.json" ]; then echo yes; else echo no; fi > "{record_at_bridge}"\n'
        "fi\n"
        f'if [ -f "{fail}" ] && grep -qxF -- "$*" "{fail}"; then exit 1; fi\n'
        "exit 0\n"
    )
    stub.chmod(0o755)
    # Every run gets a curl stub, so no test can reach the network. It records
    # its arguments and exits with the code in curl.rc (0 when absent).
    curl_calls = tmp_path / "curl.calls"
    curl_rc = tmp_path / "curl.rc"
    curl = bin_dir / "curl"
    curl.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> "{curl_calls}"\n'
        f'[ -f "{curl_rc}" ] && exit "$(cat "{curl_rc}")"\n'
        "exit 0\n"
    )
    curl.chmod(0o755)
    env = {
        k: v for k, v in os.environ.items() if not k.startswith("TELEGRAM_")
    }
    env.update({
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "GENESIS_HOME": str(home),
        "GENESIS_ALERT_QUEUE_ROOT": str(alerts),
        # The secrets file the critical branches read: absent unless a test writes it.
        "SECRETS_PATH": str(tmp_path / "secrets.env"),
    })
    return {
        "tmp": tmp_path,
        "home": home,
        "alerts": alerts,
        "calls": calls,
        "env": env,
        "fail": fail,
        "writes_record": writes_record,
        "record_at_bridge": record_at_bridge,
        "lock_at_server": lock_at_server,
        "states": states,
        "lock_at_end": lock_at_end,
        "curl_calls": curl_calls,
        "curl_rc": curl_rc,
        "secrets": tmp_path / "secrets.env",
    }


def _db(path: Path, rows: int = 4000) -> Path:
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
        conn.executemany("INSERT INTO t(v) VALUES (?)", [("x" * 200,)] * rows)
    return path


def _corrupt(path: Path) -> None:
    """Overwrite pages in the middle of the file: a b-tree quick_check reports."""
    size = path.stat().st_size
    with open(path, "r+b") as fh:
        fh.seek(size // 2)
        fh.write(b"\xa5" * 8192)


def _run(world, db: Path, *identity: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["/bin/bash", str(SCRIPT), sys.executable, str(db), *identity],
        capture_output=True,
        text=True,
        env=world["env"],
        timeout=120,
    )


def _alerts(world) -> list[dict]:
    root = world["alerts"]
    if not root.exists():
        return []
    out = []
    for p in sorted(root.rglob("*.json")):
        with contextlib.suppress(ValueError):
            out.append(json.loads(p.read_text()))
    return out


def _stops(world) -> list[str]:
    if not world["calls"].exists():
        return []
    return [ln for ln in world["calls"].read_text().splitlines() if ln.startswith("--user stop")]


def test_a_healthy_database_passes_records_it_and_stops_nothing(world):
    db = _db(world["tmp"] / "genesis.db")
    r = _run(world, db)
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert "Background database integrity check took" in r.stdout and ": OK" in r.stdout
    assert _stops(world) == [] and _alerts(world) == []
    rec = json.loads((world["home"] / "db_integrity_last_ok.json").read_text())
    assert rec["source"] == "runtime-background"


def test_a_corrupt_database_is_quarantined_contained_and_alerted(world):
    db = _db(world["tmp"] / "genesis.db")
    _corrupt(db)
    r = _run(world, db)
    assert r.returncode == 2, (r.stdout, r.stderr)
    assert (world["home"] / "db_quarantine.json").exists()
    assert _stops(world) == [
        "--user stop genesis-server.service",
        "--user stop genesis-bridge.service",
    ]
    sent = _alerts(world)
    assert [a.get("severity") for a in sent] == ["critical"]
    assert sent[0].get("dedupe_key") == "db-integrity:background-quarantine"
    assert not (world["home"] / "db_integrity_last_ok.json").exists()


def test_an_indeterminate_check_stops_nothing_and_warns(world):
    # A directory where the database should be: SQLite cannot open it, which is
    # not evidence of corruption, so nothing is quarantined or stopped.
    db = world["tmp"] / "genesis.db"
    db.mkdir()
    r = _run(world, db)
    assert r.returncode == 1, (r.stdout, r.stderr)
    assert not (world["home"] / "db_quarantine.json").exists()
    assert _stops(world) == []
    sent = _alerts(world)
    assert [a.get("severity") for a in sent] == ["warning"]
    assert sent[0].get("dedupe_key") == "db-integrity:background-indeterminate"


def _identity(path: Path) -> str:
    st = path.stat()
    return f"{st.st_dev}:{st.st_ino}"


def test_the_file_the_server_named_passes(world):
    db = _db(world["tmp"] / "genesis.db")
    r = _run(world, db, _identity(db))
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert ": OK" in r.stdout


def test_another_file_at_that_path_is_never_reported_ok(world):
    """The path names a file the server did not open (expanded, retargeted,
    replaced): no pass is recorded, nothing is stopped, and a warning says the
    check could not complete."""
    served = _db(world["tmp"] / "served.db")
    db = _db(world["tmp"] / "genesis.db")
    r = _run(world, db, _identity(served))
    assert r.returncode == 1, (r.stdout, r.stderr)
    assert not (world["home"] / "db_integrity_last_ok.json").exists()
    assert _stops(world) == []
    sent = _alerts(world)
    assert [a.get("dedupe_key") for a in sent] == ["db-integrity:background-indeterminate"]
    assert "not the file" in sent[0].get("body", "")


def test_a_missing_file_the_server_named_is_not_new(world):
    served = _db(world["tmp"] / "served.db")
    r = _run(world, world["tmp"] / "absent.db", _identity(served))
    assert r.returncode == 1, (r.stdout, r.stderr)
    assert "NEW" not in r.stdout
    assert [a.get("severity") for a in _alerts(world)] == ["warning"]


def test_an_empty_identity_never_turns_the_binding_off(world):
    db = _db(world["tmp"] / "genesis.db")
    r = _run(world, db, "")
    assert r.returncode == 1, (r.stdout, r.stderr)
    assert not (world["home"] / "db_integrity_last_ok.json").exists()


def test_with_only_genesis_home_set_alerts_go_to_that_homes_queue(world):
    """Run without the server's queue root, a warning still lands where the
    server drains it (genesis.env.alert_queue_root), not in $HOME/.genesis."""
    del world["env"]["GENESIS_ALERT_QUEUE_ROOT"]
    db = world["tmp"] / "genesis.db"
    db.mkdir()
    r = _run(world, db)
    assert r.returncode == 1, (r.stdout, r.stderr)
    queued = list((world["home"] / "alerts" / "queue").rglob("*.json"))
    assert len(queued) == 1, queued


def test_a_stop_canceled_by_a_restart_keeps_the_lock_until_the_old_server_is_gone(world):
    """A watchdog or deploy restart cancels the stop (the client returns at
    once) while the old server is still shutting down; the lock is held until
    that invocation is gone, so its record is never written."""
    db = _db(world["tmp"] / "genesis.db")
    _corrupt(db)
    _unmarkable(world)
    world["fail"].write_text("--user stop genesis-server.service\n")
    world["states"].write_text("deactivating\ndeactivating\ninactive\n")
    r = _run(world, db)
    assert r.returncode == 2, (r.stdout, r.stderr)
    assert world["lock_at_end"].read_text().strip() == "held"
    # The old invocation ended, so the server counts as stopped.
    assert "genesis-server and genesis-bridge were stopped" in _alerts(world)[0]["body"]


def test_an_unreadable_server_state_keeps_the_lock(world):
    """A failed `systemctl show` is unknown, never "the old server is gone":
    the lock stays held until a positive reading."""
    db = _db(world["tmp"] / "genesis.db")
    _corrupt(db)
    _unmarkable(world)
    world["fail"].write_text("--user stop genesis-server.service\n")
    world["states"].write_text("UNREADABLE\nUNREADABLE\ninactive\n")
    r = _run(world, db)
    assert r.returncode == 2, (r.stdout, r.stderr)
    assert world["lock_at_end"].read_text().strip() == "held"


def test_containment_survives_an_uncreatable_lock_under_errexit(world):
    """backup.sh runs with set -euo pipefail: a lock file that cannot be
    created must not abort the containment before the stops."""
    env = {**world["env"], "GENESIS_HOME": str(world["tmp"] / "missing" / "home")}
    r = subprocess.run(
        ["bash", "-c",
         f'set -euo pipefail; source "{CONTAIN}"; genesis_db_contain_unmarked "$0" "$1"; echo contained',
         sys.executable, str(ROOT / "src")],
        env=env, capture_output=True, text=True,
    )
    assert r.returncode == 0, r.stderr
    assert "contained" in r.stdout
    assert _stops(world) == [
        "--user stop genesis-server.service",
        "--user stop genesis-bridge.service",
    ]


@pytest.mark.parametrize("extra", [[], ["a"], ["a", "b", "c", "d"]])
def test_usage_without_two_or_three_arguments(world, extra):
    r = subprocess.run(
        ["/bin/bash", str(SCRIPT), *extra],
        capture_output=True,
        text=True,
        env=world["env"],
        timeout=30,
    )
    assert r.returncode == 64


@pytest.mark.parametrize("quarantined", [True, False])
def test_the_shared_contain_step(world, quarantined):
    db = _db(world["tmp"] / "genesis.db", rows=10)
    if quarantined:
        subprocess.run(
            [
                sys.executable,
                "-m",
                "genesis.db.integrity",
                "mark",
                str(db),
                "--source",
                "test",
                "--detail",
                "test",
            ],
            check=True,
            env={**world["env"], "PYTHONPATH": str(ROOT / "src")},
        )
    r = subprocess.run(
        [
            "/bin/bash",
            "-c",
            f'source "{CONTAIN}"; genesis_db_contain "$1" "$2" "$3"',
            "-",
            sys.executable,
            str(ROOT / "src"),
            str(db),
        ],
        capture_output=True,
        text=True,
        env=world["env"],
        timeout=60,
    )
    assert r.returncode == (0 if quarantined else 1), r.stderr
    assert bool(_stops(world)) is quarantined


def test_backup_sh_contains_through_the_shared_step():
    text = (ROOT / "scripts" / "backup.sh").read_text()
    assert 'source "$_SCRIPT_DIR/lib/db_contain.sh"' in text
    head = 'if genesis_db_quarantined "$GENESIS_DIR/.venv/bin/python" "$GENESIS_DIR/src" "$DB_FILE"; then'
    block = text.split(head, 1)[1].split("fi\n", 1)[0]
    # As before: the status is set before the (up to 90 s) stops.
    assert block.index('_DB_INTEGRITY_STATUS="corrupt"') < block.index("genesis_db_stop_writers")
    # The inline copy is gone: one implementation.
    assert "systemctl --user stop" not in text


def test_a_warning_on_stderr_is_not_a_failed_check(world):
    db = _db(world["tmp"] / "genesis.db")
    # A directory where the last-pass record goes: only that write fails, and
    # the CLI warns on stderr while its verdict on stdout is still OK.
    (world["home"] / "db_integrity_last_ok.json").mkdir(parents=True)
    r = _run(world, db)
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert ": OK" in r.stdout
    assert "stderr:" in r.stderr
    assert _alerts(world) == []


# ── Corruption proven but the marker not written, direct alerts, stop results ──


def _unmarkable(world) -> None:
    """A directory where the marker's lock file goes: the CLI proves corruption
    but its quarantine write raises (CLI exit 3)."""
    (world["home"] / "db_quarantine.lock").mkdir(parents=True)


def test_corruption_the_marker_cannot_record_still_stops_and_forces_a_blocking_boot(world):
    db = _db(world["tmp"] / "genesis.db")
    _corrupt(db)
    _unmarkable(world)
    world["writes_record"].touch()
    r = _run(world, db)
    assert r.returncode == 2, (r.stdout, r.stderr)
    assert not (world["home"] / "db_quarantine.json").exists()
    assert _stops(world) == [
        "--user stop genesis-server.service",
        "--user stop genesis-bridge.service",
    ]
    # The record the stopped server wrote on its way out is gone: the next boot
    # runs the blocking check.
    assert not (world["home"] / "db_clean_stop.json").exists()
    sent = _alerts(world)
    assert [a.get("severity") for a in sent] == ["critical"]
    assert sent[0].get("dedupe_key") == "db-integrity:background-corrupt-unmarked"
    assert "genesis-server and genesis-bridge were stopped" in sent[0]["body"]
    assert "the next start runs the blocking check" in sent[0]["body"]
    # Removed right after the server stop, before a restart could boot on it.
    assert world["record_at_bridge"].read_text().strip() == "no"
    # The quarantine lock was held across the server stop: the stopping server
    # writes no record and a racing boot accepts none (genesis.db.clean_stop).
    assert world["lock_at_server"].read_text().strip() == "held"


def test_an_unmarked_corruption_whose_server_stop_failed_says_the_next_boot_may_skip(world):
    db = _db(world["tmp"] / "genesis.db")
    _corrupt(db)
    _unmarkable(world)
    world["fail"].write_text("--user stop genesis-server.service\n")
    r = _run(world, db)
    assert r.returncode == 2, (r.stdout, r.stderr)
    body = _alerts(world)[0]["body"]
    assert "could not be stopped: genesis-server.service" in body
    assert "the next start may skip its blocking check" in body
    assert "the next start runs the blocking check" not in body


def test_the_record_is_removed_where_the_server_writes_it(tmp_path):
    """GENESIS_HOME written with a leading ~ is expanded the way
    clean_stop.path() expands it, so the removal cannot miss silently."""
    home = tmp_path / "h"
    (home / "gh").mkdir(parents=True)
    record = home / "gh" / "db_clean_stop.json"
    record.write_text("{}")
    lib = CONTAIN
    r = subprocess.run(
        ["bash", "-c", f'source "{lib}"; _genesis_db_drop_clean_stop "$0" "$1"',
         sys.executable, str(ROOT / "src")],
        env={**os.environ, "HOME": str(home), "GENESIS_HOME": "~/gh"},
        capture_output=True, text=True,
    )
    assert r.returncode == 0, r.stderr
    assert not record.exists()


def _configure_telegram(world) -> None:
    world["secrets"].write_text("TELEGRAM_BOT_TOKEN=bot-x\nTELEGRAM_FORUM_CHAT_ID=chat-y\n")


@pytest.mark.parametrize("unmarked", [False, True])
def test_a_critical_alert_goes_straight_to_telegram(world, unmarked):
    db = _db(world["tmp"] / "genesis.db")
    _corrupt(db)
    if unmarked:
        _unmarkable(world)
    _configure_telegram(world)
    r = _run(world, db)
    assert r.returncode == 2, (r.stdout, r.stderr)
    sent = world["curl_calls"].read_text().splitlines()
    assert len(sent) == 1
    assert "api.telegram.org/botbot-x/sendMessage" in sent[0]
    assert '"chat_id":"chat-y"' in sent[0]
    assert "parse_mode" not in sent[0]
    assert _alerts(world) == []


def test_a_failed_direct_send_is_queued(world):
    db = _db(world["tmp"] / "genesis.db")
    _corrupt(db)
    _configure_telegram(world)
    world["curl_rc"].write_text("7")
    r = _run(world, db)
    assert r.returncode == 2, (r.stdout, r.stderr)
    assert world["curl_calls"].exists()
    sent = _alerts(world)
    assert [a.get("severity") for a in sent] == ["critical"]
    assert sent[0].get("dedupe_key") == "db-integrity:background-quarantine"


def test_a_healthy_check_reads_no_secrets_and_sends_nothing(world):
    db = _db(world["tmp"] / "genesis.db")
    _configure_telegram(world)
    r = _run(world, db)
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert not world["curl_calls"].exists()


def test_a_stop_that_fails_is_named_in_the_alert(world):
    db = _db(world["tmp"] / "genesis.db")
    _corrupt(db)
    world["fail"].write_text("--user stop genesis-bridge.service\n")
    r = _run(world, db)
    assert r.returncode == 2, (r.stdout, r.stderr)
    body = _alerts(world)[0]["body"]
    assert "could not be stopped: genesis-bridge.service" in body
    assert "were stopped" not in body
    assert "WARNING: could not stop genesis-bridge.service" in r.stderr


def test_a_crash_with_only_stderr_carries_stderr_into_the_alert(world, tmp_path):
    db = _db(world["tmp"] / "genesis.db")
    # A python that crashes for the check (traceback on stderr, nothing on
    # stdout) and is the real one for the contain step.
    fake = tmp_path / "python"
    fake.write_text(
        "#!/bin/sh\n"
        'case "$*" in *"-m genesis.db.integrity check"*)\n'
        '    echo "Traceback (most recent call last):" >&2\n'
        '    echo "RuntimeError: checker exploded" >&2\n'
        "    exit 1 ;;\n"
        "esac\n"
        f'exec "{sys.executable}" "$@"\n'
    )
    fake.chmod(0o755)
    r = subprocess.run(
        ["/bin/bash", str(SCRIPT), str(fake), str(db)],
        capture_output=True,
        text=True,
        env=world["env"],
        timeout=120,
    )
    assert r.returncode == 1, (r.stdout, r.stderr)
    sent = _alerts(world)
    assert [a.get("severity") for a in sent] == ["warning"]
    assert "RuntimeError: checker exploded" in sent[0]["body"]
