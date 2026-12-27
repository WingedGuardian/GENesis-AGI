"""Pass taps on a host Guardian question to the Guardian (the relay).

The host Guardian and this bot share one Telegram token, and Telegram lets one
program read a token's updates at a time. While this bot reads Telegram, the
Guardian gets 409s and cannot see the owner's tap on its question, so this bot
writes the tap to the folder it shares with the host
(``~/.genesis/shared/guardian/taps.jsonl``). The Guardian reads that file each
check and decides whether the tap answers its CURRENT question: the nonce in the
button and the chat must match its own record. This bot cannot
tell whether the question is still open, so it never says a tap was acted on.

When the write fails, the Guardian would never see the tap. This bot then stops
reading Telegram for ``PAUSE_S`` (owner ruling 2026-12-13), so the Guardian can
read the owner's next tap directly, and asks the owner to tap again. The owner's
"Let me read directly" button (``guardian:READ:<nonce>``, offered by the Guardian
when the relay looks dead) pauses the same way. Every pause is recorded, in a
container-local file and as an event, so the owner can see how often it happens.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import time
from pathlib import Path

from genesis.util.atomic import atomic_write_text

log = logging.getLogger(__name__)

# The container side of the host shared mount (scripts/install_guardian.sh adds
# it as the incus disk device ``guardian-shared``; credential_bridge.py writes the
# same folder).
SHARED_DIR = Path("~/.genesis/shared").expanduser()
RELAY_NAME = "taps.jsonl"
# Container-local: a pause is counted even when the event log is not persisting
# (no runtime, the database down). The event below is the primary record.
PAUSE_LOG = Path("~/.genesis/telegram_pauses.jsonl").expanduser()

PAUSE_LOG_MAX_BYTES = 256 * 1024  # a line is ~90 bytes: thousands of pauses, newest half kept
PAUSE_S = 900.0  # 15 minutes (owner ruling 2026-12-13)
# After a pause for a question, another tap on it pauses again only this much
# later: past the pause and the re-tap it asks for, and before the Guardian's
# 4 h reminder, which carries the same nonce (#6007). Keep it below the
# Guardian's _GATE_REMINDER_S (guardian/check.py, 4 * 3600.0), or a tap on a
# reminder could find its pause still spent.
REPAUSE_S = 3600.0
MAX_AGE_S = 24 * 3600.0  # Telegram keeps an unconfirmed update for 24 h
MAX_BYTES = 64 * 1024
# A write that takes longer (a stalled host disk behind the mount) counts as failed.
WRITE_DEADLINE_S = 10.0

# guardian:<APPROVE|DENY|READ>:<12 lowercase hex nonce> (guardian/alert/telegram.py)
TAP_RE = re.compile(r"guardian:(APPROVE|DENY|READ):([0-9a-f]{12})")
_LEGACY = ("guardian:APPROVE", "guardian:DENY")

# Nonces this process paused for (a pause that actually started), with when. After a pause the
# bot reads the owner's re-tap, which the Guardian already read directly; with the
# folder still broken that tap must not pause again and ask for yet another tap.
# A Guardian reminder keeps the nonce, so a tap on the same nonce pauses again
# once REPAUSE_S has passed. Kept for the process
# lifetime (one entry per started pause, at most one per 15 minutes: under
# 20 KiB a day even if paused around the clock) and lost on restart.
_paused_for: dict[str, float] = {}

# Taps are handled concurrently (adapter_v2 concurrent_updates) and written in a
# worker thread, so appends and the prune serialise on a thread lock. Each write
# has ONE deadline covering the lock wait and the work, re-checked before the
# open and again before the first byte, so a write reported failed never starts
# late. A write or fsync already under way at the deadline can still land, and on
# the shared mount a line is visible to the host before fsync returns. The host
# reader (guardian/gate_record.py) merges relayed and direct taps by update id,
# and a DENY among one check's taps for the question's nonce wins (owner ruling
# 2026-12-16). A line made visible during an fsync stall can still be acted on
# before any re-tap.
_write_lock = threading.Lock()


async def handle_guardian_tap(ctx, update, query) -> None:
    """Answer a ``guardian:`` tap from an authorized user, relaying it if current."""
    data = query.data or ""
    if data in _LEGACY:
        # A question sent by a Guardian from before the relay: it reads its own
        # taps only while Genesis is down and never removes them from the queue.
        await _answer(
            query,
            "Genesis is up, so it did not record this. If Genesis was down when "
            "you tapped, the Guardian may already have read it.",
        )
        log.info("Guardian gate tap reached the main bot (not acted on here): %s", data)
        return
    match = TAP_RE.fullmatch(data)
    if match is None:
        await _answer(query, "This is not a current Guardian question.")
        log.warning("Malformed Guardian tap not relayed: %r", data[:80])
        return
    kind = match.group(1)
    message = getattr(query, "message", None)
    record = {
        "update_id": getattr(update, "update_id", None),
        "query_id": str(getattr(query, "id", "")),
        "from_id": getattr(getattr(update, "effective_user", None), "id", None),
        "chat_id": getattr(getattr(message, "chat", None), "id", None),
        "message_id": getattr(message, "message_id", None),
        "data": data,
        "ts": time.time(),
    }
    written = await _append(record)
    if written and kind != "READ":
        log.info("Guardian tap relayed: %s", data)
        await _answer(query, "Passed to the Guardian. It acts if that question is still open.")
        return

    reason = "owner_read_request" if written else "relay_write_failed"
    nonce = match.group(2)
    if time.time() - _paused_for.get(nonce, float("-inf")) < REPAUSE_S:
        log.warning("Guardian tap %s: already paused once for this question; not again", data)
        await _answer(
            query,
            "Passed to the Guardian. It acts if that question is still open."
            if written else
            "Couldn't pass this on. If you tapped while Genesis was paused, the "
            "Guardian already read it; otherwise the Guardian will ask again.",
        )
        return
    adapter = getattr(ctx, "adapter", None)
    outcome = None
    if adapter is not None:
        try:
            outcome = await adapter.pause_polling(PAUSE_S)
        except Exception:
            log.error("Pausing Telegram polling for the Guardian failed", exc_info=True)
    if outcome == "already":
        # Another tap paused polling a moment ago: not a new pause.
        await _answer(
            query,
            "Genesis already stopped reading Telegram for the Guardian. "
            "Tap your answer again now and the Guardian reads it itself.",
        )
        return
    started = outcome == "started"
    if started:
        _paused_for[nonce] = time.time()
    await _record_pause(reason, PAUSE_S, started)
    if written:  # READ
        await _answer(
            query,
            "Genesis stopped reading Telegram for 15 minutes so the Guardian can "
            "read your answer itself. Tap Approve or Deny again now."
            if started
            else "Genesis could not stop reading Telegram. The Guardian will ask again.",
        )
    else:
        await _answer(
            query,
            "Couldn't pass this on, so Genesis stopped reading Telegram for 15 "
            "minutes. Tap your answer again now and the Guardian reads it itself."
            if started
            else "Couldn't pass this on to the Guardian. The Guardian will ask again.",
        )


async def _answer(query, text: str) -> None:
    try:
        await query.answer(text, show_alert=True)
    except Exception:
        log.debug("Failed to answer a Guardian gate tap", exc_info=True)


async def _append(record: dict) -> bool:
    """Append *record* as one line (pruning first) in a worker thread, so a
    stalled mount never blocks the event loop. True when written in time."""
    line = (json.dumps(record, separators=(",", ":")) + "\n").encode()
    path = SHARED_DIR / "guardian" / RELAY_NAME
    deadline = time.monotonic() + WRITE_DEADLINE_S
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(_append_sync, line, path, deadline), WRITE_DEADLINE_S,
        )
    except TimeoutError:
        log.error("Writing a Guardian tap to %s took over %.0fs", path, WRITE_DEADLINE_S)
        return False
    except Exception:
        log.error("Could not write a Guardian tap to %s", path, exc_info=True)
        return False


def _append_sync(line: bytes, path: Path, deadline: float) -> bool:
    if not _write_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
        log.error("A previous Guardian tap write to %s is still stuck", path)
        return False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        _prune(path, len(line))
        if time.monotonic() >= deadline:  # reported failed already: never land late
            return False
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            if time.monotonic() >= deadline:  # the open stalled past it: write nothing
                return False
            view = memoryview(line)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError("short write to the Guardian tap file")
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        log.error("Could not write a Guardian tap to %s", path, exc_info=True)
        return False
    finally:
        _write_lock.release()
    return True


def _prune(path: Path, incoming: int) -> None:
    """Drop lines older than a day, then the oldest until the file fits."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return
    lines = raw.splitlines(keepends=True)
    cutoff = time.time() - MAX_AGE_S
    kept = []
    for one in lines:
        try:
            ts = float(json.loads(one).get("ts", 0))
        except (ValueError, AttributeError, TypeError):
            continue  # unreadable: dropped at the next prune, never fatal
        if ts >= cutoff:
            # A short write can leave a whole record without its newline: give
            # it one, or the next append would join two records on one line.
            kept.append(one if one.endswith(b"\n") else one + b"\n")
    while kept and sum(map(len, kept)) + incoming > MAX_BYTES:
        kept.pop(0)
    new = b"".join(kept)
    if new != raw:
        atomic_write_text(path, new.decode(), mode=0o600)


