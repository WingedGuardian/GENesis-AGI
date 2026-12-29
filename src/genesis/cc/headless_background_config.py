"""Config lever for background work in headless Claude Code launches (#5948).

``mode: prevent`` (default) starts every headless launch Genesis makes with
Claude Code's background tasks and workflows switched off and the tools that
schedule a later turn denied, so a run has one turn and one answer
(``genesis.cc.child_env``). ``allow`` launches as before: a run can take more
turns after its first answer, and the invoker records only one of them.

``GENESIS_HEADLESS_BACKGROUND`` (``prevent`` or ``allow``) outranks the file. It
is read from the environment of the process that BUILDS a launch, never from
the child environment being built. Empty means unset.

Anything else reads as ``prevent``: an unknown value in the variable or the
file (one WARNING per read), and a config file that is there but cannot be
read. ``allow`` is the mode that can lose an answer, so damage never chooses it.

On the pattern of ``genesis.observability.mcp_staleness_guard_config``, with
the damaged-file handling of ``genesis.tz_align_config``: fresh read per call, defaults <-
``config/headless_background.yaml`` <- its ``.local.yaml`` overlay. The host
Guardian imports this through ``child_env``, so it stays on the standard
library, yaml, ``genesis.env`` and ``genesis._config_overlay``
(``tests/test_guardian/test_host_import_contract.py``). A host redeploy does
not ship the config file, so there the default applies unless the host's own
variable or overlay says otherwise.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

import yaml

from genesis._config_overlay import merge_local_overlay
from genesis.env import repo_root

logger = logging.getLogger(__name__)

MODES = ("prevent", "allow")
DEFAULT_MODE = "prevent"
ENV_VAR = "GENESIS_HEADLESS_BACKGROUND"
# What _file_mode returns for a file that is there and cannot be read: distinct
# from every value a file can hold, `mode: null` included.
_DAMAGED = object()


def _base_path() -> Path:
    return repo_root() / "config" / "headless_background.yaml"


def _file_mode() -> object:
    """The ``mode`` the file and its overlay name, or ``_DAMAGED`` when a file
    that is there cannot be read as a mapping (damage reads as ``prevent``)."""
    path = _base_path()
    try:
        base: dict = {}
        # A dangling symlink is a file that is there and cannot be read.
        if path.exists() or path.is_symlink():
            loaded = yaml.safe_load(path.read_text())
            if loaded is not None and not isinstance(loaded, dict):
                raise ValueError(f"{path} is not a mapping")
            base = loaded or {}
        base = merge_local_overlay(base, path, strict=True)
    except Exception as exc:
        # One line, no traceback: a launch reads the lever several times.
        logger.warning(
            "headless_background config unreadable (%s) — reading the lever as prevent",
            type(exc).__name__,
        )
        return _DAMAGED
    return base.get("mode", DEFAULT_MODE)


def effective_mode() -> str:
    """``prevent`` or ``allow``, read fresh on every call."""
    raw = os.environ.get(ENV_VAR, "")
    if raw:
        if raw in MODES:
            return raw
        logger.warning("%s has invalid value %r — reading the lever as prevent", ENV_VAR, raw)
        return DEFAULT_MODE
    mode = _file_mode()
    if mode is _DAMAGED:
        return DEFAULT_MODE  # _file_mode logged it
    if mode not in MODES:
        logger.warning("headless_background has invalid mode %r — reading it as prevent", mode)
        return DEFAULT_MODE
    return mode
