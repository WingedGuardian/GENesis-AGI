"""CLI restore rehearsals using disposable legacy queues and real SQLite journals."""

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
    # The queue's own initialization lock is not queue data; capture takes it.
    return {path.name: (hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns)
            for path in root.iterdir() if path.name != ".queue-db-init.lock"}


def make_clean_queue(directory):
    database = directory / DB
    with sqlite3.connect(database) as db:
        db.executescript(index_marker._SCHEMA)
        db.execute(index_marker._legacy._RECEIPTS)
        repo = str(directory.parent / "repo")
        db.execute("INSERT INTO pending VALUES (?, ?, 'both', 'fast', 1, 0)",
                   (index_marker.marker_hash(repo), repo))
        db.execute("PRAGMA user_version = 2")


def make_hot_queue(directory):
    make_clean_queue(directory)
    database = directory / DB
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


def make_cold_queue(directory):
    """Kill a writer before its journal is ever synced, leaving a cold journal."""
    make_clean_queue(directory)
    subprocess.run([sys.executable, "-c", """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute('BEGIN IMMEDIATE')
db.execute('UPDATE pending SET attempts = 7')
os._exit(0)
""", str(directory / DB)], check=True, timeout=10)
    assert not any((directory / JOURNAL).read_bytes()[:8])


def rows(database):
    with sqlite3.connect(database) as db:
        return db.execute("SELECT * FROM pending").fetchall()


@pytest.mark.parametrize("make_queue", [make_hot_queue, make_cold_queue], ids=["hot", "cold"])
def test_capture_replays_live_journal_then_certifies(tmp_path, make_queue):
    source, bundle, destination, reference = (
        tmp_path / name for name in ("source", "bundle", "scratch", "reference"))
    source.mkdir()
    make_queue(source)
    # SQLite's own answer: open an untouched copy of the pair normally.
    reference.mkdir()
    for name in (DB, JOURNAL):
        (reference / name).write_bytes((source / name).read_bytes())
    expected = rows(reference / DB)
    assert [row[-1] for row in expected] == [0]
    capture = run("capture", str(source), str(bundle))
    assert capture.returncode == 0, capture.stderr
    assert json.loads(capture.stdout)["replayed_journal"] is True
    assert JOURNAL not in files(source)
    assert files(bundle / "index-requests") == files(source)
    restore = run("restore", str(bundle), str(destination))
    assert restore.returncode == 0, restore.stderr
    assert json.loads(restore.stdout)["schema_version"] == 2
    assert (destination / "restore-verified").is_file()
    assert rows(destination / "index-requests" / DB) == expected


def damage_journal(journal, how):
    data = bytearray(journal.read_bytes())
    if how == "truncated":
        del data[512:]
    elif how == "header-cut":
        del data[300:]
    elif how == "magic":
        data[0] ^= 0xFF
    elif how == "page-range":
        # The checksum covers the page body only, so this record still verifies.
        data[512:516] = (int.from_bytes(data[16:20], "big") + 1).to_bytes(4, "big")
    else:
        page = int.from_bytes(data[24:28], "big")
        data[512 + 4 + page - 200] ^= 0xFF
    journal.write_bytes(bytes(data))


@pytest.mark.parametrize("how", ["truncated", "header-cut", "magic", "checksum", "page-range"])
def test_capture_refuses_damaged_live_journal_without_replaying_it(tmp_path, how):
    source, bundle = tmp_path / "source", tmp_path / "bundle"
    source.mkdir()
    make_hot_queue(source)
    damage_journal(source / JOURNAL, how)
    original = files(source)
    capture = run("capture", str(source), str(bundle))
    assert capture.returncode == 2, capture.stdout
    assert "live queue rollback journal is damaged" in capture.stderr
    assert not bundle.exists()
    assert files(source) == original


def test_capture_refuses_a_hard_linked_database_before_replay(tmp_path):
    source, bundle = tmp_path / "source", tmp_path / "bundle"
    source.mkdir()
    make_hot_queue(source)
    outside = tmp_path / "outside.sqlite3"
    outside.hardlink_to(source / DB)
    before = (outside.read_bytes(), (source / JOURNAL).read_bytes())
    capture = run("capture", str(source), str(bundle))
    assert capture.returncode == 2, capture.stdout
    assert "single-link" in capture.stderr
    assert (outside.read_bytes(), (source / JOURNAL).read_bytes()) == before
    assert not bundle.exists()


