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
import stat
import subprocess
import sys
import types

import httpx
import pytest

_SCRIPT = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "alias_text_repair_dry_run.py"


def _load_script() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("alias_text_repair_dry_run", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_AFTER_FIX = "00000000-0000-4000-8000-000000000006"


# 4921058708: the planner's spellings come from a test alias file (the seed's two
# aliases), never the developer's; tests of the file itself set their own.
@pytest.fixture(autouse=True)
def _seed_aliases(tmp_path, monkeypatch):
    from genesis.memory import entity_resolution

    path = tmp_path / "entity_aliases.yaml"
    path.write_text('aliases:\n  "CC": "Claude Code"\n  "claude-code": "Claude Code"\n')
    monkeypatch.setattr(entity_resolution, "_ALIAS_PATH", path)


# The readiness check reads the migration's backups and the process table: a
# tmp backup directory and an empty fake /proc, never the developer's.
@pytest.fixture(autouse=True)
def _readiness_sandbox(tmp_path, monkeypatch):
    from genesis.db.data_migrations import d20261215064530_repair_alias_rewritten_text as mig

    (tmp_path / "proc").mkdir()
    monkeypatch.setattr(mig, "_backup_dir", lambda: tmp_path / "backups")
    monkeypatch.setattr(mig, "_PROC", tmp_path / "proc")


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
        dated = {**os.environ, "GIT_COMMITTER_DATE": "2027-11-07T00:57:04+00:00"}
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
        INSERT INTO data_migrations VALUES ('d20261209155417', '2027-11-07T23:28:55+00:00', 1);
    """)
    # delivered: the update brought the fix; otherwise the fix was already there (a manual pull)
    old = base if delivered else fix
    db.execute(
        "INSERT INTO update_history VALUES ('u1', '2027-11-08T00:48:48+02:00', ?, ?)", (old, fix)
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
        created = "2027-11-08T14:21:18+00:00" if mid == 6 else "2027-10-26T18:42:37+00:00"
        db.execute(
            "INSERT INTO memory_metadata VALUES (?, NULL, ?)",
            (f"00000000-0000-4000-8000-00000000000{mid}", created),
        )
    db.execute(
        "INSERT INTO knowledge_units VALUES ('k1', '00000000-0000-4000-8000-000000000002', 'Guide', "
        "'see anthropics/claude-code-guide docs', NULL, NULL, '2027-10-26T18:42:37+00:00')"
    )
    db.execute(
        "INSERT INTO pending_embeddings VALUES ('p1', 'm-p1', 'ran scripts/Claude Code-slot.sh', "
        "'pending', 'session_extraction', NULL, NULL, '2027-10-26T18:42:37+00:00')"
    )
    # Stored as written, never by the old rule: neither is a repair target, though
    # the reference set proves each token (.genesis/cc-tmp, scripts/cc-slot.sh).
    db.execute(
        "INSERT INTO observations VALUES "
        "('o1', 'ran ~/.genesis/Claude Code-tmp/obs', 'awareness', '2027-10-26T18:42:37+00:00')"
    )
    db.execute(
        "INSERT INTO knowledge_units VALUES ('k2', NULL, 'Slot', 'see scripts/Claude Code-slot.sh', "
        "NULL, NULL, '2027-10-26T18:42:37+00:00')"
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
    # .genesis/cc-tmp proves the late row's token: only the cutoff leaves it
    refs = [
        "src/genesis/cc/x.py",
        "scripts/cc-slot.sh",
        "anthropics/claude-code",
        ".genesis/cc-tmp",
    ]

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
    assert "scripts/cc-slot.sh" in out  # pending embeddings are planned too
    assert "pending_embeddings" in out
    # only MemoryStore.store ran the old rule: observations and knowledge units are not read
    assert "observations" not in out and "knowledge_units" not in out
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
    assert "~/.genesis/cc-tmp/obs" not in restored  # an observation: not a target
    garbled = {line.split("\t")[1] for line in rows[1:]}
    assert "~/.genesis/Claude Code-tmp/obs" not in garbled
    assert "fix cutoff: 2027-11-07T22:48:48+00:00" in out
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


def _setup(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    repo, base, fix = _fix_repo(tmp_path / "repo")
    db_path = tmp_path / "genesis.db"
    _make_db(db_path, base, fix)
    return repo, db_path


def _run(script, repo, db_path, *extra: str, references=("src/genesis/cc/x.py",)):
    return script.main(
        ["--db", str(db_path), *extra],
        http=_fake_qdrant([]),
        references=list(references),
        source=[],
        veto=[],
        repo=repo,
    )


def _sha(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# 4909971201 + 4910037864: --table-out never truncates a file, and never names
# the database or a sidecar of it by another spelling or link.
@pytest.mark.parametrize("how", ["exists", "symlink", "hardlink", "spelling", "wal", "journal"])
def test_table_out_never_replaces_a_file_or_the_database(tmp_path, capsys, how):
    repo, db_path = _setup(tmp_path)
    before = _sha(db_path)
    dest = tmp_path / "table.tsv"
    if how == "exists":
        dest.write_text("keep\n")
    elif how == "symlink":
        dest.symlink_to(db_path)
    elif how == "hardlink":
        os.link(db_path, dest)
    elif how == "spelling":
        dest = tmp_path / "repo" / ".." / "genesis.db"
    else:
        dest = tmp_path / f"genesis.db-{how}"
    rc = _run(_load_script(), repo, db_path, "--table-out", str(dest))
    captured = capsys.readouterr()
    assert rc != 0
    assert captured.out == ""  # refused before any scan output
    assert str(dest) in captured.err
    assert _sha(db_path) == before
    if how == "exists":
        assert dest.read_text() == "keep\n"
    if how in ("wal", "journal"):
        assert not dest.exists()


# 4910037858: the token table is private to its owner.
def test_table_out_is_created_owner_only(tmp_path, capsys):
    repo, db_path = _setup(tmp_path)
    dest = tmp_path / "out" / "table.tsv"
    assert _run(_load_script(), repo, db_path, "--table-out", str(dest)) == 0
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600
    assert dest.read_text().startswith("count\tgarbled_token\trestored")


# 4909971501: several knowledge units can link to one memory; all are proof.
def test_every_linked_knowledge_unit_is_read(tmp_path, capsys):
    repo, db_path = _setup(tmp_path)
    mid = "00000000-0000-4000-8000-000000000007"
    db = sqlite3.connect(db_path)
    db.execute(
        "INSERT INTO memory_fts VALUES (?, 'see tools/Claude Code-kit now', 'memory', '', "
        "'knowledge_base')",
        (mid,),
    )
    db.execute("INSERT INTO memory_metadata VALUES (?, NULL, '2027-10-26T18:42:37+00:00')", (mid,))
    for kid, body in (("k7", "use tools/cc-kit"), ("k8", "use tools/claude-code-kit")):
        db.execute(
            "INSERT INTO knowledge_units VALUES (?, ?, 'Kit', ?, NULL, NULL, "
            "'2027-10-26T18:42:37+00:00')",
            (kid, mid, body),
        )
    db.commit()
    db.close()
    table = tmp_path / "table.tsv"
    assert _run(_load_script(), repo, db_path, "--table-out", str(table)) == 0
    rows = [line.split("\t") for line in table.read_text().splitlines()[1:]]
    assert ["1", "tools/Claude Code-kit", "-", "ambiguous"] in rows


# 4910037842: the alias file is read, never created, and both sections count.
def test_aliases_are_read_without_the_writing_loader(tmp_path, monkeypatch):
    script = _load_script()
    entity_resolution = script.entity_resolution

    def _no_loader():
        raise AssertionError("load_aliases writes the seed file; the dry run must not call it")

    monkeypatch.setattr(entity_resolution, "load_aliases", _no_loader)
    missing = tmp_path / "config" / "entity_aliases.yaml"
    monkeypatch.setattr(entity_resolution, "_ALIAS_PATH", missing)
    assert script._aliases() == {"CC": "Claude Code", "claude-code": "Claude Code"}
    assert not missing.exists() and not missing.parent.exists()
    present = tmp_path / "aliases.yaml"
    present.write_text('aliases:\n  "CC": "Claude Code"\ndiscovered:\n  "k8s": "Kubernetes"\n')
    monkeypatch.setattr(entity_resolution, "_ALIAS_PATH", present)
    assert script._aliases() == {"CC": "Claude Code", "k8s": "Kubernetes"}


# 4910037849 + 4910061651: no alias that rewrites anything means nothing to read.
def test_no_rewriting_alias_reads_nothing(tmp_path, capsys, monkeypatch):
    repo, db_path = _setup(tmp_path)
    script = _load_script()
    db = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)
    try:
        assert script.read_rows(db, _fake_qdrant([]), []) == []
    finally:
        db.close()
    same = tmp_path / "aliases.yaml"
    same.write_text('aliases:\n  "Claude Code": "Claude Code"\n')
    monkeypatch.setattr(script.entity_resolution, "_ALIAS_PATH", same)
    assert _run(script, repo, db_path) == 0
    assert "Candidate tokens: 0;" in capsys.readouterr().out


# 4910037877: a negative example count is refused when the arguments are read.
def test_negative_examples_refused_before_any_output(tmp_path, capsys):
    repo, db_path = _setup(tmp_path)
    with pytest.raises(SystemExit) as exc:
        _run(_load_script(), repo, db_path, "--examples", "-1")
    assert exc.value.code != 0
    assert capsys.readouterr().out == ""
    assert _run(_load_script(), repo, db_path, "--examples", "0") == 0
    assert "## 0 random examples" in capsys.readouterr().out


# 4910037889: on a WAL database a read-only connection may create SQLite's own
# -wal and -shm files; nothing else appears, and the database is not written.
def test_wal_database_gains_only_sqlite_sidecars(tmp_path, capsys):
    repo, db_path = _setup(tmp_path)
    db = sqlite3.connect(db_path)
    assert db.execute("PRAGMA journal_mode=wal").fetchone()[0] == "wal"
    db.close()  # a clean close checkpoints and removes the sidecars
    listing = {p.name for p in tmp_path.iterdir()}
    before = _sha(db_path)
    assert _run(_load_script(), repo, db_path) == 0
    assert _sha(db_path) == before
    assert {p.name for p in tmp_path.iterdir()} - listing <= {"genesis.db-wal", "genesis.db-shm"}
    wal = tmp_path / "genesis.db-wal"
    assert not wal.exists() or wal.stat().st_size == 0


# Admission fence: a fenced database is neither opened nor read.
def test_fenced_database_is_not_opened(tmp_path, capsys, monkeypatch):
    repo, db_path = _setup(tmp_path)
    script = _load_script()
    fence = types.ModuleType("db_admission_check")
    fence.database_is_fenced = lambda path: True
    monkeypatch.setitem(sys.modules, "db_admission_check", fence)

    def _no_connect(*_a, **_k):
        raise AssertionError("a fenced database must not be opened")

    monkeypatch.setattr(script.sqlite3, "connect", _no_connect)
    assert _run(script, repo, db_path) != 0
    captured = capsys.readouterr()
    assert "fenced" in captured.err and "Candidate tokens" not in captured.out
    # 4921058638: the fence checks quarantine and readable admission state, not restores
    assert "restoring" not in captured.err


# 4920994312: a memory's not-yet-embedded pending copy is planned from the same
# proof as its memory_fts copy (the linked knowledge unit outranks the reference).
_KIT = "00000000-0000-4000-8000-000000000008"


def _two_copies(db_path: pathlib.Path, mid: str, *, metadata: bool = True) -> None:
    db = sqlite3.connect(db_path)
    db.execute(
        "INSERT INTO memory_fts VALUES (?, 'run bin/Claude Code-kit now', 'memory', '', "
        "'knowledge_base')",
        (mid,),
    )
    if metadata:
        db.execute(
            "INSERT INTO memory_metadata VALUES (?, NULL, '2027-10-26T18:42:37+00:00')", (mid,)
        )
    db.execute(
        "INSERT INTO pending_embeddings VALUES ('p8', ?, 'run bin/Claude Code-kit now', "
        "'pending', 'knowledge_ingest', NULL, NULL, '2027-10-26T18:42:37+00:00')",
        (mid,),
    )
    db.execute(
        "INSERT INTO knowledge_units VALUES ('k9', ?, 'Kit', 'run bin/claude-code-kit', NULL, "
        "NULL, '2027-10-26T18:42:37+00:00')",
        (mid,),
    )
    db.commit()
    db.close()


def test_every_copy_of_a_memory_is_planned_from_one_proof(tmp_path, capsys):
    repo, db_path = _setup(tmp_path)
    _two_copies(db_path, _KIT)
    table = tmp_path / "table.tsv"
    refs = ("src/genesis/cc/x.py", "bin/cc-kit")
    assert _run(_load_script(), repo, db_path, "--table-out", str(table), references=refs) == 0
    rows = [line.split("\t") for line in table.read_text().splitlines()[1:]]
    kit = [r for r in rows if r[1] == "bin/Claude Code-kit"]
    assert kit == [["2", "bin/Claude Code-kit", "bin/claude-code-kit", "knowledge_unit"]]
    out = capsys.readouterr().out
    assert "Memories whose copies of one text plan differently: 0" in out
    assert "2 copies" in out


def test_copies_of_a_memory_without_metadata_share_candidacy(tmp_path):
    repo, db_path = _setup(tmp_path)
    _two_copies(db_path, _KIT, metadata=False)
    script = _load_script()
    db = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)
    try:
        rows = script.read_rows(db, _fake_qdrant([]), ["Claude Code"])
    finally:
        db.close()
    kit = [r for r in rows if "kit" in r.content]
    assert sorted(r.store for r in kit) == ["knowledge_base", "pending_embeddings"]
    assert {(r.memory_id, r.created_at, r.knowledge_text) for r in kit} == {
        (_KIT, "2027-10-26T18:42:37+00:00", "Kit\nrun bin/claude-code-kit")
    }


# 4921058654: the requested report path is only ever created by a link that
# cannot replace a file, and a failed run removes only its own staging file.
def _interfere(script, monkeypatch, dest: pathlib.Path, *, fail: bool):
    real = script._plan_and_report

    def run(*args, **kwargs):
        real(*args, **kwargs)
        if dest.exists():
            dest.rename(dest.with_name("moved-away"))  # the claimed file, if any, goes away
        dest.write_text("another file\n")
        if fail:
            raise RuntimeError("the scan failed")

    monkeypatch.setattr(script, "_plan_and_report", run)


@pytest.mark.parametrize("fail", [True, False])
def test_a_file_placed_at_the_report_path_is_never_touched(tmp_path, capsys, monkeypatch, fail):
    repo, db_path = _setup(tmp_path)
    out_dir = tmp_path / "out"
    dest = out_dir / "table.tsv"
    script = _load_script()
    _interfere(script, monkeypatch, dest, fail=fail)
    if fail:
        with pytest.raises(RuntimeError):
            _run(script, repo, db_path, "--table-out", str(dest))
    else:
        assert _run(script, repo, db_path, "--table-out", str(dest)) != 0
        assert str(dest) in capsys.readouterr().err
    assert dest.read_text() == "another file\n"
    assert sorted(p.name for p in out_dir.iterdir()) in (["table.tsv"], ["moved-away", "table.tsv"])


def test_a_failed_run_leaves_no_report_and_no_staging_file(tmp_path, monkeypatch):
    repo, db_path = _setup(tmp_path)
    out_dir = tmp_path / "out"
    script = _load_script()

    def boom(*_a, **_k):
        raise RuntimeError("the scan failed")

    monkeypatch.setattr(script, "_plan_and_report", boom)
    with pytest.raises(RuntimeError):
        _run(script, repo, db_path, "--table-out", str(out_dir / "table.tsv"))
    assert list(out_dir.iterdir()) == []


# b2 re-review R-3: a cutoff that cannot be read now is printed as UNKNOWN, with
# the reason, and nothing is planned.
def test_an_unreadable_cutoff_is_reported_and_plans_nothing(tmp_path, capsys, monkeypatch):
    from genesis.db.data_migrations import d20261215064530_repair_alias_rewritten_text as mig
    from genesis.memory.alias_repair import CutoffUnreadable

    repo, db_path = _setup(tmp_path)
    script = _load_script()

    def unreadable(db, repo_):
        raise CutoffUnreadable("cannot read the fix's history: git exited 128")

    monkeypatch.setattr(mig, "fix_dates", unreadable)
    calls: list = []
    rc = script.main(
        ["--db", str(db_path)],
        http=_fake_qdrant(calls),
        references=["src/genesis/cc/x.py"],
        source=[],
        veto=[],
        repo=repo,
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "fix cutoff: UNKNOWN (unreadable now, try again:" in out
    assert "git exited 128" in out
    assert "Candidate tokens: 0;" in out
    # 4940620116: nothing can be planned, so Qdrant (perhaps down too) is not read
    assert calls == []


# PC-13 (a): a pending embedding not yet embedded is planned but never rewritten;
# the report counts the memories the repair waits on instead.
def test_pending_embeddings_are_reported_as_waiting_not_as_changes(tmp_path, capsys):
    repo, db_path = _setup(tmp_path)
    refs = ("src/genesis/cc/x.py", "scripts/cc-slot.sh")
    assert _run(_load_script(), repo, db_path, references=refs) == 0
    out = capsys.readouterr().out
    assert "Memories the repair waits on (" in out
    assert re.search(r"Memories the repair waits on \(.*\): 1\n", out)
    changes = out.split("## Rows the repair would change, per store and source", 1)[1]
    changes = changes.split("\n\n", 1)[0]
    assert "pending_embeddings" not in changes and "episodic_memory" in changes


# 4947538985: the dry run and the boot share one readiness check, so a planned
# memory whose queue row holds no canonical form is a wait in both.
def test_the_dry_run_counts_the_waits_the_boot_defers_on(tmp_path, capsys, monkeypatch):
    from genesis.db.data_migrations import d20261215064530_repair_alias_rewritten_text as mig
    from genesis.db.data_migrations._util import MigrationDependencyUnavailable

    repo, db_path = _setup(tmp_path)
    db = sqlite3.connect(db_path)
    db.execute(
        "INSERT INTO pending_embeddings VALUES ('p2', '00000000-0000-4000-8000-000000000001', "
        "'a queued text with nothing to repair', 'pending', 'session_extraction', NULL, NULL, "
        "'2027-10-26T18:42:37+00:00')"
    )
    db.commit()
    db.close()
    refs = ("src/genesis/cc/x.py", "scripts/cc-slot.sh")
    assert _run(_load_script(), repo, db_path, references=refs) == 0
    out = capsys.readouterr().out
    assert re.search(r"Memories the repair waits on \(.*\): 2\n", out)
    assert "boot would: defer (memories with a pending embedding not yet embedded: 2)" in out
    assert "fix arrival: " in out and "computed now, not saved" in out
    assert not (tmp_path / "backups").exists()  # the dry run saved no state

    class _Client:
        def retrieve(self, *, collection_name, ids, **_):
            return [types.SimpleNamespace(id=i, payload={"source": "session"}) for i in ids]

    monkeypatch.setattr(mig, "genesis_db_path", lambda: db_path)
    monkeypatch.setattr(mig, "get_client", lambda **_: _Client())
    monkeypatch.setattr(mig, "_repo", lambda: repo)
    monkeypatch.setattr(mig, "_planning_inputs", lambda repo_, aliases: (list(refs), [], []))
    with pytest.raises(MigrationDependencyUnavailable, match="not yet embedded: 2"):
        mig.migrate()
