"""Subprocess integration tests for scripts/proactive_memory_hook.py (thin client).

The hook no longer embeds or searches Qdrant itself — it POSTs each prompt to the
genesis-server recall endpoint and falls back to a degraded FTS5-only path on any
failure. These tests exercise that contract as a real subprocess:

- server path: a local STUB server returns a canned recall response → the hook
  prints the server's ``lines`` verbatim, records ``mode="server"`` in
  proactive_metrics.json, and folds the returned ids into the working set.
- degraded fallback: no server (dead port) → the hook prints the degraded banner
  + FTS5 keyword hits, records ``mode="degraded"``, and never crashes.
- off mode: session-local awareness only, no memory recall.

No embedding backend or live genesis-server is required (install-agnostic, CI-safe).
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

REPO_DIR = Path(__file__).resolve().parent.parent.parent
SCRIPTS_DIR = REPO_DIR / "scripts"
SRC_DIR = REPO_DIR / "src"
HOOK = SCRIPTS_DIR / "proactive_memory_hook.py"

if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

_FTS_ID = "ftsftsfts0001"
_FTS_CONTENT = "Decision about the recall reranker configuration and rollout plan"
_PROMPT = "what did we decide about the recall reranker"
_SESSION = "prb-subproc-1"


@pytest.fixture()
def fts_db(tmp_path: Path) -> Path:
    """A real DB (full schema) with one episodic memory_fts row matching _PROMPT."""
    import aiosqlite

    from genesis.db.schema import create_all_tables

    db_path = tmp_path / "genesis.db"

    async def _build() -> None:
        async with aiosqlite.connect(str(db_path)) as db:
            await create_all_tables(db)
            await db.execute(
                "INSERT INTO memory_fts (memory_id, content, source_type, tags, collection) "
                "VALUES (?, ?, ?, ?, ?)",
                (_FTS_ID, _FTS_CONTENT, "memory", "", "episodic_memory"),
            )
            await db.execute(
                "INSERT INTO memory_metadata (memory_id, created_at, collection, wing) "
                "VALUES (?, ?, ?, ?)",
                (_FTS_ID, "2026-07-01T00:00:00+00:00", "episodic_memory", "infrastructure"),
            )
            await db.commit()

    asyncio.run(_build())
    return db_path


@contextmanager
def _stub_server(response: dict, status: int = 200, requests: list | None = None):
    """Run a loopback HTTP server that returns ``response`` as JSON for any POST.

    When ``requests`` is a list, each request's JSON body is appended to it."""
    body = json.dumps(response).encode()

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", 0))
            raw = self.rfile.read(length)  # drain the request body
            if requests is not None:
                requests.append(json.loads(raw))
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args) -> None:  # silence default stderr logging
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def _run_hook(
    prompt: str,
    session_id: str,
    env_extra: dict,
    home: Path,
) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env.pop("GENESIS_CC_SESSION", None)
    # Tests that rely on the shipped default (skip recall on notifications) must
    # not inherit an operator's override from the environment.
    env.pop("GENESIS_PROACTIVE_RECALL_ON_NOTIFICATIONS", None)
    env["HOME"] = str(home)
    env.update(env_extra)
    return subprocess.run(
        [sys.executable, str(HOOK)],
        input=json.dumps({"prompt": prompt, "session_id": session_id}),
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )


def _phase_lines(stderr: str) -> list[dict]:
    """The hook's per-step timing lines (hook_phases.py) from its stderr."""
    prefix = "[hook-phases] "
    return [json.loads(ln[len(prefix) :]) for ln in stderr.splitlines() if ln.startswith(prefix)]


def _only_phase_line(stderr: str) -> dict:
    lines = _phase_lines(stderr)
    assert len(lines) == 1, f"expected exactly one phase line, got {len(lines)}:\n{stderr[-2000:]}"
    assert lines[0]["cut"] is False
    return lines[0]


