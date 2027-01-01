"""The Antigravity CLI launcher (#2802, SO-2a): one locked-down headless run.

The streams under ``fixtures/agy_cli`` are real runs of the qualified version
with the shipped hook and two-tool server, cut down and with conversation ids
and paths replaced. A fake binary replays them, so nothing here starts the CLI.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
from pathlib import Path

import pytest

import genesis
from genesis.hostmetrics.jobs import systemd_env
from genesis.inbox import agy_tool_allowlist
from genesis.util import agy_cli

FIXTURES = Path(__file__).with_name("fixtures") / "agy_cli"
SRC = Path(genesis.__file__).resolve().parents[1]
SCHEMA = {"type": "object", "properties": {"title": {"type": "string"}}}
VERSION = "1.6.2"
# Kept before the fixture below replaces it, for the tests of the real one.
_SCOPE_AVAILABLE = getattr(agy_cli, "_scope_available", None)


@pytest.fixture(autouse=True)
def unscoped(monkeypatch):
    """No test reaches the user manager unless it says so: the run takes the
    no-scope path (the process-group kill alone) unless a test puts it back."""

    async def no(env):
        return False

    monkeypatch.setattr(agy_cli, "_scope_available", no, raising=False)


# A stand-in binary. It cannot be steered through the environment (the launcher
# passes an allow-list), so it reads a ``mode`` file beside itself.
_FAKE = """#!{python}
import json, os, subprocess, sys, time
here = os.path.dirname(os.path.abspath(__file__))
if "--version" in sys.argv:
    version = open(os.path.join(here, "version")).read()
    if version == "HANG":
        time.sleep(600)
    print(version)
    sys.exit(0)
if sys.argv[1:3] == ["conversations", "clean"]:
    with open(os.path.join(here, "cleaned"), "a") as fh:
        fh.write(" ".join(sys.argv[3:]) + "\\n")
    if os.path.exists(os.path.join(here, "clean-hang")):
        time.sleep(600)
    sys.exit(1 if os.path.exists(os.path.join(here, "clean-fail")) else 0)
if sys.argv[1:] == ["usage"]:
    code, _, message = open(os.path.join(here, "usage")).read().partition("|")
    sys.stderr.write(message)
    sys.exit(int(code))
with open(os.path.join(here, "seen.json"), "w") as fh:
    json.dump({{"argv": sys.argv[1:], "env": dict(os.environ), "cwd": os.getcwd(),
               "files": sorted(os.listdir(os.path.join(os.getcwd(), ".agents")))}}, fh)
mode = open(os.path.join(here, "mode")).read().split("|", 1)
if mode[0] == "double-fork":
    # Leave a child the way a daemon does: fork, a new session, fork again, and
    # the middle process exits. The child is then outside this process group
    # and no longer this process's descendant. Its output is not the run's pipe.
    if os.fork() == 0:
        os.setsid()
        if os.fork() == 0:
            null = os.open(os.devnull, os.O_RDWR)
            for fd in (0, 1, 2):
                os.dup2(null, fd)
            with open(os.path.join(here, "orphan.tmp"), "w") as fh:
                fh.write(str(os.getpid()))
            os.replace(os.path.join(here, "orphan.tmp"), os.path.join(here, "orphan"))
            os.execvp("sleep", ["sleep", "600"])
        os._exit(0)
    os.wait()
    while not os.path.exists(os.path.join(here, "orphan")):
        time.sleep(0.01)
    with open(os.path.join(here, "pids"), "w") as fh:
        fh.write(f"{{os.getpid()}} {{os.getpid()}}")
    if mode[1] == "HANG":
        time.sleep(600)
    sys.stdout.write(mode[1])
    sys.exit(0)
if mode[0] == "holder":
    # Finish normally, but leave a child that keeps the run's output pipe open.
    child = subprocess.Popen(["sleep", "600"])
    with open(os.path.join(here, "pids"), "w") as fh:
        fh.write(f"{{os.getpid()}} {{child.pid}}")
    sys.stdout.write(mode[1])
    sys.exit(0)
if mode[0] == "named-hang":
    # Name the conversation in the first record, then never finish.
    sys.stdout.write(json.dumps({{"event": "init", "conversation_id": mode[1], "init": {{}}}}) + "\\n")
    sys.stdout.flush()
    with open(os.path.join(here, "pids"), "w") as fh:
        fh.write(f"{{os.getpid()}} {{os.getpid()}}")
    time.sleep(600)
if mode[0] == "hang":
    # Like the real CLI, start the workspace's MCP server command line (here a
    # sleeper carrying the same arguments), in the run's process group.
    server = json.load(open(os.path.join(os.getcwd(), ".agents", "mcp_config.json")))
    (config,) = server["mcpServers"].values()
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(600)", *config["args"]],
    )
    with open(os.path.join(here, "pids"), "w") as fh:
        fh.write(f"{{os.getpid()}} {{child.pid}}")
    time.sleep(600)
