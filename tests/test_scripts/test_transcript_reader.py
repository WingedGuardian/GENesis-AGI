"""Portable source archives preserve provenance and refuse unsafe payloads."""

import errno
import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

from tests.test_scripts.test_restore_offsite_pull import (
    _NEW,
    _db_value,
    _extra_archive,
    _run,
    _snapshot,
)
from tests.test_scripts.test_restore_offsite_pull import sandbox as sandbox

SPEC = importlib.util.spec_from_file_location(
    "transcript_archive", Path(__file__).parents[2] / "scripts/lib/transcript_archive.py"
)
archive = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(archive)


def payload(tmp_path, relative="project/subagents/agent-a.jsonl", content=b"raw\n", kind=None):
    path = tmp_path / "source.tar"
    with tarfile.open(path, "w") as out:
        info = tarfile.TarInfo(relative)
        info.size = len(content)
        info.pax_headers = {
            "genesis.mtime_ns": "1234567890000000000",
            "genesis.sha256": hashlib.sha256(content).hexdigest(),
        }
        if kind is not None:
            info.type = kind
            info.size = 0
        out.addfile(info, io.BytesIO(content))
    return path, archive.object_name(relative)

def selection_setup(tmp_path, monkeypatch):
    root, cipher, scratch = (tmp_path / name for name in ('root', 'cipher', 'scratch'))
    for directory in (cipher, scratch):
        directory.mkdir()
    monkeypatch.setattr(archive, 'crypt', lambda src, dst, *a, **k: dst.write_bytes(src.read_bytes()))
    plain, name = payload(tmp_path, relative='p/a.jsonl', content=b'v2')
    (cipher / name).write_bytes(plain.read_bytes())
    return root, cipher, scratch, name


@pytest.fixture
def legacy_pair(tmp_path, monkeypatch):
    root, cipher, scratch, gnupg = (tmp_path / name for name in ('target', 'legacy', 'scratch', 'gnupg'))
    for directory in (cipher, scratch, gnupg):
        directory.mkdir(mode=0o700)
    monkeypatch.setenv('GNUPGHOME', str(gnupg))
    def make(equal=True, empty=False, password=b'synthetic-legacy-pair'):
        plain = b'' if empty else b'owned plaintext\n' * 5000
        encrypted = plain if equal else b'owned encrypted copy\n' * 5000
        (cipher / 'a.jsonl').write_bytes(plain)
        source = tmp_path / 'encryption-source'
        source.write_bytes(encrypted)
        archive.crypt(source, cipher / 'a.jsonl.gpg', password)
        return root, cipher, scratch, password, plain, encrypted
    yield make
    cleanup = subprocess.run(['gpgconf', '--homedir', str(gnupg), '--kill', 'gpg-agent'], capture_output=True)
    assert cleanup.returncode == 0


@pytest.mark.parametrize('equal', [False, True])
@pytest.mark.parametrize('preference', [None, 'legacy', 'legacy-plain', 'legacy-encrypted', 'v2'])
@pytest.mark.parametrize('dry_run', [False, True])
def test_real_legacy_encoding_choice_is_lossless_or_explicit(legacy_pair, equal, preference, dry_run):
    root, cipher, scratch, password, plain, encrypted = legacy_pair(equal)
    preferences = () if preference is None else ('p/a.jsonl=' + preference,)
    failed = archive.restore_set(cipher, root, 'p', scratch, password, dry_run=dry_run, preferences=preferences)
    resolved = preference != 'v2' and (equal or preference in ('legacy-plain', 'legacy-encrypted'))
    assert failed is not resolved
    if dry_run or not resolved:
        assert not root.exists()
    else:
        assert (root / 'p/a.jsonl').read_bytes() == (plain if preference == 'legacy-plain' else encrypted)


