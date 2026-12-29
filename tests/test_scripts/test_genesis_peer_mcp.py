"""The standalone same-owner A2A client (scripts/genesis_peer_mcp.py).

Driven against an in-process httpx MockTransport that speaks the documented
peer contract (docs/reference/agent-conversations.md and agent-outbox.md), so
no server runs.
"""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import json
import sys
import uuid
from pathlib import Path

import httpx
import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "genesis_peer_mcp.py"


@pytest.fixture
def peer(monkeypatch):
    spec = importlib.util.spec_from_file_location("genesis_peer_mcp", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    # dataclasses resolve their module through sys.modules.
    monkeypatch.setitem(sys.modules, spec.name, mod)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "POLL_S", 0)
    monkeypatch.setattr(mod, "RETRY_S", 0)
    return mod


def _bind(mod, monkeypatch, handler):
    calls = []

    def record(request):
        calls.append(request)
        return handler(request, len(calls))

    def client():
        return httpx.AsyncClient(
            base_url="https://peer.test/v1/agent/a2a",
            transport=httpx.MockTransport(record),
            headers={"Authorization": "Bearer t", "A2A-Version": "1.0"},
        )

    monkeypatch.setattr(mod, "_client", client)
    return calls


def _fn(tool):
    return getattr(tool, "fn", tool)


def _task(state, **meta):
    return {
        "id": "task-1",
        "contextId": "ctx-1",
        "status": {"state": state, "timestamp": "2026-10-26T00:00:00Z"},
        "metadata": meta,
    }


def _sends(calls):
    return [json.loads(c.content) for c in calls if c.url.path.endswith("/message:send")]


async def test_send_503_is_retried_with_the_same_message_id_then_polled(peer, monkeypatch):
    def handler(request, n):
        path = request.url.path
        if path.endswith("/message:send"):
            if n == 1:
                return httpx.Response(503, json={"code": "not_ready", "taskId": "task-1"})
            return httpx.Response(200, json={"task": _task("TASK_STATE_SUBMITTED")})
        if path.endswith("/tasks/task-1"):
            return httpx.Response(200, json=_task("TASK_STATE_COMPLETED"))
        if path.endswith("/tasks/task-1/result"):
            return httpx.Response(200, text="full answer")
        return httpx.Response(404)

    calls = _bind(peer, monkeypatch, handler)
    out = await _fn(peer.genesis_ask)("hello", wait_s=5)

    sends = _sends(calls)
    assert len(sends) == 2
    assert sends[0]["message"]["messageId"] == sends[1]["message"]["messageId"]
    assert sends[0]["configuration"] == {"returnImmediately": True}
    assert out["state"] == "TASK_STATE_COMPLETED"
    assert out["reply"] == "full answer"
    assert out["reply_is_summary"] is False
    assert out["message_id"] == sends[0]["message"]["messageId"]


async def test_send_that_stays_503_reports_the_error_and_the_retry_id(peer, monkeypatch):
    def handler(request, n):
        return httpx.Response(503, json={"code": "not_ready"})

    calls = _bind(peer, monkeypatch, handler)
    out = await _fn(peer.genesis_ask)("hello", wait_s=5)

    sends = _sends(calls)
    assert len(sends) == peer.SEND_ATTEMPTS
    assert {s["message"]["messageId"] for s in sends} == {out["message_id"]}
    assert out["status"] == 503


async def test_task_unknown_at_the_deadline_points_at_a_same_id_retry(peer, monkeypatch):
    def handler(request, n):
        if request.url.path.endswith("/message:send"):
            return httpx.Response(503, json={"code": "not_ready", "taskId": "task-1"})
        return httpx.Response(404, json={"code": "not_found"})

    _bind(peer, monkeypatch, handler)
    out = await _fn(peer.genesis_ask)("hello", wait_s=0)

    assert out["state"] == "NOT_YET_KNOWN"
    assert "this message_id" in out["note"]


async def test_transient_503_while_polling_keeps_waiting(peer, monkeypatch):
    def handler(request, n):
        if request.url.path.endswith("/result"):
            return httpx.Response(200, text="done")
        if n == 1:
            return httpx.Response(503, json={"code": "not_ready"})
        return httpx.Response(200, json=_task("TASK_STATE_COMPLETED"))

    _bind(peer, monkeypatch, handler)
    out = await _fn(peer.genesis_check)("task-1", wait_s=5)

    assert out["state"] == "TASK_STATE_COMPLETED"
    assert out["reply"] == "done"