def test_capture_to_an_existing_bundle_leaves_the_live_journal_alone(tmp_path):
    source, bundle = tmp_path / "source", tmp_path / "bundle"
    source.mkdir()
    bundle.mkdir()
    make_hot_queue(source)
    original = files(source)
    capture = run("capture", str(source), str(bundle))
    assert capture.returncode == 2, capture.stdout
    assert files(source) == original


def test_capture_refuses_live_queue_that_fails_integrity_after_replay(tmp_path):
    source, bundle = tmp_path / "source", tmp_path / "bundle"
    source.mkdir()
    make_hot_queue(source)
    journal = (source / JOURNAL).read_bytes()
    page, count, size = (int.from_bytes(journal[offset:offset + 4], "big") for offset in (24, 8, 16))
    replayed = {int.from_bytes(journal[512 + n * (page + 8):516 + n * (page + 8)], "big") for n in range(count)}
    untouched = max(set(range(2, size + 1)) - replayed)
    with (source / DB).open("r+b") as stream:
        stream.seek((untouched - 1) * page)
        stream.write(b"\xff" * 16)
    capture = run("capture", str(source), str(bundle))
    assert capture.returncode == 2, capture.stdout
    assert "failed SQLite integrity after replaying its rollback journal" in capture.stderr
    assert not bundle.exists()


@pytest.mark.parametrize("truncate", [False, True], ids=["intact", "truncated"])
def test_never_certifies_a_bundle_that_holds_a_hot_journal(tmp_path, monkeypatch, truncate):
    source, bundle, destination = (tmp_path / name for name in ("source", "bundle", "scratch"))
    source.mkdir()
    make_hot_queue(source)
    if truncate:
        damage_journal(source / JOURNAL, "truncated")
    original = files(source)
    # An older or altered bundle: the raw pair, captured without replay.
    monkeypatch.setattr(restore_tool, "hot_journal", lambda directory, empty: False)
    restore_tool.capture(source, bundle)
    restore = run("restore", str(bundle), str(destination))
    assert restore.returncode == 2, restore.stdout
    assert "capture the queue again" in restore.stderr
    assert not (destination / "restore-verified").exists()
    assert files(bundle / "index-requests") == original
    assert files(source) == original


def test_capture_refuses_a_journal_that_survives_replay(tmp_path, monkeypatch):
    source, bundle = tmp_path / "source", tmp_path / "bundle"
    source.mkdir()
    make_hot_queue(source)
    monkeypatch.setattr(restore_tool, "replay_live_journal", lambda directory: None)
    with pytest.raises(ValueError, match="still holds a rollback journal after SQLite replay"):
        restore_tool.capture(source, bundle)
    assert not (bundle / "manifest").exists()


def test_restores_clean_queue_and_preserves_raw_artifacts(tmp_path):
    source, bundle, destination = (tmp_path / name for name in ("source", "bundle", "scratch"))
    source.mkdir()
    make_clean_queue(source)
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
    # The fixture execution spool is not JSON, so production cutover refuses
    # to certify; the rehearsal still keeps every raw artifact for diagnosis.
    assert restore.returncode == 2, restore.stdout
    assert "production strict-cutover refused the restored queue" in restore.stderr
    assert sorted(path.name for path in destination.iterdir()) == ["index-requests"]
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
    make_clean_queue(source)
    initial = run("capture", str(source), str(bundle))
    assert initial.returncode == 0, initial.stderr
    raw = bundle / "index-requests" / DB
    if case == "missing":
        raw.unlink()
    elif case == "corrupt":
        with raw.open("ab") as stream:
            stream.write(b"changed database")
    elif case == "symlink":
        raw.unlink()
        raw.symlink_to(source / DB)
    elif case == "hardlink":
        raw.unlink()
        raw.hardlink_to(source / DB)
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
    # Certified by the production commands on a second copy, which is gone.
    assert json.loads(restore.stdout)["strict_cutover"] in ("converted", "already_converted")
    assert sorted(path.name for path in destination.iterdir()) == ["index-requests", "restore-verified"]
    assert files(destination / "index-requests") == files(bundle / "index-requests")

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


