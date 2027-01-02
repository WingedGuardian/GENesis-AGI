from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path

import aiosqlite
import pytest

from genesis.db import integrity
from tests.conftest import require_access_denied


@pytest.fixture(autouse=True)
def isolated_genesis_home(tmp_path, monkeypatch):
    home = tmp_path / "genesis-home"
    monkeypatch.setattr(integrity, "genesis_home", lambda: home)
    return home


def _healthy_db(path) -> None:
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE sample (id INTEGER PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO sample(value) VALUES ('ok')")


def test_healthy_same_inode_remains_quarantined(tmp_path):
    db = tmp_path / "healthy.db"
    _healthy_db(db)
    marker = integrity.quarantine_path()
    marker.parent.mkdir(parents=True)
    stat = db.stat()
    marker.write_text(
        json.dumps(
            {
                "db_path": str(db.resolve()),
                "st_dev": stat.st_dev,
                "st_ino": stat.st_ino,
            }
        )
    )

    with pytest.raises(integrity.DatabaseIntegrityError):
        integrity.require_healthy_database(db, source="test")
    assert marker.exists()


def test_corrupt_database_is_quarantined_and_refused(tmp_path):
    db = tmp_path / "corrupt.db"
    db.write_bytes(b"not a sqlite database")

    with pytest.raises(integrity.DatabaseIntegrityError):
        integrity.require_healthy_database(db, source="test")

    assert integrity.database_is_quarantined(db)
    with pytest.raises(integrity.DatabaseIntegrityError):
        integrity.assert_not_quarantined(db)
    marker = json.loads(integrity.quarantine_path().read_text())
    assert marker["source"] == "test"
    assert marker["st_ino"] == db.stat().st_ino


@pytest.mark.asyncio
async def test_existing_serialized_connection_stops_after_quarantine(tmp_path):
    from genesis.db.connection import get_db

    db_path = tmp_path / "live.db"
    db = await get_db(db_path)
    try:
        await db.execute("CREATE TABLE sample (id INTEGER PRIMARY KEY)")
        await db.commit()
        integrity.quarantine_database(
            db_path, source="test", detail="detected after connection opened"
        )

        with pytest.raises(integrity.DatabaseIntegrityError):
            await db.execute("INSERT INTO sample VALUES (1)")
        with pytest.raises(integrity.DatabaseIntegrityError):
            await db.commit()
    finally:
        await db.close()


def test_atomic_replacement_makes_old_quarantine_stale(tmp_path):
    db = tmp_path / "genesis.db"
    db.write_bytes(b"broken")
    with pytest.raises(integrity.DatabaseIntegrityError):
        integrity.require_healthy_database(db, source="test")
    old_inode = db.stat().st_ino

    replacement = tmp_path / "replacement.db"
    _healthy_db(replacement)
    os.replace(replacement, db)

    assert db.stat().st_ino != old_inode
    assert not integrity.database_is_quarantined(db)
    integrity.require_healthy_database(db, source="startup")
    assert not integrity.quarantine_path().exists()


def test_missing_database_named_by_marker_stays_quarantined(tmp_path):
    db = tmp_path / "missing.db"
    marker = integrity.quarantine_path()
    marker.parent.mkdir(parents=True)
    marker.write_text(json.dumps({"db_path": str(db.resolve()), "st_dev": 1, "st_ino": 2}))

    assert integrity.database_is_quarantined(db)


def test_malformed_marker_fails_closed(tmp_path, caplog):
    db = tmp_path / "healthy.db"
    _healthy_db(db)
    marker = integrity.quarantine_path()
    marker.parent.mkdir(parents=True)
    marker.write_text("not-json")

    assert integrity.database_is_quarantined(db)
    with pytest.raises(integrity.DatabaseIntegrityError):
        integrity.assert_not_quarantined(db)
    assert "unreadable" in caplog.text


def test_stale_failed_check_cannot_quarantine_replacement(tmp_path, monkeypatch):
    """A failure result is evidence about one inode, never its replacement."""
    db = tmp_path / "genesis.db"
    db.write_bytes(b"broken")
    checked = integrity._fingerprint(db)

    replacement = tmp_path / "replacement.db"
    _healthy_db(replacement)

    def stale_failure(path):
        os.replace(replacement, path)
        return integrity.IntegrityResult(
            False,
            "failure on the old inode",
            checked_fingerprint=checked,
        )

    monkeypatch.setattr(integrity, "quick_check", stale_failure)
    with pytest.raises(integrity.DatabaseIntegrityError):
        integrity.require_healthy_database(db, source="race-test")

    assert not integrity.quarantine_path().exists()
    assert integrity.quick_check is stale_failure


def test_quick_check_retries_inode_churn_without_binding_stale_result(tmp_path, monkeypatch):
    db = tmp_path / "genesis.db"
    _healthy_db(db)
    real_connect = sqlite3.connect

    class ChurningConnection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, _sql):
            replacement = tmp_path / "next.db"
            with real_connect(replacement) as conn:
                conn.execute("CREATE TABLE sample(id INTEGER PRIMARY KEY)")
            os.replace(replacement, db)
            return type("Rows", (), {"fetchall": lambda self: [("ok",)]})()

    monkeypatch.setattr(integrity.sqlite3, "connect", lambda *_a, **_kw: ChurningConnection())
    result = integrity.quick_check(db)
    monkeypatch.setattr(integrity.sqlite3, "connect", real_connect)

    assert result.healthy is False
    assert result.checked_fingerprint is None
    assert "identity changed repeatedly" in result.detail


