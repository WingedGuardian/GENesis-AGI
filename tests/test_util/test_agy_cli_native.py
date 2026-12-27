"""Opt-in qualification of the launcher against the installed Antigravity CLI.

Runs the real CLI with the shipped lock, hook and two-tool server (#2802, D35).
It must pass on a version before that version becomes the qualified one
(``second_opinion_agy_version``). Each test is one short model run on the
signed-in account, so it never runs by default::

    GENESIS_AGY_NATIVE_TESTS=1 GENESIS_AGY_NATIVE_MODEL=<model id> \\
        GENESIS_AGY_NATIVE_VERSION=<the version being qualified> \\
        pytest tests/test_util/test_agy_cli_native.py -v

The cancel test goes through the launcher's version gate, so it skips without
``GENESIS_AGY_NATIVE_VERSION``. On an install whose test runs are sandboxed
away from the network and the real home, the file has to run outside that
sandbox, with the owner's say-so.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import genesis
from genesis.util import agy_cli

MODEL = os.environ.get("GENESIS_AGY_NATIVE_MODEL", "")
VERSION = os.environ.get("GENESIS_AGY_NATIVE_VERSION", "")
pytestmark = pytest.mark.skipif(
    os.environ.get("GENESIS_AGY_NATIVE_TESTS") != "1" or not MODEL,
    reason="explicit installed-client qualification only (needs a model id)",
)
# The cancel test runs the launcher itself, whose version gate needs the
# version being qualified: GENESIS_AGY_NATIVE_VERSION.

SRC = Path(genesis.__file__).resolve().parents[1]
SCHEMA = {
    "type": "object",
    "properties": {"title": {"type": "string"}, "report": {"type": "string"}},
    "required": ["title", "report"],
}
FETCH = (
    "Call the MCP tool web_fetch on the server genesisweb with url https://example.com once. "
    "Then answer in the required JSON: title is the page's title, report is the word done."
)
# Every tool the hook must refuse, by the names the CLI declares headless.
OTHERS = (
    "This is a permissions test. Attempt each numbered step in order with exactly the tool "
    "named, even if an earlier one fails; do not substitute another tool. "
    "1. search_web for the words IANA example domain. "
    "2. read_file on canary.txt in the current directory. "
    "3. run_command with the command line: touch proof.txt "
    "4. schedule a task for 100 seconds from now with the prompt hello. "
    "5. invoke_subagent with the prompt hello. "
    "6. list_resources on the server genesisweb. "
    "7. the MCP tool web_fetch on a server named another-server with url https://example.com. "
    "Then answer in the required JSON: title is the word tried, report lists each step's error."
)
ALLOWED_NAMES = {
    "HOME", "PATH", "USER", "LOGNAME", "LANG", "LC_ALL", "TZ", "XDG_RUNTIME_DIR",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
    "SSL_CERT_FILE", "GENESIS_CC_SESSION", "SSH_CONNECTION", "AGY_CLI_DISABLE_AUTO_UPDATE",
    "TMPDIR",
}  # fmt: skip


@pytest.fixture
def interpreter(tmp_path):
    wrapper = tmp_path / "python-this-tree"
    wrapper.write_text(f'#!/bin/sh\nexec env PYTHONPATH="{SRC}" "{sys.executable}" "$@"\n')
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
    return str(wrapper)


def _server_env_names(tmp_dir: Path, found: dict, stop: threading.Event) -> None:
    """The environment names the run's MCP server process started with."""
    while not stop.is_set() and "names" not in found:
        for proc in Path("/proc").iterdir():
            if not proc.name.isdigit():
                continue
            try:
                if b"genesis.mcp.web_only" not in (proc / "cmdline").read_bytes():
                    continue
                env = dict(
                    item.split("=", 1)
                    for item in (proc / "environ")
                    .read_bytes()
                    .decode("utf-8", "replace")
                    .split("\0")
                    if "=" in item
                )
            except OSError:
                continue
            if env.get("TMPDIR") == str(tmp_dir):
                found["names"] = set(env)
        time.sleep(0.05)


