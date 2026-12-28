from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from genesis.db.integrity import DatabaseIntegrityError
from genesis.runtime import _capabilities
from genesis.runtime.init import db as db_init
from genesis.util import startup_progress


@pytest.fixture(autouse=True)
def _isolated_progress(tmp_path, monkeypatch):
    """Every test here runs init(): keep its progress record in tmp_path."""
    monkeypatch.setenv("GENESIS_HOME", str(tmp_path))
    monkeypatch.setenv("INVOCATION_ID", "inv-test")
    monkeypatch.setattr(startup_progress, "_retired", False)
    yield
    task = getattr(db_init, "_post_check_refresher", None)
    if task is not None:
        task.cancel()
    db_init._post_check_refresher = None


@pytest.mark.asyncio
async def test_integrity_failure_prevents_init_and_migrations():
    runtime = MagicMock()
    runtime._db = None

    with (
        patch(
            "genesis.db.integrity.require_healthy_database",
            side_effect=DatabaseIntegrityError("malformed"),
        ),
        patch("genesis.db.connection.init_db", new_callable=AsyncMock) as init_db,
        patch("genesis.db.migrations.runner.MigrationRunner") as runner,
        pytest.raises(DatabaseIntegrityError),
    ):
        await db_init.init(runtime)

    assert runtime._db is None
    init_db.assert_not_awaited()
    runner.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["healthy", "corrupt"])
async def test_startup_integrity_check_logs_how_long_it_took(outcome, caplog):
    # The check reads the whole database before anything else is logged, so
    # without this line a slow disk shows up only as a silent gap at startup.
    runtime = MagicMock()
    runtime._db = None
    clock = iter([100.0, 372.5])
    side_effect = DatabaseIntegrityError("malformed") if outcome == "corrupt" else None

    with (
        patch("genesis.runtime.init.db.time", SimpleNamespace(monotonic=lambda: next(clock))),
        patch("genesis.db.integrity.require_healthy_database", side_effect=side_effect),
        # Stop right after the check: init() logs a sqlite3.Error and returns.
        patch(
            "genesis.db.connection.init_db",
            new_callable=AsyncMock,
            side_effect=sqlite3.Error("stop after the check"),
        ),
        caplog.at_level("INFO", logger="genesis.runtime"),
    ):
        if outcome == "corrupt":
            with pytest.raises(DatabaseIntegrityError):
                await db_init.init(runtime)
        else:
            await db_init.init(runtime)

    lines = [r.getMessage() for r in caplog.records if "integrity check" in r.getMessage()]
    assert lines == [
        f"Startup database integrity check took 272.5s (SQLite {sqlite3.sqlite_version})"
    ]


# ── startup progress (#5988) ──────────────────────────────────────────────────
def _stop_after_check():
    return patch(
        "genesis.db.connection.init_db",
        new_callable=AsyncMock,
        side_effect=sqlite3.Error("stop after the check"),
    )


@pytest.mark.asyncio
async def test_a_passing_check_reports_progress_then_leaves_post_check():
    seen = {}

    def fake_check(path, *, source, progress, stop):
        progress(5)
        seen["during"] = startup_progress.read_live("inv-test")
        seen["stop"] = stop
        return MagicMock()

    runner = MagicMock()
    runner.return_value.run_pending = AsyncMock(return_value=[])
    with (
        patch("genesis.db.integrity.require_healthy_database", side_effect=fake_check),
        patch("genesis.db.connection.init_db", new_callable=AsyncMock),
        patch("genesis.db.migrations.runner.MigrationRunner", runner),
    ):
        await db_init.init(MagicMock())

    assert (seen["during"]["phase"], seen["during"]["steps"]) == ("db_integrity_check", 5)
    assert seen["stop"].is_set()
    after = startup_progress.read_live("inv-test")
    assert (after["phase"], after["steps"]) == ("post_check", 5)
    assert db_init._post_check_refresher.get_name() == "startup-progress-post-check"


