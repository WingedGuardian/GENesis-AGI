"""Check how ordinary Codex combines independent guard outcomes."""

import asyncio
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.conftest import private_module

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("failure", ["crash", "timeout"])
@pytest.mark.parametrize("deny", [False, True])
def test_guard_failure_preserves_other_outcomes(monkeypatch, failure, deny):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    guards = private_module("shared_guard_outcomes", ROOT / "scripts/codex_shared_guards.py")
    broken = (["fixture-broken"], {}, 10)
    healthy = (["fixture-healthy"], {}, 10)
    monkeypatch.setattr(guards, "prepare", lambda payload: [broken, healthy])
    monkeypatch.setattr(guards, "OVERALL_TIMEOUT", 0.05)

    async def run_guard(argv, _payload, _timeout):
        if argv == broken[0]:
            if failure == "crash":
                raise OSError("fixture child could not launch")
            raise TimeoutError
        if deny:
            raise guards.Refused("fixture guard refused")
        return "fixture advisory"

    monkeypatch.setattr(guards, "run_guard", run_guard)
    if deny:
        with pytest.raises(guards.Refused, match="fixture guard refused"):
            asyncio.run(guards.evaluate({}))
    else:
        result = asyncio.run(guards.evaluate({}))
        assert "fixture-broken" in result
        assert "fixture advisory" in result


def test_dispatcher_deadline_blocks_with_unstarted_checks(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    guards = private_module("shared_guard_deadline", ROOT / "scripts/codex_shared_guards.py")
    calls = [([str(index)], {}, 10) for index in range(5)]
    started = []
    monkeypatch.setattr(guards, "prepare", lambda payload: calls)
    monkeypatch.setattr(guards, "OVERALL_TIMEOUT", 0.05)

    async def stalled(argv, _payload, _timeout):
        started.append(argv[0])
        await asyncio.Event().wait()

    monkeypatch.setattr(guards, "run_guard", stalled)
    with pytest.raises(guards.Refused, match="dispatcher deadline"):
        asyncio.run(guards.evaluate({}))
    assert started == ["0", "1", "2", "3"]


def test_post_tool_check_keeps_original_directory_after_move(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    guards = private_module("shared_guard_post", ROOT / "scripts/codex_shared_guards.py")
    payload = {
        "hook_event_name": "PostToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "fixture operation"},
        "cwd": str(tmp_path / "moved"),
        "session_id": "session",
        "tool_use_id": "call",
    }
    (_, forwarded, _), = guards.prepare(payload)
    assert forwarded["cwd"] == payload["cwd"]


@pytest.mark.parametrize("hard_deny", [False, True])
def test_owner_handoff_waits_for_remaining_guards(monkeypatch, hard_deny):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    guards = private_module("shared_guard_handoff", ROOT / "scripts/codex_shared_guards.py")
    calls = [([name], {}, 10) for name in ("publish", "credentials", "privacy", "other")]
    monkeypatch.setattr(guards, "prepare", lambda payload: calls)

    async def run_guard(argv, _payload, _timeout):
        if argv[0] in ("publish", "credentials"):
            return guards.child_result(0, json.dumps({
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "ask",
                    "permissionDecisionReason": f"fixture needs {argv[0]} approval",
                },
            }).encode(), b"")
        await asyncio.sleep(0.01)
        if argv == ["privacy"]:
            return "fixture privacy advisory"
        if hard_deny:
            raise guards.Refused("fixture hard denial")
        return ""

    monkeypatch.setattr(guards, "run_guard", run_guard)
    expected = "fixture hard denial" if hard_deny else "fixture needs publish approval"
    with pytest.raises(guards.Refused, match=expected) as outcome:
        asyncio.run(guards.evaluate({}))
    assert "fixture privacy advisory" in str(outcome.value)
    assert ("fixture needs credentials approval" in str(outcome.value)) == (not hard_deny)


def test_post_tool_advisory_ignores_large_tool_response(monkeypatch, tmp_path, capsys):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    guards = private_module("shared_guard_post_output", ROOT / "scripts/codex_shared_guards.py")
    payload = {
        "hook_event_name": "PostToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "fixture operation"},
        "tool_response": "\x01" * (guards.MAX_PAYLOAD_BYTES // 2),
        "cwd": str(tmp_path),
        "session_id": "session",
        "tool_use_id": "call",
    }
    monkeypatch.setattr(guards, "POST_TOOL_USE", True)
    monkeypatch.setattr(guards.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(json.dumps(payload).encode())))

    async def run_guard(_argv, supplied, _timeout):
        assert "tool_response" not in supplied
        return "fixture advisory"

    monkeypatch.setattr(guards, "run_guard", run_guard)
    assert guards.main() == 0
    output = json.loads(capsys.readouterr().out)
    assert output["hookSpecificOutput"]["additionalContext"] == "fixture advisory"
