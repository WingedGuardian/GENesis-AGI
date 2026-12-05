"""Learned-rules lever: ``mode: off | shadow | live`` and ``max_new_per_day``, read live.

Re-read from the merged YAML (``config/learned_rules.yaml`` + the user overlay
``~/.genesis/config/learned_rules.local.yaml``) on every call, so a flip takes
effect without a restart.

- ``shadow`` (default): rules are captured and stored, but no session sees them.
- ``live``: the stored rules reach sessions.
- ``off``: nothing is captured, and nothing reaches sessions.

An invalid mode, or an unreadable base or overlay, reads as ``off``. An invalid
``max_new_per_day`` reads as the default, since the mode is the authority switch.

Dependency rule: stdlib + yaml + genesis.env + genesis._config_overlay only;
``genesis.mcp.health.settings`` imports from here, never the reverse.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import yaml

from genesis._config_overlay import merge_local_overlay
from genesis.env import repo_root

logger = logging.getLogger(__name__)

MODES = ("off", "shadow", "live")
MAX_NEW_PER_DAY_RANGE = (0, 50)

_CONFIG_NAME = "learned_rules.yaml"

DEFAULTS: dict[str, Any] = {"mode": "shadow", "max_new_per_day": 10}


def _base_path() -> Path:
    return repo_root() / "config" / _CONFIG_NAME


def load_config() -> dict[str, Any]:
    """The merged config, read fresh; ``mode: off`` when the base or overlay is unreadable."""
    base_path = _base_path()
    try:
        loaded = yaml.safe_load(base_path.read_text())
        if not isinstance(loaded, dict):
            raise ValueError(f"top level is {type(loaded).__name__}, not a mapping")
        return {**DEFAULTS, **merge_local_overlay(loaded, base_path, strict=True)}
    except Exception:
        logger.warning(
            "learned_rules config or its overlay unreadable (base %s) — reading as off",
            base_path,
            exc_info=True,
        )
        return {**DEFAULTS, "mode": "off"}


def valid_max_new_per_day(value: object) -> bool:
    low, high = MAX_NEW_PER_DAY_RANGE
    return isinstance(value, int) and not isinstance(value, bool) and low <= value <= high


def mode(cfg: dict[str, Any] | None = None) -> str:
    """The learned-rules mode. An invalid value degrades to ``off``."""
    value = (cfg or load_config()).get("mode")
    if value is False:
        # An unquoted `mode: off` parses as YAML-1.1 boolean False.
        return "off"
    if value not in MODES:
        logger.warning("learned_rules has invalid mode %r — degrading to off", value)
        return "off"
    return value


def max_new_per_day(cfg: dict[str, Any] | None = None) -> int:
    """The per-day cap on new rules. An invalid value reads as the default."""
    value = (cfg or load_config()).get("max_new_per_day")
    if not valid_max_new_per_day(value):
        logger.warning("learned_rules has invalid max_new_per_day %r — using the default", value)
        return DEFAULTS["max_new_per_day"]
    return value
