"""The ``io_limits`` section: what backs the container's root filesystem.

The posture rules in ``infra_profile/container_io_limits.py`` need one fact
from inside the container: whether the root filesystem sits on a VIRTUAL block
device (device-mapper, loop, md, zram, nbd), where Incus disk limits cannot
apply, or on a PHYSICAL one. sysfs answers it without any privilege: a virtual
block device resolves under ``/sys/devices/virtual/block/``, a physical one
under its bus path.

Only mountinfo's documented fields and sysfs are read (proc(5): field 3 is
``major:minor``, field 5 the mount point, and after the ``-`` separator come the
filesystem type and the mount source), never free-form mount text.

Facts are the backing class and filesystem type: slow-changing, so drift only
on a real change. The device names (``dm-N``, ``sdX``) can renumber across a
host reboot, so they are metrics: rendered and used in alert text, never
hashed.
"""

from __future__ import annotations

import os
from pathlib import Path

from genesis.infra_profile.types import SectionResult

SECTION = "io_limits"
_BY_UUID = "/dev/disk/by-uuid/"


def _root_mount(proc_root: Path) -> tuple[str, str, str] | None:
    """``(major:minor, fstype, source)`` of the mount at ``/``, or None.

    The last matching line wins: a later mount over ``/`` shadows earlier ones.
    """
    try:
        text = (proc_root / "self" / "mountinfo").read_text()
    except OSError:
        return None
    found = None
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 7 or fields[4] != "/" or "-" not in fields[6:]:
            continue
        rest = fields[fields.index("-", 6) + 1 :]
        if len(rest) >= 2:
            found = (fields[2], rest[0], rest[1])
    return found


def _btrfs_devices(sys_root: Path, source: str) -> list[str] | None:
    """Member device names of the btrfs filesystem at ``source``, or None."""
    fs_root = sys_root / "fs" / "btrfs"
    if source.startswith(_BY_UUID):
        devices = fs_root / source[len(_BY_UUID) :] / "devices"
        return sorted(p.name for p in devices.iterdir()) if devices.is_dir() else None
    name = Path(os.path.realpath(source)).name
    try:
        candidates = [d for d in fs_root.iterdir() if (d / "devices" / name).exists()]
    except OSError:
        return None
    if len(candidates) != 1:
        return None
    return sorted(p.name for p in (candidates[0] / "devices").iterdir())


def _device(sys_root: Path, name: str) -> dict | None:
    """``{"name", "dev", "slaves", "virtual"}`` for one block device, or None."""
    link = sys_root / "class" / "block" / name
    try:
        real = link.resolve(strict=True)
    except OSError:
        return None
    virtual_root = (sys_root / "devices" / "virtual" / "block").resolve()
    try:
        dev = (real / "dev").read_text().strip()
    except OSError:
        dev = None
    slaves_dir = real / "slaves"
    slaves = sorted(p.name for p in slaves_dir.iterdir()) if slaves_dir.is_dir() else []
    return {
        "name": name,
        "dev": dev,
        "slaves": slaves,
        "virtual": real.is_relative_to(virtual_root),
    }


def _classify(proc_root: Path, sys_root: Path) -> tuple[str, str | None, list[dict]]:
    mount = _root_mount(proc_root)
    if mount is None:
        return "unknown", None, []
    majmin, fstype, source = mount
    if fstype == "btrfs":
        names = _btrfs_devices(sys_root, source)
    else:
        target = sys_root / "dev" / "block" / majmin
        try:
            names = [target.resolve(strict=True).name]
        except OSError:
            names = None
    if not names:
        return "unknown", fstype, []
    devices = [_device(sys_root, name) for name in names]
    if any(d is None for d in devices):
        return "unknown", fstype, [d for d in devices if d]
    backing = "virtual" if any(d["virtual"] for d in devices) else "block"
    return backing, fstype, devices


async def collect_io_limits(
    proc_root: Path = Path("/proc"),
    sys_root: Path = Path("/sys"),
) -> SectionResult:
    """Collect the ``io_limits`` section; never raises (unresolvable = unknown)."""
    try:
        backing, fstype, devices = _classify(proc_root, sys_root)
    except OSError:
        backing, fstype, devices = "unknown", None, []
    return SectionResult(
        name=SECTION,
        facts={"backing": backing, "fstype": fstype},
        metrics={
            "devices": [
                {"name": d["name"], "dev": d["dev"], "slaves": d["slaves"]} for d in devices
            ]
        },
    )
