"""Current-invocation boundaries for project lifecycle hooks."""

import io
import json
import os
import sys
import tomllib
from pathlib import Path

import pytest

from tests.conftest import private_module

ROOT = Path(__file__).resolve().parents[2]
SID = "01234567-0000-7000-8000-123456789abc"
START, TURN = "SessionStart", "UserPromptSubmit"
PREFIX = ["--no-daemon", "-c", "check_for_update_on_startup=false"]


@pytest.fixture
def adapter(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts/hooks"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    for name in ("GENESIS_CC_SESSION", "GENESIS_SESSION_ORIGIN", "GENESIS_BUILDER_KEY"):
        monkeypatch.delenv(name, raising=False)
    return private_module("codex_test", ROOT / "scripts/hooks/codex_lifecycle.py")


@pytest.fixture
def event(tmp_path):
    path = tmp_path / f"codex/sessions/2027/01/01/rollout-2027-01-01T12-00-00-{SID}.jsonl"
    path.parent.mkdir(parents=True)
    meta = dict(id=SID, session_id=SID, source="cli", originator="codex-tui", thread_source="user")
    path.write_text(json.dumps(dict(type="session_meta", payload=meta)) + "\nnever parse this\n")
    return dict(session_id=SID, transcript_path=str(path), cwd=str(tmp_path),
                hook_event_name=START, source="startup", model="fixture")


def test_only_qualified_direct_arguments(adapter):
    for args in ([], ["hello there"], ["--", "prompt"], ["resume", SID], ["resume", SID, "real turn"]):
        assert adapter.interactive(PREFIX + args, SID)
    for args in (["e"], ["exec"], ["review"], ["exec", "resume", SID], ["app-server"],
                 ["resume", "--last"], ["resume", "other"], ["--remote", "x"], ["--flag=two words"],
                 ["-p", "two words"], ["fork", SID], ["agent"], [" "], ["--"], ["--", ""]):
        assert not adapter.interactive(PREFIX + args, SID)
    assert not adapter.interactive([], SID)


@pytest.mark.parametrize("source,origin", [("cli", "codex-tui"), ("exec", "codex_exec")])
def test_header_cannot_override_current_launch(adapter, event, source, origin, monkeypatch):
    path = Path(event["transcript_path"])
    data = json.loads(path.read_text().splitlines()[0])
    data["payload"].update(source=source, originator=origin)
    path.write_text(json.dumps(data) + "\n")
    assert adapter.user_thread(path, SID)
    assert not adapter.context(event, START)  # pytest is not Codex
    for marker in ("GENESIS_SESSION_ORIGIN", "GENESIS_CC_SESSION", "GENESIS_BUILDER_KEY"):
        with monkeypatch.context() as m:
            m.setenv(marker, "1")
            m.setattr(adapter.shared, "pinned_parent", lambda *_: True)
            assert not adapter.context(event, START)


def test_header_must_belong_to_user_thread(adapter, event, tmp_path):
    path = Path(event["transcript_path"])
    raw = path.read_text()
    data = json.loads(raw.splitlines()[0])
    for change in (dict(id="other"), dict(session_id="other"), dict(thread_source=None),
                   dict(source="vscode"), dict(source={"subagent": "other"}), dict(originator="unknown")):
        path.write_text(json.dumps(dict(data, payload=dict(data["payload"], **change))) + "\n")
        assert not adapter.user_thread(path, SID)
    for bad in ("", "{\n", " " * 262144 + raw, raw.replace('"type":', '"type":0,"type":')):
        path.write_text(bad)
        assert not adapter.user_thread(path, SID)
    outside = tmp_path / path.name
    outside.write_text(raw)
    assert not adapter.user_thread(outside, SID)
    path.unlink()
    path.symlink_to(outside)
    assert not adapter.user_thread(path, SID)
    path.unlink()
    os.mkfifo(path)
    assert not adapter.user_thread(path, SID)
    path.unlink()
    path.write_text(raw)
    parent = path.parent
    parent.rename(tmp_path / "real")
    parent.symlink_to(tmp_path / "real")
    assert not adapter.user_thread(path, SID)


def test_delivery_and_rejection(adapter, event, monkeypatch):
    monkeypatch.setattr(adapter.shared, "pinned_parent", lambda *_: True)
    calls = []

    def render(argv, payload):
        calls.append((argv, payload))
        return " ".join(argv)

    monkeypatch.setattr(adapter.shared, "run", render)
    for change in (dict(cwd="/"), dict(cwd="."), dict(session_id="bad"), dict(source="unknown"),
                   dict(hook_event_name=TURN), dict(transcript_path=None)):
        assert not adapter.context(dict(event, **change), START)
    assert not calls
    for source in ("startup", "resume", "compact", "fork", "clear"):
        calls.clear()
        result = adapter.context(dict(event, source=source), START)
        assert "named checks" in result and "codex pin" in result
        assert (ROOT / "CLAUDE.md").read_bytes() in result.encode()
        assert len(calls) == 6 and all("charter" not in args for args, _ in calls)
        assert all(p["genesis_external"] for _, p in calls)
    calls.clear()
    turn = dict(event, hook_event_name=TURN, prompt="real user prompt")
    del turn["source"]
    for bad in ("", " ", None, 1, "\0", "a" * 4194305):
        assert not adapter.context(dict(turn, prompt=bad), TURN)
    assert adapter.context(turn, TURN).count("proactive_memory_hook.py --recall-only") == 1
    assert len(calls) == 4
    for _, payload in calls:
        assert set(payload) == {"hook_event_name", "cwd", "prompt"}


def test_trust_definitions_and_budgets():
    hooks = tomllib.loads((ROOT / ".codex/config.toml").read_text())["hooks"]
    for name, limit in ((START, 420000), (TURN, 190000)):
        (group,) = hooks[name]
        (entry,) = group["hooks"]
        assert name in entry["command"] and "\n" not in entry["command"]
        assert entry["additionalContextLimit"] == limit
        assert 40 < entry["timeout"] <= 90


@pytest.mark.parametrize("phase", [START, TURN])
def test_exact_output(adapter, phase, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["adapter", phase])
    monkeypatch.setattr(adapter, "context", lambda event, name: "fixture" if name == phase else "")
    for data in (b'{"x":1,"x":2}', b"not json", b" " * adapter.shared._MAX_INPUT + b"{}", b"{}"):
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data)))
        adapter.main()
        out, err = capsys.readouterr()
        assert not err
        if data == b"{}":
            assert json.loads(out) == {
                "hookSpecificOutput": {"hookEventName": phase, "additionalContext": "fixture"}
            }
        else:
            assert not out
