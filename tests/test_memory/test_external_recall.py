"""Original values must be checked before either renderer shortens them."""

import json
import os
import sqlite3
import subprocess
import sys
from unittest.mock import AsyncMock, patch

import pytest

from genesis.memory import proactive as engine
from tests.test_learning.test_proactive_hook_subprocess import (
    _FTS_CONTENT,
    _PROMPT,
    HOOK,
    _stub_server,
    fts_db,  # noqa: F401
)
from tests.test_memory.test_proactive_engine import _FakeMod


@pytest.fixture
def known(tmp_path, monkeypatch):
    value = "synthetic:some words with punctuation and digits 123456"
    path = tmp_path / "secrets.env"
    path.write_text(f"TEST_PASSWORD={value}\n")
    monkeypatch.setenv("SECRETS_PATH", str(path))
    return value


def hit(content, n=1, **extra):
    return dict(content=content, memory_id=f"aabbccdd-{n}", payload={}, collection="episodic_memory") | extra


async def request(rows, **kwargs):
    with (
        patch("genesis.mcp.memory.core._memory_mod", return_value=_FakeMod()),
        patch("genesis.mcp.memory.core._proactive_impl", new=AsyncMock(return_value=rows)),
    ):
        return await engine.proactive_context(prompt=_PROMPT, external_screening=True, **kwargs)


def hook(db, home, url="http://127.0.0.1:1", mode="server"):
    env = dict(os.environ, HOME=str(home), GENESIS_DB_PATH=str(db), GENESIS_CC_SESSION="0",
               GENESIS_PROACTIVE_HOOK_URL=url, GENESIS_PROACTIVE_HOOK_MODE=mode)
    res = subprocess.run([sys.executable, "-E", "-B", str(HOOK), "--recall-only"],
                         input=json.dumps({"prompt": _PROMPT}), capture_output=True, text=True,
                         env=env, timeout=18, check=True)
    assert "Traceback" not in res.stderr
    return res.stdout


@pytest.mark.parametrize("limit", [300, 200])
@pytest.mark.parametrize("shape", [True, False])
async def test_before_cut(known, shape, limit):
    token = "ghp_" + "Z" * 36 if shape else known
    first = [hit("earlier", 2)] if limit == 200 else []
    for offset in (1, 9, 10, 29, len(token)-1, len(token)):
        sensitive = "x" * (limit - offset - 1) + " " + token + " more text"
        result = await request([*first, hit(sensitive), hit("innocent sibling", 3)])
        assert result["external_screening"] == 1
        assert "innocent sibling" in str(result["lines"])
        assert "xxxx" not in str(result["lines"])
        assert "aabbccdd-1" not in str(result["results"])


@pytest.mark.parametrize("shape", [True, False])
def test_local_before_cut(known, fts_db, tmp_path, shape):  # noqa: F811
    token = "ghp_" + "Z" * 36 if shape else known
    with sqlite3.connect(fts_db) as db:
        db.execute("UPDATE memory_fts SET content=?", (_FTS_CONTENT.ljust(271) + token,))
    assert token[:29] not in hook(fts_db, tmp_path, mode="local")


@pytest.mark.parametrize("fields", [{}, {"external_screening": True, "cut_lines": []},
    {"external_screening": 1, "cut_lines": [True]}, {"external_screening": 1, "cut_lines": [1]}])
def test_old_or_malformed(known, fts_db, tmp_path, fields):  # noqa: F811
    with _stub_server(dict(status="ok", lines=["invalid reply"], **fields)) as url:
        text = hook(fts_db, tmp_path, url)
    assert _FTS_CONTENT in text and "invalid reply" not in text


def test_distinct_credentials_and_whole_lines(known, fts_db, tmp_path):  # noqa: F811
    lines = ["old words " + known[:29], "large " + "🚀"*6000, "small clean result"]
    with _stub_server(dict(status="ok", external_screening=1, lines=lines, cut_lines=[0])) as url:
        text = hook(fts_db, tmp_path, url)
    assert "small clean result" in text and known[:10] not in text and "large" not in text

async def test_rotation_normalization_metadata_and_hints(known, monkeypatch):
    from pathlib import Path

    def rows():
        return [
            hit("r" * 260 + ". " + "q"*60, memory_class="rule", related_labels={"safe": known},
                _related_full=["abc00123-4567", known]),
            hit(known.replace("some", "so<external-content>me"), 2, via_graph=True),
            hit("unsafe wing", 3, payload={"wing": known}),
        ]

    first = await request(rows())
    assert first["cut_lines"] == [0]
    assert len(first["results"]) == 1 and "abc00123" in first["lines"][0]
    assert first["lines"][0].endswith(".") and known[:10] not in str(first["lines"])
    path = Path(os.environ["SECRETS_PATH"])
    path.write_text("TEST_PASSWORD=updated:different password here\n")
    after = await request([hit(known), hit("updated:different password here", 2)])
    assert known in str(after["lines"]) and "updated:" not in str(after["lines"])
    monkeypatch.setenv("SECRETS_PATH", str(path.parent))
    with pytest.raises(OSError):
        await request(rows())


