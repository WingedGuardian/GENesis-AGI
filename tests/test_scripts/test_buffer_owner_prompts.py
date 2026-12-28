"""The session message buffer keeps only the owner's own prompts.

``genesis_urgent_alerts._buffer_message`` appended every prompt to the
per-session ``messages.jsonl``: task notifications, peer-session messages,
side-agent notes and harness lines included. Session end builds its bookmark
and "previous session" topic from that buffer, and the stop hook reads its last
line as "this turn's prompt", so harness text became bookmark titles and a
resume phrase in a peer session's message set the resume signal.

With only the owner's prompts buffered, the last line can be an earlier turn's,
so the stop hook reads it only when its timestamp is this turn's.

Install-agnostic: each hook's base directory is ``tmp_path``; nothing touches
the real ``~/.genesis``. The alerts hook is exercised in-process (run as a
subprocess it would import the installed ``genesis`` package, not this tree's).
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta

import pytest

from tests.test_scripts.test_session_id_path_guard import REAL_IDS, _load, _run_hook

_SID = REAL_IDS[0]
_T0 = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)

# Longer than the 200 characters the buffer keeps, so a classifier run on the
# stored copy would see no closing tag and call it the owner's.
_NOTIFICATION = (
    "<task-notification>\n<task-id>b1c2d3</task-id>\n<status>completed</status>\n"
    "<summary>" + "Background command finished. " * 12 + "</summary>\n</task-notification>"
)
_REMINDER = "<system-reminder>\nA harness reminder.\n</system-reminder>"
_PEER = (
    '<cross-session-message from="uds:/run/x.sock" from-name="build-7" from-mode="bypass">'
    "let's park this until the build is green</cross-session-message>"
)
_NOT_THE_OWNER = {
    "task notification": _NOTIFICATION,
    "notification with a reminder": _NOTIFICATION + "\n" + _REMINDER,
    "peer message": _PEER,
    "side-agent note": "Here is a note offered by a side agent:\n\n> Heads up · park this",
    "usage-limit continuation": "Your claude.ai usage limit has reset. Continue.",
    "harness reminder": _REMINDER,
    "cross-session notice": "[Cross-session idle notice] a peer is idle",
}


@pytest.fixture
def alerts(tmp_path, monkeypatch):
    mod = _load("genesis_urgent_alerts", "genesis_urgent_alerts.py")
    monkeypatch.setattr(mod, "_GENESIS_DIR", tmp_path / ".genesis")
    return mod


def _session(tmp_path):
    return tmp_path / ".genesis" / "sessions" / _SID


def _buffered(tmp_path) -> list[str]:
    f = _session(tmp_path) / "messages.jsonl"
    if not f.exists():
        return []
    return [json.loads(line)["text"] for line in f.read_text().splitlines() if line.strip()]


def test_an_owner_prompt_is_buffered_and_stamps_the_time_file(alerts, tmp_path):
    alerts._buffer_message(_SID, "fix the executor pipeline bug", _T0)
    assert _buffered(tmp_path) == ["fix the executor pipeline bug"]
    assert (_session(tmp_path) / "last_prompt_time").read_text() == _T0.isoformat()


@pytest.mark.parametrize("prompt", _NOT_THE_OWNER.values(), ids=_NOT_THE_OWNER.keys())
def test_a_turn_that_is_not_the_owners_is_not_buffered(alerts, tmp_path, prompt):
    alerts._buffer_message(_SID, "an earlier owner prompt", _T0)
    later = _T0 + timedelta(minutes=5)
    alerts._buffer_message(_SID, prompt, later)
    assert _buffered(tmp_path) == ["an earlier owner prompt"]
    # the clock line's "Last msg" still advances on every turn
    assert (_session(tmp_path) / "last_prompt_time").read_text() == later.isoformat()


def test_a_session_with_no_owner_prompt_has_no_buffer_file(alerts, tmp_path):
    alerts._buffer_message(_SID, _NOTIFICATION, _T0)
    assert not (_session(tmp_path) / "messages.jsonl").exists()
    assert (_session(tmp_path) / "last_prompt_time").read_text() == _T0.isoformat()


@pytest.mark.parametrize(
    "prompt",
    [
        _NOTIFICATION + "\nand also fix the build please",
        _PEER + "\nwhat did we decide about the reranker?",
        '<pasted_content id="1a2b">\nsome text\n</pasted_content id="1a2b">',
        "[The owner is typing this through a chat channel] hello",
    ],
)
def test_owner_text_in_any_wrapper_is_still_buffered(alerts, tmp_path, prompt):
    alerts._buffer_message(_SID, prompt, _T0)
    assert _buffered(tmp_path) == [prompt[:200]]


def test_a_classifier_that_cannot_be_imported_buffers_as_before_and_says_so(
    alerts, tmp_path, monkeypatch, capsys
):
    monkeypatch.setitem(sys.modules, "genesis.memory.turn_kind", None)
    alerts._buffer_message(_SID, _NOTIFICATION, _T0)
    assert _buffered(tmp_path) == [_NOTIFICATION[:200]]
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "turn kind" in err


def test_a_classifier_that_raises_buffers_as_before_and_says_so(
    alerts, tmp_path, monkeypatch, capsys
):
    import genesis.memory.turn_kind as turn_kind

    def boom(prompt):
        raise RuntimeError("classifier broke")

    monkeypatch.setattr(turn_kind, "classify_turn", boom)
    alerts._buffer_message(_SID, _NOTIFICATION, _T0)
    assert _buffered(tmp_path) == [_NOTIFICATION[:200]]
    assert "turn kind" in capsys.readouterr().err


# ── a forwarded side-agent note: the buffer holds what the owner typed under it ──

# Longer than the 200 characters the buffer keeps, as every real note is, so the
# typed line starts past the cut and a buffer of the prompt's head never holds it.
_SIDE_NOTE = (
    "Here is a note offered by a side agent:\n\n"
    "> Heads up · let's park this until the build is green\n>\n"
    + "".join(f"> - quoted line {n} of the note, written by the side agent\n" for n in range(6))
)


def test_the_line_typed_under_a_note_is_what_the_buffer_holds(alerts, tmp_path):
    assert len(_SIDE_NOTE) > 200
    alerts._buffer_message(_SID, _SIDE_NOTE + "\nwhat should we do about it?", _T0)
    assert _buffered(tmp_path) == ["what should we do about it?"]


def test_a_note_with_nothing_typed_under_it_is_not_buffered(alerts, tmp_path):
    alerts._buffer_message(_SID, _SIDE_NOTE, _T0)
    assert _buffered(tmp_path) == []
    assert (_session(tmp_path) / "last_prompt_time").read_text() == _T0.isoformat()


def test_a_long_typed_line_is_cut_like_any_owner_prompt(alerts, tmp_path):
    typed = "why " * 80
    alerts._buffer_message(_SID, _SIDE_NOTE + "\n" + typed, _T0)
    assert _buffered(tmp_path) == [typed.strip()[:200]]


def test_a_module_without_owner_text_buffers_as_before_and_says_so(
    alerts, tmp_path, monkeypatch, capsys
):
    import genesis.memory.turn_kind as turn_kind

    monkeypatch.delattr(turn_kind, "owner_text")
    alerts._buffer_message(_SID, _NOTIFICATION, _T0)
    assert _buffered(tmp_path) == [_NOTIFICATION[:200]]
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "turn kind" in err


# ── the stop hook reads the buffer's last line only when this turn wrote it ──


def _signal(tmp_path):
    return tmp_path / ".genesis" / "last_resume_signal.json"


def _stop(tmp_path):
    return _run_hook(
        "genesis_stop_hook.py",
        {"session_id": _SID, "last_assistant_message": "Noted."},
        tmp_path,
        cwd=tmp_path,
    )


def test_a_resume_phrase_in_this_turns_owner_prompt_writes_the_signal(alerts, tmp_path):
    alerts._buffer_message(_SID, "let's park this for today", _T0)
    _stop(tmp_path)
    assert json.loads(_signal(tmp_path).read_text())["session_id"] == _SID


def test_a_later_turn_that_was_not_buffered_does_not_rewrite_the_signal(alerts, tmp_path):
    alerts._buffer_message(_SID, "let's park this for today", _T0)
    alerts._buffer_message(_SID, _NOTIFICATION, _T0 + timedelta(minutes=5))
    _stop(tmp_path)
    assert not _signal(tmp_path).exists(), "an old owner prompt was read as this turn's"


def test_a_peer_message_holding_a_resume_phrase_writes_no_signal(alerts, tmp_path):
    alerts._buffer_message(_SID, _PEER, _T0)
    _stop(tmp_path)
    assert not _signal(tmp_path).exists()


def test_a_resume_phrase_inside_a_notes_quote_writes_no_signal(alerts, tmp_path):
    # _SIDE_NOTE's quote holds a resume phrase; the typed line does not.
    alerts._buffer_message(_SID, _SIDE_NOTE + "\nwhat should we do about it?", _T0)
    _stop(tmp_path)
    assert not _signal(tmp_path).exists()


def test_a_resume_phrase_typed_under_a_note_writes_the_signal(alerts, tmp_path):
    alerts._buffer_message(_SID, _SIDE_NOTE + "\nlet's come back to this tomorrow", _T0)
    _stop(tmp_path)
    assert json.loads(_signal(tmp_path).read_text())["session_id"] == _SID


def test_a_last_line_older_than_this_turn_is_not_read_as_this_turns_prompt(tmp_path):
    # The stop hook alone: the buffer's last line was written at T0, this turn's
    # prompt arrived five minutes later and was not buffered.
    d = _session(tmp_path)
    d.mkdir(parents=True)
    (d / "messages.jsonl").write_text(
        json.dumps({"text": "let's park this", "timestamp": _T0.isoformat()}) + "\n"
    )
    (d / "last_prompt_time").write_text((_T0 + timedelta(minutes=5)).isoformat())
    _stop(tmp_path)
    assert not _signal(tmp_path).exists()


@pytest.mark.parametrize("state", ["missing", "unreadable", "empty", "not text"])
def test_without_a_usable_time_file_the_last_line_is_read_as_before(tmp_path, state):
    d = _session(tmp_path)
    d.mkdir(parents=True)
    (d / "messages.jsonl").write_text(
        json.dumps({"text": "let's park this", "timestamp": _T0.isoformat()}) + "\n"
    )
    if state == "unreadable":
        (d / "last_prompt_time").mkdir()  # reading it raises
    elif state == "empty":
        (d / "last_prompt_time").write_text("")  # a write cut short
    elif state == "not text":
        (d / "last_prompt_time").write_bytes(b"\xff\xfe\xff")
    _stop(tmp_path)
    assert _signal(tmp_path).exists()


# ── session end builds its topic from the owner's prompts ──


def test_session_end_takes_its_topic_from_the_owners_last_prompt(alerts, tmp_path):
    alerts._buffer_message(_SID, "tighten the recall budget", _T0)
    alerts._buffer_message(_SID, _NOTIFICATION, _T0 + timedelta(minutes=5))
    alerts._buffer_message(_SID, _PEER, _T0 + timedelta(minutes=6))
    _run_hook("genesis_session_end.py", {"session_id": _SID, "reason": "clear"}, tmp_path)
    meta = json.loads((tmp_path / ".genesis" / "last_foreground_session.json").read_text())
    assert meta["topic_hint"] == "tighten the recall budget"
    assert meta["message_count"] == 1


def test_session_end_takes_its_topic_from_the_line_typed_under_a_note(alerts, tmp_path):
    alerts._buffer_message(_SID, "tighten the recall budget", _T0)
    alerts._buffer_message(
        _SID, _SIDE_NOTE + "\nis this worth a follow-up issue?", _T0 + timedelta(minutes=5)
    )
    _run_hook("genesis_session_end.py", {"session_id": _SID, "reason": "clear"}, tmp_path)
    meta = json.loads((tmp_path / ".genesis" / "last_foreground_session.json").read_text())
    assert meta["topic_hint"] == "is this worth a follow-up issue?"
    assert meta["message_count"] == 2
