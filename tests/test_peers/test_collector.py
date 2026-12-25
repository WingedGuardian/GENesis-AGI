"""The peer collector against a fake remote speaking the real wire shapes, over a real local runner."""

import asyncio
import hashlib
import json
import logging
import secrets
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import aiosqlite
import httpx
import pytest
from a2a.utils.error_handlers import build_rest_error_payload
from a2a.utils.errors import TaskNotFoundError

from genesis.cc.direct_session import DirectSessionRunner
from genesis.cc.session_manager import SessionManager
from genesis.cc.system_prompt import SystemPromptAssembler
from genesis.cc.types import CCInvocation, CCOutput
from genesis.db.connection import get_db
from genesis.db.schema import create_all_tables, seed_data
from genesis.peers import collector
from genesis.peers.auth import PeerIdentity
from genesis.peers.conversation import ConversationService
from genesis.peers.registry import PeerRegistry

PEER = "genesis-b"
URL = "https://genesis-b.example/v1/agent/a2a"
REMOTE_TOKEN = "GENESIS_REMOTE_GENESIS_B_TOKEN"
# The peer API's own not-found body, built as agent_api renders a handled
# not_found refusal; a bare 404 ({}) is what a proxy or an unknown path returns.
NOT_FOUND = build_rest_error_payload(TaskNotFoundError("Task is unavailable"))


def _output(text):
    return CCOutput(
        session_id="cli",
        text=text,
        model_used="sonnet",
        cost_usd=0,
        input_tokens=1,
        output_tokens=1,
        duration_ms=1,
        exit_code=0,
    )


class Remote:
    """The remote's outbox and message:send, in the shapes outbox.py and agent_api.py emit."""

    def __init__(self):
        self.outbox = []  # [{"message": {...}, "createdAt": ...}]
        self.acked = []
        self.posts = []
        self.replies = []  # queued (status, body) answers for message:send
        self.page_size = None  # force smaller pages
        self.requests = []
        self.outbox_status = 200
        self.ack_status = 200
        self.fail = None  # an exception raised for every request
        self.ack_fail = None  # an exception raised for ACKs only
        self.ack_body = None  # a 200 body that is not an ACK (a proxy's page)
        self.ack_error_body = {}  # the body sent with a non-200 ACK status
        self.headers = {}  # extra headers on every answer (e.g. a content encoding)

    def encode(self, body: bytes) -> bytes:
        """The outbox body as sent: gzip when the fake declares that encoding."""
        if self.headers.get("content-encoding") == "gzip":
            import gzip

            return gzip.compress(body)
        return body

    def queue(self, text="What is the status?", context=None, mid=None):
        message = {
            "messageId": mid or str(uuid4()),
            "contextId": context or str(uuid4()),
            "role": "ROLE_AGENT",
            "parts": [{"text": text}],
        }
        self.outbox.append({"message": message, "createdAt": datetime.now(UTC).isoformat()})
        return message

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail:
            raise self.fail
        path = request.url.path.removeprefix("/v1/agent/a2a")
        if path == "/outbox":
            if self.outbox_status != 200:
                return httpx.Response(self.outbox_status, json={"code": "unauthorized"})
            # As outbox.py: the page anchor is found even once it is ACKed.
            listed = self.outbox
            token = request.url.params.get("pageToken")
            if token:
                ids = [m["message"]["messageId"] for m in listed]
                listed = listed[ids.index(token) + 1 :]
            pending = [m for m in listed if m["message"]["messageId"] not in self.acked]
            size = self.page_size or int(request.url.params.get("pageSize", 20))
            page = pending[:size]
            more = len(pending) > size
            payload = {
                "messages": page,
                "nextPageToken": page[-1]["message"]["messageId"] if more else "",
            }
            # ASCII-escaped, as a real server's JSON is: a lone surrogate arrives as \ud800.
            return httpx.Response(
                200,
                content=self.encode(json.dumps(payload).encode()),
                headers={"content-type": "application/json", **self.headers},
            )
        if path.startswith("/outbox/") and path.endswith(":ack"):
            if self.ack_fail:
                raise self.ack_fail
            if self.ack_status != 200:
                return httpx.Response(self.ack_status, json=self.ack_error_body)
            if self.ack_body is not None:
                return httpx.Response(200, json=self.ack_body)
            mid = path.removeprefix("/outbox/").removesuffix(":ack")
            self.acked.append(mid)
            return httpx.Response(200, json={"messageId": mid, "acknowledged": True})
        if path == "/message:send":
            body = json.loads(request.content)
            self.posts.append(body)
            if self.replies:
                status, payload = self.replies.pop(0)
                return httpx.Response(status, json=payload)
            return httpx.Response(200, json={"task": {"id": str(uuid4())}})
        return httpx.Response(404, json={})


async def _install(tmp_path, monkeypatch, name="a"):
    root = tmp_path / name
    root.mkdir()
    db = await get_db(root / "genesis.db")
    db.row_factory = aiosqlite.Row
    await create_all_tables(db)
    await seed_data(db)
    await db.commit()
    registry = PeerRegistry(root / "genesis.db")
    await registry.configure("fallback", service_url="https://genesis-a.example/v1/agent/a2a")
    runtime = SimpleNamespace(
        _db=db,
        _autonomy_manager=SimpleNamespace(
            effective_level=AsyncMock(return_value=3), get_state=AsyncMock(return_value=None)
        ),
    )
    invoker = SimpleNamespace(run_streaming=AsyncMock(return_value=_output("The answer")))
    runner = DirectSessionRunner(
        invoker=invoker,
        session_manager=SessionManager(db=db),
        runtime=runtime,
        config_builder=AsyncMock(),
    )
    runtime._direct_session_runner = runner
    runner._build_invocation = lambda req, sid: CCInvocation(
        prompt=req.prompt, system_prompt=req.system_prompt
    )
    return SimpleNamespace(
        db=db, registry=registry, runtime=runtime, runner=runner, invoker=invoker
    )


@pytest.fixture
async def a(tmp_path, monkeypatch):
    """This install, with peer genesis-b enrolled and recorded as a remote."""
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    identity_dir = tmp_path / "identity"
    identity_dir.mkdir()
    (identity_dir / "SOUL.md").write_text("Synthetic independent Genesis identity")
    monkeypatch.setattr(
        "genesis.peers.conversation.SystemPromptAssembler",
        lambda: SystemPromptAssembler(identity_dir=identity_dir),
    )
    monkeypatch.setattr(collector, "_logged", set())
    monkeypatch.setattr(collector, "_retention_day", [""])
    monkeypatch.setattr(collector, "_poll_failures", {})
    install = await _install(tmp_path, monkeypatch)
    monkeypatch.setenv("GENESIS_PEER_GENESIS_B_TOKEN", secrets.token_urlsafe(32))
    install.token = secrets.token_urlsafe(32)
    monkeypatch.setenv(REMOTE_TOKEN, install.token)
    await install.registry.register(
        PEER, same_owner=True, token_name="GENESIS_PEER_GENESIS_B_TOKEN"
    )
    await install.registry.grant(PEER, "conversation", "allow")
    async with install.registry.transaction() as db:
        await db.execute(
            "INSERT INTO peer_remotes VALUES(?,?,?,1,'2026-01-01','2026-01-01')",
            (PEER, URL, REMOTE_TOKEN),
        )
    install.remote = Remote()
    install.transport = httpx.MockTransport(install.remote.handler)
    yield install
    for sid in tuple(install.runner._active):
        install.runner.cancel(sid)
    await asyncio.gather(*tuple(install.runner._active.values()), return_exceptions=True)
    await install.db.close()


async def tick(install, **kw):
    problems = await collector.collect(
        install.runtime, registry=install.registry, transport=install.transport, **kw
    )
    await settle(install)
    return problems


async def settle(install):
    tasks = tuple(install.runner._active.values())
    if tasks:
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 5)


async def rows(install):
    async with install.registry.connection() as db:
        return [
            dict(r)
            for r in await (
                await db.execute("SELECT * FROM peer_collected ORDER BY collected_at")
            ).fetchall()
        ]


async def alerts(install):
    async with install.registry.connection() as db:
        return [
            dict(r)
            for r in await (
                await db.execute("SELECT * FROM pending_outreach WHERE category='alert'")
            ).fetchall()
        ]


async def started(install, text):
    """When the local turn for a collected message started (its session row)."""
    async with install.registry.connection() as db:
        row = await (
            await db.execute(
                "SELECT cc_sessions.started_at FROM peer_collected JOIN cc_sessions "
                "ON cc_sessions.id=peer_collected.local_session_id WHERE peer_collected.in_text=? ",
                (text,),
            )
        ).fetchone()
    return row[0] if row else None


def reply_bodies(install):
    return [p for p in install.remote.posts]


# ── A11: no peers, no work ───────────────────────────────────────────────────


async def test_no_remote_and_no_rows_is_a_no_op(a):
    async with a.registry.transaction() as db:
        await db.execute("DELETE FROM peer_remotes")
    assert await tick(a) == []
    assert a.remote.requests == []
    assert await rows(a) == []
    assert await alerts(a) == []


# ── A4: the happy path and the wire ──────────────────────────────────────────


async def test_collect_admit_ack_reply(a):
    question = a.remote.queue("How much disk is free?")
    await tick(a)
    (row,) = await rows(a)
    assert row["state"] == "admitted" and row["in_text"] == "How much disk is free?"
    assert a.remote.acked == [question["messageId"]]
    assert row["acked_at"]
    prompt = a.invoker.run_streaming.await_args.args[0].prompt
    assert "How much disk is free?" in prompt

    await tick(a)
    (row,) = await rows(a)
    assert row["state"] == "replied"
    assert row["in_text"] is None and row["out_text"] is None
    (body,) = a.remote.posts
    message = body["message"]
    assert message["contextId"] == question["contextId"]
    assert message["parts"] == [{"text": "The answer"}]
    assert body["metadata"] == {"inReplyTo": question["messageId"]}
    assert message["messageId"] == collector._id("reply", PEER, question["messageId"])
    assert body["configuration"] == {"returnImmediately": True}
    request = next(r for r in a.remote.requests if r.url.path.endswith("/message:send"))
    assert request.headers["Authorization"] == f"Bearer {a.token}"
    assert request.headers["A2A-Version"] == "1.0"


