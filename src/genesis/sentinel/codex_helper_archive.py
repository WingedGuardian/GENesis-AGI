"""Archive Codex helper chats that have sat idle for hours.

A helper chat (one a Codex chat spawned with ``spawn_agent``) stays loaded on its
app-server until the terminal that opened it ends, and Codex gives its model no
way to close a finished helper, so on a long-lived shared server they pile up. On
a live install the tool-server count rose with the number of loaded chats at each
Codex refresh (a timing match, not a direct measurement). ``thread/archive`` unloads a helper
and moves its chat file to Codex's ``archived_sessions/`` folder; a later
follow-up from its main chat reloads it with its history, and
``codex unarchive <id>`` moves it back.

This job, run every 10 minutes by the Genesis server, reads the shared server's
loaded chats over its control socket (with the inventory's client and peer
check) and archives a helper only when all of these hold: it is ``idle``; its
``updatedAt`` and its chat file are both at least ``idle_hours`` old; its file is
under ``sessions/``; its main chat is not running a turn; and no loaded chat has
it in its parent chain. That last rule exists because Codex archives a chat's
whole spawn subtree with it, a running descendant included, so a call is only
ever sent for a helper with nothing loaded below it. Every candidate is checked
again just before its call.

A helper whose file is already under ``archived_sessions/`` was archived and
then reloaded by a follow-up; Codex cannot archive it again ("no rollout found")
and refuses to unarchive it while it is loaded, so it is left alone and named in
the record. Nothing is ever deleted.

The lever is ``codex_helper_archive`` in ``config/sentinel.yaml`` (``off``,
``shadow``, ``live``; ``idle_hours``), plus ``GENESIS_CODEX_HELPER_ARCHIVE_DISABLED=1``.
``shadow`` records what it would archive and archives nothing. All state is in
memory; the record is one ``codex.helper_archive`` event in the existing events
table, carrying the chat ids so an archive can be undone.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import os
import socket
import stat
import struct
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import aiohttp

from genesis.observability.types import Severity, Subsystem
from genesis.sentinel import codex_mcp_inventory, codex_mcp_stop

if TYPE_CHECKING:
    from genesis.observability.events import GenesisEventBus

logger = logging.getLogger(__name__)

EVENT_TYPE = "codex.helper_archive"
JOB_ID = "codex_helper_archive"
INTERVAL_S = 600
MODE_OFF = "off"
MODE_SHADOW = "shadow"
MODE_LIVE = "live"
DEFAULT_IDLE_HOURS = 6
_ENV_KILL_SWITCH = "GENESIS_CODEX_HELPER_ARCHIVE_DISABLED"
_CONFIG_PATH = codex_mcp_stop._CONFIG_PATH
# A server that stops answering must not hold the job's one running instance;
# the one-off archive of 48 chats on a live server took about 60 s.
_SERVER_BOUND_S = 120
# The inventory samples every 60 s; three intervals tolerates two missed samples.
_SAMPLE_MAX_AGE_S = 3 * codex_mcp_inventory.SAMPLE_INTERVAL_S
_FAILURE_CAP = 3
_CAPPED_CHATS_PER_SERVER = 2
_UNIDENTIFIED_RUNS = 3
# Measured: helper chains on a live install are at most 2 deep (15 of 2,250).
_MAX_CHAIN = 16
_WAITING_FLAGS = frozenset({"waitingOnApproval", "waitingOnUserInput"})
_METHOD_NOT_FOUND = -32601
_WARNED_ONCE: set[str] = set()


@dataclass(frozen=True)
class Settings:
    mode: str
    idle_hours: int


_OFF = Settings(MODE_OFF, DEFAULT_IDLE_HOURS)


def load_settings(path: Path | None = None) -> Settings:
    """The lever, re-read every run. A missing section (or file) is shadow; anything unreadable or invalid is off."""
    if os.environ.get(_ENV_KILL_SWITCH, "").strip().lower() not in ("", "0", "false", "no", "off"):
        return _OFF
    cfg_path = path or _CONFIG_PATH
    try:
        import yaml

        from genesis._config_overlay import merge_local_overlay

        raw = yaml.safe_load(cfg_path.read_text()) if cfg_path.exists() else {}
        # strict: a broken owner overlay raises into the handler below (off).
        raw = merge_local_overlay(raw or {}, cfg_path, strict=True)
    except Exception as exc:
        key = f"{cfg_path}:{type(exc).__name__}:{exc}"
        if key not in _WARNED_ONCE:
            _WARNED_ONCE.add(key)
            logger.warning(
                "Failed to load %s; codex_helper_archive is off", cfg_path, exc_info=True
            )
        return _OFF
    if not isinstance(raw, dict):
        return _OFF
    if "codex_helper_archive" not in raw:
        return Settings(MODE_SHADOW, DEFAULT_IDLE_HOURS)
    section = raw["codex_helper_archive"]
    if not isinstance(section, dict):
        return _OFF
    mode = section.get("mode")
    hours = section.get("idle_hours", DEFAULT_IDLE_HOURS)
    if (
        mode not in (MODE_OFF, MODE_SHADOW, MODE_LIVE)
        or isinstance(hours, bool)
        or not isinstance(hours, int)
        or hours < 1
    ):
        return _OFF
    return Settings(mode, hours)


@dataclass(frozen=True)
class Chat:
    id: str
    helper: bool
    status: str | None
    flags: tuple[str, ...] = ()
    updated_at: float | None = None
    parent: str | None = None
    path: str | None = None


def _chat(chat_id: str, result: object) -> Chat | None:
    """A ``thread/read`` result as a Chat, or None when it is not a readable thread with this id."""
    thread = result.get("thread") if isinstance(result, dict) else None
    if not isinstance(thread, dict) or thread.get("id") != chat_id:
        return None
    source = thread.get("source")
    status = thread.get("status")
    status_type = status.get("type") if isinstance(status, dict) else None
    flags = status.get("activeFlags") if isinstance(status, dict) else None
    updated = _seconds(thread.get("updatedAt"))
    parent = thread.get("parentThreadId")
    path = thread.get("path")
    return Chat(
        chat_id,
        isinstance(source, dict) and "subAgent" in source,
        status_type if isinstance(status_type, str) else None,
        tuple(str(flag) for flag in flags) if isinstance(flags, list) else (),
        updated,
        parent if isinstance(parent, str) and parent else None,
        path if isinstance(path, str) and path else None,
    )


def _seconds(value: object) -> float | None:
    """An epoch-seconds timestamp, or None for anything that is not a finite number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        seconds = float(value)
    except OverflowError:
        return None
    return seconds if math.isfinite(seconds) else None


