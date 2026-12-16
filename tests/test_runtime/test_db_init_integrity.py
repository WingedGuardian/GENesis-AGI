from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from genesis.db.integrity import DatabaseIntegrityError
from genesis.runtime import _capabilities
from genesis.runtime.init import db as db_init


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
    assert lines == ["Startup database integrity check took 272.5s"]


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
