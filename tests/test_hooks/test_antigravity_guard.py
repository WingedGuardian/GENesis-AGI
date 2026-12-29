"""Exercise the configured native Antigravity hook against disposable repos."""

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
HOOKS = ROOT / "scripts" / "hooks"


def git(cwd, *args):
    subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
    )


@pytest.fixture
def repos(tmp_path, monkeypatch):
    primary = tmp_path / "deploy checkout"
    primary.mkdir()
    git(primary, "init", "-q")
    (primary / "AGENTS.md").write_text("fixture\n")
    git(primary, "add", "AGENTS.md")
    git(
        primary,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "-qm",
        "fixture",
    )
    linked = primary / ".worktrees" / "linked"
    git(primary, "worktree", "add", "--detach", str(linked))
    venv = primary / ".venv" / "bin"
    venv.mkdir(parents=True)
    (venv / "python").symlink_to(sys.executable)
    (primary / "secrets.env").write_text("FIXTURE=not-a-credential\n")
    monkeypatch.setenv("SECRETS_PATH", str(primary / "secrets.env"))
    monkeypatch.setenv("GENESIS_HOME", str(tmp_path / "state"))

    for repo in (primary, linked):
        repo_hooks = repo / "scripts" / "hooks"
        repo_hooks.mkdir(parents=True)
        for script in HOOKS.glob("*.py"):
            if script.name == "antigravity_guard.py":
                shutil.copyfile(script, repo_hooks / script.name)
            else:
                (repo_hooks / script.name).symlink_to(script)
        launcher = HOOKS / "run-antigravity-guard.sh"
        shutil.copyfile(launcher, repo_hooks / launcher.name)
        agents = repo / ".agents"
        agents.mkdir()
        config_path = ROOT / ".agents" / "hooks.json"
        if config_path.exists():
            shutil.copyfile(config_path, agents / "hooks.json")
    return primary, linked


def payload(cwd, name, **args):
    return {
        "cwd": str(cwd),
        "workspacePaths": [str(cwd)],
        "hookEventName": "PreToolUse",
        "toolCall": {"id": "fixture", "name": name, "args": args},
    }


def run_hook(repo, event, *, from_root=False):
    agents = repo / ".agents"
    config = json.loads((agents / "hooks.json").read_text())
    (rule,) = config["genesis-safety-guards"]["PreToolUse"]
    (handler,) = rule["hooks"]
    result = subprocess.run(
        ["/bin/sh", "-c", handler["command"]],
        input=event if isinstance(event, str) else json.dumps(event),
        cwd=repo if from_root else agents,
        text=True,
        capture_output=True,
        timeout=handler["timeout"],
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert len(result.stdout.splitlines()) == 1
    reply = json.loads(result.stdout)
    if reply["decision"] == "allow":
        assert reply == {"decision": "allow"}
    else:
        assert set(reply) == {"decision", "reason"}
        assert reply["decision"] == "deny" and reply["reason"]
    return reply


@pytest.mark.parametrize("tool", ["edit_file", "write_file"])
def test_tracks_primary_even_for_ephemeral_files_and_symlinks(repos, tool):
    primary, linked = repos
    (linked / "alias.md").symlink_to(primary / "AGENTS.md")
    assert run_hook(primary, payload(primary, tool, Path="AGENTS.md"))["decision"] == "deny"
    assert run_hook(linked, payload(linked, tool, Path="alias.md"))["decision"] == "deny"
    assert run_hook(linked, payload(linked, tool, Path="AGENTS.md")) == {"decision": "allow"}
    assert run_hook(primary, payload(primary, tool, Path="untracked.md")) == {"decision": "allow"}


def test_shell_is_blocked_only_in_primary_checkout(repos):
    primary, linked = repos
    for cwd in (primary, primary / ".agents"):
        event = payload(cwd, "run_command", CommandLine="pwd")
        assert "primary checkout" in run_hook(primary, event)["reason"]
    event = payload(linked, "run_command", CommandLine="pwd")
    assert run_hook(linked, event, from_root=True) == {"decision": "allow"}


@pytest.mark.parametrize("tool", ["read_file", "write_file", "edit_file", "run_command"])
def test_secrets_are_checked_in_tool_cwd(repos, tool):
    primary, linked = repos
    (linked / "local-settings").symlink_to(primary / "secrets.env")
    args = (
        {"CommandLine": "cat " + shlex.quote("local-settings")}
        if tool == "run_command"
        else {
            "Path": "local-settings",
        }
    )
    reply = run_hook(linked, payload(linked, tool, **args))
    assert "secrets.env" in reply["reason"]
    assert "FIXTURE" not in str(reply)


@pytest.mark.parametrize("malformed", ["{", "[]", '{"toolCall": {"name": "edit_file"}}'])
def test_malformed_payload_denies(repos, malformed):
    _, linked = repos
    assert run_hook(linked, malformed)["decision"] == "deny"


@pytest.mark.parametrize("failure", ["python", "adapter", "output", "import", "git"])
def test_unavailable_guard_returns_native_deny(repos, failure, monkeypatch):
    primary, linked = repos
    if failure == "python":
        (primary / ".venv" / "bin" / "python").unlink()
    elif failure == "adapter":
        (linked / "scripts" / "hooks" / "antigravity_guard.py").write_text("raise SystemExit(2)\n")
    elif failure == "output":
        (linked / "scripts" / "hooks" / "antigravity_guard.py").write_text("print('not JSON')\n")
    elif failure == "import":
        (linked / "scripts" / "hooks" / "secrets_env_access_guard.py").unlink()
    else:
        probe_dir = primary / ".venv" / "bin"
        marker = probe_dir / "git-was-called"
        stub = probe_dir / "git"
        stub.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(marker))}\nexit 1\n")
        stub.chmod(0o755)
        monkeypatch.setenv("PATH", f"{probe_dir}{os.pathsep}{os.environ['PATH']}")
    reply = run_hook(linked, payload(linked, "read_file", Path="AGENTS.md"))
    assert reply["decision"] == "deny"
    if failure == "git":
        assert marker.exists()
