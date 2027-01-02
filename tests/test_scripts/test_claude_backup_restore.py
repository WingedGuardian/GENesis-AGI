"""Tests for Claude Code config backup/restore, verified-pool auth, and 5-key placement (#5298)."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from tests.test_scripts.test_backup_dated_snapshots import (
    _BACKUP,
    _RESTORE,
    _fresh_restore_env,
    _gpg,
    _repo,
    _run_local,
)
from tests.test_scripts.test_backup_dated_snapshots import backup_env as backup_env


def _fresh_home(tmp_path: Path, name: str = "fresh") -> Path:
    fresh = tmp_path / name
    (fresh / ".genesis").mkdir(parents=True)
    (fresh / "genesis").mkdir()
    (fresh / "tmp").mkdir()
    (fresh / ".gnupg").mkdir(mode=0o700)
    return fresh


def _copy_without_db(repo: Path, dst: Path) -> Path:
    shutil.copytree(repo, dst, ignore=shutil.ignore_patterns(".git", "data", "secrets", "identity"))
    return dst


def test_retained_claude_backup_old_passphrase_rejected_from_verified_snapshot(
    backup_env, tmp_path  # noqa: F811
):
    """A retained claude_backup copy made under an old passphrase, with no live
    ~/.claude files, must not reach a verified snapshot."""
    home, gd = backup_env["home"], backup_env["gd"]
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    claude_md = home / ".claude" / "CLAUDE.md"
    claude_md.parent.mkdir(parents=True, exist_ok=True)
    claude_md.write_text("# user instructions\n")

    # 1. Seed a retained claude_backup copy encrypted under the old passphrase.
    base_env = {
        "GENESIS_HOME": str(home / ".genesis"),
        "GENESIS_BACKUP_NAS_HOST": "claude-verify-fixture",
        "GENESIS_BACKUP_TIER2_BACKEND": "local",
        "GENESIS_BACKUP_LOCAL_PATH": str(offsite),
        "GENESIS_BACKUP_PASSPHRASE": "oldpass",
    }
    first = _run_local(backup_env, offsite, base_env)
    assert first.returncode == 0, first.stdout + first.stderr
    assert (_repo(backup_env) / "claude_backup" / "CLAUDE.md.gpg").is_file()

    # 2. Remove all live ~/.claude candidate files so §6h keeps the old-passphrase copy.
    claude_md.unlink()

    # 3. Commission verified pool under the NEW passphrase and run backup.
    captures = home / "verified-captures"
    verified_env = base_env | {
        "GENESIS_BACKUP_PASSPHRASE": "newpass",
        "GENESIS_BACKUP_TRANSCRIPT_POOL": "verified",
        "GENESIS_BACKUP_TRANSCRIPT_CAPTURE_DIR": str(captures),
    }
    subprocess.run(
        ["bash", str(_BACKUP.with_name("transcript_pool_migration.sh")), "commission"],
        env=verified_env | {"HOME": str(home), "GENESIS_DIR": str(gd), "PATH": os.environ["PATH"]},
        check=True,
        capture_output=True,
    )

    host = offsite / "Genesis" / "claude-verify-fixture"
    before_complete = sorted(p.parent.name for p in host.glob("*/COMPLETE"))

    second = _run_local(backup_env, offsite, verified_env)
    status2 = json.loads((home / ".genesis" / "backup_status.json").read_text())
    assert status2["offsite_confirmed"] is False, status2
    assert status2["tier2_status"] != "ok", status2
    assert "cannot be read with the current passphrase" in second.stdout, second.stdout[-3000:]
    after_complete = sorted(p.parent.name for p in host.glob("*/COMPLETE"))
    assert after_complete == before_complete, after_complete


def test_claude_restore_masks_modes_to_owner_only_and_preserves_dir_perms(
    backup_env, tmp_path  # noqa: F811
):
    """Recorded modes keep owner bits only (& 0700) and existing dir perms stay unchanged."""
    home = backup_env["home"]
    claude_dir = home / ".claude"
    (claude_dir / "hooks").mkdir(parents=True, exist_ok=True)
    (claude_dir / "skills" / "demo" / "references").mkdir(parents=True, exist_ok=True)

    md = claude_dir / "CLAUDE.md"
    md.write_text("# instructions\n")
    md.chmod(0o644)

    hook = claude_dir / "hooks" / "run.sh"
    hook.write_text("#!/usr/bin/env bash\necho ok\n")
    hook.chmod(0o755)

    ref = claude_dir / "skills" / "demo" / "references" / "guide.md"
    ref.write_text("reference\n")
    ref.chmod(0o644)

    offsite = tmp_path / "offsite"
    offsite.mkdir()
    res = _run_local(backup_env, offsite)
    assert res.returncode == 0, res.stdout + res.stderr

    src = _copy_without_db(_repo(backup_env), tmp_path / "backup-no-db")
    fresh = _fresh_home(tmp_path)
    fresh_claude = fresh / ".claude"
    fresh_claude.mkdir(mode=0o755)
    fresh_claude.chmod(0o755)

    r = subprocess.run(
        ["bash", str(_RESTORE), "--from", str(src)],
        env=_fresh_restore_env(backup_env, fresh),
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert stat.S_IMODE((fresh_claude / "CLAUDE.md").stat().st_mode) == 0o600
    assert stat.S_IMODE((fresh_claude / "hooks" / "run.sh").stat().st_mode) == 0o700
    assert stat.S_IMODE((fresh_claude / "skills" / "demo" / "references" / "guide.md").stat().st_mode) == 0o600
    assert stat.S_IMODE(fresh_claude.stat().st_mode) == 0o755


@pytest.mark.parametrize("file_already_here", [False, True])
def test_claude_restore_nested_first_handles_layout_conflicts(
    backup_env, tmp_path, file_already_here  # noqa: F811
):
    """Deepest paths restore first; file/dir collisions log a kept conflict warning without failing."""
    src = tmp_path / "claude-conflict"
    (src / "claude_backup" / "hooks" / "a").mkdir(parents=True)
    _gpg(
        backup_env["home"],
        "--symmetric",
        "-o",
        str(src / "claude_backup" / "hooks" / "a.gpg"),
        "-",
        data=b"obsolete file\n",
    )
    _gpg(
        backup_env["home"],
        "--symmetric",
        "-o",
        str(src / "claude_backup" / "hooks" / "a" / "main.sh.gpg"),
        "-",
        data=b"#!/bin/sh\necho child\n",
    )

    fresh = _fresh_home(tmp_path)
    if file_already_here:
        (fresh / ".claude" / "hooks").mkdir(parents=True)
        (fresh / ".claude" / "hooks" / "a").write_text("local file\n")

    r = subprocess.run(
        ["bash", str(_RESTORE), "--from", str(src)],
        env=_fresh_restore_env(backup_env, fresh),
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    status = json.loads((fresh / ".genesis" / "restore_status.json").read_text())
    assert not [f for f in status["failures"] if "claude config" in f.lower()], status
    assert "kept conflict" in r.stdout.lower(), r.stdout[-3000:]
    if file_already_here:
        assert (fresh / ".claude" / "hooks" / "a").read_text() == "local file\n"
    else:
        assert (fresh / ".claude" / "hooks" / "a" / "main.sh").read_text() == "#!/bin/sh\necho child\n"


def test_restore_places_five_per_install_keys_and_keeps_other_creds_staged(
    backup_env, tmp_path  # noqa: F811
):
    """§8 places only the five per-install keys with 0600, keeping existing unless --force."""
    home = backup_env["home"]
    core_home = home / ".genesis-core"
    core_home.mkdir(mode=0o700)
    (core_home / "boundary_key").write_text("bk-secret\n")
    (core_home / "internal_api_token").write_text("iat-secret\n")
    (home / ".genesis" / "cc_oauth_token.env").write_text("CC_TOKEN=1\n")
    (home / ".genesis" / "flask_secret_key").write_text("flask-secret\n")
    (home / ".genesis" / "vnc_passwd").write_text("vnc-secret\n")
    (home / ".config" / "gh").mkdir(parents=True)
    (home / ".config" / "gh" / "hosts.yml").write_text("github.com:\n")

    offsite = tmp_path / "offsite"
    offsite.mkdir()
    res = _run_local(backup_env, offsite, {"GENESIS_HOME": str(core_home)})
    assert res.returncode == 0, res.stdout + res.stderr

    src = _copy_without_db(_repo(backup_env), tmp_path / "backup-no-db")
    fresh = _fresh_home(tmp_path)
    fresh_core = fresh / ".genesis-core"
    fresh_core.mkdir(mode=0o700)
    restore_env = _fresh_restore_env(backup_env, fresh) | {"GENESIS_HOME": str(fresh_core)}

    # 1. Clean restore places all five keys with 0600; gh_hosts.yml stays staged only.
    r1 = subprocess.run(
        ["bash", str(_RESTORE), "--from", str(src)],
        env=restore_env,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    assert r1.returncode == 0, r1.stdout + r1.stderr
    expected = {
        fresh_core / "boundary_key": "bk-secret\n",
        fresh_core / "internal_api_token": "iat-secret\n",
        fresh / ".genesis" / "cc_oauth_token.env": "CC_TOKEN=1\n",
        fresh / ".genesis" / "flask_secret_key": "flask-secret\n",
        fresh / ".genesis" / "vnc_passwd": "vnc-secret\n",
    }
    for path, content in expected.items():
        assert path.read_text() == content, path
        assert stat.S_IMODE(path.stat().st_mode) == 0o600, path
    assert not (fresh / ".config" / "gh" / "hosts.yml").exists()
    assert (fresh / ".genesis" / "restore-creds" / "gh_hosts.yml").is_file()

    # 2. Existing key is kept without --force.
    (fresh / ".genesis" / "vnc_passwd").write_text("local-vnc\n")
    r2 = subprocess.run(
        ["bash", str(_RESTORE), "--from", str(src)],
        env=restore_env,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    assert r2.returncode == 0, r2.stdout + r2.stderr
    assert (fresh / ".genesis" / "vnc_passwd").read_text() == "local-vnc\n"
    assert "vnc_passwd is already at" in r2.stdout

    # 3. With --force, existing key is displaced to restore-displaced/<stamp>/creds/ and replaced.
    r3 = subprocess.run(
        ["bash", str(_RESTORE), "--from", str(src), "--force"],
        env=restore_env,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    assert r3.returncode == 0, r3.stdout + r3.stderr
    assert (fresh / ".genesis" / "vnc_passwd").read_text() == "vnc-secret\n"
    assert stat.S_IMODE((fresh / ".genesis" / "vnc_passwd").stat().st_mode) == 0o600
    displaced = list((fresh_core / "restore-displaced").glob("*/creds/vnc_passwd"))
    assert len(displaced) == 1 and displaced[0].read_text() == "local-vnc\n"

    # 4. Symlink destination is refused without following.
    outside = tmp_path / "outside-target"
    outside.write_text("untouched\n")
    fk = fresh / ".genesis" / "flask_secret_key"
    fk.unlink()
    fk.symlink_to(outside)
    r4 = subprocess.run(
        ["bash", str(_RESTORE), "--from", str(src), "--force"],
        env=restore_env,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    assert outside.read_text() == "untouched\n"
    assert "runs through a symlink" in r4.stdout
