"""Container disk IO-limit posture by backing class (#4691, Acceptance 4).

The rule table: on virtual-device storage (device-mapper, loop, md...) Incus's
disk limits cannot apply, so the result is an informational note; on a
physical block device, no configured limits, or configured limits the host
kernel does not hold, is a real alert; anything else is silent.
"""

from __future__ import annotations

import copy
import itertools

import pytest

from genesis.awareness import loop as _loop
from genesis.awareness.loop import (
    _check_infra_protection_posture,
    _infra_missing_protections,
)
from genesis.infra_profile import container_io_limits as cio
from tests.test_awareness.test_infra_protection_posture import (  # noqa: F401 - fixture
    _alerts,
    _open,
    _profile,
    _reset_cooldown,
    _setup,
    _use_profile,
)

_SLUGS = {cio.SLUG_INERT, cio.SLUG_UNSET, cio.SLUG_UNENFORCED, cio.SLUG_UNVERIFIED}
_DEVICES = [{"name": "dm-7", "dev": "252:7", "slaves": ["sdx3", "sdy"]}]
_BLOCK_DEVICES = [{"name": "sdx3", "dev": "8:3", "slaves": []}]


def _with(
    backing=None, configured=None, io_max=None, *, io_status="ok", host_status="ok", **kw
) -> dict:
    profile = _profile(**kw)
    sections = profile["sections"]
    if backing is not None:
        devices = _BLOCK_DEVICES if backing == "block" else _DEVICES
        sections["io_limits"] = {
            "status": io_status,
            "error": None if io_status == "ok" else "boom",
            "facts": {"backing": backing, "fstype": "btrfs"},
            "metrics": {"devices": copy.deepcopy(devices)},
        }
    if configured is not None:
        sections["container_disk_limits"] = {
            "status": host_status,
            "error": None if host_status == "ok" else "boom",
            "facts": {
                "configured": configured,
                "root_limits": {"limits.read": "190MB"} if configured else {},
                "cc_tmp_limits": {},
            },
            "metrics": {"io_max": io_max, "io_max_entries": []},
        }
    return profile


def _found(profile: dict) -> set[str]:
    return set(_infra_missing_protections(profile)) & _SLUGS


# ── the Decided-5 table, one test per row ───────────────────────────────────


@pytest.mark.parametrize("configured", [True, False])
@pytest.mark.parametrize("io_max", ["entries", "empty", "unreadable"])
def test_virtual_backing_is_the_inert_note_whatever_the_host_says(configured, io_max):
    assert _found(_with("virtual", configured, io_max)) == {cio.SLUG_INERT}


def test_virtual_backing_with_host_section_absent_is_the_inert_note():
    assert _found(_with("virtual")) == {cio.SLUG_INERT}


@pytest.mark.parametrize("io_max", ["entries", "empty", "unreadable"])
def test_block_not_configured_is_unset(io_max):
    assert _found(_with("block", False, io_max)) == {cio.SLUG_UNSET}


def test_block_configured_and_io_max_empty_is_unenforced():
    assert _found(_with("block", True, "empty")) == {cio.SLUG_UNENFORCED}


def test_block_configured_and_enforced_is_silent():
    assert _found(_with("block", True, "entries")) == set()


def test_block_configured_and_unreadable_is_the_unverified_note():
    """A failed io.max read must not resolve an open unenforced alert as all clear
    (spec B AM-2): it becomes a visible informational note instead."""
    assert _found(_with("block", True, "unreadable")) == {cio.SLUG_UNVERIFIED}


@pytest.mark.parametrize("container", ["none", None, "docker"])
def test_virtual_backing_without_an_lxc_container_is_silent(container):
    """An LVM root on bare metal or a plain VM has no Incus container, so the
    note's text would be false there (spec B AM-1)."""
    assert _found(_with("virtual", True, "empty", container=container)) == set()


def test_block_with_host_section_unavailable_is_silent():
    assert _found(_with("block", True, "empty", host_status="unavailable")) == set()
    assert _found(_with("block")) == set()


def test_unknown_backing_is_silent():
    assert _found(_with("unknown", False, "empty")) == set()


def test_container_section_unavailable_is_silent():
    assert _found(_with("block", False, "empty", io_status="unavailable")) == set()
    assert _found(_with(None, False, "empty")) == set()