def _metrics(home: Path) -> dict:
    return json.loads((home / ".genesis" / "proactive_metrics.json").read_text())


def test_stub_server_mode_server(fts_db: Path, tmp_path: Path):
    """A 200 from the endpoint → the hook prints server lines + records mode=server."""
    home = tmp_path / "home"
    home.mkdir()
    server_line = f"[Memory | 2w | infrastructure | id:{_FTS_ID[:8]}] Reranker decision recorded"
    response = {
        "status": "ok",
        "lines": [server_line, "Need more? Use `memory_recall` MCP."],
        "results": [
            {
                "memory_id": _FTS_ID,
                "collection": "episodic_memory",
                "kind": "memory",
                "via_graph": False,
                "score": 0.04,
                "origin_class": None,
                "source_pipeline": None,
                "retrieved_count": 0,
            }
        ],
        "procedure": None,
        "shadow": {
            "projected_ids": [_FTS_ID],
            "projected_injected": 1,
            "suppressed": 0,
            "serendipity_boosted": 1,
        },
        "budget": {"stance": "question_decision", "limit": 6, "kb_slots": 2},
        "embedding": None,
        "timings_ms": {"embed": 2.0, "total": 300.0},
        "engine": {
            "reranked": True,
            "graph_expansion": "off",
            "intent": "question",
            "profile": "cc_hook",
        },
    }
    with _stub_server(response) as base_url:
        result = _run_hook(
            _PROMPT,
            _SESSION,
            {
                "GENESIS_DB_PATH": str(fts_db),
                "GENESIS_PROACTIVE_HOOK_URL": base_url,
                "GENESIS_PROACTIVE_HOOK_MODE": "server",
            },
            home,
        )

    assert result.returncode == 0, result.stderr[:2000]
    phase = _only_phase_line(result.stderr)
    assert phase["path"] == "server"
    names = [name for name, _ in phase["phases"]]
    assert names[:4] == ["imports", "dotenv", "genesis_env", "module"]
    assert "server" in names and "server_emit" in names and names[-1] == "finish"
    assert phase["recall_landed"] is True
    assert server_line in result.stdout
    # The degraded banner must NOT appear on the healthy server path.
    assert "degraded" not in result.stdout.lower()

    m = _metrics(home)
    assert m["mode"] == "server"
    assert m["server_ms"] is not None
    assert m["fts_only_fallback"] is False
    # The engine's result ids are folded into the session working set.
    ws = json.loads(
        (home / ".genesis" / "sessions" / _SESSION / "surfaced_memories.json").read_text()
    )
    assert _FTS_ID in ws["entries"]


def _seed_code_symbol(fts_db: Path) -> None:
    """A public symbol whose name the prompt below names exactly."""
    import sqlite3

    conn = sqlite3.connect(str(fts_db))
    conn.execute(
        "INSERT INTO code_modules (path, package, module_name, loc, file_mtime, last_indexed_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        ("src/genesis/memory/retrieval.py", "genesis.memory", "retrieval", 100, 0.0, "2026-07-01"),
    )
    conn.execute(
        "INSERT INTO code_symbols (module_path, name, symbol_type, line_start, signature, is_public) "
        "VALUES (?, ?, ?, ?, ?, 1)",
        (
            "src/genesis/memory/retrieval.py",
            "recall_reranker",
            "function",
            10,
            "def recall_reranker(q)",
        ),
    )
    conn.commit()
    conn.close()