def _short(text: str, limit: int = 500) -> str:
    """Text from the Codex server, bounded before it reaches a record.

    The server's error text and aiohttp's frame errors (which quote the frame, up to the 1 MiB
    message cap) are foreign; job health, events and log lines keep a loud, bounded prefix.
    """
    if len(text) <= limit:
        return text
    return f"{text[:limit]} <omitted: {len(text) - limit} more chars>"


@dataclass(frozen=True)
class FileInfo:
    place: str  # "sessions" or "archived_sessions"
    mtime: float


def _file_info(home: Path, paths: dict[str, str | None]) -> dict[str, FileInfo | None]:
    """Where each chat file is and when it was last written; None when it is not a readable regular file in either folder.

    The path comes from another process, so both sides are resolved before the containment test.
    """
    roots: dict[str, Path] = {}
    for place in ("sessions", "archived_sessions"):
        try:
            roots[place] = (home / place).resolve()
        except OSError:
            continue
    out: dict[str, FileInfo | None] = {}
    for chat_id, raw in paths.items():
        out[chat_id] = None
        if not raw or not os.path.isabs(raw):
            continue
        if not os.path.normpath(raw).startswith(str(home.absolute()) + os.sep) and not any(
            os.path.normpath(raw).startswith(str(root) + os.sep) for root in roots.values()
        ):
            continue
        try:
            resolved = Path(raw).resolve()
            place = next(
                (name for name, root in roots.items() if resolved.is_relative_to(root)), None
            )
            if place is None:
                continue
            info = resolved.stat()
            if stat.S_ISREG(info.st_mode) and os.access(resolved, os.R_OK):
                out[chat_id] = FileInfo(place, info.st_mtime)
        except (OSError, RuntimeError, ValueError):
            continue
    return out


@dataclass(frozen=True)
class Selection:
    targets: tuple[str, ...]
    woken: tuple[str, ...]
    blocked: str | None = None


