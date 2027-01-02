"""The actual Claude command, in a private lifecycle directory."""

import concurrent.futures
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def pilot_launcher(tmp_path):
    # CI installs into the runner interpreter. Give the real launcher its
    # normal layout in a disposable project, without relying on a local venv.
    hook = tmp_path / ".claude/hooks/genesis-hook"
    hook.parent.mkdir(parents=True)
    shutil.copy(ROOT / ".claude/hooks/genesis-hook", hook)
    shutil.copy(ROOT / ".claude/hooks/cbm-discovery-gate.sh", hook.parent)
    python = tmp_path / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.symlink_to(sys.executable)
    (tmp_path / "scripts").symlink_to(ROOT / "scripts")


def invoke(home, event="UserPromptSubmit", env=None, **data):
    payload = dict(session_id="owner", cwd=str(home), hook_event_name=event) | data
    result = subprocess.run(
        [home / ".claude/hooks/genesis-hook", "hooks/code_intel_pilot.py"],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        timeout=5,
        cwd=home,
        env=dict(
            os.environ,
            GENESIS_HOOK_DEV_LOCAL="1",
            GENESIS_CODE_INTEL_PILOT="1",
            GENESIS_CC_SESSION="",
            GENESIS_BUILDER_KEY="",
            HOME=str(home),
        )
        | (env or {}),
        check=True,
    )
    if not result.stdout:
        return ""
    out = json.loads(result.stdout)["hookSpecificOutput"]
    assert out["hookEventName"] == event
    return out["additionalContext"]


@pytest.mark.parametrize(
    ("prompt", "route"),
    [
        ("Who calls load_channel_defaults?", "serena__find_referencing_symbols"),
        ("Trace the call chain from submit_job", "ripwire__find_symbol"),
        ("What is the blast radius of change_policy?", "ripwire__impact"),
        ("Map the architecture of the dispatch subsystem", "ripwire__explore"),
        ("Which tests should I run for this diff?", "ripwire__"),
    ],
)
def test_early_route(tmp_path, prompt, route):
    output = invoke(tmp_path, prompt=prompt)
    assert "select:mcp__" + route in output
    if route == "ripwire__explore":
        assert "smallest relevant directory" in output and "partial" in output
    assert "fallback" in output.lower()
    assert not invoke(tmp_path, prompt=prompt)


def test_completion_is_not_a_new_lookup(tmp_path):
    report = (
        "  <task-notification>\n<task-id>example</task-id>\n"
        "<result>No stale references to moved names.</result>\n</task-notification>"
    )
    assert not invoke(tmp_path, prompt=report)
    assert "serena__find_referencing_symbols" in invoke(tmp_path, prompt="Who calls moved?")


def test_scoped_bash_and_read_evidence(tmp_path):
    assert invoke(tmp_path, "SubagentStart", agent_id="mapping", agent_type="Explore")
    params = dict(tool_name="Bash", tool_input={"command": "rg -n 'load_defaults' src/"})
    assert "serena" in invoke(tmp_path, "PreToolUse", agent_id="mapping", **params)
    assert not invoke(tmp_path, "PreToolUse", agent_id="mapping", **params)
    source = "from app import load_defaults as _load\nsecret_value = 123\n_load()\n"
    read = dict(
        tool_name="Read",
        tool_response={
            "type": "text",
            "file": {"filePath": "app.py", "content": source, "startLine": 1},
        },
    )
    assert not invoke(tmp_path, "PostToolUse", agent_id="other", **read)
    hint = invoke(tmp_path, "PostToolUse", agent_id="mapping", **read)
    assert "3" in hint and "alias" in hint and "secret_value" not in hint
    assert not invoke(tmp_path, "PostToolUse", agent_id="mapping", **read)
    for path in tmp_path.rglob("*.json"):
        assert all(
            token not in path.read_text() for token in ("load_defaults", "secret_value", "_load")
        )