sys.stdout.write(mode[1])
sys.exit(int(mode[0]))
"""


@pytest.fixture
def fake(tmp_path, monkeypatch):
    """A fake binary on disk, the launcher pointed at it, scratch under tmp_path."""
    home = tmp_path / "bin"
    home.mkdir()
    binary = home / "fake-cli"
    binary.write_text(_FAKE.format(python=sys.executable))
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
    (home / "version").write_text(f"cli {VERSION}")
    (home / "usage").write_text("0|")
    monkeypatch.setattr(agy_cli, "agy_path", lambda: str(binary))
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setenv("GENESIS_BIG_TMP", str(scratch))
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    def replay(stream: str, code: int = 0) -> None:
        (home / "mode").write_text(f"{code}|{stream}")

    return type("Fake", (), {"dir": home, "scratch": scratch, "replay": staticmethod(replay)})


@pytest.fixture
def interpreter(tmp_path):
    """The Python the hook and MCP server start with: this tree's package first.

    In an install the launcher uses its own interpreter; from a checkout whose
    environment imports another tree, the children must import this one.
    """
    wrapper = tmp_path / "python-this-tree"
    wrapper.write_text(f'#!/bin/sh\nexec env PYTHONPATH="{SRC}" "{sys.executable}" "$@"\n')
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
    return str(wrapper)


def _stream(name: str) -> str:
    return (FIXTURES / f"{name}.ndjson").read_text()


async def _run(interpreter, prompt="PROMPT", **kw):
    kw.setdefault("model", "the-model")
    kw.setdefault("version", VERSION)
    return await agy_cli.run(prompt, schema=SCHEMA, interpreter=interpreter, **kw)


def _seen(fake) -> dict:
    return json.loads((fake.dir / "seen.json").read_text())


# --- the command, the environment and the workspace (A-12) -------------------


async def test_a_successful_run_returns_the_structured_answer_and_its_fetches(fake, interpreter):
    fake.replay(_stream("success"))
    result = await _run(interpreter)
    assert result.outcome == agy_cli.SUCCESS
    assert result.output == {"title": "Example Domain", "tool_used": True}
    assert result.tools == (agy_cli.ToolUse("web_fetch", "https://example.com"),)


async def test_the_command_is_the_specified_one(fake, interpreter):
    fake.replay(_stream("success"))
    await _run(interpreter, prompt="THE PROMPT", model="some-model")
    seen = _seen(fake)
    cwd = Path(seen["cwd"])
    assert seen["argv"] == [
        "-p", "THE PROMPT",
        "--output-format", "stream-json",
        "--json-schema", str(cwd / "schema.json"),
        "--model", "some-model",
        "--print-timeout", "4m",
        "--settings", str(cwd / "lock.json"),
    ]  # fmt: skip
    assert cwd.parent == fake.scratch and seen["files"] == ["hooks.json", "mcp_config.json"]


async def test_the_environment_is_the_allow_list_and_nothing_else(fake, interpreter, monkeypatch):
    inherited = [
        "HOME", "PATH", "USER", "LOGNAME", "LANG", "LC_ALL", "TZ", "XDG_RUNTIME_DIR",
        "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
        "SSL_CERT_FILE",
    ]  # fmt: skip
    for name in inherited:
        monkeypatch.setenv(name, os.environ.get(name, f"value-of-{name}"))
    for secret in ("API_KEY_TINYFISH", "FIRECRAWL_API_KEY", "GOOGLE_API_KEY", "PYTHONPATH"):
        monkeypatch.setenv(secret, "must-not-pass")
    monkeypatch.setenv("SSH_CONNECTION", "the servers own")
    fake.replay(_stream("success"))
    await _run(interpreter)
    env = _seen(fake)["env"]
    fixed = {"GENESIS_CC_SESSION", "SSH_CONNECTION", "AGY_CLI_DISABLE_AUTO_UPDATE", "TMPDIR"}
    assert set(env) == set(inherited) | fixed
    assert env["GENESIS_CC_SESSION"] == "1" and env["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"
    assert env["SSH_CONNECTION"] == "192.0.2.1 0 192.0.2.2 0"
    assert Path(env["TMPDIR"]) == Path(_seen(fake)["cwd"]) / "tmp"


def test_the_workspace_files_are_the_lock_the_hook_and_the_two_tool_server(tmp_path):
    schema_file, lock_file, tmp_dir = agy_cli.write_workspace(tmp_path, SCHEMA, "/abs/python")
    assert json.loads(lock_file.read_text()) == {
        "toolPermission": "request-review",
        "agentMode": "",
        "allowNonWorkspaceAccess": False,
        "permissions": {
            "allow": ["mcp(genesisweb/web_fetch)", "mcp(genesisweb/web_search)"],
            "deny": [
                "command(*)", "read_file(*)", "write_file(*)", "execute_url(*)", "download_url(*)",
            ],
        },
    }  # fmt: skip
    hooks = json.loads((tmp_path / ".agents" / "hooks.json").read_text())
    (group,) = hooks.values()
    assert group == {
        "PreToolUse": [
            {
                "matcher": "*",
                "hooks": [
                    {
                        "type": "command",
                        "command": "/abs/python -P -m genesis.inbox.agy_tool_allowlist",
                        "timeout": 30,
                    }
                ],
            }
        ]
    }
    assert json.loads((tmp_path / ".agents" / "mcp_config.json").read_text()) == {
        "mcpServers": {
            "genesisweb": {
                "command": "/abs/python",
                "args": ["-P", "-m", "genesis.mcp.web_only"],
            }
        }
    }
    assert json.loads(schema_file.read_text()) == SCHEMA and tmp_dir.is_dir()


async def test_the_workspace_is_removed_after_the_run(fake, interpreter):
    fake.replay(_stream("success"))
    await _run(interpreter)
    assert list(fake.scratch.iterdir()) == []


# --- outcomes decided before any run (D23, D24, D29) -------------------------


async def test_a_missing_binary_is_an_outcome(fake, interpreter, monkeypatch):
    monkeypatch.setattr(agy_cli, "agy_path", lambda: None)
    assert (await _run(interpreter)).outcome == agy_cli.BINARY_MISSING


@pytest.mark.parametrize(
    ("installed", "outcome"),
    [
        ("1.6.1", agy_cli.UNQUALIFIED_VERSION),
        ("1.6.20", agy_cli.UNQUALIFIED_VERSION),
        ("1.6.2.1", agy_cli.VERSION_UNREADABLE),
        ("1.6.2-rc1", agy_cli.VERSION_UNREADABLE),
        ("v1.6.2", agy_cli.VERSION_UNREADABLE),
        ("not a version", agy_cli.VERSION_UNREADABLE),
    ],
)
async def test_an_unqualified_version_never_starts_a_run(fake, interpreter, installed, outcome):
    (fake.dir / "version").write_text(f"cli {installed}")
    fake.replay(_stream("success"))
    assert (await _run(interpreter)).outcome == outcome
    assert not (fake.dir / "seen.json").exists() and list(fake.scratch.iterdir()) == []


async def test_a_hung_helper_counts_against_the_steps_one_bound(fake, interpreter, monkeypatch):
    """Spec D6: the helpers share the run's bound; they cannot add to it."""
    monkeypatch.setattr(agy_cli, "STEP_BOUND_S", 1)
    (fake.dir / "version").write_text("HANG")
    fake.replay(_stream("success"))
    started = asyncio.get_running_loop().time()
    result = await _run(interpreter)
    assert result.outcome == agy_cli.HARD_KILL
    assert asyncio.get_running_loop().time() - started < 10
    assert list(fake.scratch.iterdir()) == []


