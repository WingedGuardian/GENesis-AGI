"""``segment: incremental`` (#4813): the builder judges only what follows the marker.

Drives the real ``run_extraction_cycle`` and the real rebuild drain on an
in-memory database, faking only the transcript parse, the struggle score and the
builder call (as test_lesson_builder_cap and test_lesson_segment_shadow do).
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import aiosqlite
import pytest

import genesis.learning.procedural.incremental as inc
import genesis.learning.procedural.judge as jm
import genesis.learning.procedural.lesson_builder_config as lbc
import genesis.learning.procedural.struggle_detector as sd
from genesis.db.crud import cc_sessions as sessions_crud
from genesis.db.crud import deferred_work as dw_crud
from genesis.db.schema import create_all_tables
from genesis.memory import extraction_job as ej

CC = "inc-session"


@pytest.fixture
async def db():
    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = aiosqlite.Row
    await create_all_tables(conn)
    yield conn
    await conn.close()


@pytest.fixture(autouse=True)
def out_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("GENESIS_OUTPUT_DIR", str(tmp_path / "out"))


def _tool(n, *, result=True, args=None):
    return {
        "turn": n,
        "type": "tool",
        "tool": "Bash",
        "args_summary": args or f"cmd {n}",
        "outcome": "ok" if result else "error",
        "error_text": "",
        "tool_use_id": f"t{n}",
        "has_result": result,
    }


class _Builder:
    """Records each call's part (turns), context, origin and cap; stores nothing."""

    def __init__(self, result=None, raises=None):
        self.calls, self.result, self.raises = [], result or [], raises

    async def __call__(
        self,
        db,
        spine,
        haystack,
        score,
        router,
        *,
        source_session_id,
        max_new,
        shadow=False,
        context_text=None,
        origin_class=None,
    ):
        self.calls.append(
            {
                "turns": [e["turn"] for e in spine],
                "context": context_text,
                "origin": origin_class,
                "max_new": max_new,
                "shadow": shadow,
            }
        )
        if self.raises:
            raise self.raises
        return list(self.result)


def _setup(monkeypatch, *, spine, mode="live", segment="incremental", score=0.9, builder=None):
    monkeypatch.setattr(lbc, "load_config", lambda: {"mode": mode, "segment": segment})
    monkeypatch.setattr(sd, "build_spine_and_haystack", lambda p, **_: ([dict(e) for e in spine], "hay"))
    monkeypatch.setattr(sd, "score_struggle", score if callable(score) else (lambda s: score))
    builder = builder or _Builder()
    monkeypatch.setattr(jm, "judge_multi_procedure", builder)
    return builder


async def _seed(db, tmp_path):
    now = datetime.now(UTC).isoformat()
    await db.execute(
        "INSERT INTO cc_sessions (id, session_type, model, cc_session_id, source_tag,"
        " started_at, last_activity_at, status, last_extracted_line)"
        " VALUES ('s1', 'foreground', 'm', ?, 'foreground', ?, ?, 'active', 0)",
        (CC, now, now),
    )
    await db.commit()
    _append(tmp_path)


def _append(tmp_path, n=2):
    with (tmp_path / f"{CC}.jsonl").open("a") as f:
        for i in range(n):
            f.write(
                json.dumps(
                    {
                        "type": "user",
                        "uuid": uuid.uuid4().hex,
                        "timestamp": "2026-11-01T12:00:00Z",
                        "message": {
                            "role": "user",
                            "content": [{"type": "text", "text": f"step {i}"}],
                        },
                    }
                )
                + "\n"
            )


async def _cycle(db, tmp_path):
    router = AsyncMock()
    router.route_call = AsyncMock(
        return_value=MagicMock(
            success=True,
            content='{"extractions": []}',
            call_site_id="x",
            error=None,
        )
    )
    return await ej.run_extraction_cycle(
        db=db, store=AsyncMock(), router=router, transcript_dir=tmp_path
    )


async def _drain(db, tmp_path):
    await ej._drain_procedure_rebuilds(
        db=db,
        router=MagicMock(),
        transcript_dir=tmp_path,
        summary={},
        max_procedures_per_session=7,
    )


async def _marker(db):
    return await sessions_crud.get_lesson_built_through(db, "s1")


