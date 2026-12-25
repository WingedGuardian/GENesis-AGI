"""d20261215064530: apply the alias-text repair the planner proves.

Every store is patched on the migration module (the d0008 pattern): the
database path, the Qdrant client, the embedder, the backup directory, the
process table and the planner's inputs. A shared ``log`` records, in order, the
backup fsyncs, the Qdrant calls and the SQLite writes, so the tests can say what
happened before what.
"""

from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

import genesis.db.data_migrations.d20261215064530_repair_alias_rewritten_text as mig
from genesis.db.data_migrations._util import MigrationDependencyUnavailable

CUTOFF = datetime(2027, 11, 7, 22, 48, 48, tzinfo=UTC)
BEFORE = "2027-10-26T18:42:37+00:00"
AFTER = "2027-11-08T14:21:18+00:00"


def _id(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


M1, M2, M3, M4, M5, M6, M7, M8 = (_id(n) for n in range(1, 9))
REFS = ["src/genesis/cc/x.py", ".genesis/cc-tmp", "scripts/cc-slot.sh"]

# memory -> (text, created_at, point payload content or None for no point)
_MEMORIES = {
    M1: ("edit src/genesis/Claude Code/x.py today", BEFORE, "same"),
    M2: ("cleared ~/.genesis/Claude Code-tmp/old files", BEFORE, None),  # text-index-only
    M3: ("edit src/genesis/Claude Code/x.py again", BEFORE, "a different text"),
    M4: ("edit src/genesis/Claude Code/x.py later", BEFORE, "same"),  # tombstoned
    M5: ("ran scripts/Claude Code-slot.sh", BEFORE, None),  # its pending row embedded
    M6: ("Claude Code is the CLI", BEFORE, "same"),  # prose
    M7: ("edit src/genesis/Claude Code/x.py after", AFTER, "same"),  # after the fix
    M8: ("see src/genesis/Claude Code/x.py here", BEFORE, "same"),
}
FIXED = {
    M1: "edit src/genesis/cc/x.py today",
    M2: "cleared ~/.genesis/cc-tmp/old files",
    M5: "ran scripts/cc-slot.sh",
    M8: "see src/genesis/cc/x.py here",
}


class _Point:
    def __init__(self, pid, payload, vector):
        self.id, self.payload, self.vector = pid, payload, vector


class _Qdrant:
    """Points by collection; update-only calls touch existing points, upsert makes one."""

    def __init__(self, points, log, *, fail_set_payload_after=None, on_set_payload=None):
        self.points = points
        self.log = log
        self.fail_after = fail_set_payload_after
        self.on_set_payload = on_set_payload
        self.set_payloads = 0
        self.time_outs = 0  # the next N set_payload calls time out
        self.probe_time_outs = 0  # time out the probe after the next N timed-out writes
        self.probe_armed = False
        self.backed_up = lambda: frozenset()

    def retrieve(self, *, collection_name, ids, with_payload=True, with_vectors=False, **_):
        if self.probe_armed:  # the read right after a timed-out write: the probe
            self.probe_armed = False
            raise TimeoutError("timed out")
        out = []
        for pid in ids:
            p = self.points.get(collection_name, {}).get(pid)
            if p is None:
                continue
            payload = dict(p["payload"])
            if with_payload is not True:
                payload = {k: v for k, v in payload.items() if k in with_payload}
            out.append(_Point(pid, payload, list(p["vector"]) if with_vectors else None))
        return out

    def update_vectors(self, *, collection_name, points, **_):
        for pv in points:
            self.log.append(("qdrant.update_vectors", str(pv.id), self.backed_up()))
            self.points[collection_name][str(pv.id)]["vector"] = list(pv.vector)

    def set_payload(self, *, collection_name, payload, points, **_):
        if self.fail_after is not None and self.set_payloads >= self.fail_after:
            raise ConnectionError("qdrant went away")
        if self.time_outs:
            self.time_outs -= 1
            if self.probe_time_outs:
                self.probe_time_outs -= 1
                self.probe_armed = True
            raise TimeoutError("timed out")
        self.set_payloads += 1
        for pid in points:
            self.log.append(("qdrant.set_payload", str(pid)))
            self.points[collection_name][str(pid)]["payload"].update(payload)
        if self.on_set_payload:
            self.on_set_payload()

    def upsert(self, *, collection_name, points, **_):
        for p in points:
            self.log.append(("qdrant.upsert", str(p.id)))
            self.points.setdefault(collection_name, {})[str(p.id)] = {
                "payload": dict(p.payload or {}),
                "vector": list(p.vector),
            }


class _Provider:
    def __init__(self, fail=False):
        self.texts: list[str] = []
        self.fail = fail

    async def embed(self, text):
        if self.fail:
            from genesis.memory.embeddings import EmbeddingUnavailableError

            raise EmbeddingUnavailableError("embedder cold")
        self.texts.append(text)
        return [float(len(text)), 0.25, -1.5]


def _seed(path: pathlib.Path) -> dict:
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE VIRTUAL TABLE memory_fts USING fts5(
            memory_id UNINDEXED, content, source_type, tags, collection UNINDEXED);
        CREATE TABLE memory_metadata (memory_id TEXT PRIMARY KEY, source_subsystem TEXT,
            created_at TEXT);
        CREATE TABLE pending_embeddings (id TEXT, memory_id TEXT, content TEXT, status TEXT,
            source TEXT, transcript_path TEXT, source_line_range TEXT, created_at TEXT);
        CREATE TABLE knowledge_units (id TEXT, qdrant_id TEXT, concept TEXT, body TEXT,
            relationships TEXT, caveats TEXT);
        CREATE TABLE update_history (id TEXT, started_at TEXT, old_commit TEXT, new_commit TEXT);
        CREATE TABLE data_migrations (id TEXT, started_at TEXT, attempts INTEGER,
            status TEXT);
        CREATE TABLE deferred_work_queue (id TEXT, work_type TEXT, status TEXT, payload_json TEXT);
        CREATE TABLE observations (id TEXT, person_id TEXT, source TEXT, type TEXT,
            category TEXT, content TEXT, priority TEXT, speculative INTEGER, created_at TEXT,
            expires_at TEXT, content_hash TEXT, origin_class TEXT, resolved INTEGER DEFAULT 0,
            resolved_at TEXT, resolution_notes TEXT);
    """)
    points: dict = {"episodic_memory": {}}
    for n, (mid, (text, created, payload)) in enumerate(_MEMORIES.items(), 1):
        db.execute(
            "INSERT INTO memory_fts VALUES (?, ?, 'memory', 'wing:infrastructure', "
            "'episodic_memory')",
            (mid, text),
        )
        db.execute("INSERT INTO memory_metadata VALUES (?, NULL, ?)", (mid, created))
        if payload is not None:
            points["episodic_memory"][mid] = {
                "payload": {
                    "content": text if payload == "same" else payload,
                    "memory_type": "episodic",
                    "tags": ["wing:infrastructure"],
                    "deprecated": False,
                    "source": "session_extraction",
                },
                "vector": [0.1 * n, 0.2, 0.3],
            }
    db.execute(
        "INSERT INTO pending_embeddings VALUES ('p5', ?, ?, 'embedded', 'conversation', NULL, "
        "NULL, ?)",
        (M5, _MEMORIES[M5][0], BEFORE),
    )
    db.execute(
        "INSERT INTO deferred_work_queue VALUES ('t4', 'memory_deferred_delete', 'pending', ?)",
        (json.dumps({"topic": M4, "category": "memory_delete", "signal_type": None}),),
    )
    db.commit()
    db.close()
    return points


def _texts(path: pathlib.Path) -> dict[str, str]:
    db = sqlite3.connect(path)
    try:
        out = dict(db.execute("SELECT memory_id, content FROM memory_fts"))
        out["p5"] = db.execute("SELECT content FROM pending_embeddings WHERE id='p5'").fetchone()[0]
        return out
    finally:
        db.close()


@pytest.fixture
def env(tmp_path, monkeypatch):
    """The migration wired to a tmp database, a fake Qdrant and a fake embedder."""
    from genesis.memory import entity_resolution

    aliases = tmp_path / "entity_aliases.yaml"
    aliases.write_text('aliases:\n  "CC": "Claude Code"\n  "claude-code": "Claude Code"\n')
    monkeypatch.setattr(entity_resolution, "_ALIAS_PATH", aliases)
    db_path = tmp_path / "genesis.db"
    log: list = []
    points = _seed(db_path)
    box = {
        "db": db_path,
        "log": log,
        "client": _Qdrant(points, log),
        "provider": _Provider(),
        "backups": tmp_path / "backups",
        "anchors": [],
        "cutoff": [(CUTOFF, "the start of the update that brought it")],
        "proc": tmp_path / "proc",
    }
    box["proc"].mkdir()
    box["client"].backed_up = lambda: _backed_up(box)
    monkeypatch.setattr(mig, "genesis_db_path", lambda: db_path)
    monkeypatch.setattr(mig, "get_client", lambda **_: box["client"])
    monkeypatch.setattr(mig, "_QDRANT_RETRY_DELAY_S", 0.0)
    monkeypatch.setattr(mig, "_backup_dir", lambda: box["backups"])
    monkeypatch.setattr(mig, "_repo", lambda: tmp_path)
    monkeypatch.setattr(mig, "_planning_inputs", lambda repo, aliases: (REFS, [], []))
    monkeypatch.setattr(mig, "fix_dates", lambda db, repo: _dated(box["cutoff"].pop(0)))
    monkeypatch.setattr(mig, "_PROC", box["proc"])
    monkeypatch.setattr(mig, "_PROVIDER", box["provider"])
    monkeypatch.setattr(mig, "_PAUSE_S", 0.0)
    monkeypatch.setattr(mig, "_record_anchors", lambda items, path: box["anchors"].extend(items))
    (box["proc"] / "stat").write_text(f"cpu 1 2 3\nbtime {int(BOOT)}\n")
    _proc(box["proc"], 500, ["python", "-m", "genesis", "serve"], ticks=_at(+200))

    real_fsync = os.fsync

    def fsync(fd):
        log.append(("fsync", os.path.basename(os.readlink(f"/proc/self/fd/{fd}"))))
        return real_fsync(fd)

    monkeypatch.setattr(mig.os, "fsync", fsync)
    real_connect = mig.connect_sqlite_rw

    def connect(path, *a, **k):
        conn = real_connect(path, *a, **k)
        conn.set_trace_callback(
            lambda sql: (
                log.append(("sqlite", sql, _backed_up(box)))
                if sql.startswith(("UPDATE", "DELETE"))
                else None
            )
        )
        return conn

    monkeypatch.setattr(mig, "connect_sqlite_rw", connect)
    return box


def _dated(answer: tuple) -> tuple:
    """A (cutoff, why) answer gains the arrival, by default the cutoff itself."""
    return answer if len(answer) == 3 else (*answer, answer[0])


#: Boot 1,000 s before the cutoff, so a start in ticks maps onto either side of it.
BOOT = CUTOFF.timestamp() - 1000


def _at(seconds_from_cutoff: int) -> int:
    """Clock ticks since boot for a process started this long after the cutoff."""
    return (1000 + seconds_from_cutoff) * os.sysconf("SC_CLK_TCK")


def _proc(root: pathlib.Path, pid: int, argv: list[str], *, ticks: int) -> None:
    d = root / str(pid)
    d.mkdir()
    (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
    (d / "stat").write_text(f"{pid} (python) S " + " ".join(["0"] * 18) + f" {ticks} 0 0\n")


def _backed_up(box) -> frozenset[str]:
    """Memory ids the backup files hold right now."""
    return frozenset(row["memory_id"] for row in _backup_rows(box))


def _backup_rows(box) -> list[dict]:
    """Every copy row in the backup files (applied markers left out)."""
    return [row for path in _backups(box) for row in mig.iter_backup(path) if "applied" not in row]


def _backups(box) -> list[pathlib.Path]:
    return sorted(box["backups"].glob("alias-text-repair-*.jsonl"))


def _points(box) -> dict:
    return box["client"].points["episodic_memory"]


def test_repairs_proven_tokens_in_both_stores_and_verifies(env):
    before = _texts(env["db"])
    summary = mig.migrate()
    texts = _texts(env["db"])
    for mid, fixed in FIXED.items():
        assert texts[mid] == fixed
    assert texts["p5"] == _MEMORIES[M5][0]  # a pending copy is never rewritten (PC-13)
    # left: the payload disagreed, a delete is pending, prose, written after the fix
    for mid in (M3, M4, M6, M7):
        assert texts[mid] == before[mid]
    for mid in (M1, M8):
        assert _points(env)[mid]["payload"]["content"] == FIXED[mid]
        assert _points(env)[mid]["vector"] == [
            float(len(f"episodic: wing:infrastructure: {FIXED[mid]}")),
            0.25,
            -1.5,
        ]
        assert _points(env)[mid]["payload"]["deprecated"] is False  # the point is not rebuilt
    # the re-embed is the store's: enriched with the point's type and tags, of the new text
    assert sorted(env["provider"].texts) == sorted(
        f"episodic: wing:infrastructure: {FIXED[m]}" for m in (M1, M8)
    )
    assert summary["skipped"] == {"payload_differs": 1, "tombstoned": 1}
    assert {mid for mid, _ in env["anchors"]} == {M1, M2, M5, M8}
    assert mig.verify() is True


def test_backup_is_written_and_fsynced_before_the_first_change(env):
    mig.migrate()
    log = env["log"]
    first_write = next(
        i for i, e in enumerate(log) if e[0].startswith("qdrant") or e[0] == "sqlite"
    )
    assert any(e[0] == "fsync" and e[1].endswith(".jsonl") for e in log[:first_write])
    assert log[first_write][0] == "qdrant.update_vectors"
    # every write finds its memory (every SQLite write, the whole chunk) already backed up
    for event in log:
        if event[0] == "qdrant.update_vectors":
            assert event[1] in event[2]
        elif event[0] == "sqlite":
            assert {M1, M2, M5, M8} <= event[2]
    [backup] = _backups(env)
    assert oct(backup.stat().st_mode & 0o777) == "0o600"
    rows = _backup_rows(env)
    by_id = {(r["store"], r["memory_id"]): r for r in rows}
    m1 = by_id[("memory_fts", M1)]
    assert (m1["old_text"], m1["payload_content"], m1["vector"]) == (
        _MEMORIES[M1][0],
        _MEMORIES[M1][0],
        [0.1, 0.2, 0.3],
    )
    assert by_id[("memory_fts", M2)]["vector"] is None  # no point to back up
    assert {r["store"] for r in rows} == {"memory_fts"}  # no pending copy is backed up


def test_qdrant_is_written_before_sqlite_and_never_by_upsert(env):
    mig.migrate()
    kinds = [e[0] for e in env["log"] if e[0] != "fsync"]
    assert "qdrant.upsert" not in kinds
    last_qdrant = max(i for i, k in enumerate(kinds) if k.startswith("qdrant"))
    first_sqlite = min(i for i, k in enumerate(kinds) if k == "sqlite")
    assert last_qdrant < first_sqlite
    assert M2 not in _points(env)  # a text-index-only memory gains no point
    assert M5 not in _points(env)


def test_a_dependency_failure_writes_nothing(env, monkeypatch):
    before = _texts(env["db"])
    snapshot = json.dumps(env["client"].points, sort_keys=True)
    monkeypatch.setattr(mig, "_PROVIDER", _Provider(fail=True))
    monkeypatch.setattr(mig, "_EMBED_RETRY_DELAY_S", 0.0)
    with pytest.raises(MigrationDependencyUnavailable):
        mig.migrate()
    assert _texts(env["db"]) == before
    assert json.dumps(env["client"].points, sort_keys=True) == snapshot

    def down(**_):
        raise ConnectionError("refused")

    monkeypatch.setattr(mig, "get_client", down)
    with pytest.raises(MigrationDependencyUnavailable):
        mig.migrate()
    with pytest.raises(MigrationDependencyUnavailable):
        mig.verify()
    assert _texts(env["db"]) == before


def test_a_memory_server_older_than_the_fix_defers_and_is_reported_after_a_week(env, monkeypatch):
    before = _texts(env["db"])
    _proc(
        env["proc"],
        42,
        ["/v/bin/python", "/r/scripts/genesis_mcp_server.py", "--server", "memory"],
        ticks=_at(-500),
    )
    _proc(
        env["proc"],
        43,
        ["/v/bin/python", "/r/scripts/genesis_mcp_server.py", "--server", "memory"],
        ticks=_at(+100),
    )
    _proc(
        env["proc"],
        44,
        ["/v/bin/python", "/r/scripts/genesis_mcp_server.py", "--server", "health"],
        ticks=_at(-500),
    )
    env["cutoff"].append((CUTOFF, "again"))
    with pytest.raises(MigrationDependencyUnavailable, match="pre-fix memory servers alive: 1"):
        mig.migrate()
    assert _texts(env["db"]) == before and not _backups(env)

    def rows():
        db = sqlite3.connect(env["db"])
        try:
            return db.execute("SELECT type, content FROM observations").fetchall()
        finally:
            db.close()

    assert rows() == []
    later = datetime.now(UTC) + timedelta(days=8)
    monkeypatch.setattr(mig, "_now", lambda: later)
    with pytest.raises(MigrationDependencyUnavailable):
        mig.migrate()
    [(kind, content)] = rows()
    assert kind == "init_degradation" and "pre-fix memory servers" in content
    # the server exits: the next attempt repairs
    for name in ("cmdline", "stat"):
        (env["proc"] / "42" / name).unlink()
    (env["proc"] / "42").rmdir()
    mig.migrate()
    assert _texts(env["db"])[M1] == FIXED[M1]


def test_a_server_older_than_this_process_but_newer_than_the_fix_does_not_block(env):
    # started after the fix reached disk, before genesis-server (pid 500, at +200 s)
    _proc(
        env["proc"],
        43,
        ["/v/bin/python", "/r/scripts/genesis_mcp_server.py", "--server", "memory"],
        ticks=_at(+100),
    )
    mig.migrate()
    assert _texts(env["db"])[M1] == FIXED[M1]


def test_a_server_whose_start_cannot_be_read_counts_as_pre_fix(env):
    _proc(
        env["proc"],
        45,
        ["/v/bin/python", "/r/scripts/genesis_mcp_server.py", "--server", "memory"],
        ticks=_at(+100),
    )
    (env["proc"] / "stat").write_text("cpu 1 2 3\n")  # no btime: no start can be placed
    with pytest.raises(MigrationDependencyUnavailable, match="alive: 1"):
        mig.migrate()


def test_no_cutoff_plans_nothing_and_says_why(env):
    before = _texts(env["db"])
    env["cutoff"][:] = [(None, "no recorded update brought the fix")]
    summary = mig.migrate()
    assert summary["cutoff"] is None and "no recorded update" in summary["reason"]
    assert _texts(env["db"]) == before and not _backups(env)
    assert mig.verify() is True


def test_the_cutoff_is_persisted_and_reused_on_a_retry(env):
    _proc(
        env["proc"],
        42,
        ["python", "scripts/genesis_mcp_server.py", "--server=memory"],
        ticks=_at(-500),
    )
    with pytest.raises(MigrationDependencyUnavailable):
        mig.migrate()
    state = env["backups"] / "alias-text-repair-state.json"
    assert oct(state.stat().st_mode & 0o777) == "0o600"
    assert json.loads(state.read_text())["cutoff"] == CUTOFF.isoformat()
    for name in ("cmdline", "stat"):
        (env["proc"] / "42" / name).unlink()
    # the reflog has aged out: computed again, the cutoff would now be unknown
    env["cutoff"].append((None, "the HEAD reflog cannot date the fix"))
    summary = mig.migrate()
    assert summary["cutoff"] == CUTOFF.isoformat()
    assert _texts(env["db"])[M1] == FIXED[M1]


def test_a_text_changed_after_planning_is_skipped_and_counted(env):
    def edit():
        db = sqlite3.connect(env["db"])
        db.execute(
            "UPDATE memory_fts SET content = 'rewritten by a live writer' WHERE memory_id = ?",
            (M8,),
        )
        db.commit()
        db.close()

    env["client"].on_set_payload = edit
    summary = mig.migrate()
    texts = _texts(env["db"])
    assert texts[M8] == "rewritten by a live writer"
    assert texts[M1] == FIXED[M1]
    assert summary["changed_since"] == 1
    assert mig.verify() is True  # excused: changed since


def test_a_re_run_changes_nothing(env):
    mig.migrate()
    texts, log_len = _texts(env["db"]), len(env["log"])
    env["cutoff"].append((CUTOFF, "again"))
    summary = mig.migrate()
    assert _texts(env["db"]) == texts
    assert [e for e in env["log"][log_len:] if e[0] != "fsync"] == []
    assert len(_backups(env)) == 1 and summary["copies_written"] == 0
    assert mig.verify() is True


def test_verify_fails_while_a_backed_up_text_is_still_garbled(env):
    mig.migrate()
    db = sqlite3.connect(env["db"])
    db.execute("UPDATE memory_fts SET content = ? WHERE memory_id = ?", (_MEMORIES[M2][0], M2))
    db.commit()
    db.close()
    assert mig.verify() is False


def _load_revert(env=None):
    if env is not None:
        _mark(env, "completed")
    path = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "revert_alias_text_repair.py"
    spec = importlib.util.spec_from_file_location("revert_alias_text_repair", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_timed_out_qdrant_write_is_retried_and_completes(env):
    """PC-20: a slow Qdrant write (over the client timeout) is retried with the
    same values; two time-outs in a row still complete the attempt."""
    env["client"].time_outs = 2
    mig.migrate()
    assert env["client"].time_outs == 0
    assert mig.verify() is True


def test_a_probe_that_times_out_after_a_failed_write_is_retried(env):
    """PC-20: the "is it gone?" probe after a timed-out write can time out too
    under the same load; that is unknown, not a deferral, while attempts remain."""
    env["client"].time_outs = 1
    env["client"].probe_time_outs = 1
    mig.migrate()
    assert env["client"].probe_time_outs == 0
    assert mig.verify() is True


def test_qdrant_writes_that_keep_timing_out_defer(env):
    """PC-20: after the last attempt the write defers as before (next boot)."""
    env["client"].time_outs = mig._QDRANT_WRITE_ATTEMPTS
    with pytest.raises(MigrationDependencyUnavailable, match="Qdrant write failed"):
        mig.migrate()


def test_the_repair_client_has_a_long_timeout(env, monkeypatch):
    """PC-20: the client the repair builds overrides the library's 5 s default."""
    seen = {}

    def fake_get_client(**kw):
        seen.update(kw)
        return env["client"]

    monkeypatch.setattr(mig, "get_client", fake_get_client)
    mig._client()
    assert seen == {"timeout": mig._QDRANT_TIMEOUT_S} and mig._QDRANT_TIMEOUT_S >= 30


@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(TypeError("_Client() takes no arguments"), id="type_error"),
        pytest.param(AttributeError("missing attribute"), id="attribute_error"),
    ],
)
def test_client_programming_errors_propagate_unchanged(env, monkeypatch, exc):
    """#5914: programming errors in get_client() must fail loudly, not defer."""

    def broken(**_):
        raise exc

    monkeypatch.setattr(mig, "get_client", broken)
    with pytest.raises(type(exc)) as client_exc:
        mig._client()
    assert client_exc.value is exc

    with pytest.raises(type(exc)) as migrate_exc:
        mig.migrate()
    assert migrate_exc.value is exc


