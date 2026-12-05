"""Relayed-action approval (payments/action.py) through the real vault socket and registry.

The registry is real; only the Telegram bot is faked. A tap is delivered as the
callback handler would deliver it (``registry.handle_tap``) on the message the
fake bot recorded. The service clock is injected for the deadlines.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
from datetime import UTC, datetime

import aiosqlite
import pytest
from telegram import Chat, Message, User

from genesis.db.crud import payment_vault_events as audit
from genesis.payments import action as act
from genesis.payments import approval as ap
from genesis.payments.peer_check import FOREGROUND, Peer, PeerRefused, start_of
from genesis.payments.vault_service import VaultService

MIG = importlib.import_module("genesis.db.migrations.20261011060631_payment_vault_events")
OWNER = 1001
HOST = "shop.example.com"
TITLE = "Checkout - Example Shop"
LABEL = "Buy now"


def _me(**over) -> Peer:
    pid = os.getpid()
    base = dict(
        pid=pid,
        start=start_of(pid),
        comm="python",
        chain=("terse", "claude"),
        claude_pid=4321,
        kind=FOREGROUND,
    )
    return Peer(**{**base, **over})


class FakeBot:
    def __init__(self) -> None:
        self.sent: list[Message] = []

    async def send_message(self, **kw):
        msg = Message(
            message_id=500 + len(self.sent),
            date=datetime.now(UTC),
            chat=Chat(id=kw["chat_id"], type=Chat.PRIVATE),
            text=kw["text"],
            from_user=User(id=9, first_name="bot", is_bot=True),
            reply_markup=kw.get("reply_markup"),
        )
        msg.set_bot(self)
        self.sent.append(msg)
        return msg


class Ctx:
    def __init__(self, svc, reg, bot, clock, db) -> None:
        self.svc, self.reg, self.bot, self.clock, self.db = svc, reg, bot, clock, db
        self.peer = _me()
        self.refuse_peer: PeerRefused | None = None
        self.notices: list[str] = []

    async def ask(self, payload: dict) -> dict:
        reader, writer = await asyncio.open_unix_connection(str(self.svc._socket_path))
        writer.write((json.dumps(payload) + "\n").encode())
        await writer.drain()
        line = await reader.readline()
        writer.close()
        return json.loads(line)

    async def request(self, **over) -> dict:
        payload = {
            "op": "action_request",
            "host": HOST,
            "page_title": TITLE,
            "control_label": LABEL,
            "action": "click",
            "relay_peer": "muse",
        } | over
        return await self.ask(payload)

    async def status(self, nonce: str) -> dict:
        return await self.ask({"op": "action_status", "nonce": nonce})

    async def consume(self, nonce: str, **over) -> dict:
        payload = {
            "op": "action_consume",
            "nonce": nonce,
            "host": HOST,
            "control_label": LABEL,
            "action": "click",
        } | over
        return await self.ask(payload)

    async def sent(self, n: int = 1) -> Message:
        await _until(lambda: len(self.bot.sent) >= n and self._registry_waiting())
        return self.bot.sent[n - 1]

    def _registry_waiting(self) -> bool:
        return any(p.message_id is not None for p in self.reg._pending.values())

    async def tap(self, *, deny: bool = False, n: int = 1) -> str:
        msg = await self.sent(n)
        nonce = msg.reply_markup.inline_keyboard[0][0].callback_data.split(":", 1)[1]
        return await self.reg.handle_tap(nonce, OWNER, msg, deny=deny)

    async def granted(self, **over) -> str:
        nonce = (await self.request(**over))["nonce"]
        assert await self.tap() == ap.GRANTED
        await _until(lambda: self.svc._actions._open(nonce).state == act.GRANTED)
        return nonce

    async def events(self) -> list[dict]:
        return list(reversed(await audit.list_recent(self.db, 500)))

    async def names(self) -> list[str]:
        """Every row but the key's own (a start with no vault records a refused load)."""
        return [e["event"] for e in await self.events() if e["event"] not in audit.KEY_EVENTS]


