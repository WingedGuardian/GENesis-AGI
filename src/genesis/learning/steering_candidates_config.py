"""Steering-candidates lever: whether owner corrections become steering proposals.

Read live on every call (``config/steering_candidates.yaml`` plus the user
overlay), so a change takes effect without a restart. An invalid ``mode``
degrades to ``off`` and an invalid ``max_per_day`` to the default: toward
fewer messages to the owner.

Dependency rule: stdlib + yaml + genesis.env + genesis._config_overlay only;
``genesis.mcp.health.settings`` imports MODES from here, never the reverse.
"""

from __future__ import annotations

import copy
import logging
from pathlib import Path
from typing import Any

import yaml

from genesis._config_overlay import merge_local_overlay
from genesis.env import repo_root

logger = logging.getLogger(__name__)

MODES = ("off", "propose_only")
MAX_PER_DAY_LIMIT = 20

_CONFIG_NAME = "steering_candidates.yaml"

DEFAULTS: dict[str, Any] = {"mode": "propose_only", "max_per_day": 2}


def _base_path() -> Path:
    return repo_root() / "config" / _CONFIG_NAME


def load_config() -> dict[str, Any]:
    """Defaults, then the base YAML, then the ``.local.yaml`` overlay. No cache."""
    merged = copy.deepcopy(DEFAULTS)
    base_path = _base_path()
    base: dict[str, Any] = {}
    try:
        loaded = yaml.safe_load(base_path.read_text()) or {}
        if isinstance(loaded, dict):
            base = loaded
    except Exception:
        logger.warning("steering_candidates base config unreadable at %s", base_path)
    try:
        base = merge_local_overlay(base, base_path)
    except Exception:
        logger.warning("steering_candidates overlay merge failed", exc_info=True)
    merged.update(base)
    return merged


def mode() -> str:
    """``off`` or ``propose_only``. An unquoted YAML ``off`` reads as False: off."""
    value = load_config().get("mode")
    if value is False:
        return "off"
    if value not in MODES:
        logger.warning("steering_candidates has invalid mode %r — degrading to off", value)
        return "off"
    return value


def max_per_day() -> int:
    """New steering-rule proposals allowed in any 24 hours (0 to MAX_PER_DAY_LIMIT)."""
    value = load_config().get("max_per_day")
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_PER_DAY_LIMIT:
        logger.warning("steering_candidates has invalid max_per_day %r — using the default", value)
        return DEFAULTS["max_per_day"]
    return value
