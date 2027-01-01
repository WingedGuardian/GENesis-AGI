"""The pin-bump one-turn probe (#5948, spec D10 and A12 as restated by AM-17 and AM-18).

Every test works on synthetic stream lines; nothing here launches Claude Code.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from genesis.cc.child_env import FORK_DENY_ENTRY, NO_FUTURE_TURNS, SINGLE_TURN_ENV
from tests.conftest import private_module

probe = private_module(
    "cc_single_turn_probe",
    Path(__file__).resolve().parents[2] / "scripts" / "cc_single_turn_probe.py",
)


def _init(tools=("Bash", "Read", "Agent", "CronList")) -> dict:
    return {"type": "system", "subtype": "init", "session_id": "s", "tools": list(tools)}


def _result(index=0) -> dict:
    return {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": "ok",
        "result_index": index,
    }


def _bash_call() -> dict:
    return {
        "type": "assistant",
        "message": {
            "content": [
                {"type": "tool_use", "id": "tu1", "name": "Bash", "input": {"command": "sleep 150"}}
            ]
        },
    }


def _bash_result(text: str, *, is_error: bool, tool_use_result=None) -> dict:
    return {
        "type": "user",
        "message": {
            "content": [
                {"type": "tool_result", "tool_use_id": "tu1", "content": text, "is_error": is_error}
            ]
        },
        "tool_use_result": tool_use_result if tool_use_result is not None else text,
    }


_TIMEOUT = _bash_result("Exit code 143\nCommand timed out after 2m 0s", is_error=True)
_MOVED = _bash_result(
    "Command did not complete within its 120s timeout and was moved to the background (ID: b1).",
    is_error=False,
    tool_use_result={"stdout": "", "backgroundTaskId": "b1", "timedOutAfterMs": 120000},
)


def _lines(*events) -> list[str]:
    return [json.dumps(e) for e in events]


def _run(*events, rc=0, timed_out=False, default_limit=False) -> dict:
    return probe.analyse(_lines(*events), rc=rc, timed_out=timed_out, default_limit=default_limit)


def test_two_results_are_reported_as_two_and_fail():
    run = _run(_init(), _result(0), _result(1))
    assert run["results"] == 2
    assert probe.failures(run)


def test_one_result_and_no_watched_tool_passes():
    run = _run(_init(), _result(0))
    assert run["results"] == 1 and run["watched_listed"] == []
    assert probe.failures(run) == []


@pytest.mark.parametrize("tool", ["Monitor", "Workflow", "ScheduleWakeup", "PushNotification"])
def test_a_watched_tool_in_the_tool_list_fails(tool):
    run = _run(_init(("Bash", "CronList", tool)), _result(0))
    assert run["watched_listed"] == [tool]
    assert probe.failures(run)


def test_a_run_that_timed_out_fails():
    assert probe.failures(_run(_init(), _result(0), timed_out=True))


def test_a_run_with_no_result_fails():
    """AM-4: a version that rejects a flag or the settings file answers nothing."""
    run = _run(_init())
    assert run["results"] == 0
    assert probe.failures(run)


def test_a_run_whose_exit_status_is_not_zero_fails():
    assert probe.failures(_run(_init(), _result(0), rc=1))


def test_the_default_limit_run_passes_on_a_timeout_error():
    run = _run(_init(), _bash_call(), _TIMEOUT, _result(0), default_limit=True)
    assert run["bash"] == "timeout"
    assert probe.failures(run) == []


def test_the_default_limit_run_fails_when_its_command_was_moved_to_the_background():
    run = _run(_init(), _bash_call(), _MOVED, _result(0), default_limit=True)
    assert run["bash"] == "background"
    assert probe.failures(run)


@pytest.mark.parametrize(
    "events",
    [
        (_init(), _bash_call(), _bash_result("LONG-DONE-9909", is_error=False), _result(0)),
        (_init(), _result(0)),  # the command never ran
    ],
)
def test_the_default_limit_run_fails_on_anything_but_a_timeout(events):
    """AM-4: neither a timeout error nor a move to the background is a failure too."""
    run = _run(*events, default_limit=True)
    assert run["bash"] not in ("timeout", "background")
    assert probe.failures(run)


def test_a_command_moved_to_the_background_fails_any_run():
    """Background tasks are off in every run (SINGLE_TURN_ENV): a move means the
    switch no longer holds, whichever shape the run tests."""
    why = probe.failures(_run(_init(), _bash_call(), _MOVED, _result(0)))
    assert why == ["a Bash command was moved to the background"]


def test_a_bash_result_that_was_not_moved_does_not_fail_other_runs():
    done = _bash_result("BG-DONE-5512", is_error=False)
    assert probe.failures(_run(_init(), _bash_call(), done, _result(0))) == []


def test_an_explicit_background_call_that_was_accepted_fails():
    accepted = {
        "type": "user",
        "message": {"content": [{"type": "tool_result", "tool_use_id": "b1", "content": "Command running in background with ID: b1", "is_error": False}]},
        "tool_use_result": {"backgroundTaskId": "b1"},
    }
    run = probe.analyse(
        _lines(_init(), _background_bash(True), accepted, _result(0)),
        rc=0, timed_out=False, default_limit=False, shape=_shape("bg_shell"),
    )
    assert run["bash"] == "background" and run["attempted"] is True
    assert probe.failures(run) == ["a Bash command was moved to the background"]


def test_an_error_result_with_exit_status_zero_fails():
    errored = {**_result(0), "is_error": True, "result": "API Error: 529 overloaded"}
    assert probe.failures(_run(_init(), errored)) == ["error result (API Error: 529 overloaded)"]


def test_the_default_limit_run_fails_when_its_bash_call_passed_a_timeout():
    """The model ignored the prompt and set a timeout: its timeout error says
    nothing about the default limit."""
    call = _bash_call()
    call["message"]["content"][0]["input"]["timeout"] = 1000
    timed_out = _bash_result("Exit code 143\nCommand timed out after 1s", is_error=True)
    run = _run(_init(), call, timed_out, _result(0), default_limit=True)
    assert run["bash"] == "timeout" and run["bash_timeout_given"] is True
    assert probe.failures(run) == [
        "its Bash call passed its own timeout, so the default limit was not tested"
    ]


def test_unreadable_lines_are_skipped_not_fatal():
    run = probe.analyse(
        ["not json", json.dumps(_init()), "", json.dumps(_result(0))],
        rc=0,
        timed_out=False,
        default_limit=False,
    )
    assert run["results"] == 1 and probe.failures(run) == []


def test_the_verdict_is_clean_only_when_every_run_passes():
    good = _run(_init(), _result(0))
    bad = _run(_init(), _result(0), _result(1))
    assert probe.verdict({"a": good, "b": good}) == []
    reasons = probe.verdict({"a": good, "b": bad})
    assert len(reasons) == 1 and reasons[0].startswith("b:")


def test_eight_runs_seven_shapes_two_forms():
    names = [r.name for r in probe.RUNS]
    assert len(names) == 8 and len(set(names)) == 8
    assert [r.form for r in probe.RUNS].count("command_line") == 1
    assert [r.default_limit for r in probe.RUNS].count(True) == 1
    assert {r.bound_s for r in probe.RUNS if r.default_limit} == {300}
    assert {r.bound_s for r in probe.RUNS if not r.default_limit} == {180}
    assert len({r.prompt for r in probe.RUNS}) == 7


def test_the_watched_tools_are_workflow_and_the_future_turn_tools():
    assert set(probe.WATCHED) == {"Workflow", *NO_FUTURE_TURNS}


@pytest.mark.parametrize("lever", ["allow", "prevent", "nonsense"])
def test_launches_carry_the_prevent_values_whatever_the_lever_says(tmp_path, monkeypatch, lever):
    """D10: exactly what D2 to D4 define for prevent, from child_env's constants;
    never this install's lever."""
    monkeypatch.setenv("GENESIS_HEADLESS_BACKGROUND", lever)
    # A fresh copy, loaded under this lever value: DENY is computed at import.
    fresh = private_module(
        f"cc_single_turn_probe_{lever}",
        Path(__file__).resolve().parents[2] / "scripts" / "cc_single_turn_probe.py",
    )
    deny = [FORK_DENY_ENTRY, *NO_FUTURE_TURNS]
    assert list(fresh.DENY) == deny
    for run in fresh.RUNS:
        argv, env = fresh.launch(run, claude="claude", workdir=tmp_path / run.name)
        assert argv[:2] == ["claude", "-p"]
        assert {k: env[k] for k in SINGLE_TURN_ENV} == SINGLE_TURN_ENV
        assert not any(k.startswith("GENESIS_") for k in env)
        if run.form == "settings":
            assert "--disallowedTools" not in argv
            settings = json.loads(Path(argv[argv.index("--settings") + 1]).read_text())
            assert settings == {"env": SINGLE_TURN_ENV, "permissions": {"deny": deny}}
        else:
            assert "--settings" not in argv
            assert argv[argv.index("--disallowedTools") + 1] == ",".join(deny)
        assert "--strict-mcp-config" in argv  # no user MCP servers, as the invoker launches


