"""Build and read encrypted seed inventories and verify seed exports."""

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

from live_move_restore_write import _renameat2
from transcript_archive import (
    _CAPTURE_NAME,
    _POOL_GENERATION,
    _POOL_HOST,
    _capture_timestamp,
    _fence_directory_entries,
    _fsync_directory,
    capture_index,
    capture_rows,
    checksum,
    crypt,
    fingerprint,
    pool_verify,
    verify_capture,
)


def require_frozen(path):
    # Read-only files alone do not protect a name from os.replace. Check
    # the containing directory too, even when running as a privileged user.
    if path.is_symlink() or path.stat().st_mode & 0o222:
        sys.exit("transcript seed: use a read-only capture directory and read-only files")


def inventory_rows(directory, names, scratch, key):
    require_frozen(directory)
    index, _ = capture_index(directory, scratch, key)
    retained = index["captures"]
    selected = names or sorted(path.name for path in directory.iterdir() if path.suffix == ".gpg")
    if not selected:
        raise ValueError("seed selection is empty")
    if not names and retained.keys() - set(selected):
        raise ValueError("authenticated history names missing captures")
    rows = []
    for name in selected:
        if _CAPTURE_NAME.fullmatch(name) is None:
            raise ValueError("invalid seed capture name")
        source = directory / name
        if source.is_symlink() or not source.is_file():
            raise ValueError("seed capture is missing or not regular")
        require_frozen(source)
        before = fingerprint(source.stat())
        timestamp = _capture_timestamp(str(before[3]))
        digest = checksum(source)
        if name in retained and retained[name] != digest:
            raise ValueError("ciphertext differs from retained capture history")
        verify_capture(source, name, scratch, key)
        if fingerprint(source.stat()) != before or checksum(source) != digest:
            raise ValueError("seed capture changed during verification")
        rows.append([name, f"{timestamp}-{digest}.gpg", before[2]])
    return capture_rows(rows)


def seed_bindings(host, generation, batch):
    if (
        _POOL_HOST.fullmatch(host) is None
        or _POOL_GENERATION.fullmatch(generation) is None
        or _POOL_GENERATION.fullmatch(batch) is None
    ):
        raise ValueError("invalid seed inventory binding")
    return {"version": 1, "host": host, "generation": generation, "batch": batch}


def read_inventory(document, bindings):
    if (
        not isinstance(document, dict)
        or type(document.get("version")) is not int
        or any(document.get(key) != value for key, value in bindings.items())
    ):
        raise ValueError("seed inventory does not match the requested batch")
    rows = capture_rows(document.get("captures"))
    if not rows:
        raise ValueError("seed selection is empty")
    for _, object_id, _ in rows:
        _capture_timestamp(object_id.split("-", 1)[0])
    return rows


def export_capture(source, target, row, scratch, key):
    name, object_id, size = capture_rows([row])[0]
    pool_verify(source, object_id, size)
    verify_capture(source, name, scratch, key)
    timestamp = _capture_timestamp(object_id.split("-", 1)[0])
    fd, stage = tempfile.mkstemp(dir=target.parent, prefix=".seed-export-")
    try:
        with os.fdopen(fd, "wb") as destination, source.open("rb") as capture:
            shutil.copyfileobj(capture, destination)
            destination.flush()
            pool_verify(Path(stage), object_id, size)
            os.utime(destination.fileno(), ns=(timestamp, timestamp))
            if os.fstat(destination.fileno()).st_mtime_ns != timestamp:
                raise ValueError("export filesystem cannot preserve capture time")
            os.fsync(destination.fileno())
        # Both publication primitives preserve an existing destination.
        try:
            os.link(stage, target)
        except FileExistsError:
            raise
        except OSError:
            parent = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                _renameat2(parent, Path(stage).name, parent, target.name, str(target))
            finally:
                os.close(parent)
    finally:
        Path(stage).unlink(missing_ok=True)
    _fsync_directory(target.parent)
    _fence_directory_entries(target.parent)


def main():
    os.umask(0o077)
    signal.signal(signal.SIGTERM, lambda number, _frame: sys.exit(128 + number))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("write", "read", "export", "check-frozen"))
    parser.add_argument("source", type=Path)
    parser.add_argument("scratch", type=Path)
    parser.add_argument("--target", type=Path)
    parser.add_argument("--host")
    parser.add_argument("--generation")
    parser.add_argument("--batch")
    parser.add_argument("--name", action="append", default=[])
    parser.add_argument("--object-id")
    parser.add_argument("--size", type=int)
    args = parser.parse_args()
    if args.operation == "check-frozen":
        require_frozen(args.source.parent)
        require_frozen(args.source)
        return
    key = sys.stdin.buffer.read()
    if args.operation == "export":
        seed_row = [args.target.name, args.object_id, args.size]
        export_capture(args.source, args.target, seed_row, args.scratch, key)
        return
    bindings = seed_bindings(args.host, args.generation, args.batch)
    with tempfile.TemporaryDirectory(dir=args.scratch, prefix="seed-inventory-") as temp:
        plain = Path(temp) / "inventory.json"
        if args.operation == "write":
            rows = inventory_rows(args.source, args.name, args.scratch, key)
            plain.write_text(json.dumps(bindings | {"captures": rows}))
            crypt(plain, args.target, key)
        else:
            crypt(args.source, plain, key, decrypt=True)
            rows = read_inventory(json.loads(plain.read_text()), bindings)
    for row in rows:
        print("\t".join(map(str, row)))
    if args.operation == "read":
        print(".")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, OverflowError, KeyError, tarfile.TarError, subprocess.CalledProcessError):
        sys.exit("transcript seed: inventory or capture verification failed")