async def _items(db, status=None):
    sql = "SELECT * FROM deferred_work_queue WHERE work_type='procedure_rebuild'"
    rows = [dict(r) for r in await (await db.execute(sql)).fetchall()]
    return [r for r in rows if status is None or r["status"] == status]


SPINE = [_tool(1), _tool(2), _tool(3)]


# ── Stream 1 ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_only_the_new_part_is_judged_and_the_marker_moves(db, tmp_path, monkeypatch):
    builder = _setup(monkeypatch, spine=SPINE)
    await _seed(db, tmp_path)
    await _cycle(db, tmp_path)
    assert [c["turns"] for c in builder.calls] == [[1, 2, 3]]
    assert builder.calls[0]["shadow"] is False and builder.calls[0]["max_new"] == 7
    assert await _marker(db) == "t3"

    _setup(monkeypatch, spine=[*SPINE, _tool(4), _tool(5)], builder=builder)
    _append(tmp_path)
    await _cycle(db, tmp_path)
    assert builder.calls[1]["turns"] == [4, 5]
    assert "[T=3]" in builder.calls[1]["context"] and "[T=4]" not in builder.calls[1]["context"]
    assert await _marker(db) == "t5"
    assert await _items(db) == []


@pytest.mark.asyncio
async def test_the_origin_comes_from_the_whole_spine(db, tmp_path, monkeypatch):
    """An external read earlier in the session still marks a later part."""
    builder = _setup(monkeypatch, spine=SPINE)
    await _seed(db, tmp_path)
    await _cycle(db, tmp_path)
    external = [_tool(1) | {"tool": "WebFetch"}, _tool(2), _tool(3), _tool(4)]
    _setup(monkeypatch, spine=external, builder=builder)
    _append(tmp_path)
    await _cycle(db, tmp_path)
    assert builder.calls[1]["turns"] == [4]
    assert builder.calls[1]["origin"] == sd.derive_session_origin(external)
    assert builder.calls[1]["origin"] != sd.derive_session_origin([_tool(4)])


@pytest.mark.asyncio
async def test_a_part_below_threshold_moves_the_marker_without_a_build(db, tmp_path, monkeypatch):
    builder = _setup(monkeypatch, spine=SPINE, score=0.0)
    await _seed(db, tmp_path)
    await _cycle(db, tmp_path)
    assert builder.calls == []
    assert await _marker(db) == "t3"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [jm.ProcedureBuilderUnavailable("down"), TimeoutError(), RuntimeError("bug")],
)
async def test_a_failed_build_holds_the_marker_and_queues_one_continue(
    db,
    tmp_path,
    monkeypatch,
    error,
):
    _setup(monkeypatch, spine=SPINE, builder=_Builder(raises=error))
    await _seed(db, tmp_path)
    await _cycle(db, tmp_path)
    _append(tmp_path)
    await _cycle(db, tmp_path)
    assert await _marker(db) is None
    (item,) = await _items(db, "pending")
    assert json.loads(item["payload_json"]) == {
        "session_id": "s1",
        "cc_session_id": CC,
        "trigger": "score",
    }


@pytest.mark.asyncio
async def test_a_spent_cap_holds_and_queues_without_a_build(db, tmp_path, monkeypatch):
    builder = _setup(monkeypatch, spine=SPINE)
    for _ in range(7):
        await db.execute(
            "INSERT INTO procedural_memory (id, task_type, principle, steps, tools_used,"
            " context_tags, created_at, source) VALUES (?, 't', 'p', '[]', '[]', '[]', ?, ?)",
            (uuid.uuid4().hex, datetime.now(UTC).isoformat(), json.dumps({"session_id": CC})),
        )
    await db.commit()
    await _seed(db, tmp_path)
    await _cycle(db, tmp_path)
    assert builder.calls == [] and await _marker(db) is None
    assert len(await _items(db, "pending")) == 1


@pytest.mark.asyncio
async def test_a_long_backlog_is_judged_four_parts_per_run(db, tmp_path, monkeypatch):
    spine = [_tool(i, args="x" * 200) for i in range(1, 21)]
    per = len(sd.judge_line(spine[0])) + 1
    monkeypatch.setattr(sd, "_MAX_SPINE_CHARS", per * 3)
    builder = _setup(monkeypatch, spine=spine)
    await _seed(db, tmp_path)
    await _cycle(db, tmp_path)
    assert len(builder.calls) == inc._PARTS_PER_RUN
    assert builder.calls[0]["turns"] == [1, 2, 3]
    judged = [t for c in builder.calls for t in c["turns"]]
    assert judged == list(range(1, len(judged) + 1))  # contiguous, none twice
    assert await _marker(db) == f"t{judged[-1]}"
    assert len(await _items(db, "pending")) == 1