@pytest.mark.parametrize("path", ["server", "degraded"])
def test_no_code_hints_on_either_path(fts_db: Path, tmp_path: Path, path: str):
    """The [Code] lane is removed: of 15,412 hints sessions received over 30
    days, 34 were followed by a touch of the hinted file. A prompt naming a real
    indexed symbol gets no code hint on the server path or the degraded fallback.
    Both assertions matter: the degraded renderer strips the "[Code] " prefix,
    so only the signature check catches a hint there."""
    _seed_code_symbol(fts_db)
    home = tmp_path / "home"
    home.mkdir()
    env = {"GENESIS_DB_PATH": str(fts_db), "GENESIS_PROACTIVE_HOOK_MODE": "server"}
    prompt = "what did we decide about recall_reranker in the retrieval module"
    if path == "server":
        response = {
            "status": "ok",
            "lines": ["[Memory | 1d | id:aaaaaaaa] a semantic memory"],
            "results": [],
            "procedure": None,
            "shadow": {},
            "budget": {},
            "embedding": None,
            "timings_ms": {},
            "engine": {},
        }
        with _stub_server(response) as base_url:
            result = _run_hook(
                prompt, "codesess", {**env, "GENESIS_PROACTIVE_HOOK_URL": base_url}, home
            )
        assert "[Memory | 1d | id:aaaaaaaa]" in result.stdout  # recall still lands
    else:
        result = _run_hook(
            prompt, "codesess", {**env, "GENESIS_PROACTIVE_HOOK_URL": "http://127.0.0.1:9"}, home
        )
        assert _only_phase_line(result.stderr)["path"] == "degraded"
        assert f"id:{_FTS_ID[:8]}" in result.stdout  # FTS still fills the fallback
    assert result.returncode == 0, result.stderr[:2000]
    assert "[Code]" not in result.stdout
    assert "def recall_reranker" not in result.stdout


def test_disabled_status_suppresses_all_injection(fts_db: Path, tmp_path: Path):
    """status='disabled' (the config kill switch) → inject NOTHING — disabled is a
    clean silence, not a degraded fallback."""
    home = tmp_path / "home"
    home.mkdir()
    response = {
        "status": "disabled",
        "lines": [],
        "results": [],
        "procedure": None,
        "shadow": {},
        "budget": {},
        "embedding": None,
        "timings_ms": {},
        "engine": {},
    }
    with _stub_server(response) as base_url:
        result = _run_hook(
            "what did we decide about the recall reranker",
            "disabledsess",
            {
                "GENESIS_DB_PATH": str(fts_db),
                "GENESIS_PROACTIVE_HOOK_URL": base_url,
                "GENESIS_PROACTIVE_HOOK_MODE": "server",
            },
            home,
        )
    assert result.returncode == 0, result.stderr[:2000]
    # Suppression means no recall content or recall banner — not the absence of
    # the `[Memory` prefix itself: the hook's operational out-of-time notices
    # (`[Memory: the hook ran out...`, `[Memory: out of time...`) legitimately
    # carry that prefix under load without any recall occurring (#4101). Every
    # recall envelope the server renderer can emit must still fail:
    # `[Memory | ...]` recall lines, `Memory·external`/`Memory·degraded` tier
    # labels, the `[Memory recall` banner, `[KB·...]` knowledge-base hits,
    # `[Procedure ...]` procedure-surfacing lines, and the bare `[Memory]` tag
    # a `code:`-prefixed memory renders when enrichment and the id part are
    # both skipped.
    assert "[Memory |" not in result.stdout
    assert "Memory·" not in result.stdout
    assert "[Memory recall" not in result.stdout
    assert "[KB" not in result.stdout
    assert "[Procedure" not in result.stdout
    assert "[Memory]" not in result.stdout
    assert "degraded" not in result.stdout.lower()  # disabled is not degraded


