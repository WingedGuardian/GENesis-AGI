"""The prompt hook heals this session's terminal ``cc_sessions`` row.

Session-start registration is fail-open (1 s lock wait, silence on any miss),
so a live interactive conversation can be left with no row, or with the pid of
another process it was resumed from. The MCP session stamp (#4909) and the
reaper both key on that row's pid, so the prompt hook re-runs the registration
write for an interactive session; a headless run only touches an existing row,
as session start registers none for it.
"""

from __future__ import annotations

import sqlite3
import sys
import time
from pathlib import Path

import aiosqlite
import pytest

_REPO_DIR = Path(__file__).resolve().parent.parent.parent
for _path in (_REPO_DIR / "scripts", _REPO_DIR / "scripts" / "hooks"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import proactive_memory_hook as hook  # noqa: E402
import register_cc_session  # noqa: E402

from genesis.db.schema import create_all_tables  # noqa: E402

_CLAUDE = 4242


@pytest.fixture
async def db_path(tmp_path):
    path = tmp_path / "genesis.db"
    async with aiosqlite.connect(path) as conn:
        await create_all_tables(conn)
    return path


def _ancestor(monkeypatch, found):
    monkeypatch.setattr(register_cc_session, "_claude_ancestor", lambda pid: found)


def _rows(path):
    with sqlite3.connect(path) as db:
        db.row_factory = sqlite3.Row
        return [
            dict(r)
            for r in db.execute(
                "SELECT id, cc_session_id, pid, status, model, last_activity_at FROM cc_sessions"
            )
        ]


def _insert(path, sid, *, pid, status="active", last="2026-11-28T10:00:00+00:00"):
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO cc_sessions (id, cc_session_id, session_type, model, source_tag, status, pid, "
            "started_at, last_activity_at) VALUES (?, ?, 'foreground', 'synthetic', 'foreground', ?, ?, ?, ?)",
            (sid, sid, status, pid, last, last),
        )


async def test_an_interactive_session_with_no_row_gets_one(db_path, monkeypatch):
    _ancestor(monkeypatch, (_CLAUDE, ["claude", "--resume", "x"]))
    hook._refresh_terminal_row(db_path, "conv-live", "claude-opus-5-5")
    [row] = _rows(db_path)
    assert (row["id"], row["cc_session_id"], row["pid"], row["status"]) == (
        "conv-live",
        "conv-live",
        _CLAUDE,
        "active",
    )
    assert row["model"] == "claude-opus-5-5"


async def test_a_resumed_row_takes_this_process_pid(db_path, monkeypatch):
    _insert(db_path, "conv-a", pid=_CLAUDE + 1, status="completed")
    _ancestor(monkeypatch, (_CLAUDE, ["claude"]))
    hook._refresh_terminal_row(db_path, "conv-a", None)
    [row] = _rows(db_path)
    assert (row["pid"], row["status"], row["model"]) == (_CLAUDE, "active", "synthetic")
    assert row["last_activity_at"] > "2026-11-28T10:00:00+00:00"


@pytest.mark.parametrize("argv", [["claude", "-p", "task"], ["claude", "--print=text"]])
async def test_a_headless_run_creates_no_row(db_path, monkeypatch, argv):
    _ancestor(monkeypatch, (_CLAUDE, argv))
    hook._refresh_terminal_row(db_path, "headless", None)
    assert _rows(db_path) == []


async def test_a_headless_run_only_touches_an_existing_row(db_path, monkeypatch):
    _insert(db_path, "managed", pid=_CLAUDE + 1)
    _ancestor(monkeypatch, (_CLAUDE, ["claude", "-p"]))
    hook._refresh_terminal_row(db_path, "managed", None)
    [row] = _rows(db_path)
    assert row["pid"] == _CLAUDE + 1
    assert row["last_activity_at"] > "2026-11-28T10:00:00+00:00"


async def test_no_claude_ancestor_creates_no_row(db_path, monkeypatch):
    _ancestor(monkeypatch, None)
    hook._refresh_terminal_row(db_path, "orphan", None)
    assert _rows(db_path) == []


async def test_a_channel_row_is_never_rewritten(db_path, monkeypatch):
    # Channel rows are uuid4-plus-link (id != cc_session_id); the registration
    # write keys on the terminal convention, so it adds a terminal row beside
    # the channel row (as session start already does) and never rewrites it.
    with sqlite3.connect(db_path) as db:
        db.execute(
            "INSERT INTO cc_sessions (id, cc_session_id, session_type, model, status, pid, channel, "
            "started_at, last_activity_at) VALUES ('chan-row', 'conv-c', 'foreground', 'm', 'active', 7, "
            "'telegram', '2026-11-28T10:00:00+00:00', '2026-11-28T10:00:00+00:00')"
        )
    _ancestor(monkeypatch, (_CLAUDE, ["claude"]))
    hook._refresh_terminal_row(db_path, "conv-c", None)
    rows = {r["id"]: r for r in _rows(db_path)}
    assert rows["chan-row"]["pid"] == 7
    assert rows["conv-c"]["pid"] == _CLAUDE


def _quiet_heartbeat(monkeypatch):
    monkeypatch.setattr(hook, "_extract_genesis_summary", lambda *_a, **_k: None)
    monkeypatch.setattr(hook, "cached_model", lambda sid: "peer-model")
    monkeypatch.setattr(hook, "resolve_topic", lambda *_a, **_k: None)


async def test_the_prompt_heartbeat_heals_the_row(db_path, monkeypatch):
    # The call site: the heartbeat swallows every exception, so only the row
    # itself shows the refresh ran, with the session's cached model.
    _quiet_heartbeat(monkeypatch)
    _ancestor(monkeypatch, (_CLAUDE, ["claude"]))
    hook._heartbeat_write(db_path, "conv-live", "a prompt")
    [row] = _rows(db_path)
    assert (row["id"], row["pid"], row["model"]) == ("conv-live", _CLAUDE, "peer-model")


async def test_a_spent_deadline_writes_no_row(db_path, monkeypatch):
    _quiet_heartbeat(monkeypatch)
    _ancestor(monkeypatch, (_CLAUDE, ["claude"]))
    hook._heartbeat_write(db_path, "conv-live", "a prompt", deadline=time.monotonic() - 1)
    assert _rows(db_path) == []
