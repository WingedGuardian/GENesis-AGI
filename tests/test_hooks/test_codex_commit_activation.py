"""Ordinary project review activation through the shipped Bash declaration."""

import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from tests.test_hooks.test_codex_commit_review import event, isolated_env, prepare_case
from tests.test_hooks.test_codex_review_stop import adapter  # noqa: F401
from tests.test_hooks.test_reflection_gate import _git, home, repo  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
HOOK = tomllib.loads((ROOT / ".codex/config.toml").read_text())["hooks"]["PreToolUse"][0]["hooks"][0]
FLAG = "GENESIS_CODEX_COMMIT_REVIEW"
PIN = "GENESIS_CODEX_POST_COMMIT_"


def install(primary):
    (primary / ".venv").symlink_to(Path(sys.executable).absolute().parent.parent, target_is_directory=True)
    (primary / "scripts").symlink_to(ROOT / "scripts", target_is_directory=True)
    hooks = primary / ".git/hooks"
    for name in ("post-commit", "review_marker_storage.py"):
        shutil.copy2(ROOT / "scripts/hooks" / name, hooks / name)
    return hooks / "post-commit"


def invoke(primary, payload, env):
    return subprocess.run(
        ["bash", "-c", HOOK["command"]], input=json.dumps(payload), cwd=primary,
        text=True, env=env, timeout=32, capture_output=True,
    )


def pin(env, hook):
    env[PIN + "PATH"] = str(hook)
    env[PIN + "SHA256"] = hashlib.sha256(hook.read_bytes()).hexdigest()


@pytest.mark.parametrize("args", [
    ["-a"], ["-qam", "test"], ["--all"], ["--include", "f.py"], ["--only"],
    ["-p"], ["--interactive"], ["--patc"], ["--inte"], ["f.py"], ["--", "f.py"],
    ["--pathspec-from-file=paths"], ["--pathspec-from-f=paths"], ["--gpg-sign", "-a"],
    ["--gpg-sign", "f.py"], ["-Skey", "-i"], ["--fixup=reword:HEAD"], ["--unknown"],
    ["--gpg-sign", "-m", "another message"],
])
def test_active_selection_refused(repo, home, monkeypatch, args):  # noqa: F811
    install(repo)
    prepare_case("current", repo, home, monkeypatch)
    (repo / "f.py").write_text("value = 99\n")
    payload = event(repo, "-m", "fixture", *args)
    result = invoke(repo, payload, isolated_env(home) | {FLAG: "1"})
    assert result.returncode == 2 and "staged-only" in result.stderr and not result.stdout


@pytest.mark.parametrize("args", [
    ["-qsm", "message with [scope]"], ["-m", "-a"], ["-mtext", "--amend"],
    ["--author=test", "--message", "f.py"], ["--no-edit", "--amend"], ["--gpg-sign=key"],
    ["-Skey", "-F", "msg"], ["--allow-empty", "--cleanup=verbatim", "-F", "file"],
])
def test_active_index_only_forms(adapter, tmp_path, args):  # noqa: F811
    calls = []
    assert adapter.decide(event(tmp_path, *args), staged_only=True,
                          check_commit=lambda *_: calls.append(True)) is None
    assert calls == [True]


def test_active_non_commit_and_unresolved_words(repo, home, monkeypatch):  # noqa: F811
    install(repo)
    env = isolated_env(home)
    payload = event(repo, *prepare_case("current", repo, home, monkeypatch))
    for suffix in (" -a", " -m $MESSAGE", " -m *", " -m {one,two}", " -m $MESSAGE --dry-run"):
        action = event(repo)
        action["tool_input"]["command"] += suffix
        result = invoke(repo, action, env | {FLAG: "1"})
        assert result.returncode == 2 and "staged-only" in result.stderr
    assert invoke(repo, event(repo, "-am", "fixture"), env).returncode == 0
    payload["tool_input"]["command"] = "git status --short"
    assert invoke(repo, payload, env | {FLAG: "1"}).returncode == 0
    assert invoke(repo, event(repo, "--dry-run", "-a"), env | {FLAG: "1"}).returncode == 0


@pytest.mark.parametrize(("case", "reason"), [
    ("missing", "without review"), ("current", None), ("docs", None),
    ("stale", "without review"), ("insufficient-depth", "depth"),
    ("owes-reflection", "owes a round reflection"), ("terminal-reflection", None),
    ("approval", "stop and raise this with the owner"),
])
def test_shipped_review_decisions(repo, home, monkeypatch, case, reason):  # noqa: F811
    install(repo)
    payload = event(repo, *prepare_case(case, repo, home, monkeypatch))
    env = isolated_env(home)
    if case == "missing":
        assert invoke(repo, payload, env).returncode == 0
    result = invoke(repo, payload, env | {FLAG: "1"})
    assert result.returncode == (2 if reason else 0), result
    if reason:
        assert reason in result.stderr and not result.stdout
    if case == "missing":
        assert invoke(repo, payload, env).returncode == 0