def test_server_down_falls_back_to_fts5(fts_db: Path, tmp_path: Path):
    """No server (dead port) → degraded banner + FTS5 hit + mode=degraded, exit 0."""
    home = tmp_path / "home"
    home.mkdir()
    result = _run_hook(
        _PROMPT,
        _SESSION,
        {
            "GENESIS_DB_PATH": str(fts_db),
            "GENESIS_PROACTIVE_HOOK_URL": "http://127.0.0.1:9",  # nothing listens
            "GENESIS_PROACTIVE_HOOK_MODE": "server",
        },
        home,
    )
    assert result.returncode == 0, result.stderr[:2000]
    phase = _only_phase_line(result.stderr)
    assert phase["path"] == "degraded"
    assert phase["server_reason"]
    assert "fts5" in [name for name, _ in phase["phases"]]
    assert "degraded" in result.stdout.lower()
    assert f"id:{_FTS_ID[:8]}" in result.stdout  # the seeded FTS5 memory surfaced
    assert "Memory·degraded" in result.stdout

    m = _metrics(home)
    assert m["mode"] == "degraded"
    assert m["fts_only_fallback"] is True


def test_server_503_banner_says_reachable_not_unreachable(fts_db: Path, tmp_path: Path):
    """A REACHABLE server returning 503 (recall over its 4.5s budget) must fall back
    with a banner that names the real cause — HTTP 503, server reachable — and must
    NOT mislabel it 'unreachable'. Regression guard for the blanket-'unreachable' bug.
    """
    home = tmp_path / "home"
    home.mkdir()
    with _stub_server({"error": "recall over budget"}, status=503) as base_url:
        result = _run_hook(
            _PROMPT,
            _SESSION,
            {
                "GENESIS_DB_PATH": str(fts_db),
                "GENESIS_PROACTIVE_HOOK_URL": base_url,
                "GENESIS_PROACTIVE_HOOK_MODE": "server",
            },
            home,
        )
    assert result.returncode == 0, result.stderr[:2000]
    out = result.stdout
    assert "Memory recall degraded" in out
    assert "unreachable" not in out  # the fix: a reachable 503 is not "unreachable"
    assert "503" in out and "reachable" in out
    assert f"id:{_FTS_ID[:8]}" in out  # FTS5 fallback still surfaced
    m = _metrics(home)
    assert m["mode"] == "degraded"


def test_mode_off_no_recall(fts_db: Path, tmp_path: Path):
    """GENESIS_PROACTIVE_HOOK_MODE=off → no memory recall (no server, no FTS5)."""
    home = tmp_path / "home"
    home.mkdir()
    result = _run_hook(
        _PROMPT,
        _SESSION,
        {"GENESIS_DB_PATH": str(fts_db), "GENESIS_PROACTIVE_HOOK_MODE": "off"},
        home,
    )
    assert result.returncode == 0, result.stderr[:2000]
    assert _only_phase_line(result.stderr)["path"] == "off"
    assert "[Memory" not in result.stdout
    assert "degraded" not in result.stdout.lower()
    # off mode is still recorded (observable), not a metrics blind spot.
    m = _metrics(home)
    assert m["mode"] == "off"
    assert m["fused_results"] == 0


def test_local_mode_forces_fts5(fts_db: Path, tmp_path: Path):
    """mode=local → keyword-only path WITHOUT a server call; distinct banner."""
    home = tmp_path / "home"
    home.mkdir()
    result = _run_hook(
        _PROMPT,
        _SESSION,
        {"GENESIS_DB_PATH": str(fts_db), "GENESIS_PROACTIVE_HOOK_MODE": "local"},
        home,
    )
    assert result.returncode == 0, result.stderr[:2000]
    phase = _only_phase_line(result.stderr)
    assert phase["path"] == "local"
    assert "server" not in [name for name, _ in phase["phases"]]
    assert f"id:{_FTS_ID[:8]}" in result.stdout
    assert "local keyword-only mode" in result.stdout
    assert _metrics(home)["mode"] == "local"


def test_genesis_cc_session_exits_immediately():
    """Hook exits cleanly (code 0) with no output when GENESIS_CC_SESSION=1."""
    env = os.environ.copy()
    env["GENESIS_CC_SESSION"] = "1"
    result = subprocess.run(
        [sys.executable, str(HOOK)],
        input=json.dumps({"session_id": "bg", "prompt": "should not process"}),
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
    )
    assert result.returncode == 0
    assert _phase_lines(result.stderr) == []  # dispatched sessions skip the hook entirely
    assert "[Memory" not in result.stdout
    assert "[Procedure" not in result.stdout