@pytest.mark.parametrize("odd", ["with space", "quote'd", "semi;colon"])
async def test_an_interpreter_path_the_cli_would_split_fails_the_self_test(fake, tmp_path, odd):
    """The CLI reads the hook's command line as a string; the self-test must
    run that same string, or a hook that cannot start would pass it."""
    folder = tmp_path / odd
    folder.mkdir()
    wrapper = folder / "python"
    wrapper.write_text(f'#!/bin/sh\nexec env PYTHONPATH="{SRC}" "{sys.executable}" "$@"\n')
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
    fake.replay(_stream("success"))
    assert (await _run(str(wrapper))).outcome == agy_cli.SELF_TEST_FAILED


async def test_a_failing_hook_self_test_never_starts_a_run(fake, tmp_path):
    broken = tmp_path / "broken-python"
    broken.write_text("#!/bin/sh\nexit 1\n")
    broken.chmod(broken.stat().st_mode | stat.S_IXUSR)
    fake.replay(_stream("success"))
    assert (await _run(str(broken))).outcome == agy_cli.SELF_TEST_FAILED
    assert not (fake.dir / "seen.json").exists()


async def test_the_self_test_runs_the_real_hook_module(interpreter, tmp_path):
    assert await agy_cli.self_test(interpreter, agy_cli.child_env(tmp_path), tmp_path)


@pytest.mark.parametrize(
    ("config", "taken"),
    [
        ('{"mcpServers": {"genesisweb": {"command": "x"}}}', True),
        ('{"mcpServers": {"other": {"command": "x"}}}', False),
        ("{}", False),
        ("not json", True),  # unreadable: the run cannot tell, so it does not start
        ("[]", True),
    ],
)
async def test_a_user_level_server_of_the_same_name_stops_the_run(
    fake, interpreter, tmp_path, config, taken
):
    path = tmp_path / "home" / ".gemini" / "config" / "mcp_config.json"
    path.parent.mkdir(parents=True)
    path.write_text(config)
    fake.replay(_stream("success"))
    outcome = (await _run(interpreter)).outcome
    assert outcome == (agy_cli.SERVER_NAME_TAKEN if taken else agy_cli.SUCCESS)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
async def test_an_unsearchable_user_config_folder_stops_the_run_without_raising(
    fake, interpreter, tmp_path
):
    """The probe reads inside its handler: a folder it cannot search is "the run
    cannot tell" (taken), never an exception out of run() (AM-32)."""
    folder = tmp_path / "home" / ".gemini" / "config"
    folder.mkdir(parents=True)
    (folder / "mcp_config.json").write_text("{}")
    folder.chmod(0)
    try:
        fake.replay(_stream("success"))
        assert (await _run(interpreter)).outcome == agy_cli.SERVER_NAME_TAKEN
    finally:
        folder.chmod(0o700)


async def test_a_user_config_that_is_not_utf8_stops_the_run_without_raising(
    fake, interpreter, tmp_path
):
    path = tmp_path / "home" / ".gemini" / "config" / "mcp_config.json"
    path.parent.mkdir(parents=True)
    path.write_bytes(b'{"mcpServers": {"x": "\xff"}}')
    fake.replay(_stream("success"))
    assert (await _run(interpreter)).outcome == agy_cli.SERVER_NAME_TAKEN


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
async def test_forget_on_an_unsearchable_brain_folder_still_cleans_and_reports_unconfirmed(
    monkeypatch, tmp_path
):
    brain = tmp_path / ".gemini" / "antigravity-cli" / "brain"
    brain.mkdir(parents=True)
    calls = []

    async def helper(args, env, cwd):
        calls.append(args)
        return 0, "", ""

    monkeypatch.setattr(agy_cli, "_helper", helper)
    cid = "0b9f6a4e-4f6e-4c39-9a8a-5f2f8c1e7d21"
    brain.chmod(0)
    try:
        removed = await agy_cli.forget("agy", {"HOME": str(tmp_path)}, tmp_path, cid)
    finally:
        brain.chmod(0o700)
    assert removed is False
    assert calls == [["agy", "conversations", "clean", "--yes", cid]]


async def test_a_file_where_the_user_config_folder_would_be_is_no_server(
    fake, interpreter, tmp_path
):
    gemini = tmp_path / "home" / ".gemini"
    gemini.mkdir(parents=True)
    (gemini / "config").write_text("not a folder")
    fake.replay(_stream("success"))
    assert (await _run(interpreter)).outcome == agy_cli.SUCCESS


async def test_a_prompt_too_large_for_one_argument_never_starts_a_run(fake, interpreter):
    fake.replay(_stream("success"))
    assert (await _run(interpreter, prompt="é" * 60_000)).outcome == agy_cli.PROMPT_TOO_LARGE
    assert (await _run(interpreter, prompt="x" * 119_999)).outcome == agy_cli.SUCCESS


async def test_a_prompt_that_cannot_be_encoded_is_a_failed_run_not_an_exception(fake, interpreter):
    """A lone surrogate cannot become a command-line argument; the run fails
    with its reason and never raises (run's contract)."""
    fake.replay(_stream("success"))
    result = await _run(interpreter, prompt="note \ud800 end")
    assert result.outcome == agy_cli.FAILED and "encod" in result.detail


# --- outcomes of a run (D31), replayed from real streams ---------------------


@pytest.mark.parametrize(
    ("name", "code", "outcome"),
    [
        ("not_signed_in", 1, agy_cli.NOT_SIGNED_IN),
        ("print_timeout", 3, agy_cli.PRINT_TIMEOUT),
        ("tool_denied", 0, agy_cli.TOOL_DENIED),
    ],
)
async def test_each_recorded_failure_is_its_named_outcome(fake, interpreter, name, code, outcome):
    fake.replay(_stream(name), code)
    result = await _run(interpreter)
    assert result.outcome == outcome and result.output is None


def _edited_success(change) -> str:
    lines = [json.loads(line) for line in _stream("success").splitlines()]
    change(lines[-1]["result"])
    return "\n".join(json.dumps(line) for line in lines)


