#!/usr/bin/env python3
"""Capture a quiesced code-intel queue and rehearse recovery in a new directory."""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path

if __package__:
    from .lib import index_marker as queue
else:
    from lib import index_marker as queue

QUEUE = "index-requests"
DB = "queue.sqlite3"
JOURNAL = DB + "-journal"
MANIFEST = "manifest"
VERIFIED = "restore-verified"
READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
CREATE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
JOURNAL_MAGIC = b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7"


def identity(fd):
    info = os.fstat(fd)
    return (info.st_dev, info.st_ino)


def mount_id(fd):
    for line in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines():
        if line.startswith("mnt_id:"):
            return int(line.split()[1])
    raise ValueError("cannot identify the filesystem mount")


@contextmanager
def directory_at(parent, name, *, create=False, reject_mount=True):
    if create:
        os.mkdir(name, mode=0o700, dir_fd=parent)
    fd = os.open(name, READ | os.O_DIRECTORY, dir_fd=parent)
    try:
        if reject_mount and mount_id(parent) != mount_id(fd):
            raise ValueError("queue, bundle and destination must use ordinary directories")
        yield fd
        if create:
            os.fsync(fd)
            os.fsync(parent)
    finally:
        os.close(fd)


@contextmanager
def existing_directory(path, *, reject_mount=True, exclude=()):
    if not path.is_absolute() or ".." in path.parts or path.anchor != "/":
        raise ValueError("use an absolute path without parent traversal")
    current = os.open("/", READ | os.O_DIRECTORY)
    try:
        for part in path.parts[1:]:
            child = os.open(part, READ | os.O_DIRECTORY, dir_fd=current)
            try:
                if identity(child) in exclude:
                    raise ValueError("destination overlaps the source")
                crossed = mount_id(current) != mount_id(child)
            except BaseException:
                os.close(child)
                raise
            os.close(current)
            current = child
        if reject_mount and (path == Path("/") or crossed):
            raise ValueError("source must be an ordinary directory, not a mount point")
        yield current
    finally:
        os.close(current)


@contextmanager
def open_owned(parent, name):
    fd = os.open(name, READ, dir_fd=parent)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or mount_id(fd) != mount_id(parent):
            raise ValueError(f"owned artifact is not an ordinary single-link file: {name!r}")
        yield stream, info


def owned(name):
    return name in (DB, JOURNAL) or queue._legacy.legacy_artifact_name(name) or (
        name.startswith(".execution-spool-") and name.endswith(".spool")
    )


def inventory(directory):
    names = os.listdir(directory)
    if DB + "-wal" in names or DB + "-shm" in names:
        raise ValueError("queue contains unsupported WAL sidecars")
    return sorted(name for name in names if owned(name))