def test_indeterminate_check_never_quarantines_current_inode(tmp_path, monkeypatch):
    db = tmp_path / "genesis.db"
    _healthy_db(db)
    monkeypatch.setattr(
        integrity,
        "quick_check",
        lambda _path: integrity.IntegrityResult(False, "identity unstable"),
    )

    with pytest.raises(integrity.DatabaseIntegrityError):
        integrity.require_healthy_database(db, source="race-test")

    assert not integrity.quarantine_path().exists()


def test_operational_sqlite_error_is_indeterminate_and_never_quarantines(tmp_path, monkeypatch):
    db = tmp_path / "genesis.db"
    _healthy_db(db)

    def locked(*_args, **_kwargs):
        exc = sqlite3.OperationalError("database is locked")
        exc.sqlite_errorcode = sqlite3.SQLITE_BUSY
        exc.sqlite_errorname = "SQLITE_BUSY"
        raise exc

    monkeypatch.setattr(integrity.sqlite3, "connect", locked)
    result = integrity.quick_check(db)

    assert result.healthy is False
    assert result.checked_fingerprint is None
    assert "SQLITE_BUSY" in result.detail
    with pytest.raises(integrity.DatabaseIntegrityError):
        integrity.require_healthy_database(db, source="busy-test")
    assert not integrity.quarantine_path().exists()


def test_explicit_extended_corruption_error_remains_quarantinable(tmp_path, monkeypatch):
    db = tmp_path / "genesis.db"
    _healthy_db(db)

    def corrupt(*_args, **_kwargs):
        exc = sqlite3.DatabaseError("database disk image is malformed")
        exc.sqlite_errorcode = sqlite3.SQLITE_CORRUPT | (3 << 8)
        exc.sqlite_errorname = "SQLITE_CORRUPT_INDEX"
        raise exc

    monkeypatch.setattr(integrity.sqlite3, "connect", corrupt)
    with pytest.raises(integrity.DatabaseIntegrityError):
        integrity.require_healthy_database(db, source="corrupt-test")

    assert integrity.database_is_quarantined(db)


def test_quick_check_with_no_result_is_indeterminate(tmp_path, monkeypatch):
    db = tmp_path / "genesis.db"
    _healthy_db(db)

    class EmptyResultConnection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, _sql):
            return type("Rows", (), {"fetchall": lambda self: []})()

    monkeypatch.setattr(
        integrity.sqlite3, "connect", lambda *_args, **_kwargs: EmptyResultConnection()
    )
    result = integrity.quick_check(db)

    assert result.healthy is False
    assert result.checked_fingerprint is None
    assert result.detail == "quick_check returned no rows"


