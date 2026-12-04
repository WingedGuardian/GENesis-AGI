"""Shared in-process implementations for the two synchronous outreach RPCs.

`outreach_send_and_wait` and `provision_grow` block on a live user reply, so they
can only run where the real `OutreachPipeline` (and its single-owner Telegram
reply-waiter) lives — the genesis-server process. These helpers hold that logic
ONCE; two entry points call them with the same live pipeline:

* the `@mcp.tool()` wrappers in ``genesis.mcp.outreach_mcp`` — used when the MCP
  module is initialized in-process with a real pipeline (i.e. inside the server);
* the dashboard HTTP routes (``routes/outreach.py``, ``routes/provision.py``) —
  the bridge the standalone MCP subprocess POSTs to, since its own pipeline is
  ``None``.

Keeping one implementation avoids the drift a duplicated provision body would
invite. Both return plain dicts; callers serialize (``json.dumps`` / ``jsonify``).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from genesis.outreach.types import OutreachCategory, OutreachRequest

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from genesis.outreach.pipeline import OutreachPipeline


async def send_and_wait_via_pipeline(
    pipeline: OutreachPipeline,
    *,
    message: str,
    category: str,
    channel: str,
    timeout_s: float,
) -> dict:
    """Send a message and block for the owner's reply. Returns a JSON-able dict."""
    if channel == "email":
        # An email needs a subject written by its author, and the reply this
        # waits for is a chat reply: email goes through outreach_send.
        return {"status": "refused", "code": "use_outreach_send_for_email"}
    try:
        cat = OutreachCategory(category)
    except ValueError:
        return {"error": f"invalid category '{category}'"}

    req = OutreachRequest(
        category=cat,
        topic=message[:100],
        context=message,
        salience_score=1.0,
        signal_type=category,
        channel=channel,
        # Deliver the caller's message EXACTLY — never run it through the LLM
        # drafter. A send_and_wait message is a literal prompt (frequently an
        # exact instruction the reply is matched against); drafting once
        # inverted one ("please reply with a plain message" -> "...failed").
        verbatim=True,
    )
    result, reply = await pipeline.submit_and_wait(req, timeout_s=float(timeout_s))
    return {
        "outreach_id": result.outreach_id,
        "status": result.status.value,
        "reply": reply,
        "timed_out": reply is None and result.status.value == "delivered",
    }


def _approval_buttons() -> tuple[str | None, object | None]:
    """Approve/Reject inline buttons for a host-change approval, and their key.

    A tap resolves the reply waiter with ``"approve"`` or ``"reject"``
    (``channels/telegram/_handler_messages.py``), which the coordinators'
    ``_approved`` check accepts. Returns ``(None, None)`` where
    python-telegram-bot is absent.
    """
    import uuid

    try:
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    except ImportError:
        return None, None
    key = str(uuid.uuid4())
    return key, InlineKeyboardMarkup([[
        InlineKeyboardButton("Approve", callback_data=f"approve:{key}"),
        InlineKeyboardButton("Reject", callback_data=f"reject:{key}"),
    ]])


async def _ask_owner(pipeline: OutreachPipeline, text: str, timeout_s: float) -> str | None:
    """Ask the owner to approve a host change and wait for the answer.

    Raw (no LLM drafter): the proposal carries exact operational state. It goes
    to the "approval" category, which the Telegram adapter routes to the
    Approvals topic, with Approve/Reject buttons. Only a tap answers it
    (``button_only``). While it waits, a typed decision word or a quote-reply
    to it in that topic gets a "tap the button" reply and resolves nothing,
    neither this ask nor a pending autonomous-CLI request
    (``channels/telegram/_handler_messages.py``). Without buttons nothing can
    approve, so the ask is not sent and reads as no answer.
    """
    waiter_key, keyboard = _approval_buttons()
    if waiter_key is None:
        logger.warning("host-change approval not sent: Telegram buttons unavailable")
        return None
    req = OutreachRequest(
        category=OutreachCategory.APPROVAL, topic=text[:100], context=text,
        salience_score=1.0, signal_type="provision_approval", channel="telegram",
    )
    _result, reply = await pipeline.submit_raw_and_wait(
        text, req, timeout_s=float(timeout_s),
        reply_markup=keyboard, waiter_key=waiter_key, button_only=True,
    )
    return reply