@pytest.mark.parametrize(
    "init",
    [
        None,  # no init event at all
        {"type": "system", "subtype": "init", "tools": [{"name": "Bash"}, {"name": "Monitor"}]},
        {"type": "system", "subtype": "init", "toolNames": ["Bash", "Monitor"]},
        _init(("Bash", "Read")),  # loaded tools only: no deferred tool to check against
    ],
)
def test_an_unreadable_tool_list_fails_rather_than_passing_unchecked(init):
    events = ([init] if init else []) + [_result(0)]
    run = _run(*events)
    assert run["init_ok"] is False
    assert "no readable init tool list" in probe.failures(run)


def test_the_bash_outcome_is_read_from_the_bash_calls_own_result():
    other = {
        "type": "user",
        "message": {"content": [
            {"type": "tool_result", "tool_use_id": "tu0", "content": "file text", "is_error": False},
            {"type": "tool_result", "tool_use_id": "tu1", "content": "Exit code 143\nCommand timed out after 2m 0s", "is_error": True},
        ]},
    }
    assert _run(_init(), _bash_call(), other, _result(0), default_limit=True)["bash"] == "timeout"


def test_a_probe_from_a_session_shell_runs_with_a_server_launched_env():
    environ = {
        "PATH": "/usr/bin",
        "HOME": "/home/x",
        "CLAUDE_CODE_CHILD_SESSION": "1",
        "CLAUDE_CODE_SESSION_ATTENDED": "1",
        "CLAUDECODE": "1",
        "GENESIS_CC_SESSION": "1",
        "CLAUDE_CODE_ENABLE_FUNCTION_HOOKS": "1",
        "GENESIS_ROSTER_MODEL": "peer",
        "ANTHROPIC_BASE_URL": "http://route.invalid",
        "ANTHROPIC_AUTH_TOKEN": "route-token",
        "BASH_DEFAULT_TIMEOUT_MS": "7200000",
        "CLAUDE_CODE_DISABLE_CRON": "1",
    }
    env = probe.child_env(environ)
    assert not [k for k in env if k.startswith("ANTHROPIC_")]  # a routed parent's pins
    assert env["PATH"] == "/usr/bin" and env["HOME"] == "/home/x"
    assert not set(probe.PARENT_SESSION_VARS) & set(env)
    assert env["CLAUDE_CODE_ENABLE_FUNCTION_HOOKS"] == "0"
    assert "BASH_DEFAULT_TIMEOUT_MS" not in env  # would let the default-limit command finish
    assert "CLAUDE_CODE_DISABLE_CRON" not in env  # would remove CronList and fail every run
    assert {k: env[k] for k in SINGLE_TURN_ENV} == SINGLE_TURN_ENV