@pytest.mark.parametrize(
    "env",
    [
        {"GENESIS_CC_SESSION": "1"},
        {"GENESIS_BUILDER_KEY": "b"},
        {"GENESIS_CODE_INTEL_PILOT": "0"},
    ],
)
def test_no_dispatch_or_implicit_enable(tmp_path, env):
    assert not invoke(tmp_path, prompt="Who calls do_work?", env=env)
    assert not (tmp_path / ".genesis").exists()


def test_concurrent_dedup_and_checkout_boundary(tmp_path):
    def query(_):
        return invoke(tmp_path, prompt="Who calls do_work?")

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(map(bool, pool.map(query, range(2)))) == 1
    assert invoke(tmp_path, prompt="Who calls do_work?", cwd=str(tmp_path / "linked"))
    assert invoke(tmp_path, prompt="Who calls do_work?", agent_id="mapper", agent_type="Explore")
    assert invoke(tmp_path, prompt="Who calls next_job?")


@pytest.mark.parametrize(
    "command",
    [
        "git status",
        "echo rg do_work",
        "rg pattern README.md",
        "rg foo && echo hi",
        "cat test.py",
        "rg 'a.*b'",
    ],
)
def test_abstains(tmp_path, command):
    assert not invoke(tmp_path, "PreToolUse", tool_name="Bash", tool_input={"command": command})
    assert not invoke(tmp_path, prompt="Write a short memo")


@pytest.mark.parametrize("tool", ["rg", "grep", "Grep"])
@pytest.mark.parametrize(
    ("path", "eligible"),
    [
        ("", True),
        ("src/", True),
        ("src/package.v2/", True),
        ("src/sample.py", True),
        ("src/sample.pyi", True),
        ("src/sample.js", False),
        ("src/sample.rs", False),
        ("src/sample.py.txt", False),
    ],
)
def test_reference_advice_agrees_on_target_path(tmp_path, tool, path, eligible):
    if tool == "Grep":
        name, tool_input = "Grep", {"pattern": "some_symbol", "path": path}
    else:
        name, tool_input = "Bash", {"command": f"{tool} -n 'some_symbol' {path}".strip()}
    hint = invoke(tmp_path, "PreToolUse", tool_name=name, tool_input=tool_input)
    assert ("select:mcp__serena__find_referencing_symbols" in hint) == eligible


def test_pilot_commands_and_subagent_roles(tmp_path):
    settings = json.loads((ROOT / ".claude/code-intelligence-pilot.json").read_text())
    assert settings["env"] == {"GENESIS_CODE_INTEL_PILOT": "1"}
    for groups in settings["hooks"].values():
        for group in groups:
            assert group["hooks"][0]["command"] == (
                '"${CLAUDE_PROJECT_DIR}/.claude/hooks/genesis-hook" hooks/code_intel_pilot.py'
            )
    for role in ("Explore", "genesis-codebase-mapper"):
        assert "ripwire__explore" in invoke(
            tmp_path, "SubagentStart", agent_id=role, agent_type=role
        )
    assert not invoke(tmp_path, "SubagentStart", agent_id="a", agent_type="unrelated")


def test_bash_advisory_requires_a_native_search_filter():
    settings = json.loads((ROOT / ".claude/code-intelligence-pilot.json").read_text())
    hooks = [
        hook
        for group in settings["hooks"]["PreToolUse"]
        if re.fullmatch(group["matcher"], "Bash")
        for hook in group["hooks"]
    ]
    assert [hook.get("if") for hook in hooks] == ["Bash(rg:*)", "Bash(grep:*)"]


