"""The hypervisor_disks_unlimited posture rule (#5161).

A Proxmox VM disk with no IO limit key raises a real posture alert naming the
disks. The section feeds the existing posture machinery: its plane holds an
open alert while it cannot be read, a kill-switch file turns the rule off, and
the disk list is folded into the alert key so a change re-raises.
"""

from __future__ import annotations

import copy
import hashlib

import pytest

from genesis.awareness import loop as _loop
from genesis.awareness.loop import (
    _check_infra_protection_posture,
    _infra_missing_protections,
)
from genesis.infra_profile import hypervisor_disks as hv
from tests.test_awareness.test_infra_protection_posture import (  # noqa: F401 - fixture
    _alerts,
    _open,
    _profile,
    _reset_cooldown,
    _setup,
    _use_profile,
)

_UNLIMITED_ONE = {"disks": {"scsi0": {"iops_rd": "500"}, "scsi1": {}}}
_UNLIMITED_TWO = {"disks": {"scsi0": {}, "scsi1": {}}}
_ALL_LIMITED = {"disks": {"scsi0": {"iops_rd": "500"}, "scsi1": {"mbps_wr": "90"}}}


@pytest.fixture(autouse=True)
def _kill_switch(monkeypatch, tmp_path):
    """Point the kill switch at a scratch path; tests arm it by creating it."""
    path = tmp_path / "hv.disabled"
    monkeypatch.setenv(hv.DISABLE_ENV, str(path))
    return path


def _with_hv(facts: dict, status: str = "ok", error: str | None = None, **kw) -> dict:
    profile = _profile(**kw)
    profile["sections"]["hypervisor_disks"] = {
        "plane": "host",
        "status": status,
        "error": error,
        "facts": copy.deepcopy(facts),
        "metrics": {},
    }
    return profile


# ── rule semantics ──────────────────────────────────────────────────────────


def test_unlimited_disk_yields_the_slug():
    assert hv.SLUG in _infra_missing_protections(_with_hv(_UNLIMITED_ONE))


def test_every_disk_limited_yields_none():
    assert hv.SLUG not in _infra_missing_protections(_with_hv(_ALL_LIMITED))


@pytest.mark.parametrize("status", ["unavailable", "error"])
def test_not_ok_section_never_fires_from_retained_facts(status):
    profile = _with_hv(_UNLIMITED_ONE, status=status, error="ssh timeout")
    assert hv.SLUG not in _infra_missing_protections(profile)


def test_absent_section_yields_none():
    assert hv.SLUG not in _infra_missing_protections(_profile())


def test_kill_switch_yields_none(_kill_switch):
    _kill_switch.write_text("")
    assert hv.SLUG not in _infra_missing_protections(_with_hv(_UNLIMITED_ONE))


def test_kill_switch_directory_does_not_count(_kill_switch):
    _kill_switch.mkdir()
    assert hv.SLUG in _infra_missing_protections(_with_hv(_UNLIMITED_ONE))


def test_relative_override_switches_nothing_off(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "rel.disabled").write_text("")
    monkeypatch.setenv(hv.DISABLE_ENV, "rel.disabled")
    assert hv.disabled() is False


def test_slug_is_a_real_alert_with_a_static_detail():
    assert hv.SLUG not in _loop._INFRA_POSTURE_INERT_SLUGS
    assert hv.SLUG not in _loop._INFRA_POSTURE_TOOLING_SLUGS
    assert _loop._INFRA_POSTURE_DETAIL[hv.SLUG] == hv.warning_detail()
    assert "hypervisor_disks" in _loop._POSTURE_PLANES


# ── the alert ───────────────────────────────────────────────────────────────


async def test_alert_names_the_disks_and_keys_on_them(monkeypatch):
    db = await _setup()
    try:
        _use_profile(monkeypatch, _with_hv(_UNLIMITED_ONE))
        await _check_infra_protection_posture(db)
        [row] = _open(await _alerts(db))
        assert row["priority"] == "high"
        assert hv.SLUG in row["content"] and "scsi1" in row["content"]
        assert "Disks: scsi1." in row["content"]
        key = f"{hv.SLUG}[scsi1]"
        assert row["content_hash"] == hashlib.sha256(f"infra_posture:{key}".encode()).hexdigest()
        # Crash-resilience trailer attaches, as for every real slug.
        assert "crash-resilience guarantee" in row["content"]
    finally:
        await db.close()


async def test_change_in_unlimited_disks_changes_the_key(monkeypatch):
    db = await _setup()
    try:
        _use_profile(monkeypatch, _with_hv(_UNLIMITED_ONE))
        await _check_infra_protection_posture(db)
        _use_profile(monkeypatch, _with_hv(_UNLIMITED_TWO))
        await _check_infra_protection_posture(db)
        alerts = await _alerts(db)
        assert len(alerts) == 2
        [row] = _open(alerts)
        assert "scsi0, scsi1" in row["content"]
    finally:
        await db.close()


async def test_existing_slugs_keep_their_bare_key(monkeypatch):
    """The subject mechanism must not re-key alerts that carry no subjects, or
    the deploy would supersede every open posture row."""
    db = await _setup()
    try:
        _use_profile(monkeypatch, _profile(swap_max=0))
        await _check_infra_protection_posture(db)
        [row] = _open(await _alerts(db))
        bare = hashlib.sha256(b"infra_posture:container_swap_disabled").hexdigest()
        assert row["content_hash"] == bare
    finally:
        await db.close()


