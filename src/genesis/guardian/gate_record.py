"""The saved approval question of Gates 1 and 2 — HOST-SIDE, stdlib only.

A gate is a record in the Guardian's state (``StateData.open_gate``), written
before its message is sent, so a tick killed at any point leaves the question
open for the next one. This module holds the record's pure parts: its shape and
validation, the nonce a tap must carry, the digest of what Gate 2 proposes,
the reader of the relay file Genesis's own bot writes, and the decision a
tick's taps add up to. check.py owns the flow (sending, editing, acting).

Relay file (written and pruned by the container, read here only): one JSON
object per line, ``{update_id, query_id, from_id, chat_id, message_id, data,
ts}``, at ``<shared>/guardian/taps.jsonl``. The container replaces it by an
atomic rename when it prunes, so it is opened again on every read.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import os
import re
import secrets
import stat
from pathlib import Path

logger = logging.getLogger(__name__)

#: The record's stages. gate1/gate2: a question is open. diagnosing: Gate 1 was
#: approved and the second diagnosis runs (a killed tick re-runs it). executing:
#: Gate 2 was approved and consumed; the action's own checkpoint clears it.
STAGES = frozenset({"gate1", "diagnosing", "gate2", "executing"})
_NONCE_RE = re.compile(r"[0-9a-f]{12}")
_CALLBACK_RE = re.compile(r"guardian:(APPROVE|DENY):([0-9a-f]{12})")
#: Superseded nonces (a question re-sent through a changed bot or chat) kept
#: so a tap on the older message is answered "stale".
MAX_STALE_NONCES = 8
#: Update ids already acted on or answered (getUpdates returns at most 100).
MAX_HANDLED_UPDATES = 128
#: How much of the relay file one read takes (the container keeps it <= 64 KiB).
_RELAY_READ_CAP = 1 << 20
KEYWORDS = ("APPROVE", "DENY")


def new_nonce() -> str:
    """12 lowercase hex characters; ``guardian:APPROVE:<nonce>`` is 29 bytes,
    inside Telegram's 64-byte callback_data limit."""
    return secrets.token_hex(6)


def callback_data(keyword: str, nonce: str) -> str:
    return f"guardian:{keyword}:{nonce}"


def parse_callback(data: object) -> tuple[str, str] | None:
    """(keyword, nonce) of a gate button's data, or None (the old nonce-less
    form included: a pre-deploy gate has no record to match it to)."""
    if not isinstance(data, str):
        return None
    m = _CALLBACK_RE.fullmatch(data)
    return (m.group(1), m.group(2)) if m else None


# ── the proposal Gate 2 shows ───────────────────────────────────────────────


def _jsonable(value: object) -> object:
    if isinstance(value, tuple | list):
        return [_jsonable(v) for v in value]
    return getattr(value, "value", value)


def diagnosis_to_dict(diagnosis: object) -> dict:
    return {f.name: _jsonable(getattr(diagnosis, f.name)) for f in dataclasses.fields(diagnosis)}


def _tupled(value: object) -> object:
    if isinstance(value, list):
        return tuple(_tupled(v) for v in value)
    return value


def diagnosis_from_dict(raw: object):
    """A DiagnosisResult, or None when ``raw`` is not one."""
    from genesis.guardian.diagnosis import DiagnosisResult, RecoveryAction

    if not isinstance(raw, dict):
        return None
    try:
        kw = {f.name: raw[f.name] for f in dataclasses.fields(DiagnosisResult) if f.name in raw}
        kw["recommended_action"] = RecoveryAction(kw["recommended_action"])
        if kw.get("drop_candidate") is not None:
            kw["drop_candidate"] = _tupled(kw["drop_candidate"])
        for key in ("evidence", "actions_taken"):
            if key in kw and not isinstance(kw[key], list):
                return None
        result = DiagnosisResult(**kw)
    except (KeyError, TypeError, ValueError):
        return None
    if not isinstance(result.likely_cause, str) or not isinstance(result.confidence_pct, int):
        return None
    return result


def digest(diagnosis: object) -> str:
    """What an approval of Gate 2 authorises: the action, the drop candidate
    it removes, and the escalation kind, as canonical JSON."""
    payload = [
        _jsonable(diagnosis.recommended_action),
        _jsonable(diagnosis.drop_candidate),
        diagnosis.escalation,
    ]
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# ── the record's shape (StateData.from_dict) ────────────────────────────────


def _opt_text(value: object) -> bool:
    return value is None or isinstance(value, str)


