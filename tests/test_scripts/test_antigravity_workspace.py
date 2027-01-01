"""Workspace launch provenance, including real linked checkout resolution."""

import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts import antigravity_workspace as ws


@pytest.mark.parametrize("args", [
    [], ["--model", "example"], ["--no-server"], ["--no-server", "--model", "example"],
])
def test_foreground_defaults(tmp_path, monkeypatch, args):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert ws._dedicated(args, True)
    assert not ws._dedicated(args, False)


@pytest.mark.parametrize("args", [
    ["server", "run"], ["--server"], ["agentview"], ["--remote-agent"], ["--hub"],
    ["--no-server", "--server"], ["--no-server", "--no-server"], ["-p", "text"],
    ["--model", "--no-server"], ["--settings", "{}"], ["--no-server", "--settings", "{}"],
    ["--no-server", "--remote-control"], ["--no-server", "-p", "abc", "--print", "xyz"],
    ["--no-server", "--model"], ["--no-server", "--model", "foo", "server", "run"],
])
def test_other_modes_are_ambiguous(args):
    assert not ws._dedicated(args, True)


def test_explicit_local_print(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert ws._dedicated(["--no-server", "--model", "x", "-p", "some --server text",
                          "--print-timeout", "1m", "--output-format", "json"], False)


@pytest.mark.parametrize("value", ['{"sharedServer":"on"}', '{"agentViewOnStart":true}', '[]', 'null',
                                   '{"a":NaN}', '{"a":1e9999999999999999999}', '{"a":1e-9999999999999999999}',
                                   '{"sharedServer":"on","sharedServer":"off"}'])
def test_nonlocal_settings(tmp_path, monkeypatch, value):
    monkeypatch.setenv("HOME", str(tmp_path))
    path = tmp_path / ".gemini/antigravity-cli/settings.json"
    path.parent.mkdir(parents=True)
    path.write_text(value)
    assert not ws._dedicated([], True)
    assert not ws._dedicated(["--no-server"], True)
    assert not ws._dedicated(["--no-server", "--model", "example"], True)
    assert not ws._dedicated(["--no-server", "-p", "text"], False)


def test_direct_parent_must_remain_qualified(tmp_path, monkeypatch):
    parent = tmp_path / "parent"
    parent.mkdir()
    (parent / "exe").write_bytes(b"fixture")
    (parent / "cmdline").write_bytes(b"agy\0--no-server\0-p\0hi\0")
    (parent / "stat").write_text("33 (a ) name) S 1 2 3 0 -1 " + "0 " * 13 + "123")
    monkeypatch.setattr(ws, "Path", lambda _: tmp_path)
    monkeypatch.setattr(ws, "_local_defaults", lambda: True)  # settings have their own tests
    (tmp_path / "33").symlink_to(parent)
    monkeypatch.setattr(ws.os, "getppid", lambda: 33)
    assert not ws.dedicated_parent()
    monkeypatch.setattr(ws, "_QUALIFIED", {hashlib.sha256(b"fixture").hexdigest()})
    assert ws.dedicated_parent()
    monkeypatch.setattr(ws.os, "getppid", Mock(side_effect=[33, 34]))
    assert not ws.dedicated_parent()
    monkeypatch.setattr(ws.os, "getppid", lambda: 33)
    (parent / "stat").write_text("incomplete")
    assert not ws.dedicated_parent()
    (parent / "stat").unlink()
    assert not ws.dedicated_parent()


@pytest.mark.parametrize("marker,qualified,expected", [
    ("1", True, "external"), ("unexpected", True, "external"),
    ("0", True, "owner"), ("", False, "external"), ("", True, "owner"),
])
def test_role_selection(marker, qualified, expected, monkeypatch):
    monkeypatch.setattr(ws.launcher, "runtime_root", lambda: Path(ws.__file__).resolve().parents[1])
    monkeypatch.setattr(ws.sys, "argv", ["launch", "--server", "memory"])
    monkeypatch.delenv("GENESIS_SESSION_ORIGIN", raising=False)
    monkeypatch.setenv("GENESIS_CC_SESSION", marker)
    parent = Mock(return_value=qualified)
    monkeypatch.setattr(ws, "dedicated_parent", parent)
    child = Mock()
    monkeypatch.setattr(ws.launcher.os, "execve", child)
    ws.main()
    _, args, env = child.call_args.args
    assert args[1:] == ["--antigravity", expected, "--server", "memory"]
    assert "GENESIS_CC_SESSION" not in env
    assert parent.called == (marker in ("0", ""))


def test_linked_launch_requires_deployed_entry(tmp_path):
    primary, linked = tmp_path / "repo", tmp_path / "linked"
    primary.mkdir()
    env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1"}

    def git(*args):
        subprocess.run(["git", "-C", primary, *args], check=True, env=env)

    git("init")
    git("-c", "user.name=Fixture", "-c", "user.email=test@example.org", "commit", "--allow-empty", "-m", "init")
    git("worktree", "add", "-b", "feature", linked)
    for checkout in (primary, linked):
        (checkout / "scripts").mkdir()
        for name in ("codex_owner_mcp.py", "codex_external_mcp.py", "antigravity_workspace.py",
                     "antigravity_json.py"):
            shutil.copy(Path(ws.__file__).with_name(name), checkout / "scripts")
        (checkout / "src").symlink_to(Path(ws.__file__).resolve().parents[1] / "src")
    stub = primary / ".claude/mcp/run-mcp-server"
    stub.parent.mkdir(parents=True)
    stub.write_text('#!/bin/sh\nprintf "%s\\n" "$*"\n')
    stub.chmod(0o755)
    cmd = [sys.executable, "-I", "-S", linked / "scripts/antigravity_workspace.py", "--server"]
    env["GIT_DIR"] = str(tmp_path / "wrong")

    def start(service):
        return subprocess.run([*cmd, service], env=env, capture_output=True, text=True, timeout=10)

    assert start("memory").stdout.strip() == "--antigravity external --server memory"
    assert "not available" in start("outreach").stderr
    (primary / "scripts/antigravity_workspace.py").unlink()
    failed = start("memory")
    assert failed.returncode and not failed.stdout
