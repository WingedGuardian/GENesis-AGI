"""MCP RPC shim: approval-gated hypervisor grow, run in the server process.

The standalone MCP subprocess has no `OutreachPipeline` (it bootstraps with
`pipeline=None`), so `provision_grow` there can't ask the owner for approval.
This route is the bridge: the MCP tool POSTs here, and `@_async_route`
dispatches the handler onto the runtime event loop that owns the live pipeline
and its single-owner Telegram reply-waiter.

Access posture (deliberate, see also `routes/outreach.py`): this is a plain
`/api/*` route, and — like the rest of the dashboard API — it is reachable by
LAN clients via the incus `0.0.0.0:5000 → 127.0.0.1:5000` proxy, which makes
every request present as loopback (so an IP guard would be non-functional). No
extra auth is added here: the operation is intrinsically **owner-approval-gated**
— it sends an Approve/Reject button prompt to the owner's Approvals topic and
only on a tapped Approve runs the host execute verb (which re-checks the guardian
due-diligence gate). A LAN caller can at worst prompt the owner; nothing mutates
without the owner's reply.
"""

from __future__ import annotations

import logging

from flask import jsonify, request

from genesis.dashboard._blueprint import _async_route, blueprint

logger = logging.getLogger(__name__)


@blueprint.route("/api/genesis/provision/grow", methods=["POST"])
@_async_route
async def provision_grow_rpc():
    """Grow this VM's disk or RAM from the hypervisor — approval-gated.

    Body: {kind: "disk"|"memory", disk, gib, mib, timeout_seconds}. Blocks until
    the owner taps Approve/Reject (or the timeout). Returns the coordinator dict.
    """
    from genesis.outreach.rpc import grow_via_pipeline
    from genesis.runtime import GenesisRuntime

    rt = GenesisRuntime.instance()
    if not rt.is_bootstrapped or rt.outreach_pipeline is None:
        return jsonify({"ok": False, "error": "outreach pipeline not ready"}), 503

    data = request.get_json(silent=True) or {}
    result = await grow_via_pipeline(
        rt.outreach_pipeline,
        kind=data.get("kind", "disk"),
        disk=data.get("disk", "scsi1"),
        gib=int(data.get("gib", 0)),
        mib=int(data.get("mib", 0)),
        cpu=int(data.get("cpu", 0)),
        timeout_s=float(data.get("timeout_seconds", 1800)),
    )
    return jsonify(result)


@blueprint.route("/api/genesis/provision/vzdump", methods=["POST"])
@_async_route
async def provision_vzdump_rpc():
    """Take a hypervisor backup (vzdump) — approval-gated, two-phase.

    Body: {timeout_seconds, wall_seconds}. Blocks only for the Approve/Reject
    tap + the start verb, then returns {stage: "started", upid}; a tracked
    background task on the runtime loop polls verification and messages the
    outcome. Same access posture as /provision/grow above: intrinsically
    owner-approval-gated; a LAN caller can at worst prompt the owner.
    """
    from genesis.outreach.rpc import vzdump_via_pipeline
    from genesis.runtime import GenesisRuntime

    rt = GenesisRuntime.instance()
    if not rt.is_bootstrapped or rt.outreach_pipeline is None:
        return jsonify({"ok": False, "error": "outreach pipeline not ready"}), 503

    data = request.get_json(silent=True) or {}
    result = await vzdump_via_pipeline(
        rt.outreach_pipeline,
        timeout_s=float(data.get("timeout_seconds", 1800)),
        wall_s=float(data.get("wall_seconds", 7200)),
    )
    return jsonify(result)


@blueprint.route("/api/genesis/provision/disk_limits", methods=["POST"])
@_async_route
async def provision_disk_limits_rpc():
    """Set one Proxmox VM disk's IO limits (#5161), approval-gated.

    Body: {disk, limits, timeout_seconds}. Blocks for the Approve/Reject tap and
    the host verb, then returns its outcome. Same access posture as
    /provision/grow above: intrinsically owner-approval-gated; a LAN caller can
    at worst prompt the owner.
    """
    from genesis.outreach.rpc import disk_limits_via_pipeline
    from genesis.runtime import GenesisRuntime

    rt = GenesisRuntime.instance()
    if not rt.is_bootstrapped or rt.outreach_pipeline is None:
        return jsonify({"ok": False, "error": "outreach pipeline not ready"}), 503

    data = request.get_json(silent=True) or {}
    result = await disk_limits_via_pipeline(
        rt.outreach_pipeline,
        disk=str(data.get("disk", "")),
        limits=str(data.get("limits", "")),
        timeout_s=float(data.get("timeout_seconds", 1800)),
    )
    return jsonify(result)

