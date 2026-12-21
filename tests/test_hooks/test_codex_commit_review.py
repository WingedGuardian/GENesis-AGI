"""Qualification for the inactive Codex commit-review entry point."""

import asyncio
import hashlib
import io
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.test_hooks import test_reflection_gate as reflection
from tests.test_hooks import test_review_budget_commit_gate as budget
from tests.test_hooks.native_codex import (
    configure,
    fixture_provider,
    run_native,
    trust_fixture_hook,
)
from tests.test_hooks.test_codex_native import native_binaries  # noqa: F401
from tests.test_hooks.test_codex_review_stop import adapter  # noqa: F401
from tests.test_hooks.test_reflection_gate import home, repo  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
ADAPTER = ROOT / "scripts/hooks/codex_review_stop.py"
MODE = "--shared-commit-review"
STATE = ROOT / "scripts/review_state.py"


def event(worktree, *args):
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "cwd": str(worktree),
        "tool_input": {"command": shlex.join(["git", "-C", str(worktree), "commit", *args])},
    }


def isolated_env(fixture_home):
    return {
        **{k: v for k, v in os.environ.items() if k.startswith(("_TEST_REVIEW_BUDGET_", "_TEST_GH_CODEX_"))},
        # The contained interpreter lives outside os.defpath. The budget
        # launcher and the Git post-commit hook both invoke python3 by name.
        "PATH": os.pathsep.join((str(Path(sys.executable).parent), os.defpath)),
        "HOME": str(fixture_home),
        "GENESIS_HOME": str(fixture_home / ".genesis"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ALLOW_PROTOCOL": "file",
        "PYTEST_CURRENT_TEST": "codex-commit-review-fixture",
    }


def run_adapter(payload, env, *, legacy=False, script=ADAPTER):
    return subprocess.run(
        [sys.executable, str(script), *([] if legacy else [MODE])],
        input=json.dumps(payload), text=True, capture_output=True, env=env, timeout=20,
    )


def feed_event(monkeypatch, payload):
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode())))


def prepare_case(case, worktree, fixture_home, monkeypatch):
    monkeypatch.setenv("_TEST_REVIEW_BUDGET_PR", "none")
    if case == "terminal-reflection":
        head = reflection._past_the_budget(monkeypatch, worktree)
        message = fixture_home / "reflection.txt"
        message.write_text(reflection._reflection(head, ("c14",), premise_round=True))
        return ["--allow-empty", "--cleanup=verbatim", "-F", str(message)]
    if case in {"owes-reflection", "has-reflection"}:
        head = reflection._open_round(monkeypatch, worktree)
        if case == "has-reflection":
            message = fixture_home / "reflection.txt"
            message.write_text(reflection._reflection(head))
            reflection._git(worktree, "commit", "-q", "--allow-empty", "--cleanup=verbatim", "-F", str(message))
    if case in {"approval", "gate-approval", "gate-within-budget"}:
        gate = case != "approval"
        count = {"approval": 4, "gate-approval": 3, "gate-within-budget": 2}[case]
        budget._evidence(monkeypatch, count, gate=gate, head=budget.HEADS[count - 1])
    if case == "docs":
        (worktree / "notes.md").write_text("Fixture note.\n")
        reflection._git(worktree, "add", "notes.md")
    else:
        reflection._stage_fix(worktree)
    if case in {"insufficient-depth", "sufficient-depth"}:
        (worktree / "f.py").write_text("".join(f"VALUE_{n} = {n}\n" for n in range(60)))
        reflection._git(worktree, "add", "f.py")
    if case == "insufficient-depth":
        evidence = fixture_home / "review.txt"
        evidence.write_text("Only a short review of the proposed changes.\n")
        subprocess.run(
            [sys.executable, str(STATE), "mark", "--agent-output", str(evidence)],
            cwd=worktree, env=isolated_env(fixture_home), check=True, capture_output=True, timeout=15,
        )
    elif case not in {"missing", "docs"}:
        reflection._mark(worktree, fixture_home)
    if case == "stale":
        (worktree / "f.py").write_text("value = 4\n")
        reflection._git(worktree, "add", "f.py")
    return ["-m", "fixture commit"]


@pytest.mark.parametrize(("case", "reason"), [
    ("missing", "Code changes exist without review"),
    ("current", None),
    ("stale", "Code changes exist without review"),
    ("docs", None),
    ("insufficient-depth", "BLOCKED (review depth)"),
    ("sufficient-depth", None),
    ("owes-reflection", "owes a round reflection"),
    ("has-reflection", None),
    ("terminal-reflection", None),
    ("approval", "standing authorization ended"),
    ("gate-approval", "discovery rounds plus confirmation are spent"),
    ("gate-within-budget", None),
])
def test_shared_commit_decision(repo, home, monkeypatch, case, reason):  # noqa: F811
    payload = event(repo, *prepare_case(case, repo, home, monkeypatch))
    env = isolated_env(home)
    actual = run_adapter(payload, env)
    assert actual.returncode == (2 if reason else 0), actual
    if reason:
        assert reason in actual.stderr and not actual.stdout
    if case in {"approval", "gate-approval"}:
        assert "stop and raise this with the owner" in actual.stderr
    if case in {"missing", "terminal-reflection"}:
        legacy = run_adapter(payload, env, legacy=True)
        assert legacy.returncode == (0 if case == "missing" else 2), legacy