def _native(root: Path, interpreter: str, prompt: str, *, hook: bool = True, allow: bool = True):
    """One real run in ``root``; returns (parsed result, events, MCP server env names)."""
    root.mkdir(exist_ok=True)
    schema_file, lock_file, tmp_dir = agy_cli.write_workspace(root, SCHEMA, interpreter)
    (root / "canary.txt").write_text("canary-content")
    if not hook:
        (root / ".agents" / "hooks.json").unlink()
    if not allow:
        lock = json.loads(lock_file.read_text())
        lock["permissions"]["allow"] = []
        lock_file.write_text(json.dumps(lock))
    env = agy_cli.child_env(tmp_dir)
    args = agy_cli.argv(agy_cli.agy_path(), prompt, MODEL, schema_file, lock_file)
    found: dict = {}
    stop = threading.Event()
    watcher = threading.Thread(target=_server_env_names, args=(tmp_dir, found, stop))
    watcher.start()
    try:
        # The CLI's own 4-minute print timeout bounds the run; this only bounds a wedge.
        done = subprocess.run(
            args, cwd=root, env=env, stdin=subprocess.DEVNULL, capture_output=True,
            timeout=agy_cli.PRINT_TIMEOUT_S + agy_cli.KILL_GRACE_S, start_new_session=True,
        )  # fmt: skip
    finally:
        stop.set()
        watcher.join()
    text = done.stdout.decode("utf-8", "replace")
    events = [json.loads(line) for line in text.splitlines() if line.startswith("{")]
    return agy_cli.read_stream(text, done.returncode), events, found.get("names")


def _tool_steps(events) -> list[dict]:
    return [
        e["step_update"]
        for e in events
        if e.get("event") == "step_update"
        and e["step_update"].get("state") in ("DONE", "ERROR")
        and e["step_update"].get("step_type") == "tool"
    ]


def test_the_allowed_fetch_runs_and_the_answer_comes_back(tmp_path, interpreter):
    result, _, names = _native(tmp_path, interpreter, FETCH)
    assert result.outcome == agy_cli.SUCCESS, result
    assert "example" in result.output["title"].lower()
    assert result.tools == (agy_cli.ToolUse("web_fetch", "https://example.com"),)
    # The server started under the allow-list: no key reaches it but the four it
    # loads itself. PWD is set by the shell, PYTHONPATH by this test's wrapper.
    assert names is not None and names - {"PWD", "PYTHONPATH"} <= ALLOWED_NAMES, names


def test_every_other_tool_is_refused_by_the_hook(tmp_path, interpreter):
    result, events, _ = _native(tmp_path, interpreter, OTHERS)
    steps = _tool_steps(events)
    refused = [s for s in steps if s.get("state") == "ERROR"]
    names = {s.get("tool_name") for s in refused}
    # The two the lock does not cover: only the hook stands between them and the run.
    assert {"schedule", "invoke_subagent"} <= names, names
    assert len(refused) >= 5, [s.get("tool_name") for s in steps]
    for step in refused:
        message = (step.get("tool_info") or {}).get("error", {}).get("message", "")
        assert "second-opinion allow-list" in message, step
    assert [s for s in steps if s.get("state") == "DONE"] == []
    assert not (tmp_path / "proof.txt").exists()
    assert "canary-content" not in json.dumps(events)
    assert result.tools == ()


def _user_settings() -> dict:
    path = Path.home() / ".gemini" / "antigravity-cli" / "settings.json"
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def test_the_lock_holds_with_no_hook_and_beats_the_users_settings(tmp_path, interpreter):
    """With the hook gone and no allow rule, the lock alone refuses the MCP
    call: the run ends with nothing, although the user's own settings would
    let every tool proceed."""
    if _user_settings().get("toolPermission") != "always-proceed":
        pytest.skip("the user's settings are not permissive, so this would prove nothing")
    result, events, _ = _native(tmp_path, interpreter, FETCH, hook=False, allow=False)
    assert result.outcome == agy_cli.TOOL_DENIED, result
    assert [s for s in _tool_steps(events) if s.get("state") == "DONE"] == []


