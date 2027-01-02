"""SQLite integrity verification and durable database quarantine.

The quarantine marker deliberately lives outside SQLite: a damaged database
cannot be trusted to persist its own failure state. Markers are bound to a
database inode, so an atomic restore naturally makes an old quarantine stale.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import logging
import os
import sqlite3
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote_from_bytes

from genesis.env import genesis_home
from genesis.util.resolve import resolve_refusing_loops

logger = logging.getLogger(__name__)

QUARANTINE_FILENAME = "db_quarantine.json"
# When a whole-database check last passed, by any caller (the boot, the
# deferred background check, backup.sh, restore.sh, the weekly job).
LAST_OK_FILENAME = "db_integrity_last_ok.json"
_MAX_DETAIL = 2_000
# Startup progress (#5988): SQLite calls the handler every N virtual-machine
# instructions; the report reaches the caller at most once per interval.
_PROGRESS_EVERY_N = 1000
_PROGRESS_INTERVAL_S = 10.0
# The two whole-database checks a stable-identity scan may run. The pragma is
# looked up in this fixed set, never formatted from caller text.
_PRAGMAS = frozenset({"quick_check", "integrity_check"})
# The weekly full check gives up after this long (spec #3857 AM-2: the measured
# scan took 623 s; 30 minutes keeps a long reader from growing the write log
# past its 100 MB warning). Read at call time, so a test can lower it.
WEEKLY_MAX_SECONDS = 1800.0

ProgressFn = Callable[[int], None]


class DatabaseIntegrityError(sqlite3.DatabaseError):
    """Raised when a database is corrupt or cannot be verified safely."""


class DatabaseCorruptUnmarkedError(DatabaseIntegrityError):
    """Stable proof of corruption whose quarantine marker could not be written.

    The database is corrupt, but nothing durable says so: a caller that would
    act on the marker (the contain step) must act on this instead.
    """


@dataclass(frozen=True)
class IntegrityResult:
    healthy: bool
    detail: str
    missing: bool = False
    checked_fingerprint: dict[str, int | str] | None = None
    # Why integrity_check gave up before a verdict: "shutdown" or "deadline".
    stopped_by: str | None = None


def ro_uri(db_path: str | Path) -> str:
    """A SQLite ``mode=ro`` URI for *db_path*, with the path percent-quoted.

    Quoting is load-bearing: an unquoted ``?`` or ``#`` in the path would be
    read as the start of the URI query or fragment, so SQLite would open a
    DIFFERENT file than the one named. Pass the result with ``uri=True``.
    The path is quoted as its filesystem bytes, so a non-UTF-8 name (held as
    surrogate escapes) is spelled exactly rather than raising.
    """
    return f"file:{quote_from_bytes(os.fsencode(Path(db_path).resolve()), safe='/')}?mode=ro"


def quarantine_path() -> Path:
    return genesis_home() / QUARANTINE_FILENAME


def last_ok_path() -> Path:
    return genesis_home() / LAST_OK_FILENAME


def mark_last_ok(db_path: str | Path, *, source: str) -> None:
    """Record that a whole-database check of *db_path* just passed. Best-effort:
    a failed write is logged and never fails the check that passed."""
    try:
        from genesis.util.atomic import atomic_write_text

        atomic_write_text(
            last_ok_path(),
            json.dumps({
                "at": datetime.now(UTC).isoformat(),
                "source": source,
                "db_path": str(Path(db_path).resolve()),
            }),
        )
    except Exception:
        logger.warning("Could not record the passing integrity check", exc_info=True)


@contextlib.contextmanager
def _quarantine_mutation_lock() -> Iterator[None]:
    """Serialize marker compare-and-mutate operations across processes."""
    lock_path = quarantine_path().with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _fingerprint(path: Path) -> dict[str, int | str]:
    stat = path.stat()
    return {
        "db_path": str(path.resolve()),
        "st_dev": stat.st_dev,
        "st_ino": stat.st_ino,
    }


def _read_marker() -> dict[str, object] | None:
    marker = quarantine_path()
    try:
        # Read it rather than test exists(): from Python 3.14 that answers False
        # when the directory cannot be searched, which would admit a quarantined
        # database.
        payload = json.loads(marker.read_text())
        if isinstance(payload, dict):
            return payload
        logger.error("DB quarantine marker is not a JSON object: %s", marker)
        return {"_malformed": True}
    except (FileNotFoundError, NotADirectoryError):
        return None
    except (OSError, json.JSONDecodeError):
        logger.error("DB quarantine marker unreadable: %s", marker, exc_info=True)
        return {"_malformed": True}


def database_is_quarantined(path: str | Path) -> bool:
    """Return whether *path* matches the durable quarantine marker.

    An unreadable marker fails closed. A missing database remains quarantined
    when the marker names its path, preventing an accidental empty replacement
    from silently clearing the stop condition.
    """
    db_path = Path(path)
    marker = _read_marker()
    if marker is None:
        return False
    if marker.get("_malformed"):
        return True
    if marker.get("db_path") != str(resolve_refusing_loops(db_path)):
        return False
    try:
        current = _fingerprint(db_path)
    except FileNotFoundError:
        return True
    return marker.get("st_dev") == current["st_dev"] and marker.get("st_ino") == current["st_ino"]


def assert_not_quarantined(path: str | Path) -> None:
    if database_is_quarantined(path):
        raise DatabaseIntegrityError(
            f"database quarantined; inspect {quarantine_path()} before reopening"
        )


def _write_quarantine(
    path: Path,
    *,
    source: str,
    detail: str,
    expected_fingerprint: dict[str, int | str] | None = None,
) -> bool:
    """Publish a marker only if it still describes the checked database."""
    marker = quarantine_path()
    marker.parent.mkdir(parents=True, exist_ok=True)
    with _quarantine_mutation_lock():
        try:
            current_fingerprint = _fingerprint(path)
        except FileNotFoundError:
            current_fingerprint = None
        if expected_fingerprint is not None and current_fingerprint != expected_fingerprint:
            logger.error(
                "Refusing to quarantine %s: identity changed after integrity check",
                path,
            )
            return False

        payload: dict[str, object] = {
            "detected_at": datetime.now(UTC).isoformat(),
            "source": source,
            "detail": detail[:_MAX_DETAIL],
        }
        if current_fingerprint is not None:
            payload.update(current_fingerprint)
        else:
            payload["db_path"] = str(path.resolve())

        fd, tmp_name = tempfile.mkstemp(dir=marker.parent, suffix=".tmp")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w") as handle:
                json.dump(payload, handle, indent=2, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, marker)
            with contextlib.suppress(OSError):
                dir_fd = os.open(marker.parent, os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
            raise
    return True


def quarantine_database(path: str | Path, *, source: str, detail: str) -> None:
    """Durably prevent a database from being opened until it is replaced."""
    _write_quarantine(Path(path), source=source, detail=detail)


def _clear_quarantine_for(path: Path) -> None:
    with _quarantine_mutation_lock():
        marker_path = quarantine_path()
        marker = _read_marker()
        if (
            marker is None
            or marker.get("_malformed")
            or marker.get("db_path") != str(path.resolve())
        ):
            return
        try:
            current = _fingerprint(path)
        except FileNotFoundError:
            return
        # A healthy result on the same inode is weaker evidence than the failure
        # that established quarantine. Only a verified replacement clears it.
        if marker.get("st_dev") == current["st_dev"] and marker.get("st_ino") == current["st_ino"]:
            return
        with contextlib.suppress(FileNotFoundError):
            marker_path.unlink()


def _progress_handler(progress: ProgressFn, stop: threading.Event | None) -> Callable[[], int]:
    """A SQLite progress handler that reports *progress* and can never fail the check.

    It always returns 0 (non-zero would abort the statement), swallows any error
    from *progress* (logged once), reports at most once per interval, and stops
    reporting once *stop* is set: the caller sets it when it gives up on the
    check, whose thread may still be running.
    """
    state = {"calls": 0, "last": float("-inf"), "failed": False}

    def handler() -> int:
        try:
            state["calls"] += 1
            if stop is not None and stop.is_set():
                return 0
            now = time.monotonic()
            if now - state["last"] >= _PROGRESS_INTERVAL_S:
                state["last"] = now
                progress(state["calls"])
        except Exception:
            if not state["failed"]:
                state["failed"] = True
                logger.warning("Startup progress report failed; the check continues", exc_info=True)
        return 0

    return handler


def _stopping_handler(
    stop: threading.Event, deadline: float, fired: dict[str, str],
) -> Callable[[], int]:
    """A SQLite progress handler that abandons the statement once *stop* is set or
    the monotonic *deadline* has passed (a non-zero return interrupts it).

    It records why in *fired*, so the caller reports a stop rather than the
    interrupt error SQLite raises. The startup check's ``_progress_handler`` never
    aborts; this one is for the weekly check only.
    """

    def handler() -> int:
        if stop.is_set():
            fired.setdefault("reason", "shutdown")
            return 1
        if time.monotonic() >= deadline:
            fired.setdefault("reason", "deadline")
            return 1
        return 0

    return handler


def _check_stable_identity(
    db_path: Path,
    handler: Callable[[], int] | None = None,
    pragma: str = "quick_check",
) -> IntegrityResult | None:
    """Run *pragma* on one inode identity, or return ``None`` when it changed mid-check."""
    if pragma not in _PRAGMAS:
        raise ValueError(f"not a whole-database check: {pragma!r}")
    try:
        before = _fingerprint(db_path)
    except FileNotFoundError:
        return None
    uri = ro_uri(db_path)
    error_proves_corruption = False
    try:
        with sqlite3.connect(uri, uri=True) as conn:
            if handler is not None:
                conn.set_progress_handler(handler, _PROGRESS_EVERY_N)
            rows = conn.execute(f"PRAGMA {pragma}").fetchall()
        error = None
    except sqlite3.Error as exc:
        rows = []
        error_name = getattr(exc, "sqlite_errorname", exc.__class__.__name__)
        error = f"{pragma} could not complete ({error_name}): {exc}"
        error_code = getattr(exc, "sqlite_errorcode", None)
        # SQLite extended result codes retain their primary category in the
        # low 8 bits. Only explicit database-format corruption is evidence for
        # quarantine; BUSY/LOCKED, I/O, permissions, and open failures are
        # operationally indeterminate and must fail the caller without claiming
        # the stable inode itself is corrupt.
        error_proves_corruption = isinstance(error_code, int) and (error_code & 0xFF) in {
            sqlite3.SQLITE_CORRUPT,
            sqlite3.SQLITE_NOTADB,
        }
    try:
        after = _fingerprint(db_path)
    except FileNotFoundError:
        return None
    if before != after:
        return None
    if error is not None:
        return IntegrityResult(
            False,
            error,
            checked_fingerprint=after if error_proves_corruption else None,
        )
    values = [str(row[0]) for row in rows]
    if values == ["ok"]:
        return IntegrityResult(True, "ok", checked_fingerprint=after)
    if not values:
        # A full check that returns nothing is reported, as the weekly job always
        # has (spec #3857 AM-2); the startup quick_check treats it as indeterminate.
        return IntegrityResult(
            False,
            f"{pragma} returned no rows",
            checked_fingerprint=after if pragma == "integrity_check" else None,
        )
    detail = "\n".join(values)
    return IntegrityResult(False, detail, checked_fingerprint=after)


def quick_check(
    path: str | Path,
    *,
    progress: ProgressFn | None = None,
    stop: threading.Event | None = None,
) -> IntegrityResult:
    """Run a WAL-aware, read-only ``PRAGMA quick_check`` on a stable inode.

    *progress*, when given, receives a running step count while SQLite works
    (opt-in: only the server's startup check passes it).
    """
    db_path = Path(path)
    if not db_path.exists():
        return IntegrityResult(True, "database does not exist yet", missing=True)
    handler = _progress_handler(progress, stop) if progress is not None else None
    for _attempt in range(3):
        result = _check_stable_identity(db_path, handler)
        if result is not None:
            return result
    return IntegrityResult(
        False,
        "database identity changed repeatedly during quick_check; integrity is indeterminate",
    )


def _stopped_after(max_seconds: float) -> str:
    return f"stopped after {max_seconds / 60:g} min"


def integrity_check(
    path: str | Path,
    *,
    stop: threading.Event,
    max_seconds: float | None = None,
) -> IntegrityResult:
    """Run a WAL-aware, read-only ``PRAGMA integrity_check`` on a stable inode.

    The weekly full check (#6191): it reads the file on its own read-only
    connection, so it never holds the server's shared connection. Setting *stop*
    (the server is shutting down) or passing *max_seconds* (default
    ``WEEKLY_MAX_SECONDS``) abandons the scan; either is reported without a
    fingerprint, so it is never evidence of corruption. A result with a
    fingerprint (problem rows, no rows, or an error that proves corruption) is a
    checked verdict. It never quarantines and never writes a marker.
    """
    db_path = Path(path)
    if not db_path.exists():
        return IntegrityResult(True, "database does not exist yet", missing=True)
    limit = WEEKLY_MAX_SECONDS if max_seconds is None else max_seconds
    fired: dict[str, str] = {}
    handler = _stopping_handler(stop, time.monotonic() + limit, fired)
    for _attempt in range(3):
        if stop.is_set():
            fired.setdefault("reason", "shutdown")
        if not fired:
            result = _check_stable_identity(db_path, handler, "integrity_check")
        if fired:
            if fired["reason"] == "shutdown":
                return IntegrityResult(
                    False, "integrity_check interrupted (shutdown)", stopped_by="shutdown"
                )
            return IntegrityResult(False, _stopped_after(limit), stopped_by="deadline")
        if result is not None:
            return result
    return IntegrityResult(
        False,
        "database identity changed repeatedly during integrity_check; integrity is indeterminate",
    )


def require_healthy_database(
    path: str | Path,
    *,
    source: str,
    quarantine_on_failure: bool = True,
    progress: ProgressFn | None = None,
    stop: threading.Event | None = None,
    expected_identity: tuple[int, int] | None = None,
) -> IntegrityResult:
    """Verify *path*, quarantining a stable non-healthy result.

    *expected_identity* ``(st_dev, st_ino)`` names the file the caller means
    (the deferred background check passes the file the server opened). A
    missing file, or a check of a file with another identity, then raises
    before anything is cleared, recorded or quarantined."""
    db_path = Path(path)
    assert_not_quarantined(db_path)
    if progress is None:
        result = quick_check(db_path)
    else:
        result = quick_check(db_path, progress=progress, stop=stop)
    if expected_identity is not None:
        _require_identity(db_path, result, expected_identity)
    if result.healthy:
        if not result.missing:
            _clear_quarantine_for(db_path)
            mark_last_ok(db_path, source=source)
        return result
    if quarantine_on_failure and result.checked_fingerprint is not None:
        try:
            # False (the identity changed after the check) stays indeterminate.
            _write_quarantine(
                db_path,
                source=source,
                detail=result.detail,
                expected_fingerprint=result.checked_fingerprint,
            )
        except OSError as exc:
            logger.error(
                "Corruption proven but the quarantine marker could not be written: %s",
                db_path,
                exc_info=True,
            )
            raise DatabaseCorruptUnmarkedError(result.detail) from exc
    raise DatabaseIntegrityError(result.detail)


def _require_identity(
    db_path: Path, result: IntegrityResult, expected: tuple[int, int],
) -> None:
    want = f"{expected[0]}:{expected[1]}"
    if result.missing:
        raise DatabaseIntegrityError(
            f"{db_path} does not exist; the file expected there is {want}"
        )
    seen = result.checked_fingerprint
    if seen is not None and (seen["st_dev"], seen["st_ino"]) != expected:
        raise DatabaseIntegrityError(
            f"{db_path} is not the file expected ({want}), but "
            f"{seen['st_dev']}:{seen['st_ino']}; no verdict on it is recorded"
        )


def _identity_arg(value: str) -> tuple[int, int]:
    dev, sep, ino = value.partition(":")
    if not (sep and dev.isdigit() and ino.isdigit()):
        raise argparse.ArgumentTypeError(f"not <st_dev>:<st_ino>: {value!r}")
    return int(dev), int(ino)


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify or quarantine a Genesis SQLite DB")
    subparsers = parser.add_subparsers(dest="command", required=True)
    check = subparsers.add_parser("check")
    check.add_argument("path")
    check.add_argument("--source", default="cli")
    check.add_argument("--quarantine-on-failure", action="store_true")
    check.add_argument("--expect-identity", type=_identity_arg, default=None)
    mark = subparsers.add_parser("mark")
    mark.add_argument("path")
    mark.add_argument("--source", required=True)
    mark.add_argument("--detail", required=True)
    args = parser.parse_args(argv)

    if args.command == "mark":
        quarantine_database(args.path, source=args.source, detail=args.detail)
        print("quarantined")
        return 0

    try:
        result = require_healthy_database(
            args.path,
            source=args.source,
            quarantine_on_failure=args.quarantine_on_failure,
            expected_identity=args.expect_identity,
        )
    except DatabaseCorruptUnmarkedError as exc:
        print(f"CORRUPT-UNMARKED: {exc}")
        return 3
    except DatabaseIntegrityError as exc:
        print(f"UNHEALTHY: {exc}")
        return 2
    print("NEW" if result.missing else "OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
