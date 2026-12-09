"""The Stop / SessionEnd capture hook, run as the harness runs it (a subprocess, JSON on stdin).

Fake questions and answers only: real transcript content is private.
"""

from __future__ import annotations

import ast
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from tests.conftest import private_module

REPO = Path(__file__).resolve().parents[2]
HOOK = REPO / "scripts" / "structured_answer_capture.py"


def _answer_record(tid="toolu_hook1", **over):
    question = {
        "question": "Ship it?",
        "header": "Ship",
        "options": [
            {"label": "Yes", "description": "ship"},
            {"label": "No", "description": "hold"},
        ],
        "multiSelect": False,
    }
    rec = {
        "type": "user",
        "uuid": "u-hook",
        "timestamp": "2026-11-28T20:00:00.000Z",
        "sessionId": "sess-hook",
        "entrypoint": "cli",
        "isSidechain": False,
        "message": {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": tid, "content": "ok"}],
        },
        "toolUseResult": {
            "questions": [question],
            "answers": {"Ship it?": "Yes"},
            "annotations": {},
        },
    }
    rec.update(over)
    return rec


@pytest.fixture
def db(tmp_path):
    from genesis.db.schema._tables import TABLES

    path = tmp_path / "genesis.db"
    conn = sqlite3.connect(path)
    conn.execute(TABLES["ruling_candidates"])
    conn.commit()
    conn.close()
    return path


def _count(db):
    conn = sqlite3.connect(db)
    try:
        return conn.execute("SELECT COUNT(*) FROM ruling_candidates").fetchone()[0]
    finally:
        conn.close()


def _transcript(tmp_path, records):
    # Each answer is preceded by the assistant record that made the AskUserQuestion
    # call, as in a real transcript: capture keeps only results of such a call.
    lines = []
    for r in records:
        tid = r["message"]["content"][0]["tool_use_id"]
        call = {
            "type": "assistant",
            "isSidechain": False,
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": tid, "name": "AskUserQuestion", "input": {}}
                ],
            },
        }
        lines.append(json.dumps(call, separators=(",", ":")))
        lines.append(json.dumps(r))
    path = tmp_path / "sess-hook.jsonl"
    path.write_text("".join(line + "\n" for line in lines))
    return path


def _run(payload, db, *, dispatched=False):
    env = {k: v for k, v in os.environ.items() if k != "GENESIS_CC_SESSION"}
    env["GENESIS_DB_PATH"] = str(db)
    # The real hook would start the judge worker, which calls a hosted model:
    # never from a test. The spawn has its own tests below, with Popen stubbed.
    env["GENESIS_RULING_JUDGE_DISABLED"] = "1"
    if dispatched:
        env["GENESIS_CC_SESSION"] = "1"
    stdin = payload if isinstance(payload, str) else json.dumps(payload)
    return subprocess.run(
        [sys.executable, str(HOOK)],
        input=stdin,
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )


def _stop(transcript, event="Stop"):
    return {"hook_event_name": event, "transcript_path": str(transcript), "session_id": "sess-hook"}


@pytest.mark.parametrize("event", ["Stop", "SessionEnd"])
def test_an_answer_in_the_transcript_is_captured_once(tmp_path, db, event):
    t = _transcript(tmp_path, [_answer_record()])
    first = _run(_stop(t, event), db)
    assert first.returncode == 0 and first.stdout == ""
    assert _count(db) == 1
    second = _run(_stop(t, event), db)
    assert second.returncode == 0 and _count(db) == 1


def test_a_dispatched_session_captures_nothing(tmp_path, db):
    t = _transcript(tmp_path, [_answer_record()])
    assert _run(_stop(t), db, dispatched=True).returncode == 0
    assert _count(db) == 0


def test_other_events_capture_nothing(tmp_path, db):
    t = _transcript(tmp_path, [_answer_record()])
    assert _run(_stop(t, "PreCompact"), db).returncode == 0
    assert _count(db) == 0


@pytest.mark.parametrize(
    "payload",
    [
        "not json",
        "",
        '{"hook_event_name": "Stop"}',
        '{"hook_event_name": "Stop", "transcript_path": "/nonexistent.jsonl"}',
    ],
)
def test_bad_or_incomplete_input_exits_zero_and_writes_nothing(db, payload):
    proc = _run(payload, db)
    assert proc.returncode == 0 and proc.stdout == ""
    assert _count(db) == 0


