"""restore.sh pulls the latest COMPLETE off-site snapshot via the pluggable backend.

On a fresh DR box the SQLite dump / Qdrant / transcripts live ONLY off-site
(gitignored from Tier-1). restore.sh must pull the latest *complete* dated snapshot
(a half-uploaded snapshot from a crashed backup must be skipped) before restoring.

These exercise the REAL end-to-end pull→decrypt→restore through the `local` backend
against a real off-site filesystem (no smbclient stub): a genuine GPG-encrypted dump
is staged under Genesis/<host>/<stamp>/data and restore.sh selects + decrypts +
`.read`s it. Fully sandboxed (HOME + GENESIS_DIR → tmp); systemctl stubbed so the
restore's server-quiesce is a no-op. The `local` backend is the backend-agnostic
proof that the off-site selection logic (latest-complete / incomplete-skip / host
override / sole-host auto-detect) is not smb-specific.
"""

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

_RESTORE = Path(__file__).resolve().parents[2] / "scripts" / "restore.sh"
_OLD = "20260615T180000Z"
_NEW = "20260617T180000Z"  # the latest


def _make_stub(path: Path, body: str) -> None:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


@pytest.fixture
def sandbox(tmp_path):
    home = tmp_path / "home"
    gd = home / "genesis"
    (gd / "data").mkdir(parents=True)
    (home / ".genesis").mkdir(parents=True)
    (home / ".gnupg").mkdir(mode=0o700)
    backup = home / "backups/genesis-backups"  # ambient Tier-1 cache
    backup.mkdir(parents=True)
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    bind = tmp_path / "bin"
    bind.mkdir()
    _make_stub(bind / "systemctl", "#!/usr/bin/env bash\nexit 3\n")  # server inactive

    # A genuine GPG-encrypted SQL dump (restored content: SELECT x -> 99).
    sql = tmp_path / "dump.sql"
    sql.write_text("CREATE TABLE t(x);\nINSERT INTO t VALUES(99);\n")
    dump_gpg = tmp_path / "genesis.sql.gpg"
    subprocess.run(["gpg", "--batch", "--yes", "--homedir", str(home / ".gnupg"),
                    "--passphrase", "testpass", "--symmetric", "--cipher-algo", "AES256",
                    "-o", str(dump_gpg), str(sql)], check=True, capture_output=True)

    def _enc(text: str, name: str) -> Path:
        plain = tmp_path / f"{name}.plain"
        plain.write_text(text)
        out = tmp_path / name
        subprocess.run(["gpg", "--batch", "--yes", "--homedir", str(home / ".gnupg"),
                        "--passphrase", "testpass", "--symmetric", "--cipher-algo", "AES256",
                        "-o", str(out), str(plain)], check=True, capture_output=True)
        return out

    # A2a extra payloads: memory + secrets encrypted, config plaintext.
    mem_gpg = _enc("remembered\n", "note.md.gpg")
    sec_gpg = _enc("SECRET=xyz\n", "secrets.env.gpg")

    return {"home": home, "gd": gd, "backup": backup, "offsite": offsite,
            "bind": bind, "dump_gpg": dump_gpg, "mem_gpg": mem_gpg, "sec_gpg": sec_gpg}


def _snapshot(sandbox, host: str, stamp: str, *, complete: bool = True,
              with_extras: bool = False) -> None:
    """Create an off-site dated snapshot on the real filesystem."""
    snap = sandbox["offsite"] / "Genesis" / host / stamp
    (snap / "data").mkdir(parents=True)
    (snap / "data" / "genesis.sql.gpg").write_bytes(sandbox["dump_gpg"].read_bytes())
    if with_extras:
        # A2a: memory/ (flat .gpg), config_overrides/ (plaintext yaml), secrets/ (encrypted).
        (snap / "memory").mkdir()
        (snap / "memory" / "note.md.gpg").write_bytes(sandbox["mem_gpg"].read_bytes())
        (snap / "config_overrides").mkdir()
        (snap / "config_overrides" / "sample.local.yaml").write_text("key: val\n")
        (snap / "secrets").mkdir()
        (snap / "secrets" / "secrets.env.gpg").write_bytes(sandbox["sec_gpg"].read_bytes())
    if complete:
        (snap / "COMPLETE").write_text("")