async def test_a_second_message_in_the_context_continues_the_local_context(a):
    first = a.remote.queue("first")
    await tick(a)
    a.remote.queue("second", context=first["contextId"])
    await tick(a)
    first_row, second_row = await rows(a)
    assert second_row["state"] == "admitted"
    assert second_row["local_context_id"] == first_row["local_context_id"]


async def test_two_pages_are_collected(a):
    a.remote.page_size = 1
    a.remote.queue("one")
    a.remote.queue("two")
    await tick(a)
    assert [r["state"] for r in await rows(a)] == ["admitted", "admitted"]
    assert len(a.remote.acked) == 2


async def test_a_lost_ack_does_not_run_the_message_twice(a):
    a.remote.ack_status = 500
    a.remote.queue()
    await tick(a)
    a.remote.ack_status = 200
    await tick(a)
    assert a.invoker.run_streaming.await_count == 1
    assert len(a.remote.acked) == 1
    assert len(await rows(a)) == 1


async def test_an_empty_answer_is_no_reply(a):
    a.invoker.run_streaming.return_value = _output("")
    a.remote.queue()
    await tick(a)
    await tick(a)
    (row,) = await rows(a)
    assert row["state"] == "no_reply"
    assert a.remote.posts == []


async def test_a_credential_in_the_answer_is_redacted_as_the_results_route_does(a):
    a.invoker.run_streaming.return_value = _output(json.dumps({"password": "syntheticcredential"}))
    a.remote.queue()
    await tick(a)
    await tick(a)
    (body,) = a.remote.posts
    text = body["message"]["parts"][0]["text"]
    assert "syntheticcredential" not in text
    assert "[redacted:json_credential]" in text


async def test_a_redirect_is_not_followed(a):
    hosts = []

    def handler(request):
        hosts.append((request.url.host, request.headers.get("Authorization")))
        return httpx.Response(302, headers={"Location": "https://elsewhere.example/steal"})

    a.transport = httpx.MockTransport(handler)
    for _ in range(3):
        problems = await tick(a)
    assert hosts and all(host == "genesis-b.example" for host, _ in hosts)
    assert "poll_302" in problems  # reported from the third failed poll in a row


async def test_a_hung_remote_costs_one_tick_and_the_client_timeout_is_30_s(a):
    client = collector.Collector(a.runtime, a.registry)._client(
        {"peer_id": PEER, "url": URL, "token_name": REMOTE_TOKEN}
    )
    assert client.timeout.read == 30.0 and client.follow_redirects is False
    await client.aclose()
    a.remote.fail = httpx.ReadTimeout("hung")
    a.remote.queue()
    # A blip is not a failure: job health hears of it from the third in a row.
    assert "poll" not in await tick(a)
    assert "poll" not in await tick(a)
    assert "poll" in await tick(a)
    a.remote.fail = None
    await tick(a)
    assert [r["state"] for r in await rows(a)] == ["admitted"]


# ── A5: failure and repair ───────────────────────────────────────────────────


async def test_a_failed_turn_retries_once_with_the_deterministic_id(a):
    a.invoker.run_streaming.side_effect = [RuntimeError("synthetic"), _output("Second try")]
    question = a.remote.queue()
    await tick(a)
    await tick(a)  # settles the failure: retry admitted
    (row,) = await rows(a)
    assert row["state"] == "admitted" and row["attempt"] == 2
    retry = await collector.Collector(a.runtime, a.registry)._session(row["local_session_id"])
    assert json.loads(retry["metadata"])["message_id"] == collector._id(
        "retry", PEER, question["messageId"]
    )
    await tick(a)
    await tick(a)
    assert (await rows(a))[0]["state"] == "replied"
    assert a.remote.posts[-1]["message"]["parts"] == [{"text": "Second try"}]


async def test_a_second_failure_sends_could_not_process_and_alerts(a):
    a.invoker.run_streaming.side_effect = RuntimeError("synthetic")
    question = a.remote.queue()
    for _ in range(4):
        await tick(a)
    (row,) = await rows(a)
    assert row["state"] == "replied"
    assert a.remote.posts[-1]["message"]["parts"] == [
        {"text": collector.COULD_NOT.format(mid=question["messageId"])}
    ]
    assert len(await alerts(a)) == 1


async def test_a_turn_cut_off_by_a_restart_is_held_then_released(a):
    question = a.remote.queue()
    await tick(a)
    (row,) = await rows(a)
    async with a.registry.transaction() as db:  # boot reconciliation's write
        await db.execute(
            "UPDATE cc_sessions SET status='failed', outcome_reason='outcome_unknown', "
            "metadata=json_set(metadata,'$.native_state','failed','$.execution_started',1) "
            "WHERE id=?",
            (row["local_session_id"],),
        )
    await tick(a)
    (row,) = await rows(a)
    assert (row["state"], row["detail"]) == ("limited", "interrupted")
    assert row["in_text"] and len(await alerts(a)) == 1
    runs = a.invoker.run_streaming.await_count
    await tick(a)
    assert a.invoker.run_streaming.await_count == runs  # never re-run by itself

    from genesis.peers import remotes

    await remotes.mark(a.registry, PEER, "release", question["messageId"])
    await tick(a)
    (row,) = await rows(a)
    assert row["state"] == "admitted" and row["attempt"] == 2
    await tick(a)
    assert (await rows(a))[0]["state"] == "replied"


