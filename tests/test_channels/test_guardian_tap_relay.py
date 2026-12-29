"""Genesis's bot passes Guardian taps on to the host Guardian (the relay).

While Genesis's bot reads Telegram, the host Guardian cannot (one reader per
bot token), so a tap on a Guardian question reaches this bot. These tests pin
that it is written to the shared relay file, that a failed write pauses this
bot so the Guardian can read the next tap itself, and that every pause is
recorded.
"""

from __future__ import annotations

import asyncio
import json
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from genesis.channels.telegram import _guardian_relay as relay

NONCE = "0123456789ab"


@pytest.fixture(autouse=True)
def _relay_dir(tmp_path, monkeypatch):
    shared = tmp_path / "shared"
    monkeypatch.setattr(relay, "SHARED_DIR", shared)
    recorded: list[dict] = []

    async def _record(reason, seconds, started):
        recorded.append({"reason": reason, "seconds": seconds, "started": started})

    monkeypatch.setattr(relay, "_record_pause", _record)
    relay._paused_for.clear()
    return shared


def _lines(shared):
    path = shared / "guardian" / "taps.jsonl"
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]


def _ctx(*, allowed=(12345,), pause_result="started"):
    ctx = MagicMock()
    ctx.authorized = MagicMock(side_effect=lambda uid: uid in set(allowed))
    ctx.adapter = MagicMock()
    ctx.adapter.pause_polling = AsyncMock(return_value=pause_result)
    return ctx


def _update(data, *, user_id=12345, update_id=1001, chat_id=-100555, message_id=77):
    update = MagicMock()
    update.update_id = update_id
    update.effective_user = MagicMock()
    update.effective_user.id = user_id
    query = AsyncMock()
    query.id = f"q{update_id}"
    query.data = data
    query.answer = AsyncMock()
    query.edit_message_text = AsyncMock()
    query.message = MagicMock()
    query.message.chat.id = chat_id
    query.message.message_id = message_id
    update.callback_query = query
    return update


async def _tap(ctx, update):
    from genesis.channels.telegram._handler_messages import handle_callback_query

    await handle_callback_query(ctx, update, MagicMock())
    return update.callback_query.answer.await_args


@pytest.mark.asyncio
async def test_a_current_form_tap_is_written_to_the_relay_file(_relay_dir):
    ctx = _ctx()
    answer = await _tap(ctx, _update(f"guardian:APPROVE:{NONCE}"))

    (line,) = _lines(_relay_dir)
    assert line["data"] == f"guardian:APPROVE:{NONCE}"
    assert (line["update_id"], line["query_id"], line["from_id"]) == (1001, "q1001", 12345)
    assert (line["chat_id"], line["message_id"]) == (-100555, 77)
    assert abs(line["ts"] - time.time()) < 60
    assert "Passed to the Guardian" in answer.args[0]
    assert "still open" in answer.args[0]
    ctx.adapter.pause_polling.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_relay_file_is_readable_only_by_its_owner(_relay_dir):
    await _tap(_ctx(), _update(f"guardian:DENY:{NONCE}"))
    mode = (_relay_dir / "guardian" / "taps.jsonl").stat().st_mode & 0o777
    assert mode == 0o600


@pytest.mark.asyncio
async def test_a_tap_delivered_after_a_restart_is_still_relayed(_relay_dir):
    """A restarted bot reads the taps that waited in Telegram while it was down,
    before the Guardian's next look. A fresh handler context (the restarted
    bot) must pass such a pending tap on, never dismiss it."""
    before = _ctx()
    await _tap(before, _update(f"guardian:APPROVE:{NONCE}", update_id=5))
    after_restart = _ctx()  # a new context, as after a process restart
    await _tap(after_restart, _update(f"guardian:APPROVE:{NONCE}", update_id=6))

    assert [x["update_id"] for x in _lines(_relay_dir)] == [5, 6]