@pytest.mark.parametrize(
    "exc_factory",
    [
        pytest.param(lambda: ConnectionError("refused"), id="connection_error"),
        pytest.param(lambda: TimeoutError("timed out"), id="timeout_error"),
        pytest.param(lambda: OSError("network unreachable"), id="os_error"),
        pytest.param(
            lambda: __import__("httpx").ConnectError("connect failed"),
            id="httpx_connect_error",
        ),
        pytest.param(
            lambda: __import__("httpx").TimeoutException("read timeout"),
            id="httpx_timeout",
        ),
        pytest.param(
            lambda: __import__(
                "qdrant_client.http.exceptions", fromlist=["ResponseHandlingException"]
            ).ResponseHandlingException(RuntimeError("bad response")),
            id="qdrant_response_handling",
        ),
        pytest.param(
            lambda: __import__(
                "qdrant_client.http.exceptions", fromlist=["UnexpectedResponse"]
            ).UnexpectedResponse(503, "Service Unavailable", b"down", {}),
            id="qdrant_unexpected_response",
        ),
    ],
)
def test_client_unavailability_errors_defer(env, monkeypatch, exc_factory):
    """#5914: genuine Qdrant connection/HTTP errors still defer via MigrationDependencyUnavailable."""
    exc = exc_factory()

    def down(**_):
        raise exc

    monkeypatch.setattr(mig, "get_client", down)
    with pytest.raises(MigrationDependencyUnavailable, match="Qdrant unreachable"):
        mig._client()

    env["cutoff"].append((CUTOFF, "again"))
    with pytest.raises(MigrationDependencyUnavailable, match="Qdrant unreachable"):
        mig.migrate()