def _run(sandbox, *, backend="local", host_override=None, extra_args=(), force=True, use_cli=False):
    env = dict(os.environ)
    env.pop("SECRETS_PATH", None)  # GENESIS_DIR names the secrets file, as on CI
    env.update(
        HOME=str(sandbox["home"]), GENESIS_DIR=str(sandbox["gd"]),
        GENESIS_BACKUP_PASSPHRASE="testpass", QDRANT_URL="http://127.0.0.1:1",
        # Owned offline DB: no server or other process can hold this fixture.
        GENESIS_RESTORE_HOLDER_SCAN="none",
        PATH=f'{sandbox["bind"]}:{os.environ["PATH"]}',
    )
    if backend == "local":
        env["GENESIS_BACKUP_TIER2_BACKEND"] = "local"
        env["GENESIS_BACKUP_LOCAL_PATH"] = str(sandbox["offsite"])
    else:
        env["GENESIS_BACKUP_TIER2_BACKEND"] = backend
    env.pop("GENESIS_BACKUP_NAS_HOST", None)
    if host_override is not None:
        env["GENESIS_BACKUP_NAS_HOST"] = host_override
    command = ["bash", str(_RESTORE)]
    if use_cli:
        env["PYTHONPATH"] = str(_RESTORE.parents[1] / "src")
        command = [sys.executable, "-m", "genesis", "restore"]
    return subprocess.run(
        [*command, *(["--force"] if force else []), *extra_args],
        env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL,
    )


def _db_value(sandbox) -> str:
    out = subprocess.run(["sqlite3", str(sandbox["gd"] / "data" / "genesis.db"),
                          "SELECT x FROM t;"], capture_output=True, text=True)
    return out.stdout.strip()


@pytest.mark.parametrize("remote_available", [False, True])
@pytest.mark.parametrize("mode", ["full", "database-only", "dry-run"])
def test_explicit_local_source_wins_over_configured_backend(sandbox, remote_available, mode):
    local = sandbox["home"] / "chosen-backup"
    (local / "data").mkdir(parents=True)
    (local / "data/genesis.sql").write_text("CREATE TABLE t(x); INSERT INTO t VALUES(17);\n")
    (local / "memory").mkdir()
    (local / "memory/local.md").write_text("chosen local memory\n")
    if remote_available:
        _snapshot(sandbox, "sourcebox", _NEW)
    args = ["--from", str(local)]
    if mode != "full":
        args.append("--" + mode)
    proc = _run(sandbox, host_override="sourcebox", extra_args=args)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not (sandbox["home"] / "backups/.genesis-restore/active.json").exists()
    if mode == "dry-run":
        assert not (sandbox["gd"] / "data/genesis.db").exists()
        assert "off-site: (dry-run)" not in proc.stdout
    else:
        assert _db_value(sandbox) == "17"
    if mode == "full":
        memory = sandbox["home"] / ".claude/projects" / str(sandbox["gd"]).replace("/", "-") / "memory"
        assert (memory / "local.md").read_text() == "chosen local memory\n"


def test_empty_explicit_source_does_not_switch_to_remote(sandbox):
    _snapshot(sandbox, "sourcebox", _NEW)
    proc = _run(sandbox, extra_args=["--from", str(sandbox["backup"])])
    assert proc.returncode != 0
    assert not (sandbox["gd"] / "data/genesis.db").exists()
    assert not (sandbox["home"] / "backups/.genesis-restore/active.json").exists()


def test_recognized_tier1_audit_restores_separately_from_snapshot(sandbox, monkeypatch):
    subprocess.run(["git", "init", "--quiet", str(sandbox["backup"])], check=True)
    audit = sandbox["backup"] / "audit/merge_overrides"
    audit.mkdir(parents=True)
    (audit / "missing.jsonl").write_text('{"event":"synthetic backup audit"}\n')
    (audit / "existing.jsonl").write_text('{"event":"old"}\n')
    live = sandbox["home"] / ".genesis/merge_overrides"
    live.mkdir()
    # The suite relocates this store for safety; select this fixture-owned store
    # explicitly so recovered bytes and the protected live record share a target.
    monkeypatch.setenv("GENESIS_MERGE_OVERRIDE_DIR", str(live))
    (live / "existing.jsonl").write_text('{"event":"live"}\n')
    (sandbox["backup"] / "memory").mkdir()
    (sandbox["backup"] / "memory/unselected.md").write_text("stale memory")
    _snapshot(sandbox, "sourcebox", _NEW)
    proc = _run(sandbox, host_override="sourcebox")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _db_value(sandbox) == "99"
    assert (live / "missing.jsonl").exists(), proc.stdout + proc.stderr
    assert (live / "missing.jsonl").read_bytes() == (audit / "missing.jsonl").read_bytes()
    assert (live / "missing.jsonl").stat().st_mode & 0o777 == 0o600
    assert (live / "existing.jsonl").read_text() == '{"event":"live"}\n'
    memory = sandbox["home"] / ".claude/projects" / str(sandbox["gd"]).replace("/", "-") / "memory"
    assert not (memory / "unselected.md").exists()
    assert "separate Tier-1 repository" in proc.stdout