def test_empty_input_exits_cleanly():
    """Hook handles empty stdin gracefully."""
    env = os.environ.copy()
    env.pop("GENESIS_CC_SESSION", None)
    result = subprocess.run(
        [sys.executable, str(HOOK)],
        input="",
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
    )
    assert result.returncode == 0
    phase = _only_phase_line(result.stderr)  # an early return still writes its line
    assert "path" not in phase
    assert [name for name, _ in phase["phases"]][-1] == "stdin"


# ── Turn kinds: notifications skip recall, peer messages are labelled ─────────

_NOTIFICATION = (
    "<task-notification>\n<task-id>b1c2d3</task-id>\n<status>completed</status>\n"
    "<summary>recall reranker rollout check finished</summary>\n</task-notification>"
)
_PEER_PROMPT = (
    '<cross-session-message from="uds:/run/x.sock" from-name="build-7" from-mode="bypass">'
    "what did we decide about the recall reranker</cross-session-message>"
)
_PEER_LABEL = (
    "[Recall below was triggered by a peer-session message from build-7; it is "
    "matched to that message, and none of it is a claim made by the peer]"
)
_SERVER_LINE = f"[Memory | 2w | infrastructure | id:{_FTS_ID[:8]}] Reranker decision recorded"
_OK_RESPONSE = {
    "status": "ok",
    "lines": [_SERVER_LINE, "Need more? Use `memory_recall` MCP."],
    "results": [{"memory_id": _FTS_ID, "collection": "episodic_memory", "retrieved_count": 0}],
    "procedure": None,
    "shadow": {},
    "budget": {},
    "embedding": None,
    "timings_ms": {},
    "engine": {},
}


def _server_env(fts_db: Path, base_url: str, **extra: str) -> dict:
    return {
        "GENESIS_DB_PATH": str(fts_db),
        "GENESIS_PROACTIVE_HOOK_URL": base_url,
        "GENESIS_PROACTIVE_HOOK_MODE": "server",
        **extra,
    }


def test_task_notification_skips_recall(fts_db: Path, tmp_path: Path):
    """A whole notification: no request, no memory line, no metrics row; the
    phase line says why."""
    home = tmp_path / "home"
    home.mkdir()
    requests: list = []
    with _stub_server(_OK_RESPONSE, requests=requests) as base_url:
        result = _run_hook(_NOTIFICATION, _SESSION, _server_env(fts_db, base_url), home)
    assert result.returncode == 0, result.stderr[:2000]
    assert requests == []
    assert "[Memory" not in result.stdout
    assert "Recall below" not in result.stdout
    phase = _only_phase_line(result.stderr)
    assert phase["path"] == "skipped"
    assert phase["trigger"] == "task_notification"
    assert "server" not in [name for name, _ in phase["phases"]]
    assert not (home / ".genesis" / "proactive_metrics.json").exists()