def test_revert_restores_byte_for_byte_after_a_partial_then_a_second_attempt(env, monkeypatch):
    before = _texts(env["db"])
    snapshot = json.loads(json.dumps(env["client"].points))
    # attempt 1 dies after M1's point is rewritten: M8's set_payload fails
    env["client"].fail_after = 1
    with pytest.raises(MigrationDependencyUnavailable):
        mig.migrate()
    assert _points(env)[M1]["payload"]["content"] == FIXED[M1]
    assert _texts(env["db"]) == before  # no SQLite write in a chunk whose Qdrant phase failed
    env["client"].fail_after = None
    env["cutoff"].append((CUTOFF, "again"))
    mig.migrate()
    files = _backups(env)
    assert len(files) == 2
    assert mig.verify() is True

    revert = _load_revert(env)
    rc = revert.main([str(f) for f in files], db_path=env["db"], client=env["client"])
    assert rc == 0
    assert _texts(env["db"]) == before
    assert env["client"].points == snapshot
    # a second revert finds nothing left to do and changes nothing
    assert revert.main([str(f) for f in files], db_path=env["db"], client=env["client"]) == 0
    assert _texts(env["db"]) == before and env["client"].points == snapshot


def test_revert_leaves_a_text_changed_after_the_repair(env):
    mig.migrate()
    db = sqlite3.connect(env["db"])
    db.execute("UPDATE memory_fts SET content = 'edited later' WHERE memory_id = ?", (M2,))
    db.commit()
    db.close()
    revert = _load_revert(env)
    assert (
        revert.main([str(f) for f in _backups(env)], db_path=env["db"], client=env["client"]) == 0
    )
    texts = _texts(env["db"])
    assert texts[M2] == "edited later"
    assert texts[M1] == _MEMORIES[M1][0]


