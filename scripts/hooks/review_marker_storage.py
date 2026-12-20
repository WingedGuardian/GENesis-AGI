"""Shared review marker key and post-commit retirement for one worktree."""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path
from tempfile import NamedTemporaryFile


def worktree_key(root: str) -> str:
    """Key an already resolved worktree root using the existing marker format."""
    return hashlib.sha256(root.encode()).hexdigest()[:12]


def _retire_committed_worktree_marker() -> None:
    # Git runs post-commit from the worktree root. Require both Git and the
    # marker writer's path normalization to agree with that directory.
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"], check=True, capture_output=True, timeout=3,
    )
    root = str(Path.cwd().resolve())
    reported = os.fsdecode(result.stdout)
    git_root = Path(reported.removesuffix("\n"))
    if (
        not git_root.is_absolute()
        or str(git_root.resolve()) != root
        or os.path.realpath(reported.strip()) != root
    ):
        raise ValueError("Git did not confirm the hook's worktree")

    store = Path.home() / ".genesis"
    marker = store / "review_markers" / f"{worktree_key(root)}.json"
    try:
        (store / "review_state.json").lstat()
    except FileNotFoundError:
        marker.unlink(missing_ok=True)
        return
    except OSError:
        # Only confirmed absence makes unlink safe against legacy fallback.
        pass

    # A valid empty marker ends legacy lookup without providing review credit.
    # Publish it atomically so readers cannot fall back during replacement.
    marker.parent.mkdir(parents=True, exist_ok=True)
    scratch = None
    try:
        with NamedTemporaryFile(mode="w", dir=marker.parent, prefix=".retire-", delete=False) as stream:
            scratch = Path(stream.name)
            stream.write("{}\n")
        scratch.replace(marker)
    finally:
        if scratch is not None:
            scratch.unlink(missing_ok=True)


if __name__ == "__main__":
    try:
        _retire_committed_worktree_marker()
    except (OSError, ValueError, subprocess.SubprocessError):
        raise SystemExit(1) from None
