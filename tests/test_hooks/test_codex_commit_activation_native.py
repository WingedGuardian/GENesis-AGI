"""Pin the shipped project review declaration on both native clients."""

import json
import os

import pytest

from scripts.ci.codex_qualification_readback import REFERENCE_VERSION
from tests.test_hooks.native_codex import (
    configure,
    fixture_provider,
    run_native,
    trust_fixture_hook,
)
from tests.test_hooks.test_codex_commit_activation import FLAG, ROOT, install
from tests.test_hooks.test_codex_commit_review import event, isolated_env, prepare_case
from tests.test_hooks.test_codex_native import native_binaries  # noqa: F401
from tests.test_hooks.test_reflection_gate import _git, _head, home, repo  # noqa: F401


@pytest.mark.skipif(os.environ.get("GENESIS_CODEX_NATIVE_TESTS") != "1", reason="opt-in native Codex")
@pytest.mark.parametrize("client", ["cli", "app"])
@pytest.mark.parametrize(("case", "reason"), [
    ("disabled", None), ("current", None), ("missing", "without review"),
    ("stale", "without review"), ("approval", "stop and raise this with the owner"),
    ("dependency", "review guard unavailable"), ("drift", "post-commit"), ("select", "staged-only"),
], ids=["disabled", "current", "missing", "stale", "approval", "dependency", "drift", "select"])
def test_project_commit(tmp_path, repo, home, monkeypatch, native_binaries, client, case, reason):  # noqa: F811
    binaries, versions = native_binaries
    assert versions[client] == REFERENCE_VERSION
    hook = install(repo)
    target = tmp_path / "selected"
    _git(repo, "worktree", "add", "-qb", "selected", str(target))
    setup = {"disabled": "missing", "drift": "current", "dependency": "current"}.get(case, case)
    args = prepare_case(setup, target, home, monkeypatch)
    if case == "select":
        (target / "f.py").write_text("value = 99\n")
        args.insert(0, "-a")
    if case == "drift":
        hook.with_name("review_marker_storage.py").unlink()
    if case == "dependency":
        (repo / "scripts").unlink()
    before, primary = _head(target), _head(repo)
    request = {
        "type": "function_call", "id": "fixture_exec", "call_id": "fixture_call", "name": "exec_command",
        "arguments": json.dumps({"cmd": event(target, *args)["tool_input"]["command"]}),
    }
    evidence = dict(client=client, case=case, versions=versions, before=before, primary=primary)
    try:
        with fixture_provider(request) as (url, requests):
            env = configure(tmp_path, url, "allow") | isolated_env(home)
            if case != "disabled":
                env[FLAG] = "1"
            workspace = tmp_path / "workspace"
            _git(repo, "worktree", "add", "-qb", "launcher", str(workspace))
            # An older linked launcher cannot silently downgrade the active entry.
            if case == "disabled":
                (workspace / "scripts").symlink_to(ROOT / "scripts", target_is_directory=True)
            config = tmp_path / "codex/config.toml"
            config.write_text(config.read_text().split("[[hooks.PreToolUse]]", 1)[0] + "".join(
                f"\n[projects.{json.dumps(str(path))}]\ntrust_level = 'trusted'\n" for path in (repo, workspace)
            ))
            (workspace / ".codex").mkdir()
            (repo / ".codex").mkdir()
            declaration = (ROOT / ".codex/config.toml").read_text().split("[[hooks.PreToolUse]]", 2)[1]
            (repo / ".codex/config.toml").write_text("[[hooks.PreToolUse]]" + declaration)
            evidence["trust"] = trust_fixture_hook(binaries["app"], tmp_path, env)
            events, stderr = run_native(binaries[client], client, tmp_path, env, evidence)
            evidence.update(events=events, requests=requests, stderr=stderr, after=_head(target))
    finally:
        (tmp_path / "native-evidence.json").write_text(json.dumps(evidence, indent=2))
    assert len(requests) == 2 and _head(repo) == primary and _head(workspace) == primary
    assert (evidence["after"] == before) == bool(reason), events
    markers = list((home / ".genesis/review_markers").glob("*.json"))
    assert bool(markers) == (case in {"stale", "approval", "drift", "dependency", "select"})
    if reason:
        assert reason in json.dumps(events) + stderr
