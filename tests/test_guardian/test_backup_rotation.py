"""Synthetic passphrase rotation tests. No live archive or escrow is opened."""

import fcntl
import os
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from genesis.guardian import backup_rotation as rotation
from genesis.guardian import cred_watch
from genesis.guardian.cred_integrity import (
    _DecryptError,
    _targets_by_name,
    decrypt_backup_stream,
    restore_file,
)
from scripts.lib import transcript_archive

_OLD = b"synthetic old passphrase"
_NEW = b"synthetic new passphrase"


@pytest.fixture(autouse=True)
def private_gpg_home(tmp_path_factory, monkeypatch):
    home = tmp_path_factory.mktemp("rotation-gnupg")
    home.chmod(0o700)
    monkeypatch.setenv("GNUPGHOME", str(home))


def _encrypt(path, passphrase, content):
    with os.fdopen(os.memfd_create("test-rotation-key", os.MFD_CLOEXEC), "w+b") as key:
        key.write(passphrase)
        key.seek(0)
        subprocess.run(
            ["gpg", "--no-options", "--batch", "--yes", "--no-symkey-cache",
             "--pinentry-mode", "loopback", "--passphrase-fd", str(key.fileno()),
             "--symmetric", "--cipher-algo", "AES256", "-o", str(path)],
            input=content, check=True, capture_output=True, pass_fds=(key.fileno(),),
        )


@pytest.mark.skipif(not shutil.which("gpg"), reason="gpg unavailable")
def test_rotation_reauthenticates_the_archive_only_payload(tmp_path):
    source = tmp_path / "retained.gpg"
    data = b"historical synthetic data\n" * 1000
    _encrypt(source, _OLD, data)
    assert rotation.reencrypt_retained_payload(source, _OLD, _NEW) is True
    with decrypt_backup_stream(source, _NEW) as stream:
        assert stream.read() == data
    with pytest.raises(_DecryptError), decrypt_backup_stream(source, _OLD):
        pass
    assert rotation.reencrypt_retained_payload(source, _OLD, _NEW) is False


@pytest.mark.skipif(not shutil.which("gpg"), reason="gpg unavailable")
def test_unverified_payload_is_preserved(tmp_path):
    source = tmp_path / "retained.gpg"
    _encrypt(source, b"unknown synthetic passphrase", b"archive fixture")
    original = source.read_bytes()
    with pytest.raises(_DecryptError):
        rotation.reencrypt_retained_payload(source, _OLD, _NEW)
    assert source.read_bytes() == original
    assert list(tmp_path.iterdir()) == [source]


def test_old_credential_is_staged_before_config_change(tmp_path, monkeypatch):
    shared = tmp_path / "shared"
    (shared / "guardian").mkdir(parents=True)
    monkeypatch.setattr(rotation, "_CONTAINER_SHARED_DIR", shared)
    monkeypatch.setattr(rotation, "genesis_home", lambda: tmp_path)
    escrow = shared / "guardian" / rotation._ROTATION_ESCROW
    with rotation.prepare_rotation(lambda: _OLD.decode(), _NEW.decode()) as changing:
        assert changing is True
        assert escrow.read_bytes().splitlines()[0] == b"GENESIS_BACKUP_PASSPHRASE=" + _OLD
        assert rotation.rotation_state(escrow)[0]
        assert escrow.stat().st_mode & 0o777 == 0o600
        lock_path = tmp_path / "locks" / "backup-restore.lock"
        with lock_path.open("ab") as competing, pytest.raises(BlockingIOError):
            fcntl.flock(competing, fcntl.LOCK_EX | fcntl.LOCK_NB)
    with pytest.raises(rotation.RotationPending), rotation.prepare_rotation(
        lambda: _NEW.decode(), "third synthetic passphrase",
    ):
        pass
    assert escrow.read_bytes().splitlines()[0] == b"GENESIS_BACKUP_PASSPHRASE=" + _OLD


def test_rotation_publication_receipt_is_bound_to_both_request_and_key(tmp_path):
    escrow = tmp_path / rotation._ROTATION_ESCROW
    receipt = tmp_path / "backup-credentials" / "rotation-published"
    rotation.stage_rotation_credential(escrow, _OLD.decode(), require_guardian=True)
    assert not rotation.published_rotation(escrow, receipt, _NEW, publish=False)
    assert rotation.published_rotation(escrow, receipt, _NEW, publish=True)
    assert rotation.published_rotation(escrow, receipt, _NEW, publish=False)
    assert not rotation.published_rotation(escrow, receipt, b"another key", publish=False)
    escrow.unlink()
    rotation.stage_rotation_credential(escrow, _OLD.decode(), require_guardian=True)
    assert not rotation.published_rotation(escrow, receipt, _NEW, publish=False)


