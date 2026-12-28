"""Pinned app-server skill discovery, with an owned home and no model turn."""

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.test_hooks.native_codex import AppServer

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(
    os.environ.get("GENESIS_CODEX_NATIVE_TESTS") != "1", reason="opt-in pinned native skill discovery",
)


def test_actual_pinned_client_discovers_canonical_genesis_skills(tmp_path):
    binary = os.environ["GENESIS_CODEX_CLI_BIN"]
    assert subprocess.check_output([binary, "--version"], text=True).strip() == "codex-cli 0.177.4"
    assert hashlib.sha256(Path(binary).read_bytes()).digest() == bytes.fromhex(
        "3a06dba7 1debee8e 224a2456 767df200 81b94478 eae5341a f05a8ba5 f132885f"
    )
    home = tmp_path / "codex"
    home.mkdir(mode=0o700)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = {"HOME": str(tmp_path), "CODEX_HOME": str(home), "PATH": os.defpath}
    subprocess.run(["git", "init", "-q", str(workspace)], env=env, check=True)
    (home / "config.toml").write_text(
        'model="unused-owned-model"\napproval_policy="never"\nsandbox_mode="danger-full-access"\n'
        '[analytics]\nenabled=false\n[features]\nplugins=false\nremote_skills=false\n[agents]\nenabled=false\n'
    )
    names = {
        "build-session", "closing-session", "genesis-development",
        "revive-pr", "spec-session", "validating-merges",
    }
    sources = {name: ROOT / ".agents/skills" / name for name in sorted(names)}
    for name, source in sources.items():
        assert source.is_symlink()
        assert source.readlink() == Path(f"../../.claude/skills/{name}")
    digests = {
        name: hashlib.sha256((source / "SKILL.md").read_bytes()).hexdigest()
        for name, source in sources.items()
    }
    for name, source in sources.items():
        shutil.copytree(source.resolve(), workspace / ".claude/skills" / name)
    driver = AppServer(binary, tmp_path, env)
    evidence = {"source_sha256": digests}
    try:
        driver.initialize()
        before = driver.request("skills/list", {"cwds": [str(workspace)], "forceReload": True}, 2)
        baseline, = before["data"]
        assert Path(baseline["cwd"]) == workspace and not baseline["errors"]
        assert not any(s["name"] in names for s in baseline["skills"])
        (workspace / ".agents/skills").mkdir(parents=True)
        for name, source in sources.items():
            (workspace / ".agents/skills" / name).symlink_to(source.readlink(), target_is_directory=True)
        subprocess.run(["git", "add", ".agents", ".claude"], cwd=workspace, env=env, check=True)
        subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
             "commit", "-qm", "fixture skills"],
            cwd=workspace, env=env, check=True,
        )
        linked = tmp_path / "linked"
        subprocess.run(
            ["git", "worktree", "add", "-qb", "linked", str(linked)],
            cwd=workspace, env=env, check=True,
        )
        checkouts = {workspace: workspace, linked: linked, linked / ".claude": linked}
        after = driver.request("skills/list", {"cwds": list(map(str, checkouts)), "forceReload": True}, 3)
        assert {Path(row["cwd"]) for row in after["data"]} == checkouts.keys()
        for row in after["data"]:
            assert not row["errors"]
            found = [s for s in row["skills"] if s["name"] in names]
            assert len(found) == len(names) and {s["name"] for s in found} == names
            for skill in found:
                assert skill["enabled"] is True and skill["scope"] == "repo"
                name = skill["name"]
                loaded = Path(skill["path"])
                checkout = checkouts[Path(row["cwd"])]
                assert loaded.resolve() == checkout / ".claude/skills" / name / "SKILL.md"
                assert hashlib.sha256(loaded.read_bytes()).hexdigest() == digests[name]
        evidence.update(before=before, after=after)
        assert not (home / "auth.json").exists()
    finally:
        evidence["events"] = driver.events
        driver.close()
        (tmp_path / "native-skill-evidence.json").write_text(json.dumps(evidence, indent=2))