@pytest.mark.parametrize(("case", "message"), [
    ("wrong-event", "Unreadable Codex PreToolUse event"),
    ("wrong-tool", "Unreadable Codex shell-hook payload"),
    ("relative-cwd", "working directory"),
    ("empty-command", "Could not read the Codex tool action"),
    ("index-override", "without inherited Git selection overrides"),
])
def test_invalid_input_never_reaches_checker(adapter, repo, monkeypatch, capsys, case, message):  # noqa: F811
    import codex_shared_guards

    async def unexpected(*args):
        pytest.fail("invalid action reached the commit checker")

    monkeypatch.setattr(codex_shared_guards, "run_guard", unexpected)
    payload = event(repo, "-m", "fixture")
    if case == "wrong-event":
        payload["hook_event_name"] = "PostToolUse"
    elif case == "wrong-tool":
        payload["tool_name"] = "apply_patch"
    elif case == "relative-cwd":
        payload["cwd"] = "."
    elif case == "empty-command":
        payload["tool_input"]["command"] = " "
    else:
        monkeypatch.setenv("GIT_INDEX_FILE", str(repo / "fixture-index"))
    feed_event(monkeypatch, payload)
    assert adapter.shared_commit_main() == 2
    result = capsys.readouterr()
    assert message in result.err and not result.out


@pytest.mark.parametrize(("raw", "message"), [
    (b'{"fixture": 1, "fixture": 2}', "did not complete"),
    (b" " * (1024 * 1024 + 1), "input exceeds its size limit"),
])
def test_invalid_payload_stops(adapter, monkeypatch, capsys, raw, message):  # noqa: F811
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw)))
    assert adapter.shared_commit_main() == 2
    result = capsys.readouterr()
    assert message in result.err and not result.out


@pytest.mark.parametrize("command", ["git status", "git -C {repo} commit --dry-run", "gh pr comment 5 --body note"])
def test_read_only_and_ordinary_comments_skip_commit_checker(adapter, repo, monkeypatch, command):  # noqa: F811
    import codex_shared_guards

    async def unexpected(*args):
        pytest.fail("unrelated action reached the commit checker")

    monkeypatch.setattr(codex_shared_guards, "run_guard", unexpected)
    payload = event(repo)
    payload["tool_input"]["command"] = command.format(repo=shlex.quote(str(repo)))
    feed_event(monkeypatch, payload)
    assert adapter.shared_commit_main() == 0


def test_actual_shared_decision_runs_once(adapter, repo, monkeypatch, capsys):  # noqa: F811
    import codex_shared_guards

    calls = []

    async def checker(argv, payload, timeout, *, require_allow):
        assert not require_allow
        calls.append((argv, payload))
        return "Fixture advisory"

    def unexpected(*args, **kwargs):
        pytest.fail("legacy lookup ran for a shared commit")

    monkeypatch.setattr(codex_shared_guards, "run_guard", checker)
    monkeypatch.setattr(adapter.commits, "_branch_review_budget", unexpected)
    monkeypatch.setattr(adapter.requests, "_check_codex_round_escalation", unexpected)
    payload = event(repo, "-m", "fixture")
    feed_event(monkeypatch, payload)
    assert adapter.shared_commit_main() == 0
    assert calls == [([sys.executable, str(ROOT / "scripts/review_enforcement_commit.py")], payload)]
    assert json.loads(capsys.readouterr().out) == {
        "hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "Fixture advisory"},
    }


@pytest.mark.parametrize("stub", [
    "raise SystemExit(1)",
    "print('{}')",
    "import time; time.sleep(20)",
])
def test_failed_checker_never_allows(adapter, repo, monkeypatch, tmp_path, capsys, stub):  # noqa: F811
    (tmp_path / "review_enforcement_commit.py").write_text(stub)
    monkeypatch.setattr(adapter, "SCRIPTS", tmp_path)
    monkeypatch.setattr(adapter.commits, "_COMMIT_HOOK_REGISTERED_TIMEOUT", .25)
    feed_event(monkeypatch, event(repo, "-m", "fixture"))
    assert adapter.shared_commit_main() == 2
    result = capsys.readouterr()
    assert "did not complete" in result.err and not result.out