@pytest.mark.asyncio
async def test_candidates_count_for_the_part_reaching_the_end(db, tmp_path, monkeypatch):
    """The chunk path flags the latest messages; with no struggle score the part
    that reaches the end is still built, and the queued item remembers why."""
    builder = _setup(monkeypatch, spine=SPINE, score=0.0)
    await _seed(db, tmp_path)
    marker_parts = await inc._judge_from_marker(
        db,
        "s1",
        CC,
        [dict(e) for e in SPINE],
        "hay",
        MagicMock(),
        marker=None,
        transcript_path=tmp_path / f"{CC}.jsonl",
        candidates=True,
        max_procedures_per_session=7,
        summary={},
    )
    assert marker_parts == "done" and [c["turns"] for c in builder.calls] == [[1, 2, 3]]


@pytest.mark.asyncio
async def test_incremental_under_shadow_mode_runs_as_shadow(db, tmp_path, monkeypatch, caplog):
    builder = _setup(monkeypatch, spine=SPINE, mode="shadow")
    await _seed(db, tmp_path)
    with caplog.at_level(logging.INFO, logger="genesis.memory.extraction_job"):
        await _cycle(db, tmp_path)
    assert [c["turns"] for c in builder.calls] == [[1, 2, 3]] and builder.calls[0]["shadow"]
    assert builder.calls[0]["context"] is None  # the whole-session shadow build
    assert any("Lesson segment [shadow]" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_a_refused_move_queues_a_continue(db, tmp_path, monkeypatch):
    """Another writer moved the marker, perhaps from a shorter parse: this
    parse's later entries are left to the drain rather than dropped."""
    _setup(monkeypatch, spine=SPINE)
    await _seed(db, tmp_path)
    monkeypatch.setattr(
        sessions_crud, "advance_lesson_built_through", AsyncMock(return_value=False)
    )
    await _cycle(db, tmp_path)
    assert len(await _items(db, "pending")) == 1


def _append_result(tmp_path, tid="t4"):
    """A tool result alone: the delta reader drops it, so no message cycle runs."""
    with (tmp_path / f"{CC}.jsonl").open("a") as f:
        f.write(
            json.dumps(
                {
                    "type": "user",
                    "uuid": uuid.uuid4().hex,
                    "timestamp": "2026-11-01T12:01:00Z",
                    "message": {
                        "role": "user",
                        "content": [{"type": "tool_result", "tool_use_id": tid, "content": "ok"}],
                    },
                }
            )
            + "\n"
        )


@pytest.mark.asyncio
async def test_a_result_that_arrives_alone_is_judged_by_the_drain(db, tmp_path, monkeypatch):
    """The last part left a call waiting; its result comes with no new message,
    which no message cycle sees, so the empty-message branch queues the drain."""
    builder = _setup(monkeypatch, spine=[*SPINE, _tool(4, result=False)])
    await _seed(db, tmp_path)
    await _cycle(db, tmp_path)
    assert await _marker(db) == "t3" and await _items(db, "pending") == []
    _setup(monkeypatch, spine=[*SPINE, _tool(4)], builder=builder)
    _append_result(tmp_path)
    await _cycle(db, tmp_path)
    assert len(await _items(db, "pending")) == 1
    await _drain(db, tmp_path)
    assert builder.calls[-1]["turns"] == [4] and await _marker(db) == "t4"
    assert await _items(db, "pending") == []


@pytest.mark.asyncio
async def test_a_result_only_append_queues_nothing_outside_incremental(
    db, tmp_path, monkeypatch
):
    _setup(monkeypatch, spine=[*SPINE, _tool(4, result=False)], segment="shadow")
    await _seed(db, tmp_path)
    await _cycle(db, tmp_path)
    assert await _marker(db) == "t3"  # the shadow step moves it; t4 waits
    _setup(monkeypatch, spine=[*SPINE, _tool(4)], segment="shadow")
    _append_result(tmp_path)
    await _cycle(db, tmp_path)
    assert await _items(db) == []


@pytest.mark.asyncio
async def test_a_result_only_append_queues_nothing_unless_the_builder_is_live(
    db, tmp_path, monkeypatch
):
    _setup(monkeypatch, spine=[*SPINE, _tool(4, result=False)])
    await _seed(db, tmp_path)
    await _cycle(db, tmp_path)
    _setup(monkeypatch, spine=[*SPINE, _tool(4)], mode="shadow")
    _append_result(tmp_path)
    await _cycle(db, tmp_path)
    assert await _items(db) == []


@pytest.mark.asyncio
async def test_a_non_message_line_with_nothing_waiting_queues_nothing(db, tmp_path, monkeypatch):
    """A hook or system line alone, after every call was judged, leaves nothing
    for the drain to do, so no item is queued."""
    _setup(monkeypatch, spine=SPINE)
    await _seed(db, tmp_path)
    await _cycle(db, tmp_path)
    assert await _marker(db) == "t3"
    _append_result(tmp_path, tid="t3")
    await _cycle(db, tmp_path)
    assert await _items(db) == []


@pytest.mark.asyncio
async def test_a_tail_that_never_gets_its_result_is_not_requeued(db, tmp_path, monkeypatch):
    """A drained item that ends on a call still waiting completes without
    re-queueing, so a crashed session's tail cannot keep a rebuild cycling."""
    builder = _setup(monkeypatch, spine=[*SPINE, _tool(4, result=False)])
    await _seed(db, tmp_path)
    await _queue(db)
    await _drain(db, tmp_path)
    assert [c["turns"] for c in builder.calls] == [[1, 2, 3]] and await _marker(db) == "t3"
    assert await _items(db, "pending") == [] and len(await _items(db, "completed")) == 1


# ── the drain ───────────────────────────────────────────────────────────────


async def _queue(db, *, trigger="score", session="s1"):
    await ej._enqueue_procedure_rebuild(db, session, CC, trigger=trigger)


@pytest.mark.asyncio
async def test_the_drain_continues_from_the_marker_and_completes(db, tmp_path, monkeypatch):
    builder = _setup(monkeypatch, spine=[*SPINE, _tool(4)])
    await _seed(db, tmp_path)
    await sessions_crud.advance_lesson_built_through(db, "s1", expected=None, new="t2")
    await _queue(db)
    await _drain(db, tmp_path)
    assert [c["turns"] for c in builder.calls] == [[3, 4]]
    assert await _marker(db) == "t4"
    (item,) = await _items(db)
    assert item["status"] == "completed" and item["attempts"] == 1


@pytest.mark.asyncio
async def test_a_legacy_item_under_incremental_judges_from_the_marker(db, tmp_path, monkeypatch):
    """One item kind, read by the current mode: no whole-session re-judge."""
    builder = _setup(monkeypatch, spine=SPINE)
    await _seed(db, tmp_path)
    await sessions_crud.advance_lesson_built_through(db, "s1", expected=None, new="t2")
    queue = __import__("genesis.resilience.deferred_work", fromlist=["x"]).DeferredWorkQueue(db)
    await queue.enqueue(
        work_type="procedure_rebuild",
        call_site_id="38_procedure_extraction",
        priority=40,
        payload=json.dumps({"session_id": "s1", "cc_session_id": CC}),
        reason="legacy",
        staleness_policy="drain",
    )
    await _drain(db, tmp_path)
    assert [c["turns"] for c in builder.calls] == [[3]]


@pytest.mark.asyncio
async def test_the_drain_honours_a_candidates_trigger(db, tmp_path, monkeypatch):
    builder = _setup(monkeypatch, spine=SPINE, score=0.0)
    await _seed(db, tmp_path)
    await _queue(db, trigger="candidates")
    await _drain(db, tmp_path)
    assert [c["turns"] for c in builder.calls] == [[1, 2, 3]]


@pytest.mark.asyncio
async def test_a_drain_with_entries_left_queues_a_fresh_item(db, tmp_path, monkeypatch):
    spine = [_tool(i, args="x" * 200) for i in range(1, 21)]
    per = len(sd.judge_line(spine[0])) + 1
    monkeypatch.setattr(sd, "_MAX_SPINE_CHARS", per * 3)
    _setup(monkeypatch, spine=spine)
    await _seed(db, tmp_path)
    await _queue(db)
    await _drain(db, tmp_path)
    assert [i["status"] for i in await _items(db)] == ["completed", "pending"]


@pytest.mark.asyncio
async def test_the_drain_judges_one_part_per_item(db, tmp_path, monkeypatch):
    """The drain runs before the cycle's memory extraction, so a long backlog
    costs it one builder call per item per cycle; the rest is re-queued."""
    spine = [_tool(i, args="x" * 200) for i in range(1, 21)]
    per = len(sd.judge_line(spine[0])) + 1
    monkeypatch.setattr(sd, "_MAX_SPINE_CHARS", per * 3)
    builder = _setup(monkeypatch, spine=spine)
    await _seed(db, tmp_path)
    await _queue(db, trigger="candidates")
    await _drain(db, tmp_path)
    assert len(builder.calls) == 1 and await _marker(db) == f"t{builder.calls[0]['turns'][-1]}"
    (left,) = await _items(db, "pending")
    assert json.loads(left["payload_json"])["trigger"] == "candidates"


@pytest.mark.asyncio
async def test_calm_parts_cost_the_drain_no_builder_call(db, tmp_path, monkeypatch):
    """Parts below the threshold make no builder call, so the drain keeps
    judging them in the same pass instead of one part per cycle."""
    spine = [_tool(i, args="x" * 200) for i in range(1, 7)]
    per = len(sd.judge_line(spine[0])) + 1
    monkeypatch.setattr(sd, "_MAX_SPINE_CHARS", per * 3)
    builder = _setup(monkeypatch, spine=spine, score=0.0)
    await _seed(db, tmp_path)
    await _queue(db)
    await _drain(db, tmp_path)
    assert builder.calls == [] and await _marker(db) == "t6"
    assert await _items(db, "pending") == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [jm.ProcedureBuilderUnavailable("down"), TimeoutError(), RuntimeError("bug")],
)
async def test_a_drain_failure_keeps_the_item_pending_with_its_attempt(
    db,
    tmp_path,
    monkeypatch,
    error,
):
    _setup(monkeypatch, spine=SPINE, builder=_Builder(raises=error))
    await _seed(db, tmp_path)
    await _queue(db)
    await _drain(db, tmp_path)
    (item,) = await _items(db)
    assert item["status"] == "pending" and item["attempts"] == 1