def test_the_table_is_locked():
    """Every combination of the table's inputs gives exactly the spec's result."""
    expected = {}
    for backing, configured, io_max in itertools.product(
        ["virtual", "block", "unknown", None],
        [True, False, None],
        ["entries", "empty", "unreadable"],
    ):
        if backing == "virtual":
            want = {cio.SLUG_INERT}
        elif backing == "block" and configured is False:
            want = {cio.SLUG_UNSET}
        elif backing == "block" and configured is True and io_max == "empty":
            want = {cio.SLUG_UNENFORCED}
        elif backing == "block" and configured is True and io_max == "unreadable":
            want = {cio.SLUG_UNVERIFIED}
        else:
            want = set()
        expected[(backing, configured, io_max)] = want
    actual = {key: _found(_with(*key)) for key in expected}
    assert actual == expected


def test_slug_classes_and_static_details():
    assert {cio.SLUG_INERT, cio.SLUG_UNVERIFIED} <= _loop._INFRA_POSTURE_INERT_SLUGS
    for slug in (cio.SLUG_UNSET, cio.SLUG_UNENFORCED):
        assert slug not in _loop._INFRA_POSTURE_INERT_SLUGS
        assert slug not in _loop._INFRA_POSTURE_TOOLING_SLUGS
    for slug in _SLUGS:
        assert _loop._INFRA_POSTURE_DETAIL[slug] == cio.warning_detail(slug)
    assert {"io_limits", "container_disk_limits"} <= set(_loop._POSTURE_PLANES)
    inert = cio.warning_detail(cio.SLUG_INERT)
    assert "can be checked" in inert and "cc-tmp" in inert


# ── the alert itself ────────────────────────────────────────────────────────


async def test_inert_note_names_devices_and_keys_on_them(monkeypatch):
    db = await _setup()
    try:
        _use_profile(monkeypatch, _with("virtual", True, "empty"))
        await _check_infra_protection_posture(db)
        [row] = _open(await _alerts(db))
        assert row["priority"] == "low"
        assert "dm-7 (sdx3, sdy)" in row["content"]
    finally:
        await db.close()


async def test_unset_on_block_is_a_high_alert_naming_the_device(monkeypatch):
    db = await _setup()
    try:
        _use_profile(monkeypatch, _with("block", False, "empty"))
        await _check_infra_protection_posture(db)
        [row] = _open(await _alerts(db))
        assert row["priority"] == "high"
        assert cio.SLUG_UNSET in row["content"] and "sdx3" in row["content"]
    finally:
        await db.close()


# ── holding ─────────────────────────────────────────────────────────────────


async def test_failed_host_section_holds_an_open_unenforced_alert(monkeypatch):
    db = await _setup()
    try:
        _use_profile(monkeypatch, _with("block", True, "empty"))
        await _check_infra_protection_posture(db)
        _use_profile(monkeypatch, _with("block", True, "empty", host_status="error"))
        await _check_infra_protection_posture(db)
        [row] = _open(await _alerts(db))
        assert cio.SLUG_UNENFORCED in row["content"]
    finally:
        await db.close()


async def test_failed_container_section_holds_an_open_unset_alert(monkeypatch):
    db = await _setup()
    try:
        _use_profile(monkeypatch, _with("block", False, "empty"))
        await _check_infra_protection_posture(db)
        _use_profile(monkeypatch, _with("block", False, "empty", io_status="error"))
        await _check_infra_protection_posture(db)
        [row] = _open(await _alerts(db))
        assert cio.SLUG_UNSET in row["content"]
    finally:
        await db.close()


async def test_failed_host_section_on_virtual_storage_never_freezes_posture(monkeypatch):
    """On virtual storage the host section can never feed a real alert, so its
    failure must not hold an unrelated open alert whose cause is gone."""
    db = await _setup()
    try:
        _use_profile(monkeypatch, _with("virtual", True, "empty", swap_max=0))
        await _check_infra_protection_posture(db)
        _use_profile(monkeypatch, _with("virtual", True, "empty", host_status="error"))
        await _check_infra_protection_posture(db)
        [row] = _open(await _alerts(db))
        assert "container_swap_disabled" not in row["content"]
        assert row["priority"] == "low"  # only the inert note remains
    finally:
        await db.close()
