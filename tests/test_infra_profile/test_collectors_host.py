"""Tests for the host-plane collector (infra_profile/collectors/host.py)."""

from __future__ import annotations

from genesis.infra_profile.collectors.host import ALL_HOST_SECTIONS, HOST_SECTIONS, collect_host
from genesis.infra_profile.types import (
    PLANE_HOST,
    STATUS_ERROR,
    STATUS_OK,
    STATUS_UNAVAILABLE,
)

# The real GuardianRemote.host_profile() returns the gateway JSON verbatim on
# success and {"ok": False, "action": ..., "error": ...} on failure — fakes
# below implement exactly that contract (real method name, real return shape).

_LIVE_BLOB = {
    "ok": True,
    "action": "host-profile",
    "host_system": {
        "mem_total_kb": 21508924,
        "mem_available_kb": 7394656,
        "swap_total_kb": 7712764,
        "swap_free_kb": 4508388,
        "nproc": 5,
        "kernel_release": "6.8.0-134-generic",
        "architecture": "x86_64",
        "hostname": "guardian-host",
        "os_pretty_name": "Ubuntu 24.04.4 LTS",
        "uptime_seconds": 850000.0,
        "loadavg": [8.49, 16.36, 11.05],
    },
    "host_storage_pool": {
        "detected": True,
        "data_pct": 61.19,
        "metadata_pct": 42.6,
        "vg_free_bytes": 34359738368,
        "pool_used_pct": None,
        "detail": "lvm vg0 data=61.19 meta=42.6",
        "tier": "ok",
        "pool_name": "default",
    },
    "host_virt": {
        "incus_client_version": "6.0.0",
        "incus_server_version": "6.0.0",
        "container_name": "genesis",
        "container_limits": {"limits.cpu": "8", "limits.memory": "16GiB"},
        "detect_virt": "kvm",
        "pve_version": None,
        "smartctl_present": False,
    },
    "host_time": {
        "ntp_service": "systemd-timesyncd",
        "timezone": "Etc/UTC",
        "ntp_enabled": "yes",
        "ntp_synchronized_flag": "yes",
        "ntp_sync_state": "synced",
        "ntp_server_name": "ntp.ubuntu.com",
        "ntp_server_address": "185.125.190.56",
        "ntp_poll_interval": "34min 8s",
    },
    "container_disk_limits": {
        "configured": True,
        "root_limits": {"limits.read": "190MB", "limits.write": "90MB"},
        "cc_tmp_limits": {},
        "io_max": "empty",
        "io_max_entries": [],
    },
}


# GuardianRemote.provision_status() returns the gateway's provision-status JSON:
# {"ok": cap.detected, "capacity": asdict(HostCapacity), "backup": ...}
# (guardian/__main__.py). Synthetic disk names and values.
_LIVE_STATUS = {
    "ok": True,
    "action": "provision-status",
    "capacity": {
        "detected": True,
        "disks": {"scsi0": 34359738368, "scsi1": 34359738368},
        "disk_limits": {
            "scsi0": {"iops_rd": "500", "mbps_wr": "90"},
            "scsi1": {"iops_wr": "300"},
        },
        "disk_limits_detail": "ok",
        "detail": "ok",
    },
    "backup": {"age_days": 1.0},
}


class _FakeRemote:
    def __init__(self, response, status=None):
        self._response = response
        self._status = _LIVE_STATUS if status is None else status

    async def host_profile(self) -> dict:
        return self._response

    async def provision_status(self) -> dict:
        if isinstance(self._status, BaseException):
            raise self._status
        return self._status


class _RaisingRemote:
    async def host_profile(self) -> dict:
        raise OSError("ssh binary missing")

    async def provision_status(self) -> dict:
        raise OSError("ssh binary missing")


async def test_no_guardian_is_unavailable() -> None:
    available, reason, sections = await collect_host(None)
    assert available is False
    assert "no guardian" in reason
    assert [s.name for s in sections] == list(ALL_HOST_SECTIONS)
    assert all(s.status == STATUS_UNAVAILABLE and s.plane == PLANE_HOST for s in sections)


async def test_denied_gateway_is_unavailable_with_friendly_reason() -> None:
    # Realistic contract: _as_json embeds the gateway's RAW stderr JSON in the
    # error field on rc=1 — the quoted "denied" sentinel lives inside it.
    remote = _FakeRemote(
        {
            "ok": False,
            "action": "host-profile",
            "error": '{"ok": false, "error": "denied"}',
        }
    )
    available, reason, sections = await collect_host(remote)
    assert available is False
    assert "not deployed" in reason
    assert all(s.status == STATUS_UNAVAILABLE for s in sections)


