"""Unit tests for ``scripts/lib/backup_backends.sh`` — the pluggable Tier-2 interface.

The ``local`` backend runs against a REAL filesystem (no stubs) and is the
regression anchor: it proves the interface contract (mkdir/put/get/list/exists/
delete + init/cleanup) end-to-end with pure shell. The ``smb`` backend is exercised
with a logging ``smbclient`` stub to assert the generated ``-c`` command shapes and
the ``ls``-output parsing. ``none`` is the public default (no off-site). Backward-
compat: a configured ``GENESIS_BACKUP_NAS`` with no explicit selector resolves to smb.

All snippets source the lib under ``set -euo pipefail`` so the lib's own safety
(case-dispatch, ``|| true`` on list pipes, no competing EXIT trap) is exercised.
"""

import errno
import os
import signal
import stat
import subprocess
import textwrap
import time
from pathlib import Path

import pytest

_LIB = Path(__file__).resolve().parents[2] / "scripts" / "lib" / "backup_backends.sh"


def _run_bash(
    body: str,
    env: dict,
    extra_path: Path | None = None,
    timeout: int | None = None,
) -> subprocess.CompletedProcess:
    script = f'set -euo pipefail\nsource "{_LIB}"\n{body}\n'
    full_env = dict(os.environ)
    full_env.update(env)
    if extra_path is not None:
        full_env["PATH"] = f'{extra_path}:{full_env["PATH"]}'
    command = ["bash", "-c", script]
    if timeout is None:
        return subprocess.run(
            command,
            env=full_env,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
        )
    process = subprocess.Popen(
        command,
        env=full_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as error:
        _kill_session(process.pid)
        stdout, stderr = process.communicate()
        raise subprocess.TimeoutExpired(
            error.cmd, error.timeout, output=stdout, stderr=stderr
        ) from error
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def _make_stub(path: Path, body: str) -> None:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


def _kill_session(session_id: int) -> None:
    for stat_path in Path("/proc").glob("[0-9]*/stat"):
        try:
            fields = stat_path.read_text().rsplit(")", 1)[1].split()
            if int(fields[3]) == session_id:
                os.kill(int(stat_path.parent.name), signal.SIGKILL)
        except (IndexError, OSError, ValueError):
            continue


# ── local backend: real-filesystem regression anchor ─────────────────

def test_local_full_roundtrip(tmp_path):
    """init → mkdir → put → exists → list → get → delete on a REAL filesystem.

    This is the anchor: if a future backend regresses, the interface contract is
    still pinned here by pure shell + fs ops (no binary stub to drift from).
    """
    root = tmp_path / "offsite"
    root.mkdir()
    src = tmp_path / "payload.txt"
    src.write_text("HELLO-PAYLOAD")
    got = tmp_path / "fetched.txt"
    env = {"GENESIS_BACKUP_TIER2_BACKEND": "local",
           "GENESIS_BACKUP_LOCAL_PATH": str(root)}
    body = textwrap.dedent(f"""
        backend_init
        backend_available || {{ echo "NOT-AVAILABLE"; exit 1; }}
        echo "backend=$(backend_name)"
        backend_mkdir "Genesis/host/STAMP/data"
        backend_put "{src}" "Genesis/host/STAMP/data/payload.txt"
        backend_exists "Genesis/host/STAMP/data/payload.txt" && echo "EXISTS=yes"
        backend_exists "Genesis/host/STAMP/data/missing" || echo "MISSING=correct"
        echo "LIST_START"; backend_list "Genesis/host/STAMP/data"; echo "LIST_END"
        backend_get "Genesis/host/STAMP/data/payload.txt" "{got}"
        backend_delete "Genesis/host/STAMP"
        backend_exists "Genesis/host/STAMP/data/payload.txt" || echo "DELETED=correct"
        backend_cleanup
    """)
    proc = _run_bash(body, env)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert "backend=local" in proc.stdout
    assert "EXISTS=yes" in proc.stdout
    assert "MISSING=correct" in proc.stdout
    assert "DELETED=correct" in proc.stdout
    # list emitted exactly the one child name
    listed = proc.stdout.split("LIST_START")[1].split("LIST_END")[0].split()
    assert listed == ["payload.txt"], listed
    # real bytes landed off-site and round-tripped identically; delete cleaned up
    assert got.read_text() == "HELLO-PAYLOAD"
    assert not (root / "Genesis/host/STAMP").exists()


def test_local_list_dirs_excludes_files(tmp_path):
    """backend_list_dirs returns DIRECTORY names only — a stray file is excluded
    (so the restore host/stamp auto-detect can't be fooled by a stray file)."""
    root = tmp_path / "offsite"
    (root / "Genesis" / "hostA").mkdir(parents=True)
    (root / "Genesis" / "hostB").mkdir(parents=True)
    (root / "Genesis" / "stray.txt").write_text("junk")
    env = {"GENESIS_BACKUP_TIER2_BACKEND": "local", "GENESIS_BACKUP_LOCAL_PATH": str(root)}
    body = ('backend_init\n'
            'echo "DIRS_START"; backend_list_dirs "Genesis"; echo "DIRS_END"\n'
            'echo "ALL_START"; backend_list "Genesis"; echo "ALL_END"\n')
    proc = _run_bash(body, env)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    dirs = set(proc.stdout.split("DIRS_START")[1].split("DIRS_END")[0].split())
    assert dirs == {"hostA", "hostB"}, dirs
    allnames = set(proc.stdout.split("ALL_START")[1].split("ALL_END")[0].split())
    assert "stray.txt" in allnames, "plain backend_list should still include files"


def test_local_unavailable_when_root_missing(tmp_path):
    """A local target whose directory does not exist is NOT available (so the
    caller treats it like an unusable/unconfigured backend, not silent success)."""
    env = {"GENESIS_BACKUP_TIER2_BACKEND": "local",
           "GENESIS_BACKUP_LOCAL_PATH": str(tmp_path / "does-not-exist")}
    body = 'backend_init\nbackend_available && echo "AVAIL=wrong" || echo "AVAIL=no"\n'
    proc = _run_bash(body, env)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert "AVAIL=no" in proc.stdout


def test_local_exclusive_publication_keeps_existing_entries_and_checks_types(tmp_path):
    root = tmp_path / "offsite"
    outside = tmp_path / "outside"
    source = tmp_path / "source file"
    destination = tmp_path / "downloaded file"
    root.mkdir()
    outside.mkdir()
    (root / "linked").symlink_to(outside, target_is_directory=True)
    source.write_bytes(b"verified ciphertext")
    env = {
        "GENESIS_BACKUP_TIER2_BACKEND": "local",
        "GENESIS_BACKUP_LOCAL_PATH": str(root),
        "SOURCE": str(source),
        "DESTINATION": str(destination),
        "SCRATCH": str(tmp_path),
    }
    proc = _run_bash(textwrap.dedent("""
        expect_rc() {
            local expected="$1" actual=0
            shift
            "$@" || actual=$?
            [ "$actual" -eq "$expected" ]
        }
        backend_init
        expect_rc 3 backend_probe_directory Genesis
        expect_rc 1 backend_probe_directory ./Genesis
        expect_rc 1 backend_probe_directory Genesis/../outside
        expect_rc 1 backend_probe_directory linked/missing
        expect_rc 1 backend_mkdir_exclusive linked/new
        expect_rc 1 backend_mkdir_exclusive missing/new
        backend_mkdir_exclusive Genesis
        backend_mkdir_exclusive Genesis/host
        expect_rc 1 backend_mkdir_exclusive Genesis/host
        backend_probe_directory Genesis/host
        backend_check_atomic_new Genesis/host
        expect_rc 1 backend_check_atomic_new Genesis/missing
        backend_verify_empty_directory Genesis/host
        expect_rc 3 backend_get_probe Genesis/host/item "$DESTINATION"
        backend_put_atomic_new "$SOURCE" Genesis/host/item "$SCRATCH"
        backend_get_probe Genesis/host/item "$DESTINATION"
        expect_rc 1 backend_probe_directory Genesis/host/item
        expect_rc 1 backend_verify_empty_directory Genesis/host
        expect_rc 1 backend_get_probe Genesis/host "$DESTINATION"
        printf 'new bytes' >"$SOURCE"
        expect_rc 1 backend_put_atomic_new "$SOURCE" Genesis/host/item "$SCRATCH"
        expect_rc 1 backend_put_atomic_new "$SOURCE" Genesis/host "$SCRATCH"
    """), env)
    assert proc.returncode == 0, proc.stderr
    assert destination.read_bytes() == b"verified ciphertext"
    assert (root / "Genesis/host/item").read_bytes() == b"verified ciphertext"
    assert sorted(p.name for p in (root / "Genesis/host").iterdir()) == ["item"]
    assert not list(outside.iterdir())


# A mounted destination (vfat, exfat, some FUSE or CIFS shares) can accept
# ordinary writes and refuse hard links. The stub `ln` and the site hook make
# both link paths fail with EPERM; the hook can also refuse RENAME_NOREPLACE.
_NO_LINK_SITE = """\
import ctypes
import errno
import os


def _no_link(*args, **kwargs):
    code = int(os.environ.get("FIXTURE_LINK_ERRNO", errno.EPERM))
    raise OSError(code, "fixture destination has no hard links")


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


def _without_hard_links(directory: Path, *, rename_noreplace: bool, link_errno: int = errno.EPERM) -> dict:
    directory.mkdir()
    _make_stub(directory / "ln", '#!/usr/bin/env bash\necho "ln: Operation not permitted" >&2\nexit 1\n')
    (directory / "sitecustomize.py").write_text(_NO_LINK_SITE)
    env = {
        "PATH": f"{directory}:{os.environ['PATH']}",
        "PYTHONPATH": str(directory),
        "FIXTURE_LINK_ERRNO": str(link_errno),
    }
    if not rename_noreplace:
        env["FIXTURE_NO_RENAME_NOREPLACE"] = "1"
    return env


# A share may report a refused hard link as EPERM, EACCES or EIO; each must
# still reach the no-replace rename.
@pytest.mark.parametrize("link_errno", [errno.EPERM, errno.EACCES, errno.EIO])
@pytest.mark.parametrize("rename_noreplace", [True, False])
def test_local_create_only_publication_without_hard_links(tmp_path, rename_noreplace, link_errno):
    root = tmp_path / "offsite"
    parent = root / "Genesis/host"
    parent.mkdir(parents=True)
    source = tmp_path / "source file"
    source.write_bytes(b"verified ciphertext")
    env = {
        "GENESIS_BACKUP_TIER2_BACKEND": "local",
        "GENESIS_BACKUP_LOCAL_PATH": str(root),
        "SOURCE": str(source),
        "SCRATCH": str(tmp_path),
        **_without_hard_links(tmp_path / "no-links", rename_noreplace=rename_noreplace, link_errno=link_errno),
    }
    proc = _run_bash(textwrap.dedent("""
        backend_init
        rc=0; backend_check_atomic_new Genesis/host || rc=$?; echo "CHECK=$rc"
        rc=0; backend_put_atomic_new "$SOURCE" Genesis/host/item "$SCRATCH" || rc=$?; echo "PUT=$rc"
        printf 'new bytes' >"$SOURCE"
        rc=0; backend_put_atomic_new "$SOURCE" Genesis/host/item "$SCRATCH" || rc=$?; echo "AGAIN=$rc"
    """), env)
    assert proc.returncode == 0, proc.stderr
    if rename_noreplace:
        assert proc.stdout.split() == ["CHECK=0", "PUT=0", "AGAIN=1"]
        assert sorted(p.name for p in parent.iterdir()) == ["item"]
        assert (parent / "item").read_bytes() == b"verified ciphertext"
    else:
        assert proc.stdout.split() == ["CHECK=4", "PUT=1", "AGAIN=1"]
        assert list(parent.iterdir()) == []


# ── none backend (public default) ────────────────────────────────────

def test_none_backend_unavailable_and_safe(tmp_path):
    env = {"GENESIS_BACKUP_TIER2_BACKEND": "none"}
    body = textwrap.dedent("""
        backend_init
        echo "backend=$(backend_name)"
        backend_available && echo "AVAIL=wrong" || echo "AVAIL=no"
        backend_exists "anything" && echo "EXISTS=wrong" || echo "EXISTS=no"
        backend_list "anything"   # must be a no-op, emit nothing
        backend_cleanup
    """)
    proc = _run_bash(body, env)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert "backend=none" in proc.stdout
    assert "AVAIL=no" in proc.stdout
    assert "EXISTS=no" in proc.stdout


# ── backward-compat: legacy NAS → smb ────────────────────────────────

def test_legacy_nas_resolves_to_smb(tmp_path):
    """A configured GENESIS_BACKUP_NAS with no explicit selector → backend=smb,
    so existing NAS installs keep working without setting the new selector."""
    bind = tmp_path / "bin"
    bind.mkdir()
    _make_stub(bind / "smbclient", "#!/usr/bin/env bash\nexit 0\n")
    env = {"GENESIS_BACKUP_TIER2_BACKEND": "",  # explicitly unset selector
           "GENESIS_BACKUP_NAS": "//nas/share",
           "GENESIS_BACKUP_NAS_USER": "u", "GENESIS_BACKUP_NAS_PASS": "p"}
    body = textwrap.dedent("""
        backend_init
        echo "backend=$(backend_name)"
        backend_available && echo "AVAIL=yes"
        backend_cleanup
    """)
    proc = _run_bash(body, env, extra_path=bind)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert "backend=smb" in proc.stdout
    assert "AVAIL=yes" in proc.stdout


# ── smb backend: command shapes + ls parsing (logging stub) ──────────

_SMB_STUB = textwrap.dedent("""\
    #!/usr/bin/env bash
    cmd=""; directory=""; prev=""
    for a in "$@"; do
        [ "$prev" = "-c" ] && cmd="$a"
        [ "$prev" = "-D" ] && directory="$a"
        prev="$a"
    done
    printf '%s\\t%s\\n' "$directory" "$cmd" >> "$SMB_LOG"
    case "$cmd" in
      ls*)
         printf '  .                          D        0  Mon\\n'
         printf '  ..                         D        0  Mon\\n'
         printf '  20260617T180000Z           D        0  Mon\\n'
         printf '  20260618T180000Z           D        0  Mon\\n'
         printf '  COMPLETE                   A        0  Mon\\n'
         printf '\\t\\t65211 blocks of size 4096. 12345 blocks available\\n'
         ;;
    esac
    exit 0
