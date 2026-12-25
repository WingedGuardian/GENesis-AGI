"""What a managed turn records on its session row (#5933, spec D7).

The launch write that records the Claude Code session id when the stream's first
``init`` event arrives, its bounded settle at finalize, and the run record finalize
writes in one statement. The managed runner (``managed_session``) calls them;
``reported`` is a helper of ``run_record``.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from genesis.db.crud import cc_sessions

logger = logging.getLogger(__name__)

# AM-1 (#5933): how long _finalize waits for the init-event write before it
# cancels it and writes the same values itself. It bounds only a stuck database
# write: the write is one short transaction, and a lock held longer than this is
# what the bound exists for. After cancelling, a further bounded wait: a cancelled
# aiosqlite write keeps its connection until the blocked statement returns
# (MEASURED), so the task is never awaited to completion.
INIT_WRITE_WAIT_S = 5.0
INIT_WRITE_CANCEL_WAIT_S = 1.0


async def record_launch(runner, request, sid, cc_session_id):
    """Record the CC session id (column and metadata) and the transcript path as
    soon as the init event arrives, so a restart mid-run still leaves them (D7).
    On an owned connection, beside the runtime connection's own writes."""
    import sqlite3

    from genesis.cc.direct_session import _transcript_path_for
    from genesis.cc.managed_fallback import database_path
    from genesis.db.connection import get_raw_db

    patch = {"cc_session_id": cc_session_id}
    transcript = _transcript_path_for(request, cc_session_id)
    if transcript:
        patch["transcript_path"] = transcript
    delay = 1.0
    while True:
        try:
            db = runner._session_manager.db
            async with get_raw_db(await database_path(db)) as owned:
                await cc_sessions.record_launch(
                    owned, sid, cc_session_id=cc_session_id, meta_patch=patch
                )
            return
        except asyncio.CancelledError:
            raise
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) and "busy" not in str(exc):
                logger.warning(
                    "Init-event record not written for %s; finalize will write it (exception=%s)",
                    sid[:8],
                    type(exc).__name__,
                )
                return
            # A busy or locked database clears; retry until it lands or finalize
            # cancels this task (it writes the same values itself).
            logger.info(
                "Init-event record for %s waiting on the database (%s); retrying",
                sid[:8],
                type(exc).__name__,
            )
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30.0)
        except Exception as exc:  # noqa: BLE001 - finalize writes the same values from memory
            logger.warning(
                "Init-event record not written for %s; finalize will write it (exception=%s)",
                sid[:8],
                type(exc).__name__,
            )
            return


async def settle_init_write(capture) -> None:
    """AM-1: wait a bounded time for the init write; past it, cancel and move on."""
    task = capture.init_task
    if task is None or task.done():
        return
    await asyncio.wait({task}, timeout=INIT_WRITE_WAIT_S)
    if not task.done():
        task.cancel()
        await asyncio.wait({task}, timeout=INIT_WRITE_CANCEL_WAIT_S)
    # Retrieve a late outcome whenever it lands, so it is never reported unhandled.
    task.add_done_callback(lambda t: t.cancelled() or t.exception())


def reported(result, capture):
    """(tokens, cost) Claude Code reported for the run; None where it reported none.

    The result event's figures win for tokens (spec AM-1: its `modelUsage` covers
    every agent; the run's own result counts the main agent only). A cost is
    reported only when one was given (D7.4); a reported 0 counts.
    """
    from genesis.cc.turn_capture import checked_cost, checked_counts

    # The run's own figures pass the same checks as the event's: an absurd count
    # would overflow SQLite's integer and leave finalize retrying its write.
    # They are used only when the capture saw no result event: when it saw one,
    # it checked that same event, and the run's figures fill a missing count
    # with 0, which would be recorded as a reported figure.
    tokens = capture.result_tokens
    if tokens is None and not capture.result_seen and (result.input_tokens or result.output_tokens):
        tokens = checked_counts(result.input_tokens, result.output_tokens)
    cost = checked_cost(result.cost_usd) if result.cost_usd else None
    if cost is None:
        cost = capture.result_cost
    return tokens, cost