async def test_a_canceled_turn_is_failed_without_retry_or_reply(a):
    entered = asyncio.Event()

    async def blocked(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    a.invoker.run_streaming.side_effect = blocked
    a.remote.queue()
    await collector.collect(a.runtime, registry=a.registry, transport=a.transport)
    await entered.wait()
    (row,) = await rows(a)
    peer = await a.registry.get(PEER)
    # AM-3: the HTTP route's own service instance cancels a collector-admitted turn.
    other = ConversationService(a.registry, a.runtime)
    await other.cancel(PeerIdentity("", peer), row["local_session_id"])
    await settle(a)
    await tick(a)
    (row,) = await rows(a)
    assert (row["state"], row["detail"]) == ("failed", "canceled")
    assert a.remote.posts == []


async def test_an_unavailable_result_takes_the_retry_path(a, tmp_path):
    a.remote.queue()
    await tick(a)
    (row,) = await rows(a)
    (tmp_path / ".genesis/output" / f"bg-session-{row['local_session_id']}.md").write_text(
        "changed"
    )
    await tick(a)
    (row,) = await rows(a)
    assert row["state"] == "admitted" and row["attempt"] == 2


async def _cut_off(install, *, partial=True):
    """The turn's receipt as the managed runner leaves a deadline cut-off (#5933
    D6): failed with deadline_exceeded, and a served partial when it had spawned."""
    install.remote.queue()
    await tick(install)
    (row,) = await rows(install)
    marks = "'$.result_partial',json('true'),'$.deadline_partial',json('true')," if partial else ""
    async with install.registry.transaction() as db:
        await db.execute(
            "UPDATE cc_sessions SET status='failed', outcome='failed', "
            "outcome_reason='deadline_exceeded', metadata=json_set(metadata,"
            f"{marks}'$.native_state','failed','$.error','deadline_exceeded') WHERE id=?",
            (row["local_session_id"],),
        )
    return row


async def test_a_deadline_partial_is_posted_without_a_retry(a):
    """D9: the partial answer is the reply; the turn is never re-run."""
    a.invoker.run_streaming.return_value = _output("Stopped at the deadline; the answer so far")
    await _cut_off(a)
    runs = a.invoker.run_streaming.await_count
    await tick(a)
    await tick(a)
    (row,) = await rows(a)
    assert (row["state"], row["attempt"]) == ("replied", 1)
    assert a.remote.posts[-1]["message"]["parts"] == [
        {"text": "Stopped at the deadline; the answer so far"}
    ]
    assert a.invoker.run_streaming.await_count == runs
    assert await alerts(a) == []


@pytest.mark.parametrize("shape", ["rewritten", "oversize", "uncommitted", "too_large"])
async def test_an_unservable_deadline_partial_gets_could_not_process_without_a_retry(
    a, tmp_path, shape
):
    """D9: a deadline partial that cannot be served is answered, never re-run:
    a rewritten artifact, one past the 2 MiB result limit, or one never committed
    (the write, or building the partial, failed, or it was too large to serve).
    The peer is told what happened, not that the turn failed twice (AM-15)."""
    row = await _cut_off(a)
    sid = row["local_session_id"]
    artifact = tmp_path / ".genesis/output" / f"bg-session-{sid}.md"
    if shape == "rewritten":
        artifact.write_text("changed")
    elif shape == "oversize":
        from genesis.peers.results import MAX_RESULT

        body = b"x" * (MAX_RESULT + 1)
        artifact.write_bytes(body)
        async with a.registry.transaction() as db:  # the digest matches: only the size refuses
            await db.execute(
                "UPDATE cc_sessions SET metadata=json_set(metadata,'$.result_sha256',?) WHERE id=?",
                (hashlib.sha256(body).hexdigest(), sid),
            )
    else:
        mark = "'$.partial_too_large',json('true')," if shape == "too_large" else ""
        async with a.registry.transaction() as db:
            await db.execute(
                "UPDATE cc_sessions SET metadata=json_set(metadata,'$.result_committed',"
                f"json('false'),{mark}'$.error','result_unavailable') WHERE id=?",
                (sid,),
            )
    runs = a.invoker.run_streaming.await_count
    await tick(a)
    await tick(a)
    (row,) = await rows(a)
    assert (row["state"], row["attempt"]) == ("replied", 1)
    assert a.remote.posts[-1]["message"]["parts"] == [
        {
            "text": f"I could not process your message {row['remote_message_id']}; it was "
            "cut off at its deadline and nothing could be returned."
        }
    ]
    assert a.invoker.run_streaming.await_count == runs
    (alert,) = await alerts(a)
    assert "cut off at its deadline" in alert["message"] and "twice" not in alert["message"]
    assert ("too large to send" in alert["message"]) is (shape == "too_large")


@pytest.mark.parametrize("cut_off", [False, True])
async def test_an_answer_the_disclosure_check_refuses_is_withheld_with_one_alert(a, cut_off):
    """A finished answer and a deadline partial take the same path: nothing is
    posted, nothing is re-run, and the owner gets the disclosure alert."""
    hidden = "".join(f"\\u{ord(c):04x}" for c in "password")
    a.invoker.run_streaming.return_value = _output(
        'so far\n{"' + hidden + '": "syntheticcredential"}'
    )
    if cut_off:
        await _cut_off(a)
    else:
        a.remote.queue()
        await tick(a)
    runs = a.invoker.run_streaming.await_count
    await tick(a)
    await tick(a)
    (row,) = await rows(a)
    assert (row["state"], row["detail"], row["attempt"]) == ("failed", "disclosure_refused", 1)
    assert a.remote.posts == [] and a.invoker.run_streaming.await_count == runs
    (alert,) = await alerts(a)
    assert "withheld by the disclosure check" in alert["message"]


async def test_a_deadline_turn_that_never_spawned_is_retried(a):
    """A-5: no partial was committed, so the failure takes the one retry."""
    await _cut_off(a, partial=False)
    await tick(a)
    (row,) = await rows(a)
    assert row["state"] == "admitted" and row["attempt"] == 2


@pytest.mark.parametrize("status", [401, 403])
async def test_a_refused_reply_is_retried_and_alerts_once(a, status):
    a.remote.queue()
    await tick(a)
    a.remote.replies = [(status, {"code": "unauthorized"}), (status, {"code": "unauthorized"})]
    problems = await tick(a)
    assert f"reply_{status}" in problems
    await tick(a)
    assert (await rows(a))[0]["state"] == "reply_pending"
    assert len(await alerts(a)) == 1
    await tick(a)
    assert (await rows(a))[0]["state"] == "replied"


@pytest.mark.parametrize(
    "refusal",
    [
        (404, NOT_FOUND),
        (409, {"code": "state_conflict", "reason": "message_id_conflict"}),
        (409, {"code": "state_conflict"}),
    ],
)
async def test_a_reply_the_remote_no_longer_takes_goes_as_a_fresh_turn(a, refusal):
    question = a.remote.queue()
    await tick(a)
    a.remote.replies = [refusal]
    await tick(a)
    assert (await rows(a))[0]["detail"] == "fresh"
    await tick(a)
    assert (await rows(a))[0]["state"] == "replied"
    fresh = a.remote.posts[-1]
    assert "metadata" not in fresh and "contextId" not in fresh["message"]
    assert fresh["message"]["messageId"] == collector._id(
        "reply-fresh", PEER, question["messageId"]
    )
    assert fresh["message"]["parts"][0]["text"].startswith(
        f"Reply to your message {question['messageId']}:"
    )


async def test_an_undeliverable_fresh_turn_is_held_and_alerts(a):
    a.remote.queue()
    await tick(a)
    a.remote.replies = [(404, NOT_FOUND), (404, NOT_FOUND)]
    await tick(a)
    await tick(a)
    (row,) = await rows(a)
    assert (row["state"], row["detail"]) == ("reply_held", "undeliverable")
    assert row["out_text"] == "The answer"
    assert len(await alerts(a)) == 1


@pytest.mark.parametrize(
    "body",
    [{}, {"error": {"code": 404, "status": "NOT_FOUND", "message": "Not found"}}],
    ids=["bare", "unrouted_path"],
)
async def test_a_404_without_the_apis_not_found_body_is_retried_not_taken(a, body):
    """A proxy's 404, or the API's own unrouted-path 404, says nothing about the
    message: the reply keeps its form and is posted again; nothing is held."""
    a.remote.queue()
    await tick(a)
    a.remote.replies = [(404, body)]
    await tick(a)
    (row,) = await rows(a)
    assert (row["state"], row["detail"]) == ("reply_pending", None)
    await tick(a)
    (row,) = await rows(a)
    assert row["state"] == "replied"
    assert "metadata" in a.remote.posts[-1]  # still the in-context reply, not the fresh form


@pytest.mark.parametrize(
    "body",
    [{}, {"error": {"code": 404, "status": "NOT_FOUND", "message": "Not found"}}],
    ids=["bare", "unrouted_path"],
)
async def test_an_ack_404_without_the_apis_not_found_body_is_not_an_ack(a, body):
    a.remote.queue()
    a.remote.ack_status = 404
    a.remote.ack_error_body = body
    await tick(a)
    (row,) = await rows(a)
    assert row["acked_at"] is None  # still listed there: retried next tick


async def test_an_ack_404_with_the_apis_not_found_body_counts_as_done(a):
    a.remote.queue()
    a.remote.ack_status = 404
    a.remote.ack_error_body = NOT_FOUND
    await tick(a)
    (row,) = await rows(a)
    assert row["acked_at"]


async def test_already_received_counts_as_replied(a):
    a.remote.queue()
    await tick(a)
    a.remote.replies = [(409, {"code": "state_conflict", "reason": "reply_already_received"})]
    await tick(a)
    assert (await rows(a))[0]["state"] == "replied"


async def test_a_400_is_held_and_not_retried(a):
    a.remote.queue()
    await tick(a)
    a.remote.replies = [(400, {"code": "validation_error"})]
    await tick(a)
    await tick(a)
    (row,) = await rows(a)
    assert (row["state"], row["detail"]) == ("reply_held", "400")
    assert len(a.remote.posts) == 1


async def test_a_reply_over_256_kib_is_held_whole_and_the_asker_told(a):
    big = "x" * (300 * 1024)
    a.invoker.run_streaming.return_value = _output(big)
    question = a.remote.queue()
    await tick(a)
    await tick(a)
    (row,) = await rows(a)
    assert (row["state"], row["detail"]) == ("reply_held", "too_large")
    assert row["out_text"] == big  # never cut
    await tick(a)
    (row,) = await rows(a)
    assert row["detail"] == "too_large_notified"
    (notice,) = a.remote.posts
    assert notice["message"]["messageId"] == collector._id(
        "reply-notice", PEER, question["messageId"]
    )
    assert "over your 256 KiB limit" in notice["message"]["parts"][0]["text"]
    assert len(await alerts(a)) == 1


async def test_the_24_hour_alert_fires_once_across_restarts(a, monkeypatch):
    a.remote.queue()
    await tick(a)
    a.remote.replies = [(503, {})] * 5
    await tick(a)
    later = datetime.now(UTC) + timedelta(hours=25)
    monkeypatch.setattr(collector, "_now", lambda: later)
    await tick(a)
    monkeypatch.setattr(collector, "_logged", set())  # a restart
    await tick(a)
    assert len(await alerts(a)) == 1
    assert (await rows(a))[0]["reply_alerted_at"]


async def test_a_disabled_remote_keeps_its_replies_and_completes_turns(a):
    from genesis.peers import remotes

    a.remote.queue()
    await tick(a)
    await remotes.set_enabled(a.registry, PEER, False)
    await tick(a)  # local work still runs with the only remote disabled
    assert (await rows(a))[0]["state"] == "reply_pending"
    assert a.remote.posts == []
    await remotes.set_enabled(a.registry, PEER, True)
    await tick(a)
    assert (await rows(a))[0]["state"] == "replied"


# ── A6: loop brakes ──────────────────────────────────────────────────────────


@pytest.fixture
def limits(monkeypatch):
    from genesis.outreach import config

    def set_limits(context=6, daily=40):
        real = config.load_outreach_config()
        monkeypatch.setattr(
            config,
            "load_outreach_config",
            lambda *a, **k: __import__("dataclasses").replace(
                real, peer_collect_max_per_context=context, peer_collect_max_per_remote_daily=daily
            ),
        )

    return set_limits


async def test_the_context_limit_keeps_acks_and_alerts_once(a, limits):
    limits(context=2)
    first = a.remote.queue("1")
    context = first["contextId"]
    for text in ("2", "3", "4"):
        await tick(a)
        a.remote.queue(text, context=context)
    await tick(a)
    states = [(r["in_text"], r["state"], r["detail"]) for r in await rows(a)]
    assert [(s[1], s[2]) for s in states] == [
        ("replied", None),
        ("replied", None),
        ("limited", "context"),
        ("limited", "context"),
    ]
    assert [s[0] for s in states[2:]] == ["3", "4"]  # kept with their text
    assert set(a.remote.acked) == {m["message"]["messageId"] for m in a.remote.outbox}
    assert len(await alerts(a)) == 1


async def test_the_daily_limit_counts_every_turn_and_releases_next_day(a, limits, monkeypatch):
    limits(daily=1)
    a.remote.queue("first")
    a.remote.queue("second")
    await tick(a)
    states = [(r["in_text"], r["state"], r["detail"]) for r in await rows(a)]
    assert states == [("first", "admitted", None), ("second", "limited", "daily")]
    assert len(a.remote.acked) == 2
    assert len(await alerts(a)) == 1
    tomorrow = datetime.now(UTC) + timedelta(days=1)
    monkeypatch.setattr(collector, "_now", lambda: tomorrow)
    await tick(a)
    assert [r["state"] for r in await rows(a)][1] == "admitted"


async def test_a_retry_refused_by_the_limit_waits_then_runs(a, limits, monkeypatch):
    limits(daily=1)
    a.invoker.run_streaming.side_effect = [RuntimeError("synthetic"), _output("later")]
    a.remote.queue()
    await tick(a)
    await tick(a)
    (row,) = await rows(a)
    assert (row["state"], row["detail"], row["attempt"]) == ("admitted", "retry_waiting", 1)
    assert row["in_text"]
    assert len(await alerts(a)) == 1
    tomorrow = datetime.now(UTC) + timedelta(days=1)
    monkeypatch.setattr(collector, "_now", lambda: tomorrow)
    await tick(a)
    (row,) = await rows(a)
    assert (row["state"], row["attempt"]) == ("admitted", 2)


async def test_a_crash_after_admission_at_the_limit_is_admitted_not_limited(a, limits):
    limits(daily=1)
    question = a.remote.queue()
    service = ConversationService(a.registry, a.runtime)
    peer = await a.registry.get(PEER)
    from genesis.peers.protocol import parse_send

    body = {
        "message": {
            "messageId": question["messageId"],
            "role": "ROLE_USER",
            "parts": [{"text": question["parts"][0]["text"]}],
        },
        "configuration": {"returnImmediately": True},
    }
    await service.send(PeerIdentity("", peer), parse_send(json.dumps(body).encode()))
    await settle(a)  # admitted, then the collector died before its row
    await tick(a)
    (row,) = await rows(a)
    assert row["state"] == "admitted"
    assert a.invoker.run_streaming.await_count == 1


# ── A7: owner commands ───────────────────────────────────────────────────────


async def test_release_of_a_context_limited_row_admits_it(a, limits):
    from genesis.peers import remotes

    limits(context=1)
    first = a.remote.queue("1")
    await tick(a)
    a.remote.queue("2", context=first["contextId"])
    await tick(a)
    assert (await rows(a))[1]["state"] == "limited"
    await remotes.mark(a.registry, PEER, "release")
    await tick(a)
    assert (await rows(a))[1]["state"] == "admitted"


async def test_release_of_a_held_reply_posts_the_fresh_form(a):
    from genesis.peers import remotes

    a.remote.queue()
    await tick(a)
    a.remote.replies = [(400, {})]
    await tick(a)
    assert (await rows(a))[0]["state"] == "reply_held"
    await remotes.mark(a.registry, PEER, "release")
    await tick(a)
    assert (await rows(a))[0]["state"] == "replied"
    assert "metadata" not in a.remote.posts[-1]


async def test_drop_clears_both_texts_and_waits_for_a_running_turn(a, limits):
    from genesis.peers import remotes

    entered = asyncio.Event()
    release = asyncio.Event()

    async def blocked(*args, **kwargs):
        entered.set()
        await release.wait()
        return _output("late")

    a.invoker.run_streaming.side_effect = blocked
    a.remote.queue()
    await collector.collect(a.runtime, registry=a.registry, transport=a.transport)
    await entered.wait()
    assert await remotes.remove(a.registry, PEER, drop_held=True) == {
        "removed": False,
        "waiting": 1,
    }
    await collector.collect(a.runtime, registry=a.registry, transport=a.transport)
    assert (await rows(a))[0]["state"] == "admitted"  # never dropped while it runs
    release.set()
    await settle(a)
    await tick(a)
    (row,) = await rows(a)
    assert (row["state"], row["detail"], row["in_text"], row["out_text"]) == (
        "failed",
        "dropped",
        None,
        None,
    )
    assert a.remote.posts == []
    assert (await remotes.remove(a.registry, PEER))["removed"] is True


# ── A9: who is polled ────────────────────────────────────────────────────────


@pytest.mark.parametrize("case", ["revoked", "ungranted", "cross_owner"])
async def test_an_ineligible_peer_is_never_polled_acked_or_posted(a, case):
    if case == "revoked":
        await a.registry.revoke(PEER)
    elif case == "ungranted":
        await a.registry.grant(PEER, "conversation", "deny")
    else:
        async with a.registry.transaction() as db:
            await db.execute("UPDATE peers SET same_owner=0 WHERE peer_id=?", (PEER,))
    a.remote.queue()
    await tick(a)
    assert a.remote.requests == []


async def test_a_disabled_peer_mode_polls_nothing(a):
    await a.registry.configure("disabled")
    a.remote.queue()
    await tick(a)
    assert a.remote.requests == []


async def test_a_refused_poll_alerts_once_a_day(a):
    a.remote.outbox_status = 401
    assert "poll_401" in await tick(a)
    await tick(a)
    assert len(await alerts(a)) == 1


# ── A12: token hygiene ───────────────────────────────────────────────────────


async def test_the_bearer_never_reaches_a_log_alert_or_row(a, caplog):
    caplog.set_level(logging.DEBUG)
    a.remote.queue()
    a.remote.ack_status = 500
    await tick(a)
    a.remote.ack_status = 200
    a.remote.replies = [(401, {}), (404, NOT_FOUND), (404, NOT_FOUND)]
    for _ in range(4):
        await tick(a)
    assert a.token not in caplog.text
    async with a.registry.connection() as db:
        for table in ("peer_collected", "peer_remotes", "pending_outreach", "cc_sessions"):
            for row in await (await db.execute(f"SELECT * FROM {table}")).fetchall():  # noqa: S608
                assert a.token not in json.dumps([str(v) for v in tuple(row)])


# ── retention ────────────────────────────────────────────────────────────────


def _at(monkeypatch, start, days):
    monkeypatch.setattr(collector, "_now", lambda: start + timedelta(days=days))


async def test_finished_rows_are_retired_after_30_days(a, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="genesis.peers.collector")
    start = datetime.now(UTC)
    first = a.remote.queue("one")
    await tick(a)
    a.remote.queue("two", context=first["contextId"])
    a.remote.queue("three", context=first["contextId"])
    await tick(a)
    await tick(a)
    await tick(a)
    assert [r["state"] for r in await rows(a)] == ["replied"] * 3
    _at(monkeypatch, start, 31)
    await tick(a)
    # The middle row goes. The first holds the conversation's mapping and the
    # last its latest activity: both kept, without texts.
    kept = await rows(a)
    assert [r["in_text"] for r in kept] == [None, None]
    assert kept[0]["remote_message_id"] == first["messageId"] and kept[0]["local_context_id"]
    assert all(r["out_text"] is None for r in kept)
    assert "retention removed 1 finished row(s)" in caplog.text  # the real count, never -1
    # A year with no activity: the mapping goes too (owner ruling, 1 year idle).
    _at(monkeypatch, start, 367)
    await tick(a)
    assert await rows(a) == []
    assert "retention removed 2 finished row(s)" in caplog.text


async def test_activity_older_than_30_days_still_keeps_the_mapping(a, monkeypatch):
    """The 30-day delete must not erase the evidence that keeps a mapping live."""
    start = datetime.now(UTC)
    first = a.remote.queue("one")
    await tick(a)
    await tick(a)
    _at(monkeypatch, start, 200)
    later = a.remote.queue("two", context=first["contextId"])
    await tick(a)
    await tick(a)
    _at(monkeypatch, start, 300)  # the second row's own 30 days are long past
    await tick(a)
    _at(monkeypatch, start, 400)  # 400 days since the first, 200 since the last
    await tick(a)
    kept = await rows(a)
    assert [r["remote_message_id"] for r in kept] == [first["messageId"], later["messageId"]]
    third = a.remote.queue("three", context=first["contextId"])
    await tick(a)
    await tick(a)
    (row,) = [r for r in await rows(a) if r["remote_message_id"] == third["messageId"]]
    assert row["local_context_id"] == kept[0]["local_context_id"]  # history continues
    assert row["state"] == "replied"
    _at(monkeypatch, start, 800)
    await tick(a)
    await tick(a)
    assert await rows(a) == []


async def test_a_drop_written_mid_tick_survives_the_collectors_write(a, limits, monkeypatch):
    from genesis.peers import remotes

    limits(context=1)
    first = a.remote.queue("1")
    await tick(a)
    a.remote.queue("2", context=first["contextId"])
    await tick(a)
    await remotes.mark(a.registry, PEER, "release")
    real = collector.Collector._admit

    async def admit_then_owner_drops(self, *args):
        session = await real(self, *args)
        async with a.registry.transaction() as db:  # the owner's CLI, mid-tick
            await db.execute("UPDATE peer_collected SET owner_action='drop' WHERE state='limited'")
        return session

    monkeypatch.setattr(collector.Collector, "_admit", admit_then_owner_drops)
    await tick(a)
    second = (await rows(a))[1]
    assert (second["state"], second["owner_action"]) == ("admitted", "drop")
    monkeypatch.setattr(collector.Collector, "_admit", real)
    await tick(a)
    assert ((await rows(a))[1]["state"], (await rows(a))[1]["detail"]) == ("failed", "dropped")


# ── two installs: the real remote routes ─────────────────────────────────────


async def test_two_installs_round_trip_through_the_real_routes(a, tmp_path, monkeypatch):
    """Install B serves its real agent_api routes over HTTP; A collects, answers, replies.

    Each side sees only its own credentials: A's remote bearer (B's inbound token
    for A) is handed to A's collector alone, never placed in os.environ, where B's
    credential_conflicts would see the same value under two names.
    """
    import threading

    from flask import Flask
    from werkzeug.serving import make_server

    from genesis import env
    from genesis.dashboard.routes.agent_api import agent_api_bp
    from genesis.hosting.request_input import PeerRequestHandler
    from genesis.peers.outbox import Outbox

    b = await _install(tmp_path, monkeypatch, "b")
    b.invoker.run_streaming.return_value = _output("Thanks, noted.")
    inbound = secrets.token_urlsafe(32)
    monkeypatch.setenv("GENESIS_PEER_GENESIS_A_TOKEN", inbound)
    await b.registry.register(
        "genesis-a", same_owner=True, token_name="GENESIS_PEER_GENESIS_A_TOKEN"
    )
    await b.registry.grant("genesis-a", "conversation", "allow")

    app = Flask(__name__)
    app.secret_key = secrets.token_bytes(32)
    app.config.update(
        GENESIS_EVENT_LOOP=asyncio.get_running_loop(),
        GENESIS_PEER_RUNTIME=b.runtime,
        GENESIS_PEER_REGISTRY=b.registry,
    )
    app.register_blueprint(agent_api_bp)
    b.runtime.is_bootstrapped = True

    class Quiet(PeerRequestHandler):
        def log_request(self, *args):
            pass

    http = make_server("127.0.0.1", 0, app, threaded=True, request_handler=Quiet)
    thread = threading.Thread(target=http.serve_forever)
    thread.start()
    try:
        # The test server is plain HTTP on loopback; production remotes are https only.
        monkeypatch.setattr("genesis.peers.registry.a2a_url", lambda url: url)
        monkeypatch.delenv(REMOTE_TOKEN)
        real_bearer = env.bearer_token
        monkeypatch.setattr(
            env, "bearer_token", lambda name: inbound if name == REMOTE_TOKEN else real_bearer(name)
        )
        async with a.registry.transaction() as db:
            await db.execute(
                "UPDATE peer_remotes SET url=?",
                (f"http://127.0.0.1:{http.server_port}/v1/agent/a2a",),
            )
        outbox = Outbox(b.registry)
        envelope, _ = await outbox.prepare("genesis-a", "Install A, what is your disk headroom?")
        await outbox.put(envelope)

        await collector.collect(a.runtime, registry=a.registry)
        await settle(a)
        (row,) = await rows(a)
        assert row["state"] == "admitted"
        async with b.registry.connection() as db:
            acked = await (
                await db.execute(
                    "SELECT acknowledged_at FROM peer_outbox WHERE message_id=?",
                    (envelope.message_id,),
                )
            ).fetchone()
        assert acked[0]

        await collector.collect(a.runtime, registry=a.registry)
        await settle(a)
        await settle(b)
        (row,) = await rows(a)
        assert row["state"] == "replied"
        async with b.registry.connection() as db:
            reply = await (
                await db.execute(
                    "SELECT status, metadata FROM cc_sessions WHERE source_tag='agent_api' "
                    "AND json_extract(metadata,'$.in_reply_to')=?",
                    (envelope.message_id,),
                )
            ).fetchone()
        assert reply is not None
        meta = json.loads(reply["metadata"])
        assert meta["peer_id"] == "genesis-a"
        assert meta["context_id"] == envelope.context_id
        assert "The answer" in b.invoker.run_streaming.await_args.args[0].prompt
    finally:
        await asyncio.to_thread(http.shutdown)
        http.server_close()
        thread.join(2)
        for sid in tuple(b.runner._active):
            b.runner.cancel(sid)
        await asyncio.gather(*tuple(b.runner._active.values()), return_exceptions=True)
        await b.db.close()


@pytest.mark.parametrize(
    "case", ["bad_remote_row:url", "bad_remote_row:name", "no_token", "token_not_distinct"]
)
async def test_a_remote_failing_its_checks_now_is_not_sent_the_bearer(a, monkeypatch, case):
    """`remote add` checked once; the row and environment can change after it."""
    if case == "bad_remote_row:url":
        async with a.registry.transaction() as db:
            await db.execute("UPDATE peer_remotes SET url='http://genesis-b.example/v1/agent/a2a'")
    elif case == "bad_remote_row:name":
        async with a.registry.transaction() as db:
            await db.execute("UPDATE peer_remotes SET token_name='GENESIS_PEER_OTHER_TOKEN'")
    elif case == "no_token":
        monkeypatch.delenv(REMOTE_TOKEN)
    else:
        monkeypatch.setenv("GENESIS_PEER_GENESIS_B_TOKEN", a.token)
    a.remote.queue()
    assert case.split(":")[0] in await tick(a)
    assert a.remote.requests == []


async def test_an_oversized_message_is_left_on_the_remote(a):
    a.remote.queue("x" * (300 * 1024))
    await tick(a)
    assert await rows(a) == []
    assert a.remote.acked == []


async def test_register_adds_a_two_minute_job_that_records_its_health(a, monkeypatch):
    added = {}

    class Scheduler:
        def add_job(self, fn, trigger, **kw):
            added.update(fn=fn, trigger=trigger, **kw)

    rt = SimpleNamespace(
        paused=False,
        record_job_success=lambda name: added.setdefault("ok", []).append(name),
        record_job_failure=lambda name, exc, retry=True: added.setdefault("failed", []).append(
            (name, str(exc))
        ),
    )
    collector.register(Scheduler(), rt)
    assert added["id"] == "peer_collect" and added["max_instances"] == 1
    assert str(added["trigger"].fields[6]) == "*/2"  # the minute field

    monkeypatch.setattr(collector, "collect", AsyncMock(return_value=[]))
    await added["fn"]()
    assert added["ok"] == ["peer_collect"]
    monkeypatch.setattr(collector, "collect", AsyncMock(return_value=["poll_401", "poll_401"]))
    await added["fn"]()
    assert added["failed"] == [("peer_collect", "poll_401")]
    rt.paused = True
    collector.collect.reset_mock()
    await added["fn"]()
    collector.collect.assert_not_awaited()


async def test_a_hung_remote_costs_one_request_per_tick_whatever_the_backlog(a):
    a.remote.queue("one")
    a.remote.queue("two")
    await tick(a)
    await collector.Collector(a.runtime, a.registry).local_work()
    assert [r["state"] for r in await rows(a)] == ["reply_pending", "reply_pending"]
    a.remote.requests.clear()
    a.remote.fail = httpx.ReadTimeout("hung")
    await tick(a)
    assert len(a.remote.requests) == 1  # the rest of the remote waits for the next tick
    assert [r["state"] for r in await rows(a)] == ["reply_pending", "reply_pending"]


@pytest.mark.parametrize(
    ("status", "code", "reason"),
    [
        (429, "rate_limited", None),
        (409, "state_conflict", "context_busy"),
        (503, "not_ready", None),
        (401, "unauthorized", None),
        (403, "unauthorized", None),
    ],
)
async def test_a_refused_admission_is_never_acked_or_recorded(a, monkeypatch, status, code, reason):
    """The spec's named wrong fix is ACK before admission: no refusal ACKs."""

    async def refuse(self, *args):
        raise collector._Refused(status, code, reason)

    monkeypatch.setattr(collector.Collector, "_admit", refuse)
    a.remote.queue()
    await tick(a)
    assert a.remote.acked == []
    assert await rows(a) == []


async def test_a_404_on_a_mapped_context_forgets_the_mapping_without_acking(a, monkeypatch):
    first = a.remote.queue("1")
    await tick(a)
    await tick(a)
    a.remote.queue("2", context=first["contextId"])

    async def gone(self, peer, mid, text, context):
        raise collector._Refused(404, "not_found")

    monkeypatch.setattr(collector.Collector, "_admit", gone)
    await tick(a)
    assert len(a.remote.acked) == 1
    assert (await rows(a))[0]["local_context_id"] is None


async def test_an_unlisted_refusal_is_recorded_acked_and_alerted_once(a, monkeypatch):
    async def malformed(self, *args):
        raise collector._Refused(400, "invalid_message")

    monkeypatch.setattr(collector.Collector, "_admit", malformed)
    question = a.remote.queue("kept for the owner")
    await tick(a)
    await tick(a)
    (row,) = await rows(a)
    assert (row["state"], row["detail"], row["in_text"]) == (
        "failed",
        "admission_invalid_message",
        "kept for the owner",
    )
    assert a.remote.acked == [question["messageId"]]
    assert len(await alerts(a)) == 1


async def test_the_daily_brake_holds_within_the_same_day(a, limits):
    limits(daily=1)
    a.remote.queue("first")
    a.remote.queue("second")
    for _ in range(3):
        await tick(a)
    assert [r["state"] for r in await rows(a)][1] == "limited"


async def test_the_daily_brake_counts_turns_the_collector_did_not_start(a, limits):
    """A6: reply-triggered and direct turns for the peer count too."""
    limits(daily=1)
    peer = await a.registry.get(PEER)
    meta = json.dumps({"peer_id": PEER, "peer_epoch": peer["epoch"]})
    now = datetime.now(UTC).isoformat()
    await a.db.execute(
        "INSERT INTO cc_sessions(id,session_type,model,effort,status,source_tag,metadata,"
        "started_at,last_activity_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (
            str(uuid4()),
            "background_task",
            "sonnet",
            "medium",
            "completed",
            "agent_api",
            meta,
            now,
            now,
        ),
    )
    await a.db.commit()
    a.remote.queue()
    await tick(a)
    (row,) = await rows(a)
    assert (row["state"], row["detail"]) == ("limited", "daily")


