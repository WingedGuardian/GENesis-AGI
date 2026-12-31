"""Replay frozen native Codex inputs as data. No fixture command is executed."""

import asyncio
import json
from pathlib import Path

import pytest

from tests.conftest import private_module
from tests.test_hooks.test_codex_shared_guards_native import fixture_action

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def adapters(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts/hooks"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GENESIS_HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(ROOT))
    codex = private_module("codex_replay", ROOT / "scripts/codex_shared_guards.py")
    agy = private_module("agy_replay", ROOT / "scripts/hooks/antigravity_guard.py")
    return codex, agy


@pytest.mark.parametrize("case", [
    "ordinary", "destructive", "force-origin", "publish-ask", "shell-tracked", "shell-tracked-linked",
    "secret", "secret-linked", "secret-opt-out", "secret-dispatched", "secret-external-metadata",
    "outer-timeout", "import-failure", "guard-crash", "guard-timeout", "guard-crash-with-deny", "git-override",
])
def test_shell_translation_matches_codex(adapters, tmp_path, case, monkeypatch):
    codex, agy = adapters
    action, _ = fixture_action(tmp_path, case)
    if case == "secret-linked":
        # The namespaced Codex case wraps the same command in a JS call.
        action, _ = fixture_action(tmp_path, "secret")
    args = json.loads(action["arguments"])
    cwd = Path(args["workdir"])
    cwd.mkdir()
    command = args["cmd"]
    event = dict(hook_event_name="PreToolUse", tool_name="Bash", tool_input={"command": command},
                 cwd=str(cwd), session_id="one", tool_use_id="two")
    native = dict(hookEventName="PreToolUse", cwd=str(cwd), conversationId="one",
                  toolCall=dict(name="run_command", id="two", args={"CommandLine": command}))
    if case.startswith("secret"):
        with pytest.raises(agy.Refused, match="secrets.env"):
            agy.prepare(native, ROOT, False)
        return
    if case == "git-override":
        monkeypatch.setenv("GIT_DIR", "different")
        with pytest.raises(agy.Refused, match="Git selection overrides"):
            agy.prepare(native, ROOT, False)
        return
    expected = codex.prepare(event)
    calls, budget = agy.prepare(native, ROOT, False)
    assert budget == event
    assert calls[0][1]["tool_use_id"] == 'antigravity:["one", "two"]'
    expected[0][1]["tool_use_id"] = calls[0][1]["tool_use_id"]
    assert calls == expected


@pytest.mark.parametrize("phase,bad", [
    ("PreToolUse", {"decision": "allow", "extra": 1}),
    ("PostToolUse", {"extra": 1}),
    ("SessionStart", {"injectSteps": [], "extra": 1}),
    ("SessionStart", {"injectSteps": [{"systemMessage": {"systemMessage": "test", "extra": 1}}]}),
    ("PreInvocation", {"injectSteps": [], "extra": 1}),
    ("PreInvocation", {"injectSteps": [{"systemMessage": {"systemMessage": "test", "extra": 1}}]}),
])
def test_reply_rejects_extra_fields(adapters, phase, bad):
    _, agy = adapters
    with pytest.raises(ValueError):
        agy.validate(phase, bad)


@pytest.mark.parametrize("failure", ["crash", "timeout", "ask", "deny"])
def test_native_outcomes_and_advisory_match(adapters, tmp_path, failure, monkeypatch):
    import guard_dispatch

    codex, agy = adapters
    event = dict(hook_event_name="PreToolUse", tool_name="Bash", tool_input={"command": "pwd"},
                 cwd=str(tmp_path), session_id="one", tool_use_id="two")
    native = dict(hookEventName="PreToolUse", cwd=str(tmp_path), conversationId="one",
                  toolCall=dict(name="run_command", id="two", args={"CommandLine": "pwd"}))

    async def run(argv, payload, timeout):
        name = guard_dispatch.guard_name(argv)
        if name == "pre_push_privacy_review":
            return "fixture privacy advisory"
        if name == "git_push_guard":
            if failure == "timeout":
                raise TimeoutError
            if failure == "crash":
                raise RuntimeError
            from guard_contract import child_result
            output = {"hookSpecificOutput": {"permissionDecision": failure}}
            return child_result(0, json.dumps(output).encode(), b"")
        return ""

    async def allowed(*args, **kwargs):
        assert kwargs["budget_check"]
        return ""

    monkeypatch.setattr(guard_dispatch, "run_guard", run)
    monkeypatch.setattr(agy, "run_guard", allowed)

    def outcome(check):
        try:
            return "allow", asyncio.run(check)
        except agy.Refused as exc:
            return "deny", str(exc)

    expected = outcome(codex.evaluate(codex.prepare(event)))
    result = outcome(agy.check(*agy.prepare(native, ROOT, False)))
    assert result == expected
    assert result[0] == ("deny" if failure in {"ask", "deny"} else "allow")
    assert "fixture privacy advisory" in result[1]


@pytest.mark.parametrize("case", ["tracked-patch", "scratch-patch", "mixed-move"])
def test_file_targets_match_codex(adapters, tmp_path, case):
    codex, agy = adapters
    action, _ = fixture_action(tmp_path, case)
    event = dict(hook_event_name="PreToolUse", tool_name="apply_patch", tool_input={"command": action["input"]},
                 cwd=str(tmp_path), session_id="one", tool_use_id="two")
    expected = codex.prepare(event)
    paths = list(dict.fromkeys(item["tool_input"]["file_path"] for _, item, _ in expected))
    calls = []
    for path in paths:
        native = dict(hookEventName="PreToolUse", cwd=str(tmp_path), conversationId="one",
                      toolCall=dict(name="edit_file", id="two", args={"Path": path}))
        batch, budget = agy.prepare(native, ROOT, False)
        assert budget is None
        calls.extend(batch)
    assert calls == expected