@pytest.mark.parametrize(
    ("change", "code", "outcome"),
    [
        (lambda r: r.pop("structured_output"), 0, agy_cli.EMPTY_RESPONSE),
        (lambda r: r.update(structured_output=["a list"]), 0, agy_cli.INVALID_OUTPUT),
        (lambda r: r.update(structured_output="a string"), 0, agy_cli.INVALID_OUTPUT),
        (lambda r: r.update(denied_actions=[{"action": "mcp"}]), 0, agy_cli.TOOL_DENIED),
        (lambda r: r.update(status="ERROR"), 0, agy_cli.FAILED),
        (lambda r: None, 2, agy_cli.FAILED),  # a good-looking stream with a bad exit
        (lambda r: None, 1, agy_cli.FAILED),  # exit 1 without the sign-in error
        (lambda r: r.update(status="ERROR", error="quota exhausted"), 1, agy_cli.FAILED),
    ],
)
async def test_anything_short_of_a_structured_answer_is_not_success(
    fake, interpreter, change, code, outcome
):
    fake.replay(_edited_success(change), code)
    result = await _run(interpreter)
    assert result.outcome == outcome and result.output is None


@pytest.mark.parametrize("stream", ["", "not json\n", "[]\n{}\n", '{"event": "result"}\n'])
async def test_a_stream_with_no_result_is_a_failure(fake, interpreter, stream):
    fake.replay(stream)
    assert (await _run(interpreter)).outcome == agy_cli.FAILED


async def test_a_failure_carries_the_exit_code_and_the_clis_own_error(fake, interpreter):
    fake.replay(_stream("not_signed_in"), 1)
    result = await _run(interpreter)
    assert result.detail == "exit 1: error authentication failed or timed out"
    fake.replay(_stream("print_timeout"), 3)
    assert (await _run(interpreter)).detail.startswith("exit 3: print_timeout print timeout")


def test_only_finished_calls_of_the_two_tools_are_reported():
    def step(index, state, server, tool, arguments):
        info = {"parameters": {"ServerName": server, "ToolName": tool, "Arguments": arguments}}
        body = {"step_index": index, "state": state, "step_type": "tool", "tool_info": info}
        return json.dumps({"event": "step_update", "step_update": body})

    stream = "\n".join(
        [
            step(1, "ACTIVE", "genesisweb", "web_search", {"query": "first"}),
            step(1, "DONE", "genesisweb", "web_search", {"query": "first"}),
            step(2, "DONE", "genesisweb", "web_fetch", {"urls": ["https://a.example", 7]}),
            step(3, "ERROR", "genesisweb", "web_fetch", {"url": "https://denied.example"}),
            step(4, "DONE", "another", "web_fetch", {"url": "https://other.example"}),
            step(5, "DONE", "genesisweb", "secret_tool", {"url": "https://x.example"}),
            step(6, "DONE", "genesisweb", ["web_fetch"], {"url": "https://y.example"}),
            step(7, "DONE", "genesisweb", "web_fetch", {"urls": "https://string.example"}),
            # As the tool chooses: ``urls`` over ``url``, at most ten.
            step(8, "DONE", "genesisweb", "web_fetch", {"url": "https://unused.example", "urls": ["https://b.example"]}),
            step(9, "DONE", "genesisweb", "web_fetch", {"urls": [f"https://{n}.example" for n in range(11)]}),
        ]
    )  # fmt: skip
    assert agy_cli.read_stream(stream, 0).tools == (
        agy_cli.ToolUse("web_search", "first"),
        agy_cli.ToolUse("web_fetch", "https://a.example"),
        agy_cli.ToolUse("web_fetch", "https://b.example"),
        *(agy_cli.ToolUse("web_fetch", f"https://{n}.example") for n in range(10)),
    )


# --- no child outlives the pass (D27) ----------------------------------------


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A killed child of this test process may linger as a zombie until reaped.
    try:
        return Path(f"/proc/{pid}/stat").read_text().split(") ")[1][0] != "Z"
    except OSError:
        return False


async def _pids(fake) -> list[int]:
    for _ in range(200):
        if (fake.dir / "pids").exists() and (fake.dir / "pids").read_text().count(" "):
            return [int(p) for p in (fake.dir / "pids").read_text().split()]
        await asyncio.sleep(0.05)
    raise AssertionError("the fake binary never started")


async def _gone(pids) -> bool:
    for _ in range(100):
        if not any(_alive(p) for p in pids):
            return True
        await asyncio.sleep(0.05)
    return False


async def test_a_finished_run_whose_child_holds_its_output_is_still_a_success(
    fake, interpreter, monkeypatch
):
    """D31: the CLI exits 0 with a structured answer while a child it left still
    holds the output pipe. The run ends when the CLI exits (after a short drain),
    keeps its outcome, and the child is killed with the run."""
    monkeypatch.setattr(agy_cli, "STEP_BOUND_S", 8)
    (fake.dir / "mode").write_text("holder|" + _stream("success"))
    run = asyncio.create_task(_run(interpreter))
    _, child = await _pids(fake)
    result = await run
    assert result.outcome == agy_cli.SUCCESS, result
    assert await _gone([child]), "the child holding the output outlived the run"


async def test_an_output_pipe_that_fails_mid_read_is_a_failed_run_not_an_exception(
    fake, interpreter, monkeypatch
):
    """run() never raises for a failed run: a read error on the CLI's output
    (EIO from the pipe, say) is the outcome "failed", and the run is cleaned up."""

    async def broken(proc, out, seen):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(agy_cli, "_read_output", broken)
    fake.replay(_stream("success"))
    result = await _run(interpreter)
    assert result.outcome == agy_cli.FAILED and "unreadable" in result.detail


async def test_a_pre_run_helper_is_started_owned_so_a_cancel_during_its_start_is_delivered(
    monkeypatch, tmp_path
):
    """A pre-run helper (version, usage, conversation cleanup) runs outside the
    run's scope, so it starts owned from the moment it exists: a cancel during
    its start drains its group, and the cancel is delivered."""
    entered = asyncio.Event()

    async def creating(*args, **kwargs):
        entered.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            raise agy_cli.ProcessCleanupUncertain("Process cleanup is unconfirmed") from None

    monkeypatch.setattr(agy_cli, "spawn_owned", creating)
    helper = asyncio.create_task(agy_cli._helper(["unused"], {}, tmp_path))
    await asyncio.wait_for(entered.wait(), 30)
    helper.cancel()
    with pytest.raises(asyncio.CancelledError):
        await helper


