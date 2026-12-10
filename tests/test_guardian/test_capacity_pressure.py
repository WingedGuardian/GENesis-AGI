import os
import stat
from datetime import UTC, datetime, timedelta

import pytest

from genesis.guardian import capacity_pressure
from genesis.sentinel.classifier import classify_alerts


@pytest.mark.parametrize("age,expected", [(0, True), (121, False), (-1, False)])
def test_only_fresh_guardian_pressure_reaches_genesis(tmp_path, age, expected):
    now = datetime.now(UTC)
    capacity_pressure.publish(
        tmp_path, "disk", "crit", {"data": 94.0}, now=now - timedelta(seconds=age),
    )
    alerts = []

    capacity_pressure.merge_health_alerts(alerts, tmp_path, now=now)

    assert bool(alerts) is expected
    if expected:
        assert alerts[0]["id"] == "infra:guardian_disk_pressure"
        assert alerts[0]["severity"] == "CRITICAL"
        assert alerts[0]["guardian_pressure"]["resource"] == "disk"


def test_guardian_pressure_adds_context_without_escalating_a_local_warning(tmp_path):
    now = datetime.now(UTC)
    capacity_pressure.publish(tmp_path, "disk", "crit", {"metadata": 95.0}, now=now)
    alerts = [{"id": "infra:disk_low", "severity": "WARNING", "message": "Local disk pressure."}]

    capacity_pressure.merge_health_alerts(alerts, tmp_path, now=now)

    assert len(alerts) == 1
    assert alerts[0]["severity"] == "WARNING"
    assert "Local disk pressure." in alerts[0]["message"]
    assert alerts[0]["guardian_pressure"]["used_pct"] == {"metadata": 95.0}
    assert classify_alerts(alerts, frozenset({"container.disk_reclaim"}))[0].tier == 3


def test_missing_report_keeps_local_alerts_available(tmp_path):
    alerts = [{"id": "infra:disk_low", "severity": "WARNING", "message": "Local disk pressure."}]
    capacity_pressure.merge_health_alerts(alerts, tmp_path)
    assert alerts == [{"id": "infra:disk_low", "severity": "WARNING", "message": "Local disk pressure."}]


def test_report_is_readable_across_distinct_guardian_and_genesis_users(tmp_path):
    capacity_pressure.publish(tmp_path, "memory", "crit", {"host": 92.0})
    path = tmp_path / "guardian" / "memory-pressure.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o644


def test_host_only_alert_never_creates_a_second_remediation_proposal(tmp_path):
    capacity_pressure.publish(tmp_path, "disk", "crit", {"data": 95.0})
    alerts = capacity_pressure.read_alerts(tmp_path)
    assert alerts
    assert not classify_alerts(alerts, frozenset({"container.disk_reclaim", "host.resource_alloc"}))


def test_failed_sample_withdraws_the_previous_report_and_fifo_is_ignored(tmp_path):
    capacity_pressure.publish(tmp_path, "disk", "crit", {"data": 95.0})
    assert capacity_pressure.read_alerts(tmp_path)
    capacity_pressure.publish(tmp_path, "disk", "unknown", {})
    assert not capacity_pressure.read_alerts(tmp_path)
    path = tmp_path / "guardian" / "disk-pressure.json"
    path.unlink()
    os.mkfifo(path)
    assert not capacity_pressure.read_alerts(tmp_path)


def test_only_a_fresh_healthy_host_sample_resolves_an_advisory(tmp_path):
    alert_id = "infra:guardian_disk_pressure"
    unknown = set()
    capacity_pressure.publish(tmp_path, "disk", "crit", {"data": 95.0})
    local = [{"id": "infra:disk_low", "severity": "WARNING"}]
    assert not capacity_pressure.merge_health_alerts(local, tmp_path, unknown_ids=unknown)
    assert alert_id in unknown
    capacity_pressure.publish(tmp_path, "disk", "unknown", {})
    assert not capacity_pressure.merge_health_alerts([], tmp_path, unknown_ids=unknown)
    assert alert_id in unknown
    capacity_pressure.publish(tmp_path, "disk", "ok", {"data": 10.0})
    assert not capacity_pressure.merge_health_alerts([], tmp_path, unknown_ids=unknown)
    assert alert_id not in unknown
