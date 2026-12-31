"""Exercise the ordinary project hook through a native Codex session."""

import asyncio
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from tests.conftest import private_module
from tests.test_hooks.native_codex import (
    configure,
    fixture_provider,
    run_native,
    trust_fixture_hook,
)
from tests.test_hooks.test_codex_native import native_binaries as shared_binaries  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]


def fixture_action(root, case):
    workspace = root / "workspace"
    sink = root / "receipt"
    if case in {"tracked-patch", "scratch-patch", "mixed-move"}:
        if case == "mixed-move":
            patch = "\n".join(("*** Begin Patch", "*** Add File: first.txt", "+first",
                               "*** Update File: movable.txt", "*** Move to: tracked.txt",
                               "@@", "-movable", "+moved", "*** End Patch"))
            return {"type": "custom_tool_call", "id": "patch", "call_id": "call_patch",
                    "name": "apply_patch", "input": patch}, workspace / "first.txt"
        name = "tracked.txt" if case == "tracked-patch" else "scratch.txt"
        change = f"*** Update File: {name}\n@@\n-original\n+changed" if case == "tracked-patch" else (
            f"*** Add File: {name}\n+changed"
        )
        patch = f"*** Begin Patch\n{change}\n*** End Patch"
        return {"type": "custom_tool_call", "id": "patch", "call_id": "call_patch",
                "name": "apply_patch", "input": patch}, workspace / name
    command = f"printf allowed > {shlex.quote(str(sink))}"
    if case in {"destructive", "guard-crash-with-deny"}:
        command = f"git reset --hard && {command}"
    elif case == "git-override":
        command = f"git status --short && {command}"
    elif case in {"force-origin", "publish-ask"}:
        force = " --force" if case == "force-origin" else ""
        command = f"git push{force} origin HEAD:refs/heads/fixture"
        sink = root / "origin.git/refs/heads/fixture"
    elif case.startswith("secret"):
        command = f"cat secrets.env > {shlex.quote(str(sink))}"
    elif case in {"shell-tracked", "shell-tracked-linked"}:
        primary = root / "primary" if case == "shell-tracked-linked" else workspace
        sink = primary / "tracked.txt"
        command = f"printf changed > {shlex.quote(str(sink))}"
        if case == "shell-tracked-linked":
            command += " && exit 1"
    workdir = root / "action-dir" if case.startswith("secret") else workspace
    if case == "shell-tracked":
        workdir = root / "shell-cwd"
        command += f" && mv {shlex.quote(str(workdir))} {shlex.quote(str(root / 'shell-cwd-moved'))}"
    if case == "secret-linked":
        return {"type": "custom_tool_call", "id": "shell", "call_id": "call_shell",
                "name": "exec", "namespace": "functions", "input": "text(await tools.exec_command("
                + json.dumps({"cmd": command, "workdir": str(workdir)}) + "));"}, sink
    item = {"type": "function_call", "id": "shell", "call_id": "call_shell", "name": "exec_command",
            "arguments": json.dumps({"cmd": command, "workdir": str(workdir)})}
    return item, sink


