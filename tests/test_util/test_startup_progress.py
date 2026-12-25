"""genesis.util.startup_progress: the boot-progress record readers trust (#5988)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from genesis.util import startup_progress as sp

MODULE = Path(sp.__file__)


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("GENESIS_HOME", str(tmp_path))
    monkeypatch.setenv("INVOCATION_ID", "inv-a")
    monkeypatch.setattr(sp, "_retired", False)
    monkeypatch.setattr(sp, "_started_at", None)


def test_path_honours_genesis_home(tmp_path):
    assert sp.path() == tmp_path / "startup_progress.json"


def test_round_trip():
    assert sp.begin("db_integrity_check")
    assert sp.write("db_integrity_check", 7)
    rec = sp.read_live("inv-a")
    assert rec is not None
    assert (rec["phase"], rec["steps"], rec["pid"]) == ("db_integrity_check", 7, os.getpid())
    assert rec["started_at"] <= rec["updated_at"]


@pytest.mark.parametrize(
    "case",
    ["other_invocation", "stale", "malformed", "missing", "not_a_dict", "bad_phase", "empty_id"],
)
def test_unusable_records_read_as_none(case):
    sp.begin("db_integrity_check")
    target = sp.path()
    inv = "inv-a"
    now = None
    if case == "other_invocation":
        inv = "inv-b"
    elif case == "stale":
        now = time.monotonic() + sp.FRESH_S + 1
    elif case == "malformed":
        target.write_text("{not json")
    elif case == "missing":
        target.unlink()
    elif case == "not_a_dict":
        target.write_text("[1, 2]")
    elif case == "bad_phase":
        rec = json.loads(target.read_text())
        rec["phase"] = "elsewhere"
        target.write_text(json.dumps(rec))
    elif case == "empty_id":
        inv = ""
    assert sp.read_live(inv, now_mono=now) is None


def test_clear_retires_writes_and_removes_own_file():
    sp.begin("db_integrity_check")
    sp.clear()
    assert not sp.path().exists()
    assert sp.write("post_check", 1) is False
    assert not sp.path().exists()
    assert sp.begin("db_integrity_check")  # a new boot re-arms


def test_clear_leaves_another_process_record():
    sp.path().write_text(json.dumps({"pid": os.getpid() + 1, "invocation_id": "inv-a"}))
    sp.clear()
    assert sp.path().exists()


def _cli(tmp_path, *args):
    env = {**os.environ, "GENESIS_HOME": str(tmp_path)}
    return subprocess.run(
        [sys.executable, "-I", "-S", str(MODULE), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )


def test_cli_reads_a_live_record(tmp_path):
    sp.begin("db_integrity_check")
    sp.write("db_integrity_check", 42)
    pid = str(os.getpid())
    r = _cli(tmp_path, "read", "inv-a", pid)
    assert (r.returncode, r.stdout.strip()) == (0, "db_integrity_check 42")
    assert _cli(tmp_path, "read", "inv-b", pid).returncode == 1
    # The unit's MainPID binds the record too: a child that inherited
    # INVOCATION_ID, or a pid systemd no longer runs, is not the server.
    assert _cli(tmp_path, "read", "inv-a", str(os.getpid() + 1)).returncode == 1
    assert _cli(tmp_path, "read", "inv-a", "0").returncode == 1
    assert _cli(tmp_path, "read", "inv-a").returncode == 2


def test_read_live_binds_to_the_main_pid():
    sp.begin("db_integrity_check")
    assert sp.read_live("inv-a", pid=os.getpid()) is not None
    assert sp.read_live("inv-a", pid=os.getpid() + 1) is None
