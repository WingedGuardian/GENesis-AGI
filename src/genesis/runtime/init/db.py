"""Init functions: _init_db, _init_tool_registry."""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import threading
import time
from typing import TYPE_CHECKING

from genesis.db.integrity import DatabaseIntegrityError
from genesis.util import startup_progress
from genesis.util.tasks import tracked_task

if TYPE_CHECKING:
    from genesis.runtime._core import GenesisRuntime

logger = logging.getLogger("genesis.runtime")

# Startup progress (#5988). After a passing check the record says "post_check"
# and is refreshed until StatusFileWriter's first publish clears it (32-39 s on
# the boots sampled for #5988, 2026-12-20 to 12-22). The refresh stops at
# _POST_CHECK_MAX_S regardless, so a boot that hangs after the check (even one
# whose event loop still runs) goes stale within startup_progress.FRESH_S of it.
_POST_CHECK_REFRESH_S = 10.0
_POST_CHECK_MAX_S = 900.0
_post_check_refresher: asyncio.Task | None = None


def _record(phase: str, steps: int) -> bool:
    """Write the progress record; False once it is retired. Never raises."""
    try:
        return startup_progress.write(phase, steps)
    except Exception:
        logger.warning("Could not write the startup progress record", exc_info=True)
        return True


async def _refresh_post_check(steps: int) -> None:
    loop = asyncio.get_running_loop()
    end = loop.time() + _POST_CHECK_MAX_S
    while loop.time() < end:
        await asyncio.sleep(_POST_CHECK_REFRESH_S)
        # Off the loop: a file write on the disk a slow boot is slow on. A
        # clear() that lands first retires the record, so this cannot revive it.
        if not await asyncio.to_thread(_record, "post_check", steps):
            return


async def _check_before_serving(db_path, reporting: bool) -> int:
    """The whole-database check before init_db; the steps it reported.

    Must run before init_db(): init_db creates/seeds schema and is already a
    writer. A corrupt database is never opened write-capable. It reads the whole
    file, so on a slow or fragmented disk it can hold startup for minutes; its
    duration is logged so that is visible.
    """
    from genesis.db.integrity import require_healthy_database

    stop = threading.Event()
    steps = [0]

    def report(n: int) -> None:
        steps[0] = n
        startup_progress.write("db_integrity_check", n)

    # Every startup-progress file operation here runs in a worker thread;
    # the check's own progress reports already run in the check's thread.
    if reporting:
        try:
            await asyncio.to_thread(startup_progress.begin, "db_integrity_check")
        except Exception:
            logger.warning("Could not write the startup progress record", exc_info=True)
    started = time.monotonic()
    try:
        await asyncio.to_thread(
            require_healthy_database,
            db_path,
            source="runtime-startup",
            progress=report if reporting else None,
            stop=stop,
        )
    except BaseException:
        stop.set()
        if reporting:
            await asyncio.to_thread(startup_progress.clear)
        raise
    finally:
        stop.set()
        logger.info(
            "Startup database integrity check took %.1fs (SQLite %s)",
            time.monotonic() - started,
            sqlite3.sqlite_version,
        )
    return steps[0]


async def init(rt: GenesisRuntime) -> None:
    """Initialize the SQLite database and apply pending schema migrations."""
    global _post_check_refresher
    # Under systemd the check reports progress, so the watchdog and the deploy
    # scripts can tell a slow check from a stalled one (#5988).
    reporting = bool(os.environ.get("INVOCATION_ID"))
    try:
        from genesis.db import clean_stop
        from genesis.db.connection import DEFAULT_DB_PATH, init_db
        from genesis.db.integrity import assert_not_quarantined

        # After a clean stop of the server the whole-database read moves off
        # the boot path: it runs after bootstrap in its own unit
        # (genesis.db.background_check). Every other stop (a kill, a crash, a
        # reboot, or a record that is missing, stale or from another writer)
        # checks here, before init_db, as before. A quarantine refuses either way.
        deferred, why = await asyncio.to_thread(clean_stop.consume, DEFAULT_DB_PATH)
        if deferred and clean_stop.own_unit() != clean_stop.SERVER_UNIT:
            # Only `genesis serve` starts the background check, so any other
            # runtime (the bridge, a terminal host) that took the record checks
            # here instead.
            deferred, why = False, f"{why}, but this is not the genesis-server unit"
        rt._db_check_deferred = deferred
        if deferred:
            assert_not_quarantined(DEFAULT_DB_PATH)
            logger.info(
                "Startup database check: deferred to the background (%s)", why,
            )
            steps = 0
        else:
            logger.info("Startup database check: runs before serving (%s)", why)
            steps = await _check_before_serving(DEFAULT_DB_PATH, reporting)
        if reporting:
            if deferred:
                # No check phase: post_check starts this boot's record.
                try:
                    await asyncio.to_thread(startup_progress.begin, "post_check")
                except Exception:
                    logger.warning("Could not write the startup progress record", exc_info=True)
            await asyncio.to_thread(_record, "post_check", steps)
            _post_check_refresher = tracked_task(
                _refresh_post_check(steps), name="startup-progress-post-check",
            )

        rt._db = await init_db()
        logger.info("Genesis DB initialized")
    except DatabaseIntegrityError:
        logger.critical("Genesis DB failed startup integrity verification", exc_info=True)
        rt._db = None
        raise
    except sqlite3.Error:
        logger.exception("DB error during initialization")
        if reporting:
            await asyncio.to_thread(startup_progress.clear)
        return
    except Exception:
        logger.exception("Failed to initialize Genesis DB")
        if reporting:
            await asyncio.to_thread(startup_progress.clear)
        return

    # Apply pending schema migrations before any other init step touches DB
    # data. runtime/_core._run_init_step_async runs init steps sequentially,
    # so no other coroutine holds rt._db here. SerializedConnection releases
    # its lock per-call, so the runner's BEGIN IMMEDIATE / COMMIT envelope
    # only stays atomic while this is the sole DB user. Do NOT move this
    # past the next init step.
    try:
        from genesis.db.migrations.runner import MigrationRunner

        runner = MigrationRunner(rt._db)
        results = await runner.run_pending()
        failed = [r for r in results if not r.success]
        if failed:
            for r in failed:
                logger.critical(
                    "Migration %s failed (%dms): %s",
                    r.name, r.duration_ms, r.error,
                )
            raise RuntimeError(
                f"{len(failed)} schema migration(s) failed at startup; "
                f"DB is in inconsistent state. See logs for details."
            )
        applied = [r for r in results if r.success]
        if applied:
            logger.info(
                "Applied %d schema migration(s) at startup: %s",
                len(applied), ", ".join(r.name for r in applied),
            )
    except Exception:
        if reporting:
            await asyncio.to_thread(startup_progress.clear)
        try:
            await rt._db.close()
        except Exception:
            logger.exception("Failed to close DB after migration failure")
        rt._db = None
        raise


async def init_tool_registry(rt: GenesisRuntime) -> None:
    """Bootstrap the tool registry."""
    from genesis.util.tool_bootstrap import bootstrap_tool_registry

    await bootstrap_tool_registry(rt._db)
    rt._tool_registry_ready = True