@pytest.mark.parametrize("case", [
    "missing", "nonexec", "helper", "helper-drift", "unusable", "changed-epoch",
    "invalid", "empty", "dispatched", "builder", "custom", "custom-drift", "wrong-path",
    "missing-pin", "missing-path", "bad-pin", "other-target",
])
def test_target_capability(repo, home, tmp_path, monkeypatch, case):  # noqa: F811
    hook = install(repo)
    target = tmp_path / "target"
    _git(repo, "worktree", "add", "-qb", "selected", str(target))
    payload = event(target, *prepare_case("current", target, home, monkeypatch))
    payload["cwd"] = str(repo)
    env = isolated_env(home) | {FLAG: "1"}
    helper = hook.with_name("review_marker_storage.py")
    if case == "missing":
        hook.unlink()
    elif case == "nonexec":
        hook.chmod(0o600)
    elif case == "helper":
        helper.unlink()
    elif case == "helper-drift":
        helper.write_text("# fixture drift")
    elif case == "unusable":
        Path(_git(target, "rev-parse", "--path-format=absolute", "--git-path", "logs/HEAD").strip()).unlink()
    elif case == "changed-epoch":
        hook.rename(hook.with_suffix(".saved"))
        _git(target, "commit", "--only", "--allow-empty", "-qm", "retain index and old marker")
        hook.with_suffix(".saved").rename(hook)
    elif case in {"invalid", "empty"}:
        env[FLAG] = "yes" if case == "invalid" else ""
    elif case in {"dispatched", "builder"}:
        env["GENESIS_CC_SESSION" if case == "dispatched" else "GENESIS_BUILDER_KEY"] = "1"
    elif case == "other-target":
        _git(repo, "config", "extensions.worktreeConfig", "true")
        _git(target, "config", "--worktree", "core.hooksPath", str(tmp_path / "missing hooks"))
    else:
        custom = tmp_path / "custom hooks/post-commit"
        custom.parent.mkdir()
        custom.write_text('#!/bin/sh\nexec "' + str(hook) + '"\n')
        custom.chmod(0o700)
        _git(repo, "config", "core.hooksPath", str(custom.parent))
        pin(env, custom)
        if case == "custom-drift":
            custom.write_text("#!/bin/sh\nexit 0\n")
        elif case == "wrong-path":
            env[PIN + "PATH"] = str(hook)
        elif case == "missing-path":
            del env[PIN + "PATH"]
        elif case == "missing-pin":
            del env[PIN + "SHA256"]
        elif case == "bad-pin":
            env[PIN + "SHA256"] = "xyz"
    result = invoke(repo, payload, env)
    assert result.returncode == (0 if case == "custom" else 2), result
    if case != "custom":
        assert "BLOCKED" in result.stderr
    else:
        subprocess.run(
            ["git", "commit", "-qm", "fixture custom callback"], env=env, cwd=target, check=True, timeout=10,
        )
        assert not list((home / ".genesis/review_markers").glob("*.json"))


def test_linked_launcher_with_external_metadata_refuses(repo, tmp_path, home, monkeypatch):  # noqa: F811
    install(repo)
    _git(repo, "init", "-q", "--separate-git-dir", str(tmp_path / "metadata"))
    launcher = tmp_path / "launcher"
    _git(repo, "worktree", "add", "-qb", "launcher", str(launcher))
    payload = event(repo, *prepare_case("current", repo, home, monkeypatch))
    payload["cwd"] = str(launcher)
    result = invoke(launcher, payload, isolated_env(home) | {FLAG: "1"})
    assert result.returncode == 2 and "review guard unavailable" in result.stderr


def test_outer_timeout_allows_the_shared_request_budget(adapter):  # noqa: F811
    assert HOOK["timeout"] > adapter.requests._MERGE_GATE_BUDGET_S
    assert HOOK["onFailure"] == "block"


