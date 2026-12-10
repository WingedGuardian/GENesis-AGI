"""Pass current capacity facts across Guardian's optional shared mount."""

from __future__ import annotations

import json
import logging
import os
import stat
from datetime import UTC, datetime
from pathlib import Path

from genesis.util.atomic import atomic_write_text

logger = logging.getLogger(__name__)

_RESOURCES = {
    "disk": ("infra:guardian_disk_pressure", "infra:disk_low", "storage pool", {"data", "metadata", "pool"}),
    "memory": ("infra:guardian_memory_pressure", "infra:container_memory_high", "host memory", {"host"}),
}
ALERT_IDS = frozenset(resource[0] for resource in _RESOURCES.values())
_SEVERITY = {"warn": "WARNING", "high": "WARNING", "crit": "CRITICAL"}
_MAX_AGE_S = 120  # four default Guardian ticks
_MAX_REPORT_BYTES = 4096


def publish(
    shared: Path, resource: str, tier: str, used_pct: dict[str, float | None],
    *, now: datetime | None = None,
) -> None:
    path = shared / "guardian" / f"{resource}-pressure.json"
    try:
        atomic_write_text(path, json.dumps({
            "measured_at": (now or datetime.now(UTC)).isoformat(),
            "tier": tier,
            "used_pct": {axis: value for axis, value in used_pct.items() if value is not None},
        }), encoding="utf-8", mode=0o644)
    except OSError:
        logger.debug("Guardian %s pressure report unavailable", resource, exc_info=True)


def read_alerts(
    shared: Path | None = None, *, now: datetime | None = None, unknown_ids: set[str] | None = None,
) -> list[dict]:
    if shared is None:
        shared = Path.home() / ".genesis" / "shared"
    now = now or datetime.now(UTC)
    reports = []
    for resource, (alert_id, _local_id, label, axes) in _RESOURCES.items():
        if unknown_ids is not None:
            unknown_ids.add(alert_id)
        path = shared / "guardian" / f"{resource}-pressure.json"
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as handle:
                if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                    continue
                raw = handle.read(_MAX_REPORT_BYTES + 1)
            if len(raw) > _MAX_REPORT_BYTES:
                continue
            data = json.loads(raw)
            measured = datetime.fromisoformat(data["measured_at"])
            age = (now - measured).total_seconds()
            tier = data["tier"]
            severity = _SEVERITY.get(tier)
            readings = data["used_pct"]
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            continue
        if not 0 <= age <= _MAX_AGE_S or (tier != "ok" and severity is None):
            continue
        if not isinstance(readings, dict):
            continue
        values = {
            axis: value for axis, value in readings.items()
            if axis in axes and type(value) in (int, float) and 0 <= value <= 100
        }
        if not values:
            continue
        if unknown_ids is not None:
            unknown_ids.discard(alert_id)
        if severity is None:
            continue
        detail = ", ".join(f"{axis} {value:.1f}% used" for axis, value in sorted(values.items()))
        reports.append({
            "id": alert_id, "severity": severity,
            "message": f"Guardian reports {label} pressure ({detail}). Review host capacity.",
            "guardian_pressure": {
                "resource": resource, "measured_at": measured.isoformat(), "used_pct": values,
            },
        })
    return reports


def merge_health_alerts(
    alerts: list[dict], shared: Path | None = None, *,
    now: datetime | None = None, unknown_ids: set[str] | None = None,
) -> set[str]:
    """Attach context to a local alert without changing its action eligibility."""
    local = {alert["id"]: alert for alert in alerts}
    ids = set()
    for report in read_alerts(shared, now=now, unknown_ids=unknown_ids):
        alert_id = report["id"]
        resource = report["guardian_pressure"]["resource"]
        _, local_id, _, _ = _RESOURCES[resource]
        if current := local.get(local_id):
            current["guardian_pressure"] = report["guardian_pressure"]
            if unknown_ids is not None:
                unknown_ids.add(alert_id)  # advisory hidden by grouping, not resolved
            continue
        ids.add(alert_id)
        alerts.append(report)
    return ids