def test_pulls_latest_complete_and_restores_db(sandbox):
    """Two COMPLETE snapshots → pull the newest → decrypt → restore the DB."""
    _snapshot(sandbox, "sourcebox", _OLD)
    _snapshot(sandbox, "sourcebox", _NEW)
    proc = _run(sandbox, host_override="sourcebox")
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert _db_value(sandbox) == "99", "DB not restored from the latest off-site snapshot"
    assert _NEW in proc.stdout and "pulling latest snapshot" in proc.stdout, proc.stdout


def test_explicit_historical_snapshot_restores_unique_transcript_via_python_cli(sandbox):
    _snapshot(sandbox, "sourcebox", _OLD)
    _snapshot(sandbox, "sourcebox", _NEW)
    transcripts = sandbox["offsite"] / "Genesis" / "sourcebox" / _OLD / "transcripts"
    transcripts.mkdir()
    original = b'{"type":"user","message":"older date only"}\n'
    subprocess.run(
        ["gpg", "--batch", "--yes", "--homedir", str(sandbox["home"] / ".gnupg"),
         "--passphrase", "testpass", "--symmetric", "--cipher-algo", "AES256",
         "-o", str(transcripts / "historical.jsonl.gpg")],
        input=original, check=True, capture_output=True,
    )
    proc = _run(sandbox, host_override="sourcebox", extra_args=("--snapshot", _OLD), use_cli=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert f"pulling requested snapshot {_OLD}" in proc.stdout
    assert _db_value(sandbox) == "99"
    (restored,) = (sandbox["home"] / ".claude/projects").rglob("historical.jsonl")
    assert restored.read_bytes() == original


@pytest.mark.parametrize("request_kind", ["missing", "incomplete", "aliased", "wrong host", "no backend"])
def test_explicit_snapshot_never_falls_back(sandbox, request_kind):
    _snapshot(sandbox, "sourcebox", _NEW)
    (sandbox["backup"] / "data").mkdir()
    (sandbox["backup"] / "data/genesis.sql").write_text("CREATE TABLE t(x); INSERT INTO t VALUES(17);\n")
    stamp, host, backend = _OLD, "sourcebox", "local"
    if request_kind == "incomplete":
        _snapshot(sandbox, host, stamp, complete=False)
    elif request_kind == "aliased":
        host_dir = sandbox["offsite"] / "Genesis" / host
        (host_dir / stamp).symlink_to(host_dir / _NEW, target_is_directory=True)
    elif request_kind == "wrong host":
        stamp, host = _NEW, "wrongbox"
    elif request_kind == "no backend":
        backend = "none"
    proc = _run(sandbox, backend=backend, host_override=host, extra_args=("--snapshot", stamp))
    assert proc.returncode != 0, proc.stdout + proc.stderr
    assert "Unknown arg" not in proc.stderr
    assert not (sandbox["gd"] / "data/genesis.db").exists()
    assert not (sandbox["home"] / "backups/.genesis-restore/active.json").exists()


def test_explicit_snapshot_requires_refresh_to_change_pinned_date_or_host(sandbox):
    _snapshot(sandbox, "sourcebox", _OLD)
    _snapshot(sandbox, "otherbox", _OLD)
    assert _run(sandbox, host_override="sourcebox").returncode == 0
    _snapshot(sandbox, "sourcebox", _NEW)
    root = sandbox["home"] / "backups/.genesis-restore"
    pinned = (root / "active.json").read_bytes()
    for host, date in [("sourcebox", _NEW), ("otherbox", _OLD)]:
        rejected = _run(sandbox, host_override=host, extra_args=("--snapshot", date))
        assert rejected.returncode != 0 and "use --refresh-snapshot" in rejected.stdout
        assert (root / "active.json").read_bytes() == pinned
    retry = _run(sandbox, host_override="sourcebox", extra_args=("--snapshot", _OLD))
    assert retry.returncode == 0 and f"resuming pinned snapshot {_OLD}" in retry.stdout
    refreshed = _run(sandbox, host_override="sourcebox",
                     extra_args=("--snapshot", _NEW, "--refresh-snapshot"))
    assert refreshed.returncode == 0, refreshed.stdout + refreshed.stderr
    assert f"pulling requested snapshot {_NEW}" in refreshed.stdout
    assert (root / "active.json").read_bytes() != pinned


def test_explicit_local_directory_keeps_precedence_over_requested_date(sandbox):
    (sandbox["backup"] / "data").mkdir()
    (sandbox["backup"] / "data/genesis.sql").write_text("CREATE TABLE t(x); INSERT INTO t VALUES(17);\n")
    proc = _run(sandbox, extra_args=("--from", str(sandbox["backup"]), "--snapshot", _OLD))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _db_value(sandbox) == "17"
    assert not (sandbox["home"] / "backups/.genesis-restore/active.json").exists()


def test_missing_explicit_local_directory_does_not_switch_to_requested_date(sandbox):
    _snapshot(sandbox, "sourcebox", _OLD)
    missing = sandbox["home"] / "missing-backup"
    proc = _run(sandbox, extra_args=("--from", str(missing), "--snapshot", _OLD))
    assert proc.returncode != 0 and "--from must name an existing local directory" in proc.stdout
    assert not (sandbox["gd"] / "data/genesis.db").exists()


def test_explicit_snapshot_database_only_does_not_require_tier1_clone(sandbox):
    sandbox["backup"].rmdir()
    _snapshot(sandbox, "sourcebox", _OLD)
    proc = _run(sandbox, host_override="sourcebox",
                extra_args=("--snapshot", _OLD, "--database-only"))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _db_value(sandbox) == "99"
    assert not sandbox["backup"].exists()


def test_explicit_snapshot_dry_run_checks_target_without_pinning(sandbox):
    _snapshot(sandbox, "sourcebox", _OLD)
    proc = _run(sandbox, host_override="sourcebox", extra_args=("--snapshot", _OLD, "--dry-run"))
    assert proc.returncode == 0 and f"would restore requested snapshot {_OLD}" in proc.stdout
    assert not (sandbox["home"] / "backups/.genesis-restore/active.json").exists()
    assert not (sandbox["gd"] / "data/genesis.db").exists()
    (sandbox["offsite"] / "Genesis" / "sourcebox" / _OLD / "COMPLETE").write_bytes(b"\xff")
    invalid = _run(sandbox, host_override="sourcebox", extra_args=("--snapshot", _OLD, "--dry-run"))
    assert invalid.returncode != 0 and "invalid COMPLETE marker" in invalid.stdout
    assert "would restore requested snapshot" not in invalid.stdout


def test_explicit_snapshot_dry_run_rejects_invalid_cached_marker(sandbox):
    _snapshot(sandbox, "sourcebox", _OLD)
    assert _run(sandbox, host_override="sourcebox", extra_args=("--snapshot", _OLD)).returncode == 0
    root = sandbox["home"] / "backups/.genesis-restore"
    (marker,) = root.glob("*/COMPLETE")
    marker.write_text("tampered")
    proc = _run(sandbox, host_override="sourcebox", extra_args=("--snapshot", _OLD, "--dry-run"))
    assert proc.returncode != 0 and "selected COMPLETE marker changed" in proc.stderr
    assert "would restore requested snapshot" not in proc.stdout


@pytest.mark.parametrize("stamp", ["20260229T180000Z", "../20260615T180000Z", ""])
def test_invalid_explicit_snapshot_rejected_before_recovery_writes(sandbox, stamp):
    proc = _run(sandbox, extra_args=("--snapshot", stamp))
    assert proc.returncode == 2 and "Invalid snapshot stamp" in proc.stderr
    assert not (sandbox["home"] / ".genesis/restore_status.json").exists()


def test_skips_incomplete_latest_snapshot(sandbox):
    """Newest snapshot has no COMPLETE marker (crashed mid-upload) → fall back to
    the previous COMPLETE one; never a half-uploaded snapshot."""
    _snapshot(sandbox, "sourcebox", _OLD, complete=True)
    _snapshot(sandbox, "sourcebox", _NEW, complete=False)  # incomplete latest
    proc = _run(sandbox, host_override="sourcebox")
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert _db_value(sandbox) == "99"
    assert f"pulling latest snapshot {_OLD}" in proc.stdout, (
        f"did not fall back to the older COMPLETE snapshot:\n{proc.stdout}")


def test_no_complete_snapshot_skips_pull(sandbox):
    """No COMPLETE snapshot anywhere → pull skipped; then the empty backup
    correctly fails the N5 guard (nothing to restore) rather than exiting 0."""
    _snapshot(sandbox, "sourcebox", _NEW, complete=False)
    proc = _run(sandbox, host_override="sourcebox")
    assert "no COMPLETE dated snapshot" in proc.stdout, proc.stdout
    assert proc.returncode != 0, proc.stdout
    assert "no restorable payloads found" in proc.stdout, proc.stdout


def test_explicit_host_override(sandbox):
    """Fresh box whose hostname differs: GENESIS_BACKUP_NAS_HOST points the pull at
    the SOURCE host's snapshots."""
    _snapshot(sandbox, "sourcebox", _NEW)
    proc = _run(sandbox, host_override="sourcebox")
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert _db_value(sandbox) == "99"


def test_autodetects_sole_host(sandbox):
    """Hostname has no snapshots but exactly one host dir exists → auto-detect it,
    so fresh-box DR works without setting the host name."""
    _snapshot(sandbox, "onlyhost", _NEW)
    proc = _run(sandbox, host_override="ghost")  # 'ghost' has no snapshots
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert "using the only host: onlyhost" in proc.stdout, proc.stdout
    assert _db_value(sandbox) == "99"


def test_autodetect_ignores_stray_file_under_genesis(sandbox):
    """A stray FILE under Genesis/ must NOT be mistaken for a host dir — the
    sole-host auto-detect must still find the one real host. (Regression: the
    generic backend_list returned files+dirs, corrupting the host count; the fix
    uses a dir-only listing.)"""
    _snapshot(sandbox, "onlyhost", _NEW)
    (sandbox["offsite"] / "Genesis" / "stray.txt").write_text("junk")
    proc = _run(sandbox, host_override="ghost")  # 'ghost' has no snapshots
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert "using the only host: onlyhost" in proc.stdout, (
        f"stray file under Genesis/ broke sole-host auto-detect:\n{proc.stdout}")
    assert _db_value(sandbox) == "99"


def test_no_backend_configured_skips_pull(sandbox):
    """backend=none → no off-site pull attempted; with an otherwise-empty local
    backup dir that leaves nothing to restore, so the N5 guard fails loudly
    (rather than the old silent exit-0 'success')."""
    _snapshot(sandbox, "sourcebox", _NEW)
    proc = _run(sandbox, backend="none", host_override="sourcebox")
    assert proc.returncode != 0, proc.stdout
    assert "no restorable payloads found" in proc.stdout, proc.stdout


def test_pulls_and_rehydrates_memory_config_secrets(sandbox):
    """A2a: on a no-git fresh box, restore must pull memory/config/secrets from the
    off-site snapshot (not just data/qdrant/transcripts) and rehydrate them — so DR
    works without the Tier-1 git clone."""
    _snapshot(sandbox, "sourcebox", _NEW, with_extras=True)
    proc = _run(sandbox, host_override="sourcebox")
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"

    cc_id = str(sandbox["gd"]).replace("/", "-")
    mem_file = sandbox["home"] / ".claude" / "projects" / cc_id / "memory" / "note.md"
    assert mem_file.is_file() and mem_file.read_text() == "remembered\n", \
        f"memory not rehydrated from off-site:\n{proc.stdout}"
    cfg_file = sandbox["gd"] / "config" / "sample.local.yaml"
    assert cfg_file.is_file() and cfg_file.read_text() == "key: val\n", \
        f"config overlay not rehydrated from off-site:\n{proc.stdout}"
    sec_file = sandbox["gd"] / "secrets.env"
    assert sec_file.is_file() and sec_file.read_text() == "SECRET=xyz\n", \
        f"secrets not rehydrated from off-site:\n{proc.stdout}"
    assert oct(sec_file.stat().st_mode)[-3:] == "600", "secrets not chmod 0600"


def test_failed_memory_pull_warns_and_fails(sandbox):
    """A failed off-site pull of a memory payload must WARN (→ non-zero restore), not be
    silent — silent DR data-loss is the footgun this PR exists to prevent. The pull loop
    runs in this shell (process substitution), so warn's _FAILURES append survives. We
    force a get failure by staging the 'file' as a directory (the local backend's `cp`
    without -r fails on a directory)."""
    snap = sandbox["offsite"] / "Genesis" / "sourcebox" / _NEW
    (snap / "data").mkdir(parents=True)
    (snap / "data" / "genesis.sql.gpg").write_bytes(sandbox["dump_gpg"].read_bytes())
    (snap / "memory" / "note.md.gpg").mkdir(parents=True)  # a dir → backend_get (cp) fails
    (snap / "COMPLETE").write_text("")
    proc = _run(sandbox, host_override="sourcebox")
    assert proc.returncode != 0, f"failed memory pull must fail the restore:\n{proc.stdout}"
    assert "failed to pull memory/note.md.gpg" in proc.stdout, \
        f"failed memory pull was silent (no warn):\n{proc.stdout}"


def _extra_archive(sandbox, out: Path, member: str, data: bytes) -> None:
    """Write an encrypted one-directory extra archive (backup.sh §6f format)."""
    import io
    import tarfile

    plain = sandbox["home"].parent / f"{out.name}.plain"  # outside the off-site tree
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        root = tarfile.TarInfo(member.rsplit("/", 1)[0])
        root.type = tarfile.DIRTYPE
        root.mode = 0o755
        tf.addfile(root)
        info = tarfile.TarInfo(member)
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    plain.write_bytes(buf.getvalue())
    out.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["gpg", "--batch", "--yes", "--homedir", str(sandbox["home"] / ".gnupg"),
                    "--passphrase", "testpass", "--symmetric", "--cipher-algo", "AES256",
                    "-o", str(out), str(plain)], check=True, capture_output=True)
    plain.unlink()