async def test_a_helper_bounds_its_start_confirmation_by_its_own_reap_bound(monkeypatch, tmp_path):
    """AM-31: a helper's cancelled start is confirmed within REAP_BOUND_S, never
    spawn_owned's 30 s default, so cleanup and the step bound hold."""
    seen = {}

    async def creating(*args, confirm_timeout_s=None, **kwargs):
        seen["confirm_timeout_s"] = confirm_timeout_s
        raise OSError("not started")

    monkeypatch.setattr(agy_cli, "spawn_owned", creating)
    assert await agy_cli._helper(["unused"], {}, tmp_path) == (None, "", "")
    assert seen["confirm_timeout_s"] == agy_cli.REAP_BOUND_S


async def test_a_cancel_during_start_is_delivered_when_cleanup_is_unconfirmed(
    fake, interpreter, monkeypatch
):
    """D6: spawn_owned reports a cancel that landed during process creation as
    ProcessCleanupUncertain when it cannot confirm the group gone; the pass is
    still cancelled, never turned into a "failed" result that runs the API route.
    Only the CLI's own print-mode launch is intercepted: the pre-run helpers
    start for real, so the cancel lands in _run's handler, not a helper's."""
    entered = asyncio.Event()
    real = agy_cli.spawn_owned

    async def creating(*args, **kwargs):
        if "-p" not in args:
            return await real(*args, **kwargs)
        entered.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            raise agy_cli.ProcessCleanupUncertain("Process cleanup is unconfirmed") from None

    monkeypatch.setattr(agy_cli, "spawn_owned", creating)
    fake.replay(_stream("success"))
    run = asyncio.create_task(_run(interpreter))
    await asyncio.wait_for(entered.wait(), 30)
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run


async def test_a_run_past_its_bound_is_killed_with_its_children(fake, interpreter, monkeypatch):
    monkeypatch.setattr(agy_cli, "STEP_BOUND_S", 2)
    (fake.dir / "mode").write_text("hang")
    run = asyncio.create_task(_run(interpreter))
    pids = await _pids(fake)
    assert (await run).outcome == agy_cli.HARD_KILL
    assert await _gone(pids), "a child outlived the hard kill"
    assert list(fake.scratch.iterdir()) == []


# A stand-in systemd-run: it answers the option check the scope helper makes,
# records the command line, then runs what follows "--" in its own place, as
# systemd-run --scope does (the leader keeps its pid, group and session).
_FAKE_SYSTEMD_RUN = """#!/bin/sh
[ "$1" = "--expand-environment=no" ] && [ "$2" = "--version" ] && exit 0
printf '%s\\n' "$@" > "{record}"
while [ "$1" != "--" ]; do shift; done
shift
exec "$@"
"""


async def _yes(env):
    return True


@pytest.mark.parametrize("ending", ["exit", "bound", "cancel"])
async def test_the_run_is_in_a_named_scope_that_is_killed_however_it_ends(
    fake, interpreter, tmp_path, monkeypatch, ending
):
    """D27 (as amended): the CLI starts in a transient scope of its own, with
    the caps Claude sessions get, and that whole scope is killed by name on
    every way out. The CLI's own command line is unchanged after "--"."""
    from genesis.cc.invoker import _SCOPE_PROPERTIES

    tools = tmp_path / "systemd-bin"
    tools.mkdir()
    record = tmp_path / "systemd-run.argv"
    (tools / "systemd-run").write_text(_FAKE_SYSTEMD_RUN.format(record=record))
    (tools / "systemd-run").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(agy_cli, "_scope_available", _yes, raising=False)
    killed = []
    monkeypatch.setattr(
        agy_cli, "_kill_scope", lambda unit: killed.append(unit) or True, raising=False
    )
    if ending == "exit":
        fake.replay(_stream("success"))
        assert (await _run(interpreter)).outcome == agy_cli.SUCCESS
    elif ending == "bound":
        monkeypatch.setattr(agy_cli, "STEP_BOUND_S", 2)
        (fake.dir / "mode").write_text("hang")
        assert (await _run(interpreter)).outcome == agy_cli.HARD_KILL
    else:
        (fake.dir / "mode").write_text("hang")
        run = asyncio.create_task(_run(interpreter))
        await _pids(fake)
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run
    argv = record.read_text().splitlines()
    cut = argv.index("--")
    prefix, command = argv[:cut], argv[cut + 1 :]
    (unit,) = [a.removeprefix("--unit=") for a in prefix if a.startswith("--unit=")]
    assert re.fullmatch(r"genesis-agy-[0-9a-f]{32}", unit), unit
    assert prefix[:4] == ["--user", "--scope", "--quiet", "--collect"]
    assert "--slice=app.slice" in prefix
    # systemd uses the command line as the scope's description and logs it on
    # start; a fixed description keeps the prompt out of the journal.
    (described,) = [a for a in prefix if a.startswith("--description=")]
    assert described == f"--description={agy_cli.SCOPE_DESCRIPTION}"
    assert "PROMPT" not in described
    assert [prefix[i + 1] for i, a in enumerate(prefix) if a == "-p"] == list(_SCOPE_PROPERTIES)
    assert command == [str(fake.dir / "fake-cli"), *_seen(fake)["argv"]]
    assert killed == [unit]
    assert list(fake.scratch.iterdir()) == []


@pytest.mark.parametrize(
    ("probe", "bus", "used"),
    [
        (["systemd-run"], "/run/user/1", True),
        ([], "/run/user/1", False),
        (["systemd-run"], "", False),
    ],
)
async def test_a_scope_is_used_where_the_shared_probe_and_the_runs_own_bus_allow(
    monkeypatch, probe, bus, used
):
    """The probe Claude sessions use decides whether a user manager answers;
    systemd-run also needs XDG_RUNTIME_DIR in the run's own environment
    (measured: without it, "Failed to connect to bus")."""
    from genesis.cc import invoker

    async def probed():
        return probe

    monkeypatch.setattr(invoker, "_get_scope_args", probed)
    env = {"PATH": "/usr/bin", **({"XDG_RUNTIME_DIR": bus} if bus else {})}
    assert await _SCOPE_AVAILABLE(env) is used