@pytest.mark.asyncio
async def test_an_old_form_tap_keeps_the_old_answer_and_is_not_relayed(_relay_dir):
    answer = await _tap(_ctx(), _update("guardian:APPROVE"))
    assert "did not record" in answer.args[0]
    assert _lines(_relay_dir) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "data",
    [
        "guardian:APPROVE:XYZ",
        "guardian:APPROVE:0123456789ABCDEF",
        "guardian:NUKE:0123456789ab",
        "guardian:APPROVE:0123456789ab:extra",
    ],
)
async def test_a_malformed_tap_is_not_relayed(_relay_dir, data):
    ctx = _ctx()
    answer = await _tap(ctx, _update(data))
    assert _lines(_relay_dir) == []
    assert "not a current Guardian question" in answer.args[0]
    ctx.adapter.pause_polling.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_unauthorized_tap_is_never_relayed(_relay_dir):
    ctx = _ctx(allowed=(12345,))
    answer = await _tap(ctx, _update(f"guardian:APPROVE:{NONCE}", user_id=999))
    assert answer.args[0] == "Not authorized"
    assert _lines(_relay_dir) == []


@pytest.mark.asyncio
async def test_concurrent_taps_each_keep_their_line(_relay_dir):
    ctx = _ctx()
    await asyncio.gather(
        *(_tap(ctx, _update(f"guardian:APPROVE:{NONCE}", update_id=i)) for i in range(25))
    )
    assert sorted(x["update_id"] for x in _lines(_relay_dir)) == list(range(25))


@pytest.mark.asyncio
async def test_lines_older_than_a_day_are_pruned_on_the_next_write(_relay_dir):
    path = _relay_dir / "guardian" / "taps.jsonl"
    path.parent.mkdir(parents=True)
    old = {"update_id": 1, "ts": time.time() - 25 * 3600, "data": "guardian:APPROVE:" + NONCE}
    fresh = {"update_id": 2, "ts": time.time() - 3600, "data": "guardian:APPROVE:" + NONCE}
    path.write_text(json.dumps(old) + "\n" + json.dumps(fresh) + "\n")

    await _tap(_ctx(), _update(f"guardian:DENY:{NONCE}", update_id=3))
    assert [x["update_id"] for x in _lines(_relay_dir)] == [2, 3]


@pytest.mark.asyncio
async def test_the_relay_file_stays_under_its_size_cap(_relay_dir, monkeypatch):
    monkeypatch.setattr(relay, "MAX_BYTES", 2000)
    ctx = _ctx()
    for i in range(60):
        await _tap(ctx, _update(f"guardian:APPROVE:{NONCE}", update_id=i))
    path = _relay_dir / "guardian" / "taps.jsonl"
    ids = [x["update_id"] for x in _lines(_relay_dir)]
    assert path.stat().st_size <= 2000 + 400  # cap plus the line just added
    assert ids[-1] == 59 and ids == sorted(ids)  # newest kept, order kept