def test_notification_recall_comes_back_with_the_setting(fts_db: Path, tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir()
    requests: list = []
    env_on = {"GENESIS_PROACTIVE_RECALL_ON_NOTIFICATIONS": "1"}
    with _stub_server(_OK_RESPONSE, requests=requests) as base_url:
        result = _run_hook(_NOTIFICATION, _SESSION, _server_env(fts_db, base_url, **env_on), home)
    assert result.returncode == 0, result.stderr[:2000]
    assert [r["trigger"] for r in requests] == ["task_notification"]
    assert _SERVER_LINE in result.stdout
    assert _only_phase_line(result.stderr)["path"] == "server"


def test_notification_with_typed_text_gets_recall(fts_db: Path, tmp_path: Path):
    """Text after the block is the owner's: recall runs, as a human turn."""
    home = tmp_path / "home"
    home.mkdir()
    requests: list = []
    prompt = _NOTIFICATION + "\nand what did we decide about the recall reranker"
    with _stub_server(_OK_RESPONSE, requests=requests) as base_url:
        result = _run_hook(prompt, _SESSION, _server_env(fts_db, base_url), home)
    assert result.returncode == 0, result.stderr[:2000]
    assert [r["trigger"] for r in requests] == ["human"]
    assert _SERVER_LINE in result.stdout
    assert _only_phase_line(result.stderr)["trigger"] == "human"


def test_typed_prompt_carries_human_trigger_and_no_label(fts_db: Path, tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir()
    requests: list = []
    with _stub_server(_OK_RESPONSE, requests=requests) as base_url:
        result = _run_hook(_PROMPT, _SESSION, _server_env(fts_db, base_url), home)
    assert result.returncode == 0, result.stderr[:2000]
    assert [r["trigger"] for r in requests] == ["human"]
    assert "Recall below" not in result.stdout
    assert _only_phase_line(result.stderr)["trigger"] == "human"


def test_peer_message_recall_is_labelled_on_the_server_path(fts_db: Path, tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir()
    requests: list = []
    with _stub_server(_OK_RESPONSE, requests=requests) as base_url:
        result = _run_hook(_PEER_PROMPT, _SESSION, _server_env(fts_db, base_url), home)
    assert result.returncode == 0, result.stderr[:2000]
    assert [r["trigger"] for r in requests] == ["peer_message"]
    assert result.stdout.count("Recall below was triggered") == 1
    assert _PEER_LABEL + "\n" + _SERVER_LINE in result.stdout
    assert _only_phase_line(result.stderr)["trigger"] == "peer_message"


def test_peer_message_recall_is_labelled_on_the_degraded_path(fts_db: Path, tmp_path: Path):
    """The keyword fallback searches what the peer wrote, not its wrapper tag,
    and the label opens what it found."""
    import sqlite3

    # A row that only the wrapper's words match: it must NOT be recalled.
    wrapper_id = "wrapwrap0001"
    conn = sqlite3.connect(str(fts_db))
    conn.execute(
        "INSERT INTO memory_fts (memory_id, content, source_type, tags, collection) "
        "VALUES (?, ?, ?, ?, ?)",
        (wrapper_id, "cross session message uds sock build bypass", "memory", "", "episodic_memory"),
    )
    conn.commit()
    conn.close()
    home = tmp_path / "home"
    home.mkdir()
    env = _server_env(fts_db, "http://127.0.0.1:9")  # nothing listens
    result = _run_hook(_PEER_PROMPT, _SESSION, env, home)
    assert result.returncode == 0, result.stderr[:2000]
    assert _only_phase_line(result.stderr)["path"] == "degraded"
    assert f"id:{_FTS_ID[:8]}" in result.stdout  # matched on the body's words
    assert f"id:{wrapper_id[:8]}" not in result.stdout
    assert result.stdout.count("Recall below was triggered") == 1
    assert result.stdout.index(_PEER_LABEL) < result.stdout.index(f"id:{_FTS_ID[:8]}")


def test_peer_message_with_an_empty_body_is_a_short_prompt(fts_db: Path, tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir()
    requests: list = []
    empty = '<cross-session-message from="uds:/run/x.sock" from-name="build-7"></cross-session-message>'
    with _stub_server(_OK_RESPONSE, requests=requests) as base_url:
        result = _run_hook(empty, _SESSION, _server_env(fts_db, base_url), home)
    assert result.returncode == 0, result.stderr[:2000]
    assert requests == []
    assert _only_phase_line(result.stderr)["path"] == "short"


def test_peer_message_with_nothing_recalled_gets_no_label(fts_db: Path, tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir()
    empty = {**_OK_RESPONSE, "lines": [], "results": []}
    with _stub_server(empty) as base_url:
        result = _run_hook(_PEER_PROMPT, _SESSION, _server_env(fts_db, base_url), home)
    assert result.returncode == 0, result.stderr[:2000]
    assert "Recall below" not in result.stdout


def test_owner_text_after_a_peer_block_keeps_its_recall(fts_db: Path, tmp_path: Path):
    """A peer note followed by the owner's own question is the owner's turn: the
    question reaches recall, as a human turn, with no peer label."""
    home = tmp_path / "home"
    home.mkdir()
    requests: list = []
    prompt = (
        '<cross-session-message from="uds:/run/x.sock" from-name="build-7">hi</cross-session-message>\n'
        "what did we decide about the recall reranker"
    )
    with _stub_server(_OK_RESPONSE, requests=requests) as base_url:
        result = _run_hook(prompt, _SESSION, _server_env(fts_db, base_url), home)
    assert result.returncode == 0, result.stderr[:2000]
    assert [r["trigger"] for r in requests] == ["human"]
    assert "Recall below" not in result.stdout
    assert _SERVER_LINE in result.stdout


@pytest.mark.parametrize("mode", ["server", "local", "degraded", "off"])
def test_recall_only_external(mode, fts_db, tmp_path):
    home = tmp_path / "isolated"
    state = home / ".genesis"
    state.mkdir(parents=True)
    original = fts_db.read_bytes()
    requests = []
    with _stub_server({"status": "ok", "external_screening": 1, "cut_lines": [], "lines": ["fixture-recall"]}, status=503 if mode == "degraded" else 200,
                      requests=requests) as url:
        env = dict(os.environ, HOME=str(home), GENESIS_DB_PATH=str(fts_db), GENESIS_PROACTIVE_HOOK_URL=url,
                   GENESIS_PROACTIVE_HOOK_MODE=mode if mode != "degraded" else "server", GENESIS_CC_SESSION="0")
        result = subprocess.run(
            [sys.executable, "-E", "-B", str(HOOK), "--recall-only"], input=json.dumps(dict(prompt=_PROMPT)),
            env=env, text=True, capture_output=True, check=True, timeout=18,
        )
    assert len(requests) == int(mode in {"server", "degraded"})
    if requests:
        assert requests[0]["session_id"] == ""
    if mode == "server":
        assert result.stdout.count("fixture-recall") == 1
    elif mode == "off":
        assert not result.stdout
    else:
        assert _FTS_CONTENT in result.stdout
    assert original == fts_db.read_bytes()
    assert not (state / "sessions").exists()
    assert not (state / ".knowledge_retrieved_count_migrated").exists()
    assert not (state / "proactive_metrics.json").exists()


@pytest.mark.parametrize("broken", [False, True])
def test_external_recall_protects_bare_values(fts_db, tmp_path, broken):
    value = "unshaped-test-value-fixture"
    path = tmp_path / "secrets.env"
    if broken:
        path.mkdir()
    else:
        path.write_text(f"TEST_PASSWORD={value}\n")
    with _stub_server({"status": "ok", "external_screening": 1, "cut_lines": [],
                       "lines": [f"memory contains {value}"]}) as url:
        env = dict(os.environ, HOME=str(tmp_path), SECRETS_PATH=str(path), GENESIS_DB_PATH=str(fts_db),
                   GENESIS_PROACTIVE_HOOK_URL=url, GENESIS_PROACTIVE_HOOK_MODE="server", GENESIS_CC_SESSION="0")
        result = subprocess.run(
            [sys.executable, "-E", "-B", str(HOOK), "--recall-only"], input=json.dumps(dict(prompt=_PROMPT)),
            env=env, text=True, capture_output=True, timeout=18,
        )
    assert value not in result.stdout + result.stderr
    if broken:
        assert "memory contains" not in result.stdout
    else:
        assert "[secrets.env:TEST_PASSWORD]" in result.stdout