async def test_ssh_auth_failure_not_masked_as_not_deployed() -> None:
    # 'Permission denied (publickey)' contains bare 'denied' but NOT the
    # quoted gateway sentinel — it must surface as itself, not as a benign
    # not-deployed message (review 2026-07-13).
    remote = _FakeRemote(
        {
            "ok": False,
            "action": "host-profile",
            "error": "Permission denied (publickey,password)",
        }
    )
    available, reason, sections = await collect_host(remote)
    assert available is False
    assert "Permission denied" in reason
    assert "not deployed" not in reason


async def test_ssh_failure_is_unavailable() -> None:
    remote = _FakeRemote({"ok": False, "action": "host-profile", "error": "timeout"})
    available, reason, sections = await collect_host(remote)
    assert available is False
    assert reason == "timeout"
    assert all(s.status == STATUS_UNAVAILABLE for s in sections)


async def test_raising_remote_degrades_not_raises() -> None:
    available, reason, sections = await collect_host(_RaisingRemote())
    assert available is False
    assert "ssh binary missing" in reason
    assert all(s.status == STATUS_UNAVAILABLE for s in sections)


async def test_live_blob_splits_facts_and_metrics() -> None:
    available, reason, sections = await collect_host(_FakeRemote(_LIVE_BLOB))
    assert available is True
    assert reason is None
    by_name = {s.name: s for s in sections}
    assert set(by_name) == set(ALL_HOST_SECTIONS)
    assert all(s.status == STATUS_OK and s.plane == PLANE_HOST for s in sections)

    system = by_name["host_system"]
    assert system.facts == {
        "mem_total_kb": 21508924,
        "swap_total_kb": 7712764,
        "nproc": 5,
        "kernel_release": "6.8.0-134-generic",
        "architecture": "x86_64",
        "hostname": "guardian-host",
        "os_pretty_name": "Ubuntu 24.04.4 LTS",
    }
    # Volatile readings must NOT be hashed — they live in metrics.
    assert "loadavg" in system.metrics
    assert "mem_available_kb" in system.metrics
    assert "uptime_seconds" in system.metrics
    # Host swap: total is topology (its disappearance = the wedge
    # precondition, drift-worthy); free is a reading.
    assert "swap_free_kb" in system.metrics
    assert "swap_free_kb" not in system.facts

    pool = by_name["host_storage_pool"]
    assert pool.facts == {"detected": True, "pool_name": "default"}
    # `detail` embeds live percentages — a fact would churn every refresh.
    assert "detail" in pool.metrics
    assert "data_pct" in pool.metrics
    assert "tier" in pool.metrics

    virt = by_name["host_virt"]
    assert virt.facts["container_limits"] == {"limits.cpu": "8", "limits.memory": "16GiB"}
    assert virt.facts["detect_virt"] == "kvm"
    assert virt.metrics == {}

    time_section = by_name["host_time"]
    assert time_section.facts == {
        "ntp_service": "systemd-timesyncd",
        "timezone": "Etc/UTC",
        "ntp_enabled": "yes",
        "ntp_sync_state": "synced",
    }
    # The raw kernel flag can lie (stays 'yes' after the daemon dies) and the
    # server/poll details vary per refresh — none may churn the fact hash.
    assert "ntp_synchronized_flag" in time_section.metrics
    assert "ntp_server_name" in time_section.metrics
    assert "ntp_poll_interval" in time_section.metrics


async def test_unknown_host_field_lands_in_metrics_not_facts() -> None:
    """A NEW field added host-side (version skew) must not churn fact hashes."""
    blob = {**_LIVE_BLOB, "host_system": {**_LIVE_BLOB["host_system"], "new_probe": 42}}
    _, _, sections = await collect_host(_FakeRemote(blob))
    system = next(s for s in sections if s.name == "host_system")
    assert "new_probe" not in system.facts
    assert system.metrics["new_probe"] == 42


async def test_host_side_section_error_becomes_error_section() -> None:
    blob = {**_LIVE_BLOB, "host_storage_pool": {"error": "RuntimeError('lvs exploded')"}}
    available, _, sections = await collect_host(_FakeRemote(blob))
    assert available is True  # plane is up; one section failed
    pool = next(s for s in sections if s.name == "host_storage_pool")
    assert pool.status == STATUS_ERROR
    assert "lvs exploded" in pool.error
    ok_sections = [s for s in sections if s.name != "host_storage_pool"]
    assert all(s.status == STATUS_OK for s in ok_sections)


