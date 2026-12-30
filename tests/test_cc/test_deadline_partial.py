"""#5933 D6: what a managed turn cut off at its deadline returns as its partial."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from genesis.cc import turn_record
from genesis.cc.turn_capture import FINDINGS_BUDGET, TurnCapture
from genesis.cc.types import StreamEvent
from genesis.peers.disclosure_scan import MAX_RESULT, result_fits
from tests.test_cc.test_managed_session import output, prepare, request
from tests.test_cc.test_turn_recording import (  # noqa: F401 - native_file is a fixture
    CC_ID,
    _row,
    _settled,
    init,
    native_file,
)

T0 = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
ROOT = Path("/tmp/session-root")


def ev(raw: dict) -> StreamEvent:
    return StreamEvent.from_raw(raw)


def main_msg(*blocks):
    return ev(
        {"type": "assistant", "parent_tool_use_id": None, "message": {"content": list(blocks)}}
    )


def helper_msg(parent, *blocks):
    return ev(
        {"type": "assistant", "parent_tool_use_id": parent, "message": {"content": list(blocks)}}
    )


def text(t):
    return {"type": "text", "text": t}


def tool(name, tid, **inp):
    return {"type": "tool_use", "id": tid, "name": name, "input": inp}


def tool_result(tid, content, tool_use_result=None, *, parent=None, is_error=None):
    block = {"type": "tool_result", "tool_use_id": tid, "content": content}
    if is_error is not None:
        block["is_error"] = is_error
    raw = {"type": "user", "parent_tool_use_id": parent, "message": {"content": [block]}}
    if tool_use_result is not None:
        raw["tool_use_result"] = tool_use_result
    return ev(raw)


def wrote(tid, *, parent=None):
    """A write call's successful result, as the stream carries it."""
    return tool_result(tid, "File created successfully", parent=parent, is_error=False)


def notification(tid, status="completed", summary=None, handback_report=None):
    raw = {"type": "system", "subtype": "task_notification", "tool_use_id": tid, "status": status}
    if summary is not None:
        raw["summary"] = summary
    if handback_report is not None:
        raw["handback_report"] = handback_report
    return ev(raw)


def capture(*events) -> TurnCapture:
    cap = TurnCapture()
    for event in events:
        cap.observe(event)
    cap.started_at = T0
    return cap


def partial(cap, minutes=31):
    return cap.partial_text(T0 + timedelta(minutes=minutes, seconds=59), ROOT)


def test_the_a5_scenario_in_order():
    """A helper writes a file, its result returns, a background helper emits text
    and still runs, then the main agent writes text."""
    cap = capture(
        main_msg(tool("Agent", "fg"), tool("Agent", "bg")),
        helper_msg("fg", tool("Write", "w1", file_path="/out/report.md", content="x")),
        wrote("w1", parent="fg"),
        tool_result("fg", [text("FG FINAL")], {"status": "completed"}),
        tool_result(
            "bg", [text("Async agent launched successfully")], {"status": "async_launched"}
        ),
        helper_msg("bg", text("BG LATEST")),
        main_msg(text("MAIN DRAFT")),
    )
    out = partial(cap)
    assert out.startswith("Stopped at the deadline after 31 minutes; this is the partial answer.")
    assert "MAIN DRAFT" in out
    findings = out.split("Findings so far:", 1)[1]
    assert findings.index("BG LATEST") < findings.index("FG FINAL")  # newest first
    assert "Async agent launched" not in out
    assert out.rstrip().endswith("Files written:\n- /out/report.md")


def test_a_tool_call_resets_the_main_text():
    cap = capture(main_msg(text("OLD")), main_msg(tool("WebSearch", "s1")), main_msg(text("NEW")))
    out = partial(cap)
    assert "NEW" in out and "OLD" not in out