def test_extra_archive_left_from_an_earlier_run_is_not_restored(sandbox):
    """Codex P2 on PR #2853: after an off-site pull, only extra archives supplied by
    the SELECTED snapshot are restored. One left in a reused checkout by an earlier
    run is skipped, so a point-in-time restore cannot resurrect data that snapshot
    does not contain."""
    _snapshot(sandbox, "sourcebox", _NEW)
    snap = sandbox["offsite"] / "Genesis" / "sourcebox" / _NEW
    _extra_archive(sandbox, snap / "extra" / "fresh-11111111.tar.gpg", "fresh/f.txt", b"new")
    (snap / "COMPLETE").write_text("genesis-snapshot 1\nextra fresh-11111111.tar.gpg\n")
    _extra_archive(sandbox, sandbox["backup"] / "extra" / "stale-22222222.tar.gpg",
                   "stale/f.txt", b"old")
    proc = _run(sandbox, host_override="sourcebox")
    assert (sandbox["home"] / "fresh" / "f.txt").read_bytes() == b"new", proc.stdout[-2000:]
    assert not (sandbox["home"] / "stale").exists(), "a stale extra archive was restored"
    assert not (sandbox["backup"] / "extra" / "fresh-11111111.tar.gpg").exists(), "managed restore polluted the ambient cache"