def _require_user_scope(monkeypatch) -> None:
    """Skip where no user manager answers (a CI runner); else use the real probe."""
    if not all(shutil.which(tool) for tool in ("systemd-run", "systemctl")):
        pytest.skip("systemd tooling unavailable")
    env = systemd_env()
    probe = subprocess.run(
        ["systemctl", "--user", "show-environment"], env=env, capture_output=True, timeout=10
    )
    if probe.returncode:
        pytest.skip("systemd user manager unavailable")
    from genesis.cc import invoker

    # A verdict another test cached must not decide; each is restored afterwards.
    for name, cleared in (("_SCOPE_ARGS", None), ("_SCOPE_PROBE_FAILED_AT", None),
                          ("_SCOPE_PROBE_FAILURES", 0)):  # fmt: skip
        monkeypatch.setattr(invoker, name, cleared)
    monkeypatch.setenv("XDG_RUNTIME_DIR", env["XDG_RUNTIME_DIR"])
    monkeypatch.setattr(agy_cli, "_scope_available", _SCOPE_AVAILABLE, raising=False)


def _active_agy_scopes() -> list[str]:
    listing = subprocess.run(
        ["systemctl", "--user", "list-units", "genesis-agy-*", "--type=scope",
         "--state=active", "--plain", "--no-legend"],
        env=systemd_env(), capture_output=True, text=True, timeout=10,
    )  # fmt: skip
    return listing.stdout.split()


@pytest.mark.user_manager
@pytest.mark.real_tool("systemctl")
@pytest.mark.parametrize("ending", ["exit", "cancel"])
async def test_a_double_forked_child_dies_with_the_runs_scope(
    fake, interpreter, monkeypatch, ending
):
    """A daemon-style child (fork, new session, fork, the middle one exits) is
    outside the CLI's group and no longer its descendant, so neither a group
    kill nor a walk of the CLI's children reaches it. It is still in the run's
    scope, and killing the scope ends it, after a normal exit or a cancel.
    The scope adds INVOCATION_ID to the run's environment and nothing else."""
    _require_user_scope(monkeypatch)
    hang = ending == "cancel"
    (fake.dir / "mode").write_text("double-fork|" + ("HANG" if hang else _stream("success")))
    orphan = 0
    try:
        run = asyncio.create_task(_run(interpreter))
        await _pids(fake)
        orphan = int((fake.dir / "orphan").read_text())
        assert _alive(orphan)
        if hang:
            run.cancel()
            with pytest.raises(asyncio.CancelledError):
                await run
        else:
            assert (await run).outcome == agy_cli.SUCCESS
            env = set(_seen(fake)["env"])
            allowed = set(agy_cli.child_env(Path("/unused")))
            assert allowed <= env and env - allowed == {"INVOCATION_ID"}, env - allowed
        assert await _gone([orphan]), "a double-forked child outlived the run"
        for _ in range(100):
            if not _active_agy_scopes():
                break
            await asyncio.sleep(0.05)
        assert _active_agy_scopes() == []
    finally:
        if orphan and _alive(orphan) and b"sleep" in Path(f"/proc/{orphan}/cmdline").read_bytes():
            os.kill(orphan, signal.SIGKILL)


async def test_cancelling_the_pass_leaves_no_child_alive(fake, interpreter):
    (fake.dir / "mode").write_text("hang")
    run = asyncio.create_task(_run(interpreter))
    pids = await _pids(fake)
    assert all(_alive(p) for p in pids)
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run
    assert await _gone(pids), "a child outlived the cancelled pass"
    assert list(fake.scratch.iterdir()) == []


# --- one launch site (D22) ---------------------------------------------------


def test_the_binary_is_named_in_one_file_only():
    """Any other mention under src/genesis is a second place that could start
    the CLI without the lock, the hook and the allow-listed environment."""
    package = Path(genesis.__file__).resolve().parent
    name = re.compile(rf"\b{agy_cli._AGY_BIN}\b")
    offenders = []
    for path in package.rglob("*"):
        if (
            not path.is_file()
            or path == package / "util" / "agy_cli.py"
            or "__pycache__" in path.parts
        ):
            continue
        try:
            text = path.read_text("utf-8")
        except (UnicodeDecodeError, OSError):
            continue  # not text: nothing a session would read as an instruction
        if name.search(text):
            offenders.append(str(path.relative_to(package)))
    assert offenders == []


def test_the_hook_and_the_server_agree_on_names():
    from genesis.mcp import web_only

    assert web_only.SERVER_NAME == agy_tool_allowlist.SERVER == "genesisweb"


@pytest.mark.parametrize(
    ("usage", "outcome"),
    [
        # the qualified version's own words when signed out (measured)
        ("1|Error: Please sign in to view account usage.", agy_cli.NOT_SIGNED_IN),
        ("1|Error: network unreachable", agy_cli.ACCOUNT_CHECK_FAILED),
        ("2|", agy_cli.ACCOUNT_CHECK_FAILED),
    ],
)
async def test_an_account_that_does_not_answer_never_starts_a_run(
    fake, interpreter, usage, outcome
):
    """A signed-out run would wait a minute for a browser sign-in first."""
    (fake.dir / "usage").write_text(usage)
    fake.replay(_stream("success"))
    assert (await _run(interpreter)).outcome == outcome
    assert not (fake.dir / "seen.json").exists() and list(fake.scratch.iterdir()) == []


CID = "5e0c6a1e-0000-4000-8000-0000000000a1"


def _with_conversation(cid: str) -> str:
    lines = [json.loads(line) for line in _stream("success").splitlines()]
    lines[0]["conversation_id"] = cid
    lines[-1]["result"]["conversation_id"] = cid
    return "\n".join(json.dumps(line) for line in lines)


