"""CLI restore rehearsals using disposable legacy queues and real SQLite recovery."""

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import index_queue_restore as restore_tool
from scripts.lib import index_marker
from tests.test_scripts.test_index_marker_leg_migration import _old_database
from tests.test_scripts.test_index_marker_legs import queue  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
COMMAND = ROOT / "scripts/index_queue_restore.py"
DB = "queue.sqlite3"
JOURNAL = DB + "-journal"


def run(*args):
    return subprocess.run([sys.executable, str(COMMAND), *args], capture_output=True, text=True, timeout=10)


def files(root):
    return {path.name: (hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns)
            for path in root.iterdir()}


def make_hot_queue(directory):
    database = directory / DB
    with sqlite3.connect(database) as db:
        db.executescript(index_marker._SCHEMA)
        db.execute(index_marker._legacy._RECEIPTS)
        repo = str(directory.parent / "repo")
        db.execute("INSERT INTO pending VALUES (?, ?, 'both', 'fast', 1, 0)",
                   (index_marker.marker_hash(repo), repo))
        db.execute("PRAGMA user_version = 2")
    subprocess.run([sys.executable, "-c", """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute('PRAGMA cache_size = 1')
db.execute('BEGIN IMMEDIATE')
db.execute('UPDATE pending SET attempts = 7')
db.execute('CREATE TABLE force_spill(value BLOB)')
for n in range(20):
    db.execute('INSERT INTO force_spill VALUES(randomblob(16384))')
os._exit(0)
""", str(database)], check=True, timeout=10)
    assert (directory / JOURNAL).is_file()
    raw_only = directory.parent / "incomplete.sqlite"
    raw_only.write_bytes(database.read_bytes())
    with sqlite3.connect(raw_only) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert db.execute("SELECT attempts FROM pending").fetchone() == (7,)


def test_recovers_hot_journal_and_preserves_raw_artifacts(tmp_path):
    source, bundle, destination = (tmp_path / name for name in ("source", "bundle", "scratch"))
    source.mkdir()
    make_hot_queue(source)
    repo_hash = "a" * 16
    token = "b" * 32
    names = ["legacy\udcff.json", f"{repo_hash}.json.migrating-{token}",
             f".spool-{repo_hash}-{token}.spool", f".outcome-spool-{repo_hash}-{token}-{token}.spool",
             f".execution-spool-{repo_hash}-{token}-{token}.spool", f".full-backoff-{repo_hash}"]
    for name in names:
        path = source / name
        path.write_bytes(b"retained fixture\n")
        os.utime(path, ns=(1234567891234567890, 1234567891234567890))
    original = files(source)
    capture = run("capture", str(source), str(bundle))
    assert capture.returncode == 0, capture.stderr
    snapshot = files(bundle / "index-requests")
    assert snapshot == original
    restore = run("restore", str(bundle), str(destination))
    assert restore.returncode == 0, restore.stderr
    copy = destination / "index-requests"
    with sqlite3.connect(copy / DB) as db:
        assert db.execute("SELECT attempts FROM pending").fetchone() == (0,)
    assert {name: files(copy)[name] for name in names} == {name: original[name] for name in names}
    assert files(source) == original
    assert files(bundle / "index-requests") == snapshot


@pytest.mark.parametrize("case", ["missing", "corrupt", "symlink", "hardlink", "occupied", "nested"])
def test_refuses_unusable_backup(tmp_path, case):
    source, bundle, destination = (tmp_path / name for name in ("source", "bundle", "scratch"))
    source.mkdir()
    make_hot_queue(source)
    initial = run("capture", str(source), str(bundle))
    assert initial.returncode == 0, initial.stderr
    raw = bundle / "index-requests" / JOURNAL
    if case == "missing":
        raw.unlink()
    elif case == "corrupt":
        raw.write_bytes(b"changed journal")
    elif case == "symlink":
        raw.unlink()
        raw.symlink_to(source / JOURNAL)
    elif case == "hardlink":
        raw.unlink()
        raw.hardlink_to(source / JOURNAL)
    elif case == "occupied":
        destination.mkdir()
        (destination / "user-file").write_bytes(b"preserve")
    elif case == "nested":
        destination = bundle / "scratch"
    result = run("restore", str(bundle), str(destination))
    assert result.returncode == 2, result.stdout
    assert not (destination / "restore-verified").exists()
    if case == "occupied":
        assert (destination / "user-file").read_bytes() == b"preserve"