@pytest.mark.asyncio
async def test_eight_failed_attempts_end_in_the_observation(db, tmp_path, monkeypatch):
    _setup(monkeypatch, spine=SPINE, builder=_Builder(raises=RuntimeError("bug")))
    await _seed(db, tmp_path)
    await _queue(db)
    for _ in range(ej._MAX_PROCEDURE_REBUILD_ATTEMPTS + 1):
        await _drain(db, tmp_path)
    (item,) = await _items(db)
    assert item["status"] == "discarded"
    row = await (
        await db.execute("SELECT content FROM observations WHERE type='procedure_extraction_lost'")
    ).fetchone()
    assert row and "provider-exhausted" not in row[0] and "failed" in row[0]


@pytest.mark.asyncio
async def test_an_item_for_a_deleted_session_row_is_discarded(db, tmp_path, monkeypatch):
    builder = _setup(monkeypatch, spine=SPINE)
    await _seed(db, tmp_path)
    await _queue(db)
    await db.execute("DELETE FROM cc_sessions WHERE id='s1'")
    await db.commit()
    await _drain(db, tmp_path)
    assert builder.calls == []
    (item,) = await _items(db)
    assert item["status"] == "discarded"


@pytest.mark.asyncio
async def test_an_item_another_process_claimed_is_skipped(db, tmp_path, monkeypatch):
    builder = _setup(monkeypatch, spine=SPINE)
    await _seed(db, tmp_path)
    await _queue(db)
    real_claim = dw_crud.claim_pending

    async def claimed_elsewhere(db_, id_, **kw):
        await real_claim(db_, id_, **kw)  # the other process wins
        return await real_claim(db_, id_, **kw)

    monkeypatch.setattr(dw_crud, "claim_pending", claimed_elsewhere)
    await _drain(db, tmp_path)
    assert builder.calls == []


