"""A managed turn records what ran (#5933, D7 with AM-1; acceptance A-6).

Driven through the real managed runner with a fake invoker that feeds stream
events shaped like Claude Code 2.1.299's stream-json (MEASURED: ``init`` carries
``session_id`` and ``model``; split assistant lines repeat one ``message.id`` and
its usage; helper lines carry ``parent_tool_use_id``)."""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from genesis.cc import managed_session
from genesis.cc.direct_session import DirectSessionRunner
from genesis.cc.session_manager import SessionManager
from genesis.cc.turn_capture import TurnCapture
from genesis.cc.types import CCInvocation, StreamEvent
from genesis.db.crud import cc_sessions
from tests.test_cc.test_managed_session import output, prepare, request

CC_ID = "11111111-2222-4333-8444-555555555555"


def init(model="claude-opus-5-5", session=CC_ID, **extra):
    raw = {"type": "system", "subtype": "init", "session_id": session, **extra}
    if model is not None:
        raw["model"] = model
    return StreamEvent.from_raw(raw)


def assistant(mid, inp, out, *, parent=None, cache_read=0, cache_create=0):
    raw = {
        "type": "assistant",
        "parent_tool_use_id": parent,
        "message": {
            "id": mid,
            "content": [{"type": "text", "text": "t"}],
            "usage": {
                "input_tokens": inp,
                "output_tokens": out,
                "cache_read_input_tokens": cache_read,
                "cache_creation_input_tokens": cache_create,
            },
        },
    }
    return StreamEvent.from_raw(raw)


# --- the capture itself ------------------------------------------------------------


def test_first_init_only_and_its_model():
    cap = TurnCapture()
    assert cap.observe(init()) is True
    assert cap.observe(init(session="99999999-2222-4333-8444-555555555555", model="x")) is False
    assert (cap.cc_session_id, cap.model, cap.saw_init) == (CC_ID, "claude-opus-5-5", True)


def test_usage_counts_each_message_once_and_includes_helpers():
    cap = TurnCapture()
    for event in (
        assistant("m1", 2, 16, cache_read=100),
        assistant("m1", 2, 16, cache_read=100),  # split line of the same message
        assistant("m1", 2, 40, cache_read=100),  # a later, grown snapshot replaces
        assistant("h1", 5, 7, parent="toolu_helper", cache_create=30),
    ):
        cap.observe(event)
    assert cap.usage_totals() == {
        "input_tokens": 7,
        "output_tokens": 47,
        "cache_read_tokens": 100,
        "cache_creation_tokens": 30,
    }


def test_a_missing_usage_field_keeps_the_previous_snapshot():
    cap = TurnCapture()
    cap.observe(assistant("m1", 3, 9))
    raw = {
        "type": "assistant",
        "message": {"id": "m1", "content": [], "usage": {"output_tokens": 12}},
    }
    cap.observe(StreamEvent.from_raw(raw))
    assert cap.usage_totals()["input_tokens"] == 3
    assert cap.usage_totals()["output_tokens"] == 12


class _Boom:
    event_type = "init"

    @property
    def session_id(self):
        raise RuntimeError("synthetic: attribute access fails")


@pytest.mark.parametrize(
    "raw",
    [
        {"type": "assistant", "message": "not a dict"},
        {"type": "assistant", "message": {"id": "m", "usage": "bad"}},
        {"type": "assistant", "message": {"id": 5, "usage": {"input_tokens": -3}}},
        {"type": "system", "subtype": "init"},
        {"type": "result"},
    ],
)
def test_odd_events_never_raise(raw):
    cap = TurnCapture()
    # Built directly: the capture must survive what the stream parser hands it,
    # including shapes from_raw itself would not produce.
    cap.observe(StreamEvent(event_type=raw.get("subtype") or raw["type"], raw=raw))
    cap.observe(SimpleNamespace(event_type="assistant", raw=None))
    cap.observe(object())
    cap.observe(_Boom())  # an event whose attributes raise
    assert cap.usage_totals()["input_tokens"] == 0
    assert cap.saw_init is False


# --- through the managed runner -------------------------------------------------------


@pytest.fixture
async def native_file(file_db, tmp_path, monkeypatch):
    """The managed runner on a FILE database, so the owned-connection init write
    can open its own connection (an in-memory receipt is refused by design)."""
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    invoker = SimpleNamespace(run_streaming=AsyncMock(return_value=output()))
    manager = SessionManager(db=file_db)
    runtime = SimpleNamespace(
        _db=file_db,
        _autonomy_manager=SimpleNamespace(
            effective_level=AsyncMock(return_value=3),
            get_state=AsyncMock(return_value=None),
        ),
    )
    runner = DirectSessionRunner(
        invoker=invoker, session_manager=manager, runtime=runtime, config_builder=AsyncMock()
    )
    runner._build_invocation = lambda req, sid: CCInvocation(prompt=req.prompt)
    return runner, file_db, invoker


async def _settled(runner, sid):
    await asyncio.wait_for(asyncio.shield(runner._active[sid]), 20)
    await asyncio.sleep(0)


async def _row(db, sid):
    row = await cc_sessions.get_by_id(db, sid)
    return row, json.loads(row["metadata"])