def _chain(chat_id: str, chats: dict[str, Chat | None]) -> tuple[list[str], Chat | None]:
    """The ancestors above a chat, nearest first, and its main chat; None as the main chat when the chain does not end at a chat that is not a helper."""
    current = chats.get(chat_id)
    ancestors: list[str] = []
    seen = {chat_id}
    while current is not None and current.helper:
        parent = current.parent
        if parent is None or parent in seen or len(ancestors) >= _MAX_CHAIN:
            return ancestors, None
        ancestors.append(parent)
        seen.add(parent)
        current = chats.get(parent)
    return ancestors, current


def _old(chat: Chat, files: dict[str, FileInfo | None], now: float, idle_s: float) -> bool:
    info = files.get(chat.id)
    return (
        chat.status == "idle"
        and chat.updated_at is not None
        and now - chat.updated_at >= idle_s
        and info is not None
        and now - info.mtime >= idle_s
    )


def _quiet(main: Chat) -> bool:
    """A main chat that is not running a turn: unloaded, idle, or only waiting on the owner."""
    if main.status in ("notLoaded", "idle"):
        return True
    return (
        main.status == "active"
        and bool(main.flags)
        and all(flag in _WAITING_FLAGS for flag in main.flags)
    )


def select(
    loaded: dict[str, Chat | None],
    others: dict[str, Chat | None],
    files: dict[str, FileInfo | None],
    now: float,
    idle_s: float,
    capped: set[str] | frozenset[str] = frozenset(),
) -> Selection:
    """Which loaded helpers to archive, deepest then oldest first.

    ``loaded`` is every chat on the server's loaded list (None for one that could not be read);
    ``others`` holds the ancestors that are not loaded. A loaded chat that cannot be read, or a
    helper whose main chat cannot be found, blocks the whole server for the run: Codex archives
    subtrees by its own records, and a chat the job cannot place could sit below a target
    without having had its own check.
    """
    chats = {**others, **loaded}
    below: set[str] = set()
    depth: dict[str, int] = {}
    for chat_id, chat in loaded.items():
        if chat is None:
            return Selection((), (), f"loaded chat {chat_id} could not be read")
        ancestors, main = _chain(chat_id, chats)
        below.update(ancestors)
        depth[chat_id] = len(ancestors)
        if chat.helper and main is None:
            return Selection((), (), f"helper {chat_id} has no readable main chat")
    targets: list[str] = []
    woken: list[str] = []
    for chat_id, chat in loaded.items():
        if chat is None or not chat.helper:
            continue
        info = files.get(chat_id)
        if info is not None and info.place == "archived_sessions":
            woken.append(chat_id)
            continue
        if (
            chat_id in capped
            or chat_id in below
            or info is None
            or not _old(chat, files, now, idle_s)
        ):
            continue
        _, main = _chain(chat_id, chats)
        if main is not None and _quiet(main):
            targets.append(chat_id)
    targets.sort(key=lambda chat_id: (-depth[chat_id], loaded[chat_id].updated_at, chat_id))
    return Selection(tuple(targets), tuple(sorted(woken)))


class _Rpc(codex_mcp_inventory._ThreadInventory):
    """The inventory's client, plus a request that returns an error reply instead of raising."""

    async def request(self, method: str, params: dict) -> dict:
        self.sequence += 1
        await self.ws.send_json({"id": self.sequence, "method": method, "params": params})
        while True:
            reply = await self.ws.receive_json()
            if (
                isinstance(reply, dict)
                and reply.get("id") == self.sequence
                and "method" not in reply
            ):
                return reply

    async def read(self, chat_id: str) -> Chat | None:
        reply = await self.request("thread/read", {"threadId": chat_id, "includeTurns": False})
        return _chat(chat_id, reply.get("result"))


