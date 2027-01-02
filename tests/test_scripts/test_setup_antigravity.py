"""Reconcile only reserved exact Antigravity grants. Never use a real CLI home."""

import json
import os
import shutil
import subprocess
import sys

import pytest

from scripts import setup_antigravity as setup

READ = "mcp(genesis-memory/memory_recall)"
STALE = "mcp(genesis-memory/memory_store)"
OTHER = ["bash(*)", "mcp(other/foo)", "mcp(genesis-memory/*)", "mcp(genesis-extra/foo)", "mcp(*)"]


@pytest.fixture
def paths(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    monkeypatch.delenv("GENESIS_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    path = tmp_path / ".gemini/antigravity-cli/settings.json"
    glob = tmp_path / ".gemini/config/mcp_config.json"
    return path, glob


def install(root):
    (root / "scripts").mkdir(parents=True)
    for name in ("setup_antigravity.py", "antigravity_json.py", "codex_external_mcp.py"):
        shutil.copy(setup.ROOT / "scripts" / name, root / "scripts")
    (root / "src").symlink_to(setup.ROOT / "src")
    (root / "config").mkdir()
    shutil.copy(setup.POLICY, root / "config")
    return root / "scripts/setup_antigravity.py"


def invoke(home, *args, script=None):
    if not script:
        script = home / "install/scripts/setup_antigravity.py"
        if not script.exists():
            install(home / "install")
    return subprocess.run(
        [sys.executable, "-I", "-S", script, *args], cwd=home,
        env={"HOME": str(home), "PATH": "/usr/bin:/bin"}, capture_output=True, text=True, timeout=10,
    )


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    path.write_text(json.dumps(value))
    path.chmod(0o600)


def grants(path):
    return json.loads(path.read_text())["permissions"]["allow"]


def test_cli_cycle(tmp_path, paths):
    path, _ = paths
    assert invoke(tmp_path, "--remove").returncode == 0
    assert invoke(tmp_path, "--check").returncode == 1
    assert invoke(tmp_path, "--dry-run").returncode == 0
    assert not (tmp_path / ".gemini").exists() and not (tmp_path / ".genesis").exists()
    assert invoke(tmp_path).returncode == 0
    assert path.stat().st_mode & 0o777 == 0o600
    assert grants(path) == sorted(f"mcp({s}/{n})" for s, v in setup.read_policy(setup.POLICY).items()
                                  for n in v["preapproved"])
    assert READ in grants(path) and STALE not in grants(path)
    before = path.stat()
    assert invoke(tmp_path, "--check").returncode == invoke(tmp_path).returncode == 0
    assert invoke(tmp_path, "--dry-run", "--remove").returncode == 0
    assert path.stat() == before
    assert invoke(tmp_path, "--remove").returncode == 0
    assert grants(path) == []


def test_preserve_user_content_and_backup(tmp_path, paths):
    path, _ = paths
    save(path, {"permissions": {"allow": [READ, *OTHER, STALE, READ, "mcp(genesis-memory/gone)",
                                          "mcp(genesis-health/old-tool.v2)", "mcp(genesis-memory/2old)"],
                                "ask": ["bash(test)"], "extra": 1}, "name": "Café", "value": 0.3})
    path.chmod(0o640)
    original = path.read_bytes()
    assert setup.setup(tmp_path) == 0
    assert path.stat().st_mode & 0o777 == 0o640
    backup, = tmp_path.glob(".genesis/deploy-backups/*/settings.json")
    assert backup.read_bytes() == original and backup.stat().st_mode & 0o777 == 0o600
    assert grants(path)[:len(OTHER)] == OTHER and grants(path).count(READ) == 1
    assert STALE not in grants(path) and "mcp(genesis-memory/gone)" not in grants(path)
    assert setup.setup(tmp_path, remove=True) == 0
    expected = json.loads(original)
    expected["permissions"]["allow"] = OTHER
    assert json.loads(path.read_text()) == expected


@pytest.mark.parametrize("existing", [False, True])
def test_backup_syncs_every_directory_entry_it_needs(tmp_path, monkeypatch, existing):
    base = tmp_path / "a" / "b"
    if existing:
        (base / "deploy-backups").mkdir(parents=True)
    monkeypatch.setenv("GENESIS_HOME", str(base))
    synced = []
    real = setup._sync_directory
    monkeypatch.setattr(setup, "_sync_directory", lambda p: (synced.append(p), real(p)))
    setup._backup(tmp_path, b"{}")
    backup, = (base / "deploy-backups").glob("*/settings.json")
    assert backup.read_bytes() == b"{}"
    assert not list((base / "deploy-backups").glob("*/*.partial"))
    # The backup's own directory holds the renamed file's entry, deploy-backups
    # the backup directory's and its parent deploy-backups'; each directory this
    # call created has its entry synced too, up to the first that already existed.
    expected = [backup.parent, base / "deploy-backups", base]
    assert synced == (expected if existing else [*expected, tmp_path / "a", tmp_path])


def test_backup_takes_its_name_only_once_synced(tmp_path, monkeypatch):
    monkeypatch.setenv("GENESIS_HOME", str(tmp_path))
    real = setup._sync
    seen = []

    def check(fd, data):
        seen.extend((tmp_path / "deploy-backups").glob("*/settings.json"))
        real(fd, data)

    monkeypatch.setattr(setup, "_sync", check)
    setup._backup(tmp_path, b"{}")
    # While the data is being written nothing carries the backup's real name,
    # so a crash mid-write cannot leave a truncated file that looks complete.
    assert seen == []
    assert len(list((tmp_path / "deploy-backups").glob("*/settings.json"))) == 1


def test_failed_backup_write_leaves_no_partial_copy(tmp_path, monkeypatch):
    monkeypatch.setenv("GENESIS_HOME", str(tmp_path))

    def fail(fd, data):
        os.close(fd)
        raise OSError("disk full")

    monkeypatch.setattr(setup, "_sync", fail)
    with pytest.raises(OSError, match="disk full"):
        setup._backup(tmp_path, b"{}")
    assert list((tmp_path / "deploy-backups").iterdir()) == []


@pytest.mark.parametrize("kind", ["ask", "deny"])
@pytest.mark.parametrize("rule", [READ, "mcp(genesis-memory/*)", "mcp(*)", "mcp(genesis-*/memory_*)"])
def test_restrictions_take_priority(tmp_path, paths, kind, rule):
    path, _ = paths
    save(path, {"permissions": {kind: [rule], "allow": [READ, STALE]}})
    assert setup.setup(tmp_path) == 0
    assert READ not in grants(path) and STALE not in grants(path)
    assert json.loads(path.read_text())["permissions"][kind] == [rule]


@pytest.mark.parametrize("problem", [
    "bad", "[]", "null", '{"secret":"sensitive","secret":0}', '{"x":NaN}', '{"x":1e900}',
    '{"x":0.0000000000000000123456789123456789}', '{"permissions":null}',
    '{"permissions":{"ask":[1]}}', '{"permissions":{"allow":{}}}', '{"permissions":{"deny":"sensitive"}}',
])
def test_invalid_input_is_untouched(tmp_path, paths, problem):
    path, _ = paths
    path.parent.mkdir(parents=True)
    path.write_text(problem)
    path.chmod(0o600)
    result = invoke(tmp_path)
    assert result.returncode == 2 and "sensitive" not in result.stderr + result.stdout
    assert path.read_text() == problem


@pytest.mark.parametrize("bad", ["symlink", "hardlink", "writable", "fifo", "linked-directory"])
def test_unsafe_files(tmp_path, paths, bad):
    path, _ = paths
    target = tmp_path / "real"
    save(target, {})
    path.parent.mkdir(parents=True)
    if bad == "symlink":
        path.symlink_to(target)
    elif bad == "hardlink":
        path.hardlink_to(target)
    elif bad == "writable":
        save(path, {})
        path.chmod(0o666)
    elif bad == "fifo":
        os.mkfifo(path)
    else:
        path.parent.rmdir()
        path.parent.symlink_to(tmp_path)
    assert invoke(tmp_path).returncode == 2
    assert target.read_text() == "{}"


@pytest.mark.parametrize("disabled", [False, True])
def test_global_collision_revokes_only_one_service(tmp_path, paths, disabled):
    path, glob = paths
    save(path, {"permissions": {"allow": [READ, *OTHER]}})
    save(glob, {"mcpServers": {"genesis-memory": {"disabled": disabled}}})
    glob.chmod(0o444)
    before = glob.read_bytes()
    assert setup.setup(tmp_path) == 1
    assert grants(path)[:len(OTHER)] == OTHER
    assert READ not in grants(path) and "mcp(genesis-health/health_status)" in grants(path)
    assert glob.read_bytes() == before
    assert setup.setup(tmp_path, check=True) == 1
    glob.chmod(0o600)
    save(glob, {"mcpServers": []})
    assert setup.setup(tmp_path) == 1
    assert grants(path) == OTHER
    save(glob, {"mcpServers": {"other": {}}})
    glob.chmod(0o444)
    assert setup.setup(tmp_path) == 0
    assert READ in grants(path)


@pytest.mark.parametrize("failure", ["existing", "create", "global", "backup", "replace"])
def test_competing_edits_and_io_errors(tmp_path, paths, monkeypatch, failure):
    path, glob = paths
    if failure != "create":
        save(path, {"old": True})

    def fail(*args, **kwargs):
        raise OSError("unavailable")

    publish = setup._publish
    reached = []

    def race(*args):
        if failure in ("existing", "create"):
            save(path, {"other": 1})
        if failure == "global":
            save(glob, {"mcpServers": {"genesis-memory": {}}})
        if failure == "replace":
            # Only the settings rename fails: the backup's own rename must
            # succeed, or the fault fires before publication is ever reached.
            monkeypatch.setattr(setup.os, "replace", fail)
        reached.append(failure)
        publish(*args)

    monkeypatch.setattr(setup, "_publish", race)
    if failure == "backup":
        monkeypatch.setattr(setup, "_backup", fail)
    # Pin the exception each fault must produce, so a recheck rejection cannot
    # stand in for the failed rename or backup this case injects.
    raised = (pytest.raises(OSError, match="unavailable") if failure in ("backup", "replace")
              else pytest.raises(ValueError, match="settings or configuration changed"))
    with raised:
        setup.setup(tmp_path)
    assert reached == ([] if failure == "backup" else [failure])
    expected = {"other": 1} if failure in ("existing", "create") else {"old": True}
    assert json.loads(path.read_text()) == expected
    assert not list(path.parent.glob(".genesis-*"))

def test_linked_setup_uses_primary_classification(tmp_path, paths):
    primary, linked = tmp_path / "primary", tmp_path / "linked"
    primary.mkdir()
    for args in (["init"], ["-c", "user.name=Fixture", "-c", "user.email=test@example.org",
                            "commit", "--allow-empty", "-m", "init"],
                 ["worktree", "add", "-b", "feature", linked]):
        subprocess.run(["git", "-C", primary, *args], check=True,
                       env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1"})
    install(primary)
    entry = install(linked)
    (linked / "config" / setup.POLICY.name).write_text("invalid")
    assert invoke(tmp_path, script=entry).returncode == 0
    assert READ in grants(paths[0])
    (primary / "config" / setup.POLICY.name).unlink()
    assert invoke(tmp_path, script=entry).returncode == 2
    (linked / ".git").write_text("gitdir: /missing-fixture-directory")
    assert invoke(tmp_path, "--help", script=entry).returncode == 0
    assert invoke(tmp_path, "--check", script=entry).returncode == 2
    assert invoke(tmp_path, "--remove", script=entry).returncode == 0