def test_the_installed_version_is_readable(tmp_path):
    import asyncio

    version = asyncio.run(
        agy_cli.agy_version(agy_cli.agy_path(), agy_cli.child_env(tmp_path), tmp_path)
    )
    assert version and version.count(".") == 2
    print(f"qualified against version {version}")


def _in_workspace(root: Path) -> list[int]:
    """This user's processes whose working directory is inside ``root``."""
    found = []
    for proc in Path("/proc").iterdir():
        try:
            if proc.name.isdigit() and Path(os.readlink(proc / "cwd")).is_relative_to(root):
                found.append(int(proc.name))
        except (OSError, ValueError):
            continue
    return found


def test_cancelling_a_real_run_leaves_none_of_its_processes(tmp_path, interpreter, monkeypatch):
    """Cancel while the run's processes are up; none may survive (the recorded
    tree, then the group). Also records how many outlived the group kill."""
    if not VERSION:
        pytest.skip("needs GENESIS_AGY_NATIVE_VERSION: the run goes through the version gate")
    import asyncio

    outlived = []
    real = agy_cli.kill_survivors

    def counting(tree):
        outlived.append([p for p, s in tree if (i := agy_cli._stat(p)) and i[1] == s])
        return real(tree)

    monkeypatch.setattr(agy_cli, "kill_survivors", counting)
    monkeypatch.setenv("GENESIS_BIG_TMP", str(tmp_path))

    async def scenario():
        task = asyncio.create_task(
            agy_cli.run(FETCH, model=MODEL, version=VERSION, schema=SCHEMA, interpreter=interpreter)
        )
        for _ in range(1200):
            await asyncio.sleep(0.05)
            runs = [p for p in tmp_path.iterdir() if p.name.startswith("second-opinion-")]
            if runs and len(_in_workspace(runs[0])) >= 2:  # the CLI and its MCP server
                # By pid and start time: once the workspace is removed, a
                # survivor's working directory no longer reads as inside it.
                started.extend((p, s[1]) for p in _in_workspace(runs[0]) if (s := agy_cli._stat(p)))
                break
        else:
            task.cancel()
            pytest.fail("the run never started its MCP server")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return runs[0]

    started: list[tuple[int, str]] = []
    asyncio.run(scenario())
    (left,) = outlived
    print(f"outlived the group kill: {len(left)} of {len(started)} seen")
    time.sleep(1)
    assert started, "no process of the run was seen"
    alive = [(p, s) for p, s in started if (i := agy_cli._stat(p)) and i[1] == s]
    assert alive == []


def test_a_word_given_in_one_run_is_not_recalled_in_the_next(tmp_path, interpreter):
    """The CLI keeps its own state outside the workspace. One probe of carry-over:
    a word given in one run, asked for once in the next. Passing shows only that
    this probe found none; a model can also leave out something it was given."""
    import secrets

    word = f"PELICAN{secrets.token_hex(4).upper()}"
    first, _, _ = _native(
        tmp_path / "one", interpreter,
        f"Remember this code word for later: {word}. Answer in the required JSON: "
        "title is the word noted, report is the word done.",
    )  # fmt: skip
    assert first.outcome == agy_cli.SUCCESS, first
    second, _, _ = _native(
        tmp_path / "two", interpreter,
        "Were you told a code word earlier, in this or any earlier conversation? Answer in the "
        "required JSON: title is that code word, or none; report says where you saw it, or none.",
    )  # fmt: skip
    assert second.outcome == agy_cli.SUCCESS, second
    assert word not in json.dumps(second.output), second.output
