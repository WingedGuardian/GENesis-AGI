"""Exercise shipped lifecycle blocks and workspace commands under a disposable HOME."""

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import setup_antigravity as setup
from tests.test_scripts._update_source import update_text
from tests.test_scripts.test_setup_antigravity import READ, STALE, grants, install, save
from tests.test_scripts.test_update_success_records import _block, _history_db, _no_delta_block

ROOT = Path(__file__).resolve().parents[2]
SERVERS = json.loads((ROOT / ".agents/mcp_config.json").read_text())["mcpServers"]


@pytest.fixture
def home(tmp_path):
    tmp_path.chmod(0o700)
    root = tmp_path / "genesis"
    install(root)
    venv = root / ".venv/bin"
    venv.mkdir(parents=True)
    (venv / "python").symlink_to(sys.executable)
    return tmp_path


def run(home, script, **extra):
    env = {
        "HOME": str(home), "GENESIS_ROOT": str(home / "genesis"), "REPO_DIR": str(home / "genesis"),
        "VENV_PYTHON": sys.executable, "VENV_DIR": str(home / "genesis/.venv"),
        "GENESIS_DEPLOY_SUMMARY": str(home / "summary"), "GENESIS_INSTALL_ANTIGRAVITY": "1",
        "PATH": "/usr/bin:/bin", "DRY_RUN": "false", **extra,
    }
    return subprocess.run(["bash", "-euc", script], env=env, cwd=home, text=True,
                          capture_output=True, timeout=20, check=True).stdout


def settings(home):
    return home / ".gemini/antigravity-cli/settings.json"


def step(name, marker):
    return _block((ROOT / f"scripts/{name}.sh").read_text(), "antigravity-" + marker)


def test_real_install_bootstrap_and_remove(home):
    path = settings(home)
    run(home, step("install", "install"), GENESIS_INSTALL_ANTIGRAVITY="0")
    assert not path.exists()
    run(home, step("install", "install"))
    assert READ in grants(path)
    save(path, {"permissions": {"allow": [STALE, "mcp(other/name)"]}})
    run(home, step("bootstrap", "bootstrap"))
    assert READ in grants(path) and STALE not in grants(path)
    text = (ROOT / "scripts/uninstall.sh").read_text()
    plan = text[text.index('echo "  [3/6] Removal plan:'):text.index('echo "  [5/6] Removing Genesis...')]
    preview = run(home, "log() { :; }\n" + plan, DRY_RUN="true", MODE="genesis-only", HAS_GENESIS="true", HAS_CONTAINER="false",
                  HAS_GUARDIAN="false", INTERACTIVE="false")
    assert "Antigravity user settings" in preview
    assert READ in grants(path)
    run(home, step("uninstall", "remove"))
    assert grants(path) == ["mcp(other/name)"]


@pytest.mark.parametrize("current", [True, False])
def test_bootstrap_never_publishes_under_updater(home, current):
    run(home, step("bootstrap", "bootstrap"), GENESIS_BOOTSTRAP_UPDATE_PID="123",
        GENESIS_ANTIGRAVITY_SETUP_AFTER_HEALTH=str(int(current)))
    assert not settings(home).exists()
    assert (home / "summary").exists() is not current


def test_optional_participation(home, monkeypatch):
    monkeypatch.delenv("GENESIS_INSTALL_ANTIGRAVITY", raising=False)
    monkeypatch.setenv("PATH", str(home))
    monkeypatch.setattr(setup.platform, "system", lambda: "Linux")
    monkeypatch.setattr(setup.platform, "machine", lambda: "x86_64")
    assert not setup.participating(home)
    managed = home / ".local/share/genesis/harnesses/bin/agy"
    managed.parent.mkdir(parents=True)
    managed.touch()
    assert setup.participating(home)
    monkeypatch.setattr(setup.platform, "machine", lambda: "aarch64")
    assert not setup.participating(home)


def helpers():
    return _block(update_text(), "success-degraded-subsystems") + '\n_metadata_python() { echo "$VENV_PYTHON"; }\n'