def test_reconciliation_requires_the_bound_settings_file_and_a_matching_active_escrow(tmp_path):
    pending = tmp_path / rotation._ROTATION_ESCROW
    settings = tmp_path / "settings.env"
    alternate = tmp_path / "another.env"
    active = tmp_path / "backup_passphrase.env"
    for path in (settings, alternate):
        path.write_bytes(b"GENESIS_BACKUP_PASSPHRASE=" + _OLD + b"\n")
    rotation.stage_rotation_credential(pending, _OLD.decode(), settings_file=settings)
    assert not rotation.reconcile_uncommitted_rotation(pending, settings, _OLD)
    rotation.stage_rotation_credential(active, _OLD.decode())
    assert not rotation.reconcile_uncommitted_rotation(pending, alternate, _OLD)
    assert pending.exists()
    assert rotation.reconcile_uncommitted_rotation(pending, settings, _OLD)
    assert not pending.exists()
    assert rotation.read_backup_escrow(active) == _OLD


def test_reconciliation_does_not_follow_the_settings_leaf_as_an_identity(tmp_path):
    pending = tmp_path / rotation._ROTATION_ESCROW
    target = tmp_path / "previous-settings.env"
    settings = tmp_path / "dashboard-settings.env"
    active = tmp_path / "backup_passphrase.env"
    target.write_bytes(b"GENESIS_BACKUP_PASSPHRASE=" + _OLD + b"\n")
    settings.symlink_to(target)
    rotation.stage_rotation_credential(pending, _OLD.decode(), settings_file=settings)
    rotation.stage_rotation_credential(active, _OLD.decode())
    committed = tmp_path / "replaced-settings.env"
    committed.write_bytes(b"GENESIS_BACKUP_PASSPHRASE=" + _NEW + b"\n")
    committed.replace(settings)
    assert not rotation.reconcile_uncommitted_rotation(pending, target, _OLD)
    assert not rotation.reconcile_uncommitted_rotation(pending, settings, _OLD)
    assert rotation.read_backup_escrow(pending) == _OLD


@pytest.mark.skipif(not shutil.which("gpg"), reason="gpg unavailable")
def test_guardian_restores_with_the_staged_key(tmp_path, monkeypatch):
    home = tmp_path / "home"
    shared = home / ".genesis" / "shared" / "guardian"
    shared.mkdir(parents=True)
    rotation.stage_rotation_credential(shared / rotation._ROTATION_ESCROW, _OLD.decode())
    rotation.stage_rotation_credential(shared / "backup_passphrase.env", _NEW.decode())
    target = _targets_by_name()["secrets_env"]
    backup = tmp_path / "backup"
    captured = backup / target.backup_rel
    captured.parent.mkdir(parents=True)
    unrelated = b"OPENAI_API_KEY=synthetic\nANTHROPIC_API_KEY=synthetic\nBRAVE_API_KEY=synthetic\n"
    sample = unrelated + b"GENESIS_BACKUP_PASSPHRASE=" + _OLD + b"\n"
    _encrypt(captured, _OLD, sample)
    target_file = home / "repo" / "secrets.env"
    monkeypatch.setenv("SECRETS_PATH", str(target_file))

    result = restore_file(target, home=home, repo_root=home / "repo", backup_dir=backup, passphrase=_NEW.decode())

    assert result.ok, result
    assert target_file.read_bytes() == unrelated + b"GENESIS_BACKUP_PASSPHRASE=" + _NEW + b"\n"