async def run_record(request, result, state, capture, *, read_transcript=True, spawned=False):
    """What the run showed, folded into the result (D7). Returns the session-row
    columns and the metadata keys finalize writes in its one statement.

    One rule for every path: a column is written only for a figure Claude Code
    reported or the transcript measured. A turn that was never spawned and showed
    no stream made no model call, so its zeros are true (spec AM-2); past that, a
    missing figure is unknown and is left out (metadata says so), never written as 0.
    """
    from genesis.cc.direct_session import _transcript_path_for
    from genesis.cc.turn_capture import (
        checked_cost,
        checked_counts,
        is_session_id,
        transcript_usage,
    )

    columns: dict = {}
    extra: dict = {}
    started = capture.saw_stream or spawned
    if capture.saw_init:
        # The validated init id wins: only a UUID reaches the row (spec AM-2).
        result.cc_session_id = capture.cc_session_id
        columns["cc_session_id"] = capture.cc_session_id
        if capture.model:
            columns["model"] = capture.model
            # What ran, not what was asked for (a no-result exit reports the latter).
            result.model_used = capture.model
        else:
            extra["model_unverified"] = True
    else:
        if is_session_id(result.cc_session_id):
            columns["cc_session_id"] = result.cc_session_id
        else:
            result.cc_session_id = ""
        if started:
            extra["model_unverified"] = True
    tokens, cost = reported(result, capture)
    if tokens is None and not started:
        # No stream, no model call: its zeros are true (and checked like any figure).
        tokens = checked_counts(result.input_tokens, result.output_tokens) or (0, 0)
    if tokens is None:
        # D7.5: the transcript holds every finished message's final usage and
        # misses one in flight at the cut-off (MEASURED); a Workflow worker's last
        # message keeps its early figure. So its totals are a labelled lower bound; the stream holds only early snapshots (output
        # 5-40x low). A contained turn has no transcript and keeps the stream's.
        path = ""
        if read_transcript and capture.saw_init and is_session_id(result.cc_session_id):
            path = _transcript_path_for(request, result.cc_session_id)
        totals = await asyncio.to_thread(transcript_usage, Path(path)) if path else None
        if totals is not None:
            extra["transcript_usage"] = {**totals, "lower_bound": True}
            tokens = (totals["input_tokens"], totals["output_tokens"])
        else:
            if path:
                logger.warning(
                    "Transcript for %s unreadable; token columns left, stream lower bound recorded",
                    result.session_id[:8],
                )
            elif not request.contained_peer:
                logger.info(
                    "No init recorded for %s; token columns left, stream lower bound recorded",
                    result.session_id[:8],
                )
            extra["stream_usage"] = {**capture.usage_totals(), "lower_bound": True}
    if tokens is not None:
        result.input_tokens, result.output_tokens = tokens
        columns.update(input_tokens=tokens[0], output_tokens=tokens[1])
    if cost is None and not started:
        cost = checked_cost(result.cost_usd) or 0.0
    if cost is not None:
        result.cost_usd = cost
        columns["cost_usd"] = cost
    else:
        # Cost arrives only in the result event, which a cut-off run never sent.
        extra["cost_unknown"] = True
    return columns, extra


async def was_spawned(runner, session_id) -> bool:
    """Whether the turn's child was spawned (the spawn record). Unknown counts as
    spawned, so a failed read never turns an unknown figure into a known zero."""
    if session_id in getattr(runner, "_spawned_sessions", ()):
        return True
    try:
        row = await cc_sessions.get_by_id(runner._session_manager.db, session_id)
    except Exception:  # noqa: BLE001
        logger.debug("Spawn record unreadable for %s", session_id[:8], exc_info=True)
        return True
    # Imported here: managed_session imports this module at load time.
    from genesis.cc.managed_session import metadata

    return bool(metadata(row).get("execution_started")) if row else False