@pytest.mark.parametrize("append_payload", [False, True], ids=["header-only", "unexpected-payload"])
def test_rehearses_interrupted_empty_initialization(tmp_path, append_payload):
    source, bundle, destination = (tmp_path / name for name in ("source", "bundle", "scratch"))
    source.mkdir()
    subprocess.run([sys.executable, "-c", """
import os, sys
from pathlib import Path
from scripts.lib import index_marker as queue
with queue._configured_connection(Path(sys.argv[1]), 1) as db:
    with queue._transaction(db):
        queue._write_current_schema(db)
        os._exit(0)
""", str(source / DB)], cwd=ROOT, check=True, timeout=10)
    assert (source / DB).stat().st_size == 0
    assert (source / JOURNAL).stat().st_size >= 512
    if append_payload:
        with (source / JOURNAL).open("ab") as stream:
            stream.write(b"unexpected")
    original = files(source)
    capture = run("capture", str(source), str(bundle))
    assert capture.returncode == 0, capture.stderr
    assert json.loads(capture.stdout)["replayed_journal"] is append_payload
    if append_payload:
        # SQLite discards any journal beside an empty database on open.
        assert files(source) == {DB: original[DB]}
    else:
        assert files(source) == original
    restore = run("restore", str(bundle), str(destination))
    assert restore.returncode == 0, restore.stderr
    assert json.loads(restore.stdout)["schema_version"] is None
    assert files(destination / "index-requests") == files(source)
    assert files(bundle / "index-requests") == files(source)
    cutover = subprocess.run(
        [sys.executable, str(ROOT / "scripts/lib/index_marker.py"), "strict-cutover"],
        env=dict(os.environ, GENESIS_HOME=str(destination)), capture_output=True, text=True, timeout=10,
    )
    assert cutover.returncode == 0, cutover.stderr


def strip_constraints(database, table):
    """Rebuild a table with the same columns and rows but no key constraints."""
    with sqlite3.connect(database) as db:
        db.execute(f"ALTER TABLE {table} RENAME TO {table}_keyed")
        db.execute(f"CREATE TABLE {table} AS SELECT * FROM {table}_keyed")
        db.execute(f"DROP TABLE {table}_keyed")


# queue_meta backs the cutover's ON CONFLICT(key) upsert and repo_state an
# upsert that production strict cutover runs on the throwaway copy.
@pytest.mark.parametrize("table", ["queue_meta", "repo_state"])
def test_refuses_schema_without_required_uniqueness(tmp_path, table):
    source = tmp_path / "source"
    source.mkdir()
    make_clean_queue(source)
    strip_constraints(source / DB, table)
    bundle, destination = tmp_path / "bundle", tmp_path / "scratch"
    capture = run("capture", str(source), str(bundle))
    assert capture.returncode == 0, capture.stderr
    restore = run("restore", str(bundle), str(destination))
    assert restore.returncode == 2, restore.stdout
    assert "production strict-cutover refused the restored queue" in restore.stderr
    assert not (destination / "restore-verified").exists()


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
    assert "production strict-cutover refused the restored queue" in restore.stderr
    assert not (destination / "restore-verified").exists()


def reject_receipt_digest(queue, tmp_path):  # noqa: F811
    db, _ = _old_database(queue, tmp_path, 1)
    db.execute("UPDATE legacy_imports SET content_sha256='bad'")
    db.close()


def require_extra_meta_column(queue, tmp_path):  # noqa: F811
    db, _ = _old_database(queue, tmp_path, 2)
    db.execute("DROP TABLE queue_meta")
    db.execute("CREATE TABLE queue_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL, extra TEXT NOT NULL)")
    db.close()


def remove_provider_state_key(queue, tmp_path):  # noqa: F811
    queue.strict_cutover()
    strip_constraints(queue.database_path(), "provider_state")


# Each still passes SQLite integrity and foreign key checks.
@pytest.mark.parametrize(("damage", "diagnostic"), [
    (reject_receipt_digest, "production strict-cutover refused the restored queue"),
    (require_extra_meta_column, "production strict-cutover refused the restored queue"),
    (remove_provider_state_key, "incomplete queue primary key: provider_state"),
], ids=["v1-receipt-digest", "meta-not-null-column", "provider-state-key"])
def test_never_certifies_a_queue_strict_cutover_rejects(queue, tmp_path, damage, diagnostic):  # noqa: F811
    damage(queue, tmp_path)
    bundle, destination = (tmp_path / name for name in ("bundle", "scratch"))
    original = files(queue.marker_dir())
    capture = run("capture", str(queue.marker_dir()), str(bundle))
    assert capture.returncode == 0, capture.stderr
    restore = run("restore", str(bundle), str(destination))
    assert restore.returncode == 2, restore.stdout
    assert diagnostic in restore.stderr
    assert not (destination / "restore-verified").exists()
    captured = {name: content for name, content in original.items() if restore_tool.owned(name)}
    assert files(destination / "index-requests") == files(bundle / "index-requests") == captured
    assert files(queue.marker_dir()) == original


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
