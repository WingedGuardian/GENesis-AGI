"""Continuous Ego settings and the durable launch and accounting boundaries."""

import asyncio
import json
from dataclasses import replace
from importlib import import_module

import aiosqlite
import pytest
import yaml
from flask import Flask

from genesis.caller_context import CallerContext, request_caller
from genesis.dashboard.api import blueprint
from genesis.db.crud import ego_windows
from genesis.db.schema import create_all_tables
from genesis.db.schema._tables import TABLES
from genesis.ego import config
from genesis.mcp.health import settings


async def _approval(db, *, id="A", status="pending", consumed_at=None, window_id="W"):
    context = json.dumps({
        "subsystem": "ego", "policy_id": "ego_continuous_user", "action_label": "fixture window",
        "extra": {"window_id": window_id},
    })
    await db.execute(
        """INSERT INTO approval_requests
               (id, action_type, action_class, description, context, status, created_at, consumed_at)
           VALUES (?, 'autonomous_cli_fallback', 'costly_reversible', 'fixture',
                   ?, ?, '2026-01-01', ?)""",
        (id, context, status, consumed_at),
    )


@pytest.mark.parametrize(
    ("key", "low", "high", "wrong"),
    [
        ("continuous_window_minutes", 5, 1440, 60.0),
        ("genesis_continuous_window_minutes", 5, 1440, "60"),
        ("continuous_wake_base_seconds", 30, 3600, False),
        ("continuous_wake_cap_seconds", 60, 14400, True),
        ("continuous_wake_factor", 1, 4, True),
        ("continuous_wake_hold", 1, 10, True),
        ("continuous_turn_timeout_minutes", 120, 1440, "120"),
    ],
)
async def test_settings_writer_range_edges(key, low, high, wrong):
    for value in (low, high, low - 0.5 if key.endswith("factor") else low - 1, high + 1, wrong):
        changes = {key: value}
        if key.endswith("base_seconds"):
            changes["continuous_wake_cap_seconds"] = 3600
        if key.endswith("cap_seconds"):
            changes["continuous_wake_base_seconds"] = 30
        receipt = await settings._impl_settings_update("ego", changes, dry_run=True)
        assert ("error" not in receipt) == (value in (low, high) and type(value) is not bool)


async def test_settings_writer_uses_effective_base_and_cap(tmp_path, monkeypatch):
    base = tmp_path / "ego.yaml"
    base.write_text("continuous_wake_base_seconds: 230\ncontinuous_wake_cap_seconds: 600\n")
    monkeypatch.setattr(config, "_USER_CONFIG", base)
    monkeypatch.setattr(settings, "_USER_CONFIG_DIR", tmp_path)
    for changes in ({"continuous_wake_base_seconds": 601}, {"continuous_wake_cap_seconds": 229}):
        result = await settings._impl_settings_update("ego", changes, dry_run=True)
        assert result["error"] == "validation failed"
    for key in ("cycle_mode", "genesis_cycle_mode"):
        assert getattr(config.load_ego_config(), key) == "classic"
        for value in ("classic", "continuous", "typo", True, None):
            result = await settings._impl_settings_update("ego", {key: value}, dry_run=True)
            assert ("error" not in result) == (value in ("classic", "continuous"))
    for value in (float("inf"), float("-inf"), float("nan")):
        assert config.validate_ego_config({"continuous_wake_factor": value})
    base.write_text(yaml.safe_dump({"cycle_mode": True, "genesis_cycle_mode": "continuous"}))
    loaded = config.load_ego_config()
    assert (loaded.cycle_mode, loaded.genesis_cycle_mode) == ("classic", "continuous")