def test_clear_cannot_unlink_marker_replaced_while_waiting_for_lock(tmp_path, monkeypatch):
    """Clear re-reads under the mutation lock and preserves a newer marker."""
    db = tmp_path / "genesis.db"
    _healthy_db(db)
    marker = integrity.quarantine_path()
    marker.parent.mkdir(parents=True)
    old = {"db_path": str(db.resolve()), "st_dev": 1, "st_ino": 2, "source": "old"}
    newer = {
        **integrity._fingerprint(db),
        "source": "new",
        "detail": "new failure",
    }
    marker.write_text(json.dumps(old))

    original_lock = integrity._quarantine_mutation_lock

    @integrity.contextlib.contextmanager
    def replace_before_lock():
        marker.write_text(json.dumps(newer))
        with original_lock():
            yield

    monkeypatch.setattr(integrity, "_quarantine_mutation_lock", replace_before_lock)
    integrity._clear_quarantine_for(db)

    assert json.loads(marker.read_text())["source"] == "new"


def test_connect_sqlite_rw_refuses_quarantined_database(tmp_path):
    from genesis.db.connection import connect_sqlite_rw

    db = tmp_path / "genesis.db"
    _healthy_db(db)
    integrity.quarantine_database(db, source="test", detail="known bad")

    with pytest.raises(integrity.DatabaseIntegrityError):
        connect_sqlite_rw(db)


@pytest.mark.asyncio
async def test_connect_aiosqlite_rw_preserves_await_and_context_manager(tmp_path):
    from genesis.db.connection import connect_aiosqlite_rw

    db = tmp_path / "genesis.db"
    async with connect_aiosqlite_rw(db) as conn:
        await conn.execute("CREATE TABLE sample(id INTEGER PRIMARY KEY)")
        await conn.commit()

    assert Path(db).exists()


@pytest.mark.parametrize("existing_only", [False, True])
def test_connect_aiosqlite_rw_refuses_before_returning_connector(tmp_path, existing_only):
    from genesis.db.connection import connect_aiosqlite_rw

    db = tmp_path / "genesis.db"
    _healthy_db(db)
    integrity.quarantine_database(db, source="test", detail="known bad")

    with pytest.raises(integrity.DatabaseIntegrityError):
        connect_aiosqlite_rw(db, existing_only=existing_only)


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_only", [False, True])
async def test_connect_aiosqlite_rw_rechecks_when_delayed_await(tmp_path, existing_only):
    from genesis.db.connection import connect_aiosqlite_rw

    db = tmp_path / "genesis.db"
    _healthy_db(db)
    pending = connect_aiosqlite_rw(db, existing_only=existing_only)
    integrity.quarantine_database(db, source="test", detail="became bad before await")

    with pytest.raises(integrity.DatabaseIntegrityError):
        await pending


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_only", [False, True])
async def test_connect_aiosqlite_rw_rechecks_on_context_entry(tmp_path, existing_only):
    from genesis.db.connection import connect_aiosqlite_rw

    db = tmp_path / "genesis.db"
    _healthy_db(db)
    pending = connect_aiosqlite_rw(db, existing_only=existing_only)
    integrity.quarantine_database(db, source="test", detail="became bad before entry")

    with pytest.raises(integrity.DatabaseIntegrityError):
        async with pending:
            pytest.fail("quarantined database was opened")


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_only", [False, True])
async def test_connect_aiosqlite_rw_closes_if_quarantined_during_open(tmp_path, monkeypatch, existing_only):
    from genesis.db.connection import connect_aiosqlite_rw

    db = tmp_path / "genesis.db"
    _healthy_db(db)
    real_connect = aiosqlite.connect
    opened: list[aiosqlite.Connection] = []

    class QuarantineAfterOpen:
        def __init__(self, connector):
            self._connector = connector

        def __await__(self):
            async def open_then_quarantine():
                connection = await self._connector
                opened.append(connection)
                integrity.quarantine_database(db, source="test", detail="became bad during open")
                return connection

            return open_then_quarantine().__await__()

    monkeypatch.setattr(
        aiosqlite,
        "connect",
        lambda *args, **kwargs: QuarantineAfterOpen(real_connect(*args, **kwargs)),
    )

    with pytest.raises(integrity.DatabaseIntegrityError):
        await connect_aiosqlite_rw(db, existing_only=existing_only)

    assert opened and opened[0]._connection is None


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_only", [False, True])
async def test_connect_aiosqlite_rw_preserves_guard_error_if_cleanup_fails(tmp_path, monkeypatch, existing_only):
    from genesis.db.connection import connect_aiosqlite_rw

    db = tmp_path / "genesis.db"
    _healthy_db(db)

    class FakeConnection:
        async def close(self):
            raise RuntimeError("close failed")

    class QuarantineDuringOpen:
        def __await__(self):
            async def open_then_quarantine():
                integrity.quarantine_database(db, source="test", detail="became bad during open")
                return FakeConnection()

            return open_then_quarantine().__await__()

    monkeypatch.setattr(aiosqlite, "connect", lambda *_args, **_kwargs: QuarantineDuringOpen())

    with pytest.raises(integrity.DatabaseIntegrityError) as raised:
        await connect_aiosqlite_rw(db, existing_only=existing_only)

    assert any("close failed" in note for note in raised.value.__notes__)