@pytest.mark.asyncio
async def test_a_failed_check_clears_the_record_and_stops_writes():
    seen = {}

    def fake_check(path, *, source, progress, stop):
        seen["stop"] = stop
        raise DatabaseIntegrityError("malformed")

    with (
        patch("genesis.db.integrity.require_healthy_database", side_effect=fake_check),
        pytest.raises(DatabaseIntegrityError),
    ):
        await db_init.init(MagicMock())

    assert seen["stop"].is_set()
    assert not startup_progress.path().exists()
    assert startup_progress.write("db_integrity_check", 9) is False


@pytest.mark.asyncio
async def test_a_db_init_failure_after_the_check_clears_the_record():
    with (
        patch("genesis.db.integrity.require_healthy_database", return_value=MagicMock()),
        _stop_after_check(),
    ):
        await db_init.init(MagicMock())
    assert not startup_progress.path().exists()


@pytest.mark.asyncio
async def test_no_record_outside_a_systemd_service(monkeypatch):
    monkeypatch.delenv("INVOCATION_ID")
    with (
        patch("genesis.db.integrity.require_healthy_database", return_value=MagicMock()),
        _stop_after_check(),
    ):
        await db_init.init(MagicMock())
    assert not startup_progress.path().exists()


@pytest.mark.asyncio
async def test_post_check_refresher_stops_once_cleared_and_at_its_bound(monkeypatch):
    import asyncio

    monkeypatch.setattr(db_init, "_POST_CHECK_REFRESH_S", 0.01)
    startup_progress.begin("post_check")
    task = asyncio.create_task(db_init._refresh_post_check(3))
    await asyncio.sleep(0.05)
    assert not task.done()
    startup_progress.clear()
    await asyncio.wait_for(task, 1)

    monkeypatch.setattr(db_init, "_POST_CHECK_MAX_S", 0.05)
    startup_progress.begin("post_check")
    await asyncio.wait_for(db_init._refresh_post_check(3), 1)  # returns at the bound


def test_failed_bootstrap_manifest_records_not_bootstrapped(tmp_path, monkeypatch):
    runtime = MagicMock()
    runtime._bootstrap_mode = "full"
    runtime._bootstrap_manifest = {"db": "failed: malformed"}
    runtime.is_bootstrapped = False
    monkeypatch.setattr(_capabilities.Path, "home", lambda: tmp_path)

    _capabilities.write_bootstrap_manifest_file(runtime)

    payload = json.loads((tmp_path / ".genesis" / "bootstrap_manifest.json").read_text())
    assert payload["bootstrapped"] is False
    assert payload["manifest"]["db"].startswith("failed:")


@pytest.mark.asyncio
async def test_progress_file_work_never_runs_on_the_event_loop(monkeypatch):
    """#5988: begin, the post-check write, its refresh and the failure-path
    clear touch a file on the slow disk this feature exists for; on the loop
    they would stall every coroutine. A heartbeat on the loop keeps ticking."""
    import asyncio
    import time

    def slow(fn):
        def wrapped(*a, **k):
            time.sleep(1.0)
            return fn(*a, **k)

        return wrapped

    runner = MagicMock()
    runner.return_value.run_pending = AsyncMock(return_value=[])

    def booted():
        return (
            patch("genesis.db.integrity.require_healthy_database", return_value=MagicMock()),
            patch("genesis.db.connection.init_db", new_callable=AsyncMock),
            patch("genesis.db.migrations.runner.MigrationRunner", runner),
        )

    # Warm init()'s first-call imports, which are not under test.
    a, b, c = booted()
    with a, b, c:
        await db_init.init(MagicMock())
    db_init._post_check_refresher.cancel()
    startup_progress.clear()
    for name in ("begin", "write", "clear"):
        monkeypatch.setattr(startup_progress, name, slow(getattr(startup_progress, name)))
    monkeypatch.setattr(db_init, "_POST_CHECK_REFRESH_S", 0.05)
    gaps: list[float] = []

    async def heartbeat():
        last = time.monotonic()
        while True:
            await asyncio.sleep(0.01)
            now = time.monotonic()
            gaps.append(now - last)
            last = now

    beat = asyncio.create_task(heartbeat())
    await asyncio.sleep(0.02)
    a, b, c = booted()
    with a, b, c:
        await db_init.init(MagicMock())
    await asyncio.sleep(1.2)  # at least one refresh write
    with (
        patch(
            "genesis.db.integrity.require_healthy_database",
            side_effect=DatabaseIntegrityError("malformed"),
        ),
        pytest.raises(DatabaseIntegrityError),
    ):
        await db_init.init(MagicMock())
    beat.cancel()
    assert max(gaps) < 0.5, max(gaps)
    assert not startup_progress.path().exists()


