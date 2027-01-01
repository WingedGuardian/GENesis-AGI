"""Spool for ``update_history`` rows the database was too busy to take (#6234).

``scripts/update.sh`` records each run as one ``update_history`` row, right after
it restarts genesis-server. The restarted server can hold SQLite's write lock
for a minute or more (a write transaction stays open while reads queued ahead
of its COMMIT on the shared connection finish), and a single short attempt then
lost the row, so deploy health measured from the previous update.

:func:`record` writes the row to ``<database dir>/update_history_spool/<id>.json``
FIRST, then inserts it, retrying until a deadline, and deletes the file once the
row is in. A row still in the spool is written by :func:`drain` (the server's
awareness tick, through its own connection) or :func:`drain_sync` (update.sh's
next start). A file that cannot be read, or whose row the table refuses, is set
aside as ``<name>.bad`` and counted, never retried forever; deploy health
reports both kinds (:func:`counts`).

The spool sits beside the database it belongs to, so a scratch database never
spools into the live install's folder.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import sys
import time
from collections.abc import Callable
from pathlib import Path

from genesis.db.crud import update_history
from genesis.util.atomic import atomic_write_text

SPOOL_DIRNAME = "update_history_spool"
_BAD_SUFFIX = ".bad"
#: The one size bound, enforced by both write() and load(), so the drain never
#: sets aside a file the recorder wrote. It bounds what a drain reads whole on
#: the server's event loop; failure_reason is unbounded upstream (a conflict list
#: can pass 64 KiB), so the bound sits far above any recorder row. A row past it
#: is not spooled: record() inserts it directly, as when the spool cannot be written.
_MAX_FILE_BYTES = 16 * 1024 * 1024
#: update.sh's start-of-run drain is best effort (the server's tick is the
#: other drainer), so it waits only briefly for a busy database.
_DRAIN_TIMEOUT_S = 10.0
_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_REQUIRED = {
    "id",
    "old_tag",
    "new_tag",
    "old_commit",
    "new_commit",
    "status",
    "started_at",
    "completed_at",
}


def spool_dir(db_path: str | Path) -> Path:
    return Path(db_path).expanduser().parent / SPOOL_DIRNAME


def write(sdir: Path, row: dict) -> Path:
    """Write *row* atomically to ``<sdir>/<id>.json`` (mode 0600) and return the path."""
    _check(row)
    data = json.dumps(row, sort_keys=True).encode()
    if len(data) > _MAX_FILE_BYTES:
        raise ValueError(f"row is {len(data)} bytes, past the spool's {_MAX_FILE_BYTES}")
    created = not sdir.is_dir()
    sdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if created:  # the folder's own entry, so a power loss cannot drop it
        _fsync_dir(sdir.parent)
    path = sdir / f"{row['id']}.json"
    # The shared writer: a temp file it always removes, fsynced, then renamed in.
    atomic_write_text(path, data.decode(), encoding="utf-8", mode=0o600)
    _fsync_dir(sdir)
    return path


def _fsync_dir(path: Path) -> None:
    dfd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def _check(row: object) -> dict:
    if not isinstance(row, dict) or set(row) != set(update_history.ROW_COLUMNS):
        raise ValueError("not an update_history row (wrong keys)")
    # The table's own rules, no stricter: NOT NULL on these, the status CHECK
    # is the table's to enforce (a refused row is set aside by the drain).
    for key, value in row.items():
        if value is None and key not in _REQUIRED:
            continue
        if not isinstance(value, str):
            raise ValueError(f"field {key!r} is not a string")
        try:
            # SQLite stores UTF-8; a lone surrogate (an undecodable byte from the
            # environment) would make every insert of this row raise.
            value.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError(f"field {key!r} is not valid UTF-8") from exc
    if not _ID_RE.match(row["id"]):
        raise ValueError("id is not a uuid")
    return row


def load(path: Path) -> dict:
    """The row in *path*; ValueError when the file is not a valid spooled row.
    OSError (EMFILE, an I/O error, the file gone) propagates: a read that failed
    this time says nothing about the content, so the drains keep the file."""
    if path.is_symlink() or not path.is_file():
        raise ValueError("not a regular file")
    if path.stat().st_size > _MAX_FILE_BYTES:
        raise ValueError("file too large")
    data = path.read_bytes()
    try:
        row = _check(json.loads(data))
    except (RecursionError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError(f"unreadable: {exc}") from exc
    if path.name != f"{row['id']}.json":
        raise ValueError("file name does not match the row id")
    return row


def pending(sdir: Path) -> list[Path]:
    if not sdir.is_dir():
        return []
    return sorted(p for p in sdir.iterdir() if p.suffix == ".json" and not p.name.startswith("."))


#: A row waiting longer than this was not written by many drains: an update holds
#: rows only while it runs (its backup waits up to 2 h, its health window 45 min),
#: and the server drains every awareness tick. Past it, waiting is not routine.
_STUCK_S = 6 * 3600


def counts(sdir: Path) -> dict:
    """``{"waiting": n, "bad": m, "stuck": k}`` for deploy health; *stuck* counts
    rows waiting past ``_STUCK_S`` (a file no drain could read, or none ran)."""
    if not sdir.is_dir():
        return {"waiting": 0, "bad": 0, "stuck": 0}
    now = time.time()
    waiting = bad = stuck = 0
    for p in sdir.iterdir():
        if p.name.startswith("."):
            continue
        if p.name.endswith(".json"):
            waiting += 1
            with contextlib.suppress(FileNotFoundError):
                stuck += now - p.stat().st_mtime > _STUCK_S
        elif p.name.endswith(".json" + _BAD_SUFFIX):
            bad += 1
    return {"waiting": waiting, "bad": bad, "stuck": stuck}


#: A temp file older than this is a crashed write (a live one exists for
#: milliseconds), removed by the drains so they never pile up unseen.
_STALE_TMP_S = 3600


def _set_aside(path: Path) -> bool:
    """Rename *path* to ``<name>.bad``; False when another drainer already took it."""
    try:
        path.replace(path.with_name(path.name + _BAD_SUFFIX))
    except FileNotFoundError:
        return False
    return True


def _remove_stale_tmp(sdir: Path) -> None:
    now = time.time()
    for tmp in sdir.glob("*.tmp"):  # the shared writer's temps and older ".<id>.tmp" ones
        try:
            if now - tmp.stat().st_mtime > _STALE_TMP_S:
                tmp.unlink()
        except FileNotFoundError:
            pass


def drain_sync(con: sqlite3.Connection, sdir: Path) -> tuple[int, int]:
    """Write every spooled row through *con* (a connection this caller owns).

    Returns ``(written, set_aside)``. A row already in the table only loses its
    file. sqlite3.OperationalError (a busy or missing table) propagates and
    leaves the remaining files for the next drain."""
    written = bad = 0
    if sdir.is_dir():
        _remove_stale_tmp(sdir)
    for path in pending(sdir):
        try:
            row = load(path)
        except ValueError:
            bad += _set_aside(path)
            continue
        except OSError:
            continue  # not readable this time; the next drain tries again
        if not update_history.row_exists_sync(con, row["id"]):
            try:
                update_history.insert_row_sync(con, row)
                con.commit()
            except sqlite3.IntegrityError:
                con.rollback()
                # Another writer (the recorder, the other drainer) may have
                # committed it since the check: then the file is simply done.
                if not update_history.row_exists_sync(con, row["id"]):
                    bad += _set_aside(path)
                    continue
            else:
                written += 1
        path.unlink(missing_ok=True)
    return written, bad


async def drain(db, sdir: Path, *, keep: Callable[[], bool] | None = None) -> tuple[int, int]:
    """Async twin of :func:`drain_sync` for the server's shared connection.

    No rollback on a refused row: on a shared connection a rollback would also
    discard other callers' uncommitted writes. A failed INSERT has undone its
    own statement but left the implicit transaction open, holding the write
    lock every other process waits on, so it is committed at once.

    *keep*, asked after a row is in the table: True keeps its file. The server
    passes ``update_in_progress``: an update that began after the caller checked
    may have taken its database snapshot before this write, and a rollback that
    restores it would erase the row. A later drain finds the row (only the file
    goes) or, after a restore, writes it again."""
    written = bad = 0
    if sdir.is_dir():
        _remove_stale_tmp(sdir)
    for path in pending(sdir):
        try:
            row = load(path)
        except ValueError:
            bad += _set_aside(path)
            continue
        except OSError:
            continue  # not readable this time; the next drain tries again
        if not await update_history.row_exists(db, row["id"]):
            try:
                await update_history.insert_row(db, row)
                await db.commit()
            except sqlite3.IntegrityError:
                await db.commit()
                # Another writer (the recorder, update.sh's drain) may have
                # committed it since the check: then the file is simply done.
                if not await update_history.row_exists(db, row["id"]):
                    bad += _set_aside(path)
                    continue
            else:
                written += 1
        if keep is not None and keep():
            continue
        path.unlink(missing_ok=True)
    return written, bad


def _busy(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def record(
    db_path: str | Path,
    row: dict,
    *,
    attempt_s: float = 30.0,
    wait_s: float = 120.0,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    progress: Callable[[str], None] | None = None,
) -> tuple[str, Path | None]:
    """Record *row*: spool it, insert it (retrying while the database is busy,
    until *wait_s*), then delete the spool file.

    Returns ``("written", None)``, ``("no_table", None)`` (the table does not
    exist yet; the file is removed, as before the spool existed) or
    ``("spooled", path)`` with the reason on stderr. Raises only when neither
    the spool file nor the insert could be written."""
    from genesis.db.connection import connect_sqlite_rw

    try:
        path: Path | None = write(spool_dir(db_path), row)
    except (OSError, ValueError) as exc:
        print(f"could not spool the row ({exc}); inserting without a spool", file=sys.stderr)
        path = None
    deadline = monotonic() + wait_s
    while True:
        try:
            con = connect_sqlite_rw(
                db_path, timeout=max(1.0, min(attempt_s, deadline - monotonic()))
            )
            try:
                if not update_history.row_exists_sync(con, row["id"]):
                    try:
                        update_history.insert_row_sync(con, row)
                        con.commit()
                    except sqlite3.IntegrityError:
                        con.rollback()
                        # A drainer wrote it from the spool since the check.
                        if not update_history.row_exists_sync(con, row["id"]):
                            raise
            finally:
                con.close()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                if path is not None:
                    path.unlink(missing_ok=True)
                return "no_table", None
            if _busy(exc) and monotonic() < deadline:
                if progress is not None:
                    progress(
                        f"database busy, still trying ({wait_s - (deadline - monotonic()):.0f} s of {wait_s:.0f} s)"
                    )
                sleep(1.0)
                continue
            if path is None:
                raise
            print(f"update_history insert failed ({type(exc).__name__}): {exc}", file=sys.stderr)
            return "spooled", path
        except Exception as exc:
            if path is None:
                raise
            print(f"update_history insert failed ({type(exc).__name__}): {exc}", file=sys.stderr)
            return "spooled", path
        if path is not None:
            path.unlink(missing_ok=True)
        return "written", None


def _main(argv: list[str]) -> int:
    """``python -m genesis.db.update_history_spool drain <db path>``: update.sh's
    start-of-run drain. Never fails the caller: a busy database leaves the files
    for the server's next tick."""
    if len(argv) != 2 or argv[0] != "drain":
        print("usage: python -m genesis.db.update_history_spool drain <db path>", file=sys.stderr)
        return 2
    db_path = Path(argv[1])
    sdir = spool_dir(db_path)
    if not pending(sdir) or not db_path.is_file():
        return 0
    from genesis.db.connection import connect_sqlite_rw

    try:
        con = connect_sqlite_rw(db_path, timeout=_DRAIN_TIMEOUT_S)
        try:
            written, bad = drain_sync(con, sdir)
        finally:
            con.close()
    except Exception as exc:
        print(
            f"  update_history spool not drained ({type(exc).__name__}: {exc}); "
            "the server writes it on its next tick",
            file=sys.stderr,
        )
        return 0
    if written:
        print(f"  Wrote {written} update_history row(s) an earlier run had spooled")
    if bad:
        print(
            f"  Set aside {bad} unreadable update_history spool file(s) in {sdir}", file=sys.stderr
        )
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