def test_guarded_verified_writer_restores_dash_prefixed_names(sandbox):
    """Names in both a listed component and a receipt are positional data."""
    _snapshot(sandbox, "sourcebox", _NEW, with_extras=True)
    snap = sandbox["offsite"] / "Genesis" / "sourcebox" / _NEW
    (snap / "memory/note.md.gpg").rename(snap / "memory/-note.md.gpg")
    archive = "-cfg-real-11111111.tar.gpg"
    _extra_archive(sandbox, snap / "extra" / archive, "-cfg-real/preferences.yaml", b"current")
    (snap / "COMPLETE").write_text(f"genesis-snapshot 1\nextra {archive}\n")
    proc = _run(sandbox, host_override="sourcebox")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    project = str(sandbox["gd"]).replace("/", "-")
    assert (sandbox["home"] / ".claude/projects" / project / "memory/-note.md").read_text() == "remembered\n"
    assert (sandbox["home"] / "-cfg-real/preferences.yaml").read_bytes() == b"current"


def test_extra_restore_follows_the_complete_marker(sandbox):
    """New snapshots list their extra archives in COMPLETE. Restore pulls exactly
    those: an archive in extra/ the marker does not list is ignored, and one the
    marker lists but cannot be fetched is a recorded failure (a failed listing must
    never pass as "no extras")."""
    _snapshot(sandbox, "sourcebox", _NEW)
    snap = sandbox["offsite"] / "Genesis" / "sourcebox" / _NEW
    _extra_archive(sandbox, snap / "extra" / "listed-11111111.tar.gpg", "listed/f.txt", b"ok")
    _extra_archive(sandbox, snap / "extra" / "unlisted-22222222.tar.gpg", "unlisted/f.txt", b"no")
    (snap / "COMPLETE").write_text(
        "genesis-snapshot 1\nextra listed-11111111.tar.gpg\nextra gone-33333333.tar.gpg\n"
    )
    proc = _run(sandbox, host_override="sourcebox")
    assert (sandbox["home"] / "listed" / "f.txt").read_bytes() == b"ok", proc.stdout[-2000:]
    assert not (sandbox["home"] / "unlisted").exists()
    assert "failed to pull extra/gone-33333333.tar.gpg" in proc.stdout, proc.stdout[-2000:]
    assert proc.returncode != 0


