"""Exercise verified-generation commissioning through the operator command."""

import errno
import fcntl
import hashlib
import importlib
import os
import re
import shutil
import signal
import subprocess
import time
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/transcript_pool_migration.sh"


@pytest.fixture
def migration(tmp_path):
    home = tmp_path / "home"
    genesis = home / "genesis"
    state = home / ".genesis"
    target = tmp_path / "share"
    for directory in (genesis, target, home / ".gnupg"):
        directory.mkdir(parents=True, mode=0o700)
    secrets = tmp_path / "secrets"
    secrets.write_text("GENESIS_BACKUP_PASSPHRASE=synthetic-fixture-key\n")
    environment = {
        "HOME": str(home), "GENESIS_HOME": str(state), "GENESIS_DIR": str(genesis),
        "PATH": os.environ["PATH"], "SECRETS_PATH": str(secrets),
        "GENESIS_BACKUP_TIER2_BACKEND": "local", "GENESIS_BACKUP_LOCAL_PATH": str(target),
        "GENESIS_BACKUP_NAS_HOST": "unit-host",
    }

    def command(action, *args, background=False, **overrides):
        argv = ["bash", str(SCRIPT), action, *map(str, args)]
        env = environment | overrides
        process = subprocess.Popen(
            argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, start_new_session=True,
        )
        if background:
            return process
        try:
            stdout, stderr = process.communicate(timeout=45)
        except subprocess.TimeoutExpired:
            # The worker runs in its own process group; let the launcher's
            # trap stop it, then end whatever is left of the session.
            process.terminate()
            with suppress(subprocess.TimeoutExpired):
                process.wait(timeout=6)
            _kill_session(process.pid)
            process.communicate(timeout=15)
            raise
        return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)

    return command, target, state, secrets


def _kill_session(session_id):
    for stat_path in Path("/proc").glob("[0-9]*/stat"):
        with suppress(IndexError, OSError, ValueError):
            fields = stat_path.read_text().rsplit(")", 1)[1].split()
            if int(fields[3]) == session_id:
                os.kill(int(stat_path.parent.name), signal.SIGKILL)


def test_signal_group_rejects_unusable_worker_ids(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPT.parent / "lib"))
    supervisor = importlib.import_module("transcript_seed_deadline")
    calls = []
    monkeypatch.setattr(os, "killpg", lambda pid, sig: calls.append((pid, sig)))
    for pid in (None, -1, 0, 1):
        assert not supervisor.signal_group(SimpleNamespace(pid=pid), signal.SIGTERM)
    assert supervisor.signal_group(SimpleNamespace(pid=42), signal.SIGTERM)
    assert calls == [(42, signal.SIGTERM)]


@pytest.mark.parametrize("backend,action", [("local", "seed"), ("smb", "export")])
def test_batch_limits_backend_operations_from_first_probe(migration, tmp_path, backend, action):
    command, _, _, _ = migration
    log = tmp_path / "timeout-log"
    # Forward the supervisor timer. Record the first real backend operation,
    # then refuse it before touching the destination.
    gnu = shutil.which("gnutimeout") or shutil.which("timeout")
    for name in ("gnutimeout", "timeout"):
        wrapper = tmp_path / name
        wrapper.write_text(
            '#!/bin/bash\n'
            'if [[ "$1" == -k ]]; then echo "$3 $4 $5" >> "$LOG"; exit 1; fi\n'
            'exec "$GNU_TIMEOUT" "$@"\n'
        )
        wrapper.chmod(0o700)
    (tmp_path / "smbclient").symlink_to("/bin/false")
    result = command(
        action, "a" * 32, tmp_path, 20, PATH=f"{tmp_path}:{os.environ['PATH']}",
        GENESIS_BACKUP_TIER2_BACKEND=backend, GENESIS_BACKUP_NAS="//fixture/share",
        GNU_TIMEOUT=gnu, LOG=str(log),
    )
    assert result.returncode == 1
    option, duration, program = log.read_text().splitlines()[0].split()
    assert option == "--foreground"
    assert program == ("realpath" if backend == "local" else "smbclient")
    assert 0 < float(duration) < 20


def test_batch_deadline_includes_timeout_detection(migration, tmp_path):
    command, _, state, _ = migration
    for name in ("gnutimeout", "timeout"):
        probe = tmp_path / name
        probe.write_text("#!/bin/bash\nexec sleep 30\n")
        probe.chmod(0o700)
    result = command("seed", "new", tmp_path, 1, PATH=f"{tmp_path}:{os.environ['PATH']}")
    assert result.returncode == 124, result.stderr
    assert "batch deadline expired" in result.stderr
    assert not (state / "locks/backup-restore.lock").exists()


