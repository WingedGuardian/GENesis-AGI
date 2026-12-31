"""Run the actual registration and inventory path with disposable storage."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from genesis.db.crud.terminal_registration import ensure_terminal_session_and_charter_sync as ensure
from genesis.db.schema._tables import TABLES
from tests.conftest import private_module

SID = "01bbda71-b70d-4209-af89-181910cecde0"
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def terminal(tmp_path, monkeypatch):
    path = tmp_path / "data ?#%.db"
    monkeypatch.setattr("genesis.env.genesis_db_path", lambda: path)
    monkeypatch.setenv("GENESIS_DB_PATH", str(path))
    monkeypatch.setenv("GENESIS_HOME", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("GENESIS_CC_SESSION", "GENESIS_SESSION_ORIGIN", "GENESIS_BUILDER_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.syspath_prepend(str(ROOT / "scripts/hooks"))
    adapter = private_module("registration_fixture", ROOT / "scripts/hooks/antigravity_lifecycle.py")
    monkeypatch.setattr(adapter, "attended", lambda pin, cid: True)
    monkeypatch.setattr(adapter, "startup", lambda payload: [payload["external_tag"]])
    monkeypatch.setattr(adapter, "run", lambda *_: "reader")
    event = dict(conversationId=SID, rootConversationId=SID, cwd=str(tmp_path), modelName="native",
                 artifactDirectoryPath=str(tmp_path / ".gemini/antigravity-cli/brain" / SID),
                 lastUserInput="prompt", invocationNum=0)
    with closing(sqlite3.connect(path)) as conn:
        for table in ("cc_sessions", "session_charters", "session_ledger"):
            conn.execute(TABLES[table])
        yield path, conn, adapter, event


def test_repair_resume_and_ledger(terminal):
    _, db, adapter, event = terminal
    # A resumed conversation need not fire SessionStart.
    assert SID in adapter.turn(event)[0]
    assert db.execute("SELECT id,cc_session_id,client,model,pid,source_tag,session_type FROM cc_sessions").fetchall() == [
        (SID, SID, "antigravity", "native", None, "foreground", "foreground")
    ]
    db.execute("DELETE FROM session_charters")
    db.commit()
    assert "Ledger open: 0" in adapter.start(event)[-1]
    db.execute("UPDATE cc_sessions SET status='checkpointed',last_activity_at='old',checkpointed_at='then'")
    db.execute("UPDATE session_charters SET mission='keep me', pointers='[1]', origin_prompt='original'")
    for name, sid, status in (("mine", SID, "open"), ("done", SID, "done"), ("foreign", "other", "open")):
        db.execute("INSERT INTO session_ledger (id,session_id,text,status,created_at) VALUES (?,?,?,?,'now')",
                   (name, sid, "first\nsecond", status))
    db.commit()
    del event["modelName"]
    for _ in range(2):
        tag = adapter.turn(event)[0]
        assert SID in tag and "keep me" in tag and "- mine first second" in tag
        assert "foreign" not in tag and "done" not in tag
    assert db.execute("SELECT status,model,checkpointed_at,last_activity_at!='old' FROM cc_sessions").fetchall() == [
        ("active", "native", None, 1)
    ]
    assert db.execute("SELECT pointers,origin_prompt FROM session_charters").fetchall() == [("[1]", "original")]
    assert db.execute("SELECT COUNT(*) FROM session_ledger").fetchone() == (3,)


@pytest.mark.parametrize("owner", [None, "codex", "voice", "linked", "failed", "orphan", "ledger"])
def test_no_adoption(terminal, owner):
    path, db, adapter, event = terminal
    if owner == "ledger":
        db.execute("INSERT INTO session_ledger(id,session_id,text,created_at) VALUES ('a',?,'private','t')", (SID,))
    else:
        db.execute("INSERT INTO session_charters(session_id,mission,created_at) VALUES (?,'private','t')", (SID,))
    if owner not in {"orphan", "ledger"}:
        db.execute(
            "INSERT INTO cc_sessions(id,cc_session_id,client,source_tag,session_type,model,started_at,"
            "last_activity_at,status) VALUES (?,?,?,?,'foreground','original','t','t',?)",
            ("other" if owner == "linked" else SID, SID, owner if owner in {None, "codex"} else "antigravity",
             "voice" if owner == "voice" else "foreground", "failed" if owner == "failed" else "active"),
        )
    db.commit()
    before = list(db.iterdump())
    assert ensure(path, SID, client="antigravity", model="new") == "client_mismatch"
    for tag in (adapter.start(event)[-1], adapter.turn(event)[0]):
        assert SID not in tag and "private" not in tag
    assert list(db.iterdump()) == before


def test_failed_start_then_recovery(terminal, monkeypatch):
    path, db, adapter, event = terminal
    from genesis.db.integrity import quarantine_path

    marker = quarantine_path()
    marker.write_text(json.dumps({"db_path": str(path), "st_dev": path.stat().st_dev, "st_ino": path.stat().st_ino}))
    assert SID not in adapter.start(event)[-1]
    marker.unlink()
    db.execute("BEGIN IMMEDIATE")
    assert SID not in adapter.turn(event)[0]
    db.rollback()
    db.execute("CREATE TRIGGER fail BEFORE INSERT ON session_charters BEGIN SELECT RAISE(ABORT, 'test'); END")
    assert SID not in adapter.turn(event)[0]
    assert db.execute("SELECT count(*) FROM cc_sessions").fetchone() == (0,)
    db.execute("DROP TRIGGER fail")
    assert SID in adapter.turn(event)[0]
    monkeypatch.setattr(adapter, "checked", lambda _: (_ for _ in ()).throw(ValueError()))
    assert SID not in adapter.turn(event)[0]


@pytest.mark.parametrize("limit", [80, 140])
def test_secret_across_render_boundary(terminal, limit, monkeypatch):
    import secret_values

    path, db, adapter, event = terminal
    secret = "fixture-value-without-a-credential-prefix"
    test_file = path.with_name("secrets.env")
    test_file.write_text(f"TEST_PASSWORD={secret}\n")
    monkeypatch.setenv("SECRETS_PATH", str(test_file))
    monkeypatch.setattr(secret_values, "_pairs", None)
    assert SID in adapter.start(event)[-1]
    text = "a" * (limit - 18) + secret
    if limit == 80:
        db.execute("UPDATE session_charters SET mission=?", (text,))
    else:
        db.execute("INSERT INTO session_ledger(id,session_id,text,created_at) VALUES ('a',?,?,'t')", (SID, text))
    db.commit()
    for tag in (adapter.start(event)[-1], adapter.turn(event)[0]):
        assert "unavailable" in tag and secret[:18] not in tag


def test_automatic_claude_hooks_cannot_use_external_charter(terminal, monkeypatch, capsys):
    from session_heartbeat import resolve_topic

    path, db, adapter, event = terminal
    assert SID in adapter.start(event)[-1]
    db.execute("UPDATE session_charters SET mission='private mission',origin_prompt='private origin'")
    db.commit()
    before = list(db.iterdump())
    scripts = ROOT / "scripts"
    ctx = private_module("registered_context", scripts / "genesis_session_context.py")
    assert ctx._load_charter_db(SID, path) == (None, [])
    compact = private_module("registered_precompact", scripts / "genesis_precompact.py")
    monkeypatch.setattr(compact, "_db_path", lambda: path)
    assert compact._update_charter(path.parent, SID, "other.jsonl") is None
    status = private_module("registered_status", scripts / "genesis_statusline.py")
    monkeypatch.setattr(status, "_db_path", lambda: path)
    assert status._open_ledger_rows(SID) is None
    assert resolve_topic(path, SID) is None
    alerts = private_module("registered_alerts", scripts / "genesis_urgent_alerts.py")
    monkeypatch.setenv("GENESIS_REPO_ROOT", str(path.parent))
    (path.parent / "data").mkdir()
    (path.parent / "data/genesis.db").symlink_to(path)
    alerts._emit_charter_tag(SID)
    assert "private mission" not in capsys.readouterr().out
    assert list(db.iterdump()) == before


def test_ambiguous_owner_after_commit_withholds_inventory(terminal, monkeypatch):
    from genesis.db.crud import terminal_registration

    _, db, adapter, event = terminal

    def link(*args, **kwargs):
        status = ensure(*args, **kwargs)
        db.execute("INSERT INTO cc_sessions (id,cc_session_id,session_type,model,started_at,last_activity_at)"
                   " VALUES ('alias',?,'foreground','other','t','t')", (SID,))
        db.commit()
        return status

    monkeypatch.setattr(terminal_registration, "ensure_terminal_session_and_charter_sync", link)
    assert SID not in adapter.turn(event)[0]


def test_concurrent_start_and_prompt(terminal):
    path, db, _, _ = terminal
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: ensure(path, SID, client="antigravity", model=None), range(2)))
    assert sorted(results) == ["active", "created"]
    assert db.execute("SELECT model FROM cc_sessions").fetchall() == [("unknown",)]
    assert db.execute("SELECT session_id FROM session_charters").fetchall() == [(SID,)]


def test_absent_and_legacy_db(tmp_path):
    path = tmp_path / "absent.db"
    assert ensure(path, SID, client="antigravity", model=None) == "unavailable"
    assert not path.exists()
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE cc_sessions (id TEXT PRIMARY KEY)")
        assert ensure(path, SID, client="antigravity", model=None) == "unavailable"
        assert not db.execute("SELECT * FROM cc_sessions").fetchall()


@pytest.mark.parametrize("case", ["subagent", "dispatch", "headless", "later", "short", "uppercase"])
def test_ineligible_never_refreshes(terminal, case, monkeypatch):
    _, db, adapter, event = terminal
    assert SID in adapter.start(event)[-1]
    db.execute("UPDATE cc_sessions SET last_activity_at='old'")
    db.commit()
    if case == "subagent":
        event["rootConversationId"] = "parent"
    elif case == "dispatch":
        monkeypatch.setenv("GENESIS_CC_SESSION", "1")
    elif case == "headless":
        monkeypatch.setattr(adapter, "attended", lambda pin, cid: False)
    elif case == "later":
        event["invocationNum"] = 1
    else:
        cid = SID[:8] if case == "short" else SID.upper()
        event.update(conversationId=cid, rootConversationId=cid,
                     artifactDirectoryPath=str(Path(event["artifactDirectoryPath"]).with_name(cid)))
    if case != "later":
        adapter.start(event)
    adapter.turn(event)
    assert db.execute("SELECT last_activity_at FROM cc_sessions").fetchall() == [("old",)]