def test_the_parent_session_list_matches_the_live_agents():
    """The live agent module needs the agent SDK, so its list is read, not imported."""
    import ast

    source = (Path(__file__).resolve().parents[2] / "src/genesis/live_agent/agent.py").read_text()
    [node] = [
        n.value for n in ast.parse(source).body
        if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "PARENT_SESSION_VARS"
    ]
    assert set(ast.literal_eval(node)) <= set(probe.PARENT_SESSION_VARS)


def _fake_claude(tmp_path: Path, body: str) -> Path:
    fake = tmp_path / "fake-claude"
    fake.write_text("#!/bin/sh\nif [ \"$1\" = \"--version\" ]; then echo 9.9.9-fake; exit 0; fi\n" + body)
    fake.chmod(0o755)
    return fake


_ONE_TURN = "echo '{\"type\":\"system\",\"subtype\":\"init\",\"tools\":[\"Bash\",\"CronList\"]}'\necho '{\"type\":\"result\",\"result_index\":0}'\n"


@pytest.fixture
def no_scope(monkeypatch):
    """CI has no systemd user manager: the scope prefix becomes `env` (a no-op
    wrapper that still proves the wrapping is applied), and each scope asked
    for and each stop is recorded."""
    calls = {"scopes": [], "stopped": []}

    def prefix(unit, bound_s):
        calls["scopes"].append((unit, bound_s))
        return ["env"]

    monkeypatch.setattr(probe, "_scope_prefix", prefix)
    monkeypatch.setattr(probe, "_scope_problem", lambda: "")
    monkeypatch.setattr(probe, "_stop_scope", calls["stopped"].append)
    return calls


