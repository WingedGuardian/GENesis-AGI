"""The clean-stop record (genesis.db.clean_stop): a restart after a clean server
stop may skip the boot DB check only when every binding still holds."""

from __future__ import annotations

import json
import time

import pytest

from genesis.db import clean_stop

UNIT = "genesis-server.service"


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("GENESIS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("INVOCATION_ID", "inv-1")
    db = tmp_path / "genesis.db"
    db.write_bytes(b"x")
    state = {"boot_id": "boot-a", "init_start": "1234", "unit": UNIT}
    monkeypatch.setattr(clean_stop, "_boot_id", lambda: state["boot_id"])
    monkeypatch.setattr(clean_stop, "_init_start", lambda: state["init_start"])
    monkeypatch.setattr(clean_stop, "own_unit", lambda: state["unit"])
    return db, state


def test_a_record_is_consumed_once(world):
    db, _ = world
    assert clean_stop.record(db)
    ok, why = clean_stop.consume(db)
    assert ok, why
    assert not clean_stop.path().exists()
    assert clean_stop.consume(db) == (
        False,
        "no clean-stop record (the last stop was not a clean server exit)",
    )


@pytest.mark.parametrize("unit", ["genesis-bridge.service", "session-3.scope", ""])
def test_only_the_server_unit_writes_one(world, unit):
    db, state = world
    state["unit"] = unit
    assert not clean_stop.record(db)
    assert not clean_stop.path().exists()


def test_a_record_from_another_unit_is_refused(world):
    db, _ = world
    clean_stop.record(db)
    rec = json.loads(clean_stop.path().read_text())
    rec["unit"] = "genesis-bridge.service"
    clean_stop.path().write_text(json.dumps(rec))
    ok, why = clean_stop.consume(db)
    assert not ok and "genesis-server unit" in why


def test_no_invocation_id_is_refused(world, monkeypatch):
    db, _ = world
    monkeypatch.setenv("INVOCATION_ID", "")
    clean_stop.record(db)
    ok, why = clean_stop.consume(db)
    assert not ok and "genesis-server unit" in why


def test_a_machine_reboot_is_refused(world):
    db, state = world
    clean_stop.record(db)
    state["boot_id"] = "boot-b"
    ok, why = clean_stop.consume(db)
    assert not ok and "machine restarted" in why


def test_a_container_restart_is_refused(world):
    db, state = world
    clean_stop.record(db)
    state["init_start"] = "9999"
    ok, why = clean_stop.consume(db)
    assert not ok and "container restarted" in why


def test_an_unreadable_boot_identity_is_refused(world):
    db, state = world
    clean_stop.record(db)
    state["boot_id"] = ""
    ok, _ = clean_stop.consume(db)
    assert not ok


def test_a_replaced_database_file_is_refused(world, tmp_path):
    db, _ = world
    clean_stop.record(db)
    # A restore writes a new file: a new inode at the same path.
    other = tmp_path / "new.db"
    other.write_bytes(b"y")
    other.replace(db)
    ok, why = clean_stop.consume(db)
    assert not ok and "another database file" in why


def test_an_old_record_is_refused(world):
    db, _ = world
    clean_stop.record(db)
    rec = json.loads(clean_stop.path().read_text())
    rec["closed_at"] = time.time() - clean_stop.MAX_AGE_S - 60
    clean_stop.path().write_text(json.dumps(rec))
    ok, why = clean_stop.consume(db)
    assert not ok and "min ago" in why


def test_a_record_from_the_future_is_refused(world):
    db, _ = world
    clean_stop.record(db)
    rec = json.loads(clean_stop.path().read_text())
    rec["closed_at"] = time.time() + 3600
    clean_stop.path().write_text(json.dumps(rec))
    assert not clean_stop.consume(db)[0]


@pytest.mark.parametrize("body", ["not json", "[]", '{"closed_at": true}'])
def test_a_malformed_record_is_refused_and_removed(world, body):
    db, _ = world
    clean_stop.path().parent.mkdir(parents=True, exist_ok=True)
    clean_stop.path().write_text(body)
    assert not clean_stop.consume(db)[0]
    assert not clean_stop.path().exists()


def test_a_record_that_cannot_be_removed_is_refused(world, monkeypatch):
    db, _ = world
    clean_stop.record(db)

    def refuse(self, *a, **k):
        raise PermissionError("read-only")

    monkeypatch.setattr(type(clean_stop.path()), "unlink", refuse)
    ok, why = clean_stop.consume(db)
    assert not ok and "could not be removed" in why


def test_the_real_proc_readers_answer_here():
    # Not a seam: the container's own values, read the way the record reads them.
    assert clean_stop._boot_id()
    assert clean_stop._init_start().isdigit()
