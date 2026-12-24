"""Explicit metadata cutover on real scratch SQLite; never native activation."""

import json
import os
import sqlite3
from contextlib import closing

import pytest

from tests.test_scripts.test_index_marker_leg_migration import _old_database
from tests.test_scripts.test_index_marker_leg_protocol import _cli, _inventory
from tests.test_scripts.test_index_marker_legs import queue as queue  # noqa: F401


def test_strict_cli_converts_explicitly_and_readiness_replay_is_read_only(queue, tmp_path):
    queue.write_marker(str(tmp_path / "repo"), "both", "full")
    before = [
        {key: value for key, value in row.items() if key != "age_s"} for row in queue.list_markers()
    ]
    initial = _cli("automatic-ready")
    assert initial.returncode == 10 and json.loads(initial.stdout)["automatic_protocol_ready"] == 0
    result = _cli("strict-cutover")
    assert result.returncode == 0, result.stderr.decode()
    assert json.loads(result.stdout)["state"] == "converted"
    assert [
        {key: value for key, value in row.items() if key != "age_s"} for row in queue.list_markers()
    ] == before
    with closing(queue._connect()) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 5
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        record = db.execute(
            "SELECT value FROM queue_meta WHERE key='strict_cutover_completion'"
        ).fetchone()[0]
        assert json.loads(record) == dict(version=1, schema_version=5, protocol=3)
    inventory = _inventory(queue.marker_dir())
    ready = _cli("automatic-ready")
    assert ready.returncode == 0 and json.loads(ready.stdout)["automatic_protocol_ready"] == 1
    assert _inventory(queue.marker_dir()) == inventory
    repeat = _cli("strict-cutover")
    assert repeat.returncode == 0 and json.loads(repeat.stdout)["state"] == "already_converted"
    with closing(queue._connect()) as db:
        assert (
            db.execute(
                "SELECT value FROM queue_meta WHERE key='strict_cutover_completion'"
            ).fetchone()[0]
            == record
        )
    with pytest.raises(RuntimeError):
        queue._legacy.import_status(
            queue.database_path(),
            limit=0,
            protocol_only=True,
            schema_check=lambda db: queue._recovery.validate_schema(db, queue._native),
        )


@pytest.mark.parametrize(("table", "key"), [
    ("provider_state", ",\n PRIMARY KEY(hash,provider)"),
    ("pending", ", PRIMARY KEY(hash,provider)"),
    ("failed", " PRIMARY KEY(hash,provider),"),
    ("executions", " PRIMARY KEY AUTOINCREMENT"),
    ("executions", " UNIQUE(hash,protocol,entry_kind,claim_id),"),
    ("inflight", " PRIMARY KEY"),
    ("repo_state", " PRIMARY KEY"),
    ("legacy_imports", ",\n PRIMARY KEY(source_name_bytes,content_sha256,source_mtime_ns)"),
    ("queue_meta", " PRIMARY KEY"),
])
def test_ready_and_repeat_cutover_refuse_missing_table_key(queue, table, key):
    assert _cli("strict-cutover").returncode == 0
    with closing(sqlite3.connect(queue.database_path())) as db, db:
        definition = db.execute(
            "SELECT sql FROM sqlite_schema WHERE name=?", (table,)
        ).fetchone()[0]
        assert definition.count(key) == 1
        indexes = db.execute(
            "SELECT sql FROM sqlite_schema WHERE tbl_name=? AND type='index' AND sql IS NOT NULL",
            (table,),
        ).fetchall()
        rows = db.execute(f"SELECT * FROM {table}").fetchall()
        db.execute(f"DROP TABLE {table}")
        db.execute(definition.replace(key, "", 1))
        for index, in indexes:
            db.execute(index)
        if rows:
            placeholders = ",".join("?" for _ in rows[0])
            db.executemany(f"INSERT INTO {table} VALUES({placeholders})", rows)
    assert_refuses_damaged_write_key(queue, table)


