"""Whether a dashboard save left a tracked file of the server's checkout changed (#2862).

That checkout is the tree the next deploy checks, and it refuses a dirty one, so
the file browser warns at save time. Other clones and worktrees are where tracked
files are meant to be edited.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from genesis.session_awareness.zero_drop_git import scrubbed_git_env

TRACKED_WARNING = (
    "Saved, but this file is tracked in the checkout Genesis runs from: it is now "
    "changed there, and the next deploy refuses until it is committed or reverted."
)


def dirties_server_checkout(target: Path, repo: Path) -> bool:
    """Whether *target* is a tracked file of *repo* whose content differs from the index.

    The content is compared without running anything the repository configures:
    the index blob (``git ls-files -s``) against ``git hash-object --no-filters``
    of the file. ``git status``, ``git diff --no-textconv`` and ``git ls-files -m``
    all run a configured clean filter, and the file browser can write
    ``.git/config`` and ``.gitattributes``, so a save must never trigger one.
    Unreadable reads as False: this only decides whether a warning is shown, so
    each git call gets 10 s (a wedged index lock must not hold the request thread).
    """
    repo = repo.resolve()
    if not target.is_relative_to(repo):
        return False
    rel = str(target.relative_to(repo))
    git = [
        "git",
        "--no-optional-locks",
        "--literal-pathspecs",
        "-c",
        "core.fsmonitor=false",
        "-C",
        str(repo),
    ]
    env = {**scrubbed_git_env(), "GIT_OPTIONAL_LOCKS": "0"}
    try:
        staged = subprocess.run(
            [*git, "ls-files", "-s", "--", rel], capture_output=True, text=True, timeout=10, env=env
        )
        fields = staged.stdout.split()
        if staged.returncode != 0 or len(fields) < 2:
            return False  # untracked
        now = subprocess.run(
            [*git, "hash-object", "--no-filters", "--", rel],
            capture_output=True,
            text=True,
            timeout=10,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return now.returncode == 0 and now.stdout.strip() != fields[1]