@pytest.mark.asyncio
async def test_unreadable_lines_never_block_a_write(_relay_dir):
    path = _relay_dir / "guardian" / "taps.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("not json\n" + "{" * 10 + "\n")
    await _tap(_ctx(), _update(f"guardian:APPROVE:{NONCE}", update_id=9))
    assert _lines_tolerant(path)[-1]["update_id"] == 9


def _lines_tolerant(path):
    out = []
    for raw in path.read_text().splitlines():
        try:
            out.append(json.loads(raw))
        except ValueError:
            continue
    return out


@pytest.mark.asyncio
async def test_a_failed_write_pauses_this_bot_and_records_the_pause(_relay_dir, monkeypatch):
    _relay_dir.mkdir(parents=True)
    (_relay_dir / "guardian").write_text("a file where the folder should be")
    recorded = []

    async def _record(reason, seconds, started):
        recorded.append((reason, seconds, started))

    monkeypatch.setattr(relay, "_record_pause", _record)
    ctx = _ctx()
    answer = await _tap(ctx, _update(f"guardian:APPROVE:{NONCE}"))

    ctx.adapter.pause_polling.assert_awaited_once_with(900.0)
    assert recorded == [("relay_write_failed", 900.0, True)]
    assert "Couldn't pass this on" in answer.args[0]
    assert "15 minutes" in answer.args[0] and "again" in answer.args[0]


@pytest.mark.asyncio
async def test_a_failed_write_with_no_pause_says_the_guardian_will_ask_again(
    _relay_dir,
    monkeypatch,
):
    _relay_dir.mkdir(parents=True)
    (_relay_dir / "guardian").write_text("x")
    recorded = []

    async def _record(reason, seconds, started):
        recorded.append((reason, seconds, started))

    monkeypatch.setattr(relay, "_record_pause", _record)
    answer = await _tap(_ctx(pause_result=None), _update(f"guardian:APPROVE:{NONCE}"))
    assert recorded == [("relay_write_failed", 900.0, False)]
    assert "Couldn't pass this on" in answer.args[0]
    assert "ask again" in answer.args[0]


@pytest.mark.asyncio
async def test_a_read_directly_tap_is_relayed_and_pauses_this_bot(_relay_dir, monkeypatch):
    recorded = []

    async def _record(reason, seconds, started):
        recorded.append((reason, seconds, started))

    monkeypatch.setattr(relay, "_record_pause", _record)
    ctx = _ctx()
    answer = await _tap(ctx, _update(f"guardian:READ:{NONCE}"))

    assert [x["data"] for x in _lines(_relay_dir)] == [f"guardian:READ:{NONCE}"]
    ctx.adapter.pause_polling.assert_awaited_once_with(900.0)
    assert recorded == [("owner_read_request", 900.0, True)]
    assert "15 minutes" in answer.args[0]


@pytest.mark.asyncio
async def test_a_pause_is_recorded_locally_and_as_a_guardian_event(tmp_path, monkeypatch):
    """The owner monitors how often Genesis pauses itself. Each pause is one
    line in a container-local file (works under the legacy bridge and when the
    shared folder is what broke) and, where a runtime exists, one event."""
    monkeypatch.undo()
    log = tmp_path / "telegram_pauses.jsonl"
    monkeypatch.setattr(relay, "PAUSE_LOG", log)
    bus = MagicMock()
    bus.emit = AsyncMock()
    rt = MagicMock()
    rt.event_bus = bus
    from genesis.runtime import GenesisRuntime

    monkeypatch.setattr(GenesisRuntime, "peek", classmethod(lambda cls: rt))
    await relay._record_pause("relay_write_failed", 900.0, True)

    (line,) = [json.loads(x) for x in log.read_text().splitlines()]
    assert (line["reason"], line["seconds"], line["started"]) == ("relay_write_failed", 900.0, True)
    assert abs(line["ts"] - time.time()) < 60
    (call,) = bus.emit.await_args_list
    from genesis.observability.types import Subsystem

    assert call.args[0] == Subsystem.GUARDIAN
    assert call.args[2] == "guardian.telegram_paused"
    assert call.kwargs["reason"] == "relay_write_failed"
    assert call.kwargs["seconds"] == 900.0 and call.kwargs["started"] is True


@pytest.mark.asyncio
async def test_a_pause_with_no_runtime_is_still_counted(tmp_path, monkeypatch):
    """No runtime or event log (a failed bootstrap, the database down): the local
    line is still written and nothing raises."""
    monkeypatch.undo()
    log = tmp_path / "telegram_pauses.jsonl"
    monkeypatch.setattr(relay, "PAUSE_LOG", log)
    from genesis.runtime import GenesisRuntime

    monkeypatch.setattr(GenesisRuntime, "peek", classmethod(lambda cls: None))
    await relay._record_pause("owner_read_request", 900.0, True)
    assert len(log.read_text().splitlines()) == 1


@pytest.mark.asyncio
async def test_a_second_failure_on_the_same_button_does_not_pause_again(_relay_dir, monkeypatch):
    """After a pause the bot reads the re-tap the Guardian already read directly.
    With the folder still broken it must not pause again (and ask for yet another
    tap): one pause per button (within REPAUSE_S). Another question, another pause."""
    _relay_dir.mkdir(parents=True)
    (_relay_dir / "guardian").write_text("x")
    recorded = []

    async def _record(reason, seconds, started):
        recorded.append(reason)

    monkeypatch.setattr(relay, "_record_pause", _record)
    ctx = _ctx()
    await _tap(ctx, _update(f"guardian:APPROVE:{NONCE}", update_id=1))
    answer = await _tap(ctx, _update(f"guardian:APPROVE:{NONCE}", update_id=2))
    assert ctx.adapter.pause_polling.await_count == 1
    assert recorded == ["relay_write_failed"]
    assert "ask again" in answer.args[0]

    await _tap(ctx, _update("guardian:DENY:ba9876543210", update_id=3))
    assert ctx.adapter.pause_polling.await_count == 2


@pytest.mark.asyncio
async def test_6007_a_reminder_on_the_same_nonce_can_pause_again(_relay_dir, monkeypatch):
    """A Guardian reminder keeps the open nonce (#6007), so the once-per-button
    rule is once per window: a tap on a reminder hours later pauses again."""
    _relay_dir.mkdir(parents=True)
    (_relay_dir / "guardian").write_text("x")
    ctx = _ctx()
    await _tap(ctx, _update(f"guardian:APPROVE:{NONCE}", update_id=1))
    later = time.time() + relay.REPAUSE_S + 1
    monkeypatch.setattr(relay.time, "time", lambda: later)
    await _tap(ctx, _update(f"guardian:APPROVE:{NONCE}", update_id=2))
    assert ctx.adapter.pause_polling.await_count == 2


@pytest.mark.asyncio
async def test_the_pause_log_keeps_its_newest_half_past_its_cap(tmp_path, monkeypatch):
    monkeypatch.undo()
    log = tmp_path / "telegram_pauses.jsonl"
    monkeypatch.setattr(relay, "PAUSE_LOG", log)
    monkeypatch.setattr(relay, "PAUSE_LOG_MAX_BYTES", 500)
    from genesis.runtime import GenesisRuntime

    monkeypatch.setattr(GenesisRuntime, "peek", classmethod(lambda cls: MagicMock(event_bus=None)))
    for i in range(20):
        await relay._record_pause(f"r{i}", 900.0, True)
    lines = [json.loads(x)["reason"] for x in log.read_text().splitlines()]
    assert log.stat().st_size < 1000
    assert lines[-1] == "r19" and lines == sorted(lines, key=lambda r: int(r[1:]))


@pytest.mark.asyncio
async def test_a_pause_that_did_not_start_leaves_the_button_free_to_pause_later(
    _relay_dir, monkeypatch,
):
    _relay_dir.mkdir(parents=True)
    (_relay_dir / "guardian").write_text("x")
    ctx = _ctx(pause_result=None)
    await _tap(ctx, _update(f"guardian:APPROVE:{NONCE}", update_id=1))
    ctx.adapter.pause_polling = AsyncMock(return_value="started")
    await _tap(ctx, _update(f"guardian:APPROVE:{NONCE}", update_id=2))
    ctx.adapter.pause_polling.assert_awaited_once_with(900.0)


@pytest.mark.asyncio
async def test_a_tap_during_a_running_pause_is_not_counted_as_a_new_pause(
    _relay_dir, monkeypatch,
):
    _relay_dir.mkdir(parents=True)
    (_relay_dir / "guardian").write_text("x")
    recorded = []

    async def _record(reason, seconds, started):
        recorded.append(reason)

    monkeypatch.setattr(relay, "_record_pause", _record)
    answer = await _tap(_ctx(pause_result="already"), _update(f"guardian:APPROVE:{NONCE}"))
    assert recorded == []
    assert "already stopped reading Telegram" in answer.args[0]


@pytest.mark.asyncio
async def test_a_stalled_shared_folder_never_blocks_the_event_loop(_relay_dir, monkeypatch):
    """A write that hangs (a stalled host disk behind the mount) fails after the
    write deadline and pauses; the event loop keeps running meanwhile."""
    import threading

    release = threading.Event()
    monkeypatch.setattr(relay, "WRITE_DEADLINE_S", 0.3)
    monkeypatch.setattr(relay, "_append_sync", lambda line, path, deadline: release.wait(5) or True)
    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.02)
            ticks += 1

    t = asyncio.create_task(ticker())
    ctx = _ctx()
    try:
        answer = await _tap(ctx, _update(f"guardian:APPROVE:{NONCE}"))
    finally:
        release.set()
        t.cancel()
    assert ticks >= 5
    ctx.adapter.pause_polling.assert_awaited_once_with(900.0)
    assert "Couldn't pass this on" in answer.args[0]


