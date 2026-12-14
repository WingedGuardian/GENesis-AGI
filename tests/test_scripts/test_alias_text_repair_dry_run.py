"""Tests for scripts/alias_text_repair_dry_run.py.

Loads the script via importlib and runs it against a tmp SQLite file and a
recording fake Qdrant (an httpx MockTransport). The dry run must plan and
report the rows, and must write nothing: the database bytes are unchanged, no
journal appears beside it, and every Qdrant call is a by-id point read.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import pathlib
import re
import sqlite3
import subprocess
import types

import httpx

_SCRIPT = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "alias_text_repair_dry_run.py"


def _load_script() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("alias_text_repair_dry_run", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_AFTER_FIX = "00000000-0000-4000-8000-000000000006"


_FIX_FILE = "src/genesis/db/data_migrations/d20261209155417_rekey_alias_entities.py"


def _fix_repo(root: pathlib.Path) -> tuple[pathlib.Path, str, str]:
    """A repo with a base commit and a "fix" commit that adds the fix's migration."""
    git = ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    shas = []
    for path in ("README", _FIX_FILE):
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text("x\n")
        if not shas:
            subprocess.run([*git, "init", "-q", "-b", "main"], check=True)
            # fixed dates must not age out against the real clock
            subprocess.run([*git, "config", "gc.reflogExpireUnreachable", "never"], check=True)
        subprocess.run([*git, "add", "."], check=True)
        dated = {**os.environ, "GIT_COMMITTER_DATE": "2025-11-07T00:57:04+00:00"}
        subprocess.run([*git, "commit", "-qm", path], check=True, env=dated)
        head = subprocess.run(
            [*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True
        )
        shas.append(head.stdout.strip()[:9])
    return root, shas[0], shas[1]


def _make_db(path: pathlib.Path, base: str, fix: str, *, delivered: bool = True) -> None:
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE VIRTUAL TABLE memory_fts USING fts5(
            memory_id UNINDEXED, content, source_type, tags, collection UNINDEXED);
        CREATE TABLE memory_metadata (memory_id TEXT PRIMARY KEY, source_subsystem TEXT,
            created_at TEXT);
        CREATE TABLE pending_embeddings (id TEXT, memory_id TEXT, content TEXT, status TEXT,
            source TEXT, transcript_path TEXT, source_line_range TEXT, created_at TEXT);
        CREATE TABLE observations (id TEXT, content TEXT, source TEXT, created_at TEXT);
        CREATE TABLE knowledge_units (id TEXT, qdrant_id TEXT, concept TEXT, body TEXT,
            relationships TEXT, caveats TEXT, ingested_at TEXT);
        CREATE TABLE update_history (id TEXT, started_at TEXT, old_commit TEXT, new_commit TEXT);
        CREATE TABLE data_migrations (id TEXT, started_at TEXT, attempts INTEGER);
        INSERT INTO data_migrations VALUES ('d20261209155417', '2025-11-07T23:28:55+00:00', 1);
    """)
    # delivered: the update brought the fix; otherwise the fix was already there (a manual pull)
    old = base if delivered else fix
    db.execute(
        "INSERT INTO update_history VALUES ('u1', '2025-11-08T00:48:48+02:00', ?, ?)", (old, fix)
    )
    db.executemany(
        "INSERT INTO memory_fts VALUES (?, ?, 'memory', '', ?)",
        [
            (
                "00000000-0000-4000-8000-000000000001",
                "edit src/genesis/Claude Code/x.py today",
                "episodic_memory",
            ),
            (
                "00000000-0000-4000-8000-000000000002",
                "see anthropics/Claude Code-guide docs",
                "knowledge_base",
            ),
            (
                "00000000-0000-4000-8000-000000000003",
                "src/genesis/Claude Code/x.py came from src/genesis/cc/x.py",
                "episodic_memory",
            ),
            ("00000000-0000-4000-8000-000000000004", "Claude Code is the CLI", "episodic_memory"),
            (
                "00000000-0000-4000-8000-000000000005",
                "emitted Claude Code.invocation_failed twice",
                "episodic_memory",
            ),
            (_AFTER_FIX, "notes quote ~/.genesis/Claude Code-tmp on purpose", "episodic_memory"),
        ],
    )
    for mid in range(1, 7):
        created = "2025-11-08T14:21:18+00:00" if mid == 6 else "2025-10-26T18:42:37+00:00"
        db.execute(
            "INSERT INTO memory_metadata VALUES (?, NULL, ?)",
            (f"00000000-0000-4000-8000-00000000000{mid}", created),
        )
    db.execute(
        "INSERT INTO knowledge_units VALUES ('k1', '00000000-0000-4000-8000-000000000002', 'Guide', "
        "'see anthropics/claude-code-guide docs', NULL, NULL, '2025-10-26T18:42:37+00:00')"
    )
    db.execute(
        "INSERT INTO observations VALUES "
        "('o1', 'ran scripts/Claude Code-slot.sh', 'awareness', '2025-10-26T18:42:37+00:00')"
    )
    db.commit()
    db.close()


def _fake_qdrant(calls: list[tuple[str, str, dict]]) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        calls.append((request.method, request.url.path, body))
        points = [
            {"id": i, "payload": {"source": "session_extraction"}} for i in body.get("ids", [])
        ]
        return httpx.Response(200, json={"result": points})

    return httpx.Client(base_url="http://qdrant.test", transport=httpx.MockTransport(handler))


def test_dry_run_plans_reports_and_writes_nothing(tmp_path, capsys):
    repo, base, fix = _fix_repo(tmp_path / "repo")
    db_path = tmp_path / "genesis.db"
    _make_db(db_path, base, fix)
    before = hashlib.sha256(db_path.read_bytes()).hexdigest()
    listing = sorted(p.name for p in tmp_path.iterdir())
    calls: list[tuple[str, str, dict]] = []
    table = tmp_path / "out" / "table.tsv"
    refs = ["src/genesis/cc/x.py", "scripts/cc-slot.sh", "anthropics/claude-code"]

    script = _load_script()
    rc = script.main(
        ["--db", str(db_path), "--table-out", str(table)],
        http=_fake_qdrant(calls),
        references=refs,
        source=["cc.invocation_failed"],
        veto=[],
        repo=repo,
    )

    assert rc == 0
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([*listing, "out"])
    assert calls, "the payload read must go to Qdrant"
    for method, path, body in calls:
        assert method == "POST" and re.fullmatch(r"/collections/[^/]+/points", path)
        assert body["with_vector"] is False and body["ids"]

    out = capsys.readouterr().out
    assert "src/genesis/cc/x.py" in out
    assert "anthropics/claude-code-guide" in out  # proven by the knowledge unit
    assert "scripts/cc-slot.sh" in out  # the observations store is planned too
    rows = table.read_text().splitlines()
    assert rows[0].split("\t")[:3] == ["count", "garbled_token", "restored"]
    restored = {line.split("\t")[2] for line in rows[1:]}
    assert {
        "src/genesis/cc/x.py",
        "anthropics/claude-code-guide",
        "scripts/cc-slot.sh",
        "cc.invocation_failed",
    } <= restored
    assert "~/.genesis/cc-tmp" not in restored  # written after the fix: left
    assert "fix cutoff: 2025-11-07T22:48:48+00:00" in out
    assert "after the fix" in out


def test_dry_run_plans_nothing_without_a_cutoff(tmp_path, capsys):
    repo, base, fix = _fix_repo(tmp_path / "repo")
    db_path = tmp_path / "genesis.db"
    _make_db(db_path, base, fix, delivered=False)
    script = _load_script()
    rc = script.main(
        ["--db", str(db_path)],
        http=_fake_qdrant([]),
        references=["src/genesis/cc/x.py"],
        source=[],
        veto=[],
        repo=repo,
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "fix cutoff: UNKNOWN" in out
    assert "Candidate tokens: 0;" in out