""")


_SMB_DOTS = (
    "  .                                   D        0  Sat Dec  5 11:08:15 2026\n"
    "  ..                                  D        0  Sat Dec  5 11:08:15 2026\n"
)
_SMB_VOLUME = "\n\t\t65211 blocks of size 4096. 12345 blocks available"


@pytest.mark.parametrize(
    ("operation", "response", "client_status", "expected"),
    [
        ("probe_directory", r"Current directory is \\nas\share\Genesis\host", 0, 0),
        ("probe_directory", r"Current directory is \\nas\share\Genesis", 0, 1),
        ("probe_directory", r"cd \Genesis\host: NT_STATUS_OBJECT_NAME_NOT_FOUND", 0, 3),
        ("probe_directory", r"cd \Genesis\host: NT_STATUS_ACCESS_DENIED", 1, 1),
        ("probe_directory", r"cd \Genesis\other: NT_STATUS_OBJECT_NAME_NOT_FOUND", 1, 1),
        ("mkdir_exclusive", "", 0, 0),
        ("mkdir_exclusive", r"NT_STATUS_OBJECT_NAME_COLLISION making remote directory \Genesis\host", 0, 1),
        ("verify_empty_directory", _SMB_DOTS + _SMB_VOLUME, 0, 0),
        ("verify_empty_directory", _SMB_VOLUME, 0, 0),
        ("verify_empty_directory", _SMB_DOTS, 0, 1),
        ("verify_empty_directory", _SMB_DOTS + _SMB_VOLUME + "\nunrecognized detail", 0, 1),
        (
            "verify_empty_directory",
            _SMB_DOTS + "  old transcript backup  A  8  Sat Dec  5 11:08:15 2026\n" + _SMB_VOLUME,
            0,
            1,
        ),
        ("get_probe", r"NT_STATUS_OBJECT_NAME_NOT_FOUND opening remote file \Genesis\host", 0, 3),
        ("get_probe", r"cd \Genesis: NT_STATUS_OBJECT_PATH_NOT_FOUND", 1, 3),
        ("get_probe", r"NT_STATUS_OBJECT_NAME_NOT_FOUND opening remote file \Genesis\other", 0, 1),
        ("get_probe", r"NT_STATUS_ACCESS_DENIED opening remote file \Genesis\host", 0, 1),
        ("get_probe", "", 0, 1),
    ],
)
def test_smb_verified_operations_require_exact_diagnostics(
    tmp_path, operation, response, client_status, expected,
):
    destination = tmp_path / "prior"
    destination.write_bytes(b"keep prior bytes")
    _make_stub(tmp_path / "smbclient", textwrap.dedent("""\
        #!/usr/bin/env bash
        [ "$LC_ALL" = C ] || exit 2
        [ -z "$SMB_RESPONSE" ] || printf '%s\\n' "$SMB_RESPONSE"
        exit "$SMB_STATUS"
    """))
    env = {
        "GENESIS_BACKUP_TIER2_BACKEND": "smb",
        "GENESIS_BACKUP_NAS": "//nas/share",
        "SMB_RESPONSE": response,
        "SMB_STATUS": str(client_status),
        "DESTINATION": str(destination),
    }
    proc = _run_bash(textwrap.dedent(f"""
        backend_init
        trap backend_cleanup EXIT
        backend_{operation} Genesis/host{(' "$DESTINATION"' if operation == 'get_probe' else '')}
    """), env, extra_path=tmp_path)
    assert proc.returncode == expected, proc.stderr
    assert destination.read_bytes() == b"keep prior bytes"


_SMB_ATOMIC_STUB = textwrap.dedent(r"""
    #!/usr/bin/env python3
    import os
    import shlex
    import sys
    from pathlib import Path

    args = sys.argv
    parent = args[args.index("-D") + 1]
    command = args[args.index("-c") + 1]
    op, *names = shlex.split(command)
    root = Path(os.environ["SMB_ROOT"])
    share = root / parent
    mode = os.environ["SMB_MODE"]
    with Path(os.environ["SMB_LOG"]).open("a") as log:
        log.write(f"{parent}\t{command}\n")
    assert parent == "Genesis/host"
    if op == "get":
        source = share / names[0]
        if source.exists():
            Path(names[1]).write_bytes(source.read_bytes())
        elif mode == "stage-collision" or (mode == "probe-exists" and names[0].endswith("-probe-a")):
            source.write_bytes(b"existing stage")
            Path(names[1]).write_bytes(source.read_bytes())
        else:
            remote = "\\" + str(source.relative_to(root)).replace("/", "\\")
            print(f"NT_STATUS_OBJECT_NAME_NOT_FOUND opening remote file {remote}")
    elif op == "put":
        if mode == "put-denied":
            print(f"NT_STATUS_ACCESS_DENIED opening remote file \\Genesis\\host\\{names[1]}")
            sys.exit(1)
        data = Path(names[0]).read_bytes()
        (share / names[1]).write_bytes(data if mode != "corrupt" else b"x" * len(data))
    elif op == "rename":
        assert len(names) == 2
        source, target = (share / name for name in names)
        if mode == "rename-denied":
            print(f"NT_STATUS_ACCESS_DENIED renaming files \\Genesis\\host\\{names[0]} -> \\Genesis\\host\\{names[1]} ")
        elif target.exists() and mode != "replace":
            # smbclient 4.x: "%s renaming files %s -> %s \\n".
            print(f"NT_STATUS_OBJECT_NAME_COLLISION renaming files \\Genesis\\host\\{names[0]} -> \\Genesis\\host\\{names[1]} ")
            if mode == "collision-alters-target":
                target.write_bytes(b"altered by the server")
            if mode == "collision-exit-2":
                sys.exit(2)
        else:
            source.rename(target)
            if mode == "uncertain-rename":
                print("NT_STATUS_CONNECTION_DISCONNECTED renaming files")
    elif op == "del":
        if mode == "del-fails":
            print(f"NT_STATUS_ACCESS_DENIED deleting remote file \\Genesis\\host\\{names[0]}")
        elif (share / names[0]).is_file():
            (share / names[0]).unlink()
        else:
            print(f"NT_STATUS_NO_SUCH_FILE listing \\Genesis\\host\\{names[0]}")
    else:
        sys.exit(2)