# ── b2 review fixes ─────────────────────────────────────────────────────────────


def test_rows_of_an_attempt_that_never_applied_do_not_fail_verify(env, monkeypatch):
    """SF-1 (the reviewer's probe): attempt 1's embedder fails after its backup
    append; attempt 2 plans nothing (the proof is gone). verify must be True."""
    monkeypatch.setattr(mig, "_PROVIDER", _Provider(fail=True))
    monkeypatch.setattr(mig, "_EMBED_RETRY_DELAY_S", 0.0)
    with pytest.raises(MigrationDependencyUnavailable):
        mig.migrate()
    assert _backups(env)  # its rows are on disk, never applied
    monkeypatch.setattr(mig, "_PROVIDER", env["provider"])
    monkeypatch.setattr(mig, "_planning_inputs", lambda repo, aliases: ([], [], []))
    env["cutoff"].append((CUTOFF, "again"))
    assert mig.migrate()["copies_written"] == 0
    assert mig.verify() is True


def test_a_point_rebuilt_from_the_old_text_is_reconciled(env):
    """SF-2: M5 had no point when phase 1 ran; a point built from text read before
    the repair (a queue row re-queued after planning, say) shows the old text."""
    mig.migrate()
    _points(env)[M5] = {
        "payload": {"content": _MEMORIES[M5][0], "memory_type": "episodic", "tags": []},
        "vector": [9.0, 9.0, 9.0],
    }
    assert mig.verify() is False
    env["cutoff"].append((CUTOFF, "again"))
    summary = mig.migrate()
    assert summary["points_reconciled"] == 1
    assert _points(env)[M5]["payload"]["content"] == FIXED[M5]
    assert _points(env)[M5]["vector"] == [float(len(f"episodic: {FIXED[M5]}")), 0.25, -1.5]
    assert mig.verify() is True
    # the reconcile wrote a backup row (with the point's prior vector) before its write
    rows = _backup_rows(env)
    assert any(r.get("reconcile") and r["vector"] == [9.0, 9.0, 9.0] for r in rows)