@pytest.mark.parametrize("index", ["executions_observation", "failed_unassigned"])
def test_ready_and_repeat_cutover_refuse_missing_partial_key(queue, index):
    assert _cli("strict-cutover").returncode == 0
    with closing(sqlite3.connect(queue.database_path())) as db, db:
        db.execute(f"DROP INDEX {index}")
    assert_refuses_damaged_write_key(queue, index)


def test_ready_and_repeat_cutover_refuse_whole_table_in_place_of_partial_key(queue):
    assert _cli("strict-cutover").returncode == 0
    with closing(sqlite3.connect(queue.database_path())) as db, db:
        db.execute("DROP INDEX executions_observation")
        db.execute("CREATE UNIQUE INDEX executions_observation ON executions(hash,provider,nonce_origin) "
                   "WHERE entry_kind='claim'")
        db.execute("CREATE UNIQUE INDEX substitute ON executions(hash,provider,nonce_origin)")
    assert_refuses_damaged_write_key(queue, "executions_observation")


def assert_refuses_damaged_write_key(queue, name):
    original = _inventory(queue.marker_dir())
    for verb in ("automatic-ready", "strict-cutover"):
        result = _cli(verb)
        assert result.returncode == 2, result.stdout.decode()
        assert name in result.stderr.decode()
        assert _inventory(queue.marker_dir()) == original


@pytest.mark.parametrize("version", [0, 1, 2])
@pytest.mark.parametrize(
    "fault", ["ready1", "malformed-ready", "empty-ready", "completion", "valid-old-completion"]
)
def test_bad_old_metadata_is_refused_before_initialization_can_overwrite_it(
    queue, tmp_path, version, fault
):
    db, _ = _old_database(queue, tmp_path, version)
    with closing(db):
        if fault in ("completion", "valid-old-completion"):
            db.execute(
                "INSERT INTO queue_meta VALUES('strict_cutover_completion',?)",
                (VALID_RECORD if fault == "valid-old-completion" else "{malformed",),
            )
        else:
            db.execute(
                "INSERT INTO queue_meta VALUES('automatic_protocol_ready',?)",
                ("" if fault == "empty-ready" else "1" if fault == "ready1" else "perhaps",),
            )
    original = queue.database_path().read_bytes()
    artifact = queue.marker_dir() / "owned-unimported.json"
    artifact.write_bytes(b"{retained exact malformed bytes")
    with pytest.raises((ValueError, RuntimeError)):
        queue.strict_cutover()
    assert queue.database_path().read_bytes() == original
    assert artifact.read_bytes() == b"{retained exact malformed bytes"
    with closing(sqlite3.connect(queue.database_path())) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == version


def test_default_initialization_stays_four_and_does_not_publish_completion(queue):
    queue._prepare()
    with closing(queue._connect()) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 4
        assert (
            db.execute(
                "SELECT value FROM queue_meta WHERE key='automatic_protocol_ready'"
            ).fetchone()[0]
            == "0"
        )
        assert (
            db.execute(
                "SELECT value FROM queue_meta WHERE key='strict_cutover_completion'"
            ).fetchone()
            is None
        )


@pytest.mark.parametrize("version", [0, 1, 2])
def test_ordinary_legacy_queue_converts_without_losing_debt_or_diagnostics(
    queue, tmp_path, version
):
    db, _ = _old_database(queue, tmp_path, version)
    db.close()
    assert queue.strict_cutover()["state"] == "converted"
    rows = queue.list_markers()
    assert {row["provider"] for row in rows} == {"cbm", "gitnexus"}
    assert {row["attempts"] for row in rows} == {4}
    with closing(queue._connect()) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 5
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("SELECT count(*) FROM failed WHERE repo_path IS NULL").fetchone()[0] == 1


VALID_RECORD = '{"version":1,"schema_version":5,"protocol":3}'