def test_extra_restore_warns_for_each_directory_the_snapshot_skipped(sandbox):
    """Audit S3: a snapshot whose backup skipped a listed directory says so in
    COMPLETE; restore records it rather than reporting a silent success."""
    _snapshot(sandbox, "sourcebox", _NEW)
    snap = sandbox["offsite"] / "Genesis" / "sourcebox" / _NEW
    (snap / "COMPLETE").write_text("genesis-snapshot 1\nskipped work/missing\n")
    proc = _run(sandbox, host_override="sourcebox")
    assert "does not hold extra directory work/missing" in proc.stdout, proc.stdout[-2000:]
    assert proc.returncode != 0


def test_nonforce_retry_pins_snapshot_and_ignores_every_ambient_component(sandbox):
    import json

    _snapshot(sandbox, "sourcebox", _OLD)
    first = _run(sandbox, host_override="sourcebox")
    assert first.returncode == 0, first.stdout + first.stderr
    _snapshot(sandbox, "sourcebox", _NEW, with_extras=True)
    # These files must never become payloads merely because an earlier restore
    # or Tier-1 clone left them in the ambient backup directory.
    for sub, name, payload in [
        ("memory", "stale.md.gpg", sandbox["mem_gpg"].read_bytes()),
        ("secrets", "secrets.env.gpg", sandbox["sec_gpg"].read_bytes()),
        ("config_overrides", "stale.local.yaml", b"stale: yes\n"),
        ("eval", "stale.json.gpg", sandbox["mem_gpg"].read_bytes()),
        ("creds", "stale.gpg", sandbox["mem_gpg"].read_bytes()),
        ("audit/merge_overrides", "stale.jsonl", b"{}\n"),
    ]:
        path = sandbox["backup"] / sub / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
    second = _run(sandbox, host_override="sourcebox", force=False)
    assert second.returncode == 0, second.stdout + second.stderr
    assert f"resuming pinned snapshot {_OLD}" in second.stdout
    assert not (sandbox["gd"] / "config" / "stale.local.yaml").exists()
    assert not (sandbox["gd"] / "secrets.env").exists()
    assert not list((sandbox["home"] / ".genesis").rglob("stale*"))
    root = sandbox["home"] / "backups" / ".genesis-restore"
    pointer = json.loads((root / "active.json").read_text())
    state = json.loads((root / pointer["id"] / "selection.json").read_text())
    assert state["snapshot"].endswith(_OLD)
    assert state["components"]["memory"]["state"] == "empty"
    refreshed = _run(sandbox, host_override="sourcebox", extra_args=("--refresh-snapshot",))
    assert refreshed.returncode == 0, refreshed.stdout + refreshed.stderr
    pointer = json.loads((root / "active.json").read_text())
    assert json.loads((root / pointer["id"] / "selection.json").read_text())["snapshot"].endswith(_NEW)
    assert len([p for p in root.iterdir() if p.is_dir()]) == 1