async def test_a_newer_message_waits_behind_a_kept_one_in_its_context(a, limits, monkeypatch):
    """Order within a context: a newer message never overtakes a kept older one."""
    limits(daily=1)
    context = str(uuid4())
    a.remote.queue("blocker")  # uses the one turn today
    older = a.remote.queue("older", context=context)
    newer = a.remote.queue("newer", context=context)
    await tick(a)
    kept = {r["in_text"]: (r["state"], r["detail"]) for r in await rows(a)}
    assert kept["older"] == ("limited", "daily")
    assert "newer" not in kept  # left on the remote, not ACKed
    assert newer["messageId"] not in a.remote.acked
    assert older["messageId"] in a.remote.acked

    tomorrow = datetime.now(UTC) + timedelta(days=1)
    monkeypatch.setattr(collector, "_now", lambda: tomorrow)
    await tick(a)
    states = {r["in_text"]: r["state"] for r in await rows(a)}
    assert states["older"] == "admitted"
    # Session times are real, not the shifted clock, so the day's count stays low here;
    # what matters is that the older turn started before the newer one was taken.
    if "newer" in states:
        assert await started(a, "older") <= await started(a, "newer")


async def test_kept_rows_are_released_in_the_order_they_were_collected(a, limits, monkeypatch):
    """Rows collected in one tick tie on collected_at; insertion order breaks the tie."""
    limits(daily=1)
    a.remote.queue("blocker")
    a.remote.queue("first", mid="ffffffff-ffff-4fff-bfff-ffffffffffff")
    a.remote.queue("second", mid="00000000-0000-4000-8000-000000000001")
    await tick(a)
    tomorrow = datetime.now(UTC) + timedelta(days=1)
    monkeypatch.setattr(collector, "_now", lambda: tomorrow)
    await tick(a)
    # Both may run (session times are real, not the shifted clock); the order is the point.
    first, second = await started(a, "first"), await started(a, "second")
    assert first is not None and second is not None and first <= second


