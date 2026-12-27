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

A missing base config degrades to DEFAULTS; a base or overlay that exists but
cannot be read or parsed (a dangling symlink included), and a base that is
empty, null or not a mapping, forces ``off``,
never the last layer that did read. An invalid ``mode`` (including
an unquoted YAML ``on``, which parses as the boolean True) or a non-boolean
``enabled`` degrades to ``off``. The env kill switch
``GENESIS_FILE_VIEWER_SECRETS_DISABLED`` forces ``off`` when set to any value
except empty, ``0``, ``false``, ``no`` or ``off``.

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


#: What every unreadable layer yields: the lever OFF, whatever any other layer
#: says. Falling back to "the layers that did read" would let an older, more
#: permissive layer take effect when the one that turned the lever off cannot be
#: read (a dangling overlay symlink, a YAML typo).
_UNVERIFIABLE: dict[str, Any] = {"enabled": False, "mode": "off"}


def load_config() -> dict[str, Any]:
    """Read the merged config fresh — per call, NO cache.

    Deep-merges (defaults <- base yaml <- .local.yaml overlay) when every layer
    reads cleanly; the overlay keeps its normal precedence (user config dir
    first, then the repo sibling). FAILS CLOSED otherwise: a base file that
    exists but cannot be read or is not a mapping, or ANY overlay that cannot
    be inspected or parsed (strict ``merge_local_overlay``, so a dangling user
    overlay is read and fails rather than silently falling back to the
    sibling), returns an OFF config. A missing base file is not a failure.
    """
    merged = copy.deepcopy(DEFAULTS)
    base_path = _base_path()
    base: dict[str, Any] = {}
    try:
        loaded = yaml.safe_load(base_path.read_text())
    except FileNotFoundError:
        if os.path.lexists(base_path):
            # A dangling symlink: the entry exists but its target cannot be read.
            logger.warning("file_viewer_secrets base config is a dangling link at %s — lever off", base_path)
            return dict(_UNVERIFIABLE)
        loaded = {}
    except Exception:
        logger.warning("file_viewer_secrets base config unreadable at %s — lever off", base_path)
        return dict(_UNVERIFIABLE)
    if not isinstance(loaded, dict):
        # An existing base that is empty, null or any non-mapping value.
        logger.warning("file_viewer_secrets base config at %s is not a mapping — lever off", base_path)
        return dict(_UNVERIFIABLE)
    base = loaded
    try:
        base = merge_local_overlay(base, base_path, strict=True)
    except Exception:
        # strict mode raises without the parser's message (it can carry values).
        logger.warning("file_viewer_secrets overlay unreadable — lever off", exc_info=True)
        return dict(_UNVERIFIABLE)
    merged.update(base)
    return merged


def _kill_switch_set() -> bool:
    """Is the env kill switch set? Any value except empty, ``0``, ``false``,
    ``no`` or ``off`` counts: an operator who writes ``=true`` or ``=yes``
    meant "off", and a switch that ignored them would leave the lever on."""
    value = os.environ.get(_ENV_KILL_SWITCH, "").strip().lower()
    return value not in ("", "0", "false", "no", "off")


def effective_mode() -> str:
    """The mode the file viewer runs under — read live, so no restart is needed.

    Env kill switch -> ``off``. Master ``enabled`` not exactly True -> ``off``.
    Any ``mode`` other than the string ``"on"`` -> ``off``.
    """
    if _kill_switch_set():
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


def editor_view(cfg: dict[str, Any]) -> dict[str, Any]:
    """The stored config as the settings editor shows it.

    A hand-edited overlay can hold a value the runtime reads as off: an unquoted
    ``mode: on`` (the boolean True), any other non-mode value, or a non-boolean
    ``enabled``. The editor is shown ``off``/False for those, so its controls
    apply and a save writes a valid value. Never the other way: no stored value
    the runtime reads as off is shown as on. This is about the stored values
    only, not the effective state: the env kill switch and a layer the strict
    loader cannot read turn the lever off without changing what is shown.
    Pure view transform; the stored config is untouched.
    """
    view = dict(cfg)
    if view.get("mode") not in MODES:
        view["mode"] = "off"
    if not isinstance(view.get("enabled", True), bool):
        view["enabled"] = False
    return view


def secrets_visible() -> bool:
    """True only when the lever is exactly ``on``."""
    return effective_mode() == "on"
