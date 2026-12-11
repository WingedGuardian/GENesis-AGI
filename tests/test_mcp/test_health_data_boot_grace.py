"""The health-data alert waits for bootstrap's own health_data step (#3854).

During boot the awareness loop ticks before bootstrap reaches its health_data
step, so ``_service`` is still None for a reason that is not a fault. The alert
is held back only while bootstrap is running, has not yet reached that step, and
started under 900 seconds ago. Every other None case still alerts.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from genesis.mcp import health_mcp
from genesis.mcp.health import errors
from genesis.runtime import GenesisRuntime

_ALERT = "service:health_data_uninitialized"


@pytest.fixture()
def booting(monkeypatch):
    """A process runtime with no HealthDataService wired yet."""
    monkeypatch.setattr(health_mcp, "_service", None)
    runtime = GenesisRuntime()
    monkeypatch.setattr(GenesisRuntime, "_instance", runtime)
    return runtime


def _started(runtime, seconds_ago: float) -> None:
    runtime._bootstrap_started_at = datetime.now(UTC) - timedelta(seconds=seconds_ago)


async def _alert():
    alerts, _ids = await errors._compute_alerts()
    return next((a for a in alerts if a["id"] == _ALERT), None)


async def test_no_alert_while_bootstrap_has_not_reached_health_data(booting):
    _started(booting, 10)
    assert "health_data" not in booting._bootstrap_manifest

    assert await _alert() is None


@pytest.mark.parametrize("result", ["degraded", "failed: boom"])
async def test_alert_once_the_health_data_step_has_run(booting, result):
    _started(booting, 10)
    booting._bootstrap_manifest["health_data"] = result

    alert = await _alert()

    assert alert is not None and alert["severity"] == "CRITICAL"
    assert alert["message"] == "HealthDataService not initialized"


async def test_alert_after_the_boot_window(booting):
    _started(booting, 901)

    alert = await _alert()

    assert alert is not None and alert["severity"] == "CRITICAL"


async def test_alert_when_no_bootstrap_start_is_recorded(booting):
    assert booting._bootstrap_started_at is None

    alert = await _alert()

    assert alert is not None and alert["severity"] == "CRITICAL"


async def test_alert_when_no_runtime_exists(monkeypatch):
    monkeypatch.setattr(health_mcp, "_service", None)
    monkeypatch.setattr(GenesisRuntime, "_instance", None)

    alert = await _alert()

    assert alert is not None and alert["severity"] == "CRITICAL"


async def test_held_alert_keeps_the_unknown_ids(booting):
    """The early return still reports the ids it never computed as unknown."""
    _started(booting, 10)
    unknown: set[str] = set()

    alerts, _ids = await errors._compute_alerts(queue_unknown_ids=unknown)

    assert all(a["id"] != _ALERT for a in alerts)
    # Earlier checks add their own unknown ids; this path's two must still be there,
    # and the held alert reads as unknown, so an open row is neither resolved nor opened.
    assert {"infra:codex_mcp_held", "infra:process_memory_high"} <= unknown
    assert _ALERT in unknown


async def test_a_raising_check_fails_toward_alerting(booting):
    booting._bootstrap_started_at = "not a datetime"

    alert = await _alert()

    assert alert is not None and alert["severity"] == "CRITICAL"


async def test_bootstrap_records_its_start(monkeypatch):
    """bootstrap() stamps the start before any step runs."""
    monkeypatch.delenv("GENESIS_SESSION_ORIGIN", raising=False)  # bootstrap() pops it
    runtime = GenesisRuntime()
    seen: list[datetime | None] = []

    def first_step():
        seen.append(getattr(runtime, "_bootstrap_started_at", None))
        raise RuntimeError("stop here")

    monkeypatch.setattr(runtime, "_selfheal_credentials_startup", first_step)
    monkeypatch.setattr(runtime, "_load_secrets", lambda: None)
    monkeypatch.setattr(runtime, "_restore_pause_state", lambda: None)

    async def no_db():
        return None

    monkeypatch.setattr(runtime, "_init_db", no_db)
    monkeypatch.setattr("genesis.runtime._core.write_bootstrap_manifest_file", lambda rt: None)
    before = datetime.now(UTC)

    await runtime.bootstrap()

    assert seen and seen[0] is not None and seen[0] >= before