async def test_settings_writer_never_activates_an_inactive_repo_overlay(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    user = tmp_path / "user"
    repo.mkdir()
    user.mkdir()
    (user / "ego.yaml").write_text("continuous_wake_base_seconds: 120\ncontinuous_wake_cap_seconds: 1800\n")
    (repo / "ego.local.yaml").write_text(
        "continuous_wake_cap_seconds: 500\ngenesis_cycle_mode: continuous\n"
    )
    monkeypatch.setattr("genesis._config_overlay._user_config_dir", lambda: user)
    monkeypatch.setattr(config, "_USER_CONFIG", user / "ego.yaml")
    monkeypatch.setattr(settings, "_USER_CONFIG_DIR", user)
    monkeypatch.setattr(settings, "_CONFIG_DIR", repo)
    observed = await settings.settings_get("ego")
    assert observed["config"]["genesis_cycle_mode"] == "classic"
    with request_caller(CallerContext(dispatched=True)):
        result = await settings.settings_update("ego", {"cadence_minutes": 60})
        assert result["status"] == "applied"
    with request_caller(CallerContext(dispatched=True, supervised=True)):
        result = await settings.settings_update("ego", {"continuous_wake_base_seconds": 600})
    assert result["status"] == "applied"
    assert yaml.safe_load((user / "ego.local.yaml").read_text()) == {
        "cadence_minutes": 60, "continuous_wake_base_seconds": 600,
    }
    loaded = config.load_ego_config()
    assert (loaded.genesis_cycle_mode, loaded.continuous_wake_cap_seconds) == ("classic", 1800)


@pytest.mark.parametrize("invalid", ["[one, two]\n", "[]\n", "false\n", "0\n", '\"\"\n', "[broken\n"])
@pytest.mark.parametrize("target", ["base", "overlay"])
def test_invalid_settings_document_is_preserved_by_both_writers(
    tmp_path, monkeypatch, invalid, target,
):
    base = tmp_path / "ego.yaml"
    overlay = tmp_path / "ego.local.yaml"
    base.write_text("cadence_minutes: 60\n")
    overlay.write_text("cadence_minutes: 61\n")
    invalid_file = base if target == "base" else overlay
    invalid_file.write_text(invalid)
    before = (base.read_bytes(), overlay.read_bytes())
    monkeypatch.setattr(config, "_USER_CONFIG", base)
    monkeypatch.setattr(settings, "_USER_CONFIG_DIR", tmp_path)
    monkeypatch.setattr("genesis._config_overlay._user_config_dir", lambda: tmp_path)
    with request_caller(CallerContext(dispatched=False)):
        response = asyncio.run(settings.settings_update("ego", {"cadence_minutes": 62}))
    assert "error" in response
    app = Flask(__name__)
    app.register_blueprint(blueprint)
    response = app.test_client().put("/api/genesis/settings/ego", json={"cadence_minutes": 63})
    assert response.status_code == 422
    assert (base.read_bytes(), overlay.read_bytes()) == before


async def test_partial_user_base_can_edit_classic_fields_visible_at_the_effective_value(
    tmp_path, monkeypatch,
):
    shipped = tmp_path / "shipped.yaml"
    shipped.write_text("cadence_minutes: 90\ncycle_mode: classic\n")
    user = tmp_path / "ego.yaml"
    user.write_text("cycle_mode: continuous\n")
    monkeypatch.setattr(config, "_REPO_CONFIG", shipped)
    monkeypatch.setattr(config, "_USER_CONFIG", user)
    monkeypatch.setattr("genesis._config_overlay._user_config_dir", lambda: tmp_path)
    observed = await settings.settings_get("ego")
    assert observed["config"]["cadence_minutes"] == config.load_ego_config().cadence_minutes
    assert observed["config"]["cycle_mode"] == "continuous"


async def test_only_attended_settings_tool_can_write_continuous_keys(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "_USER_CONFIG_DIR", tmp_path)
    monkeypatch.setattr("genesis._config_overlay._user_config_dir", lambda: tmp_path)
    overlay = tmp_path / "ego.local.yaml"
    changes = {"genesis_cycle_mode": "continuous"}
    with request_caller(CallerContext(dispatched=True)):
        result = await settings.settings_update("ego", changes)
        assert "error" in result
        assert not overlay.exists()
        preview = await settings.settings_update("ego", changes, dry_run=True)
        assert preview["status"] == "dry_run_ok"
    with request_caller(CallerContext(dispatched=True, supervised=True)):
        result = await settings.settings_update("ego", changes)
        assert result["status"] == "applied"
        assert yaml.safe_load(overlay.read_text())["genesis_cycle_mode"] == "continuous"


def test_dashboard_uses_one_validated_overlay_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "_USER_CONFIG_DIR", tmp_path)
    overlay = tmp_path / "ego.local.yaml"
    snapshots = iter([{"continuous_wake_cap_seconds": 900}, {"continuous_wake_cap_seconds": 500}])
    monkeypatch.setattr(config, "load_ego_settings_overlay", lambda *, strict: next(snapshots))
    app = Flask(__name__)
    app.register_blueprint(blueprint)
    response = app.test_client().put(
        "/api/genesis/settings/ego", json={"continuous_wake_base_seconds": 600},
    )
    assert response.status_code == 200
    assert yaml.safe_load(overlay.read_text()) == {
        "continuous_wake_base_seconds": 600, "continuous_wake_cap_seconds": 900,
    }
    assert next(snapshots)["continuous_wake_cap_seconds"] == 500


def test_dashboard_does_not_reapply_mode_from_stale_editor(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "_USER_CONFIG_DIR", tmp_path)
    monkeypatch.setattr("genesis._config_overlay._user_config_dir", lambda: tmp_path)
    overlay = tmp_path / "ego.local.yaml"
    overlay.write_text("genesis_cycle_mode: classic\n")
    app = Flask(__name__)
    app.register_blueprint(blueprint)
    response = app.test_client().put(
        "/api/genesis/settings/ego",
        json={"genesis_cycle_mode": "continuous", "cadence_minutes": 60,
              "__shown": {"genesis_cycle_mode": "continuous", "cadence_minutes": 90}},
    )
    assert response.status_code == 200
    assert yaml.safe_load(overlay.read_text()) == {
        "genesis_cycle_mode": "classic", "cadence_minutes": 60,
    }