@pytest.mark.parametrize('preference', [None, 'legacy', 'legacy-encrypted'])
def test_duplicate_legacy_does_not_hide_v2_ambiguity(legacy_pair, tmp_path, preference):
    root, cipher, scratch, password, _plain, encrypted = legacy_pair()
    tar, name = payload(tmp_path, relative='p/a.jsonl', content=b'v2 candidate')
    archive.crypt(tar, cipher / name, password)
    preferences = () if preference is None else ('p/a.jsonl=' + preference,)
    assert archive.restore_set(cipher, root, 'p', scratch, password, preferences=preferences) is (preference is None)
    if preference is None:
        assert not root.exists()
    else:
        assert (root / 'p/a.jsonl').read_bytes() == encrypted


@pytest.mark.parametrize('empty', [False, True])
def test_identical_legacy_and_v2_uses_authenticated_source_time(legacy_pair, tmp_path, empty):
    root, cipher, scratch, password, plain, _encrypted = legacy_pair(empty=empty)
    capture, name = payload(tmp_path, relative='p/a.jsonl', content=plain)
    archive.crypt(capture, cipher / name, password)
    target = root / 'p/a.jsonl'
    target.parent.mkdir(parents=True)
    target.write_bytes(b'existing')
    newer = 1234567890000000001
    os.utime(target, ns=(newer, newer))

    assert not archive.restore_set(cipher, root, 'p', scratch, password)
    assert target.read_bytes() == b'existing'
    assert not archive.restore_set(cipher, root, 'p', scratch, password, force=True, dry_run=True)
    assert target.read_bytes() == b'existing'
    assert not archive.restore_set(cipher, root, 'p', scratch, password, force=True)
    assert target.read_bytes() == plain
    assert target.stat().st_mtime_ns == 1234567890000000000


def test_one_matching_legacy_encoding_cannot_hide_a_differing_copy(legacy_pair, tmp_path):
    root, cipher, scratch, password, plain, encrypted = legacy_pair(equal=False)
    capture, name = payload(tmp_path, relative='p/a.jsonl', content=encrypted)
    archive.crypt(capture, cipher / name, password)

    assert archive.restore_set(cipher, root, 'p', scratch, password)
    assert not root.exists()
    assert not archive.restore_set(
        cipher, root, 'p', scratch, password, preferences=('p/a.jsonl=legacy-plain',)
    )
    assert (root / 'p/a.jsonl').read_bytes() == plain


@pytest.mark.parametrize('selected', ['a.jsonl', 'a.jsonl.gpg'])
def test_selected_inventory_excludes_other_legacy_encoding(legacy_pair, selected):
    root, cipher, scratch, password, plain, encrypted = legacy_pair(False)
    assert not archive.restore_set(cipher, root, 'p', scratch, password, selected={selected}, preferences=('p/a.jsonl=legacy',))
    assert (root / 'p/a.jsonl').read_bytes() == (plain if selected == 'a.jsonl' else encrypted)


@pytest.mark.parametrize('equal', [False, True])
@pytest.mark.parametrize('force,dry_run', [(False, False), (True, False), (False, True), (True, True)])
def test_legacy_encoding_choice_preserves_destination_policy(legacy_pair, equal, force, dry_run):
    root, cipher, scratch, password, _plain, encrypted = legacy_pair(equal)
    target = root / 'p/a.jsonl'
    target.parent.mkdir(parents=True)
    target.write_bytes(b'keep existing destination')
    assert not archive.restore_set(cipher, root, 'p', scratch, password, force=force, dry_run=dry_run,
                                   preferences=('p/a.jsonl=legacy-encrypted',))
    assert target.read_bytes() == (encrypted if force and not dry_run else b'keep existing destination')


def test_invalid_nonchosen_legacy_encoding_still_reports_incomplete(legacy_pair):
    root, cipher, scratch, password, plain, _encrypted = legacy_pair()
    (cipher / 'a.jsonl.gpg').write_bytes(b'invalid ciphertext')
    assert archive.restore_set(cipher, root, 'p', scratch, password, preferences=('p/a.jsonl=legacy-plain',))
    assert (root / 'p/a.jsonl').read_bytes() == plain


def test_identical_empty_legacy_encodings_restore(legacy_pair):
    root, cipher, scratch, password, _plain, _encrypted = legacy_pair(empty=True)
    assert not archive.restore_set(cipher, root, 'p', scratch, password)
    assert (root / 'p/a.jsonl').read_bytes() == b''

