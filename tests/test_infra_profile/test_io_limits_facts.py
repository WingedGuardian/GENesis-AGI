"""Backing class of the container's root filesystem (#4691, Acceptance 1).

Fake ``/proc`` and ``/sys`` trees with synthetic device names. sysfs places a
virtual block device (device-mapper, loop, md, zram, nbd) under
``/sys/devices/virtual/block/`` and a physical one under its bus path; the
classification reads only that placement, plus mountinfo's documented fields.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from genesis.infra_profile.collectors.io_limits_facts import collect_io_limits
from genesis.infra_profile.types import STATUS_OK

_UUID = "0a1b2c3d-1111-2222-3333-444455556666"


class _Tree:
    """Build a fake proc/sys pair under tmp_path."""

    def __init__(self, root: Path) -> None:
        self.proc = root / "proc"
        self.sys = root / "sys"
        (self.proc / "self").mkdir(parents=True)
        (self.sys / "class" / "block").mkdir(parents=True)
        (self.sys / "dev" / "block").mkdir(parents=True)

    def mountinfo(self, majmin: str, fstype: str, source: str) -> None:
        (self.proc / "self" / "mountinfo").write_text(
            "22 1 0:5 / /proc rw,nosuid - proc proc rw\n"
            f"25 1 {majmin} / / rw,relatime shared:1 - {fstype} {source} rw\n"
        )

    def device(
        self,
        name: str,
        *,
        virtual: bool,
        dev: str,
        parent: str | None = None,
        slaves: tuple[str, ...] = (),
    ) -> None:
        if virtual:
            real = self.sys / "devices" / "virtual" / "block" / name
        elif parent:
            real = self.sys / "devices" / "pci0000:00" / "0000:00:10.0" / "block" / parent / name
        else:
            real = self.sys / "devices" / "pci0000:00" / "0000:00:10.0" / "block" / name
        real.mkdir(parents=True, exist_ok=True)
        (real / "dev").write_text(dev + "\n")
        for slave in slaves:
            (real / "slaves").mkdir(exist_ok=True)
            (real / "slaves" / slave).symlink_to(self.sys / "class" / "block" / slave)
        (self.sys / "class" / "block" / name).symlink_to(real)
        (self.sys / "dev" / "block" / dev).symlink_to(real)

    def btrfs(self, uuid: str, *members: str) -> None:
        devices = self.sys / "fs" / "btrfs" / uuid / "devices"
        devices.mkdir(parents=True)
        for member in members:
            (devices / member).symlink_to(self.sys / "class" / "block" / member)


@pytest.fixture
def tree(tmp_path) -> _Tree:
    return _Tree(tmp_path)


async def _collect(tree: _Tree):
    result = await collect_io_limits(proc_root=tree.proc, sys_root=tree.sys)
    assert result.name == "io_limits"
    assert result.status == STATUS_OK
    return result


async def test_btrfs_on_one_dm_device_by_uuid_is_virtual(tree):
    tree.device("dm-7", virtual=True, dev="252:7")
    tree.btrfs(_UUID, "dm-7")
    tree.mountinfo("0:57", "btrfs", f"/dev/disk/by-uuid/{_UUID}")
    result = await _collect(tree)
    assert result.facts == {"backing": "virtual", "fstype": "btrfs"}
    assert [d["name"] for d in result.metrics["devices"]] == ["dm-7"]


async def test_dm_slaves_are_recorded_as_detail_only(tree):
    tree.device("sdx3", virtual=False, dev="8:3", parent="sdx")
    tree.device("sdy", virtual=False, dev="8:16")
    tree.device("dm-7", virtual=True, dev="252:7", slaves=("sdx3", "sdy"))
    tree.btrfs(_UUID, "dm-7")
    tree.mountinfo("0:57", "btrfs", f"/dev/disk/by-uuid/{_UUID}")
    result = await _collect(tree)
    assert result.metrics["devices"] == [
        {"name": "dm-7", "dev": "252:7", "slaves": ["sdx3", "sdy"]},
    ]
    # Slaves never enter classification: the dm device alone makes it virtual.
    assert result.facts["backing"] == "virtual"


async def test_btrfs_spanning_dm_and_plain_disk_is_virtual(tree):
    tree.device("dm-7", virtual=True, dev="252:7")
    tree.device("sdz", virtual=False, dev="8:32")
    tree.btrfs(_UUID, "dm-7", "sdz")
    tree.mountinfo("0:57", "btrfs", f"/dev/disk/by-uuid/{_UUID}")
    assert (await _collect(tree)).facts["backing"] == "virtual"


async def test_btrfs_on_a_loop_file_is_virtual(tree):
    tree.device("loop4", virtual=True, dev="7:4")
    tree.btrfs(_UUID, "loop4")
    tree.mountinfo("0:57", "btrfs", f"/dev/disk/by-uuid/{_UUID}")
    assert (await _collect(tree)).facts["backing"] == "virtual"


async def test_ext4_on_md_array_is_virtual(tree):
    tree.device("md1", virtual=True, dev="9:1")
    tree.mountinfo("9:1", "ext4", "/dev/md1")
    assert (await _collect(tree)).facts["backing"] == "virtual"


async def test_ext4_on_a_partition_is_block(tree):
    tree.device("sdx3", virtual=False, dev="8:3", parent="sdx")
    tree.mountinfo("8:3", "ext4", "/dev/sdx3")
    result = await _collect(tree)
    assert result.facts == {"backing": "block", "fstype": "ext4"}


async def test_ext4_on_a_whole_disk_is_block(tree):
    tree.device("vdq", virtual=False, dev="253:0")
    tree.mountinfo("253:0", "ext4", "/dev/vdq")
    assert (await _collect(tree)).facts["backing"] == "block"


async def test_zfs_is_unknown(tree):
    tree.mountinfo("0:61", "zfs", "rpool/ROOT/ctr")
    assert (await _collect(tree)).facts == {"backing": "unknown", "fstype": "zfs"}


async def test_two_btrfs_candidates_and_no_uuid_source_is_unknown(tree):
    tree.device("dm-7", virtual=True, dev="252:7")
    tree.btrfs(_UUID, "dm-7")
    tree.btrfs("ffffffff-1111-2222-3333-444455556666", "dm-7")
    tree.mountinfo("0:57", "btrfs", "/dev/dm-7")
    assert (await _collect(tree)).facts["backing"] == "unknown"


async def test_missing_sysfs_path_is_unknown(tree):
    tree.mountinfo("8:3", "ext4", "/dev/sdx3")  # no device registered in sysfs
    assert (await _collect(tree)).facts["backing"] == "unknown"


async def test_missing_mountinfo_is_unknown_not_a_raise(tree):
    result = await collect_io_limits(proc_root=tree.proc, sys_root=tree.sys)
    assert result.facts == {"backing": "unknown", "fstype": None}


def test_collector_is_registered():
    from genesis.infra_profile.collectors import CONTAINER_COLLECTORS

    assert collect_io_limits in CONTAINER_COLLECTORS