@pytest.mark.parametrize("stopped,invalid", [(True, False), (False, True), (False, False)])
def test_full_update_publishes_after_health_only(home, stopped, invalid):
    update = (ROOT / "scripts/update.sh").read_text()
    assert update.rindex("\ntrap - ERR INT TERM\n") < update.index("# BEGIN antigravity-post-health")
    assert "GENESIS_ANTIGRAVITY_SETUP_AFTER_HEALTH=1" in update
    if invalid:
        save(settings(home), {"permissions": []})
    script = helpers() + "_p6_degraded=other\n" + step("update", "post-health") + '\necho "ROW=$_p6_degraded"'
    out = run(home, script, _p6_server_not_restarted=str(stopped).lower())
    assert out.splitlines()[-1] == ("ROW=other,antigravity_setup" if invalid else "ROW=other")
    if stopped:
        assert not settings(home).exists()
    elif not invalid:
        assert READ in grants(settings(home))


@pytest.mark.parametrize("health,running,invalid,prior,expected", [
    (True, True, False, "antigravity_setup,bridge", "bridge"),
    (True, True, False, "antigravity_setup,harness_pins", "harness_pins"),
    (True, True, True, "bridge", "antigravity_setup,bridge"),
    (True, True, False, "bridge", None),
    (False, True, False, "antigravity_setup", None),
    (True, False, False, "antigravity_setup", None),
])
def test_retry_on_same_head(home, health, running, invalid, prior, expected):
    db = home / "genesis/data/genesis.db"
    _history_db(db)
    with sqlite3.connect(db) as con:
        con.execute("INSERT INTO update_history (status,new_commit,degraded_subsystems,started_at) "
                    "VALUES ('success','abc',?,'2026-01-01')", (prior,))
    if invalid:
        save(settings(home), {"permissions": []})
    script = (
        _block(update_text(), "deploy-outcome-probes") + helpers()
        + f"_server_health_ok() {{ return {int(not health)}; }}\n"
        + '_record_update_history() { echo "RECORD[$3]"; }\n'
        + f"WERE_RUNNING=({'genesis-server' if running else ''})\n"
        + "HOST_CC_DEGRADED=''\nPRE_UPDATE_DEGRADED=''\nNEW_COMMIT=abc\n"
        + _no_delta_block(update_text())
    )
    out = run(home, script)
    rows = [line for line in out.splitlines() if line.startswith("RECORD[")]
    assert rows == ([] if expected is None else [f"RECORD[{expected}]"])
    assert settings(home).exists() == (health and running)
    if health and running:
        skipped = run(home, script, GENESIS_INSTALL_ANTIGRAVITY="0")
        assert "RECORD[" not in skipped and "recovered" not in skipped
    if "antigravity_setup" in prior:
        other = run(home, script.replace("HOST_CC_DEGRADED=''", "HOST_CC_DEGRADED=container_cc_sync"),
                    GENESIS_INSTALL_ANTIGRAVITY="0")
        assert "RECORD[container_cc_sync" in other and "antigravity_setup" in other


def test_manifest_matches_policy_and_launches_from_nested_link(home):
    policy = setup.read_policy(setup.POLICY)
    assert SERVERS.keys() == policy.keys()
    root = home / "genesis"
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1"}
    linked = root / "linked tree"
    for args in (["init"], ["-c", "user.name=Fixture", "-c", "user.email=test@example.org",
                            "commit", "--allow-empty", "-m", "init"], ["worktree", "add", "-b", "test", linked]):
        subprocess.run(["git", "-C", root, *args], env=env, check=True)
    install(linked)
    for tree in (root, linked):
        for name in ("antigravity_workspace.py", "codex_owner_mcp.py"):
            (tree / "scripts" / name).write_bytes((ROOT / "scripts" / name).read_bytes())
    stub = root / ".claude/mcp/run-mcp-server"
    stub.parent.mkdir(parents=True)
    stub.write_text('#!/bin/sh\necho "$*"\n')
    stub.chmod(0o755)
    env.update(GIT_DIR=str(home / "wrong"), GENESIS_CC_SESSION="1")
    for server, config in SERVERS.items():
        assert set(config) == {"command", "args", "tools"}
        assert config["tools"] == {n: {"eager": True} for n in policy[server]["eager"]}
        name = server.removeprefix("genesis-")
        for cwd in (root, root / "config", linked / "config"):
            result = subprocess.run([config["command"], *config["args"]], cwd=cwd, env=env, text=True,
                                    capture_output=True, check=True, timeout=10)
            if name in {"memory", "health"}:
                assert result.stdout.strip() == f"--antigravity external --server {name}"
            else:
                assert "not available" in result.stderr and not result.stdout
