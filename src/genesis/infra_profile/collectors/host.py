"""Host/hypervisor-plane collection via the guardian SSH gateway.

``GuardianRemote.host_profile()`` (gateway verb ``host-profile``) returns one
raw JSON blob gathered host-side by ``guardian/host_profile.py``; this module
owns the facts/metrics split — stable identity/topology goes in ``facts``
(hashed → drift detection + annotation pinning), volatile readings go in
``metrics`` (rendered, never hashed).

Degradation contract (stable API since PR1): with no guardian configured, a
pre-redeploy gateway (``denied``), an SSH failure, or a host-side error, every
host section is ``unavailable`` with a reason and ``available`` is False —
consumers (renderer, sentinel digest) never special-case the rollout.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from genesis.infra_profile import hypervisor_disks
from genesis.infra_profile.types import PLANE_HOST, SectionResult

logger = logging.getLogger(__name__)

HOST_SECTIONS = (
    "host_system",
    "host_storage_pool",
    "host_virt",
    "host_time",
    "container_disk_limits",
)
# Every host-plane section, including those built from another gateway answer
# than the host-profile blob (``hypervisor_disks``, from provision-status).
ALL_HOST_SECTIONS = (*HOST_SECTIONS, hypervisor_disks.SECTION)


def _unavailable(reason: str) -> tuple[bool, str, list[SectionResult]]:
    return (
        False,
        reason,
        [SectionResult.unavailable(name, reason, plane=PLANE_HOST) for name in ALL_HOST_SECTIONS],
    )


async def _call(remote, method: str):
    """Await ``remote.<method>()``, returning (not raising) any exception.

    The attribute lookup happens inside, so a remote built before ``method``
    existed degrades like any other failed call instead of raising out of
    the gather before it starts.
    """
    try:
        return await getattr(remote, method)()
    except Exception as exc:  # noqa: BLE001 — plane degradation, never a raise
        return exc


def _split(name: str, raw: dict[str, Any], fact_keys: frozenset[str]) -> SectionResult:
    """Split one raw host sub-dict into a SectionResult by fact-key membership.

    A host-side per-section failure arrives as ``{"error": ...}`` — surfaced
    as an error section (prior facts/hash are preserved by the merge in
    ``service.py``, same contract as a failed container collector).
    """
    if not isinstance(raw, dict):
        return SectionResult.failed(name, f"unexpected payload: {raw!r}", plane=PLANE_HOST)
    # "error" is a RESERVED key at this boundary — its presence marks a
    # host-side section failure even alongside partial data (a partial dict
    # silently filed under metrics would render a failure as a healthy
    # reading — review 2026-07-13).
    if "error" in raw:
        return SectionResult.failed(name, str(raw["error"]), plane=PLANE_HOST)
    # A section that cannot apply on this host (no incus, say) says so with a
    # reason: unavailable, not failed, so it never reads as a fault.
    if set(raw) == {"unavailable"}:
        return SectionResult.unavailable(name, str(raw["unavailable"]), plane=PLANE_HOST)
    facts = {k: v for k, v in raw.items() if k in fact_keys}
    metrics = {k: v for k, v in raw.items() if k not in fact_keys}
    return SectionResult(name=name, plane=PLANE_HOST, facts=facts, metrics=metrics)


# Facts = slow-changing configuration/topology; everything else in the blob is
# a volatile reading. Deliberately allowlists (not blocklists) so a NEW field
# added host-side lands in metrics — never silently hash-churning facts across
# a version skew between host and container.
_SYSTEM_FACTS = frozenset(
    {
        "mem_total_kb",
        # Host swap total: topology (the container's pressure-relief valve —
        # its disappearance is exactly the 2026-07 wedge precondition, worth
        # a drift observation). swap_free_kb stays a metric.
        "swap_total_kb",
        "nproc",
        "kernel_release",
        "architecture",
        "hostname",
        "os_pretty_name",
    }
)
# Pool percentages/free-space are volatile. `detected` flipping IS a topology
# signal (measurement path broke or backend changed) — worth a drift
# observation, so it lives in facts. `detail` looks identity-ish but embeds
# the live data%/meta% numbers (verified live: "lvm vg0 data=61.19 meta=42.6")
# — hashing it would churn every refresh, so it is a metric.
_STORAGE_FACTS = frozenset({"detected", "pool_name"})
_VIRT_FACTS = frozenset(
    {
        "incus_client_version",
        "incus_server_version",
        "container_name",
        "container_limits",
        "detect_virt",
        "pve_version",
        "smartctl_present",
    }
)

# Host clock sync health. The bucketed `ntp_sync_state` (synced/degraded/
# unsynced — composited host-side from daemon liveness + the kernel flag) is
# the drift signal: a flip means the host stopped disciplining the clock the
# container shares. The raw `ntp_synchronized_flag` stays a metric — it
# mirrors the kernel STA_UNSYNC bit, which flaps independently of daemon
# health and can lie for hours after a daemon dies.
_TIME_FACTS = frozenset(
    {
        "timezone",
        "ntp_service",
        "ntp_enabled",
        "ntp_sync_state",
    }
)

# Container disk IO limits: what Incus has configured is a fact; the host-side
# io.max reading is a metric, so a read hiccup (a container restart, a sudo
# failure) flipping it between empty and unreadable mints no drift.
_CONTAINER_DISK_FACTS = frozenset({"configured", "root_limits", "cc_tmp_limits"})

_FACT_KEYS = {
    "host_system": _SYSTEM_FACTS,
    "host_storage_pool": _STORAGE_FACTS,
    "host_virt": _VIRT_FACTS,
    "host_time": _TIME_FACTS,
    "container_disk_limits": _CONTAINER_DISK_FACTS,
}


async def collect_host(guardian_remote=None) -> tuple[bool, str | None, list[SectionResult]]:
    """Collect host-plane sections.

    Returns ``(available, reason, sections)``.
    """
    if guardian_remote is None:
        return _unavailable("no guardian configured on this install")

    # Two independent gateway reads, concurrent so the plane's worst case is
    # the slower one, not their sum. provision-status carries the hypervisor
    # disk limits (its own 60 s budget; kept out of host-profile's 45 s).
    blob, status = await asyncio.gather(
        _call(guardian_remote, "host_profile"),
        _call(guardian_remote, "provision_status"),
    )
    if isinstance(blob, Exception):
        logger.warning("infra_profile: host_profile call raised", exc_info=blob)
        return _unavailable(f"host-profile call failed: {blob!r}")
    if isinstance(status, Exception):
        logger.warning("infra_profile: provision_status call raised", exc_info=status)
        status = {"ok": False, "error": f"provision-status call failed: {status!r}"}

    if not isinstance(blob, dict) or not blob.get("ok"):
        error = "no response"
        if isinstance(blob, dict):
            error = str(blob.get("error") or blob.get("raw") or "no response")
        # A pre-redeploy gateway answers its unknown-verb default — the JSON
        # sentinel {"ok": false, "error": "denied"}, which _as_json embeds RAW
        # in the error field. Match the QUOTED form only: an SSH auth failure
        # ('Permission denied (publickey)') also contains bare 'denied' and
        # must NOT be masked as a benign not-deployed state (review 2026-07-13).
        if '"denied"' in error:
            error = "host-profile gateway verb not deployed on host yet"
        return _unavailable(error[:200])

    sections = []
    for name in HOST_SECTIONS:
        raw = blob.get(name)
        if raw is None:
            # Key absent from an ok blob ⇔ the deployed guardian predates this
            # section (every gathered section is emitted, even on failure).
            # Unavailable — NOT empty-ok — so the persisted hash stays None and
            # the facts arriving after the guardian redeploy read as a new
            # section, not drift (Codex P2 #1087: hashing {} here turned the
            # rollout itself into a phantom infrastructure_drift observation).
            sections.append(
                SectionResult.unavailable(
                    name,
                    "missing from host profile — guardian predates this section",
                    plane=PLANE_HOST,
                )
            )
            continue
        sections.append(_split(name, raw, _FACT_KEYS[name]))
    sections.append(hypervisor_disks.section_from_status(status))
    return (True, None, sections)
