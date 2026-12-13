"""learned_rules lever (genesis.learning.learned_rules_config) and its settings domain."""

from __future__ import annotations

from pathlib import Path

import pytest

from genesis.learning import learned_rules_config as cfg
from genesis.mcp.health.settings import _DOMAIN_REGISTRY, _DOMAIN_VALIDATORS

_validate = _DOMAIN_VALIDATORS["learned_rules"]


@pytest.fixture
def config_dirs(tmp_path, monkeypatch) -> tuple[Path, Path]:
    repo_dir = tmp_path / "repo"
    user_dir = tmp_path / "user_config"
    (repo_dir / "config").mkdir(parents=True)
    user_dir.mkdir(parents=True)
    monkeypatch.setattr(cfg, "repo_root", lambda: repo_dir)
    monkeypatch.setattr("genesis._config_overlay._user_config_dir", lambda: user_dir)
    return repo_dir / "config" / "learned_rules.yaml", user_dir / "learned_rules.local.yaml"


def test_shipped_base_is_shadow_with_cap_ten():
    loaded = cfg.load_config()
    assert cfg.mode(loaded) in cfg.MODES
    base = (Path(__file__).resolve().parents[2] / "config" / "learned_rules.yaml").read_text()
    assert "mode: shadow" in base and "max_new_per_day: 10" in base


def test_overlay_wins(config_dirs):
    base, overlay = config_dirs
    base.write_text("mode: shadow\nmax_new_per_day: 10\n")
    overlay.write_text("mode: live\nmax_new_per_day: 3\n")
    assert (cfg.mode(), cfg.max_new_per_day()) == ("live", 3)


@pytest.mark.parametrize("value", ["bogus", "on", "1", "[live]"])
def test_invalid_mode_degrades_to_off(config_dirs, value):
    base, _ = config_dirs
    base.write_text(f"mode: {value}\n")
    assert cfg.mode() == "off"


def test_unquoted_off_reads_as_off(config_dirs):
    base, _ = config_dirs
    base.write_text("mode: off\n")
    assert cfg.mode() == "off"


def test_unreadable_base_or_overlay_reads_as_off(config_dirs):
    base, overlay = config_dirs
    assert cfg.mode() == "off"  # no base at all
    base.write_text("mode: live\n")
    overlay.write_text("mode: [unclosed\n")
    assert cfg.mode() == "off"
    overlay.write_text("- a list\n")
    assert cfg.mode() == "off"


@pytest.mark.parametrize("value", ["-1", "51", "true", "'5'", "2.5"])
def test_invalid_cap_reads_as_default(config_dirs, value):
    base, _ = config_dirs
    base.write_text(f"mode: shadow\nmax_new_per_day: {value}\n")
    assert cfg.max_new_per_day() == cfg.DEFAULTS["max_new_per_day"]


def test_domain_registered_live_read():
    domain = _DOMAIN_REGISTRY["learned_rules"]
    assert domain.config_filename == "learned_rules.yaml"
    assert not domain.readonly and not domain.needs_restart


def test_validator():
    assert _validate({"mode": "live", "max_new_per_day": 0}) == []
    assert _validate({"max_new_per_day": 50}) == []
    assert _validate({"mode": "enforce"}) != []
    assert _validate({"mode": False}) != []
    assert _validate({"max_new_per_day": 51}) != []
    assert _validate({"max_new_per_day": True}) != []
    assert _validate({"max_new_per_day": "5"}) != []
    (err,) = _validate({"bogus": 1})
    assert "Unknown key" in err and "max_new_per_day" in err


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [False, True])
async def test_setting_live_warns_until_5525(tmp_path, monkeypatch, dry_run):
    """Advisory, never a refusal: `live` is applied, and the reply names #5525."""
    import genesis.mcp.health.settings as settings_mod

    monkeypatch.setattr(settings_mod, "_USER_CONFIG_DIR", tmp_path)
    result = await settings_mod._impl_settings_update(
        "learned_rules",
        {"mode": "live"},
        dry_run=dry_run,
    )
    assert "error" not in result
    assert result["status"] == ("dry_run_ok" if dry_run else "applied")
    assert "#5525" in result["warning"]
    if not dry_run:
        assert "mode: live" in (tmp_path / "learned_rules.local.yaml").read_text()


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [{"mode": "shadow"}, {"mode": "off"}, {"max_new_per_day": 5}])
async def test_other_learned_rules_changes_do_not_warn(tmp_path, monkeypatch, changes):
    import genesis.mcp.health.settings as settings_mod

    monkeypatch.setattr(settings_mod, "_USER_CONFIG_DIR", tmp_path)
    result = await settings_mod._impl_settings_update("learned_rules", changes)
    assert result["status"] == "applied"
    assert "warning" not in result