def test_timeout_retires_checker_descendant(adapter, repo, monkeypatch, tmp_path):  # noqa: F811
    import codex_shared_guards

    witness = tmp_path / "child.pid"
    child_code = (
        "import os, time\nfrom pathlib import Path\n"
        'start = Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19]\n'
        f"Path({str(witness)!r}).write_text(f'{{os.getpid()}} {{start}}\\n')\n"
        "time.sleep(30)\n"
    )
    (tmp_path / "review_enforcement_commit.py").write_text(
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {child_code!r}])\n"
        "time.sleep(30)\n"
    )
    wait_for = asyncio.wait_for

    async def ready_then_expire(communication, timeout):
        async def ready():
            while not witness.exists() or not witness.read_text().endswith("\n"):
                await asyncio.sleep(.01)

        await wait_for(ready(), 10)
        raise TimeoutError

    monkeypatch.setattr(codex_shared_guards.asyncio, "wait_for", ready_then_expire)
    monkeypatch.setattr(adapter, "SCRIPTS", tmp_path)
    feed_event(monkeypatch, event(repo, "-m", "fixture"))
    assert adapter.shared_commit_main() == 2
    pid, start = witness.read_text().split()
    stat = Path("/proc") / pid / "stat"
    # An exited orphan can remain as a zombie until adopted and reaped.
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        try:
            fields = stat.read_text().rsplit(")", 1)[1].split()
        except (FileNotFoundError, ProcessLookupError):
            return
        if fields[19] != start or fields[0] in {"Z", "X"}:
            return
        time.sleep(.01)
    pytest.fail("Owned checker descendant survived the timeout")


@pytest.mark.parametrize("decision", ["allow", "ask", "deny"])
def test_review_request_uses_only_existing_budget(adapter, repo, monkeypatch, capsys, decision):  # noqa: F811
    import codex_shared_guards

    async def unexpected(*args):
        pytest.fail("review request reached the commit checker")

    monkeypatch.setattr(codex_shared_guards, "run_guard", unexpected)
    monkeypatch.setattr(adapter.requests, "_check_codex_round_escalation", lambda *args: (decision, "fixture limit"))
    payload = event(repo)
    payload["tool_input"]["command"] = 'gh pr comment 5 --repo github.com/owner/repo --body "@codex review"'
    feed_event(monkeypatch, payload)
    assert adapter.shared_commit_main() == (0 if decision == "allow" else 2)
    assert not capsys.readouterr().out


@pytest.mark.skipif(os.environ.get("GENESIS_CODEX_NATIVE_TESTS") != "1", reason="opt-in native Codex")
@pytest.mark.parametrize("client", ["cli", "app"])
@pytest.mark.parametrize(("case", "allowed"), [
    ("missing", False), ("current", True), ("terminal-reflection", True),
    ("approval", False), ("startup-failure", False),
])
def test_native_commit_effect(tmp_path, repo, home, monkeypatch, native_binaries, client, case, allowed):  # noqa: F811
    binaries, versions = native_binaries
    assert versions[client] == "codex-cli 0.177.4"
    linked = tmp_path / "linked"
    reflection._git(repo, "worktree", "add", "-qb", "fixture-linked", str(linked))
    args = prepare_case("current" if case == "startup-failure" else case, linked, home, monkeypatch)
    before = reflection._head(linked)
    other = reflection._head(repo)
    request = {
        "type": "function_call", "id": "fixture_exec", "call_id": "fixture_call", "name": "exec_command",
        "arguments": json.dumps({
            "cmd": event(linked, *args)["tool_input"]["command"],
            "workdir": str(tmp_path / "workspace"),
        }),
    }
    evidence = {
        "version": versions[client],
        "binary_sha256": hashlib.sha256(Path(binaries[client]).read_bytes()).hexdigest(),
    }
    try:
        with fixture_provider(request) as (url, requests):
            env = configure(tmp_path, url, "allow") | isolated_env(home)
            config = tmp_path / "codex/config.toml"
            original = shlex.join([sys.executable, str(tmp_path / "hook.py")])
            script = ADAPTER
            if case == "startup-failure":
                script = tmp_path / "broken_adapter.py"
                script.write_text("raise ImportError('fixture startup failure')\n")
            hook = shlex.join([sys.executable, str(script), MODE])
            # This shell-only fixture has no MCP dependency.
            config.write_text(config.read_text().split("\n[mcp_servers.fixture]\n", 1)[0].replace(
                f"command = {json.dumps(original)}\ntimeout = 5",
                f'command = {json.dumps(hook)}\ntimeout = 20\nonFailure = "block"',
            ))
            evidence["trust"] = trust_fixture_hook(binaries["app"], tmp_path, env)
            events, stderr = run_native(binaries[client], client, tmp_path, env, evidence)
            evidence.update(case=case, client=client, target_before=before, target_after=reflection._head(linked),
                            primary_before=other, primary_after=reflection._head(repo))
    finally:
        (tmp_path / "commit-evidence.json").write_text(json.dumps(evidence, indent=2))
    assert len(requests) == 2, events
    assert (evidence["target_after"] != before) is allowed, events
    assert evidence["primary_after"] == other
    outcome = json.dumps(events) + stderr
    if case == "missing":
        assert "Code changes exist without review" in outcome
    if case == "approval":
        assert "stop and raise this with the owner" in outcome