def test_capture_and_restore_mtime_force_and_dryrun(tmp_path):
    source = tmp_path / "session.jsonl"
    source.write_bytes(b'{"message":"hello"}\n')
    os.utime(source, ns=(1234567890000000001, 1234567890000000001))
    tar = tmp_path / "captured.tar"
    relative = "project/session.jsonl"
    archive.capture(source, relative, tar)
    root = tmp_path / "restored"
    name = archive.object_name(relative)
    assert archive.restore(tar, root, name, dry_run=True)
    assert not root.exists()
    assert archive.restore(tar, root, name)
    target = root / relative
    assert target.read_bytes() == source.read_bytes()
    assert target.stat().st_mtime_ns == source.stat().st_mtime_ns
    target.write_text("newer")
    assert not archive.restore(tar, root, name)
    assert archive.restore(tar, root, name, force=True)

@pytest.mark.parametrize(
    "relative", ["../escape.jsonl", "/absolute.jsonl", "p/../x.jsonl", "p//x.jsonl"]
)
def test_unsafe_names(tmp_path, relative):
    path, name = payload(tmp_path, relative)
    with pytest.raises(ValueError):
        archive.restore(path, tmp_path / "root", name)

@pytest.mark.parametrize(
    "kind", [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.DIRTYPE, tarfile.FIFOTYPE]
)
def test_nonregular_member(tmp_path, kind):
    path, name = payload(tmp_path, kind=kind)
    with pytest.raises(ValueError):
        archive.restore(path, tmp_path / "root", name)

def test_multiple_members_and_wrong_identity(tmp_path):
    path, name = payload(tmp_path)
    with pytest.raises(ValueError):
        archive.restore(path, tmp_path / "root", "v2-wrong.tar.gpg")
    with tarfile.open(path, "a") as out:
        out.addfile(tarfile.TarInfo("other"))
    with pytest.raises(ValueError):
        archive.restore(path, tmp_path / "root", name)

def test_destination_symlink(tmp_path):
    path, name = payload(tmp_path)
    root = tmp_path / "root"
    root.mkdir()
    (root / "project").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError):
        archive.restore(path, root, name)

def test_shell_selected_snapshot_ignores_stale_cache(sandbox, tmp_path):
    _snapshot(sandbox, "archive-host", _NEW)
    selected = sandbox["offsite"] / "Genesis/archive-host" / _NEW / "transcripts"
    selected.mkdir()
    cache = sandbox["backup"] / "transcripts"
    cache.mkdir()
    root = tmp_path / "inputs"
    scratch = tmp_path / "scratch"
    root.mkdir()
    scratch.mkdir()
    (root / "selected.jsonl").write_text("selected source")
    assert not archive.backup(root, selected, scratch, b"testpass")
    (root / "selected.jsonl").unlink()
    (root / "stale.jsonl").write_text("stale source")
    assert not archive.backup(root, cache, scratch, b"testpass")
    result = _run(sandbox, host_override="archive-host")
    assert result.returncode == 0, result.stdout + result.stderr
    restored = sandbox["home"] / ".claude/projects"
    assert (restored / "selected.jsonl").read_text() == "selected source"
    assert not (restored / "stale.jsonl").exists()

def test_filesystem_surrogate_path_roundtrip(tmp_path):
    relative = os.fsdecode(b'project/session-\xff.jsonl')
    source = tmp_path / os.fsdecode(b'source-\xff.jsonl')
    source.write_bytes(b'data')
    plain = tmp_path / 'capture.tar'
    archive.capture(source, relative, plain)
    assert archive.restore(plain, tmp_path / 'restored', archive.object_name(relative))
    assert (tmp_path / 'restored' / relative).read_bytes() == b'data'

def test_incomparable_legacy_v2_is_conflict_even_force(tmp_path, monkeypatch, capsys):
    root, cipher, scratch, name = selection_setup(tmp_path, monkeypatch)
    (cipher / 'a.jsonl.gpg').write_bytes(b'legacy')
    assert archive.restore_set(cipher, root, 'p', scratch, b'p', force=True)
    assert not root.exists()
    assert 'incomparable' in capsys.readouterr().err
    assert not archive.restore_set(cipher, root, 'p', scratch, b'p', preferences=['p/a.jsonl=legacy'])
    assert (root / 'p/a.jsonl').read_bytes() == b'legacy'