async def test_live_procedure_only(known, monkeypatch):
    from genesis.learning.procedural.embedding import EMBEDDING_DIM, pack_embedding
    from genesis.memory.external_recall import request_screen
    from tests.test_memory.test_procedure_surface_parity import _FakeDB

    vector = [1.0] + [0.0] * (EMBEDDING_DIM - 1)
    blob = pack_embedding(vector)
    db = _FakeDB([("pid", "task", "cached suggestion", blob, "CORE")])
    monkeypatch.setattr(engine, "_procedure_cache", None)
    for value in (None, "x"*170 + " " + known):
        db._live_overrides["pid"] = (value, "CORE", blob)
        assert await engine._surface_procedure(db, vector, screen=request_screen()) is None
    db._live_overrides["pid"] = ("a"*201, "CORE", blob)
    proc = await engine._surface_procedure(db, vector, screen=request_screen())
    assert proc["cut"] and proc["principle"] == "a"*200


async def test_notice_shifts_cut_indices(known):
    with patch.object(engine, "_partial_notice", return_value="partial recall"):
        result = await request([hit("p"*350)], budget_s=4.5)
    assert result["lines"][0] == "partial recall"
    assert result["cut_lines"] == [1]


def test_route_to_hook(known, fts_db, tmp_path):  # noqa: F811
    import threading

    from flask import Flask
    from werkzeug.serving import make_server

    from genesis.dashboard.api import blueprint
    from tests.test_dashboard.test_proactive_endpoint import _bootstrapped_rt

    app = Flask(__name__)
    app.register_blueprint(blueprint)
    rows = [hit("x"*270+" "+known), hit("real route clean memory", 2)]
    with (
        patch("genesis.runtime.GenesisRuntime") as rt,
        patch.object(engine, "proactive_enabled", return_value=True),
        patch("genesis.mcp.memory.core._memory_mod", return_value=_FakeMod()),
        patch("genesis.mcp.memory.core._proactive_impl", new=AsyncMock(return_value=rows)),
        make_server("127.0.0.1", 0, app) as srv,
    ):
        rt.instance.return_value = _bootstrapped_rt()
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            text = hook(fts_db, tmp_path, f"http://127.0.0.1:{srv.server_port}")
        finally:
            srv.shutdown()
            thread.join(timeout=5)
    assert "real route clean memory" in text and known[:20] not in text

@pytest.mark.parametrize("shape", [True, False])
def test_local_rank_two(monkeypatch, known, shape):
    from tests.test_hooks.test_proactive_hook_bounded_output import pmh

    monkeypatch.setattr(pmh, "_RECALL_ONLY", True)
    monkeypatch.setattr(pmh, "_enrich_with_metadata", lambda *a, **k: None)
    monkeypatch.setattr(sys.modules["secret_values"], "_pairs", None)
    token = "ghp_"+"Z"*36 if shape else known
    for distance in (1, 9, 10, 29, len(token)-1):
        content = "m"*(199-distance) + " " + token
        text = pmh._format_degraded([hit("keep row one"), hit(content, 2)])
        assert "keep row one" in text and "mmmm" not in text


@pytest.mark.parametrize("value", [None, False, 0, 1.0, "1", 2])
def test_invalid_contract(value):
    from genesis.memory.external_recall import verified

    assert not verified(dict(status="ok", external_screening=value, lines=["unsafe"], cut_lines=[]))

@pytest.mark.parametrize("nested", ["nestedcomponentnevervalid", "one line\nnext line"])
def test_cut_must_precede_substitution(monkeypatch, nested):
    import io

    from tests.test_hooks.test_proactive_hook_bounded_output import pmh

    child = nested.splitlines()[0]
    multiline = "\n" in nested
    part = ("private\n" if multiline else "private prefix example: ") + child
    full = part + ("\nnext line" if multiline else " trailing words")
    values = [(full, "[secrets.env:FULL_PASSWORD]"), (child, "[secrets.env:CHILD_PASSWORD]")]
    monkeypatch.setattr(pmh, "_RECALL_ONLY", True)
    monkeypatch.setattr(sys.modules["secret_values"], "_pairs", values)
    stream = io.StringIO()
    writer = pmh.BoundedStdout(9800, label="fixture", stream=stream)
    pmh._emit_tracked(writer, "[Memory] " + part, "probe", cut=True)
    assert "private" not in stream.getvalue()
    assert pmh._emit_tracked(writer, "[Memory] " + child, "probe")
    assert "[secrets.env:CHILD_PASSWORD]" in stream.getvalue()