def fingerprint(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def verify_artifact_shape(name, stream, size):
    if name == DB and size:
        header = stream.read(100)
        if len(header) != 100 or header[:16] != b"SQLite format 3\0" or header[18:20] != b"\1\1":
            raise ValueError("queue database must use SQLite rollback journaling")
    if name == JOURNAL and size >= 16:
        stream.seek(-16, os.SEEK_END)
        trailer = stream.read(16)
        # The single Genesis database has no ATTACH transaction. A
        # super-journal can direct SQLite to open paths outside the copy.
        if trailer[-8:] == JOURNAL_MAGIC and int.from_bytes(trailer[:4], "big"):
            raise ValueError("queue contains an unsupported SQLite super-journal")
    stream.seek(0)


def transfer(source, target, name):
    with open_owned(source, name) as (reader, before):
        verify_artifact_shape(name, reader, before.st_size)
        digest = hashlib.sha256()
        fd = os.open(name, CREATE, 0o600, dir_fd=target)
        with os.fdopen(fd, "wb") as writer:
            for block in iter(lambda: reader.read(1024 * 1024), b""):
                digest.update(block)
                writer.write(block)
            writer.flush()
            os.utime(fd, ns=(before.st_mtime_ns, before.st_mtime_ns))
            after = os.fstat(fd)
            if (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
                raise ValueError(f"destination did not retain size or timestamp: {name!r}")
            os.fsync(fd)
        if fingerprint(before) != fingerprint(os.stat(name, dir_fd=source, follow_symlinks=False)):
            raise ValueError(f"source changed during copy: {name!r}")
        checksum = digest.hexdigest()
        with open_owned(target, name) as (copied, copied_info):
            if (copied_info.st_size, copied_info.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
                raise ValueError(f"destination file changed after synchronization: {name!r}")
            checked = hashlib.sha256()
            for block in iter(lambda: copied.read(1024 * 1024), b""):
                checked.update(block)
            if checked.hexdigest() != checksum:
                raise ValueError(f"destination digest differs after synchronization: {name!r}")
        return {"size": before.st_size, "mtime_ns": before.st_mtime_ns, "sha256": checksum}


def check_pair(artifacts):
    if JOURNAL in artifacts and (DB not in artifacts or not artifacts[DB]["size"]):
        raise ValueError("rollback journal has no matching initialized database")


def write_record(directory, name, value):
    fd, temporary = tempfile.mkstemp(prefix=f".{name}.", suffix=".partial", dir=f"/proc/self/fd/{directory}")
    try:
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            json.dump(value, stream, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(fd)
        os.link(temporary, name, dst_dir_fd=directory, follow_symlinks=False)
    finally:
        os.unlink(temporary)


def capture(source, bundle):
    with existing_directory(source) as original, existing_directory(
        bundle.parent, reject_mount=False, exclude=(identity(original),)
    ) as parent, directory_at(parent, bundle.name, create=True) as snapshot:
        names = inventory(original)
        initial = {name: fingerprint(os.stat(name, dir_fd=original, follow_symlinks=False)) for name in names}
        with directory_at(snapshot, QUEUE, create=True) as saved:
            artifacts = {name: transfer(original, saved, name) for name in names}
            check_pair(artifacts)
            if initial != {
                name: fingerprint(os.stat(name, dir_fd=original, follow_symlinks=False))
                for name in inventory(original)
            }:
                raise ValueError("queue changed during capture")
        write_record(snapshot, MANIFEST, {
            "version": 1, "rollback_journal": JOURNAL in artifacts, "artifacts": artifacts,
        })
    return {"captured_artifacts": len(artifacts)}


def unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("bundle manifest contains duplicate keys")
    return result


def read_manifest(bundle):
    with open_owned(bundle, MANIFEST) as (stream, _):
        manifest = json.load(stream, object_pairs_hook=unique_keys)
    if (not isinstance(manifest, dict) or set(manifest) != {"version", "rollback_journal", "artifacts"}
            or type(manifest["version"]) is not int or manifest["version"] != 1
            or type(manifest["rollback_journal"]) is not bool or not isinstance(manifest["artifacts"], dict)):
        raise ValueError("invalid queue bundle manifest")
    artifacts = manifest["artifacts"]
    for name, item in artifacts.items():
        if "/" in name or "\0" in name or not owned(name) or not isinstance(item, dict) or (
            set(item) != {"size", "mtime_ns", "sha256"} or type(item["size"]) is not int
            or item["size"] < 0 or type(item["mtime_ns"]) is not int
            or not isinstance(item["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", item["sha256"])
        ):
            raise ValueError("invalid queue artifact in manifest")
    if manifest["rollback_journal"] != (JOURNAL in artifacts):
        raise ValueError("manifest rollback-journal inventory disagrees")
    check_pair(artifacts)
    return artifacts


def verify_database(directory, artifacts):
    if DB not in artifacts or artifacts[DB]["size"] == 0:
        return None
    # Recover only the verified disposable database, never the bundle.
    with closing(sqlite3.connect(
        Path(f"/proc/self/fd/{directory}/{DB}").as_uri() + "?mode=rw", uri=True, timeout=5,
    )) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("restored queue failed SQLite integrity check")
        if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise ValueError("restored queue failed SQLite foreign key check")
        version = queue._recovery.cutover_status(db, queue._native)["schema_version"]
        if version < queue._recovery.SCHEMA_VERSION:
            verify_legacy_schema(db, version)
    with open_owned(directory, DB) as (stream, _):
        os.fsync(stream.fileno())
    return version


def verify_legacy_schema(db, version):
    """Compare with the queue's actual legacy or projected table definitions."""
    with closing(sqlite3.connect(":memory:")) as expected:
        if version == 4:
            queue._write_current_schema(expected)
        else:
            expected.executescript(queue._SCHEMA)
            if version == 1:
                expected.execute("CREATE TABLE legacy_imports (path TEXT, content_sha256 TEXT, "
                                 "source_mtime_ns INTEGER, imported_at REAL)")
            elif version >= 2:
                expected.execute(queue._legacy._RECEIPTS)
            if version == 3:
                queue._legs.upgrade(expected)
        actual_tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table, in expected.execute("SELECT name FROM sqlite_master WHERE type='table'"):
            fields = "SELECT name FROM pragma_table_info(?)"
            required = set(expected.execute(fields, (table,)))
            if table not in actual_tables or not required <= set(db.execute(fields, (table,))):
                raise ValueError(f"restored database lacks required queue columns: {table}")


def restore(bundle, destination):
    with existing_directory(bundle) as snapshot, directory_at(snapshot, QUEUE) as saved:
        artifacts = read_manifest(snapshot)
        if set(os.listdir(saved)) != artifacts.keys():
            raise ValueError("bundle file inventory does not match its manifest")
        with (
            existing_directory(destination.parent, reject_mount=False,
                               exclude=(identity(snapshot), identity(saved))) as parent,
            directory_at(parent, destination.name, create=True) as rehearsal,
        ):
            with directory_at(rehearsal, QUEUE, create=True) as copied:
                for name, expected in sorted(artifacts.items()):
                    if transfer(saved, copied, name) != expected:
                        raise ValueError(f"bundle artifact does not match manifest: {name!r}")
                version = verify_database(copied, artifacts)
            result = {"restored_artifacts": len(artifacts), "schema_version": version}
            write_record(rehearsal, VERIFIED, result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("verb", choices=("capture", "restore"))
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    if not args.destination.is_absolute() or args.destination == Path("/") or ".." in args.destination.parts:
        parser.error("destination must be a new absolute path without parent traversal")
    try:
        operation = capture if args.verb == "capture" else restore
        print(json.dumps(operation(args.source, args.destination), sort_keys=True))
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
        print(f"queue rehearsal refused: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