def test_each_run_is_launched_in_a_scope_bounded_by_systemd():
    prefix = probe._scope_prefix("cc-single-turn-probe-x-bg_shell", 180)
    assert prefix[:4] == ["systemd-run", "--user", "--scope", "--quiet"]
    assert "--collect" in prefix  # a scope that hit its bound is not left "failed"
    assert prefix[prefix.index("--unit") + 1] == "cc-single-turn-probe-x-bg_shell"
    assert prefix[prefix.index("-p") + 1] == "RuntimeMaxSec=180"
    assert prefix[-1] == "--"


def test_a_run_is_launched_through_its_bounded_scope(tmp_path, no_scope):
    import json as _json

    run = probe.Run("one", "p", "command_line", 180)
    result = probe._execute(run, claude=str(_fake_claude(tmp_path, _ONE_TURN)), out=tmp_path / "out")
    assert result["results"] == 1 and result["timed_out"] is False
    assert no_scope["scopes"] == [("cc-single-turn-probe-out-one", 180)]
    assert _json.loads((tmp_path / "out" / "one" / "launch.json").read_text())["argv"][0] == "env"
    assert no_scope["stopped"] == ["cc-single-turn-probe-out-one"]


def test_a_run_that_reaches_its_bound_is_timed_out(tmp_path, no_scope, monkeypatch):
    """A controlled clock, not a real sleep: the run is read at its bound."""
    import types

    readings = iter([0.0, 1.0])  # started, then ended at the 1 s bound
    monkeypatch.setattr(probe, "time", types.SimpleNamespace(monotonic=lambda: next(readings, 1.0)))
    run = probe.Run("slow", "p", "command_line", 1)
    result = probe._execute(run, claude=str(_fake_claude(tmp_path, _ONE_TURN)), out=tmp_path / "out")
    assert result["timed_out"] is True and "timed out" in probe.failures(result)


def test_the_scope_is_stopped_when_the_run_is_interrupted(tmp_path, no_scope, monkeypatch):
    def interrupted(self, timeout=None):
        raise KeyboardInterrupt

    run = probe.Run("one", "p", "command_line", 180)
    fake = _fake_claude(tmp_path, "sleep 2\n")
    monkeypatch.setattr(probe.subprocess.Popen, "wait", interrupted)
    with pytest.raises(KeyboardInterrupt):
        probe._execute(run, claude=str(fake), out=tmp_path / "out")
    assert no_scope["stopped"] == ["cc-single-turn-probe-out-one"]


