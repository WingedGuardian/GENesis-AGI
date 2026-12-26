"""A fake Telegram channel for the Guardian's approval gates, and a driver that
answers them across ticks.

Gates 1 and 2 no longer wait inside one tick: a gate is a saved record, and
each later tick reads Telegram once (and the relay file) for a tap on it. The
fake keeps every tap it was given, the way getUpdates without an offset keeps
returning an update, and its ``poll_for_keyword`` (the old in-tick wait) fails
the test, so a gate that waits inside the tick is caught.
"""

from __future__ import annotations

import itertools
from types import SimpleNamespace

from genesis.guardian import check

CHAT = -1001234567890


class FakeGateChannel:
    """What the gate code calls on a TelegramAlertChannel, recorded in order."""

    dest_fingerprint = "fake-dest"

    def __init__(
        self, sm=None, *, send_fails: int = 0, fail_sends_at=(), lost_ids_at=(),
        first_id: int = 100,
    ) -> None:
        self.sm = sm
        self.sends: list[tuple[str, str | None, int | None]] = []  # (text, nonce, message id)
        self.texts: list[str] = []  # send_text, and every send_gate text, in order
        self.edits: list[tuple[int, str]] = []
        self.closed: list[int] = []
        self.answers: list[tuple[str, str]] = []
        self.updates: list[dict] = []
        self.reads = 0
        self.read_timeouts: list[int] = []
        self.conflict = False
        self.edit_ok = True
        self._send_fails = send_fails
        self._fail_at = set(fail_sends_at)  # 0-based indexes of send_gate calls that fail
        # Delivered, but the answer never came back (a timeout after delivery).
        self._lost_at = set(lost_ids_at)
        self._gate_sends = 0
        self._ids = itertools.count(first_id)
        self._update_ids = itertools.count(5000)

    # ── sends ────────────────────────────────────────────────────────────
    async def send_gate(self, text: str, nonce: str | None = None) -> int | None:
        self.texts.append(text)
        index, self._gate_sends = self._gate_sends, self._gate_sends + 1
        if self._send_fails > 0 or index in self._fail_at:
            self._send_fails = max(0, self._send_fails - 1)
            self.sends.append((text, nonce, None))
            return None
        mid = next(self._ids)
        self.sends.append((text, nonce, mid))
        return None if index in self._lost_at else mid

    async def send_text(self, text: str) -> int | None:
        self.texts.append(text)
        return next(self._ids)

    async def edit_gate(self, message_id: int, text: str) -> bool:
        self.edits.append((message_id, text))
        return self.edit_ok

    async def close_gate(self, message_id: int) -> None:
        self.closed.append(message_id)

    async def answer_tap(self, query_id: str, text: str) -> None:
        self.answers.append((query_id, text))

    def chat_matches_id(self, chat_id: object) -> bool:
        return chat_id == CHAT

    # ── reads ────────────────────────────────────────────────────────────
    async def read_gate_updates(self, timeout_s: int = 2):
        self.reads += 1
        self.read_timeouts.append(timeout_s)
        return self.conflict, [dict(u) for u in self.updates]

    async def poll_for_keyword(self, *_a, **_kw):
        raise AssertionError("gates 1/2 must not wait inside the tick")

    # ── helpers for tests ────────────────────────────────────────────────
    def gate(self) -> dict:
        return self.sm.state.open_gate

    def tap(
        self,
        keyword: str,
        *,
        nonce: str | None = None,
        message_id: int | None = None,
        update_id: int | None = None,
        query_id: str | None = None,
    ) -> dict:
        """A button tap on the CURRENT gate (or the nonce/message given)."""
        gate = self.gate() or {}
        uid = update_id if update_id is not None else next(self._update_ids)
        upd = {
            "update_id": uid,
            "kind": "callback",
            "data": f"guardian:{keyword}:{nonce or gate.get('nonce')}",
            "message_id": message_id if message_id is not None else gate.get("message_id"),
            "query_id": query_id or f"q{uid}",
            "from_id": 42,
        }
        self.updates.append(upd)
        return upd

    def reply(self, keyword: str, *, message_id: int | None = None) -> dict:
        gate = self.gate() or {}
        uid = next(self._update_ids)
        upd = {
            "update_id": uid,
            "kind": "reply",
            "data": keyword,
            "message_id": message_id if message_id is not None else gate.get("message_id"),
            "query_id": None,
            "from_id": 42,
        }
        self.updates.append(upd)
        return upd

    def gate_texts(self) -> list[str]:
        return [s[0] for s in self.sends]


def ran_ok() -> SimpleNamespace:
    """What a mocked RecoveryEngine.execute returns: ran, not held."""
    return SimpleNamespace(stood_down=False, deferred=False, success=True, detail="ran")


async def drive_gates(config, sm, dispatcher, engine, diagnosis, channel, replies):
    """Gate 1 opened by ``_execute_recovery_with_approval``, then one service
    per later tick (its snapshot from ``check.collect_all_signals``, patched by
    the caller), each answering with the next of ``replies`` (APPROVE, DENY, or
    None for no tap), until no gate is open or no reply is left. Returns the
    number of ticks serviced."""
    channel.sm = sm
    await check._execute_recovery_with_approval(config, sm, dispatcher, engine, diagnosis)
    ticks = 0
    replies = list(replies)
    while sm.state.open_gate is not None and ticks < 12:
        if sm.state.open_gate.get("stage") in ("gate1", "gate2"):
            if not replies:
                break
            reply = replies.pop(0)
            if reply is not None:
                channel.tap(reply)
        snapshot = await check.collect_all_signals(config)
        await check._service_gate(config, sm, dispatcher, engine, snapshot)
        ticks += 1
    return ticks