@pytest.mark.parametrize(
    "pool_version,scenario",
    [
        (1, "recover"),
        (1, "recover legacy marker"),
        (2, "recover"),
        (2, "recover with omissions"),
        (2, "legacy objects"),
        (2, "wrong generation"),
        (2, "corrupt objects"),
        (2, "no declaration"),
        (2, "bad declaration"),
        (2, "bad snapshot format"),
    ],
)
def test_shell_reads_bound_pool_without_confusing_formats(
    sandbox, tmp_path, legacy_pair, pool_version, scenario,
):
    host = sandbox['offsite'] / 'Genesis/archive-host'
    _snapshot(sandbox, 'archive-host', _NEW)
    offsite = host / _NEW
    marker = 'genesis-snapshot 1\ntranscript-pool 1\n'
    (offsite / 'transcripts').mkdir()
    _root, staging, scratch, password, plain, _encrypted = legacy_pair(password=b'testpass')
    project = str(sandbox['gd']).replace('/', '-')
    capture, name = payload(tmp_path, relative=f'{project}/a.jsonl', content=plain)
    archive.crypt(capture, staging / name, password)
    snapshot = f'Genesis/archive-host/{_NEW}'
    if pool_version == 1:
        objects = host / 'transcript-objects'
        manifest = offsite / 'transcripts/manifest-v1.json.gpg'
        rows = archive.pool_manifest(staging, manifest, snapshot, scratch, password)
        if scenario == 'recover legacy marker':
            marker = 'genesis-snapshot 1\r\ntranscript-pool 1\r\ntranscript-pool 1\r\n'
    else:
        generation = '1' * 32
        marker += f'transcript-pool-format 2\ntranscript-pool-generation {generation}\n'
        if scenario == 'recover with omissions':
            marker += 'omitted creds/claude_settings.json.gpg\nomitted creds/gh_hosts.yml.gpg\n'
            marker += 'omitted ssh 2\n'
        objects = host / 'transcript-verified' / generation / 'objects'
        manifest = offsite / 'transcripts/manifest-v2.json.gpg'
        rows = archive.pool_manifest(staging, tmp_path / 'unused-v1.gpg', snapshot, scratch, password)
        document = {
            'version': 2, 'snapshot': snapshot, 'host': 'Genesis/archive-host',
            'generation': generation, 'captures': rows,
        }
        if scenario == 'wrong generation':
            document['generation'] = '2' * 32
        unencrypted = tmp_path / 'verified-manifest.json'
        unencrypted.write_text(json.dumps(document))
        archive.crypt(unencrypted, manifest, password)
        if scenario == 'no declaration':
            marker = 'genesis-snapshot 1\n'
        elif scenario == 'bad declaration':
            marker = marker.replace('transcript-pool-format 2', 'transcript-pool-format 3')
            _extra_archive(sandbox, offsite / 'extra/extra-11111111.tar.gpg', 'extra/kept.txt', b'other data')
            marker += 'extra extra-11111111.tar.gpg\n'
        elif scenario == 'bad snapshot format':
            marker = marker.replace('genesis-snapshot 1', 'genesis-snapshot 2')
        if scenario in {'no declaration', 'bad declaration', 'bad snapshot format'}:
            (offsite / 'transcripts' / 'a.jsonl.gpg').write_bytes(
                (staging / 'a.jsonl.gpg').read_bytes(),
            )
    (offsite / 'COMPLETE').write_text(marker)
    objects.mkdir(parents=True)
    if scenario == 'legacy objects':
        objects = host / 'transcript-objects'
        objects.mkdir()
    assert {capture_name for capture_name, _object_id, _size in rows} == {'a.jsonl.gpg', name}
    for capture_name, object_id, _size in rows:
        cipher_bytes = (staging / capture_name).read_bytes()
        if scenario == 'corrupt objects':
            cipher_bytes = cipher_bytes[:-1] + bytes([cipher_bytes[-1] ^ 1])
        (objects / object_id).write_bytes(cipher_bytes)

    result = _run(sandbox, host_override='archive-host')
    target = sandbox['home'] / '.claude/projects' / project / 'a.jsonl'
    assert _db_value(sandbox) == '99', result.stdout + result.stderr
    if not scenario.startswith('recover'):
        expected = {
            'legacy objects': 'missing or corrupt object',
            'corrupt objects': 'missing or corrupt object',
            'wrong generation': 'invalid or mismatched transcript manifest',
            'no declaration': 'verified transcript manifest has no matching COMPLETE declaration',
            'bad declaration': 'invalid transcript pool declaration',
            'bad snapshot format': 'invalid transcript pool declaration',
        }
        assert result.returncode != 0, result.stdout + result.stderr
        assert expected[scenario] in result.stdout + result.stderr
        assert not target.exists()
        if scenario == 'bad declaration':
            assert (sandbox['home'] / 'extra/kept.txt').read_bytes() == b'other data'
        return
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'transcript restore incomplete' not in result.stdout + result.stderr
    if scenario == 'recover with omissions':
        assert 'WARNING: selected date omitted optional file creds/claude_settings.json.gpg' in result.stdout
        assert 'WARNING: selected date omitted optional file creds/gh_hosts.yml.gpg' in result.stdout
        assert 'WARNING: selected date omitted 2 retained SSH' in result.stdout
    else:
        assert 'selected date omitted optional file' not in result.stdout
        assert 'retained SSH' not in result.stdout
    assert target.read_bytes() == plain
    assert target.stat().st_mtime_ns == 1234567890000000000
    if pool_version == 2:
        root = sandbox['home'] / 'backups/.genesis-restore'
        (cache,) = root.glob('*/cache/transcripts-v2-*')
        assert cache.name == 'transcripts-v2-' + generation
        assert {item.name for item in cache.glob('*.gpg')} == {row[1] for row in rows}
        moved = sandbox['offsite'].rename(tmp_path / 'unavailable')
        target.unlink()
        retry = _run(sandbox, host_override='archive-host')
        assert retry.returncode == 0, retry.stdout + retry.stderr
        assert 'using authenticated cached snapshot manifest' in retry.stderr
        if scenario == 'recover with omissions':
            assert 'selected date omitted optional file creds/claude_settings.json.gpg' in retry.stdout
            assert 'selected date omitted 2 retained SSH' in retry.stdout
        assert target.read_bytes() == plain
        target.unlink()
        (cached_manifest,) = cache.glob('manifest-*.enc')
        cached_manifest.write_bytes((tmp_path / 'unused-v1.gpg').read_bytes())
        wrong_cache = _run(sandbox, host_override='archive-host')
        assert wrong_cache.returncode != 0
        assert 'invalid or mismatched transcript manifest' in wrong_cache.stderr
        assert not target.exists()

        sandbox['offsite'] = tmp_path / 'copied-backend'
        shutil.copytree(moved, sandbox['offsite'])
        copied = _run(sandbox, host_override='archive-host', extra_args=('--refresh-snapshot',))
        assert copied.returncode == 0, copied.stdout + copied.stderr
        assert target.read_bytes() == plain
        assert not cache.exists()


