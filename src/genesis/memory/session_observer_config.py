"""Settings for the session observer (the ``session_observer`` settings domain).

The observer reads these once at the start of each run that has observations
waiting, so a ``settings_update`` takes effect on the next run with no restart.

Failure posture: a missing file or key means the default, silently. An
invalid value means the default too, with one WARNING per process for each
distinct (key, value), so a bad setting is visible without being logged on
every 5-minute run. A file that exists but cannot be read (the base or its
overlay: unparseable, not a mapping, unreadable) never turns deletion on: the
backlog age limit is then off for the run, since the value an install chose
(perhaps 0) is unknown (owner ruling 2026-12-27). The observer never stops
because of a setting.

Dependency rule: stdlib + yaml + genesis.env + genesis._config_overlay only;
``genesis.mcp.health.settings`` imports the parse functions from here (never
the reverse).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from genesis._config_overlay import merge_local_overlay
from genesis.env import repo_root

logger = logging.getLogger(__name__)

_CONFIG_NAME = "session_observer.yaml"

# One provider attempt may take this long before the delegate cuts it off.
# The ceiling is not a preference: the observer's retry profile admits a
# provider until 170 s into a call (config/model_routing.yaml, profile
# `session_observer`), and 170 + 70 is the run budget of 240 s
# (MAX_PROCESSING_TIME_S), so a larger value would let the run budget cancel
# an attempt from outside, where nothing records the provider's failure. (A
# wait at a provider's rate gate after admission can still do that at any
# value: #6154.)
ATTEMPT_TIMEOUT_MIN_S = 10
ATTEMPT_TIMEOUT_MAX_S = 70

DEFAULTS: dict[str, Any] = {
    "attempt_timeout_s": 60.0,
    # A backlog line older than this many days is dropped when a run settles;
    # 0 means no age limit (spec D4/D5).
    "backlog_max_age_days": 14,
}

# (key, repr(value)) pairs already warned about in this process. Bounded by
# the distinct bad values an operator writes, not by how often the file is read.
_WARNED: set[tuple[str, str]] = set()


@dataclass(frozen=True)
class ObserverSettings:
    attempt_timeout_s: float = DEFAULTS["attempt_timeout_s"]
    backlog_max_age_days: int = DEFAULTS["backlog_max_age_days"]


def parse_attempt_timeout(value: object) -> float | None:
    """``value`` as a per-attempt timeout in seconds, or None when it is not one.

    Valid: a number (not a boolean) from ``ATTEMPT_TIMEOUT_MIN_S`` to
    ``ATTEMPT_TIMEOUT_MAX_S``. A string, NaN and infinity are not numbers here.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    # Compare before converting: float() of an integer too large for a float
    # raises OverflowError, and NaN and infinity fail this comparison too.
    if not ATTEMPT_TIMEOUT_MIN_S <= value <= ATTEMPT_TIMEOUT_MAX_S:
        return None
    return float(value)


def parse_backlog_max_age_days(value: object) -> int | None:
    """``value`` as a backlog age limit in whole days, or None when it is not one.

    Valid: a whole number (not a boolean) of 0 or more, written as an integer
    or as a float with nothing after the point (``14.0``); 0 means no limit.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    # NaN and infinity are not whole numbers (is_integer() is False for both).
    if isinstance(value, float) and value.is_integer() and value >= 0:
        return int(value)
    return None


def _base_path() -> Path:
    return repo_root() / "config" / _CONFIG_NAME


def _warn_once(key: str, value: object, message: str, *args: object) -> None:
    mark = (key, repr(value))
    if mark in _WARNED:
        return
    _WARNED.add(mark)
    logger.warning(message, *args)


def _read_merged() -> tuple[dict[str, Any], bool]:
    """The base file with its ``.local.yaml`` overlay merged in, and whether
    every file that exists could be read. A base that cannot be read or is not
    a mapping is reported once and treated as absent; an overlay that cannot be
    read or merged is reported once and the base alone is used."""
    base_path = _base_path()
    base: dict[str, Any] = {}
    readable = True
    try:
        loaded = yaml.safe_load(base_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        loaded = None
    except Exception as exc:
        # Keyed on the failure itself, so a different failure (or the same one
        # after a repair attempt changed it) is reported again.
        _warn_once(
            "<base file>",
            f"{type(exc).__name__}: {exc}",
            "session_observer config unreadable at %s (%s: %s); using defaults",
            base_path,
            type(exc).__name__,
            exc,
        )
        loaded = None
        readable = False
    if isinstance(loaded, dict):
        base = loaded
    elif loaded is not None:
        readable = False
        _warn_once(
            "<base file>",
            "not a mapping",
            "session_observer config at %s is not a mapping; using defaults",
            base_path,
        )
    try:
        # Strict: a broken overlay raises here instead of being dropped with a
        # warning, so the caller knows an install's own choice was not read.
        return merge_local_overlay(base, base_path, strict=True), readable
    except Exception as exc:
        _warn_once(
            "<overlay>",
            f"{type(exc).__name__}: {exc}",
            "session_observer overlay could not be merged for %s (%s: %s); using the base file",
            base_path,
            type(exc).__name__,
            exc,
        )
        return base, False


def load() -> ObserverSettings:
    """Read the settings fresh (no cache); never raises."""
    merged, readable = _read_merged()
    attempt_timeout_s = DEFAULTS["attempt_timeout_s"]
    if "attempt_timeout_s" in merged:
        raw = merged["attempt_timeout_s"]
        parsed = parse_attempt_timeout(raw)
        if parsed is None:
            _warn_once(
                "attempt_timeout_s",
                raw,
                "session_observer.attempt_timeout_s=%r is not a number from %d to %d; "
                "using the default %s",
                raw,
                ATTEMPT_TIMEOUT_MIN_S,
                ATTEMPT_TIMEOUT_MAX_S,
                attempt_timeout_s,
            )
        else:
            attempt_timeout_s = parsed
    backlog_max_age_days = DEFAULTS["backlog_max_age_days"]
    if "backlog_max_age_days" in merged:
        raw = merged["backlog_max_age_days"]
        parsed_days = parse_backlog_max_age_days(raw)
        if parsed_days is None:
            _warn_once(
                "backlog_max_age_days",
                raw,
                "session_observer.backlog_max_age_days=%r is not a whole number of "
                "days, 0 or more; using the default %s",
                raw,
                backlog_max_age_days,
            )
        else:
            backlog_max_age_days = parsed_days
    if not readable:
        _warn_once(
            "backlog_max_age_days",
            "<settings unreadable>",
            "session_observer settings could not be read in full; the backlog age "
            "limit is off until they can be, so nothing waiting is dropped",
        )
        backlog_max_age_days = 0
    return ObserverSettings(
        attempt_timeout_s=attempt_timeout_s, backlog_max_age_days=backlog_max_age_days
    )