def test_worker_failure_observed_at_deadline_is_an_expiry(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(SCRIPT.parent / "lib"))
    supervisor = importlib.import_module("transcript_seed_deadline")
    now = 0

    def wait(timeout):
        nonlocal now
        now = 1
        return 1

    worker = SimpleNamespace(wait=wait)
    monkeypatch.setattr(supervisor, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(supervisor, "group_timeout", lambda *_: "timeout")
    monkeypatch.setattr(supervisor, "signal", SimpleNamespace(SIGTERM=15, SIGINT=2, signal=lambda *_: None))
    monkeypatch.setattr(supervisor, "subprocess", SimpleNamespace(Popen=lambda *a, **kw: worker))
    monkeypatch.setattr(supervisor, "stop_worker", lambda _: None)
    monkeypatch.setattr(supervisor, "sys", SimpleNamespace(
        argv=["supervisor", str(SCRIPT), "seed", "new", str(tmp_path), "1"], stderr=None,
    ))
    assert supervisor.main() == 124


def test_backend_limits_shrink_without_extending_shorter_timeouts():
    result = subprocess.run(
        ["bash", "-ec", """
        source "$1"
        timeout() { echo "$3"; }
        _t_ctl true
        _BACKEND_DEADLINE=$2
        _t_ctl true
        sleep 0.1
        _BACKEND_XFER_TIMEOUT=0
        _t_xfer true
        _BACKEND_DEL_TIMEOUT=0.01m
        _t_del true
        _SMB_OP_TIMEOUT=2s _smb_run -c ls
        _BACKEND_DEADLINE=1
        _t_xfer true && exit 9
        test "$?" = 124
        """, "backend-test", str(SCRIPT.parent / "lib/backup_backends.sh"), str(time.monotonic() + 30)],
        capture_output=True, text=True, timeout=10, env={"PATH": os.environ["PATH"]},
    )
    assert result.returncode == 0, result
    normal, first, second, short, smb = map(float, result.stdout.splitlines())
    assert normal == 60
    assert 0 < second < first - 0.09 < 30
    assert (short, smb) == (0.6, 2)


def test_commission_is_idempotent_and_bound_to_its_backend(migration, tmp_path):
    command, target, _, _ = migration
    assert command("status").returncode == 3
    first = command("commission")
    assert first.returncode == 0, first.stderr
    generation = first.stdout.strip()
    assert re.fullmatch(r"[a-f0-9]{32}", generation)
    family = target / "Genesis/unit-host/transcript-verified"
    locator_before = (family / "active.json.gpg").read_bytes()
    assert (family / generation / "generation.json.gpg").is_file()
    assert list((family / generation / "objects").iterdir()) == []
    assert sorted(path.name for path in family.iterdir()) == sorted((generation, "active.json.gpg"))
    assert list(target.rglob("COMPLETE")) == []
    assert command("status").stdout.strip() == generation
    assert command("commission").stdout.strip() == generation
    assert (family / "active.json.gpg").read_bytes() == locator_before

    copied = target.with_name(target.name + "\n")
    shutil.copytree(target, copied)
    wrong = command("status", GENESIS_BACKUP_LOCAL_PATH=str(copied))
    assert wrong.returncode == 1
    assert (copied / "Genesis/unit-host/transcript-verified/active.json.gpg").read_bytes() == locator_before


def test_commission_preserves_restore_host_selection(migration):
    command, target, _, _ = migration
    earlier = target / "Genesis/earlier-host/20261205T005000Z"
    earlier.mkdir(parents=True)
    marker = earlier / "COMPLETE"
    marker.write_bytes(b"genesis-snapshot 1\n")
    result = command("commission")
    assert result.returncode == 1
    assert list((target / "Genesis").iterdir()) == [earlier.parent]
    assert marker.read_bytes() == b"genesis-snapshot 1\n"


def test_commission_uses_the_entry_lock_even_with_a_dotenv_override(migration, tmp_path):
    command, target, state, secrets = migration
    alternate = tmp_path / "alternate"
    secrets.write_text(secrets.read_text() + f"GENESIS_HOME={alternate}\n")
    lock = state / "locks/backup-restore.lock"
    lock.parent.mkdir(parents=True)
    with lock.open("a") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = command("commission")
    assert result.returncode == 73
    assert not alternate.exists()
    assert list(target.iterdir()) == []


def test_missing_passphrase_refuses_before_creating_remote_paths(migration):
    command, target, _, secrets = migration
    secrets.write_text("GENESIS_BACKUP_PASSPHRASE=\n")
    result = command("commission")
    assert result.returncode == 1
    assert list(target.iterdir()) == []
    assert "backup passphrase is missing" in result.stderr


def test_bad_encryption_output_cannot_publish_authority(migration, tmp_path):
    command, target, _, _ = migration
    executable = tmp_path / "gpg"
    executable.write_text(
        '#!/usr/bin/env bash\n'
        'while [ "$#" -gt 0 ]; do\n'
        '    case "$1" in\n'
        '        --output) output="$2"; shift ;;\n'
        '        --symmetric) printf "invalid fixture ciphertext" >"$output"; exit 0 ;;\n'
        '    esac\n'
        '    shift\n'
        'done\n'
        'exit 1\n'
    )
    executable.chmod(0o700)
    result = command("commission", PATH=f"{tmp_path}:{os.environ['PATH']}")
    assert result.returncode == 1
    assert list(target.iterdir()) == []


def test_fenced_scratch_root_from_the_dotenv_refuses(migration, tmp_path):
    command, target, _, secrets = migration
    live = tmp_path / "live"
    live.mkdir()
    secrets.write_text(secrets.read_text() + f"GENESIS_BACKUP_TMPDIR={live / 'scratch'}\n")
    result = command("commission", GENESIS_TEST_FENCE_LIVE_ROOTS=str(live))
    assert result.returncode == 97, result.stderr
    assert list(live.iterdir()) == []
    assert list(target.iterdir()) == []


def test_relative_backend_path_refuses_without_mutation(migration):
    command, target, _, _ = migration
    result = command("commission", GENESIS_BACKUP_LOCAL_PATH="relative-target")
    assert result.returncode == 1
    assert "local backup root must be absolute" in result.stderr
    assert list(target.iterdir()) == []


@pytest.mark.parametrize("operation", ["smbclient", "realpath"])
def test_cancel_directed_at_the_launcher_releases_the_lock(migration, tmp_path, operation):
    command, _, state, _ = migration
    executable = tmp_path / operation
    started = tmp_path / "transfer-started"
    completed = tmp_path / "transfer-completed"
    startup = (
        'if [ "${1:-}" != -e ] || [ "${2:-}" != -z ]; then exec /usr/bin/realpath "$@"; fi\n'
        if operation == "realpath" else ""
    )
    executable.write_text(
        '#!/usr/bin/env bash\n' + startup +
        'printf "%s" "$$" >"$FIXTURE_STARTED"\n'
        'sleep 30\n'
        'touch "$FIXTURE_COMPLETED"\n'
    )
    executable.chmod(0o700)
    process = command(
        "status", background=True, PATH=f"{tmp_path}:{os.environ['PATH']}",
        GENESIS_BACKUP_TIER2_BACKEND="smb" if operation == "smbclient" else "local",
        GENESIS_BACKUP_NAS="//unused.invalid/fixture",
        FIXTURE_STARTED=str(started), FIXTURE_COMPLETED=str(completed),
    )
    try:
        deadline = time.monotonic() + 10
        while not started.is_file() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert started.is_file()
        process.terminate()
        _, stderr = process.communicate(timeout=6)
        assert process.returncode == 143, stderr
        lock = state / "locks/backup-restore.lock"
        with lock.open("a") as contender:
            fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert not completed.exists()
    finally:
        if process.poll() is None:
            if started.is_file() and started.read_text().isdigit():
                with suppress(ProcessLookupError):
                    os.kill(int(started.read_text()), signal.SIGKILL)
            process.kill()
            process.communicate(timeout=35)


def test_corrupt_locator_blocks_commission_and_preserves_existing_record(migration):
    command, target, _, _ = migration
    first = command("commission")
    assert first.returncode == 0, first.stderr
    family = target / "Genesis/unit-host/transcript-verified"
    locator = family / "active.json.gpg"
    locator.write_bytes(b"synthetic invalid record")
    assert command("status").returncode == 1
    assert command("commission").returncode == 1
    assert locator.read_bytes() == b"synthetic invalid record"
    assert len(list(family.iterdir())) == 2


def test_missing_record_under_present_locator_blocks_commission(migration):
    command, target, _, _ = migration
    first = command("commission")
    assert first.returncode == 0, first.stderr
    family = target / "Genesis/unit-host/transcript-verified"
    generation = first.stdout.strip()
    (family / generation / "generation.json.gpg").unlink()
    assert command("commission").returncode == 1
    assert {path.name for path in family.iterdir()} == {generation, "active.json.gpg"}


def test_unpublished_generation_is_preserved_on_a_new_commission(migration):
    command, target, _, _ = migration
    family = target / "Genesis/unit-host/transcript-verified"
    orphan = family / ("8" * 32)
    (orphan / "objects").mkdir(parents=True)
    orphan_bytes = orphan / "objects/fixture-stage"
    orphan_bytes.write_bytes(b"earlier unrecognized data")
    assert command("status").returncode == 3
    result = command("commission")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() != orphan.name
    assert orphan_bytes.read_bytes() == b"earlier unrecognized data"


# The destination accepts ordinary writes but refuses hard links (vfat, exfat,
# some FUSE or CIFS mounts). The stub `ln` and the site hook fail both link
# paths with EPERM; the hook can also refuse RENAME_NOREPLACE.
_NO_LINK_SITE = """\
import ctypes
import errno
import os


def _no_link(*args, **kwargs):
    raise PermissionError(errno.EPERM, "fixture destination has no hard links")


os.link = _no_link
if os.environ.get("FIXTURE_NO_RENAME_NOREPLACE"):
    class _Unsupported:
        argtypes = None
        restype = None

        def __call__(self, *args):
            ctypes.set_errno(errno.EINVAL)
            return -1

    class _Library:
        def __init__(self, *args, **kwargs):
            self.renameat2 = _Unsupported()

    ctypes.CDLL = _Library
"""


def _without_hard_links(directory, *, rename_noreplace):
    directory.mkdir()
    ln = directory / "ln"
    ln.write_text('#!/usr/bin/env bash\necho "ln: Operation not permitted" >&2\nexit 1\n')
    ln.chmod(0o700)
    (directory / "sitecustomize.py").write_text(_NO_LINK_SITE)
    env = {"PATH": f"{directory}:{os.environ['PATH']}", "PYTHONPATH": str(directory)}
    if not rename_noreplace:
        env["FIXTURE_NO_RENAME_NOREPLACE"] = "1"
    return env


def test_commission_publishes_on_a_destination_without_hard_links(migration, tmp_path):
    command, target, _, _ = migration
    env = _without_hard_links(tmp_path / "no-links", rename_noreplace=True)
    first = command("commission", **env)
    assert first.returncode == 0, first.stderr
    generation = first.stdout.strip()
    family = target / "Genesis/unit-host/transcript-verified"
    assert sorted(path.name for path in family.iterdir()) == sorted((generation, "active.json.gpg"))
    assert sorted(path.name for path in (family / generation).iterdir()) == ["generation.json.gpg", "objects"]
    locator_before = (family / "active.json.gpg").read_bytes()
    assert command("status", **env).stdout.strip() == generation
    assert command("commission", **env).stdout.strip() == generation
    assert (family / "active.json.gpg").read_bytes() == locator_before


# A minimal SMB server behind a fake smbclient, speaking the diagnostics the
# backend classifies. FIXTURE_SMB_REPLACES makes rename overwrite its target.
_SMB_SERVER = r'''#!/usr/bin/env python3
import os
import shlex
import sys
from pathlib import Path

args = sys.argv
root = Path(os.environ["FIXTURE_SMB_ROOT"])
here = root / (args[args.index("-D") + 1] if "-D" in args else "")
op, *names = shlex.split(args[args.index("-c") + 1])


def smb(path):
    return "\\" + str(path.relative_to(root)).replace("/", "\\")


if not here.is_dir():
    print(f"cd {smb(here)}: NT_STATUS_OBJECT_PATH_NOT_FOUND")
    sys.exit(1)
if op == "pwd":
    print(f"Current directory is \\\\nas\\share{smb(here)}\\")
elif op == "mkdir":
    if (here / names[0]).exists():
        print(f"NT_STATUS_OBJECT_NAME_COLLISION making remote directory {smb(here / names[0])}")
    else:
        (here / names[0]).mkdir()
elif op == "ls":
    for entry in sorted(here.iterdir()):
        kind = "D" if entry.is_dir() else "A"
        print(f"  {entry.name}  {kind}  0  Sat Dec  5 11:08:15 2026")
    print("\n\t\t65211 blocks of size 4096. 12345 blocks available")
elif op == "get":
    if (here / names[0]).is_file():
        Path(names[1]).write_bytes((here / names[0]).read_bytes())
    else:
        print(f"NT_STATUS_OBJECT_NAME_NOT_FOUND opening remote file {smb(here / names[0])}")
elif op == "put":
    (here / names[1]).write_bytes(Path(names[0]).read_bytes())
elif op == "rename":
    source, target = here / names[0], here / names[1]
    if target.exists() and not os.environ.get("FIXTURE_SMB_REPLACES"):
        print(f"NT_STATUS_OBJECT_NAME_COLLISION renaming files {smb(source)} -> {smb(target)} ")
    else:
        source.rename(target)
elif op == "del":
    if (here / names[0]).is_file():
        (here / names[0]).unlink()
    else:
        print(f"NT_STATUS_NO_SUCH_FILE listing {smb(here / names[0])}")
else:
    sys.exit(2)
'''


@pytest.mark.parametrize("replaces", [False, True])
def test_smb_commission_proves_rename_refusal_before_reserving(migration, tmp_path, replaces):
    command, target, _, _ = migration
    server = tmp_path / "smb-server"
    server.mkdir()
    (server / "smbclient").write_text(_SMB_SERVER)
    (server / "smbclient").chmod(0o700)
    env = {
        "PATH": f"{server}:{os.environ['PATH']}", "GENESIS_BACKUP_TIER2_BACKEND": "smb",
        "GENESIS_BACKUP_NAS": "//nas/share", "FIXTURE_SMB_ROOT": str(target),
    }
    if replaces:
        env["FIXTURE_SMB_REPLACES"] = "1"
    family = target / "Genesis/unit-host/transcript-verified"
    result = command("commission", **env)
    if replaces:
        assert result.returncode == 1
        assert (
            "the smb server replaced an existing file on rename without the replace flag, "
            "so records cannot be published without overwriting"
        ) in result.stderr
        assert "hard link" not in result.stderr
        assert list(family.iterdir()) == []
        assert command("status", **env).returncode == 3
    else:
        assert result.returncode == 0, result.stderr
        generation = result.stdout.strip()
        assert sorted(path.name for path in family.iterdir()) == sorted((generation, "active.json.gpg"))
        assert command("status", **env).stdout.strip() == generation


def test_destination_without_create_only_publication_refuses_before_reserving(migration, tmp_path):
    command, target, _, _ = migration
    env = _without_hard_links(tmp_path / "no-links", rename_noreplace=False)
    family = target / "Genesis/unit-host/transcript-verified"
    for _ in range(2):
        result = command("commission", **env)
        assert result.returncode == 1
        assert "neither hard links nor rename without replacement" in result.stderr
        assert "local backup destination" in result.stderr
        assert list(family.iterdir()) == []
    assert command("status", **env).returncode == 3


def _seed_captures(tmp_path, *, multiple=False):
    home = tmp_path / "home"
    sources = home / ".claude/projects"
    source = sources / "other-project/session/subagents/agent-one.jsonl"
    source.parent.mkdir(parents=True)
    source.write_bytes(b'{"type":"user","message":"synthetic"}\n')
    if multiple:
        source.with_name("agent-two.jsonl").write_bytes(b'{"type":"user","message":"second"}\n')
    captures = tmp_path / "captures"
    _archive_projects(tmp_path, captures).check_returncode()
    return captures, next(captures.glob("*.gpg"))


def _archive_projects(tmp_path, captures):
    home = tmp_path / "home"
    sources = home / ".claude/projects"
    archive = SCRIPT.parent / "lib/transcript_archive.py"
    return subprocess.run(
        [
            "python3", str(archive), "backup", str(sources), "--destination",
            str(captures), "--scratch", str(tmp_path),
        ],
        env=os.environ | {"HOME": str(home), "GNUPGHOME": str(home / ".gnupg")},
        input=b"synthetic-fixture-key", capture_output=True, timeout=20,
    )


def _freeze(directory):
    for entry in directory.iterdir():
        entry.chmod(0o400)
    directory.chmod(0o500)


@pytest.mark.parametrize("writable", ["directory", "capture"])
def test_seed_refuses_mutable_inventory_before_publication(migration, tmp_path, writable):
    command, target, _, _ = migration
    generation = command("commission").stdout.strip()
    captures, capture = _seed_captures(tmp_path)
    _freeze(captures)
    if writable == "directory":
        captures.chmod(0o700)
    else:
        capture.chmod(0o600)
    result = command("seed", "new", captures, 30, capture.name)
    assert result.returncode == 1, result
    assert "read-only" in result.stderr
    remote = target / "Genesis/unit-host/transcript-verified" / generation
    assert not (remote / "seeds").exists()
    assert not list((remote / "objects").iterdir())


def test_frozen_batch_survives_recapture_before_retry(migration, tmp_path):
    command, target, _, _ = migration
    generation = command("commission").stdout.strip()
    working, current = _seed_captures(tmp_path)
    frozen = shutil.copytree(working, tmp_path / "frozen")
    _freeze(frozen)
    original = current.read_bytes()
    mtime = current.stat().st_mtime_ns
    cp = tmp_path / "cp"
    cp.write_text(
        '#!/bin/bash\n'
        'if [[ "$*" == *"/seed-source "* ]]; then exit 1; fi\n'
        'exec /usr/bin/cp "$@"\n'
    )
    cp.chmod(0o700)
    failed = command("seed", "new", frozen, 30, PATH=f"{tmp_path}:{os.environ['PATH']}")
    assert failed.returncode == 1 and "unresolved" in failed.stderr
    batch = failed.stdout.strip()
    remote = target / "Genesis/unit-host/transcript-verified" / generation
    assert (remote / "seeds" / f"{batch}.json.gpg").is_file()
    assert not list((remote / "objects").glob("*.gpg"))

    mutable = command("seed", batch, working, 30)
    assert mutable.returncode == 1 and "read-only" in mutable.stderr
    assert not list((remote / "objects").glob("*.gpg"))
    source = next((tmp_path / "home/.claude/projects").rglob("*.jsonl"))
    source.write_bytes(b'{"type":"user","message":"changed"}\n')
    refused = _archive_projects(tmp_path, frozen)
    assert refused.returncode == 1 and b"read-only" in refused.stderr
    _archive_projects(tmp_path, working).check_returncode()
    replacement = current.read_bytes()
    assert replacement != original
    retry = command("seed", batch, frozen, 30)
    assert retry.returncode == 0, retry.stderr
    export = command("export", batch, tmp_path, 30)
    assert export.returncode == 0, export.stderr
    recovered = Path(export.stdout.strip()) / current.name
    assert recovered.read_bytes() == original
    assert recovered.stat().st_mtime_ns == mtime
    assert current.read_bytes() == replacement


def test_seed_reuses_exact_bytes_and_exports_after_staging_loss(migration, tmp_path):
    command, target, _, _ = migration
    generation = command("commission").stdout.strip()
    captures, capture = _seed_captures(tmp_path)
    original = capture.read_bytes()
    original_mtime = capture.stat().st_mtime_ns
    _freeze(captures)
    seeded = command("seed", "new", captures, 20)
    assert seeded.returncode == 0, seeded.stderr
    batch = seeded.stdout.strip()
    assert re.fullmatch(r"[a-f0-9]{32}", batch)
    remote = target / "Genesis/unit-host/transcript-verified" / generation
    inventory = remote / "seeds" / f"{batch}.json.gpg"
    inventory_before = inventory.read_bytes()
    obj = next((remote / "objects").iterdir())
    before = obj.stat()
    assert obj.read_bytes() == original

    captures.chmod(0o700)
    shutil.rmtree(captures)
    repeated = command("seed", batch, captures, 20)
    assert repeated.returncode == 0, repeated.stderr
    assert obj.stat().st_ino == before.st_ino
    assert inventory.read_bytes() == inventory_before
    assert list(target.rglob("COMPLETE")) == []

    exported = command("export", batch, tmp_path, 20)
    assert exported.returncode == 0, exported.stderr
    copied = Path(exported.stdout.strip()) / capture.name
    assert copied.read_bytes() == original
    assert copied.stat().st_mtime_ns == original_mtime
    assert copied.stat().st_mode & 0o777 == 0o600


def test_seed_preserves_corrupt_final_and_reports_missing_source(migration, tmp_path):
    command, target, _, _ = migration
    generation = command("commission").stdout.strip()
    captures, capture = _seed_captures(tmp_path)
    _freeze(captures)
    seeded = command("seed", "new", captures, 20)
    assert seeded.returncode == 0, seeded.stderr
    batch = seeded.stdout.strip()
    remote = target / "Genesis/unit-host/transcript-verified" / generation
    obj = next((remote / "objects").iterdir())
    original = obj.read_bytes()
    bad = b"x" + original[1:] if original[:1] != b"x" else b"y" + original[1:]
    obj.write_bytes(bad)
    repeated = command("seed", batch, captures, 20)
    assert repeated.returncode == 1
    assert "unresolved" in repeated.stderr
    assert obj.read_bytes() == bad

    exported = command("export", batch, tmp_path, 20)
    assert exported.returncode == 1
    assert "unresolved" in exported.stderr
    assert not (Path(exported.stdout.strip()) / capture.name).exists()

    obj.unlink()
    captures.chmod(0o700)
    capture.unlink()
    captures.chmod(0o500)
    missing = command("seed", batch, captures, 20)
    assert missing.returncode == 1
    assert "unresolved" in missing.stderr
    assert not obj.exists()


@pytest.mark.parametrize("expire", [False, True])
def test_seed_interruption_keeps_batch_and_releases_lock(migration, tmp_path, expire):
    command, target, state, _ = migration
    generation = command("commission").stdout.strip()
    captures, capture = _seed_captures(tmp_path)
    _freeze(captures)
    started = tmp_path / "seed-started"
    completed = tmp_path / "seed-completed"
    cp = tmp_path / "cp"
    cp.write_text(
        '#!/usr/bin/env bash\n'
        'if [[ "$*" == *"/seed-source "* ]]; then\n'
        '  touch "$FIXTURE_STARTED"\n'
        '  sleep 60\n'
        '  touch "$FIXTURE_COMPLETED"\n'
        'fi\n'
        'exec /usr/bin/cp "$@"\n'
    )
    cp.chmod(0o700)
    process = command(
        "seed", "new", captures, 15 if expire else 45, background=True,
        PATH=f"{tmp_path}:{os.environ['PATH']}",
        FIXTURE_STARTED=str(started), FIXTURE_COMPLETED=str(completed),
    )
    try:
        wait_until = time.monotonic() + 14
        while not started.exists() and process.poll() is None and time.monotonic() < wait_until:
            time.sleep(0.05)
        assert started.exists()
        remote = target / "Genesis/unit-host/transcript-verified" / generation
        assert len(list((remote / "seeds").glob("*.json.gpg"))) == 1
        assert command("status").returncode == 73
        if not expire:
            process.terminate()
        stdout, stderr = process.communicate(timeout=20)
        assert process.returncode == (124 if expire else 143), stderr
        with (state / "locks/backup-restore.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert not completed.exists()
        assert all(not p.name.endswith(".gpg") for p in (remote / "objects").iterdir())
        retried = command("seed", stdout.strip(), captures, 30)
        assert retried.returncode == 0, retried.stderr
        assert [p.read_bytes() for p in (remote / "objects").glob("*.gpg")] == [capture.read_bytes()]
    finally:
        if process.poll() is None:
            process.terminate()
            process.communicate(timeout=10)


def test_seed_reconciles_indexed_history_and_validates_explicit_subset(migration, tmp_path):
    command, target, _, _ = migration
    generation = command("commission").stdout.strip()
    captures, _ = _seed_captures(tmp_path, multiple=True)
    missing, remaining = sorted(captures.glob("*.gpg"))
    missing.unlink()
    _freeze(captures)
    result = command("seed", "new", captures, 30)
    assert result.returncode == 1
    remote = target / "Genesis/unit-host/transcript-verified" / generation
    assert not (remote / "seeds").exists()
    assert list((remote / "objects").iterdir()) == []

    subset = command("seed", "new", captures, 30, remaining.name)
    assert subset.returncode == 0, subset.stderr
    assert len(list((remote / "objects").glob("*.gpg"))) == 1
    index = captures / ".capture-index.enc"
    index.chmod(0o600)
    index.write_bytes(b"unreadable retained authority")
    index.chmod(0o400)
    invalid = command("seed", "new", captures, 30, remaining.name)
    assert invalid.returncode == 1
    assert len(list((remote / "seeds").glob("*.json.gpg"))) == 1


@pytest.mark.parametrize("kill_supervisor", [False, True])
def test_seed_deadline_covers_lock_held_scratch_setup(migration, tmp_path, kill_supervisor):
    command, _, state, _ = migration
    mkdir = tmp_path / "mkdir"
    scratch = tmp_path / "blocked-scratch"
    started = tmp_path / "setup-started"
    mkdir.write_text(
        '#!/usr/bin/env bash\n'
        'if [[ "${*: -1}" = "$FIXTURE_SCRATCH" ]]; then\n'
        '  trap "" TERM\n'
        '  touch "$FIXTURE_STARTED"\n'
        '  sleep 60\n'
        'fi\n'
        'exec /usr/bin/mkdir "$@"\n'
    )
    mkdir.chmod(0o700)
    process = command(
        "seed", "new", tmp_path, 5, background=True, PATH=f"{tmp_path}:{os.environ['PATH']}",
        GENESIS_BACKUP_TMPDIR=str(scratch), FIXTURE_SCRATCH=str(scratch), FIXTURE_STARTED=str(started),
    )
    try:
        wait_until = time.monotonic() + 4
        while not started.exists() and process.poll() is None and time.monotonic() < wait_until:
            time.sleep(0.05)
        assert started.exists()
        assert command("status").returncode == 73
        if kill_supervisor:
            process.kill()
        _, stderr = process.communicate(timeout=10)
        assert process.returncode == (-signal.SIGKILL if kill_supervisor else 124), stderr
        with (state / "locks/backup-restore.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert not scratch.exists()
    finally:
        if process.poll() is None:
            process.terminate()
            process.communicate(timeout=10)


def test_seed_and_export_refuse_truncated_row_stream(migration, tmp_path):
    command, _, _, _ = migration
    assert command("commission").returncode == 0
    captures, _ = _seed_captures(tmp_path)
    _freeze(captures)
    python = tmp_path / "python3"
    python.write_text(
        '#!/usr/bin/env bash\n'
        'if [[ "$1" = */transcript_seed.py && "$2" = read ]]; then\n'
        '  set -o pipefail\n'
        '  /usr/bin/python3 "$@" | sed \'$d\'\n'
        'else\n'
        '  exec /usr/bin/python3 "$@"\n'
        'fi\n'
    )
    python.chmod(0o700)
    env = {"PATH": f"{tmp_path}:{os.environ['PATH']}"}
    seed = command("seed", "new", captures, 30, **env)
    assert seed.returncode == 1
    assert "row read was incomplete" in seed.stderr
    partial = command("export", seed.stdout.strip(), tmp_path, 30, **env)
    assert partial.returncode == 1
    assert "row read was incomplete" in partial.stderr
    assert command("export", seed.stdout.strip(), tmp_path, 30).returncode == 0


def test_local_seed_fences_inventory_and_objects_even_on_retry(migration, tmp_path):
    command, target, _, _ = migration
    generation = command("commission").stdout.strip()
    captures, capture = _seed_captures(tmp_path)
    _freeze(captures)
    sync = tmp_path / "sync"
    log = tmp_path / "sync.log"
    sync.write_text(
        '#!/usr/bin/env bash\n'
        '{ printf "%s\\t" "$@"; printf "\\n"; } >>"$FIXTURE_SYNC_LOG"\n'
        'if [[ -n "${FIXTURE_FAIL_FENCE:-}" && "$*" == *"$FIXTURE_FAIL_FENCE"* ]]; then exit 1; fi\n'
        'exec /usr/bin/sync "$@"\n'
    )
    sync.chmod(0o700)
    settings = {"PATH": f"{tmp_path}:{os.environ['PATH']}", "FIXTURE_SYNC_LOG": str(log)}
    seeded = command("seed", "new", captures, 30, **settings)
    assert seeded.returncode == 0, seeded.stderr
    batch = seeded.stdout.strip()
    remote = target / "Genesis/unit-host/transcript-verified" / generation
    inventory = remote / "seeds" / f"{batch}.json.gpg"
    obj = next((remote / "objects").glob("*.gpg"))
    claims = [line.rstrip("\t").split("\t") for line in log.read_text().splitlines()]
    for file in (inventory, obj):
        assert ["--", *map(str, (file, file.parent, remote, *remote.parents[:3], target))] in claims
    assert any("/seeds/.partial." in arg for claim in claims for arg in claim)

    retry = command("seed", batch, captures, 30, **settings, FIXTURE_FAIL_FENCE=str(obj))
    assert retry.returncode == 1
    assert "unresolved" in retry.stderr
    assert obj.read_bytes() == capture.read_bytes()
    recovered = command("seed", batch, captures, 30, **settings)
    assert recovered.returncode == 0, recovered.stderr


def test_export_refuses_success_after_directory_sync_failure(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPT.parent / "lib"))
    seed = importlib.import_module("transcript_seed")
    source = tmp_path / "download"
    payload = b"fixture ciphertext already verified by the GPG layer"
    source.write_bytes(payload)
    name = "fixture.jsonl.gpg"
    row = [name, f"{time.time_ns()}-{hashlib.sha256(payload).hexdigest()}.gpg", len(payload)]
    target = tmp_path / name

    def fail_fence(directory):
        assert directory == tmp_path
        raise OSError("fixture directory sync failure")

    monkeypatch.setattr(seed, "verify_capture", lambda *_: None)
    monkeypatch.setattr(seed, "_fsync_directory", fail_fence)
    with pytest.raises(OSError, match="fixture directory sync failure"):
        seed.export_capture(source, target, row, tmp_path, b"synthetic")
    assert target.read_bytes() == payload
    assert not list(tmp_path.glob(".seed-export-*"))


@pytest.mark.parametrize("target_exists", [False, True])
def test_export_on_filesystem_without_hard_links(tmp_path, monkeypatch, target_exists):
    monkeypatch.syspath_prepend(str(SCRIPT.parent / "lib"))
    seed = importlib.import_module("transcript_seed")
    source = tmp_path / "download"
    payload = b"synthetic fixture ciphertext"
    source.write_bytes(payload)
    name = "fixture.jsonl.gpg"
    timestamp = time.time_ns()
    row = [name, f"{timestamp}-{hashlib.sha256(payload).hexdigest()}.gpg", len(payload)]
    target = tmp_path / name

    def refuse_link(*_):
        raise OSError(errno.EOPNOTSUPP, "fixture filesystem refuses hard links")

    monkeypatch.setattr(seed, "verify_capture", lambda *_: None)
    monkeypatch.setattr(seed.os, "link", refuse_link)
    if target_exists:
        existing = b"existing bytes must survive"
        target.write_bytes(existing)
        with pytest.raises(FileExistsError):
            seed.export_capture(source, target, row, tmp_path, b"synthetic")
        assert target.read_bytes() == existing
    else:
        seed.export_capture(source, target, row, tmp_path, b"synthetic")
        assert target.read_bytes() == payload
        assert target.stat().st_mtime_ns == timestamp
    assert not list(tmp_path.glob(".seed-export-*"))