async def _until(pred, timeout: float = 3.0) -> None:
    async with asyncio.timeout(timeout):
        while not pred():
            await asyncio.sleep(0.005)


@pytest.fixture
async def db(tmp_path):
    async with aiosqlite.connect(str(tmp_path / "g.db")) as conn:
        await MIG.up(conn)
        yield conn


@pytest.fixture
async def ctx(db, tmp_path):
    clock = [1000.0]
    holder: dict = {}
    reg = ap.PaymentApprovalRegistry()
    bot = FakeBot()

    def peer(pid, **_k):
        if holder["ctx"].refuse_peer is not None:
            raise holder["ctx"].refuse_peer
        return holder["ctx"].peer

    svc = VaultService(
        db,
        vault_path=tmp_path / "no_vault",  # no card vault: an action needs none
        socket_path=tmp_path / "run" / "v.sock",
        clock=lambda: clock[0],
        approvals=reg,
        release_peer=peer,
    )
    reg.attach_audit(svc._audit)
    reg.attach_bot(bot, OWNER)
    await svc.start()
    c = Ctx(svc, reg, bot, clock, db)
    holder["ctx"] = c

    async def notify(text):
        c.notices.append(text)
        return True

    reg.notify = notify
    yield c
    await svc.stop()
    # Free text never reaches a row: the title and the label are lengths only.
    for row in await c.events():
        text = json.dumps(row)
        assert TITLE not in text and LABEL not in text


# -- one tap, one action ---------------------------------------------------------


async def test_approve_then_one_consume_runs_once(ctx):
    reply = await ctx.request()
    assert reply["ok"] and not ctx.svc.unlocked  # no key, no card vault needed
    nonce = reply["nonce"]
    msg = await ctx.sent()
    assert msg.text.splitlines() == [
        "Purchase approval (relayed)",
        f"Site: {HOST} (as the page shows it)",
        f"Page title: {TITLE} (as the page shows it)",
        f"Control: {LABEL} (as the page shows it)",
        "Action: click",
        "Relayed from: muse (as stated by the session)",
        f"Requester: python pid {os.getpid()}, foreground session (claude pid 4321)",
        "Approve lets this one action go through, once. Deny refuses.",
    ]
    assert (await ctx.status(nonce))["state"] == "pending"
    assert await ctx.tap() == ap.GRANTED
    await _until(lambda: ctx.svc._actions._open(nonce).state == act.GRANTED)
    status = await ctx.status(nonce)
    assert (status["state"], status["expires_in_s"]) == ("granted", act.GRANT_USE_S)
    assert (await ctx.consume(nonce))["ok"] is True
    second = await ctx.consume(nonce)
    assert (second["ok"], second["state"]) == (False, "consumed")
    assert (await ctx.status(nonce))["state"] == "consumed"
    assert await ctx.names() == [
        "action_requested",
        "action_granted",
        "action_consumed",
    ]


async def test_deny_declines_and_nothing_can_be_consumed(ctx):
    nonce = (await ctx.request())["nonce"]
    assert await ctx.tap(deny=True) == ap.DENIED
    await _until(lambda: ctx.svc._actions._open(nonce) is None)
    assert (await ctx.status(nonce))["state"] == "denied"
    assert (await ctx.consume(nonce))["ok"] is False
    assert await ctx.names() == ["action_requested", "action_denied"]


async def test_no_tap_expires_at_the_backstop(ctx):
    nonce = (await ctx.request())["nonce"]
    await ctx.sent()
    ctx.clock[0] += act.BACKSTOP_S + 121
    assert (await ctx.status(nonce))["state"] == "expired"
    await _until(lambda: not ctx.reg._pending)  # the registry's request was cancelled
    assert await ctx.names() == ["action_requested", "action_expired"]
    assert (await ctx.events())[-1]["detail"]["reason"] == "approval backstop"