async def _record_pause(reason: str, seconds: float, started: bool) -> None:
    """Record one pause (or a failed attempt): a local line, plus an event when
    a runtime with an event bus exists. Never raises."""
    log.warning(
        "Telegram polling pause for the Guardian: reason=%s seconds=%.0f started=%s",
        reason,
        seconds,
        started,
    )
    entry = {"ts": time.time(), "reason": reason, "seconds": seconds, "started": started}
    try:
        PAUSE_LOG.parent.mkdir(parents=True, exist_ok=True)
        if PAUSE_LOG.exists() and PAUSE_LOG.stat().st_size > PAUSE_LOG_MAX_BYTES:
            kept = PAUSE_LOG.read_text().splitlines(keepends=True)
            atomic_write_text(PAUSE_LOG, "".join(kept[len(kept) // 2:]), mode=0o600)
        fd = os.open(PAUSE_LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, (json.dumps(entry) + "\n").encode())
        finally:
            os.close(fd)
    except OSError:
        log.error("Could not record a Telegram pause in %s", PAUSE_LOG, exc_info=True)
    try:
        from genesis.observability.types import Severity, Subsystem
        from genesis.runtime import GenesisRuntime

        rt = GenesisRuntime.peek()
        bus = rt.event_bus if rt is not None else None
        if bus is not None:
            await bus.emit(
                Subsystem.GUARDIAN,
                Severity.WARNING,
                "guardian.telegram_paused",
                f"Genesis's Telegram bot paused for the Guardian ({reason})",
                reason=reason,
                seconds=seconds,
                started=started,
            )
    except Exception:
        log.debug("No event bus for the Telegram pause record", exc_info=True)