async def test_a_crash_after_the_retry_was_admitted_does_not_wait_a_day(a, limits):
    from genesis.peers.protocol import parse_send

    limits(daily=2)
    a.invoker.run_streaming.side_effect = [RuntimeError("synthetic"), _output("Second try")]
    question = a.remote.queue()
    await tick(a)  # admitted, fails
    # The retry was admitted, then the collector died before writing attempt=2.
    retry_id = collector._id("retry", PEER, question["messageId"])
    (row,) = await rows(a)
    body = {
        "message": {
            "messageId": retry_id,
            "role": "ROLE_USER",
            "parts": [{"text": "What is the status?"}],
        },
        "configuration": {"returnImmediately": True},
    }
    body["message"]["contextId"] = row["local_context_id"]  # exactly what the collector sends
    peer = await a.registry.get(PEER)
    await ConversationService(a.registry, a.runtime).send(
        PeerIdentity("", peer), parse_send(json.dumps(body).encode())
    )
    await settle(a)  # two turns today: the daily count is at the limit
    await tick(a)
    (row,) = await rows(a)
    # Adopted at once, not parked as retry_waiting for a day, and no false alert.
    assert (row["state"], row["attempt"], row["detail"]) == ("admitted", 2, None)
    assert await alerts(a) == []
    await tick(a)
    assert a.remote.posts[-1]["message"]["parts"] == [{"text": "Second try"}]