@pytest.mark.parametrize(
    "declaration",
    [
        "transcript-pool 1\ntranscript-pool-format 2\n",
        "transcript-pool 1\ntranscript-pool-format 3\n",
        "transcript-pool 1\ntranscript-pool-format 2\ntranscript-pool-generation ..\n",
        "transcript-pool 1\ntranscript-pool-format 2\ntranscript-pool-format 2\n",
        "transcript-pool-format 2\ntranscript-pool-generation " + "1" * 32 + "\n",
    ],
)
def test_invalid_pool_declarations_are_refused(declaration):
    with pytest.raises(ValueError, match="transcript pool declaration"):
        archive.pool_marker_generation(("genesis-snapshot 1\n" + declaration).encode())


@pytest.mark.parametrize("field,value", [
    ("version", 1),
    ("snapshot", "Genesis/archive-host/20250101T000000Z"),
    ("host", "Genesis/other-host"),
    ("generation", "2" * 32),
])
def test_verified_manifest_requires_exact_marker_and_selection_binding(field, value):
    generation = "1" * 32
    snapshot = f"Genesis/archive-host/{_NEW}"
    manifest = {
        "version": 2, "snapshot": snapshot, "host": "Genesis/archive-host",
        "generation": generation, "captures": [],
    }
    assert archive.pool_rows(manifest, snapshot, generation=generation) == []
    manifest[field] = value
    with pytest.raises(ValueError, match="invalid or mismatched transcript manifest"):
        archive.pool_rows(manifest, snapshot, generation=generation)