async def test_the_clis_copy_of_the_run_is_removed_and_nothing_else(fake, interpreter, tmp_path):
    """The CLI keeps the run's conversation and transcripts (the whole prompt)
    beside the owner's own; only this run's are removed, by its id."""
    brain = tmp_path / "home" / ".gemini" / "antigravity-cli" / "brain"
    (brain / CID / ".system_generated").mkdir(parents=True)
    (brain / CID / ".system_generated" / "transcript.jsonl").write_text("THE PROMPT")
    owners = brain / "11111111-2222-3333-4444-555555555555"
    owners.mkdir()
    fake.replay(_with_conversation(CID))
    result = await _run(interpreter)
    assert result.outcome == agy_cli.SUCCESS and result.conversation_id == CID
    assert (fake.dir / "cleaned").read_text() == f"--yes {CID}\n"
    assert not (brain / CID).exists() and owners.is_dir()


@pytest.mark.parametrize("cid", ["conv-1", "../brain", "5E0C6A1E-0000-4000-8000-0000000000A1", ""])
async def test_an_id_that_is_not_a_plain_uuid_removes_nothing(fake, interpreter, tmp_path, cid):
    brain = tmp_path / "home" / ".gemini" / "antigravity-cli" / "brain"
    brain.mkdir(parents=True)
    fake.replay(_with_conversation(cid))
    await _run(interpreter)
    assert not (fake.dir / "cleaned").exists() and brain.is_dir()


async def test_a_symlinked_transcript_folder_is_not_followed(fake, interpreter, tmp_path):
    brain = tmp_path / "home" / ".gemini" / "antigravity-cli" / "brain"
    brain.mkdir(parents=True)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "keep.txt").write_text("keep")
    (brain / CID).symlink_to(elsewhere)
    fake.replay(_with_conversation(CID))
    await _run(interpreter)
    assert (elsewhere / "keep.txt").read_text() == "keep"


async def test_a_failed_run_is_forgotten_too(fake, interpreter, tmp_path):
    lines = [json.loads(line) for line in _with_conversation(CID).splitlines()]
    lines[-1]["result"].pop("structured_output")
    fake.replay("\n".join(json.dumps(line) for line in lines))
    assert (await _run(interpreter)).outcome == agy_cli.EMPTY_RESPONSE
    assert (fake.dir / "cleaned").read_text() == f"--yes {CID}\n"


# --- review round 1: the run is read as it arrives, and cleaned up on every way out


@pytest.mark.parametrize("separator", ["\u0085", "\u2028", "\u2029"])
async def test_a_unicode_line_separator_inside_a_record_is_part_of_it(fake, interpreter, separator):
    lines = [json.loads(line) for line in _stream("success").splitlines()]
    lines[-1]["result"]["structured_output"]["title"] = f"Example{separator}Domain"
    fake.replay("\n".join(json.dumps(line, ensure_ascii=False) for line in lines))
    result = await _run(interpreter)
    assert result.outcome == agy_cli.SUCCESS
    assert result.output["title"] == f"Example{separator}Domain"


@pytest.mark.parametrize("ending", ["cancel", "bound"])
async def test_a_run_that_named_its_conversation_is_forgotten_however_it_ends(
    fake, interpreter, tmp_path, monkeypatch, ending
):
    brain = tmp_path / "home" / ".gemini" / "antigravity-cli" / "brain"
    (brain / CID).mkdir(parents=True)
    (fake.dir / "mode").write_text(f"named-hang|{CID}")
    if ending == "bound":
        monkeypatch.setattr(agy_cli, "STEP_BOUND_S", 2)
        assert (await _run(interpreter)).outcome == agy_cli.HARD_KILL
    else:
        run = asyncio.create_task(_run(interpreter))
        await _pids(fake)
        await asyncio.sleep(0.3)  # the first record has been read
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run
    assert (fake.dir / "cleaned").read_text() == f"--yes {CID}\n"
    assert not (brain / CID).exists()


async def test_an_oversized_stream_stops_the_run(fake, interpreter, monkeypatch):
    monkeypatch.setattr(agy_cli, "MAX_STREAM_BYTES", 1000)
    fake.replay(_stream("success") + "\n" + "x" * 5000)
    result = await _run(interpreter)
    assert (result.outcome, result.detail) == (agy_cli.FAILED, "output too large")


async def test_cleanup_after_the_bound_has_a_bound_of_its_own(
    fake, interpreter, tmp_path, monkeypatch, caplog
):
    """AM-21: removing the run's saved copy may run past the step's deadline,
    but only for ``CLEANUP_BOUND_S``, even when the CLI's clean hangs."""
    (tmp_path / "home" / ".gemini" / "antigravity-cli" / "brain" / CID).mkdir(parents=True)
    (fake.dir / "mode").write_text(f"named-hang|{CID}")
    (fake.dir / "clean-hang").write_text("")
    monkeypatch.setattr(agy_cli, "STEP_BOUND_S", 2)
    monkeypatch.setattr(agy_cli, "CLEANUP_BOUND_S", 1)
    started = asyncio.get_running_loop().time()
    assert (await _run(interpreter)).outcome == agy_cli.HARD_KILL
    # The clean's own helper bound is 15 s; the cleanup bound stops it first.
    assert asyncio.get_running_loop().time() - started < 8
    assert "not fully cleaned up" in caplog.text


async def test_each_byte_is_read_for_the_conversation_id_at_most_once(
    fake, interpreter, monkeypatch
):
    """The id is looked for in new complete lines only, and only in the first
    ``ID_SCAN_BYTES`` of the stream."""
    parsed = []
    real = agy_cli._conversation_in

    def counting(data):
        parsed.append(len(data))
        return real(data)

    monkeypatch.setattr(agy_cli, "_conversation_in", counting)
    monkeypatch.setattr(agy_cli, "ID_SCAN_BYTES", 150_000)
    filler = json.dumps({"event": "step_update", "step_update": {"text_delta": "x" * 1000}})
    stream = "\n".join([filler] * 400) + "\n"
    fake.replay(stream)
    await _run(interpreter)
    assert sum(parsed) <= len(stream)
    assert sum(parsed) < 150_000 + 65536 + 2000


async def test_an_id_in_a_last_line_with_no_newline_is_still_forgotten(fake, interpreter, tmp_path):
    """The id scan reads complete lines as they arrive; what is left when the
    stream ends is read too."""
    (tmp_path / "home" / ".gemini" / "antigravity-cli" / "brain" / CID).mkdir(parents=True)
    fake.replay(json.dumps({"event": "init", "conversation_id": CID, "init": {}}))
    await _run(interpreter)
    assert (fake.dir / "cleaned").read_text() == f"--yes {CID}\n"


