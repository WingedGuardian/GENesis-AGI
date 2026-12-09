"""Owner approval of one relayed purchase action: one Telegram tap, one action, once.

A relayed session (a peer relaying the owner's request) that reaches a control
reading as a purchase asks the owner instead of being refused (the browser's
relay checks, ``mcp/health/browser.py``). Four socket ops, reachable only by a
peer that ``peer_check`` verified as the genesis-health MCP server
(``vault_service._handle`` runs that check, as for the card release):

- ``action_request {host, page_title, control_label, action, focus?, relay_peer?}``
  -> ``{nonce}`` at once. ``action`` is one of ``ACTIONS``; ``focus`` marks a
  click made only to focus a field for typing. Shows the owner a tap with
  Approve and Deny (``approval.PaymentApprovalRegistry.request``, kind
  ``ACTION``). Needs no vault key and no card. A repeat of the same request
  (same requester, host, action, label and focus) while one is open returns
  its nonce and sends nothing; a different one gets ``approval_pending``,
  naming the open one.
- ``action_status {nonce}`` -> ``{state, expires_in_s}``, the state one of
  ``pending``, ``granted``, ``consumed``, ``denied``, ``cancelled``,
  ``refused``, ``expired``.
- ``action_consume {nonce, host, action, control_label, focus?}`` -> ``{ok}``,
  once: only after a grant, within ``GRANT_USE_S`` of it, from the requesting
  process, and only when host, action, label and focus equal what the tap
  showed. A page that changed spends the grant.
- ``action_cancel {nonce}``, from the requesting process.

A grant is unused after ``GRANT_USE_S``: it then reads ``expired`` and the
owner is told once that nothing was bought. A pending request waits until the
tap, a cancel, the requester exiting (checked every ``_CHECK_EVERY_S``), the
service stopping, or ``BACKSTOP_S``. A dropped key does not touch it.

INVARIANT: the requester (pid and start time) stands for one session only
because ``peer_check`` admits only the per-session stdio health server (its
exact argv). If peer_check is ever widened to a shared health server (the
``mcp_rollout`` shared stages, ``enter_shared_service``), a grant must also
bind the session's own identity first, or one session could consume another's
approval.

Rows: the registry writes ``action_requested``, ``action_granted``,
``action_denied`` and its own refusals and expiry; this manager writes every
ending it causes (``action_cancelled``, ``action_consumed``, and
``action_refused`` / ``action_expired`` with its reason), so each transition
is one row. Free text (the page title, the label) is recorded only as lengths.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import re
import secrets
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from genesis.payments import approval
from genesis.payments.peer_check import LAUNCHED, Peer, start_of
from genesis.payments.release import _TITLE_CHARS, _host, _Refusal, _sanitise_shown
from genesis.peers.registry import identifier

logger = logging.getLogger(__name__)

ACTIONS = ("click", "fill_enter", "key")
_SHOWN_ACTION = {
    "click": "click",
    "fill_enter": "press Enter in a field (submits the form)",
    "key": "key press",
}
# One tap moves one action: a grant not used within this is spent (the card
# claim window's length, release.CLAIM_WINDOW_S).
GRANT_USE_S = 120
# A pending request lasts as long as its session (1 h by default, 2 h at most);
# this is only the ceiling. The manager's own deadline is past the registry's,
# so a hung approval task cannot hold the slot.
BACKSTOP_S = 24 * 60 * 60
_CHECK_EVERY_S = 30.0
_LABEL_CHARS = _TITLE_CHARS
_RECENT = 64
_NONCE = re.compile(r"[A-Za-z0-9_-]{1,64}")
UNUSED_NOTICE = "Approved, but the session did not act; nothing was bought."

PENDING, GRANTED, CONSUMED, DENIED = "pending", "granted", "consumed", "denied"
CANCELLED, REFUSED, EXPIRED = "cancelled", "refused", "expired"
_ENDINGS = {
    approval.DENIED: DENIED,
    approval.EXPIRED: EXPIRED,
    approval.REFUSED: REFUSED,
}


@dataclass(eq=False)
class _Ask:
    nonce: str
    peer: Peer
    binding: tuple[str, str, str, bool]  # host, action, label, focus: what the tap showed
    deadline: float  # on the service clock
    state: str = PENDING
    task: asyncio.Task | None = None
    timer: asyncio.TimerHandle | None = None
    row: dict = field(default_factory=dict)  # value-free facts every row repeats
    unused_grant: bool = False  # ended after the owner approved, with nothing done

    @property
    def requester(self) -> tuple[int, int]:
        return (self.peer.pid, self.peer.start)


def _binding(request: dict) -> tuple[str, str, str, bool]:
    """(host, action, label, focus) as the tap shows them; _Refusal on bad input."""
    host = _host(request.get("host"))
    action, label, focus = (
        request.get("action"),
        request.get("control_label"),
        request.get("focus", False),
    )
    if action not in ACTIONS:
        raise _Refusal("bad action")
    if not isinstance(label, str):
        raise _Refusal("bad control_label")
    if not isinstance(focus, bool):
        raise _Refusal("bad focus")
    return host, action, _sanitise_shown(label, empty="(no label)", cap=_LABEL_CHARS), focus


class ActionManager:
    """Pending relayed-action approvals, one per requesting process; the vault service owns one."""

    def __init__(
        self,
        service,
        approvals=None,
        *,
        alive: Callable[[int, int], bool] | None = None,
        proc_root: Path = Path("/proc"),
    ) -> None:
        self._svc = service
        self._approvals = approvals
        self._alive = alive or (lambda pid, start: start_of(pid, proc_root) == start)
        self._slots: dict[tuple[int, int], _Ask] = {}
        self._recent: OrderedDict[str, str] = OrderedDict()
        # Unused grants whose "nothing was bought" notice is not yet sent: the
        # close that ended one sends it, or a stop that comes first does.
        self._owed: set[str] = set()
        self._notices: set[asyncio.Task] = set()  # notice sends in flight

    # -- rows, tasks, endings ------------------------------------------------

    async def _row(self, event: str, detail: dict, *, stopping: bool = False) -> bool:
        if stopping:
            return await self._svc._audit(event, detail, _stopping=True)
        return await self._svc._audit(event, detail)

    def _spawn(self, coro, name: str) -> asyncio.Task:
        from genesis.util.tasks import tracked_task

        task = tracked_task(coro, name=name)
        self._svc._tasks.add(task)
        task.add_done_callback(self._svc._tasks.discard)
        return task

    def _end(self, ask: _Ask, state: str) -> bool:
        """Settle ``ask`` (synchronously, before any await); False if it was not open."""
        if self._slots.get(ask.requester) is not ask:
            return False
        del self._slots[ask.requester]
        ask.unused_grant = ask.state == GRANTED and state != CONSUMED
        ask.state = state
        if ask.timer is not None:
            ask.timer.cancel()
            ask.timer = None
        if ask.task is not None and ask.task is not asyncio.current_task():
            ask.task.cancel()  # the tap's buttons then answer "Refused"
        self._recent[ask.nonce] = state
        while len(self._recent) > _RECENT:
            self._recent.popitem(last=False)
        return True

    async def _close(
        self, ask: _Ask, state: str, event: str, reason: str | None = None, *, stopping=False
    ) -> None:
        if self._end(ask, state):
            if ask.unused_grant:  # the owner saw "Approved": say nothing was bought
                self._owed.add(ask.nonce)
            detail = ask.row if reason is None else {**ask.row, "reason": reason}
            await self._row(event, detail, stopping=stopping)
            if ask.nonce in self._owed:
                self._owed.discard(ask.nonce)
                # A stop cancels the service's tasks next: send it now, not spawned.
                if stopping or getattr(self._svc, "_stopped", False):
                    await self._notify(UNUSED_NOTICE)
                else:
                    self._notice_later()

    async def abort(self, reason: str, *, stopping: bool = False) -> None:
        """Refuse every open request (the service stopping). A dropped key never calls this.

        Every request ends before any await; then the rows, then the notices
        together, so a slow send costs no other request its row.
        """
        ended = [a for a in list(self._slots.values()) if self._end(a, REFUSED)]
        self._owed.update(a.nonce for a in ended if a.unused_grant)
        for ask in ended:
            await self._row("action_refused", {**ask.row, "reason": reason}, stopping=stopping)
        # Also the notices of closes still waiting on their row: each is sent
        # once, here or by its close (which sends inline once the stop began).
        owed, self._owed = self._owed, set()
        unused = [self._notify(UNUSED_NOTICE) for _ in owed]
        if unused:
            await asyncio.gather(*unused)
        # Notices already on their way: the stop cancels tasks next, so let them land.
        sending = [t for t in self._notices if not t.done()]
        if sending:
            await asyncio.gather(*sending, return_exceptions=True)

    def _notice_later(self) -> None:
        task = self._spawn(self._notify(UNUSED_NOTICE), "payment-action-notice")
        self._notices.add(task)
        task.add_done_callback(self._notices.discard)

    def _arm(self, ask: _Ask) -> None:
        if ask.timer is not None:
            ask.timer.cancel()
        wait = min(max(0.0, ask.deadline - self._svc._clock()), _CHECK_EVERY_S)
        ask.timer = asyncio.get_running_loop().call_later(wait, self._tick, ask)

    def _tick(self, ask: _Ask) -> None:
        ask.timer = None
        if self._slots.get(ask.requester) is ask:
            self._spawn(self._expire_if_due(), "payment-action-expiry")

    async def _expire_if_due(self) -> None:
        """Settle every request past its deadline, or whose requester exited."""
        for ask in list(self._slots.values()):
            if self._svc._clock() > ask.deadline:
                if ask.state == GRANTED:
                    await self._close(ask, EXPIRED, "action_expired", "grant unused")
                else:
                    await self._close(ask, EXPIRED, "action_expired", "approval backstop")
            elif not self._alive(*ask.requester):
                await self._close(ask, REFUSED, "action_refused", "requester gone")
            elif ask.timer is None:
                self._arm(ask)

    async def _notify(self, text: str) -> None:
        if self._approvals is not None:
            try:
                await self._approvals.notify(text)
            except Exception as exc:  # noqa: BLE001 - a lost notice is logged, never raised
                logger.error("payment action notice failed (%s)", type(exc).__name__)

    # -- the ops -------------------------------------------------------------

    async def handle(self, op: str, request: dict, peer: Peer) -> dict:
        await self._expire_if_due()
        if op == "action_request":
            return await self.request(request, peer)
        if op == "action_status":
            return self.status(request)
        if op == "action_consume":
            return await self.consume(request, peer)
        if op == "action_cancel":
            return await self.cancel(request, peer)
        return {"ok": False, "error": "bad request"}

    async def _refuse(self, reason: str, peer: Peer, nonce: str | None = None) -> dict:
        detail = {"reason": reason, "peer": peer.detail()}
        if nonce is not None:
            detail["nonce"] = nonce
        await self._row("action_refused", detail)
        return {"ok": False, "error": reason}

    async def request(self, request: dict, peer: Peer) -> dict:
        svc = self._svc
        try:
            if svc._stopped:
                raise _Refusal("the vault service is stopping")
            if svc._db is None:
                raise _Refusal("the audit log is unavailable")
            if self._approvals is None or not self._approvals.ready():
                raise _Refusal("approval is unavailable")
            binding = _binding(request)
            title = request.get("page_title")
            if not isinstance(title, str):
                raise _Refusal("bad page_title")
            title = _sanitise_shown(title, empty="(no title)", cap=_TITLE_CHARS)
            relay = request.get("relay_peer")
            if relay is not None:
                try:
                    identifier(relay)
                except ValueError:
                    raise _Refusal("bad relay_peer") from None
        except _Refusal as exc:
            return await self._refuse(str(exc), peer)
        open_ask = self._slots.get((peer.pid, peer.start))
        if open_ask is not None:
            if open_ask.binding == binding:  # a repeat re-attaches: no second message
                return {"ok": True, "nonce": open_ask.nonce, "attached": True}
            host, action = open_ask.binding[:2]
            return {"ok": False, "error": "approval_pending", "pending": [action, host]}
        host, action, label, focus = binding
        nonce = secrets.token_urlsafe(16)
        session = "Genesis-launched session" if peer.kind == LAUNCHED else "foreground session"
        fields = {
            "Site": f"{host} (as the page shows it)",
            "Page title": f"{title} (as the page shows it)",
            "Control": f"{label} (as the page shows it)" + (" (focus to type)" if focus else ""),
            "Action": _SHOWN_ACTION[action],
            "Relayed from": f"{relay or '(not stated)'} (as stated by the session)",
            "Requester": f"{peer.comm} pid {peer.pid}, {session} (claude pid {peer.claude_pid})",
        }
        try:
            approval.build_action_text(fields)  # what the registry would refuse, refused here
        except ValueError:
            return await self._refuse("the approval text was refused", peer)
        ask = _Ask(
            nonce=nonce,
            peer=peer,
            binding=binding,
            deadline=svc._clock() + BACKSTOP_S + 120,
            row={
                "nonce": nonce,
                "host": host,
                "action": action,
                "focus": focus,
                "relay_peer": relay,
                "peer": peer.detail(),
                "field_lengths": {"page_title": len(title), "control_label": len(label)},
            },
        )
        self._slots[ask.requester] = ask
        self._arm(ask)
        audit_detail = {"request": nonce, "host": host, "action": action, "relay_peer": relay}
        ask.task = self._spawn(self._await_approval(ask, fields, audit_detail), "payment-action")
        return {"ok": True, "nonce": nonce}

    async def _await_approval(self, ask: _Ask, fields: dict, audit_detail: dict) -> None:
        try:
            outcome = await self._approvals.request(
                fields, audit_detail=audit_detail, timeout_s=BACKSTOP_S, kind=approval.ACTION
            )
        except asyncio.CancelledError:
            raise  # whoever cancelled it ended the request and wrote its row
        except Exception as exc:  # noqa: BLE001 - a failed approval is a refusal
            logger.error("payment action approval failed (%s)", type(exc).__name__)
            await self._close(ask, REFUSED, "action_refused", "the approval failed")
            return
        if self._slots.get(ask.requester) is not ask or ask.state != PENDING:
            return  # ended meanwhile; that ending wrote its row
        if outcome != approval.GRANTED:
            self._end(ask, _ENDINGS.get(outcome, REFUSED))  # the registry wrote the row
            return
        ask.task = None  # this task is ending: nothing to cancel any more
        ask.state = GRANTED
        ask.deadline = self._svc._clock() + GRANT_USE_S
        self._arm(ask)

    def _open(self, nonce) -> _Ask | None:
        # Shape first: compare_digest raises TypeError on a non-ASCII str.
        if not isinstance(nonce, str) or _NONCE.fullmatch(nonce) is None:
            return None
        for ask in self._slots.values():
            if hmac.compare_digest(ask.nonce, nonce):
                return ask
        return None

    def status(self, request: dict) -> dict:
        nonce = request.get("nonce")
        if not isinstance(nonce, str) or not _NONCE.fullmatch(nonce):
            return {"ok": False, "error": "bad request"}
        ask = self._open(nonce)
        if ask is not None:
            left = max(0, round(ask.deadline - self._svc._clock()))
            return {"ok": True, "state": ask.state, "expires_in_s": left}
        return {"ok": True, "state": self._recent.get(nonce, REFUSED), "expires_in_s": 0}

    async def consume(self, request: dict, peer: Peer) -> dict:
        nonce = request.get("nonce")
        ask = self._open(nonce)
        if ask is None:
            state = self._recent.get(nonce, REFUSED) if isinstance(nonce, str) else REFUSED
            return {"ok": False, "error": "not granted", "state": state}
        if (peer.pid, peer.start) != ask.requester:  # never spends another process's grant
            return await self._refuse("not the requesting process", peer, ask.nonce)
        if ask.state != GRANTED:
            return {"ok": False, "error": "not granted", "state": ask.state}
        if self._svc._clock() > ask.deadline:  # never rely on the timer having run
            await self._close(ask, EXPIRED, "action_expired", "grant unused")
            return {"ok": False, "error": "not granted", "state": EXPIRED}
        try:
            now = _binding(request)
        except _Refusal:
            now = None
        # INVARIANT: the requester (pid, start) is one session only because
        # peer_check admits only the per-session stdio health server. Widening
        # peer_check to a shared health server needs the session's own identity
        # in this binding first (module docstring).
        if now != ask.binding:  # the page changed after the tap: the grant is spent
            await self._close(ask, REFUSED, "action_refused", "changed after approval")
            return {"ok": False, "error": "changed", "state": REFUSED}
        self._end(ask, CONSUMED)  # before the row's await: a second consume finds nothing
        if not await self._row("action_consumed", ask.row):
            # Nothing is done without its row: the grant ended unused.
            self._recent[ask.nonce] = REFUSED
            await self._row("action_refused", {**ask.row, "reason": "the audit write failed"})
            self._notice_later()
            return {"ok": False, "error": "the audit write failed", "state": REFUSED}
        return {"ok": True, "state": CONSUMED}

    async def cancel(self, request: dict, peer: Peer) -> dict:
        ask = self._open(request.get("nonce"))
        if ask is None:
            return {"ok": False, "error": "no such approval"}
        if (peer.pid, peer.start) != ask.requester:
            return await self._refuse("not the requesting process", peer, ask.nonce)
        await self._close(ask, CANCELLED, "action_cancelled")
        return {"ok": True}
