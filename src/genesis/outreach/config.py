"""Outreach configuration — YAML loader with sensible defaults."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class QuietHours:
    start: str
    end: str
    # timezone removed — uses genesis.env.user_timezone()


#: Quiet hours DISABLED. A zero-width window is how "off" is expressed — see
#: ``outreach/governance.py::_in_quiet_hours``, which returns False for
#: ``start == end`` (the same rule ``ego/cadence.py`` already applies).
#:
#: This is the SHIPPED DEFAULT (owner ruling 2026-09-10): quiet hours had no off
#: switch and held an explicitly-scheduled owner reminder for 5.5 hours. The
#: feature is off until it is designed properly; re-enable by setting real times
#: in ``config/outreach.yaml`` or a local overlay.
#:
#: Referenced from BOTH code default sites below, because there are three places a
#: default can come from (this dataclass' users, the ``_DEFAULTS`` instance, and
#: the per-key ``.get()`` fallbacks in ``load_outreach_config``) and setting only
#: one leaves installs quieted on the other two paths.
QUIET_HOURS_DISABLED = QuietHours(start="00:00", end="00:00")


@dataclass(frozen=True)
class OutreachConfig:
    quiet_hours: QuietHours
    channel_preferences: dict[str, str]
    thresholds: dict[str, float]
    max_daily: int
    surplus_daily: int
    content_daily: int
    notification_daily: int
    morning_report_time: str
    # morning_report_timezone removed — uses genesis.env.user_timezone()
    engagement_timeout_hours: int
    engagement_poll_minutes: int
    immediate_escalation_alerts: tuple[str, ...] = (
        "infra:disk_low",
        "infra:container_memory_high",
        "cc:quota_exhausted",
        "provider:embedding_failing",
        "provider:qdrant_unreachable",
        # provider:credit_exhaustion deliberately NOT escalated — it is now a
        # dashboard-only WARNING (refilling credits is a user financial action;
        # provider exhaustion alone is not an outage, routing fallbacks cover
        # it). See mcp/health/errors.py credit-exhaustion block.
        "awareness:tick_overdue",
        "service:health_data_uninitialized",
        # Backups are outside Sentinel scope (external target — see
        # sentinel/remediation_map.py), so this whitelist is the push
        # channel for real backup failures on installs where backups
        # are enabled. Prefix — matches backup:last_failed / backup:overdue.
        "backup:",
        # Credential-file corruption / auto-restore — losing auth blinds
        # Genesis (and the guardian brain). Prefix — creds:corrupt / creds:restored.
        "creds:",
    )
    # Voice proactive chiming — the spoken-aloud allowlist. This IS the menu:
    # a request is spoken only if its signal_type or a source_id part matches
    # one of these by prefix (see OutreachPipeline._should_voice). Everything
    # still goes to Telegram regardless; this only controls what interrupts
    # the user out loud during voice_hours. Mirror lives in config/outreach.yaml
    # (voice.alert_ids), which overrides this default when present.
    voice_alert_ids: tuple[str, ...] = (
        # Memory-system + resource emergencies (matched via source_id)
        "infra:disk_low",
        "infra:container_memory_high",
        "provider:embedding_failing",
        "provider:qdrant_unreachable",
        "awareness:tick_overdue",
        # Autonomous system needs your decision (matched via signal_type)
        "sentinel_escalation",
        "sentinel_approval",
        "sentinel_action_approval",
        # Autonomous task reached an attention-worthy state — signal_type set
        # in autonomy/executor/engine.py _notify (keep in sync with the yaml
        # mirror below). `task_progress` is deliberately NOT here: routine
        # progress pings go to Telegram only, never interrupt by voice.
        "task_complete",
        "task_alert",
        # A blocked task's owner card (autonomy/task_unblock.py): its short
        # line, on the card's first delivery only. Its 4 h reminders go out
        # as blocked_task_reminder, which no entry here may prefix.
        "task_unblock",
    )
    voice_hours: tuple[int, int] = (9, 2)  # 9am–2am local (wraps midnight)
    # Delivery routing: per-category target — "supergroup", "dm", or "both".
    # Falls back to "default" key, then "supergroup" if unset.
    # When forum_chat_id is not configured, "supergroup" degrades to DM.
    delivery_routing: dict[str, str] = None  # type: ignore[assignment]
    # Messages to ONE enrolled peer agent per day. Peer messages skip quiet hours,
    # salience and the owner's daily budgets (they spend no human attention); this
    # cap is what stops a loop from flooding a peer instead.
    agent_daily_per_peer: int = 50
    # Loop brakes for turns the peer collector admits from a remote Genesis.
    # Past either, a message is kept, ACKed and announced,
    # not run; they are brakes, never cost controls.
    peer_collect_max_per_context: int = 6
    peer_collect_max_per_remote_daily: int = 40

    def __post_init__(self) -> None:
        if self.delivery_routing is None:
            object.__setattr__(self, "delivery_routing", {"default": "supergroup"})


_DEFAULTS = OutreachConfig(
    # Used when NO config file exists at all (a fresh install before
    # setup-local-config.sh, or a stripped deployment).
    quiet_hours=QUIET_HOURS_DISABLED,
    # Marketing is carried here (not just in config/outreach.yaml) so a pre-existing
    # saved ~/.genesis/config/outreach.yaml — written before this category existed —
    # still resolves it after load_outreach_config merges these defaults under the
    # user's maps (see below). telegram+supergroup = the dedicated Marketing topic.
    channel_preferences={"default": "telegram", "marketing": "telegram"},
    thresholds={
        "blocker": 0.0,
        "alert": 0.3,
        "surplus": 0.7,
        "digest": 0.0,
        # Marketing digests are owner-facing and (by strategy) only sent when
        # material, so 0.0 exempts them from the SALIENCE gate. Like
        # notification/content they are still subject to quiet-hours and the
        # shared daily cap (max_daily) — not in _BYPASS_CATEGORIES.
        "marketing": 0.0,
    },
    max_daily=5,
    surplus_daily=1,
    content_daily=3,
    notification_daily=10,
    morning_report_time="07:00",
    engagement_timeout_hours=24,
    engagement_poll_minutes=60,
    immediate_escalation_alerts=(
        "infra:disk_low",
        "infra:container_memory_high",
        "cc:quota_exhausted",
        "provider:embedding_failing",
        "provider:qdrant_unreachable",
        # provider:credit_exhaustion deliberately NOT escalated — dashboard-only
        # WARNING now (see the dataclass default above and errors.py).
        "awareness:tick_overdue",
        "service:health_data_uninitialized",
        "backup:",  # Prefix — push channel now that backups are out of Sentinel scope
        "creds:",  # Prefix — credential corruption / auto-restore (creds:corrupt/restored)
    ),
    # Pin marketing to the supergroup (its dedicated topic) explicitly, so it never
    # falls back to an install whose delivery_routing.default is "dm".
    delivery_routing={"default": "supergroup", "marketing": "supergroup"},
)


_REPO_CONFIG = Path(__file__).parent.parent.parent.parent / "config" / "outreach.yaml"
_USER_CONFIG = Path.home() / ".genesis" / "config" / "outreach.yaml"


def _config_path() -> Path:
    """User override if it exists, otherwise repo default."""
    return _USER_CONFIG if _USER_CONFIG.exists() else _REPO_CONFIG


def validate_preferences(preferences: dict) -> list[str]:
    """Validate user-supplied preferences dict. Returns list of error strings (empty = valid)."""
    errors: list[str] = []

    if "quiet_hours" in preferences:
        qh = preferences["quiet_hours"]
        if not isinstance(qh, dict):
            errors.append("quiet_hours must be a dict")
        else:
            for field in ("start", "end"):
                val = qh.get(field)
                if val is not None:
                    import re

                    if not re.fullmatch(r"\d{2}:\d{2}", str(val)):
                        errors.append(f"quiet_hours.{field} must be HH:MM format, got {val!r}")
            # timezone removed — uses genesis.env.user_timezone()

    if "thresholds" in preferences:
        for k, v in preferences["thresholds"].items():
            try:
                fv = float(v)
                if not 0.0 <= fv <= 1.0:
                    errors.append(f"thresholds.{k} must be 0.0–1.0, got {fv}")
            except (TypeError, ValueError):
                errors.append(f"thresholds.{k}: not a number: {v!r}")

    if "rate_limits" in preferences:
        rl = preferences["rate_limits"]
        for field in (
            "max_daily",
            "surplus_daily",
            "content_daily",
            "notification_daily",
            "agent_daily_per_peer",
        ):
            val = rl.get(field)
            if val is not None:
                try:
                    iv = int(val)
                    if iv < 0:
                        errors.append(f"rate_limits.{field} must be >= 0, got {iv}")
                except (TypeError, ValueError):
                    errors.append(f"rate_limits.{field}: not an integer: {val!r}")

    return errors


def save_outreach_config(config: OutreachConfig, path: Path | None = None) -> None:
    """Serialize OutreachConfig back to user config dir (~/.genesis/config/)."""
    if path is None:
        path = _USER_CONFIG
    path.parent.mkdir(parents=True, exist_ok=True)

    data: dict = {
        "quiet_hours": {
            "start": config.quiet_hours.start,
            "end": config.quiet_hours.end,
        },
        "channel_preferences": dict(config.channel_preferences),
        "thresholds": dict(config.thresholds),
        "rate_limits": {
            "max_daily": config.max_daily,
            "surplus_daily": config.surplus_daily,
            "content_daily": config.content_daily,
            "notification_daily": config.notification_daily,
            "agent_daily_per_peer": config.agent_daily_per_peer,
        },
        "morning_report": {
            "trigger_time": config.morning_report_time,
        },
        "engagement": {
            "timeout_hours": config.engagement_timeout_hours,
            "poll_interval_minutes": config.engagement_poll_minutes,
        },
        "health_alerts": {
            "immediate_escalation": list(config.immediate_escalation_alerts),
        },
        "voice": {
            "alert_ids": list(config.voice_alert_ids),
            "hours": list(config.voice_hours),
        },
        "delivery_routing": dict(config.delivery_routing),
        "peer_collect": {
            "max_auto_turns_per_context": config.peer_collect_max_per_context,
            "max_auto_turns_per_remote_daily": config.peer_collect_max_per_remote_daily,
        },
    }

    import tempfile

    tmp_fd, tmp_path = tempfile.mkstemp(
        dir=str(path.parent),
        suffix=".yaml.tmp",
    )
    try:
        with open(tmp_fd, "w") as f:
            f.write("# Phase 8: Outreach pipeline configuration\n\n")
            yaml.dump(data, f, default_flow_style=False, sort_keys=False)
        Path(tmp_path).replace(path)
    except Exception:
        Path(tmp_path).unlink(missing_ok=True)
        raise


def _brake(raw: dict, key: str, default: int) -> int:
    """A peer-collection loop brake: a whole number >= 1, else the default with a warning.

    The file is owner-edited and has no other validator; a string, zero or null
    would otherwise reach the collector's comparison on every tick.
    """
    block = raw.get("peer_collect")
    if block is not None and not isinstance(block, dict):
        logger.warning("peer_collect must be a mapping; using the defaults")
    value = (block if isinstance(block, dict) else {}).get(key, default)
    if type(value) is int and value >= 1:
        return value
    logger.warning("peer_collect.%s must be a whole number >= 1; using %d", key, default)
    return default


def load_outreach_config(path: Path | None = None) -> OutreachConfig:
    """Load outreach config from YAML. Returns defaults if file missing."""
    if path is None:
        path = _config_path()
    if not path.exists():
        logger.warning("Outreach config not found at %s — using UTC defaults", path)
        return _DEFAULTS
    from genesis._config_overlay import merge_local_overlay

    with open(path) as f:
        raw = yaml.safe_load(f) or {}
    raw = merge_local_overlay(raw, path)
    qh = raw.get("quiet_hours", {})
    return OutreachConfig(
        # Per-key fallbacks, used when a config file EXISTS but carries no
        # quiet_hours block — the third default path, and the one most likely to
        # be missed (a saved config written before this key existed).
        quiet_hours=QuietHours(
            start=qh.get("start", QUIET_HOURS_DISABLED.start),
            end=qh.get("end", QUIET_HOURS_DISABLED.end),
        ),
        # Merge the shipped defaults UNDER the user's maps (user overrides win),
        # rather than taking a saved map wholesale — so a config saved before a
        # category existed (e.g. marketing) still resolves that category's shipped
        # channel/threshold instead of silently falling back to a generic default.
        channel_preferences={
            **_DEFAULTS.channel_preferences,
            **raw.get("channel_preferences", {}),
        },
        thresholds={**_DEFAULTS.thresholds, **raw.get("thresholds", {})},
        max_daily=raw.get("rate_limits", {}).get("max_daily", 5),
        surplus_daily=raw.get("rate_limits", {}).get("surplus_daily", 1),
        content_daily=raw.get("rate_limits", {}).get("content_daily", 3),
        notification_daily=raw.get("rate_limits", {}).get("notification_daily", 10),
        agent_daily_per_peer=raw.get("rate_limits", {}).get(
            "agent_daily_per_peer", _DEFAULTS.agent_daily_per_peer
        ),
        morning_report_time=raw.get("morning_report", {}).get("trigger_time", "07:00"),
        engagement_timeout_hours=raw.get("engagement", {}).get("timeout_hours", 24),
        engagement_poll_minutes=raw.get("engagement", {}).get("poll_interval_minutes", 60),
        immediate_escalation_alerts=tuple(
            raw.get("health_alerts", {}).get(
                "immediate_escalation",
                _DEFAULTS.immediate_escalation_alerts,
            )
        ),
        voice_alert_ids=tuple(raw.get("voice", {}).get("alert_ids", _DEFAULTS.voice_alert_ids)),
        voice_hours=tuple(raw.get("voice", {}).get("hours", _DEFAULTS.voice_hours)),
        delivery_routing={
            **_DEFAULTS.delivery_routing,
            **raw.get("delivery_routing", {}),
        },
        peer_collect_max_per_context=_brake(
            raw, "max_auto_turns_per_context", _DEFAULTS.peer_collect_max_per_context
        ),
        peer_collect_max_per_remote_daily=_brake(
            raw, "max_auto_turns_per_remote_daily", _DEFAULTS.peer_collect_max_per_remote_daily
        ),
    )
