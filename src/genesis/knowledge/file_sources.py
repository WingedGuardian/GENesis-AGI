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


_ORIGIN_CONFLICT = "Stored source key has an unverified or different file origin."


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
        raise FileSourceError(_ORIGIN_CONFLICT)
    with path.open(encoding="ascii") as claim:
        return claim.read(expected_length + 1)


def _has_legacy_artifacts(manifest: ManifestManager, key: str) -> bool:
    from genesis.knowledge.tree_index import _INDICES_DIR

    if _present(manifest.manifest_path):
        records = json.loads(manifest.manifest_path.read_text())
        if not isinstance(records, dict):
            raise FileSourceError(_ORIGIN_CONFLICT)
        if key in records:
            return True
    if any(_present(path) for path in (
        manifest.sources_dir / f"{key}.md", _INDICES_DIR / f"{key}.json",
        _INDICES_DIR / f"{key}.tmp",
    )):
        return True
    try:
        return any(path.name.startswith(f"{key}.") for path in manifest.originals_dir.iterdir())
    except FileNotFoundError:
        return _present(manifest.originals_dir)


def check_file_origin(
    manifest: ManifestManager, source: str, origin: Path, *, reserve: bool = False, legacy_read: bool = False,
) -> None:
    """Check ownership, optionally assigning an unused key before publication.

    The claim is independent of manifest snapshots and persists after a
    tombstone. Both sides of the binding are hashed in its private token.
    """
    try:
        key = manifest.source_hash(source)
        path = manifest.root / "file-origins" / key
        binding = json.dumps([source, str(origin)], ensure_ascii=True)
        expected = "v1:" + hashlib.sha256(binding.encode("ascii")).hexdigest()
        current = _read_claim(path, len(expected))
        if current is None and (reserve or not legacy_read) and _has_legacy_artifacts(manifest, key):
            # An admitted writer may publish artifacts after the first read.
            current = _read_claim(path, len(expected))
            if current is None:
                raise FileSourceError(_ORIGIN_CONFLICT)
        if current is None and reserve:
            try:
                atomic_write_text(path, expected, encoding="ascii", overwrite=False)
            except FileExistsError:
                current = _read_claim(path, len(expected))
                if current is None:
                    raise FileSourceError(_ORIGIN_CONFLICT) from None
        if current is not None and current != expected:
            raise FileSourceError(_ORIGIN_CONFLICT)
    except (OSError, UnicodeError, json.JSONDecodeError):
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
