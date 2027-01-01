#!/usr/bin/env python3
"""Launch a Genesis MCP server for an external Codex client.

Codex is intentionally an MCP client, not a Genesis conversation.  In
particular, it must not inherit the environment markers that make a child look
like a Claude Code or Genesis-dispatched session.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import NoReturn

# The wrapper runs with system Python before the venv launcher. This declaration
# is stdlib-only, so use the checkout source without importing the runtime.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from genesis.caller_context import EXTERNAL_IDENTITY_ENV_VARS  # noqa: E402

_SESSION_CONTEXT = EXTERNAL_IDENTITY_ENV_VARS


def sanitized_environment(source: dict[str, str] | None = None) -> dict[str, str]:
    """Return an environment without inherited Genesis session context."""
    environment = dict(os.environ if source is None else source)
    for marker in _SESSION_CONTEXT:
        environment.pop(marker, None)
    environment["GENESIS_REPO_ROOT"] = str(runtime_root())
    return environment


def _refuse_unresolved_worktree(checkout: Path, why: str) -> NoReturn:
    """A Git pointer can name a linked worktree. Never guess its runtime."""
    raise SystemExit(
        f"refusing to start: {checkout} may be a linked worktree and the main "
        f"checkout could not be resolved ({why}). Substituting the worktree "
        "would point Genesis at the wrong runtime state — re-run once git "
        "responds, or start from the main checkout."
    )


def runtime_root(root: Path | None = None) -> Path:
    """Resolve the main checkout that owns Genesis's live runtime state."""
    checkout = (root or Path(__file__).resolve().parent.parent).resolve()
    # A primary with its own .git directory, or a standalone installation
    # without Git, never needs discovery (which could find a parent repo).
    if not (checkout / ".git").is_file():
        return checkout
    try:
        result = subprocess.run(  # noqa: S603
            ["git", "-C", str(checkout), "rev-parse", "--path-format=absolute", "--git-common-dir", "--git-dir"],
            # A parent git hook can export a different repository, overriding -C.
            env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
            check=False,
            capture_output=True,
            text=True,
            timeout=2,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        _refuse_unresolved_worktree(checkout, f"git lookup failed: {exc!r}")
    paths = result.stdout.splitlines()
    if result.returncode != 0 or len(paths) != 2 or not all(paths):
        _refuse_unresolved_worktree(
            checkout, f"git rev-parse returned {result.returncode} without both directories"
        )
    common_dir, git_dir = (Path(path).resolve() for path in paths)
    if git_dir == common_dir:
        return checkout  # Primary using --separate-git-dir.
    if common_dir.name != ".git":
        _refuse_unresolved_worktree(checkout, "nonstandard shared Git directory")
    return common_dir.parent


def launcher_path() -> Path:
    """Locate the existing portable Genesis standalone-MCP launcher."""
    root = Path(__file__).resolve().parent.parent
    return root / ".claude" / "mcp" / "run-mcp-server"


def main(argv: list[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    launcher = launcher_path()
    if not launcher.is_file():
        raise SystemExit(f"Genesis MCP launcher not found: {launcher}")
    os.execve(  # noqa: S606
        str(launcher), [str(launcher), "--external-client", *args], sanitized_environment(),
    )


if __name__ == "__main__":
    main()