async def test_limits_set_resolves(monkeypatch):
    db = await _setup()
    try:
        _use_profile(monkeypatch, _with_hv(_UNLIMITED_ONE))
        await _check_infra_protection_posture(db)
        _use_profile(monkeypatch, _with_hv(_ALL_LIMITED))
        await _check_infra_protection_posture(db)
        assert _open(await _alerts(db)) == []
    finally:
        await db.close()


# ── holding while the section cannot be read ────────────────────────────────


@pytest.mark.parametrize("status", ["error", "unavailable"])
async def test_unreadable_section_with_retained_facts_holds(monkeypatch, status):
    db = await _setup()
    try:
        _use_profile(monkeypatch, _with_hv(_UNLIMITED_ONE))
        await _check_infra_protection_posture(db)
        _use_profile(monkeypatch, _with_hv(_UNLIMITED_ONE, status=status, error="ssh timeout"))
        await _check_infra_protection_posture(db)
        [row] = _open(await _alerts(db))
        assert hv.SLUG in row["content"]
    finally:
        await db.close()


async def test_kill_switch_resolves_even_while_section_failed(monkeypatch, _kill_switch):
    db = await _setup()
    try:
        _use_profile(monkeypatch, _with_hv(_UNLIMITED_ONE))
        await _check_infra_protection_posture(db)
        _kill_switch.write_text("")
        _use_profile(monkeypatch, _with_hv(_UNLIMITED_ONE, status="error", error="ssh timeout"))
        await _check_infra_protection_posture(db)
        assert _open(await _alerts(db)) == []
    finally:
        await db.close()


async def test_provisioning_turned_off_resolves(monkeypatch):
    """The unconfigured sentinel is a permanent state, so it resolves (#5161)."""
    db = await _setup()
    try:
        _use_profile(monkeypatch, _with_hv(_UNLIMITED_ONE))
        await _check_infra_protection_posture(db)
        _use_profile(
            monkeypatch,
            _with_hv(
                _UNLIMITED_ONE,
                status="unavailable",
                error=hv.UNCONFIGURED_REASON,
            ),
        )
        await _check_infra_protection_posture(db)
        assert _open(await _alerts(db)) == []
    finally:
        await db.close()


async def test_failed_section_beside_another_real_finding_names_it_unverifiable(monkeypatch):
    """With another real finding firing, the existing hold rule
    rebuilds the alert without this slug and names the plane unverifiable."""
    db = await _setup()
    try:
        _use_profile(monkeypatch, _with_hv(_UNLIMITED_ONE))
        await _check_infra_protection_posture(db)
        _use_profile(
            monkeypatch,
            _with_hv(
                _UNLIMITED_ONE,
                status="error",
                error="ssh timeout",
                swap_max=0,
            ),
        )
        await _check_infra_protection_posture(db)
        [row] = _open(await _alerts(db))
        assert f"[{hv.SLUG}]" not in row["content"]
        assert "container_swap_disabled" in row["content"]
        assert "unverifiable" in row["content"] and "hypervisor_disks" in row["content"]
    finally:
        await db.close()


# ── effective ceiling, not key presence (#5161) ─────────────────────────────
# Proxmox emits a throttle limit only for a value that is non-zero after int()
# (qemu-server Blockdev.pm, generate_throttle_group), from the iops*/mbps* keys;
# parse_drive (Drive.pm) first converts the deprecated bps* forms to mbps* at
# three decimals. QEMU refuses a burst limit without its base rate.
@pytest.mark.parametrize(
    "keys",
    [
        {"iops": "0"},
        {"mbps": "0"},
        {"mbps_rd": "0.0", "iops_wr": "0"},
        {"iops_rd_max": "1000", "iops_rd_max_length": "60"},
        {"mbps_wr_max": "120"},
        {"iops_rd": "0.5"},  # int() -> 0
        {"mbps_rd": "0.0000001"},  # int(0.1 bytes/s) -> 0
        {"bps_rd": "100"},  # 100 B/s -> 0.000 MB/s at three decimals -> 0
        {"iops_rd": "not-a-number"},
    ],
)
def test_keys_that_cap_nothing_read_as_unlimited(keys):
    facts = {"disks": {"scsi0": keys, "scsi1": {"iops_rd": "500"}}}
    assert hv.unlimited_disks(facts) == ["scsi0"]


@pytest.mark.parametrize(
    "keys",
    [{"iops": "800"}, {"iops_rd": "500"}, {"iops_wr": "1"}, {"mbps": "200"},
     {"mbps_rd": "0.5"}, {"mbps_rd": "0.0001"}, {"mbps_wr": "90", "mbps_wr_max": "120"},
     {"bps_rd": "1048576"}, {"bps": "104857600"}],
)
def test_a_positive_base_rate_is_a_ceiling(keys):
    assert hv.unlimited_disks({"disks": {"scsi0": keys}}) == []


async def test_zero_valued_limits_raise_the_alert(monkeypatch):
    db = await _setup()
    try:
        _use_profile(monkeypatch, _with_hv({"disks": {"scsi0": {"iops": "0", "mbps": "0"}}}))
        await _check_infra_protection_posture(db)
        [row] = _open(await _alerts(db))
        assert "Disks: scsi0" in row["content"]
    finally:
        await db.close()