@pytest.mark.parametrize(
    "over",
    [
        {"host": "other.example.com"},
        {"action": "fill_enter"},
        {"control_label": "Place order"},
        {"focus": True},
        {"host": "127.0.0.1"},
    ],
)
async def test_a_changed_page_spends_the_grant(ctx, over):
    nonce = await ctx.granted()
    reply = await ctx.consume(nonce, **over)
    assert (reply["ok"], reply["error"]) == (False, "changed")
    assert (await ctx.consume(nonce))["ok"] is False, "the grant is spent"
    assert (await ctx.status(nonce))["state"] == "refused"
    rows = await ctx.events()
    assert rows[-1]["event"] == "action_refused"
    assert rows[-1]["detail"]["reason"] == "changed after approval"


async def test_another_process_cannot_consume_and_does_not_spend_it(ctx):
    nonce = await ctx.granted()
    ctx.peer = _me(pid=ctx.peer.pid + 1)
    assert (await ctx.consume(nonce))["error"] == "not the requesting process"
    ctx.peer = _me()
    assert (await ctx.consume(nonce))["ok"] is True


async def test_a_grant_unused_for_two_minutes_expires_and_tells_the_owner_once(ctx):
    nonce = await ctx.granted()
    ctx.clock[0] += act.GRANT_USE_S + 1
    assert (await ctx.status(nonce))["state"] == "expired"
    assert (await ctx.consume(nonce))["ok"] is False
    await ctx.status(nonce)
    assert ctx.notices == [act.UNUSED_NOTICE]
    rows = await ctx.events()
    assert rows[-1]["event"] == "action_expired"
    assert rows[-1]["detail"]["reason"] == "grant unused"


async def test_a_consumed_grant_sends_no_notice(ctx):
    nonce = await ctx.granted()
    assert (await ctx.consume(nonce))["ok"] is True
    ctx.clock[0] += act.GRANT_USE_S + 1
    await ctx.status(nonce)
    assert ctx.notices == []


async def test_the_unused_grant_is_not_yet_expired_at_120_seconds(ctx):
    nonce = await ctx.granted()
    ctx.clock[0] += act.GRANT_USE_S
    assert (await ctx.consume(nonce))["ok"] is True


# -- slots, re-attach --------------------------------------------------------------


async def test_a_repeat_reattaches_with_no_second_message(ctx):
    first = await ctx.request()
    await ctx.sent()
    again = await ctx.request()
    assert (again["nonce"], again["attached"]) == (first["nonce"], True)
    assert len(ctx.bot.sent) == 1


async def test_a_repeat_after_the_grant_reattaches_to_it(ctx):
    nonce = await ctx.granted()
    assert (await ctx.request())["nonce"] == nonce
    assert (await ctx.consume(nonce))["ok"] is True


async def test_a_different_action_gets_approval_pending_naming_the_open_one(ctx):
    await ctx.request()
    await ctx.sent()
    reply = await ctx.request(action="key", control_label="Pay")
    assert reply == {"ok": False, "error": "approval_pending", "pending": ["click", HOST]}
    assert len(ctx.bot.sent) == 1


async def test_after_a_consume_the_next_action_asks_a_new_tap(ctx):
    nonce = await ctx.granted()
    assert (await ctx.consume(nonce))["ok"] is True
    second = await ctx.request()
    assert second["nonce"] != nonce
    await ctx.sent(2)


async def test_a_card_release_slot_and_an_action_slot_are_independent(ctx):
    marker = object()
    ctx.svc._release._slot = marker  # a release in flight
    nonce = (await ctx.request())["nonce"]
    assert ctx.svc._release._slot is marker
    ctx.svc._release._slot = None
    await ctx.svc._release.abort("a test abort")
    assert ctx.svc._actions._open(nonce) is not None


# -- lifecycle -------------------------------------------------------------------


async def test_a_requester_that_exited_is_refused_and_checked_every_30_seconds(ctx):
    ctx.peer = _me(start=start_of(os.getpid()) + 1)  # same pid, another process start
    nonce = (await ctx.request())["nonce"]
    await ctx.sent()  # the check comes 30 s later, after the request row
    ask = ctx.svc._actions._open(nonce)
    assert ask.timer is not None and ask.timer.when() - asyncio.get_running_loop().time() <= 30
    ctx.svc._actions._tick(ask)
    await _until(lambda: ctx.svc._actions._open(nonce) is None)
    assert (await ctx.status(nonce))["state"] == "refused"
    rows = await ctx.events()
    assert rows[-1]["event"] == "action_refused"
    assert rows[-1]["detail"]["reason"] == "requester gone"