@pytest.mark.parametrize(
    "flag,record",
    [
        ("1", "missing"),
        ("0", VALID_RECORD),
        ("missing", VALID_RECORD),
        ("perhaps", VALID_RECORD),
        ("1", "null"),
        ("1", "{malformed"),
        ("1", "[]"),
        ("1", '{"version":true,"schema_version":5,"protocol":3}'),
        ("1", '{"version":1,"version":1,"schema_version":5,"protocol":3}'),
        ("1", '{"version":2,"schema_version":5,"protocol":3}'),
        ("1", '{"version":1,"schema_version":5,"protocol":2}'),
        ("1", '{"version":1,"schema_version":5,"protocol":3,"extra":1}'),
    ],
)
def test_partial_or_malformed_completion_refuses_both_reader_and_cutover(queue, flag, record):
    queue._prepare()
    with closing(queue._connect()) as db, queue._transaction(db):
        queue._recovery.upgrade(db, queue._legs, queue._native)
        db.execute("DELETE FROM queue_meta WHERE key='automatic_protocol_ready'")
        if flag != "missing":
            db.execute("INSERT INTO queue_meta VALUES('automatic_protocol_ready',?)", (flag,))
        if record != "missing":
            db.execute("INSERT INTO queue_meta VALUES('strict_cutover_completion',?)", (record,))
    before = queue.database_path().read_bytes()
    with pytest.raises((ValueError, RuntimeError)):
        queue.strict_cutover()
    assert queue.database_path().read_bytes() == before
    observed = _cli("automatic-ready")
    assert observed.returncode == 2 and not observed.stdout
    assert queue.database_path().read_bytes() == before


def test_failed_conversion_of_old_queue_never_publishes_schema_four(queue, tmp_path, monkeypatch):
    db, _ = _old_database(queue, tmp_path, 2)
    db.close()
    before = queue.database_path().read_bytes()

    def fail_upgrade(db, legs, native):
        assert db.in_transaction
        assert db.execute("PRAGMA user_version").fetchone()[0] == 4
        raise OSError("injected schema-five upgrade failure")

    monkeypatch.setattr(queue._recovery, "upgrade", fail_upgrade)
    with pytest.raises(OSError, match="injected schema-five upgrade failure"):
        queue.strict_cutover()
    assert queue.database_path().read_bytes() == before


@pytest.mark.parametrize("key", ["automatic_protocol_ready", "schema_version", "strict_cutover_completion"])
def test_ready_refuses_duplicate_metadata_rows(queue, key):
    queue.strict_cutover()
    with closing(queue._connect()) as db, queue._transaction(db):
        db.execute("CREATE TABLE duplicate_meta AS SELECT * FROM queue_meta")
        db.execute("DROP TABLE queue_meta")
        db.execute("ALTER TABLE duplicate_meta RENAME TO queue_meta")
        db.execute("INSERT INTO queue_meta SELECT key, value FROM queue_meta WHERE key=?", (key,))
    result = _cli("automatic-ready")
    assert result.returncode == 2 and not result.stdout
    with pytest.raises(RuntimeError, match="metadata"):
        queue.strict_cutover()


@pytest.mark.parametrize(
    "table,column",
    [
        ("pending", "mode"),
        ("pending", "legacy_unqualified"),
        ("executions", "attempts"),
        ("executions", "nonce_origin"),
        ("executions", "execution_seq"),
        ("inflight", "claim_id"),
        ("failed", "raw_payload"),
        ("repo_state", "full_backoff"),
        ("repo_state", "repo_path"),
        ("legacy_imports", "source_mtime_ns"),
    ],
)
def test_ready_refuses_a_damaged_queue_layout_with_valid_completion(queue, table, column):
    queue.strict_cutover()
    with closing(queue._connect()) as db, queue._transaction(db):
        db.execute(f"ALTER TABLE {table} RENAME COLUMN {column} TO damaged_column")
    before = queue.database_path().read_bytes()
    ready = _cli("automatic-ready")
    assert ready.returncode == 2 and not ready.stdout
    assert f"incomplete queue schema: {table}".encode() in ready.stderr
    cutover = _cli("strict-cutover")
    assert cutover.returncode == 2 and not cutover.stdout
    assert f"incomplete queue schema: {table}".encode() in cutover.stderr
    assert queue.database_path().read_bytes() == before