@pytest.mark.asyncio
async def test_an_owned_open_refused_after_opening_joins_the_worker(tmp_path, monkeypatch):
    from genesis.db import connection

    db = tmp_path / "genesis.db"
    _healthy_db(db)
    real_connect = aiosqlite.connect
    joined = []
    real_drain = connection.drain_connection_worker

    async def record(conn):
        joined.append(conn)
        await real_drain(conn)

    class QuarantineAfterOpen:
        def __init__(self, connector):
            self._connector = connector

        def __await__(self):
            async def open_then_quarantine():
                opened = await self._connector
                integrity.quarantine_database(db, source="test", detail="became bad during open")
                return opened

            return open_then_quarantine().__await__()

    monkeypatch.setattr(connection, "drain_connection_worker", record)
    monkeypatch.setattr(
        aiosqlite, "connect", lambda *a, **k: QuarantineAfterOpen(real_connect(*a, **k))
    )
    with pytest.raises(integrity.DatabaseIntegrityError):
        await connection.connect_aiosqlite_rw(db, existing_only=True, owned=True)
    assert len(joined) == 1


@pytest.mark.asyncio
async def test_an_owned_open_reports_a_failed_cleanup(tmp_path, monkeypatch):
    from genesis.db.connection import ConnectionCleanupError, connect_aiosqlite_rw

    db = tmp_path / "genesis.db"
    _healthy_db(db)

    class FakeConnection:
        async def close(self):
            raise RuntimeError("close failed")

    class QuarantineDuringOpen:
        def __await__(self):
            async def open_then_quarantine():
                integrity.quarantine_database(db, source="test", detail="became bad during open")
                return FakeConnection()

            return open_then_quarantine().__await__()

    monkeypatch.setattr(aiosqlite, "connect", lambda *_a, **_k: QuarantineDuringOpen())
    with pytest.raises(ConnectionCleanupError) as raised:
        await connect_aiosqlite_rw(db, existing_only=True, owned=True)
    assert isinstance(raised.value.__cause__, integrity.DatabaseIntegrityError)


@pytest.mark.asyncio
@pytest.mark.parametrize("context_api", [False, True])
async def test_existing_only_connector_never_creates_missing_db(tmp_path, context_api):
    from genesis.db.connection import connect_aiosqlite_rw

    db = tmp_path / "missing.db"
    connector = connect_aiosqlite_rw(db, existing_only=True)
    with pytest.raises(sqlite3.OperationalError, match="unable to open"):
        if context_api:
            async with connector:
                pytest.fail("missing database was opened")
        else:
            await connector
    assert not db.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("context_api", [False, True])