@pytest.mark.parametrize("base_first", [True, False])
async def test_upgrade_preserves_legacy_and_reopens_unstarted_window(tmp_path, base_first):
    migration = import_module("genesis.db.migrations.20261205043000_ego_continuous_windows")
    database = tmp_path / "ego.db"
    async with aiosqlite.connect(database) as db:
        # Use the real pre-window journal shape for both bootstrap paths.
        legacy_ddl = TABLES["ego_cycles"].split("            mode ")[0].rstrip()
        legacy_ddl = legacy_ddl.split(" -- SHA-256(previous_hash:output_hash)")[0].rstrip().rstrip(",")
        await db.execute(legacy_ddl + "\n)")
        await db.execute(
            "INSERT INTO ego_cycles (id, output_text, created_at) "
            "VALUES ('legacy', 'fixture', '2026-01-01')"
        )
        if base_first:
            await create_all_tables(db)
        await migration.up(db)
        await migration.up(db)
        assert await (await db.execute(
            "SELECT output_text, mode, window_id, turn_index FROM ego_cycles"
        )).fetchone() == ("fixture", None, None, None)
        if not base_first:
            await create_all_tables(db)
        assert await _request(db, "W")
        await _approval(db)
        assert await ego_windows.bind_approval(db, "W", "A")
        assert not await _request(db, "another")
    async with aiosqlite.connect(database) as reopened:
        reopened.row_factory = aiosqlite.Row
        [row] = await ego_windows.list_open_windows(reopened, "user_ego_cycle")
        assert (row["id"], row["approval_request_id"], row["approval_status"], row["started_at"]) == (
            "W", "A", "pending", None,
        )


async def _request(db, window_id):
    return await ego_windows.create_window(
        db, window_id=window_id, ego_source="user_ego_cycle", action_label="fixture window",
        model="opus", window_minutes=60, requested_at="2026-01-01T10:00:00+00:00",
    )


async def test_start_is_single_use_and_telemetry_includes_billed_idle():
    async with aiosqlite.connect(":memory:") as db:
        db.row_factory = aiosqlite.Row
        await create_all_tables(db)
        assert await _request(db, "W")
        start = dict(
            approval_request_id="A", cc_session_id="C", pid=42, start_ticks=99,
            started_at="2026-01-01T10:00:00+00:00", ends_at="2026-01-01T11:00:00+00:00",
        )
        assert not await ego_windows.record_start(db, "W", **start)
        await _approval(db, id="other", status="approved", consumed_at="2026-01-01", window_id="other")
        assert not await ego_windows.bind_approval(db, "W", "other")
        await _approval(db, status="approved", consumed_at="2026-01-01")
        assert await ego_windows.bind_approval(db, "W", "A")
        assert not await ego_windows.record_start(
            db, "W", **{**start, "ends_at": "2026-01-01T11:01:00+00:00"}
        )
        assert await ego_windows.record_start(db, "W", **start)
        assert not await ego_windows.record_start(db, "W", **start)
        assert not await ego_windows.shorten_window(db, "W", "2026-01-01T10:59:00-01:00")
        assert await ego_windows.shorten_window(db, "W", "2026-01-01T10:30:00+00:00")
        assert not await ego_windows.shorten_window(db, "W", start["ends_at"])
        turn = ego_windows.WindowTurn(
            "W", 1, "initial", "idle", "opus", "high", start["started_at"],
            "2026-01-01T10:01:00+00:00", input_tokens=10, cache_read_tokens=5,
            output_tokens=2, cost_usd=0.25,
        )
        assert await ego_windows.record_turn(db, turn)
        assert not await ego_windows.record_turn(db, turn)
        assert await ego_windows.record_turn(db, replace(
            turn, turn_index=2, wake_kind="timer", turn_class="work", cost_usd=0.5,
            compacted=True,
        ))
        [row] = await ego_windows.list_open_windows(db, "user_ego_cycle")
        assert (row["turns"], row["idle_turns"], row["compactions"], row["cost_usd"]) == (
            2, 1, 1, 0.75,
        )
        assert (row["input_tokens"], row["cache_read_tokens"], row["output_tokens"]) == (20, 10, 4)
        assert await ego_windows.end_window(db, "W", ended_at=row["ends_at"], reason="expired")
        assert not await ego_windows.record_turn(db, replace(turn, turn_index=3))
        assert not await ego_windows.end_window(db, "W", ended_at=row["ends_at"], reason="crashed")
        assert await _request(db, "next")
