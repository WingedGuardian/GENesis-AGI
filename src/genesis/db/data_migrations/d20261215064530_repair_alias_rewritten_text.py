"""Repair memory text the old alias rule rewrote (the #5479 follow-on).

Until #5479, every memory save rewrote each alias in its text, inside paths and
identifiers too (``~/.genesis/cc-tmp`` became ``~/.genesis/Claude Code-tmp``).
This migration puts back each token whose original spelling the planner
(``memory/alias_repair.py``) proves, with exactly the rows and the planning the
read-only dry run uses (``memory/alias_repair_rows.py``). A token that is not
proven stays as it is. The targets are what ``MemoryStore.store`` wrote through
the old rule: memory text (``memory_fts``) and its Qdrant point. A pending
embedding is never rewritten (PC-13): the embedding recovery worker publishes
the text it read when it fetched the row, so a repaired pending copy could still
be published as the old text after completion. The repair waits for the worker
instead.

Order of an attempt (plan ``memory-alias-text-repair``, revision 2):

1. The cutoff and the arrival (``fix_dates``). The cutoff is when the fix reached
   disk at the earliest; only rows written before it are candidates. The arrival
   is when the fix had surely arrived (PC-13 (b)). Both are computed once and
   stored with the reason in ``<backups>/alias-text-repair-state.json`` (0600),
   and every later attempt reuses them: the HEAD reflog that may date them ages
   out of git's trust window, so a deferral past that must not lose them. With no
   cutoff nothing is repaired and the migration completes, saying why; a record
   that cannot be read now (``CutoffUnreadable``) defers to the next boot instead.
   Only a missing state file reads as no state; any other read error defers, and
   a valid stored cutoff is kept (PC-16).
2. B3: while any memory MCP server that started before the arrival is alive (it
   may still run the old rule), raise ``MigrationDependencyUnavailable``; the
   runner retries at the next boot (PC-9: a server started after the fix arrived
   runs fixed code, whatever genesis-server's own start). Read from
   ``/proc/stat`` (boot time) and each process's ``stat`` and ``cmdline`` only;
   a start that cannot be placed counts as before the arrival. Any deferral, of
   any cause, older than 7 days raises a health observation (PC-11), which
   ``verify`` resolves once it passes. PC-16: "before" means before the arrival
   plus 1 s (the reflog's resolution); a ``--server`` value that cannot be read
   counts as memory; and the attempt defers while ``/proc`` hides processes
   (``hidepid`` other than 0/off, or ``subset``, read from ``/proc/self/mountinfo``)
   or a live process's ``cmdline`` cannot be read. Accepted residual (PC-16): a
   server started inside a reverted interval (the fix, a revert, its start, the
   fix again) is not caught, because the arrival is the first move onto the fix;
   it can only write garbled duplicates of text the repair fixes.
3. Plan every row (read only). While any memory the plan would change, or any
   backed-up memory, has a pending embedding not yet embedded, raise
   ``MigrationDependencyUnavailable`` (PC-13 (a)); each chunk checks again
   before its backup, and ``verify`` before it passes. Steps 1 to 3 decide in
   ``readiness``, one read-only check the dry run calls too, after planning.
4. Reconcile (``_reconcile``): a backed-up point out of step with its text is
   put back in step (a repaired text whose point shows the old text; a point an
   unfinished attempt wrote ahead of its text, or whose vector alone it wrote).
   It runs on every path with backups, the early returns included (PC-16).
5. Work in chunks of 100 memories (S5). For each chunk:
   - B1: append a row per copy to be changed (memory id, store, old text, the
     point's old payload ``content`` and old vector) to this attempt's own
     backup file, ``<backups>/alias-text-repair-<ts>-<attempt>.jsonl`` (0600),
     and fsync it before any write. No earlier attempt's file is rewritten;
     ``scripts/revert_alias_text_repair.py`` restores each copy's earliest
     recorded state.
   - B2 phase 1, with no SQLite write lock: embed the new text exactly as
     ``MemoryStore.store`` does (``EmbeddingProvider.enrich`` with the point's
     own type and tags), then ``update_vectors`` and ``set_payload`` (content
     only) on points that already exist. Never an upsert, so a text-index-only
     memory gains no point and the point's other fields survive. A memory with
     an open delete tombstone is skipped, and so is one whose payload content
     is neither the text being replaced nor its repair (N6).
   - B2 phase 2: SQLite writes guarded ``WHERE content = <old text>``, so a copy
     changed meanwhile is skipped and counted; committed in small batches with
     a pause so live writers get the lock. Then the anchors of each repaired
     memory are recorded from the new text (``record_anchors``, as
     ``MemoryStore.store`` does). No anchor is removed: the anchor patterns
     cannot match the garbled form, whose canonical name holds a space (PC-10).
   - Only then is an ``applied`` marker appended for the chunk; ``verify`` judges
     a copy only once its chunk applied. A point is looked for in the labelled
     collection, then in the other memory collection.

Memory stays bounded: Qdrant points and vectors are read per chunk,
and ``verify()`` reads the backup line by line without its vectors.

Idempotent: a restored token is no longer a candidate, so a re-run plans only
what is left. ``verify()`` reads both stores for every backed-up copy.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sqlite3
import time
import uuid
from collections import Counter, defaultdict
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path

from genesis.db.connection import MIGRATION_BUSY_TIMEOUT_MS, connect_sqlite_rw
from genesis.db.data_migrations._util import MigrationDependencyUnavailable
from genesis.db.integrity import ro_uri
from genesis.env import genesis_db_path
from genesis.memory import alias_repair_rows
from genesis.memory.alias_repair import CutoffUnreadable, GitReadError, fix_dates, spellings
from genesis.qdrant.collections import get_client
from genesis.util.atomic import atomic_write_text

logger = logging.getLogger(__name__)

requires_operator = False

MIGRATION_ID = "d20261215064530"
_CHUNK = 100  # memories per chunk (S5)
# SQLite pacing, as the topic seed does it: commit every _BATCH writes or
# _BATCH_SECONDS, then pause _PAUSE_S so a live writer's 5 s busy timeout is never reached.
_BATCH = 100
_BATCH_SECONDS = 0.5
_PAUSE_S = 0.25
_REPORT_DEFERRAL_AFTER = timedelta(days=7)
_EMBED_ATTEMPTS = 3
_EMBED_RETRY_DELAY_S = 2.0
#: The client library's default request timeout is 5 s; under disk pressure a
#: point write measured 5-10 s (2026-12-16), and an attempt makes ~2,800 writes
#: (PC-20). A timed-out write is retried: it sets the same values again.
_QDRANT_TIMEOUT_S = 60
_QDRANT_WRITE_ATTEMPTS = 3
_QDRANT_RETRY_DELAY_S = 2.0
_STATE_NAME = "alias-text-repair-state.json"
_BACKUP_RE = re.compile(r"alias-text-repair-(\d{8}T\d{6}Z)-(\d+)\.jsonl")
_PROC = Path("/proc")
#: Tests inject a loop-agnostic fake; production builds a provider per attempt.
_PROVIDER = None


def _now() -> datetime:
    return datetime.now(UTC)


def _backup_dir() -> Path:
    from genesis.env import genesis_home

    return genesis_home() / "backups"


def _repo() -> Path:
    from genesis.env import repo_root

    return repo_root()


def _planning_inputs(repo: Path, aliases: dict[str, str]) -> tuple[list[str], ...]:
    from genesis.env import claude_home, genesis_home

    return alias_repair_rows.planning_inputs(repo, aliases, [genesis_home(), claude_home()])


def _record_anchors(items: list[tuple[str, str]], db_path: str) -> None:
    """Record the anchors of each repaired memory, as ``MemoryStore.store`` does."""
    from genesis.memory.entity_anchors import record_anchors

    async def run() -> None:
        for memory_id, text in items:
            await record_anchors(memory_id, text, db_path=db_path)

    asyncio.run(run())


# ── state: the cutoff, kept across attempts ────────────────────────────────────


def _write_private(path: Path, text: str) -> None:
    """``text`` at ``path``, owner-only, fsynced, replaced in one rename. A write
    the disk cuts short raises before the rename (the buffered writer retries a
    short write), so the previous state stays whole; the temp file is removed."""
    atomic_write_text(path, text, encoding="utf-8", mode=0o600)
    _fsync_dir(path.parent)


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _read_state() -> dict:
    """The saved state, ``{}`` only when there is no file; a file that cannot be
    read or is not a JSON object defers rather than lose its cutoff (PC-16)."""
    try:
        data = json.loads((_backup_dir() / _STATE_NAME).read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise MigrationDependencyUnavailable(f"state file unreadable: {exc}") from exc
    if not isinstance(data, dict):
        raise MigrationDependencyUnavailable("state file unreadable: not a JSON object")
    return data


def _boot_state() -> dict:
    """``_read_state`` for boot (migrate, verify), which also reports an unreadable
    file at once. The dry run calls ``_read_state`` and writes nothing."""
    try:
        return _read_state()
    except MigrationDependencyUnavailable as exc:
        _report_unreadable_state(str(exc))
        raise


def _report_unreadable_state(reason: str) -> None:
    """A state file that cannot be read or written holds the deferral's own start
    time, so the 7-day observation could never fire: report it at once
    (deduplicated)."""
    from genesis.db.crud.observations import create_sync_status

    status = create_sync_status(
        str(genesis_db_path()),
        source="data_migration",
        type="init_degradation",
        category="infrastructure",
        priority="high",
        content=(
            f"Data migration {MIGRATION_ID} (alias-text repair) is deferring: its state "
            f"file {_backup_dir() / _STATE_NAME} cannot be read or written ({reason}). It holds the "
            "saved fix cutoff, so the repair waits rather than lose it."
        ),
        content_hash=f"{MIGRATION_ID}:state-unreadable",
    )
    if status == "failed":
        logger.warning("%s: the unreadable-state observation could not be written", MIGRATION_ID)


def _save_state(state: dict) -> None:
    _write_private(_backup_dir() / _STATE_NAME, json.dumps(state, sort_keys=True))


def _stored_time(state: dict, key: str) -> datetime | None:
    stored = state.get(key)
    try:
        moment = datetime.fromisoformat(stored) if isinstance(stored, str) else None
    except ValueError:
        moment = None
    return moment if moment is not None and moment.tzinfo is not None else None


def _dates(
    state: dict, ro: sqlite3.Connection, save: bool = True, repo: Path | None = None
) -> tuple[datetime | None, str, datetime | None]:
    """The stored cutoff and arrival, or, the first time, ``fix_dates``' answer,
    stored. A stored pair that is not two offset-aware times is ignored (and
    recomputed). A record ``fix_dates`` cannot read now defers the attempt rather
    than giving no cutoff, which would complete the migration with nothing repaired.
    A valid stored cutoff is kept (PC-16): only the arrival is computed again, and
    the time of that computation stands in for one it cannot find (the fix is on
    disk now). The dry run passes ``save=False``."""
    kept, arrival = _stored_time(state, "cutoff"), _stored_time(state, "arrival")
    if kept is not None and arrival is not None:
        return kept, str(state.get("cutoff_reason", "")), arrival
    if "cutoff" in state:
        logger.warning(
            "%s: stored cutoff %r / arrival %r are not offset-aware times; recomputing",
            MIGRATION_ID,
            state.get("cutoff"),
            state.get("arrival"),
        )
    try:
        cutoff, why, arrival = fix_dates(ro, repo or _repo())
    except CutoffUnreadable as exc:
        raise MigrationDependencyUnavailable(f"cutoff unreadable now: {exc}") from exc
    if kept is not None:  # never replaced by a recomputed answer
        cutoff, why, arrival = kept, str(state.get("cutoff_reason", "")), arrival or _now()
    if cutoff is not None:
        state.update(
            cutoff=cutoff.isoformat(),
            arrival=arrival.isoformat(),
            cutoff_reason=why,
            computed_at=_now().isoformat(),
        )
        if save:
            _save_state(state)
    return cutoff, why, arrival


# ── B3: memory servers that may still run the old rule ────────────────────────


def _proc_hidden() -> str | None:
    """The ``/proc`` mount option that hides processes from this scan (``hidepid``
    other than 0/off, or ``subset``), or None. The last mount on ``/proc`` is the
    one in effect. A mount table that cannot be read is logged, not a deferral."""
    try:
        lines = (_PROC / "self" / "mountinfo").read_text().splitlines()
    except OSError as exc:
        logger.warning("%s: /proc mount options unreadable (%s)", MIGRATION_ID, exc)
        return None
    options = []
    for mount, _, fs in (line.partition(" - ") for line in lines):
        if mount.split()[4:5] == [str(_PROC)] and fs.split()[:1] == ["proc"]:
            options = ",".join(mount.split()[5:6] + fs.split()[2:3]).split(",")
    hiding = [o for o in options if o.startswith(("hidepid=", "subset="))]
    hiding = [o for o in hiding if o not in ("hidepid=0", "hidepid=off")]
    return f"/proc is mounted with {hiding[0]}" if hiding else None


def _pre_fix_servers(arrival: datetime) -> tuple[int, str | None]:
    """Live memory MCP servers that started before the fix's ``arrival`` (or whose
    start cannot be placed). Not the row cutoff, a lower bound: a server started
    between it and the arrival may run the old rule (PC-13 (b)). Reads
    ``/proc/stat`` and each process's ``stat`` and ``cmdline`` only, never its
    environment. Second, why the process table is incomplete, or None (PC-16)."""
    from genesis.memory.graph_telemetry import mcp_server_name
    from genesis.runtime.init.process_reaper import proc_starttime_ticks

    hidden = _proc_hidden()
    boot = None
    try:
        for line in (_PROC / "stat").read_text().splitlines():
            if line.startswith("btime "):
                boot = float(line.split()[1])
    except (OSError, ValueError, IndexError):
        boot = None
    hz = os.sysconf("SC_CLK_TCK")
    count = 0
    try:
        pids = [int(p.name) for p in _PROC.iterdir() if p.name.isdigit()]
    except OSError as exc:
        return 0, f"cannot list processes: {exc}"
    for pid in pids:
        try:
            raw = (_PROC / str(pid) / "cmdline").read_bytes()
        except (FileNotFoundError, ProcessLookupError):
            continue  # gone
        except OSError as exc:
            hidden = hidden or f"cmdline of pid {pid} unreadable: {exc}"
            continue
        argv = [a.decode("utf-8", "replace") for a in raw.split(b"\0") if a]
        if mcp_server_name(argv) not in ("memory", ""):
            continue
        ticks = proc_starttime_ticks(pid, _PROC)
        if ticks is None and not (_PROC / str(pid)).exists():
            continue  # exited mid-scan
        if boot is None or ticks is None or boot + ticks / hz < arrival.timestamp() + 1:
            count += 1
    return count, hidden


def _note_deferral(state: dict, db_path: Path, reason: str) -> None:
    """Record when the waiting began; once it is older than a week, whatever the
    cause (PC-11), raise one health observation (deduplicated while unresolved)."""
    first = _stored_time(state, "first_deferred_at")  # None: absent, or not an aware time
    if first is None:
        state["first_deferred_at"] = _now().isoformat()
        try:
            _save_state(state)
        except OSError as exc:  # the deferral still stands; the wait cannot be timed
            _report_unreadable_state(str(exc))
        return
    waited = _now() - first
    if waited < _REPORT_DEFERRAL_AFTER:
        return
    from genesis.db.crud.observations import create_sync_status

    status = create_sync_status(
        str(db_path),
        source="data_migration",
        type="init_degradation",
        category="infrastructure",
        priority="high",
        content=(
            f"Data migration {MIGRATION_ID} (alias-text repair) has been deferring for "
            f"{waited.days} days; the latest reason: {reason}. Pre-fix memory servers end "
            "with the Claude Code sessions started before the alias fix; a pending "
            "embedding ends when the recovery worker embeds it."
        ),
        content_hash=f"{MIGRATION_ID}:deferred",
    )
    if status == "failed":
        logger.warning("%s: the long-deferral observation could not be written", MIGRATION_ID)


# ── Qdrant ──────────────────────────────────────────────────────────────────────

#: Each memory collection's sibling: ``memory_fts.collection`` labels are not
#: reliable for historical rows (``db/crud/memory.py``), so a point not found in
#: the labelled collection is looked for in the other one.
_OTHER = {"episodic_memory": "knowledge_base", "knowledge_base": "episodic_memory"}


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


# Qdrant connection/HTTP errors — only genuine unavailability defers (#5914);
# programming errors (TypeError, AttributeError, etc.) propagate unchanged.
_QDRANT_ERRORS: tuple[type[Exception], ...] = (ConnectionError, TimeoutError, OSError)
try:
    from qdrant_client.http.exceptions import (
        ResponseHandlingException,
        UnexpectedResponse,
    )

    _QDRANT_ERRORS += (UnexpectedResponse, ResponseHandlingException)
except ImportError:  # pragma: no cover — safety for minimal installs
    pass
try:
    import httpx

    _QDRANT_ERRORS += (httpx.HTTPError,)
except ImportError:  # pragma: no cover — safety for minimal installs
    pass


def _client():
    try:
        return get_client(timeout=_QDRANT_TIMEOUT_S)
    except _QDRANT_ERRORS as exc:
        raise MigrationDependencyUnavailable(f"Qdrant unreachable: {exc}") from exc


def _retrieve(client, collection: str, ids: list[str], keys, vectors: bool) -> dict:
    out: dict = {}
    try:
        for batch in alias_repair_rows.chunks([i for i in ids if _is_uuid(i)], 256):
            for point in client.retrieve(
                collection_name=collection, ids=batch, with_payload=keys, with_vectors=vectors
            ):
                out[str(point.id)] = point
    except Exception as exc:  # noqa: BLE001
        raise MigrationDependencyUnavailable(f"Qdrant read failed: {exc}") from exc
    return out


def _find_points(client, by_collection: dict[str, list[str]], keys, vectors: bool) -> dict:
    """``{memory id: (collection, point)}`` for the points that exist, each looked
    for in its labelled collection, then in the other memory collection (N-1)."""
    found: dict = {}
    for collection, ids in by_collection.items():
        for mid, point in _retrieve(client, collection, ids, keys, vectors).items():
            found[mid] = (collection, point)
    missing: dict[str, list[str]] = defaultdict(list)
    for collection, ids in by_collection.items():
        if collection in _OTHER:
            missing[_OTHER[collection]] += [i for i in ids if i not in found]
    for collection, ids in missing.items():
        for mid, point in _retrieve(client, collection, ids, keys, vectors).items():
            found.setdefault(mid, (collection, point))
    return found


def _embed(texts: list[str]) -> list:
    """Vectors for ``texts`` from a migration-local provider (the store's own class
    and configuration), on one event loop per attempt; a provider still down after
    ``_EMBED_ATTEMPTS`` raises ``MigrationDependencyUnavailable``."""
    from genesis.db.data_migrations.stale_embedding_repair import _aclose_provider
    from genesis.memory.embeddings import EmbeddingProvider, EmbeddingUnavailableError

    async def run() -> list:
        provider = _PROVIDER or EmbeddingProvider()
        try:
            return [await provider.embed(t) for t in texts]
        finally:
            if _PROVIDER is None:
                await _aclose_provider(provider)

    for attempt in range(1, _EMBED_ATTEMPTS + 1):
        try:
            return asyncio.run(run())
        except EmbeddingUnavailableError as exc:
            if attempt == _EMBED_ATTEMPTS:
                raise MigrationDependencyUnavailable(f"embedder unavailable: {exc}") from exc
            time.sleep(_EMBED_RETRY_DELAY_S * attempt)
    return []  # unreachable


def _embed_new(items: list[tuple[str, str, str, dict]]) -> list:
    """Vectors for ``(collection, memory id, new text, payload)`` items, embedded as
    ``MemoryStore.store`` embeds (``enrich`` with the point's own type and tags)."""
    from genesis.memory.embeddings import EmbeddingProvider

    return _embed(
        [
            EmbeddingProvider.enrich(
                new,
                str(
                    payload.get("memory_type")
                    or ("knowledge" if collection == "knowledge_base" else "episodic")
                ),
                list(payload.get("tags") or []),
            )
            for collection, _, new, payload in items
        ]
    )


def _write_point(client, collection: str, mid: str, vector, content) -> bool:
    """Update an existing point's vector and payload ``content`` (never an upsert).
    False when the point is gone (deleted meanwhile, N-3). A failed write is tried
    again up to ``_QDRANT_WRITE_ATTEMPTS`` times, the same values each time (PC-20);
    the "is it gone?" probe after a failure is itself retried, since a Qdrant slow
    enough to time out a write may time out the probe too. After the last attempt a
    failure raises ``MigrationDependencyUnavailable``."""
    from qdrant_client.models import PointVectors

    for attempt in range(1, _QDRANT_WRITE_ATTEMPTS + 1):
        try:
            client.update_vectors(
                collection_name=collection, points=[PointVectors(id=mid, vector=vector)]
            )
            client.set_payload(
                collection_name=collection, payload={"content": content}, points=[mid]
            )
            return True
        except Exception as exc:  # noqa: BLE001
            try:
                gone = not _retrieve(client, collection, [mid], ["content"], False)
            except MigrationDependencyUnavailable:
                if attempt == _QDRANT_WRITE_ATTEMPTS:
                    raise
                gone = False  # unknown: retry the write
            if gone:
                return False
            if attempt == _QDRANT_WRITE_ATTEMPTS:
                raise MigrationDependencyUnavailable(f"Qdrant write failed: {exc}") from exc
            logger.warning(
                "%s: Qdrant write for %s failed (attempt %d of %d): %s",
                MIGRATION_ID, mid, attempt, _QDRANT_WRITE_ATTEMPTS, exc,
            )
            time.sleep(_QDRANT_RETRY_DELAY_S * attempt)
    return True  # unreachable


# ── B1: the per-attempt backup ────────────────────────────────────────────────


def _open_append(path: Path):
    return open(path, "a", encoding="utf-8")  # noqa: SIM115 - closed by the caller's with


class _Backup:
    """This attempt's own append-only file; created on first use, never reused.
    Data lines hold one copy each; a marker line ``{"applied": [...]}`` follows a
    chunk whose writes ran, naming the memories ``verify`` should judge."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.path: Path | None = None
        self.attempt = 0

    def _create(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        taken = [
            int(m.group(2)) for p in self.directory.iterdir() if (m := _BACKUP_RE.fullmatch(p.name))
        ]
        self.attempt = max(taken, default=0) + 1
        stamp = _now().strftime("%Y%m%dT%H%M%SZ")
        path = self.directory / f"alias-text-repair-{stamp}-{self.attempt}.jsonl"
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        _fsync_dir(self.directory)
        self.path = path

    def _write(self, lines: list[dict]) -> None:
        """Every line, complete and fsynced, or an exception: a buffered write
        retries a short write and raises when the disk refuses the rest."""
        if self.path is None:
            self._create()
        at = _now().isoformat()
        text = "".join(
            json.dumps({"attempt": self.attempt, "at": at, **line}, sort_keys=True) + "\n"
            for line in lines
        )
        with _open_append(self.path) as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())

    def append(self, rows: list[dict]) -> None:
        if rows:
            self._write(rows)

    def mark_applied(self, memory_ids: set[str]) -> None:
        if memory_ids and self.path is not None:
            self._write([{"applied": sorted(memory_ids)}])


def iter_backup(path: Path) -> Iterator[dict]:
    """Every line of one backup file. An unreadable FINAL line is an append that did
    not finish, whose chunk then wrote nothing, and is skipped; an unreadable line
    anywhere else raises ``ValueError``."""
    held: tuple[int, str] | None = None
    with path.open(encoding="utf-8", errors="replace") as fh:
        for n, line in enumerate(fh, 1):
            if held is not None and held[1].strip():
                yield _parse(path, *held)
            held = (n, line)
    if held is not None and held[1].strip():
        try:
            yield json.loads(held[1])
        except ValueError:
            logger.warning("%s: %s line %d is torn; skipped", MIGRATION_ID, path.name, held[0])


def _parse(path: Path, n: int, line: str) -> dict:
    try:
        return json.loads(line)
    except ValueError:
        raise ValueError(f"{path.name}: line {n} is not a complete backup line") from None


def backup_files(directory: Path) -> list[Path]:
    """Every attempt's backup file in ``directory``, in attempt order."""
    try:
        files = [p for p in directory.iterdir() if _BACKUP_RE.fullmatch(p.name)]
    except FileNotFoundError:
        return []
    return sorted(files, key=lambda p: (int(_BACKUP_RE.fullmatch(p.name).group(2)), p.name))


def _backup_index() -> dict[str, dict]:
    """Per backed-up memory, the latest attempt's row (without its vector), with
    ``applied``: whether a marker of that attempt names it."""
    latest: dict[str, dict] = {}
    for path in backup_files(_backup_dir()):
        rows, applied = {}, set()
        for line in iter_backup(path):
            if "applied" in line:
                applied.update(line["applied"])
                continue
            line.pop("vector", None)
            rows[line["memory_id"]] = line
        for mid, row in rows.items():
            latest[mid] = {**row, "applied": mid in applied}
    return latest


def _earliest_points(old_texts: dict[str, str]) -> dict[str, dict]:
    """Per memory, the earliest backed-up point state (a row with a vector) taken
    while its text was ``old_texts[memory]``, the text it holds again now."""
    found: dict[str, dict] = {}
    for path in backup_files(_backup_dir()):
        for line in iter_backup(path):
            mid = line.get("memory_id")
            if (
                mid in old_texts
                and mid not in found
                and line.get("vector") is not None
                and line.get("old_text") == old_texts[mid]
            ):
                found[mid] = line
    return found


def _open_tombstones(ro: sqlite3.Connection, ids: list[str]) -> set[str]:
    from genesis.memory.delete_tombstones import WORK_TYPE

    rows = ro.execute(
        "SELECT CASE WHEN json_valid(payload_json) THEN json_extract(payload_json, '$.topic') END "
        "FROM deferred_work_queue WHERE work_type = ? AND status IN ('pending', 'processing')",
        (WORK_TYPE,),
    ).fetchall()
    wanted = set(ids)
    return {r[0] for r in rows if r[0] in wanted}


def _unembedded(ro: sqlite3.Connection, mids: list[str]) -> int:
    """How many of ``mids`` have a pending embedding not yet embedded (``pending``,
    or ``failed``, which a retry puts back to ``pending``): the recovery worker
    may still publish the text it read before a repair (PC-13 (a))."""
    return len(
        {
            r[0]
            for r in alias_repair_rows.by_id(
                ro,
                "SELECT memory_id FROM pending_embeddings "
                "WHERE status != 'embedded' AND memory_id IN ({marks})",
                mids,
            )
        }
    )


def _wait_for_embeddings(ro: sqlite3.Connection, mids: list[str]) -> None:
    if waiting := _unembedded(ro, mids):
        raise MigrationDependencyUnavailable(
            f"memories with a pending embedding not yet embedded: {waiting}"
        )


def readiness(ro: sqlite3.Connection, state: dict, plan, save=True, repo=None) -> dict:
    """Whether an attempt may write (PC-16), read only unless ``save``: the
    migration acts on it and the dry run prints it, so the two cannot disagree.
    ``plan(cutoff)``, called only with a cutoff, plans the rows and returns the
    memory ids the plan changes. ``waiting`` counts those and the backed-up
    memories with a pending embedding not yet embedded, by memory id;
    ``blocker`` is why the attempt defers, or None."""
    cutoff, why, arrival = _dates(state, ro, save, repo)
    servers, hidden = _pre_fix_servers(arrival) if cutoff is not None else (0, None)
    candidates = plan(cutoff) if cutoff is not None else set()
    backed_up = set(_backup_index())
    waiting = _unembedded(ro, sorted(candidates | backed_up))
    blocker = (
        (hidden and f"process table incomplete: {hidden}")
        or (servers and f"pre-fix memory servers alive: {servers}")
        or (waiting and f"memories with a pending embedding not yet embedded: {waiting}")
        or None
    )
    return {
        "cutoff": cutoff,
        "why": why,
        "arrival": arrival,
        "servers": servers,
        "hidden": hidden,
        "backed_up": len(backed_up),
        "waiting": waiting,
        "blocker": blocker,
    }


def _fts_texts(ro: sqlite3.Connection, mids: list[str]) -> dict[str, list[str]]:
    fts: dict[str, list[str]] = defaultdict(list)
    for mid, content in alias_repair_rows.by_id(
        ro, "SELECT memory_id, content FROM memory_fts WHERE memory_id IN ({marks})", mids
    ):
        fts[mid].append(content)
    return fts


# ── reconcile: a point out of step with its repaired or unrepaired text ────────


def _reconcile_row(collection: str, mid: str, row: dict, point) -> dict:
    """A backup row for a point the reconcile step is about to write."""
    return {
        "memory_id": mid,
        "store": "memory_fts",
        "row": None,
        "old_text": row["old_text"],
        "new_text": row["new_text"],
        "payload_content": (point.payload or {}).get("content"),
        "vector": point.vector,
        "collection": collection,
        "reconcile": True,
    }


def _reconcile(client, db_path: Path, backup: _Backup, counts: Counter) -> None:
    """Bring each backed-up point back in step with its text before the chunks.

    - SF-2: the text is repaired but the point shows the old text (a point built
      from text read before the repair): the new text is embedded and written to
      the point, update-only, backed up first.
    - SF-1: the attempt that wrote the point never applied its text (it failed
      mid-chunk) and the text is still old: the point goes back to its earliest
      backed-up state, backed up first, so a plan that no longer proves the token
      leaves both stores as they were. A plan that still proves it repairs both
      again. That covers a point ahead of its text (its payload shows the repair)
      and a point whose vector alone was written (``update_vectors`` ran, then
      ``set_payload`` failed): its payload still shows the old text, but its
      vector is no longer the one backed up.
    """
    index = _backup_index()
    if not index:
        return
    with closing(sqlite3.connect(ro_uri(db_path), uri=True)) as ro:
        fts = _fts_texts(ro, sorted(index))
        tombstoned = _open_tombstones(ro, sorted(index))
    by_collection: dict[str, list[str]] = defaultdict(list)
    for mid, row in index.items():
        by_collection[row.get("collection") or "episodic_memory"].append(mid)
    points = _find_points(client, by_collection, True, True)
    behind, ahead, unapplied = [], set(), set()
    for mid, row in index.items():
        if mid in tombstoned or mid not in points:
            continue
        collection, point = points[mid]
        shown = (point.payload or {}).get("content")
        texts = fts.get(mid, ())
        if row["new_text"] in texts and shown == row["old_text"]:
            behind.append((collection, mid, row, point))
        elif not row["applied"] and row["old_text"] in texts:
            if shown == row["new_text"]:
                ahead.add(mid)
            elif shown == row["old_text"]:
                unapplied.add(mid)
    if behind:
        backup.append([_reconcile_row(*item) for item in behind])
        vectors = _embed_new(
            [(c, mid, row["new_text"], point.payload or {}) for c, mid, row, point in behind]
        )
        done = set()
        for (collection, mid, row, _), vector in zip(behind, vectors, strict=True):
            if _write_point(client, collection, mid, vector, row["new_text"]):
                counts["points_reconciled"] += 1
                done.add(mid)
        backup.mark_applied(done)
    earliest = _earliest_points({mid: index[mid]["old_text"] for mid in ahead | unapplied})
    back = {
        mid: first
        for mid, first in earliest.items()
        if mid in ahead or points[mid][1].vector != first["vector"]
    }
    if back:
        backup.append(
            [_reconcile_row(points[mid][0], mid, index[mid], points[mid][1]) for mid in back]
        )
    for mid, first in back.items():
        collection = points[mid][0]
        if _write_point(client, collection, mid, first["vector"], first["payload_content"]):
            counts["points_rolled_back"] += 1


# ── migrate ─────────────────────────────────────────────────────────────────────


def _aliases() -> dict[str, str]:
    try:
        return alias_repair_rows.read_alias_map()
    except Exception as exc:  # noqa: BLE001 - an unreadable alias file is retried next boot
        raise MigrationDependencyUnavailable(f"entity alias file unreadable: {exc}") from exc


def migrate() -> dict:
    """Repair proven tokens (see module docstring); a summary of what was done.

    Every deferral (``MigrationDependencyUnavailable``, whatever its cause) records
    when the waiting began, and a wait past 7 days raises a health observation;
    ``verify`` clears both once it passes."""
    db_path = genesis_db_path()
    state = _boot_state()
    try:
        return _migrate(state, db_path)
    except MigrationDependencyUnavailable as exc:
        _note_deferral(state, db_path, str(exc))
        raise


def _migrate(state: dict, db_path: Path) -> dict:
    aliases = _aliases()
    spelled = spellings(aliases)
    counts: Counter = Counter()
    skipped: Counter = Counter()
    backup = _Backup(_backup_dir())
    client = cache(_client)  # connected on first use: an early exit may need none

    def done(reason: str) -> dict:
        logger.info("%s: nothing repaired (%s)", MIGRATION_ID, reason)
        return {"cutoff": None, "reason": reason, "copies_written": 0, **counts}

    if not spelled:  # PC-16: an earlier attempt's backups are reconciled even so
        if backed_up := sorted(_backup_index()):
            with closing(sqlite3.connect(ro_uri(db_path), uri=True)) as ro:
                _wait_for_embeddings(ro, backed_up)  # PC-13 (a)
            _reconcile(client(), db_path, backup, counts)
        return done("no alias rewrites anything")

    plans: list = []

    def payloads(collection: str, ids: list[str]) -> dict[str, dict]:
        found = _find_points(client(), {collection: ids}, alias_repair_rows.PAYLOAD_KEYS, False)
        return {mid: point.payload or {} for mid, (_, point) in found.items()}

    def plan_all(cutoff: datetime) -> set[str]:
        rows = alias_repair_rows.read_rows(ro, payloads, list(spelled))
        try:
            references, source, veto = _planning_inputs(_repo(), aliases)
        except GitReadError as exc:  # a stalled or failed git read is retried next boot
            raise MigrationDependencyUnavailable(f"planning git read failed: {exc}") from exc
        plans[:] = alias_repair_rows.plan_rows(
            rows, aliases=aliases, cutoff=cutoff, references=references, source=source, veto=veto
        )
        return {p.row.memory_id or p.row.id for p in plans if p.new != p.row.content}

    with closing(sqlite3.connect(ro_uri(db_path), uri=True)) as ro:
        ready = readiness(ro, state, plan_all)
    if ready["blocker"]:
        raise MigrationDependencyUnavailable(ready["blocker"])
    cutoff, why = ready["cutoff"], ready["why"]
    if cutoff is not None or ready["backed_up"]:
        _reconcile(client(), db_path, backup, counts)
    if cutoff is None:
        return done(why)
    changed = alias_repair_rows.targets(plans)
    by_memory: dict[str, list] = defaultdict(list)
    for plan in changed:
        by_memory[plan.row.memory_id or plan.row.id].append(plan)

    memories = sorted(by_memory)
    write = connect_sqlite_rw(db_path, timeout=30.0)
    try:
        write.execute(f"PRAGMA busy_timeout = {MIGRATION_BUSY_TIMEOUT_MS}")
        for i in range(0, len(memories), _CHUNK):
            _repair_chunk(
                [p for mid in memories[i : i + _CHUNK] for p in by_memory[mid]],
                db_path=db_path,
                client=client(),
                backup=backup,
                write=write,
                counts=counts,
                skipped=skipped,
            )
    finally:
        write.close()
    summary = {
        "cutoff": cutoff.isoformat(),
        "cutoff_reason": why,
        "rows_planned": len(plans),
        "copies_to_change": len(changed),
        "copies_written": counts["fts"],
        "points_updated": counts["points"],
        "points_reconciled": counts["points_reconciled"],
        "points_rolled_back": counts["points_rolled_back"],
        "tokens_restored": sum(1 for p in changed for d in p.decisions if d.restored),
        "changed_since": counts["changed_since"],
        "skipped": dict(skipped),
        "anchor_failures": counts["anchor_failures"],
        "backup": backup.path.name if backup.path else None,
    }
    logger.info("%s: %s", MIGRATION_ID, summary)
    return summary


def _repair_chunk(plans, *, db_path, client, backup, write, counts, skipped) -> None:
    mids = sorted({p.row.memory_id or p.row.id for p in plans})
    with closing(sqlite3.connect(ro_uri(db_path), uri=True)) as ro:
        fts = defaultdict(list)
        for rowid, mid, content in alias_repair_rows.by_id(
            ro,
            "SELECT rowid, memory_id, content FROM memory_fts WHERE memory_id IN ({marks})",
            mids,
        ):
            fts[mid].append((rowid, content))
        tombstoned = _open_tombstones(ro, mids)
        _wait_for_embeddings(ro, mids)  # one queued since planning: nothing of this chunk

    by_collection = defaultdict(list)
    for p in plans:
        by_collection[p.row.store].append(p.row.id)
    points = _find_points(client, by_collection, True, True)

    sql_items, qdrant_items, rows = [], [], []
    for p in plans:
        mid, old, new = p.row.memory_id or p.row.id, p.row.content, p.new
        if mid in tombstoned:
            skipped["tombstoned"] += 1
            continue
        rowids = [rowid for rowid, content in fts.get(mid, ()) if content == old]
        if not rowids:
            counts["changed_since"] += 1
            continue
        collection, point = points.get(mid, (p.row.store, None))
        payload = (point.payload or {}) if point is not None else None
        if point is not None and payload.get("content") not in (old, new):
            skipped["payload_differs"] += 1
            continue
        if point is not None:
            qdrant_items.append((collection, mid, new, payload))
        sql_items += [(rowid, mid, old, new) for rowid in rowids]
        rows.append(
            {
                "memory_id": mid,
                "store": "memory_fts",
                "row": rowids[0],
                "old_text": old,
                "new_text": new,
                "payload_content": payload.get("content") if payload is not None else None,
                "vector": point.vector if point is not None else None,
                "collection": collection,
            }
        )

    backup.append(rows)  # B1: complete and fsynced before any write below

    # Phase 1: Qdrant, update-only, no SQLite write lock held.
    gone: set[str] = set()
    if qdrant_items:
        vectors = _embed_new(qdrant_items)
        for (collection, mid, new, _), vector in zip(qdrant_items, vectors, strict=True):
            if _write_point(client, collection, mid, vector, new):
                counts["points"] += 1
            else:
                gone.add(mid)  # deleted meanwhile: its text is left too
                counts["changed_since"] += 1

    # Phase 2: SQLite, guarded on the old text, in paced batches.
    repaired: dict[str, str] = {}
    started, pending_writes = time.monotonic(), 0
    for rowid, mid, old, new in sql_items:
        if mid in gone:
            continue
        cur = write.execute(
            "UPDATE memory_fts SET content = ? WHERE rowid = ? AND memory_id = ? AND content = ?",
            (new, rowid, mid, old),
        )
        if cur.rowcount:
            counts["fts"] += 1
            repaired[mid] = new
        else:
            counts["changed_since"] += 1
        pending_writes += 1
        if pending_writes >= _BATCH or time.monotonic() - started >= _BATCH_SECONDS:
            write.commit()
            time.sleep(_PAUSE_S)
            started, pending_writes = time.monotonic(), 0
    write.commit()
    # SF-1: only now do these copies count for verify().
    backup.mark_applied({r["memory_id"] for r in rows} - gone)
    if repaired:
        try:
            _record_anchors(sorted(repaired.items()), str(db_path))
        except Exception:  # noqa: BLE001 - anchors are best-effort, as in MemoryStore.store
            counts["anchor_failures"] += len(repaired)
            logger.warning("%s: anchors not recorded for a chunk", MIGRATION_ID, exc_info=True)


# ── verify ──────────────────────────────────────────────────────────────────────


def verify() -> bool:
    """True when every copy an attempt APPLIED (its chunk's marker names it) holds
    its repair in both stores (``_verify``). Being the last step before the runner
    records completion, a True here ends the deferral wait and resolves its health
    observation; a deferral raised here is noted like one from ``migrate``."""
    db_path = genesis_db_path()
    state = _boot_state()
    try:
        verified = _verify(db_path)
    except MigrationDependencyUnavailable as exc:
        _note_deferral(state, db_path, str(exc))
        raise
    if not verified:  # the runner retries next boot: time the wait like a deferral
        _note_deferral(state, db_path, "verify found applied copies out of step")
    if verified and state.pop("first_deferred_at", None) is not None:
        _save_state(state)
        from genesis.db.crud.observations import resolve_by_content_hash_sync

        # Once the runner records completion it never calls migrate or verify
        # again, so a resolve that fails here (a 10 s lock wait, say) is not
        # retried; the observation's type (init_degradation) expires on its own
        # after 7 days (crud/observations.py _TTL_BY_TYPE).
        if (
            resolve_by_content_hash_sync(
                str(db_path),
                source="data_migration",
                content_hash=f"{MIGRATION_ID}:deferred",
                resolution_notes="the migration completed",
                timeout=10.0,
            )
            is None
        ):
            logger.warning("%s: the long-deferral observation could not be resolved", MIGRATION_ID)
    return verified


def _verify(db_path: Path) -> bool:
    """The FTS text is the repaired text and an existing point's payload agrees
    with it. A copy is excused only by its current state: deleted, changed since
    (neither the old nor the repaired text), a pending delete, or a payload that
    already disagreed with the old text. A copy whose chunk never applied is judged
    only for a point ahead of its text (the old text with a repaired point), which
    the next attempt's reconcile puts back. Qdrant unreachable, or a backed-up
    memory with a pending embedding not yet embedded (the recovery worker may yet
    publish text read before the repair; the next attempt reconciles once it has),
    raises ``MigrationDependencyUnavailable``."""
    latest = _backup_index()
    if not latest:
        return True
    client = _client()
    mids = sorted(latest)
    with closing(sqlite3.connect(ro_uri(db_path), uri=True)) as ro:
        _wait_for_embeddings(ro, mids)
        fts = _fts_texts(ro, mids)
        tombstoned = _open_tombstones(ro, mids)
    by_collection = defaultdict(list)
    for mid, row in latest.items():
        by_collection[row.get("collection") or "episodic_memory"].append(mid)
    points = _find_points(client, by_collection, ["content"], False)

    for mid, row in latest.items():
        old, new = row["old_text"], row["new_text"]
        point = points.get(mid, (None, None))[1]
        shown = (point.payload or {}).get("content") if point is not None else None
        for content in fts.get(mid, ()):
            if mid in tombstoned:
                continue
            if not row["applied"]:
                if content == old and shown == new:
                    return False  # the point is ahead of its text
                continue
            if content == new and point is not None and shown == old:
                return False  # the text index is repaired, the point is not
            if content == old and (point is None or shown in (old, new)):
                return False  # not repaired yet
    return True