def test_provider_events_use_correlated_anonymous_counts(tmp_path):
    for event, key in [("PostToolUse", "first"), ("PostToolUseFailure", "second")]:
        item = dict(
            tool_name="mcp__serena__find_symbol",
            tool_use_id=key,
            tool_input={"name_path": "customer_data"},
        )
        assert not invoke(tmp_path, "PreToolUse", **item)
        assert not invoke(tmp_path, event, tool_response="private source", **item)
    raw = next(tmp_path.rglob("code-intel-*.json")).read_text()
    assert not any(s in raw for s in ("first", "second", "customer_data", "private source"))
    state = json.loads(raw)
    assert not state["calls"]
    counts = state["counts"]
    assert counts["serena.attempt"] == 2
    assert counts["serena.returned"] == counts["serena.failed"] == 1
    assert sum(counts.get("serena." + k, 0) for k in ("le250ms", "le2s", "over2s")) == 2


def test_distinct_questions_are_not_cooled_down_together(tmp_path):
    assert invoke(tmp_path, prompt="Blast radius of first_job?")
    assert invoke(tmp_path, prompt="Blast radius of second_job?")
    assert not invoke(tmp_path, prompt="Blast  radius of second_job?")
    assert invoke(tmp_path, prompt="Who calls Router.start?")
    assert invoke(tmp_path, prompt="Who calls Router.stop?")
    assert not invoke(tmp_path, prompt="Who calls Router.stop?")
    assert invoke(
        tmp_path,
        "PostToolUse",
        tool_name="Read",
        tool_response={"file": {"content": "stop()", "filePath": "a.py", "startLine": 1}},
    )


@pytest.mark.parametrize("role", ["unrelated", None])
def test_other_agents_get_no_routing_or_state(tmp_path, role):
    args = dict(agent_id="other", agent_type=role)
    assert not invoke(
        tmp_path, "PreToolUse", tool_name="Grep", tool_input={"pattern": "do_work"}, **args
    )
    assert not invoke(
        tmp_path,
        "PostToolUse",
        tool_name="Read",
        tool_response={"file": {"filePath": "app.py", "content": "do_work()", "startLine": 1}},
        **args,
    )
    assert not invoke(
        tmp_path, "PreToolUse", tool_name="mcp__ripwire__explore", tool_use_id="first", **args
    )
    assert not (tmp_path / ".genesis").exists()


def test_ignore_unusable_evidence_and_tool_absence(tmp_path):
    assert not invoke(
        tmp_path,
        "PreToolUse",
        tool_name="Grep",
        tool_input={"path": "doc.md", "pattern": "some_symbol"},
    )
    assert invoke(
        tmp_path,
        "PreToolUse",
        tool_name="Grep",
        tool_input={"path": "src", "pattern": "some_symbol"},
    )
    for text in ("invalid !", "some_symbol()" + " " * 65537, "different_name()"):
        assert not invoke(
            tmp_path,
            "PostToolUse",
            tool_name="Read",
            tool_response={"file": {"content": text, "filePath": "app.py", "startLine": 12}},
        )
    hint = invoke(
        tmp_path,
        "PostToolUse",
        tool_name="Read",
        tool_response={
            "file": {"content": "\nsome_symbol()", "filePath": "app.py", "startLine": 12}
        },
    )
    assert "line 13" in hint


def test_legacy_reminder_suppressed_only_for_pilot(tmp_path):
    for enabled, dispatched in [("1", ""), ("0", ""), ("1", "1")]:
        out = subprocess.run(
            ["bash", tmp_path / ".claude/hooks/cbm-discovery-gate.sh"],
            input=json.dumps({"tool_name": "Read", "tool_input": {"file_path": "app.py"}}),
            env=dict(
                os.environ,
                HOME=str(tmp_path),
                GENESIS_CODE_INTEL_PILOT=enabled,
                GENESIS_CC_SESSION=dispatched,
                GENESIS_BUILDER_KEY="",
            ),
            check=True,
            text=True,
            capture_output=True,
            timeout=5,
        )
        assert bool(out.stdout) == (enabled == "0" or dispatched == "1")