@pytest.mark.asyncio
async def test_a_write_waiting_behind_a_stuck_one_fails_and_never_lands(_relay_dir, monkeypatch):
    """One deadline covers the lock wait and the write: a tap reported failed
    must not appear in the file afterwards."""
    monkeypatch.setattr(relay, "WRITE_DEADLINE_S", 0.3)
    assert relay._write_lock.acquire()
    try:
        ok = await relay._append({"update_id": 1, "ts": time.time(), "data": "x"})
    finally:
        relay._write_lock.release()
    await asyncio.sleep(0.5)
    assert ok is False
    assert _lines(_relay_dir) == []


@pytest.mark.asyncio
async def test_a_write_past_its_deadline_after_the_prune_does_not_land(_relay_dir, monkeypatch):
    monkeypatch.setattr(relay, "WRITE_DEADLINE_S", 0.2)

    def slow_prune(path, incoming):
        time.sleep(0.4)

    monkeypatch.setattr(relay, "_prune", slow_prune)
    ok = await relay._append({"update_id": 2, "ts": time.time(), "data": "x"})
    await asyncio.sleep(0.4)
    assert ok is False
    assert _lines(_relay_dir) == []


@pytest.mark.asyncio
async def test_an_unexpected_error_in_the_write_counts_as_a_failed_write(_relay_dir, monkeypatch):
    def boom(path, incoming):
        raise UnicodeDecodeError("utf-8", b"x", 0, 1, "bad")

    monkeypatch.setattr(relay, "_prune", boom)
    ctx = _ctx()
    answer = await _tap(ctx, _update(f"guardian:APPROVE:{NONCE}"))
    ctx.adapter.pause_polling.assert_awaited_once_with(900.0)
    assert "Couldn't pass this on" in answer.args[0]


