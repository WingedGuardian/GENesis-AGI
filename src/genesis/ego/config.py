"""Ego configuration loader — reads/writes config/ego.yaml.

Follows the outreach config pattern: YAML-backed, atomic writes,
dataclass with sensible defaults.
"""

from __future__ import annotations

import dataclasses
import logging
import os
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml

from genesis.cc.types import VALID_EFFORT_NAMES, VALID_MODEL_NAMES
from genesis.ego.types import EgoConfig

logger = logging.getLogger(__name__)

_REPO_CONFIG = Path(__file__).resolve().parents[3] / "config" / "ego.yaml"
_USER_CONFIG = Path.home() / ".genesis" / "config" / "ego.yaml"

_CYCLE_MODE_KEYS = ("cycle_mode", "genesis_cycle_mode")
_WINDOW_RANGES = {
    "continuous_window_minutes": (5, 1440),
    "genesis_continuous_window_minutes": (5, 1440),
    "continuous_wake_base_seconds": (30, 3600),
    "continuous_wake_factor": (1, 4),
    "continuous_wake_cap_seconds": (60, 14400),
    "continuous_wake_hold": (1, 10),
    "continuous_turn_timeout_minutes": (120, 1440),
}
_WAKE_BASE = "continuous_wake_base_seconds"
_WAKE_CAP = "continuous_wake_cap_seconds"
CONTINUOUS_SETTING_KEYS = frozenset((*_CYCLE_MODE_KEYS, *_WINDOW_RANGES))


def _window_errors(values: dict) -> dict[str, str]:
    errors = {
        key: f"{key} must be 'classic' or 'continuous'"
        for key in _CYCLE_MODE_KEYS
        if key in values and values[key] not in ("classic", "continuous")
    }
    for key, (low, high) in _WINDOW_RANGES.items():
        if key not in values:
            continue
        types = (int, float) if key == "continuous_wake_factor" else (int,)
        value = values[key]
        if type(value) not in types or not low <= value <= high:
            kind = "number" if len(types) > 1 else "integer"
            errors[key] = f"{key} must be a {kind} in [{low}, {high}]"
    return errors


def _config_path() -> Path:
    """User override if it exists, otherwise repo default."""
    return _USER_CONFIG if _USER_CONFIG.exists() else _REPO_CONFIG


def _read_base(path: Path) -> dict:
    with path.open() as file:
        raw = yaml.safe_load(file)
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("ego configuration must be a mapping")
    return raw


def load_ego_settings_overlay(*, strict: bool = False) -> dict:
    """Use the overlay the Ego currently sees as the seed for a settings write."""
    from genesis._config_overlay import merge_local_overlay

    return merge_local_overlay({}, _config_path(), strict=strict)


def load_ego_settings_base() -> dict:
    path = _config_path()
    values = vars(EgoConfig())
    base = _read_base(path) if path.exists() else {}
    # Keep classic fields available on partially configured installs. Use the
    # runtime's actual defaults for the fields absent from the selected base.
    shipped = _read_base(_REPO_CONFIG) if path != _REPO_CONFIG and _REPO_CONFIG.exists() else base
    editable = dict.fromkeys((*shipped, *sorted(CONTINUOUS_SETTING_KEYS)))
    defaults = {key: values[key] for key in editable if key in values}
    return {**defaults, **base}