async def test_existing_only_connector_literal_filename_and_writes(tmp_path, context_api):
    from genesis.db.connection import connect_aiosqlite_rw

    db = tmp_path / "literal ?#%雪.db"
    _healthy_db(db)
    connector = connect_aiosqlite_rw(db, existing_only=True, uri=True, timeout=0.5)
    if context_api:
        async with connector as conn:
            await conn.execute("INSERT INTO sample(value) VALUES ('written')")
            await conn.commit()
    else:
        conn = await connector
        try:
            await conn.execute("INSERT INTO sample(value) VALUES ('written')")
            await conn.commit()
        finally:
            await conn.close()
    with sqlite3.connect(db) as reader:
        assert reader.execute("SELECT value FROM sample ORDER BY id").fetchall() == [
            ("ok",), ("written",),
        ]
    assert list(tmp_path.glob("*.db")) == [db]


def test_existing_only_connector_rejects_disabled_uri(tmp_path):
    from genesis.db.connection import connect_aiosqlite_rw

    with pytest.raises(ValueError, match="uri"):
        connect_aiosqlite_rw(tmp_path / "missing.db", existing_only=True, uri=False)
    assert not (tmp_path / "missing.db").exists()


@pytest.mark.asyncio
async def test_existing_only_connector_refuses_disappearance_before_delayed_await(tmp_path):
    from genesis.db.connection import connect_aiosqlite_rw

    db = tmp_path / "vanishing.db"
    _healthy_db(db)
    connector = connect_aiosqlite_rw(db, existing_only=True)
    db.rename(tmp_path / "preserved.db")
    with pytest.raises(sqlite3.OperationalError, match="unable to open"):
        await connector
    assert not db.exists()


@pytest.mark.asyncio
async def test_default_connector_await_still_creates_database(tmp_path):
    from genesis.db.connection import connect_aiosqlite_rw

    db = tmp_path / "created.db"
    conn = await connect_aiosqlite_rw(db, timeout=0.5, uri=False)
    try:
        await conn.execute("CREATE TABLE sample(id INTEGER PRIMARY KEY)")
        await conn.commit()
    finally:
        await conn.close()
    assert db.is_file()


def test_a_marker_that_cannot_be_reached_fails_closed(tmp_path, isolated_genesis_home):
    """A marker behind a directory that cannot be searched is an unreadable marker,
    not an absent one. From Python 3.14 Path.exists() answers False here."""
    db = tmp_path / "held.db"
    _healthy_db(db)
    integrity.quarantine_database(db, source="test", detail="test")
    isolated_genesis_home.chmod(0)
    try:
        require_access_denied(isolated_genesis_home)
        assert integrity.database_is_quarantined(db) is True
    finally:
        isolated_genesis_home.chmod(0o700)


@pytest.mark.parametrize("layout", ["no directory", "home is a file"])
def test_a_marker_that_cannot_exist_is_absent(tmp_path, isolated_genesis_home, layout):
    db = tmp_path / "plain.db"
    _healthy_db(db)
    if layout == "home is a file":
        isolated_genesis_home.write_text("not a directory")
    assert integrity.database_is_quarantined(db) is False


# ── startup progress callback (#5988) ────────────────────────────────────────
def _busy_db(path) -> None:
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
        conn.execute("CREATE INDEX tv ON t(v)")
        conn.executemany("INSERT INTO t(v) VALUES (?)", ((f"row-{i}",) for i in range(5000)))


def test_progress_callback_is_called_with_a_step_count(tmp_path):
    db = tmp_path / "busy.db"
    _busy_db(db)
    seen: list[int] = []
    result = integrity.quick_check(db, progress=seen.append)
    assert result.healthy
    # Throttled to one report per 10 s, so a quick check reports exactly once.
    assert len(seen) == 1 and seen[0] >= 1