def test_refuses_super_journal_before_recovery(tmp_path):
    source, bundle, destination = (tmp_path / name for name in ("source", "bundle", "scratch"))
    source.mkdir()
    make_hot_queue(source)
    external = tmp_path / "external"
    external.write_bytes(b"stay")
    path = os.fsencode(external)
    with (source / JOURNAL).open("ab") as stream:
        stream.write(path + len(path).to_bytes(4, "big") + (sum(path)).to_bytes(4, "big")
                     + b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7")
    result = run("capture", str(source), str(bundle))
    assert result.returncode == 2, result.stdout
    assert "super-journal" in result.stderr
    assert external.read_bytes() == b"stay"
    assert not (bundle / "manifest").exists()


def test_failed_receipt_publication_keeps_existing_record(tmp_path):
    final = tmp_path / "manifest"
    final.write_bytes(b"existing receipt")
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(FileExistsError):
            restore_tool.write_record(fd, final.name, {"version": 1})
    finally:
        os.close(fd)
    assert final.read_bytes() == b"existing receipt"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["manifest"]


@pytest.mark.parametrize("version", [0, 1, 2, 3, 4, 5])
def test_rehearsal_feeds_actual_queue_cli(queue, tmp_path, version):  # noqa: F811
    db, _ = _old_database(queue, tmp_path, min(version, 2))
    if version == 3:
        queue._legs.upgrade(db)
        db.execute("UPDATE queue_meta SET value='3' WHERE key='schema_version'")
        db.execute("PRAGMA user_version = 3")
    if version == 4:
        queue._write_current_schema(db)
    db.close()
    if version == 5:
        queue.strict_cutover()
    bundle, destination = (tmp_path / name for name in ("bundle", "scratch"))
    original = files(queue.marker_dir())
    capture = run("capture", str(queue.marker_dir()), str(bundle))
    assert capture.returncode == 0, capture.stderr
    restore = run("restore", str(bundle), str(destination))
    assert restore.returncode == 0, restore.stderr
    assert json.loads(restore.stdout)["schema_version"] == version

    def marker(*argv):
        return subprocess.run(
            [sys.executable, str(ROOT / "scripts/lib/index_marker.py"), *argv],
            env=dict(os.environ, GENESIS_HOME=str(destination)), capture_output=True, text=True, timeout=10,
        )

    cutover = marker("strict-cutover")
    assert cutover.returncode == 0, cutover.stderr
    listed = marker("list-legs")
    assert listed.returncode == 0, listed.stderr
    rows = [json.loads(line) for line in listed.stdout.splitlines()]
    assert {row["provider"] for row in rows} == {"cbm", "gitnexus"}
    assert {row["attempts"] for row in rows} == {4}
    assert marker("automatic-ready").returncode == 0
    assert files(queue.marker_dir()) == original


@pytest.mark.parametrize("empty_db", [False, True])
def test_rehearses_queues_waiting_for_initialization(tmp_path, empty_db):
    source, bundle, destination = (tmp_path / name for name in ("source", "bundle", "scratch"))
    source.mkdir()
    (source / ".spool-0000000000000000-00000000000000000000000000000000.spool").write_bytes(b"pending")
    if empty_db:
        (source / DB).touch()
    capture = run("capture", str(source), str(bundle))
    assert capture.returncode == 0, capture.stderr
    restore = run("restore", str(bundle), str(destination))
    assert restore.returncode == 0, restore.stderr
    assert json.loads(restore.stdout)["schema_version"] is None
    assert files(destination / "index-requests") == files(source)


@pytest.mark.parametrize("missing_columns", [False, True])
def test_refuses_an_unrelated_database_with_a_queue_version(tmp_path, missing_columns):
    source, bundle, destination = (tmp_path / name for name in ("source", "bundle", "scratch"))
    source.mkdir()
    with sqlite3.connect(source / DB) as db:
        db.execute("CREATE TABLE unrelated (value INTEGER)")
        if missing_columns:
            for name in ("pending", "inflight", "failed", "failed_outcomes", "repo_state", "legacy_imports"):
                db.execute(f"CREATE TABLE {name} (value INTEGER)")
            db.execute("CREATE TABLE queue_meta (key TEXT, value TEXT)")
        db.execute("PRAGMA user_version = 2")
    capture = run("capture", str(source), str(bundle))
    assert capture.returncode == 0, capture.stderr
    restore = run("restore", str(bundle), str(destination))
    assert restore.returncode == 2
    assert "required queue columns" in restore.stderr
    assert not (destination / "restore-verified").exists()


def test_replays_retained_spool_without_duplicating_its_receipt(queue, tmp_path, monkeypatch):  # noqa: F811
    _old_database(queue, tmp_path, 2)[0].close()
    repo = str(tmp_path / "recent-repo")
    h = queue.marker_hash(repo)
    spool = queue._write_spool(h, dict(repo_path=repo, tools="both", mode="fast",
                                     requested_at=310, attempts=4))
    os.utime(spool, ns=(1234567891234567890, 1234567891234567890))

    def fail_unlink(*args):
        raise OSError("interrupt retirement after commit")

    with monkeypatch.context() as changes:
        changes.setattr(queue._legacy, "retire", fail_unlink)
        with pytest.raises(queue._recovery.CutoverRetirementError):
            queue.strict_cutover()
    assert spool.exists()
    bundle, destination = (tmp_path / name for name in ("bundle", "scratch"))
    assert run("capture", str(queue.marker_dir()), str(bundle)).returncode == 0
    assert run("restore", str(bundle), str(destination)).returncode == 0
    replay = subprocess.run(
        [sys.executable, str(ROOT / "scripts/lib/index_marker.py"), "strict-cutover"],
        env=dict(os.environ, GENESIS_HOME=str(destination)), capture_output=True, text=True, timeout=10,
    )
    assert replay.returncode == 0, replay.stderr
    assert json.loads(replay.stdout)["state"] == "already_converted"
    with sqlite3.connect(destination / "index-requests" / DB) as db:
        assert db.execute(
            "SELECT source_mtime_ns FROM legacy_imports WHERE source_name_bytes=?", (os.fsencode(spool.name),)
        ).fetchall() == [("1234567891234567890",)]
    assert spool.exists()