async def test_init_is_recorded_while_the_turn_runs(native_file):
    """A-6: the session id column and transcript path land at the init event,
    before finalize, so a restart mid-run still leaves them recorded."""
    runner, db, invoker = native_file
    release = asyncio.Event()
    seen = {}

    async def run(invocation, on_event=None):
        await on_event(init())
        for _ in range(200):
            row, meta = await _row(db, sid)
            if row["cc_session_id"] == CC_ID:
                break
            await asyncio.sleep(0.02)
        seen.update(column=row["cc_session_id"], meta=meta)
        release.set()
        return output(session_id=CC_ID, cost_usd=0.2)

    invoker.run_streaming.side_effect = run
    req = request()
    sid = await prepare(db, req)
    await runner.adopt(sid, req)
    await _settled(runner, sid)
    assert seen["column"] == CC_ID
    assert seen["meta"]["cc_session_id"] == CC_ID
    assert seen["meta"]["transcript_path"].endswith(f"{CC_ID}.jsonl")
    row, meta = await _row(db, sid)
    assert row["model"] == "claude-opus-5-5"
    assert "model_unverified" not in meta and "cost_unknown" not in meta


async def test_a_deadline_cancel_keeps_what_the_stream_showed(native_file):
    """A-6: cancelled at the deadline after init and usage: id, transcript path and
    model kept, tokens summed once per message id, cost column untouched."""
    runner, db, invoker = native_file

    async def run(invocation, on_event=None):
        await on_event(init())
        await on_event(assistant("m1", 2, 16, cache_read=100))
        await on_event(assistant("m1", 2, 16, cache_read=100))
        await on_event(assistant("h1", 5, 7, parent="toolu_h"))
        await asyncio.Event().wait()

    invoker.run_streaming.side_effect = run
    req = request(timeout_s=2)
    sid = await prepare(db, req)
    await cc_sessions.set_turn_totals(db, sid, cost_usd=0.75, input_tokens=3, output_tokens=4)
    await runner.adopt(sid, req)
    await _settled(runner, sid)
    row, meta = await _row(db, sid)
    assert meta["error"] == "deadline_exceeded"
    assert row["cc_session_id"] == CC_ID
    assert meta["cc_session_id"] == CC_ID
    assert meta["transcript_path"].endswith(f"{CC_ID}.jsonl")
    assert row["model"] == "claude-opus-5-5"
    # AM-9: no transcript on disk here, so the stream's sums are kept only as a
    # labelled lower bound and the token columns stay as they were.
    assert (row["input_tokens"], row["output_tokens"]) == (3, 4)
    assert row["cost_usd"] == 0.75
    assert meta["cost_unknown"] is True
    assert meta["stream_usage"] == {
        "input_tokens": 7,
        "output_tokens": 23,
        "cache_read_tokens": 100,
        "cache_creation_tokens": 0,
        "lower_bound": True,
    }
    # Unknown figures are null in metadata, never 0 (D7.4, D7.5).
    assert meta["usage"] == {"cost_usd": None, "input_tokens": None, "output_tokens": None}


async def test_an_init_without_model_keeps_the_requested_model(native_file):
    runner, db, invoker = native_file

    async def run(invocation, on_event=None):
        await on_event(init(model=None))
        return output(session_id=CC_ID)

    invoker.run_streaming.side_effect = run
    req = request()
    sid = await prepare(db, req)
    await runner.adopt(sid, req)
    await _settled(runner, sid)
    row, meta = await _row(db, sid)
    assert row["model"] == str(req.model)
    assert meta["model_unverified"] is True


async def test_a_turn_that_never_launched_gets_no_stream_flags(native_file):
    runner, db, invoker = native_file
    req = request()
    past = (datetime.now(UTC) - timedelta(seconds=5)).isoformat()
    sid = await prepare(db, req, deadline_at=past)
    await runner.adopt(sid, req)
    await _settled(runner, sid)
    _row_, meta = await _row(db, sid)
    assert meta["error"] == "deadline_exceeded"
    for key in ("cost_unknown", "model_unverified", "stream_usage"):
        assert key not in meta
    invoker.run_streaming.assert_not_awaited()


async def test_a_stuck_init_write_is_cancelled_and_written_from_memory(native_file, monkeypatch):
    """AM-1: finalize waits a bounded time, cancels the stuck write, and writes the
    session id itself in its own statement."""
    runner, db, invoker = native_file
    monkeypatch.setattr(managed_session, "_INIT_WRITE_WAIT_S", 0.2)
    stuck = asyncio.Event()

    async def never(*_a, **_k):
        stuck.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(cc_sessions, "record_launch", never)

    async def run(invocation, on_event=None):
        await on_event(init())
        await stuck.wait()
        return output(session_id="")  # a result that carries no session id

    invoker.run_streaming.side_effect = run
    req = request()
    sid = await prepare(db, req)
    await runner.adopt(sid, req)
    await _settled(runner, sid)
    row, meta = await _row(db, sid)
    assert row["cc_session_id"] == CC_ID
    assert meta["cc_session_id"] == CC_ID
    assert meta["transcript_path"].endswith(f"{CC_ID}.jsonl")