@dataclass
class _State:
    """Everything the job remembers between runs, in memory only (a Genesis restart clears it)."""

    mode: str | None = None
    recorded: dict[tuple, tuple] = field(default_factory=dict)
    failures: dict[tuple, dict[str, int]] = field(default_factory=dict)
    capped: dict[tuple, set[str]] = field(default_factory=dict)
    unsupported: set[tuple] = field(default_factory=set)
    unidentified: dict[str, int] = field(default_factory=dict)

    def forget_ended(self) -> None:
        """Drop what is remembered about servers whose process has ended (or a previous boot).

        A server that is merely unreachable for a run keeps its skips, so a capped chat or an
        unsupported server stays left alone until the Genesis server restarts.
        """
        known = set(self.recorded) | set(self.failures) | set(self.capped) | self.unsupported
        ended = {identity for identity in known if not _alive(identity)}
        for table in (self.recorded, self.failures, self.capped):
            for identity in ended & set(table):
                del table[identity]
        self.unsupported -= ended


def _alive(identity: tuple) -> bool:
    """False only on evidence the server's process ended: its pid is gone, reused, or a reboot.

    A ``/proc`` read that fails is not that evidence, so the skips are kept.
    """
    stat = codex_mcp_stop.proc_io.probe_stat(identity[1])
    if stat == codex_mcp_stop.proc_io.GONE:
        return False
    if isinstance(stat, str):
        return True
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return True
    return (boot, identity[1], stat.starttime) == identity


_STATE = _State()
_BUSY = object()


def _servers() -> list[tuple[Path, Path]]:
    """(control socket, Codex home) for each server the job reads."""
    sock = codex_mcp_inventory._control_socket()
    return [(sock, sock.parents[1])]


def _fresh(sampled_at: str, now: float) -> bool:
    try:
        return now - datetime.fromisoformat(sampled_at).timestamp() <= _SAMPLE_MAX_AGE_S
    except (TypeError, ValueError):
        return False


async def _identify(ws: aiohttp.ClientWebSocketResponse, now: float):
    """The socket peer's (boot id, pid, start time) when it is the app-server the process scan found.

    Uses the inventory's last sample when it is fresh and names this peer; otherwise one scan
    under the inventory's one-scan guard, and ``_BUSY`` when a scan is already running. The
    peer's own identity read never goes through that guard, so it cannot fail the next sample.
    """
    peer = ws.get_extra_info("socket")
    if peer is None:
        return None
    pid, uid, _gid = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    if uid != os.geteuid():
        return None
    try:
        identity = await asyncio.to_thread(codex_mcp_inventory._current_identity, pid)
    except (OSError, ValueError):
        return None
    sample = codex_mcp_inventory.latest()
    if sample is not None and sample.daemon == identity and _fresh(sample.sampled_at, now):
        return identity
    pending = codex_mcp_inventory._process_read
    if pending is not None and not pending.done():  # the inventory's own scan is running
        return _BUSY
    scan = await codex_mcp_inventory._read_process_data(codex_mcp_stop.scan)
    return identity if scan.app_server_starttimes.get(pid) == identity[2] else None


async def _read_ancestors(rpc: _Rpc, reads: dict[str, Chat | None], start: list[str]) -> None:
    """Read every ancestor of ``start`` that has not been read yet."""
    frontier = {
        chat.parent
        for chat_id in start
        if (chat := reads.get(chat_id)) is not None and chat.parent and chat.parent not in reads
    }
    for _ in range(_MAX_CHAIN):
        if not frontier:
            return
        found: set[str] = set()
        for chat_id in sorted(frontier):
            chat = await rpc.read(chat_id)
            reads[chat_id] = chat
            if chat is not None and chat.parent and chat.parent not in reads:
                found.add(chat.parent)
        frontier = found


def _split(ids: frozenset[str], reads: dict[str, Chat | None]):
    loaded = {chat_id: reads.get(chat_id) for chat_id in ids}
    others = {chat_id: chat for chat_id, chat in reads.items() if chat_id not in ids}
    return loaded, others


async def _observe(db, identity: tuple, subject: str, content: str) -> None:
    """One observation per (server, subject), written once."""
    if db is None:
        logger.warning("Codex helper archive: no database for the observation: %s", content)
        return
    from genesis.db.crud import observations

    boot, pid, start = identity
    digest = hashlib.sha256(f"{EVENT_TYPE}:{boot}:{pid}:{start}:{subject}".encode()).hexdigest()
    try:
        await observations.create(
            db,
            id=str(uuid.uuid4()),
            source=JOB_ID,
            type="infrastructure_alert",
            content=content,
            priority="medium",
            created_at=datetime.now(UTC).isoformat(),
            content_hash=digest,
            skip_if_duplicate=True,
        )
    except Exception:
        logger.warning(
            "Codex helper archive: could not record the observation: %s", content, exc_info=True
        )