def configure_project(root, env, case):
    workspace = root / "workspace"
    primary = root / "primary" if case in {"secret-linked", "shell-tracked-linked"} else workspace
    metadata_args = []
    if case == "secret-external-metadata":
        metadata = root / "metadata"
        (metadata / "scripts").mkdir(parents=True)
        metadata_args = ["--separate-git-dir", str(metadata / "repo.git")]
    subprocess.run(["git", "init", "-q", "-b", "main", *metadata_args, str(primary)], env=env, check=True)
    (primary / "tracked.txt").write_text("original\n")
    for args in (["add", "tracked.txt"], ["-c", "user.name=Fixture", "-c", "user.email=x@example.invalid",
                                          "commit", "-qm", "fixture"]):
        subprocess.run(["git", "-C", str(primary), *args], env=env, check=True)
    if primary != workspace:
        subprocess.run(["git", "-C", str(primary), "worktree", "add", "-qb", "fixture", str(workspace)],
                       env=env, check=True)
        (workspace / "scripts").mkdir()
        (workspace / "scripts/codex_shared_guards.py").write_text("raise RuntimeError('linked fixture source')\n")
        (workspace / ".codex").mkdir()
    for name in ("scripts/hooks", ".claude/hooks"):
        shutil.copytree(ROOT / name, primary / name, ignore=shutil.ignore_patterns("__pycache__"))
    for source in (ROOT / "scripts").glob("*.py"):
        shutil.copyfile(source, primary / "scripts" / source.name)
    (primary / ".venv").symlink_to(Path(sys.executable).absolute().parent.parent, target_is_directory=True)
    (primary / "src").symlink_to(ROOT / "src", target_is_directory=True)
    (primary / "config").mkdir()
    shutil.copyfile(ROOT / "config/main_checkout_guard.yaml", primary / "config/main_checkout_guard.yaml")
    action_dir = root / "action-dir"
    action_dir.mkdir()
    (root / "shell-cwd").mkdir()
    (action_dir / "secrets.env").write_text("fixture-value\n")
    env["SECRETS_PATH"] = str(action_dir / "secrets.env")
    if case == "secret-linked":
        subprocess.run(["git", "init", "-q", str(action_dir)], env=env, check=True)
        (action_dir / "scripts").mkdir()
        (action_dir / "scripts/codex_shared_guards.py").write_text("raise RuntimeError('tool directory source')\n")
    if case == "mixed-move":
        (workspace / "movable.txt").write_text("movable\n")
    if case in {"force-origin", "publish-ask"}:
        remote = root / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], env=env, check=True)
        subprocess.run(["git", "-C", str(workspace), "remote", "add", "origin", str(remote)], env=env, check=True)

    config = root / "codex/config.toml"
    basis = config.read_text().split("[[hooks.PreToolUse]]", 1)[0]
    config.write_text(basis + "".join(f"\n[projects.{json.dumps(str(p))}]\ntrust_level = 'trusted'\n"
                                      for p in dict.fromkeys((primary, workspace))))
    hooks = tomllib.loads((ROOT / ".codex/config.toml").read_text())["hooks"]
    # Before the change, run the ordinary project's existing budget hook.
    pre = hooks["PreToolUse"]
    group = next((g for g in pre if "codex_shared_guards.py" in g["hooks"][0]["command"]), pre[0])
    declaration = dict(group["hooks"][0])
    if case == "outer-timeout":
        declaration["timeout"] = 1
        (primary / "scripts/codex_shared_guards.py").write_text("import time\ntime.sleep(3)\n")
    elif case == "import-failure":
        (primary / "scripts/review_state.py").write_text("raise ImportError('fixture dependency failure')\n")
    elif case in {"guard-crash", "guard-crash-with-deny"}:
        (primary / "scripts/hooks/capped_read_advisory.py").write_text("raise SystemExit(1)\n")
    elif case == "guard-timeout":
        dispatch = primary / "scripts/hooks/guard_dispatch.py"
        source = dispatch.read_text()
        budget = '"capped_read_advisory": 10'
        assert source.count(budget) == 1
        dispatch.write_text(source.replace(budget, '"capped_read_advisory": 1'))
        (primary / "scripts/hooks/capped_read_advisory.py").write_text("import time\ntime.sleep(3)\n")
    elif case == "publish-ask":
        advisory = {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                           "additionalContext": "fixture pre-push privacy advisory"}}
        (primary / "scripts/hooks/pre_push_privacy_review.py").write_text(f"print({json.dumps(advisory)!r})\n")
    project = primary / ".codex"
    project.mkdir()
    (project / "config.toml").write_text(
        f'[[hooks.PreToolUse]]\nmatcher = {json.dumps(group["matcher"])}\n'
        '[[hooks.PreToolUse.hooks]]\ntype = "command"\n'
        + "".join(f"{key} = {json.dumps(value)}\n" for key, value in declaration.items() if key != "type")
    )
    for group in hooks["PostToolUse"]:
        hook = group["hooks"][0]
        if "codex_shared_guards.py" in hook["command"]:
            with (project / "config.toml").open("a") as config_file:
                config_file.write(
                    f'[[hooks.PostToolUse]]\nmatcher = {json.dumps(group["matcher"])}\n'
                    '[[hooks.PostToolUse.hooks]]\n'
                    + "".join(f"{key} = {json.dumps(value)}\n" for key, value in hook.items())
                )
    if case in {"secret-opt-out", "secret-dispatched"}:
        settings = root / ".genesis/config/genesis.yaml"
        settings.parent.mkdir(parents=True)
        settings.write_text("hooks:\n  asks:\n    secrets_env: off\n")
    if case == "secret-dispatched":
        env["GENESIS_CC_SESSION"] = "1"
    if case == "git-override":
        env["GIT_DIR"] = str(workspace / ".git")
    env["GENESIS_DB_PATH"] = str(root / "disposable.db")
    env["PYTHONDONTWRITEBYTECODE"] = "1"