async def test_partial_section_with_error_key_is_failed() -> None:
    # "error" is a reserved key at this boundary — even alongside data keys it
    # marks the section failed (never silently filed under metrics).
    blob = {
        **_LIVE_BLOB,
        "host_virt": {**_LIVE_BLOB["host_virt"], "error": "incus flaked mid-gather"},
    }
    _, _, sections = await collect_host(_FakeRemote(blob))
    virt = next(s for s in sections if s.name == "host_virt")
    assert virt.status == STATUS_ERROR
    assert "incus flaked" in virt.error


async def test_missing_section_in_blob_is_unavailable_not_empty_ok() -> None:
    """A key absent from an ok blob means the deployed guardian predates that
    section (version skew). It must surface as UNAVAILABLE, never empty-ok:
    an empty-ok section persists hash({}), so the facts arriving after the
    guardian redeploys would read as drift — the rollout itself would page a
    phantom infrastructure_drift observation (Codex P2 #1087). Unavailable
    persists hash=None, and compute_drift skips hash-less sections."""
    blob = {k: v for k, v in _LIVE_BLOB.items() if k != "host_virt"}
    available, _, sections = await collect_host(_FakeRemote(blob))
    assert available is True  # plane is up; one section predates the guardian
    virt = next(s for s in sections if s.name == "host_virt")
    assert virt.status == STATUS_UNAVAILABLE
    assert "guardian predates" in virt.error
    assert virt.facts == {} and virt.metrics == {}
    others = [s for s in sections if s.name != "host_virt"]
    assert all(s.status == STATUS_OK for s in others)


# ── hypervisor_disks (built from provision-status, not the host-profile blob) ──
def _hv(sections):
    return next(s for s in sections if s.name == "hypervisor_disks")


async def test_hypervisor_disks_ok_carries_limit_maps_as_facts() -> None:
    _, _, sections = await collect_host(_FakeRemote(_LIVE_BLOB))
    hv = _hv(sections)
    assert hv.status == STATUS_OK and hv.plane == PLANE_HOST
    assert hv.facts == {
        "disks": {
            "scsi0": {"iops_rd": "500", "mbps_wr": "90"},
            "scsi1": {"iops_wr": "300"},
        }
    }
    assert hv.metrics == {}
    # Not read from the host-profile blob: the blob loop is unchanged.
    assert "hypervisor_disks" not in HOST_SECTIONS


async def test_hypervisor_disks_unconfigured_sentinel_is_unavailable() -> None:
    status = {"ok": False, "action": "provision-status",
              "error": "provisioning disabled or unconfigured"}
    _, _, sections = await collect_host(_FakeRemote(_LIVE_BLOB, status))
    hv = _hv(sections)
    assert hv.status == STATUS_UNAVAILABLE
    assert "not configured" in hv.error


async def test_hypervisor_disks_older_guardian_is_unavailable() -> None:
    capacity = {k: v for k, v in _LIVE_STATUS["capacity"].items()
                if k not in ("disk_limits", "disk_limits_detail")}
    _, _, sections = await collect_host(
        _FakeRemote(_LIVE_BLOB, dict(_LIVE_STATUS, capacity=capacity)),
    )
    hv = _hv(sections)
    assert hv.status == STATUS_UNAVAILABLE
    assert "guardian predates" in hv.error


async def test_hypervisor_disks_unavailable_in_force_read_is_unavailable() -> None:
    capacity = dict(_LIVE_STATUS["capacity"], disk_limits=None,
                    disk_limits_detail="in-force read not supported: HTTP 400")
    _, _, sections = await collect_host(
        _FakeRemote(_LIVE_BLOB, dict(_LIVE_STATUS, capacity=capacity)),
    )
    hv = _hv(sections)
    assert hv.status == STATUS_UNAVAILABLE
    assert hv.error.startswith("in-force read not supported")


async def test_hypervisor_disks_other_failure_is_failed() -> None:
    undetected = {"ok": False, "action": "provision-status",
                  "capacity": {"detected": False, "detail": "vm config read failed: 401"}}
    _, _, sections = await collect_host(_FakeRemote(_LIVE_BLOB, undetected))
    assert _hv(sections).status == STATUS_ERROR
    assert "vm config read failed" in _hv(sections).error

    ssh = {"ok": False, "action": "provision-status", "error": "timeout"}
    _, _, sections = await collect_host(_FakeRemote(_LIVE_BLOB, ssh))
    assert _hv(sections).status == STATUS_ERROR