def _int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def clean_gate(raw: object) -> dict | None:
    """The persisted record, or None when it is not one (a hand edit, a
    newer or older writer): an unreadable question is treated as no question."""
    if not isinstance(raw, dict):
        return None
    stage = raw.get("stage")
    if not isinstance(stage, str) or stage not in STAGES:  # [] would raise in `in`
        return None
    nonce = raw.get("nonce")
    if not isinstance(nonce, str) or not _NONCE_RE.fullmatch(nonce):
        return None
    mid = raw.get("message_id")
    if mid is not None and not _int(mid):
        return None
    # Absent in a record saved before it was kept. Only a matching hint: an
    # unreadable value is dropped (decide() falls back to the configured chat),
    # never the whole question.
    chat_id = raw.get("chat_id")
    if not _int(chat_id):
        chat_id = None
    for key in ("incident", "dest", "sent_at", "last_sent_at", "text"):
        if not _opt_text(raw.get(key)):
            return None
    stale = raw.get("stale_nonces", [])
    answered = raw.get("answered_nonces", [])
    for nonces in (stale, answered):
        if not isinstance(nonces, list) or not all(
            isinstance(n, str) and _NONCE_RE.fullmatch(n) for n in nonces
        ):
            return None
    failing = raw.get("failing", [])
    if not isinstance(failing, list) or not all(isinstance(n, str) for n in failing):
        return None
    proposal = raw.get("proposal")
    if raw["stage"] in ("gate2", "executing"):
        if not isinstance(proposal, dict) or not isinstance(proposal.get("digest"), str):
            return None
        if diagnosis_from_dict(proposal.get("diagnosis")) is None:
            return None
    elif proposal is not None:
        return None
    return {
        "stage": raw["stage"],
        "incident": raw.get("incident"),
        "nonce": nonce,
        "stale_nonces": list(stale)[-MAX_STALE_NONCES:],
        "answered_nonces": list(answered)[-MAX_STALE_NONCES:],
        "message_id": mid,
        "chat_id": chat_id,
        "dest": raw.get("dest"),
        "sent_at": raw.get("sent_at"),
        "last_sent_at": raw.get("last_sent_at"),
        "text": raw.get("text") or "",
        "failing": list(failing),
        "proposal": dict(proposal) if isinstance(proposal, dict) else None,
    }


def clean_handled(raw: object) -> list[int]:
    if not isinstance(raw, list):
        return []
    return [u for u in raw if _int(u)][-MAX_HANDLED_UPDATES:]


def clean_signals(raw: object) -> list[str] | None:
    if not isinstance(raw, list) or not all(isinstance(n, str) for n in raw):
        return None
    return list(raw)


# ── the relay file ──────────────────────────────────────────────────────────

_RELAY_INTS = ("update_id", "from_id", "chat_id", "message_id")


def read_relay(path: Path) -> list[dict]:
    """The well-shaped lines of the relay file; a missing file is no taps. A
    bad line is skipped on its own (one torn write never hides the rest). The
    dir is container-writable: no symlink is followed, nothing but a regular
    file is read (a FIFO never hangs the tick), and only the last
    _RELAY_READ_CAP bytes."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        fd = os.open(path, flags)  # afresh each read: the container renames it to prune
    except FileNotFoundError:
        return []
    except OSError as exc:
        logger.warning("Guardian tap relay unreadable (%s): %s", path, exc)
        return []
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            logger.warning("Guardian tap relay %s is not a regular file; ignored", path)
            return []
        os.lseek(fd, max(0, st.st_size - _RELAY_READ_CAP), os.SEEK_SET)
        blob = os.read(fd, _RELAY_READ_CAP)
    except OSError as exc:
        logger.warning("Guardian tap relay unreadable (%s): %s", path, exc)
        return []
    finally:
        os.close(fd)
    lines: list[dict] = []
    for raw in blob.decode("utf-8", errors="replace").splitlines():
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if (
            isinstance(row, dict)
            and all(_int(row.get(k)) for k in _RELAY_INTS)
            and isinstance(row.get("query_id"), str)
            and isinstance(row.get("data"), str)
            and len(row["data"]) <= 64
        ):
            lines.append(row)
    return lines


def parse_allowed(raw: object) -> frozenset[int] | None:
    """TELEGRAM_ALLOWED_USERS as the creds bridge carries it; None when absent
    or holding no usable id."""
    if not isinstance(raw, str):
        return None
    ids = set()
    for part in raw.split(","):
        part = part.strip()
        # isdigit() also accepts superscripts and other non-ASCII digits that
        # int() rejects; a raise here would end every check.
        if part.isascii() and part.isdigit():
            ids.add(int(part))
    return frozenset(ids) or None


# ── a tick's taps ───────────────────────────────────────────────────────────


@dataclasses.dataclass
class Decision:
    """What one tick's taps add up to for the open gate."""

    keyword: str | None = None  # APPROVE / DENY, or None
    handled: list[int] = dataclasses.field(default_factory=list)  # ids answered or acted on
    answers: list[tuple[str, str]] = dataclasses.field(default_factory=list)  # (query id, text)
    accepted: list[int] = dataclasses.field(default_factory=list)  # ids that made the keyword
    voted_queries: list[str] = dataclasses.field(default_factory=list)  # direct taps to answer