async def test_real_selection_occurs_before_wrapping(known):
    from genesis.memory.external_recall import request_screen
    from tests.test_memory.test_proactive_engine import _rr, _run_impl

    items = [_rr("one", "knowledge_base", known, "knowledge_ingest"),
             _rr("two", "episodic_memory", "safe replacement")]
    trace = {"trace_id": "fixture"}
    screened = await _run_impl(items, limit=1, screen=request_screen(), trace=trace)
    assert trace["drops"] == {"one": "screening"}
    assert [r["memory_id"] for r in screened] == ["two"]
    ordinary = await _run_impl(items, limit=1)
    assert [r["memory_id"] for r in ordinary] == ["one"]


def test_disabled_even_on_legacy_server(known, fts_db, tmp_path):  # noqa: F811
    with _stub_server({"status": "disabled", "lines": ["invalid response"]}) as url:
        assert not hook(fts_db, tmp_path, url)


async def test_id_cuts_and_peer_label(known, monkeypatch, tmp_path):
    import io

    from tests.test_hooks.test_proactive_hook_bounded_output import pmh

    stream = io.StringIO()
    out = pmh.BoundedStdout(9800, label="fixture", stream=stream)
    db = tmp_path / "empty.db"
    db.touch()
    reply = {"lines": [f"[Memory | id:{known[:8]}] first", "x"*11000, "[Memory | id:01234567] third"]}
    monkeypatch.setattr(sys.modules["secret_values"], "_pairs", None)
    monkeypatch.setattr(pmh, "_RECALL_ONLY", True)
    monkeypatch.setattr(pmh, "_SERVER_BASE", "http://127.0.0.1:1234")
    monkeypatch.setattr(pmh, "_HOOK_MODE", "server")
    monkeypatch.setattr(pmh, "_DB_PATH", db)
    monkeypatch.setattr(pmh, "_writer", lambda: out)
    monkeypatch.setattr(pmh, "_call_server", AsyncMock(return_value=(reply, None)))
    await pmh._recall(_PROMPT, "", lambda: None, kind="peer_message", deadline=None,
                      recall_text=_PROMPT, keywords=["recall"], file_keywords=[], recent_files=[],
                      start=0.0, heartbeat_ms=0.0)
    assert stream.getvalue() == pmh._peer_label(_PROMPT) + "\n" + reply["lines"][2] + "\n"

async def test_preserve_client_only_prefix(known, monkeypatch):
    from tests.test_hooks.test_proactive_hook_bounded_output import pmh

    credential = "[part] this is a synthetic password phrase"
    result = await request([hit(credential)])
    line = result["lines"][0]
    assert credential in line and not result["cut_lines"]
    policy = sys.modules["secret_values"]
    monkeypatch.setattr(policy, "_pairs", [(credential, "[secrets.env:TEST_PASSWORD]")])
    assert pmh._RECALL_ONLY is False
    assert "synthetic password" not in policy.screen_recall_line(line, cut=False)
    assert credential not in engine.render_cc_hook([hit(credential)])[0]


def test_visible_tail_independent_of_short_matches(monkeypatch):
    from tests.test_hooks.test_proactive_hook_bounded_output import pmh

    policy = sys.modules["secret_values"]
    assert pmh._RECALL_ONLY is False
    value = "zebra*synthetic words with punctuation"
    monkeypatch.setattr(policy, "_pairs", [(value, "[secrets.env:TEST_PASSWORD]")])
    for suffix in ("z", "ze", "zebra", "zebrx", "x"):
        text = "Preserve this number 12345 " + "a"*20 + suffix
        assert policy.screen_recall_line(text, cut=True) == "Preserve this number 12345 …"
    with pytest.raises(ValueError):
        policy.screen_recall_line("Reject the whole " + value[:-1], cut=True)

async def test_duplicate_screening_metadata(monkeypatch, known):
    import httpx

    from tests.test_hooks.test_proactive_hook_bounded_output import pmh

    monkeypatch.setattr(pmh, "_RECALL_ONLY", True)
    payload = b'{"status":"ok","external_screening":1,"lines":["test"],"cut_lines":[0],"cut_lines":[]}'
    with patch.object(httpx.AsyncClient, "post", AsyncMock(return_value=httpx.Response(200, content=payload))):
        result, reason = await pmh._call_server(_PROMPT, "", [], frozenset())
    assert result is None and reason

def test_reserved_marker_in_client_only_value(monkeypatch):
    from tests.test_hooks.test_proactive_hook_bounded_output import pmh

    assert pmh._RECALL_ONLY is False
    policy = sys.modules["secret_values"]
    phrase = "sensitive synthetic words crossing a boundary"
    monkeypatch.setattr(policy, "_pairs", [("<external-content>" + phrase, "[placeholder]")])
    for cut, text in [(False, phrase), (True, phrase[:-1])]:
        with pytest.raises(ValueError):
            policy.screen_recall_line("[Memory] " + text, cut=cut)
