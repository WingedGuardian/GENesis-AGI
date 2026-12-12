#!/usr/bin/env python3
"""Capture a quiesced code-intel queue and rehearse recovery in a new directory."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import closing, contextmanager, suppress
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
CUTOVER_CHECK = "cutover-check"
INIT_LOCK = ".queue-db-init.lock"
READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
CREATE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
JOURNAL_MAGIC = b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7"
PENDING_BYTE = 0x40000000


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


@contextmanager
def initialization_lock(directory):
    """Hold the queue's own initialization lock, as index_marker._initialization_lock does."""
    fd = os.open(INIT_LOCK, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC,
                 0o666, dir_fd=directory)
    try:
        deadline = time.monotonic() + queue.OUTCOME_LOCK_WAIT_S
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                if time.monotonic() >= deadline:
                    raise queue._legacy.QueueBusy("index-request database initialization busy") from exc
                time.sleep(0.01)
        yield
    finally:
        os.close(fd)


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
    if JOURNAL in artifacts and DB not in artifacts:
        raise ValueError("rollback journal has no matching database")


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
    with existing_directory(source) as original:
        names = inventory(original)
        replayed = JOURNAL in names and DB in names and hot_journal(
            original, not os.stat(DB, dir_fd=original, follow_symlinks=False).st_size)
        with existing_directory(
            bundle.parent, reject_mount=False, exclude=(identity(original),)
        ) as parent:
            # Replay only once the bundle path is known good, so a bad path
            # never leaves the live queue changed behind a failed capture.
            if replayed:
                if bundle.name in os.listdir(parent):
                    raise FileExistsError(f"bundle already exists: {bundle}")
                replay_live_journal(original)
            with directory_at(parent, bundle.name, create=True) as snapshot:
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
                    if JOURNAL in artifacts and hot_journal(saved, not artifacts[DB]["size"]):
                        raise ValueError("queue still holds a rollback journal after SQLite replay; "
                                         "a writer recreated it or replay could not remove it")
                write_record(snapshot, MANIFEST, {
                    "version": 1, "rollback_journal": JOURNAL in artifacts, "artifacts": artifacts,
                })
    return {"captured_artifacts": len(artifacts), "replayed_journal": replayed}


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


def empty_initialization_journal(directory):
    """Recognize the cold, header-only journal of an empty initialization."""
    with open_owned(directory, JOURNAL) as (stream, info):
        if not 512 <= info.st_size <= 65536:
            return False
        header = stream.read(info.st_size)
    sector, page = (int.from_bytes(header[offset:offset + 4], "big") for offset in (20, 24))
    return (len(header) == sector and sector == info.st_size
            and 512 <= page <= 65536 and all((size & (size - 1)) == 0 for size in (sector, page))
            and not any(header[:12]) and not any(header[16:20]) and not any(header[28:]))


def hot_journal(directory, empty):
    """Any journal except the cold header of an empty initialization."""
    return not (empty and empty_initialization_journal(directory))