def load_ego_config(path: Path | None = None) -> EgoConfig:
    """Load ego config from YAML. Returns defaults if file missing."""
    if path is None:
        path = _config_path()
    if not path.exists():
        logger.info("Ego config not found at %s — using defaults", path)
        return EgoConfig()

    try:
        from genesis._config_overlay import merge_local_overlay

        raw = merge_local_overlay(_read_base(path), path)
    except Exception:
        logger.error("Failed to read ego config from %s", path, exc_info=True)
        return EgoConfig()

    # Build config from YAML, using EgoConfig defaults for missing keys.
    kwargs = {}
    for field_name, field_obj in EgoConfig.__dataclass_fields__.items():
        if field_name in raw:
            value = raw[field_name]
            # Guard: for factory (dict/list) fields, a YAML null OR a
            # wrong-typed scalar would crash runtime .get()/.items(). Fall
            # back to the field default instead of persisting a bad shape.
            if field_obj.default_factory is not dataclasses.MISSING and not isinstance(
                value, type(field_obj.default_factory())
            ):
                continue
            kwargs[field_name] = value
    window_errors = _window_errors(kwargs)
    for key, error in window_errors.items():
        logger.warning("Ignoring invalid ego configuration: %s", error)
        kwargs.pop(key)
    defaults = EgoConfig()
    if kwargs.get(_WAKE_CAP, defaults.continuous_wake_cap_seconds) < kwargs.get(
        _WAKE_BASE, defaults.continuous_wake_base_seconds
    ):
        logger.warning("Ignoring inconsistent ego continuous wake base and cap")
        kwargs.pop(_WAKE_BASE, None)
        kwargs.pop(_WAKE_CAP, None)
    # revalidation_interval_hours and auto_table_ttl_hours are defaults-COMPLETE
    # mappings: consumers .get(urgency) and fall back to normal only for
    # MISSING keys, so a partial YAML override like {"high": 12} must merge
    # OVER the declared defaults — wholesale replacement silently collapses
    # omitted urgencies (critical 6→72, low 168→72). Other dict fields (e.g.
    # dispatch_model_overrides) are empty-by-default override maps where
    # wholesale assignment IS the semantics — do not blanket-merge those.
    for _complete_field in ("revalidation_interval_hours", "auto_table_ttl_hours"):
        if _complete_field in kwargs:
            _defaults = EgoConfig.__dataclass_fields__[
                _complete_field
            ].default_factory()
            kwargs[_complete_field] = {**_defaults, **kwargs[_complete_field]}
    return EgoConfig(**kwargs)


def save_ego_config(config: EgoConfig, path: Path | None = None) -> None:
    """Atomic write of ego config to user config dir (~/.genesis/config/)."""
    if path is None:
        path = _USER_CONFIG
    path.parent.mkdir(parents=True, exist_ok=True)

    data = {
        k: v
        for k, v in config.__dict__.items()
        if k in EgoConfig.__dataclass_fields__
    }

    tmp_fd, tmp_path = tempfile.mkstemp(
        dir=str(path.parent), suffix=".yaml.tmp",
    )
    try:
        with os.fdopen(tmp_fd, "w") as f:
            f.write("# Ego session configuration\n\n")
            yaml.dump(data, f, default_flow_style=False, sort_keys=False)
        Path(tmp_path).replace(path)
        logger.info("Ego config saved to %s", path)
    except Exception:
        Path(tmp_path).unlink(missing_ok=True)
        raise


def _validate_window_changes(changes: dict, effective_after_write: dict | None) -> list[str]:
    errors = list(_window_errors(changes).values())
    if errors or not {_WAKE_BASE, _WAKE_CAP}.intersection(changes):
        return errors
    effective = (
        {**vars(load_ego_config()), **changes} if effective_after_write is None else effective_after_write
    )
    errors = list(_window_errors({key: effective[key] for key in (_WAKE_BASE, _WAKE_CAP)}).values())
    if not errors and effective[_WAKE_CAP] < effective[_WAKE_BASE]:
        errors.append(f"{_WAKE_CAP} must be at least {_WAKE_BASE}")
    return errors