STALE_ANSWER = "Stale: this question was re-sent. Please use the newest message."
ANSWERED_ANSWER = "This question was answered; a newer question follows."
CLOSED_ANSWER = "This question is no longer open."
UNAUTHORISED_ANSWER = "Not authorised."


def decide(
    gate: dict,
    direct: list[dict],
    relayed: list[dict] = (),
    *,
    handled: list[int],
    allowed: frozenset[int] | None = None,
    chat_ok=None,
) -> Decision:
    """This tick's taps for the current nonce, relayed or direct: any DENY
    wins (owner ruling: a slip onto APPROVE after a DENY never runs a
    recovery), else the APPROVE acts. Relayed and direct taps merge by update
    id, so a relayed line that lands late (the shared mount stalled an fsync)
    still counts once. Direct taps are already filtered to the gate's chat by the
    channel. With ``allowed`` (TELEGRAM_ALLOWED_USERS), a tap or reply from
    anyone else is answered "Not authorised." and never counts; without it,
    the chat alone decides (as before).

    A button tap is bound to the question by its nonce, not by the message it
    sits on (owner ruling 2026-12-23): every message showing the open question
    (a send whose id was never saved, a retry, a reminder) carries the open
    nonce, so a tap on any of them is a vote on it. A nonce is 48 random bits,
    new for every question; the chat and the allowed list remain the guards. A
    typed reply carries no nonce, so it still counts only as a reply to the
    saved message. Relayed lines (Genesis's own bot read the tap) count only
    for the current nonce, from the chat the question was sent to (the gate's
    ``chat_id``, from Telegram's answer to the send, so an @name config works
    too; a record without one falls back to ``chat_ok``, the configured chat)
    and, with ``allowed``, a listed sender. A line for any other nonce never
    acts (an acted-on decision closed or replaced it) and is skipped silently:
    the file keeps lines for a day and is read each check."""
    done = set(handled)
    out = Decision()
    votes: dict[int, str] = {}
    stale = set(gate.get("stale_nonces") or [])
    answered = set(gate.get("answered_nonces") or [])
    for tap in direct:
        uid = tap.get("update_id")
        if not _int(uid) or uid in done:
            continue
        if allowed is not None and tap.get("from_id") not in allowed:
            out.handled.append(uid)
            done.add(uid)
            if tap.get("kind") != "reply" and tap.get("query_id"):
                out.answers.append((tap["query_id"], UNAUTHORISED_ANSWER))
            continue
        if tap.get("kind") == "reply":
            word = tap.get("data")
            if word in KEYWORDS and tap.get("message_id") == gate.get("message_id"):
                votes[uid] = word
            continue
        parsed = parse_callback(tap.get("data"))
        if parsed is None:
            continue  # not a nonce gate's button (the frozen gate's, a provisioning prompt)
        word, nonce = parsed
        qid = tap.get("query_id")
        if nonce == gate["nonce"]:
            votes[uid] = word
            if qid:
                out.voted_queries.append(qid)
        else:
            out.handled.append(uid)
            done.add(uid)
            if qid:
                text = (
                    ANSWERED_ANSWER if nonce in answered
                    else STALE_ANSWER if nonce in stale
                    else CLOSED_ANSWER
                )
                out.answers.append((qid, text))
    for line in relayed:
        uid = line["update_id"]
        if uid in done or uid in votes:
            continue
        parsed = parse_callback(line["data"])
        if parsed is None:
            continue  # READ (a later button) or the old form: not this reader's
        word, nonce = parsed
        if nonce != gate["nonce"]:
            continue  # another question's: never acts, never logged each check
        sent_to = gate.get("chat_id")
        if sent_to is not None:
            chat_matches = line["chat_id"] == sent_to
        else:  # a record saved before the send's chat id was kept
            chat_matches = chat_ok is not None and chat_ok(line["chat_id"])
        if not chat_matches:
            reason = "comes from another chat"
        elif allowed is not None and line["from_id"] not in allowed:
            reason = "is from a user not on the allowed list"
        else:
            votes[uid] = word
            continue
        # Refused once and remembered, so the next check does not log it again.
        logger.warning("Relayed tap %s %s: ignored", uid, reason)
        out.handled.append(uid)
        done.add(uid)
    if votes:
        ordered = sorted(votes)
        # A DENY among this check's taps wins (owner ruling): a slip onto
        # APPROVE after a DENY never runs a recovery. Otherwise the APPROVE.
        out.keyword = "DENY" if "DENY" in votes.values() else votes[ordered[-1]]
        out.accepted = ordered
        out.handled.extend(ordered)
    return out
