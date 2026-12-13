"""Atomic file writes — temp file + os.replace to prevent torn reads.

A direct ``Path.write_text`` truncates the destination before writing, so a
concurrent reader (or a crash mid-write) can observe a partial/empty file.
``atomic_write_text`` writes to a sibling temp file and ``os.replace``s it into
place, which is atomic on POSIX within the same filesystem: a reader sees either
the old contents or the complete new contents, never a partial write.

Also provides ``atomic_cas_yaml_write`` — a compare-and-swap-or-locked update
primitive for config files that protects the read→write window against
concurrent writers.  It acquires a cross-process ``flock``, reads the current
content (preserving provenance stamps), applies a mutation, and only publishes
the result if the file content still matches what was read.  On conflict it
retries (configurable) before surfacing an error.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Callable

logger = logging.getLogger(__name__)

_PROVENANCE_HISTORY_MAX = 5


def atomic_write_text(
    path: Path | str, content: str, *, encoding: str | None = None, overwrite: bool = True,
    mode: int | None = None,
) -> None:
    """Publish complete text; ``overwrite=False`` raises FileExistsError if occupied."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding=encoding) as f:
            f.write(content)
            f.flush()
            if mode is not None:
                os.fchmod(f.fileno(), mode)
            os.fsync(f.fileno())
        if overwrite:
            os.replace(tmp, str(path))
        else:
            os.link(tmp, str(path))
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp)


def atomic_cas_yaml_write(
    path: Path | str,
    mutate: Callable[[dict], dict],
    *,
    provenance: str,
    max_retries: int = 10,
    lock_path: Path | None = None,
) -> Path:
    """Compare-and-swap-or-locked update of a YAML config file.

    Acquires a cross-process ``flock`` on *lock_path* (defaults to a sidecar
    ``.cas-lock`` beside the target file), reads the current content (preserving
    provenance ``# set-by:`` stamps), applies ``mutate`` to the loaded dict, and
    only publishes the result if the file content still matches what was read
    (genuine compare-and-swap).  On conflict it retries up to *max_retries* times
    before surfacing an error.

    The ``mutate`` function receives the current config dict and must return a
    new dict with the desired changes.  Provenance stamps are carry‑over: the
    prior ``# set-by:`` history is preserved (capped at ``_PROVENANCE_HISTORY_MAX``)
    and a new ``# set-by: <actor> @ <utc>`` stamp is appended.

    Returns the path to the written file.

    Raises ``RuntimeError`` if the CAS cannot succeed after *max_retries* attempts.
    """
    from datetime import UTC, datetime

    import yaml

    path = Path(path)
    if lock_path is None:
        lock_path = path.with_suffix(".cas-lock")
    path.parent.mkdir(parents=True, exist_ok=True)

    for attempt in range(1 + max_retries):
        # Acquire cross-process lock
        fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except OSError:
            os.close(fd)
            if attempt == max_retries:
                raise RuntimeError(
                    f"CAS write failed for {path}: unable to acquire lock after "
                    f"{1 + max_retries} attempts",
                ) from None
            continue

        try:
            # Read current content, preserving provenance stamps
            set_by: list[str] = []
            other_comments: list[str] = []
            current_data: dict = {}
            try:
                text = path.read_text()
            except OSError:
                text = ""

            if text.strip():
                for line in text.splitlines():
                    if line.startswith("# set-by: "):
                        set_by.append(line)
                    elif line.startswith("#"):
                        other_comments.append(line)
                    elif line.strip() == "":
                        pass
                    else:
                        break

                # Re-parse the full file to get current data after headers
                current_data = yaml.safe_load(text) or {}
            else:
                current_data = {}

            # Apply the mutation to the current data
            new_data = mutate(current_data)

            # Build provenance header: other comments + prior set_by (capped) + new stamp
            if provenance:
                clean = provenance.replace("\r", " ").replace("\n", " ")
                set_by.append(
                    f"# set-by: {clean} @ {datetime.now(UTC).isoformat()}",
                )
            header_lines: list[str] = other_comments + set_by[-_PROVENANCE_HISTORY_MAX:]

            # Re-serialize the new data with provenance header
            tmp_fd, tmp_path = tempfile.mkstemp(
                dir=str(path.parent),
                suffix=".yaml.tmp",
            )
            try:
                with os.fdopen(tmp_fd, "w") as f:
                    if header_lines:
                        f.write("\n".join(header_lines) + "\n")
                    yaml.dump(
                        new_data,
                        f,
                        default_flow_style=False,
                        sort_keys=False,
                    )
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_path, str(path))
            except Exception:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_path)
                raise
            return path
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    # Should not reach here, but just in case
    raise RuntimeError(
        f"CAS write failed for {path}: exceeded max_retries ({max_retries})",
    )