def validate_ego_config(changes: dict, *, effective_after_write: dict | None = None) -> list[str]:
    """Validate proposed ego config changes. Returns list of error strings."""
    errors = _validate_window_changes(changes, effective_after_write)
    if "cadence_minutes" in changes:
        v = changes["cadence_minutes"]
        if not isinstance(v, (int, float)) or v < 1:
            errors.append("cadence_minutes must be >= 1")
    if "activity_threshold_minutes" in changes:
        v = changes["activity_threshold_minutes"]
        if not isinstance(v, (int, float)) or v < 1:
            errors.append("activity_threshold_minutes must be >= 1")
    if "max_interval_minutes" in changes:
        v = changes["max_interval_minutes"]
        if not isinstance(v, (int, float)) or v < 1:
            errors.append("max_interval_minutes must be >= 1")
    if "backoff_multiplier" in changes:
        v = changes["backoff_multiplier"]
        if not isinstance(v, (int, float)) or v < 1.0:
            errors.append("backoff_multiplier must be >= 1.0")
    if "model" in changes:
        valid_models = VALID_MODEL_NAMES
        if changes["model"] not in valid_models:
            errors.append(f"model must be one of {valid_models}")
    if "board_size" in changes:
        v = changes["board_size"]
        if not isinstance(v, int) or v < 1:
            errors.append("board_size must be integer >= 1")
    if "consecutive_failure_limit" in changes:
        v = changes["consecutive_failure_limit"]
        if not isinstance(v, int) or v < 1:
            errors.append("consecutive_failure_limit must be integer >= 1")
    if "morning_report_hour" in changes:
        v = changes["morning_report_hour"]
        if not isinstance(v, int) or not (0 <= v <= 23):
            errors.append("morning_report_hour must be 0-23")
    if "morning_report_minute" in changes:
        v = changes["morning_report_minute"]
        if not isinstance(v, int) or not (0 <= v <= 59):
            errors.append("morning_report_minute must be 0-59")
    _VALID_EFFORTS = VALID_EFFORT_NAMES
    if "default_effort" in changes and changes["default_effort"] not in _VALID_EFFORTS:
        errors.append(f"default_effort must be one of {_VALID_EFFORTS}")
    if "morning_report_effort" in changes and changes["morning_report_effort"] not in _VALID_EFFORTS:
        errors.append(f"morning_report_effort must be one of {_VALID_EFFORTS}")
    if "genesis_cadence_minutes" in changes:
        v = changes["genesis_cadence_minutes"]
        if not isinstance(v, (int, float)) or v < 30:
            errors.append("genesis_cadence_minutes must be >= 30")
    if "genesis_max_interval_minutes" in changes:
        v = changes["genesis_max_interval_minutes"]
        if not isinstance(v, (int, float)) or v < 60:
            errors.append("genesis_max_interval_minutes must be >= 60")
    if "max_active_ego_goals" in changes:
        v = changes["max_active_ego_goals"]
        if not isinstance(v, int) or v < 0:
            errors.append("max_active_ego_goals must be integer >= 0")
    if "dispatch_model_overrides" in changes:
        v = changes["dispatch_model_overrides"]
        valid_models = VALID_MODEL_NAMES
        if not isinstance(v, dict):
            errors.append("dispatch_model_overrides must be a dict")
        else:
            for action, model in v.items():
                if model not in valid_models:
                    errors.append(f"dispatch_model_overrides[{action}]: model must be one of {valid_models}")
    if "revalidation_interval_hours" in changes:
        v = changes["revalidation_interval_hours"]
        if not isinstance(v, dict):
            errors.append("revalidation_interval_hours must be a dict")
        else:
            _valid_urg = {"critical", "high", "normal", "low"}
            for _urg, _hours in v.items():
                if _urg not in _valid_urg:
                    errors.append(
                        f"revalidation_interval_hours: unknown urgency {_urg!r} "
                        f"(must be one of {sorted(_valid_urg)})"
                    )
                elif not isinstance(_hours, (int, float)) or isinstance(_hours, bool) or _hours <= 0:
                    errors.append(
                        f"revalidation_interval_hours[{_urg}] must be a positive number"
                    )
    if "auto_table_ttl_hours" in changes:
        v = changes["auto_table_ttl_hours"]
        if not isinstance(v, dict):
            errors.append("auto_table_ttl_hours must be a dict")
        else:
            _valid_urg = {"critical", "high", "normal", "low"}
            for _urg, _hours in v.items():
                if _urg not in _valid_urg:
                    errors.append(
                        f"auto_table_ttl_hours: unknown urgency {_urg!r} "
                        f"(must be one of {sorted(_valid_urg)})"
                    )
                elif not isinstance(_hours, (int, float)) or isinstance(_hours, bool) or _hours <= 0:
                    errors.append(
                        f"auto_table_ttl_hours[{_urg}] must be a positive number"
                    )
    if "calibration_injection_enabled" in changes and not isinstance(
        changes["calibration_injection_enabled"], bool
    ):
        errors.append("calibration_injection_enabled must be a boolean")
    if "genesis_self_development_enabled" in changes and not isinstance(
        changes["genesis_self_development_enabled"], bool
    ):
        errors.append("genesis_self_development_enabled must be a boolean")
    if "outcome_bus_capability_feed" in changes and not isinstance(
        changes["outcome_bus_capability_feed"], bool
    ):
        errors.append("outcome_bus_capability_feed must be a boolean")
    if "quiet_hours_enabled" in changes and not isinstance(
        changes["quiet_hours_enabled"], bool
    ):
        errors.append("quiet_hours_enabled must be a boolean")
    for _qh_hour in ("quiet_hours_start", "quiet_hours_end"):
        if _qh_hour in changes:
            v = changes[_qh_hour]
            if not isinstance(v, int) or not (0 <= v <= 23):
                errors.append(f"{_qh_hour} must be an integer 0-23")
    if "quiet_hours_min_interval_minutes" in changes:
        v = changes["quiet_hours_min_interval_minutes"]
        if not isinstance(v, (int, float)) or v < 1:
            errors.append("quiet_hours_min_interval_minutes must be >= 1")
    if "quiet_hours_mode" in changes and changes["quiet_hours_mode"] not in (
        "floor",
        "suppress",
    ):
        errors.append("quiet_hours_mode must be 'floor' or 'suppress'")
    # Capability-improvement scanner: invalid values must degrade toward LESS
    # write authority, so reject the whole change rather than silently uncap.
    # A negative LIMIT is "no limit" in SQLite and a negative min-sample defeats
    # the fluke guard — both would widen advisory output, which is exactly what
    # validation must prevent.
    if "capability_improvement_enabled" in changes and not isinstance(
        changes["capability_improvement_enabled"], bool
    ):
        errors.append("capability_improvement_enabled must be a boolean")
    if "capability_weakness_threshold" in changes:
        v = changes["capability_weakness_threshold"]
        if not isinstance(v, (int, float)) or isinstance(v, bool) or not (0.0 <= v <= 1.0):
            errors.append("capability_weakness_threshold must be a number in [0.0, 1.0]")
    if "capability_improvement_min_sample_size" in changes:
        # Scoped to the capability-improvement SCANNER (get_weakest). The
        # rendered self-model uses the constant floor in db/crud/capability_map
        # (MIN_SAMPLE_SIZE), so setting this below that value lets the scanner
        # target a domain the rendered table omits. That domain still reaches
        # the ego via the focused-deficiency line, which reads get_by_domain and
        # is deliberately unfiltered.
        v = changes["capability_improvement_min_sample_size"]
        if not isinstance(v, int) or isinstance(v, bool) or v < 1:
            errors.append("capability_improvement_min_sample_size must be integer >= 1")
    if "capability_improvement_max_signals" in changes:
        v = changes["capability_improvement_max_signals"]
        if not isinstance(v, int) or isinstance(v, bool) or v < 1:
            errors.append("capability_improvement_max_signals must be integer >= 1")
    return errors


def next_revalidate_at(urgency: str, *, from_dt: datetime | None = None) -> str:
    """Next premise-recheck timestamp for a proposal of *urgency*.

    One home for the revalidation-cadence math: ``create_batch`` uses it for
    the initial stamp and the reconcile live-apply uses it to advance the
    clock on reaffirm/revise (a just-revalidated item must not stay ⚠due).
    Config-derived; degrades to the EgoConfig defaults.
    """
    intervals = load_ego_config().revalidation_interval_hours
    hours = intervals.get(urgency, intervals.get("normal", 72))
    base = from_dt if from_dt is not None else datetime.now(UTC)
    return (base + timedelta(hours=hours)).isoformat()