@pytest.mark.skipif(not shutil.which("gpg"), reason="gpg unavailable")
def test_host_archive_keeps_previous_escrow_until_mirror_authenticates(tmp_path, monkeypatch):
    config = SimpleNamespace(state_path=tmp_path)
    shared = tmp_path / "shared" / "guardian"
    mirror = shared / "creds-mirror"
    archive = tmp_path / "creds-archive"
    relative = "secrets/secrets.env.gpg"
    (mirror / "secrets").mkdir(parents=True)
    (archive / "secrets").mkdir(parents=True)
    (mirror / "MIRROR_STAMP").write_text("fixture\n")
    mirrored = mirror / relative
    _encrypt(mirrored, _OLD, b"archived generation")
    old_ciphertext = mirrored.read_bytes()
    (archive / relative).write_bytes(old_ciphertext)
    retained = archive / "creds" / "archive-only.gpg"
    retained.parent.mkdir()
    _encrypt(retained, _OLD, b"last copy of the archived credential")
    active_name = "backup_passphrase.env"
    rotation.stage_rotation_credential(shared / active_name, _NEW.decode())
    pending = shared / rotation._ROTATION_ESCROW
    rotation.stage_rotation_credential(pending, _OLD.decode(), require_guardian=True)
    rotation.stage_rotation_credential(archive / active_name, _OLD.decode())

    cred_watch._archive_mirror(config, mirror, shared / active_name)
    assert _OLD in (archive / active_name).read_bytes()
    assert (archive / relative).read_bytes() == old_ciphertext

    _encrypt(mirrored, _NEW, b"current generation")
    sources = tmp_path / "sources"
    (sources / "secrets").mkdir(parents=True)
    shutil.copyfile(mirrored, sources / relative)
    assert not rotation.mirror_current(sources, mirror, _NEW)
    original_replace = os.replace

    def fail_escrow_swap(source, destination):
        if destination == archive / active_name:
            raise OSError("fixture interruption before escrow exchange")
        return original_replace(source, destination)

    with monkeypatch.context() as interrupted:
        interrupted.setattr(os, "replace", fail_escrow_swap)
        cred_watch._archive_mirror(config, mirror, shared / active_name)
    assert _OLD in (archive / active_name).read_bytes()
    assert _NEW in (archive / rotation._ROTATION_ESCROW).read_bytes()
    assert not rotation.mirror_current(sources, mirror, _NEW)

    cred_watch._archive_mirror(config, mirror, shared / active_name)
    assert _NEW in (archive / active_name).read_bytes()
    assert not (archive / rotation._ROTATION_ESCROW).exists()
    assert rotation.mirror_current(sources, mirror, _NEW)
    with decrypt_backup_stream(archive / relative, _NEW) as stream:
        assert stream.read() == b"current generation"
    with decrypt_backup_stream(retained, _NEW) as stream:
        assert stream.read() == b"last copy of the archived credential"


@pytest.mark.skipif(not shutil.which("gpg"), reason="gpg unavailable")
def test_generation_reuses_current_proof_and_rechecks_replacements(tmp_path, monkeypatch):
    section = tmp_path / "memory"
    section.mkdir()
    source = section / "fixture.md.gpg"
    state = tmp_path / "generation.json"
    _encrypt(source, _NEW, b"fixture")
    attempts = []
    authenticate = rotation._authenticate

    def observed(path, password):
        attempts.append(path)
        return authenticate(path, password)

    monkeypatch.setattr(rotation, "_authenticate", observed)
    assert rotation.verify_generation(tmp_path, state, _NEW, None) == []
    assert rotation.verify_generation(tmp_path, state, _NEW, None) == []
    assert attempts == [source]
    original = source.read_bytes()
    source.write_bytes(b"corrupt")
    assert rotation.verify_generation(tmp_path, state, _NEW, None) == ["memory/fixture.md.gpg"]
    assert attempts == [source, source]
    assert source.read_bytes() == b"corrupt"
    source.write_bytes(original)
    assert rotation.verify_generation(tmp_path, state, _NEW, None) == []


@pytest.mark.skipif(not shutil.which("gpg"), reason="gpg unavailable")
def test_transcript_restore_accepts_both_keys_and_authenticates_old_pool_manifest(tmp_path):
    archive = tmp_path / "archive"
    archive.mkdir()
    projects = tmp_path / "projects"
    projects.mkdir()
    old_text = b'{"message":"old capture"}\n'
    new_text = b'{"message":"current capture"}\n'
    _encrypt(archive / "one.jsonl.gpg", _OLD, old_text)
    _encrypt(archive / "two.jsonl.gpg", _NEW, new_text)
    assert transcript_archive.restore_set(archive, projects, "fixture", tmp_path, _NEW, alternate=_OLD) == 0
    assert (projects / "fixture" / "one.jsonl").read_bytes() == old_text
    assert (projects / "fixture" / "two.jsonl").read_bytes() == new_text
    old_archive = tmp_path / "old-archive"
    old_archive.mkdir()
    shutil.copyfile(archive / "one.jsonl.gpg", old_archive / "one.jsonl.gpg")
    manifest = tmp_path / "manifest.gpg"
    snapshot = "Genesis/fixture/20261208T120000Z"
    rows = transcript_archive.pool_manifest(old_archive, manifest, snapshot, tmp_path, _OLD)
    assert rows and transcript_archive.pool_read(manifest, snapshot, tmp_path, _NEW, alternate=_OLD) == rows
