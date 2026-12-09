"""Container disk IO limits: can the limits Incus is given take effect here?

``host-setup.sh`` sets ``limits.read``/``limits.write`` on the container's root
disk device, and ``cc_tmp_volume.sh`` mirrors them onto the cc-tmp volume.
Incus accepting the setting says nothing about whether it applies: per the
Incus storage documentation, disk limits "will not apply to file systems that
are backed by virtual devices (for example, device mapper)", and on a physical
device the kernel either holds them in the container cgroup's ``io.max`` or it
does not.

Two profile sections feed this module:

* ``io_limits`` (container plane, ``collectors/io_limits_facts.py``): the root
  filesystem's backing class (``virtual``, ``block`` or ``unknown``), with the
  backing devices as metrics;
* ``container_disk_limits`` (host plane, ``guardian/host_profile.py``): which
  root-device limits are configured, and the host-side ``io.max`` reading.

The posture rules in ``awareness/loop.py`` take their verdict from
:func:`findings`, their texts from :func:`warning_detail`, and their hold check
from :func:`could_alert`. Read only: nothing here sets or changes a limit.

Stdlib only, and no import of ``genesis.runtime``.
"""

from __future__ import annotations

from typing import Any

SLUG_INERT = "container_io_limits_inert"
SLUG_UNSET = "container_io_limits_unset"
SLUG_UNENFORCED = "container_io_limits_unenforced"
SLUG_UNVERIFIED = "container_io_limits_unverified"
SLUGS = (SLUG_INERT, SLUG_UNSET, SLUG_UNENFORCED, SLUG_UNVERIFIED)

CONTAINER_SECTION = "io_limits"
HOST_SECTION = "container_disk_limits"

_DETAILS = {
    SLUG_INERT: (
        "the container's root filesystem sits on a virtual block device "
        "(device-mapper, loop, md...), where Incus disk limits cannot apply, so "
        "the root device's limits.read/limits.write, and the cc-tmp volume's "
        "mirrored limits, have no effect. Nothing to fix here: the backstop on "
        "this storage is the hypervisor's per-VM disk IO limits, which can be "
        "checked where the hypervisor is Proxmox"
    ),
    SLUG_UNSET: (
        "the container's root filesystem is on a physical block device, but its "
        "Incus root disk device has no IO limits (limits.read, limits.write or "
        "limits.max), so one IO storm can saturate the disk the host depends "
        "on. Set them as scripts/host-setup.sh does: `incus config device "
        "override <container> <root-device> limits.read=<rate>` when the root "
        "device comes from a profile, otherwise `incus config device set "
        "<container> <root-device> limits.read <rate>`, and the same for "
        "limits.write; then take a profile refresh"
    ),
    SLUG_UNENFORCED: (
        "the container's root disk device has IO limits configured in Incus, "
        "but the host kernel holds none for the container (its cgroup io.max "
        "is empty), so the limits are not in force. Check the Incus storage "
        "pool's backing, and whether anything rewrote the cgroup's io.max"
    ),
    SLUG_UNVERIFIED: (
        "the container's root disk device has IO limits configured in Incus, but "
        "the guardian could not read the container cgroup's io.max on the host "
        "(for example the container stopped, or no passwordless `sudo -n cat`), so "
        "whether "
        "the kernel holds them is unknown. Informational: it clears at the next "
        "profile refresh that reads io.max"
    ),
}


def warning_detail(slug: str) -> str:
    """The static detail text for one of :data:`SLUGS` (devices are appended)."""
    return _DETAILS[slug]


def findings(
    io_facts: dict,
    host_facts: dict,
    host_metrics: dict,
    container: Any = None,
) -> list[str]:
    """The slug the backing-class table gives, as a list (empty = silent).

    ``io_facts`` and ``host_facts``/``host_metrics`` are the CURRENT (``ok``)
    sections' values; an unavailable or failed section arrives as ``{}``.
    ``container`` is the profile's ``virt.container`` fact: the note about
    Incus limits is only true inside an Incus (lxc) container, so an LVM root
    on bare metal or a plain VM stays silent (#4691).
    """
    backing = io_facts.get("backing")
    if backing == "virtual":
        return [SLUG_INERT] if container == "lxc" else []
    if backing != "block" or not host_facts:
        return []
    configured = host_facts.get("configured")
    if configured is False:
        return [SLUG_UNSET]
    if configured is True and host_metrics.get("io_max") == "empty":
        return [SLUG_UNENFORCED]
    if configured is True and host_metrics.get("io_max") == "unreadable":
        # Not an all-clear: one failed read must not resolve an open alert.
        return [SLUG_UNVERIFIED]
    return []


def device_names(io_metrics: Any) -> list[str]:
    """``dm-7 (sdx3, sdy)``-style names of the backing devices, for the text."""
    devices = io_metrics.get("devices") if isinstance(io_metrics, dict) else None
    if not isinstance(devices, list):
        return []
    names = []
    for device in devices:
        if not isinstance(device, dict) or not device.get("name"):
            continue
        slaves = [str(s) for s in device.get("slaves") or []]
        names.append(f"{device['name']} ({', '.join(slaves)})" if slaves else str(device["name"]))
    return names


def _section_backing(section: Any) -> Any:
    facts = section.get("facts") if isinstance(section, dict) else None
    return facts.get("backing") if isinstance(facts, dict) else None


def could_alert(plane: str, section: dict, sections: dict) -> bool:
    """Whether a retained (not-ok) section could have fed a REAL alert.

    Only physical block backing can raise one; the inert note never needs the
    hold. So a failing host section on virtual storage holds nothing, and a
    failing container section holds only when its retained backing was block.
    """
    if plane == CONTAINER_SECTION:
        return _section_backing(section) == "block"
    if _section_backing(sections.get(CONTAINER_SECTION)) != "block":
        return False
    facts = section.get("facts") if isinstance(section.get("facts"), dict) else {}
    metrics = section.get("metrics") if isinstance(section.get("metrics"), dict) else {}
    return facts.get("configured") is False or (
        facts.get("configured") is True and metrics.get("io_max") == "empty"
    )
