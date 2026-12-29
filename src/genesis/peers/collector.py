"""Collect what another Genesis queued for this install, answer it, post the answer back.

The client half of the A2A outbox contract (``docs/reference/agent-outbox.md``)
for a remote Genesis owned by the same person. Every two minutes, for each
enabled remote (``peer_remotes``):

1. poll ``GET <remote>/outbox`` as this install;
2. admit a local turn for each message through ``ConversationService.send``, as
   the enrolled peer, exactly as an HTTP ``message:send`` would;
3. ACK it on the remote only once the turn is admitted, or the message is kept
   as ``limited`` (admit before ACK: nothing is lost on a crash or a refusal);
4. when the turn ends, post its disclosed result back as the reply
   (``message:send`` with ``inReplyTo``).

``peer_collected`` holds one row per remote message this install took
responsibility for; its states and every crash point follow the spec's
writer-state table. The loop brakes (``peer_collect`` in outreach.yaml) keep,
ACK and announce a message instead of running it. Bearer values are read from
the environment per request and never stored, logged or put in an alert.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5

import httpx

from genesis.peers.registry import PeerRegistry

logger = logging.getLogger(__name__)

JOB_ID = "peer_collect"
TERMINAL = ("replied", "no_reply", "failed")
# Owner ruling 8ad1c001: a remote that accepts the connection and never answers
# would hold the tick, and with max_instances=1 stop collection from every
# remote. 30 s matches the generic client; a hung remote costs one tick.
TIMEOUT_S = 30.0
PAGE_SIZE = 20
MAX_PAGES = 5
# A remote's response body is read up to this many bytes, never more: a page of
# 20 messages of at most 256 KiB each fits well inside it.
MAX_RESPONSE = 8 * 1024 * 1024
# Unfinished rows one remote may hold here; past it, collection from that remote
# pauses (its messages wait there) until the owner or the collector clears some.
MAX_OPEN_ROWS = 200
MAX_BODY = 256 * 1024  # the remote refuses a larger request (protocol.py)
RETENTION = timedelta(days=30)
# A conversation's context mapping outlives its other rows until the conversation
# has been idle this long (owner ruling 2026-12-20); the local history it points
# at is never deleted, so this only bounds the mapping rows themselves.
MAPPING_IDLE = timedelta(days=365)
REPLY_ALERT_AFTER = timedelta(hours=24)
COULD_NOT = "I could not process your message {mid}; it failed twice on my side."
CUT_OFF = (
    "I could not process your message {mid}; it was cut off at its deadline and nothing "
    "could be returned."
)
TOO_LARGE = "My reply to {mid} is {kib} KiB, over your 256 KiB limit; it is held on my side."
FRESH = "Reply to your message {mid}:\n\n{text}"

# Once-per-UTC-day log lines, the day retention last ran, and consecutive poll
# failures per remote, per process (a restart resetting them is harmless).
_logged: set[tuple] = set()
_retention_day: list[str] = [""]
_poll_failures: dict[str, int] = {}
POLL_FAILURES = 3
# Problems a re-run cannot fix: they need the owner, not the job's retry streak.
CONFIG_PROBLEMS = ("no_token", "bad_remote_row", "token_not_distinct", "open_rows")


def _now() -> datetime:
    return datetime.now(UTC)


def _day(now: datetime) -> str:
    return now.strftime("%Y-%m-%d")


def _id(kind: str, peer_id: str, key: str) -> str:
    """Deterministic message ids, so a crash re-sends idempotently."""
    return str(uuid5(NAMESPACE_URL, f"genesis-peer-{kind}:{peer_id}:{key}"))


def _once(*key) -> bool:
    if key in _logged:
        return False
    _logged.add(key)
    return True


def _wire(body) -> bytes:
    """The request body as sent: one serialization, measured and posted (httpx's own settings)."""
    return json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def _utf8_size(text: str) -> int:
    """Encoded size; a lone surrogate (unstorable, unparseable) counts as too large."""
    try:
        return len(text.encode("utf-8"))
    except UnicodeEncodeError:
        return MAX_BODY + 1


def _page(data) -> bool:
    return isinstance(data, dict) and isinstance(data.get("messages"), list)


def _acked(data) -> bool:
    return isinstance(data, dict) and data.get("acknowledged") is True


def _task(data) -> bool:
    task = data.get("task") if isinstance(data, dict) else None
    return isinstance(task, dict) and bool(task.get("id"))


def _not_found(data) -> bool:
    """The peer API's own not-found answer: its handled refusal names TASK_NOT_FOUND.

    A bare 404, or the API's unrouted-path 404 (which also says NOT_FOUND but
    carries no such reason), may come from a proxy or a path the remote does not
    serve, so it proves nothing about the message.
    """
    error = data.get("error") if isinstance(data, dict) else None
    details = error.get("details") if isinstance(error, dict) else None
    return isinstance(details, list) and any(
        isinstance(item, dict) and item.get("reason") == "TASK_NOT_FOUND" for item in details
    )


def _outcome(status: int | None, data, expected) -> str:
    """One reading of a remote's answer, for the poll, the ACK and the reply alike.

    A 2xx counts only with the body the peer API returns for that call
    (``expected``), and a 404 only with its not-found body (``_not_found``): a
    proxy's page or an empty body may come from something that never reached
    the API, so it is retried like a 5xx, never taken as done.
    """
    if status is None:
        return "silent"
    if 200 <= status < 300:
        return "ok" if expected(data) else "retry"
    if status in (401, 403):
        return "denied"
    if status == 429:
        return "pause"
    if status == 404:
        return "gone" if _not_found(data) else "retry"
    return "retry" if status >= 500 else "refused"


def _send_body(message_id: str, text: str, context: str | None) -> dict:
    """The one request body a collected message is admitted with, on every path."""
    message = {"messageId": message_id, "role": "ROLE_USER", "parts": [{"text": text}]}
    if context:
        message["contextId"] = context
    return {"message": message, "configuration": {"returnImmediately": True}}


def _digest(message_id: str, text: str, context: str | None) -> str | None:
    """The digest the conversation service stores for that body (conversation.py)."""
    from a2a.utils.errors import A2AError

    from genesis.peers.conversation import message_digest
    from genesis.peers.protocol import parse_send

    try:
        incoming = parse_send(json.dumps(_send_body(message_id, text, context)).encode())
    except A2AError:
        return None  # a body admission would refuse: no receipt can hold it
    return message_digest(incoming)


def _uuid(value) -> str | None:
    from genesis.peers.conversation import ConversationRefusal, uuid_id

    try:
        return uuid_id(value)
    except ConversationRefusal:
        return None


class _Refused(Exception):
    """An admission refusal, as status, code and reason."""

    def __init__(self, status: int, code: str, reason: str | None = None):
        super().__init__(code)
        self.status, self.code, self.reason = status, code, reason


class _ReceiptConflict(Exception):
    """A session under this message's receipt id holds a different message."""


class Collector:
    def __init__(self, rt, registry: PeerRegistry | None = None, *, transport=None):
        from genesis.outreach.config import load_outreach_config
        from genesis.peers.conversation import ConversationService

        self.rt = rt
        self.registry = registry or PeerRegistry()
        self.service = ConversationService(self.registry, rt)
        self.transport = transport  # tests pass an httpx transport
        config = load_outreach_config()
        self.max_context = config.peer_collect_max_per_context
        self.max_daily = config.peer_collect_max_per_remote_daily
        self.now = _now()
        self.problems: list[str] = []
        self._channel: str | None = None
        self._failed_peers: set[str] = set()

    # ── database ─────────────────────────────────────────────────────────

    async def _all(self, sql: str, values: tuple = ()) -> list[dict]:
        async with self.registry.connection() as db:
            return [dict(r) for r in await (await db.execute(sql, values)).fetchall()]

    async def _one(self, sql: str, values: tuple = ()) -> dict | None:
        rows = await self._all(sql, values)
        return rows[0] if rows else None

    async def _write(self, sql: str, values: tuple = (), alert=None) -> None:
        """One transaction; with ``alert`` (key, text), the owner's alert commits with it."""
        if alert is not None:
            await self._resolve_channel()
        async with self.registry.transaction() as db:
            await db.execute(sql, values)
            if alert is not None:
                await self._queue_alert(db, *alert)

    async def _update(self, row: dict, *, terminal: bool = False, alert=None, **fields) -> None:
        """One committing write per state change, keyed by the row's identity.

        The owner's CLI writes ``owner_action`` while no transaction spans a
        tick, so a non-terminal write changes it only if it still holds the value
        this tick read: a ``drop`` written meanwhile survives to the next tick.
        """
        names = [name for name in fields if terminal or name != "owner_action"]
        assignments = [f"{name}=?" for name in names]
        values = [fields[name] for name in names]
        if "owner_action" in fields and not terminal:
            assignments.append(
                "owner_action=CASE WHEN owner_action IS ? THEN ? ELSE owner_action END"
            )
            values += [row.get("owner_action"), fields["owner_action"]]
        await self._write(
            f"UPDATE peer_collected SET {','.join(assignments)} "  # noqa: S608 — fixed column names only
            "WHERE peer_id=? AND epoch=? AND remote_message_id=?",
            (*values, row["peer_id"], row["epoch"], row["remote_message_id"]),
            alert,
        )
        row.update(fields)

    async def _finish(
        self, row: dict, state: str, detail: str | None, *, alert=None, **fields
    ) -> None:
        """A terminal state clears both texts in the same write (spec D2)."""
        await self._update(
            row,
            terminal=True,
            alert=alert,
            state=state,
            detail=detail,
            in_text=fields.pop("in_text", None),
            out_text=None,
            owner_action=None,
            finished_at=self.now.isoformat(),
            **fields,
        )

    async def _changed(self, row: dict) -> bool:
        """Whether the row's state or owner action moved since this tick read it.

        Local work and the reply loop read their rows once, and the owner's CLI
        writes owner_action at any time; so right before an action that cannot be
        taken back (a new turn, a reply post) the row is read again, and a drop,
        release or state change written meanwhile wins: the action is skipped and
        the next tick acts on the new state. A drop that lands after a turn's
        admission has begun (a few seconds) no longer stops that turn; it stops
        the turn's reply (``_settle`` finishes the row as dropped).
        """
        current = await self._one(
            "SELECT state, owner_action FROM peer_collected WHERE peer_id=? AND epoch=? "
            "AND remote_message_id=?",
            (row["peer_id"], row["epoch"], row["remote_message_id"]),
        )
        return current is None or (current["state"], current["owner_action"]) != (
            row["state"],
            row["owner_action"],
        )

    async def _session(self, sid: str | None) -> dict | None:
        if not sid:
            return None
        return await self._one("SELECT * FROM cc_sessions WHERE id=?", (sid,))

    async def _peer(self, peer_id: str) -> dict | None:
        """The peer when it may be collected from now: active, same-owner, conversation allow."""
        return await self._one(
            "SELECT peers.* FROM peers JOIN peer_grants USING(peer_id) WHERE peers.peer_id=? "
            "AND peers.active=1 AND peers.same_owner=1 AND peer_grants.capability='conversation' "
            "AND peer_grants.decision='allow'",
            (peer_id,),
        )

    async def _mapping(self, peer: dict, remote_context: str) -> str | None:
        """The local context a remote context maps to: the oldest row that has one.

        Oldest by rowid, the same row retention keeps for it while the
        conversation is active (``_retention``).
        """
        row = await self._one(
            "SELECT local_context_id FROM peer_collected WHERE peer_id=? AND epoch=? "
            "AND remote_context_id=? AND local_context_id IS NOT NULL ORDER BY rowid LIMIT 1",
            (peer["peer_id"], peer["epoch"], remote_context),
        )
        return row["local_context_id"] if row else None

    async def _forget_mapping(self, peer: dict, remote_context: str) -> None:
        await self._write(
            "UPDATE peer_collected SET local_context_id=NULL WHERE peer_id=? AND epoch=? "
            "AND remote_context_id=?",
            (peer["peer_id"], peer["epoch"], remote_context),
        )

    async def _daily_count(self, peer: dict) -> int:
        """Every turn run for this peer since UTC midnight, collected or not (spec D5)."""
        midnight = self.now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        row = await self._one(
            "SELECT count(*) AS n FROM cc_sessions WHERE source_tag='agent_api' "
            "AND json_extract(metadata,'$.peer_id')=? AND json_extract(metadata,'$.peer_epoch')=? "
            "AND started_at>=?",
            (peer["peer_id"], peer["epoch"], midnight),
        )
        return row["n"]

    async def _context_count(self, peer: dict, remote_context: str, own: str) -> int:
        row = await self._one(
            "SELECT count(*) AS n FROM peer_collected WHERE peer_id=? AND epoch=? "
            "AND remote_context_id=? AND remote_message_id!=?",
            (peer["peer_id"], peer["epoch"], remote_context, own),
        )
        return row["n"]

    # ── alerts ───────────────────────────────────────────────────────────

    async def _alert(self, key: str, text: str) -> None:
        """An alert with no state change of its own."""
        async with self.registry.transaction(before_begin=self._resolve_channel) as db:
            await self._queue_alert(db, key, text)

    async def _resolve_channel(self, _db=None) -> None:
        """Read the owner's alert channel (a config file) outside the write lock."""
        if self._channel is None:
            from genesis.cc.managed_session import _owner_alert_channel

            self._channel = _owner_alert_channel()

    async def _queue_alert(self, db, key: str, text: str) -> None:
        """One owner alert per key; ids, codes and sizes only, never message text."""
        from genesis.db.crud import pending_outreach

        pending_id = str(uuid5(NAMESPACE_URL, "genesis-peer-alert:" + key))
        if await pending_outreach.exists(db, pending_id):
            return
        channel = self._channel  # resolved before the transaction began
        await pending_outreach.enqueue(
            db,
            message=text if channel == "email" else html.escape(text, quote=False),
            category="alert",
            channel=channel,
            email_subject="Genesis peer collection",
            pending_id=pending_id,
            commit=False,
        )

    # ── admission ────────────────────────────────────────────────────────

    async def _admit(self, peer: dict, message_id: str, text: str, context: str | None) -> dict:
        """Admit one local turn in-process, through the same parser and service as HTTP.

        The single admission point for every path (new, kept, retried, owner
        release), so the gate below sits here (AM-11): with peer mode off or this
        peer's remote disabled or removed, no new turn starts. The refusal is a
        503, which every caller already reads as "wait, keep the text"; an owner
        release stays marked and runs once both are on again.
        """
        from a2a.utils.errors import A2AError

        from genesis.peers.auth import PeerIdentity
        from genesis.peers.conversation import ConversationRefusal
        from genesis.peers.protocol import parse_send

        mode = await self._one("SELECT mode FROM peer_settings WHERE id=1")
        remote = await self._one(
            "SELECT 1 FROM peer_remotes WHERE peer_id=? AND enabled=1", (peer["peer_id"],)
        )
        if not mode or mode["mode"] == "disabled" or remote is None:
            raise _Refused(503, "not_ready")

        try:
            incoming = parse_send(json.dumps(_send_body(message_id, text, context)).encode())
            return await self.service.send(PeerIdentity(peer["token_name"] or "", peer), incoming)
        except ConversationRefusal as exc:
            raise _Refused(exc.status, exc.code, exc.reason) from None
        except A2AError:
            raise _Refused(400, "invalid_message") from None

    async def _receipt_session(self, peer: dict, message_id: str, text: str) -> dict | None:
        """The session an earlier admission of this message id created, if any.

        One exists after a crash between admission and the row's write. It is
        adopted as it stands and never re-sent: the receipt's digest covers the
        context chosen then, which the current mapping may no longer give.
        The receipt id depends only on peer, epoch and message id, so a session
        under it may be another message's (the remote reused an id between a
        direct send and its outbox): it is adopted only when it is this peer's,
        under the same trust mode the service checks, and its stored digest is
        this text's sent with no context or with the context the session ran in.
        The collector sends one of those two; a direct send with an identical
        body (the digest covers the whole request) into the same peer's own
        context matches too, and is adopted as the same message (the mapping may
        have changed since the crash, so it is not compared). Otherwise
        ``_ReceiptConflict``.
        """
        from genesis.cc.managed_session import metadata
        from genesis.peers.auth import PeerIdentity
        from genesis.peers.conversation import conversation_trust, receipt_id

        receipt = receipt_id(
            PeerIdentity("", peer), SimpleNamespace(message={"messageId": message_id})
        )
        session = await self._session(receipt)
        if session is None:
            return None
        meta = metadata(session)
        stored = meta.get("message_digest")
        if (
            session.get("source_tag") == "agent_api"
            and meta.get("peer_id") == peer["peer_id"]
            and meta.get("peer_epoch") == peer["epoch"]
            and meta.get("conversation_trust", "same_owner") == conversation_trust(peer)
            and stored
            and stored
            in (_digest(message_id, text, None), _digest(message_id, text, meta.get("context_id")))
        ):
            return session
        raise _ReceiptConflict

    async def _receipt_conflict(self, peer: dict, row: dict, *, insert: bool) -> None:
        """A receipt that is another message's: this one ends here, its text kept."""
        alert = (
            f"receipt_conflict:{peer['peer_id']}:{row['remote_message_id']}",
            f"Peer {peer['peer_id']}: message {row['remote_message_id']} was not run: this "
            "install already holds a receipt under the same id that this message does not "
            "match. Read it with "
            f"`python -m genesis peers collected show {peer['peer_id']} --message "
            f"{row['remote_message_id']}`.",
        )
        if insert:
            await self._insert(row, "failed", "receipt_conflict", finished=True, alert=alert)
        else:
            await self._finish(
                row, "failed", "receipt_conflict", in_text=row["in_text"], alert=alert
            )

    async def _over_limit(self, peer: dict, row_context: str, message_id: str) -> str | None:
        if await self._context_count(peer, row_context, message_id) >= self.max_context:
            return "context"
        if await self._daily_full(peer):
            return "daily"
        return None

    async def _daily_full(self, peer: dict, kept_at: str | None = None) -> bool:
        """The daily brake, the same on every automatic path.

        A message kept by it (``kept_at``) runs only on a later UTC day than the
        one it was kept on, even if the cap is raised meanwhile (AM-10); the
        owner's release runs it at once.
        """
        if kept_at is not None and kept_at[:10] >= _day(self.now):
            return True
        return await self._daily_count(peer) >= self.max_daily

    async def _current_peer(self, row: dict) -> dict | None:
        """The peer a kept or retried row may be admitted for now; None: not now.

        Revoked or ungranted: the row waits, as the remote's would. Re-registered
        since: the row belongs to the old relationship and is closed.
        """
        peer = await self._peer(row["peer_id"])
        if peer is not None and peer["epoch"] != row["epoch"]:
            await self._epoch_closed(row)
            return None
        return peer

    def _limit_alert(self, peer: dict, detail: str, remote_context: str) -> tuple[str, str]:
        if detail == "context":
            return (
                f"context:{peer['peer_id']}:{remote_context}",
                f"Peer {peer['peer_id']}: conversation {remote_context} reached "
                f"{self.max_context} automatic turns; later messages in it are kept, not run. "
                f"Run `python -m genesis peers collected release {peer['peer_id']} --all` to run them.",
            )
        return (
            f"daily:{peer['peer_id']}:{_day(self.now)}",
            f"Peer {peer['peer_id']}: {self.max_daily} automatic turns today; later messages "
            "are kept and run automatically on a later UTC day.",
        )

    # ── local work (spec D3 step 6, owner actions, retention) ────────────

    async def local_work(self) -> None:
        rows = await self._all(
            "SELECT * FROM peer_collected WHERE state NOT IN ('replied','no_reply','failed') "
            "ORDER BY collected_at, rowid"
        )
        for row in rows:
            try:
                await self._local(row)
            except Exception:
                logger.warning(
                    "Collected message step failed (peer=%s message=%s state=%s)",
                    row["peer_id"],
                    row["remote_message_id"],
                    row["state"],
                    exc_info=True,
                )
                self.problems.append("local_step")
        await self._retention()

    async def _local(self, row: dict) -> None:
        state, action = row["state"], row["owner_action"]
        if action == "drop" and state in ("limited", "reply_pending", "reply_held"):
            await self._finish(row, "failed", "dropped")
        elif state == "reply_pending" and await self._old_epoch(row):
            # AM-9: a reply from before a restore or re-registration is not sent by
            # itself; the owner reads it and releases (sends) or drops it.
            await self._update(
                row,
                state="reply_held",
                detail="epoch_rotated",
                alert=(
                    f"epoch_reply:{row['peer_id']}:{row['remote_message_id']}",
                    f"Peer {row['peer_id']}: a reply to {row['remote_message_id']} dates from before "
                    "the peer was re-registered and is held, not sent. Read it with `python -m "
                    f"genesis peers collected show {row['peer_id']} --message "
                    f"{row['remote_message_id']}`, then `release` to send it or `drop` it.",
                ),
            )
        elif state == "admitted":
            await self._settle(row)
        elif state == "limited" and action is None and await self._old_epoch(row):
            # A hold from before a re-registration would otherwise wait for an owner
            # action forever (a context or interrupted hold has no automatic path).
            await self._epoch_closed(row)
        elif state == "limited" and (action == "release" or row["detail"] == "daily"):
            await self._readmit(row, released=action == "release")
        elif state not in ("limited", "reply_pending", "reply_held") and _once(
            "unknown_state", row["peer_id"], row["remote_message_id"], _day(self.now)
        ):
            logger.warning(
                "Collected message in an unknown state skipped (peer=%s)", row["peer_id"]
            )

    async def _old_epoch(self, row: dict) -> bool:
        peer = await self._one("SELECT epoch FROM peers WHERE peer_id=?", (row["peer_id"],))
        return peer is not None and peer["epoch"] != row["epoch"]

    async def _settle(self, row: dict) -> None:
        """A local turn that ended becomes a reply, a retry, or a hold."""
        from genesis.cc.managed_session import metadata

        session = await self._session(row["local_session_id"])
        if session is None and row["owner_action"] == "drop":
            await self._finish(row, "failed", "dropped")  # nothing is running to wait for
            return
        if session is None or session["status"] == "active":
            if row["detail"] == "retry_waiting":
                await self._retry(row)
            return
        if row["owner_action"] == "drop":
            await self._finish(row, "failed", "dropped")
            return
        state = session.get("a2a_state")
        if state == "completed":
            await self._reply(row, session, unavailable=self._failed)
        elif state == "canceled":
            await self._finish(row, "failed", "canceled")
        elif state == "failed" and metadata(session).get("deadline_partial"):
            # D9: a turn cut off at its deadline replies with its partial answer and
            # is never retried; a partial that cannot be served gets could-not-process.
            too_large = bool(metadata(session).get("partial_too_large"))
            await self._reply(
                row,
                session,
                unavailable=lambda row: self._partial_unavailable(row, too_large=too_large),
            )
        elif (
            session.get("outcome_reason") == "outcome_unknown"
            or metadata(session).get("error") == "outcome_unknown"
        ) and metadata(session).get("execution_started"):
            # AM-6: cut off by a restart after it started, it may already have
            # acted. Hold it. One that never started (AM-8) takes the retry below.
            await self._update(
                row,
                state="limited",
                detail="interrupted",
                owner_action=None,
                alert=(
                    f"interrupted:{row['peer_id']}:{row['remote_message_id']}:"
                    f"{row['local_session_id']}",
                    f"Peer {row['peer_id']}: the turn for message {row['remote_message_id']} was "
                    "cut off by a restart and may have acted; it is held, and newer messages in "
                    "its conversation wait behind it. Run `python -m genesis peers collected "
                    f"release {row['peer_id']} --message {row['remote_message_id']}` to run it "
                    "again, or `drop` instead of `release` to discard it.",
                ),
            )
        else:
            await self._failed(row)

    async def _reply(self, row: dict, session: dict, *, unavailable) -> None:
        """Post a finished turn's served result as the reply."""
        from genesis.peers.conversation import ConversationRefusal
        from genesis.peers.results import full_result

        try:
            text = full_result(session)
        except ConversationRefusal as exc:
            if exc.code == "disclosure_refused":
                await self._finish(
                    row,
                    "failed",
                    "disclosure_refused",
                    alert=(
                        f"disclosure:{row['peer_id']}:{row['remote_message_id']}",
                        f"Peer {row['peer_id']}: the answer to message "
                        f"{row['remote_message_id']} was withheld by the disclosure check "
                        "and not sent.",
                    ),
                )
                return
            await unavailable(row)
            return
        if not text.strip():
            await self._finish(row, "no_reply", None)
        else:
            await self._update(row, state="reply_pending", detail=None, out_text=text)

    async def _failed(self, row: dict) -> None:
        if row["attempt"] == 1:
            await self._retry(row)
            return
        await self._could_not(row, "failed_twice", "failed twice here")

    async def _partial_unavailable(self, row: dict, *, too_large: bool) -> None:
        how = "was too large to send" if too_large else "could not be served"
        await self._could_not(
            row,
            "partial_unavailable",
            f"was cut off at its deadline and its partial answer {how}",
            text=CUT_OFF,
        )

    async def _could_not(self, row: dict, key: str, why: str, text: str = COULD_NOT) -> None:
        await self._update(
            row,
            state="reply_pending",
            detail=None,
            out_text=text.format(mid=row["remote_message_id"]),
            alert=(
                f"{key}:{row['peer_id']}:{row['remote_message_id']}",
                f"Peer {row['peer_id']}: message {row['remote_message_id']} {why}; "
                "the peer is told it could not be processed.",
            ),
        )

    async def _retry(self, row: dict) -> None:
        """The one automatic retry, from in_text, with a fresh deterministic id."""
        peer = await self._peer(row["peer_id"])
        if peer is None:
            return  # revoked or ungranted for now: the retry waits, as a kept message does
        if peer["epoch"] != row["epoch"]:
            # An old-epoch admitted turn settles locally (AM-9): the could-not-process
            # reply is then held for the owner, not sent by itself.
            await self._update(row, attempt=2)
            await self._failed(row)
            return
        message_id = _id("retry", row["peer_id"], row["remote_message_id"])
        try:
            session = await self._receipt_session(peer, message_id, row["in_text"])
        except _ReceiptConflict:
            await self._receipt_conflict(peer, row, insert=False)
            return
        if session is None:
            if await self._daily_full(peer):
                if row["detail"] != "retry_waiting":
                    await self._update(
                        row,
                        detail="retry_waiting",
                        alert=(
                            f"retry_waiting:{row['peer_id']}:{row['remote_message_id']}",
                            f"Peer {row['peer_id']}: the retry of message "
                            f"{row['remote_message_id']} waits for the daily limit to allow it.",
                        ),
                    )
                return
            # No owner command targets an admitted row today (drop applies to held
            # rows); this guards any writer that changes the row mid-tick.
            if await self._changed(row):
                return  # changed since this tick read it
            try:
                session = await self._admit(
                    peer, message_id, row["in_text"], row["local_context_id"]
                )
            except _Refused as exc:
                if exc.status in (429, 503) or exc.reason == "context_busy":
                    if row["detail"] != "retry_waiting":
                        await self._update(row, detail="retry_waiting")
                elif exc.status == 404 and row["local_context_id"]:
                    await self._forget_mapping(peer, row["remote_context_id"])
                    row["local_context_id"] = None
                    await self._update(row, detail="retry_waiting")
                elif exc.status not in (401, 403):
                    await self._update(row, attempt=2)
                    await self._failed(row)
                return
        await self._admitted(row, session, 2)

    async def _older_held(self, row: dict) -> bool:
        """An older kept message in the same remote context (an owner release overrides)."""
        return bool(
            await self._one(
                "SELECT 1 FROM peer_collected WHERE peer_id=? AND epoch=? AND remote_context_id=? "
                "AND state='limited' AND rowid<(SELECT rowid FROM peer_collected WHERE peer_id=? "
                "AND epoch=? AND remote_message_id=?)",
                (
                    row["peer_id"],
                    row["epoch"],
                    row["remote_context_id"],
                    row["peer_id"],
                    row["epoch"],
                    row["remote_message_id"],
                ),
            )
        )

    async def _readmit(self, row: dict, *, released: bool) -> None:
        """Run a kept (`limited`) message: an owner release, or a daily-limited one on a later day."""
        peer = await self._current_peer(row)
        if peer is None:
            return
        attempt, message_id = row["attempt"], row["remote_message_id"]
        if row["detail"] == "interrupted":
            # The original receipt names the cut-off session; a re-run needs a fresh id.
            message_id = _id("release", row["peer_id"], f"{message_id}:{row['local_session_id']}")
            attempt = 2
        try:
            session = await self._receipt_session(peer, message_id, row["in_text"])
        except _ReceiptConflict:
            await self._receipt_conflict(peer, row, insert=False)
            return
        if session is None:
            if not released and await self._older_held(row):
                return  # an older message in this conversation is still held: it runs first
            if not released and await self._daily_full(peer, row["collected_at"]):
                return
            if await self._changed(row):
                return  # dropped (or moved on) since this tick read it
            context = await self._mapping(peer, row["remote_context_id"])
            try:
                session = await self._admit(peer, message_id, row["in_text"], context)
            except _Refused as exc:
                if exc.status == 404 and context:
                    await self._forget_mapping(peer, row["remote_context_id"])
                elif exc.status not in (401, 403, 429, 503) and exc.reason != "context_busy":
                    await self._admission_failed(peer, row, exc)
                return
        await self._admitted(row, session, attempt)

    async def _epoch_closed(self, row: dict) -> None:
        """Re-registered since: this message belongs to the old relationship."""
        await self._finish(
            row,
            "failed",
            "epoch_rotated",
            in_text=row["in_text"],
            alert=(
                f"epoch:{row['peer_id']}:{row['remote_message_id']}",
                f"Peer {row['peer_id']}: message {row['remote_message_id']} was from "
                "before the peer was re-registered and is closed, not run again; its text stays "
                f"readable with `python -m genesis peers collected show {row['peer_id']} "
                f"--message {row['remote_message_id']}`.",
            ),
        )

    async def _admitted(self, row: dict, session: dict, attempt: int) -> None:
        from genesis.cc.managed_session import metadata

        await self._update(
            row,
            state="admitted",
            detail=None,
            owner_action=None,
            attempt=attempt,
            local_session_id=session["id"],
            local_context_id=metadata(session).get("context_id"),
            admitted_at=self.now.isoformat(),
        )

    async def _admission_failed(self, peer: dict, row: dict, exc: _Refused) -> None:
        # An unlisted refusal would repeat on every tick; record it once and alert.
        # The text is kept so the owner can read it with `collected show`.
        await self._finish(
            row,
            "failed",
            f"admission_{exc.code}",
            in_text=row["in_text"],
            alert=(
                f"admission:{peer['peer_id']}:{row['remote_message_id']}",
                f"Peer {peer['peer_id']}: message {row['remote_message_id']} was refused here "
                f"({exc.status} {exc.code}) and not run.",
            ),
        )

    async def _retention(self) -> None:
        day = _day(self.now)
        if _retention_day[0] == day:
            return
        cutoff = (self.now - RETENTION).isoformat()
        idle = (self.now - MAPPING_IDLE).isoformat()
        async with self.registry.transaction() as db:
            # A finished row of the peer's current epoch is also the record that its
            # message was taken, and the oldest row of a conversation holds its
            # context mapping (_mapping). Such a row goes only once the remote has
            # the ACK (else the remote lists the message again and it would be taken
            # as new) and when it holds no live mapping; until then it loses its
            # texts only. A mapping is live while its conversation has a row
            # unfinished, or finished within MAPPING_IDLE; while it is live the
            # conversation's latest finished row is kept too, so that "finished
            # within" still sees the last activity after the 30-day delete. After
            # that idle time both go: the conversation's next message opens a new
            # local context (and its per-context count starts again). Older epochs
            # have no reader of either, so their rows just go.
            # The CTE sits inside the subquery: a statement that starts with WITH
            # reports rowcount -1 through sqlite3, and the count is logged below.
            result = await db.execute(
                "DELETE FROM peer_collected WHERE state IN ('replied','no_reply','failed') "
                "AND finished_at<? AND (epoch IS NOT (SELECT p.epoch FROM peers p "
                "WHERE p.peer_id=peer_collected.peer_id) OR (acked_at IS NOT NULL "
                "AND rowid NOT IN ("
                "WITH conv AS (SELECT peer_id, epoch, remote_context_id, "
                "min(CASE WHEN local_context_id IS NOT NULL THEN rowid END) AS mapped, "
                "max(coalesce(finished_at, '9999')) AS last FROM peer_collected "
                "GROUP BY peer_id, epoch, remote_context_id), "
                # SQLite gives a bare column the row holding max(): the latest finish.
                "latest AS (SELECT rowid AS rid, peer_id, epoch, remote_context_id, "
                "max(finished_at) FROM peer_collected "
                "GROUP BY peer_id, epoch, remote_context_id), "
                "keep AS (SELECT mapped AS rid FROM conv WHERE mapped IS NOT NULL AND last>=? "
                "UNION SELECT latest.rid FROM latest JOIN conv USING(peer_id, epoch, "
                "remote_context_id) WHERE conv.mapped IS NOT NULL AND conv.last>=?) "
                "SELECT rid FROM keep WHERE rid IS NOT NULL)))",
                (cutoff, idle, idle),
            )
            deleted = result.rowcount
            await db.execute(
                "UPDATE peer_collected SET in_text=NULL, out_text=NULL WHERE state IN "
                "('replied','no_reply','failed') AND finished_at<? "
                "AND (in_text IS NOT NULL OR out_text IS NOT NULL)",
                (cutoff,),
            )
        _retention_day[0] = day  # only once the delete is durable
        if deleted:
            logger.info("Peer collection retention removed %d finished row(s)", deleted)

    # ── one remote ───────────────────────────────────────────────────────

    def _client(self, remote: dict) -> httpx.AsyncClient | str:
        """The remote's client, or why it cannot have one.

        `remote add` checked the row once; the row and the environment can
        change after it, so the URL rule, the credential name family and the value's
        distinctness are re-checked before every tick sends the bearer.
        """
        from genesis.env import bearer_token
        from genesis.peers import remotes
        from genesis.peers.auth import credential_conflicts
        from genesis.peers.registry import a2a_url

        try:
            a2a_url(remote["url"])
            remotes.token_name(remote["token_name"])
        except ValueError:
            return "bad_remote_row"
        token = bearer_token(remote["token_name"])
        if not token:
            return "no_token"
        if credential_conflicts((remote["token_name"],)) or remotes._matches_local_secret(token):
            return "token_not_distinct"
        return httpx.AsyncClient(
            base_url=remote["url"],
            # identity: _call never decompresses, so the byte cap bounds memory.
            headers={
                "Authorization": f"Bearer {token}",
                "A2A-Version": "1.0",
                "Accept-Encoding": "identity",
            },
            timeout=TIMEOUT_S,
            # The bearer goes only to the configured origin: never follow a redirect.
            follow_redirects=False,
            trust_env=False,  # no proxy or netrc from the environment sees the bearer
            transport=self.transport,
        )

    async def _call(
        self, client, method: str, path: str, body=None, params=None
    ) -> tuple[int | None, dict | None]:
        """(status, JSON object) with a total timeout and a byte cap on the body.

        Status None: no answer. Object None: a body that is too large, compressed,
        not JSON, or not an object; it is never parsed past MAX_RESPONSE bytes.
        A compressed body (sent despite ``Accept-Encoding: identity``) is
        unreadable here and never read, so httpx decompresses nothing and the
        cap bounds the memory a reply can take.
        """
        chunks, size = [], 0
        try:
            async with asyncio.timeout(TIMEOUT_S):  # total, not per phase
                content = None if body is None else _wire(body)
                headers = None if body is None else {"Content-Type": "application/json"}
                async with client.stream(
                    method, path, content=content, headers=headers, params=params
                ) as response:
                    status = response.status_code
                    encoding = response.headers.get("content-encoding", "identity")
                    if encoding.strip().lower() not in ("", "identity"):
                        logger.info("Peer remote response with a content encoding ignored")
                        return status, None
                    async for chunk in response.aiter_bytes():  # identity: nothing decoded
                        size += len(chunk)
                        if size > MAX_RESPONSE:
                            break
                        chunks.append(chunk)
        except (httpx.HTTPError, TimeoutError) as exc:
            logger.info(
                "Peer remote request failed (%s %s: %s)",
                method,
                path.split("/")[1],
                type(exc).__name__,
            )
            return None, None
        if size > MAX_RESPONSE:
            logger.info("Peer remote response over %d bytes ignored", MAX_RESPONSE)
            return status, None
        try:
            data = json.loads(b"".join(chunks)) if chunks else {}
        except (ValueError, RecursionError):
            return status, None
        return status, data if isinstance(data, dict) else None

    async def remote(self, remote: dict) -> None:
        # Read again here: the owner may have disabled or removed it, or switched
        # peer mode off, since the tick listed its remotes.
        remote = await self._one(
            "SELECT * FROM peer_remotes WHERE peer_id=? AND enabled=1", (remote["peer_id"],)
        )
        mode = await self._one("SELECT mode FROM peer_settings WHERE id=1")
        if remote is None or not mode or mode["mode"] == "disabled":
            return
        peer = await self._peer(remote["peer_id"])
        if peer is None:
            if _once("ineligible", remote["peer_id"], _day(self.now)):
                logger.info(
                    "Peer remote %s not polled: its peer is not active, same-owner and granted",
                    remote["peer_id"],
                )
            return
        client = self._client(remote)
        if isinstance(client, str):
            if _once(client, remote["peer_id"], _day(self.now)):
                logger.warning("Peer remote %s not polled: %s", remote["peer_id"], client)
            self.problems.append(client)
            return
        async with client:
            outcome = await self._post_replies(client, peer)
            if outcome == "silent":
                self._poll_failed(peer, "reply")  # unanswered counts like a failed poll
            if outcome != "ok":
                return
            await self._collect(client, peer)
        if peer["peer_id"] not in self._failed_peers:
            _poll_failures.pop(peer["peer_id"], None)  # a whole clean pass ends the streak

    async def _denied(self, peer: dict, status: int, where: str) -> None:
        self.problems.append(f"{where}_{status}")
        if where == "admission":
            text = (
                f"Peer {peer['peer_id']}: this install refused its messages ({status}); they wait "
                "on the remote. Check the peer's enrolment and grants and the autonomy level here."
            )
        else:
            text = (
                f"Peer {peer['peer_id']}: the remote refused this install ({status}) on {where}. "
                "Its messages wait there; check the credential and the grants on both installs."
            )
        await self._alert(f"denied:{peer['peer_id']}:{where}:{status}:{_day(self.now)}", text)

    # ── collecting (spec D3) ─────────────────────────────────────────────

    async def _collect(self, client, peer: dict) -> None:
        token, busy = None, set()
        for _ in range(MAX_PAGES):
            params = {"pageSize": PAGE_SIZE, **({"pageToken": token} if token else {})}
            status, data = await self._call(client, "GET", "/outbox", params=params)
            outcome = _outcome(status, data, _page)
            if outcome == "silent":
                self._poll_failed(peer, "poll")
                return
            if outcome == "denied":
                await self._denied(peer, status, "poll")
                return
            if outcome != "ok":
                self._poll_failed(peer, f"poll_{status}")
                return
            for item in data["messages"][:PAGE_SIZE]:
                try:
                    if not await self._take(client, peer, item, busy):
                        return
                except Exception:
                    # One message must not stop the rest; its context waits.
                    logger.warning(
                        "Peer remote %s message step failed", peer["peer_id"], exc_info=True
                    )
                    self.problems.append("message")
                    message = item.get("message") if isinstance(item, dict) else None
                    context = _uuid(message.get("contextId")) if isinstance(message, dict) else None
                    if context:
                        busy.add(context)
            token = _uuid(data.get("nextPageToken"))
            if not token:
                return
        logger.info(
            "Peer remote %s: more than %d pages queued; the rest waits", peer["peer_id"], MAX_PAGES
        )

    def _poll_failed(self, peer: dict, problem: str) -> None:
        """A blip is not a failure: the tick reports it from the third failed tick in a row.

        One tick counts once, however many of its calls failed (a poll and several
        ACKs in one tick are one failed tick).
        """
        if peer["peer_id"] in self._failed_peers:
            return
        self._failed_peers.add(peer["peer_id"])
        count = _poll_failures.get(peer["peer_id"], 0) + 1
        _poll_failures[peer["peer_id"]] = count
        if count >= POLL_FAILURES:
            self.problems.append(problem)

    async def _take(self, client, peer: dict, item, busy: set) -> bool:
        """Handle one listed message. False stops collecting from this remote this tick."""
        message = item.get("message") if isinstance(item, dict) else None
        parts = message.get("parts") if isinstance(message, dict) else None
        mid = _uuid(message.get("messageId")) if isinstance(message, dict) else None
        rctx = _uuid(message.get("contextId")) if isinstance(message, dict) else None
        text = (
            parts[0].get("text")
            if isinstance(parts, list) and len(parts) == 1 and isinstance(parts[0], dict)
            else None
        )
        if not (
            mid and rctx and isinstance(text, str) and text.strip() and _utf8_size(text) <= MAX_BODY
        ):
            if _once("malformed", peer["peer_id"], _day(self.now)):
                logger.warning(
                    "Peer remote %s listed a malformed message; left on the remote", peer["peer_id"]
                )
            return True
        if await self._one(
            "SELECT 1 FROM peer_collected WHERE peer_id=? AND epoch=? AND remote_message_id=?",
            (peer["peer_id"], peer["epoch"], mid),
        ):
            # Taken earlier; its ACK was lost.
            return await self._ack(client, peer, mid)
        if rctx in busy:
            return True  # keep this context's order: nothing after a refused message
        open_rows = await self._one(
            "SELECT count(*) AS n FROM peer_collected WHERE peer_id=? AND epoch=? "
            "AND state NOT IN ('replied','no_reply','failed')",
            (peer["peer_id"], peer["epoch"]),
        )
        if open_rows["n"] >= MAX_OPEN_ROWS:
            await self._alert(
                f"open_rows:{peer['peer_id']}:{_day(self.now)}",
                f"Peer {peer['peer_id']}: {MAX_OPEN_ROWS} collected messages are unfinished here, "
                "so collection from it is paused; its new messages wait on the remote. See "
                f"`python -m genesis peers collected list {peer['peer_id']}`, then release or "
                "drop what is held.",
            )
            self.problems.append("open_rows")
            return False
        row = {
            "peer_id": peer["peer_id"],
            "epoch": peer["epoch"],
            "remote_message_id": mid,
            "remote_context_id": rctx,
            "in_text": text,
            "attempt": 1,
        }
        try:
            session = await self._receipt_session(peer, mid, text)
        except _ReceiptConflict:
            await self._receipt_conflict(peer, row, insert=True)
            return await self._ack(client, peer, mid)
        if session is None:
            if await self._one(
                "SELECT 1 FROM peer_collected WHERE peer_id=? AND epoch=? AND remote_context_id=? "
                "AND state='limited' AND detail IN ('daily','interrupted')",
                (peer["peer_id"], peer["epoch"], rctx),
            ):
                # A kept older message in this context runs first (next UTC day, or the
                # owner's release); this one waits on the remote rather than overtake it.
                busy.add(rctx)
                return True
            limit = await self._over_limit(peer, rctx, mid)
            if limit:
                await self._insert(
                    row, "limited", limit, alert=self._limit_alert(peer, limit, rctx)
                )
                return await self._ack(client, peer, mid)
            session = await self._admit_new(client, peer, row, busy)
            if not isinstance(session, dict):
                return session
        from genesis.cc.managed_session import metadata

        await self._insert(
            row,
            "admitted",
            None,
            local_session_id=session["id"],
            local_context_id=metadata(session).get("context_id"),
            admitted_at=self.now.isoformat(),
        )
        return await self._ack(client, peer, mid)

    async def _admit_new(self, client, peer: dict, row: dict, busy: set) -> dict | bool:
        """Admit a newly listed message: its session, or what _take returns instead."""
        mid, rctx = row["remote_message_id"], row["remote_context_id"]
        context = await self._mapping(peer, rctx)
        try:
            return await self._admit(peer, mid, row["in_text"], context)
        except _Refused as exc:
            if exc.status == 429:
                return False
            if exc.status == 503 or exc.reason == "context_busy":
                busy.add(rctx)
                return True
            if exc.status in (401, 403):
                await self._denied(peer, exc.status, "admission")
                return False
            if exc.status == 404 and context:
                await self._forget_mapping(peer, rctx)
                busy.add(rctx)
                return True
            await self._insert(
                row,
                "failed",
                f"admission_{exc.code}",
                finished=True,
                alert=(
                    f"admission:{peer['peer_id']}:{mid}",
                    f"Peer {peer['peer_id']}: message {mid} was refused here "
                    f"({exc.status} {exc.code}) and not run.",
                ),
            )
            return await self._ack(client, peer, mid)

    async def _insert(
        self, row: dict, state: str, detail: str | None, *, finished=False, alert=None, **fields
    ) -> None:
        values = {
            **row,
            "state": state,
            "detail": detail,
            "collected_at": self.now.isoformat(),
            **({"finished_at": self.now.isoformat()} if finished else {}),
            **fields,
        }
        names = ",".join(values)
        marks = ",".join("?" for _ in values)
        await self._write(
            f"INSERT INTO peer_collected({names}) VALUES({marks})",  # noqa: S608 — fixed column names only
            tuple(values.values()),
            alert,
        )

    async def _ack(self, client, peer: dict, mid: str) -> bool:
        """False when this tick should stop calling the remote.

        Only a real ACK, or the peer API's not-found answer (already gone there,
        which is done too), sets ``acked_at``; any other answer, a bare 404
        included, leaves the message listed for the next tick.
        """
        status, data = await self._call(client, "POST", f"/outbox/{mid}:ack", {})
        outcome = _outcome(status, data, _acked)
        if outcome in ("ok", "gone"):
            await self._write(
                "UPDATE peer_collected SET acked_at=coalesce(acked_at,?) WHERE peer_id=? "
                "AND epoch=? AND remote_message_id=?",
                (self.now.isoformat(), peer["peer_id"], peer["epoch"], mid),
            )
            return True
        if outcome == "denied":
            await self._denied(peer, status, "ack")
            return False
        if outcome == "pause":
            return False
        # No answer, a 5xx, a refusal or a body that is not an ACK: each counts like
        # a failed poll; only no answer at all also ends this remote's tick.
        self._poll_failed(peer, "ack" if status is None else f"ack_{status}")
        return outcome != "silent"

    # ── replying (spec D4) ───────────────────────────────────────────────

    async def _post_replies(self, client, peer: dict) -> str:
        """Post every pending reply for this remote: "ok", "denied" (401/403, already
        reported) or "silent" (no answer; the rest of the remote waits a tick)."""
        rows = await self._all(
            "SELECT * FROM peer_collected WHERE peer_id=? AND (epoch=? OR (state='reply_held' AND "
            "owner_action='release')) AND (state='reply_pending' OR "
            "(state='reply_held' AND (owner_action='release' OR detail='too_large'))) "
            "ORDER BY collected_at, rowid",
            (peer["peer_id"], peer["epoch"]),
        )
        for row in rows:
            if row["owner_action"] == "drop":
                continue  # local work drops it
            try:
                outcome = await self._post(client, peer, row)
            except Exception:
                logger.warning("Peer reply step failed (peer=%s)", peer["peer_id"], exc_info=True)
                self.problems.append("reply_step")
                continue
            if outcome in ("denied", "silent"):
                return outcome
            if outcome == "pause":
                break
        return "ok"

    def _request(self, row: dict, form: str) -> tuple[str, dict]:
        mid = row["remote_message_id"]
        if form == "fresh":
            message_id = _id("reply-fresh", row["peer_id"], mid)
            message = {
                "messageId": message_id,
                "role": "ROLE_USER",
                "parts": [{"text": FRESH.format(mid=mid, text=row["out_text"])}],
            }
            return message_id, {"message": message, "configuration": {"returnImmediately": True}}
        kind, text = "reply", row["out_text"]
        if form == "notice":
            size = len(_wire(self._request(row, "reply")[1]))
            kind, text = "reply-notice", TOO_LARGE.format(mid=mid, kib=-(-size // 1024))
        message_id = _id(kind, row["peer_id"], mid)
        message = {
            "messageId": message_id,
            "contextId": row["remote_context_id"],
            "role": "ROLE_USER",
            "parts": [{"text": text}],
        }
        return message_id, {
            "message": message,
            "configuration": {"returnImmediately": True},
            "metadata": {"inReplyTo": mid},
        }

    async def _post(self, client, peer: dict, row: dict) -> str:
        held = row["state"] == "reply_held"
        if held and row["owner_action"] == "release":
            form = "fresh"
        elif held:
            form = "notice"  # detail too_large: tell the asker once
        else:
            form = "fresh" if row["detail"] == "fresh" else "reply"
        _, body = self._request(row, form)
        size = len(_wire(body))
        # Each owner release that ends held again gets its own alert, not one
        # suppressed as a repeat of the alert that held it the first time.
        again = f":released:{self.now.isoformat()}" if held and form == "fresh" else ""
        if form != "notice" and size > MAX_BODY:
            await self._update(
                row,
                state="reply_held",
                detail="too_large",
                owner_action=None,
                alert=(
                    f"too_large:{row['peer_id']}:{row['remote_message_id']}{again}",
                    f"Peer {row['peer_id']}: the reply to {row['remote_message_id']} is "
                    f"{-(-size // 1024)} KiB, over the 256 KiB limit; it is held, never cut. Read "
                    f"it with `python -m genesis peers collected show {row['peer_id']} --message "
                    f"{row['remote_message_id']}`.",
                ),
            )
            return "next"
        if held and row["owner_action"] == "release" and row["detail"] != "released":
            # The owner's release starts a new delivery window: it ends replied, or
            # held again with an alert, or with the 24-hour alert below (spec D4).
            await self._update(
                row,
                detail="released",
                reply_first_attempt_at=self.now.isoformat(),
                reply_alerted_at=None,
            )
        elif not held and not row["reply_first_attempt_at"]:
            await self._update(row, reply_first_attempt_at=self.now.isoformat())
        # Neither write above touches state or owner_action.
        if await self._changed(row):
            return "next"  # local work acts on the new state
        status, data = await self._call(client, "POST", "/message:send", body)
        reason = (data or {}).get("reason")
        outcome = _outcome(status, data, _task)
        if outcome == "ok" or (status == 409 and reason == "reply_already_received"):
            if form == "notice":
                await self._update(row, detail="too_large_notified")
            else:
                await self._finish(row, "replied", None)
            return "next"
        if outcome == "denied":
            await self._denied(peer, status, "reply")
            return "denied"
        if outcome in ("silent", "pause", "retry") or reason == "context_busy":
            # A 2xx without a task is retried with the same message id: the remote
            # may have taken it, and a repeat is answered reply_already_received.
            await self._late_alert(row)
            # No answer at all: skip the rest of this remote this tick, so a hung
            # remote costs one timeout per tick, not one per pending reply.
            return "silent" if outcome == "silent" else "pause" if outcome == "pause" else "next"
        if form == "notice":
            await self._update(row, detail="too_large_unnotified")
            return "next"
        if status in (404, 409) and form == "reply":
            await self._update(row, detail="fresh")  # the remote no longer takes a reply to it
            return "next"
        detail = "undeliverable" if status in (404, 409) else str(status)
        await self._update(
            row,
            state="reply_held",
            detail=detail,
            owner_action=None,
            alert=(
                f"held:{row['peer_id']}:{row['remote_message_id']}:{detail}:{form}{again}",
                f"Peer {row['peer_id']}: the reply to {row['remote_message_id']} could not be "
                f"delivered ({status}); it is held. Read it with `python -m genesis peers "
                f"collected show {row['peer_id']} --message {row['remote_message_id']}`.",
            ),
        )
        return "next"

    async def _late_alert(self, row: dict) -> None:
        first = row["reply_first_attempt_at"]
        released = row["state"] == "reply_held" and row["owner_action"] == "release"
        if not (row["state"] == "reply_pending" or released):
            return  # a held reply waiting for the owner is not being delivered
        if not first or row["reply_alerted_at"]:
            return
        if self.now - datetime.fromisoformat(first) < REPLY_ALERT_AFTER:
            return
        await self._update(
            row,
            reply_alerted_at=self.now.isoformat(),
            alert=(
                f"late:{row['peer_id']}:{row['remote_message_id']}"
                + (f":released:{first}" if released else ""),
                f"Peer {row['peer_id']}: the reply to {row['remote_message_id']} has not been "
                "accepted for 24 hours"
                + (" since your release" if released else "")
                + "; still retrying.",
            ),
        )


async def collect(rt, *, registry: PeerRegistry | None = None, transport=None) -> list[str]:
    """One tick. Returns the problems it met (codes only); empty means clean."""
    registry = registry or PeerRegistry()
    async with registry.connection() as db:
        has_rows = await (await db.execute("SELECT 1 FROM peer_collected LIMIT 1")).fetchone()
        remotes = [
            dict(r)
            for r in await (
                await db.execute("SELECT * FROM peer_remotes WHERE enabled=1 ORDER BY peer_id")
            ).fetchall()
        ]
        settings = await (await db.execute("SELECT mode FROM peer_settings WHERE id=1")).fetchone()
    if not has_rows and not remotes:
        return []  # a no-op on any install without peers
    collector = Collector(rt, registry, transport=transport)
    # Settlement, drops and retention run whatever the remotes or peer mode; any
    # new turn it would start is refused at _admit while either is off (AM-11).
    await collector.local_work()
    if not settings or settings["mode"] == "disabled":
        if remotes and _once("mode_disabled", _day(collector.now)):
            logger.info("Peer collection: peer mode is disabled; nothing polled or posted")
        return collector.problems
    for remote in remotes:
        try:
            await collector.remote(remote)
        except Exception:
            logger.warning("Peer remote %s tick failed", remote["peer_id"], exc_info=True)
            collector.problems.append("remote")
    return collector.problems


def register(scheduler, rt) -> None:
    """Add the job to the learning scheduler (registered from runtime/init/learning.py)."""
    from apscheduler.triggers.cron import CronTrigger

    from genesis.env import user_timezone

    async def _peer_collect() -> None:
        try:
            if rt.paused:
                return
        except Exception:
            logger.warning("Pause check failed; skipping peer collection", exc_info=True)
            return
        try:
            problems = await collect(rt)
        except Exception as exc:
            rt.record_job_failure(JOB_ID, exc=exc)
            raise
        if problems:
            config = all(p in CONFIG_PROBLEMS or p.endswith(("_401", "_403")) for p in problems)
            rt.record_job_failure(
                JOB_ID, exc=RuntimeError(", ".join(sorted(set(problems)))), retry=not config
            )
        else:
            rt.record_job_success(JOB_ID)

    scheduler.add_job(
        _peer_collect,
        CronTrigger(minute="*/2", timezone=user_timezone()),
        id=JOB_ID,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=60,
    )