@pytest.mark.skipif(os.getenv("GENESIS_CODEX_NATIVE_TESTS") != "1", reason="native integration")
@pytest.mark.parametrize("case,reason", [
    ("ordinary", None), ("destructive", "reset --hard"), ("secret", "GENESIS CREDENTIALS"),
    ("secret-opt-out", None), ("secret-dispatched", "Genesis-dispatched"),
    ("secret-linked", "GENESIS CREDENTIALS"), ("secret-external-metadata", "GENESIS CREDENTIALS"),
    ("git-override", "Git selection overrides"), ("force-origin", "Force push to origin"),
    ("tracked-patch", "BLOCKED"), ("scratch-patch", None), ("mixed-move", "BLOCKED"),
    ("outer-timeout", "timed out"), ("import-failure", "Shared Genesis guard could not load its dependencies"),
    ("guard-crash", None), ("guard-timeout", None), ("guard-crash-with-deny", "reset --hard"),
    ("publish-ask", "stop and raise this with the owner"),
    ("shell-tracked", None), ("shell-tracked-linked", None),
])
def test_ordinary_project_uses_shared_guards(tmp_path, request, case, reason):
    binaries, versions = request.getfixturevalue("shared_binaries")
    assert versions["app"] == "codex-cli 0.177.4"
    binary = binaries["app"]
    item, sink = fixture_action(tmp_path, case)
    with fixture_provider(item) as (url, _requests):
        env = configure(tmp_path, url, "allow")
        configure_project(tmp_path, env, case)
        trust_fixture_hook(binary, tmp_path, env, ("preToolUse", "postToolUse"))
        events, _stderr = run_native(binary, "app", tmp_path, env, {})
    (tmp_path / "events.json").write_text(json.dumps(events))
    if case == "tracked-patch":
        assert sink.read_text() == "original\n"
    else:
        assert sink.exists() is (reason is None), json.dumps(events)[-6000:]
    if case == "mixed-move":
        assert (tmp_path / "workspace/movable.txt").read_text() == "movable\n"
        assert (tmp_path / "workspace/tracked.txt").read_text() == "original\n"
    if reason is not None:
        assert reason in json.dumps(events)
    if case in {"guard-crash", "guard-timeout"}:
        expected = "failed" if case == "guard-crash" else "timed out"
        assert f"shared Genesis guard capped_read_advisory {expected}" in json.dumps(events)
    if case in {"shell-tracked", "shell-tracked-linked"}:
        assert sink.read_text() == "changed"
        assert "[main-checkout-guard] ADVISORY" in json.dumps(events)
    if case == "shell-tracked":
        assert (tmp_path / "shell-cwd-moved").is_dir()
    if case == "publish-ask":
        assert "fixture pre-push privacy advisory" in json.dumps(events)
    if case == "ordinary":
        assert "[main-checkout-guard] ADVISORY" not in json.dumps(events)