async def test_cancel_from_the_requester_ends_it(ctx):
    nonce = (await ctx.request())["nonce"]
    await ctx.sent()
    ctx.peer = _me(pid=ctx.peer.pid + 1)
    assert (await ctx.ask({"op": "action_cancel", "nonce": nonce}))["ok"] is False
    ctx.peer = _me()
    assert (await ctx.ask({"op": "action_cancel", "nonce": nonce}))["ok"] is True
    assert (await ctx.status(nonce))["state"] == "cancelled"
    await _until(lambda: not ctx.reg._pending)
    names = await ctx.names()
    assert names[-1] == "action_cancelled" and names.count("action_cancelled") == 1


async def test_a_dropped_key_leaves_action_approvals_alone(ctx):
    nonce = (await ctx.request())["nonce"]
    await ctx.svc._drop("key_dropped", "a test drop")
    assert ctx.svc._actions._open(nonce) is not None


async def test_stop_writes_the_closing_row(ctx):
    nonce = (await ctx.request())["nonce"]
    await ctx.sent()
    await ctx.svc.stop()
    assert ctx.svc._actions._open(nonce) is None
    rows = await ctx.events()
    refused = [r for r in rows if r["event"] == "action_refused"]
    assert refused and refused[-1]["detail"]["reason"] == "the vault service stopped"


# -- refusals --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("over", "error"),
    [
        ({"host": "127.0.0.1"}, "bad host"),
        ({"host": "localhost"}, "bad host"),
        ({"action": "submit"}, "bad action"),
        ({"control_label": 7}, "bad control_label"),
        ({"focus": "yes"}, "bad focus"),
        ({"page_title": None}, "bad page_title"),
        ({"relay_peer": "Muse!"}, "bad relay_peer"),
        ({"control_label": "Pay 4242 4242 4242 4242"}, "the approval text was refused"),
    ],
)
async def test_bad_input_is_refused_before_any_tap(ctx, over, error):
    reply = await ctx.request(**over)
    assert reply == {"ok": False, "error": error}
    assert ctx.bot.sent == []
    assert (await ctx.names())[-1] == "action_refused"


async def test_no_bot_refuses(ctx):
    ctx.reg._bot = None
    assert (await ctx.request())["error"] == "approval is unavailable"
    assert ctx.bot.sent == []


async def test_no_audit_refuses(ctx):
    db, ctx.svc._db = ctx.svc._db, None
    try:
        assert (await ctx.request())["error"] == "the audit log is unavailable"
    finally:
        ctx.svc._db = db
    assert ctx.bot.sent == []


async def test_a_peer_that_is_not_the_health_server_is_refused(ctx):
    """The shared-server invariant: only peer_check's verified peer reaches the ops."""
    ctx.refuse_peer = PeerRefused("argv", {"argv": "shared"})
    assert await ctx.request() == {"ok": False, "error": "peer not allowed"}
    rows = await ctx.events()
    assert rows[-1]["event"] == "action_refused"
    assert rows[-1]["detail"]["reason"] == "peer not allowed"


async def test_vault_status_ignores_action_rows(ctx):
    nonce = await ctx.granted()
    await ctx.consume(nonce)
    assert (await ctx.svc.status())["last_event"]["event"] == "key_load_refused"


# -- review round 1: deadline at consume, re-arm, re-attach, AM-4 notices, late taps ---


async def test_consume_checks_the_deadline_even_if_no_timer_ran(ctx):
    nonce = await ctx.granted()
    ctx.clock[0] += act.GRANT_USE_S + 1
    # Straight to the op, past handle()'s own sweep: the deadline still binds.
    reply = await ctx.svc._actions.consume(
        {"nonce": nonce, "host": HOST, "action": "click", "control_label": LABEL}, ctx.peer
    )
    assert (reply["ok"], reply["state"]) == (False, "expired")