def test_a_raising_progress_writer_never_fails_the_check(tmp_path):
    db = tmp_path / "busy.db"
    _busy_db(db)

    def boom(_steps):
        raise OSError("disk full")

    result = integrity.require_healthy_database(db, source="test", progress=boom)
    assert result.healthy


def test_a_set_stop_flag_stops_progress_writes(tmp_path):
    import threading

    db = tmp_path / "busy.db"
    _busy_db(db)
    stop = threading.Event()
    stop.set()
    seen: list[int] = []
    assert integrity.quick_check(db, progress=seen.append, stop=stop).healthy
    assert seen == []


def test_the_cli_path_writes_no_startup_progress(tmp_path, monkeypatch, capsys):
    from genesis.util import startup_progress

    monkeypatch.setenv("GENESIS_HOME", str(tmp_path / "home"))
    db = tmp_path / "busy.db"
    _busy_db(db)
    assert integrity._main(["check", str(db)]) == 0
    assert not startup_progress.path().exists()


# ── The last passing check (read by the deferred-check docs and operators) ────


def test_a_passing_check_records_when_and_who(tmp_path):
    db = tmp_path / "ok.db"
    _healthy_db(db)
    integrity.require_healthy_database(db, source="backup")
    rec = json.loads(integrity.last_ok_path().read_text())
    assert rec["source"] == "backup"
    assert rec["db_path"] == str(db.resolve())
    assert rec["at"].endswith("+00:00")


def test_a_missing_database_records_no_pass(tmp_path):
    integrity.require_healthy_database(tmp_path / "absent.db", source="cli")
    assert not integrity.last_ok_path().exists()


def test_a_failed_check_records_no_pass(tmp_path):
    db = tmp_path / "bad.db"
    db.write_bytes(b"not a database" * 200)
    with pytest.raises(integrity.DatabaseIntegrityError):
        integrity.require_healthy_database(db, source="cli")
    assert not integrity.last_ok_path().exists()


def test_a_failed_pass_record_never_fails_the_check(tmp_path, monkeypatch):
    db = tmp_path / "ok.db"
    _healthy_db(db)

    def boom(*a, **k):
        raise OSError("read-only home")

    monkeypatch.setattr("genesis.util.atomic.atomic_write_text", boom)
    assert integrity.require_healthy_database(db, source="cli").healthy


# ── Corruption proven, but the quarantine marker cannot be written ────────────


def test_corruption_whose_marker_cannot_be_written_is_corrupt_unmarked(
    tmp_path, isolated_genesis_home, capsys,
):
    db = tmp_path / "corrupt.db"
    db.write_bytes(b"not a sqlite database")
    # A directory where the marker's lock file goes: the marker write raises.
    integrity.quarantine_path().with_suffix(".lock").mkdir(parents=True)
    assert integrity._main(["check", str(db), "--quarantine-on-failure"]) == 3
    assert capsys.readouterr().out.startswith("CORRUPT-UNMARKED: ")
    assert not integrity.quarantine_path().exists()


def test_a_marker_refused_for_a_changed_identity_stays_indeterminate(
    tmp_path, monkeypatch, capsys,
):
    db = tmp_path / "genesis.db"
    db.write_bytes(b"broken")
    checked = integrity._fingerprint(db)
    replacement = tmp_path / "replacement.db"
    _healthy_db(replacement)

    def stale_failure(path):
        os.replace(replacement, path)
        return integrity.IntegrityResult(False, "failure on the old inode", checked_fingerprint=checked)

    monkeypatch.setattr(integrity, "quick_check", stale_failure)
    with pytest.raises(integrity.DatabaseIntegrityError) as raised:
        integrity.require_healthy_database(db, source="race-test")
    assert type(raised.value) is integrity.DatabaseIntegrityError
    _healthy_db(replacement)
    assert integrity._main(["check", str(db), "--quarantine-on-failure"]) == 2
    assert capsys.readouterr().out.startswith("UNHEALTHY: ")
    assert not integrity.quarantine_path().exists()


# ── The deferred check binds its verdict to the file the server opened ────────