async def _notify_owner(pipeline: OutreachPipeline, text: str) -> None:
    """Fire-and-forget outcome of an approved host change, in the same topic."""
    req = OutreachRequest(
        category=OutreachCategory.APPROVAL, topic=text[:100], context=text,
        salience_score=1.0, signal_type="provision_outcome", channel="telegram",
    )
    await pipeline.submit_raw(text, req)


async def grow_via_pipeline(
    pipeline: OutreachPipeline,
    *,
    kind: str,
    disk: str,
    gib: int,
    mib: int,
    timeout_s: float,
    cpu: int = 0,
) -> dict:
    """Approval-gated disk/RAM grow: ask the owner, and on APPROVE run the host
    guardian execute verb (which re-checks the due-diligence gate). Returns the
    coordinator's result dict; never mutates without an APPROVE reply.
    """
    # Function-local: keep the guardian/observability trees out of the eager
    # dashboard-route import path (routes/__init__ imports every module at
    # blueprint registration) — matches the convention in outreach_mcp.py.
    from genesis.guardian.provisioning.container import (
        coordinate_grow_disk,
        coordinate_grow_memory,
        coordinate_grow_root,
        coordinate_set_container_limits,
    )
    from genesis.observability.health import _load_guardian_remote_from_config

    remote = _load_guardian_remote_from_config()
    if remote is None:
        return {"ok": False, "error": "guardian remote not configured (no guardian_remote.yaml)"}

    async def _ask(text: str) -> str | None:
        return await _ask_owner(pipeline, text, timeout_s)

    async def _notify(text: str) -> None:
        await _notify_owner(pipeline, text)

    if kind == "disk":
        return await coordinate_grow_disk(
            remote, _ask, disk=disk, add_gib=gib, notify=_notify,
        )
    if kind == "memory":
        return await coordinate_grow_memory(remote, _ask, new_mib=mib)
    if kind == "root":
        return await coordinate_grow_root(remote, _ask, new_gb=gib)
    if kind == "limits":
        return await coordinate_set_container_limits(
            remote, _ask, mem_mib=(mib or None), cpu=(cpu or None),
        )
    return {"ok": False, "error": f"invalid kind {kind!r} (disk|memory|root|limits)"}


async def vzdump_via_pipeline(
    pipeline: OutreachPipeline,
    *,
    timeout_s: float,
    wall_s: float = 7200.0,
) -> dict:
    """Approval-gated hypervisor backup (vzdump): ask the owner, on APPROVE
    START the backup and return immediately (two-phase — the dump runs for
    tens of minutes+); a tracked background task polls it to a terminal state
    and messages the outcome. Never mutates without an APPROVE reply.
    """
    from genesis.guardian.provisioning.container import coordinate_vzdump
    from genesis.observability.health import _load_guardian_remote_from_config

    remote = _load_guardian_remote_from_config()
    if remote is None:
        return {"ok": False, "error": "guardian remote not configured (no guardian_remote.yaml)"}

    async def _ask(text: str) -> str | None:
        return await _ask_owner(pipeline, text, timeout_s)

    async def _notify(text: str) -> None:
        await _notify_owner(pipeline, text)

    return await coordinate_vzdump(
        remote, _ask, notify=_notify, vzdump_wall_s=float(wall_s),
    )


async def disk_limits_via_pipeline(
    pipeline: OutreachPipeline,
    *,
    disk: str,
    limits: str,
    timeout_s: float,
) -> dict:
    """Approval-gated Proxmox disk IO limits (#5161): ask the owner with the
    disk's before and after limits, and on APPROVE run the host verb, which
    re-checks and sets them once. Never mutates without an APPROVE reply.

    ``signal_type`` is ``provision_approval``: governance gives it no dedup
    window, so a retried request is asked again rather than suppressed.
    """
    from genesis.guardian.provisioning.container import coordinate_disk_limits
    from genesis.observability.health import _load_guardian_remote_from_config

    remote = _load_guardian_remote_from_config()
    if remote is None:
        return {"ok": False, "error": "guardian remote not configured (no guardian_remote.yaml)"}

    async def _ask(text: str) -> str | None:
        return await _ask_owner(pipeline, text, timeout_s)

    return await coordinate_disk_limits(remote, _ask, disk=disk, limits=limits)

