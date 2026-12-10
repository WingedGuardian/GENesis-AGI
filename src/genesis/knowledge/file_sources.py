"""Coordinate ownership and verified reads of local knowledge sources."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO

from genesis.util.atomic import atomic_write_text

if TYPE_CHECKING:
    from genesis.knowledge.manifest import ManifestManager


class FileSourceError(ValueError):
    """Publication cannot safely use this file origin."""


ORIGIN_CONFLICT = "Stored source key has an unverified or different file origin."
MANIFEST_UNREADABLE = "Stored file origins could not be checked: the knowledge manifest is not a readable record."


def describe_file_source_error(exc: FileSourceError, source: str) -> str:
    """The error a caller sees, naming how to proceed after an origin conflict."""
    error = str(exc)
    if error == MANIFEST_UNREADABLE:
        return error + (" File sources stay refused, so no record is overwritten, until"
                        " knowledge/manifest.json is restored from the latest backup.")
    if error != ORIGIN_CONFLICT:
        return error
    if not Path(source).is_absolute():
        # The source string is the key, so a relative name from another directory collides.
        error += " To ingest a different file under this name, pass its absolute path."
    return error + (" A record stored before file origins were tracked is bound with"
                    " `python -m genesis.knowledge.reconcile_source --source <source> --file <path> --apply`.")


def _present(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _read_claim(path: Path, expected_length: int) -> str | None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(mode):
        raise FileSourceError(ORIGIN_CONFLICT)
    with path.open(encoding="ascii") as claim:
        return claim.read(expected_length + 1)


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict:
    records = dict(pairs)
    if len(records) != len(pairs):
        raise FileSourceError("Saved provenance contains duplicate keys.")
    return records


def _manifest_records(manifest: ManifestManager, *, strict: bool = False) -> dict:
    if not _present(manifest.manifest_path):
        return {}
    records = json.loads(manifest.manifest_path.read_text(), object_pairs_hook=_unique_json_object if strict else None)
    if not isinstance(records, dict):
        raise FileSourceError(MANIFEST_UNREADABLE)
    return records


def _has_legacy_artifacts(manifest: ManifestManager, key: str) -> bool:
    from genesis.knowledge.tree_index import _INDICES_DIR

    if key in _manifest_records(manifest):
        return True
    if any(_present(path) for path in (
        manifest.sources_dir / f"{key}.md", _INDICES_DIR / f"{key}.json",
    )):
        return True
    try:
        return any(path.name.startswith(f"{key}.") for path in manifest.originals_dir.iterdir())
    except FileNotFoundError:
        return _present(manifest.originals_dir)


def _claim_token(source: str, origin: Path) -> str:
    binding = json.dumps([source, str(origin)], ensure_ascii=True)
    return "v1:" + hashlib.sha256(binding.encode("ascii")).hexdigest()


def _matching_claim(path: Path, expected: str) -> bool:
    current = _read_claim(path, len(expected))
    if current is not None and current != expected:
        raise FileSourceError(ORIGIN_CONFLICT)
    return current is not None


def _publish_claim(path: Path, expected: str) -> bool:
    try:
        atomic_write_text(path, expected, encoding="ascii", overwrite=False)
    except FileExistsError:
        if not _matching_claim(path, expected):
            raise FileSourceError(ORIGIN_CONFLICT) from None
        return False
    return True


def check_file_origin(
    manifest: ManifestManager, source: str, origin: Path, *, reserve: bool = False, legacy_read: bool = False,
) -> None:
    """Check ownership, optionally assigning an unused key before publication."""
    try:
        key = manifest.source_hash(source)
        path = manifest.root / "file-origins" / key
        expected = _claim_token(source, origin)
        if reserve:
            # A writer must not publish over a manifest it cannot read, even for a
            # key it already owns: the manifest would be rewritten from empty,
            # dropping every record.
            _manifest_records(manifest)
        if _matching_claim(path, expected):
            return
        # A key spelled as its file's own canonical path already names that file,
        # so a record stored under it before origins were tracked binds itself.
        self_named = Path(source).is_absolute() and source == str(origin) == os.path.realpath(source)
        if (reserve or not legacy_read) and not self_named and _has_legacy_artifacts(manifest, key):
            # An admitted writer may publish artifacts after the first read.
            if not _matching_claim(path, expected):
                raise FileSourceError(ORIGIN_CONFLICT)
            return
        if reserve:
            _publish_claim(path, expected)
    except json.JSONDecodeError:
        raise FileSourceError(MANIFEST_UNREADABLE) from None
    except (OSError, UnicodeError):
        raise FileSourceError("Stored file origin could not be verified.") from None


def _open_canonical_fd(root: Path, relative: Path) -> int:
    # Search permission is sufficient to open an explicitly named child.
    directory_flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
    dir_fd = os.open(root, directory_flags)
    try:
        for part in relative.parts[:-1]:
            parent_fd = dir_fd
            dir_fd = os.open(part, directory_flags, dir_fd=parent_fd)
            os.close(parent_fd)
        return os.open(relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    finally:
        os.close(dir_fd)


@contextmanager
def open_verified_file(origin: Path, *, root: Path) -> Iterator[tuple[BinaryIO, int]]:
    """Open the named canonical regular file without following a new alias."""
    relative = origin.relative_to(root)
    if not relative.parts:
        raise FileSourceError("Source origin must be a regular file.")
    try:
        fd = _open_canonical_fd(root, relative)
    except OSError as exc:
        if exc.errno not in {errno.ENOENT, errno.ENOTDIR, errno.ELOOP}:
            raise
        raise FileSourceError("Source origin is unavailable.") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or os.readlink(f"/proc/self/fd/{fd}") != str(origin):
            raise FileSourceError("Could not verify the opened source origin.")
        with os.fdopen(fd, "rb", closefd=False) as source:
            yield source, info.st_size
    finally:
        os.close(fd)
