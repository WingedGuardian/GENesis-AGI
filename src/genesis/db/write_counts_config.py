"""Config lever for the shared-connection discard counter (``genesis.db.write_counts``).

``mode: on`` (default) counts every discard of another task's pending writes
and saves the counts; ``off`` counts and saves nothing (the write-tracking
instrument's log line is unchanged either way). An invalid mode, or a config
file that is there but cannot be read, reads as ``off``. The environment
switch ``GENESIS_DB_WRITE_COUNTS_DISABLED=1`` forces ``off``.

YAML 1.1 reads an unquoted ``on`` as true and ``off`` as false, so those two
booleans read as the mode they spell; the settings tool writes the quoted
strings.

Cloned from ``genesis.tz_align_config``: fresh read per call, defaults <-
``config/db_write_counts.yaml`` <- its ``.local.yaml`` overlay. Imported only
inside functions of ``write_counts``, never at its import time.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

import yaml

from genesis._config_overlay import merge_local_overlay
from genesis.env import repo_root

logger = logging.getLogger(__name__)

MODES = ("on", "off")
DEFAULT_MODE = "on"
ENV_KILL_SWITCH = "GENESIS_DB_WRITE_COUNTS_DISABLED"
# The last problem logged, so a broken file is logged once per change of
# state, not on every read (an MCP process reads the lever every 30 s).
_last_problem: str | None = None


def _problem(key: str, message: str, *args: object, exc_info: bool = False) -> str:
    global _last_problem
    if key != _last_problem:
        _last_problem = key
        logger.warning(message, *args, exc_info=exc_info)
    return "off"


def _base_path() -> Path:
    return repo_root() / "config" / "db_write_counts.yaml"


def effective_mode() -> str:
    """``on`` or ``off``, read live (environment switch, then ``mode``)."""
    if os.environ.get(ENV_KILL_SWITCH) == "1":
        return "off"
    path = _base_path()
    base: dict = {}
    try:
        if path.exists() or path.is_symlink():
            loaded = yaml.safe_load(path.read_text())
            if loaded is not None and not isinstance(loaded, dict):
                raise ValueError(f"{path} is not a mapping")
            base = loaded or {}
        base = merge_local_overlay(base, path, strict=True)
    except Exception as exc:
        return _problem(
            f"unreadable:{exc!r}",
            "db_write_counts config unreadable; reading the lever as off",
            exc_info=True,
        )
    mode = base.get("mode", DEFAULT_MODE)
    if mode is True:
        return "on"
    if mode is False:
        return "off"
    if mode not in MODES:
        return _problem(
            f"invalid:{mode!r}", "db_write_counts has invalid mode %r; reading it as off", mode,
        )
    global _last_problem
    _last_problem = None
    return mode
