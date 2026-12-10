"""Tests for the standalone credential-integrity validator + restore."""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from genesis.guardian import cred_integrity as ci
from genesis.guardian.cred_integrity import (
    DEFAULT_TARGETS,
    RESTORABLE_STATUSES,
    allowed_restore,
    check_all,
    resolve_passphrase,
    restore_file,
    validate_bytes,
    validate_file,
)

_HAS_GPG = shutil.which("gpg") is not None
_PASS = "test-passphrase-1234"  # noqa: S105 — synthetic test value


@pytest.fixture(autouse=True)
def _private_home_paths(_live_closure_secrets_path):
    """These filesystem tests supply private homes; exercise their legacy files.

    The suite's absent override would otherwise mask those synthetic files.
    A fixture-owned patch preserves the live-closure teardown order.
    """
    patch = pytest.MonkeyPatch()
    patch.delenv("SECRETS_PATH", raising=False)
    patch.delenv("GENESIS_REPO_ROOT", raising=False)
    yield
    patch.undo()

# ── validate_bytes: per-kind × corruption modes ─────────────────────────────


@pytest.mark.parametrize(
    ("kind", "data", "min_keys", "required", "status"),
    [
        ("dotenv", b"A=1\nB=2\nC=3\nD=4\nE=5\n", 5, (), "ok"),
        ("dotenv", b"", 5, (), "empty"),
        ("dotenv", b"   \n\n", 5, (), "empty"),
        ("dotenv", b"A=1\x00\x00\x00", 5, (), "nul_bytes"),
        ("dotenv", b"A=1\nB=2\n", 5, (), "parse_error"),          # too few keys
        ("dotenv", b"A=1\nB=2\nC=3\nD=4\nE=5\n", 5, ("Z",), "missing_keys"),
        ("json", b'{"claudeAiOauth": {"x": 1}}', 0, ("claudeAiOauth",), "ok"),
        ("json", b'{"bad": ', 0, (), "parse_error"),
        ("json", b"[]", 0, (), "parse_error"),                     # not a dict
        ("json", b"{}", 0, (), "parse_error"),                     # empty dict
        ("json", b'{"other": 1}', 0, ("claudeAiOauth",), "missing_keys"),
        ("yaml", b"github.com:\n  user: x\n", 0, (), "ok"),
        ("yaml", b"::: not yaml : [", 0, (), "parse_error"),
        ("yaml", b"just a scalar", 0, (), "parse_error"),          # not a mapping
        ("ssh_key", b"-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n", 0, (), "ok"),
        ("ssh_key", b"ssh-ed25519 AAAA...\n", 0, (), "parse_error"),  # a public key
        ("ssh_key", b"garbage", 0, (), "parse_error"),
    ],
)
def test_validate_bytes(kind, data, min_keys, required, status):
    result = validate_bytes(kind, data, required, min_keys)
    assert result.status == status
    assert result.ok == (status == "ok")


def test_nul_bytes_beats_everything():
    # A NUL-zeroed file (the outage signature) is corruption regardless of kind.
    assert validate_bytes("json", b'{"claudeAiOauth":1}\x00', ("claudeAiOauth",)).status == "nul_bytes"


def test_yaml_unavailable_degrades_to_ok(monkeypatch):
    monkeypatch.setattr(ci, "_YAML_OK", False)
    # Non-empty, no NUL → cannot prove corrupt without a parser → ok (never a
    # false restore). Empty/NUL still caught by the pre-checks.
    assert validate_bytes("yaml", b"anything non-empty").status == "ok"
    assert validate_bytes("yaml", b"").status == "empty"


# ── validate_file: missing vs absent disambiguation ─────────────────────────


def test_missing_with_backup_is_corruption(tmp_path):
    home = tmp_path / "home"
    backup = tmp_path / "backup"
    (backup / "secrets").mkdir(parents=True)
    (backup / "secrets" / "secrets.env.gpg").write_bytes(b"x")
    home.mkdir()
    t = DEFAULT_TARGETS[0]  # secrets_env
    r = validate_file(t, home, backup)
    assert r.status == "missing" and r.ok is False


