"""Config lever: may the dashboard file viewer show the install's ``secrets.env``?

Clone of ``channels.voice.voice_act_config``: fresh read per call, a ``MODES``
tuple, an env kill switch, and every kind of damage degrades to the LESS
permissive state.

Modes:
  - ``off`` (shipped default) — the file viewer refuses ``secrets.env`` exactly
    as it refuses every other credential file: not listed, not readable, not
    writable.
  - ``on`` — the viewer lists, reads and writes the ONE file the install's
    secrets resolver names (``genesis.env.secrets_path()``), compared after
    resolving symlinks. Nothing else is opened: ``.env``, ``credentials.json``,
    ``service-account.json``, other ``*secret*`` paths and any other file named
    ``secrets.env`` stay refused, and download, rename, delete and create stay
    refused for this file too. When the resolver names a file OUTSIDE the
    viewer's allowed roots (for example a home-config location), ``on`` has no
    effect: the viewer never reaches outside those roots.

The owner accepted the exposure (2026-12-22): while the lever is ``on``, every
credential in the file is visible and editable to anyone with dashboard access.

A missing or corrupt config degrades to DEFAULTS; an invalid ``mode`` (including
an unquoted YAML ``on``, which parses as the boolean True) or a non-boolean
``enabled`` degrades to ``off``. The env kill switch
``GENESIS_FILE_VIEWER_SECRETS_DISABLED=1`` forces ``off``.

Dependency rule: stdlib + yaml + genesis.env + genesis._config_overlay only;
``genesis.mcp.health.settings`` imports the public ``MODES`` from here (never
the reverse).
"""

from __future__ import annotations

import copy
import logging
import os
from pathlib import Path
from typing import Any

import yaml

from genesis._config_overlay import merge_local_overlay
from genesis.env import repo_root

logger = logging.getLogger(__name__)

MODES = ("off", "on")

_CONFIG_NAME = "file_viewer_secrets.yaml"

_ENV_KILL_SWITCH = "GENESIS_FILE_VIEWER_SECRETS_DISABLED"

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "mode": "off",
}


def _base_path() -> Path:
    return repo_root() / "config" / _CONFIG_NAME


def load_config() -> dict[str, Any]:
    """Read the merged config fresh — per call, NO cache.

    Deep-merges (defaults <- base yaml <- .local.yaml overlay). Missing or
    corrupt files degrade layer by layer toward DEFAULTS.
    """
    merged = copy.deepcopy(DEFAULTS)
    base_path = _base_path()
    base: dict[str, Any] = {}
    try:
        loaded = yaml.safe_load(base_path.read_text()) or {}
        if isinstance(loaded, dict):
            base = loaded
    except FileNotFoundError:
        pass
    except Exception:
        logger.warning("file_viewer_secrets base config unreadable at %s", base_path)
    try:
        base = merge_local_overlay(base, base_path)
    except Exception:
        logger.warning("file_viewer_secrets overlay merge failed", exc_info=True)
    merged.update(base)
    return merged


def effective_mode() -> str:
    """The mode the file viewer runs under — read live, so no restart is needed.

    Env kill switch -> ``off``. Master ``enabled`` not exactly True -> ``off``.
    Any ``mode`` other than the string ``"on"`` -> ``off``.
    """
    if os.environ.get(_ENV_KILL_SWITCH) == "1":
        return "off"
    try:
        cfg = load_config()
    except Exception:
        logger.warning("file_viewer_secrets config unreadable — degrading to off", exc_info=True)
        return "off"
    enabled = cfg.get("enabled", True)
    if not isinstance(enabled, bool) or not enabled:
        return "off"
    mode = cfg.get("mode")
    if mode is False:
        # Unquoted `mode: off` parses as YAML-1.1 boolean False.
        return "off"
    if mode not in MODES:
        logger.warning(
            'file_viewer_secrets has invalid mode %r — degrading to off (quote it: mode: "on")',
            mode,
        )
        return "off"
    return mode


def secrets_visible() -> bool:
    """True only when the lever is exactly ``on``."""
    return effective_mode() == "on"
