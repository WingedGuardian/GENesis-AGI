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
    stub = bin_dir / "systemctl"
    stub.write_text(f'#!/bin/sh\necho "$*" >> "{calls}"\nexit 0\n')
    stub.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "GENESIS_HOME": str(home),
        "GENESIS_ALERT_QUEUE_ROOT": str(alerts),
    }
    return {"tmp": tmp_path, "home": home, "alerts": alerts, "calls": calls, "env": env}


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


def _run(world, db: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["/bin/bash", str(SCRIPT), sys.executable, str(db)],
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


def test_usage_without_two_arguments(world):
    r = subprocess.run(
        ["/bin/bash", str(SCRIPT)], capture_output=True, text=True, env=world["env"], timeout=30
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