def test_guarded_verified_writer_warns_only_for_conflicting_destinations(tmp_path, monkeypatch, capsys):
    _, captures, scratch, name = selection_setup(tmp_path, monkeypatch)
    flat = captures / "a.jsonl.gpg"
    rows = [[name, "v2-id", 1], [flat.name, "flat-id", 2]]
    flat.write_bytes(b"v2")
    archive.warn_restore_conflict(captures, rows, "p", scratch, b"fixture")
    flat.write_bytes(b"old")
    archive.warn_restore_conflict(captures, rows, "another", scratch, b"fixture")
    assert not capsys.readouterr().err
    archive.warn_restore_conflict(captures, rows, "p", scratch, b"fixture")
    warning = capsys.readouterr()
    assert "--transcript-preference" in warning.err and "a.jsonl" not in warning.err
    assert not warning.out and not list(scratch.iterdir())


def test_writer_refuses_capture_disappearing_after_attestation(tmp_path, monkeypatch):
    _, captures, scratch, name = selection_setup(tmp_path, monkeypatch)
    original_attest = archive.attest_captures

    def attest_then_remove(*args, **kwargs):
        result = original_attest(*args, **kwargs)
        assert not result[1]
        (captures / name).unlink()
        return result

    monkeypatch.setattr(archive, "attest_captures", attest_then_remove)
    target = tmp_path / "manifest.gpg"
    with pytest.raises(ValueError, match="inventory changed after authentication"):
        archive.pool_manifest(
            captures,
            target,
            "Genesis/fixture-host/20261221T000001Z",
            scratch,
            b"fixture",
            generation="0" * 32,
        )
    assert not target.exists()


def test_shell_pooled_snapshot_restores_matching_formats_without_preference(sandbox, tmp_path, legacy_pair):
    host = sandbox['offsite'] / 'Genesis/archive-host'
    _snapshot(sandbox, 'archive-host', _NEW)
    offsite = host / _NEW
    (offsite / 'COMPLETE').write_text('genesis-snapshot 1\ntranscript-pool 1\n')
    (offsite / 'transcripts').mkdir()
    (host / 'transcript-objects').mkdir()
    _root, staging, scratch, password, plain, _encrypted = legacy_pair(password=b'testpass')
    project = str(sandbox['gd']).replace('/', '-')
    capture, name = payload(tmp_path, relative=f'{project}/a.jsonl', content=plain)
    archive.crypt(capture, staging / name, password)
    manifest = offsite / 'transcripts/manifest-v1.json.gpg'
    rows = archive.pool_manifest(
        staging, manifest, f'Genesis/archive-host/{_NEW}', scratch, password
    )
    assert {capture_name for capture_name, _object_id, _size in rows} == {'a.jsonl.gpg', name}
    for capture_name, object_id, _size in rows:
        (host / 'transcript-objects' / object_id).write_bytes((staging / capture_name).read_bytes())

    result = _run(sandbox, host_override='archive-host')
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'transcript restore incomplete' not in result.stdout + result.stderr
    target = sandbox['home'] / '.claude/projects' / project / 'a.jsonl'
    assert target.read_bytes() == plain
    assert target.stat().st_mtime_ns == 1234567890000000000