async def test_config_problems_do_not_count_as_retryable_failures(monkeypatch):
    calls = []

    class Scheduler:
        def add_job(self, fn, trigger, **kw):
            calls.append(fn)

    rt = SimpleNamespace(
        paused=False,
        record_job_success=lambda name: None,
        record_job_failure=lambda name, exc, retry=True: calls.append(retry),
    )
    collector.register(Scheduler(), rt)
    monkeypatch.setattr(collector, "collect", AsyncMock(return_value=["no_token", "poll_401"]))
    await calls[0]()
    monkeypatch.setattr(collector, "collect", AsyncMock(return_value=["poll"]))
    await calls[0]()
    assert calls[1:] == [False, True]


async def test_a_turn_that_never_started_before_a_restart_is_retried_not_held(a):
    """AM-8: no child ran (no execution_started), so nothing acted: retry as usual."""
    a.remote.queue()
    await tick(a)
    (row,) = await rows(a)
    async with a.registry.transaction() as db:  # boot reconciliation of a never-launched receipt
        await db.execute(
            "UPDATE cc_sessions SET status='failed', outcome_reason='outcome_unknown', "
            "metadata=json_remove(json_set(metadata,'$.native_state','failed'),"
            "'$.execution_started') WHERE id=?",
            (row["local_session_id"],),
        )
    await tick(a)
    (row,) = await rows(a)
    assert (row["state"], row["attempt"]) == ("admitted", 2)
    assert await alerts(a) == []


async def test_a_state_change_and_its_alert_commit_together(a, monkeypatch, limits):
    """A held message always comes with its alert: if the alert cannot be queued,
    the state change rolls back and the next tick tries both again."""
    limits(daily=1)
    a.remote.queue("first")
    a.remote.queue("second")

    async def broken(self, db, key, text):
        raise RuntimeError("alert queue unavailable")

    real = collector.Collector._queue_alert
    collector.Collector._queue_alert = broken
    try:
        await tick(a)
    finally:
        collector.Collector._queue_alert = real
    texts = [r["in_text"] for r in await rows(a)]
    assert "second" not in texts  # not recorded as kept without its alert
    await tick(a)
    kept = [r for r in await rows(a) if r["state"] == "limited"]
    assert [r["in_text"] for r in kept] == ["second"]
    assert len(await alerts(a)) == 1


# ── hostile or broken remote input ───────────────────────────────────────────


async def test_an_unstorable_message_does_not_stall_the_remote(a):
    """A lone surrogate is malformed: left on the remote, and the next message is taken."""
    bad = a.remote.queue("hello \ud800 there")
    good = a.remote.queue("a normal question")
    problems = await tick(a)
    assert "remote" not in problems and "message" not in problems  # refused up front
    assert [r["in_text"] for r in await rows(a)] == ["a normal question"]
    assert a.remote.acked == [good["messageId"]]
    assert bad["messageId"] not in a.remote.acked


async def test_a_page_is_read_to_page_size_only(a, monkeypatch):
    monkeypatch.setattr(collector, "PAGE_SIZE", 2)
    a.remote.page_size = 50  # the remote ignores pageSize and sends everything
    for n in range(5):
        a.remote.queue(f"q{n}", context=str(uuid4()))
    await tick(a)
    assert len(await rows(a)) == 2


async def test_an_oversized_response_body_is_not_parsed(a, monkeypatch):
    monkeypatch.setattr(collector, "MAX_RESPONSE", 1024)
    a.remote.queue("x" * 4000)
    for _ in range(3):
        problems = await tick(a)
    assert await rows(a) == []
    assert "poll_200" in problems  # an unusable body counts as a failed poll


async def test_open_rows_past_the_cap_pause_collection(a, monkeypatch, limits):
    monkeypatch.setattr(collector, "MAX_OPEN_ROWS", 2)
    limits(daily=1)
    for n in range(4):
        a.remote.queue(f"q{n}", context=str(uuid4()))
    problems = await tick(a)
    assert len(await rows(a)) == 2
    assert "open_rows" in problems
    assert len(a.remote.acked) == 2
    assert any("collection from it is paused" in alert["message"] for alert in await alerts(a))


async def test_a_dead_remote_with_pending_replies_still_reaches_job_health(a):
    a.remote.queue()
    await tick(a)
    await collector.Collector(a.runtime, a.registry).local_work()
    assert (await rows(a))[0]["state"] == "reply_pending"
    a.remote.fail = httpx.ReadTimeout("dead")
    seen = [await tick(a) for _ in range(3)]
    assert "reply" not in seen[0] and "reply" in seen[2]


async def test_a_kept_row_from_before_a_re_registration_is_closed_not_stuck(a, limits):
    limits(daily=1)
    a.remote.queue("first")
    a.remote.queue("second")
    await tick(a)
    async with a.registry.transaction() as db:  # re-registration renews the epoch
        await db.execute("UPDATE peers SET epoch=? WHERE peer_id=?", ("f" * 32, PEER))
    await tick(a)
    kept = [r for r in await rows(a) if r["in_text"] == "second"]
    assert [(r["state"], r["detail"]) for r in kept] == [("failed", "epoch_rotated")]
    assert any("re-registered" in alert["message"] for alert in await alerts(a))


# ── review round 1 (Codex) ───────────────────────────────────────────────────