async def test_withheld_reply_is_explained(peer, monkeypatch):
    def handler(request, n):
        if request.url.path.endswith("/result"):
            return httpx.Response(409, json={"code": "disclosure_refused"})
        return httpx.Response(
            200, json=_task("TASK_STATE_COMPLETED", replyError="disclosure_refused")
        )

    _bind(peer, monkeypatch, handler)
    out = await _fn(peer.genesis_check)("task-1", wait_s=0)

    assert out["replyError"] == "disclosure_refused"
    assert "withheld the reply" in out["note"]
    assert "reply" not in out


async def test_running_task_returns_a_resume_hint(peer, monkeypatch):
    def handler(request, n):
        return httpx.Response(200, json=_task("TASK_STATE_WORKING", pendingOwnerActions=True))

    _bind(peer, monkeypatch, handler)
    out = await _fn(peer.genesis_check)("task-1", wait_s=0)

    assert out["state"] == "TASK_STATE_WORKING"
    assert "owner's approval" in out["note"]
    assert "genesis_check" in out["note"]


async def test_reply_options_are_sent_and_a_reply_id_is_stable(peer, monkeypatch):
    def handler(request, n):
        if request.url.path.endswith("/message:send"):
            return httpx.Response(200, json={"task": _task("TASK_STATE_SUBMITTED")})
        return httpx.Response(200, json=_task("TASK_STATE_WORKING"))

    calls = _bind(peer, monkeypatch, handler)
    for _ in range(2):
        await _fn(peer.genesis_ask)(
            "answer",
            context_id="ctx-1",
            profile="observe",
            effort="low",
            in_reply_to="m-9",
            wait_s=0,
        )

    first, second = _sends(calls)
    assert first["metadata"] == {"profile": "observe", "effort": "low", "inReplyTo": "m-9"}
    assert first["message"]["contextId"] == "ctx-1"
    assert first["message"]["messageId"] == second["message"]["messageId"]


async def test_reply_without_context_is_refused_before_sending(peer, monkeypatch):
    calls = _bind(peer, monkeypatch, lambda request, n: httpx.Response(500))
    out = await _fn(peer.genesis_ask)("answer", in_reply_to="m-9")

    assert "context_id" in out["error"]
    assert calls == []


async def test_inbox_reads_without_acknowledging(peer, monkeypatch):
    page = {
        "messages": [
            {
                "message": {
                    "messageId": "m-1",
                    "contextId": "ctx-1",
                    "parts": [{"text": "hi"}],
                },
                "createdAt": "2026-10-26T00:00:00Z",
            }
        ],
        "nextPageToken": "next",
    }
    calls = _bind(peer, monkeypatch, lambda request, n: httpx.Response(200, json=page))
    out = await _fn(peer.genesis_inbox)()

    assert [c.method for c in calls] == ["GET"]
    assert out["messages"][0] == {
        "message_id": "m-1",
        "context_id": "ctx-1",
        "created": "2026-10-26T00:00:00Z",
        "text": "hi",
    }
    assert out["next_page_token"] == "next"


async def test_inbox_acknowledges_only_the_ids_passed_and_reports_failures(peer, monkeypatch):
    def handler(request, n):
        if request.url.path.endswith("m-bad:ack"):
            return httpx.Response(404, json={"code": "not_found"})
        if request.method == "POST":
            return httpx.Response(200, json={"messageId": "m-1", "acknowledged": True})
        return httpx.Response(200, json={"messages": []})

    calls = _bind(peer, monkeypatch, handler)
    out = await _fn(peer.genesis_inbox)(ack=["m-1", "m-bad"])

    acks = [c.url.path for c in calls if c.method == "POST"]
    assert acks == ["/v1/agent/a2a/outbox/m-1:ack", "/v1/agent/a2a/outbox/m-bad:ack"]
    assert out["acked"] == ["m-1"]
    assert out["ack_failed"] == ["m-bad"]