async def _file_conn(path):
    conn = await aiosqlite.connect(path)
    conn.row_factory = aiosqlite.Row
    await conn.execute("PRAGMA journal_mode=WAL")
    await conn.execute("PRAGMA busy_timeout=5000")
    return conn


@pytest.mark.asyncio
async def test_two_concurrent_incremental_drains_share_the_last_slot(tmp_path, monkeypatch):
    """#4965: two drains on separate connections judge the same part from the
    same marker under a cap of one. The first pauses inside its builder; the
    second must be held at the cap (its marker compare-and-set would only
    settle after storing), and its candidates trigger must survive on the
    item it re-queues."""
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def paused_builder(db_, spine, haystack, score, router, **kw):
        calls.append([e["turn"] for e in spine])
        if len(calls) == 1:
            entered.set()
            await release.wait()
        await db_.execute(
            "INSERT INTO procedural_memory (id, task_type, principle, steps, tools_used,"
            " context_tags, created_at, source) VALUES (?, 't', 'p', '[]', '[]', '[]', ?, ?)",
            (uuid.uuid4().hex, datetime.now(UTC).isoformat(),
             json.dumps({"type": "struggle_extraction", "session_id": kw["source_session_id"]})),
        )
        await db_.commit()
        return ["lesson1"]

    _setup(monkeypatch, spine=SPINE, builder=paused_builder)
    path = str(tmp_path / "inc.db")
    setup = await _file_conn(path)
    await create_all_tables(setup)
    await _seed(setup, tmp_path)
    await ej._enqueue_procedure_rebuild(setup, "s1", CC, trigger="candidates")
    await ej._enqueue_procedure_rebuild(setup, "s1", CC, trigger="candidates")
    await setup.close()

    conn1, conn2 = await _file_conn(path), await _file_conn(path)
    try:
        async def drain(conn):
            await ej._drain_procedure_rebuilds(
                db=conn, router=MagicMock(), transcript_dir=tmp_path,
                summary={}, max_procedures_per_session=1,
            )

        first = asyncio.create_task(drain(conn1))
        await asyncio.wait_for(entered.wait(), 10)
        await asyncio.wait_for(asyncio.create_task(drain(conn2)), 10)
        assert calls == [[1, 2, 3]]  # the second drain never reached its builder
        release.set()
        await asyncio.wait_for(first, 10)

        lessons = (await (await conn1.execute(
            "SELECT COUNT(*) FROM procedural_memory"
        )).fetchone())[0]
        assert lessons == 1
        assert await sessions_crud.get_lesson_built_through(conn1, "s1") == "t3"
        (pending,) = await _items(conn1, "pending")
        assert pending["attempts"] == 0
        assert json.loads(pending["payload_json"])["trigger"] == "candidates"
    finally:
        await conn1.close()
        await conn2.close()