async def test_a_write_blocked_on_the_lock_never_lands_after_finalize(file_db, tmp_path):
    """MEASURED shape (aiosqlite): a write cancelled while waiting at BEGIN IMMEDIATE
    never runs its UPDATE; the value finalize wrote survives."""
    import aiosqlite

    from genesis.db.connection import get_raw_db

    req = request()
    sid = await prepare(file_db, req)
    path = str(tmp_path / "genesis.db")
    holder = await aiosqlite.connect(path)
    await holder.execute("BEGIN IMMEDIATE")

    async def write():
        async with get_raw_db(path) as owned:
            await owned.execute("PRAGMA busy_timeout=5000")
            await cc_sessions.record_launch(
                owned, sid, cc_session_id="late", meta_patch={"cc_session_id": "late"}
            )

    task = asyncio.create_task(write())
    await asyncio.sleep(0.3)
    task.cancel()
    await asyncio.wait({task}, timeout=1)
    await holder.execute("UPDATE cc_sessions SET cc_session_id = 'final' WHERE id = ?", (sid,))
    await holder.commit()
    await asyncio.wait({task}, timeout=10)
    await holder.close()
    row = await cc_sessions.get_by_id(file_db, sid)
    assert row["cc_session_id"] == "final"


async def test_boot_reconcile_keeps_an_unknown_cost(native_file):
    """A row committed with cost_unknown, whose status write was lost: boot
    reconciliation restores tokens and leaves the cost column alone."""
    runner, db, _invoker = native_file
    req = request()
    sid = await prepare(
        db,
        req,
        native_state="failed",
        error="deadline_exceeded",
        execution_started=True,
        cost_unknown=True,
        usage={"cost_usd": 0.0, "input_tokens": 7, "output_tokens": 23},
    )
    await cc_sessions.set_turn_totals(db, sid, cost_usd=0.75, input_tokens=0, output_tokens=0)
    await managed_session.reconcile_orphans(db)
    row = await cc_sessions.get_by_id(db, sid)
    assert row["cost_usd"] == 0.75
    assert (row["input_tokens"], row["output_tokens"]) == (7, 23)


def _write_transcript(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records) + "not json\n")


def _msg(mid, inp, out, cr=0, cc=0):
    return {
        "type": "assistant",
        "message": {
            "id": mid,
            "usage": {
                "input_tokens": inp,
                "output_tokens": out,
                "cache_read_input_tokens": cr,
                "cache_creation_input_tokens": cc,
            },
        },
    }


def test_transcript_usage_takes_each_message_final_usage_with_helpers(tmp_path):
    from genesis.cc.turn_capture import transcript_usage

    main = tmp_path / "projects" / f"{CC_ID}.jsonl"
    _write_transcript(main, [_msg("m1", 2, 5, cr=10), _msg("m1", 2, 400, cr=10), {"type": "user"}])
    _write_transcript(
        main.parent / CC_ID / "subagents" / "agent-a.jsonl", [_msg("h1", 3, 90, cc=7)]
    )
    assert transcript_usage(main) == {
        "input_tokens": 5,
        "output_tokens": 490,
        "cache_read_tokens": 10,
        "cache_creation_tokens": 7,
    }
    assert transcript_usage(tmp_path / "missing.jsonl") is None


async def test_a_deadline_cancel_reads_tokens_from_the_transcript(native_file, tmp_path):
    """AM-9: a same-owner turn's token columns come from its transcript files."""
    from genesis.cc.direct_session import _transcript_path_for

    runner, db, invoker = native_file
    req = request(timeout_s=2)
    main = Path(_transcript_path_for(req, CC_ID))
    _write_transcript(main, [_msg("m1", 2, 1380, cr=500)])
    _write_transcript(main.parent / CC_ID / "subagents" / "agent-b.jsonl", [_msg("h1", 4, 20)])

    async def run(invocation, on_event=None):
        await on_event(init())
        await on_event(assistant("m1", 2, 35))  # the stream's early snapshot
        await asyncio.Event().wait()

    invoker.run_streaming.side_effect = run
    sid = await prepare(db, req)
    await runner.adopt(sid, req)
    await _settled(runner, sid)
    row, meta = await _row(db, sid)
    assert (row["input_tokens"], row["output_tokens"]) == (6, 1400)
    assert meta["transcript_usage"]["cache_read_tokens"] == 500
    # Exact for finished messages, missing any in flight at the cut-off (D7.5).
    assert meta["transcript_usage"]["lower_bound"] is True
    assert "stream_usage" not in meta
    assert meta["cost_unknown"] is True


async def test_a_contained_turn_keeps_only_a_lower_bound():
    from genesis.cc.direct_session import DirectSessionResult

    cap = TurnCapture()
    cap.observe(init())
    cap.observe(assistant("m1", 2, 35))
    columns, extra = await managed_session._run_record(
        SimpleNamespace(contained_peer=True), DirectSessionResult(session_id="x"), "failed", cap
    )
    assert "input_tokens" not in columns and "output_tokens" not in columns
    assert extra["stream_usage"]["lower_bound"] is True
    assert extra["cost_unknown"] is True
    assert columns["cc_session_id"] == CC_ID


async def test_a_cancel_after_the_result_event_keeps_its_figures(native_file):
    """SF-1: a deadline cancel that lands during the child's cleanup, after the
    result event, records that event's cost and tokens, not zeros."""
    runner, db, invoker = native_file
    result_event = StreamEvent.from_raw(
        {
            "type": "result",
            "result": "done",
            "total_cost_usd": 0.42,
            "usage": {"input_tokens": 11, "output_tokens": 300},
        }
    )

    async def run(invocation, on_event=None):
        await on_event(init())
        await on_event(result_event)
        await asyncio.Event().wait()  # cleanup outlasts the deadline

    invoker.run_streaming.side_effect = run
    req = request(timeout_s=2)
    sid = await prepare(db, req)
    await runner.adopt(sid, req)
    await _settled(runner, sid)
    row, meta = await _row(db, sid)
    assert meta["error"] == "deadline_exceeded"
    assert (row["cost_usd"], row["input_tokens"], row["output_tokens"]) == (0.42, 11, 300)
    assert "cost_unknown" not in meta and "stream_usage" not in meta