""").lstrip()


@pytest.mark.parametrize(
    ("mode", "expected", "operations", "final"),
    [
        ("new", 0, ["get", "put", "get", "rename"], b"verified"),
        ("stage-collision", 1, ["get"], None),
        ("corrupt", 1, ["get", "put", "get", "del"], None),
        ("final-collision", 1, ["get", "put", "get", "rename", "del"], b"existing"),
        ("uncertain-rename", 1, ["get", "put", "get", "rename", "del"], b"verified"),
    ],
)
def test_smb_atomic_new_preserves_existing_and_uncertain_targets(
    tmp_path, mode, expected, operations, final,
):
    source = tmp_path / "source file"
    root = tmp_path / "offsite"
    parent = root / "Genesis/host"
    target = parent / "record.gpg"
    log = tmp_path / "smb.log"
    source.write_bytes(b"verified")
    parent.mkdir(parents=True)
    if mode == "final-collision":
        target.write_bytes(b"existing")
    _make_stub(tmp_path / "smbclient", _SMB_ATOMIC_STUB)
    env = {
        "GENESIS_BACKUP_TIER2_BACKEND": "smb",
        "GENESIS_BACKUP_NAS": "//nas/share",
        "SOURCE": str(source),
        "SCRATCH": str(tmp_path),
        "SMB_ROOT": str(root),
        "SMB_LOG": str(log),
        "SMB_MODE": mode,
    }
    proc = _run_bash(textwrap.dedent("""
        backend_init
        trap backend_cleanup EXIT
        backend_put_atomic_new "$SOURCE" Genesis/host/record.gpg "$SCRATCH"
    """), env, extra_path=tmp_path)
    assert proc.returncode == expected, proc.stderr
    assert [line.split()[1] for line in log.read_text().splitlines()] == operations
    assert (target.read_bytes() if target.exists() else None) == final
    stages = list(parent.glob(".partial-*"))
    if mode == "stage-collision":
        assert [stage.read_bytes() for stage in stages] == [b"existing stage"]
    else:
        assert not stages


# The SMB capability check asks the server: two fresh probe files, a rename of
# one onto the other without -f, then both read back. Only the collision
# diagnostic with both files intact counts as refusal. `left` is the probe
# files the share still holds (by content prefix); `diagnostic` the stderr line
# a result of 1 explains itself with (None: no probe line at all).
_CHECKED = ["get", "get", "put", "put", "rename", "get"]


@pytest.mark.parametrize(
    ("mode", "expected", "operations", "left", "diagnostic"),
    [
        ("refuse", 0, [*_CHECKED, "get", "del", "del"], [], None),
        ("replace", 4, [*_CHECKED, "del", "del"], [], None),
        ("put-denied", 1, ["get", "get", "put", "del", "del"], [],
         "backend: smb rename probe: not reached, a probe upload to Genesis/host failed"),
        ("rename-denied", 1, [*_CHECKED, "del", "del"], [],
         "backend: smb rename probe (exit 0): NT_STATUS_ACCESS_DENIED renaming files \\Genesis\\host\\.partial-"),
        # A refusal is proved, but the probe files could not be removed.
        ("del-fails", 1, [*_CHECKED, "get", "del", "del"],
         [b"create-only probe A ", b"create-only probe B "],
         "backend: smb rename probe: could not confirm the deletion of Genesis/host/.partial-"),
        # Something already holds a probe name: nothing is written over it.
        ("probe-exists", 1, ["get"], [b"existing stage"], None),
        ("collision-exit-2", 1, [*_CHECKED, "del", "del"], [],
         "backend: smb rename probe (exit 2): NT_STATUS_OBJECT_NAME_COLLISION renaming files "),
        ("collision-alters-target", 1, [*_CHECKED, "del", "del"], [],
         "backend: smb rename probe (exit 0): NT_STATUS_OBJECT_NAME_COLLISION renaming files "),
    ],
)
def test_smb_check_atomic_new_proves_refusal_on_the_server(
    tmp_path, mode, expected, operations, left, diagnostic,
):
    root = tmp_path / "offsite"
    parent = root / "Genesis/host"
    scratch = tmp_path / "scratch"
    log = tmp_path / "smb.log"
    parent.mkdir(parents=True)
    scratch.mkdir()
    (parent / "record.gpg").write_bytes(b"existing")
    _make_stub(tmp_path / "smbclient", _SMB_ATOMIC_STUB)
    env = {
        "GENESIS_BACKUP_TIER2_BACKEND": "smb",
        "GENESIS_BACKUP_NAS": "//nas/share",
        "SCRATCH": str(scratch),
        "SMB_ROOT": str(root),
        "SMB_LOG": str(log),
        "SMB_MODE": mode,
    }
    proc = _run_bash(textwrap.dedent("""
        backend_init
        trap backend_cleanup EXIT
        rc=0; backend_check_atomic_new Genesis/host "$SCRATCH" || rc=$?; echo "CHECK=$rc"
        rc=0; backend_check_atomic_new Genesis/host || rc=$?; echo "UNSCRATCHED=$rc"
    """), env, extra_path=tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.split() == [f"CHECK={expected}", "UNSCRATCHED=1"]
    assert [line.split()[1] for line in log.read_text().splitlines()] == operations
    probes = sorted(parent.glob(".partial-*-probe-*"))
    assert sorted(p.name for p in parent.iterdir()) == sorted(["record.gpg", *(p.name for p in probes)])
    assert len(probes) == len(left)
    for probe, prefix in zip(probes, left, strict=True):
        assert probe.read_bytes().startswith(prefix)
    assert (parent / "record.gpg").read_bytes() == b"existing"
    assert list(scratch.iterdir()) == []
    probe_lines = [line for line in proc.stderr.splitlines() if line.startswith("backend: smb rename probe")]
    if diagnostic is None:
        assert probe_lines == []
    else:
        assert any(line.startswith(diagnostic) for line in probe_lines), proc.stderr


def test_smb_command_shapes_and_list_parsing(tmp_path):
    bind = tmp_path / "bin"
    bind.mkdir()
    log = tmp_path / "smb.log"
    _make_stub(bind / "smbclient", _SMB_STUB)
    src = tmp_path / "f.gpg"
    src.write_text("x")
    env = {"GENESIS_BACKUP_TIER2_BACKEND": "smb",
           "GENESIS_BACKUP_NAS": "//nas/share",
           "GENESIS_BACKUP_NAS_USER": "u", "GENESIS_BACKUP_NAS_PASS": "p",
           "SMB_LOG": str(log)}
    body = textwrap.dedent(f"""
        backend_init
        backend_mkdir "Genesis/host/STAMP/data"
        backend_put "{src}" "Genesis/host/STAMP/data/f.gpg"
        backend_get "Genesis/host/STAMP/data/f.gpg" "{tmp_path}/out.gpg"
        echo "LIST_START"; backend_list "Genesis/host/STAMP"; echo "LIST_END"
        echo "DIRS_START"; backend_list_dirs "Genesis/host/STAMP"; echo "DIRS_END"
        backend_exists "Genesis/host/STAMP/COMPLETE" && echo "COMPLETE=present"
        backend_delete "Genesis/host/STAMP"
        backend_cleanup
    """)
    proc = _run_bash(body, env, extra_path=bind)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    cmds = log.read_text()
    # mkdir creates EACH ancestor (smbclient mkdir is non-recursive)
    assert 'mkdir "Genesis"' in cmds
    assert 'mkdir "Genesis/host"' in cmds
    assert 'mkdir "Genesis/host/STAMP/data"' in cmds
    # -D refuses an invalid starting directory before the single command runs.
    invocations = [line.split("\t", 1) for line in cmds.splitlines()]
    assert ["Genesis/host/STAMP/data", f'put "{src}" "f.gpg"'] in invocations
    assert ["Genesis/host/STAMP/data", f'get "f.gpg" "{tmp_path}/out.gpg"'] in invocations
    assert ["Genesis/host/STAMP", "ls"] in invocations
    assert ["Genesis/host/STAMP", 'ls "COMPLETE"'] in invocations
    assert not any(command.startswith("cd ") for _, command in invocations)
    # delete is a recursive deltree
    assert 'deltree "Genesis/host/STAMP"' in cmds
    # list parsing extracted real entries only (no ./.. and no "blocks" summary)
    listed = set(proc.stdout.split("LIST_START")[1].split("LIST_END")[0].split())
    assert listed == {"20260617T180000Z", "20260618T180000Z", "COMPLETE"}, listed
    # backend_list_dirs excludes COMPLETE (a file, attr "A") — dirs only.
    dirs = set(proc.stdout.split("DIRS_START")[1].split("DIRS_END")[0].split())
    assert dirs == {"20260617T180000Z", "20260618T180000Z"}, dirs
    assert "COMPLETE=present" in proc.stdout


def test_smb_creds_cleaned_up(tmp_path):
    """backend_cleanup removes the temp creds file (no plaintext creds left behind)."""
    bind = tmp_path / "bin"
    bind.mkdir()
    _make_stub(bind / "smbclient", "#!/usr/bin/env bash\nexit 0\n")
    marker = tmp_path / "creds_path.txt"
    env = {"GENESIS_BACKUP_TIER2_BACKEND": "smb",
           "GENESIS_BACKUP_NAS": "//nas/share",
           "GENESIS_BACKUP_NAS_USER": "u", "GENESIS_BACKUP_NAS_PASS": "p"}
    body = textwrap.dedent(f"""
        backend_init
        printf '%s' "$_BACKEND_CREDS" > "{marker}"
        [ -f "$_BACKEND_CREDS" ] && echo "CREDS_EXIST=yes"
        backend_cleanup
        [ -z "$_BACKEND_CREDS" ] && echo "CREDS_VAR_CLEARED=yes"
    """)
    proc = _run_bash(body, env, extra_path=bind)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert "CREDS_EXIST=yes" in proc.stdout
    assert "CREDS_VAR_CLEARED=yes" in proc.stdout
    creds_path = marker.read_text().strip()
    assert creds_path and not Path(creds_path).exists(), "creds temp file not removed by cleanup"


@pytest.mark.parametrize("bad", ['x"; mkdir "pwned', "a;b", "a\\b", "a\nb", "a\rb"])
def test_smb_refuses_a_path_that_could_leave_its_quotes(tmp_path, bad):
    """Every smb operation is one `smbclient -c` string with the paths quoted inside,
    and names reach it from the backups clone. A path holding a quote, ';', a
    backslash or a newline is refused before smbclient runs: put/get/exists/delete
    fail, mkdir/list do nothing."""
    bind = tmp_path / "bin"
    bind.mkdir()
    log = tmp_path / "smb.log"
    _make_stub(bind / "smbclient", _SMB_STUB)
    src = tmp_path / "f.gpg"
    src.write_text("x")
    env = {
        "GENESIS_BACKUP_TIER2_BACKEND": "smb",
        "GENESIS_BACKUP_NAS": "//nas/share",
        "GENESIS_BACKUP_NAS_USER": "u",
        "GENESIS_BACKUP_NAS_PASS": "p",
        "SMB_LOG": str(log),
        "BAD": bad,
    }
    body = textwrap.dedent(f"""
        backend_init
        backend_mkdir "Genesis/$BAD" && echo "MKDIR=0"
        backend_put "{src}" "Genesis/$BAD/f.gpg" || echo "PUT=refused"
        backend_put "$BAD" "Genesis/ok/f.gpg" || echo "PUTSRC=refused"
        backend_get "Genesis/$BAD/f.gpg" "{tmp_path}/out" || echo "GET=refused"
        echo "LIST=[$(backend_list "Genesis/$BAD")]"
        echo "DIRS=[$(backend_list_dirs "Genesis/$BAD")]"
        backend_exists "Genesis/$BAD" || echo "EXISTS=refused"
        backend_delete "Genesis/$BAD" || echo "DELETE=refused"
        backend_cleanup
    """)
    proc = _run_bash(body, env, extra_path=bind)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    for marker in (
        "MKDIR=0",
        "PUT=refused",
        "PUTSRC=refused",
        "GET=refused",
        "LIST=[]",
        "DIRS=[]",
        "EXISTS=refused",
        "DELETE=refused",
    ):
        assert marker in proc.stdout, (marker, proc.stdout)
    assert not log.exists() or log.read_text() == "", log.read_text()
    assert "refusing smb path" in proc.stderr


@pytest.mark.parametrize("good", ["with space.gpg", "üñí.gpg", "bang!.gpg", "it's.gpg", "a$b.gpg"])
def test_smb_still_passes_ordinary_names(tmp_path, good):
    """The guard refuses only what can leave the quotes; other names still go out."""
    bind = tmp_path / "bin"
    bind.mkdir()
    log = tmp_path / "smb.log"
    _make_stub(bind / "smbclient", _SMB_STUB)
    src = tmp_path / "f.gpg"
    src.write_text("x")
    env = {
        "GENESIS_BACKUP_TIER2_BACKEND": "smb",
        "GENESIS_BACKUP_NAS": "//nas/share",
        "GENESIS_BACKUP_NAS_USER": "u",
        "GENESIS_BACKUP_NAS_PASS": "p",
        "SMB_LOG": str(log),
        "GOOD": good,
    }
    proc = _run_bash(
        f'backend_init\nbackend_put "{src}" "Genesis/d/$GOOD" && echo PUT=ok\nbackend_cleanup',
        env,
        extra_path=bind,
    )
    assert "PUT=ok" in proc.stdout, proc.stdout + proc.stderr
    assert good in log.read_text()


def test_smb_delete_refuses_a_wildcard_mask(tmp_path):
    bind = tmp_path / "bin"
    bind.mkdir()
    log = tmp_path / "smb.log"
    _make_stub(bind / "smbclient", _SMB_STUB)
    env = {
        "GENESIS_BACKUP_TIER2_BACKEND": "smb",
        "GENESIS_BACKUP_NAS": "//nas/share",
        "GENESIS_BACKUP_NAS_USER": "u",
        "GENESIS_BACKUP_NAS_PASS": "p",
        "SMB_LOG": str(log),
    }
    proc = _run_bash(
        'backend_init\nbackend_delete "Genesis/host/*" || echo DEL=refused\nbackend_cleanup',
        env,
        extra_path=bind,
    )
    assert "DEL=refused" in proc.stdout, proc.stdout + proc.stderr
    assert not log.exists() or "deltree" not in log.read_text()
    assert "refusing smb delete" in proc.stderr, proc.stderr


@pytest.mark.parametrize("pattern", ["x*", "x" + "?" * len('"; deltree Genesis; echo "')])
def test_smb_mkdir_does_not_glob_its_path(tmp_path, pattern):
    """mkdir splits the path on '/'; the split must not expand a wildcard against
    the working directory, or a local file name holding a quote and ';' would
    reach the -c string after the path was checked."""
    bind = tmp_path / "bin"
    bind.mkdir()
    log = tmp_path / "smb.log"
    _make_stub(bind / "smbclient", _SMB_STUB)
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    (cwd / 'x"; deltree Genesis; echo "').write_text("")
    env = {
        "GENESIS_BACKUP_TIER2_BACKEND": "smb",
        "GENESIS_BACKUP_NAS": "//nas/share",
        "GENESIS_BACKUP_NAS_USER": "u",
        "GENESIS_BACKUP_NAS_PASS": "p",
        "SMB_LOG": str(log),
        "PAT": pattern,
    }
    proc = _run_bash(
        f'cd "{cwd}"\nbackend_init\nbackend_mkdir "Genesis/$PAT"\nbackend_cleanup',
        env,
        extra_path=bind,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    sent = log.read_text()
    assert "deltree" not in sent, sent
    assert f'mkdir "Genesis/{pattern}"' in sent, sent


def test_smb_run_kills_client_that_ignores_term(tmp_path):
    bind = tmp_path / "bin"
    bind.mkdir()
    _make_stub(bind / "smbclient", "#!/usr/bin/env bash\ntrap '' TERM\nsleep 300\n")
    start = time.monotonic()
    proc = _run_bash(
        '_BACKEND_NAS="//nas/share"\n'
        '_BACKEND_CREDS=/dev/null\n'
        '_smb_run -c "noop"',
        {"GENESIS_BACKUP_CTL_TIMEOUT": "1"},
        extra_path=bind,
        timeout=30,
    )
    elapsed = time.monotonic() - start
    assert proc.returncode != 0
    assert elapsed < 20, f"TERM-ignoring smbclient took {elapsed:.1f}s to stop"