@pytest.mark.asyncio
async def test_the_drain_finds_a_voice_transcript(db, tmp_path, monkeypatch):
    builder = _setup(monkeypatch, spine=SPINE)
    await _seed(db, tmp_path)
    voice = tmp_path / "voice"
    voice.mkdir()
    (tmp_path / f"{CC}.jsonl").rename(voice / f"{CC}.jsonl")
    monkeypatch.setattr(ej, "voice_transcript_dir", lambda: voice)
    await _queue(db)
    await _drain(db, tmp_path / "nowhere")
    assert [c["turns"] for c in builder.calls] == [[1, 2, 3]]


@pytest.mark.asyncio
async def test_whole_mode_keeps_todays_rebuild(db, tmp_path, monkeypatch):
    builder = _setup(monkeypatch, spine=SPINE, segment="whole")
    await _seed(db, tmp_path)
    await sessions_crud.advance_lesson_built_through(db, "s1", expected=None, new="t2")
    await _queue(db)
    await _drain(db, tmp_path)
    assert [c["turns"] for c in builder.calls] == [[1, 2, 3]] and builder.calls[0][
        "context"
    ] is None


@pytest.mark.asyncio
async def test_claim_pending_takes_only_a_pending_item(db):
    await _queue(db)
    (item,) = await _items(db)
    assert await dw_crud.claim_pending(db, item["id"], last_attempt_at="now") is True
    assert await dw_crud.claim_pending(db, item["id"], last_attempt_at="now") is False
    (after,) = await _items(db)
    assert (after["status"], after["attempts"]) == ("processing", 1)


# ── the judge ───────────────────────────────────────────────────────────────