@pytest.mark.parametrize("role", ["unrelated", None, "Explore", "genesis-codebase-mapper"])
def test_original_subagent_reminder_scope(tmp_path, role):
    result = subprocess.run(
        ["bash", tmp_path / ".claude/hooks/cbm-discovery-gate.sh"],
        input=json.dumps(
            {
                "agent_id": "one",
                "agent_type": role,
                "tool_name": "Read",
                "tool_input": {"file_path": "app.py"},
            }
        ),
        env=dict(
            os.environ,
            HOME=str(tmp_path),
            GENESIS_CODE_INTEL_PILOT="1",
            GENESIS_CC_SESSION="",
            GENESIS_BUILDER_KEY="",
        ),
        capture_output=True,
        text=True,
        check=True,
        timeout=5,
    )
    assert bool(result.stdout) == (role in ("unrelated", None))


def test_truncated_pilot_state_recovers(tmp_path):
    assert invoke(tmp_path, prompt="Who calls do_work?")
    state = next(tmp_path.rglob("code-intel-*.json"))
    state.write_text('{"counts":')
    assert invoke(tmp_path, prompt="Who calls do_work?")
    assert json.loads(state.read_text())["counts"]["suggested.references"] == 1


@pytest.mark.parametrize(
    ("deployed", "python_kind", "expected_reminder"),
    [
        (False, "file", True),
        (True, "missing", True),
        (True, "directory", True),
        (True, "file", False),
    ],
)
def test_linked_pilot_keeps_reminder_until_canonical_launcher_can_run(
    tmp_path, deployed, python_kind, expected_reminder
):
    main = tmp_path / "main"
    main.mkdir()
    subprocess.run(["git", "init", "-q", str(main)], check=True)
    (main / "fixture").touch()
    subprocess.run(["git", "-C", str(main), "add", "fixture"], check=True)
    subprocess.run(
        ["git", "-C", str(main), "-c", "user.name=fixture",
         "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture"],
        check=True,
    )
    linked = tmp_path / "linked"
    subprocess.run(["git", "-C", str(main), "worktree", "add", "-q", "--detach", str(linked)],
                   check=True)
    for root in (main, linked):
        hooks = root / ".claude/hooks"
        hooks.mkdir(parents=True)
        shutil.copy(ROOT / ".claude/hooks/genesis-hook", hooks)
        python_hooks = root / "scripts/hooks"
        python_hooks.mkdir(parents=True)
        if root == linked or deployed:
            (python_hooks / "code_intel_pilot.py").write_text("raise SystemExit(52)\n")
    if python_kind != "missing":
        python = main / ".venv/bin/python"
        python.parent.mkdir(parents=True)
        if python_kind == "directory":
            python.mkdir()
        else:
            python.symlink_to(sys.executable)
    gate = linked / ".claude/hooks/cbm-discovery-gate.sh"
    shutil.copy(ROOT / ".claude/hooks/cbm-discovery-gate.sh", gate)
    env = dict(os.environ, HOME=str(tmp_path), GENESIS_CODE_INTEL_PILOT="1",
               GENESIS_CC_SESSION="", GENESIS_BUILDER_KEY="", GENESIS_HOOK_DEV_LOCAL="")
    payload = json.dumps({"tool_name": "Read", "tool_input": {"file_path": "app.py"}})
    result = subprocess.run(["bash", str(gate)], cwd=linked, env=env, input=payload,
                            capture_output=True, text=True, check=True, timeout=5)
    assert bool(result.stdout) == expected_reminder
    assert not result.stderr
    if deployed and python_kind == "file":
        # The readiness branch must leave normal execution untouched. If it ran
        # the hook itself, the fixture's nonzero exit would keep the reminder.
        ordinary = subprocess.run([str(gate.with_name("genesis-hook")),
                                   "hooks/code_intel_pilot.py"], cwd=linked, env=env,
                                  capture_output=True, timeout=5)
        assert ordinary.returncode == 52