@pytest.mark.parametrize("which", ["first", "second"])
def test_staged_diff_error_refuses_active_commit(repo, home, monkeypatch, tmp_path, which):  # noqa: F811
    install(repo)
    payload = event(repo, *prepare_case("missing", repo, home, monkeypatch))
    env = isolated_env(home) | {FLAG: "1"}
    git = tmp_path / "git"
    env["RAW_PROBE"] = str(tmp_path / "first-read")
    env["FAIL_READ"] = which
    git.write_text(
        '#!/bin/sh\ncase " $* " in *" --raw "*)\n'
        '  if [ "$FAIL_READ" = first ] || [ -f "$RAW_PROBE" ]; then exit 1; fi\n'
        '  touch "$RAW_PROBE" ;;\nesac\n'
        f'exec {shlex.quote(shutil.which("git", path=env["PATH"]))} "$@"\n'
    )
    git.chmod(0o700)
    env["PATH"] = str(tmp_path) + os.pathsep + env["PATH"]
    result = invoke(repo, payload, env)
    assert result.returncode == 2 and "staged" in result.stderr, result
    if which == "second":
        assert Path(env["RAW_PROBE"]).exists()
    evidence = home / "review.txt"
    evidence.write_text("Scope Check: CLEAN\n" + "fixture.py:1 reviewed fixture.\n" * 25)
    marked = subprocess.run(
        [sys.executable, str(ROOT / "scripts/review_state.py"), "mark", "--agent-output", str(evidence)],
        cwd=repo, env=env | {"GENESIS_REQUIRE_REVIEW_EPOCH": "1"}, text=True, capture_output=True, timeout=15,
    )
    assert marked.returncode != 0 and "staged diff" in marked.stderr
    assert not list((home / ".genesis/review_markers").glob("*.json"))


def test_strict_mark_refuses_failed_full_patch(repo, home, monkeypatch, tmp_path):  # noqa: F811
    prepare_case("missing", repo, home, monkeypatch)
    env = isolated_env(home)
    git = tmp_path / "git"
    git.write_text(
        '#!/bin/sh\ncase "$*" in *"--no-textconv --cached") echo partial; exit 1 ;; esac\n'
        f'exec {shlex.quote(shutil.which("git", path=env["PATH"]))} "$@"\n'
    )
    git.chmod(0o700)
    env["PATH"] = str(tmp_path) + os.pathsep + env["PATH"]
    evidence = home / "review.txt"
    evidence.write_text("Scope Check: CLEAN\n" + "fixture.py:1 reviewed fixture.\n" * 25)
    cmd = [sys.executable, str(ROOT / "scripts/review_state.py"), "mark", "--agent-output", str(evidence)]
    result = subprocess.run(cmd, cwd=repo, env=env | {"GENESIS_REQUIRE_REVIEW_EPOCH": "1"},
                            text=True, capture_output=True, timeout=15)
    assert result.returncode != 0 and "staged diff" in result.stderr
    assert not list((home / ".genesis/review_markers").glob("*.json"))
    subprocess.run(cmd, cwd=repo, env=env, check=True, capture_output=True, timeout=15)


@pytest.mark.parametrize("failure", [
    "import", "crash", "malformed", "advisory", "empty", "old", "silent-child", "no-input", "notes-only",
])
def test_shipped_checker_transport(repo, home, monkeypatch, failure):  # noqa: F811
    install(repo)
    payload = event(repo, *prepare_case("current", repo, home, monkeypatch))
    # Replace the fixture symlink before modifying any source in this checkout.
    scripts = repo / "scripts"
    scripts.unlink()
    scripts.mkdir()
    for source in (ROOT / "scripts").glob("*.py"):
        shutil.copyfile(source, scripts / source.name)
    shutil.copytree(ROOT / "scripts/hooks", scripts / "hooks", ignore=shutil.ignore_patterns("__pycache__"))
    if failure in {"empty", "old"}:
        (scripts / "hooks/codex_review_stop.py").write_text("" if failure == "empty" else "print('allow')")
    elif failure == "import":
        with (scripts / "review_state.py").open("a") as stream:
            stream.write("\nif sys.argv[0].endswith('review_enforcement_commit.py'):\n"
                         "    raise ImportError('child dependency fixture')\n")
    else:
        advisory = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "fixture note"}}
        confirmed = json.loads(json.dumps(advisory))
        confirmed["hookSpecificOutput"]["permissionDecision"] = "allow"
        stub = {"crash": "raise SystemExit(1)", "malformed": "print('{}')",
                "silent-child": "pass", "no-input": "sys.stdin.close(); main()",
                "notes-only": f"print({json.dumps(advisory)!r})",
                "advisory": f"print({json.dumps(confirmed)!r})"}[failure]
        (scripts / "review_enforcement_commit.py").write_text(
            (ROOT / "scripts/review_enforcement_commit.py").read_text().split('if __name__ == "__main__":', 1)[0]
            + '\nif __name__ == "__main__":\n    ' + stub + '\n'
        )
    result = invoke(repo, payload, isolated_env(home) | {FLAG: "1"})
    if failure == "advisory":
        assert result.returncode == 0 and "fixture note" in result.stdout, result
    else:
        assert result.returncode == 2 and not result.stdout, result
        if failure == "import":
            assert "could not load review_state" in result.stderr