def test_a_failure_inside_the_capture_still_exits_zero(tmp_path):
    t = _transcript(tmp_path, [_answer_record()])
    not_a_db = tmp_path / "junk.db"
    not_a_db.write_bytes(b"not a database " * 50)
    proc = _run(_stop(t), not_a_db)
    assert proc.returncode == 0 and proc.stdout == ""
    assert "not written" in proc.stderr


def test_question_results_without_answers_are_reported(tmp_path, db):
    rec = _answer_record()
    rec["toolUseResult"] = {"questions": rec["toolUseResult"]["questions"]}
    t = _transcript(tmp_path, [rec])
    proc = _run(_stop(t), db)
    assert proc.returncode == 0 and "carried no answers" in proc.stderr
    assert _count(db) == 0


def test_settings_register_exactly_the_scan_events():
    settings = json.loads((REPO / ".claude" / "settings.json").read_text())
    hook = private_module("structured_answer_capture", HOOK)
    accepted = set(hook._SCAN_EVENTS)
    assert accepted, "_SCAN_EVENTS is empty: this test would pass vacuously"
    registered = {
        event
        for event, groups in settings["hooks"].items()
        for group in groups
        for entry in group.get("hooks", [])
        if "structured_answer_capture.py" in entry.get("command", "")
    }
    assert registered == accepted


def test_the_hook_is_on_the_review_hook_surface():
    # Read the constant from source: review_budget imports sibling scripts at load.
    tree = ast.parse((REPO / "scripts" / "review_budget.py").read_text())
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "HOOK_SURFACE_FILES" for t in node.targets
        ):
            names = {
                c.value
                for c in ast.walk(node.value)
                if isinstance(c, ast.Constant) and isinstance(c.value, str)
            }
    assert names, "HOOK_SURFACE_FILES not found: this test would pass vacuously"
    assert "scripts/structured_answer_capture.py" in names


@pytest.fixture
def spawner(tmp_path, monkeypatch):
    """The hook loaded in-process with its stamp and log under tmp_path and Popen recorded."""
    hook = private_module("structured_answer_capture_spawn", HOOK)
    monkeypatch.setattr(hook, "_JUDGE_STAMP", tmp_path / "sa" / "ruling_judge.stamp")
    monkeypatch.setattr(hook, "_JUDGE_ERR_LOG", tmp_path / "sa" / "ruling_judge_err.log")
    monkeypatch.delenv("GENESIS_RULING_JUDGE_DISABLED", raising=False)
    calls = []
    monkeypatch.setattr(hook.subprocess, "Popen", lambda argv, **kw: calls.append((argv, kw)))
    return hook, calls


def test_the_judge_starts_at_most_once_per_interval(spawner):
    hook, calls = spawner
    assert hook.spawn_judge(now=10_000.0) is True
    assert hook.spawn_judge(now=10_000.0 + hook.SPAWN_INTERVAL_S - 1) is False
    assert hook.spawn_judge(now=10_000.0 + hook.SPAWN_INTERVAL_S + 1) is True
    assert len(calls) == 2
    argv, kw = calls[0]
    assert argv[1].endswith("ruling_judge_worker.py") and argv[2] == "--db-path"
    assert kw["start_new_session"] is True and kw["stdout"] is hook.subprocess.DEVNULL


def test_the_kill_switch_stops_the_spawn(spawner, monkeypatch):
    hook, calls = spawner
    monkeypatch.setenv("GENESIS_RULING_JUDGE_DISABLED", "1")
    assert hook.spawn_judge(now=10_000.0) is False and calls == []


def test_a_failed_spawn_never_raises(spawner, monkeypatch, capsys):
    hook, _ = spawner

    def boom(*_a, **_k):
        raise OSError("no fork")

    monkeypatch.setattr(hook.subprocess, "Popen", boom)
    assert hook.spawn_judge(now=10_000.0) is False
    assert "judge not started" in capsys.readouterr().err


def test_main_spawns_after_capture_even_when_capture_fails(spawner, monkeypatch):
    hook, calls = spawner
    monkeypatch.delenv("GENESIS_CC_SESSION", raising=False)
    monkeypatch.setattr(hook.sys, "stdin", __import__("io").StringIO("not json"))
    assert hook.main() == 0 and len(calls) == 1


def test_a_stamp_from_the_future_does_not_block_the_judge(spawner):
    hook, calls = spawner
    assert hook.spawn_judge(now=50_000.0) is True
    assert hook.spawn_judge(now=40_000.0) is True  # the clock went back: stamp is in the future
    assert len(calls) == 2