async def test_hypervisor_disks_raise_is_failed_and_other_sections_survive() -> None:
    available, _, sections = await collect_host(
        _FakeRemote(_LIVE_BLOB, OSError("ssh reset")),
    )
    assert available is True
    assert _hv(sections).status == STATUS_ERROR
    assert all(s.status == STATUS_OK for s in sections if s.name != "hypervisor_disks")


async def test_plane_wide_failure_reports_hypervisor_disks_unavailable() -> None:
    remote = _FakeRemote({"ok": False, "action": "host-profile", "error": "timeout"})
    _, _, sections = await collect_host(remote)
    assert _hv(sections).status == STATUS_UNAVAILABLE


def _wire(answer: dict) -> dict:
    """What GuardianRemote.provision_status() really returns for an ``ok: false``
    answer: the guardian exits 1, so ``_as_json`` wraps its JSON line as a STRING
    in ``error``. Built through the real method, never by hand."""
    import json

    from genesis.guardian.remote import GuardianRemote

    return GuardianRemote._as_json(False, json.dumps(answer), "provision-status")


async def test_hypervisor_disks_wire_wrapped_sentinel_is_unavailable() -> None:
    status = _wire({"ok": False, "action": "provision-status",
                    "error": "provisioning disabled or unconfigured"})
    assert isinstance(status["error"], str) and status["error"].startswith("{")  # the real shape
    _, _, sections = await collect_host(_FakeRemote(_LIVE_BLOB, status))
    hv = _hv(sections)
    assert hv.status == STATUS_UNAVAILABLE
    assert "not configured" in hv.error


async def test_hypervisor_disks_wire_wrapped_undetected_capacity_is_failed() -> None:
    """The real undetected-capacity answer (built from the guardian's own
    dataclass and backup block) is longer than ``_as_json`` keeps, so it cannot
    be decoded: it must still read failed, never unavailable."""
    import dataclasses

    from genesis.guardian.provisioning.base import HostCapacity

    answer = {
        "ok": False,
        "action": "provision-status",
        "capacity": dataclasses.asdict(
            HostCapacity(detected=False, detail="vm config read failed: 401"),
        ),
        "backup": {"age_days": None, "require_recent_backup": True,
                   "backup_max_age_days": 7, "in_flight_upid": ""},
    }
    status = _wire(answer)
    _, _, sections = await collect_host(_FakeRemote(_LIVE_BLOB, status))
    hv = _hv(sections)
    assert hv.status == STATUS_ERROR
    assert hv.error.startswith("provision-status:")


def test_non_dict_capacity_never_raises() -> None:
    from genesis.infra_profile.hypervisor_disks import section_from_status

    for status in ({"ok": False, "error": '{"capacity": "str"}'}, {"ok": False, "capacity": [1]}):
        assert section_from_status(status).status == STATUS_ERROR


# ── container_disk_limits (#4691) ───────────────────────────────────────────
_DISK_LIMITS_RAW = {
    "configured": True,
    "root_limits": {"limits.read": "190MB", "limits.write": "90MB"},
    "cc_tmp_limits": {"limits.read": "190MB"},
    "io_max": "empty",
    "io_max_entries": [],
}


async def test_container_disk_limits_splits_config_into_facts_and_reads_into_metrics() -> None:
    blob = dict(_LIVE_BLOB, container_disk_limits=dict(_DISK_LIMITS_RAW))
    _, _, sections = await collect_host(_FakeRemote(blob))
    section = next(s for s in sections if s.name == "container_disk_limits")
    assert section.status == STATUS_OK
    assert section.facts == {
        "configured": True,
        "root_limits": {"limits.read": "190MB", "limits.write": "90MB"},
        "cc_tmp_limits": {"limits.read": "190MB"},
    }
    # The enforced read is a reading: a hiccup must not move the fact hash.
    assert section.metrics == {"io_max": "empty", "io_max_entries": []}


async def test_container_disk_limits_unavailable_marker_is_unavailable() -> None:
    blob = dict(_LIVE_BLOB, container_disk_limits={"unavailable": "incus not on this host"})
    _, _, sections = await collect_host(_FakeRemote(blob))
    section = next(s for s in sections if s.name == "container_disk_limits")
    assert section.status == STATUS_UNAVAILABLE
    assert section.error == "incus not on this host"


async def test_container_disk_limits_absent_from_older_guardian_is_unavailable() -> None:
    blob = {k: v for k, v in _LIVE_BLOB.items() if k != "container_disk_limits"}
    _, _, sections = await collect_host(_FakeRemote(blob))
    section = next(s for s in sections if s.name == "container_disk_limits")
    assert section.status == STATUS_UNAVAILABLE
    assert "guardian predates" in section.error
