"""Exercise verified-generation commissioning through the operator command."""

import fcntl
import os
import re
import shutil
import signal
import subprocess
import time
from contextlib import suppress
from pathlib import Path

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

    def command(action, *, background=False, **overrides):
        argv = ["bash", str(SCRIPT), action]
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
