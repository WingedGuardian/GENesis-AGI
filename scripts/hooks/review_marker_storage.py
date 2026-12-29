"""Shared review marker key and post-commit retirement for one worktree."""

from __future__ import annotations

import hashlib
import os
import signal
import subprocess
from pathlib import Path
from tempfile import NamedTemporaryFile


def worktree_key(root: str) -> str:
    """Key an already resolved worktree root using the existing marker format."""
    return hashlib.sha256(root.encode()).hexdigest()[:12]


class _RetirementDeadline(RuntimeError):
    """The installed callback exceeded its overall time limit."""


def _retirement_timed_out(_signal_number, _frame) -> None:
    raise _RetirementDeadline


def _retire_committed_worktree_marker() -> None:
    # Git runs post-commit from the worktree root. Remove only the newline
    # that terminates Git's output, keeping whitespace in the path itself.
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"], check=True, capture_output=True, timeout=3,
    )
    root = str(Path.cwd().resolve())
    git_root = Path(os.fsdecode(result.stdout.removesuffix(b"\n")))
    if not git_root.is_absolute() or str(git_root.resolve()) != root:
        raise ValueError("Git did not confirm the hook's worktree")

    store = Path.home() / ".genesis"
    marker = store / "review_markers" / f"{worktree_key(root)}.json"
    try:
        # Cancel an in-flight publication before clearing its destination.
        # A writer that already renamed its pending file is cleared below.
        marker.with_suffix(".pending").unlink(missing_ok=True)
    finally:
        # A cancellation error must not strand the previously published mark.
        _retire_published_marker(store, marker)


def _retire_published_marker(store: Path, marker: Path) -> None:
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
    signal.signal(signal.SIGALRM, _retirement_timed_out)
    signal.alarm(5)
    try:
        _retire_committed_worktree_marker()
    except (OSError, ValueError, subprocess.SubprocessError, _RetirementDeadline):
        raise SystemExit(1) from None
    finally:
        signal.alarm(0)