def test_freshness_uses_recorded_mtime_not_cipher_mtime(tmp_path, monkeypatch):
    root, cipher, scratch, name = selection_setup(tmp_path, monkeypatch)
    destination = root / 'p/a.jsonl'
    destination.parent.mkdir(parents=True)
    destination.write_bytes(b'newer existing')
    os.utime(destination, ns=(1234567891000000000, 1234567891000000000))
    # Download/cache timestamps must not override the archived source timestamp.
    os.utime(cipher / name, ns=(2234567891000000000, 2234567891000000000))
    assert not archive.restore_set(cipher, root, 'p', scratch, b'p')
    assert destination.read_bytes() == b'newer existing'
    assert not archive.restore_set(cipher, root, 'p', scratch, b'p', force=True)
    assert destination.read_bytes() == b'v2'

def test_invalid_v2_falls_back_to_valid_legacy_reports_incomplete(tmp_path, monkeypatch):
    root, cipher, scratch, name = selection_setup(tmp_path, monkeypatch)
    (cipher / name).write_bytes(b'bad archive')
    (cipher / 'a.jsonl.gpg').write_bytes(b'valid legacy')
    assert archive.restore_set(cipher, root, 'p', scratch, b'p')
    assert (root / 'p/a.jsonl').read_bytes() == b'valid legacy'

def test_digest_checked_during_dry_run(tmp_path):
    plain, name = payload(tmp_path)
    with tarfile.open(plain, 'r') as tar:
        member = tar.getmembers()[0]
    with tarfile.open(plain, 'w') as tar:
        tar.addfile(member, io.BytesIO(b'bad\n'))
    with pytest.raises(ValueError, match='digest'):
        archive.restore(plain, tmp_path / 'restore', name, dry_run=True)

def test_selected_inventory_excludes_conflicting_stale_cipher(tmp_path, monkeypatch):
    root, cipher, scratch, name = selection_setup(tmp_path, monkeypatch)
    (cipher / 'a.jsonl.gpg').write_bytes(b'stale')
    assert not archive.restore_set(cipher, root, 'p', scratch, b'p', selected={name})
    assert (root / 'p/a.jsonl').read_bytes() == b'v2'

@pytest.mark.parametrize("failure,expected", [("absent", 3), ("timeout", 1), ("denied", 1)])
def test_strict_local_listing_distinguishes_absence(tmp_path, failure, expected):
    helper = Path(__file__).parents[2] / "scripts/lib/backup_backends.sh"
    function = {
        "absent": 'echo "ls: cannot access x: No such file or directory" >&2; return 2',
        "timeout": 'return 124',
        "denied": 'echo "Permission denied" >&2; return 2',
    }[failure]
    command = 'source "$1"; _BACKEND=local; _BACKEND_LOCAL_ROOT="$2"; _t_ctl() { ' + function + '; }; backend_list_strict missing'
    result = subprocess.run(["bash", "-c", command, "test", str(helper), str(tmp_path)], capture_output=True)
    assert result.returncode == expected

@pytest.mark.parametrize("status,expected", [("NT_STATUS_OBJECT_PATH_NOT_FOUND", 3),
                                             ("NT_STATUS_ACCESS_DENIED", 1),
                                             ("NT_STATUS_CONNECTION_DISCONNECTED", 1)])
def test_strict_smb_listing_refuses_failed_cd(tmp_path, status, expected):
    helper = Path(__file__).parents[2] / "scripts/lib/backup_backends.sh"
    command = ('source "$1"; _BACKEND=smb; status="$3"; '
               '_smb_run() { [ "$*" = "-D missing -c ls" ] || return 99; '
               'printf "cd missing: %s\\n" "$status"; return 1; }; '
               'backend_list_strict missing')
    result = subprocess.run(["bash", "-c", command, "test", str(helper), str(tmp_path), status], capture_output=True)
    assert result.returncode == expected