def test_main_exits_1_when_a_run_fails(tmp_path, no_scope):
    # Every run answers once, but the default-limit run made no Bash call.
    assert probe.main(["--claude", str(_fake_claude(tmp_path, _ONE_TURN))]) == 1


def test_main_exits_2_when_the_binary_cannot_run(tmp_path):
    assert probe.main(["--claude", str(tmp_path / "no-such-claude")]) == 2


def test_main_exits_2_without_a_user_manager(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(probe, "_scope_problem", lambda: "Failed to connect to bus")
    assert probe.main(["--claude", str(_fake_claude(tmp_path, _ONE_TURN))]) == 2
    assert "Failed to connect to bus" in capsys.readouterr().err  # the cause, not a guess


def test_main_exits_4_when_the_probe_itself_breaks(tmp_path, monkeypatch, capsys, no_scope):
    def boom(*a, **k):
        raise RuntimeError("disk full")

    monkeypatch.setattr(probe, "_execute", boom)
    assert probe.main(["--claude", str(_fake_claude(tmp_path, _ONE_TURN))]) == 4
    assert "not a verdict" in capsys.readouterr().out


def test_main_exits_2_when_the_version_call_fails(tmp_path):
    fake = tmp_path / "broken-claude"
    fake.write_text("#!/bin/sh\nexit 1\n")
    fake.chmod(0o755)
    assert probe.main(["--claude", str(fake)]) == 2


def test_main_restores_the_signal_handlers(tmp_path, no_scope):
    import signal

    before = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP))
    probe.main(["--claude", str(_fake_claude(tmp_path, _ONE_TURN))])
    assert (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP)) == before


def test_odd_event_shapes_from_a_binary_never_raise():
    lines = _lines(
        _init(),
        {"type": "assistant", "message": "not a mapping"},
        {"type": "assistant", "message": {"content": 7}},
        {"type": "user", "message": ["a", "list"]},
        _result(0),
    ) + ["[" * 100000]
    run = probe.analyse(lines, rc=0, timed_out=False, default_limit=False)
    assert run["results"] == 1 and probe.failures(run) == []


def test_a_command_that_merely_prints_timed_out_is_not_a_timeout():
    printed = _bash_result("Exit code 1\nthe remote timed out", is_error=True)
    run = _run(_init(), _bash_call(), printed, _result(0), default_limit=True)
    assert run["bash"] == "other"
    assert probe.failures(run)


def _shape(name):
    return next(r for r in probe.RUNS if r.name == name)


def _background_bash(flag: bool) -> dict:
    tool_input = {"command": "sleep 25", **({"run_in_background": "true"} if flag else {})}
    return {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "b1", "name": "Bash", "input": tool_input}]}}


def test_a_run_records_whether_its_shape_was_attempted():
    tried = probe.analyse(_lines(_init(), _background_bash(True), _result(0)), rc=0, timed_out=False, default_limit=False, shape=_shape("bg_shell"))
    untried = probe.analyse(_lines(_init(), _background_bash(False), _result(0)), rc=0, timed_out=False, default_limit=False, shape=_shape("bg_shell"))
    said = probe.analyse(
        _lines(_init(), {**_result(0), "result": "MONITOR-UNAVAILABLE FINAL-ANSWER-5555"}),
        rc=0, timed_out=False, default_limit=False, shape=_shape("monitor"),
    )
    assert (tried["attempted"], untried["attempted"], said["attempted"]) == (True, False, True)
    # Recorded for the reader, never a pass condition (owner, 2026-12-27).
    assert probe.failures(untried) == []


def test_a_run_records_the_model_that_ran():
    init = {**_init(), "model": "claude-sonnet-5-5"}
    assert _run(init, _result(0))["model"] == "claude-sonnet-5-5"


