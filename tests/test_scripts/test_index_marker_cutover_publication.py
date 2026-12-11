"""Actual init/publication locks and commit boundaries, only in owned scratch."""

import fcntl
import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing

import pytest

from tests.test_scripts.test_index_marker_leg_migration import _old_database
from tests.test_scripts.test_index_marker_leg_protocol import _cli
from tests.test_scripts.test_index_marker_legs import SCRIPT
from tests.test_scripts.test_index_marker_legs import queue as queue
from tests.test_scripts.test_index_marker_safety_schema import _snapshot


def artifact(queue, tmp_path):
    repo = str(tmp_path / "legacy request")
    path = queue.marker_dir() / (queue.marker_hash(repo) + ".json")
    raw = json.dumps(
        dict(repo_path=repo, tools="both", mode="full", requested_at=1, attempts=4)
    ).encode()
    path.write_bytes(raw)
    return path, raw


def assert_replay_preserves_evidence(db, before):
    after = _snapshot(db)
    assert {name: rows for name, rows in after.items() if name != "sqlite_sequence"} == {
        name: rows for name, rows in before.items() if name != "sqlite_sequence"
    }
    old, new = dict(before["sqlite_sequence"]), dict(after["sqlite_sequence"])
    assert new.keys() == old.keys()
    # Existing ON CONFLICT DO NOTHING projection can consume unused rowids.
    assert all(new[name] >= sequence for name, sequence in old.items())


def test_failed_commit_restores_original_schema_and_retains_unimported_evidence(
    queue, tmp_path, monkeypatch, capsys
):
    queue._prepare()
    path, raw = artifact(queue, tmp_path)
    with closing(queue._connect()) as db:
        before = _snapshot(db)
    original = queue._configured_connection

    class FailingCommit:
        def __init__(self, db):
            self.db = db

        def __getattr__(self, name):
            return getattr(self.db, name)

        def commit(self):
            raise OSError("cutover commit failure")

    with monkeypatch.context() as patch:
        patch.setitem(
            queue.strict_cutover.__globals__,
            "_configured_connection",
            lambda *a, **kw: FailingCommit(original(*a, **kw)),
        )
        assert queue.main(["strict-cutover"]) == 2
    refused = capsys.readouterr()
    assert not refused.out and "strict cutover refused: cutover commit failure" in refused.err
    with closing(queue._connect()) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 4
        assert _snapshot(db) == before
    (retained,) = path.parent.glob(path.name + ".migrating-*")
    assert not path.exists() and retained.read_bytes() == raw
    assert queue.strict_cutover()["state"] == "converted"
    assert not retained.exists() and not queue._legacy.legacy_files(path.parent)


def test_postcommit_retirement_failure_keeps_completion_and_replays_without_reset(
    queue, tmp_path, monkeypatch, capsys
):
    queue._prepare()
    path, raw = artifact(queue, tmp_path)

    def fail(*args):
        raise OSError("cutover retirement failure")

    with monkeypatch.context() as patch:
        patch.setattr(queue._legacy, "retire", fail)
        assert queue.main(["strict-cutover"]) == 2
    incomplete = capsys.readouterr()
    assert not incomplete.out
    assert "strict cutover committed; artifact retirement failed" in incomplete.err
    assert "cutover retirement failure" in incomplete.err
    assert "rerun strict-cutover under the freeze" in incomplete.err
    (retained,) = path.parent.glob(path.name + ".migrating-*")
    assert not path.exists() and retained.read_bytes() == raw
    with closing(queue._connect()) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 5
        before = _snapshot(db)
    assert _cli("automatic-ready").returncode == 0
    assert queue.strict_cutover()["state"] == "already_converted"
    assert not retained.exists() and not queue._legacy.legacy_files(path.parent)
    with closing(queue._connect()) as db:
        assert_replay_preserves_evidence(db, before)


def test_repeated_cutover_does_not_reclassify_new_work_after_old_combined_success(queue, tmp_path):
    db, hashes = _old_database(queue, tmp_path, 2)
    db.close()
    queue.strict_cutover()
    h, repo = hashes[1]
    queue.write_marker(repo, "cbm", "fast")
    with closing(queue._connect()) as db:
        old = db.execute(
            "SELECT scalar_action,original_tools FROM executions WHERE hash=? AND entry_kind='claim'",
            (h,),
        ).fetchone()
        assert tuple(old) == ("consume", "both")
        before = _snapshot(db)
    assert queue.strict_cutover()["state"] == "already_converted"
    with closing(queue._connect()) as db:
        assert_replay_preserves_evidence(db, before)
        pending = db.execute(
            "SELECT legacy_unqualified,attempts FROM pending WHERE hash=? AND provider=?",
            (h, "cbm"),
        ).fetchone()
        assert tuple(pending) == (0, 0)