def test_the_newer_handback_shape_reads_the_report_not_the_pointer():
    pointer = "This agent's report was delivered to you as a message"
    cap = capture(
        main_msg(tool("Agent", "a"), tool("Agent", "b")),
        notification("a", summary=pointer, handback_report={"text": "REPORT A"}),
        tool_result(
            "b", [text(pointer)], {"status": "completed", "handbackReport": {"text": "REPORT B"}}
        ),
    )
    out = partial(cap)
    assert "REPORT A" in out and "REPORT B" in out and pointer not in out


def test_the_older_shape_reads_the_summary_and_the_helpers_own_report():
    """MEASURED on 18 of 18 completed Agent results: ``tool_use_result.content`` is
    the helper's own report, while the block's text wraps it in the harness's
    hand-back frame with the agent id and usage figures."""
    framed = "[Subagent hand-back] The report follows:\n  RESULT B\nagentId: abc\n<usage>1</usage>"
    cap = capture(
        main_msg(tool("Task", "a"), tool("Agent", "b"), tool("Agent", "c")),
        notification("a", summary="SUMMARY A"),
        tool_result("b", [text(framed)], {"status": "completed", "content": [text("RESULT B")]}),
        tool_result("c", [text("RESULT C AS THE BLOCK HAS IT")], {"status": "completed"}),
    )
    out = partial(cap)
    assert "SUMMARY A" in out and "RESULT B" in out and "RESULT C AS THE BLOCK HAS IT" in out
    assert "agentId" not in out and "Subagent hand-back" not in out and "<usage>" not in out


def test_unregistered_ids_and_unfinished_notifications_are_ignored():
    cap = capture(
        main_msg(tool("Agent", "a")),
        notification("bash-task", summary="BACKGROUND BASH"),  # a helper's own task
        notification("a", status="running", summary="INTERIM"),
        helper_msg("nested", text("NESTED TEXT")),
    )
    out = partial(cap)
    assert "BACKGROUND BASH" not in out and "INTERIM" not in out and "NESTED TEXT" not in out


def test_the_latest_arrival_wins_both_ways():
    cap = capture(
        main_msg(tool("Agent", "a")),
        helper_msg("a", text("EARLY")),
        notification("a", summary="FINAL"),
    )
    assert "FINAL" in partial(cap) and "EARLY" not in partial(cap)
    cap.observe(helper_msg("a", text("RESUMED")))
    assert "RESUMED" in partial(cap) and "FINAL" not in partial(cap)


def test_files_under_the_session_root_are_left_out():
    cap = capture(
        main_msg(tool("Write", "w", file_path=str(ROOT / "scratch.txt"), content="x")),
        main_msg(tool("NotebookEdit", "n", notebook_path="/work/a.ipynb", new_source="x")),
        main_msg(tool("Edit", "e", file_path="/work/a.py", old_string="a", new_string="b")),
        main_msg(tool("Edit", "e2", file_path="/work/a.py", old_string="b", new_string="c")),
        *(wrote(tid) for tid in ("w", "n", "e", "e2")),
    )
    out = partial(cap)
    assert "scratch.txt" not in out
    assert out.rstrip().endswith("Files written:\n- /work/a.ipynb\n- /work/a.py")


def test_nothing_captured_says_nothing_had_finished():
    """AM-13: the header alone says there is no partial answer."""
    out = partial(capture())
    assert out == (
        "Stopped at the deadline after 31 minutes; nothing had finished, so there is no "
        "partial answer."
    )


def test_a_file_alone_is_a_partial_answer():
    cap = capture(main_msg(tool("Write", "w", file_path="/work/notes.md", content="x")), wrote("w"))
    assert partial(cap) == (
        "Stopped at the deadline after 31 minutes; this is the partial answer.\n\n"
        "Files written:\n- /work/notes.md"
    )