@pytest.mark.asyncio
async def test_a_question_never_pauses_twice_however_many_others_paused(
    _relay_dir, monkeypatch,
):
    """One pause per question nonce for the process lifetime: 70 other
    questions pausing in between must not let the first one pause again."""
    ctx = _ctx()
    first = "a00000000001"
    await _tap(ctx, _update(f"guardian:READ:{first}", update_id=1))
    for i in range(70):
        await _tap(ctx, _update(f"guardian:READ:b{i:011x}", update_id=100 + i))
    before = ctx.adapter.pause_polling.await_count
    await _tap(ctx, _update(f"guardian:READ:{first}", update_id=999))
    assert ctx.adapter.pause_polling.await_count == before


def test_a_retained_record_without_its_newline_gets_one(_relay_dir):
    """A short write can leave a whole record without its newline; the next
    prune must restore it, or the next append joins two records on one line."""
    import time as _time

    path = _relay_dir / "guardian" / "taps.jsonl"
    path.parent.mkdir(parents=True)
    rec = json.dumps({"ts": _time.time(), "data": "x"}).encode()
    path.write_bytes(rec)  # no trailing newline
    relay._prune(path, 10)
    assert path.read_bytes() == rec + b"\n"


def test_a_file_of_whole_fresh_records_is_never_rewritten(_relay_dir, monkeypatch):
    """The steady state: every record whole and in age, so a prune writes nothing."""
    import time as _time
    from unittest.mock import MagicMock as _MM

    path = _relay_dir / "guardian" / "taps.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"".join(json.dumps({"ts": _time.time(), "n": i}).encode() + b"\n"
                              for i in range(3)))
    writer = _MM()
    monkeypatch.setattr(relay, "atomic_write_text", writer)
    relay._prune(path, 10)
    assert writer.call_count == 0


def test_a_stalled_open_past_the_deadline_never_writes_the_tap(_relay_dir, monkeypatch):
    """Codex round 2: the deadline check passed, os.open stalled past it, and the
    tap landed after the failure was reported. A late open writes nothing."""
    import os as _os
    import time as _time

    path = _relay_dir / "guardian" / "taps.jsonl"
    real_open = _os.open
    deadline = _time.monotonic() + 0.2

    def slow_open(*a, **k):
        _time.sleep(0.3)  # past the deadline
        return real_open(*a, **k)

    monkeypatch.setattr(relay.os, "open", slow_open)
    assert relay._append_sync(b'{"ts": 1}\n', path, deadline) is False
    assert not path.exists() or path.read_bytes() == b""