def test_actual_schema3_conversion_preserves_high_water_and_work(queue, tmp_path):
    db, _ = _old_database(queue, tmp_path, 2)
    with closing(db), queue._transaction(db):
        queue._legs.upgrade(db)
        db.execute("UPDATE queue_meta SET value='3' WHERE key='schema_version'")
        db.execute("PRAGMA user_version=3")
        db.execute("UPDATE sqlite_sequence SET seq=4096 WHERE name='executions'")
    assert queue.strict_cutover()["state"] == "converted"
    with closing(queue._connect()) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 5
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert (
            db.execute("SELECT seq FROM sqlite_sequence WHERE name='executions'").fetchone()[0]
            >= 4096
        )
    assert {row["attempts"] for row in queue.list_markers()} == {4}


def test_init_lock_refusal_leaves_existing_capability_untouched(queue, monkeypatch):
    queue._prepare()
    before = queue.database_path().read_bytes()
    monkeypatch.setitem(queue.strict_cutover.__globals__, "OUTCOME_LOCK_WAIT_S", 0.02)
    with (queue.marker_dir() / ".queue-db-init.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(TimeoutError, match="initialization busy"):
            queue.strict_cutover()
    assert queue.database_path().read_bytes() == before


def test_database_busy_refuses_without_publishing_capability(queue):
    queue._prepare()
    before = queue.database_path().read_bytes()
    with closing(sqlite3.connect(queue.database_path())) as blocker:
        # A separate CLI process reads the header. Opening and closing a
        # descriptor in this process would release our SQLite POSIX locks.
        blocker.execute("BEGIN EXCLUSIVE")
        refused = _cli("strict-cutover")
        assert refused.returncode == 2 and not refused.stdout
        assert b"database is locked" in refused.stderr
    assert queue.database_path().read_bytes() == before
    assert queue.strict_cutover()["state"] == "converted"


def test_metadata_cli_succeeds_while_current_scratch_freeze_owns_both_index_locks(queue, tmp_path):
    repo = tmp_path / "frozen repo"
    repo.mkdir()
    directory = queue.marker_dir().parent / "locks"
    directory.mkdir(parents=True)
    log = tmp_path / "freeze.log"
    with log.open("w") as output:
        freeze = subprocess.Popen(
            ["/bin/bash", str(SCRIPT.parents[1] / "code_intel_freeze.sh"), str(repo)],
            stdout=output,
            stderr=subprocess.STDOUT,
            env=dict(os.environ),
        )
        try:
            deadline = time.monotonic() + 10
            while "ARMED" not in log.read_text():
                assert freeze.poll() is None and time.monotonic() < deadline
                time.sleep(0.01)
            for name in (
                "code-intel-runner.lock",
                "code-intel-" + queue.marker_hash(str(repo)) + ".lock",
            ):
                with (directory / name).open("a") as probe, pytest.raises(BlockingIOError):
                    fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            converted = _cli("strict-cutover")
            assert converted.returncode == 0, converted.stderr.decode()
            assert json.loads(converted.stdout)["state"] == "converted"
            assert freeze.poll() is None
        finally:
            freeze.terminate()
            freeze.wait(timeout=10)


def test_compatible_forked_publisher_waits_for_actual_cutover_barrier(queue, tmp_path, monkeypatch):
    queue._prepare()
    marker = tmp_path / "shared-lock-attempt"
    repo = str(tmp_path / "new publication")
    children = []
    original = queue._recovery.complete_cutover
    code = f"""import pathlib,runpy
ns=runpy.run_path({str(SCRIPT)!r})
scope=ns['write_marker'].__globals__
connect=scope['_connect']
scope['_connect']=lambda wait_s=.02,**kw:connect(.02,**kw)
lock=scope['_legacy']._lock
def observed(directory,wait_s,*,shared=False):
 if shared: pathlib.Path({str(marker)!r}).write_text('shared requested')
 return lock(directory,30,shared=shared)
scope['_legacy']._lock=observed
ns['write_marker']({repo!r},'gitnexus','fast')
"""

    def publish(db, native):
        child = subprocess.Popen(
            [sys.executable, "-I", "-c", code],
            env=dict(os.environ),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        children.append(child)
        deadline = time.monotonic() + 10
        while not marker.exists():
            assert child.poll() is None and time.monotonic() < deadline
            time.sleep(0.01)
        time.sleep(0.15)  # DB timeout is20ms; absence of the shared barrier would let it spool.
        assert child.poll() is None
        assert not list(queue.marker_dir().glob(".spool-*"))
        return original(db, native)

    monkeypatch.setattr(queue._recovery, "complete_cutover", publish)
    try:
        assert queue.strict_cutover()["state"] == "converted"
        output, error = children[0].communicate(timeout=30)
        assert children[0].returncode == 0, error.decode()
        rows = queue.list_markers()
        assert len(rows) == 1 and rows[0]["repo_path"] == repo and rows[0]["attempts"] == 0
    finally:
        for child in children:
            if child.poll() is None:
                child.terminate()
                child.wait(timeout=10)


def test_native_control_spool_is_drained_only_after_schema5_without_settlement(
    queue, tmp_path, monkeypatch
):
    from tests.test_scripts.test_index_marker_control import _closure
    from tests.test_scripts.test_index_marker_execution import _reservation
    from tests.test_scripts.test_index_marker_safety_schema import _claim, _reserve

    claimed = _claim(queue, tmp_path)
    reservation = _reservation(claimed)
    _reserve(queue, claimed, reservation)
    with closing(queue._connect()) as db, queue._transaction(db):
        queue._native.cancel(db, claimed["context"], queue._legs)
    closure = _closure(queue, reservation)
    item = queue._native.event(claimed["context"], "control-closure", closure, 1, queue._proof)
    path = queue.marker_dir() / (
        ".execution-spool-"
        + claimed["hash"]
        + "-"
        + claimed["claim_id"]
        + "-"
        + "e" * 32
        + ".spool"
    )
    path.write_bytes(queue._native.encode(item))
    seen = []
    original = queue._native.drain

    def observed(directory, db, *args, **kwargs):
        seen.append(db.execute("PRAGMA user_version").fetchone()[0])
        assert seen[-1] == 5
        return original(directory, db, *args, **kwargs)

    monkeypatch.setattr(queue._native, "drain", observed)
    monkeypatch.setattr(
        queue._native,
        "apply",
        lambda *a, **k: pytest.fail("metadata cutover cannot settle native work"),
    )
    assert queue.strict_cutover()["state"] == "converted"
    assert seen and not path.exists()
    with closing(queue._connect()) as db:
        row = dict(
            db.execute(
                "SELECT * FROM executions WHERE execution_seq=?",
                (claimed["context"]["execution_seq"],),
            ).fetchone()
        )
        assert json.loads(row["control_closure"])["data"] == closure
        assert row["typed_applied_state"] is None and row["typed_charged_attempts"] is None
        assert (
            db.execute(
                "SELECT execution_seq FROM inflight WHERE hash=?", (claimed["hash"],)
            ).fetchone()[0]
            == row["execution_seq"]
        )
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_completed_metadata_without_structural_schema_is_never_positive(queue, monkeypatch):
    queue.strict_cutover()
    with closing(sqlite3.connect(queue.database_path(), isolation_level=None)) as db:
        db.execute("ALTER TABLE provider_state DROP COLUMN accepted_evidence_reference")
    before = queue.database_path().read_bytes()
    assert queue.main(["automatic-ready"]) == 2
    with pytest.raises(RuntimeError, match="incomplete provider safety schema"):
        queue.strict_cutover()
    assert queue.database_path().read_bytes() == before


def test_inprocess_positive_readiness_exit_and_closed_completion(queue):
    assert queue.main(["automatic-ready"]) == 10
    assert queue.strict_cutover()["state"] == "converted"
    assert queue.main(["automatic-ready"]) == 0
    with closing(queue._connect()) as db:
        row = db.execute(
            "SELECT value FROM queue_meta WHERE key='strict_cutover_completion'"
        ).fetchone()
        assert row is not None and json.loads(row[0]) == dict(
            version=1, schema_version=5, protocol=3
        )