def test_a_malformed_transcript_line_is_skipped(tmp_path):
    from genesis.cc.turn_capture import transcript_usage

    main = tmp_path / f"{CC_ID}.jsonl"
    main.write_text("42\n" + json.dumps(_msg("m1", 1, 2)) + "\n[1, 2]\n")
    assert transcript_usage(main)["output_tokens"] == 2


async def test_finalize_commits_even_when_the_run_record_fails(native_file, monkeypatch):
    """A failure while folding in the run record never aborts finalization (which
    would keep the runner slot until the next boot); the fallback applies the same
    rule without the file read, so the reported figures still land."""
    runner, db, invoker = native_file
    real = managed_session._run_record

    async def broken(*args, read_transcript=True, **kwargs):
        if read_transcript:
            raise RuntimeError("synthetic: run record unavailable")
        return await real(*args, read_transcript=False, **kwargs)

    monkeypatch.setattr(managed_session, "_run_record", broken)

    async def run(invocation, on_event=None):
        await on_event(init())
        return output(session_id=CC_ID, cost_usd=0.2, input_tokens=3, output_tokens=4)

    invoker.run_streaming.side_effect = run
    req = request()
    sid = await prepare(db, req)
    await runner.adopt(sid, req)
    await _settled(runner, sid)
    row, meta = await _row(db, sid)
    assert row["status"] == "completed" and meta["native_state"] == "succeeded"
    assert (row["cost_usd"], row["input_tokens"], row["output_tokens"]) == (0.2, 3, 4)
    assert not runner._managed_slots