def journal_damage(directory):
    """Name damage that SQLite would replay silently, or return None.

    A best-effort alarm, not a proof of a complete rollback. SQLite ends
    playback without an error at a missing or mismatched page record, and skips
    a record naming a page past the database's original size, restoring only
    part of the transaction. Under synchronous=FULL each segment is fsynced
    before the pages it covers are written, so a live journal is not expected
    to be torn. Checked: the header, each segment's declared record count
    against the bytes present, each record's checksum, and each page number
    against the original size and the pending-byte page. Not detectable from
    the bytes: a cut exactly at a segment boundary, a segment whose count reads
    zero (SQLite treats that as no pages to roll back), a page number that is
    in range but wrong (the checksum covers only the page body), and a journal
    emptied or zeroed after its pages were written, which reads as cold.
    """
    with open_owned(directory, JOURNAL) as (stream, info):
        verify_artifact_shape(JOURNAL, stream, info.st_size)
        data = stream.read()
    if data[:8] != JOURNAL_MAGIC:
        # Cold: before its first sync SQLite zeroes the magic and the record
        # count together. Any other header is damage SQLite would still treat
        # as hot and then discard, keeping half-written pages.
        return "invalid journal header" if any(data[:12]) else None
    sector, page = (int.from_bytes(data[offset:offset + 4], "big") for offset in (20, 24))
    if not all(512 <= size <= 65536 and size & (size - 1) == 0 for size in (sector, page)):
        return "invalid journal header"
    if len(data) < sector:
        return "journal header sector is truncated"
    original, pending = int.from_bytes(data[16:20], "big"), PENDING_BYTE // page + 1
    offset = 0
    while offset + sector <= len(data) and data[offset:offset + 8] == JOURNAL_MAGIC:
        count, seed = (int.from_bytes(data[offset + field:offset + field + 4], "big") for field in (8, 12))
        offset += sector
        if count == 0xFFFFFFFF:  # "All records to the end of the file."
            count = (len(data) - offset) // (page + 8)
        if offset + count * (page + 8) > len(data):
            return "a segment declares more page records than the journal holds"
        for _ in range(count):
            number = int.from_bytes(data[offset:offset + 4], "big")
            body = data[offset + 4:offset + 4 + page]
            checksum = (seed + sum(body[index] for index in range(page - 200, 0, -200))) & 0xFFFFFFFF
            if not number or checksum != int.from_bytes(data[offset + 4 + page:offset + 8 + page], "big"):
                return "a page record fails its checksum"
            if number > original or number == pending:
                return "a page record names a page outside the original database"
            offset += page + 8
        offset = -(-offset // sector) * sector
    return None


def replay_live_journal(directory):
    """Let SQLite settle the live queue's journal, as the indexer's next open would.

    The queue's own connection keeps SQLite's file locks, so a hot journal is
    rolled back only while no writer holds a transaction, and a busy queue
    refuses. A cold journal from a crash before its first sync survives an
    open; the queue's next write commit removes it, so commit one unchanged
    header write here.

    Under the queue's initialization lock, the queue's own ownership checks
    run before SQLite opens anything: each file is an ordinary single-link
    file on the queue's mount (as transfer requires) and a non-empty database
    has a rollback-journal header (as rollback_queue_present requires). So
    replay refuses a link to a file outside the queue that exists when
    capture runs. SQLite reopens the files by path, so a link or a path
    swapped in after these checks is not caught; capture relies on the queue
    being quiesced for that. Then the database opens as _connect_existing
    opens it.
    """
    with initialization_lock(directory):
        for name in (DB, JOURNAL):
            with open_owned(directory, name) as (stream, info):
                verify_artifact_shape(name, stream, info.st_size)
        damage = journal_damage(directory)
        if damage:
            raise ValueError(f"live queue rollback journal is damaged ({damage}); "
                             "SQLite would replay it partially, so nothing was captured")
        settle_live_journal(directory)


def settle_live_journal(directory):
    with closing(queue._configured_connection(
        Path(f"/proc/self/fd/{directory}/{DB}").as_uri() + "?mode=rw", queue.OUTCOME_LOCK_WAIT_S, uri=True,
    )) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        try:
            # The first read replays a hot journal or removes one beside an empty database.
            checks = [tuple(row) for row in db.execute("PRAGMA integrity_check")]
            if checks == [("ok",)] and db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                checks = [("foreign key check failed",)]
        except sqlite3.OperationalError:
            raise
        except sqlite3.DatabaseError as error:
            checks = [(str(error),)]
        if checks != [("ok",)]:
            raise ValueError("live queue failed SQLite integrity after replaying its rollback journal "
                             f"({checks[0][0]}); nothing was captured")
        if JOURNAL in os.listdir(directory):
            with queue._transaction(db):
                version = int(db.execute("PRAGMA user_version").fetchone()[0])
                db.execute(f"PRAGMA user_version = {version}")


def verify_database(directory, artifacts):
    empty = DB not in artifacts or artifacts[DB]["size"] == 0
    if JOURNAL in artifacts and hot_journal(directory, empty):
        # A matching digest verifies the copy. It cannot prove every rollback
        # segment was present when the journal was captured. Capture replays
        # the live journal first, so only an older or altered bundle has one.
        raise ValueError("bundle holds a rollback journal; capture the queue again so SQLite replays it first")
    if empty:
        return None
    # Check the clean disposable database in read-only mode.
    with closing(sqlite3.connect(
        Path(f"/proc/self/fd/{directory}/{DB}").as_uri() + "?mode=ro", uri=True, timeout=5,
    )) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("restored queue failed SQLite integrity check")
        if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise ValueError("restored queue failed SQLite foreign key check")
        return queue._recovery.cutover_status(db, queue._native)["schema_version"]


def run_production(home, command):
    result = subprocess.run([sys.executable, queue.__file__, command], capture_output=True, text=True,
                            env=dict(os.environ, GENESIS_HOME=str(home)))
    if result.returncode:
        detail = (result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}").splitlines()[-1]
        raise ValueError(f"production {command} refused the restored queue: {detail}")
    return result.stdout


def verify_cutover(rehearsal, copied, artifacts, home):
    """Run the production strict cutover and readiness check on a second throwaway copy.

    The rehearsal stays byte-preserved. A schema or data check rebuilt here
    would miss whatever the production path rejects, so certification is the
    production commands' own exit status.
    """
    try:
        with (
            directory_at(rehearsal, CUTOVER_CHECK, create=True) as check,
            directory_at(check, QUEUE, create=True) as target,
        ):
            for name in sorted(artifacts):
                transfer(copied, target, name)
        state = json.loads(run_production(home, "strict-cutover"))["state"]
        run_production(home, "automatic-ready")
        return state
    finally:
        with suppress(FileNotFoundError):
            shutil.rmtree(CUTOVER_CHECK, dir_fd=rehearsal)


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
                cutover = verify_cutover(rehearsal, copied, artifacts, destination / CUTOVER_CHECK)
            result = {"restored_artifacts": len(artifacts), "schema_version": version, "strict_cutover": cutover}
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