async def _failed(db, identity: tuple, chat_id: str, sock: Path) -> None:
    """Count one failed archive of a chat; cap it at three, and the server at two capped chats."""
    counts = _STATE.failures.setdefault(identity, {})
    counts[chat_id] = counts.get(chat_id, 0) + 1
    if counts[chat_id] != _FAILURE_CAP:
        return
    capped = _STATE.capped.setdefault(identity, set())
    capped.add(chat_id)
    if len(capped) < _CAPPED_CHATS_PER_SERVER:
        await _observe(
            db,
            identity,
            chat_id,
            f"Codex helper chat {chat_id} on {sock} could not be archived in {_FAILURE_CAP} runs in a row; "
            "it is skipped until the Genesis server restarts.",
        )
    else:
        _STATE.unsupported.add(identity)
        await _observe(
            db,
            identity,
            "server",
            f"The Codex server on {sock} refused to archive {len(capped)} helper chats three runs each; "
            "the archive job leaves it alone until the Genesis server restarts.",
        )


async def _work(rpc, identity, home, sock, settings, record, db, now) -> None:
    idle_s = settings.idle_hours * 3600
    ids = await rpc.loaded()
    reads: dict[str, Chat | None] = {}
    for chat_id in sorted(ids):
        reads[chat_id] = await rpc.read(chat_id)
    await _read_ancestors(rpc, reads, sorted(ids))
    files = await asyncio.to_thread(
        _file_info,
        home,
        {chat_id: chat.path for chat_id in ids if (chat := reads[chat_id]) is not None},
    )
    capped = _STATE.capped.get(identity, set())
    picked = select(*_split(ids, reads), files, now(), idle_s, capped)
    record["woken"] = list(picked.woken)
    record["blocked"] = picked.blocked
    if settings.mode != MODE_LIVE or picked.blocked:
        record["would_archive"] = list(picked.targets)
        return
    record["sent"] = []
    record["archived"] = []
    record["skipped_at_recheck"] = 0
    for target in picked.targets:
        # Check again just before the call: what is loaded now, the target and its chain.
        ids = await rpc.loaded()
        new = sorted(chat_id for chat_id in ids if chat_id not in reads)
        for chat_id in new:
            reads[chat_id] = await rpc.read(chat_id)
        ancestors, _ = _chain(target, reads)
        for chat_id in ancestors:
            reads[chat_id] = await rpc.read(chat_id)
        await _read_ancestors(rpc, reads, new)
        files.update(
            await asyncio.to_thread(
                _file_info,
                home,
                {
                    chat_id: chat.path if (chat := reads.get(chat_id)) else None
                    for chat_id in [*new, target]
                },
            )
        )
        reads[target] = await rpc.read(target)
        fresh = select(*_split(ids, reads), files, now(), idle_s, capped)
        if fresh.blocked:
            record["blocked"] = fresh.blocked
            return
        if target not in fresh.targets:
            record["skipped_at_recheck"] += 1
            continue
        # Written before the call, so a run cut short inside it still names the chat.
        record["sent"].append(target)
        reply = await rpc.request("thread/archive", {"threadId": target})
        gone = target not in await rpc.loaded()
        if gone:
            record["archived"].append(target)
        error = reply.get("error")
        if error is None and reply.get("result") == {} and gone:
            _STATE.failures.get(identity, {}).pop(target, None)
            continue
        if isinstance(error, dict) and error.get("code") == _METHOD_NOT_FOUND:
            _STATE.unsupported.add(identity)
            record["unsupported"] = "thread/archive: method not found"
            return
        detail = error.get("message") if isinstance(error, dict) else None
        reason = (
            str(detail)
            if detail
            else ("reply " + str(reply.get("result")) if gone else "still loaded after archive")
        )
        record["failure"] = f"{target}: {_short(reason)}"
        if not gone:
            await _failed(db, identity, target, sock)
        return


