"""Zero-drop detector DB-write discipline — lock retry, lock-holder evidence,
heartbeat.

The sweep is a detached process writing on short-lived connections while the
server may hold the writer slot. These helpers are how it writes safely and
visibly: whole units retry on a SQLite lock loss, a unit that gives up
records who held the slot, and every sweep emits a durable heartbeat so a
dead detector reads as dead. Extracted from ``zero_drop_worker``; the worker
re-exports them, and the alert writers import them from here directly rather
than reaching back into the worker (which would be circular).
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import time
from pathlib import Path

from genesis.session_awareness.zero_drop_runrecord import HEARTBEAT_SUBSYSTEM

logger = logging.getLogger(__name__)


async def _retry_on_lock(db, fn, *, label: str):
    """Run ``fn()`` (one whole write unit) up to 3 times on a SQLite lock error.

    Whole-unit, not per-statement: ``SerializedConnection._retry_locked``
    retries one statement, which cannot help a unit whose own transaction has
    to start over. Each unit here (a class reconcile, the blind alert) is safe
    to run again from the top — the class reconcile rolls itself back on
    failure, and the alert writes are dedup-keyed and commit per step.

    Returns ``(result, attempts, elapsed_ms, lock_exc)``; ``lock_exc`` is the
    last lock error when every attempt lost, else None. A non-lock error
    propagates at once, exactly as it did before this helper existed. Every
    lost attempt is logged WITH its SQLite error name and timing, so a retry
    that eventually succeeds still leaves the evidence of contention: without
    that, "no failures" after deploy would be indistinguishable from "no
    contention", and the fix's own falsifier could never fire.
    """
    # Private names, imported deliberately: the delays and jitter are the
    # tuned values the connection layer documents for exactly this convoy
    # case, `_async_sleep` is its declared test seam, and `_is_lock_error` is
    # the one lock predicate. Copying them would let the two drift.
    from genesis.db import connection as dbconn

    delays = dbconn._WRITE_RETRY_DELAYS[:2]
    started = time.monotonic()
    last: Exception | None = None
    for attempt in range(1, len(delays) + 2):
        try:
            result = await fn()
            return result, attempt, round((time.monotonic() - started) * 1000), None
        except Exception as exc:
            if not dbconn._is_lock_error(exc):
                raise
            last = exc
            elapsed_ms = round((time.monotonic() - started) * 1000)
            logger.warning(
                "zero_drop %s lost the DB lock (attempt %d/%d, %s, %d ms since start)",
                label,
                attempt,
                len(delays) + 1,
                getattr(exc, "sqlite_errorname", None) or "no error name",
                elapsed_ms,
            )
            if db.in_transaction:
                # A statement that loses the lock still leaves Python's implicit
                # BEGIN open (MEASURED: `in_transaction` is True after a failed
                # INSERT), and every unit here commits per step, so what is
                # pending is only the failed unit's own work. Discard it before
                # trying again; if even that fails, another attempt would nest
                # inside the leftovers, so stop and let the caller see the
                # state (`in_transaction` stays True).
                try:
                    await db.rollback()
                except Exception:
                    logger.error(
                        "zero_drop %s: rollback after a lost lock failed", label, exc_info=True
                    )
                    break
            if attempt <= len(delays):
                await dbconn._async_sleep(
                    delays[attempt - 1] * random.uniform(dbconn._JITTER_LOW, dbconn._JITTER_HIGH)
                )
    return None, attempt, round((time.monotonic() - started) * 1000), last


async def _lock_holder_evidence(db_path: Path | str, context: dict) -> dict:
    """Who held the writer slot when a unit gave up: written to the shared
    lock-holder snapshot directory (``db/lock_holders.py``, self-pruning),
    returned as ``{"snapshot", "writer_pids"}``. Never raises: losing the
    evidence must not lose the run that went looking for it."""
    from genesis.db import lock_holders

    if os.environ.get(lock_holders.DISABLE_ENV) == "1":
        return {"snapshot": "not captured (disabled)", "writer_pids": []}
    target = lock_holders.snapshot_path()
    try:
        snapshot = await asyncio.to_thread(
            lock_holders.capture_and_write, target, Path(db_path), context
        )
    except Exception:
        logger.warning("zero_drop lock-holder snapshot failed", exc_info=True)
        return {"snapshot": "not captured (failed)", "writer_pids": []}
    return {"snapshot": str(target), "writer_pids": snapshot.get("writer_pids", [])}


async def _record_lock_giveup(
    db_path: Path | str | None,
    *,
    label: str,
    exc: Exception,
    attempts: int,
    elapsed_ms: int,
    sink: dict | None,
) -> str:
    """A write unit gave up on the lock: say who held it, everywhere it is read.

    The holders go to the log and to ``sink`` (the run record's
    ``lock_evidence``), never into a ``degraded`` string: that string feeds the
    blindness alert's text and dedup hash, and a holder set that changes
    between runs would re-mint the alert for a fault that has not changed.
    Returns the SQLite error name for the caller's own message.
    """
    errname = getattr(exc, "sqlite_errorname", None) or "no error name"
    if db_path is None:
        evidence = {"snapshot": "not captured (no database path)", "writer_pids": []}
    else:
        evidence = await _lock_holder_evidence(
            db_path,
            {
                "source": "zero_drop_worker",
                "unit": label,
                "error": errname,
                "attempts": attempts,
                "elapsed_ms": elapsed_ms,
            },
        )
    logger.warning(
        "zero_drop %s gave up on the DB lock: %s after %d attempts, %d ms; "
        "writer_pids=%s; lock-holder snapshot: %s",
        label,
        errname,
        attempts,
        elapsed_ms,
        evidence["writer_pids"],
        evidence["snapshot"],
    )
    if sink is not None:
        sink[label] = {
            "error": errname,
            "attempts": attempts,
            "elapsed_ms": elapsed_ms,
            **evidence,
        }
    return errname


async def _emit_heartbeat(db, *, detail: str) -> None:
    """Durable liveness pulse so a DEAD detector is visible as dead.

    A detector that stops running answers "what fell through the cracks?" with
    a stale zero — the failure mode with no natural symptom. ``subsystem_stale``
    reads these rows (``events`` is the durable half of the heartbeat probe; the
    in-memory ring is only a freshness bonus an out-of-process worker cannot
    reach), and ``zero_drop`` is registered in ``HEARTBEAT_EXPECTED`` and in
    ``_NO_BOOT_PULSE_SUBSYSTEMS`` — a detached worker emits no bootstrap pulse,
    so without that membership a fresh boot would false-flag ``never_started``.
    """
    try:
        from genesis.db.crud import events as events_crud

        await events_crud.insert(
            db,
            subsystem=HEARTBEAT_SUBSYSTEM,
            severity="info",
            event_type="heartbeat",
            message=f"zero_drop sweep: {detail}",
        )
        await db.commit()
    except Exception:
        # A missing pulse degrades the health surface, never the sweep — but a
        # silent one turns "the detector died" into "the detector is fine".
        logger.warning("zero_drop heartbeat write failed", exc_info=True)