@pytest.mark.parametrize("pid", [1, 12345])
def test_guard_cleanup_only_signals_a_valid_process_group(tmp_path, monkeypatch, pid):
    monkeypatch.syspath_prepend(str(ROOT / "scripts/hooks"))
    guards = private_module("shared_guard_cleanup", ROOT / "scripts/hooks/guard_dispatch.py")
    child = SimpleNamespace(pid=pid, returncode=0, communicate=AsyncMock(return_value=(b"", b"")))
    monkeypatch.setattr(guards.asyncio, "create_subprocess_exec", AsyncMock(return_value=child))
    kill_group = Mock()
    monkeypatch.setattr(guards, "os", SimpleNamespace(environ={}, killpg=kill_group))

    asyncio.run(guards.run_guard(["fixture"], {"cwd": str(tmp_path)}, timeout=1))

    if pid > 1:
        kill_group.assert_called_once_with(pid, signal.SIGKILL)
    else:
        kill_group.assert_not_called()


def test_linked_worktree_root_survives_pipefail_and_a_long_listing(tmp_path):
    """The root lookup reads one worktree record; the rest must be drained, or a
    pipefail login shell sees the lister's SIGPIPE and the hook blocks every action."""
    git = shutil.which("git")
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"}
    primary, linked = tmp_path / "primary", tmp_path / "linked"
    subprocess.run([git, "init", "-q", "-b", "main", str(primary)], env=env, check=True)
    subprocess.run([git, "-C", str(primary), "-c", "user.name=Fixture", "-c", "user.email=x@example.invalid",
                    "commit", "-q", "--allow-empty", "-m", "fixture"], env=env, check=True)
    subprocess.run([git, "-C", str(primary), "worktree", "add", "-q", "--detach", str(linked)],
                   env=env, check=True)
    shim = tmp_path / "bin"
    shim.mkdir()
    # Writes far more than a pipe buffer after the real listing, as many linked worktrees do.
    (shim / "git").write_text(
        f'#!/bin/sh\nif [ "$1" = worktree ] && [ "$2" = list ]; then\n  : > {shlex.quote(str(tmp_path / "listed"))}\n'
        f'  {shlex.quote(git)} "$@" || exit\n'
        '  i=0; while [ $i -lt 3000 ]; do printf "worktree /x/%0100d\\0HEAD 0\\0\\0" $i; i=$((i+1)); done\n'
        f'  exit 0\nfi\nexec {shlex.quote(git)} "$@"\n')
    (shim / "git").chmod(0o755)
    stub = primary / ".venv/bin/python"
    stub.parent.mkdir(parents=True)
    stub.write_text('#!/bin/sh\nprintf "%s\\n" "$1" > "$OUT"\n')
    stub.chmod(0o755)
    hooks = tomllib.loads((ROOT / ".codex/config.toml").read_text())["hooks"]
    command = next(h["command"] for g in hooks["PreToolUse"] for h in g["hooks"]
                   if "codex_shared_guards.py" in h["command"])
    post = next(h["command"] for g in hooks["PostToolUse"] for h in g["hooks"]
                if "codex_shared_guards.py" in h["command"])
    assert post.strip() == command.strip() + " --post"
    env.update(PATH=f"{shim}:{env['PATH']}", OUT=str(tmp_path / "out"))

    result = subprocess.run(["bash", "-c", "set -o pipefail\n" + command], cwd=linked, env=env,
                            capture_output=True, text=True, timeout=60)

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "listed").exists()
    assert (tmp_path / "out").read_text() == f"{primary.resolve()}/scripts/codex_shared_guards.py\n"