def test_the_prompt_shows_earlier_turns_for_reference_only():
    prompt = jm._build_multi_struggle_prompt(
        "[T=4] TOOL: Bash x -> OK", 0.5, "[T=3] TOOL: Bash y -> OK"
    )
    assert jm._CONTEXT_HEADING in prompt and jm._CONTEXT_RULE in prompt
    assert prompt.index("[T=3]") < prompt.index("## Action Spine") < prompt.index("[T=4]")
    assert jm._CONTEXT_HEADING not in jm._build_multi_struggle_prompt("[T=4]", 0.5)


@pytest.mark.asyncio
async def test_the_judge_uses_the_passed_origin_and_logs_part_grounding(db, monkeypatch, caplog):
    seen = {}

    async def fake_store(db_, data, router, **kw):
        seen.update(kw)
        return "id1"

    monkeypatch.setattr(
        jm,
        "_call_and_parse_list",
        AsyncMock(
            return_value=[
                {"task_type": "t", "principle": "p", "steps": ["run cmd 4"]},
            ]
        ),
    )
    monkeypatch.setattr(jm, "_store_judged_procedure", fake_store)
    with caplog.at_level(logging.INFO, logger="genesis.learning.procedural.judge"):
        out = await jm.judge_multi_procedure(
            db,
            [_tool(4)],
            "hay cmd 4",
            0.5,
            MagicMock(),
            source_session_id=CC,
            context_text="[T=3] TOOL: Bash y -> OK",
            origin_class="external_untrusted",
        )
    assert out == ["id1"] and seen["origin_class"] == "external_untrusted"
    assert any("grounding [part]" in r.getMessage() for r in caplog.records)


# ── review round (SF-1, SF-3, N-1) ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_part_that_times_out_holds_the_marker_and_queues(db, tmp_path, monkeypatch):
    """The timeout wraps each part's builder call, so a slow part fails alone."""
    import asyncio

    class Slow(_Builder):
        async def __call__(self, *a, **k):
            await super().__call__(*a, **k)
            await asyncio.sleep(5)
            return []

    _setup(monkeypatch, spine=SPINE, builder=Slow())
    monkeypatch.setattr(jm, "JUDGE_TIMEOUT_SECS", 0.05)
    await _seed(db, tmp_path)
    await _cycle(db, tmp_path)
    assert await _marker(db) is None
    assert len(await _items(db, "pending")) == 1


@pytest.mark.asyncio
async def test_a_partial_parse_hold_is_observed_once(db, tmp_path, monkeypatch):
    _setup(monkeypatch, spine=SPINE)
    await _seed(db, tmp_path)
    await sessions_crud.advance_lesson_built_through(db, "s1", expected=None, new="toolu_later")
    with (tmp_path / f"{CC}.jsonl").open("a") as f:
        f.write(json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "toolu_later", "name": "Bash", "input": {}}]}}) + "\n")
    await _cycle(db, tmp_path)
    _append(tmp_path)
    await _cycle(db, tmp_path)
    assert await _marker(db) == "toolu_later"
    row = await (await db.execute(
        "SELECT COUNT(*) FROM observations WHERE type='lesson_builder_parse_stopped_short'"
    )).fetchone()
    assert row[0] == 1


@pytest.mark.asyncio
async def test_candidates_trigger_every_part_of_the_request(db, tmp_path, monkeypatch):
    """The flag does not say which part holds the candidate, and a part the
    marker passes is never judged again, so every part is built."""
    spine = [_tool(i, args="x" * 200) for i in range(1, 7)]
    per = len(sd.judge_line(spine[0])) + 1
    monkeypatch.setattr(sd, "_MAX_SPINE_CHARS", per * 3)
    builder = _setup(monkeypatch, spine=spine, score=0.0)
    await _seed(db, tmp_path)
    out = await inc._judge_from_marker(
        db, "s1", CC, [dict(e) for e in spine], "hay", MagicMock(), marker=None,
        transcript_path=tmp_path / f"{CC}.jsonl", candidates=True,
        max_procedures_per_session=7, summary={},
    )
    assert out == "done"
    assert [t for c in builder.calls for t in c["turns"]] == [1, 2, 3, 4, 5, 6]
    assert len(builder.calls) > 1