async def test_a_living_requester_is_checked_again_every_tick(ctx):
    nonce = (await ctx.request())["nonce"]
    await ctx.sent()
    ask = ctx.svc._actions._open(nonce)
    for _ in range(2):
        ctx.svc._actions._tick(ask)
        await _until(lambda: ask.timer is not None)
    assert ctx.svc._actions._open(nonce) is ask


async def test_after_an_unused_grant_expires_a_reattach_asks_a_new_tap(ctx):
    nonce = await ctx.granted()
    ctx.clock[0] += act.GRANT_USE_S + 1
    again = await ctx.request()
    assert again["nonce"] != nonce and "attached" not in again
    await ctx.sent(2)


async def _notices(ctx, n):
    await _until(lambda: len(ctx.notices) >= n)
    await asyncio.sleep(0.05)
    return ctx.notices


@pytest.mark.parametrize("ending", ["gone", "cancel", "changed", "stop"])
async def test_every_grant_that_ends_unused_tells_the_owner_once(ctx, ending):
    """AM-4: the owner saw "Approved"; if nothing is done, they hear so once."""
    nonce = await ctx.granted()
    if ending == "gone":
        ask = ctx.svc._actions._open(nonce)
        ctx.svc._actions._alive = lambda pid, start: False
        ctx.svc._actions._tick(ask)
    elif ending == "cancel":
        assert (await ctx.ask({"op": "action_cancel", "nonce": nonce}))["ok"] is True
    elif ending == "changed":
        assert (await ctx.consume(nonce, control_label="Other"))["error"] == "changed"
    else:
        await ctx.svc.stop()
    assert await _notices(ctx, 1) == [act.UNUSED_NOTICE]


async def test_a_pending_request_that_ends_sends_no_notice(ctx):
    nonce = (await ctx.request())["nonce"]
    await ctx.sent()
    assert (await ctx.ask({"op": "action_cancel", "nonce": nonce}))["ok"] is True
    await asyncio.sleep(0.05)
    assert ctx.notices == []


async def test_a_late_tap_on_an_ended_request_is_an_action_row(ctx):
    nonce = (await ctx.request())["nonce"]
    msg = await ctx.sent()
    assert (await ctx.ask({"op": "action_cancel", "nonce": nonce}))["ok"] is True
    await _until(lambda: not ctx.reg._pending)
    tapped = msg.reply_markup.inline_keyboard[0][0].callback_data.split(":", 1)[1]
    assert await ctx.reg.handle_tap(tapped, OWNER, msg) == ap.REFUSED
    rows = await ctx.events()
    assert rows[-1]["event"] == "action_refused"
    assert rows[-1]["detail"]["reason"] == "unknown nonce"
    assert "approval_refused" not in await ctx.names()


# -- review round 2 ------------------------------------------------------------------


async def test_a_second_tap_racing_the_grant_row_is_an_action_row(ctx):
    """Telegram runs taps concurrently: the late one is still recorded as the action's."""
    nonce = (await ctx.request())["nonce"]
    msg = await ctx.sent()
    tapped = msg.reply_markup.inline_keyboard[0][0].callback_data.split(":", 1)[1]
    first, second = await asyncio.gather(
        ctx.reg.handle_tap(tapped, OWNER, msg), ctx.reg.handle_tap(tapped, OWNER, msg)
    )
    assert sorted([first, second]) == [ap.GRANTED, ap.REFUSED]
    await _until(lambda: ctx.svc._actions._open(nonce).state == act.GRANTED)
    assert "approval_refused" not in await ctx.names()


async def test_a_consume_whose_row_fails_does_not_act_and_tells_the_owner(ctx, monkeypatch):
    nonce = await ctx.granted()
    real = ctx.svc._audit

    async def failing(event, detail=None, **kw):
        if event == "action_consumed":
            return False
        return await real(event, detail, **kw)

    monkeypatch.setattr(ctx.svc, "_audit", failing)
    reply = await ctx.consume(nonce)
    assert (reply["ok"], reply["state"]) == (False, "refused")
    assert await _notices(ctx, 1) == [act.UNUSED_NOTICE]
    rows = await ctx.events()
    assert rows[-1]["event"] == "action_refused"
    assert rows[-1]["detail"]["reason"] == "the audit write failed"