async def _emit(bus, sock: Path, identity: tuple, mode: str, record: dict) -> None:
    """One event per run that archived, failed, or found a set different from the last one recorded."""
    if bus is None or not record:
        return
    key = (
        mode,
        tuple(record.get("would_archive", ())),
        tuple(record.get("woken", ())),
        record.get("blocked"),
    )
    acted = record.get("sent") or record.get("failure") or record.get("unsupported")
    if _STATE.recorded.get(identity) == key and not acted:
        return
    _STATE.recorded[identity] = key
    boot, pid, start = identity
    if "archived" in record:
        message = f"Codex helper archive: archived {len(record['archived'])} helper chat(s)"
    else:
        message = f"Codex helper archive ({mode}): would archive {len(record.get('would_archive', ()))} helper chat(s)"
    try:
        await bus.emit(
            Subsystem.HEALTH,
            Severity.INFO,
            EVENT_TYPE,
            message,
            mode=mode,
            server={"boot_id": boot, "pid": pid, "start_time": start, "socket": str(sock)},
            **record,
        )
    except Exception:
        # The event is the undo record; keep the ids in the log if it cannot be written.
        logger.warning(
            "Codex helper archive: event not recorded: %s %s", message, record, exc_info=True
        )


@dataclass
class _ServerResult:
    identity: tuple | None = None
    failure: str | None = None


async def _archive_server(
    bus, db, sock: Path, home: Path, settings: Settings, now
) -> _ServerResult:
    result = _ServerResult()
    record: dict = {}
    try:
        async with asyncio.timeout(_SERVER_BOUND_S):
            async with codex_mcp_inventory._inventory_socket(sock) as ws:
                identity = await _identify(ws, time.time())
                if identity is _BUSY or identity is None:
                    # A run skipped because the inventory's scan is running counts too, so a
                    # scan that never finishes shows up in job health rather than staying green.
                    runs = _STATE.unidentified.get(str(sock), 0) + 1
                    _STATE.unidentified[str(sock)] = runs
                    if runs >= _UNIDENTIFIED_RUNS:
                        why = (
                            "the process scan stayed busy"
                            if identity is _BUSY
                            else "no scanned app-server matched"
                        )
                        result.failure = f"the Codex server on {sock} could not be identified in {runs} runs in a row ({why})"
                    return result
                _STATE.unidentified.pop(str(sock), None)
                result.identity = identity
                if identity in _STATE.unsupported:
                    return result
                rpc = _Rpc(ws)
                await rpc.call(
                    "initialize",
                    {
                        # Codex treats this backend client as non-originating, as for the inventory.
                        "clientInfo": {"name": "codex-backend", "version": "1"},
                        "capabilities": {"experimentalApi": True},
                    },
                )
                await ws.send_json({"method": "initialized"})
                await _work(rpc, identity, home, sock, settings, record, db, now)
    except aiohttp.ClientConnectorError:
        return result  # nothing listens on the socket: no Codex server, nothing to do
    except TimeoutError:
        result.failure = f"the exchange with {sock} took longer than {_SERVER_BOUND_S} s; the rest waits for the next run"
    except (
        aiohttp.ClientError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        OverflowError,
        RecursionError,
    ) as exc:
        # What the server sends, however malformed, is the server's failure, not a Genesis defect.
        result.failure = (
            f"the exchange with {sock} failed: {type(exc).__name__}: {_short(str(exc))}"
        )
    finally:
        if result.identity is not None:
            if result.failure and "failure" not in record:
                record["failure"] = result.failure
            if record.get("sent"):
                # A second copy of the undo ids: the event bus can drop an event when its queue is full.
                logger.info(
                    "Codex helper archive on %s: sent %s, archived %s",
                    sock,
                    record["sent"],
                    record.get("archived"),
                )
            await _emit(bus, sock, result.identity, settings.mode, record)
    return result


async def run(
    bus: GenesisEventBus | None, db=None, *, now: Callable[[], float] = time.time
) -> str | None:
    """One run of the job. Returns a failure text for job health, or None."""
    settings = await asyncio.to_thread(load_settings)
    if settings.mode != _STATE.mode:
        _STATE.recorded.clear()
        _STATE.mode = settings.mode
    if settings.mode == MODE_OFF:
        return None
    failures: list[str] = []
    for sock, home in _servers():
        result = await _archive_server(bus, db, sock, home, settings, now)
        if result.failure:
            failures.append(result.failure)
    await asyncio.to_thread(_STATE.forget_ended)
    return "; ".join(failures) or None