def test_only_a_write_that_succeeded_is_a_file_written():
    """A refused or failed write, and one with no result at the cut-off, are not
    listed; a helper's successful write is (MEASURED: a failed call's tool_result
    carries is_error true, a successful one false or no key)."""
    cap = capture(
        main_msg(tool("Agent", "h")),
        main_msg(tool("Write", "refused", file_path="/work/refused.md", content="x")),
        tool_result("refused", "PreToolUse:Write hook error: BLOCKED", is_error=True),
        helper_msg("h", tool("Edit", "failed", file_path="/work/failed.py", old_string="a")),
        tool_result("failed", "String to replace not found", parent="h", is_error=True),
        helper_msg("h", tool("Write", "ok", file_path="/work/ok.md", content="x")),
        tool_result("ok", "File created successfully", parent="h"),  # no is_error key
        main_msg(tool("Write", "pending", file_path="/work/pending.md", content="x")),
    )
    out = partial(cap)
    assert out.rstrip().endswith("Files written:\n- /work/ok.md")
    assert "refused.md" not in out and "failed.py" not in out and "pending.md" not in out


def test_a_background_launch_receipt_is_not_a_finding():
    cap = capture(
        main_msg(tool("Agent", "bg")),
        tool_result(
            "bg", [text("Async agent launched successfully")], {"status": "async_launched"}
        ),
    )
    out = partial(cap)
    assert "Async agent launched" not in out and "nothing had finished" in out


def test_a_lone_surrogate_never_breaks_the_partial():
    """JSON can carry a lone surrogate; the partial must still build and encode."""
    bad = "\ud800"
    cap = capture(
        main_msg(tool("Agent", "a")),
        notification("a", summary=f"FINDING{bad}"),
        main_msg(tool("Write", "w", file_path=f"/work/n{bad}.md", content="x")),
        wrote("w"),
        main_msg(text(f"MAIN{bad}TEXT")),
    )
    out = partial(cap)
    out.encode("utf-8")  # raises on a surviving surrogate
    assert "MAIN?TEXT" in out and "FINDING?" in out and "/work/n?.md" in out


def test_no_start_time_counts_zero_minutes():
    cap = TurnCapture()
    assert cap.partial_text(T0, ROOT).startswith("Stopped at the deadline after 0 minutes;")