def test_a_backup_write_that_cannot_complete_raises_before_any_store_write(env, monkeypatch):
    """SF-3: a disk that takes only part of the append must stop the attempt."""
    before = _texts(env["db"])
    snapshot = json.dumps(env["client"].points, sort_keys=True)
    real_write = os.write

    def short_write(fd, data):
        return real_write(fd, data[: max(1, len(data) // 2)])

    class _Full:
        def __init__(self, path):
            self.fh = open(path, "a", encoding="utf-8")  # noqa: SIM115

        def write(self, text):
            self.fh.write(text[: len(text) // 2])
            self.fh.flush()
            raise OSError(28, "No space left on device")

        def __getattr__(self, name):
            return getattr(self.fh, name)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.fh.close()

    monkeypatch.setattr(mig.os, "write", short_write)
    monkeypatch.setattr(mig, "_open_append", _Full, raising=False)
    with pytest.raises(OSError):
        mig.migrate()
    assert _texts(env["db"]) == before
    assert json.dumps(env["client"].points, sort_keys=True) == snapshot


def test_a_torn_final_backup_line_is_skipped_and_a_torn_middle_line_raises(env):
    """SF-3: an append that did not finish leaves a torn last line, which both
    readers skip; a bad line anywhere else is corruption and raises."""
    mig.migrate()
    [backup] = _backups(env)
    good = backup.read_text()
    backup.write_text(good + '{"attempt": 1, "memory_id": "torn')
    assert mig.verify() is True
    revert = _load_revert(env)
    assert revert.main([str(backup)], db_path=env["db"], client=env["client"]) == 0
    lines = good.splitlines(keepends=True)
    backup.write_text("".join([lines[0], '{"torn\n', *lines[1:]]))
    with pytest.raises(ValueError, match="line 2"):
        mig.verify()
    with pytest.raises(ValueError, match="line 2"):
        revert.main([str(backup)], db_path=env["db"], client=env["client"])


def test_a_cutoff_that_cannot_be_read_now_defers_instead_of_completing(env, monkeypatch):
    """SF-4: a transient read failure is not 'no cutoff'."""
    from genesis.memory.alias_repair import CutoffUnreadable

    def unreadable(db, repo):
        raise CutoffUnreadable("cannot read the fix's history: git exited 128")

    before = _texts(env["db"])
    monkeypatch.setattr(mig, "fix_dates", unreadable)
    with pytest.raises(MigrationDependencyUnavailable, match="cutoff unreadable"):
        mig.migrate()
    assert _texts(env["db"]) == before
    state = json.loads((env["backups"] / "alias-text-repair-state.json").read_text())
    assert "cutoff" not in state and "first_deferred_at" in state  # a wait, not an answer


def test_a_point_filed_under_the_other_collection_is_found(env):
    """N-1: memory_fts labels are not reliable; M1's point lives in knowledge_base."""
    env["client"].points["knowledge_base"] = {M1: _points(env).pop(M1)}
    mig.migrate()
    assert env["client"].points["knowledge_base"][M1]["payload"]["content"] == FIXED[M1]
    assert mig.verify() is True


def test_a_point_deleted_mid_chunk_counts_as_changed_since(env):
    """N-3: M8's point goes after M1's write; the attempt still completes."""
    env["client"].on_set_payload = lambda: _points(env).pop(M8, None)
    summary = mig.migrate()
    assert summary["changed_since"] >= 1
    assert _texts(env["db"])[M8] == _MEMORIES[M8][0]  # its text is left with it
    assert _texts(env["db"])[M1] == FIXED[M1]
    assert mig.verify() is True


@pytest.mark.parametrize("stored", ["2027-11-07T22:48:48", "not a time"])
def test_a_stored_cutoff_without_an_offset_is_recomputed(env, stored):
    """N-4: a naive or broken stored cutoff is ignored and recomputed."""
    env["backups"].mkdir()
    (env["backups"] / "alias-text-repair-state.json").write_text(json.dumps({"cutoff": stored}))
    summary = mig.migrate()
    assert summary["cutoff"] == CUTOFF.isoformat()
    assert env["cutoff"] == []  # fix_dates was asked


def test_revert_reads_every_backup_by_default_and_never_splits_a_copy(env):
    """N-5: no file arguments means every backup in the directory; a copy whose
    point changed since is left whole (text too), and counted."""
    before = _texts(env["db"])
    mig.migrate()
    _points(env)[M8]["payload"]["content"] = "edited by someone else"
    revert = _load_revert(env)
    assert revert.main([], db_path=env["db"], client=env["client"], backup_dir=env["backups"]) == 0
    texts = _texts(env["db"])
    assert texts[M1] == before[M1]  # restored
    assert texts[M8] == FIXED[M8]  # left: its point changed, so its text stays too
    assert _points(env)[M8]["payload"]["content"] == "edited by someone else"


def test_a_point_left_ahead_of_its_text_goes_back_when_the_proof_is_gone(env, monkeypatch):
    """SF-1, Qdrant ahead: attempt 1 rewrote M1's point, then failed before any
    SQLite write; attempt 2 no longer proves the token, so M1's point returns to
    its backed-up state and both stores agree again."""
    snapshot = json.loads(json.dumps(_points(env)[M1]))
    snapshot8 = json.loads(json.dumps(_points(env)[M8]))
    env["client"].fail_after = 1  # M1 completes, M8's payload write fails
    with pytest.raises(MigrationDependencyUnavailable):
        mig.migrate()
    assert _points(env)[M1]["payload"]["content"] == FIXED[M1]
    # M8: update_vectors ran, set_payload did not: a new vector under the old text
    assert _points(env)[M8]["payload"] == snapshot8["payload"]
    assert _points(env)[M8]["vector"] != snapshot8["vector"]
    assert mig.verify() is False  # the point is ahead of its text
    env["client"].fail_after = None
    monkeypatch.setattr(mig, "_planning_inputs", lambda repo, aliases: ([], [], []))
    env["cutoff"].append((CUTOFF, "again"))
    summary = mig.migrate()
    assert summary["points_rolled_back"] == 2
    assert _points(env)[M1] == snapshot
    assert _points(env)[M8] == snapshot8
    # each rollback backed up the point it overwrote, first
    reconciled = {r["memory_id"]: r for r in _backup_rows(env) if r.get("reconcile")}
    assert reconciled[M8]["vector"] != snapshot8["vector"]
    assert reconciled[M1]["payload_content"] == FIXED[M1]
    assert mig.verify() is True
    # a re-run finds both in step and writes nothing more
    log_len = len(env["log"])
    assert mig.migrate()["points_rolled_back"] == 0
    assert not [e for e in env["log"][log_len:] if e[0].startswith("qdrant")]


def test_any_deferral_older_than_a_week_is_reported(env, monkeypatch):
    """PC-11 (4): the wait is recorded for every dependency deferral, not only B3,
    and a week of it raises one health observation."""
    monkeypatch.setattr(mig, "_PROVIDER", _Provider(fail=True))
    monkeypatch.setattr(mig, "_EMBED_RETRY_DELAY_S", 0.0)
    with pytest.raises(MigrationDependencyUnavailable, match="embedder"):
        mig.migrate()
    state = json.loads((env["backups"] / "alias-text-repair-state.json").read_text())
    assert "first_deferred_at" in state
    later = datetime.now(UTC) + timedelta(days=8)
    monkeypatch.setattr(mig, "_now", lambda: later)
    for _ in range(2):
        with pytest.raises(MigrationDependencyUnavailable):
            mig.migrate()
    db = sqlite3.connect(env["db"])
    try:
        rows = db.execute("SELECT type, content FROM observations").fetchall()
    finally:
        db.close()
    [(kind, content)] = rows  # deduplicated
    assert kind == "init_degradation" and "embedder unavailable" in content
    # a run that returns does not yet clear the wait: verify, the last step, does
    monkeypatch.setattr(mig, "_PROVIDER", env["provider"])
    mig.migrate()
    state = json.loads((env["backups"] / "alias-text-repair-state.json").read_text())
    assert "first_deferred_at" in state
    db = sqlite3.connect(env["db"])
    try:
        [(resolved,)] = db.execute("SELECT resolved FROM observations").fetchall()
    finally:
        db.close()
    assert resolved == 0
    assert mig.verify() is True
    state = json.loads((env["backups"] / "alias-text-repair-state.json").read_text())
    assert "first_deferred_at" not in state
    # ...and resolves the observation, so it no longer reads as a live problem
    db = sqlite3.connect(env["db"])
    try:
        [(resolved,)] = db.execute("SELECT resolved FROM observations").fetchall()
    finally:
        db.close()
    assert resolved == 1


def _mark(env, status: str | None) -> None:
    db = sqlite3.connect(env["db"])
    if status is not None:
        db.execute(
            "INSERT INTO data_migrations (id, status) VALUES (?, ?)", (mig.MIGRATION_ID, status)
        )
    db.commit()
    db.close()


@pytest.mark.parametrize("status", [None, "pending", "failed", "running"])
def test_revert_refuses_while_the_migration_has_not_completed(env, capsys, status):
    """R-2 / PC-11 (5): a revert before completion would be redone at the next boot."""
    mig.migrate()
    _mark(env, status)
    texts = _texts(env["db"])
    revert = _load_revert()
    files = [str(f) for f in _backups(env)]
    assert revert.main(files, db_path=env["db"], client=env["client"]) != 0
    assert "has not completed" in capsys.readouterr().err
    assert _texts(env["db"]) == texts
    assert revert.main([*files, "--force"], db_path=env["db"], client=env["client"]) == 0
    assert _texts(env["db"])[M1] == _MEMORIES[M1][0]


# ── PR #5842 round 1 ────────────────────────────────────────────────────────────


def _queue(env, mid: str, text: str, status: str = "pending", qid: str = "q1") -> None:
    db = sqlite3.connect(env["db"])
    db.execute(
        "INSERT INTO pending_embeddings VALUES (?, ?, ?, ?, 'conversation', NULL, NULL, ?)",
        (qid, mid, text, status, BEFORE),
    )
    db.commit()
    db.close()


def _set_status(env, qid: str, status: str) -> None:
    db = sqlite3.connect(env["db"])
    db.execute("UPDATE pending_embeddings SET status = ? WHERE id = ?", (status, qid))
    db.commit()
    db.close()


def _state(env) -> dict:
    return json.loads((env["backups"] / "alias-text-repair-state.json").read_text())


@pytest.mark.parametrize("status", ["pending", "failed"])
def test_a_candidate_with_a_pending_embedding_waits_until_it_is_embedded(env, status):
    """PC-13 (a): the recovery worker publishes the text it read, so a memory with
    a queue row not yet embedded is not repaired, in either copy, until it is."""
    before = _texts(env["db"])
    snapshot = json.dumps(env["client"].points, sort_keys=True)
    _set_status(env, "p5", status)
    with pytest.raises(MigrationDependencyUnavailable, match="not yet embedded: 1"):
        mig.migrate()
    assert _texts(env["db"]) == before and not _backups(env)
    assert json.dumps(env["client"].points, sort_keys=True) == snapshot
    assert "first_deferred_at" in _state(env)
    # the worker embeds it: it publishes the text it read and marks the row embedded
    _points(env)[M5] = {
        "payload": {"content": _MEMORIES[M5][0], "memory_type": "episodic", "tags": []},
        "vector": [7.0, 7.0, 7.0],
    }
    _set_status(env, "p5", "embedded")
    mig.migrate()
    texts = _texts(env["db"])
    assert texts[M5] == FIXED[M5] and texts["p5"] == _MEMORIES[M5][0]
    assert _points(env)[M5]["payload"]["content"] == FIXED[M5]
    assert _points(env)[M5]["vector"] == [float(len(f"episodic: {FIXED[M5]}")), 0.25, -1.5]
    assert mig.verify() is True


def test_a_pending_embedding_queued_after_planning_stops_its_chunk(env, monkeypatch):
    """The chunk checks again before its backup: nothing of it is written."""
    before = _texts(env["db"])
    snapshot = json.dumps(env["client"].points, sort_keys=True)
    real = mig._reconcile

    def queue_then_reconcile(*args, **kwargs):
        _queue(env, M1, _MEMORIES[M1][0])  # re-queued with the old text
        return real(*args, **kwargs)

    monkeypatch.setattr(mig, "_reconcile", queue_then_reconcile)
    with pytest.raises(MigrationDependencyUnavailable, match="not yet embedded: 1"):
        mig.migrate()
    assert _texts(env["db"]) == before
    assert json.dumps(env["client"].points, sort_keys=True) == snapshot


def test_the_attempt_waits_before_reconciling_a_memory_with_a_pending_embedding(env):
    """The check at the start covers backed-up memories too: a repaired memory
    whose point shows the old text is not reconciled while a queue row for it
    may still publish (the next attempt reconciles it once embedded)."""
    mig.migrate()
    stale = {"payload": {**_points(env)[M1]["payload"], "content": _MEMORIES[M1][0]}}
    _points(env)[M1] = {**stale, "vector": [9.0, 9.0, 9.0]}
    _queue(env, M1, _MEMORIES[M1][0])
    with pytest.raises(MigrationDependencyUnavailable, match="not yet embedded: 1"):
        mig.migrate()
    assert _points(env)[M1]["vector"] == [9.0, 9.0, 9.0]
    _set_status(env, "q1", "embedded")
    assert mig.migrate()["points_reconciled"] == 1
    assert _points(env)[M1]["payload"]["content"] == FIXED[M1]
    assert mig.verify() is True


def test_verify_waits_while_a_repaired_memory_has_a_pending_embedding(env):
    """A row queued after the repair may yet publish text read before it: verify
    defers (and the wait is noted) until the worker has embedded it."""
    mig.migrate()
    _queue(env, M1, _MEMORIES[M1][0])
    with pytest.raises(MigrationDependencyUnavailable, match="not yet embedded: 1"):
        mig.verify()
    assert "first_deferred_at" in _state(env)
    _set_status(env, "q1", "embedded")
    assert mig.verify() is True
    assert "first_deferred_at" not in _state(env)


def test_a_server_started_after_the_cutoff_but_before_the_fix_arrived_defers(env):
    """PC-13 (b): the cutoff is a lower bound; the server check uses the arrival,
    which is stored with the cutoff and reused."""
    arrival = CUTOFF + timedelta(seconds=300)
    env["cutoff"][:] = [(CUTOFF, "the start of the update that brought it", arrival)]
    argv = ["/v/bin/python", "/r/scripts/genesis_mcp_server.py", "--server", "memory"]
    _proc(env["proc"], 46, argv, ticks=_at(+100))
    with pytest.raises(MigrationDependencyUnavailable, match="pre-fix memory servers alive: 1"):
        mig.migrate()
    state = _state(env)
    assert (state["cutoff"], state["arrival"]) == (CUTOFF.isoformat(), arrival.isoformat())
    for name in ("cmdline", "stat"):
        (env["proc"] / "46" / name).unlink()
    _proc(env["proc"], 47, argv, ticks=_at(+400))  # after the arrival: fixed code
    summary = mig.migrate()  # fix_dates is not asked again (its answers are used up)
    assert summary["cutoff"] == CUTOFF.isoformat()
    assert _texts(env["db"])[M1] == FIXED[M1]


def test_a_failed_planning_git_read_defers(env, monkeypatch):
    """A stalled or failed git read while planning is a deferral, not a failure."""
    from genesis.memory.alias_repair import GitReadError

    def stalled(repo, aliases):
        raise GitReadError("git grep timed out after 600 s")

    monkeypatch.setattr(mig, "_planning_inputs", stalled)
    with pytest.raises(MigrationDependencyUnavailable, match="planning git read failed"):
        mig.migrate()
    assert "first_deferred_at" in _state(env)


def test_revert_leaves_a_memory_whose_point_was_made_after_the_repair(env):
    """4940620124: M2 had no point to back up; one made later from the repaired
    text cannot be put back (its old vector is not on record), so M2 stays whole."""
    mig.migrate()
    _points(env)[M2] = {"payload": {"content": FIXED[M2]}, "vector": [5.0, 5.0, 5.0]}
    revert = _load_revert(env)
    files = [str(f) for f in _backups(env)]
    assert revert.main(files, db_path=env["db"], client=env["client"]) == 0
    texts = _texts(env["db"])
    assert texts[M2] == FIXED[M2]
    assert _points(env)[M2]["payload"]["content"] == FIXED[M2]
    assert texts[M1] == _MEMORIES[M1][0]


def test_revert_holds_no_sqlite_write_across_a_qdrant_call(env, monkeypatch):
    """4940561991: each memory's text is committed before the next Qdrant call."""
    from genesis.db import connection

    mig.migrate()
    conns: list = []
    real = connection.connect_sqlite_rw

    def connect(*args, **kwargs):
        conns.append(real(*args, **kwargs))
        return conns[-1]

    monkeypatch.setattr(connection, "connect_sqlite_rw", connect)
    held: list[bool] = []
    client = env["client"]
    for name in ("retrieve", "update_vectors", "set_payload"):
        original = getattr(client, name)

        def wrapped(*args, _original=original, **kwargs):
            held.append(any(c.in_transaction for c in conns))
            return _original(*args, **kwargs)

        monkeypatch.setattr(client, name, wrapped)
    revert = _load_revert(env)
    assert revert.main([str(f) for f in _backups(env)], db_path=env["db"], client=client) == 0
    assert held and not any(held)
    assert _texts(env["db"])[M1] == _MEMORIES[M1][0]
    assert _texts(env["db"])[M8] == _MEMORIES[M8][0]


def test_a_state_write_cut_short_never_replaces_the_saved_state(env, monkeypatch):
    """4940620132: a short write must not publish a torn state file, and a write
    that fails leaves the previous state and no temp file behind."""
    real_write = os.write

    def short(fd, data):
        return real_write(fd, data[:1024])

    monkeypatch.setattr(mig.os, "write", short)
    state = {"cutoff": CUTOFF.isoformat(), "pad": "y" * 5000}
    mig._save_state(state)
    assert mig._read_state() == state
    monkeypatch.setattr(mig.os, "write", real_write)

    def full(fd):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(mig.os, "fsync", full)
    with pytest.raises(OSError):
        mig._save_state({"cutoff": "replaced"})
    assert mig._read_state() == state
    assert sorted(p.name for p in env["backups"].iterdir()) == ["alias-text-repair-state.json"]


# ── PR #5842 round 2 (PC-16) ────────────────────────────────────────────────────

_MEMORY_SERVER = ["/v/bin/python", "/r/scripts/genesis_mcp_server.py", "--server", "memory"]


def _ahead_and_vector_only(env) -> tuple[dict, dict]:
    """Attempt 1 rewrites M1's point, then M8's vector alone, and fails before any
    SQLite write: both points are out of step with their text. The snapshots."""
    snapshot = json.loads(json.dumps(_points(env)[M1]))
    snapshot8 = json.loads(json.dumps(_points(env)[M8]))
    env["client"].fail_after = 1
    with pytest.raises(MigrationDependencyUnavailable):
        mig.migrate()
    env["client"].fail_after = None
    assert mig.verify() is False
    return snapshot, snapshot8


@pytest.mark.parametrize("exit_by", ["no alias", "no cutoff"])
def test_an_early_exit_still_reconciles_an_unapplied_chunk(env, exit_by):
    """4947449569: the no-alias and no-cutoff returns reconcile the backups first;
    before, the point ahead of its text kept verify False on every boot."""
    from genesis.memory import entity_resolution

    snapshot, snapshot8 = _ahead_and_vector_only(env)
    if exit_by == "no alias":
        entity_resolution._ALIAS_PATH.write_text("aliases: {}\n")
    else:  # the stored dates are gone and cannot be computed again
        (env["backups"] / "alias-text-repair-state.json").unlink()
        env["cutoff"].append((None, "the HEAD reflog cannot date the fix"))
    summary = mig.migrate()
    assert summary["cutoff"] is None and summary["points_rolled_back"] == 2
    assert _points(env)[M1] == snapshot and _points(env)[M8] == snapshot8
    assert mig.verify() is True


def test_an_early_exit_waits_for_a_backed_up_memory_s_pending_embedding(env):
    """The PC-13 (a) wait stays ahead of the early exit's reconcile."""
    from genesis.memory import entity_resolution

    _ahead_and_vector_only(env)
    entity_resolution._ALIAS_PATH.write_text("aliases: {}\n")
    _queue(env, M1, _MEMORIES[M1][0])
    with pytest.raises(MigrationDependencyUnavailable, match="not yet embedded: 1"):
        mig.migrate()
    assert _points(env)[M1]["payload"]["content"] == FIXED[M1]  # not rolled back yet


@pytest.mark.parametrize("how", ["unreadable", "corrupt json", "not an object"])
def test_a_state_file_that_cannot_be_read_defers(env, how):
    """4947449598: only a missing state file means no state. Read as absent, the
    cutoff would be computed again, and once the reflog ages out it is None."""
    state = env["backups"] / "alias-text-repair-state.json"
    env["backups"].mkdir()
    if how == "unreadable":
        state.mkdir()  # reading it raises IsADirectoryError, an OSError
    else:
        state.write_text('{"cutoff": ' if how == "corrupt json" else "[1, 2]")
    env["cutoff"][:] = [(None, "the HEAD reflog cannot date the fix")]
    before = _texts(env["db"])
    for step in (mig.migrate, mig.verify):
        with pytest.raises(MigrationDependencyUnavailable, match="state file unreadable"):
            step()
    assert env["cutoff"] != []  # fix_dates was never asked
    assert _texts(env["db"]) == before
    # the deferral's start time lives in this file, so it is reported at once
    db = sqlite3.connect(env["db"])
    try:
        rows = db.execute("SELECT content_hash FROM observations").fetchall()
    finally:
        db.close()
    assert rows == [(f"{mig.MIGRATION_ID}:state-unreadable",)]  # deduplicated


def _observation_hashes(env) -> list:
    db = sqlite3.connect(env["db"])
    try:
        return [r[0] for r in db.execute("SELECT content_hash FROM observations")]
    finally:
        db.close()


def test_reading_the_state_writes_nothing_outside_boot(env):
    """SF-2R1: the dry run reads the state through _read_state, which must stay
    read-only; only boot's migrate and verify report an unreadable file."""
    env["backups"].mkdir()
    (env["backups"] / "alias-text-repair-state.json").write_text("[1, 2]")
    with pytest.raises(MigrationDependencyUnavailable, match="state file unreadable"):
        mig._read_state()
    assert _observation_hashes(env) == []


def test_a_deferral_that_cannot_be_saved_is_reported(env, monkeypatch):
    """N-2R2 (a): a failed save of the wait's start still leaves the deferral in
    place, and is reported at once instead of replacing it with an OSError."""

    def unwritable(_state):
        raise PermissionError("backups unwritable")

    monkeypatch.setattr(mig, "_save_state", unwritable)
    mig._note_deferral({}, env["db"], "embedder unavailable")  # never raises
    assert _observation_hashes(env) == [f"{mig.MIGRATION_ID}:state-unreadable"]


def test_a_verify_that_fails_starts_the_wait(env, monkeypatch):
    """N-2R2 (b): verify returning False is retried at the next boot, so it is
    timed like a deferral and reaches the 7-day observation."""
    monkeypatch.setattr(mig, "_verify", lambda _db: False)
    assert mig.verify() is False
    state = json.loads((env["backups"] / "alias-text-repair-state.json").read_text())
    assert "first_deferred_at" in state


def test_a_valid_stored_cutoff_is_kept_when_its_arrival_is_not(env):
    """C-4: a stored cutoff with an invalid arrival keeps the cutoff; only the
    arrival is computed again, and a recomputation that finds no cutoff stands in
    the time of the computation, never None."""
    env["backups"].mkdir()
    stored = {"cutoff": CUTOFF.isoformat(), "arrival": "not a time", "cutoff_reason": "kept"}
    (env["backups"] / "alias-text-repair-state.json").write_text(json.dumps(stored))
    env["cutoff"][:] = [(None, "the HEAD reflog cannot date the fix")]
    summary = mig.migrate()
    assert summary["cutoff"] == CUTOFF.isoformat() and summary["cutoff_reason"] == "kept"
    assert env["cutoff"] == []  # the arrival was computed again
    state = _state(env)
    assert state["cutoff"] == CUTOFF.isoformat()
    assert datetime.fromisoformat(state["arrival"]).tzinfo is not None
    assert _texts(env["db"])[M1] == FIXED[M1]


@pytest.mark.parametrize("first", ["2027-11-01T00:00:00", 12345, "soon"])
def test_a_malformed_deferral_start_restarts_the_wait(env, first):
    """C-6: a naive, non-string or unparsable ``first_deferred_at`` restarts the
    wait instead of raising TypeError or never reporting."""
    env["backups"].mkdir()
    stored = {
        "cutoff": CUTOFF.isoformat(),
        "arrival": CUTOFF.isoformat(),
        "first_deferred_at": first,
    }
    (env["backups"] / "alias-text-repair-state.json").write_text(json.dumps(stored))
    _proc(env["proc"], 42, _MEMORY_SERVER, ticks=_at(-500))
    with pytest.raises(MigrationDependencyUnavailable, match="alive: 1"):
        mig.migrate()
    assert datetime.fromisoformat(_state(env)["first_deferred_at"]).tzinfo is not None


def _mountinfo(env, options: str) -> None:
    (env["proc"] / "self").mkdir()
    (env["proc"] / "self" / "mountinfo").write_text(
        "22 1 0:21 / /sys rw,nosuid - sysfs sysfs rw\n"
        f"638 636 0:60 / {env['proc']} rw,nosuid,relatime shared:4 - proc proc {options}\n"
    )


@pytest.mark.parametrize("options", ["rw,hidepid=2", "rw,hidepid=invisible", "rw,subset=pid"])
def test_a_proc_mount_that_hides_processes_defers(env, options):
    """4947538905: with hidepid or subset=pid the process table is incomplete."""
    _mountinfo(env, options)
    with pytest.raises(MigrationDependencyUnavailable, match="process table incomplete"):
        mig.migrate()
    assert not _backups(env)


@pytest.mark.parametrize("options", ["rw", "rw,hidepid=0", "rw,hidepid=off"])
def test_a_proc_mount_that_hides_nothing_does_not_defer(env, options):
    _mountinfo(env, options)
    mig.migrate()
    assert _texts(env["db"])[M1] == FIXED[M1]


def test_an_unreadable_proc_mount_table_is_logged_not_deferred(env, caplog):
    (env["proc"] / "self").mkdir()
    (env["proc"] / "self" / "mountinfo").mkdir()  # reading it raises an OSError
    mig.migrate()
    assert _texts(env["db"])[M1] == FIXED[M1]
    assert "mount options unreadable" in caplog.text


def test_a_live_process_whose_cmdline_cannot_be_read_defers(env):
    """4947538905: only a process that is gone is skipped."""
    _proc(env["proc"], 48, ["python"], ticks=_at(-500))
    (env["proc"] / "48" / "cmdline").unlink()
    mig.migrate()  # no cmdline file: the process is gone
    _proc(env["proc"], 49, ["python"], ticks=_at(-500))
    (env["proc"] / "49" / "cmdline").unlink()
    (env["proc"] / "49" / "cmdline").mkdir()  # reading it raises IsADirectoryError
    env["cutoff"].append((CUTOFF, "again"))
    with pytest.raises(MigrationDependencyUnavailable, match="cmdline of pid 49 unreadable"):
        mig.migrate()


def test_a_memory_server_whose_server_name_cannot_be_read_counts(env):
    """S-1b: ``--server`` with no value is a genesis MCP server that may be memory."""
    _proc(env["proc"], 50, _MEMORY_SERVER[:-1], ticks=_at(-500))
    with pytest.raises(MigrationDependencyUnavailable, match="pre-fix memory servers alive: 1"):
        mig.migrate()


def test_a_server_started_within_a_second_of_the_arrival_counts(env):
    """4947538935: the reflog dates the arrival to the whole second, so a server
    started in that second may predate the move; one a second later does not."""
    hz = os.sysconf("SC_CLK_TCK")
    _proc(env["proc"], 51, _MEMORY_SERVER, ticks=int(1000.5 * hz))
    with pytest.raises(MigrationDependencyUnavailable, match="pre-fix memory servers alive: 1"):
        mig.migrate()
    for name in ("cmdline", "stat"):
        (env["proc"] / "51" / name).unlink()
    _proc(env["proc"], 52, _MEMORY_SERVER, ticks=int(1001.5 * hz))
    mig.migrate()
    assert _texts(env["db"])[M1] == FIXED[M1]


def test_readiness_counts_waits_by_memory_id_and_saves_nothing_when_asked(env):
    """4947538985: the shared check counts a planned memory whose queue row holds
    no canonical form, and with save=False leaves no state file."""
    _queue(env, M1, "a queued text with nothing to repair")
    ro = sqlite3.connect(mig.ro_uri(env["db"]), uri=True)
    try:
        ready = mig.readiness(ro, {}, lambda cutoff: {M1}, save=False)
    finally:
        ro.close()
    assert (ready["waiting"], ready["servers"], ready["hidden"]) == (1, 0, None)
    assert "not yet embedded: 1" in ready["blocker"]
    assert not (env["backups"] / "alias-text-repair-state.json").exists()
    env["cutoff"].append((CUTOFF, "again"))
    with pytest.raises(MigrationDependencyUnavailable, match="not yet embedded: 1"):
        mig.migrate()  # the boot counts it the same way