def _identity(path) -> tuple[int, int]:
    st = os.stat(path)
    return st.st_dev, st.st_ino


def test_the_expected_file_passes_and_records_its_pass(tmp_path):
    db = tmp_path / "ok.db"
    _healthy_db(db)
    result = integrity.require_healthy_database(
        db, source="runtime-background", expected_identity=_identity(db)
    )
    assert result.healthy and not result.missing
    assert integrity.last_ok_path().exists()


def test_a_missing_expected_file_is_not_new(tmp_path):
    with pytest.raises(integrity.DatabaseIntegrityError, match="does not exist"):
        integrity.require_healthy_database(
            tmp_path / "absent.db", source="runtime-background", expected_identity=(1, 2)
        )
    assert not integrity.last_ok_path().exists()


def test_another_healthy_file_is_never_reported_ok(tmp_path):
    served = tmp_path / "served.db"
    _healthy_db(served)
    other = tmp_path / "other.db"
    _healthy_db(other)
    with pytest.raises(integrity.DatabaseIntegrityError, match="not the file"):
        integrity.require_healthy_database(
            other, source="runtime-background", expected_identity=_identity(served)
        )
    assert not integrity.last_ok_path().exists()


def test_another_corrupt_file_is_never_quarantined(tmp_path):
    served = tmp_path / "served.db"
    _healthy_db(served)
    other = tmp_path / "other.db"
    other.write_bytes(b"not a sqlite database" * 200)
    with pytest.raises(integrity.DatabaseIntegrityError, match="not the file") as raised:
        integrity.require_healthy_database(
            other, source="runtime-background", expected_identity=_identity(served)
        )
    assert type(raised.value) is integrity.DatabaseIntegrityError
    assert not integrity.quarantine_path().exists()


def test_the_cli_takes_the_identity_as_dev_colon_ino(tmp_path, capsys):
    db = tmp_path / "ok.db"
    _healthy_db(db)
    dev, ino = _identity(db)
    assert integrity._main(["check", str(db), "--expect-identity", f"{dev}:{ino}"]) == 0
    assert capsys.readouterr().out.strip() == "OK"
    assert integrity._main(["check", str(db), "--expect-identity", f"{dev}:{ino + 1}"]) == 2
    assert capsys.readouterr().out.startswith("UNHEALTHY: ")


# ── The weekly integrity_check (#6191, spec D-5, AM-2) ───────────────────────


def _index_swapped_db(path) -> None:
    """A file whose two indexes have each other's pages, so their entries no longer
    match the table. integrity_check finds that; quick_check does not look."""
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, a TEXT, b TEXT)")
        conn.executemany(
            "INSERT INTO t(a, b) VALUES (?, ?)", [(f"a{i}", f"b{999 - i}") for i in range(200)]
        )
        conn.execute("CREATE INDEX ia ON t(a)")
        conn.execute("CREATE INDEX ib ON t(b)")
        ra = conn.execute("SELECT rootpage FROM sqlite_schema WHERE name = 'ia'").fetchone()[0]
        rb = conn.execute("SELECT rootpage FROM sqlite_schema WHERE name = 'ib'").fetchone()[0]
        conn.execute("PRAGMA writable_schema = ON")
        conn.execute("UPDATE sqlite_schema SET rootpage = ? WHERE name = 'ia'", (rb,))
        conn.execute("UPDATE sqlite_schema SET rootpage = ? WHERE name = 'ib'", (ra,))


def _large_db(path, rows: int = 20_000) -> None:
    """Big enough that integrity_check runs its progress handler many times."""
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, a TEXT)")
        conn.executemany("INSERT INTO t(a) VALUES (?)", [(f"v{i:06d}",) for i in range(rows)])
        conn.execute("CREATE INDEX ia ON t(a)")


def test_integrity_check_passes_a_healthy_file(tmp_path):
    db = tmp_path / "genesis.db"
    _healthy_db(db)
    result = integrity.integrity_check(db, stop=threading.Event())
    assert result.healthy is True and result.detail == "ok"
    assert result.checked_fingerprint is not None