async def test_an_automatic_release_waits_behind_an_older_held_message(a, limits, monkeypatch):
    """A daily-kept message never runs before an older message held in its context;
    the owner's own release still runs it at once."""
    from genesis.peers import remotes

    limits(daily=1)
    context = str(uuid4())
    entered = asyncio.Event()

    async def blocked(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    a.invoker.run_streaming.side_effect = blocked
    a.remote.queue("older", context=context)
    await collector.collect(a.runtime, registry=a.registry, transport=a.transport)
    await entered.wait()
    a.remote.queue("newer", context=context)  # the running turn used the day's allowance
    await collector.collect(a.runtime, registry=a.registry, transport=a.transport)
    for sid in tuple(a.runner._active):
        a.runner.cancel(sid)
    await settle(a)
    older = next(r for r in await rows(a) if r["in_text"] == "older")
    async with a.registry.transaction() as db:  # the restart cut it off after it started
        await db.execute(
            "UPDATE cc_sessions SET status='failed', outcome_reason='outcome_unknown', "
            "metadata=json_set(metadata,'$.native_state','failed','$.execution_started',1) "
            "WHERE id=?",
            (older["local_session_id"],),
        )
    a.invoker.run_streaming.side_effect = None
    await tick(a)
    states = {r["in_text"]: (r["state"], r["detail"]) for r in await rows(a)}
    assert states["older"] == ("limited", "interrupted")
    assert states["newer"] == ("limited", "daily")

    tomorrow = datetime.now(UTC) + timedelta(days=1)
    monkeypatch.setattr(collector, "_now", lambda: tomorrow)
    await tick(a)
    assert {r["in_text"]: r["state"] for r in await rows(a)}["newer"] == "limited"

    newer = next(r for r in await rows(a) if r["in_text"] == "newer")
    await remotes.mark(a.registry, PEER, "release", newer["remote_message_id"])
    await tick(a)
    assert {r["in_text"]: r["state"] for r in await rows(a)}["newer"] != "limited"


async def test_a_reply_from_before_a_re_registration_is_held_not_sent(a):
    """AM-9: an old-relationship reply waits for the owner; release sends it."""
    from genesis.peers import remotes

    question = a.remote.queue()
    await tick(a)
    await collector.Collector(a.runtime, a.registry).local_work()
    assert (await rows(a))[0]["state"] == "reply_pending"
    async with a.registry.transaction() as db:  # a restore renews the epoch
        await db.execute("UPDATE peers SET epoch=? WHERE peer_id=?", ("e" * 32, PEER))
    await tick(a)
    (row,) = await rows(a)
    assert (row["state"], row["detail"]) == ("reply_held", "epoch_rotated")
    assert row["out_text"] == "The answer"
    assert a.remote.posts == []
    assert any("re-registered and is held" in x["message"] for x in await alerts(a))
    await remotes.mark(a.registry, PEER, "release", question["messageId"])
    await tick(a)
    assert (await rows(a))[0]["state"] == "replied"
    assert len(a.remote.posts) == 1


async def test_a_non_ascii_reply_is_measured_as_sent(a):
    """httpx sends compact UTF-8; an ASCII-escaped measure would hold this as too large."""
    a.invoker.run_streaming.return_value = _output("\u4e2d" * 50000)  # 150,000 UTF-8 bytes
    a.remote.queue()
    await tick(a)
    await tick(a)
    (row,) = await rows(a)
    assert row["state"] == "replied"
    (body,) = a.remote.posts
    assert body["message"]["parts"][0]["text"] == "\u4e2d" * 50000


async def test_a_failing_ack_after_a_good_poll_still_reaches_job_health(a):
    a.remote.ack_fail = httpx.ReadTimeout("ack hangs")
    a.remote.queue()
    seen = [await tick(a) for _ in range(3)]
    assert "ack" not in seen[0] and "ack" in seen[2]


# ── review round 2 ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("status", [500, 503])
async def test_an_ack_error_leaves_it_unacked_and_reaches_job_health(a, status):
    a.remote.ack_status = status
    a.remote.queue()
    seen = [await tick(a) for _ in range(3)]
    (row,) = await rows(a)
    assert row["acked_at"] is None
    assert f"ack_{status}" not in seen[0] and f"ack_{status}" in seen[2]


async def test_an_ack_answered_without_an_ack_body_is_not_counted(a):
    a.remote.ack_body = {}
    a.remote.queue()
    await tick(a)
    (row,) = await rows(a)
    assert row["acked_at"] is None


async def test_an_ack_refused_401_alerts_as_denied(a):
    a.remote.ack_status = 401
    a.remote.queue()
    assert "ack_401" in await tick(a)
    assert any("(401) on ack" in r["message"] for r in await alerts(a))


async def test_a_dropped_message_whose_ack_never_landed_is_not_taken_again(a, limits, monkeypatch):
    from genesis.peers import remotes

    limits(daily=1)
    a.remote.ack_status = 503
    a.remote.queue("first")
    second = a.remote.queue("second")
    await tick(a)  # first admitted, second kept; neither ACK lands
    await remotes.mark(a.registry, PEER, "drop", second["messageId"])
    await tick(a)
    later = datetime.now(UTC) + timedelta(days=31)
    monkeypatch.setattr(collector, "_now", lambda: later)
    await tick(a)
    by_id = {r["remote_message_id"]: r for r in await rows(a)}
    kept = by_id[second["messageId"]]
    assert (kept["state"], kept["detail"], kept["in_text"]) == ("failed", "dropped", None)
    assert a.invoker.run_streaming.await_count == 1  # only "first" ever ran


async def test_a_crash_after_admission_adopts_the_turn_even_if_the_mapping_changed(a):
    from genesis.peers.protocol import parse_send

    first = a.remote.queue("one")
    await tick(a)
    await tick(a)  # replied; its row maps the conversation
    (row,) = await rows(a)
    second = a.remote.queue("two", context=first["contextId"])
    body = {
        "message": {
            "messageId": second["messageId"],
            "contextId": row["local_context_id"],
            "role": "ROLE_USER",
            "parts": [{"text": "two"}],
        },
        "configuration": {"returnImmediately": True},
    }
    peer = await a.registry.get(PEER)
    session = await ConversationService(a.registry, a.runtime).send(
        PeerIdentity("", peer), parse_send(json.dumps(body).encode())
    )
    await settle(a)  # admitted, then the collector died before its row
    async with a.registry.transaction() as db:  # and the mapping changed meanwhile
        await db.execute("UPDATE peer_collected SET local_context_id=NULL")
    await tick(a)
    (new,) = [r for r in await rows(a) if r["remote_message_id"] == second["messageId"]]
    assert (new["state"], new["local_session_id"]) == ("admitted", session["id"])
    assert await alerts(a) == []


async def test_a_successful_retry_records_its_context(a):
    a.invoker.run_streaming.side_effect = [RuntimeError("synthetic"), _output("Second try")]
    a.remote.queue()
    await tick(a)  # admitted, fails
    async with a.registry.transaction() as db:  # as after a context 404
        await db.execute("UPDATE peer_collected SET local_context_id=NULL")
    await tick(a)  # retried without a context: the turn gets a new one
    (row,) = await rows(a)
    assert row["attempt"] == 2 and row["local_context_id"]


async def test_a_retry_whose_context_is_gone_forgets_the_whole_mapping(a):
    a.invoker.run_streaming.side_effect = [RuntimeError("synthetic"), _output("Second try")]
    a.remote.queue()
    await tick(a)  # admitted, fails
    gone = str(uuid4())
    async with a.registry.transaction() as db:
        await db.execute("UPDATE peer_collected SET local_context_id=?", (gone,))
        await db.execute(
            "INSERT INTO peer_collected(peer_id,epoch,remote_message_id,remote_context_id,"
            "state,attempt,collected_at,local_context_id) SELECT peer_id,epoch,?,"
            "remote_context_id,'replied',1,collected_at,? FROM peer_collected",
            (str(uuid4()), gone),
        )
    await tick(a)
    assert {r["local_context_id"] for r in await rows(a)} == {None}


async def test_a_retry_for_a_revoked_peer_waits_instead_of_failing_twice(a):
    a.invoker.run_streaming.side_effect = [RuntimeError("synthetic"), _output("later")]
    a.remote.queue()
    await tick(a)
    await a.registry.grant(PEER, "conversation", "deny")
    await tick(a)
    (row,) = await rows(a)
    assert (row["state"], row["attempt"]) == ("admitted", 1)
    assert await alerts(a) == []


async def test_a_reply_answered_without_a_task_is_retried_not_counted(a):
    a.remote.queue()
    await tick(a)
    a.remote.replies = [(200, {})]
    await tick(a)
    (row,) = await rows(a)
    assert row["state"] == "reply_pending" and row["out_text"]
    await tick(a)
    assert (await rows(a))[0]["state"] == "replied"
    sent = [p["message"]["messageId"] for p in a.remote.posts]
    assert sent[-1] == sent[-2]  # the same message id: a repeat is idempotent there


async def test_a_released_reply_still_failing_after_24_hours_alerts(a, monkeypatch):
    from genesis.peers import remotes

    a.remote.queue()
    await tick(a)
    a.remote.replies = [(400, {})]
    await tick(a)  # held
    await remotes.mark(a.registry, PEER, "release")
    a.remote.replies = [(503, {})] * 3
    await tick(a)  # released, refused for now
    before = len(await alerts(a))
    later = datetime.now(UTC) + timedelta(hours=25)
    monkeypatch.setattr(collector, "_now", lambda: later)
    await tick(a)
    new = (await alerts(a))[before:]
    assert len(new) == 1 and "since your release" in new[0]["message"]


@pytest.mark.parametrize("change", ["remote disabled", "peer mode off"])
async def test_a_remote_switched_off_after_the_tick_listed_it_is_not_called(a, change):
    a.remote.queue()
    listed = {"peer_id": PEER, "url": URL, "token_name": REMOTE_TOKEN, "enabled": 1}
    async with a.registry.transaction() as db:
        if change == "remote disabled":
            await db.execute("UPDATE peer_remotes SET enabled=0")
        else:
            await db.execute("UPDATE peer_settings SET mode='disabled'")
    await collector.Collector(a.runtime, a.registry, transport=a.transport).remote(listed)
    assert a.remote.requests == []


async def test_a_daily_kept_message_waits_for_a_later_day_even_if_the_cap_rises(
    a, limits, monkeypatch
):
    limits(daily=1)
    a.remote.queue("first")
    a.remote.queue("second")
    await tick(a)
    limits(daily=5)
    await tick(a)
    assert [r["state"] for r in await rows(a)][1] == "limited"
    tomorrow = datetime.now(UTC) + timedelta(days=1)
    monkeypatch.setattr(collector, "_now", lambda: tomorrow)
    await tick(a)
    assert [r["state"] for r in await rows(a)][1] == "admitted"


async def test_a_message_id_in_two_epochs_needs_the_epoch(a):
    from genesis.peers import remotes

    mid = str(uuid4())
    async with a.registry.transaction() as db:
        for epoch in ("old-epoch", "new-epoch"):
            await db.execute(
                "INSERT INTO peer_collected(peer_id,epoch,remote_message_id,remote_context_id,"
                "state,detail,attempt,collected_at) VALUES(?,?,?,?,'limited','daily',1,?)",
                (PEER, epoch, mid, str(uuid4()), datetime.now(UTC).isoformat()),
            )
    with pytest.raises(remotes.Refusal, match="more than one epoch"):
        await remotes.mark(a.registry, PEER, "drop", mid)
    assert await remotes.mark(a.registry, PEER, "drop", mid, "old-epoch") == 1


def test_with_no_app_a_bearer_equal_to_the_loaded_signing_key_conflicts(monkeypatch):
    from genesis.dashboard import auth as dashboard_auth
    from genesis.peers.auth import credential_conflicts

    key = secrets.token_hex(32)
    monkeypatch.setattr(dashboard_auth, "_secret_key_cache", key)
    monkeypatch.setenv("GENESIS_REMOTE_PROBE_TOKEN", key)
    assert credential_conflicts(("GENESIS_REMOTE_PROBE_TOKEN",))
    monkeypatch.setenv("GENESIS_REMOTE_PROBE_TOKEN", secrets.token_hex(32))
    assert not credential_conflicts(("GENESIS_REMOTE_PROBE_TOKEN",))


async def test_a_retry_after_a_re_registration_holds_the_could_not_reply(a):
    a.invoker.run_streaming.side_effect = [RuntimeError("synthetic"), _output("later")]
    a.remote.queue()
    await tick(a)  # admitted, fails
    async with a.registry.transaction() as db:
        await db.execute("UPDATE peers SET epoch='rotated-epoch' WHERE peer_id=?", (PEER,))
    await tick(a)
    await tick(a)
    (row,) = await rows(a)
    # AM-9: the old-epoch turn settles locally; its reply is held for the owner.
    assert (row["state"], row["detail"]) == ("reply_held", "epoch_rotated")
    assert row["out_text"].startswith("I could not process")


async def test_a_release_that_is_held_again_alerts_again(a):
    from genesis.peers import remotes

    a.remote.queue()
    await tick(a)
    a.remote.replies = [(400, {})]
    await tick(a)  # held
    for _ in range(2):
        before = len(await alerts(a))
        await remotes.mark(a.registry, PEER, "release")
        a.remote.replies = [(400, {})]
        await tick(a)
        assert (await rows(a))[0]["state"] == "reply_held"
        assert len(await alerts(a)) == before + 1


async def test_retention_drops_finished_rows_of_an_old_epoch(a, monkeypatch):
    a.remote.ack_status = 503
    a.remote.queue()
    await tick(a)
    await tick(a)  # replied; its ACK never landed
    assert (await rows(a))[0]["acked_at"] is None
    async with a.registry.transaction() as db:
        await db.execute("UPDATE peers SET epoch='rotated-epoch' WHERE peer_id=?", (PEER,))
        await db.execute("UPDATE peer_remotes SET enabled=0")  # nothing re-listed
    later = datetime.now(UTC) + timedelta(days=31)
    monkeypatch.setattr(collector, "_now", lambda: later)
    await tick(a)
    assert await rows(a) == []


# ── review round 3: AM-11 ────────────────────────────────────────────────────


@pytest.mark.parametrize("switch", ["peer mode off", "remote disabled", "remote removed"])
@pytest.mark.parametrize("path", ["daily release", "owner release", "retry"])
async def test_no_new_turn_starts_while_switched_off(a, limits, monkeypatch, switch, path):
    from genesis.peers import remotes

    if path == "retry":
        a.invoker.run_streaming.side_effect = [RuntimeError("synthetic"), _output("later")]
        a.remote.queue()
    else:
        limits(daily=1)
        a.remote.queue("first")
        a.remote.queue("second")  # kept by the daily limit
    await tick(a)

    async def turn(on: bool):
        async with a.registry.transaction() as db:
            if switch == "peer mode off":
                await db.execute(
                    "UPDATE peer_settings SET mode=?", ("fallback" if on else "disabled",)
                )
            elif switch == "remote disabled":
                await db.execute("UPDATE peer_remotes SET enabled=?", (int(on),))
            elif on:
                await db.execute(
                    "INSERT INTO peer_remotes VALUES(?,?,?,1,'2026-01-01','2026-01-01')",
                    (PEER, URL, REMOTE_TOKEN),
                )
            else:
                await db.execute("DELETE FROM peer_remotes")

    await turn(False)
    if path == "owner release":
        await remotes.mark(a.registry, PEER, "release")
    tomorrow = datetime.now(UTC) + timedelta(days=1)
    monkeypatch.setattr(collector, "_now", lambda: tomorrow)
    runs = a.invoker.run_streaming.await_count
    await tick(a)
    await tick(a)
    assert a.invoker.run_streaming.await_count == runs  # nothing new started
    if path == "retry":
        assert (await rows(a))[0]["detail"] == "retry_waiting"
    await turn(True)
    await tick(a)
    assert a.invoker.run_streaming.await_count == runs + 1  # it waited, then ran


async def test_a_drop_on_a_retry_whose_session_is_gone_is_carried_out(a):
    a.invoker.run_streaming.side_effect = [RuntimeError("synthetic"), _output("later")]
    a.remote.queue()
    await tick(a)
    async with a.registry.transaction() as db:
        await db.execute(
            "UPDATE peer_collected SET detail='retry_waiting', local_session_id=?, "
            "owner_action='drop'",
            (str(uuid4()),),
        )
    await tick(a)
    (row,) = await rows(a)
    assert (row["state"], row["detail"]) == ("failed", "dropped")


# ── review round 4 (#5770) ───────────────────────────────────────────────────


async def _direct_send(a, mid, text, context=None):
    """A turn admitted under ``mid`` outside the collector (a direct send, or the
    collector's own admission before a crash)."""
    from genesis.peers.protocol import parse_send

    peer = await a.registry.get(PEER)
    body = collector._send_body(mid, text, context)
    session = await ConversationService(a.registry, a.runtime).send(
        PeerIdentity("", peer), parse_send(json.dumps(body).encode())
    )
    await settle(a)
    return session


async def test_a_receipt_holding_another_message_is_not_adopted(a):
    """#5770 item 1: the remote reused an id between a direct send and its outbox."""
    mid = str(uuid4())
    other = await _direct_send(a, mid, "a different question")
    a.remote.queue("the outbox question", mid=mid)
    await tick(a)
    (row,) = await rows(a)
    assert (row["state"], row["detail"]) == ("failed", "receipt_conflict")
    assert row["local_session_id"] != other["id"]
    assert row["in_text"] == "the outbox question"  # kept for the owner to read
    assert mid in a.remote.acked  # recorded and alerted, not listed again
    assert any("does not match" in x["message"] for x in await alerts(a))
    assert len(a.remote.posts) == 0  # the other turn's answer is never sent as this reply


async def test_a_genuine_receipt_with_no_context_is_adopted(a):
    mid = str(uuid4())
    session = await _direct_send(a, mid, "the question")
    a.remote.queue("the question", mid=mid)
    await tick(a)
    (row,) = await rows(a)
    assert (row["state"], row["local_session_id"]) == ("admitted", session["id"])
    assert await alerts(a) == []


async def test_a_retry_receipt_holding_another_message_is_not_adopted(a):
    a.invoker.run_streaming.side_effect = [RuntimeError("synthetic"), _output("never")]
    question = a.remote.queue("the question")
    await tick(a)  # admitted, fails: the retry comes next
    retry_id = collector._id("retry", PEER, question["messageId"])
    await _direct_send(a, retry_id, "something else")
    await tick(a)
    (row,) = await rows(a)
    assert (row["state"], row["detail"]) == ("failed", "receipt_conflict")
    assert row["in_text"] == "the question"


async def test_a_release_receipt_holding_another_message_is_not_adopted(a, limits, monkeypatch):
    """The _readmit sibling: a kept message whose receipt id holds another message."""
    limits(daily=1)
    a.remote.queue("first")
    kept = a.remote.queue("second")
    await tick(a)
    assert [r["detail"] for r in await rows(a)][-1] == "daily"
    await _direct_send(a, kept["messageId"], "not the kept text")
    tomorrow = datetime.now(UTC) + timedelta(days=1)
    monkeypatch.setattr(collector, "_now", lambda: tomorrow)
    await tick(a)
    (row,) = [r for r in await rows(a) if r["remote_message_id"] == kept["messageId"]]
    assert (row["state"], row["detail"]) == ("failed", "receipt_conflict")
    assert row["in_text"] == "second"


async def test_a_drop_written_before_a_kept_message_starts_stops_it(a, limits, monkeypatch):
    """#5770 item 7's sibling: local work reads its rows once; a drop written
    before the turn starts wins, so no turn runs for a dropped message."""
    limits(daily=1)
    a.remote.queue("first")
    kept = a.remote.queue("second")
    await tick(a)
    tomorrow = datetime.now(UTC) + timedelta(days=1)
    monkeypatch.setattr(collector, "_now", lambda: tomorrow)
    real = collector.Collector._older_held

    async def owner_drops_meanwhile(self, row):
        async with a.registry.transaction() as db:  # the owner's CLI, mid-tick
            await db.execute(
                "UPDATE peer_collected SET owner_action='drop' WHERE remote_message_id=?",
                (kept["messageId"],),
            )
        return await real(self, row)

    monkeypatch.setattr(collector.Collector, "_older_held", owner_drops_meanwhile)
    runs = a.invoker.run_streaming.await_count
    await tick(a)
    assert a.invoker.run_streaming.await_count == runs  # no turn for the dropped message
    monkeypatch.setattr(collector.Collector, "_older_held", real)
    await tick(a)
    (row,) = [r for r in await rows(a) if r["remote_message_id"] == kept["messageId"]]
    assert (row["state"], row["detail"]) == ("failed", "dropped")


async def test_a_context_hold_from_before_a_re_registration_is_closed(a, limits):
    """#5770 item 2: a context hold has no automatic path; it must not wait forever."""
    limits(context=1)
    first = a.remote.queue("first")
    a.remote.queue("second", context=first["contextId"])
    await tick(a)
    assert [r["detail"] for r in await rows(a)] == [None, "context"]
    async with a.registry.transaction() as db:  # re-registration renews the epoch
        await db.execute("UPDATE peers SET epoch=? WHERE peer_id=?", ("f" * 32, PEER))
    await tick(a)
    held = [r for r in await rows(a) if r["in_text"] == "second"]
    assert [(r["state"], r["detail"]) for r in held] == [("failed", "epoch_rotated")]


async def test_old_epoch_rows_do_not_count_against_the_open_row_cap(a, monkeypatch):
    monkeypatch.setattr(collector, "MAX_OPEN_ROWS", 2)
    async with a.registry.transaction() as db:  # held replies of an earlier relationship
        for _ in range(2):
            await db.execute(
                "INSERT INTO peer_collected(peer_id, epoch, remote_message_id, "
                "remote_context_id, state, detail, out_text, attempt, collected_at) "
                "VALUES(?,?,?,?,'reply_held','epoch_rotated','old',1,?)",
                (PEER, "e" * 32, str(uuid4()), str(uuid4()), datetime.now(UTC).isoformat()),
            )
    a.remote.queue("new")
    problems = await tick(a)
    assert "open_rows" not in problems
    assert [r["state"] for r in await rows(a) if r["in_text"] == "new"] == ["admitted"]


async def test_a_compressed_answer_is_never_decompressed(a, monkeypatch):
    """#5770 item 4: the byte cap bounds the raw body; nothing is decoded."""
    decoded = []
    real = httpx.Response.aiter_bytes

    def spy(self, *args, **kw):
        decoded.append(self.headers.get("content-encoding"))
        return real(self, *args, **kw)

    monkeypatch.setattr(httpx.Response, "aiter_bytes", spy)
    a.remote.headers = {"content-encoding": "gzip"}
    a.remote.queue()
    await tick(a)
    assert await rows(a) == []  # unreadable, so nothing taken
    assert "gzip" not in decoded
    assert all(r.headers["accept-encoding"] == "identity" for r in a.remote.requests)


async def test_a_streamed_compressed_body_is_never_pulled(a):
    """As on a real install, the body arrives as a stream (MockTransport reads a
    content= body up front, so the test above cannot show this): not one chunk of
    an encoded answer is pulled, so nothing can be decompressed."""
    import gzip

    pulled = []

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            pulled.append(True)
            yield gzip.compress(b'{"messages": [], "nextPageToken": ""}')

    def handler(request):
        return httpx.Response(
            200,
            headers={"content-type": "application/json", "content-encoding": "gzip"},
            stream=Stream(),
        )

    a.transport = httpx.MockTransport(handler)
    problems = await tick(a)
    assert pulled == []
    assert await rows(a) == []
    assert collector._poll_failures[PEER] == 1 and "poll_200" not in problems  # one blip


async def test_failed_acks_in_one_tick_count_as_one_failed_tick(a):
    """#5770 item 5: three failed ACKs in one tick are not three failed ticks."""
    a.remote.ack_status = 500
    for n in range(3):
        a.remote.queue(f"q{n}", context=str(uuid4()))
    problems = await tick(a)
    assert collector._poll_failures[PEER] == 1
    assert not any(p.startswith("ack") for p in problems)


async def test_a_drop_written_while_an_earlier_reply_posts_is_honoured(a, monkeypatch):
    """#5770 item 7: the reply loop reads its rows once; a later drop still wins."""
    first = a.remote.queue("one", context=str(uuid4()))
    second = a.remote.queue("two", context=str(uuid4()))
    await tick(a)
    await collector.Collector(a.runtime, a.registry).local_work()
    assert [r["state"] for r in await rows(a)] == ["reply_pending", "reply_pending"]
    real = collector.Collector._call

    async def call_then_owner_drops(self, client, method, path, *args, **kw):
        result = await real(self, client, method, path, *args, **kw)
        if path == "/message:send":
            async with a.registry.transaction() as db:  # the owner's CLI, mid-tick
                await db.execute(
                    "UPDATE peer_collected SET owner_action='drop' WHERE remote_message_id=?",
                    (second["messageId"],),
                )
        return result

    monkeypatch.setattr(collector.Collector, "_call", call_then_owner_drops)
    await tick(a)
    replied_to = [p["metadata"]["inReplyTo"] for p in a.remote.posts]
    assert replied_to == [first["messageId"]]
    monkeypatch.setattr(collector.Collector, "_call", real)
    await tick(a)
    by_id = {r["remote_message_id"]: r for r in await rows(a)}
    assert (by_id[second["messageId"]]["state"], by_id[second["messageId"]]["detail"]) == (
        "failed",
        "dropped",
    )