@pytest.mark.asyncio
async def test_an_incremental_reset_judges_from_the_start_once(db, tmp_path, monkeypatch):
    builder = _setup(monkeypatch, spine=SPINE)
    await _seed(db, tmp_path)
    await sessions_crud.advance_lesson_built_through(db, "s1", expected=None, new="toolu_gone")
    await _cycle(db, tmp_path)
    assert [c["turns"] for c in builder.calls] == [[1, 2, 3]]
    assert await _marker(db) == "t3"
    _append(tmp_path)
    await _cycle(db, tmp_path)
    assert len(builder.calls) == 1


@pytest.mark.asyncio
async def test_a_candidates_request_upgrades_a_pending_score_item(db):
    """The drain cannot re-run the chunk path, so a later candidates trigger
    must not be dropped behind an earlier score item for the same session."""
    await ej._enqueue_procedure_rebuild(db, "s1", CC, trigger="score", dedup=True)
    await ej._enqueue_procedure_rebuild(db, "s1", CC, trigger="candidates", dedup=True)
    await ej._enqueue_procedure_rebuild(db, "s1", CC, trigger="score", dedup=True)
    (item,) = await _items(db)
    assert json.loads(item["payload_json"])["trigger"] == "candidates"


@pytest.mark.asyncio
async def test_a_request_merged_into_a_claimed_item_gets_its_own(db):
    """A drain that claimed the item after the listing may hold an older
    payload, so the new request is queued again rather than dropped."""
    await ej._enqueue_procedure_rebuild(db, "s1", CC, trigger="score", dedup=True)
    (item,) = await _items(db)
    real_query = dw_crud.query_pending

    async def list_then_claim(db_, **kw):
        listed = await real_query(db_, **kw)
        await dw_crud.claim_pending(db_, item["id"], last_attempt_at="now")
        return listed

    dw_crud.query_pending, saved = list_then_claim, dw_crud.query_pending
    try:
        await ej._enqueue_procedure_rebuild(db, "s1", CC, trigger="candidates", dedup=True)
    finally:
        dw_crud.query_pending = saved
    (fresh,) = await _items(db, "pending")
    assert json.loads(fresh["payload_json"])["trigger"] == "candidates"


@pytest.mark.asyncio
async def test_a_stale_score_merge_never_undoes_a_candidates_upgrade(db, monkeypatch):
    """Two writers list the same pending item; the second upgrades it to
    candidates first. The stale first writer must not write its score copy back,
    so it gets an item of its own and the upgrade stands."""
    await ej._enqueue_procedure_rebuild(db, "s1", CC, trigger="score", dedup=True)
    real_query = dw_crud.query_pending

    async def list_then_upgrade(db_, **kw):
        listed = await real_query(db_, **kw)
        monkeypatch.setattr(dw_crud, "query_pending", real_query)
        await inc._merge_into_pending_rebuild(db_, "s1", "candidates")
        return listed

    monkeypatch.setattr(dw_crud, "query_pending", list_then_upgrade)
    await ej._enqueue_procedure_rebuild(db, "s1", CC, trigger="score", dedup=True)
    triggers = sorted(json.loads(i["payload_json"])["trigger"] for i in await _items(db, "pending"))
    assert triggers == ["candidates", "score"]


@pytest.mark.asyncio
async def test_the_drain_reads_the_payload_after_claiming(db, tmp_path, monkeypatch):
    """A candidates upgrade that lands after the drain listed the item is in
    the claimed copy, so a part with no struggle score is still built."""
    builder = _setup(monkeypatch, spine=SPINE, score=0.0)
    await _seed(db, tmp_path)
    await _queue(db, trigger="score")
    real_claim = dw_crud.claim_pending

    async def upgrade_then_claim(db_, id_, **kw):
        await inc._merge_into_pending_rebuild(db_, "s1", "candidates")
        return await real_claim(db_, id_, **kw)

    monkeypatch.setattr(dw_crud, "claim_pending", upgrade_then_claim)
    await _drain(db, tmp_path)
    assert [c["turns"] for c in builder.calls] == [[1, 2, 3]]


@pytest.mark.asyncio
async def test_a_failed_marker_read_queues_a_continue(db, tmp_path, monkeypatch):
    builder = _setup(monkeypatch, spine=SPINE)
    monkeypatch.setattr(
        sessions_crud, "get_lesson_built_through", AsyncMock(side_effect=RuntimeError("x")),
    )
    await _seed(db, tmp_path)
    await _cycle(db, tmp_path)
    assert builder.calls == []
    assert len(await _items(db, "pending")) == 1