def test_failed_component_retry_recovers_original_even_after_new_snapshot(sandbox):
    import json

    _snapshot(sandbox, "sourcebox", _OLD)
    old = sandbox["offsite"] / "Genesis" / "sourcebox" / _OLD
    (old / "memory" / "note.md.gpg").mkdir(parents=True)
    first = _run(sandbox, host_override="sourcebox")
    assert first.returncode != 0
    root = sandbox["home"] / "backups" / ".genesis-restore"
    sid = json.loads((root / "active.json").read_text())["id"]
    state = json.loads((root / sid / "selection.json").read_text())
    assert state["components"]["memory"]["entries"]["note.md.gpg"] is None
    (old / "memory" / "note.md.gpg").rmdir()
    (old / "memory" / "note.md.gpg").write_bytes(sandbox["mem_gpg"].read_bytes())
    _snapshot(sandbox, "sourcebox", _NEW)
    second = _run(sandbox, host_override="sourcebox")
    assert second.returncode == 0, second.stdout + second.stderr
    assert f"resuming pinned snapshot {_OLD}" in second.stdout
    assert list((sandbox["home"] / ".claude" / "projects").rglob("note.md"))


def test_corrupt_cached_sql_requires_refetch_and_never_reads_ambient(sandbox):
    import json

    _snapshot(sandbox, "sourcebox", _OLD)
    assert _run(sandbox, host_override="sourcebox").returncode == 0
    root = sandbox["home"] / "backups" / ".genesis-restore"
    sid = json.loads((root / "active.json").read_text())["id"]
    (root / sid / "cache" / "data" / "genesis.sql.gpg").write_bytes(b"corrupt")
    second = _run(sandbox, host_override="sourcebox")
    assert second.returncode == 0, second.stdout + second.stderr
    assert _db_value(sandbox) == "99"


