"""Runner for data migrations (WS-C) — see ``__init__`` for the contract.

Runs POST-boot as a background ``tracked_task`` (never in the critical boot
path; a data-migration failure must not abort startup — the exact failure mode
this framework exists to replace). Serialized: one migration at a time, in id
order. Interruption-safe: idempotency covers a crash mid-run, and an orphaned
``running`` row is reset to ``pending`` on the next boot.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import logging
import math
import os
import sqlite3
from collections.abc import Awaitable, Callable
from pathlib import Path

import aiosqlite

from genesis.db._migration_discovery import discover_numbered_modules
from genesis.db._migration_ids import DATA, DATA_MIGRATION_PATTERN
from genesis.db.crud import data_migrations as crud
from genesis.db.data_migrations._util import MigrationDependencyUnavailable

logger = logging.getLogger(__name__)

_DATA_MIGRATIONS_DIR = Path(__file__).parent
#: A ``d`` + 4-digit legacy id OR ``d`` + a 14-digit UTC timestamp. Defined in
#: ``db/_migration_ids`` (stdlib-only, shared with CI's guard); see the schema
#: runner's module docstring for why new ids are timestamps.
#:
#: MATCHING IS NOT SUFFICIENT — the pattern says well-FORMED, not ALLOWED; the
#: legacy set is enumerated, and ``classify`` is the verdict. Discovery raises
#: on anything that presents as a data migration and cannot run, because a
#: silently-skipped backfill is indistinguishable from one that ran.
_DATA_MIGRATION_PATTERN = DATA_MIGRATION_PATTERN

# The ledger bookkeeping (mark_completed / mark_failed) writes through the shared
# server connection, which waits only BUSY_TIMEOUT_MS (5s) for the write lock. A
# bulk migration that briefly holds the WAL write lock can make these fail with
# "database is locked", leaving the row 'running' — it self-heals via
# reset_running_to_pending on the next boot, but at the cost of an unnecessary
# idempotent re-run (observed: d0006, #1179). Batching the migrations
# (commit_in_batches) is the primary fix; retrying the ledger write is
# defense-in-depth for the bookkeeping itself.
_LEDGER_LOCK_RETRIES = 5
_LEDGER_RETRY_DELAY_S = 0.5

# Boot-settle delay before running data migrations. They kick as a background
# task very early in boot and some make live network calls (e.g. d0011's embedder,
# d0008's Qdrant client) that fail if egress / a local service isn't warm yet —
# an EXPECTED cold-boot transient that logged a scary ERROR+traceback every restart.
# Waiting lets boot IO quiet down before the first call; mirrors the same pattern in
# runtime/init/infra_profile (which sleeps before its first network refresh). These
# migrations are non-urgent idempotent backfills, so a one-time delay costs nothing.
# Env-tunable (0 disables — used by tests and available to operators).
_DEFAULT_BOOT_SETTLE_DELAY_S = 120.0


def _boot_settle_delay_s() -> float:
    """Seconds to wait after boot before running data migrations (see above).

    Reads ``GENESIS_DATA_MIGRATION_BOOT_DELAY_S``; falls back to the default on an
    unset or unparseable value. Clamped to ``>= 0``.
    """
    raw = os.environ.get("GENESIS_DATA_MIGRATION_BOOT_DELAY_S")
    if raw is None:
        return _DEFAULT_BOOT_SETTLE_DELAY_S
    try:
        val = float(raw)
        if not math.isfinite(val):  # reject inf/nan: sleep(inf) would hang migrations forever
            raise ValueError("non-finite")
        return max(0.0, val)
    except ValueError:
        logger.warning(
            "Invalid GENESIS_DATA_MIGRATION_BOOT_DELAY_S=%r; using default %.0fs",
            raw,
            _DEFAULT_BOOT_SETTLE_DELAY_S,
        )
        return _DEFAULT_BOOT_SETTLE_DELAY_S


async def _ledger_write(make_coro: Callable[[], Awaitable[None]], *, what: str) -> bool:
    """Run a ledger bookkeeping write, retrying briefly on "database is locked".

    Returns ``True`` iff the write actually landed. Best-effort: never raises. The
    migrate()/verify() work has already happened by the time we record its outcome,
    so a lost bookkeeping write only costs an idempotent no-op re-run on the next
    boot — far better than raising and aborting the runner's batch. The caller uses
    the return so it never reports a durable success the ledger didn't record.
    ``make_coro`` must build a FRESH coroutine each call (a coroutine can only be
    awaited once)."""
    for attempt in range(1, _LEDGER_LOCK_RETRIES + 1):
        try:
            await make_coro()
            return True
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower() or attempt == _LEDGER_LOCK_RETRIES:
                logger.error(
                    "data-migration ledger %s write failed (attempt %d/%d): %s",
                    what,
                    attempt,
                    _LEDGER_LOCK_RETRIES,
                    exc,
                )
                return False
            await asyncio.sleep(_LEDGER_RETRY_DELAY_S * attempt)
    return False  # unreachable (loop always returns), but keeps the type honest


class DataMigrationRunner:
    """Discovers and runs pending data migrations against the shared DB."""

    def __init__(self, db: aiosqlite.Connection) -> None:
        self._db = db

    def _discover(self) -> list[tuple[str, str, Path]]:
        # Raises if any file presents as a data migration but cannot run — a
        # silently-skipped backfill is indistinguishable from one that ran.
        return discover_numbered_modules(_DATA_MIGRATIONS_DIR, DATA)

    async def run_pending(self) -> list[dict]:
        """Run every claimable data migration once. Returns per-migration outcomes.

        Best-effort: a single migration's failure is recorded to the ledger and
        the runner moves on — it never raises into the caller (the background
        task) and never blocks the others."""
        available = self._discover()

        # Pre-flight: two files sharing a d-prefix would collide on the
        # ledger PRIMARY KEY. Unlike the schema runner (whose plain INSERT
        # surfaces the clash as a UNIQUE error mid-run), our ensure_row uses
        # INSERT OR IGNORE, so a collision would SILENTLY drop the second
        # migration forever (its id is marked completed by the first). Catch it
        # loudly here instead. Mirrors db/migrations/runner.py's guard.
        seen: dict[str, str] = {}
        for mid, name, _path in available:
            if mid in seen:
                raise RuntimeError(
                    f"Duplicate data-migration prefix '{mid}': '{seen[mid]}' and "
                    f"'{name}'. Rename one to a fresh UTC timestamp id "
                    f"(`d$(date -u +%Y%m%d%H%M%S)`)."
                )
            seen[mid] = name

        # Register any new migrations, then re-dispatch orphaned 'running' rows
        # (crash mid-run) before claiming — both idempotent.
        for mid, name, path in available:
            requires_operator = _module_requires_operator(path)
            await crud.ensure_row(self._db, id=mid, name=name, requires_operator=requires_operator)
        reset = await crud.reset_running_to_pending(self._db)
        if reset:
            logger.info("Re-dispatched %d orphaned data-migration(s) to pending", reset)

        outcomes: list[dict] = []
        for mid, name, path in available:
            status = await crud.get_status(self._db, mid)
            if status in ("completed", "operator_pending"):
                # Already done, or deliberately operator-gated — never auto-run.
                continue
            # Atomic claim: only the winner proceeds (server/bridge double-run guard).
            if not await crud.claim(self._db, mid):
                continue
            outcomes.append(await self._run_one(mid, name, path))
        return outcomes

    async def _run_one(self, mid: str, name: str, path: Path) -> dict:
        try:
            mod = importlib.import_module(f"genesis.db.data_migrations.{path.stem}")
            if not hasattr(mod, "migrate") or not hasattr(mod, "verify"):
                raise AttributeError(f"Data migration {name} missing migrate()/verify()")

            # Older migrations use blocking SQLite/Qdrant clients. An async
            # migration can share the runtime's loop-owned publication locks.
            summary = await self._call(mod.migrate)
            verified = await self._call(mod.verify)
            if not verified:
                await _ledger_write(
                    lambda: crud.mark_failed(
                        self._db, mid, error="verify() returned False after migrate()"
                    ),
                    what="mark_failed",
                )
                logger.error("Data migration %s did not verify — marked failed", name)
                return {"id": mid, "name": name, "success": False, "error": "verify failed"}

            summary_str = str(summary) if summary is not None else ""
            recorded = await _ledger_write(
                lambda: crud.mark_completed(self._db, mid, summary=summary_str),
                what="mark_completed",
            )
            if not recorded:
                # The migration's DATA work applied, but the 'completed' ledger
                # write did not land (lock/operational error). Do NOT report a
                # durable success: the row stays 'running' and replays (idempotent)
                # on the next boot. Report failure honestly so the run is visible.
                logger.error(
                    "Data migration %s applied but ledger write failed — will replay next boot",
                    name,
                )
                return {
                    "id": mid,
                    "name": name,
                    "success": False,
                    "error": "ledger write failed after completion; will replay next boot",
                }
            logger.info("Data migration %s completed: %s", name, summary_str)
            return {"id": mid, "name": name, "success": True, "summary": summary}
        except MigrationDependencyUnavailable as exc:
            # EXPECTED transient (cold boot: a dependency — embedder egress, Qdrant —
            # wasn't warm yet). Same retry-next-boot handling as any failure (mark
            # failed so reset_running_to_pending replays it), but WARN without a
            # traceback: this is not a bug, and screaming ERROR+traceback on every
            # restart was the whole complaint. A genuine bug raises a DIFFERENT
            # exception and still hits the ERROR+traceback branch below.
            err = repr(exc)  # bind before the closure (exc is except-scoped, del'd on exit)
            await _ledger_write(
                lambda: crud.mark_failed(self._db, mid, error=err),
                what="mark_failed",
            )
            logger.warning(
                "Data migration %s deferred: dependency not ready (%s) — will retry next boot",
                name,
                exc,
            )
            return {"id": mid, "name": name, "success": False, "error": str(exc), "deferred": True}
        except Exception as exc:  # noqa: BLE001 — record + continue; never abort the batch
            err = repr(exc)  # bind before the closure (exc is except-scoped, del'd on exit)
            await _ledger_write(
                lambda: crud.mark_failed(self._db, mid, error=err),
                what="mark_failed",
            )
            logger.error("Data migration %s failed: %s", name, exc, exc_info=True)
            return {"id": mid, "name": name, "success": False, "error": str(exc)}

    @staticmethod
    async def _call(function):
        if inspect.iscoroutinefunction(function):
            return await function()
        return await asyncio.to_thread(function)


def _module_requires_operator(path: Path) -> bool:
    """Read a migration's ``requires_operator`` flag without running it.

    Imported (not exec'd) so the flag is a plain module constant; defaults to
    False when absent."""
    try:
        mod = importlib.import_module(f"genesis.db.data_migrations.{path.stem}")
        return bool(getattr(mod, "requires_operator", False))
    except Exception:
        logger.warning("Could not read requires_operator for %s — treating as auto", path.stem)
        return False


async def run_data_migrations(db: aiosqlite.Connection) -> list[dict]:
    """Module entry point for the post-boot kick. Never raises.

    Waits a boot-settle delay first (see ``_boot_settle_delay_s``) so cold-boot
    network/service dependencies are warm before any migration's first call.
    """
    delay = _boot_settle_delay_s()
    if delay > 0:
        logger.debug("Data migrations: waiting %.0fs for boot IO to settle", delay)
        await asyncio.sleep(delay)
    try:
        return await DataMigrationRunner(db).run_pending()
    except Exception:
        logger.error("Data-migration runner failed", exc_info=True)
        return []