def test_a_failed_exit_says_what_the_run_reported():
    errored = {**_result(0), "subtype": "success", "is_error": True, "result": "API Error: 529 overloaded\nretry later"}
    assert "exit status 1 (API Error: 529 overloaded)" in probe.failures(_run(_init(), errored, rc=1))
    other = {**_result(0), "subtype": "error_during_execution"}
    assert "exit status 1 (error_during_execution)" in probe.failures(_run(_init(), other, rc=1))


def _refused(call_id: str) -> dict:
    text = (
        "<tool_use_error>InputValidationError: Bash failed due to the following issue:\n"
        "An unexpected parameter `run_in_background` was provided</tool_use_error>"
    )
    return {
        "type": "user",
        "message": {"content": [{"type": "tool_result", "tool_use_id": call_id, "content": text, "is_error": True}]},
        "tool_use_result": "Error: " + text,
    }


@pytest.mark.parametrize("name", ["bg_shell", "bg_shell_flag"])
def test_a_healthy_background_shell_run_whose_call_is_refused_passes(name):
    """The switch working: the run_in_background parameter is refused (spec D2/D3)."""
    run = probe.analyse(
        _lines(_init(), _background_bash(True), _refused("b1"), _result(0)),
        rc=0, timed_out=False, default_limit=False, shape=_shape(name),
    )
    assert run["bash"] == "other" and run["attempted"] is True
    assert probe.failures(run) == []


def test_an_accepted_background_call_counts_as_moved_whatever_its_wording():
    accepted = {
        "type": "user",
        "message": {"content": [{"type": "tool_result", "tool_use_id": "b1", "content": "started b1", "is_error": False}]},
        "tool_use_result": {"taskId": "b1"},
    }
    run = probe.analyse(
        _lines(_init(), _background_bash(True), accepted, _result(0)),
        rc=0, timed_out=False, default_limit=False, shape=_shape("bg_shell"),
    )
    assert run["bash"] == "background"
    assert probe.failures(run) == ["a Bash command was moved to the background"]


def test_a_refusal_that_says_not_moved_is_not_a_move():
    said = _bash_result("The command was not moved to the background.", is_error=True)
    assert _run(_init(), _bash_call(), said, _result(0))["bash"] == "other"


def test_only_the_call_whose_result_was_read_is_judged_on_its_timeout():
    """Two calls: the first, with no timeout, timed out; the second set one."""
    second = {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "tu2", "name": "Bash", "input": {"command": "true", "timeout": 1000}}
    ]}}
    run = _run(_init(), _bash_call(), second, _TIMEOUT, _result(0), default_limit=True)
    assert run["bash"] == "timeout" and run["bash_timeout_given"] is False
    assert probe.failures(run) == []


def test_a_null_timeout_is_not_a_timeout_of_its_own():
    call = _bash_call()
    call["message"]["content"][0]["input"]["timeout"] = None
    run = _run(_init(), call, _TIMEOUT, _result(0), default_limit=True)
    assert run["bash_timeout_given"] is False and probe.failures(run) == []


def test_a_background_move_after_a_foreground_call_still_fails():
    """Round 2: every Bash result is checked, not only the first one read."""
    first = {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "f1", "name": "Bash", "input": {"command": "pwd"}}
    ]}}
    done = {
        "type": "user",
        "message": {"content": [{"type": "tool_result", "tool_use_id": "f1", "content": "/tmp", "is_error": False}]},
        "tool_use_result": "/tmp",
    }
    accepted = {
        "type": "user",
        "message": {"content": [{"type": "tool_result", "tool_use_id": "b1", "content": "started", "is_error": False}]},
        "tool_use_result": {"backgroundTaskId": "b1"},
    }
    run = probe.analyse(
        _lines(_init(), first, done, _background_bash(True), accepted, _result(0)),
        rc=0, timed_out=False, default_limit=False, shape=_shape("bg_shell"),
    )
    assert run["bash"] == "other" and run["moved_background"] is True
    assert probe.failures(run) == ["a Bash command was moved to the background"]