def test_missing_without_backup_is_absent(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    t = DEFAULT_TARGETS[0]
    r = validate_file(t, home, None)
    assert r.status == "absent" and r.ok is True


def test_check_all_healthy_install(tmp_path):
    home = tmp_path / "home"
    (home / "genesis").mkdir(parents=True)
    (home / "genesis" / "secrets.env").write_text(
        "A=1\nB=2\nC=3\nD=4\nE=5\nGENESIS_BACKUP_PASSPHRASE=p\n"
    )
    results = check_all((DEFAULT_TARGETS[0],), home, None)
    assert results["secrets_env"].ok is True


# ── restore_file (real gpg) ─────────────────────────────────────────────────


def _encrypt(src_bytes: bytes, dst: Path, passphrase: str) -> None:
    """Encrypt bytes to dst.gpg exactly as scripts/backup.sh does."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(".plain")
    tmp.write_bytes(src_bytes)
    try:
        proc = subprocess.run(
            ["gpg", "--batch", "--yes", "--quiet", "--passphrase-fd", "0",
             "--symmetric", "--cipher-algo", "AES256", "-o", str(dst), str(tmp)],
            input=passphrase.encode(),
            capture_output=True,
        )
    finally:
        tmp.unlink()
    assert proc.returncode == 0, proc.stderr.decode()


@pytest.mark.skipif(not _HAS_GPG, reason="gpg not available")
def test_restore_happy_path(tmp_path):
    home = tmp_path / "home"
    backup = tmp_path / "backup"
    good = b"A=1\nB=2\nC=3\nD=4\nE=5\nGENESIS_BACKUP_PASSPHRASE=p\n"
    _encrypt(good, backup / "secrets" / "secrets.env.gpg", _PASS)
    # Corrupt original present (NUL-zeroed).
    target_path = home / "genesis" / "secrets.env"
    target_path.parent.mkdir(parents=True)
    target_path.write_bytes(b"\x00" * 64)

    t = DEFAULT_TARGETS[0]
    r = restore_file(t, home=home, backup_dir=backup, passphrase=_PASS)
    assert r.ok and r.action == "restored"
    assert target_path.read_bytes() == good
    assert oct(target_path.stat().st_mode)[-3:] == "600"
    assert r.aside_path and Path(r.aside_path).read_bytes() == b"\x00" * 64
    assert ".corrupt-" in r.aside_path


@pytest.mark.skipif(not _HAS_GPG, reason="gpg not available")
def test_restore_wrong_passphrase_leaves_original(tmp_path):
    home = tmp_path / "home"
    backup = tmp_path / "backup"
    _encrypt(b"A=1\nB=2\nC=3\nD=4\nE=5\n", backup / "secrets" / "secrets.env.gpg", _PASS)
    target_path = home / "genesis" / "secrets.env"
    target_path.parent.mkdir(parents=True)
    target_path.write_bytes(b"\x00" * 8)

    r = restore_file(DEFAULT_TARGETS[0], home=home, backup_dir=backup, passphrase="wrong")
    assert not r.ok and r.action == "decrypt_failed"
    assert target_path.read_bytes() == b"\x00" * 8  # untouched


@pytest.mark.skipif(not _HAS_GPG, reason="gpg not available")
def test_restore_invalid_backup_never_moves_original(tmp_path):
    """The safety invariant: a backup that decrypts to garbage must NOT move the
    (corrupt but present) original aside — validate-before-move."""
    home = tmp_path / "home"
    backup = tmp_path / "backup"
    _encrypt(b"\x00\x00\x00", backup / "secrets" / "secrets.env.gpg", _PASS)  # bad content
    target_path = home / "genesis" / "secrets.env"
    target_path.parent.mkdir(parents=True)
    target_path.write_bytes(b"A=1\n")  # a present original

    r = restore_file(DEFAULT_TARGETS[0], home=home, backup_dir=backup, passphrase=_PASS)
    assert not r.ok and r.action == "backup_invalid"
    assert target_path.read_bytes() == b"A=1\n"      # original untouched
    assert r.aside_path is None
    # No stray tmp/aside files left behind.
    leftovers = [p.name for p in target_path.parent.iterdir()]
    assert leftovers == ["secrets.env"]


def test_restore_no_backup(tmp_path):
    r = restore_file(DEFAULT_TARGETS[0], home=tmp_path / "h",
                     backup_dir=tmp_path / "b", passphrase=_PASS)
    assert not r.ok and r.action == "skipped_no_backup"


@pytest.mark.skipif(not _HAS_GPG, reason="gpg not available")
def test_restore_ssh_key_sets_dir_perms(tmp_path):
    home = tmp_path / "home"
    backup = tmp_path / "backup"
    key = b"-----BEGIN OPENSSH PRIVATE KEY-----\nabcdef\n-----END OPENSSH PRIVATE KEY-----\n"
    _encrypt(key, backup / "creds" / "ssh" / "id_ed25519.gpg", _PASS)
    t = next(t for t in DEFAULT_TARGETS if t.name == "ssh_id_ed25519")
    r = restore_file(t, home=home, backup_dir=backup, passphrase=_PASS)
    assert r.ok and r.action == "restored"
    assert oct((home / ".ssh").stat().st_mode)[-3:] == "700"
    assert oct((home / ".ssh" / "id_ed25519").stat().st_mode)[-3:] == "600"


# ── resolve_passphrase chain ────────────────────────────────────────────────


def test_resolve_passphrase_env_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("GENESIS_BACKUP_PASSPHRASE", "from-env")
    assert resolve_passphrase(tmp_path) == "from-env"


def test_resolve_passphrase_from_secrets(tmp_path, monkeypatch):
    monkeypatch.delenv("GENESIS_BACKUP_PASSPHRASE", raising=False)
    (tmp_path / "genesis").mkdir()
    (tmp_path / "genesis" / "secrets.env").write_text(
        "A=1\nGENESIS_BACKUP_PASSPHRASE=from-secrets\n"
    )
    assert resolve_passphrase(tmp_path) == "from-secrets"


def test_resolve_passphrase_corrupt_secrets_falls_to_escrow(tmp_path, monkeypatch):
    """The circular case: secrets.env is what's corrupt, so its passphrase is
    unusable — the escrow must win."""
    monkeypatch.delenv("GENESIS_BACKUP_PASSPHRASE", raising=False)
    (tmp_path / "genesis").mkdir()
    (tmp_path / "genesis" / "secrets.env").write_bytes(b"\x00" * 32)  # zeroed
    esc = tmp_path / ".genesis" / "shared" / "guardian"
    esc.mkdir(parents=True)
    (esc / "backup_passphrase.env").write_text("GENESIS_BACKUP_PASSPHRASE=from-escrow\n")
    assert resolve_passphrase(tmp_path) == "from-escrow"


def test_resolve_passphrase_none(tmp_path, monkeypatch):
    monkeypatch.delenv("GENESIS_BACKUP_PASSPHRASE", raising=False)
    assert resolve_passphrase(tmp_path) is None


# ── allowed_restore rate-cap ────────────────────────────────────────────────


def test_allowed_restore():
    now = datetime.now(UTC)
    recent = [(now - timedelta(hours=1)).isoformat(), (now - timedelta(hours=2)).isoformat()]
    old = [(now - timedelta(days=2)).isoformat()]
    assert allowed_restore(old, now, 3) is True
    assert allowed_restore(recent, now, 3) is True
    assert allowed_restore(recent, now, 2) is False
    assert allowed_restore(recent + old, now, 2) is False  # old ones don't count
    assert allowed_restore([], now, 0) is False


def _denied(directory):
    """The file's parent, with search taken away. Returns the callback that restores it."""
    if os.geteuid() == 0:
        pytest.skip("root ignores mode 000")
    directory.chmod(0o000)
    return lambda: directory.chmod(0o700)


@pytest.fixture
def exists_as_on_314(monkeypatch):
    """Python 3.14's Path.exists on every interpreter, so the suite on 3.12 still catches
    a check going back to it: there it raises, and a handler hides the difference."""
    monkeypatch.setattr(pathlib.Path, "exists", lambda self, **_: os.path.exists(self))


@pytest.mark.parametrize("backed_up", [True, False])
def test_a_parent_that_denies_search_is_unreadable_not_missing(
    tmp_path, request, backed_up, exists_as_on_314
):
    """Either answer would act on a key still on disk: "missing" restores over it, and
    "absent" reports a healthy host. Python 3.14's Path.exists answers False here."""
    home = tmp_path / "home"
    target = home / ".ssh" / "id_ed25519"
    target.parent.mkdir(parents=True)
    target.write_text("key")
    backup = tmp_path / "backup"
    entry = next(t for t in DEFAULT_TARGETS if t.name == "ssh_id_ed25519")
    if backed_up:
        (backup / entry.backup_rel).parent.mkdir(parents=True)
        (backup / entry.backup_rel).write_text("backup")
    request.addfinalizer(_denied(target.parent))
    r = validate_file(entry, home, backup if backed_up else None)
    assert (r.ok, r.status) == (False, "unreadable")
    assert r.status not in RESTORABLE_STATUSES


def test_a_backup_that_denies_search_is_unreadable_not_absent(tmp_path, request, exists_as_on_314):
    """No file and no way to tell whether a backup exists: not proof of "never provisioned"."""
    home = tmp_path / "home"
    home.mkdir()
    backup = tmp_path / "backup"
    entry = next(t for t in DEFAULT_TARGETS if t.name == "ssh_id_ed25519")
    (backup / entry.backup_rel).parent.mkdir(parents=True)
    (backup / entry.backup_rel).write_text("backup")
    request.addfinalizer(_denied(backup))
    r = validate_file(entry, home, backup)
    assert (r.ok, r.status) == (False, "unreadable")


def test_one_denied_target_leaves_the_others_checked(tmp_path, request, exists_as_on_314):
    """It used to raise on 3.12, so one denied file left every other target unchecked."""
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    request.addfinalizer(_denied(home / ".ssh"))
    results = check_all(None, home, None)
    assert results["ssh_id_ed25519"].status == "unreadable"
    assert results["gh_hosts"].status == "absent"


def test_a_good_file_stays_ok_when_its_backup_cannot_be_checked(tmp_path, request):
    home = tmp_path / "home"
    entry = next(t for t in DEFAULT_TARGETS if t.name == "gh_hosts")
    (home / entry.path).parent.mkdir(parents=True)
    (home / entry.path).write_text("github.com:\n  user: x\n")
    backup = tmp_path / "backup"
    backup.mkdir()
    request.addfinalizer(_denied(backup))
    assert validate_file(entry, home, backup).status == "ok"


def test_a_symlink_loop_is_absent_or_restorable_as_it_always_was(tmp_path):
    """Nothing can be read through one, and a restore heals it."""
    home = tmp_path / "home"
    entry = next(t for t in DEFAULT_TARGETS if t.name == "ssh_id_ed25519")
    (home / ".ssh").mkdir(parents=True)
    (home / entry.path).symlink_to(home / entry.path)
    assert validate_file(entry, home, None).status == "absent"
    backup = tmp_path / "backup"
    (backup / entry.backup_rel).parent.mkdir(parents=True)
    (backup / entry.backup_rel).write_text("backup")
    assert validate_file(entry, home, backup).status == "missing"


@pytest.mark.parametrize("denied", ["backups", "backups/genesis-backups", ".ssh"])
def test_the_piped_check_reports_rather_than_crashes(tmp_path, request, denied):
    """The route the guardian runs: on 3.12 this crashed and the whole tick was lost, a
    corrupt file included. On 3.14 a denied backups directory read as no backup."""
    home = tmp_path / "home"
    (home / "backups" / "genesis-backups").mkdir(parents=True)
    (home / ".ssh").mkdir()
    (home / "genesis").mkdir()
    (home / "genesis" / "secrets.env").write_text("")  # corrupt, and must still be seen
    request.addfinalizer(_denied(home / denied))
    proc = subprocess.run(
        [sys.executable, "-", "check", "--json", "--home", str(home)],
        input=Path(ci.__file__).read_text(),
        capture_output=True,
        text=True,
        cwd=str(tmp_path),
        env={"PATH": os.environ.get("PATH", ""), "HOME": str(home)},
    )
    assert proc.returncode == 0, proc.stderr
    results = json.loads(proc.stdout)["results"]
    assert results["secrets_env"]["ok"] is False
    assert results["ssh_id_ed25519"]["status"] == "unreadable"


def test_passphrase_lookup_survives_a_denied_directory(tmp_path, request, monkeypatch):
    """Self-heal runs it outside any handler, and raising here loses the status file
    that carries the alert."""
    monkeypatch.delenv("GENESIS_BACKUP_PASSPHRASE", raising=False)
    (tmp_path / "genesis").mkdir()
    (tmp_path / ".genesis").mkdir()
    request.addfinalizer(_denied(tmp_path / "genesis"))
    request.addfinalizer(_denied(tmp_path / ".genesis"))
    assert ci.resolve_passphrase(tmp_path) is None


def test_a_file_under_a_file_is_absent(tmp_path):
    """ENOTDIR is no such file, as it always was: a path can't exist below a file."""
    home = tmp_path / "home"
    home.mkdir()
    (home / ".ssh").write_text("not a directory")
    entry = next(t for t in DEFAULT_TARGETS if t.name == "ssh_id_ed25519")
    assert validate_file(entry, home, None).status == "absent"


def test_restorable_statuses_exclude_unreadable():
    assert "unreadable" not in RESTORABLE_STATUSES
    assert "absent" not in RESTORABLE_STATUSES
    assert {"missing", "empty", "nul_bytes", "parse_error"} <= RESTORABLE_STATUSES


# ── Standalone-ness: pipe mode must match in-process AND import no genesis.* ──


def test_pipe_mode_parity_and_no_genesis_imports(tmp_path):
    """The guardian runs this module by piping its SOURCE into a bare python3.
    This proves (a) it runs with zero package context — failing the build if any
    `genesis.*` import is added — and (b) the pipe verdict matches check_all()."""
    home = tmp_path / "home"
    (home / "genesis").mkdir(parents=True)
    (home / "genesis" / "secrets.env").write_text("A=1\nB=2\nC=3\nD=4\nE=5\n")
    (home / ".claude").mkdir()
    (home / ".claude" / ".credentials.json").write_text("not json{")  # corrupt

    module_src = Path(ci.__file__).read_text()
    # Run in an isolated dir with NO access to the genesis package on sys.path.
    proc = subprocess.run(
        [sys.executable, "-", "check", "--json", "--home", str(home)],
        input=module_src,
        capture_output=True,
        text=True,
        cwd=str(tmp_path),
        env={"PATH": os.environ.get("PATH", ""), "HOME": str(home)},
    )
    assert proc.returncode == 0, proc.stderr
    piped = json.loads(proc.stdout)["results"]
    assert piped["secrets_env"]["status"] == "ok"
    assert piped["claude_credentials"]["status"] == "parse_error"

    in_proc = check_all(None, home, None)
    assert piped["secrets_env"]["status"] == in_proc["secrets_env"].status
    assert piped["claude_credentials"]["status"] == in_proc["claude_credentials"].status


def test_cli_backup_dir_follows_home(tmp_path, capsys, monkeypatch):
    """CLI --home must tie the default backup dir to the RESOLVED home, not $HOME
    — otherwise a sandbox leaks to the real backup clone (missing vs absent)."""
    from genesis.guardian.cred_integrity import main

    # A real HOME with a backup clone that would (wrongly) be consulted.
    real_home = tmp_path / "real"
    (real_home / "backups" / "genesis-backups" / "secrets").mkdir(parents=True)
    (real_home / "backups" / "genesis-backups" / "secrets" / "secrets.env.gpg").write_bytes(b"x")
    monkeypatch.setenv("HOME", str(real_home))

    sandbox = tmp_path / "sandbox"  # no backups here
    sandbox.mkdir()
    main(["check", "--json", "--home", str(sandbox)])
    out = json.loads(capsys.readouterr().out)["results"]
    # secrets.env is missing in the sandbox and there's NO sandbox backup →
    # must be "absent", not "missing" (which would mean the real clone leaked in).
    assert out["secrets_env"]["status"] == "absent"
    assert out["secrets_env"]["backup_exists"] is False


def test_secrets_env_small_but_valid_is_ok():
    """min_keys=1: a legitimate small secrets.env (few keys) must NOT be flagged
    corrupt — only a file that parses to ZERO keys is."""
    t = DEFAULT_TARGETS[0]
    assert t.min_keys == 1
    assert validate_bytes(t.kind, b"A=1\nB=2\n", t.required_keys, t.min_keys).ok
    # Garbage with no key=value lines → 0 keys → parse_error (restorable).
    assert validate_bytes(t.kind, b"just some prose\nno equals here\n",
                          t.required_keys, t.min_keys).status == "parse_error"


@pytest.mark.skipif(not _HAS_GPG, reason="gpg not available")
def test_restore_placement_failure_leaves_no_plaintext_temp(tmp_path, monkeypatch):
    """If placement fails after the decrypted temp is written, the plaintext temp
    must be cleaned up (no secret left on disk)."""
    home = tmp_path / "home"
    backup = tmp_path / "backup"
    _encrypt(b"A=1\nB=2\nC=3\n", backup / "secrets" / "secrets.env.gpg", _PASS)
    target_path = home / "genesis" / "secrets.env"
    target_path.parent.mkdir(parents=True)
    target_path.write_bytes(b"\x00" * 8)

    real_replace = os.replace

    def failing_replace(src, dst):
        # Fail only the final tmp→target placement, not the aside move.
        if Path(src).parent.name == ".gpg-restore-credentials":
            raise OSError("simulated placement failure")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", failing_replace)
    r = restore_file(DEFAULT_TARGETS[0], home=home, backup_dir=backup, passphrase=_PASS)
    assert not r.ok and r.action == "error"
    # No plaintext stage, and no empty staging directory either.
    assert not (target_path.parent / ".gpg-restore-credentials").exists()


@pytest.mark.skipif(not _HAS_GPG, reason="gpg not available")
@pytest.mark.parametrize("mode", ["decrypt", "credential"])
def test_interrupted_restore_is_private_and_the_next_restore_sweeps_it(tmp_path, mode):
    home = tmp_path / "home"
    backup = tmp_path / "backup"
    source = backup / "creds" / "genesis.yaml.gpg"
    target = home / ".genesis" / "config" / "genesis.yaml"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"old: true\n")
    _encrypt(b"restored: true\n", source, _PASS)
    child = r"""
import os
import sys
from pathlib import Path
from genesis.guardian import cred_integrity as ci

mode, home, backup, source, target, password = sys.argv[1:]
def crash_after_plaintext(src, password, stream, scratch):
    stream.write(b"fixture")
    stream.flush()
    os._exit(87)

def crash_during_placement(fd, data):
    os.write(fd, b"fixture")
    os._exit(87)

if mode == "decrypt":
    ci._gpg_run = crash_after_plaintext
    ci.decrypt_backup_file(Path(source), Path(target), password)
else:
    ci._write_all = crash_during_placement
    item = next(item for item in ci.DEFAULT_TARGETS if item.name == "genesis_yaml")
    ci.restore_file(item, home=Path(home), backup_dir=Path(backup), passphrase=password)
"""
    # The child must import the module under test, not whichever checkout the
    # interpreter's editable install points at.
    src = Path(ci.__file__).resolve().parents[2]
    result = subprocess.run(
        [sys.executable, "-c", child, mode, str(home), str(backup), str(source), str(target), _PASS],
        capture_output=True, timeout=25, env={**os.environ, "PYTHONPATH": str(src)},
    )
    assert result.returncode == 87, result.stderr
    stages = target.parent / ".gpg-restore-credentials"
    leftover, = stages.iterdir()
    assert leftover.suffix == ".tmp"
    assert leftover.stat().st_mode & 0o777 == 0o600
    assert target.read_bytes() == b"old: true\n"
    unrelated = stages / "operator-note"
    unrelated.write_bytes(b"preserve")
    ci.decrypt_backup_file(source, target, _PASS)
    assert list(stages.iterdir()) == [unrelated]
    assert target.read_bytes() == b"restored: true\n"


