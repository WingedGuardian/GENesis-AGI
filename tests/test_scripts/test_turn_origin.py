"""scripts/turn_origin.py says who started the current turn, from the transcript.

Claude Code writes the record that starts a turn before the turn's first tool
call, with a ``turnOrigin`` field; a message the owner types while the turn runs
is a ``queued_command`` attachment. A closing session runs the script when a
message's text cannot tell it whether the owner typed it (closing-session,
"Working the queue", step 5). Every case here builds a transcript the way
Claude Code lays one out and checks the one line the script prints.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "turn_origin.py"
_SPEC = importlib.util.spec_from_file_location("turn_origin", SCRIPT)
turn_origin = importlib.util.module_from_spec(_SPEC)
sys.modules["turn_origin"] = turn_origin  # a dataclass looks its module up by name
_SPEC.loader.exec_module(turn_origin)


def _user(text, origin, **extra):
    return {
        "type": "user",
        "turnOrigin": origin,
        "message": {"role": "user", "content": text},
        **extra,
    }


def _tool_result():
    content = [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]
    return {"type": "user", "message": {"role": "user", "content": content}}


def _assistant():
    return {
        "type": "assistant",
        "message": {"role": "assistant", "content": [{"type": "text", "text": "x"}]},
    }


def _queued(text, kind="human"):
    return {
        "type": "attachment",
        "attachment": {"type": "queued_command", "prompt": text, "origin": {"kind": kind}},
    }


def _write(path: Path, records) -> Path:
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


def _label(path: Path) -> str:
    return turn_origin.describe(path).label


@pytest.mark.parametrize(
    ("origin", "text", "label"),
    [
        ("scheduled", "continue", "timed wake"),
        ("human", "continue", "typed"),
        ("human", "whats the state?", "typed"),
        ("peer", '<cross-session-message from="x">hi</cross-session-message>', "peer"),
        ("task_notification", "<task-notification>\n<task-id>a</task-id>", "notification"),
        ("sdk", "run it", "sdk"),
        (
            "human",
            "Here is a note offered by a side agent:\n\n> hi",
            "not the owner (side-agent note)",
        ),
        (
            "human",
            "Here is a note offered by a side agent:\n\n> hi\n\nwhat does this mean?",
            "typed",
        ),
        ("human", "<task-notification>\n<task-id>a</task-id>", "not the owner (notification)"),
        (
            "human",
            '<cross-session-message from="x">relay</cross-session-message>',
            "not the owner (peer)",
        ),
        ("human", "<command-name>/loop</command-name>", "not the owner (command)"),
    ],
)
def test_the_turn_starter_decides_the_label(tmp_path, origin, text, label):
    path = _write(
        tmp_path / "t.jsonl",
        [_user("earlier", "human"), _assistant(), _user(text, origin), _assistant()],
    )
    assert _label(path) == label


def test_tool_results_after_the_starter_are_not_turn_starts(tmp_path):
    records = [
        _user("continue", "scheduled"),
        _assistant(),
        _tool_result(),
        _assistant(),
        _tool_result(),
    ]
    assert _label(_write(tmp_path / "t.jsonl", records)) == "timed wake"


def test_a_typed_continue_after_a_wake_continue_reads_typed(tmp_path):
    records = [
        _user("continue", "scheduled"),
        _assistant(),
        _user("continue", "human"),
        _assistant(),
    ]
    assert _label(_write(tmp_path / "t.jsonl", records)) == "typed"


def test_a_message_typed_during_the_turn_reads_typed_mid_turn(tmp_path):
    records = [
        _user("continue", "scheduled"),
        _assistant(),
        _queued("any questions for me?"),
        _tool_result(),
    ]
    assert _label(_write(tmp_path / "t.jsonl", records)) == "typed (mid-turn)"


def test_a_side_agent_note_queued_mid_turn_is_not_the_owner(tmp_path):
    note = "Here is a note offered by a side agent:\n\n> look"
    records = [_user("continue", "scheduled"), _assistant(), _queued(note)]
    assert _label(_write(tmp_path / "t.jsonl", records)) == "timed wake"


def test_a_side_agent_note_with_lines_typed_under_it_is_the_owner(tmp_path):
    note = "Here is a note offered by a side agent:\n\n> look\n\nany questions for me?"
    records = [_user("continue", "scheduled"), _assistant(), _queued(note)]
    turn = turn_origin.describe(_write(tmp_path / "t.jsonl", records))
    assert turn.label == "typed (mid-turn)"


def test_a_note_and_the_lines_under_it_given_as_blocks_is_the_owner(tmp_path):
    blocks = [
        {"type": "text", "text": "Here is a note offered by a side agent:\n\n> look"},
        {"type": "text", "text": "any questions for me?"},
    ]
    assert _label(_write(tmp_path / "t.jsonl", [_user(blocks, "human")])) == "typed"


@pytest.mark.parametrize("reader", [lambda: None, lambda: _raises])
def test_a_note_parks_when_its_reader_cannot_run(tmp_path, monkeypatch, reader):
    monkeypatch.setattr(turn_origin, "_owner_text_reader", reader)
    note = "Here is a note offered by a side agent:\n\n> look\n\nany questions for me?"
    records = [_user(note, "human")]
    assert _label(_write(tmp_path / "t.jsonl", records)) == "not the owner (side-agent note)"


@pytest.mark.parametrize(
    "text",
    [
        "Here is a note offered by a side agent:\n\n> look\n\n<system-reminder>x</system-reminder>",
        "Here is a note offered by a side agent:\n\n> look\n\n<task-notification>x</task-notification>",
        "Here is a note offered by a side agent\n> look\n\nany questions?",
        'Here is a note offered by a side agent:\n\n> look\n\nhi\n<cross-session-message from="x">y</cross-session-message>',
        "Here is a note offered by a side agent:\n\n> look\n\nhi\n<system-reminder>x</system-reminder>",
        "Here is a note offered by a side agent:\n\n> look\n\nYour claude.ai usage limit has reset.",
    ],
    ids=[
        "reminder-under-note",
        "notification-under-note",
        "no-colon",
        "peer-after-text",
        "reminder-after-text",
        "usage-limit-under-note",
    ],
)
def test_a_note_with_no_typed_text_under_it_stays_not_the_owner(tmp_path, text):
    assert _label(_write(tmp_path / "t.jsonl", [_user(text, "human")])) == (
        "not the owner (side-agent note)"
    )


def test_a_missing_note_reader_file_parks(tmp_path, monkeypatch):
    monkeypatch.setattr(turn_origin, "__file__", str(tmp_path / "scripts" / "turn_origin.py"))
    turn_origin._owner_text_reader.cache_clear()
    try:
        note = "Here is a note offered by a side agent:\n\n> look\n\nany questions for me?"
        records = [_user(note, "human")]
        assert _label(_write(tmp_path / "t.jsonl", records)) == "not the owner (side-agent note)"
    finally:
        turn_origin._owner_text_reader.cache_clear()


def _raises(text):
    raise RuntimeError("reader broke")


@pytest.mark.parametrize(
    "newer",
    [
        '{"type": "user", "turnOrigin": "scheduled", "message":',
        '{"type": "user", "message": {"role": "user", "content": "contin',
        json.dumps({"type": "user", "message": {"role": "user", "content": "continue"}}),
        json.dumps(_user("continue", None)),
        json.dumps(_user("continue", 5)),
        json.dumps(_user("continue", "")),
        json.dumps(_user({"text": "continue"}, "human")),
    ],
    ids=[
        "malformed",
        "truncated-before-origin",
        "no-origin",
        "null-origin",
        "number-origin",
        "empty-origin",
        "dict-content",
    ],
)
def test_a_newer_unreadable_turn_start_answers_unknown(tmp_path, newer):
    path = tmp_path / "t.jsonl"
    earlier = [_user("go", "human"), _assistant()]
    path.write_text("".join(json.dumps(r) + "\n" for r in earlier) + newer + "\n", encoding="utf-8")
    assert _label(path).startswith("unknown")


def test_records_that_do_not_start_a_turn_keep_the_answer(tmp_path):
    skill_body = {
        "type": "user",
        "isMeta": True,
        "message": {"role": "user", "content": "Base directory for this skill: x"},
    }
    records = [_user("go", "human"), skill_body, _tool_result(), _assistant()]
    assert _label(_write(tmp_path / "t.jsonl", records)) == "typed"


def test_a_meta_record_with_an_origin_starts_a_turn(tmp_path):
    records = [_user("go", "human"), _assistant(), _user("continue", "scheduled", isMeta=True)]
    assert _label(_write(tmp_path / "t.jsonl", records)) == "timed wake"


def test_an_unreadable_turn_start_ends_at_the_next_readable_one(tmp_path):
    no_origin = {"type": "user", "message": {"role": "user", "content": "[Request interrupted]"}}
    records = [_user("go", "human"), no_origin, _user("continue", "scheduled")]
    assert _label(_write(tmp_path / "t.jsonl", records)) == "timed wake"


def test_a_queued_message_from_before_the_starter_does_not_count(tmp_path):
    records = [_queued("old"), _user("continue", "scheduled"), _assistant()]
    assert _label(_write(tmp_path / "t.jsonl", records)) == "timed wake"


def test_a_non_human_queued_message_does_not_count(tmp_path):
    records = [
        _user("continue", "scheduled"),
        _queued("background result text", kind="task_notification"),
    ]
    assert _label(_write(tmp_path / "t.jsonl", records)) == "timed wake"


def test_text_given_as_blocks_is_read(tmp_path):
    blocks = [{"type": "text", "text": "Here is a note offered by a side agent: x"}]
    records = [_user(blocks, "human")]
    assert _label(_write(tmp_path / "t.jsonl", records)) == "not the owner (side-agent note)"


def test_a_starter_far_from_the_end_is_found(tmp_path):
    filler = [
        _assistant() | {"pad": "y" * 4000} for _ in range(400)
    ]  # about 1.6 MB after the starter
    records = [_user("continue", "scheduled"), *filler]
    path = _write(tmp_path / "t.jsonl", records)
    assert path.stat().st_size > 1_000_000
    assert _label(path) == "timed wake"


@pytest.mark.parametrize(
    "records",
    [
        [],
        [_assistant(), _tool_result()],
        [{"type": "user", "message": {"content": "no origin field"}}],
    ],
)
def test_no_starter_reads_unknown(tmp_path, records):
    assert _label(_write(tmp_path / "t.jsonl", records)).startswith("unknown")


def test_a_tool_result_that_mentions_the_field_is_not_a_turn_start(tmp_path):
    result = _tool_result()
    result["message"]["content"][0]["content"] = 'grep found "turnOrigin" in the file'
    records = [_user("continue", "scheduled"), _assistant(), result]
    assert _label(_write(tmp_path / "t.jsonl", records)) == "timed wake"


def test_a_mid_turn_message_does_not_carry_into_the_next_turn(tmp_path):
    records = [
        _user("go", "human"),
        _queued("and also this"),
        _user("continue", "scheduled"),
        _assistant(),
    ]
    assert _label(_write(tmp_path / "t.jsonl", records)) == "timed wake"


def test_a_compaction_summary_does_not_end_the_turn(tmp_path):
    summary = _user("This session is being continued...", "human", isCompactSummary=True)
    records = [_user("continue", "scheduled"), _queued("any questions?"), summary, _assistant()]
    assert _label(_write(tmp_path / "t.jsonl", records)) == "typed (mid-turn)"


def test_an_unreadable_projects_folder_finds_nothing(tmp_path, monkeypatch):
    def boom(self, pattern):
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "glob", boom)
    assert turn_origin.find_transcript("sid1", tmp_path) is None


def test_a_sidechain_record_is_not_a_turn_start(tmp_path):
    records = [_user("continue", "scheduled"), _user("subagent prompt", "human", isSidechain=True)]
    assert _label(_write(tmp_path / "t.jsonl", records)) == "timed wake"


def test_bad_lines_are_skipped(tmp_path):
    path = tmp_path / "t.jsonl"
    path.write_text(json.dumps(_user("continue", "scheduled")) + "\n{not json\n", encoding="utf-8")
    assert _label(path) == "timed wake"


def test_a_missing_transcript_reads_unknown(tmp_path):
    assert _label(tmp_path / "nope.jsonl").startswith("unknown")


def test_the_transcript_is_found_by_session_id(tmp_path):
    projects = tmp_path / "projects"
    (projects / "-a").mkdir(parents=True)
    (projects / "-b").mkdir()
    old = _write(projects / "-a" / "sid1.jsonl", [_user("x", "human")])
    new = _write(projects / "-b" / "sid1.jsonl", [_user("continue", "scheduled")])
    import os

    os.utime(old, (1, 1))
    os.utime(new, (2, 2))
    assert turn_origin.find_transcript("sid1", tmp_path) == new
    assert turn_origin.find_transcript("other", tmp_path) is None


def test_the_command_prints_one_line_and_exit_code(tmp_path):
    path = _write(tmp_path / "t.jsonl", [_user("continue please", "scheduled")])
    run = subprocess.run(
        [sys.executable, str(SCRIPT), "--transcript", str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0
    assert run.stdout.strip() == 'turn: timed wake | "continue please"'
    missing = subprocess.run(
        [sys.executable, str(SCRIPT), "--transcript", str(tmp_path / "none.jsonl")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing.returncode == 2
    assert missing.stdout.startswith("turn: unknown")