def test_offsite_recovery_does_not_require_tier1_clone(sandbox):
    _snapshot(sandbox, "sourcebox", _OLD)
    sandbox["backup"].rmdir()
    # A configured backend is sufficient even when --from does not exist.
    proc = _run(sandbox, host_override="sourcebox")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _db_value(sandbox) == "99"
    assert not sandbox["backup"].exists()


def test_pooled_marker_missing_inventory_reports_incomplete(sandbox):
    _snapshot(sandbox, "sourcebox", _OLD)
    snap = sandbox["offsite"] / "Genesis/sourcebox" / _OLD
    (snap / "COMPLETE").write_text("genesis-snapshot 1\ntranscript-pool 1\n")
    proc = _run(sandbox, host_override="sourcebox")
    assert proc.returncode != 0
    assert "required pooled transcript inventory missing" in proc.stdout
    assert _db_value(sandbox) == "99", "independent verified SQL did not recover"


def test_retry_recovers_cached_components_when_backend_unavailable(sandbox):
    _snapshot(sandbox, "sourcebox", _OLD)
    first = _run(sandbox, host_override="sourcebox")
    assert first.returncode == 0, first.stdout + first.stderr
    (sandbox["offsite"] / "Genesis").rename(sandbox["offsite"] / "temporarily-unavailable")
    retry = _run(sandbox, host_override="sourcebox")
    assert retry.returncode == 0, retry.stdout + retry.stderr
    assert _db_value(sandbox) == "99"
    assert "SQLite: restored" in retry.stdout, retry.stdout


def test_skipped_extra_marker_names_cannot_emit_terminal_controls(sandbox):
    _snapshot(sandbox, "sourcebox", _OLD)
    snap = sandbox["offsite"] / "Genesis/sourcebox" / _OLD
    (snap / "COMPLETE").write_text("genesis-snapshot 1\nskipped work/\x1b[31munsafe\n")
    proc = _run(sandbox, host_override="sourcebox")
    assert proc.returncode != 0
    assert "does not hold extra directory" in proc.stdout
    assert "\x1b" not in proc.stdout


def test_missing_uncached_payload_warns_but_other_cached_component_recovers(sandbox):
    import json

    _snapshot(sandbox, "sourcebox", _OLD, with_extras=True)
    assert _run(sandbox, host_override="sourcebox").returncode == 0
    root = sandbox["home"] / "backups/.genesis-restore"
    sid = json.loads((root / "active.json").read_text())["id"]
    (root / sid / "cache/data/genesis.sql.gpg").unlink()
    (sandbox["offsite"] / "Genesis").rename(sandbox["offsite"] / "temporarily-unavailable")
    proc = _run(sandbox, host_override="sourcebox")
    assert proc.returncode != 0
    assert "failed to pull data/genesis.sql.gpg" in proc.stdout
    assert list((sandbox["home"] / ".claude/projects").rglob("note.md"))
    assert _db_value(sandbox) == "99", "missing SQL must not destroy prior valid database"