async def test_a_stop_closes_every_request_before_any_notice(ctx):
    nonce = await ctx.granted()
    other = _me(pid=ctx.peer.pid + 7)
    ctx.peer = other
    ctx.svc._actions._alive = lambda pid, start: True
    pending = (await ctx.request(control_label="Pay now"))["nonce"]
    ctx.peer = _me()
    await ctx.svc.stop()
    assert ctx.svc._actions._open(nonce) is None and ctx.svc._actions._open(pending) is None
    refused = [r for r in await ctx.events() if r["event"] == "action_refused"]
    assert len(refused) == 2
    assert ctx.notices == [act.UNUSED_NOTICE], "one notice: only the granted one was approved"


async def test_a_stop_sends_the_notice_of_a_close_still_waiting_on_its_row(ctx, monkeypatch):
    """A grant ended just before the stop: its close waits on the row, and the
    stop would cancel it; the stop sends the notice, and the close does not again."""
    nonce = await ctx.granted()
    real = ctx.svc._audit
    gate = asyncio.Event()

    async def slow(event, detail=None, **kw):
        if event == "action_cancelled":
            await gate.wait()
        return await real(event, detail, **kw)

    monkeypatch.setattr(ctx.svc, "_audit", slow)
    cancel = asyncio.ensure_future(ctx.ask({"op": "action_cancel", "nonce": nonce}))
    await _until(lambda: ctx.svc._actions._open(nonce) is None)
    await ctx.svc._actions.abort("stopping", stopping=True)
    assert ctx.notices == [act.UNUSED_NOTICE]
    gate.set()
    await cancel
    await asyncio.sleep(0.05)
    assert ctx.notices == [act.UNUSED_NOTICE]


async def test_a_stop_with_open_requests_still_sends_a_waiting_close_its_notice(
    ctx, monkeypatch
):
    nonce = await ctx.granted()
    ctx.peer = _me(pid=ctx.peer.pid + 7)
    ctx.svc._actions._alive = lambda pid, start: True
    await ctx.request(control_label="Pay now")  # another requester's open request
    ctx.peer = _me()
    real = ctx.svc._audit
    gate = asyncio.Event()

    async def slow(event, detail=None, **kw):
        if event == "action_cancelled":
            await gate.wait()
        return await real(event, detail, **kw)

    monkeypatch.setattr(ctx.svc, "_audit", slow)

    def spawn_dies(coro, name):  # a stop cancels spawned tasks: model that
        coro.close()

    monkeypatch.setattr(ctx.svc._actions, "_spawn", spawn_dies)
    cancel = asyncio.ensure_future(ctx.ask({"op": "action_cancel", "nonce": nonce}))
    await _until(lambda: ctx.svc._actions._open(nonce) is None)
    ctx.svc._stopped = True  # stop() sets this before it aborts
    stopping = asyncio.ensure_future(ctx.svc._actions.abort("stopping", stopping=True))
    await asyncio.sleep(0)
    gate.set()  # the close's row returns while the abort writes its own rows
    await stopping
    await cancel
    await asyncio.sleep(0.05)
    assert ctx.notices == [act.UNUSED_NOTICE]


async def test_a_stop_waits_for_a_notice_already_on_its_way(ctx):
    nonce = await ctx.granted()
    gate = asyncio.Event()
    sent = []

    async def slow_notify(text):
        await gate.wait()
        sent.append(text)
        return True

    ctx.reg.notify = slow_notify
    assert (await ctx.ask({"op": "action_cancel", "nonce": nonce}))["ok"] is True
    await _until(lambda: ctx.svc._actions._notices)
    stopping = asyncio.ensure_future(ctx.svc._actions.abort("stopping", stopping=True))
    await asyncio.sleep(0.05)
    assert not stopping.done()  # the stop waits for the send in flight
    gate.set()
    await stopping
    assert sent == [act.UNUSED_NOTICE]