@pytest.mark.parametrize("typed,expected", [(True, 75), (False, 2)])
def test_readiness_does_not_price_a_generic_timeout_as_contention(queue, monkeypatch, typed, expected):
    def fail(*args, **kwargs):
        error = queue._legacy.QueueBusy if typed else TimeoutError
        raise error("injected exception")

    monkeypatch.setattr(queue._legacy, "import_status", fail)
    assert queue.main(["automatic-ready"]) == expected
    assert queue.main(["import-status"]) == 2


@pytest.mark.parametrize("version", [2, 4])
def test_cutover_skips_legacy_mismatch_and_keeps_valid_work_dispatchable(queue, tmp_path, version):
    old_db, identities = _old_database(queue, tmp_path, 2)
    old_db.close()
    if version == 4:
        queue.convert_queue()
    bad_hash, _ = identities[0]
    good_path = tmp_path / "good"
    good_path.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(good_path)
    good_hash = queue.marker_hash(str(good_path))
    with closing(sqlite3.connect(queue.database_path(), isolation_level=None)) as db:
        db.execute(
            "UPDATE pending SET repo_path=? WHERE hash=?", (str(tmp_path / "wrong"), bad_hash)
        )
        if version == 2:
            db.execute(
                "INSERT INTO pending VALUES (?,?,?,?,?,?)",
                (good_hash, str(alias), "gitnexus", "fast", 123, 2),
            )
    if version == 4:
        queue.write_marker(str(good_path), "gitnexus", "fast")
    converted = _cli("strict-cutover")
    assert converted.returncode == 0, converted.stderr
    listed = _cli("list-legs", "--nul")
    assert listed.returncode == 0, listed.stderr
    assert listed.stdout.split(b"\0")[2:5] == [good_hash.encode(), bytes(good_path), b"gitnexus"]
    assert bad_hash.encode() not in listed.stdout
    assert b"unmatched repository identity" in converted.stderr + listed.stderr


@pytest.mark.parametrize("source", ["database", "artifact", "spool", "envelope"])
def test_cutover_keeps_verified_repository_when_legacy_alias_changes(queue, tmp_path, monkeypatch, source):
    repo = tmp_path / "old-0"
    repo.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(repo)
    h = queue.marker_hash(str(repo))
    if source == "database":
        db, _ = _old_database(queue, tmp_path, 2)
        with closing(db):
            db.execute("UPDATE pending SET repo_path=? WHERE hash=?", (str(alias), h))
    else:
        queue._prepare()
        body = dict(repo_path=str(alias), tools="both", mode="fast", requested_at=100, attempts=4)
        if source == "envelope":
            body = dict(version=2, kind="enqueue", request=body)
        raw = json.dumps(body).encode()
        name = f"{h}.json" if source == "artifact" else f".spool-{h}-{'1' * 32}.spool"
        (queue.marker_dir() / name).write_bytes(raw)

    original = os.path.realpath
    alias_lookups = []

    def realpath(path, *args, **kwargs):
        resolved = original(path, *args, **kwargs)
        if str(path) == str(alias):
            alias_lookups.append(resolved)
            if len(alias_lookups) == 1:
                alias.unlink()
                alias.symlink_to(other)
        return resolved

    with monkeypatch.context() as patch:
        patch.setattr(os.path, "realpath", realpath)
        assert queue.strict_cutover()["state"] == "converted"
    assert alias_lookups == [str(repo)]
    assert {row["repo_path"] for row in queue.list_markers()} == {str(repo)}
    if source != "database":
        with closing(queue._connect()) as db:
            assert db.execute("SELECT raw_payload FROM legacy_imports").fetchone()[0] == raw
