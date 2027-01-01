"""Opt-in native lifecycle regression. Only local fixtures and private tmux."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path

import pytest

from tests.test_hooks.native_codex import fixture_provider, trust_fixture_hook

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(os.environ.get("GENESIS_CODEX_NATIVE_TESTS") != "1", reason="native opt-in")


def checkout(root, url):
    home, primary, ws = root / "codex", root / "primary", root / "workspace"
    home.mkdir()
    state = root / ".genesis"
    state.mkdir()
    (state / "cc_context_enabled").touch()
    (state / "essential_knowledge.md").write_text("INITIAL-KNOWLEDGE")
    env = dict(HOME=str(root), CODEX_HOME=str(home), GENESIS_HOME=str(state), PATH="/usr/bin:/bin",
               GENESIS_DB_PATH=str(state / "fixture.db"), GENESIS_PROACTIVE_HOOK_MODE="off",
               LANG="C.UTF-8", SHELL="/bin/bash", TERM="xterm-256color", XDG_RUNTIME_DIR=str(root),
               HTTP_PROXY="http://127.0.0.1:9", HTTPS_PROXY="http://127.0.0.1:9", NO_PROXY="127.0.0.1,localhost")

    def git(*args):
        subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
                        "-c", "core.hooksPath=/dev/null", *args], cwd=root, env=env, capture_output=True, check=True)

    git("init", "-q", primary)
    git("-C", primary, "commit", "--allow-empty", "-qm", "fixture")
    git("-C", primary, "worktree", "add", "--detach", ws, "HEAD")
    (primary / ".venv").symlink_to(Path(sys.executable).parent.parent)
    # Never import the install's private identity overlays into a provider fixture.
    files = subprocess.check_output(["git", "ls-files", "-z", "src", "scripts", "config", "plugins",
                                     ".claude", "docs"], cwd=ROOT, env=env)
    for name in os.fsdecode(files).split("\0"):
        path = ROOT / name
        if path.is_file() and not path.is_symlink():
            (primary / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, primary / name)
    (primary / "src/genesis/identity/USER.md").write_text("SYNTHETIC-IDENTITY")
    (primary / "CLAUDE.md").write_bytes((ROOT / "CLAUDE.md").read_bytes() + b"\nFINAL-CANONICAL-RULE")
    (ws / "nested").mkdir()
    (ws / "AGENTS.md").write_bytes((ROOT / "AGENTS.md").read_bytes() + b"\nFINAL-ENTRY-RULE")
    (ws / ".codex").mkdir()
    project = (ROOT / ".codex/config.toml").read_text()
    (ws / ".codex/config.toml").write_text(project[project.index("[[hooks.SessionStart]]"):].split("[mcp_servers.")[0])
    # Codex resolves trusted hook definitions from the primary on linked checkouts.
    shutil.copytree(ws / ".codex", primary / ".codex")
    (home / "config.toml").write_text(f'''model = "gpt-6.1-sol"
model_provider = "fixture"
sandbox_mode = "read-only"
check_for_update_on_startup = false
[projects."{primary}"]
trust_level = "trusted"
[projects."{ws}"]
trust_level = "trusted"
[analytics]
enabled = false
[features]
plugins = false
remote_plugin = false
mcp_connection_sharing = false
[model_providers.fixture]
name = "fixture"
base_url = "{url}"
wire_api = "responses"
requires_openai_auth = false
supports_websockets = false
request_max_retries = 0
stream_max_retries = 0
stream_idle_timeout_ms = 15000
''')
    return env


def wait_for(predicate, seconds=90):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.2)
    raise AssertionError("native fixture timed out")


def terminal(root, env, binary, requests, args, *, nested=False):
    ws = root / "workspace"
    cwd = ws / "nested" if nested else ws
    socket = root / f"tty-{time.monotonic_ns():x}"

    def tmux(*action, check=True):
        return subprocess.run(["tmux", "-S", str(socket), "-f", "/dev/null", *action],
                              env=env, cwd=cwd, capture_output=True, text=True, timeout=10, check=check).stdout

    before = len(requests)
    try:
        tmux("new-session", "-d", "-x", "165", "-y", "45", "-s", "fixture", "-c", str(cwd),
             binary, "--no-daemon", "-c", "check_for_update_on_startup=false", *args)
        wait_for(lambda: len(requests) > before)
        wait_for(lambda: "fixture complete" in tmux("capture-pane", "-p", "-t", "fixture"))
        return json.dumps(requests[before], ensure_ascii=False)
    finally:
        tmux("send-keys", "-t", "fixture", "C-c", "C-c", check=False)
        time.sleep(0.6)
        tmux("kill-server", check=False)


def pinned_binary():
    binary = Path(os.environ["GENESIS_CODEX_CLI_BIN"])
    pin = tomllib.loads((ROOT / "scripts/ci/codex_qualification_pin.toml").read_text())
    with binary.open("rb") as stream:
        assert hashlib.file_digest(stream, "sha256").hexdigest() == pin["binaries"]["codex"]
    return str(binary)


def test_real_linked_context():
    binary = pinned_binary()
    with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as directory, fixture_provider({}, action_plan={}) as (url, requests):
        root = Path(directory)
        env = checkout(root, url)
        trust_fixture_hook(binary, root, env, ("sessionStart", "userPromptSubmit"))
        first = terminal(root, env, binary, requests, ["native context"], nested=True)
        rules = json.dumps((root / "primary/CLAUDE.md").read_text(), ensure_ascii=False)[1:-1]
        assert rules in first and "FINAL-ENTRY-RULE" in first and "SYNTHETIC-IDENTITY" in first
        assert "INITIAL-KNOWLEDGE" in first and "named checks" in first and "Clock:" in first
        (root / ".genesis/essential_knowledge.md").write_text("NEW-KNOWLEDGE")
        marked = terminal(root, dict(env, GENESIS_CC_SESSION="1"), binary, requests, ["dispatch control"])
        assert "NEW-KNOWLEDGE" not in marked and "FINAL-CANONICAL-RULE" not in marked