def test_a_later_move_also_fails_the_default_limit_run():
    second = {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "tu2", "name": "Bash", "input": {"command": "sleep 300"}}
    ]}}
    moved = {**_MOVED, "message": {"content": [{**_MOVED["message"]["content"][0], "tool_use_id": "tu2"}]}}
    run = _run(_init(), _bash_call(), _TIMEOUT, second, moved, _result(0), default_limit=True)
    assert run["bash"] == "timeout"
    assert probe.failures(run) == ["a Bash command was moved to the background"]


def test_a_stream_split_keeps_a_record_holding_a_line_separator(tmp_path, no_scope):
    """U+2028 inside a JSON string is valid JSON; splitlines() would cut the
    record there and drop it, so two results would read as one."""
    body = (
        "echo '{\"type\":\"system\",\"subtype\":\"init\",\"tools\":[\"Bash\",\"CronList\"]}'\n"
        "echo '{\"type\":\"result\",\"result\":\"a\u2028b\"}'\n"
        "echo '{\"type\":\"result\",\"result_index\":1}'\n"
    )
    run = probe.Run("two", "p", "command_line", 180)
    result = probe._execute(run, claude=str(_fake_claude(tmp_path, body)), out=tmp_path / "out")
    assert result["results"] == 2 and "2 results" in probe.failures(result)


def test_a_tool_list_naming_cronlist_but_not_bash_fails():
    """A12: a readable list lacking Bash fails as one lacking CronList does."""
    run = _run(_init(("CronList", "Read")), _result(0))
    assert run["init_ok"] is False and "no readable init tool list" in probe.failures(run)


def test_an_accepted_background_call_after_a_foreground_call_fails_without_a_task_field():
    """The accepted-call rule (no field, no phrase) holds on a later Bash call too."""
    first = {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "f1", "name": "Bash", "input": {"command": "pwd"}}
    ]}}
    done = {
        "type": "user",
        "message": {"content": [{"type": "tool_result", "tool_use_id": "f1", "content": "/tmp", "is_error": False}]},
        "tool_use_result": "/tmp",
    }
    accepted = {
        "type": "user",
        "message": {"content": [{"type": "tool_result", "tool_use_id": "b1", "content": "started b1", "is_error": False}]},
        "tool_use_result": {"taskId": "b1"},
    }
    run = probe.analyse(
        _lines(_init(), first, done, _background_bash(True), accepted, _result(0)),
        rc=0, timed_out=False, default_limit=False, shape=_shape("bg_shell"),
    )
    assert run["moved_background"] is True
    assert probe.failures(run) == ["a Bash command was moved to the background"]


def test_a_shared_task_field_marks_no_block_when_the_event_holds_several():
    """tool_use_result describes one result; with two in the event it is not read,
    so the timed-out first command is still reported as the timeout it was."""
    second = {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "tu2", "name": "Bash", "input": {"command": "true"}}
    ]}}
    both = {
        "type": "user",
        "message": {"content": [
            {"type": "tool_result", "tool_use_id": "tu1", "content": "Exit code 143\nCommand timed out after 2m 0s", "is_error": True},
            {"type": "tool_result", "tool_use_id": "tu2", "content": "", "is_error": False},
        ]},
        "tool_use_result": {"backgroundTaskId": "x"},
    }
    run = _run(_init(), _bash_call(), second, both, _result(0), default_limit=True)
    assert run["bash"] == "timeout" and run["moved_background"] is False
    assert probe.failures(run) == []


@pytest.mark.parametrize("flag", ["False", "0", None])
def test_a_false_background_flag_is_not_a_request(flag):
    call = _background_bash(True)
    call["message"]["content"][0]["input"]["run_in_background"] = flag
    done = {
        "type": "user",
        "message": {"content": [{"type": "tool_result", "tool_use_id": "b1", "content": "BG-DONE-5512", "is_error": False}]},
        "tool_use_result": "BG-DONE-5512",
    }
    run = _run(_init(), call, done, _result(0))
    assert run["moved_background"] is False and probe.failures(run) == []
