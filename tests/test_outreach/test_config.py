"""Tests for outreach configuration loader."""

import tempfile
from pathlib import Path

from genesis.outreach.config import (
    QUIET_HOURS_DISABLED,
    OutreachConfig,
    QuietHours,
    load_outreach_config,
)


def test_default_config():
    config = load_outreach_config(Path("/nonexistent"))
    assert isinstance(config, OutreachConfig)
    # Quiet hours ship DISABLED as a zero-width window (owner ruling 2026-09-10).
    # This assertion used to pin 22:00/07:00; that default held an explicitly
    # scheduled 01:30 owner reminder until 07:00, and the feature had no off
    # switch. Full default-path coverage (no file / file without the key /
    # shipped yaml) lives in test_governance.py, which also asserts the value
    # actually READS as disabled — the half this assertion cannot see.
    assert config.quiet_hours.start == QUIET_HOURS_DISABLED.start
    assert config.quiet_hours.end == QUIET_HOURS_DISABLED.end
    assert config.quiet_hours.start == config.quiet_hours.end, "zero-width = off"
    assert config.max_daily == 5
    assert config.surplus_daily == 1


def test_default_voice_alert_ids_task_signals():
    """The voice allowlist speaks attention-worthy task notifications
    (task_complete / task_alert) but not routine progress; the old catch-all
    task_notification signal is gone."""
    config = load_outreach_config(Path("/nonexistent"))
    assert "task_complete" in config.voice_alert_ids
    assert "task_alert" in config.voice_alert_ids
    assert "task_progress" not in config.voice_alert_ids
    assert "task_notification" not in config.voice_alert_ids


def test_load_from_yaml():
    yaml_content = """
quiet_hours:
  start: "23:00"
  end: "08:00"
  timezone: "US/Eastern"
channel_preferences:
  default: telegram
thresholds:
  blocker: 0.0
  alert: 0.2
  surplus: 0.8
  digest: 0.0
rate_limits:
  max_daily: 3
  surplus_daily: 1
morning_report:
  trigger_time: "06:30"
  timezone: "US/Eastern"
engagement:
  timeout_hours: 48
  poll_interval_minutes: 30
"""
    with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
        f.write(yaml_content)
        f.flush()
        config = load_outreach_config(Path(f.name))

    assert config.quiet_hours.start == "23:00"
    assert config.max_daily == 3
    assert config.morning_report_time == "06:30"
    assert config.engagement_timeout_hours == 48


def test_quiet_hours_dataclass():
    qh = QuietHours(start="22:00", end="07:00")
    assert qh.start == "22:00"
    assert qh.end == "07:00"


def test_marketing_defaults_survive_a_pre_marketing_saved_config():
    """A config saved BEFORE the marketing category existed carries thresholds/
    channel_preferences/delivery_routing maps that lack a 'marketing' key. The
    loader must merge the shipped defaults UNDER those maps so marketing still
    resolves to its shipped values (always-deliver threshold, telegram, the
    dedicated supergroup topic) instead of falling back to generic defaults."""
    yaml_content = """
channel_preferences:
  default: discord
  blocker: telegram
thresholds:
  blocker: 0.0
  digest: 0.0
delivery_routing:
  default: dm
  approval: supergroup
"""
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
        f.write(yaml_content)
        path = Path(f.name)
    try:
        config = load_outreach_config(path)
        # marketing threshold present despite the saved thresholds block omitting it
        assert config.thresholds["marketing"] == 0.0
        # user overrides still win (they set blocker/digest, default channel discord)
        assert config.channel_preferences["default"] == "discord"
        # marketing routes to telegram + the supergroup topic even though the saved
        # config's default channel is discord and default routing is dm
        assert config.channel_preferences["marketing"] == "telegram"
        assert config.delivery_routing["marketing"] == "supergroup"
        assert config.delivery_routing["default"] == "dm"  # user override preserved
    finally:
        path.unlink()


def test_peer_collect_defaults_and_round_trip(tmp_path):
    """The collector's loop brakes load with their defaults, and the saver writes
    the block back: it writes a fixed key set, so a missing entry would drop an
    owner's raised limit the next time any preference is saved."""
    from genesis.outreach.config import save_outreach_config

    shipped = load_outreach_config(Path(__file__).parents[2] / "config" / "outreach.yaml")
    assert (shipped.peer_collect_max_per_context, shipped.peer_collect_max_per_remote_daily) == (
        6,
        40,
    )
    missing = load_outreach_config(Path("/nonexistent"))
    assert (missing.peer_collect_max_per_context, missing.peer_collect_max_per_remote_daily) == (
        6,
        40,
    )

    path = tmp_path / "outreach.yaml"
    path.write_text(
        "peer_collect:\n  max_auto_turns_per_context: 2\n  max_auto_turns_per_remote_daily: 9\n"
    )
    raised = load_outreach_config(path)
    assert (raised.peer_collect_max_per_context, raised.peer_collect_max_per_remote_daily) == (2, 9)
    save_outreach_config(raised, path)
    again = load_outreach_config(path)
    assert (again.peer_collect_max_per_context, again.peer_collect_max_per_remote_daily) == (2, 9)
    save_outreach_config(again, path)
    assert load_outreach_config(path) == again

    # The file is owner-edited with no other validator: anything but a whole
    # number >= 1 falls back to the default instead of reaching the collector.
    for block in (
        "peer_collect:\n  max_auto_turns_per_context: '6'\n",
        "peer_collect:\n  max_auto_turns_per_context: 0\n",
        "peer_collect:\n  max_auto_turns_per_context: null\n",
        "peer_collect:\n  max_auto_turns_per_context: true\n",
        "peer_collect:\n",
        "peer_collect: [1]\n",
        "peer_collect: x\n",
    ):
        path.write_text(block)
        assert load_outreach_config(path).peer_collect_max_per_context == 6, block