def test_shell_preference_accepts_dash_prefixed_project(sandbox, tmp_path):
    _snapshot(sandbox, 'archive-host', _NEW)
    selected = sandbox['offsite'] / 'Genesis/archive-host' / _NEW / 'transcripts'
    selected.mkdir()
    source = tmp_path / 'source'
    source.mkdir()
    project = str(sandbox['gd']).replace('/', '-')
    (source / project).mkdir()
    (source / project / 'a.jsonl').write_text('v2')
    scratch = tmp_path / 'scratch'
    scratch.mkdir()
    assert not archive.backup(source, selected, scratch, b'testpass')
    legacy = tmp_path / 'legacy.jsonl'
    legacy.write_text('preferred legacy')
    archive.crypt(legacy, selected / 'a.jsonl.gpg', b'testpass')
    result = _run(sandbox, host_override='archive-host',
                  extra_args=['--transcript-preference', project + '/a.jsonl=legacy'])
    assert result.returncode == 0, result.stdout + result.stderr
    assert (sandbox['home'] / '.claude/projects' / project / 'a.jsonl').read_text() == 'preferred legacy'

@pytest.fixture
def capture_set(tmp_path, monkeypatch):
    root, destination, scratch, gpg = [
        tmp_path / name for name in ("root", "destination", "scratch", "gpg")
    ]
    for path in (root, destination, scratch, gpg):
        path.mkdir(mode=0o700)
    monkeypatch.setenv("GNUPGHOME", str(gpg))
    (root / "a.jsonl").write_text("{}\n")
    return root, destination, scratch

@pytest.mark.parametrize("error", [errno.ENOTDIR, errno.ELOOP])
def test_capture_reports_optional_project_inspection_error(capture_set, monkeypatch, capsys, error):
    root, destination, scratch = capture_set
    project = root / "selected"
    project.mkdir()

    def fail_project_stat(inspect):
        def wrapped(path, *args, **kwargs):
            if path in (project, str(project)):
                raise OSError(error, "project inspection failed")
            return inspect(path, *args, **kwargs)

        return wrapped

    monkeypatch.setattr(os, "stat", fail_project_stat(os.stat))
    monkeypatch.setattr(os, "lstat", fail_project_stat(os.lstat))
    assert archive.backup(root, destination, scratch, b"testpass", project=project.name)
    assert "project inspection failed" in capsys.readouterr().err


@pytest.mark.parametrize("failure", ["wrong-key", "literal"])
def test_archive_crypto_preserves_native_errors_and_rejects_exit_zero(capture_set, monkeypatch, failure):
    root, destination, _ = capture_set
    source, cipher, target = root / "a.jsonl", destination / "payload.gpg", root / "restored"
    actual = subprocess.run
    if failure == "literal":
        actual(["gpg", "--no-options", "--batch", "--store", "--output", str(cipher), str(source)],
               capture_output=True, check=True)
    else:
        archive.crypt(source, cipher, b"current-test-key")
    target.write_bytes(b"previous destination")
    results = []

    def invoked(*args, **kwargs):
        result = actual(*args, **kwargs)
        results.append(result)
        return result

    monkeypatch.setattr(archive.subprocess, "run", invoked)
    try:
        expected = subprocess.CalledProcessError if failure == "wrong-key" else ValueError
        with pytest.raises(expected) as rejected:
            archive.crypt(cipher, target, b"wrong-test-key", decrypt=True)
        assert len(results) == 1
        if failure == "wrong-key":
            assert rejected.value.returncode == results[0].returncode != 0
            assert rejected.value.cmd == results[0].args
        else:
            assert results[0].returncode == 0
        assert target.read_bytes() == b"previous destination"
        assert not list(target.parent.glob(".gpg-restore-credentials/*.tmp"))
    finally:
        actual(["gpgconf", "--homedir", str(root.parent / "gpg"), "--kill", "gpg-agent"],
               capture_output=True, check=False)


@pytest.mark.parametrize("force", [False, True])
def test_legacy_existing_destination_requires_explicit_force(tmp_path, monkeypatch, force):
    root, cipher, scratch, _ = selection_setup(tmp_path, monkeypatch)
    for path in cipher.iterdir():
        path.unlink()
    (cipher / "a.jsonl.gpg").write_bytes(b"legacy backup")
    target = root / "p/a.jsonl"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"existing")
    os.utime(target, ns=(0, 0))
    assert not archive.restore_set(cipher, root, "p", scratch, b"p", force=force)
    assert target.read_bytes() == (b"legacy backup" if force else b"existing")
