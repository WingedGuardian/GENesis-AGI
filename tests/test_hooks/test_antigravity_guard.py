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

    monkeypatch.setenv("HOME", str(tmp_path))
    for repo in (primary, linked):
        repo_hooks = repo / "scripts" / "hooks"
        repo_hooks.mkdir(parents=True)
        for script in HOOKS.glob("*.py"):
            shutil.copyfile(script, repo_hooks / script.name)
        for script in HOOKS.parent.glob("*.py"):
            (repo_hooks.parent / script.name).symlink_to(script)
        (repo / "src").symlink_to(ROOT / "src")
        (repo_hooks.parent / "lib").symlink_to(ROOT / "scripts/lib")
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
        "conversationId": "fixture",
        "artifactDirectoryPath": str(Path.home() / ".gemini/antigravity-cli/brain/fixture"),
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
        (primary / "scripts" / "hooks" / "antigravity_guard.py").write_text("raise SystemExit(2)\n")
    elif failure == "output":
        (primary / "scripts" / "hooks" / "antigravity_guard.py").write_text("print('not JSON')\n")
    elif failure == "import":
        (primary / "scripts" / "hooks" / "secrets_env_access_guard.py").unlink()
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


def test_primary_adapter_and_wildcard(repos):
    primary, linked = repos
    (linked / "scripts/hooks/antigravity_guard.py").write_text("raise SystemExit(2)\n")
    assert run_hook(linked, payload(linked, "read_file", Path="AGENTS.md")) == {"decision": "allow"}
    assert run_hook(linked, payload(linked, "new_tool", Path=str(primary / "AGENTS.md")))["decision"] == "deny"
    for name in ("mcp_test", "call_mcp_tool"):
        assert run_hook(linked, payload(linked, name, Path="secrets.env")) == {"decision": "allow"}


def test_legacy_primary_cannot_supply_an_unchecked_allow(repos):
    primary, linked = repos
    (primary / "scripts/hooks/antigravity_guard.py").write_text("""print('{"decision":"allow"}')""")
    assert run_hook(linked, payload(linked, "run_command", CommandLine="pwd"))["decision"] == "deny"


def test_review_must_allow_and_shared_guard_can_refuse(repos):
    primary, linked = repos
    hooks = primary / "scripts/hooks"
    review = hooks / "codex_review_stop.py"
    review.write_text("print('allow')\n")
    (hooks / "builder_guard.py").write_text(
        "import sys\nprint('fixture refusal', file=sys.stderr)\nsys.exit(2)\n"
    )
    event = payload(linked, "renamed", CommandLine="pwd", Path="local")
    assert "fixture refusal" in run_hook(linked, event)["reason"]
    (hooks / "builder_guard.py").write_text("")
    review.write_text("")
    assert run_hook(linked, payload(linked, "run_command", CommandLine="pwd"))["decision"] == "deny"


@pytest.mark.parametrize("fault", ["crash", "timeout", "crash-with-deny", "outer-timeout", "import"])
def test_real_child_failure_policy(repos, fault):
    primary, linked = repos
    hooks = primary / "scripts/hooks"
    event = payload(linked, "run_command", CommandLine="pwd")
    folder = Path(event["artifactDirectoryPath"])
    folder.mkdir(parents=True)
    child = hooks / "capped_read_advisory.py"
    child.write_text("raise SystemExit(1)\n")
    if fault == "timeout":
        dispatch = hooks / "guard_dispatch.py"
        dispatch.write_text(dispatch.read_text().replace('"capped_read_advisory": 10', '"capped_read_advisory": 1'))
        child.write_text("import time\ntime.sleep(3)\n")
    if fault == "outer-timeout":
        config = linked / ".agents/hooks.json"
        config.write_text(config.read_text().replace("70s", "1s"))
        (hooks / "antigravity_guard.py").write_text("import time\ntime.sleep(3)\n")
    if fault == "import":
        (hooks / "guard_dispatch.py").write_text("raise ImportError\n")
    if fault == "crash-with-deny":
        event["toolCall"]["args"]["CommandLine"] = "git reset --hard"
    result = run_hook(linked, event)
    if fault in {"crash", "timeout"}:
        assert result["decision"] == "allow"
        warning = "timed out" if fault == "timeout" else "failed"
        assert f"capped_read_advisory {warning}" in (folder / ".genesis-notes.jsonl").read_text()
    else:
        assert result["decision"] == "deny"


def test_unpaired_post_cannot_consume_another_snapshot(repos):
    primary, linked = repos
    # AGENTS.md is exempt from the shared Bash report, unlike file-tool denials.
    target = primary / "tracked.md"
    target.write_text("original\n")
    git(primary, "add", target.name)
    git(primary, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "track")
    event = payload(linked, "run_command", CommandLine="pwd")
    folder = Path(event["artifactDirectoryPath"])
    folder.mkdir(parents=True)
    assert run_hook(linked, event)["decision"] == "allow"
    target.write_text("changed\n")
    group = json.loads((linked / ".agents/hooks.json").read_text())["genesis-safety-guards"]
    post = group["PostToolUse"][0]["hooks"][0]
    event["hookEventName"] = "PostToolUse"
    queue = folder / ".genesis-notes.jsonl"
    for ident in ("other", "fixture"):
        event["toolCall"]["id"] = ident
        output = subprocess.check_output(
            ["/bin/sh", "-c", post["command"]], input=json.dumps(event), cwd=linked, text=True, timeout=post["timeout"],
        )
        assert json.loads(output) == {}
        reported = queue.exists() and target.name in queue.read_text()
        assert reported == (ident == "fixture")


@pytest.mark.parametrize("dispatched", [False, True])
def test_secrets_remain_blocked_even_with_claude_opt_out(repos, monkeypatch, dispatched):
    _, linked = repos
    config = Path(os.environ["GENESIS_HOME"]) / "config/genesis.yaml"
    config.parent.mkdir(parents=True)
    config.write_text("hooks:\n  asks:\n    secrets_env: off\n")
    monkeypatch.setenv("GENESIS_CC_SESSION", str(int(dispatched)))
    assert "secrets.env" in run_hook(linked, payload(linked, "run_command", CommandLine="cat secrets.env"))["reason"]


@pytest.mark.parametrize("args", [{}, {"Path": "local"}])
@pytest.mark.parametrize("legacy", [False, True])
def test_unknown_notice_drains_once(repos, args, legacy):
    primary, linked = repos
    if legacy:
        (primary / "scripts/hooks/antigravity_lifecycle.py").unlink()
    event = payload(linked, "new_tool", **args)
    Path(event["artifactDirectoryPath"]).mkdir(parents=True)
    for _ in range(2):
        assert run_hook(linked, event) == {"decision": "allow"}
    config = json.loads((linked / ".agents/hooks.json").read_text())
    group = config["genesis-safety-guards"]
    assert group["PreToolUse"][0]["matcher"] == "*"
    event.update(hookEventName="PreInvocation", invocationNum=1)

    def drain():
        return json.loads(subprocess.check_output(
            ["/bin/sh", "-c", group["PreInvocation"][0]["command"]],
            input=json.dumps(event), cwd=linked / ".agents", text=True, timeout=15,
        ))

    result = drain()
    assert set(result) == {"injectSteps"}
    steps = result["injectSteps"]
    assert set(steps[0]) == {"systemMessage"} and set(steps[0]["systemMessage"]) == {"systemMessage"}
    assert len(steps) == 1 and "new_tool" in steps[0]["systemMessage"]["systemMessage"]
    assert drain() == {}
