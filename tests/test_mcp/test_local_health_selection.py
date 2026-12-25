"""Ordinary health selection uses one trusted rollout decision."""

import json
from dataclasses import FrozenInstanceError

import pytest

from tests.test_mcp.test_shared_service_settings import checkout as checkout


def configured(checkout):
    root, home, reader, config, spec = checkout
    # Test-owned trusted program only. The shipped code ceiling stays off.
    reader.write_text(reader.read_text() + '\nMAX_STAGE = "health-reads"\n')
    config.write_text(json.dumps({
        "stage": "health-reads",
        "adapter": {"argv": ["{python}", "{root}/scripts/genesis_mcp_server.py", "--server", "{server}"]},
        "servers": {"health": spec},
    }))
    stdio = ["/fixture/python", str(root / "scripts/genesis_mcp_server.py"), "--server", "health"]
    return root, {"GENESIS_HOME": str(home)}, stdio


def select(root, env, stdio, *, ready=lambda unit: (True, "running")):
    from genesis.mcp import shared_settings

    return shared_settings.load_health_read_settings(root, env, stdio, ready=ready)


def test_selected_settings_and_stage_share_the_actual_decision_snapshot(checkout):
    root, env, stdio = configured(checkout)
    seen = []

    def ready(unit):
        seen.append(unit)
        # A later overlay must not change the endpoint/limits in this selection.
        overlay = checkout[1] / "config/mcp_shared.json"
        overlay.parent.mkdir(parents=True)
        overlay.write_text(json.dumps({"servers": {"health": {"url": "http://127.0.0.1:9124/mcp"}}}))
        return True, "running"

    selected = select(root, env, stdio, ready=ready)
    assert seen == ["genesis-mcp-health.service"]
    assert selected.http.url == "http://127.0.0.1:9123/mcp"
    assert selected.http.db_units == 2
    assert select(root, env, stdio).http.url == "http://127.0.0.1:9124/mcp"
    with pytest.raises(FrozenInstanceError):
        selected.shutdown_grace_s = 99


@pytest.mark.parametrize("change", [
    "ceiling-off", "kill", "label-codex", "label-validator", "label-unknown",
    "not-ready", "no-adapter", "custom-adapter", "extra-argv", "other-service",
    "stage-off", "stage-memory", "stage-writes", "environment-stage-off",
])
def test_ineligible_spawns_stay_ordinary_before_parsing_shared_limits(checkout, change):
    root, env, stdio = configured(checkout)
    reader, config = checkout[2:4]
    data = json.loads(config.read_text())
    ready_status = change != "not-ready"

    def ready(unit):
        return ready_status, "running" if ready_status else "inactive"

    if change == "ceiling-off":
        reader.write_text(reader.read_text() + '\nMAX_STAGE = "off"\n')
    elif change == "kill":
        env["GENESIS_MCP_SHARED_DISABLED"] = "1"
    elif change.startswith("label-"):
        env["GENESIS_CALLER_PROFILE"] = change.removeprefix("label-")
    elif change == "no-adapter":
        data["adapter"]["argv"] = []
    elif change == "custom-adapter":
        data["adapter"]["argv"] = ["{python}", "{root}/custom.py", "{stage}"]
    elif change == "extra-argv":
        stdio += ["--external-client"]
    elif change == "other-service":
        stdio[-1] = "memory"
    elif change == "stage-off":
        data["stage"] = "off"
    elif change == "stage-memory":
        data["stage"] = "memory-floor"
    elif change == "stage-writes":
        reader.write_text(reader.read_text() + '\nMAX_STAGE = "writes"\n')
        data["stage"] = "writes"
    elif change == "environment-stage-off":
        env["GENESIS_MCP_SHARED_STAGE"] = "off"
    # An ordinary install need not supply the shared-specific limit population.
    data["servers"]["health"].pop("db_units")
    config.write_text(json.dumps(data))
    assert select(root, env, stdio, ready=ready) is None


def test_selected_bad_limits_refuse_without_values_or_paths(checkout):
    root, env, stdio = configured(checkout)
    config = checkout[3]
    data = json.loads(config.read_text())
    data["servers"]["health"]["url"] = "http://fixture-sensitive-value@127.0.0.1:9123/mcp"
    config.write_text(json.dumps(data))
    with pytest.raises(ValueError) as error:
        select(root, env, stdio)
    assert str(root) not in str(error.value) and "fixture-sensitive-value" not in str(error.value)


def test_rollout_program_namespace_is_released_after_local_selection(checkout):
    import sys

    root, env, stdio = configured(checkout)
    before = set(sys.modules)
    assert select(root, env, stdio) is not None
    assert not {name for name in set(sys.modules) - before if name.startswith("_genesis_shared_rollout_")}


@pytest.mark.parametrize("invalid", ["missing-db", "relative-db", "linked-db", "linked-status", "linked-home"])
def test_noncanonical_health_sources_do_not_qualify(invalid, tmp_path, monkeypatch):
    from genesis.mcp.shared_paths import SharedPathError, health_read_headers

    db, status = tmp_path / "db", tmp_path / "status"
    db.touch()
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path, target_is_directory=True)
    if invalid == "missing-db":
        db.unlink()
    elif invalid == "relative-db":
        monkeypatch.chdir(tmp_path)
        db = db.name
    elif invalid == "linked-db":
        db = alias / db.name
    elif invalid == "linked-status":
        status = alias / status.name
    else:
        monkeypatch.setenv("HOME", str(alias))
    with pytest.raises(SharedPathError):
        health_read_headers("fixture", db, status)


def test_stalled_unit_query_keeps_ordinary_startup(checkout, monkeypatch):
    import subprocess

    root, env, stdio = configured(checkout)
    deadlines = []

    def stall(argv, **kwargs):
        deadlines.append(kwargs.get("timeout"))
        raise subprocess.TimeoutExpired(argv, 2)

    monkeypatch.setattr(subprocess, "run", stall)
    assert select(root, env, stdio, ready=None) is None
    assert deadlines == [2]


async def test_service_status_collection_does_not_block_health_loop(tmp_path, monkeypatch):
    import threading

    from genesis.mcp.standalone_health import StandaloneHealthDataService
    from genesis.observability import service_status

    path = tmp_path / "status.json"
    path.write_text("{}")
    loop_thread = threading.get_ident()
    workers = []

    def collect():
        workers.append(threading.get_ident())
        return {"fixture": "active"}

    monkeypatch.setattr(service_status, "collect_service_status", collect)
    result = await StandaloneHealthDataService(status_path=path).snapshot()
    assert result["services"] == {"fixture": "active"}
    assert len(workers) == 1 and workers[0] != loop_thread