def test_integrity_check_finds_an_index_quick_check_does_not_read(tmp_path):
    db = tmp_path / "genesis.db"
    _index_swapped_db(db)
    # Guard the fixture: the damage is one only the full check reads.
    assert integrity.quick_check(db).healthy is True
    result = integrity.integrity_check(db, stop=threading.Event())
    assert result.healthy is False
    assert "index" in result.detail
    assert result.checked_fingerprint is not None  # a checked verdict: it alarms
    assert not integrity.quarantine_path().exists()  # and it never quarantines


def test_an_empty_integrity_check_result_is_a_checked_verdict(tmp_path, monkeypatch):
    db = tmp_path / "genesis.db"
    _healthy_db(db)

    class EmptyResultConnection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def set_progress_handler(self, *_args):
            pass

        def execute(self, _sql):
            return type("Rows", (), {"fetchall": lambda self: []})()

    monkeypatch.setattr(
        integrity.sqlite3, "connect", lambda *_args, **_kwargs: EmptyResultConnection()
    )
    result = integrity.integrity_check(db, stop=threading.Event())
    assert result.healthy is False
    assert result.detail == "integrity_check returned no rows"
    assert result.checked_fingerprint is not None
    # quick_check keeps its own handling of an empty result.
    assert integrity.quick_check(db).checked_fingerprint is None


def test_a_scan_past_its_time_limit_is_stopped(tmp_path, monkeypatch):
    db = tmp_path / "genesis.db"
    _large_db(db)
    calls = []
    real = integrity._stopping_handler

    def counted(*args):
        handler = real(*args)

        def wrapped() -> int:
            calls.append(1)
            return handler()

        return wrapped

    monkeypatch.setattr(integrity, "_stopping_handler", counted)
    result = integrity.integrity_check(db, stop=threading.Event(), max_seconds=0)
    # SQLite abandons the statement on the handler's first non-zero answer; a scan
    # that only noted the deadline would run on and call it again and again.
    assert len(calls) == 1, f"the scan ran on past its limit ({len(calls)} handler calls)"
    assert result.healthy is False
    assert result.detail == "stopped after 0 min"
    assert result.checked_fingerprint is None  # not evidence of corruption
    assert integrity._stopped_after(1800) == "stopped after 30 min"


def test_a_stop_set_before_the_scan_returns_at_once(tmp_path, monkeypatch):
    db = tmp_path / "genesis.db"
    _healthy_db(db)
    stop = threading.Event()
    stop.set()
    opened = []
    real_connect = integrity.sqlite3.connect
    monkeypatch.setattr(
        integrity.sqlite3, "connect", lambda *a, **k: opened.append(a) or real_connect(*a, **k)
    )
    result = integrity.integrity_check(db, stop=stop)
    assert result.detail == "integrity_check interrupted (shutdown)"
    assert result.healthy is False and result.checked_fingerprint is None
    assert opened == []


def test_a_stop_set_during_the_scan_interrupts_it(tmp_path, monkeypatch):
    db = tmp_path / "genesis.db"
    _large_db(db)
    stop = threading.Event()
    calls = []
    real = integrity._stopping_handler

    def stop_on_first_call(*args):
        handler = real(*args)

        def wrapped() -> int:
            calls.append(1)
            stop.set()
            return handler()

        return wrapped

    monkeypatch.setattr(integrity, "_stopping_handler", stop_on_first_call)
    start = time.monotonic()
    result = integrity.integrity_check(db, stop=stop)
    assert calls, "the scan never reached its progress handler: the fixture is too small"
    assert result.detail == "integrity_check interrupted (shutdown)"
    assert result.checked_fingerprint is None
    assert time.monotonic() - start < 5


def test_only_the_two_known_pragmas_run(tmp_path):
    db = tmp_path / "genesis.db"
    _healthy_db(db)
    with pytest.raises(ValueError):
        integrity._check_stable_identity(db, None, "writable_schema = ON")