# ── After a clean stop the check is deferred (genesis.db.clean_stop) ──────────


@pytest.mark.asyncio
async def test_a_valid_clean_stop_record_skips_the_check_before_init_db(caplog):
    runtime = MagicMock()
    runtime._db = None
    seen: list[dict] = []

    async def init_db_reading_the_record():
        # Read before init() returns: its sqlite3.Error path clears the record.
        seen.append(json.loads(startup_progress.path().read_text()))
        raise sqlite3.Error("stop after init_db")

    with (
        patch("genesis.db.clean_stop.consume", return_value=(True, "clean stop 5 s ago")),
        patch("genesis.db.clean_stop.own_unit", return_value="genesis-server.service"),
        patch("genesis.db.integrity.assert_not_quarantined") as not_quarantined,
        patch("genesis.db.integrity.require_healthy_database") as check,
        patch(
            "genesis.db.connection.init_db",
            new_callable=AsyncMock,
            side_effect=init_db_reading_the_record,
        ) as init_db,
        caplog.at_level("INFO", logger="genesis.runtime"),
    ):
        await db_init.init(runtime)

    check.assert_not_called()
    not_quarantined.assert_called_once()
    init_db.assert_awaited_once()
    assert runtime._db_check_deferred is True
    assert any("deferred to the background (clean stop 5 s ago)" in r.getMessage()
               for r in caplog.records)
    # The progress record skips the check phase: post_check from the start.
    assert [(r["phase"], r["steps"]) for r in seen] == [("post_check", 0)]


@pytest.mark.asyncio
async def test_no_clean_stop_record_checks_before_init_db_as_before(caplog):
    runtime = MagicMock()
    runtime._db = None
    with (
        patch("genesis.db.clean_stop.consume", return_value=(False, "no clean-stop record")),
        patch("genesis.db.integrity.require_healthy_database") as check,
        patch(
            "genesis.db.connection.init_db",
            new_callable=AsyncMock,
            side_effect=sqlite3.Error("stop after init_db"),
        ),
        caplog.at_level("INFO", logger="genesis.runtime"),
    ):
        await db_init.init(runtime)

    check.assert_called_once()
    assert runtime._db_check_deferred is False
    assert any("runs before serving (no clean-stop record)" in r.getMessage()
               for r in caplog.records)


@pytest.mark.asyncio
async def test_a_runtime_outside_the_server_unit_checks_even_with_a_valid_record(caplog):
    """Only `genesis serve` starts the background check, so the bridge or a
    terminal host that boots on the record must check before serving."""
    runtime = MagicMock()
    runtime._db = None
    with (
        patch("genesis.db.clean_stop.consume", return_value=(True, "clean stop 5 s ago")),
        patch("genesis.db.clean_stop.own_unit", return_value="genesis-bridge.service"),
        patch("genesis.db.integrity.require_healthy_database") as check,
        patch(
            "genesis.db.connection.init_db",
            new_callable=AsyncMock,
            side_effect=sqlite3.Error("stop after init_db"),
        ),
        caplog.at_level("INFO", logger="genesis.runtime"),
    ):
        await db_init.init(runtime)

    check.assert_called_once()
    assert runtime._db_check_deferred is False
    assert any("not the genesis-server unit" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_a_quarantine_refuses_even_after_a_clean_stop():
    runtime = MagicMock()
    runtime._db = None
    with (
        patch("genesis.db.clean_stop.consume", return_value=(True, "clean stop 5 s ago")),
        patch("genesis.db.clean_stop.own_unit", return_value="genesis-server.service"),
        patch(
            "genesis.db.integrity.assert_not_quarantined",
            side_effect=DatabaseIntegrityError("database quarantined"),
        ),
        patch("genesis.db.connection.init_db", new_callable=AsyncMock) as init_db,
        pytest.raises(DatabaseIntegrityError),
    ):
        await db_init.init(runtime)

    init_db.assert_not_awaited()
    assert runtime._db is None
