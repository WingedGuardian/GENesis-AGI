"""Hypervisor disk IO limits: are the VM's disks capped where the hypervisor runs?

A Proxmox VM disk can carry per-disk IO ceilings (``iops_rd``, ``mbps_wr`` and
their burst forms). They are the backstop that stops one VM's burst from
stalling every VM on a shared storage pool, and nothing else shows whether they
are set.

Three readers use this module:

* the host collector (``collectors/host.py``) builds the ``hypervisor_disks``
  section from the guardian's ``provision-status`` answer with
  :func:`section_from_status`;
* the ``hypervisor_disks_unlimited`` posture rule in ``awareness/loop.py`` fires
  on :func:`unlimited_disks`, unless :func:`disabled` says the owner switched it
  off;
* the same loop's hold logic asks :func:`could_alert` whether retained facts
  could have fed that rule.

Read only: nothing here sets a limit.

Stdlib only, and no import of ``genesis.runtime`` (that package's ``__init__``
pulls the whole runtime graph into whichever process collects).
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from genesis.env import genesis_home
from genesis.infra_profile.types import PLANE_HOST, SectionResult

logger = logging.getLogger(__name__)

SLUG = "hypervisor_disks_unlimited"
SECTION = "hypervisor_disks"

#: What ``provision-status`` answers when the install has no provisioning
#: adapter (``guardian/__main__.py``). A permanent state, not a failure.
UNCONFIGURED_ERROR = "provisioning disabled or unconfigured"
UNCONFIGURED_REASON = "hypervisor provisioning is not configured on this install"

DISABLE_ENV = "GENESIS_HYPERVISOR_DISK_LIMITS_DISABLE_FILE"
_DEFAULT_DISABLE_NAME = "hypervisor-disk-limits.disabled"
_warned_overrides: set[str] = set()


def disable_file() -> Path | None:
    """The kill-switch path, or None when the override is unusable.

    The override must be absolute (a leading ``~/`` is expanded): a relative
    path would resolve against whichever process reads it, so it switches
    nothing off and says so in the log.
    """
    raw = os.environ.get(DISABLE_ENV, "").strip()
    if not raw:
        return genesis_home() / _DEFAULT_DISABLE_NAME
    path = Path(raw).expanduser()
    if not path.is_absolute():
        if raw not in _warned_overrides:  # once per value, not every posture run
            _warned_overrides.add(raw)
            logger.warning("%s=%r is not an absolute path; ignoring it", DISABLE_ENV, raw)
        return None
    return path


def disabled() -> bool:
    """True when the kill-switch file exists (a directory there does not count)."""
    path = disable_file()
    try:
        if path is None or not path.exists():
            return False
        if path.is_dir():
            logger.info("%s is a directory, not a kill-switch file; ignoring it", path)
            return False
        return True
    except OSError:
        return False


def warning_detail() -> str:
    """The static detail text for the posture alert (disk names are appended)."""
    return (
        "a VM disk has no Proxmox IO ceiling in force (no iops, mbps or bps rate "
        "that Proxmox turns into a non-zero throttle), so a burst from "
        "this VM can stall every VM sharing its storage pool. Set ceilings above "
        "normal use in the Proxmox GUI (VM > Hardware > Hard Disk > Bandwidth), "
        "or ask Genesis to apply them (the `provision_disk_io_limits` tool, one "
        "disk per approval), then take a profile refresh "
        "(`infrastructure_profile(refresh=true)`). "
        f"No ceilings on purpose? Create {_DEFAULT_DISABLE_NAME} in the Genesis "
        "home (~/.genesis unless GENESIS_HOME is set), or the absolute path "
        f"{DISABLE_ENV} names (a directory or a relative path there is ignored), "
        "and this alert stops at the next posture run"
    )


def _unwrap(status: dict) -> dict:
    """The guardian's own answer inside a failed ``provision-status`` call.

    The guardian exits 1 whenever its answer says ``ok: false``, and
    ``GuardianRemote._as_json`` then carries that answer's JSON line as a
    STRING in ``error``. Decode it once here, so the unconfigured sentinel is
    read from the answer itself. ``_as_json`` keeps only the first 300
    characters, so a longer answer (an undetected capacity carries the whole
    capacity and backup blocks) no longer parses: it, and anything else that
    is not a JSON object (an SSH error, a timeout), is returned as is and
    reads as ``failed`` with the raw text as its detail.
    """
    raw = status.get("error")
    if isinstance(raw, str) and raw.lstrip().startswith("{"):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return status
        if isinstance(parsed, dict):
            return parsed
    return status


def section_from_status(status: Any) -> SectionResult:
    """Build the ``hypervisor_disks`` section from a ``provision-status`` answer.

    ``ok`` carries ``{"disks": {name: {key: value}}}``. ``unavailable`` means
    Genesis cannot read the limits here, for a reason that is not a fault:
    provisioning unconfigured, a guardian that predates the field, or an
    in-force read the host could not make. Anything else is ``failed``.
    """
    if not isinstance(status, dict):
        return SectionResult.failed(SECTION, f"unexpected payload: {status!r}", plane=PLANE_HOST)
    if not status.get("ok"):
        inner = _unwrap(status)
        error = str(inner.get("error") or "")
        if error == UNCONFIGURED_ERROR:
            return SectionResult.unavailable(SECTION, UNCONFIGURED_REASON)
        capacity = inner.get("capacity")
        cap_detail = capacity.get("detail") if isinstance(capacity, dict) else None
        detail = error or str(cap_detail or "no response")
        return SectionResult.failed(SECTION, f"provision-status: {detail[:200]}", plane=PLANE_HOST)
    capacity = status.get("capacity")
    if not isinstance(capacity, dict):
        return SectionResult.failed(
            SECTION, "provision-status carried no capacity", plane=PLANE_HOST
        )
    if "disk_limits" not in capacity:
        return SectionResult.unavailable(
            SECTION,
            "missing from provision-status: guardian predates the disk limits read",
        )
    limits = capacity.get("disk_limits")
    if limits is None:
        detail = str(capacity.get("disk_limits_detail") or "in-force read unavailable")
        return SectionResult.unavailable(SECTION, detail[:200])
    if not isinstance(limits, dict):
        return SectionResult.failed(
            SECTION, f"unexpected disk_limits: {limits!r}", plane=PLANE_HOST
        )
    disks = {
        str(name): {str(k): str(v) for k, v in sorted(keys.items())}
        for name, keys in sorted(limits.items())
        if isinstance(keys, dict)
    }
    return SectionResult(name=SECTION, plane=PLANE_HOST, facts={"disks": disks})


# The keys that put a ceiling on a disk, judged the way Proxmox applies them
# (qemu-server, read 2026-11-29). Drive.pm parse_drive first rewrites the
# deprecated bps/bps_rd/bps_wr byte forms as mbps* at three decimals; then
# Blockdev.pm generate_throttle_group emits a QEMU throttle limit only for a
# value that is non-zero after int(): iops* as given, mbps* times 1048576. So
# iops=0 or a value that rounds to zero caps nothing, and a *_max burst key alone
# caps nothing either (QEMU refuses a burst limit without its base rate).
_CEILING_KEYS = (
    "iops", "iops_rd", "iops_wr", "mbps", "mbps_rd", "mbps_wr", "bps", "bps_rd", "bps_wr",
)
_MIB = 1024 * 1024


def _effective(key: str, raw: Any) -> int:
    """The throttle value Proxmox would emit for one base rate key."""
    value = float(raw)
    if key.startswith("bps"):
        key, value = "m" + key, round(value / _MIB, 3)
    return int(value * _MIB) if key.startswith("mbps") else int(value)


def _has_ceiling(keys: dict) -> bool:
    """True when at least one base rate key becomes a non-zero throttle limit."""
    for key in _CEILING_KEYS:
        if key not in keys:
            continue
        try:
            if _effective(key, keys[key]) > 0:
                return True
        except (TypeError, ValueError, OverflowError):
            continue  # Proxmox validates these on write; an unreadable one caps nothing here
    return False


def unlimited_disks(facts: Any) -> list[str]:
    """Sorted names of the disks with no effective IO ceiling (#5161).

    Key presence is not enough: ``iops=0``, a value that rounds to zero, or a
    burst key alone sets no throttle (see ``_CEILING_KEYS``).
    """
    disks = facts.get("disks") if isinstance(facts, dict) else None
    if not isinstance(disks, dict):
        return []
    return sorted(
        name for name, keys in disks.items() if isinstance(keys, dict) and not _has_ceiling(keys)
    )


def could_alert(section: dict) -> bool:
    """Whether a retained (not-ok) section could have fed the posture rule.

    False when the rule is switched off, and when provisioning is unconfigured:
    that is a permanent state, so holding an earlier alert would freeze it
    (#5161).
    """
    if disabled() or section.get("error") == UNCONFIGURED_REASON:
        return False
    return bool(unlimited_disks(section.get("facts")))