def test_findings_past_the_budget_are_left_out_and_counted():
    big = "x" * (FINDINGS_BUDGET // 2)
    cap = capture(main_msg(tool("Agent", "a"), tool("Agent", "b"), tool("Agent", "c")))
    for tid in ("a", "b", "c"):
        cap.observe(notification(tid, summary=f"{tid.upper()}{big}"))
    out = partial(cap)
    assert "C" + big in out and "B" + big not in out and "A" + big not in out
    assert "(2 earlier findings were left out to keep this section within 64 KiB.)" in out


@pytest.mark.parametrize(("count", "size"), [(200, 1000), (8000, 10)])
def test_the_whole_findings_section_stays_within_the_budget(count, size):
    """D6: the section, with its heading, separators and left-out line, is within
    64 KiB, for a few large findings and for many small ones (where the separators
    are a sixth of the bytes)."""
    ids = [f"h{i}" for i in range(count)]
    cap = capture(main_msg(*(tool("Agent", tid) for tid in ids)))
    for tid in ids:
        cap.observe(notification(tid, summary=tid.ljust(size, "x")))
    section = partial(cap).split("Stopped at the deadline", 1)[1].split("\n\n", 1)[1]
    assert section.startswith("Findings so far:") and section.endswith("within 64 KiB.)")
    assert FINDINGS_BUDGET - size - 100 < len(section.encode()) <= FINDINGS_BUDGET
    assert ids[-1].ljust(size, "x") in section  # the newest is there


def _at_total(extra):
    """A partial whose whole output, newest finding kept whole, serialises to
    MAX_RESULT + extra bytes: the size the result route's disclosure check counts."""

    def build(size):
        cap = capture(main_msg(tool("Agent", "old"), tool("Agent", "new")))
        cap.observe(notification("old", summary="OLD FINDING"))
        cap.observe(notification("new", summary="n" * size))
        cap.observe(main_msg(text("MAIN")))
        return cap

    probe = 100_000
    overhead = len(json.dumps(partial(build(probe)))) - probe
    return build(MAX_RESULT + extra - overhead)


def test_the_size_ceiling_is_exact():
    """The newest finding is whole when the output is exactly at the ceiling, and a
    size line one byte past it, with every separator and line counted."""
    at = partial(_at_total(0))
    assert len(json.dumps(at)) == MAX_RESULT and "n" * 1000 in at
    over = partial(_at_total(1))
    assert len(json.dumps(over)) < MAX_RESULT and "n" * 1000 not in over
    assert "bytes was left out: it would pass the size limit.)" in over
    assert "OLD FINDING" in over  # an older finding now fits


def test_the_newest_finding_is_kept_whole_past_the_budget():
    big = "y" * (FINDINGS_BUDGET * 2)
    cap = capture(main_msg(tool("Agent", "a")), notification("a", summary=big))
    assert big in partial(cap)


def test_a_finding_past_the_size_ceiling_becomes_a_size_line():
    huge = "z" * (MAX_RESULT + 1)
    cap = capture(main_msg(tool("Agent", "a")), notification("a", summary=huge))
    out = partial(cap)
    assert huge not in out
    assert (
        f"(A finding of {len(huge.encode())} bytes was left out: it would pass the size limit.)"
        in out
    )


def test_the_capture_asks_the_result_routes_own_size_check():
    """One limit and one predicate: the route's byte limit is the object the
    predicate reads, and the capture holds no size constant of its own."""
    from genesis.cc import turn_capture
    from genesis.peers import disclosure_scan, results

    assert results.MAX_RESULT is disclosure_scan.MAX_RESULT == disclosure_scan._MAX_JSON_BYTES
    assert turn_capture.result_fits is disclosure_scan.result_fits
    assert not hasattr(turn_capture, "MAX_PARTIAL")


def test_a_finding_that_redaction_shrinks_is_still_sized_as_stored():
    """The result route refuses the stored file by its bytes before it redacts
    anything: a finding whose credential value is huge is small once redacted, yet
    kept whole it would make the artifact unservable. It becomes its size line."""
    report = '{"password": "' + "s" * (MAX_RESULT + 1) + '"}'
    cap = capture(main_msg(tool("Agent", "a")), notification("a", summary=report))
    cap.observe(main_msg(text("MAIN TEXT")))
    out = partial(cap)
    assert "MAIN TEXT" in out and "s" * 1000 not in out
    assert f"(A finding of {len(report.encode())} bytes was left out" in out
    assert result_fits(out)


@pytest.mark.parametrize("main", ["m" * (MAX_RESULT + 1), "\N{PARTY POPPER}" * 180_000])
def test_main_text_over_the_limit_is_never_cut(main):
    """Owner ruling: the main agent's text is whole or not served. Over either
    limit (its stored bytes, or its serialised size) the capture returns it
    uncut, and the size check says it cannot be served."""
    out = partial(capture(main_msg(text(main))))
    assert main in out and not result_fits(out)


def test_a_non_ascii_finding_is_sized_as_the_disclosure_check_sizes_it():
    """180,000 emoji are 720 KB of UTF-8 but over 2 MiB once JSON-escaped, which is
    what the disclosure check counts: kept whole, the entire partial would be
    withheld. The finding gives way to its size line, and the result is servable."""
    from genesis.peers.disclosure_scan import json_strings_safe

    report = "\N{PARTY POPPER}" * 180_000
    cap = capture(
        main_msg(tool("Agent", "a")),
        notification("a", summary=report),
        main_msg(text("MAIN TEXT")),
    )
    out = partial(cap)
    assert report not in out and "MAIN TEXT" in out
    assert f"(A finding of {len(report.encode())} bytes was left out" in out
    assert json_strings_safe(out)
    assert not json_strings_safe(report)  # the check itself still refuses it whole


def test_the_ceiling_counts_the_text_as_it_is_served_after_redaction():
    """Redaction can lengthen the text: a result one byte under the ceiling as
    written passes it once a short credential member is replaced by its marker,
    and the disclosure check would then withhold the whole reply."""
    from genesis.peers.results import disclosable_reply

    def build(size):
        cap = capture(main_msg(tool("Agent", "new")))
        cap.observe(notification("new", summary="n" * size))
        cap.observe(main_msg(text('{"password": "ab"}')))
        return cap

    probe = 100_000
    overhead = len(json.dumps(partial(build(probe)))) - probe
    out = partial(build(MAX_RESULT - 1 - overhead))
    served, redacted = disclosable_reply(out)
    assert redacted and served is not None  # servable, with the credential redacted
    assert "bytes was left out: it would pass the size limit.)" in out


def _synthetic(parent, notice, **flags):
    """A line the harness wrote itself (a usage-limit or API-error notice)."""
    return ev(
        {
            "type": "assistant",
            "parent_tool_use_id": parent,
            "message": {"model": "<synthetic>", "content": [text(notice)]},
            **flags,
        }
    )


def test_a_notice_the_harness_wrote_is_not_an_answer():
    """A usage-limit or API-error notice arrives as an assistant line; it must not
    replace a helper's finding or join the main agent's text."""
    cap = capture(
        main_msg(tool("Agent", "a")),
        helper_msg("a", text("USEFUL FINDING")),
        _synthetic("a", "You've hit your weekly limit"),
        main_msg(text("MAIN TEXT")),
        _synthetic(None, "API Error: overloaded", isApiErrorMessage=True),
    )
    out = partial(cap)
    assert "USEFUL FINDING" in out and "MAIN TEXT" in out
    assert "weekly limit" not in out and "API Error" not in out
    # The notice's usage is still recorded: only its text is set aside.
    billed = _synthetic("a", "limit notice")
    billed.raw["message"].update(id="s1", usage={"input_tokens": 3, "output_tokens": 4})
    cap.observe(billed)
    assert (cap.usage_totals()["input_tokens"], cap.usage_totals()["output_tokens"]) == (3, 4)
    assert "limit notice" not in partial(cap)


def test_odd_events_never_raise_or_capture():
    cap = TurnCapture()
    for raw in (
        {"type": "assistant", "message": {"content": "not a list"}},
        {"type": "assistant", "message": {"content": [None, {"type": "tool_use"}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": 5}]}},
        {"type": "system", "subtype": "task_notification", "tool_use_id": None},
    ):
        # Built directly: the capture must survive shapes from_raw itself rejects.
        cap.observe(StreamEvent(event_type=raw.get("subtype") or raw["type"], raw=raw))
    assert "nothing had finished" in cap.partial_text(T0, ROOT)


# --- through the managed runner (A-4, A-5, A-7c) ---------------------------------------


@pytest.fixture
def managed(native_file):  # noqa: F811 - the managed runner on a file database
    return native_file


def _a4_events():
    """A-4: main text, a helper's text and final, and a file a helper wrote."""
    return (
        main_msg(text("MAIN DRAFT"), tool("Agent", "h1"), tool("Agent", "h2")),
        helper_msg("h2", text("HELPER TWO SO FAR")),
        helper_msg("h1", tool("Write", "w1", file_path="/work/report.md", content="x")),
        wrote("w1", parent="h1"),
        notification("h1", summary="HELPER FINDING"),
        main_msg(text("LATEST MAIN TEXT")),
    )


def _cut_off_run(runner, sids, *, spawn=True, finish_on_cancel=False, events=None):
    """A fake invoker that streams ``events`` (A-4's by default), then runs past the
    deadline. ``spawn`` records the child's spawn as the invoker does."""

    async def run(invocation, on_event=None):
        if spawn:
            runner._spawned_sessions.add(sids[0])
        await on_event(init())
        for event in _a4_events() if events is None else events:
            await on_event(event)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            if not finish_on_cancel:
                raise
            return output(session_id=CC_ID, text="THE WHOLE ANSWER")

    return run


async def _deadline_turn(managed, **kwargs):
    runner, db, invoker = managed
    sids = []
    invoker.run_streaming.side_effect = _cut_off_run(runner, sids, **kwargs)
    req = request(timeout_s=2)
    sid = await prepare(db, req)
    sids.append(sid)
    await runner.adopt(sid, req)
    await _settled(runner, sid)
    row, meta = await _row(db, sid)
    return runner, row, meta


async def test_a_spawned_turn_cut_off_commits_its_partial(managed):
    """A-4: the row is a failed deadline turn carrying a served partial."""
    runner, row, meta = await _deadline_turn(managed)
    assert row["status"] == "failed"
    assert (row["outcome"], row["outcome_reason"]) == ("failed", "deadline_exceeded")
    assert meta["error"] == "deadline_exceeded"
    assert meta["result_partial"] is True and meta["deadline_partial"] is True
    assert meta["result_committed"] is True
    body = Path(meta["result_path"]).read_text(encoding="utf-8")
    assert body.startswith("Stopped at the deadline after 0 minutes; this is the partial answer.")
    assert "LATEST MAIN TEXT" in body and "MAIN DRAFT" not in body
    assert "Findings so far:\n\nHELPER FINDING\n\nHELPER TWO SO FAR" in body  # newest first
    assert body.endswith("Files written:\n- /work/report.md")
    assert not runner._managed_slots


async def test_a_spawned_turn_with_nothing_captured_says_so(managed):
    """A-5 with AM-13: started, nothing finished: still a marked partial, one line."""
    _, row, meta = await _deadline_turn(managed, events=())
    assert meta["result_partial"] is True and meta["deadline_partial"] is True
    assert Path(meta["result_path"]).read_text(encoding="utf-8") == (
        "Stopped at the deadline after 0 minutes; nothing had finished, so there is no "
        "partial answer."
    )


async def test_a_partial_that_cannot_be_built_still_finalizes(managed, monkeypatch, caplog):
    """A failure while building the partial never strands the receipt or the runner
    slot: the turn is a deadline partial whose artifact is unavailable (D9: the
    collector sends could-not-process and does not retry)."""

    def broken(self, now, session_root):
        raise RuntimeError("synthetic: partial unavailable")

    monkeypatch.setattr(TurnCapture, "partial_text", broken)
    with caplog.at_level("WARNING", logger="genesis.cc.managed_session"):
        runner, row, meta = await _deadline_turn(managed)
    assert row["status"] == "failed" and meta["native_state"] == "failed"
    assert meta["deadline_partial"] is True and meta["result_partial"] is True
    assert meta["result_committed"] is False and meta["error"] == "result_unavailable"
    assert not runner._managed_slots
    assert "Deadline partial" in caplog.text and "RuntimeError" in caplog.text


@pytest.mark.parametrize("main", ["m" * (MAX_RESULT + 1), "\N{PARTY POPPER}" * 180_000])
async def test_a_partial_too_large_to_serve_is_recorded_unservable(managed, main, caplog):
    """The main text is never cut, so a partial over either size limit is not
    committed: the turn is a deadline partial whose answer is unavailable, marked
    too large (D9: could-not-process, no retry), and the slot is released."""
    with caplog.at_level("WARNING", logger="genesis.cc.managed_session"):
        runner, row, meta = await _deadline_turn(managed, events=(main_msg(text(main)),))
    assert row["status"] == "failed" and meta["error"] == "result_unavailable"
    assert meta["deadline_partial"] is True and meta["result_partial"] is True
    assert meta["result_committed"] is False and meta["partial_too_large"] is True
    assert meta["result_path"] is None and not runner._managed_slots
    assert "Deadline partial" in caplog.text


async def test_a_servable_partial_is_not_marked_too_large(managed):
    _, _, meta = await _deadline_turn(managed)
    assert meta["result_committed"] is True and "partial_too_large" not in meta


async def test_an_unreadable_spawn_record_does_not_make_a_partial(managed, monkeypatch):
    """The spawn record answers "spawned" when it cannot be read, which is right
    for accounting. The partial needs positive evidence: a turn that never
    launched keeps its plain failure, and with it the collector's retry."""

    async def unknown(runner, session_id):
        return True

    monkeypatch.setattr(turn_record, "was_spawned", unknown)
    _, _, meta = await _deadline_turn(managed, spawn=False)
    assert meta["error"] == "deadline_exceeded" and meta["result_partial"] is False
    assert "deadline_partial" not in meta


async def test_a_deadline_during_cleanup_after_the_answer_commits_that_answer(managed):
    """The deadline lands after the result event, while the child is still being
    reaped: the cancel ends the worker, so the answer is committed as a deadline
    partial (delivered, not retried) rather than lost."""
    result_event = ev({"type": "result", "subtype": "success", "result": "THE FINAL ANSWER"})
    _, row, meta = await _deadline_turn(
        managed, events=(main_msg(text("THE FINAL ANSWER")), result_event)
    )
    assert row["status"] == "failed" and meta["error"] == "deadline_exceeded"
    assert meta["deadline_partial"] is True and meta["result_committed"] is True
    assert Path(meta["result_path"]).read_text(encoding="utf-8").endswith("THE FINAL ANSWER")


async def test_an_owner_cancel_commits_no_partial(managed):
    """DD-9: only the deadline commits a partial; a cancelled turn that had
    started and streamed text keeps today's cancelled receipt."""
    runner, db, invoker = managed
    sids, streamed = [], asyncio.Event()

    async def run(invocation, on_event=None):
        runner._spawned_sessions.add(sids[0])
        await on_event(init())
        await on_event(main_msg(text("TEXT BEFORE THE CANCEL")))
        streamed.set()
        await asyncio.Event().wait()

    invoker.run_streaming.side_effect = run
    req = request(timeout_s=600)
    sids.append(await prepare(db, req))
    await runner.adopt(sids[0], req)
    await asyncio.wait_for(streamed.wait(), 10)
    runner.cancel(sids[0])
    await _settled(runner, sids[0])
    _, meta = await _row(db, sids[0])
    assert meta["native_state"] == "cancelled" and meta["error"] == "cancelled"
    assert meta["result_partial"] is False and "deadline_partial" not in meta


async def test_a_turn_that_never_spawned_keeps_its_plain_failure(managed):
    """A-5: no child spawned, so no partial; the collector's retry stays."""
    _, row, meta = await _deadline_turn(managed, spawn=False)
    assert meta["error"] == "deadline_exceeded"
    assert meta["result_partial"] is False
    assert "deadline_partial" not in meta


async def test_a_worker_that_finished_before_the_cancel_keeps_its_answer(managed):
    """A-7c: the worker returned its own result after the timeout, before the
    cancel took effect; that complete answer is delivered, not a partial."""
    _, row, meta = await _deadline_turn(managed, finish_on_cancel=True)
    assert row["status"] == "completed" and meta["native_state"] == "succeeded"
    assert meta.get("error") is None
    assert "deadline_partial" not in meta and meta["result_partial"] is False
    assert Path(meta["result_path"]).read_text(encoding="utf-8") == "THE WHOLE ANSWER"


async def test_the_run_record_fallback_still_marks_the_partial(managed, monkeypatch):
    real = turn_record.run_record

    async def broken(*args, read_transcript=True, **kwargs):
        if read_transcript:
            raise RuntimeError("synthetic: run record unavailable")
        return await real(*args, read_transcript=False, **kwargs)

    monkeypatch.setattr(turn_record, "run_record", broken)
    _, _, meta = await _deadline_turn(managed)
    assert meta["deadline_partial"] is True and meta["result_committed"] is True