async def test_a_deeply_nested_line_is_passed_over_not_raised(fake, interpreter, tmp_path):
    """json.loads raises RecursionError, not ValueError, on deep nesting; the
    line is skipped like any other unreadable one and the id after it is used."""
    (tmp_path / "home" / ".gemini" / "antigravity-cli" / "brain" / CID).mkdir(parents=True)
    init = json.dumps({"event": "init", "conversation_id": CID, "init": {}})
    fake.replay("[" * 100_000 + "\n" + init + "\n")
    assert (await _run(interpreter)).outcome == agy_cli.FAILED
    assert (fake.dir / "cleaned").read_text() == f"--yes {CID}\n"


async def test_a_failed_clean_is_reported(fake, interpreter, tmp_path, caplog):
    """The CLI's own clean exiting non-zero leaves its copy: that is said."""
    (tmp_path / "home" / ".gemini" / "antigravity-cli" / "brain" / CID).mkdir(parents=True)
    (fake.dir / "clean-fail").write_text("")
    fake.replay(_stream("success").replace("conv-1", CID))
    assert (await _run(interpreter)).outcome == agy_cli.SUCCESS
    assert "was not removed" in caplog.text


def _timed_cleanup(monkeypatch, before=None) -> list[float]:
    """Wrap the run's cleanup; returns the list its durations are added to.
    ``before`` is awaited first, outside the measured time."""
    real = agy_cli._cleanup
    durations: list[float] = []

    async def wrapped(*args, **kwargs):
        if before is not None:
            await before()
        loop = asyncio.get_running_loop()
        started = loop.time()
        try:
            return await real(*args, **kwargs)
        finally:
            durations.append(loop.time() - started)

    monkeypatch.setattr(agy_cli, "_cleanup", wrapped)
    return durations


async def test_a_run_that_finished_inside_the_bound_keeps_its_answer(
    fake, interpreter, tmp_path, monkeypatch
):
    """D31: a run that exited with its answer before the step's deadline is a
    success even when the deadline arrives during its cleanup; the cleanup
    still runs to the end (AM-18) on its own bound (AM-21)."""
    brain = tmp_path / "home" / ".gemini" / "antigravity-cli" / "brain"
    (brain / CID).mkdir(parents=True)
    fake.replay(_with_conversation(CID))
    monkeypatch.setattr(agy_cli, "STEP_BOUND_S", 4)
    loop = asyncio.get_running_loop()
    started = loop.time()
    late = []

    async def past_the_deadline():
        late.append(loop.time() > started + 3.5)
        await asyncio.sleep(max(0.0, started + 4.5 - loop.time()))

    durations = _timed_cleanup(monkeypatch, past_the_deadline)
    result = await _run(interpreter)
    if late and late[0]:
        pytest.skip("the run itself took most of the bound on this machine: nothing to show")
    assert result.outcome == agy_cli.SUCCESS, result
    assert result.output == {"title": "Example Domain", "tool_used": True}
    assert durations and (fake.dir / "cleaned").read_text() == f"--yes {CID}\n"
    assert not (brain / CID).exists()


async def test_the_whole_cleanup_fits_its_bound_when_the_cleans_reap_takes_all_of_its_own(
    fake, interpreter, tmp_path, monkeypatch
):
    """AM-21's bound is the whole cleanup. The clean helper, stopped by that
    bound, still reaps its process for up to ``REAP_BOUND_S``; that reap ends
    inside the bound, not after it."""
    (tmp_path / "home" / ".gemini" / "antigravity-cli" / "brain" / CID).mkdir(parents=True)
    (fake.dir / "clean-hang").write_text("")
    fake.replay(_with_conversation(CID))
    monkeypatch.setattr(agy_cli, "CLEANUP_BOUND_S", 3)
    monkeypatch.setattr(agy_cli, "REAP_BOUND_S", 2)
    real_reap = agy_cli.reap_bounded

    async def slow_reap(proc, timeout_s=None):
        await real_reap(proc, timeout_s)
        if (fake.dir / "cleaned").exists():  # the clean's own: stuck after SIGKILL
            await asyncio.sleep(timeout_s)

    monkeypatch.setattr(agy_cli, "reap_bounded", slow_reap)
    durations = _timed_cleanup(monkeypatch)
    assert (await _run(interpreter)).outcome == agy_cli.SUCCESS
    assert len(durations) == 1 and durations[0] <= 3 + 0.5, durations


async def test_a_slow_scope_kill_does_not_skip_the_removal_of_the_saved_copy(
    tmp_path, monkeypatch, caplog
):
    """A user manager that does not answer in time is reported; the saved copy
    is still removed after it."""
    import time

    monkeypatch.setattr(agy_cli, "SCOPE_KILL_BOUND_S", 0.2)
    monkeypatch.setattr(agy_cli, "_kill_scope", lambda unit: time.sleep(1) or True)
    forgotten = []

    async def forget(path, env, cwd, conversation_id):
        forgotten.append(conversation_id)
        return True

    monkeypatch.setattr(agy_cli, "forget", forget)
    await agy_cli._cleanup(None, "genesis-agy-x", "/cli", {}, tmp_path, CID)
    assert forgotten == [CID]
    assert "scope was not killed" in caplog.text


async def test_repeated_cancels_while_the_run_ends_still_remove_its_saved_copy(
    fake, interpreter, tmp_path
):
    """Nothing awaits between the end of the run and the cleanup being owned:
    a second cancel arriving right after the first cannot skip the removal."""
    brain = tmp_path / "home" / ".gemini" / "antigravity-cli" / "brain"
    (brain / CID).mkdir(parents=True)
    (fake.dir / "mode").write_text(f"named-hang|{CID}")
    run = asyncio.create_task(_run(interpreter))
    await _pids(fake)
    await asyncio.sleep(0.3)  # the first record has been read
    for _ in range(5):
        run.cancel()
        await asyncio.sleep(0)
    with pytest.raises(asyncio.CancelledError):
        await run
    assert (fake.dir / "cleaned").read_text() == f"--yes {CID}\n"
    assert not (brain / CID).exists()