async def test_the_init_write_retries_a_busy_database(native_file, monkeypatch):
    """SF-3: a busy database delays the init write; it does not drop it."""
    import sqlite3

    runner, db, invoker = native_file
    real = cc_sessions.record_launch
    attempts = []

    async def flaky(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            raise sqlite3.OperationalError("database is locked")
        return await real(*args, **kwargs)

    monkeypatch.setattr(cc_sessions, "record_launch", flaky)
    seen = {}

    async def run(invocation, on_event=None):
        await on_event(init())
        for _ in range(250):
            row = await cc_sessions.get_by_id(db, sid)
            if row["cc_session_id"] == CC_ID:
                break
            await asyncio.sleep(0.02)
        seen["column"] = row["cc_session_id"]
        return output(session_id=CC_ID)

    invoker.run_streaming.side_effect = run
    req = request()
    sid = await prepare(db, req)
    await runner.adopt(sid, req)
    await _settled(runner, sid)
    assert len(attempts) == 2
    assert seen["column"] == CC_ID


def test_an_oversized_count_is_not_a_count(tmp_path):
    """Security W1: a count past the bound is dropped, and totals that would pass
    it make the transcript read None, so no write can overflow SQLite's integer
    and leave finalize retrying."""
    from genesis.cc.turn_capture import transcript_usage

    cap = TurnCapture()
    cap.observe(assistant("m1", 2**63, 5))
    assert cap.usage_totals()["input_tokens"] == 0
    main = tmp_path / f"{CC_ID}.jsonl"
    _write_transcript(main, [_msg("m1", 2**63, 5)])
    assert transcript_usage(main)["input_tokens"] == 0
    _write_transcript(main, [_msg(f"m{i}", 2**53 - 1, 1) for i in range(2)])
    assert transcript_usage(main) is None


def test_only_regular_transcript_files_are_read(tmp_path):
    from genesis.cc.turn_capture import transcript_usage

    main = tmp_path / f"{CC_ID}.jsonl"
    _write_transcript(main, [_msg("m1", 1, 2)])
    elsewhere = tmp_path / "elsewhere.jsonl"
    _write_transcript(elsewhere, [_msg("x1", 100, 100)])
    helpers = main.parent / CC_ID / "subagents"
    helpers.mkdir(parents=True)
    (helpers / "linked.jsonl").symlink_to(elsewhere)
    assert transcript_usage(main)["output_tokens"] == 2
    linked_main = tmp_path / "linked-main.jsonl"
    linked_main.symlink_to(main)
    assert transcript_usage(linked_main) is None


def test_an_init_id_that_is_not_a_uuid_is_not_recorded():
    """Security N1: the id names the transcript file, so only a UUID is kept."""
    cap = TurnCapture()
    assert cap.observe(init(session="../../x")) is False
    assert (cap.saw_init, cap.cc_session_id) == (False, "")
    assert cap.observe(init()) is True


def test_a_helpers_last_message_takes_its_tool_result_usage(tmp_path):
    """D7.5: a helper's file keeps its last message's early snapshot; the main
    transcript's Agent tool result carries the final usage and replaces it. A
    helper with no tool result yet keeps its file's figure (a lower bound)."""
    from genesis.cc.turn_capture import transcript_usage

    main = tmp_path / f"{CC_ID}.jsonl"
    final = {
        "input_tokens": 2,
        "output_tokens": 109,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 50,
    }
    _write_transcript(
        main,
        [
            _msg("m1", 1, 30),
            {"type": "user", "toolUseResult": {"agentId": "a1", "usage": final}},
            {"type": "user", "toolUseResult": "Async agent launched"},
        ],
    )
    helpers = main.parent / CC_ID / "subagents"
    _write_transcript(helpers / "agent-a1.jsonl", [_msg("h1", 4, 60), _msg("h2", 2, 25, cc=50)])
    _write_transcript(helpers / "agent-a2.jsonl", [_msg("b1", 3, 8)])
    assert transcript_usage(main) == {
        "input_tokens": 1 + 4 + 2 + 3,
        "output_tokens": 30 + 60 + 109 + 8,
        "cache_read_tokens": 0,
        "cache_creation_tokens": 50,
    }


async def test_a_result_event_without_cost_leaves_the_cost_unknown(native_file):
    """D7.4: a cancel after a result event that reported tokens but no cost
    records the tokens and marks the cost unknown, never 0.0."""
    runner, db, invoker = native_file
    result_event = StreamEvent.from_raw(
        {"type": "result", "result": "done", "usage": {"input_tokens": 11, "output_tokens": 300}}
    )

    async def run(invocation, on_event=None):
        await on_event(init())
        await on_event(result_event)
        await asyncio.Event().wait()

    invoker.run_streaming.side_effect = run
    req = request(timeout_s=2)
    sid = await prepare(db, req)
    await cc_sessions.set_turn_totals(db, sid, cost_usd=0.75, input_tokens=3, output_tokens=4)
    await runner.adopt(sid, req)
    await _settled(runner, sid)
    row, meta = await _row(db, sid)
    assert (row["input_tokens"], row["output_tokens"]) == (11, 300)
    assert row["cost_usd"] == 0.75
    assert meta["cost_unknown"] is True


async def test_an_unreadable_transcript_is_logged(native_file, caplog):
    """D7.5: a same-owner turn whose transcript cannot be read falls back to the
    stream lower bound and says so."""
    runner, db, invoker = native_file

    async def run(invocation, on_event=None):
        await on_event(init())
        await asyncio.Event().wait()

    invoker.run_streaming.side_effect = run
    req = request(timeout_s=2)
    sid = await prepare(db, req)
    with caplog.at_level("WARNING", logger="genesis.cc.managed_session"):
        await runner.adopt(sid, req)
        await _settled(runner, sid)
    _, meta = await _row(db, sid)
    assert meta["stream_usage"]["lower_bound"] is True
    assert any("unreadable" in r.getMessage() for r in caplog.records)


async def test_the_fallback_never_writes_an_unreported_zero_cost(native_file, monkeypatch):
    runner, db, invoker = native_file

    async def broken(*_a, **_k):
        raise RuntimeError("synthetic: run record unavailable")

    monkeypatch.setattr(managed_session, "_run_record", broken)

    async def run(invocation, on_event=None):
        await on_event(init())
        await asyncio.Event().wait()

    invoker.run_streaming.side_effect = run
    req = request(timeout_s=2)
    sid = await prepare(db, req)
    await cc_sessions.set_turn_totals(db, sid, cost_usd=0.75, input_tokens=3, output_tokens=4)
    await runner.adopt(sid, req)
    await _settled(runner, sid)
    row, meta = await _row(db, sid)
    assert (row["cost_usd"], row["input_tokens"], row["output_tokens"]) == (0.75, 3, 4)
    assert meta["cost_unknown"] is True
    assert meta["usage"] == {"cost_usd": None, "input_tokens": None, "output_tokens": None}


async def test_record_launch_leaves_unreadable_metadata_whole(file_db):
    req = request()
    sid = await prepare(file_db, req)
    await file_db.execute("UPDATE cc_sessions SET metadata = ? WHERE id = ?", ("{broken", sid))
    await file_db.commit()
    assert not await cc_sessions.record_launch(
        file_db, sid, cc_session_id=CC_ID, meta_patch={"cc_session_id": CC_ID}
    )
    row = await cc_sessions.get_by_id(file_db, sid)
    assert row["metadata"] == "{broken" and not row["cc_session_id"]


async def test_a_lasting_database_error_is_not_retried(native_file, monkeypatch):
    import sqlite3

    runner, db, invoker = native_file
    attempts = []

    async def failing(*args, **kwargs):
        attempts.append(1)
        raise sqlite3.OperationalError("attempt to write a readonly database")

    monkeypatch.setattr(cc_sessions, "record_launch", failing)

    async def run(invocation, on_event=None):
        await on_event(init())
        await asyncio.sleep(0.5)
        return output(session_id=CC_ID)

    invoker.run_streaming.side_effect = run
    req = request()
    sid = await prepare(db, req)
    await runner.adopt(sid, req)
    await _settled(runner, sid)
    assert len(attempts) == 1


async def test_a_completed_run_whose_result_has_no_cost_leaves_it_unknown(native_file):
    """D7.4: a cost is known only when reported. A completed run whose result
    event carried tokens and no cost keeps its cost column and says so."""
    runner, db, invoker = native_file
    result_event = StreamEvent.from_raw(
        {"type": "result", "result": "done", "usage": {"input_tokens": 11, "output_tokens": 300}}
    )

    async def run(invocation, on_event=None):
        await on_event(init())
        await on_event(result_event)
        return output(session_id=CC_ID, input_tokens=11, output_tokens=300)

    invoker.run_streaming.side_effect = run
    req = request()
    sid = await prepare(db, req)
    await cc_sessions.set_turn_totals(db, sid, cost_usd=0.75, input_tokens=3, output_tokens=4)
    await runner.adopt(sid, req)
    await _settled(runner, sid)
    row, meta = await _row(db, sid)
    assert meta["native_state"] == "succeeded"
    assert (row["input_tokens"], row["output_tokens"]) == (11, 300)
    assert row["cost_usd"] == 0.75
    assert meta["cost_unknown"] is True


async def test_a_reported_zero_cost_is_a_known_cost(native_file):
    """D7.4: a result event that reports cost 0 is a report, not an unknown."""
    runner, db, invoker = native_file
    result_event = StreamEvent.from_raw(
        {
            "type": "result",
            "result": "done",
            "total_cost_usd": 0,
            "usage": {"input_tokens": 11, "output_tokens": 300},
        }
    )

    async def run(invocation, on_event=None):
        await on_event(init())
        await on_event(result_event)
        return output(session_id=CC_ID, input_tokens=11, output_tokens=300)

    invoker.run_streaming.side_effect = run
    req = request()
    sid = await prepare(db, req)
    await cc_sessions.set_turn_totals(db, sid, cost_usd=0.75, input_tokens=3, output_tokens=4)
    await runner.adopt(sid, req)
    await _settled(runner, sid)
    row, meta = await _row(db, sid)
    assert row["cost_usd"] == 0.0
    assert "cost_unknown" not in meta


async def test_a_completed_row_counts_every_agent_from_model_usage(native_file):
    """Spec AM-1: the result's `usage` counts the main agent only; `modelUsage`
    covers every agent, so a managed row's token columns take its sums."""
    runner, db, invoker = native_file
    result_event = StreamEvent.from_raw(
        {
            "type": "result",
            "result": "done",
            "total_cost_usd": 0.12,
            "usage": {"input_tokens": 4, "output_tokens": 162},
            "modelUsage": {
                "claude-sonnet-5-5": {"inputTokens": 4, "outputTokens": 162},
                "claude-haiku-5-5": {"inputTokens": 2, "outputTokens": 55},
            },
        }
    )

    async def run(invocation, on_event=None):
        await on_event(init())
        await on_event(result_event)
        return output(session_id=CC_ID, cost_usd=0.12, input_tokens=4, output_tokens=162)

    invoker.run_streaming.side_effect = run
    req = request()
    sid = await prepare(db, req)
    await runner.adopt(sid, req)
    await _settled(runner, sid)
    row, meta = await _row(db, sid)
    assert (row["input_tokens"], row["output_tokens"]) == (6, 217)
    assert meta["usage"] == {"cost_usd": 0.12, "input_tokens": 6, "output_tokens": 217}


def test_partial_model_usage_falls_back_to_usage():
    """A `modelUsage` entry without counts is not whole: keep the `usage` figures."""
    cap = TurnCapture()
    cap.observe(
        StreamEvent.from_raw(
            {
                "type": "result",
                "usage": {"input_tokens": 4, "output_tokens": 162},
                "modelUsage": {
                    "a": {"inputTokens": 4, "outputTokens": 162},
                    "b": {"inputTokens": 2},
                },
            }
        )
    )
    assert cap.result_tokens == (4, 162)


async def test_boot_reconcile_keeps_unknown_tokens(native_file):
    """A row committed with only the stream's lower bound has null tokens in
    `usage`; boot reconciliation leaves its token columns as they were."""
    runner, db, _invoker = native_file
    req = request()
    sid = await prepare(
        db,
        req,
        native_state="failed",
        error="deadline_exceeded",
        execution_started=True,
        cost_unknown=True,
        stream_usage={"input_tokens": 7, "output_tokens": 23, "lower_bound": True},
        usage={"cost_usd": None, "input_tokens": None, "output_tokens": None},
    )
    await cc_sessions.set_turn_totals(db, sid, cost_usd=0.75, input_tokens=3, output_tokens=4)
    await managed_session.reconcile_orphans(db)
    row = await cc_sessions.get_by_id(db, sid)
    assert (row["cost_usd"], row["input_tokens"], row["output_tokens"]) == (0.75, 3, 4)


async def test_an_unrecorded_init_never_writes_an_unreported_cost(native_file):
    """D7.4 with no recorded init (here an id that is not a UUID): a cut-off
    run's cost column is not written."""
    runner, db, invoker = native_file

    async def run(invocation, on_event=None):
        await on_event(init(session="not-a-uuid"))
        await asyncio.Event().wait()

    invoker.run_streaming.side_effect = run
    req = request(timeout_s=2)
    sid = await prepare(db, req)
    await cc_sessions.set_turn_totals(db, sid, cost_usd=0.75, input_tokens=3, output_tokens=4)
    await runner.adopt(sid, req)
    await _settled(runner, sid)
    row, meta = await _row(db, sid)
    # It started (its stream showed events), so its missing figures are unknown:
    # no column is written and metadata says so.
    assert (row["cost_usd"], row["input_tokens"], row["output_tokens"]) == (0.75, 3, 4)
    assert meta["cost_unknown"] is True
    assert meta["stream_usage"]["lower_bound"] is True
    assert meta["usage"] == {"cost_usd": None, "input_tokens": None, "output_tokens": None}


def test_a_transcript_line_too_deep_to_parse_is_a_missing_figure(tmp_path):
    """A line json cannot parse without exhausting the stack (RecursionError) makes
    the main transcript unreadable, never an exception out of the read."""
    from genesis.cc.turn_capture import transcript_usage

    main = tmp_path / f"{CC_ID}.jsonl"
    main.write_text(json.dumps(_msg("m1", 1, 2)) + "\n" + "[" * 200_000 + "\n")
    assert transcript_usage(main) is None
    helpers = tmp_path / CC_ID / "subagents"
    helpers.mkdir(parents=True)
    main.write_text(json.dumps(_msg("m1", 1, 2)) + "\n")
    (helpers / "agent-x.jsonl").write_text("[" * 200_000 + "\n")
    assert transcript_usage(main)["output_tokens"] == 2


def test_a_pipe_in_place_of_a_transcript_is_not_read(tmp_path):
    """A FIFO is never opened for reading in a way that blocks."""
    import os

    from genesis.cc.turn_capture import transcript_usage

    main = tmp_path / f"{CC_ID}.jsonl"
    os.mkfifo(main)
    # A blocking open would hang here: run it on a thread and fail fast instead.
    outcome = []
    reader = threading.Thread(target=lambda: outcome.append(transcript_usage(main)), daemon=True)
    reader.start()
    reader.join(timeout=5)
    if reader.is_alive():
        with open(main, "w"):  # release the blocked reader before failing
            pass
        pytest.fail("opening a pipe in place of a transcript blocked")
    assert outcome == [None]


async def test_a_no_result_exit_records_the_model_that_ran(native_file):
    """A run that exits without a result reports the requested model; metadata
    `model_used` takes the one the init event reported, matching the column."""
    from genesis.cc.types import CCOutput

    runner, db, invoker = native_file

    async def run(invocation, on_event=None):
        await on_event(init(model="claude-opus-5-5"))
        out = output(session_id="", model_used="sonnet", input_tokens=0, output_tokens=0)
        return CCOutput(**{**out.__dict__, "result_received": False})

    invoker.run_streaming.side_effect = run
    req = request()
    sid = await prepare(db, req)
    await runner.adopt(sid, req)
    await _settled(runner, sid)
    row, meta = await _row(db, sid)
    assert row["model"] == "claude-opus-5-5"
    assert meta["model_used"] == "claude-opus-5-5"


def test_model_usage_totals_need_every_model_whole():
    from genesis.cc.turn_capture import _model_usage_totals

    assert _model_usage_totals({"a": {"inputTokens": 4, "outputTokens": 162}}) == (4, 162)
    assert (
        _model_usage_totals({"a": {"inputTokens": 4, "outputTokens": 162}, "b": {"inputTokens": 2}})
        is None
    )
    assert _model_usage_totals({"a": {"outputTokens": 9}}) is None
    assert _model_usage_totals({"a": "x"}) is None
    assert _model_usage_totals({}) is None


async def test_an_absurd_figure_from_the_run_itself_is_not_reported(native_file):
    """The run's own result passes the capture's checks: a count past the bound
    or a cost that is not a finite non-negative number is not reported, and the
    receipt still commits (an overflowing write would retry forever)."""
    runner, db, invoker = native_file

    async def run(invocation, on_event=None):
        await on_event(init())
        return output(session_id=CC_ID, cost_usd=float("nan"), input_tokens=2**63, output_tokens=5)

    invoker.run_streaming.side_effect = run
    req = request()
    sid = await prepare(db, req)
    await cc_sessions.set_turn_totals(db, sid, cost_usd=0.75, input_tokens=3, output_tokens=4)
    await runner.adopt(sid, req)
    await _settled(runner, sid)
    row, meta = await _row(db, sid)
    assert row["status"] == "completed"
    assert (row["cost_usd"], row["input_tokens"], row["output_tokens"]) == (0.75, 3, 4)
    assert meta["cost_unknown"] is True
    assert meta["usage"] == {"cost_usd": None, "input_tokens": None, "output_tokens": None}


async def test_a_run_that_never_started_writes_only_checked_zeros(native_file):
    """A run whose stream showed nothing made no model call: it records zeros,
    and an absurd figure in its output is not written (it would overflow)."""
    runner, db, invoker = native_file
    invoker.run_streaming.side_effect = None
    invoker.run_streaming.return_value = output(
        session_id=CC_ID, cost_usd=float("nan"), input_tokens=2**63, output_tokens=5
    )
    req = request()
    sid = await prepare(db, req)
    await cc_sessions.set_turn_totals(db, sid, cost_usd=0.75, input_tokens=3, output_tokens=4)
    await runner.adopt(sid, req)
    await _settled(runner, sid)
    row, meta = await _row(db, sid)
    assert (row["cost_usd"], row["input_tokens"], row["output_tokens"]) == (0.0, 0, 0)
    assert "cost_unknown" not in meta


async def test_a_spawned_turn_with_no_stream_is_unknown_not_zero(native_file):
    """Spec AM-2: a child that was spawned but showed no events may have made a
    model call, so its figures are unknown, not a known zero."""
    runner, db, invoker = native_file

    async def run(invocation, on_event=None):
        runner._spawned_sessions.add(sid)
        await asyncio.Event().wait()

    invoker.run_streaming.side_effect = run
    req = request(timeout_s=2)
    sid = await prepare(db, req)
    await cc_sessions.set_turn_totals(db, sid, cost_usd=0.75, input_tokens=3, output_tokens=4)
    await runner.adopt(sid, req)
    await _settled(runner, sid)
    row, meta = await _row(db, sid)
    assert (row["cost_usd"], row["input_tokens"], row["output_tokens"]) == (0.75, 3, 4)
    assert meta["cost_unknown"] is True
    assert meta["model_unverified"] is True


async def test_a_run_id_that_is_not_a_uuid_never_reaches_the_row(native_file):
    """Spec AM-2: with no recorded init, the run's own session id is kept only in
    UUID form; nothing builds a transcript path from anything else."""
    runner, db, invoker = native_file

    async def run(invocation, on_event=None):
        await on_event(init(session="../../x"))
        return output(session_id="../../x", cost_usd=0.1, input_tokens=2, output_tokens=3)

    invoker.run_streaming.side_effect = run
    req = request()
    sid = await prepare(db, req)
    await runner.adopt(sid, req)
    await _settled(runner, sid)
    row, meta = await _row(db, sid)
    assert not row["cc_session_id"]
    assert not meta.get("cc_session_id") and not meta.get("transcript_path")
    assert meta["model_unverified"] is True


def test_a_linked_helper_directory_is_not_followed(tmp_path):
    from genesis.cc.turn_capture import transcript_usage

    main = tmp_path / f"{CC_ID}.jsonl"
    _write_transcript(main, [_msg("m1", 1, 2)])
    elsewhere = tmp_path / "elsewhere"
    _write_transcript(elsewhere / "agent-x.jsonl", [_msg("x1", 100, 100)])
    (tmp_path / CC_ID).mkdir()
    (tmp_path / CC_ID / "subagents").symlink_to(elsewhere)
    assert transcript_usage(main)["output_tokens"] == 2


async def test_a_uuid_run_id_without_init_reaches_column_and_metadata(native_file):
    """Spec AM-2(b): with no captured init, a UUID id from the run itself is
    recorded on the column and in metadata alike."""
    runner, db, invoker = native_file
    invoker.run_streaming.side_effect = None
    invoker.run_streaming.return_value = output(
        session_id=CC_ID, cost_usd=0.1, input_tokens=2, output_tokens=3
    )
    req = request()
    sid = await prepare(db, req)
    await runner.adopt(sid, req)
    await _settled(runner, sid)
    row, meta = await _row(db, sid)
    assert row["cc_session_id"] == CC_ID == meta["cc_session_id"]


def test_a_workflow_workers_transcript_counts_toward_the_totals(tmp_path):
    """Claude Code keeps a Workflow worker's transcript one level deeper, in
    `subagents/workflows/<id>/agent-<id>.jsonl` beside a `journal.jsonl`: a
    finished worker's recorded tokens count (its last message at its file's
    figure, a lower bound), and the journal is not a transcript."""
    from genesis.cc.turn_capture import transcript_usage

    main = tmp_path / f"{CC_ID}.jsonl"
    _write_transcript(main, [_msg("m1", 1, 100)])
    helpers = tmp_path / CC_ID / "subagents"
    _write_transcript(helpers / "agent-b.jsonl", [_msg("h1", 2, 50)])
    workflow = helpers / "workflows" / "wf_one"
    _write_transcript(workflow / "agent-w.jsonl", [_msg("w1", 3, 400, cr=9)])
    _write_transcript(workflow / "journal.jsonl", [_msg("j1", 70, 7000)])
    elsewhere = tmp_path / "elsewhere"
    _write_transcript(elsewhere / "agent-x.jsonl", [_msg("x1", 80, 8000)])
    (helpers / "workflows" / "wf_linked").symlink_to(elsewhere)  # not entered
    assert transcript_usage(main) == {
        "input_tokens": 1 + 2 + 3,
        "output_tokens": 100 + 50 + 400,
        "cache_read_tokens": 9,
        "cache_creation_tokens": 0,
    }


async def test_a_result_without_an_input_count_is_not_a_reported_zero(native_file):
    """A result event with an output count but no input count (and no whole
    `modelUsage`) reported no token pair. The run's own result fills the
    missing input with 0; that 0 is not recorded as reported, and the columns
    take the transcript's labelled lower bound instead."""
    from genesis.cc.direct_session import _transcript_path_for

    runner, db, invoker = native_file
    req = request()
    main = Path(_transcript_path_for(req, CC_ID))
    _write_transcript(main, [_msg("m1", 13, 42)])
    result_event = StreamEvent.from_raw(
        {"type": "result", "result": "done", "usage": {"output_tokens": 42}}
    )

    async def run(invocation, on_event=None):
        await on_event(init())
        await on_event(result_event)
        return output(session_id=CC_ID, input_tokens=0, output_tokens=42)

    invoker.run_streaming.side_effect = run
    sid = await prepare(db, req)
    await runner.adopt(sid, req)
    await _settled(runner, sid)
    row, meta = await _row(db, sid)
    assert (row["input_tokens"], row["output_tokens"]) == (13, 42)
    assert meta["transcript_usage"]["lower_bound"] is True


def test_a_session_id_with_a_trailing_newline_is_not_a_uuid():
    """`$` with re.match also matches before a final newline; the id names the
    transcript file, so it must be the UUID and nothing else."""
    from genesis.cc.turn_capture import is_session_id

    assert is_session_id(CC_ID) is True
    assert is_session_id(CC_ID + "\n") is False
    cap = TurnCapture()
    assert cap.observe(init(session=CC_ID + "\n")) is False
    assert (cap.saw_init, cap.cc_session_id) == (False, "")
