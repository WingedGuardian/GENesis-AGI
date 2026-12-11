"""Tests for the shared in-process RPC implementations (outreach/rpc.py) used by
both the MCP tools (in-server) and the dashboard bridge routes."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from genesis.outreach.rpc import grow_via_pipeline, send_and_wait_via_pipeline


@pytest.mark.asyncio
async def test_send_and_wait_via_pipeline_invalid_category():
    result = await send_and_wait_via_pipeline(
        AsyncMock(), message="hi", category="nope", channel="telegram", timeout_s=5,
    )
    assert "invalid category" in result["error"].lower()


@pytest.mark.asyncio
async def test_send_and_wait_via_pipeline_delivers():
    res = MagicMock()
    res.outreach_id = "o-1"
    res.status.value = "delivered"
    pipe = AsyncMock()
    pipe.submit_and_wait = AsyncMock(return_value=(res, "approved"))

    out = await send_and_wait_via_pipeline(
        pipe, message="approve?", category="blocker", channel="telegram", timeout_s=30,
    )
    assert out == {"outreach_id": "o-1", "status": "delivered",
                   "reply": "approved", "timed_out": False}
    # timeout threaded through as a float
    assert pipe.submit_and_wait.call_args.kwargs["timeout_s"] == 30.0
    # The caller's message is delivered VERBATIM — never LLM-rewritten. A
    # send_and_wait message is a literal prompt (often an exact instruction to
    # reply to); the drafter once inverted one ("please reply..." -> "...failed").
    assert pipe.submit_and_wait.call_args.args[0].verbatim is True
    assert pipe.submit_and_wait.call_args.args[0].context == "approve?"


@pytest.mark.asyncio
async def test_send_and_wait_via_pipeline_full_message_survives_topic_truncation():
    """The 100-char topic cap must not truncate the delivered message: verbatim
    delivers `context` (full message), while topic stays the short label."""
    res = MagicMock()
    res.outreach_id = "o-2"
    res.status.value = "delivered"
    pipe = AsyncMock()
    pipe.submit_and_wait = AsyncMock(return_value=(res, None))
    long_msg = "A" * 250

    await send_and_wait_via_pipeline(
        pipe, message=long_msg, category="blocker", channel="telegram", timeout_s=5,
    )
    req = pipe.submit_and_wait.call_args.args[0]
    assert req.verbatim is True
    assert req.context == long_msg  # full message preserved for verbatim delivery
    assert len(req.topic) <= 100  # label only


@pytest.mark.asyncio
async def test_grow_via_pipeline_no_remote_returns_clean_error():
    with patch("genesis.observability.health._load_guardian_remote_from_config",
               return_value=None):
        out = await grow_via_pipeline(
            AsyncMock(), kind="disk", disk="scsi1", gib=1, mib=0, timeout_s=5,
        )
    assert out["ok"] is False
    assert "guardian remote not configured" in out["error"]


@pytest.mark.asyncio
async def test_grow_via_pipeline_disk_asks_then_executes():
    remote = MagicMock()
    coord = AsyncMock(return_value={"ok": True, "stage": "executed"})
    with patch("genesis.observability.health._load_guardian_remote_from_config",
               return_value=remote), \
         patch("genesis.guardian.provisioning.container.coordinate_grow_disk", coord):
        out = await grow_via_pipeline(
            AsyncMock(), kind="disk", disk="scsi1", gib=2, mib=0, timeout_s=5,
        )
    assert out == {"ok": True, "stage": "executed"}
    # coordinate_grow_disk(remote, _ask, disk=..., add_gib=...)
    assert coord.call_args.args[0] is remote
    kwargs = dict(coord.call_args.kwargs)
    notify = kwargs.pop("notify")
    assert callable(notify), "chain outcomes need the fire-and-forget notifier"
    assert kwargs == {"disk": "scsi1", "add_gib": 2}


@pytest.mark.asyncio
async def test_grow_via_pipeline_invalid_kind():
    with patch("genesis.observability.health._load_guardian_remote_from_config",
               return_value=MagicMock()):
        out = await grow_via_pipeline(
            AsyncMock(), kind="bogus", disk="scsi1", gib=1, mib=0, timeout_s=5,
        )
    assert out["ok"] is False
    assert "invalid kind" in out["error"]


@pytest.mark.asyncio
async def test_grow_via_pipeline_root_asks_then_executes():
    remote = MagicMock()
    coord = AsyncMock(return_value={"ok": True, "verified": True})
    with patch("genesis.observability.health._load_guardian_remote_from_config",
               return_value=remote), \
         patch("genesis.guardian.provisioning.container.coordinate_grow_root", coord):
        out = await grow_via_pipeline(
            AsyncMock(), kind="root", disk="scsi1", gib=40, mib=0, timeout_s=5,
        )
    assert out["ok"] is True
    assert coord.call_args.kwargs == {"new_gb": 40}


@pytest.mark.asyncio
async def test_grow_via_pipeline_limits_passes_mem_and_cpu():
    remote = MagicMock()
    coord = AsyncMock(return_value={"ok": True})
    with patch("genesis.observability.health._load_guardian_remote_from_config",
               return_value=remote), \
         patch("genesis.guardian.provisioning.container.coordinate_set_container_limits", coord):
        out = await grow_via_pipeline(
            AsyncMock(), kind="limits", disk="scsi1", gib=0, mib=20480, cpu=4, timeout_s=5,
        )
    assert out["ok"] is True
    assert coord.call_args.kwargs == {"mem_mib": 20480, "cpu": 4}


@pytest.mark.asyncio
async def test_send_and_wait_refuses_email():
    pipe = AsyncMock()
    out = await send_and_wait_via_pipeline(
        pipe, message="approve?", category="blocker", channel="email", timeout_s=5,
    )
    assert out == {"status": "refused", "code": "use_outreach_send_for_email"}
    pipe.submit_and_wait.assert_not_called()


# --- Host-change approvals: Approve/Reject buttons in the Approvals topic ---


def _capture_ask(coord_name):
    """Patch a coordinator so the test can call the _ask/_notify it was given."""
    seen = {}

    async def fake(remote, ask, **kwargs):
        seen["ask"] = ask
        seen["notify"] = kwargs.get("notify")
        return {"ok": True}

    return seen, patch(f"genesis.guardian.provisioning.container.{coord_name}", fake)


def _pipe(reply="approve"):
    res = MagicMock()
    pipe = AsyncMock()
    pipe.submit_raw_and_wait = AsyncMock(return_value=(res, reply))
    return pipe


def _assert_button_ask(pipe):
    from genesis.outreach.types import OutreachCategory

    call = pipe.submit_raw_and_wait.call_args
    req = call.args[1]
    assert req.category is OutreachCategory.APPROVAL
    assert req.signal_type == "provision_approval"
    key = call.kwargs["waiter_key"]
    assert key
    # Only a tap answers: no typed or quote-replied text may resolve it.
    assert call.kwargs["button_only"] is True
    buttons = call.kwargs["reply_markup"].inline_keyboard[0]
    assert [(b.text, b.callback_data) for b in buttons] == [
        ("Approve", f"approve:{key}"), ("Reject", f"reject:{key}"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,coord", [
    ("disk", "coordinate_grow_disk"),
    ("memory", "coordinate_grow_memory"),
    ("root", "coordinate_grow_root"),
    ("limits", "coordinate_set_container_limits"),
])
async def test_grow_asks_with_buttons_in_approvals(kind, coord):
    pipe = _pipe()
    seen, patcher = _capture_ask(coord)
    with patch("genesis.observability.health._load_guardian_remote_from_config",
               return_value=MagicMock()), patcher:
        await grow_via_pipeline(pipe, kind=kind, disk="scsi1", gib=1, mib=1024, cpu=2, timeout_s=7)
    assert await seen["ask"]("proposal") == "approve"
    _assert_button_ask(pipe)
    assert pipe.submit_raw_and_wait.call_args.kwargs["timeout_s"] == 7.0


@pytest.mark.asyncio
async def test_vzdump_and_disk_limits_ask_with_buttons_in_approvals():
    from genesis.outreach.rpc import disk_limits_via_pipeline, vzdump_via_pipeline

    for fn, coord, kwargs in (
        (vzdump_via_pipeline, "coordinate_vzdump", {}),
        (disk_limits_via_pipeline, "coordinate_disk_limits", {"disk": "scsi1", "limits": "mbps_rd=1"}),
    ):
        pipe = _pipe()
        seen, patcher = _capture_ask(coord)
        with patch("genesis.observability.health._load_guardian_remote_from_config",
                   return_value=MagicMock()), patcher:
            await fn(pipe, timeout_s=5, **kwargs)
        await seen["ask"]("proposal")
        _assert_button_ask(pipe)


@pytest.mark.asyncio
async def test_outcome_notices_go_to_the_approvals_topic_too():
    from genesis.outreach.types import OutreachCategory

    pipe = _pipe()
    seen, patcher = _capture_ask("coordinate_grow_disk")
    with patch("genesis.observability.health._load_guardian_remote_from_config",
               return_value=MagicMock()), patcher:
        await grow_via_pipeline(pipe, kind="disk", disk="scsi1", gib=1, mib=0, timeout_s=5)
    await seen["notify"]("done")
    req = pipe.submit_raw.call_args.args[1]
    assert req.category is OutreachCategory.APPROVAL
    assert req.signal_type == "provision_outcome"


@pytest.mark.asyncio
@pytest.mark.parametrize("button,approved", [("approve", True), ("reject", False)])
async def test_a_tapped_button_reaches_the_coordinators_approval_check(button, approved):
    """Drive the real callback handler: the value a tap resolves the waiter with
    is what the coordinators' _approved check must accept (Approve) or refuse."""
    from genesis.channels.telegram._handler_messages import handle_callback_query
    from genesis.guardian.provisioning.container import _approved
    from genesis.outreach.reply_waiter import ReplyWaiter

    waiter = ReplyWaiter()
    future = waiter.register("k-1")
    ctx = MagicMock()
    ctx.reply_waiter = waiter
    ctx.authorized = MagicMock(return_value=True)
    update = MagicMock()
    update.effective_user.id = 1
    query = AsyncMock()
    query.data = f"{button}:k-1"
    query.message.text_html = "proposal"
    update.callback_query = query

    await handle_callback_query(ctx, update, MagicMock())
    assert _approved(future.result()) is approved


def test_approval_category_routes_to_the_approvals_topic():
    from genesis.channels.telegram.topics import TopicManager

    tm = TopicManager.__new__(TopicManager)
    assert tm.resolve_outreach_category("approval") == "approvals"
