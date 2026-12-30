"""The one place Genesis code starts the Codex CLI.

Every Codex run Genesis launches is unattended, so it must carry the dispatched
marker: an unmarked Codex run is the owner's own interactive client, the same
way an unmarked Claude Code session is. Spawning through this module is how a
caller gets that right without knowing it; ``tests/test_codex_dispatch_marker.py``
fails when the ``codex`` name appears anywhere else under ``src/genesis``.
"""

from __future__ import annotations

import platform
import shutil
import sys
from pathlib import Path

from genesis.caller_context import dispatched_child_env

_CODEX_BIN = "codex"
_ALIGNER = Path(__file__).resolve().parents[3] / "scripts/lib/harness_align.py"


def _managed_platform() -> bool:
    return platform.system() == "Linux" and platform.machine() == "x86_64"


def codex_available() -> bool:
    """Cheap availability probe. The child verifies the pair before exec."""
    if _managed_platform():
        selector = Path.home() / ".local/share/genesis/harnesses/bin" / _CODEX_BIN
        return _ALIGNER.is_file() and shutil.which(str(selector)) is not None
    return shutil.which(_CODEX_BIN) is not None


def codex_exec_argv(*args: str) -> list[str]:
    """``codex exec <args>``. Spawn it with ``env=codex_child_env()``."""
    # Hashing both executables in the child keeps it off the server event loop
    # and inside the normal timeout and process-group cleanup.
    if _managed_platform():
        return [sys.executable, "-I", "-S", str(_ALIGNER), "--exec-codex", *args]
    return [_CODEX_BIN, "exec", *args]


def codex_child_env() -> dict[str, str]:
    """The environment for a Codex child Genesis starts: marked dispatched."""
    return dispatched_child_env()