def test_missing_configuration_names_both_variables(peer, monkeypatch):
    monkeypatch.delenv("GENESIS_PEER_URL", raising=False)
    monkeypatch.delenv("GENESIS_PEER_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="GENESIS_PEER_URL and GENESIS_PEER_TOKEN"):
        peer._client()


async def test_lost_send_responses_keep_the_retry_id(peer, monkeypatch):
    def handler(request, n):
        raise httpx.ConnectError("connection reset")

    calls = _bind(peer, monkeypatch, handler)
    out = await _fn(peer.genesis_ask)("send the email", wait_s=5)

    sends = _sends(calls)
    assert len(sends) == peer.SEND_ATTEMPTS
    assert {s["message"]["messageId"] for s in sends} == {out["message_id"]}
    assert out["error"] == "transport"
    assert "this message_id" in out["note"]


async def test_one_lost_send_response_is_retried_with_the_same_id(peer, monkeypatch):
    def handler(request, n):
        if request.url.path.endswith("/message:send"):
            if n == 1:
                raise httpx.ReadTimeout("lost")
            return httpx.Response(200, json={"task": _task("TASK_STATE_SUBMITTED")})
        if request.url.path.endswith("/result"):
            return httpx.Response(200, text="done")
        return httpx.Response(200, json=_task("TASK_STATE_COMPLETED"))

    calls = _bind(peer, monkeypatch, handler)
    out = await _fn(peer.genesis_ask)("hello", wait_s=5)

    first, second = _sends(calls)
    assert first["message"]["messageId"] == second["message"]["messageId"]
    assert out["state"] == "TASK_STATE_COMPLETED"
    assert out["message_id"] == first["message"]["messageId"]


async def test_lost_poll_keeps_the_task_and_message_ids(peer, monkeypatch):
    def handler(request, n):
        if request.url.path.endswith("/message:send"):
            return httpx.Response(200, json={"task": _task("TASK_STATE_SUBMITTED")})
        raise httpx.ConnectError("down")

    _bind(peer, monkeypatch, handler)
    out = await _fn(peer.genesis_ask)("hello", wait_s=0)

    assert out["task_id"] == "task-1"
    assert out["state"] == "UNAVAILABLE"
    assert out["message_id"]


async def test_failed_task_still_returns_its_committed_report(peer, monkeypatch):
    def handler(request, n):
        if request.url.path.endswith("/result"):
            return httpx.Response(200, text="full failure report")
        return httpx.Response(200, json=_task("TASK_STATE_FAILED", error="execution_failed"))

    _bind(peer, monkeypatch, handler)
    out = await _fn(peer.genesis_check)("task-1", wait_s=0)

    assert out["state"] == "TASK_STATE_FAILED"
    assert out["reply"] == "full failure report"


@pytest.mark.parametrize("head", [True, False])
async def test_a_deadline_partial_is_returned_marked_partial(peer, monkeypatch, head):
    """#5933 D6: a task cut off at its deadline fails, and its served partial
    answer comes back marked as partial, with or without a head in the status."""
    task = _task("TASK_STATE_FAILED", error="deadline_exceeded", replyIsPartial=True)
    if head:
        task["status"]["message"] = {"parts": [{"text": "Stopped at the deadline"}]}

    def handler(request, n):
        if request.url.path.endswith("/result"):
            return httpx.Response(200, text="Stopped at the deadline; the answer so far")
        return httpx.Response(200, json=task)

    _bind(peer, monkeypatch, handler)
    out = await _fn(peer.genesis_check)("task-1", wait_s=0)

    assert out["reply"] == "Stopped at the deadline; the answer so far"
    assert out["reply_is_partial"] is True and out["error"] == "deadline_exceeded"


async def test_an_ordinary_reply_is_not_marked_partial(peer, monkeypatch):
    def handler(request, n):
        if request.url.path.endswith("/result"):
            return httpx.Response(200, text="full report")
        return httpx.Response(200, json=_task("TASK_STATE_COMPLETED", replyIsSummary=True))

    _bind(peer, monkeypatch, handler)
    out = await _fn(peer.genesis_check)("task-1", wait_s=0)
    assert "reply_is_partial" not in out


async def test_task_listing_forwards_the_page_token(peer, monkeypatch):
    page = {"tasks": [_task("TASK_STATE_COMPLETED")], "totalSize": 11, "nextPageToken": "p2"}
    calls = _bind(peer, monkeypatch, lambda request, n: httpx.Response(200, json=page))
    out = await _fn(peer.genesis_tasks)(context_id="ctx-1", page_token="p2")

    assert calls[0].url.params["pageToken"] == "p2"
    assert calls[0].url.params["contextId"] == "ctx-1"
    assert out["next_page_token"] == "p2"


async def test_ask_omits_profile_so_the_server_default_applies(peer, monkeypatch):
    """Same-owner peers get the server's interact default, cross-owner ones observe;
    a client default of either would override that (an interact default would get a
    cross-owner caller refused)."""

    def handler(request, n):
        if request.url.path.endswith("/message:send"):
            return httpx.Response(200, json={"task": _task("TASK_STATE_SUBMITTED")})
        return httpx.Response(200, json=_task("TASK_STATE_WORKING"))

    calls = _bind(peer, monkeypatch, handler)
    await _fn(peer.genesis_ask)("what did we decide about saves?", wait_s=0)
    await _fn(peer.genesis_ask)("keep this read-only", profile="observe", wait_s=0)

    sends = _sends(calls)
    assert sends[0]["metadata"] == {}
    assert sends[1]["metadata"] == {"profile": "observe"}


async def test_explicit_interact_is_forwarded(peer, monkeypatch):
    def handler(request, n):
        if request.url.path.endswith("/message:send"):
            return httpx.Response(200, json={"task": _task("TASK_STATE_SUBMITTED")})
        return httpx.Response(200, json=_task("TASK_STATE_WORKING"))

    calls = _bind(peer, monkeypatch, handler)
    await _fn(peer.genesis_ask)("file this bug", profile="interact", wait_s=0)

    assert _sends(calls)[0]["metadata"]["profile"] == "interact"


async def test_lost_result_fetch_keeps_the_task_and_the_head_reply(peer, monkeypatch):
    head = _task("TASK_STATE_COMPLETED")
    head["status"]["message"] = {"parts": [{"text": "short head"}]}

    def handler(request, n):
        if request.url.path.endswith("/result"):
            raise httpx.ReadTimeout("lost")
        return httpx.Response(200, json=head)

    _bind(peer, monkeypatch, handler)
    out = await _fn(peer.genesis_check)("task-1", wait_s=0)

    assert out["task_id"] == "task-1"
    assert out["reply"] == "short head"
    assert "shortened head" in out["note"]


async def test_failed_task_without_a_report_gets_no_head_note(peer, monkeypatch):
    head = _task("TASK_STATE_FAILED", error="execution_failed")
    head["status"]["message"] = {"parts": [{"text": "partial"}]}

    def handler(request, n):
        if request.url.path.endswith("/result"):
            return httpx.Response(409, json={"code": "result_unavailable"})
        return httpx.Response(200, json=head)

    _bind(peer, monkeypatch, handler)
    out = await _fn(peer.genesis_check)("task-1", wait_s=0)

    assert out["state"] == "TASK_STATE_FAILED"
    assert "note" not in out


async def test_unreadable_send_reply_keeps_the_retry_id(peer, monkeypatch):
    def handler(request, n):
        return httpx.Response(200, text="<html>proxy error</html>")

    _bind(peer, monkeypatch, handler)
    out = await _fn(peer.genesis_ask)("hello", wait_s=0)

    assert out["message_id"]
    assert "this message_id" in out["note"]


async def test_a_receipt_named_by_an_earlier_503_survives_a_later_loss(peer, monkeypatch):
    def handler(request, n):
        if request.url.path.endswith("/message:send"):
            if n == 1:
                return httpx.Response(503, json={"code": "not_ready", "taskId": "task-1"})
            raise httpx.ConnectError("down")
        if request.url.path.endswith("/result"):
            return httpx.Response(200, text="done")
        return httpx.Response(200, json=_task("TASK_STATE_COMPLETED"))

    _bind(peer, monkeypatch, handler)
    out = await _fn(peer.genesis_ask)("hello", wait_s=5)

    assert out["task_id"] == "task-1"
    assert out["reply"] == "done"


def test_server_starts_without_the_obsolete_task_worker_patch():
    tree = ast.parse(SCRIPT.read_text())
    guard = next(
        n for n in tree.body if isinstance(n, ast.If) and "__main__" in ast.unparse(n.test)
    )
    texts = [ast.unparse(n) for n in guard.body]
    assert texts == ["mcp.run()"]


async def test_server_has_no_task_worker_and_keeps_its_tools(peer):
    from fastmcp import Client

    tools = await peer.mcp.list_tools()
    assert tools
    assert await peer.mcp.get_tasks() == []
    async with Client(peer.mcp) as client:
        assert peer.mcp._docket is None
        assert peer.mcp._worker is None
        assert len(await client.list_tools()) == len(tools)


_TOOL_ARGS = {
    "genesis_ask": {"message": "hi", "context_id": "ctx-9", "message_id": "m-9"},
    "genesis_cancel": {"task_id": "task-1"},
    "genesis_check": {"task_id": "task-1"},
    "genesis_health": {},
    "genesis_inbox": {},
    "genesis_tasks": {},
}


def _broken(exc):
    def client():
        raise exc

    return client


async def _call(mod, name, args):
    """One tool call through the real MCP layer, as an MCP client makes it."""
    from fastmcp import Client

    async with Client(mod.mcp) as client:
        result = await client.call_tool(name, args, raise_on_error=False)
    assert not result.is_error, result
    return result.data


@pytest.mark.parametrize("name", sorted(_TOOL_ARGS))
async def test_a_client_side_failure_is_a_structured_result_from_every_tool(
    peer, monkeypatch, name
):
    # An exception that escapes a tool reaches FastMCP, whose own error path
    # can fail too and leave only "Internal server error" (#6001).
    assert {t.name for t in await peer.mcp.list_tools()} == set(_TOOL_ARGS)
    monkeypatch.setattr(peer, "_client", _broken(FileNotFoundError(2, "No such file or directory")))
    out = await _call(peer, name, _TOOL_ARGS[name])
    assert out["error"] == "client"
    assert out["detail"] == "FileNotFoundError: [Errno 2] No such file or directory"
    assert "reconnect this MCP server" in out["note"]


async def test_a_failed_ask_keeps_the_ids_a_retry_needs(peer, monkeypatch):
    monkeypatch.setattr(peer, "_client", _broken(RuntimeError("boom")))
    out = await _call(peer, "genesis_ask", _TOOL_ARGS["genesis_ask"])
    assert out == {
        "error": "client",
        "detail": "RuntimeError: boom",
        "message_id": "m-9",
        "context_id": "ctx-9",
    }
    out = await _call(peer, "genesis_ask", {"message": "hi"})
    assert uuid.UUID(out["message_id"])
    assert "context_id" not in out


@pytest.mark.parametrize(
    ("exc", "noted"),
    [
        (ModuleNotFoundError("No module named 'rich.traceback'"), True),
        (ImportError("cannot import name 'x'"), True),
        (RuntimeError("boom"), False),
    ],
)
async def test_only_a_missing_file_or_module_asks_for_a_reconnect(peer, monkeypatch, exc, noted):
    monkeypatch.setattr(peer, "_client", _broken(exc))
    out = await _call(peer, "genesis_check", {"task_id": "task-1"})
    assert out["detail"] == f"{type(exc).__name__}: {exc}"
    assert ("note" in out) is noted


async def test_a_long_failure_message_is_cut_and_says_so(peer, monkeypatch):
    monkeypatch.setattr(peer, "_client", _broken(RuntimeError("x" * 301)))
    out = await _call(peer, "genesis_check", {"task_id": "task-1"})
    assert out["detail"] == "RuntimeError: " + "x" * 300 + " <cut: 301 characters>"
    monkeypatch.setattr(peer, "_client", _broken(RuntimeError("x" * 300)))
    out = await _call(peer, "genesis_check", {"task_id": "task-1"})
    assert out["detail"] == "RuntimeError: " + "x" * 300


async def test_a_client_failure_leaves_its_traceback_on_stderr(peer, monkeypatch, capsys):
    # The result keeps one line, so the stack must survive somewhere.
    monkeypatch.setattr(peer, "_client", _broken(RuntimeError("boom")))
    out = await _fn(peer.genesis_check)(task_id="task-1")
    assert out["detail"] == "RuntimeError: boom"
    err = capsys.readouterr().err
    assert "Traceback (most recent call last)" in err and "RuntimeError: boom" in err

    class Closed:
        def write(self, _text=""):
            raise ValueError("I/O operation on closed file")

        flush = write

    # A stderr that cannot be written to never costs the caller the result.
    monkeypatch.setattr(peer.sys, "stderr", Closed())
    assert (await _fn(peer.genesis_check)(task_id="task-1"))["error"] == "client"
    # With no stderr at all, nothing may land on stdout: it is the MCP channel.
    monkeypatch.setattr(peer.sys, "stderr", None)
    capsys.readouterr()
    assert (await _fn(peer.genesis_check)(task_id="task-1"))["error"] == "client"
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("name", ["genesis_ask", "genesis_check", "genesis_health"])
async def test_cancellation_is_not_turned_into_a_result(peer, monkeypatch, name):
    monkeypatch.setattr(peer, "_client", _broken(asyncio.CancelledError()))
    with pytest.raises(asyncio.CancelledError):
        await _fn(getattr(peer, name))(**_TOOL_ARGS[name])


async def test_guarded_tools_keep_the_schema_of_the_function_they_wrap(peer):
    from fastmcp import Client, FastMCP

    guarded = sorted(n for n in _TOOL_ARGS if hasattr(_fn(getattr(peer, n)), "__wrapped__"))
    assert guarded == ["genesis_cancel", "genesis_check", "genesis_inbox", "genesis_tasks"]
    bare = FastMCP("bare")
    for name in guarded:
        bare.tool(_fn(getattr(peer, name)).__wrapped__)
    async with Client(peer.mcp) as real, Client(bare) as plain:
        got = {t.name: t for t in await real.list_tools()}
        want = {t.name: t for t in await plain.list_tools()}
    for name in guarded:
        assert got[name].input_schema == want[name].input_schema
        assert got[name].output_schema == want[name].output_schema
        assert got[name].description == want[name].description


@pytest.mark.parametrize(
    ("status", "step"), [(401, "credential"), (403, "credential"), (404, "http"), (500, "http")]
)
async def test_health_names_the_step_that_failed(peer, monkeypatch, status, step):
    _bind(peer, monkeypatch, lambda request, n: httpx.Response(status, json={"code": "x"}))
    out = await _fn(peer.genesis_health)()
    assert out == {"status": status, "error": {"code": "x"}, "step": step}


async def test_health_names_a_lost_request_and_a_client_failure(peer, monkeypatch):
    def lost(request, n):
        raise httpx.ConnectError("refused")

    _bind(peer, monkeypatch, lost)
    out = await _fn(peer.genesis_health)()
    assert (out["error"], out["step"]) == ("transport", "transport")
    monkeypatch.setattr(peer, "_client", _broken(RuntimeError("boom")))
    out = await _fn(peer.genesis_health)()
    assert out == {"error": "client", "detail": "RuntimeError: boom", "step": "client"}


async def test_a_healthy_answer_is_returned_unchanged(peer, monkeypatch):
    _bind(peer, monkeypatch, lambda request, n: httpx.Response(200, json={"status": "ok"}))
    assert await _fn(peer.genesis_health)() == {"status": "ok"}


def _fastmcp_spec(requirements):
    for req in requirements:
        name = req.split(";")[0].strip()
        if name.startswith("fastmcp") and not name.startswith("fastmcp-"):
            return name.removeprefix("fastmcp").replace(" ", "")
    return None


def test_inline_script_fastmcp_matches_the_project_floor():
    # `uv run --script` installs the PEP 723 block, not the project's
    # dependencies, so a drift here runs the peer on a fastmcp the project
    # no longer supports (and without the worker guard 2.x needed).
    import re
    import tomllib

    block = re.search(r"^# /// script\n(.*?)^# ///$", SCRIPT.read_text(), re.M | re.S)
    assert block, "genesis_peer_mcp.py lost its inline script metadata"
    inline = tomllib.loads(
        "\n".join(line.removeprefix("#").removeprefix(" ") for line in block.group(1).splitlines())
    )
    project = tomllib.loads((SCRIPT.parents[1] / "pyproject.toml").read_text())
    assert _fastmcp_spec(inline["dependencies"]) == _fastmcp_spec(
        project["project"]["dependencies"]
    )