@pytest.mark.skipif(not _HAS_GPG, reason="gpg not available")
def test_a_finished_restore_adds_nothing_beside_its_target(tmp_path):
    """Success and refusal alike leave the target's directory as they found it:
    restore.sh stages the card vault there and promises a refused archive adds
    nothing (test_payment_vault_backup)."""
    source = tmp_path / "src" / "x.gpg"
    _encrypt(b"restored: true\n", source, _PASS)
    out = tmp_path / "out"
    out.mkdir()
    ci.decrypt_backup_file(source, out / "x", _PASS)
    assert sorted(p.name for p in out.iterdir()) == ["x"]
    bogus = tmp_path / "src" / "bogus.gpg"
    bogus.write_bytes(os.urandom(256))
    with pytest.raises(ci._DecryptError):
        ci.decrypt_backup_file(bogus, out / "y", _PASS)
    assert sorted(p.name for p in out.iterdir()) == ["x"]


def test_a_waiting_restore_relocks_when_the_holder_removes_the_stage_dir(tmp_path, monkeypatch):
    """The holder removes the emptied staging directory on exit. A restore that
    opened the directory before that and waited on its lock must not stage into
    the removed one: it re-creates the directory and locks the linked copy."""
    import fcntl
    import threading

    real_flock = fcntl.flock
    waiting = threading.Event()

    def flock(fd, op):
        waiting.set()
        return real_flock(fd, op)

    monkeypatch.setattr(ci.fcntl, "flock", flock)
    seen: list = []

    def second():
        try:
            with ci._restore_stage(tmp_path) as (fd, stage):
                os.close(fd)
                lock = os.open(stage.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    seen.append((stage.exists(), stage.parent.is_dir()))
                    with pytest.raises(BlockingIOError):
                        real_flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(lock)
        except Exception as exc:  # surfaced below; a thread cannot fail the test
            seen.append(exc)

    with ci._restore_stage(tmp_path) as (fd, _active):
        os.close(fd)
        waiting.clear()
        worker = threading.Thread(target=second)
        worker.start()
        assert waiting.wait(10)
    worker.join(10)
    assert not worker.is_alive()
    assert seen == [(True, True)], seen
    assert not (tmp_path / ".gpg-restore-credentials").exists()


def test_stage_lock_prevents_active_cleanup(tmp_path):
    import fcntl

    with ci._restore_stage(tmp_path) as (fd, active):
        os.close(fd)
        lock = os.open(active.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            assert active.exists()
        finally:
            os.close(lock)
    assert not active.exists()


def _abandon_stage(directory: Path) -> Path:
    """A child enters _restore_stage, writes plaintext and dies with no cleanup."""
    child = r"""
import os
import sys
from pathlib import Path
from genesis.guardian import cred_integrity as ci

with ci._restore_stage(Path(sys.argv[1])) as (fd, name):
    os.write(fd, b"plaintext")
    os._exit(87)
"""
    directory.mkdir(parents=True, exist_ok=True)
    src = Path(ci.__file__).resolve().parents[2]
    result = subprocess.run(
        [sys.executable, "-c", child, str(directory)],
        capture_output=True, timeout=25, env={**os.environ, "PYTHONPATH": str(src)},
    )
    assert result.returncode == 87, result.stderr
    (leftover,) = (directory / ".gpg-restore-credentials").iterdir()
    return leftover


def test_sweep_removes_an_abandoned_stage_and_then_its_directory(tmp_path):
    _abandon_stage(tmp_path)
    assert ci.sweep_restore_stages(tmp_path) is True
    assert not (tmp_path / ".gpg-restore-credentials").exists()
    assert ci.sweep_restore_stages(tmp_path) is True  # nothing there: still clean


def test_sweep_keeps_an_unrelated_entry_and_the_directory_holding_it(tmp_path):
    leftover = _abandon_stage(tmp_path)
    unrelated = leftover.parent / "operator-note"
    unrelated.write_bytes(b"preserve")
    assert ci.sweep_restore_stages(tmp_path) is True
    assert list(leftover.parent.iterdir()) == [unrelated]


def test_sweep_never_touches_a_live_stage(tmp_path):
    abandoned = _abandon_stage(tmp_path)
    with ci._restore_stage(tmp_path) as (fd, active):
        os.close(fd)
        # The holder swept the abandoned stage when it took the lock.
        assert not abandoned.exists()
        assert ci.sweep_restore_stages(tmp_path) is False
        assert ci.main(["sweep-stages", str(tmp_path)]) == 1
        assert active.exists()
    assert not active.parent.exists()


def test_sweep_never_removes_a_staging_directory_that_replaced_the_one_it_locked(
    tmp_path, monkeypatch
):
    """Between the sweep's open and its lock, a finishing restore removes the
    staging directory and a new restore creates and locks a fresh one (still
    empty: its stage is not made yet). The sweep's lock is then on the removed
    directory, so it must re-check identity and leave the fresh, live one."""
    import fcntl

    _abandon_stage(tmp_path)
    stage_dir = tmp_path / ".gpg-restore-credentials"
    real_flock = fcntl.flock
    held: list[int] = []

    def flock(fd, op):
        if not held:
            stage_dir.rename(tmp_path / "removed-by-a-finishing-restore")
            stage_dir.mkdir(mode=0o700)
            live = os.open(stage_dir, os.O_RDONLY | os.O_DIRECTORY)
            real_flock(live, fcntl.LOCK_EX)
            held.append(live)
        return real_flock(fd, op)

    monkeypatch.setattr(ci.fcntl, "flock", flock)
    try:
        assert ci.sweep_restore_stages(tmp_path) is False
        assert stage_dir.is_dir()
        assert os.stat(stage_dir).st_ino == os.fstat(held[0]).st_ino
    finally:
        for fd in held:
            os.close(fd)


def test_sweep_does_not_follow_symlinks(tmp_path):
    elsewhere = tmp_path / "elsewhere"
    leftover = _abandon_stage(elsewhere)
    linked_stage = tmp_path / "a"
    linked_stage.mkdir()
    (linked_stage / ".gpg-restore-credentials").symlink_to(leftover.parent)
    linked_dir = tmp_path / "b"
    linked_dir.symlink_to(elsewhere)
    assert ci.sweep_restore_stages(linked_stage) is False
    assert ci.sweep_restore_stages(linked_dir) is False
    assert leftover.exists()


def test_sweep_leaves_a_staging_directory_that_is_not_private(tmp_path):
    leftover = _abandon_stage(tmp_path)
    leftover.parent.chmod(0o755)
    assert ci.sweep_restore_stages(tmp_path) is False
    assert leftover.exists()


def test_sweep_stages_cli_sweeps_every_named_directory(tmp_path):
    first, second, absent = tmp_path / "one", tmp_path / "two", tmp_path / "absent"
    _abandon_stage(first)
    _abandon_stage(second)
    assert ci.main(["sweep-stages", str(first), str(second), str(absent)]) == 0
    assert not (first / ".gpg-restore-credentials").exists()
    assert not (second / ".gpg-restore-credentials").exists()


def test_default_targets_match_backup_paths():
    """Guard: EVERY target's backup_rel matches scripts/backup.sh §8 naming.

    Derived from backup.sh rather than a hand-listed sample. The previous
    version's docstring said "every target" while its body asserted four of
    them, so a new target — and a typo in its backup_rel — joined the unchecked
    set silently. That matters more here than in most tests: cred_integrity's
    own module docstring makes the name/path match a MUST, because a mismatch
    means a corrupt file has no decryptable last-known-good copy and the
    restore no-ops. The repo's enumerate-don't-spot-check rule, applied to the
    test that exists to enforce an enumeration.
    """
    spec = (
        pathlib.Path(__file__).resolve().parents[2] / "scripts" / "backup.sh"
    ).read_text(encoding="utf-8")

    checked = 0
    for t in DEFAULT_TARGETS:
        if t.backup_rel.startswith("creds/ssh/"):
            continue  # §8 sweeps all of ~/.ssh by find(1), not the named list
        if not t.backup_rel.startswith("creds/"):
            continue  # secrets.env is §7 (its own GPG step), not the §8 loop
        flat = t.backup_rel.removeprefix("creds/").removesuffix(".gpg")
        assert f'"$HOME/{t.path}:{flat}"' in spec, (
            f"{t.name}: backup.sh §8 has no entry producing creds/{flat}.gpg "
            f"from $HOME/{t.path}"
        )
        checked += 1

    # A derived assertion that matched nothing would pass silently; pin the
    # population so an empty sweep is a failure rather than a clean run.
    assert checked >= 5, f"only {checked} §8 targets checked — the filter is wrong"


def test_secrets_env_is_backed_up_by_its_own_section():
    """secrets_env is excluded from the §8 loop above; prove it is not simply
    unbacked-up. Without this the exclusion could hide a real gap."""
    spec = (
        pathlib.Path(__file__).resolve().parents[2] / "scripts" / "backup.sh"
    ).read_text(encoding="utf-8")
    target = next(t for t in DEFAULT_TARGETS if t.name == "secrets_env")
    assert target.backup_rel == "secrets/secrets.env.gpg"
    assert "secrets/secrets.env.gpg" in spec


# ── decrypt-backup-stream CLI (real gpg) ────────────────────────────────────

_CI_SCRIPT = Path(ci.__file__)


@pytest.mark.skipif(not _HAS_GPG, reason="gpg not available")
@pytest.mark.parametrize(
    ("passphrase", "rc", "out"),
    [(_PASS, 0, b"line one\nline two\n"), ("not-the-passphrase", 1, b"")],
)
def test_decrypt_backup_stream_cli(tmp_path, passphrase, rc, out):
    """Plaintext goes to stdout and the exit status is 0 only once GPG has
    authenticated the whole message; a wrong passphrase prints nothing."""
    (tmp_path / ".gnupg").mkdir(mode=0o700)  # as on any install; gpg fails without it
    art = tmp_path / "a.gpg"
    _encrypt(b"line one\nline two\n", art, _PASS)
    proc = subprocess.run(
        [sys.executable, str(_CI_SCRIPT), "decrypt-backup-stream", str(art)],
        input=passphrase.encode(),
        capture_output=True,
        env={"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path)},
    )
    assert proc.returncode == rc, proc.stderr
    assert proc.stdout == out
    names = sorted(p.name for p in tmp_path.iterdir() if p.name not in ("tmp", ".gnupg"))
    assert names == ["a.gpg"]


@pytest.mark.skipif(not _HAS_GPG, reason="gpg not available")
def test_decrypt_backup_stream_cli_rejects_a_tampered_artifact(tmp_path):
    """The contract's centre: bytes may already have been written, but a
    message that fails authentication at the end exits non-zero."""
    (tmp_path / ".gnupg").mkdir(mode=0o700)
    art = tmp_path / "t.gpg"
    _encrypt(os.urandom(1 << 20), art, _PASS)
    raw = bytearray(art.read_bytes())
    raw[-30] ^= 0xFF  # inside the final packet / MDC
    art.write_bytes(bytes(raw))
    proc = subprocess.run(
        [sys.executable, str(_CI_SCRIPT), "decrypt-backup-stream", str(art)],
        input=_PASS.encode(),
        capture_output=True,
        env={"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path)},
    )
    assert proc.returncode == 1, (proc.returncode, proc.stderr)


@pytest.mark.skipif(not _HAS_GPG, reason="gpg not available")
def test_decrypt_backup_stream_cli_fails_when_reader_stops(tmp_path):
    """A consumer that stops reading early (sqlite3 bailing on an error) must
    not leave the stream reading as a success."""
    (tmp_path / ".gnupg").mkdir(mode=0o700)
    art = tmp_path / "big.gpg"
    _encrypt(os.urandom(4 << 20), art, _PASS)
    script = (
        f'"{sys.executable}" "{_CI_SCRIPT}" decrypt-backup-stream "{art}" '
        '| head -c 10 > /dev/null; echo "${PIPESTATUS[0]}"'
    )
    proc = subprocess.run(
        ["bash", "-c", script],
        input=_PASS.encode(),
        capture_output=True,
        env={"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path)},
    )
    assert proc.stdout.strip() not in (b"0", b""), proc


def test_an_explicit_repo_root_finds_a_checkout_outside_home_genesis(tmp_path):
    from genesis.guardian import cred_integrity as ci

    home = tmp_path / "home"
    checkout = tmp_path / "elsewhere"
    checkout.mkdir(parents=True)
    (checkout / "secrets.env").write_text("K=v\n")
    assert ci.resolve_secrets_path(home) == home / "genesis" / "secrets.env"
    assert ci.resolve_secrets_path(home, checkout) == checkout / "secrets.env"
    target = next(t for t in ci.DEFAULT_TARGETS if t.name == "secrets_env")
    assert ci.credential_path(target, home, checkout) == checkout / "secrets.env"
    # The home config still outranks any checkout.
    (home / ".config" / "genesis").mkdir(parents=True)
    (home / ".config" / "genesis" / "secrets.env").write_text("K=v\n")
    assert ci.resolve_secrets_path(home, checkout) == home / ".config" / "genesis" / "secrets.env"
