"""The clean-stop record (genesis.db.clean_stop): a restart after a clean server
stop may skip the boot DB check only when every binding still holds."""

from __future__ import annotations

import json

import pytest

from genesis.db import clean_stop

UNIT = "genesis-server.service"


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("GENESIS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("INVOCATION_ID", "inv-1")
    db = tmp_path / "genesis.db"
    db.write_bytes(b"x")
    # A fixed clock the age tests move explicitly: no wall-clock reads.
    state = {"boot_id": "boot-a", "init_start": "1234", "unit": UNIT, "now": 1_800_000_000.0}
    monkeypatch.setattr(clean_stop, "_boot_id", lambda: state["boot_id"])
    monkeypatch.setattr(clean_stop, "_init_start", lambda: state["init_start"])
    monkeypatch.setattr(clean_stop, "own_unit", lambda: state["unit"])
    monkeypatch.setattr(clean_stop.time, "time", lambda: state["now"])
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


def test_a_record_at_the_age_limit_is_accepted(world):
    db, state = world
    clean_stop.record(db)
    state["now"] += clean_stop.MAX_AGE_S
    assert clean_stop.consume(db)[0]


def test_an_old_record_is_refused(world):
    db, state = world
    clean_stop.record(db)
    state["now"] += clean_stop.MAX_AGE_S + 60
    ok, why = clean_stop.consume(db)
    assert not ok and "min ago" in why


def test_a_record_from_the_future_is_refused(world):
    db, state = world
    clean_stop.record(db)
    state["now"] -= 3600
    assert not clean_stop.consume(db)[0]


@pytest.mark.parametrize("body", ["not json", "[]", '{"closed_at": true}'])
def test_a_malformed_record_is_refused_and_removed(world, body):
    db, _ = world
    clean_stop.path().parent.mkdir(parents=True, exist_ok=True)
    clean_stop.path().write_text(body)
    assert not clean_stop.consume(db)[0]
    assert not clean_stop.path().exists()


def test_an_undecodable_record_is_unusable_and_removed(world):
    db, _ = world
    clean_stop.path().parent.mkdir(parents=True, exist_ok=True)
    clean_stop.path().write_bytes(b"\xff\xfe")
    ok, why = clean_stop.consume(db)
    assert not ok and "unusable" in why
    assert not clean_stop.path().exists()


def test_a_record_that_cannot_be_removed_is_refused(world, monkeypatch):
    db, _ = world
    clean_stop.record(db)

    def refuse(self, *a, **k):
        raise PermissionError("read-only")

    monkeypatch.setattr(type(clean_stop.path()), "unlink", refuse)
    ok, why = clean_stop.consume(db)
    assert not ok and "could not be removed" in why


# ── The readers, on synthetic files through the path seams ────────────────────


def _stat_line(start: str) -> str:
    """A /proc/1/stat line whose name (field 2) holds spaces and a ")"; field 22
    is *start*."""
    after_name = ["S", *[str(n) for n in range(4, 22)], start, *["0"] * 10]
    return "1 (odd ) name) " + " ".join(after_name) + "\n"


def test_the_readers_parse_their_files(tmp_path, monkeypatch):
    boot = tmp_path / "boot_id"
    boot.write_text("4f9c2a1e-boot\n")
    stat = tmp_path / "stat"
    stat.write_text(_stat_line("424242"))
    cgroup = tmp_path / "cgroup"
    cgroup.write_text(
        "0::/user.slice/user-1000.slice/user@1000.service/app.slice/genesis-server.service\n"
    )
    monkeypatch.setattr(clean_stop, "_BOOT_ID_PATH", boot)
    monkeypatch.setattr(clean_stop, "_INIT_STAT_PATH", stat)
    monkeypatch.setattr(clean_stop, "_CGROUP_PATH", cgroup)
    assert clean_stop._boot_id() == "4f9c2a1e-boot"
    assert clean_stop._init_start() == "424242"
    assert clean_stop.own_unit() == "genesis-server.service"


@pytest.mark.parametrize("content", [None, b"\xff\xfe\n"])
def test_a_missing_or_undecodable_file_reads_as_empty(tmp_path, monkeypatch, content):
    target = tmp_path / "absent"
    if content is not None:
        target.write_bytes(content)
    for name in ("_BOOT_ID_PATH", "_INIT_STAT_PATH", "_CGROUP_PATH"):
        monkeypatch.setattr(clean_stop, name, target)
    assert clean_stop._boot_id() == ""
    assert clean_stop._init_start() == ""
    assert clean_stop.own_unit() == ""


def _hold_quarantine_lock():
    """An exclusive hold on the quarantine lock, as the contain step for
    unmarked corruption takes it (scripts/lib/db_contain.sh)."""
    import fcntl
    import os

    lock = clean_stop.path().parent / clean_stop.QUARANTINE_LOCK
    lock.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def test_no_record_while_a_contain_step_holds_the_quarantine_lock(world):
    import os

    db, _ = world
    fd = _hold_quarantine_lock()
    try:
        assert not clean_stop.record(db)
        assert not clean_stop.path().exists()
    finally:
        os.close(fd)
    assert clean_stop.record(db)


def test_a_record_is_refused_and_removed_while_the_quarantine_lock_is_held(world):
    import os

    db, _ = world
    assert clean_stop.record(db)
    fd = _hold_quarantine_lock()
    try:
        ok, why = clean_stop.consume(db)
    finally:
        os.close(fd)
    assert not ok and "quarantine lock" in why
    assert not clean_stop.path().exists()


def test_an_unheld_quarantine_lock_changes_nothing(world):
    db, _ = world
    lock = clean_stop.path().parent / clean_stop.QUARANTINE_LOCK
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.touch()
    assert clean_stop.record(db)
    assert clean_stop.consume(db)[0]
